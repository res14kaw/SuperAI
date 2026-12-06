"""Local model previews and optimistic writes for a single editor selection."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from difflib import unified_diff
from threading import Lock
from time import monotonic
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from identity import system_identity
from ollama_client import OllamaError
from privacy import UNTRUSTED_RULE, quarantine
from tools import MAX_FILE_BYTES, WorkspaceConflict

_MAX_SELECTION = 12_000
_CONTEXT_MARGIN = 2_400
_TICKET_LIFETIME = 300
_MAX_TICKETS = 12


class SelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str | None = Field(default=None, min_length=1, max_length=220)
    content: str = Field(min_length=1, max_length=MAX_FILE_BYTES)
    start: int = Field(ge=0, le=MAX_FILE_BYTES, strict=True)
    end: int = Field(ge=0, le=MAX_FILE_BYTES, strict=True)
    instructions: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class SelectionApply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[0-9a-f]{32}$")


class _Replacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replacement: str = Field(max_length=_MAX_SELECTION)


@dataclass(frozen=True, slots=True)
class _Ticket:
    expires: float
    path: str
    original_file: str
    next_file: str
    editor_content: str


def _utf16_range(text: str, start: int, end: int) -> tuple[int, int]:
    try:
        encoded = text.encode("utf-16-le")
        if not 0 <= start < end <= len(encoded) // 2:
            raise ValueError("Highlight a nonempty range within the current editor.")
        prefix = encoded[:start * 2].decode("utf-16-le")
        selected = encoded[start * 2:end * 2].decode("utf-16-le")
    except UnicodeError as exc:
        raise ValueError("Choose a selection on character boundaries.") from exc
    return len(prefix), len(prefix) + len(selected)


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _raw_index(raw: str, visible_index: int) -> int:
    """Map a textarea position back to a file with untouched line endings."""
    offset = 0
    for _ in range(visible_index):
        offset += 2 if raw.startswith("\r\n", offset) else 1
    return offset


def _splice_file(raw: str, editor: str, start: int, end: int, replacement: str) -> str:
    if raw == editor:
        return raw[:start] + replacement + raw[end:]
    first, last = _raw_index(raw, start), _raw_index(raw, end)
    sample = raw[first:last] if "\n" in raw[first:last] else raw
    newline = "\r\n" if "\r\n" in sample else "\r" if "\r" in sample and "\n" not in sample else "\n"
    return raw[:first] + _lf(replacement).replace("\n", newline) + raw[last:]


def _preview_diff(original: str, replacement: str) -> str:
    old = original.splitlines()
    new = replacement.splitlines()
    if original.endswith("\n"):
        old.append("")
    if replacement.endswith("\n"):
        new.append("")
    return "\n".join(unified_diff(old, new, fromfile="Selected text", tofile="Proposed replacement", lineterm=""))


class SelectionEdits:
    def __init__(self, workspace):
        self.workspace = workspace
        self.pending: dict[str, _Ticket] = {}
        self._lock = Lock()

    async def preview(self, request, ollama, settings, redactor, cancellation):
        if len(request.content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError("The editor content exceeds the workspace text limit.")
        first, last = _utf16_range(request.content, request.start, request.end)
        selected = request.content[first:last]
        if len(selected) > _MAX_SELECTION or redactor.contains(selected):
            raise ValueError("Choose a smaller selection without credentials.")
        raw_source = await asyncio.to_thread(self.workspace.read, request.path) if request.path is not None else None
        if raw_source is not None and raw_source != request.content and _lf(raw_source) != request.content:
            raise WorkspaceConflict("The saved file changed. Reopen it and review a new selection.")
        model = await ollama.select_local_model(settings["model"], settings["num_ctx"])
        budget = max(0, (model.context - 1000) * 2)
        if len(selected.encode("utf-8")) + len(request.instructions.encode("utf-8")) > budget:
            raise ValueError("The selection exceeds the local model's context budget.")
        remaining = min(_CONTEXT_MARGIN, max(0, (budget - len(selected.encode("utf-8"))) // 4))
        before = request.content[max(0, first - remaining):first]
        after = request.content[last:last + remaining]
        prompt = [
            {"role": "system", "content": system_identity() + "\n\nRewrite only the selected text. "
             "Return JSON with a replacement string. Preserve its indentation and expected file format. "
             "An empty replacement is valid when deletion was requested. " + UNTRUSTED_RULE},
            {"role": "user", "content": f"Rewrite request:\n{redactor.text(request.instructions)}\n\n"
             f"Preceding context:\n{quarantine(redactor.text(before))}\n\n"
             f"Selected text to replace:\n{quarantine(selected)}\n\n"
             f"Following context:\n{quarantine(redactor.text(after))}"},
        ]
        payload = ollama.chat_payload(model.model, prompt, {**settings, "num_ctx": model.context}, stream=False,
                                      schema=_Replacement.model_json_schema())
        try:
            response = await ollama.request("POST", "/api/chat", payload)
            if response.get("done_reason") == "length":
                raise ValueError("Replacement exceeded the generation limit.")
            replacement = _Replacement.model_validate_json(response["message"]["content"]).replacement
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise OllamaError("The local model did not return a usable replacement.") from exc
        if cancellation.cancelled:
            raise WorkspaceConflict("The selection preview was stopped.")
        replacement = redactor.text(_lf(replacement))
        content = request.content[:first] + replacement + request.content[last:]
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError("The proposed replacement exceeds the workspace file size limit.")
        identifier = None
        if request.path is not None and raw_source is not None:
            updated = _splice_file(raw_source, request.content, first, last, replacement)
            identifier = self._remember(request.path, raw_source, updated, content)
        return {"id": identifier, "original": selected, "replacement": replacement,
                "diff": _preview_diff(selected, replacement), "content": content}

    def _remember(self, path, raw_source, updated, content):
        now = monotonic()
        identifier = uuid4().hex
        with self._lock:
            self.pending = {key: entry for key, entry in self.pending.items() if entry.expires > now}
            while len(self.pending) >= _MAX_TICKETS:
                del self.pending[next(iter(self.pending))]
            self.pending[identifier] = _Ticket(now + _TICKET_LIFETIME, path, raw_source, updated, content)
        return identifier

    def apply(self, identifier):
        with self._lock:
            ticket = self.pending.pop(identifier, None)
        if ticket is None or ticket.expires <= monotonic():
            raise WorkspaceConflict("This selection preview expired. Review a fresh preview before accepting.")
        self.workspace.write(ticket.path, ticket.next_file, expected_content=ticket.original_file, preserve_bom=True)
        return {"path": ticket.path, "content": ticket.editor_content}
