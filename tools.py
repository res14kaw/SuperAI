"""File access and isolated script execution for the SuperAI workspace."""

from __future__ import annotations

import codecs
import difflib
import os
import re
import stat
import struct
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4


class WorkspaceError(ValueError):
    """A workspace request could not be performed."""


class WorkspaceConflict(WorkspaceError):
    """The file or its edit history changed after review."""


class SandboxUnavailable(WorkspaceError):
    """Windows could not establish the required isolation."""


class ExecutionCancellation:
    """Cancellation can be requested before launch or while a native job runs."""

    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks = set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> bool:
        with self._lock:
            if self.cancelled:
                return False
            self._event.set()
            for callback in self._callbacks:
                callback()
            return True

    @contextmanager
    def stop_with(self, callback):
        with self._lock:
            self._callbacks.add(callback)
            if self.cancelled:
                callback()
        try:
            yield
        finally:
            with self._lock:
                self._callbacks.discard(callback)


def cancelled_execution() -> dict:
    return {"stdout": "", "stderr": "", "exit_code": 1223, "timed_out": False,
            "truncated": False, "cancelled": True}


MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_CAPTURE_BYTES = 10 * 1024 * 1024
MAX_VISIBLE_FILES = 500
MAX_WORKSPACE_ENTRIES = 5000
MAX_EXPORT_BYTES = 64 * 1024 * 1024
MAX_EDIT_ENTRIES = 24
MAX_EDIT_BYTES = 16 * 1024 * 1024
MAX_DIFF_INPUT_BYTES = 512 * 1024
MAX_DIFF_OUTPUT_BYTES = 80 * 1024
MAX_DIFF_LINES = 4000
RUNNABLE_EXTENSIONS = {".py", ".bat", ".cmd"}
_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])$", re.IGNORECASE)
_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')
_CAPTURE_PATH = re.compile(r"captures/[A-Za-z0-9_-]{1,100}\.png")
_PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def is_capture_path(path: str) -> bool:
    return _CAPTURE_PATH.fullmatch(path) is not None


def _valid_capture(data: bytes) -> bool:
    if not (24 <= len(data) <= MAX_CAPTURE_BYTES and data.startswith(_PNG_HEADER)):
        return False
    width, height = struct.unpack(">II", data[16:24])
    return 1 <= width <= 4096 and 1 <= height <= 4096 and width * height <= 12_000_000


def _validate_node(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    # Name-surrogate reparse points redirect path resolution. Cloud placeholders
    # are also excluded from workspace content to keep code handling offline.
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise WorkspaceError("Workspace links, junctions and reparse points are blocked.")
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise WorkspaceError("Workspace files must be ordinary files with one hard link.")
    return info


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True, slots=True)
class _FileSnapshot:
    identity: tuple[int, int, int, int, int] | None
    raw: bytes | None

    @property
    def complete(self) -> bool:
        return self.identity is None or self.raw is not None


_MISSING = _FileSnapshot(None, None)


@dataclass(frozen=True, slots=True)
class _WorkspaceEdit:
    edit_id: str
    path: str
    operation: str
    before: _FileSnapshot
    after: _FileSnapshot

    @property
    def size(self) -> int:
        return len(self.before.raw or b"") + len(self.after.raw or b"")


def _display_text(raw: bytes) -> str | None:
    if b"\0" in raw:
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError:
        return None


def _edit_diff(path: str, before: bytes | None, after: bytes | None) -> dict:
    if len(before or b"") + len(after or b"") > MAX_DIFF_INPUT_BYTES:
        return {"diff": "", "limited": True}
    original = _display_text(before or b"")
    revised = _display_text(after or b"")
    if original is None or revised is None:
        return {"diff": "", "limited": True}
    old_lines = original.splitlines(keepends=True)
    new_lines = revised.splitlines(keepends=True)
    if len(old_lines) + len(new_lines) > MAX_DIFF_LINES:
        return {"diff": "", "limited": True}
    old_name = f"before/{path}" if before is not None else "/dev/null"
    new_name = f"after/{path}" if after is not None else "/dev/null"
    parts = []
    size = 0
    for line in difflib.unified_diff(old_lines, new_lines, old_name, new_name):
        if not line.endswith(("\n", "\r")):
            line += "\n\\ No newline at end of file\n"
        size += len(line.encode("utf-8"))
        if size > MAX_DIFF_OUTPUT_BYTES:
            return {"diff": "", "limited": True}
        parts.append(line)
    return {"diff": "".join(parts), "limited": False}


class Workspace:
    def __init__(self, root: str | Path):
        requested = Path(root).absolute()
        _validate_node(requested)
        requested.mkdir(parents=True, exist_ok=True)
        self.root = requested.resolve(strict=True)
        self._lock = threading.RLock()
        self._execution_lock = threading.Lock()
        self._executions: dict[ExecutionCancellation, int] = {}
        self._edits: dict[str, _WorkspaceEdit] = {}

    def _path(self, requested: str | Path) -> Path:
        if not isinstance(requested, (str, Path)):
            raise WorkspaceError("A workspace file path is required.")
        raw = os.fspath(requested)
        pieces = raw.replace("\\", "/").split("/")
        if not raw or ".." in pieces or "\0" in raw or raw.startswith(("\\\\", "//")):
            raise WorkspaceError("Path must remain inside the workspace.")
        path = Path(raw)
        if path.is_absolute():
            try:
                path = path.relative_to(self.root)
            except ValueError as exc:
                raise WorkspaceError("Path must remain inside the workspace.") from exc
        if path.anchor or not path.parts:
            raise WorkspaceError("A workspace file path is required.")
        current = self.root
        _validate_node(current)
        for part in path.parts:
            if _INVALID.search(part) or part.endswith((" ", ".")) or _RESERVED.fullmatch(part.split(".", 1)[0]):
                raise WorkspaceError("The workspace path contains a reserved filename or character.")
            current /= part
            _validate_node(current)
        if not Path(os.path.realpath(current)).is_relative_to(self.root):
            raise WorkspaceError("Path must remain inside the workspace.")
        return current

    def read(self, path: str | Path) -> str:
        with self._lock:
            try:
                with self._open_file(path) as (_, stream):
                    content = stream.read(MAX_FILE_BYTES + 1)
                if len(content) > MAX_FILE_BYTES:
                    raise WorkspaceError("This file exceeds the 2 MiB text limit.")
                return content.decode("utf-8-sig")
            except (OSError, UnicodeError) as exc:
                raise WorkspaceError(f"Unable to read the workspace file: {exc.strerror if isinstance(exc, OSError) else 'expected UTF-8 text'}.") from exc

    def write_capture(self, data: bytes, *, filename: str | None = None) -> str:
        if not _valid_capture(data):
            raise WorkspaceError("The capture did not produce a supported PNG image.")
        label = "capture" if filename is None else filename.removesuffix(".png")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", label):
            raise WorkspaceError("Use a short capture name with letters, digits, hyphens or underscores.")
        path = f"captures/{label}-{uuid4().hex}.png"
        with self._lock:
            self._write_bytes(self._path(path), data, _MISSING)
        return path

    def read_capture(self, path: str) -> bytes:
        if not is_capture_path(path):
            raise WorkspaceError("Choose a workspace PNG capture.")
        with self._lock, self._open_file(path) as (_, stream):
            data = stream.read(MAX_CAPTURE_BYTES + 1)
        if not _valid_capture(data):
            raise WorkspaceError("The capture did not produce a supported PNG image.")
        return data

    @contextmanager
    def _open_file(self, requested: str | Path):
        path = self._path(requested)
        before = _validate_node(path)
        if before is None or not stat.S_ISREG(before.st_mode):
            raise WorkspaceError("Choose an existing workspace file.")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            after = _validate_node(self._path(path))
            if after is None or opened.st_nlink != 1 or not os.path.samestat(before, opened) or not os.path.samestat(after, opened):
                raise WorkspaceError("The workspace file changed while it was being opened.")
            yield opened, stream

    @staticmethod
    def _encode_text(content: str) -> bytes:
        if not isinstance(content, str):
            raise WorkspaceError("Workspace content must be UTF-8 text.")
        try:
            data = content.encode("utf-8")
        except UnicodeError as exc:
            raise WorkspaceError("Workspace content must be valid UTF-8 text.") from exc
        if len(data) > MAX_FILE_BYTES:
            raise WorkspaceError("This file exceeds the 2 MiB text limit.")
        return data

    def _snapshot(self, path: Path) -> _FileSnapshot:
        info = _validate_node(path)
        if info is None:
            return _MISSING
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceError("Choose a workspace file rather than a folder.")
        identity = _file_identity(info)
        if info.st_size > MAX_FILE_BYTES:
            return _FileSnapshot(identity, None)
        try:
            with self._open_file(path) as (opened, stream):
                data = stream.read(MAX_FILE_BYTES + 1)
        except OSError:
            return _FileSnapshot(identity, None)
        current = _validate_node(self._path(path))
        if current is None or not os.path.samestat(opened, current) or identity != _file_identity(current):
            raise WorkspaceConflict("The workspace file changed while being checked.")
        return _FileSnapshot(_file_identity(current), data if len(data) <= MAX_FILE_BYTES else None)

    def _expect_current(self, target: Path, expected: _FileSnapshot) -> None:
        if self._snapshot(self._path(target)) != expected:
            raise WorkspaceConflict("The workspace file changed. Review its current contents before trying again.")

    def _write_bytes(self, target: Path, data: bytes, expected: _FileSnapshot) -> _FileSnapshot:
        temporary = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            self._path(target)
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".superai-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            self._expect_current(target, expected)
            if expected.identity is None:
                try:
                    if os.name == "nt":
                        temporary.rename(target)
                    else:
                        os.link(temporary, target)
                        temporary.unlink()
                except FileExistsError as exc:
                    raise WorkspaceConflict("A workspace file appeared at this path. Review it before trying again.") from exc
            else:
                temporary.replace(target)
        except OSError as exc:
            raise WorkspaceError(f"Unable to write the workspace file: {exc.strerror}.") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        info = _validate_node(self._path(target))
        if info is None:
            raise WorkspaceConflict("The workspace file changed immediately after saving.")
        return _FileSnapshot(_file_identity(info), data)

    def _remember_edit(self, target: Path, operation: str, before: _FileSnapshot, after: _FileSnapshot) -> None:
        key = os.path.normcase(str(target))
        self._edits.pop(key, None)
        self._edits[key] = _WorkspaceEdit(uuid4().hex, target.relative_to(self.root).as_posix(), operation, before, after)
        while len(self._edits) > MAX_EDIT_ENTRIES or sum(item.size for item in self._edits.values()) > MAX_EDIT_BYTES:
            del self._edits[next(iter(self._edits))]

    def write(self, path: str | Path, content: str, *, expected_content: str | None = None,
              preserve_bom: bool = False, expect_missing: bool = False) -> None:
        data = self._encode_text(content)
        with self._lock:
            target = self._path(path)
            before = self._snapshot(target)
            if expect_missing and before.identity is not None:
                raise WorkspaceConflict("A workspace file appeared at this path. Review it before trying again.")
            if expected_content is not None and (before.raw is None or _display_text(before.raw) != expected_content):
                raise WorkspaceConflict("The workspace file changed. Reopen it before saving your edits.")
            if preserve_bom and before.raw is not None and before.raw.startswith(codecs.BOM_UTF8):
                data = codecs.BOM_UTF8 + data
                if len(data) > MAX_FILE_BYTES:
                    raise WorkspaceError("The replacement exceeds the 2 MiB workspace file limit.")
            if before.raw == data:
                return
            after = self._write_bytes(target, data, before)
            self._remember_edit(target, "create" if before.identity is None else "write", before, after)

    def review_text_edit(self, path: str | Path, content: str) -> tuple[str | None, dict]:
        """Return a diff and its exact text base for an approval-bound edit."""
        proposed = self._encode_text(content)
        with self._lock:
            target = self._path(path)
            before = self._snapshot(target)
        if before.identity is None:
            base = None
        else:
            base = _display_text(before.raw) if before.raw is not None else None
            if base is None:
                raise WorkspaceError("This edit requires a readable UTF-8 workspace file.")
        return base, _edit_diff(target.relative_to(self.root).as_posix(), before.raw, proposed)

    def delete(self, path: str | Path) -> None:
        with self._lock:
            try:
                target = self._path(path)
                before = self._snapshot(target)
                if before.identity is None:
                    raise WorkspaceError("Choose an existing workspace file.")
                self._expect_current(target, before)
                target.unlink()
                self._remember_edit(target, "delete", before, _MISSING)
            except OSError as exc:
                raise WorkspaceError(f"Unable to delete the workspace file: {exc.strerror}.") from exc

    def apply_reviewed_edits(self, edits: dict[str, tuple[str, str]]) -> list[str]:
        """Apply a reviewed batch of changes to existing files."""
        with self._lock:
            pending: dict[Path, tuple[_FileSnapshot, bytes]] = {}
            for path, (original, revised) in edits.items():
                target = self._path(path)
                before = self._snapshot(target)
                if before.raw is None or _display_text(before.raw) != original:
                    raise WorkspaceConflict("A workspace file changed. Generate a new preview before applying.")
                encoded = self._encode_text(revised)
                if before.raw.startswith(codecs.BOM_UTF8):
                    encoded = self._encode_text("\ufeff" + revised)
                if encoded != before.raw:
                    pending[target] = (before, encoded)

            completed: dict[Path, tuple[_FileSnapshot, _FileSnapshot]] = {}
            try:
                for target, (before, encoded) in pending.items():
                    completed[target] = (before, self._write_bytes(target, encoded, before))
            except (OSError, WorkspaceError):
                failed = False
                for target, (before, after) in reversed(completed.items()):
                    try:
                        if before.raw is not None:
                            self._write_bytes(target, before.raw, after)
                    except (OSError, WorkspaceError):
                        failed = True
                if failed:
                    raise WorkspaceConflict("A concurrent file change prevented a full rollback. Review the workspace files.") from None
                raise
            for target, (before, after) in completed.items():
                self._remember_edit(target, "write", before, after)
            return [path.relative_to(self.root).as_posix() for path in completed]

    def last_edit(self, path: str | Path | None = None) -> dict | None:
        """Return the most recent in-session edit for a file or the workspace."""
        with self._lock:
            if path is None:
                edit = next(reversed(self._edits.values()), None)
            else:
                edit = self._edits.get(os.path.normcase(str(self._path(path))))
            if edit is None:
                return None
            try:
                unchanged = self._snapshot(self._path(edit.path)) == edit.after
            except (WorkspaceError, OSError):
                unchanged = False
        can_undo = unchanged and edit.before.complete
        reason = "" if can_undo else ("The current file differs from the recorded edit." if not unchanged
                                     else "The previous file was unavailable or too large to retain.")
        difference = (_edit_diff(edit.path, edit.before.raw, edit.after.raw) if edit.before.complete and edit.after.complete
                      else {"diff": "", "limited": True})
        return {"edit_id": edit.edit_id, "path": edit.path, "operation": edit.operation,
                "can_undo": can_undo, "reason": reason, **difference}

    def preview_edit(self, path: str | Path, content: str) -> dict:
        proposed = self._encode_text(content)
        with self._lock:
            target = self._path(path)
            before = self._snapshot(target)
        if not before.complete:
            return {"diff": "", "limited": True}
        return _edit_diff(target.relative_to(self.root).as_posix(), before.raw, proposed)

    def undo(self, path: str | Path, edit_id: str) -> dict:
        """Restore the exact previous bytes only if the reviewed edit is current."""
        with self._lock:
            target = self._path(path)
            key = os.path.normcase(str(target))
            edit = self._edits.get(key)
            if edit is None or edit.edit_id != edit_id:
                raise WorkspaceConflict("This edit is no longer current. Review the latest changes before undoing.")
            if not edit.before.complete:
                raise WorkspaceError("The previous file was unavailable or too large to restore.")
            if edit.before.raw is None:
                try:
                    self._expect_current(target, edit.after)
                    target.unlink()
                except OSError as exc:
                    raise WorkspaceError(f"Unable to undo the workspace edit: {exc.strerror}.") from exc
            else:
                self._write_bytes(target, edit.before.raw, edit.after)
            del self._edits[key]
            return {"path": edit.path, "exists": edit.before.identity is not None,
                    "content": _display_text(edit.before.raw) if edit.before.raw is not None else None}

    def list(self) -> list[str]:
        with self._lock:
            try:
                return self._walk(strict=False)
            except OSError as exc:
                raise WorkspaceError(f"Unable to list workspace files: {exc.strerror}.") from exc

    def metadata(self) -> list[dict]:
        """Describe regular files for the editor without loading their bodies."""
        files = []
        with self._lock:
            for path in self.list():
                try:
                    with self._open_file(path) as (info, stream):
                        sample = stream.read(4096) if info.st_size <= MAX_FILE_BYTES else b""
                    text = info.st_size <= MAX_FILE_BYTES and b"\0" not in sample
                    if text:
                        try:
                            codecs.getincrementaldecoder("utf-8-sig")().decode(sample, final=len(sample) >= info.st_size)
                        except UnicodeError:
                            text = False
                    files.append({
                        "path": path,
                        "size": info.st_size,
                        "modified": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(),
                        "text": text,
                        "runnable": text and Path(path).suffix.casefold() in RUNNABLE_EXTENSIONS,
                    })
                except (OSError, WorkspaceError):
                    continue
        return files

    def export_zip(self, paths: list[str] | None = None) -> bytes:
        """Archive the complete workspace or the requested regular files."""
        if paths is not None and (not isinstance(paths, list) or len(paths) > MAX_WORKSPACE_ENTRIES):
            raise WorkspaceError("Select up to 5,000 workspace files.")
        archive = BytesIO()
        total = 0
        with self._lock:
            try:
                members = self._walk(strict=True, limit=None) if paths is None else paths
                seen = set()
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=4) as package:
                    for requested in members:
                        source = self._path(requested)
                        relative = source.relative_to(self.root).as_posix()
                        key = os.path.normcase(str(source))
                        if key in seen:
                            continue
                        seen.add(key)
                        with self._open_file(source) as (info, stream):
                            if total + info.st_size > MAX_EXPORT_BYTES:
                                raise WorkspaceError("The selected workspace files exceed the 64 MiB export limit.")
                            with package.open(relative, "w") as member:
                                while block := stream.read(256 * 1024):
                                    total += len(block)
                                    if total > MAX_EXPORT_BYTES:
                                        raise WorkspaceError("The selected workspace files exceed the 64 MiB export limit.")
                                    member.write(block)
            except OSError as exc:
                raise WorkspaceError(f"Unable to export the workspace: {exc.strerror}.") from exc
        return archive.getvalue()

    def _walk(self, *, strict: bool, limit: int | None = MAX_VISIBLE_FILES) -> list[str]:
        if _validate_node(self.root) is None:
            return []
        files = []
        pending = [self.root]
        visited = 0
        while pending:
            current = pending.pop()
            for entry in current.iterdir():
                visited += 1
                if visited > MAX_WORKSPACE_ENTRIES:
                    if strict:
                        raise WorkspaceError("The workspace has more than 5,000 entries.")
                    return sorted(files)
                try:
                    info = _validate_node(entry)
                except WorkspaceError:
                    if strict:
                        raise
                    continue
                if info is not None and stat.S_ISDIR(info.st_mode):
                    pending.append(entry)
                elif info is not None and (limit is None or len(files) < limit):
                    files.append(entry.relative_to(self.root).as_posix())
        return sorted(files)

    @contextmanager
    def _track_execution(self, cancellation):
        execution = cancellation if cancellation is not None else ExecutionCancellation()
        with self._execution_lock:
            self._executions[execution] = self._executions.get(execution, 0) + 1
        try:
            yield execution
        finally:
            with self._execution_lock:
                self._executions[execution] -= 1
                if not self._executions[execution]:
                    del self._executions[execution]

    def cancel_all(self) -> int:
        """Signal active and queued sandbox runs without waiting for the file lock."""
        with self._execution_lock:
            return sum(count for execution, count in self._executions.items() if execution.cancel())

    def run(self, path: str | Path, args=(), timeout: float = 30, *, expected_content: str | None = None,
            cancellation: ExecutionCancellation | None = None) -> dict:
        if os.name != "nt":
            raise SandboxUnavailable("Script execution requires the Windows AppContainer sandbox.")
        if not isinstance(timeout, (int, float)) or not 1 <= timeout <= 30:
            raise WorkspaceError("Execution timeout must be between 1 and 30 seconds.")
        if not isinstance(args, (list, tuple)) or len(args) > 20 or any(
            not isinstance(arg, str) or len(arg) > 1000 or "\0" in arg for arg in args
        ):
            raise WorkspaceError("Pass up to 20 command arguments of at most 1,000 characters each.")
        with self._track_execution(cancellation) as execution, self._lock:
            return self._run_locked(path, args, timeout, expected_content, execution)

    def _run_locked(self, path, args, timeout, expected_content, execution):
        if execution.cancelled:
            return cancelled_execution()
        try:
            script = self._path(path)
            if script.suffix.casefold() not in RUNNABLE_EXTENSIONS or not script.is_file():
                raise WorkspaceError("Choose an existing .py, .bat or .cmd workspace file.")
            if expected_content is not None and self.read(script) != expected_content:
                raise WorkspaceError("The script changed after it was reviewed. Review its current contents and run it again.")
            self._walk(strict=True)
            from sandbox import run_script

            return run_script(self.root, script, args, timeout, cancellation=execution)
        except OSError as exc:
            if execution.cancelled:
                return cancelled_execution()
            raise SandboxUnavailable(f"Windows could not establish isolated execution: {exc}") from exc

    def write_and_run(self, path: str | Path, content: str, *, expected_content: str | None = None,
                      cancellation: ExecutionCancellation | None = None) -> dict:
        """Write and run an artifact atomically with respect to workspace requests."""
        if os.name != "nt":
            raise SandboxUnavailable("Script execution requires the Windows AppContainer sandbox.")
        with self._track_execution(cancellation) as execution, self._lock:
            if execution.cancelled:
                return cancelled_execution()
            self.write(path, content, expected_content=expected_content)
            return self._run_locked(path, (), 30, None, execution)
