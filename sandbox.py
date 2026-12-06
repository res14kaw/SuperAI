"""Run workspace scripts in a capability-free Windows AppContainer and job.

The subprocess receives only its standard streams, its private AppContainer
state, the workspace, and permission to read a dedicated Python runtime.
"""

from __future__ import annotations

import ctypes as ct
import hashlib
import msvcrt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as wt
from pathlib import Path
from time import monotonic
from uuid import uuid4

from tools import cancelled_execution

_kernel = ct.WinDLL("kernel32", use_last_error=True, winmode=0x800)
_userenv = ct.WinDLL("userenv", use_last_error=True, winmode=0x800)
_advapi = ct.WinDLL("advapi32", use_last_error=True, winmode=0x800)
_LPVOID = ct.c_void_p
_SIZE_T = ct.c_size_t
_DWORD_PTR = ct.c_size_t
_DATA_LIMIT = 128 * 1024
_MEMORY_LIMIT = 512 * 1024 * 1024
_BATCH_ARG = re.compile(r"[\w .\\/:=+,-]*", re.UNICODE)


class _SecurityAttributes(ct.Structure):
    _fields_ = [("length", wt.DWORD), ("descriptor", _LPVOID), ("inherit", wt.BOOL)]


class _SecurityCapabilities(ct.Structure):
    _fields_ = [("sid", _LPVOID), ("capabilities", _LPVOID), ("count", wt.DWORD), ("reserved", wt.DWORD)]


class _StartupInfo(ct.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("reserved", wt.LPWSTR), ("desktop", wt.LPWSTR), ("title", wt.LPWSTR),
        ("x", wt.DWORD), ("y", wt.DWORD), ("width", wt.DWORD), ("height", wt.DWORD),
        ("columns", wt.DWORD), ("rows", wt.DWORD), ("fill", wt.DWORD), ("flags", wt.DWORD),
        ("show", wt.WORD), ("reserved_len", wt.WORD), ("reserved2", _LPVOID),
        ("stdin", wt.HANDLE), ("stdout", wt.HANDLE), ("stderr", wt.HANDLE),
    ]


class _StartupInfoEx(ct.Structure):
    _fields_ = [("info", _StartupInfo), ("attribute_list", _LPVOID)]


class _ProcessInformation(ct.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


class _BasicJobLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_longlong), ("job_time", ct.c_longlong), ("flags", wt.DWORD),
        ("minimum_working_set", _SIZE_T), ("maximum_working_set", _SIZE_T),
        ("processes", wt.DWORD), ("affinity", _DWORD_PTR), ("priority", wt.DWORD), ("scheduling", wt.DWORD),
    ]


class _ExtendedJobLimits(ct.Structure):
    _fields_ = [
        ("basic", _BasicJobLimits), ("io_counters", ct.c_ulonglong * 6),
        ("process_memory", _SIZE_T), ("job_memory", _SIZE_T),
        ("peak_process_memory", _SIZE_T), ("peak_job_memory", _SIZE_T),
    ]


def _api(library, name, result, *args):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = args
    return function


_create_profile = _api(_userenv, "CreateAppContainerProfile", ct.c_long,
                       wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, _LPVOID, wt.DWORD, ct.POINTER(_LPVOID))
_delete_profile = _api(_userenv, "DeleteAppContainerProfile", ct.c_long, wt.LPCWSTR)
_free_sid = _api(_advapi, "FreeSid", _LPVOID, _LPVOID)
_string_sid = _api(_advapi, "ConvertSidToStringSidW", wt.BOOL, _LPVOID, ct.POINTER(wt.LPWSTR))
_equal_sid = _api(_advapi, "EqualSid", wt.BOOL, _LPVOID, _LPVOID)
_local_free = _api(_kernel, "LocalFree", _LPVOID, _LPVOID)
_close_handle = _api(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
_create_mutex = _api(_kernel, "CreateMutexW", wt.HANDLE, _LPVOID, wt.BOOL, wt.LPCWSTR)
_release_mutex = _api(_kernel, "ReleaseMutex", wt.BOOL, wt.HANDLE)
_initialize_attributes = _api(_kernel, "InitializeProcThreadAttributeList", wt.BOOL, _LPVOID,
                               wt.DWORD, wt.DWORD, ct.POINTER(_SIZE_T))
_update_attribute = _api(_kernel, "UpdateProcThreadAttribute", wt.BOOL, _LPVOID, wt.DWORD,
                         _DWORD_PTR, _LPVOID, _SIZE_T, _LPVOID, _LPVOID)
_delete_attributes = _api(_kernel, "DeleteProcThreadAttributeList", None, _LPVOID)
_create_pipe = _api(_kernel, "CreatePipe", wt.BOOL, ct.POINTER(wt.HANDLE), ct.POINTER(wt.HANDLE),
                    ct.POINTER(_SecurityAttributes), wt.DWORD)
_handle_info = _api(_kernel, "SetHandleInformation", wt.BOOL, wt.HANDLE, wt.DWORD, wt.DWORD)
_create_job = _api(_kernel, "CreateJobObjectW", wt.HANDLE, _LPVOID, wt.LPCWSTR)
_set_job = _api(_kernel, "SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, _LPVOID, wt.DWORD)
_assign_job = _api(_kernel, "AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
_terminate_job = _api(_kernel, "TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
_terminate_process = _api(_kernel, "TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)
_create_process = _api(_kernel, "CreateProcessW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, _LPVOID,
                       _LPVOID, wt.BOOL, wt.DWORD, _LPVOID, wt.LPCWSTR, ct.POINTER(_StartupInfoEx),
                       ct.POINTER(_ProcessInformation))
_open_token = _api(_advapi, "OpenProcessToken", wt.BOOL, wt.HANDLE, wt.DWORD, ct.POINTER(wt.HANDLE))
_token_info = _api(_advapi, "GetTokenInformation", wt.BOOL, wt.HANDLE, ct.c_int, _LPVOID,
                    wt.DWORD, ct.POINTER(wt.DWORD))
_get_process_id = _api(_kernel, "GetProcessId", wt.DWORD, wt.HANDLE)
_system_directory = _api(_kernel, "GetSystemDirectoryW", wt.UINT, wt.LPWSTR, wt.UINT)
_resume_thread = _api(_kernel, "ResumeThread", wt.DWORD, wt.HANDLE)
_wait = _api(_kernel, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
_exit_code = _api(_kernel, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, ct.POINTER(wt.DWORD))


def _check(result, operation):
    if not result:
        error = ct.get_last_error()
        raise OSError(f"{operation} failed ({error}): {ct.FormatError(error).strip()}")


@contextmanager
def _acl_mutation(cancellation=None):
    """Serialize Windows inheritance updates, including across app processes."""
    handle = _create_mutex(None, False, r"Local\SuperAI-AppContainer-ACL-v1")
    _check(handle, "CreateMutex (AppContainer permissions)")
    acquired = False
    deadline = monotonic() + 45
    try:
        while monotonic() < deadline:
            if cancellation is not None and cancellation.cancelled:
                yield False
                return
            wait = _wait(handle, 100)
            if wait in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED
                acquired = True
                yield True
                return
            if wait != 0x102:  # WAIT_TIMEOUT
                _check(False, "WaitForSingleObject (AppContainer permissions)")
        raise OSError("Windows permission setup was waiting for another sandbox run.")
    finally:
        if acquired:
            _release_mutex(handle)
        _close_handle(handle)


def _profile_sid(stack: ExitStack):
    profile = f"SuperAI.Runner.{uuid4().hex}"
    sid = _LPVOID()
    result = _create_profile(profile, "SuperAI Runner", "Local isolated code execution", None, 0, ct.byref(sid))
    if result < 0 or not sid:
        raise OSError(f"CreateAppContainerProfile failed (0x{result & 0xFFFFFFFF:08x}).")
    stack.callback(_delete_profile, profile)
    stack.callback(_free_sid, sid)
    string_sid = wt.LPWSTR()
    _check(_string_sid(sid, ct.byref(string_sid)), "ConvertSidToStringSid")
    stack.callback(_local_free, ct.cast(string_sid, _LPVOID))
    value = string_sid.value
    if not value:
        raise OSError("Windows returned an empty AppContainer SID.")
    return sid, value


def _runtime(root: Path) -> Path:
    local = Path(os.environ["LOCALAPPDATA"]) / "SuperAI" / "runtime"
    from local_state import python_installation

    base = python_installation()
    layout = hashlib.sha256(os.fsencode(str(base))).hexdigest()[:10]
    version = ".".join(str(part) for part in sys.version_info[:3])
    runtime = (local / f"python-{version}-{layout}").resolve()
    if runtime.is_relative_to(root) or root.is_relative_to(runtime):
        raise OSError("The Python runtime and workspace must be separate directories.")
    if (runtime / "python.exe").is_file():
        return runtime

    local.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=local, prefix="install-") as staging:
        target = Path(staging) / "runtime"
        target.mkdir()
        shutil.copy2(base / "python.exe", target / "python.exe")
        for binary in base.glob("*.dll"):
            shutil.copy2(binary, target / binary.name)
        shutil.copytree(base / "DLLs", target / "DLLs", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(
            base / "Lib", target / "Lib",
            ignore=shutil.ignore_patterns("__pycache__", "site-packages", "test", "tests", "idlelib", "tkinter", "ensurepip"),
        )
        try:
            target.rename(runtime)
        except FileExistsError:
            if not (runtime / "python.exe").is_file():
                raise
    return runtime


def _grant(system: Path, path: Path, *options: str) -> None:
    try:
        result = subprocess.run(
            [str(system / "icacls.exe"), str(path), *options],
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("Windows permission setup timed out.") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise OSError(f"Workspace permission setup failed: {detail}")


def _revoke(system: Path, root: Path, runtime: Path, sid: str) -> None:
    try:
        with _acl_mutation():
            for path in (runtime, root):
                try:
                    _grant(system, path, "/remove:g", f"*{sid}")
                except OSError:
                    continue
    except OSError:
        # A stopped script can leave its workspace unavailable. The associated
        # random AppContainer identity is deleted and will never be reused.
        pass


class _OwnedHandle:
    def __init__(self, handle: int, stack: ExitStack):
        self.value: int | None = handle
        stack.callback(self.close)

    def close(self) -> bool:
        if self.value is None:
            return True
        if not _close_handle(self.value):
            return False
        self.value = None
        return True

    def into_stream(self):
        handle = self.value
        if handle is None:
            raise OSError("The native stream handle is closed.")
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        self.value = None
        return os.fdopen(descriptor, "rb", buffering=0)


def _pipe(stack: ExitStack, *, inherited_reader: bool):
    read = wt.HANDLE()
    write = wt.HANDLE()
    security = _SecurityAttributes(ct.sizeof(_SecurityAttributes), None, True)
    _check(_create_pipe(ct.byref(read), ct.byref(write), ct.byref(security), 0), "CreatePipe")
    read_handle, write_handle = read.value, write.value
    if read_handle is None or write_handle is None:
        for handle in (read_handle, write_handle):
            if handle is not None:
                _close_handle(handle)
        raise OSError("Windows returned an incomplete pipe.")
    reader = _OwnedHandle(read_handle, stack)
    writer = _OwnedHandle(write_handle, stack)
    private = writer if inherited_reader else reader
    _check(_handle_info(private.value, 1, 0), "SetHandleInformation")
    return reader, writer


def _make_job(stack: ExitStack) -> _OwnedHandle:
    job = _create_job(None, None)
    _check(job, "CreateJobObject")
    owned = _OwnedHandle(job, stack)
    limits = _ExtendedJobLimits()
    # ACTIVE_PROCESS | PROCESS_MEMORY | JOB_MEMORY | KILL_ON_JOB_CLOSE
    limits.basic.flags = 0x8 | 0x100 | 0x200 | 0x2000
    limits.basic.processes = 8
    limits.process_memory = limits.job_memory = _MEMORY_LIMIT
    _check(_set_job(job, 9, ct.byref(limits), ct.sizeof(limits)), "SetInformationJobObject (limits)")
    # Deny clipboard access, global atoms, desktop and display changes.
    ui_limits = wt.DWORD(0xFF)
    _check(_set_job(job, 4, ct.byref(ui_limits), ct.sizeof(ui_limits)), "SetInformationJobObject (UI)")
    return owned


def _assert_appcontainer(process, sid):
    token = wt.HANDLE()
    _check(_open_token(process, 0x8, ct.byref(token)), "OpenProcessToken")
    try:
        returned = wt.DWORD()
        value = wt.DWORD()
        _check(_token_info(token, 29, ct.byref(value), ct.sizeof(value), ct.byref(returned)), "GetTokenInformation (AppContainer)")
        if value.value != 1:
            raise OSError("Windows did not create an AppContainer token.")
        # TOKEN_APPCONTAINER_INFORMATION consists of a single PSID.
        _token_info(token, 31, None, 0, ct.byref(returned))
        if returned.value < ct.sizeof(_LPVOID):
            raise OSError("Windows did not provide an AppContainer SID.")
        buffer = ct.create_string_buffer(returned.value)
        _check(_token_info(token, 31, buffer, len(buffer), ct.byref(returned)), "GetTokenInformation (SID)")
        actual = ct.cast(buffer, ct.POINTER(_LPVOID)).contents
        if not actual or not _equal_sid(actual, sid):
            raise OSError("The process received an unexpected AppContainer SID.")
    finally:
        _close_handle(token)


def _capture(reader, buffer: bytearray, truncated: threading.Event, stop) -> None:
    with reader.into_stream() as stream:
        while block := stream.read(16 * 1024):
            remaining = _DATA_LIMIT - len(buffer)
            buffer.extend(block[:remaining])
            if len(block) > remaining:
                truncated.set()
                stop()
                return


def _taskkill_verified_tree(process_handle, expected_pid: int) -> None:
    """Last-resort cleanup while the verified AppContainer root handle is pinned."""
    pid = _get_process_id(process_handle)
    if pid <= 0 or pid != expected_pid or _wait(process_handle, 0) != 0x102:
        return
    directory = ct.create_unicode_buffer(32768)
    length = _system_directory(directory, len(directory))
    if length == 0 or length >= len(directory):
        return
    taskkill = Path(directory.value) / "taskkill.exe"
    if not taskkill.is_absolute():
        return
    try:
        subprocess.run([str(taskkill), "/F", "/T", "/PID", str(pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
                       close_fds=True, shell=False, check=False, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return  # The pinned process and the job still have stack cleanup.


def _launch(executable, command, environment, cwd, sid, timeout, stack: ExitStack, cancellation) -> dict:
    if cancellation.cancelled:
        return cancelled_execution()
    stdin, stdin_write = _pipe(stack, inherited_reader=True)
    stdout, stdout_write = _pipe(stack, inherited_reader=False)
    stderr, stderr_write = _pipe(stack, inherited_reader=False)
    stdin_write.close()
    job = _make_job(stack)
    handles = (wt.HANDLE * 3)(stdin.value, stdout_write.value, stderr_write.value)
    capabilities = _SecurityCapabilities(sid, None, 0, 0)
    attributes = {
        0x20002: handles,  # PROC_THREAD_ATTRIBUTE_HANDLE_LIST
        0x20009: capabilities,  # PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES
    }
    size = _SIZE_T()
    _initialize_attributes(None, len(attributes), 0, ct.byref(size))
    attribute_list = ct.create_string_buffer(size.value)
    _check(_initialize_attributes(attribute_list, len(attributes), 0, ct.byref(size)), "InitializeProcThreadAttributeList")
    stack.callback(_delete_attributes, attribute_list)
    for key, value in attributes.items():
        _check(_update_attribute(attribute_list, 0, key, ct.byref(value), ct.sizeof(value), None, None),
               f"UpdateProcThreadAttribute ({key:#x})")
    startup = _StartupInfoEx()
    startup.info.cb = ct.sizeof(startup)
    startup.info.flags = 0x100 | 0x1  # STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
    startup.info.show = 0  # SW_HIDE
    startup.info.stdin, startup.info.stdout, startup.info.stderr = handles
    startup.attribute_list = ct.cast(attribute_list, _LPVOID)
    process = _ProcessInformation()
    # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT | CREATE_SUSPENDED | CREATE_NEW_CONSOLE
    flags = 0x80000 | 0x400 | 0x4 | 0x10
    _check(_create_process(str(executable), ct.create_unicode_buffer(command), None, None, True, flags,
                           environment, str(cwd), ct.byref(startup), ct.byref(process)), "CreateProcess (AppContainer)")
    stack.callback(_close_handle, process.thread)
    stack.callback(_close_handle, process.process)
    stack.callback(_terminate_process, process.process, 1)
    stdin.close()
    stdout_write.close()
    stderr_write.close()
    _assert_appcontainer(process.process, sid)
    _check(_assign_job(job.value, process.process), "AssignProcessToJobObject")

    output, errors = bytearray(), bytearray()
    truncated = threading.Event()
    termination_lock = threading.Lock()

    def terminate_tree(status):
        with termination_lock:
            if job.value is not None and not _terminate_job(job.value, status):
                # KILL_ON_JOB_CLOSE applies to this same verified process tree.
                job.close()
                if _wait(process.process, 200) == 0x102:
                    _taskkill_verified_tree(process.process, process.pid)

    def stop():
        terminate_tree(1)

    def cancel_job():
        terminate_tree(1223)  # ERROR_CANCELLED

    # Keep the callback attached until native cleanup begins, before Windows
    # can close and reuse the job handle. No workspace lock is taken by stop.
    stack.enter_context(cancellation.stop_with(cancel_job))
    if cancellation.cancelled:
        return cancelled_execution()
    readers = [threading.Thread(target=_capture, args=(reader, buffer, truncated, stop), daemon=True)
               for reader, buffer in ((stdout, output), (stderr, errors))]
    for reader in readers:
        reader.start()
    if not cancellation.cancelled and _resume_thread(process.thread) == 0xFFFFFFFF and not cancellation.cancelled:
        _check(False, "ResumeThread")
    wait = _wait(process.process, int(timeout * 1000))
    if wait not in (0x000, 0x102):
        _check(False, "WaitForSingleObject")
    timed_out = wait == 0x102
    if timed_out:
        stop()
        _wait(process.process, 3000)
    exit_code = wt.DWORD()
    _check(_exit_code(process.process, ct.byref(exit_code)), "GetExitCodeProcess")
    # Kill descendants that outlived the initial script and may hold pipe handles.
    stop()
    for reader in readers:
        reader.join(timeout=3)
    return {
        "stdout": output.decode("utf-8", errors="replace"),
        "stderr": errors.decode("utf-8", errors="replace"),
        "exit_code": exit_code.value,
        "timed_out": timed_out,
        "truncated": truncated.is_set(),
        "cancelled": cancellation.cancelled,
    }


def run_script(root: Path, script: Path, args, timeout: float, *, cancellation) -> dict:
    if cancellation.cancelled:
        return cancelled_execution()
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    system = system_root / "System32"
    shell = system / "cmd.exe"
    runtime = _runtime(root)
    environment = {
        "COMSPEC": str(shell), "SYSTEMROOT": str(system_root), "WINDIR": str(system_root),
        "LOCALAPPDATA": os.environ["LOCALAPPDATA"], "SYSTEMDRIVE": system_root.drive,
        "PATH": os.pathsep.join((str(runtime), str(system))), "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "TEMP": str(root), "TMP": str(root), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
    }
    if script.suffix.casefold() == ".py":
        executable = runtime / "python.exe"
        command = subprocess.list2cmdline([str(executable), "-s", "-B", "-u", "-X", "utf8", str(script), *args])
    else:
        if any(not _BATCH_ARG.fullmatch(arg) for arg in args):
            raise OSError("Batch arguments can contain letters, digits, spaces and punctuation . / \\ : = + , - only.")
        executable = shell
        environment["SUPERAI_BATCH_FILE"] = str(script)
        arguments = "".join(f' "{arg}"' for arg in args)
        command = f'"{shell}" /d /s /v:off /c "chcp 65001>nul & "%SUPERAI_BATCH_FILE%"{arguments}"'
    block = ct.create_unicode_buffer("\0".join(f"{key}={environment[key]}" for key in sorted(environment)) + "\0\0")
    with ExitStack() as stack:
        sid, string_sid = _profile_sid(stack)
        # A grant and its propagated child ACLs must be coherent before code
        # starts. Holding this lock only during inheritance updates lets other
        # jobs keep running and keeps native cancellation independent.
        with _acl_mutation(cancellation) as acquired:
            if not acquired or cancellation.cancelled:
                return cancelled_execution()
            stack.callback(_revoke, system, root, runtime, string_sid)
            _grant(system, root, "/grant:r", f"*{string_sid}:(OI)(CI)M")
            _grant(system, root, "/setintegritylevel", "(OI)(CI)L")
            _grant(system, runtime, "/grant:r", f"*{string_sid}:(OI)(CI)RX")
        return _launch(executable, command, block, root, sid, timeout, stack, cancellation)
