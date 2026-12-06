"""Windows diagnostics and narrowly scoped operations for the desktop assistant."""

import ctypes as ct
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import tempfile
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from io import BytesIO
from itertools import islice
from pathlib import Path
from threading import RLock
from time import monotonic, sleep, time
from typing import Any
from uuid import UUID, uuid4

from defusedxml import ElementTree

from tools import Workspace
from windows_backend import _kernel, _native, _process_identity


class WindowsToolError(ValueError):
    """An operation could not be verified or performed safely."""


@dataclass(frozen=True, slots=True)
class WindowsAction:
    action: str
    needs_approval: bool
    _preview: str
    private: bool
    _nonce: str

    @property
    def preview(self) -> dict:
        return json.loads(self._preview)


@dataclass(frozen=True, slots=True)
class _File:
    path: Path
    identity: tuple[int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class _Move:
    source: _File
    destination: Path


@dataclass(frozen=True, slots=True)
class _App:
    pid: int
    created: int
    image: Path
    windows: tuple[int, ...]


_MAX_ENTRIES = 500
_MAX_MOVES = 20
_MAX_TEMP_FILES = 30
_PROGRAMS = frozenset({"ipconfig", "netsh", "ping", "powershell", "wevtutil", "sfc", "dism"})
_FOLDERS = {"desktop": UUID("b4bfcc3a-db2c-424c-b029-7fe99a87c641"),
            "downloads": UUID("374de290-123f-4565-9164-39c4925e467b")}
_LOCAL_APP_DATA = UUID("f1b32785-6fba-4fcf-9d55-7b8e7f157091")
_CATEGORIES = {
    "Images": frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".heic", ".svg", ".tiff"}),
    "Documents": frozenset({".pdf", ".doc", ".docx", ".txt", ".md", ".rtf", ".odt", ".ppt", ".pptx"}),
    "Spreadsheets": frozenset({".xlsx", ".xls", ".csv", ".tsv", ".ods"}),
    "Archives": frozenset({".zip", ".7z", ".rar", ".tar", ".gz"}),
    "Media": frozenset({".mp3", ".mp4", ".wav", ".mov", ".flac", ".mkv", ".webm"}),
    "Installers": frozenset({".exe", ".msi", ".msix"}),
}
_RESERVED = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])$")
_UNSAFE_NAME = re.compile(r'[/\\<>:"|?*\x00-\x1f]')
_ADAPTER_NAME = re.compile(r"\w[\w .()-]{0,79}\Z")
_PROTECTED_PROCESSES = frozenset({
    "applicationframehost.exe", "cmd.exe", "code.exe", "codex.exe", "conhost.exe", "csrss.exe",
    "ctfmon.exe", "desktopwindowxamlsource.exe", "dllhost.exe", "dwm.exe", "explorer.exe",
    "fontdrvhost.exe", "lsass.exe", "msedge.exe", "msedgewebview2.exe", "ollama.exe", "powershell.exe",
    "pwsh.exe", "python.exe", "pythonw.exe", "registry", "runtimebroker.exe", "searchhost.exe",
    "securityhealthsystray.exe", "services.exe", "shellexperiencehost.exe", "sihost.exe", "smss.exe",
    "spoolsv.exe", "startmenuexperiencehost.exe", "svchost.exe", "system", "taskhostw.exe",
    "textinputhost.exe", "wininit.exe", "winlogon.exe", "windowsterminal.exe", "wt.exe",
})
_REPAIRS = {
    "scan_system_files": ("sfc", ("/scannow",), "Scan and repair protected Windows system files. Requires administrator rights."),
    "repair_component_store": ("dism", ("/Online", "/Cleanup-Image", "/RestoreHealth"),
                               "Repair the Windows component store. Windows may contact Windows Update. Requires administrator rights."),
}
_NETWORK_REPAIRS = {
    "flush_dns": ("ipconfig", ("/flushdns",), "Clear the Windows DNS resolver cache."),
    "reset_winsock": ("netsh", ("winsock", "reset"),
                      "Reset the Windows Winsock catalog. Network-dependent software may be affected. A restart may be required."),
}
_ADAPTER_QUERY = (
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$ErrorActionPreference = 'Stop'; "
    "$byIndex = @{}; Get-CimInstance -ClassName Win32_NetworkAdapterConfiguration "
    "| ForEach-Object { $byIndex[[int]$_.InterfaceIndex] = $_ }; "
    "Get-NetAdapter -IncludeHidden | ForEach-Object { "
    "$a = $_; $cfg = $byIndex[[int]$a.ifIndex]; "
    "[pscustomobject]@{ name = $a.Name; id = [string]$a.InterfaceGuid; index = [int]$a.ifIndex; "
    "status = [string]$a.Status; hardware = ([bool]$a.HardwareInterface -and -not [bool]$a.Virtual -and -not [bool]$a.Hidden); "
    "dhcp = [bool]$cfg.DHCPEnabled; "
    "wireless = ([int]$a.NdisPhysicalMedium -in 1,9); "
    "gateway = @($cfg.DefaultIPGateway); dns = @($cfg.DNSServerSearchOrder) } "
    "} | ConvertTo-Json -Compress -Depth 4"
)


def _schema(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required), "additionalProperties": False}


def _choices(*values):
    return {"type": "string", "enum": list(values)}


_ROOT = _choices(*_FOLDERS)
_NAME = {"type": "string", "minLength": 1, "maxLength": 180}
_SPECS = {
    "network_diagnose": ("Inspect Windows adapters and test only their configured gateways and DNS servers.", _schema(), False, True),
    "network_repair": ("Prepare a specific approved Windows network repair.",
                       _schema({"operation": _choices(*_NETWORK_REPAIRS, "renew_dhcp", "toggle_wifi"),
                                "adapter": _NAME}, ("operation",)), True, True),
    "pc_health": ("Inspect CPU, memory, system disk, startup entries, and recent critical Windows events.", _schema(), False, True),
    "pc_close_app": ("Request a graceful close, or explicitly force-close one verified frozen application.",
                     _schema({"pid": {"type": "integer", "minimum": 5}, "force": {"type": "boolean"}}, ("pid",)), True, True),
    "pc_cleanup_temp": ("Review old, top-level temporary files before deleting the exact entries.", _schema(), True, True),
    "pc_system_repair": ("Prepare the approved Windows SFC or DISM operation.",
                         _schema({"operation": _choices(*_REPAIRS)}, ("operation",)), True, True),
    "organizer_preview": ("Preview top-level sorting and byte-identical duplicates without changing files.",
                          _schema({"root": _ROOT}, ("root",)), False, True),
    "organizer_move": ("Prepare exact reversible moves or renames under Desktop or Downloads.",
                       _schema({"root": _ROOT, "moves": {"type": "array", "minItems": 1, "maxItems": _MAX_MOVES,
                                "items": _schema({"source": _NAME, "destination": _NAME}, ("source", "destination"))}},
                               ("root", "moves")), True, True),
    "organizer_undo": ("Prepare the exact reverse of a previous organizer operation.",
                       _schema({"receipt": _NAME}, ("receipt",)), True, True),
    "screen_capture": ("Capture only the current foreground window to a private workspace PNG.", _schema(), False, True),
}


def _cancelled(cancellation):
    return cancellation is not None and cancellation.cancelled


def _system_dir() -> Path:
    buffer = ct.create_unicode_buffer(32768)
    function = _kernel("GetSystemDirectoryW", wt.UINT, wt.LPWSTR, wt.UINT)
    length = function(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise WindowsToolError("The Windows system directory is unavailable.")
    return Path(buffer.value)


def _command(name: str, arguments: tuple[str, ...]) -> tuple[str, ...]:
    if name not in _PROGRAMS:
        raise WindowsToolError("This Windows program is unavailable to the assistant.")
    system = _system_dir()
    folder = system / "WindowsPowerShell" / "v1.0" if name == "powershell" else system
    binary = folder / (name + ".exe")
    if not binary.is_file():
        raise WindowsToolError(f"Windows could not find {name}.exe.")
    return (str(binary), *arguments)


def _decode(data: bytes, encoding: str) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace").strip()
    if len(data) > 4 and data[1:4:2] == b"\0\0":
        return data.decode("utf-16-le", errors="replace").strip()
    return data.decode(encoding, errors="replace").strip()


def _run(command: tuple[str, ...], cancellation, *, timeout: float = 25, encoding="oem", output_limit=48_000) -> dict:
    if _cancelled(cancellation):
        return {"cancelled": True}
    system = _system_dir()
    environment = None
    if Path(command[0]).name.casefold() == "powershell.exe":
        environment = {**os.environ, "PSMODULEPATH": str(system / "WindowsPowerShell" / "v1.0" / "Modules")}
    with tempfile.TemporaryFile() as output:
        try:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                     cwd=system, env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            if getattr(exc, "winerror", None) in {5, 740}:
                raise WindowsToolError("Windows denied access or requires an administrator. No elevation was attempted.") from exc
            raise
        with child:
            end = monotonic() + timeout
            while child.poll() is None and not _cancelled(cancellation) and monotonic() < end:
                sleep(.04)
            cancelled = _cancelled(cancellation)
            timed_out = child.poll() is None and not cancelled
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
        output.seek(0)
        data = output.read(output_limit + 1)
    return {"exit_code": child.returncode, "output": _decode(data[:output_limit], encoding),
            "truncated": len(data) > output_limit, "timed_out": timed_out, "cancelled": cancelled}


def _adapters(cancellation) -> list[dict]:
    command = _command("powershell", ("-NoProfile", "-NonInteractive", "-Command", _ADAPTER_QUERY))
    result = _run(command, cancellation, timeout=12, encoding="utf-8", output_limit=100_000)
    if result.get("cancelled") or result.get("exit_code") != 0 or result.get("timed_out") or result.get("truncated"):
        return []
    try:
        data = json.loads(result["output"] or "[]")
    except (TypeError, ValueError):
        return []
    records = data if isinstance(data, list) else [data]
    return [item for item in records if isinstance(item, dict) and isinstance(item.get("name"), str)][:100]


def _ping_targets(adapters: list[dict], offline=False) -> list[tuple[str, str]]:
    targets: dict[str, str] = {}
    for adapter in adapters:
        if adapter.get("status") != "Up":
            continue
        for category in ("gateway", "dns"):
            candidates = adapter.get(category)
            if not isinstance(candidates, list):
                continue
            for candidate in candidates:
                if not isinstance(candidate, str):
                    continue
                try:
                    address = ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                scope = getattr(address, "scope_id", None)
                if (address.is_unspecified or address.is_multicast or (scope and not scope.isdecimal())
                        or (offline and not address.is_private)):
                    continue
                if address.version == 6 and address.is_link_local and not scope and type(adapter.get("index")) is int:
                    address = ipaddress.ip_address(f"{address}%{adapter['index']}")
                targets.setdefault(str(address), category)
    ordered = sorted(targets.items(), key=lambda entry: entry[1] != "gateway")
    return ordered[:6]


def _network(cancellation, *, offline=False) -> dict:
    adapters = _adapters(cancellation)
    ip = _run(_command("ipconfig", ("/all",)), cancellation, timeout=7, output_limit=6000)
    links = _run(_command("netsh", ("interface", "show", "interface")), cancellation, timeout=7, output_limit=4000)
    pings = []
    for address, kind in _ping_targets(adapters, offline=offline):
        if _cancelled(cancellation):
            break
        ip_version = ipaddress.ip_address(address).version
        result = _run(_command("ping", (f"-{ip_version}", "-n", "1", "-w", "800", address)),
                      cancellation, timeout=2.5, output_limit=1500)
        pings.append({"target": address, "source": kind, "exit_code": result.get("exit_code"),
                      "output": result.get("output", ""), "timed_out": result.get("timed_out", False)})
    return {"adapters": adapters, "ipconfig": ip, "interfaces": links, "pings": pings,
            "adapter_details_available": bool(adapters), "note": "A missing ICMP reply alone does not establish an outage.",
            "cancelled": _cancelled(cancellation)}


def _repair_adapter(name, operation, cancellation=None) -> tuple[str, UUID, int]:
    if not isinstance(name, str) or not _ADAPTER_NAME.fullmatch(name):
        raise WindowsToolError("Choose one exact Windows adapter name from the diagnosis.")
    capability_name = "wireless" if operation == "toggle_wifi" else "dhcp"
    status_allowed = {"Up", "Disconnected"} if operation == "toggle_wifi" else {"Up"}
    matches = [item for item in _adapters(cancellation) if item["name"] == name and item.get("hardware") is True
               and item.get("status") in status_allowed and item.get(capability_name) is True
               and isinstance(item.get("id"), str) and item["id"] and type(item.get("index")) is int]
    if len(matches) != 1:
        capability = "Wi-Fi interface" if operation == "toggle_wifi" else "interface with IPv4 DHCP enabled"
        raise WindowsToolError(f"The selected adapter is not an eligible physical {capability}.")
    adapter = matches[0]
    try:
        return name, UUID(adapter["id"]), adapter["index"]
    except ValueError as exc:
        raise WindowsToolError("Windows did not return a stable hardware adapter identity.") from exc


def _same_adapter(adapter: tuple[str, UUID, int]) -> bool:
    name, expected_guid, index = adapter
    luid = ct.c_uint64()
    raw = (ct.c_ubyte * 16)()
    alias = _native("iphlpapi", "ConvertInterfaceAliasToLuid", wt.DWORD, wt.LPCWSTR, ct.POINTER(ct.c_uint64))
    guid = _native("iphlpapi", "ConvertInterfaceLuidToGuid", wt.DWORD, ct.POINTER(ct.c_uint64), ct.c_void_p)
    if alias(name, ct.byref(luid)) == 0 and guid(ct.byref(luid), ct.byref(raw)) == 0:
        return UUID(bytes_le=bytes(raw)) == expected_guid
    # An administratively disabled wireless adapter can be absent from IP Helper.
    for item in _adapters(None):
        if item["name"] == name and item.get("hardware") is True and item.get("index") == index:
            try:
                return UUID(str(item.get("id"))) == expected_guid
            except ValueError:
                break
    return False


def _repair_commands(operation: str, action: str, arguments) -> tuple[tuple[tuple[str, ...], ...], str, tuple | None]:
    if action == "network_repair" and operation in {"renew_dhcp", "toggle_wifi"}:
        adapter = _repair_adapter(arguments.get("adapter"), operation)
        if operation == "renew_dhcp":
            selected = tuple(_command("ipconfig", (flag, adapter[0])) for flag in ("/release", "/renew"))
            impact = "Release and renew this physical adapter's IPv4 DHCP lease. Connectivity may briefly drop."
        else:
            selected = tuple(_command("netsh", ("interface", "set", "interface", f"name={adapter[0]}", f"admin={state}"))
                             for state in ("disabled", "enabled"))
            impact = "Disable and re-enable this physical Wi-Fi adapter. Active connections may be briefly interrupted."
        return selected, impact, adapter
    repairs = _NETWORK_REPAIRS if action == "network_repair" else _REPAIRS
    if operation not in repairs or "adapter" in arguments:
        raise WindowsToolError("Choose one listed repair and only its supported arguments.")
    name, options, impact = repairs[operation]
    return (_command(name, options),), impact, None


def _run_repair(commands, cancellation, *, timeout: float, adapter=None) -> dict:
    if _cancelled(cancellation):
        return {"cancelled": True}
    if len(commands) == 1:
        return _run(commands[0], cancellation, timeout=timeout)
    # Once started, neither side of this pair may be interrupted before the restoration attempt.
    # Even a failed or timed-out first step may already have changed the interface.
    first = _run(commands[0], None, timeout=timeout)
    if adapter and not _same_adapter(adapter):
        return {"exit_code": first.get("exit_code"), "steps": [first], "cancelled": _cancelled(cancellation),
                "error": "Windows could not verify the same adapter for recovery. Check its status in Network Settings."}
    second = _run(commands[1], None, timeout=timeout)
    code = second.get("exit_code")
    if code == 0 and first.get("exit_code") not in {None, 0}:
        code = first["exit_code"]
    return {"exit_code": code, "steps": [first, second], "cancelled": _cancelled(cancellation),
            "timed_out": bool(first.get("timed_out") or second.get("timed_out"))}


def _process_load(psutil, cancellation) -> dict:
    def snapshot():
        return {(info["pid"], info["create_time"]): info for process in psutil.process_iter(
            ["pid", "name", "create_time", "cpu_times", "memory_info"], ad_value=None)
                if (info := process.info).get("memory_info") is not None}

    before = snapshot()
    psutil.cpu_percent(interval=None)
    started = monotonic()
    while monotonic() - started < .2 and not _cancelled(cancellation):
        sleep(.025)
    if _cancelled(cancellation):
        return {"cancelled": True}
    system_cpu = psutil.cpu_percent(interval=None)
    after = snapshot()
    interval = max(.01, monotonic() - started) * (psutil.cpu_count() or 1)
    processes = []
    for key, entry in after.items():
        first = before.get(key, {}).get("cpu_times")
        last = entry["cpu_times"]
        delta = 0 if first is None or last is None else max(0, last.user + last.system - first.user - first.system)
        processes.append({"pid": entry["pid"], "name": entry["name"], "cpu_percent": round(min(100, delta / interval * 100), 2),
                          "ram_bytes": entry["memory_info"].rss})
    ram = psutil.virtual_memory()
    return {"cpu_percent": system_cpu, "ram": {"total": ram.total, "available": ram.available, "percent": ram.percent},
            "top_cpu": sorted(processes, key=lambda item: -item["cpu_percent"])[:8],
            "top_ram": sorted(processes, key=lambda item: -item["ram_bytes"])[:8]}


def _startup() -> list[dict]:
    import winreg

    records = []
    for hive, scope in ((winreg.HKEY_CURRENT_USER, "Current user"), (winreg.HKEY_LOCAL_MACHINE, "This PC")):
        for key_type in ("Run", "RunOnce"):
            path = r"Software\Microsoft\Windows\CurrentVersion" + "\\" + key_type
            try:
                with winreg.OpenKey(hive, path) as key:
                    for index in range(min(20, winreg.QueryInfoKey(key)[1])):
                        name, _, _ = winreg.EnumValue(key, index)
                        records.append({"scope": scope, "source": key_type, "name": name[:180]})
            except OSError:
                continue
    for environment, scope in (("APPDATA", "Current user"), ("PROGRAMDATA", "This PC")):
        directory = Path(os.environ.get(environment, "")) / "Microsoft/Windows/Start Menu/Programs/Startup"
        if not directory.is_absolute():
            continue
        try:
            for item in islice(directory.iterdir(), 20):
                if item.name.casefold() != "desktop.ini":
                    records.append({"scope": scope, "source": "Startup folder", "name": item.name[:180]})
        except OSError:
            continue
    return records


def _events(cancellation) -> dict:
    selector = "*[System[(Level=1 or Level=2) and TimeCreated[timediff(@SystemTime)<=604800000]]]"
    result = _run(_command("wevtutil", ("qe", "System", "/q:" + selector, "/c:12", "/rd:true", "/f:xml", "/uni:true")),
                  cancellation, timeout=10, output_limit=240_000)
    if result.get("exit_code") != 0 or result.get("timed_out") or result.get("truncated"):
        return {"available": False, "events": []}
    records = []
    try:
        log = ElementTree.fromstring(f"<Events>{result['output']}</Events>")
        for node in log.findall("./{*}Event/{*}System"):
            provider, created = node.find("{*}Provider"), node.find("{*}TimeCreated")
            records.append({"provider": provider.get("Name", "") if provider is not None else "",
                            "time": created.get("SystemTime", "") if created is not None else "",
                            "event_id": node.findtext("{*}EventID", ""), "level": node.findtext("{*}Level", "")})
    except (ElementTree.ParseError, ValueError):
        return {"available": False, "events": []}
    return {"available": True, "events": records}


def _health(cancellation) -> dict:
    import psutil

    result = _process_load(psutil, cancellation)
    if _cancelled(cancellation):
        return {"cancelled": True}
    volume = Path(_system_dir().anchor)
    usage = psutil.disk_usage(str(volume))
    return {**result, "disk": {"volume": str(volume), "total": usage.total, "free": usage.free, "percent": usage.percent},
            "startup": _startup(), "system_events": _events(cancellation), "cancelled": _cancelled(cancellation)}


def _window_pid(window):
    find = _native("user32", "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ct.POINTER(wt.DWORD))
    pid = wt.DWORD()
    if not find(window, ct.byref(pid)):
        return 0
    return pid.value


def _visible_windows(pid) -> tuple[int, ...]:
    callback_type = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    visible = _native("user32", "IsWindowVisible", wt.BOOL, wt.HWND)
    owner = _native("user32", "GetWindow", wt.HWND, wt.HWND, wt.UINT)
    title_length = _native("user32", "GetWindowTextLengthW", wt.INT, wt.HWND)
    windows = []

    @callback_type
    def collect(window, _):
        if visible(window) and not owner(window, 4) and title_length(window) and _window_pid(window) == pid:
            windows.append(window)
        return True

    enumerate_windows = _native("user32", "EnumWindows", wt.BOOL, callback_type, wt.LPARAM)
    enumerate_windows(collect, 0)
    return tuple(sorted(windows))[:12]


@contextmanager
def _open_process(pid: int, *, terminate=False):
    open_handle = _kernel("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    handle = open_handle(0x1000 | 0x100000 | (0x0001 if terminate else 0), False, pid)
    if not handle:
        raise WindowsToolError("The selected process is unavailable or is protected by Windows.")
    try:
        yield handle
    finally:
        _kernel("CloseHandle", wt.BOOL, wt.HANDLE)(handle)


def _verified_app(pid, handle) -> _App:
    import psutil

    critical = wt.BOOL()
    check_critical = _kernel("IsProcessCritical", wt.BOOL, wt.HANDLE, ct.POINTER(wt.BOOL))
    if not check_critical(handle, ct.byref(critical)) or critical.value:
        raise WindowsToolError("Windows protects this process.")
    created, image = _process_identity(handle)
    protected = {os.getpid(), *(parent.pid for parent in psutil.Process().parents())}
    if (pid in protected or image.name.casefold() in _PROTECTED_PROCESSES
            or image.is_relative_to(_system_dir().parent)):
        raise WindowsToolError("Windows and SuperAI infrastructure cannot be closed by this tool.")
    try:
        owner = psutil.Process(pid).username().casefold()
        user = psutil.Process().username().casefold()
    except psutil.Error as exc:
        raise WindowsToolError("Windows could not verify the selected process owner.") from exc
    if owner != user:
        raise WindowsToolError("Only a window owned by the current Windows user can be closed.")
    windows = _visible_windows(pid)
    if not windows:
        raise WindowsToolError("The selected process has no eligible visible application window.")
    return _App(pid, created, image, windows)


def _close_app(expected: _App, force: bool, cancellation) -> dict:
    requested = 0
    with _open_process(expected.pid, terminate=force) as handle:
        if _verified_app(expected.pid, handle) != expected:
            raise WindowsToolError("The process or its reviewed windows changed. Prepare a new operation.")
        if force:
            if _cancelled(cancellation):
                return {"cancelled": True}
            terminate = _kernel("TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)
            if not terminate(handle, 1):
                raise ct.WinError(ct.get_last_error())
            wait = _kernel("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
            return {"pid": expected.pid, "termination_requested": True, "exited": wait(handle, 1000) == 0}
        close = _native("user32", "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        for window in expected.windows:
            if _cancelled(cancellation):
                break
            if _window_pid(window) != expected.pid:
                raise WindowsToolError("The reviewed application window changed.")
            requested += bool(close(window, 0x0010, 0, 0))
    return {"pid": expected.pid, "close_requests": requested, "cancelled": _cancelled(cancellation),
            "note": "The application may prompt to save changes. The process was not force-terminated."}


def _known_folder(root: str) -> Path:
    folder = _FOLDERS.get(root)
    if folder is None:
        raise WindowsToolError("Choose Desktop or Downloads.")
    return _folder_path(folder)


def _folder_path(folder: UUID) -> Path:
    identifier = (ct.c_ubyte * 16).from_buffer_copy(folder.bytes_le)
    path = ct.c_wchar_p()
    find = _native("shell32", "SHGetKnownFolderPath", ct.c_long, ct.c_void_p, wt.DWORD, wt.HANDLE, ct.POINTER(ct.c_wchar_p))
    release = _native("ole32", "CoTaskMemFree", None, ct.c_void_p)
    try:
        if find(ct.byref(identifier), 0, None, ct.byref(path)) != 0 or not path.value:
            raise WindowsToolError("Windows could not find this user folder.")
        return Path(path.value)
    finally:
        if path:
            release(ct.cast(path, ct.c_void_p))


def _name(value) -> str:
    if (not isinstance(value, str) or not value or len(value) > 180 or value in {".", ".."}
            or _UNSAFE_NAME.search(value) or value.endswith((" ", ".")) or _RESERVED.fullmatch(value.split(".", 1)[0])):
        raise WindowsToolError("Use a single ordinary Windows filename without path separators.")
    return value


def _normal(info: os.stat_result, *, directory=False) -> bool:
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return False
    return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _file(path: Path) -> _File:
    info = path.lstat()
    if not _normal(info):
        raise WindowsToolError("Only ordinary files without links or reparse points are allowed.")
    return _File(path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def _allowed_root(root: Path) -> Path:
    if not root.is_absolute() or root.anchor.startswith("\\\\") or root == Path(root.anchor):
        raise WindowsToolError("Only local Windows user folders are supported.")
    drive_type = _kernel("GetDriveTypeW", wt.UINT, wt.LPCWSTR)
    if drive_type(root.anchor) not in {2, 3, 6}:
        raise WindowsToolError("The selected Windows user folder must be on a local volume.")
    for directory in (*reversed(root.parents), root):
        if not _normal(directory.lstat(), directory=True):
            raise WindowsToolError("The selected folder contains a symlink, junction, or other reparse point.")
    return root


@contextmanager
def _file_handle(path, *, directory=False, mutable=False):
    open_file = _kernel("CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p,
                        wt.DWORD, wt.DWORD, wt.HANDLE)
    flags = 0x00200000 | (0x02000000 if directory else 0)  # OPEN_REPARSE_POINT and directory handle if needed.
    access = 0x0080 | (0x00010000 if mutable else 0)  # Read attributes and DELETE for native rename or unlink.
    handle = open_file(str(path), access, 3 if directory else 1, None, 3, flags, None)
    if handle in {None, ct.c_void_p(-1).value}:
        raise ct.WinError(ct.get_last_error())
    try:
        yield handle
    finally:
        _kernel("CloseHandle", wt.BOOL, wt.HANDLE)(handle)


def _hold_directory(stack: ExitStack, path: Path, handles: dict):
    if path in handles:
        return
    if path.parent != path:
        _hold_directory(stack, path.parent, handles)
    handle = stack.enter_context(_file_handle(path, directory=True))
    if not _normal(path.lstat(), directory=True):
        raise WindowsToolError("A reviewed directory became a link or is no longer an ordinary directory.")
    handles[path] = handle


def _hold_file(stack: ExitStack, expected: _File, *, mutable=False):
    handle = stack.enter_context(_file_handle(expected.path, mutable=mutable))
    if _file(expected.path) != expected:
        raise WindowsToolError("A reviewed file changed after the preview. Review the current files.")
    return handle


class _RenameInfo(ct.Structure):
    _fields_ = [("replace", wt.DWORD), ("root", wt.HANDLE), ("length", wt.DWORD), ("name", wt.WCHAR * 1)]


def _set_file_info(handle, kind, buffer, size):
    change = _kernel("SetFileInformationByHandle", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
    if not change(handle, kind, buffer, size):
        raise ct.WinError(ct.get_last_error())


def _rename(handle, destination: Path):
    encoded = os.fspath(destination).encode("utf-16-le")
    length = max(ct.sizeof(_RenameInfo), _RenameInfo.name.offset + len(encoded) + ct.sizeof(wt.WCHAR))
    memory = ct.create_string_buffer(length)
    info = _RenameInfo.from_buffer(memory)
    info.length = len(encoded)
    ct.memmove(ct.addressof(memory) + _RenameInfo.name.offset, encoded, len(encoded))
    _set_file_info(handle, 3, memory, length)  # FileRenameInfo, with replacement disabled.


def _destination(root: Path, value) -> Path:
    if not isinstance(value, str):
        raise WindowsToolError("Choose a filename or a standard organizer folder and filename.")
    pieces = value.replace("\\", "/").split("/")
    if len(pieces) == 1:
        return root / _name(pieces[0])
    if len(pieces) == 2 and pieces[0] in (*_CATEGORIES, "Other"):
        return root / pieces[0] / _name(pieces[1])
    raise WindowsToolError("The destination must remain in the chosen Desktop or Downloads folder.")


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _prepare_moves(root: Path, items) -> tuple[_Move, ...]:
    if not isinstance(items, list) or not 1 <= len(items) <= _MAX_MOVES:
        raise WindowsToolError(f"Supply between 1 and {_MAX_MOVES} exact moves.")
    moves = []
    sources = set()
    targets = set()
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"source", "destination"}:
            raise WindowsToolError("Every move needs an exact source filename and destination.")
        source = _file(root / _name(item["source"]))
        destination = _destination(root, item["destination"])
        if source.path.name.casefold() in {"desktop.ini", "thumbs.db", "autorun.inf"}:
            raise WindowsToolError("Windows folder metadata is excluded from organizer moves.")
        if source.path in sources or destination in targets or destination == source.path or _exists(destination):
            raise WindowsToolError("A move repeats a source or would overwrite an existing destination.")
        if destination.parent != root and _exists(destination.parent):
            _allowed_root(destination.parent)
        sources.add(source.path)
        targets.add(destination)
        moves.append(_Move(source, destination))
    return tuple(moves)


def _entries(root: Path):
    for path in islice(root.iterdir(), _MAX_ENTRIES):
        try:
            if path.name.casefold() not in {"desktop.ini", "thumbs.db", "autorun.inf"}:
                yield _file(path)
        except (FileNotFoundError, PermissionError, WindowsToolError):
            continue


def _preview_organization(root: Path, cancellation):
    rows = []
    sizes = defaultdict(list)
    by_hash = defaultdict(list)
    remaining = 96 * 1024 * 1024
    with ExitStack() as stack:
        _hold_directory(stack, root, {})
        for entry in _entries(root):
            if _cancelled(cancellation):
                return {"cancelled": True}
            category = next((key for key, extensions in _CATEGORIES.items() if entry.path.suffix.casefold() in extensions), "Other")
            destination = root / category / entry.path.name
            if len(rows) < 100:
                usable = not _exists(destination)
                if usable and _exists(destination.parent):
                    usable = _normal(destination.parent.lstat(), directory=True)
                rows.append({"source": entry.path.name, "destination": f"{category}/{entry.path.name}",
                             "bytes": entry.identity[2], "available": usable})
            sizes[entry.identity[2]].append(entry)
        for size, entries in sizes.items():
            if len(entries) < 2 or size > 16 * 1024 * 1024:
                continue
            for entry in entries[:24]:
                if remaining < size or _cancelled(cancellation):
                    break
                try:
                    with ExitStack() as file_stack:
                        _hold_file(file_stack, entry)
                        with entry.path.open("rb") as contents:
                            digest = hashlib.file_digest(contents, "sha256").hexdigest()
                except (OSError, WindowsToolError):
                    continue
                remaining -= size
                by_hash[digest].append(entry.path.name)
    rows.sort(key=lambda row: row["destination"].casefold())
    duplicates = [sorted(names, key=str.casefold) for names in by_hash.values() if len(names) > 1][:25]
    return {"folder": str(root), "sorting": rows, "duplicates": duplicates, "preview": True,
            "max_entries_examined": _MAX_ENTRIES, "cancelled": _cancelled(cancellation)}


def _mutate_files(moves: tuple[_Move, ...], cancellation) -> tuple[list[_Move], list[str], str, bool]:
    """Bind all ordinary files before moving any, then reverse completed moves on failure."""
    handles: dict = {}
    completed = []
    created = []
    error = ""
    with ExitStack() as stack:
        for move in moves:
            _hold_directory(stack, move.source.path.parent, handles)
        opened = [(move, _hold_file(stack, move.source, mutable=True)) for move in moves]
        if _cancelled(cancellation):
            return [], [], "", True
        if any(_exists(move.destination) for move in moves):
            raise WindowsToolError("A reviewed destination now exists. Nothing was overwritten.")
        for move in moves:
            parent = move.destination.parent
            if not _exists(parent):
                parent.mkdir()
                created.append(str(parent))
            _hold_directory(stack, parent, handles)
            if _exists(move.destination):
                raise WindowsToolError("A reviewed destination now exists. Nothing was overwritten.")
        for move, handle in opened:
            if _cancelled(cancellation):
                break
            try:
                _rename(handle, move.destination)
                completed.append((move, handle))
            except OSError as exc:
                error = f"Windows could not move {move.source.path.name}: {exc.strerror}."
                break
        cancelled = _cancelled(cancellation)
        if error or cancelled:
            still_moved = []
            for move, handle in reversed(completed):
                try:
                    _rename(handle, move.source.path)
                except OSError:
                    still_moved.append((move, handle))
            completed = list(reversed(still_moved))
        reverse_moves = [_Move(_file(move.destination), move.source.path) for move, _ in reversed(completed)]
    return reverse_moves, created, error, cancelled


def _temp_root() -> Path:
    return _allowed_root(_folder_path(_LOCAL_APP_DATA) / "Temp")


def _temp_plan(root: Path) -> tuple[_File, ...]:
    threshold = int((time() - 7 * 86400) * 1e9)
    suitable = (entry for entry in _entries(root) if entry.path.suffix.casefold() in {".tmp", ".temp"}
                and entry.identity[3] < threshold and getattr(entry.path.lstat(), "st_file_attributes", 0) & 6 == 0)
    return tuple(islice(suitable, _MAX_TEMP_FILES))


def _cleanup(root: Path, entries: tuple[_File, ...], cancellation) -> dict:
    deleted, skipped = [], []
    with ExitStack() as stack:
        _hold_directory(stack, root, {})
        for entry in entries:
            if _cancelled(cancellation):
                break
            try:
                with ExitStack() as file_stack:
                    handle = _hold_file(file_stack, entry, mutable=True)
                    info = wt.BOOL(True)
                    _set_file_info(handle, 4, ct.byref(info), ct.sizeof(info))  # FileDispositionInfo.
            except (OSError, WindowsToolError):
                skipped.append(entry.path.name)
            else:
                deleted.append(entry.path.name)
    return {"deleted": deleted, "skipped_busy_or_changed": skipped, "cancelled": _cancelled(cancellation)}


def _foreground() -> _App:
    get_window = _native("user32", "GetForegroundWindow", wt.HWND)
    get_shell = _native("user32", "GetShellWindow", wt.HWND)
    visible = _native("user32", "IsWindowVisible", wt.BOOL, wt.HWND)
    minimized = _native("user32", "IsIconic", wt.BOOL, wt.HWND)
    handle = get_window()
    if not handle or handle == get_shell() or not visible(handle) or minimized(handle):
        raise WindowsToolError("Select a visible foreground application window before requesting the capture.")
    pid = _window_pid(handle)
    if not pid:
        raise WindowsToolError("Windows could not identify the foreground window.")
    with _open_process(pid) as process:
        created, image = _process_identity(process)
    return _App(pid, created, image, (handle,))


def _encode_capture(image):
    image.thumbnail((1920, 1080))
    with BytesIO() as output:
        image.save(output, format="PNG")
        return output.getvalue(), image.size


class _MonitorInfo(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]


def _monitor_bounds(window) -> tuple[int, int, int, int]:
    monitor_for = _native("user32", "MonitorFromWindow", wt.HMONITOR, wt.HWND, wt.DWORD)
    information = _native("user32", "GetMonitorInfoW", wt.BOOL, wt.HMONITOR, ct.POINTER(_MonitorInfo))
    monitor = monitor_for(window, 2)  # MONITOR_DEFAULTTONEAREST
    details = _MonitorInfo()
    details.size = ct.sizeof(details)
    if not monitor or not information(monitor, ct.byref(details)):
        raise WindowsToolError("Windows could not identify the active display.")
    rect = details.monitor
    if not (rect.right > rect.left and rect.bottom > rect.top
            and (rect.right - rect.left) * (rect.bottom - rect.top) <= 32_000_000):
        raise WindowsToolError("The active display is unavailable or exceeds the capture size limit.")
    return rect.left, rect.top, rect.right, rect.bottom


def _capture(workspace: Workspace, target: _App, cancellation) -> dict:
    from PIL import ImageGrab

    if _foreground() != target:
        raise WindowsToolError("The foreground window changed. Request a capture of the new window.")
    window = target.windows[0]
    affinity = wt.DWORD()
    display_affinity = _native("user32", "GetWindowDisplayAffinity", wt.BOOL, wt.HWND, ct.POINTER(wt.DWORD))
    if display_affinity(window, ct.byref(affinity)) and affinity.value:
        raise WindowsToolError("Windows marks the foreground window as protected from screen capture.")
    bounds = wt.RECT()
    bounds_for = _native("user32", "GetWindowRect", wt.BOOL, wt.HWND, ct.POINTER(wt.RECT))
    if not bounds_for(window, ct.byref(bounds)) or not 0 < (bounds.right - bounds.left) * (bounds.bottom - bounds.top) <= 32_000_000:
        raise WindowsToolError("The foreground window is unavailable or exceeds the capture size limit.")
    if _cancelled(cancellation):
        return {"cancelled": True}
    with ImageGrab.grab(window=window) as image:
        data, (width, height) = _encode_capture(image)
    if _foreground() != target:
        raise WindowsToolError("The foreground changed during capture. No capture was saved.")
    if _cancelled(cancellation):
        return {"cancelled": True}
    path = workspace.write_capture(data, filename=f"screen-{uuid4().hex}.png")
    return {"path": path, "width": width, "height": height, "application": target.image.name,
            "private_image": data}


class WindowsTools:
    """Bind Windows operations to a one-time, unmodifiable preview."""

    def __init__(self, workspace: Workspace):
        self.workspace = workspace
        self._lock = RLock()
        self._pending: dict[str, tuple[WindowsAction, float, Any]] = {}
        self._undo: dict[str, tuple[str, Path, tuple[_Move, ...]]] = {}

    def capture_monitor(self, cancellation) -> dict:
        """Capture the single display containing the current foreground window."""
        if os.name != "nt":
            raise WindowsToolError("Snap Screen is available in the Windows desktop app.")
        from PIL import ImageGrab

        if _cancelled(cancellation):
            return {"cancelled": True}
        target = _foreground()
        window = target.windows[0]
        affinity = wt.DWORD()
        display_affinity = _native("user32", "GetWindowDisplayAffinity", wt.BOOL, wt.HWND, ct.POINTER(wt.DWORD))
        if display_affinity(window, ct.byref(affinity)) and affinity.value:
            raise WindowsToolError("Windows marks the foreground window as protected from screen capture.")
        set_awareness = _native("user32", "SetThreadDpiAwarenessContext", ct.c_void_p, ct.c_void_p)
        previous = set_awareness(ct.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        try:
            bounds = _monitor_bounds(window)
            with ImageGrab.grab(bbox=bounds, all_screens=True) as image:
                data, (width, height) = _encode_capture(image)
        finally:
            if previous:
                set_awareness(previous)
        if _foreground() != target:
            raise WindowsToolError("The foreground changed during capture. No capture was saved.")
        if _cancelled(cancellation):
            return {"cancelled": True}
        path = self.workspace.write_capture(data, filename="screen")
        return {"path": path, "width": width, "height": height, "private_image": data}

    def specs(self) -> list[dict]:
        if os.name != "nt":
            return []
        return [{"action": action, "description": description, "parameters": json.loads(json.dumps(parameters)),
                 "needs_approval": needs_approval, "private": private}
                for action, (description, parameters, needs_approval, private) in _SPECS.items()]

    def prepare(self, action: str, arguments: dict) -> WindowsAction:
        if os.name != "nt" or not isinstance(action, str) or action not in _SPECS:
            raise WindowsToolError("This Windows tool is unavailable.")
        description, parameters, needs_approval, private = _SPECS[action]
        if (not isinstance(arguments, dict) or arguments.keys() - parameters["properties"].keys()
                or not set(parameters["required"]) <= arguments.keys()):
            raise WindowsToolError("The Windows operation has missing or unsupported arguments.")
        try:
            preview, binding = self._prepare(action, arguments)
        except OSError as exc:
            raise WindowsToolError("Windows could not inspect a selected file, folder, or application.") from exc
        nonce = uuid4().hex
        prepared = WindowsAction(action, needs_approval,
                                 json.dumps({"action": action, "description": description, **preview}), private, nonce)
        with self._lock:
            now = monotonic()
            self._pending = {key: item for key, item in self._pending.items() if item[1] > now}
            while len(self._pending) >= 64:
                self._pending.pop(next(iter(self._pending)))
            self._pending[nonce] = (prepared, now + 300, binding)
        return prepared

    def _prepare(self, action, arguments):
        if action in {"network_repair", "pc_system_repair"}:
            operation = arguments["operation"]
            if not isinstance(operation, str):
                raise WindowsToolError("Choose one of the listed repair operations.")
            commands, impact, adapter = _repair_commands(operation, action, arguments)
            command = list(commands[0]) if len(commands) == 1 else [list(argv) for argv in commands]
            preview = {"target": adapter[0] if adapter else "This Windows PC", "command": command, "impact": impact}
            return preview, (commands, operation, adapter)
        if action == "pc_close_app":
            pid = arguments["pid"]
            force = arguments.get("force", False)
            if type(pid) is not int or pid <= 4 or type(force) is not bool:
                raise WindowsToolError("Choose one exact positive application PID from PC health.")
            with _open_process(pid) as handle:
                app = _verified_app(pid, handle)
            command = {"operation": "TerminateProcess" if force else "WM_CLOSE", "pid": pid,
                       "window_handles": list(app.windows)}
            impact = ("Terminate this application immediately. Unsaved work may be lost." if force else
                      "Request a graceful close. The application may prompt to save its work.")
            return {"target": f"{app.image} (PID {pid})", "command": command, "impact": impact}, (app, force)
        if action == "pc_cleanup_temp":
            folder = _temp_root()
            files = _temp_plan(folder)
            return {"target": str(folder), "files": [str(item.path) for item in files],
                    "impact": "Delete precisely the listed .tmp and .temp files older than seven days."}, (folder, files)
        if action in {"organizer_preview", "organizer_move"}:
            root_name = arguments["root"]
            if not isinstance(root_name, str):
                raise WindowsToolError("Choose Desktop or Downloads.")
            root = _allowed_root(_known_folder(root_name))
            if action == "organizer_preview":
                return {"target": str(root), "impact": "Read top-level filenames and compare candidate duplicate contents."}, (root_name, root)
            moves = _prepare_moves(root, arguments["moves"])
            return self._move_preview(root, moves), (root_name, root, moves, None)
        if action == "organizer_undo":
            receipt = arguments["receipt"]
            if not isinstance(receipt, str) or not re.fullmatch(r"[0-9a-f]{32}", receipt):
                raise WindowsToolError("Choose a valid organizer receipt.")
            with self._lock:
                prior = self._undo.get(receipt)
            if prior is None:
                raise WindowsToolError("The organizer receipt is no longer available.")
            root_name, root, moves = prior
            return self._move_preview(root, moves), (root_name, root, moves, receipt)
        if action == "screen_capture":
            app = _foreground()
            return {"target": app.image.name, "pid": app.pid, "impact": "Save one private foreground window PNG to the workspace."}, app
        return {"target": "This Windows PC", "impact": "Collect local diagnostics."}, None

    @staticmethod
    def _move_preview(root, moves):
        return {"target": str(root), "moves": [{"from": str(item.source.path), "to": str(item.destination)} for item in moves],
                "impact": "Move the exact files without overwriting any destination. A receipt allows reversal in this session."}

    def discard(self, prepared: WindowsAction):
        """Retire an approval request the caller declined or abandoned."""
        if isinstance(prepared, WindowsAction):
            with self._lock:
                issued = self._pending.get(prepared._nonce)
                if issued is not None and issued[0] is prepared:
                    del self._pending[prepared._nonce]

    def execute(self, prepared: WindowsAction, *, approved=False, cancellation=None, offline=False) -> dict:
        if not isinstance(prepared, WindowsAction):
            raise WindowsToolError("Prepare a Windows operation before executing it.")
        with self._lock:
            issued = self._pending.get(prepared._nonce)
            if issued is None or issued[0] is not prepared or issued[1] <= monotonic():
                raise WindowsToolError("This reviewed Windows operation expired or was already used.")
            if prepared.needs_approval and approved is not True:
                raise WindowsToolError("Approve this exact Windows operation before executing it.")
            del self._pending[prepared._nonce]
        if _cancelled(cancellation):
            return {"cancelled": True}
        try:
            return self._execute(prepared.action, issued[2], cancellation, offline)
        except OSError as exc:
            if getattr(exc, "winerror", None) in {5, 740}:
                raise WindowsToolError("Windows denied access or requires an administrator. No elevation was attempted.") from exc
            raise WindowsToolError("Windows could not complete the reviewed operation.") from exc

    def _execute(self, action, binding, cancellation, offline) -> dict:
        if action == "network_diagnose":
            return _network(cancellation, offline=offline)
        if action == "pc_health":
            return _health(cancellation)
        if action == "pc_close_app":
            app, force = binding
            return _close_app(app, force, cancellation)
        if action == "pc_cleanup_temp":
            root, entries = binding
            return _cleanup(root, entries, cancellation)
        if action in {"network_repair", "pc_system_repair"}:
            commands, operation, adapter = binding
            if offline and (action == "network_repair" or operation == "repair_component_store"):
                raise WindowsToolError("Offline Vault keeps this Windows repair disabled.")
            if adapter and _repair_adapter(adapter[0], operation, cancellation) != adapter:
                raise WindowsToolError("The selected physical network adapter changed. Prepare a new repair.")
            result = _run_repair(commands, cancellation, timeout=900 if action == "pc_system_repair" else 30, adapter=adapter)
            if result.get("exit_code") not in {None, 0} and not result.get("cancelled"):
                result["note"] = "Windows may require an administrator for this operation. No elevation was attempted."
            return result
        if action == "organizer_preview":
            root_name, root = binding
            if _allowed_root(_known_folder(root_name)) != root:
                raise WindowsToolError("The Windows user folder changed. Prepare a new preview.")
            return _preview_organization(root, cancellation)
        if action in {"organizer_move", "organizer_undo"}:
            return self._apply_moves(binding, cancellation)
        if action == "screen_capture":
            return _capture(self.workspace, binding, cancellation)
        raise WindowsToolError("The Windows operation is unknown.")

    def _apply_moves(self, binding, cancellation):
        root_name, root, moves, previous_receipt = binding
        with self._lock:
            if _allowed_root(_known_folder(root_name)) != root:
                raise WindowsToolError("The Windows user folder changed. Prepare the moves again.")
            if previous_receipt and previous_receipt not in self._undo:
                raise WindowsToolError("The organizer receipt is no longer available.")
            reverse, created, error, cancelled = _mutate_files(moves, cancellation)
            if previous_receipt:
                moved = {item.destination for item in reverse}
                remaining = tuple(item for item in moves if item.source.path not in moved)
                if remaining:
                    self._undo[previous_receipt] = (root_name, root, remaining)
                else:
                    del self._undo[previous_receipt]
            new_receipt = uuid4().hex if reverse else None
            if new_receipt:
                self._undo[new_receipt] = (root_name, root, tuple(reverse))
            while len(self._undo) > 40:
                self._undo.pop(next(iter(self._undo)))
        result = {"moved": [{"from": str(item.destination), "to": str(item.source.path)} for item in reversed(reverse)],
                  "folders_created": created, "receipt": new_receipt, "cancelled": cancelled}
        if error:
            result["error"] = error
        return result
