"""Native tool schemas and dispatch through SuperAI's existing local safeguards."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, contextmanager
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from chat_progress import progress, short_detail
from privacy import SecretRedactor, sensitive_text
from tools import ExecutionCancellation, Workspace, WorkspaceError
from web_tools import read_url, search_web

if TYPE_CHECKING:
    from agent import Approvals
    from system_agents import SystemAgents, SystemGroup

_ARGUMENT_LIMIT = 80_000
_APPROVAL_TIMEOUT = 180


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Run(_Arguments):
    language: Literal["python", "windows", "cmd", "powershell"]
    code_or_cmd: str = Field(min_length=1, max_length=55_000)
    requires_system_approval: bool


class _Files(_Arguments):
    action: Literal["list", "read", "write", "diff"]
    path: str = Field(default="", max_length=220)
    content: str = Field(default="", max_length=55_000)


class _Web(_Arguments):
    query: str = Field(default="", max_length=400)
    url: str = Field(default="", max_length=2048)


class _Browser(_Arguments):
    action: Literal["navigate", "inspect", "console", "extract", "screenshot", "fill_form", "submit_form"]
    url: str = Field(default="", max_length=2048)
    instructions: str = Field(default="", max_length=6000)


class _Media(_Arguments):
    action: Literal["design", "photo", "redesign", "tiktok", "nature", "screen_capture"]
    prompt: str = Field(default="", max_length=750)
    image_paths: list[str] = Field(default_factory=list, max_length=5)


class _HouseDesign(_Arguments):
    width: float = Field(default=10, ge=5, le=24)
    depth: float = Field(default=8, ge=4, le=20)
    floors: int = Field(default=2, ge=1, le=4)


_DEFINITIONS: dict[str, tuple[type[_Arguments], str]] = {
    "run_code_or_command": (_Run, (
        "Run inline Python or a relative .py file in the isolated workspace. For Windows, code_or_cmd is an approved "
        'built-in operation ID, or a JSON string like {"action":"network_repair","arguments":{"operation":"flush_dns"}}. '
        "Available operation IDs: network_diagnose, network_repair, pc_health, pc_close_app, pc_cleanup_temp, "
        "pc_system_repair, organizer_preview, organizer_move, organizer_undo. System changes always need user approval."
    )),
    "workspace_files": (_Files,
        "List workspace files, read one relative UTF-8 path, write supplied text to it, or preview a diff against supplied text."),
    "web_search": (_Web, "Search the public web using query or fetch one public HTTP(S) URL. Supply just one of query and url."),
    "browser_control": (_Browser, (
        "Use the isolated browser. Navigate only to a full URL given by the user in this turn. Inspect, read console "
        "messages, extract headings/links/tables/forms, or capture the current page. For extract, instructions is a kind. "
        'For form review, instructions is JSON such as {"form":0,"fields":{"name":"exact user-provided value"}}. '
        "Filling and submitting require approval."
    )),
    "media_and_vision": (_Media, (
        'Render a house in 3D Workbench with prompt as JSON, such as {"width":10,"depth":8,"floors":2}. '
        "Queue a local Studio photo edit (one workspace image), TikTok (one to five images), or ambient nature video "
        "(no images) for approval. A short brief or local render options go in prompt. Generative redesign opens a "
        "separate consent screen. Screen capture analyzes the foreground window locally."
    )),
}

NATIVE_TOOLS = [
    {"type": "function", "function": {"name": name, "description": description, "parameters": model.model_json_schema()}}
    for name, (model, description) in _DEFINITIONS.items()
]

_WINDOWS_GROUP: dict[str, SystemGroup] = {
    "network_diagnose": "network", "network_repair": "network",
    "pc_health": "health", "pc_close_app": "health", "pc_cleanup_temp": "health", "pc_system_repair": "health",
    "organizer_preview": "organizer", "organizer_move": "organizer", "organizer_undo": "organizer",
}
_WINDOWS_READ_ONLY = frozenset({"network_diagnose", "pc_health", "organizer_preview"})
_WINDOWS_COMMANDS = {
    "ipconfig /all": ("network_diagnose", {}),
    "ipconfig /flushdns": ("network_repair", {"operation": "flush_dns"}),
    "netsh winsock reset": ("network_repair", {"operation": "reset_winsock"}),
    "sfc /scannow": ("pc_system_repair", {"operation": "scan_system_files"}),
    "dism /online /cleanup-image /restorehealth": ("pc_system_repair", {"operation": "repair_component_store"}),
}


def _relative_file(value: str) -> str:
    path = PureWindowsPath(value)
    if not value.strip() or len(value) > 220 or path.anchor or not path.parts or ".." in path.parts or "\0" in value:
        raise WorkspaceError("Choose a relative path inside the workspace.")
    return path.as_posix()


def _json_object(value: str) -> dict[str, Any]:
    if len(value.encode("utf-8")) > _ARGUMENT_LIMIT:
        raise ValueError("Tool arguments are too large.")

    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Tool arguments contain duplicate fields.")
        return fields

    parsed = json.loads(value, object_pairs_hook=unique)
    if not isinstance(parsed, dict):
        raise TypeError("Tool arguments must be a JSON object.")
    return parsed


def _windows_step(command: str) -> tuple[str, dict[str, Any]]:
    clean = command.strip()
    if clean.startswith("{"):
        request = _json_object(clean)
        action = request.get("action")
        arguments = request.get("arguments", {})
        if not isinstance(action, str) or set(request) - {"action", "arguments"} or not isinstance(arguments, dict):
            raise ValueError("Choose a built-in Windows operation and its supported parameters.")
        return action, arguments
    return _WINDOWS_COMMANDS.get(clean.casefold(), (clean, {}))


ToolEvent = tuple[str, dict[str, Any]]


def _result(value: dict[str, Any], *, private: bool = False, external: bool = False) -> ToolEvent:
    return "native_result", {"result": value, "private": private, "external": external}


def _blocked(message: str) -> ToolEvent:
    return _result({"error": message, "blocked": True})


class NativeTools:
    """Bind one chat turn's tool calls to its preferences, consent, and cancellation."""

    def __init__(self, workspace: Workspace, system_agents: SystemAgents, approvals: Approvals,
                 settings: Callable[[], dict], cancellation: ExecutionCancellation, redactor: SecretRedactor,
                 lock_private: Callable[[], bool], *, message: str, offline: bool, private_context: bool,
                 start_media: Callable[[str, str, list[str]], Awaitable[dict]], phone_peer: bool):
        self.workspace = workspace
        self.system_agents = system_agents
        self.approvals = approvals
        self.settings = settings
        self.cancellation = cancellation
        self.redactor = redactor
        self.lock_private = lock_private
        self.message = message
        self.offline = offline
        self.private_context = private_context
        self.start_media = start_media
        self.phone_peer = phone_peer

    async def events(self, name: str, arguments: str | dict[str, Any], *,
                     mutations_allowed: bool = True) -> AsyncGenerator[ToolEvent, None]:
        definition = _DEFINITIONS.get(name)
        if definition is None:
            yield _blocked("That tool is unavailable.")
            return
        if self.cancellation.cancelled:
            yield _result({"cancelled": True})
            return
        try:
            encoded = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
            parsed = definition[0].model_validate(_json_object(encoded))
        except (ValidationError, ValueError, TypeError, UnicodeError, RecursionError):
            yield _blocked("The tool arguments are invalid. Use the registered tool schema.")
            return
        if self.redactor.contains(encoded):
            yield _blocked("The tool arguments contained a credential.")
            return
        detail = f"Running {name}…"
        if isinstance(parsed, _Files) and parsed.action == "write" and parsed.path:
            detail = f"Editing {short_detail(PureWindowsPath(parsed.path).name)}…"
        yield progress(f"native-tool:{uuid4().hex}", self.redactor.text(detail))
        try:
            if isinstance(parsed, _Run):
                steps = self._run(parsed, mutations_allowed)
            elif isinstance(parsed, _Files):
                steps = self._files(parsed, mutations_allowed)
            elif isinstance(parsed, _Web):
                steps = self._web(parsed)
            elif isinstance(parsed, _Browser):
                steps = self._browser(parsed, mutations_allowed)
            elif isinstance(parsed, _Media):
                steps = self._media(parsed, mutations_allowed)
            else:
                yield _blocked("That tool is unavailable.")
                return
            async with aclosing(steps):
                async for event, payload in steps:
                    safe = self.redactor.data(payload)
                    if isinstance(safe, dict):
                        yield event, safe
        except (WorkspaceError, OSError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
            yield _blocked(self.redactor.text(str(exc)))

    @contextmanager
    def _review(self, action: str, path: str, preview: str):
        identifier, decision = self.approvals.create()
        try:
            yield {"id": identifier, "action": action, "path": path, "preview": preview}, decision
        finally:
            self.approvals.pending.pop(identifier, None)

    async def _approved(self, decision: asyncio.Future[bool]) -> bool:
        try:
            return await asyncio.wait_for(decision, timeout=_APPROVAL_TIMEOUT) is True
        except TimeoutError:
            return False

    async def _files(self, request: _Files, allowed: bool) -> AsyncGenerator[ToolEvent, None]:
        action = request.action
        if action == "write" and not allowed:
            yield _blocked("Workspace changes require a fresh request without untrusted references.")
            return
        path = "" if action == "list" else _relative_file(request.path)
        if action == "list":
            result = {"files": (await asyncio.to_thread(self.workspace.list))[:200]}
            view = "files"
        elif action == "read":
            result = {"content": (await asyncio.to_thread(self.workspace.read, path))[:8000]}
            view = "file"
        elif action == "diff":
            result = await asyncio.to_thread(self.workspace.preview_edit, path, request.content)
            view = "diff"
        else:
            before, diff = await asyncio.to_thread(self.workspace.review_text_edit, path, request.content)
            if before is not None and self.lock_private():
                yield "privacy", {"private_locked": True, "cloud_override": False}
            if self.settings()["mode"] == "safe":
                preview = diff.get("diff") or request.content
                if self.redactor.contains(preview):
                    yield _blocked("The file review contained a credential.")
                    return
                with self._review("write", path, preview) as (card, decision):
                    yield "approval", card
                    if not await self._approved(decision):
                        yield _result({"denied": True, "error": "The workspace edit was declined or expired."},
                                      private=before is not None)
                        return
            if self.cancellation.cancelled:
                yield _result({"cancelled": True})
                return
            await asyncio.to_thread(self.workspace.write, path, request.content, expected_content=before,
                                    expect_missing=before is None, preserve_bom=True)
            result = {"written": True, "path": path}
            yield "tool", {"action": "write", "path": path, "result": result}
            view = "file"
        if self.lock_private():
            yield "privacy", {"private_locked": True, "cloud_override": False}
        display: dict[str, Any] = {"view": view, **({"path": path} if path else {})}
        if action == "diff":
            display.update(diff=result["diff"], limited=result["limited"])
        yield "workbench", display
        yield _result(result, private=True)

    async def _run(self, request: _Run, allowed: bool) -> AsyncGenerator[ToolEvent, None]:
        if request.language != "python":
            action, arguments = _windows_step(request.code_or_cmd)
            group = _WINDOWS_GROUP.get(action)
            if group is None:
                yield _blocked("Choose a listed Windows diagnostic or repair. Raw Windows shells are unavailable.")
                return
            if not allowed and action not in _WINDOWS_READ_ONLY:
                yield _blocked("Windows changes require a fresh request without untrusted references.")
                return
            async with aclosing(self._system(group, action, arguments)) as steps:
                async for event, payload in steps:
                    yield event, payload
            return
        if not allowed:
            yield _blocked("Code execution requires a fresh request without untrusted references.")
            return
        code = request.code_or_cmd
        existing = len(code.strip()) <= 220 and "\n" not in code.strip() and code.strip().casefold().endswith(".py")
        path = _relative_file(code.strip()) if existing else f"native-run-{uuid4().hex}.py"
        preview = await asyncio.to_thread(self.workspace.read, path) if existing else code
        if existing and self.lock_private():
            yield "privacy", {"private_locked": True, "cloud_override": False}
        if self.redactor.contains(preview):
            yield _result({"error": "The workspace script contained a credential.", "blocked": True}, private=existing)
            return
        if self.settings()["mode"] == "safe" or request.requires_system_approval:
            with self._review("run", path, preview) as (card, decision):
                yield "approval", card
                if not await self._approved(decision):
                    yield _result({"denied": True, "error": "The workspace execution was declined or expired."},
                                  private=existing)
                    return
        if self.cancellation.cancelled:
            yield _result({"cancelled": True})
            return
        if existing:
            result = await asyncio.to_thread(self.workspace.run, path, expected_content=preview, cancellation=self.cancellation)
        else:
            result = await asyncio.to_thread(self.workspace.write_and_run, path, code, cancellation=self.cancellation)
        if not result.get("cancelled") and self.lock_private():
            yield "privacy", {"private_locked": True, "cloud_override": False}
        yield "tool", {"action": "run", "path": path, "result": result}
        yield "workbench", {"view": "terminal"}
        yield _result(result, private=not result.get("cancelled"))

    async def _web(self, request: _Web) -> AsyncGenerator[ToolEvent, None]:
        query, url = request.query.strip(), request.url.strip()
        if self.offline:
            yield _blocked("Offline Vault blocked the web request.")
        elif self.private_context:
            yield _blocked("The privacy firewall withheld this web request from a private turn.")
        elif bool(query) == bool(url):
            yield _blocked("Supply either a web query or a public URL.")
        elif sensitive_text(query or url, self.redactor):
            yield _blocked("The privacy firewall withheld a private web request.")
        else:
            sources = ([await asyncio.to_thread(read_url, url)] if url else await asyncio.to_thread(search_web, query))
            if self.cancellation.cancelled:
                yield _result({"cancelled": True})
            else:
                yield _result({"sources": sources}, external=True)

    async def _browser(self, request: _Browser, allowed: bool) -> AsyncGenerator[ToolEvent, None]:
        if not allowed and request.action not in {"inspect", "console", "extract"}:
            yield _blocked("Browser actions require a fresh request without untrusted references.")
            return
        arguments = {}
        if request.action == "navigate":
            arguments = {"url": request.url.strip()}
        elif request.action == "extract":
            arguments = {"kind": request.instructions.strip() or "headings"}
        elif request.action in {"fill_form", "submit_form"}:
            arguments = _json_object(request.instructions or "{}")
        elif request.action == "screenshot" and request.instructions.strip():
            arguments = {"path": request.instructions.strip()}
        async with aclosing(self._system("browser", f"browser_{request.action}", arguments)) as steps:
            async for event, payload in steps:
                yield event, payload

    async def _media(self, request: _Media, allowed: bool) -> AsyncGenerator[ToolEvent, None]:
        if request.action == "screen_capture":
            if not allowed:
                yield _blocked("Screen capture requires a fresh request without untrusted references.")
                return
            async with aclosing(self._system("screen", "screen_capture", {})) as steps:
                async for event, payload in steps:
                    yield event, payload
        elif request.action == "design":
            description = request.prompt.strip()
            design = _HouseDesign.model_validate(_json_object(description) if description.startswith("{") else {}).model_dump()
            yield "workbench", {"view": "3d", "design": design}
            yield _result({"opened": "3D Workbench", "design": design})
        elif not allowed or self.phone_peer:
            yield _blocked("Start new Studio jobs from a fresh request in the laptop SuperAI window.")
        elif request.action == "redesign":
            yield "studio", {"kind": request.action, "brief": request.prompt}
            yield _result({"studio_review": request.action,
                           "message": "The user can review the brief and cloud processing in Studio."})
        else:
            photos = [_relative_file(path) for path in request.image_paths]
            if len(photos) not in {"photo": range(1, 2), "tiktok": range(1, 6), "nature": range(1)}[request.action]:
                yield _blocked("Use one image for a photo edit, one to five for TikTok, and no images for ambient nature video.")
                return
            preview = "\n".join([request.prompt or "Default render settings", *photos])
            with self._review("Render", f"{request.action} in Studio", preview) as (card, decision):
                yield "approval", card
                if not await self._approved(decision):
                    yield _result({"denied": True, "error": "The Studio job was declined or expired."})
                    return
            if self.cancellation.cancelled:
                yield _result({"cancelled": True})
                return
            job = await self.start_media(request.action, request.prompt, photos)
            yield "studio_job", job
            yield _result({"status": "queued", "studio_job": job["id"], "kind": job["kind"]}, private=bool(photos))

    async def _system(self, group_name: SystemGroup, action: str, arguments: dict[str, Any]) -> AsyncGenerator[ToolEvent, None]:
        from system_agents import GROUPS, SystemStep, capture_reference

        group = GROUPS[group_name]
        step = SystemStep(action=action, arguments=arguments)
        result = {"error": "The system action did not return a result."}
        generated = cast(AsyncGenerator[ToolEvent, None], self.system_agents.events(
            group, step, self.message, self.approvals, self.settings,
            self.cancellation, self.lock_private, self.redactor, offline=self.offline,
        ))
        async with aclosing(generated) as events:
            async for event, payload in events:
                if event == "system_result":
                    result = payload
                elif event != "status":
                    yield event, payload
        private = not any(result.get(key) for key in ("error", "cancelled", "denied"))
        capture = capture_reference(group, result) if private else None
        if capture:
            yield "capture", capture
            if group_name == "screen":
                yield "native_screen", capture
        # The UI opens the authenticated capture path. Image bytes and browser state stay local.
        result = {key: value for key, value in result.items() if key != "private_image"}
        page_content = group_name == "browser" and action in {"browser_inspect", "browser_console", "browser_extract"}
        yield _result(result, private=private, external=private and page_content)
