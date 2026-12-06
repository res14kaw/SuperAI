"""Local activation signal shared by the native shell and the developer launcher."""

from __future__ import annotations

import ctypes as ct
import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes as wt

from local_state import PROJECT_DIR
from windows_backend import _kernel, wait


def _event_name() -> str:
    installation = hashlib.sha256(os.fsencode(str(PROJECT_DIR).casefold())).hexdigest()[:16]
    return f"Local\\SuperAI-Native-Show-{installation}"


def _close(handle: int) -> None:
    _kernel("CloseHandle", wt.BOOL, wt.HANDLE)(handle)


def signal_existing_native() -> bool:
    if os.name != "nt":
        return False
    handle = _kernel("OpenEventW", wt.HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)(
        0x0002, False, _event_name(),  # EVENT_MODIFY_STATE
    )
    if not handle:
        return False
    try:
        return bool(_kernel("SetEvent", wt.BOOL, wt.HANDLE)(handle))
    finally:
        _close(handle)


@contextmanager
def activation_event() -> Iterator[int]:
    handle = _kernel("CreateEventW", wt.HANDLE, ct.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)(
        None, False, False, _event_name(),
    )
    if not handle:
        raise ct.WinError(ct.get_last_error())
    try:
        yield handle
    finally:
        _close(handle)


def activation_requested(handle: int, timeout_ms: int) -> bool:
    return wait(handle, timeout_ms)
