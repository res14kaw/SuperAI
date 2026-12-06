"""Windows global hotkeys for the verified SuperAI desktop window."""

from __future__ import annotations

import ctypes as ct
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager, suppress
from ctypes import wintypes as wt
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from time import monotonic, sleep, time
from urllib.parse import urlsplit
from urllib.request import url2pathname

from local_state import STATE_DIR
from session_auth import SESSION_TTL
from windows_backend import _handle, _kernel, _native, _process, _process_identity

SHORTCUT_HOTKEY = "CTRL+SHIFT+SPACE"
_WM_HOTKEY = 0x0312
_WM_TIMER = 0x0113
_SPACE = 0x20
_MOD_ALT, _MOD_CONTROL, _MOD_SHIFT, _MOD_NOREPEAT = 1, 2, 4, 0x4000
_DEFAULT_ID, _ALT_ID = 1, 2
_ALT_SETTING = "quick-bar-alt-space"
_BINDING = "desktop-window.json"
_HANDOFF = re.compile(r"[0-9a-f]{64}\.html\Z")
_APP_TITLE = frozenset({"SuperAI", "SuperAI - Microsoft Edge", "SuperAI - Google Chrome"})
_LOCKED_TITLE = frozenset({"Open SuperAI", "Open SuperAI - Microsoft Edge", "Open SuperAI - Google Chrome"})


@dataclass(frozen=True, slots=True)
class _Window:
    handle: int
    pid: int
    creation_time: int


@lru_cache(maxsize=64)
def _user(name, result, *arguments):
    return _native("user32", name, result, *arguments)


def browser_executables() -> tuple[Path, ...]:
    roots = [Path(os.environ[name]) for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if name in os.environ]
    files = [root / relative for relative in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe")
             for root in roots]
    return tuple(dict.fromkeys(path.resolve() for path in files if path.is_file()))


def _mutex_name(state_dir: Path) -> str:
    key = hashlib.sha256(os.path.normcase(str(state_dir.resolve())).encode("utf-8")).hexdigest()[:20]
    return f"Local\\SuperAI-QuickBar-{key}"


def is_running(state_dir: Path) -> bool:
    if os.name != "nt":
        return False
    handle = _kernel("OpenMutexW", wt.HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)(0x100000, False, _mutex_name(state_dir))
    if not handle:
        return False
    _kernel("CloseHandle", wt.BOOL, wt.HANDLE)(handle)
    return True


@contextmanager
def _singleton(state_dir: Path):
    handle = _kernel("CreateMutexW", wt.HANDLE, ct.c_void_p, wt.BOOL, wt.LPCWSTR)(None, False, _mutex_name(state_dir))
    previous = ct.get_last_error()
    with _handle(handle):
        yield previous != 183  # ERROR_ALREADY_EXISTS


def configure_alt_space(state_dir: Path, enabled: bool):
    marker = state_dir / _ALT_SETTING
    if enabled:
        marker.touch(exist_ok=True)
    else:
        marker.unlink(missing_ok=True)


class _UnicodeString(ct.Structure):
    _fields_ = [("length", wt.USHORT), ("maximum", wt.USHORT), ("pointer", ct.c_void_p)]


def _process_args(handle: int) -> tuple[str, ...]:
    query = _native("ntdll", "NtQueryInformationProcess", wt.LONG, wt.HANDLE, wt.ULONG, ct.c_void_p,
                    wt.ULONG, ct.POINTER(wt.ULONG))
    size = wt.ULONG()
    query(handle, 60, None, 0, ct.byref(size))  # ProcessCommandLineInformation
    if not ct.sizeof(_UnicodeString) < size.value <= 128 * 1024:
        return ()
    buffer = ct.create_string_buffer(size.value)
    if query(handle, 60, buffer, size, ct.byref(size)) < 0:
        return ()
    text = _UnicodeString.from_buffer_copy(buffer)
    start, end = ct.addressof(buffer), ct.addressof(buffer) + len(buffer)
    if not text.pointer or not start <= text.pointer <= text.pointer + text.length <= end or text.length % 2:
        return ()
    command_line = ct.wstring_at(text.pointer, text.length // 2)
    count = ct.c_int()
    split = _native("shell32", "CommandLineToArgvW", ct.POINTER(wt.LPWSTR), wt.LPCWSTR, ct.POINTER(ct.c_int))
    arguments = split(command_line, ct.byref(count))
    if not arguments:
        return ()
    try:
        return tuple(arguments[index] for index in range(count.value))
    finally:
        _kernel("LocalFree", wt.HLOCAL, wt.HLOCAL)(arguments)


def _owned_command(arguments: tuple[str, ...], state_dir: Path) -> bool:
    profiles = [item.removeprefix("--user-data-dir=") for item in arguments if item.startswith("--user-data-dir=")]
    apps = [item.removeprefix("--app=") for item in arguments if item.startswith("--app=")]
    if len(profiles) != 1 or len(apps) != 1:
        return False
    try:
        if Path(profiles[0]).resolve() != (state_dir / "browser-profile").resolve():
            return False
        handoff = urlsplit(apps[0])
        if handoff.scheme != "file" or handoff.netloc or handoff.query or handoff.fragment:
            return False
        local = Path(url2pathname(handoff.path))
        return bool(_HANDOFF.fullmatch(local.name) and local.parent.resolve() == (state_dir / "launch-auth").resolve())
    except (OSError, ValueError):
        return False


def _window_pid(window: int) -> tuple[int, int]:
    pid = wt.DWORD()
    thread = _user("GetWindowThreadProcessId", wt.DWORD, wt.HWND, ct.POINTER(wt.DWORD))(window, ct.byref(pid))
    return thread, pid.value


def _desktops(state_dir: Path, *, include_locked=False) -> list[_Window]:
    allowed = frozenset(browser_executables())
    titles = _APP_TITLE | _LOCKED_TITLE if include_locked else _APP_TITLE
    found: list[_Window] = []
    callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    visible = _user("IsWindowVisible", wt.BOOL, wt.HWND)
    text = _user("GetWindowTextW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)
    class_name = _user("GetClassNameW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)

    @callback
    def inspect_window(window, _parameter):
        label = ct.create_unicode_buffer(128)
        if not visible(window) or not text(window, label, len(label)) or label.value not in titles:
            return True
        if not class_name(window, label, len(label)) or label.value != "Chrome_WidgetWin_1":
            return True
        _, pid = _window_pid(window)
        with suppress(OSError, ValueError), _handle(_process(pid, 0x1000)) as handle:
            creation, image = _process_identity(handle)
            if image in allowed and _owned_command(_process_args(handle), state_dir):
                found.append(_Window(window, pid, creation))
        return True

    _user("EnumWindows", wt.BOOL, callback, wt.LPARAM)(inspect_window, 0)
    return found


def _same_window(window: _Window) -> bool:
    _, pid = _window_pid(window.handle)
    if pid != window.pid:
        return False
    with suppress(OSError), _handle(_process(pid, 0x1000)) as handle:
        creation, _ = _process_identity(handle)
        return creation == window.creation_time
    return False


def _bound_window(state_dir: Path, server: tuple[int, int]) -> _Window | None:
    try:
        with (state_dir / _BINDING).open(encoding="utf-8") as handle:
            data = json.loads(handle.read(4096))
        if data["server"] != list(server) or not 0 <= time() - data["started"] < SESSION_TTL:
            return None
        window = _Window(**data["window"])
        if any(type(value) is not int or value <= 0 for value in asdict(window).values()):
            return None
        return window
    except (KeyError, OSError, TypeError, ValueError):
        return None


def bind_desktop(state_dir: Path, server: tuple[int, int]) -> bool:
    deadline = monotonic() + 2
    while monotonic() < deadline:
        candidates = _desktops(state_dir)
        if len(candidates) == 1 and _same_window(candidates[0]):
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_dir,
                                             prefix=".superai-desktop-", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"server": server, "started": time(), "window": asdict(candidates[0])}, stream)
            try:
                temporary.replace(state_dir / _BINDING)
            finally:
                temporary.unlink(missing_ok=True)
            return True
        sleep(0.1)
    return False


def close_stale_desktop(state_dir: Path) -> None:
    """Retire only previous SuperAI windows when a new authenticated handoff is required."""
    windows = _desktops(state_dir, include_locked=True)
    if not windows:
        return
    close = _user("PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    for item in windows:
        if _same_window(item):
            close(item.handle, 0x0010, 0, 0)  # WM_CLOSE
    deadline = monotonic() + 3
    while monotonic() < deadline:
        if not _desktops(state_dir, include_locked=True):
            return
        sleep(0.1)
    raise RuntimeError("The previous SuperAI window is still open. Close it before opening a new window.")


def foreground_desktop(state_dir: Path = STATE_DIR, *, server: tuple[int, int] | None = None) -> bool:
    """Activate the verified app-mode window, or acknowledge it if Windows declines focus."""
    if os.name != "nt":
        return False
    bound = _bound_window(state_dir, server) if server is not None else None
    if server is not None and bound is None:
        return False
    foreground = _user("GetForegroundWindow", wt.HWND)()
    for item in _desktops(state_dir):
        if (bound is not None and item != bound) or not _same_window(item):
            continue
        window = item.handle
        if window == foreground:
            return True
        if _user("IsIconic", wt.BOOL, wt.HWND)(window):
            _user("ShowWindowAsync", wt.BOOL, wt.HWND, ct.c_int)(window, 9)  # SW_RESTORE
        focus = _user("SetForegroundWindow", wt.BOOL, wt.HWND)
        if not focus(window):
            thread, _ = _window_pid(foreground) if foreground else (0, 0)
            current = _kernel("GetCurrentThreadId", wt.DWORD)()
            attach = _user("AttachThreadInput", wt.BOOL, wt.DWORD, wt.DWORD, wt.BOOL)
            message = wt.MSG()
            _user("PeekMessageW", wt.BOOL, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)(
                ct.byref(message), None, 0, 0, 0)
            if thread and thread != current and attach(current, thread, True):
                try:
                    _user("BringWindowToTop", wt.BOOL, wt.HWND)(window)
                    focus(window)
                finally:
                    attach(current, thread, False)
        return True
    return False


def listen(state_dir: Path = STATE_DIR):
    """Listen on this desktop session. The Explorer shortcut remains usable on a key conflict."""
    if os.name != "nt":
        raise RuntimeError("SuperAI's quick bar requires Windows.")
    with _singleton(state_dir) as acquired:
        if acquired:
            _message_loop(state_dir)


def _message_loop(state_dir: Path):
    register = _user("RegisterHotKey", wt.BOOL, wt.HWND, ct.c_int, wt.UINT, wt.UINT)
    unregister = _user("UnregisterHotKey", wt.BOOL, wt.HWND, ct.c_int)
    active = set()
    handled_alt = None
    if register(None, _DEFAULT_ID, _MOD_CONTROL | _MOD_SHIFT | _MOD_NOREPEAT, _SPACE):
        active.add(_DEFAULT_ID)
    else:
        print("Ctrl+Shift+Space is owned by another Windows hotkey. The SuperAI shortcut remains available.", flush=True)
    timer = _user("SetTimer", ct.c_size_t, wt.HWND, ct.c_size_t, wt.UINT, ct.c_void_p)(None, 0, 2000, None)
    message = wt.MSG()
    receive = _user("GetMessageW", ct.c_int, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
    try:
        while True:
            alt_enabled = (state_dir / _ALT_SETTING).is_file()
            if alt_enabled != handled_alt:
                handled_alt = alt_enabled
                if _ALT_ID in active and not alt_enabled:
                    unregister(None, _ALT_ID)
                    active.discard(_ALT_ID)
                elif alt_enabled:
                    if register(None, _ALT_ID, _MOD_ALT | _MOD_NOREPEAT, _SPACE):
                        active.add(_ALT_ID)
                    else:
                        print("Alt+Space is already in use by another Windows hotkey.", flush=True)
            if not active and not timer:
                return
            result = receive(ct.byref(message), None, 0, 0)
            if result <= 0:
                break
            if message.message == _WM_HOTKEY and message.wParam in active:
                from launcher import activate_desktop

                try:
                    activate_desktop()
                except (OSError, RuntimeError) as exc:
                    print(str(exc), file=sys.stderr, flush=True)
            elif message.message == _WM_TIMER:
                continue
    finally:
        if timer:
            _user("KillTimer", wt.BOOL, wt.HWND, ct.c_size_t)(None, timer)
        for identifier in active:
            unregister(None, identifier)


if __name__ == "__main__":
    listen()
