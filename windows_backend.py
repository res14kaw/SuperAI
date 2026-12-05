"""Verify and manage a SuperAI backend using Windows kernel identities."""

from __future__ import annotations

import ctypes as ct
import json
import os
import re
import socket
import struct
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes as wt
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

_IDENTITY_FILE = "server-identity.json"
_STOP_EVENT = re.compile(r"Local\\SuperAI-Stop-[0-9a-f]{32}\Z")
_QUERY = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
_TERMINATE = 0x0001  # PROCESS_TERMINATE
_SYNCHRONIZE = 0x100000
_EVENT_MODIFY_STATE = 0x0002
_WAIT_TIMEOUT = 0x102


@dataclass(frozen=True)
class BackendIdentity:
    pid: int
    creation_time: int
    image: str
    project: str
    build: str
    shutdown_event: str
    debug: bool


class _Tcp4Row(ct.Structure):
    _fields_ = [
        ("state", wt.DWORD), ("local_address", wt.DWORD), ("local_port", wt.DWORD),
        ("remote_address", wt.DWORD), ("remote_port", wt.DWORD), ("pid", wt.DWORD),
    ]


class _Tcp6Row(ct.Structure):
    _fields_ = [
        ("local_address", ct.c_ubyte * 16), ("local_scope", wt.DWORD), ("local_port", wt.DWORD),
        ("remote_address", ct.c_ubyte * 16), ("remote_scope", wt.DWORD), ("remote_port", wt.DWORD),
        ("state", wt.DWORD), ("pid", wt.DWORD),
    ]


def _native(library: str, name: str, result: Any, *arguments: Any) -> Any:
    function = getattr(ct.WinDLL(library, use_last_error=True, winmode=0x800), name)
    function.restype = result
    function.argtypes = arguments
    return function


def _kernel(name: str, result: Any, *arguments: Any) -> Any:
    return _native("kernel32", name, result, *arguments)


def listeners(port: int) -> set[tuple[str, int]]:
    """Return Windows TCP listener address and process ID pairs for a port."""
    query = _native("iphlpapi", "GetExtendedTcpTable", wt.DWORD, ct.c_void_p, ct.POINTER(wt.DWORD),
                    wt.BOOL, wt.ULONG, ct.c_int, wt.ULONG)
    found: set[tuple[str, int]] = set()
    for family, row_type in ((socket.AF_INET, _Tcp4Row), (socket.AF_INET6, _Tcp6Row)):
        size = wt.DWORD()
        buffer: Any = None
        for _ in range(4):
            status = query(buffer, ct.byref(size), False, family, 3, 0)  # TCP_TABLE_OWNER_PID_LISTENER
            if status == 0 and buffer is not None:
                break
            if status != 122:  # ERROR_INSUFFICIENT_BUFFER
                raise ct.WinError(status)
            buffer = ct.create_string_buffer(size.value)
        else:
            raise OSError("The Windows TCP listener table changed during inspection.")
        count = wt.DWORD.from_buffer_copy(buffer).value
        offset = ct.sizeof(wt.DWORD)
        for _ in range(count):
            row = row_type.from_buffer_copy(buffer, offset)
            offset += ct.sizeof(row_type)
            if socket.ntohs(row.local_port & 0xFFFF) == port:
                if isinstance(row, _Tcp4Row):
                    address = socket.inet_ntoa(struct.pack("=I", row.local_address))
                else:
                    address = socket.inet_ntop(socket.AF_INET6, bytes(row.local_address))
                found.add((address, row.pid))
    return found


@contextmanager
def _handle(value: int | None) -> Iterator[int]:
    if not value:
        raise ct.WinError(ct.get_last_error())
    try:
        yield value
    finally:
        _kernel("CloseHandle", wt.BOOL, wt.HANDLE)(value)


def _process(pid: int, access: int) -> int | None:
    return _kernel("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)(access, False, pid)


def _process_identity(handle: int) -> tuple[int, Path]:
    creation, exit_time, kernel, user = (wt.FILETIME() for _ in range(4))
    query_times = _kernel("GetProcessTimes", wt.BOOL, wt.HANDLE, ct.POINTER(wt.FILETIME), ct.POINTER(wt.FILETIME),
                          ct.POINTER(wt.FILETIME), ct.POINTER(wt.FILETIME))
    if not query_times(handle, ct.byref(creation), ct.byref(exit_time), ct.byref(kernel), ct.byref(user)):
        raise ct.WinError(ct.get_last_error())
    creation_time = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    buffer = ct.create_unicode_buffer(32768)
    size = wt.DWORD(len(buffer))
    query_image = _kernel("QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD))
    if not query_image(handle, 0, buffer, ct.byref(size)):
        raise ct.WinError(ct.get_last_error())
    return creation_time, Path(buffer.value).resolve()


def wait(handle: int, milliseconds: int) -> bool:
    result = _kernel("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)(handle, milliseconds)
    if result == 0:
        return True
    if result == _WAIT_TIMEOUT:
        return False
    raise ct.WinError(ct.get_last_error())


@contextmanager
def shutdown_event() -> Iterator[tuple[str, int]]:
    name = f"Local\\SuperAI-Stop-{uuid4().hex}"
    event = _kernel("CreateEventW", wt.HANDLE, ct.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)(None, True, False, name)
    with _handle(event) as handle:
        yield name, handle


def write_identity(state_dir: Path, project: Path, build: str, event: str, debug: bool) -> BackendIdentity:
    pid = os.getpid()
    with _handle(_process(pid, _QUERY)) as handle:
        creation_time, image = _process_identity(handle)
    identity = BackendIdentity(pid, creation_time, str(image), str(project.resolve()), build, event, debug)
    state_dir.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_dir, delete=False) as file:
            temporary = Path(file.name)
            json.dump(asdict(identity), file)
        temporary.replace(state_dir / _IDENTITY_FILE)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return identity


def read_identity(state_dir: Path) -> BackendIdentity | None:
    try:
        with (state_dir / _IDENTITY_FILE).open(encoding="utf-8") as file:
            value = json.loads(file.read(8192))
        if not isinstance(value, dict):
            return None
        identity = BackendIdentity(**value)
        if (type(identity.pid) is not int or identity.pid <= 0 or type(identity.creation_time) is not int
                or not all(isinstance(item, str) for item in (identity.image, identity.project, identity.build, identity.shutdown_event))
                or type(identity.debug) is not bool or not _STOP_EVENT.fullmatch(identity.shutdown_event)):
            return None
        return identity
    except (OSError, ValueError, TypeError):
        return None


def remove_identity(state_dir: Path, identity: BackendIdentity) -> None:
    if read_identity(state_dir) == identity:
        (state_dir / _IDENTITY_FILE).unlink(missing_ok=True)


@dataclass
class VerifiedBackend:
    """A verified listener with an open process handle resistant to PID reuse."""

    identity: BackendIdentity
    handle: int
    port: int

    def _current_listener(self) -> bool:
        return not wait(self.handle, 0) and listeners(self.port) == {("127.0.0.1", self.identity.pid)}

    def request_exit(self, milliseconds: int) -> bool:
        if wait(self.handle, 0):
            return True
        if not self._current_listener():
            return False
        event = _kernel("OpenEventW", wt.HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)(
            _EVENT_MODIFY_STATE, False, self.identity.shutdown_event)
        if not event:
            return False
        with _handle(event) as handle:
            if not _kernel("SetEvent", wt.BOOL, wt.HANDLE)(handle):
                raise ct.WinError(ct.get_last_error())
        return wait(self.handle, milliseconds)

    def terminate_stale(self) -> bool:
        if wait(self.handle, 0):
            return True
        if not self._current_listener():
            return False
        if not _kernel("TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)(self.handle, 1):
            raise ct.WinError(ct.get_last_error())
        return wait(self.handle, 5000)


@contextmanager
def verified_backend(state_dir: Path, project: Path, port: int, allowed_images: set[Path]) -> Iterator[VerifiedBackend]:
    identity = read_identity(state_dir)
    message = f"Port {port} is occupied by a process SuperAI cannot verify and left running."
    if identity is None or Path(identity.project) != project.resolve():
        raise RuntimeError(message)
    if listeners(port) != {("127.0.0.1", identity.pid)}:
        raise RuntimeError(message)
    process = _process(identity.pid, _QUERY | _SYNCHRONIZE | _TERMINATE)
    if not process:
        raise RuntimeError(message)
    with _handle(process) as handle:
        since, image = _process_identity(handle)
        if since != identity.creation_time or image != Path(identity.image) or image not in allowed_images:
            raise RuntimeError(message)
        if wait(handle, 0) or listeners(port) != {("127.0.0.1", identity.pid)}:
            raise RuntimeError(message)
        yield VerifiedBackend(identity, handle, port)
