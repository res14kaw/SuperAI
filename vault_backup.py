"""Atomic, local-only rolling snapshots of SuperAI's Windows vault."""

from __future__ import annotations

import ctypes as ct
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from ctypes import wintypes as wt
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from typing import TypedDict
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from connections_hub import ConnectionError, ConnectionsHub
from local_state import PROJECT_DIR
from windows_backend import _kernel, _native

BACKUP_DIR = Path(r"C:\SuperAI_Backups")
_KEEP = 5
_DATABASE = "superai.db"
_CONNECTIONS = "connections.enc"
_VAULT_KEY = ".superai_secret.key"
_MCP = "mcp_servers.json"
_ARCHIVE_NAME = re.compile(r"superai-vault-\d{8}T\d{12}Z-[0-9a-f]{12}\.zip")
_LOCAL_LOCK = Lock()


class VaultBackupError(ValueError):
    """The app could not create a safe rolling vault snapshot."""


class VaultBackupReceipt(TypedDict):
    """Non-sensitive backup status for the application."""

    filename: str
    directory: str
    created_at: str
    retained: int
    omitted: list[str]
    prune_warning: str | None


class _SecurityAttributes(ct.Structure):
    _fields_ = [
        ("length", wt.DWORD),
        ("descriptor", ct.c_void_p),
        ("inherit", wt.BOOL),
    ]


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _regular_file(path: Path, *, optional: bool = False) -> bool:
    try:
        details = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise
    if _is_reparse(details) or not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise VaultBackupError("The vault backup encountered a linked or unsupported file.")
    return True


def _current_sid() -> str:
    process = _kernel("GetCurrentProcess", wt.HANDLE)()
    open_token = _native("advapi32", "OpenProcessToken", wt.BOOL, wt.HANDLE, wt.DWORD, ct.POINTER(wt.HANDLE))
    token = wt.HANDLE()
    if not open_token(process, 0x0008, ct.byref(token)):  # TOKEN_QUERY
        raise ct.WinError(ct.get_last_error())
    try:
        query = _native("advapi32", "GetTokenInformation", wt.BOOL, wt.HANDLE, ct.c_int,
                        ct.c_void_p, wt.DWORD, ct.POINTER(wt.DWORD))
        size = wt.DWORD()
        query(token, 1, None, 0, ct.byref(size))  # TokenUser
        if not size.value:
            raise ct.WinError(ct.get_last_error())
        buffer = ct.create_string_buffer(size.value)
        if not query(token, 1, buffer, size.value, ct.byref(size)):
            raise ct.WinError(ct.get_last_error())
        sid = ct.cast(buffer, ct.POINTER(ct.c_void_p)).contents.value
        to_string = _native("advapi32", "ConvertSidToStringSidW", wt.BOOL, ct.c_void_p, ct.POINTER(wt.LPWSTR))
        text = wt.LPWSTR()
        if not to_string(sid, ct.byref(text)):
            raise ct.WinError(ct.get_last_error())
        try:
            if not text.value:
                raise VaultBackupError("Could not identify the signed-in Windows user.")
            return text.value
        finally:
            _kernel("LocalFree", wt.HLOCAL, wt.HLOCAL)(ct.cast(text, ct.c_void_p))
    finally:
        _kernel("CloseHandle", wt.BOOL, wt.HANDLE)(token)


def _windows_directory(path: Path) -> None:
    """Create the folder with a protected DACL, or verify its existing DACL."""
    sid = _current_sid()
    flags = 0x0001 | 0x0004  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    expected = f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    free = _kernel("LocalFree", wt.HLOCAL, wt.HLOCAL)
    parse = _native("advapi32", "ConvertStringSecurityDescriptorToSecurityDescriptorW", wt.BOOL,
                    wt.LPCWSTR, wt.DWORD, ct.POINTER(ct.c_void_p), ct.POINTER(wt.DWORD))
    descriptor = ct.c_void_p()
    if not parse(expected, 1, ct.byref(descriptor), None):
        raise ct.WinError(ct.get_last_error())
    try:
        security = _SecurityAttributes(ct.sizeof(_SecurityAttributes), descriptor.value, False)
        create = _kernel("CreateDirectoryW", wt.BOOL, wt.LPCWSTR, ct.POINTER(_SecurityAttributes))
        if not create(str(path), ct.byref(security)):
            code = ct.get_last_error()
            if code != 183:  # ERROR_ALREADY_EXISTS
                raise ct.WinError(code)
    finally:
        free(descriptor)
    info = path.lstat()
    if _is_reparse(info) or not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
        raise VaultBackupError("The vault backup directory cannot be a linked path.")

    get_security = _native("advapi32", "GetNamedSecurityInfoW", wt.DWORD, wt.LPWSTR, ct.c_int, wt.DWORD,
                           ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.POINTER(ct.c_void_p))
    descriptor = ct.c_void_p()
    code = get_security(str(path), 1, flags, None, None, None, None, ct.byref(descriptor))  # SE_FILE_OBJECT
    if code:
        raise ct.WinError(code)
    try:
        stringify = _native("advapi32", "ConvertSecurityDescriptorToStringSecurityDescriptorW", wt.BOOL,
                            ct.c_void_p, wt.DWORD, wt.DWORD, ct.POINTER(wt.LPWSTR), ct.POINTER(wt.DWORD))
        text = wt.LPWSTR()
        if not stringify(descriptor, 1, flags, ct.byref(text), None):
            raise ct.WinError(ct.get_last_error())
        try:
            actual = text.value or ""
            header, _, rules = actual.partition("(")
            allowed_headers = {f"O:{sid}D:P", f"O:{sid}D:PAI", f"O:{sid}D:PAR", f"O:{sid}D:PARAI"}
            expected_rules = {f"A;OICI;FA;;;{principal})" for principal in (sid, "SY", "BA")}
            if header not in allowed_headers or set(rules.split("(")) != expected_rules:
                raise VaultBackupError("The vault backup directory does not have SuperAI's private Windows permissions.")
        finally:
            free(ct.cast(text, ct.c_void_p))
    finally:
        free(descriptor)


def _prepare_directory(path: Path) -> None:
    if path.parent.resolve() != path.parent:
        raise VaultBackupError("The vault backup directory cannot be inside a linked path.")
    if os.name == "nt":
        _windows_directory(path)
        return
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (_is_reparse(info) or not stat.S_ISDIR(info.st_mode) or path.resolve() != path
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise VaultBackupError("The vault backup directory must be private to the current user.")


@contextmanager
def _rotation_lock(directory: Path) -> Iterator[None]:
    if os.name != "nt":
        with _LOCAL_LOCK:
            yield
        return
    import msvcrt

    lock_path = directory / ".vault-backup.lock"
    _regular_file(lock_path, optional=True)
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _snapshot_database(source: Path, target: Path) -> None:
    _regular_file(source)
    for suffix in ("-wal", "-shm"):
        _regular_file(source.with_name(source.name + suffix), optional=True)

    deadline = monotonic() + 15

    def bounded_backup(_status: int, _remaining: int, _total: int) -> None:
        if monotonic() > deadline:
            raise VaultBackupError("The database was busy for too long to take a consistent vault backup.")

    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as live,
        closing(sqlite3.connect(target, timeout=5)) as snapshot,
    ):
        live.execute("PRAGMA query_only=ON")
        live.backup(snapshot, pages=256, progress=bounded_backup, sleep=0.05)
        if snapshot.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise VaultBackupError("The vault snapshot could not be made independent of the live SQLite journal.")
        if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise VaultBackupError("The SQLite vault snapshot could not be verified.")


def _archives(directory: Path) -> list[Path]:
    archives = [path for path in directory.iterdir() if _ARCHIVE_NAME.fullmatch(path.name)]
    for archive in archives:
        _regular_file(archive)
    return sorted(archives, reverse=True)


def _publish(state_dir: Path, config_path: Path, directory: Path, path: Path) -> list[str]:
    with TemporaryDirectory(prefix=".superai-vault-", dir=directory) as name:
        staging = Path(name).resolve()
        if staging.parent != directory:
            raise VaultBackupError("The vault staging path is outside the protected backup directory.")
        database = staging / _DATABASE
        pending = staging / path.name
        _regular_file(config_path)
        _regular_file(state_dir / ".connections.lock", optional=True)
        with ConnectionsHub(state_dir).backup_lock():
            sources = {name: state_dir / name for name in (_CONNECTIONS, _VAULT_KEY)}
            present = {name: source for name, source in sources.items() if _regular_file(source, optional=True)}
            if _CONNECTIONS in present and _VAULT_KEY not in present:
                raise VaultBackupError("The Connections vault key is missing, so the vault cannot be backed up safely.")
            _snapshot_database(state_dir / _DATABASE, database)
            with pending.open("xb") as stream:
                with ZipFile(stream, "w", compression=ZIP_DEFLATED, compresslevel=4) as archive:
                    for member, source in {_DATABASE: database, _MCP: config_path, **present}.items():
                        archive.write(source, member)
                stream.flush()
                os.fsync(stream.fileno())
        with ZipFile(pending) as archive:
            if archive.testzip() is not None:
                raise VaultBackupError("The vault ZIP could not be verified.")
        pending.replace(path)
        return [name for name in sources if name not in present]


def create_vault_backup(
    state_dir: Path, *, config_path: Path | None = None, backup_dir: Path | None = None,
) -> VaultBackupReceipt:
    """Take a consistent machine-local snapshot and keep the five newest ZIPs."""
    state = state_dir.absolute()
    directory = (backup_dir if backup_dir is not None else BACKUP_DIR).absolute()
    config = (config_path if config_path is not None else PROJECT_DIR / _MCP).absolute()
    if (directory == state or directory.is_relative_to(state) or state.is_relative_to(directory)
            or state.resolve() != state):
        raise VaultBackupError("The vault backup directory must be separate from the SuperAI installation.")
    try:
        _prepare_directory(directory)
        with _rotation_lock(directory):
            _archives(directory)
            created = datetime.now(UTC)
            path = directory / f"superai-vault-{created:%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:12]}.zip"
            omitted = _publish(state, config, directory, path)
            archives = [path, *(item for item in _archives(directory) if item != path)]
            failures = 0
            for old in archives[_KEEP:]:
                try:
                    old.unlink()
                except OSError:
                    failures += 1
            return {
                "filename": path.name,
                "directory": str(directory),
                "created_at": created.isoformat(),
                "retained": min(len(archives), _KEEP) + failures,
                "omitted": omitted,
                "prune_warning": "Some older vault copies were in use and will be pruned on the next backup." if failures else None,
            }
    except (OSError, sqlite3.Error, ConnectionError, BadZipFile) as exc:
        raise VaultBackupError("SuperAI could not create a verified local vault backup.") from exc
