"""Save and resume local Workbench project checkpoints."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from code_intel import CodeIndex, CodeIntelError
from privacy import quarantine
from tools import Workspace, WorkspaceError, _validate_node

_NAME = "PROJECT_STATE.md"
_FILE_LIMIT = 60
_CHECKPOINT_LIMIT = 24_000
_MARKER = re.compile(r"^# Project Checkpoint\n<!-- SuperAI checkpoint project (\d{1,19}) -->\n")
_SECTIONS = re.compile(r"(?m)^## (Goals|Files built|Next steps)\s*$")
_NEXT_STEPS = re.compile(r"(?im)^#{1,5}[ \t]+(?:suggested )?next steps?[ \t]*:?[ \t]*$")
_SKIP_TOP = frozenset({"media", "captures"})


class CheckpointSave(BaseModel, extra="forbid"):
    thread_id: int | None = Field(None, ge=1)
    active_file: str | None = Field(None, max_length=240)


class CheckpointResume(BaseModel, extra="forbid"):
    path: str = Field(min_length=1, max_length=240)


@dataclass(frozen=True, slots=True)
class Checkpoint:
    path: str
    project_id: int | None
    goals: str
    files: str
    next_steps: str


def _summary(text: str, length: int) -> str:
    stripped = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    return " ".join(stripped.split())[:length]


def _parse(path: str, text: str) -> Checkpoint:
    normalized = text.replace("\r\n", "\n")
    marker = _MARKER.match(normalized)
    sections = list(_SECTIONS.finditer(normalized))
    if marker is None or [section[1] for section in sections] != ["Goals", "Files built", "Next steps"]:
        raise WorkspaceError("This PROJECT_STATE.md is not a structured SuperAI checkpoint.")
    goals, files, next_steps = (
        normalized[section.end():sections[index + 1].start() if index < len(sections) - 1 else None].strip()
        for index, section in enumerate(sections)
    )
    return Checkpoint(path, int(marker[1]) or None, goals, files, next_steps)


def _checkpoint_path(index: CodeIndex, path: str) -> Path:
    target = index._path(path)
    if (target.name.casefold() != _NAME.casefold() or len(path) > 240
            or not _visible(target.relative_to(index.workspace.root))):
        raise WorkspaceError("Choose a PROJECT_STATE.md inside your workspace project.")
    return target


def _read(workspace: Workspace, target: Path) -> Checkpoint:
    info = _validate_node(target)
    if info is None:
        raise FileNotFoundError("No project checkpoint exists here yet.")
    if not target.is_file() or info.st_size > _CHECKPOINT_LIMIT:
        raise WorkspaceError("The project checkpoint must be a text file under 24 KB.")
    path = target.relative_to(workspace.root).as_posix()
    return _parse(path, workspace.read(target))


def _visible(path: Path) -> bool:
    return (bool(path.parts) and path.parts[0].casefold() not in _SKIP_TOP
            and all(not part.startswith(".") for part in path.parts))


def _discover(workspace: Workspace, files: list[str]) -> list[Checkpoint]:
    found = []
    for path in files:
        relative = Path(path)
        if relative.name.casefold() != _NAME.casefold() or not _visible(relative):
            continue
        try:
            found.append(_read(workspace, workspace._path(relative)))
        except (FileNotFoundError, WorkspaceError):
            continue
        if len(found) >= 50:
            break
    return found


def _initial_notes(title: str, messages: list[dict], active: Path | None) -> tuple[str, str]:
    user_goal = next((item["content"] for item in messages if item["role"] == "user" and item["content"].strip()), "")
    goal = _summary(user_goal, 850) or _summary(title, 120) or "Record the project goal here."
    steps = ""
    for item in reversed(messages[-12:]):
        if item["role"] != "assistant":
            continue
        if match := _NEXT_STEPS.search(item["content"]):
            section = re.split(r"(?m)^#{1,5}\s", item["content"][match.end():].strip(), maxsplit=1)[0]
            steps = "\n".join(line.strip() for line in section.splitlines()[:8])[:1100].strip()
            if steps:
                break
    if not steps:
        latest = next((item["content"] for item in reversed(messages[-12:]) if item["role"] == "user"), "")
        if latest and latest != user_goal:
            steps = f"- Continue the latest request: {_summary(latest, 700)}"
        elif active is not None:
            steps = f"- Review `{active.as_posix()}` and record the next implementation or verification step."
        else:
            steps = "- Record the next implementation or verification step here."
    return goal, steps


def _file_list(index: CodeIndex, root: Path, active: Path | None, candidates: list[str]) -> list[str]:
    scope = root.relative_to(index.workspace.root)
    files = []
    for path in candidates:
        relative = Path(path)
        if relative.name.casefold() == _NAME.casefold() or not _visible(relative):
            continue
        inside_scope = relative.is_relative_to(scope)
        if root == index.workspace.root:
            # An unfiled root checkpoint must not gather sibling projects.
            inside_scope = len(relative.parts) == 1
        if inside_scope or relative == active:
            files.append(path)
    return files


def _document(title: str, project_id: int | None, goals: str, steps: str, files: list[str]) -> str:
    items = []
    for filename in files[:_FILE_LIMIT]:
        clean = _summary(filename, 220).replace("`", "'")
        items.append(f"- `{clean}`")
    if len(files) > _FILE_LIMIT:
        items.append(f"- {len(files) - _FILE_LIMIT} additional workspace files.")
    file_list = "\n".join(items) or "- No saved files in this project yet."
    return (
        f"# Project Checkpoint\n<!-- SuperAI checkpoint project {project_id or 0} -->\n\n"
        f"Project: {title}\n\nSaved: {datetime.now(UTC):%Y-%m-%d %H:%M UTC}\n\n"
        f"## Goals\n\n{goals}\n\n## Files built\n\n{file_list}\n\n## Next steps\n\n{steps}\n"
    )


def _saved_checkpoint(index, db, redactor, body: CheckpointSave):
    workspace = index.workspace
    thread = db.get_thread(body.thread_id) if body.thread_id is not None else None
    if body.thread_id is not None and thread is None:
        raise HTTPException(404, "The active chat could not be found.")
    project_id = thread["project_id"] if thread else None
    if not project_id and not body.active_file:
        raise HTTPException(422, "Open a project chat or select a saved workspace file.")
    projects = {row["id"]: row["name"] for row in db.list_projects()}
    messages = db.list_messages(body.thread_id) if thread else []
    selected_root, active = index.checkpoint_scope(body.active_file, project_id)
    title = _summary(projects.get(project_id) or selected_root.name, 120)
    with workspace._lock:
        candidates = workspace.list()
        if project_id and not active:
            # Preserve the chosen folder if this project already saved its checkpoint there.
            existing = [item for item in _discover(workspace, candidates) if item.project_id == project_id]
            if len(existing) == 1:
                selected_root = (workspace.root / existing[0].path).parent
        target = _checkpoint_path(index, (selected_root / _NAME).relative_to(workspace.root).as_posix())
        path = target.relative_to(workspace.root).as_posix()
        if redactor.contains(path):
            raise WorkspaceError("Select a project folder without sensitive material in its name.")
        previous_text = workspace.read(target) if _validate_node(target) is not None else None
        previous = _parse(path, previous_text) if previous_text is not None else None
        if previous and previous.project_id != project_id:
            raise HTTPException(409, "This workspace folder already has a checkpoint for a different project.")
        goals, steps = _initial_notes(thread["title"] if thread else title, messages, active)
        if previous is not None:
            goals = previous.goals or goals
            steps = previous.next_steps or steps
        listed = _file_list(index, selected_root, active, candidates)
        content = redactor.text(_document(title, project_id, goals, steps, listed))
        if len(content.encode("utf-8")) > _CHECKPOINT_LIMIT:
            raise WorkspaceError("Shorten the project goals or next steps before saving the checkpoint.")
        workspace.write(target, content, expected_content=previous_text)
        return {"path": path, "file_count": len(listed), "project_id": project_id, "content": content}


def _resume_checkpoint(index, db, redactor, body: CheckpointResume):
    workspace = index.workspace
    checkpoint = _read(workspace, _checkpoint_path(index, body.path))
    projects = {row["id"]: row["name"] for row in db.list_projects()}
    project_id = checkpoint.project_id if checkpoint.project_id in projects else None
    label = projects.get(project_id) or Path(body.path).parent.name or "workspace"
    title = _summary(f"Resume {label}", 120)
    # Keep the initial note short enough to fit when the smallest local context is selected.
    notes = "\n\n".join((
        f"Goals\n{_summary(checkpoint.goals, 400)}",
        f"Next steps\n{_summary(checkpoint.next_steps, 500)}",
        f"Files built\n{_summary(checkpoint.files, 360)}",
    ))
    context = quarantine(redactor.text(notes))
    message = f"I resumed a Workbench project. Use these saved notes as reference for my next request.\n\n{context}"
    identifier = db.create_checkpoint_thread(title, project_id, message)
    return {"thread_id": identifier, "path": checkpoint.path}


def _desktop_only(request: Request) -> None:
    if getattr(request.state, "phone_peer", None):
        raise HTTPException(403, "Manage project checkpoints from the SuperAI laptop window.")


def install_checkpoint_routes(application: FastAPI) -> None:
    @application.get("/api/workspace/checkpoints")
    def list_checkpoints(request: Request):
        _desktop_only(request)
        workspace = application.state.workspace
        projects = {row["id"]: row["name"] for row in application.state.db.list_projects()}
        with workspace._lock:
            checkpoints = _discover(workspace, workspace.list())
        return [{"path": item.path, "project_id": item.project_id,
                 "title": projects.get(item.project_id) or Path(item.path).parent.name or "Workspace"}
                for item in checkpoints if not application.state.redactor.contains(item.path)]

    @application.post("/api/workspace/checkpoints")
    def save_checkpoint(request: Request, body: CheckpointSave):
        _desktop_only(request)
        try:
            return _saved_checkpoint(application.state.code_index, application.state.db, application.state.redactor, body)
        except (CodeIntelError, WorkspaceError) as exc:
            raise HTTPException(422, application.state.redactor.text(str(exc))) from exc

    @application.post("/api/workspace/checkpoints/resume", status_code=201)
    def resume_checkpoint(request: Request, body: CheckpointResume):
        _desktop_only(request)
        if application.state.generation.locked():
            raise HTTPException(409, "Finish the current response before resuming a project.")
        try:
            return _resume_checkpoint(application.state.code_index, application.state.db, application.state.redactor, body)
        except FileNotFoundError as exc:
            raise HTTPException(404, "This project checkpoint was not found.") from exc
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "The project changed. Open the checkpoint again.") from exc
        except (CodeIntelError, WorkspaceError) as exc:
            raise HTTPException(422, application.state.redactor.text(str(exc))) from exc
