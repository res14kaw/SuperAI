"""File access and isolated script execution for the SuperAI workspace."""

from __future__ import annotations

import codecs
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import os
import re
import stat
import tempfile
import threading
from pathlib import Path
import zipfile


class WorkspaceError(ValueError):
    """A workspace request could not be performed."""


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
MAX_VISIBLE_FILES = 500
MAX_WORKSPACE_ENTRIES = 5000
MAX_EXPORT_BYTES = 64 * 1024 * 1024
RUNNABLE_EXTENSIONS = {".py", ".bat", ".cmd"}
_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])$", re.I)
_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')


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


class Workspace:
    def __init__(self, root: str | Path):
        requested = Path(root).absolute()
        _validate_node(requested)
        requested.mkdir(parents=True, exist_ok=True)
        self.root = requested.resolve(strict=True)
        self._lock = threading.RLock()
        self._execution_lock = threading.Lock()
        self._executions: dict[ExecutionCancellation, int] = {}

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

    def write(self, path: str | Path, content: str) -> None:
        if not isinstance(content, str):
            raise WorkspaceError("Workspace content must be UTF-8 text.")
        try:
            data = content.encode("utf-8")
        except UnicodeError as exc:
            raise WorkspaceError("Workspace content must be valid UTF-8 text.") from exc
        if len(data) > MAX_FILE_BYTES:
            raise WorkspaceError("This file exceeds the 2 MiB text limit.")
        with self._lock:
            temporary = None
            try:
                target = self._path(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".superai-", delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(data)
                temporary.replace(target)
            except OSError as exc:
                raise WorkspaceError(f"Unable to write the workspace file: {exc.strerror}.") from exc
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def delete(self, path: str | Path) -> None:
        with self._lock:
            try:
                self._path(path).unlink()
            except OSError as exc:
                raise WorkspaceError(f"Unable to delete the workspace file: {exc.strerror}.") from exc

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
                        "modified": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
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

    def write_and_run(self, path: str | Path, content: str, *, cancellation: ExecutionCancellation | None = None) -> dict:
        """Write and run an artifact atomically with respect to workspace requests."""
        if os.name != "nt":
            raise SandboxUnavailable("Script execution requires the Windows AppContainer sandbox.")
        with self._track_execution(cancellation) as execution, self._lock:
            if execution.cancelled:
                return cancelled_execution()
            self.write(path, content)
            return self._run_locked(path, (), 30, None, execution)
