"""Allowlisted, lazy MCP tools with a bounded stdio client and jailed workspace reads."""

import asyncio
import base64
import ctypes as ct
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import zlib
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Lock
from time import monotonic
from typing import Any
from uuid import uuid4

from local_state import PROJECT_DIR
from osint_defense_mcp import EXTERNAL as DEFENSE_EXTERNAL
from osint_defense_mcp import SERVER_ID as DEFENSE_SERVER
from osint_defense_mcp import TOOLS as DEFENSE_TOOLS
from osint_defense_mcp import execute as execute_defense
from osint_defense_mcp import normalize as normalize_defense
from privacy import DEFAULT_REDACTOR, SecretRedactor, sensitive_text
from tools import Workspace, WorkspaceError
from windows_backend import _kernel, listeners


class MCPError(ValueError):
    """A configured MCP tool was unavailable or violated the local trust boundary."""


_REGISTRY = "https://registry.npmjs.org/"
_CONFIG = PROJECT_DIR / "mcp_servers.json"
_WIRE_BYTES = 256 * 1024
_RESULT_CHARS = 16_000
_REQ_BYTES = 24_000
_APPROVAL_TTL = 240
_SDK_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
_NPM_ALLOWED = {
    "context7": ("@upstash/context7-mcp", "dist/index.js"),
    "chrome_devtools": ("chrome-devtools-mcp", "out/Default/gen/src/bin/chrome-devtools-mcp.js"),
    "sequential_thinking": ("@modelcontextprotocol/server-sequential-thinking", "dist/index.js"),
}
_LOCAL = {"workspace_files": "Workspace Filesystem", "workspace_git": "Workspace Git",
          DEFENSE_SERVER: "OSINT & Defensive Audit"}
_CHROME_ARGS = ("--no-usage-statistics", "--no-performance-crux", "--no-page-id-routing")
_PRIVATE_NAME = re.compile(r"(?i)(?:^\.env(?:\.|$)|^\.npmrc$|^\.ssh$|^\.aws$|^\.git$|^id_(?:rsa|ed25519|ecdsa)(?:\.|$)|"
                           r"^credentials?(?:\.|$)|^secrets?(?:\.|$)|\.(?:key|pem|pfx|p12)$)")
_LIBRARY = re.compile(r"[A-Za-z0-9_@][A-Za-z0-9_/+.@-]{0,99}\Z")
_LIBRARY_ID = re.compile(r"/[A-Za-z0-9_@.+-]+(?:/[A-Za-z0-9_@.+-]+){1,3}\Z")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_REF = re.compile(r"refs/(?:heads|tags)/[A-Za-z0-9_.+/-]{1,170}\Z")
_PREVIEW_URI = re.compile(r"data:text/html;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)


def _string(maximum):
    return {"type": "string", "minLength": 1, "maxLength": maximum}


def _schema(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required), "additionalProperties": False}


_TOOL_SPECS = {
    DEFENSE_SERVER: DEFENSE_TOOLS,
    "context7": {
        "resolve-library-id": ("Find the public documentation ID of a named library.",
                               _schema({"libraryName": _string(100), "query": _string(300)}, ("libraryName", "query"))),
        "query-docs": ("Fetch public library documentation using a library ID.",
                       _schema({"libraryId": _string(140), "query": _string(300), "version": _string(50)}, ("libraryId", "query"))),
    },
    "chrome_devtools": {
        "list_console_messages": ("Read console diagnostics from an isolated workspace HTML preview.",
                                  _schema({"path": _string(240)}, ("path",))),
        "list_network_requests": ("Read request diagnostics from an isolated offline workspace HTML preview.",
                                  _schema({"path": _string(240)}, ("path",))),
    },
    "sequential_thinking": {
        "sequentialthinking": ("Record a short action step in a task plan.",
                               _schema({"thought": _string(500), "thoughtNumber": {"type": "integer", "minimum": 1, "maximum": 12},
                                        "totalThoughts": {"type": "integer", "minimum": 1, "maximum": 12},
                                        "nextThoughtNeeded": {"type": "boolean"}},
                                       ("thought", "thoughtNumber", "totalThoughts", "nextThoughtNeeded"))),
    },
    "workspace_files": {
        "list_files": ("List accessible relative files in SuperAI Workspace.", _schema()),
        "read_file": ("Read one UTF-8 file in SuperAI Workspace.", _schema({"path": _string(240)}, ("path",))),
    },
    "workspace_git": {
        "read_head": ("Read a Workspace repository's current Git reference and commit ID.",
                      _schema({"repository": _string(240)})),
        "recent_commits": ("Read bounded recent commit subjects from locally available Git objects.",
                           _schema({"repository": _string(240), "limit": {"type": "integer", "minimum": 1, "maximum": 10}})),
    },
}


@dataclass(frozen=True, slots=True)
class _Server:
    id: str
    label: str
    transport: str
    package: str = ""
    version: str = ""
    entry: str = ""
    integrity: str = ""

    @property
    def package_key(self):
        return f"{self.package}@{self.version}"

    @property
    def external(self):
        return self.id == "context7"


@dataclass(frozen=True, slots=True)
class PreparedMCP:
    server: str
    tool: str
    requires_approval: bool
    _preview: str
    _nonce: str

    @property
    def preview(self) -> dict:
        return json.loads(self._preview)


@dataclass(frozen=True, slots=True)
class NodeRuntime:
    node: Path
    npm: Path
    npx: Path


def _mapping(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Repeated JSON object member")
        result[key] = value
    return result


def _bad_number(_value):
    raise ValueError("Nonfinite JSON number")


def _json(raw) -> Any:
    return json.loads(raw, object_pairs_hook=_mapping, parse_constant=_bad_number)


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise MCPError("The MCP metadata exceeded its size limit.")
    return data


def load_mcp_config(path: Path = _CONFIG) -> dict[str, _Server]:
    configured = {key: _Server(key, label, "local") for key, label in _LOCAL.items()}
    try:
        entries = _json(_read_bounded(path, 32_000))["servers"]
        if not isinstance(entries, dict):
            raise TypeError("Invalid server registry")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return configured
    for server_id, (package, entry) in _NPM_ALLOWED.items():
        record = entries.get(server_id)
        if (not isinstance(record, dict) or set(record) != {"label", "transport", "package", "version", "entry", "integrity"}
                or record["transport"] != "stdio" or record["package"] != package or record["entry"] != entry):
            continue
        label, version, integrity = (record[key] for key in ("label", "version", "integrity"))
        if (not all(isinstance(value, str) for value in (label, version, integrity)) or not 1 <= len(label) <= 60
                or not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", version)
                or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", integrity)):
            continue
        configured[server_id] = _Server(server_id, label, "stdio", package, version, entry, integrity)
    return configured


def find_node_runtime() -> NodeRuntime | None:
    """Locate the official standalone Windows runtime even before legacy shells refresh PATH."""
    if os.name != "nt":
        return None
    prefixes = [Path(os.environ[key]) / "nodejs" for key in ("ProgramW6432", "ProgramFiles") if os.environ.get(key)]
    for root in dict.fromkeys(prefixes):
        node = root / "node.exe"
        cli = root / "node_modules/npm/bin"
        npm, npx = cli / "npm-cli.js", cli / "npx-cli.js"
        if all(path.is_file() and not path.is_symlink() for path in (node, npm, npx)):
            return NodeRuntime(node=node, npm=npm, npx=npx)
    return None


def _tool_catalog(server: str) -> list[dict]:
    return [{"name": name, "description": description, "inputSchema": _json(json.dumps(schema))}
            for name, (description, schema) in _TOOL_SPECS.get(server, {}).items()]


def _external_tool(server, tool):
    return server == "context7" or (server == DEFENSE_SERVER and tool in DEFENSE_EXTERNAL)


def _validate_args(server: str, tool: str, arguments: dict) -> dict:
    pair = _TOOL_SPECS.get(server, {}).get(tool)
    if pair is None or not isinstance(arguments, dict):
        raise MCPError("This MCP tool is unavailable.")
    schema = pair[1]
    if not set(schema["required"]) <= arguments.keys() <= schema["properties"].keys():
        raise MCPError("The MCP tool arguments were missing or not allowed.")
    result = {}
    for key, value in arguments.items():
        rule = schema["properties"][key]
        if rule["type"] == "string":
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= rule["maxLength"] or "\0" in value:
                raise MCPError("An MCP argument failed its text limit.")
            result[key] = value.strip()
        elif rule["type"] == "integer":
            if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                raise MCPError("An MCP number was outside its allowed range.")
            result[key] = value
        else:
            if type(value) is not bool:
                raise MCPError("An MCP flag must be true or false.")
            result[key] = value
    if server == "context7":
        pattern, key = (_LIBRARY, "libraryName") if tool == "resolve-library-id" else (_LIBRARY_ID, "libraryId")
        if not pattern.fullmatch(result[key]) or ".." in result[key]:
            raise MCPError("Context7 accepts public package names and documentation IDs only.")
    elif server == DEFENSE_SERVER:
        try:
            result = normalize_defense(tool, result)
        except ValueError as exc:
            raise MCPError(str(exc)) from exc
    return result


def _cancelled(cancellation):
    return cancellation is not None and cancellation.cancelled


async def _bounded(awaitable, deadline: float, cancellation):
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            if _cancelled(cancellation):
                raise MCPError("The MCP operation was stopped.")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise MCPError("The MCP operation timed out.")
            done, _ = await asyncio.wait({task}, timeout=min(.08, remaining))
            if done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class _JobLimits(ct.Structure):
    _fields_ = [("per_process_time", ct.c_longlong), ("per_job_time", ct.c_longlong), ("flags", wt.DWORD),
                ("minimum_working_set", ct.c_size_t), ("maximum_working_set", ct.c_size_t), ("max_processes", wt.DWORD),
                ("affinity", ct.c_size_t), ("priority", wt.DWORD), ("scheduling", wt.DWORD)]


class _JobExtended(ct.Structure):
    _fields_ = [("basic", _JobLimits), ("io", ct.c_ulonglong * 6), ("process_memory", ct.c_size_t),
                ("job_memory", ct.c_size_t), ("peak_process", ct.c_size_t), ("peak_job", ct.c_size_t)]


class _StartupInfo(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("reserved", wt.LPWSTR), ("desktop", wt.LPWSTR), ("title", wt.LPWSTR),
                ("x", wt.DWORD), ("y", wt.DWORD), ("width", wt.DWORD), ("height", wt.DWORD),
                ("columns", wt.DWORD), ("rows", wt.DWORD), ("fill", wt.DWORD), ("flags", wt.DWORD),
                ("show", wt.WORD), ("extra_size", wt.WORD), ("extra", ct.c_void_p),
                ("input", wt.HANDLE), ("output", wt.HANDLE), ("error", wt.HANDLE)]


class _ProcessInfo(ct.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


class _JobAccounting(ct.Structure):
    _fields_ = [("user_time", ct.c_longlong), ("kernel_time", ct.c_longlong),
                ("period_user_time", ct.c_longlong), ("period_kernel_time", ct.c_longlong),
                ("page_faults", wt.DWORD), ("total_processes", wt.DWORD), ("active_processes", wt.DWORD),
                ("terminated_processes", wt.DWORD)]


def _assign_job(pid: int) -> int | None:
    if os.name != "nt":
        return None
    create = _kernel("CreateJobObjectW", wt.HANDLE, ct.c_void_p, wt.LPCWSTR)
    job = create(None, None)
    close = _kernel("CloseHandle", wt.BOOL, wt.HANDLE)
    if not job:
        raise MCPError("Windows could not contain the MCP process tree.")
    opened = None
    try:
        configure = _kernel("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
        assign = _kernel("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
        open_process = _kernel("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
        limits = _JobExtended()
        limits.basic.flags = 0x2000 | 0x8 | 0x200  # Kill on close, bound process count and committed memory.
        limits.basic.max_processes = 24
        limits.job_memory = 2 * 1024 * 1024 * 1024
        opened = open_process(0x0101, False, pid)
        if not opened or not configure(job, 9, ct.byref(limits), ct.sizeof(limits)) or not assign(job, opened):
            raise MCPError("Windows refused to contain the MCP process tree.")
    except Exception:
        close(job)
        raise
    finally:
        if opened:
            close(opened)
    return job


@asynccontextmanager
async def _process(argv: tuple[str, ...], cwd: Path, env: dict[str, str], *, stdin=True,
                   stdout=True) -> AsyncIterator[asyncio.subprocess.Process]:
    try:
        child = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env,
            stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if stdout else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, limit=_WIRE_BYTES + 1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, NotImplementedError) as exc:
        raise MCPError("The approved MCP subprocess could not start.") from exc
    job = None
    try:
        job = _assign_job(child.pid)
        yield child
    finally:
        if child.stdin is not None:
            child.stdin.close()
        if job:
            _kernel("CloseHandle", wt.BOOL, wt.HANDLE)(job)
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        if child.stdout is not None:
            try:
                await asyncio.wait_for(child.stdout.read(_WIRE_BYTES), timeout=1)
            except TimeoutError:
                pass
        try:
            await asyncio.wait_for(child.wait(), timeout=1)
        except TimeoutError:
            pass


@asynccontextmanager
async def _chrome_process(command: tuple[str, ...], home: Path, environment: dict[str, str]):
    """Attach the fresh Chrome process to its kill-on-close job before any child can start."""
    startup = _StartupInfo()
    startup.size = ct.sizeof(startup)
    process = _ProcessInfo()
    arguments = ct.create_unicode_buffer(subprocess.list2cmdline(command))
    env = ct.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in
                                  sorted(environment.items(), key=lambda item: item[0].casefold())) + "\0\0")
    start = _kernel("CreateProcessW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, ct.c_void_p, ct.c_void_p,
                    wt.BOOL, wt.DWORD, ct.c_void_p, wt.LPCWSTR, ct.POINTER(_StartupInfo), ct.POINTER(_ProcessInfo))
    if not start(command[0], arguments, None, None, False, 0x400 | 4 | 0x08000000, env, str(home),
                 ct.byref(startup), ct.byref(process)):
        raise MCPError("Windows could not start the isolated diagnostic browser.")
    close = _kernel("CloseHandle", wt.BOOL, wt.HANDLE)
    wait = _kernel("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    resume = _kernel("ResumeThread", wt.DWORD, wt.HANDLE)
    job = None
    try:
        job = _assign_job(process.pid)
        if not job or resume(process.thread) == 0xFFFFFFFF:
            raise MCPError("Windows could not contain the isolated diagnostic browser.")
        yield process.pid, lambda: wait(process.process, 0) == 0x102
    finally:
        try:
            if job:
                _kernel("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)(job, 1)
                query = _kernel("QueryInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p,
                                wt.DWORD, ct.c_void_p)
                counts = _JobAccounting()
                deadline = monotonic() + 1.5
                while monotonic() < deadline and query(job, 1, ct.byref(counts), ct.sizeof(counts), None):
                    if counts.active_processes == 0:
                        break
                    await asyncio.sleep(.04)
            elif wait(process.process, 0) == 0x102:
                _kernel("TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)(process.process, 1)
        finally:
            if job:
                close(job)
            close(process.thread)
            close(process.process)


@asynccontextmanager
async def _private_scratch(cache: Path):
    directory = tempfile.TemporaryDirectory(dir=cache, prefix=".run-")
    try:
        yield Path(directory.name)
    finally:
        for delay in (.04, .12, .25):
            try:
                directory.cleanup()
                break
            except PermissionError:
                await asyncio.sleep(delay)
        else:
            directory.cleanup()


class _Stdio:
    def __init__(self, child, deadline, cancellation):
        self.child = child
        self.deadline = deadline
        self.cancellation = cancellation
        self.next_id = 1

    async def _send(self, request):
        if self.child.stdin is None:
            raise MCPError("The MCP command input is unavailable.")
        raw = json.dumps({"jsonrpc": "2.0", **request}, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
        if len(raw) > _REQ_BYTES:
            raise MCPError("The MCP request exceeded its size limit.")
        try:
            self.child.stdin.write(raw)
            await _bounded(self.child.stdin.drain(), self.deadline, self.cancellation)
        except (OSError, RuntimeError) as exc:
            raise MCPError("The MCP server closed before receiving a request.") from exc

    async def request(self, method, params):
        if self.child.stdout is None:
            raise MCPError("The MCP command output is unavailable.")
        identifier = self.next_id
        self.next_id += 1
        await self._send({"id": identifier, "method": method, "params": params})
        for _ in range(32):
            try:
                raw = await _bounded(self.child.stdout.readline(), self.deadline, self.cancellation)
                if not raw.endswith(b"\n") or len(raw) > _WIRE_BYTES:
                    raise ValueError("Incomplete or oversized MCP frame")
                value = _json(raw.decode("utf-8", errors="strict"))
            except MCPError:
                raise
            except (OSError, ValueError, UnicodeError, RecursionError) as exc:
                raise MCPError("The MCP server returned invalid or oversized UTF-8 JSON.") from exc
            if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
                raise MCPError("The MCP server returned an invalid JSON-RPC envelope.")
            if "method" in value:
                if ("id" not in value and value["method"] in {"notifications/progress", "notifications/message",
                                                             "notifications/tools/list_changed"}):
                    continue
                raise MCPError("The MCP server requested a client capability that is not available.")
            if type(value.get("id")) is not int or value["id"] != identifier:
                raise MCPError("The MCP response did not match the outstanding request.")
            if "error" in value or not isinstance(value.get("result"), dict):
                raise MCPError("The MCP server could not complete the selected operation.")
            return value["result"]
        raise MCPError("The MCP server sent too many notifications.")

    async def initialize(self):
        result = await self.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "SuperAI", "version": "1"}})
        if (result.get("protocolVersion") not in _SDK_VERSIONS or not isinstance(result.get("capabilities"), dict)
                or not isinstance(result["capabilities"].get("tools"), dict)):
            raise MCPError("The MCP server did not negotiate a supported tools protocol.")
        await self._send({"method": "notifications/initialized"})


def _child_env(home: Path, node: Path) -> dict[str, str]:
    system = os.environ.get("SystemRoot", r"C:\Windows")
    return {"SystemRoot": system, "WINDIR": system, "PATH": os.pathsep.join((str(node.parent), str(Path(system) / "System32"))),
            "USERPROFILE": str(home), "APPDATA": str(home), "LOCALAPPDATA": str(home), "TEMP": str(home), "TMP": str(home),
            "PYTHONUTF8": "1", "DISABLE_THOUGHT_LOGGING": "true", "CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS": "true",
            "NPM_CONFIG_USERCONFIG": str(home / "empty.user.npmrc"), "NPM_CONFIG_GLOBALCONFIG": str(home / "empty.global.npmrc"),
            "NPM_CONFIG_REGISTRY": _REGISTRY, "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            "NPM_CONFIG_FETCH_RETRIES": "0", "NPM_CONFIG_PROGRESS": "false"}


def _plain(path: Path, directory=False) -> bool:
    try:
        entry = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & 0x400:
        return False
    return stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1


def _lock_digest(stage: Path, server: _Server) -> str:
    lock = stage / "package-lock.json"
    if not _plain(lock):
        raise MCPError("The package installation did not produce a verified lock file.")
    raw = _read_bounded(lock, 4 * 1024 * 1024)
    try:
        records = _json(raw)["packages"]
        root = records.get(f"node_modules/{server.package}")
        if not isinstance(root, dict) or root.get("version") != server.version or root.get("integrity") != server.integrity:
            raise ValueError("Registry artifact does not match the pinned version")
        for key, item in records.items():
            if key and (not key.startswith("node_modules/") or not isinstance(item, dict)
                        or not str(item.get("resolved", "")).startswith(_REGISTRY)
                        or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", str(item.get("integrity", "")))):
                raise ValueError("Package origin was not restricted to registry artifacts with SHA-512 integrity")
    except (ValueError, KeyError, AttributeError, TypeError, RecursionError) as exc:
        raise MCPError("The MCP package lock did not match the approved registry artifacts.") from exc
    return hashlib.sha256(raw).hexdigest()


def _package_entry(stage: Path, server: _Server) -> Path:
    path = stage
    parts = ("node_modules", *server.package.split("/"), *server.entry.split("/"))
    for part in parts[:-1]:
        path /= part
        if not _plain(path, directory=True):
            raise MCPError("An MCP package directory was missing or pointed outside its private cache.")
    path /= parts[-1]
    if not _plain(path):
        raise MCPError("The verified MCP package entry is unavailable.")
    return path


async def _npm(runtime: NodeRuntime, stage: Path, args: tuple[str, ...], deadline, cancellation):
    command = (str(runtime.node), str(runtime.npm), *args)
    async with _process(command, stage, _child_env(stage, runtime.node), stdin=False) as child:
        if child.stdout is None:
            raise MCPError("The npm validation output is unavailable.")
        size = 0
        while data := await _bounded(child.stdout.read(8192), deadline, cancellation):
            size += len(data)
            if size > 1024 * 1024:
                raise MCPError("npm validation exceeded its output limit.")
        if await _bounded(child.wait(), deadline, cancellation) != 0:
            raise MCPError("The approved npm registry package could not be installed or verified.")


def _relative(value: str, *, protected=True) -> str:
    raw = value.replace("\\", "/")
    parts = raw.split("/")
    if (raw.startswith("/") or any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in parts)
            or any(char in raw for char in (":", "\0"))):
        raise MCPError("Use a relative path confined to SuperAI Workspace.")
    if protected and any(_PRIVATE_NAME.search(part) for part in parts):
        raise MCPError("Credential and Git internals are excluded from workspace file tools.")
    return "/".join(parts)


def _workspace_bytes(workspace: Workspace, relative: str, limit: int) -> bytes:
    try:
        with workspace._lock, workspace._open_file(relative) as (_, source):
            data = source.read(limit + 1)
    except (WorkspaceError, OSError) as exc:
        raise MCPError("The requested Workspace file is unavailable.") from exc
    if len(data) > limit:
        raise MCPError("The selected Workspace file exceeds the MCP read limit.")
    return data


def _workspace_text(workspace, relative, limit):
    try:
        return _workspace_bytes(workspace, relative, limit).decode("utf-8-sig")
    except UnicodeError as exc:
        raise MCPError("The Workspace MCP reader accepts UTF-8 text files only.") from exc


def _git_head(workspace: Workspace, repository: str) -> tuple[str, str | None, str | None]:
    folder = f"{_relative(repository)}/.git" if repository not in {"", "."} else ".git"
    try:
        if not workspace._path(folder).is_dir():
            raise MCPError("This path has no ordinary .git directory inside Workspace.")
    except (WorkspaceError, OSError) as exc:
        raise MCPError("This path has no ordinary .git directory inside Workspace.") from exc
    head = _workspace_text(workspace, f"{folder}/HEAD", 512).strip()
    if _OID.fullmatch(head):
        return folder, None, head
    ref = head.removeprefix("ref: ")
    if not head.startswith("ref: ") or not _REF.fullmatch(ref) or ".." in ref or "//" in ref:
        raise MCPError("The repository HEAD is not a safe local Git reference.")
    try:
        object_id = _workspace_text(workspace, f"{folder}/{ref}", 512).strip()
    except MCPError:
        try:
            packed = _workspace_text(workspace, f"{folder}/packed-refs", 64_000)
        except MCPError:
            packed = ""
        object_id = next((line.split(" ", 1)[0] for line in packed.splitlines() if line.endswith(" " + ref)), "")
    if object_id and not _OID.fullmatch(object_id):
        raise MCPError("The repository HEAD object ID is invalid.")
    return folder, ref, object_id or None


def _git(workspace: Workspace, tool: str, args: dict, redactor: SecretRedactor) -> dict:
    repository = args.get("repository", ".")
    folder, reference, current = _git_head(workspace, repository)
    result: dict[str, Any] = {"repository": repository, "reference": reference, "commit": current}
    if tool == "read_head":
        return result
    commits = []
    limited = False
    for _ in range(args.get("limit", 5)):
        if not current:
            break
        try:
            raw = _workspace_bytes(workspace, f"{folder}/objects/{current[:2]}/{current[2:]}", 96_000)
            decoded = zlib.decompressobj().decompress(raw, 96_001)
            kind, delimiter, value = decoded.partition(b"\0")
            header, separator, message = value.partition(b"\n\n")
            if not delimiter or not separator or len(decoded) > 96_000 or kind != b"commit " + str(len(value)).encode():
                raise ValueError("Invalid loose Git commit")
        except (MCPError, ValueError, zlib.error):
            limited = True
            break
        subject = next(iter(message.splitlines()), b"").decode("utf-8", errors="replace")[:300]
        commits.append({"id": current, "subject": redactor.text(subject)})
        parent = next((line[7:].decode("ascii", errors="ignore") for line in header.splitlines()
                       if line.startswith(b"parent ")), "")
        current = parent if _OID.fullmatch(parent) else None
    result.update(commits=commits, limited=limited)
    if limited:
        result["note"] = "History is limited to loose Git commit objects stored inside Workspace."
    return result


def _chrome_executable() -> Path | None:
    for environment in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if root := os.environ.get(environment):
            path = Path(root) / "Google/Chrome/Application/chrome.exe"
            if _plain(path):
                return path
    if root := os.environ.get("LOCALAPPDATA"):
        directory = Path(root) / "ms-playwright"
        if _plain(directory, directory=True):
            for package in sorted(directory.glob("chromium-*"), reverse=True):
                if not re.fullmatch(r"chromium-\d+", package.name) or not _plain(package, directory=True):
                    continue
                path = package / "chrome-win64/chrome.exe"
                if _plain(path.parent, directory=True) and _plain(path):
                    return path
    return None


@asynccontextmanager
async def _chrome_session(home: Path, runtime: NodeRuntime, cancellation):
    chrome = _chrome_executable()
    if chrome is None:
        raise MCPError("Install Google Chrome or Playwright Chromium to use isolated DevTools.")
    profile = home / "chrome-profile"
    profile.mkdir()
    local, roaming = home / "AppData/Local", home / "AppData/Roaming"
    local.mkdir(parents=True)
    roaming.mkdir()
    environment = {**_child_env(home, runtime.node), "LOCALAPPDATA": str(local), "APPDATA": str(roaming)}
    port_file = profile / "DevToolsActivePort"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocked_proxy:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            blocked_proxy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        blocked_proxy.bind(("127.0.0.1", 0))
        command = (str(chrome), f"--user-data-dir={profile}", "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0", "--headless", "--disable-background-networking", "--disable-extensions",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-quic",
            "--host-resolver-rules=MAP * ~NOTFOUND", f"--proxy-server=http://127.0.0.1:{blocked_proxy.getsockname()[1]}",
            "--proxy-bypass-list=<-loopback>", "about:blank")
        async with _chrome_process(command, home, environment) as (pid, running):
            deadline = monotonic() + 12
            while monotonic() < deadline and running() and not _cancelled(cancellation):
                if _plain(port_file):
                    try:
                        port_text, endpoint = _read_bounded(port_file, 200).decode("ascii").splitlines()
                        port = int(port_text)
                    except (OSError, ValueError):
                        await asyncio.sleep(.08)
                        continue
                    if (1024 <= port < 65536 and re.fullmatch(r"/devtools/browser/[0-9a-f-]{36}", endpoint)
                            and listeners(port) == {("127.0.0.1", pid)}):
                        yield f"ws://127.0.0.1:{port}{endpoint}"
                        return
                    raise MCPError("Chrome DevTools did not bind to the expected fresh loopback session.")
                await asyncio.sleep(.08)
            raise MCPError("The isolated Chrome DevTools session did not start.")


def _diagnostic_url(workspace: Workspace, path: str, redactor: SecretRedactor) -> str:
    path = _relative(path)
    if PurePosixPath(path).suffix.casefold() not in {".html", ".htm"}:
        raise MCPError("Choose a Workspace HTML file for an isolated DevTools report.")
    content = redactor.text(_workspace_text(workspace, path, 12_000))
    policy = '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; base-uri \'none\'; form-action \'none\'">'
    rendered = (policy + content).encode("utf-8")
    return "data:text/html;base64," + base64.b64encode(rendered).decode("ascii")


def _text_result(upstream: dict, redactor: SecretRedactor, *, chrome_preview=False) -> dict:
    if upstream.get("isError"):
        raise MCPError("The MCP server returned an error for the selected tool.")
    items = upstream.get("content")
    if not isinstance(items, list):
        raise MCPError("The MCP server returned an unsupported result.")
    remaining = _RESULT_CHARS
    content = []
    for item in items[:40]:
        if not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), str):
            continue
        text = _PREVIEW_URI.sub("[offline Workspace preview]", item["text"]) if chrome_preview else item["text"]
        fragment = redactor.text(text)[:remaining]
        content.append({"type": "text", "text": fragment})
        remaining -= len(fragment)
        if remaining <= 0:
            break
    return {"content": content, "untrusted": True, "truncated": remaining <= 0 or len(items) > 40}


class MCPBridge:
    """Manage only the reviewed MCP packages and read-only local tools."""

    def __init__(self, state_dir: Path, workspace: Workspace, *, browser=None):
        self.workspace = workspace
        self.browser = browser
        self._runtime: NodeRuntime | None = None
        self._runtime_checked = False
        self.cache = Path(state_dir) / "mcp-runtime"
        self._servers = load_mcp_config()
        self._pending: dict[str, tuple[PreparedMCP, float, dict, SecretRedactor]] = {}
        self._lock = Lock()
        self._stage_lock = asyncio.Lock()
        self._active: set[asyncio.Task] = set()
        self._closed = False

    @property
    def runtime(self) -> NodeRuntime | None:
        with self._lock:
            if not self._runtime_checked:
                self._runtime = find_node_runtime()
                self._runtime_checked = True
            return self._runtime

    @runtime.setter
    def runtime(self, value: NodeRuntime | None):
        with self._lock:
            self._runtime = value
            self._runtime_checked = True

    def _state(self, server: _Server, offline: bool) -> dict:
        if server.external and offline:
            state, reason = "offline", "Offline Vault keeps Context7 disabled."
        elif server.transport == "local":
            state, reason = "ready", ""
        elif self.runtime is None:
            state, reason = "unavailable", "The official Node.js and npm installation is unavailable."
        elif server.id == "chrome_devtools" and _chrome_executable() is None:
            state, reason = "unavailable", "An isolated Chromium executable is unavailable."
        elif _plain(self._stage_path(server) / ".verified"):
            state, reason = "ready", ""
        elif offline:
            state, reason = "offline", "This package has not been prepared for offline use."
        else:
            state, reason = "lazy", "The signed package will be verified before its first use."
        return {"id": server.id, "label": server.label, "transport": server.transport, "package": server.package,
                "version": server.version, "enabled": True, "external": server.external,
                "available": state in {"ready", "lazy"}, "status": state, "reason": reason, "tools": _tool_catalog(server.id)}

    def catalog(self, *, offline=False) -> list[dict]:
        return [self._state(server, offline) for server in self._servers.values()]

    def specs(self, *, offline=False) -> list[dict]:
        return [{"server": item["id"], "server_id": item["id"], "connection_id": f"mcp:{item['id']}",
                 "connection_label": item["label"], "tool": tool["name"], "action": tool["name"],
                 "description": tool["description"], "parameters": tool["inputSchema"],
                 "external": external, "requires_approval": external}
                for item in self.catalog(offline=offline) if item["available"] for tool in item["tools"]
                if not ((external := _external_tool(item["id"], tool["name"])) and offline)]

    async def discover(self, server: str, *, offline=False, cancellation=None) -> dict:
        if _cancelled(cancellation):
            raise MCPError("MCP discovery was stopped.")
        selected = self._servers.get(server)
        if selected is None:
            raise MCPError("This MCP server is not configured.")
        state = self._state(selected, offline)
        return {"server": state, "tools": state["tools"], "status": state["status"]}

    def prepare(self, server: str, tool: str, arguments: dict, *, offline=False, redactor=None) -> PreparedMCP:
        selected = self._servers.get(server)
        if self._closed or selected is None:
            raise MCPError("This MCP server is unavailable.")
        state = self._state(selected, offline)
        if not state["available"]:
            raise MCPError(state["reason"])
        args = _validate_args(server, tool, arguments)
        redactor = redactor if redactor is not None else DEFAULT_REDACTOR
        external = _external_tool(server, tool)
        if external and offline:
            raise MCPError("Offline Vault blocks that public lookup.")
        if selected.external and any(sensitive_text(value, redactor) for value in args.values()):
            raise MCPError("Context7 only receives clean public documentation queries.")
        if external and any(redactor.contains(value) for value in args.values() if isinstance(value, str)):
            raise MCPError("The public lookup cannot include a stored credential.")
        fields = [{"name": key, "value": value} for key, value in args.items()]
        target = {"dns_lookup": "Cloudflare DNS over HTTPS", "rdap_domain": "IANA and the public domain registry"}.get(tool, selected.label)
        preview = {"target": "Upstash Context7" if selected.external else target,
                   "command": f"{selected.label} / {tool}", "fields": fields,
                   "impact": "Send only the listed public lookup fields." if external else "Read bounded local information."}
        nonce = uuid4().hex
        request = PreparedMCP(server, tool, external, json.dumps(preview, ensure_ascii=False), nonce)
        with self._lock:
            now = monotonic()
            self._pending = {key: value for key, value in self._pending.items() if value[1] > now}
            while len(self._pending) >= 48:
                self._pending.pop(next(iter(self._pending)))
            self._pending[nonce] = (request, now + _APPROVAL_TTL, args, redactor)
        return request

    def discard(self, prepared: PreparedMCP):
        if isinstance(prepared, PreparedMCP):
            with self._lock:
                entry = self._pending.get(prepared._nonce)
                if entry and entry[0] is prepared:
                    del self._pending[prepared._nonce]

    async def close(self):
        self._closed = True
        with self._lock:
            self._pending.clear()
        active = [task for task in self._active if task is not asyncio.current_task()]
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    async def execute(self, prepared: PreparedMCP, *, approved=False, cancellation=None, offline=False) -> dict:
        if self._closed or not isinstance(prepared, PreparedMCP):
            raise MCPError("Prepare an allowed MCP operation before invoking it.")
        with self._lock:
            entry = self._pending.get(prepared._nonce)
            if entry is None or entry[0] is not prepared or monotonic() >= entry[1]:
                raise MCPError("The MCP approval expired or was already used.")
            if prepared.requires_approval and (offline or approved is not True):
                raise MCPError("Review and approve this exact public lookup.")
            del self._pending[prepared._nonce]
        if _cancelled(cancellation):
            raise MCPError("The MCP operation was stopped.")
        server = self._servers[prepared.server]
        args, redactor = entry[2], entry[3]
        if server.transport == "local":
            if server.id == DEFENSE_SERVER:
                result = await asyncio.to_thread(execute_defense, self.workspace, prepared.tool, args)
            elif server.id == "workspace_git":
                result = await asyncio.to_thread(_git, self.workspace, prepared.tool, args, redactor)
            elif prepared.tool == "read_file":
                path = _relative(args["path"])
                contents = await asyncio.to_thread(_workspace_text, self.workspace, path, _RESULT_CHARS)
                result = {"path": path, "text": redactor.text(contents)}
            else:
                result = {"files": [name for name in await asyncio.to_thread(self.workspace.list)
                                    if not any(_PRIVATE_NAME.search(part) for part in name.split("/"))][:150]}
            clean = redactor.data(result)
            if not isinstance(clean, dict):
                raise MCPError("The local MCP operation returned an invalid result.")
            return {**clean, "untrusted": True}
        if task := asyncio.current_task():
            self._active.add(task)
        try:
            return await self._server_call(server, prepared.tool, args, redactor, cancellation, offline)
        finally:
            if task:
                self._active.discard(task)

    def _stage_path(self, server):
        return self.cache / f"{server.id}-{server.version}"

    async def _stage(self, runtime: NodeRuntime, server: _Server, cancellation, offline):
        final = self._stage_path(server)
        async with self._stage_lock:
            if _plain(final, directory=True) and _plain(final / ".verified"):
                if _read_bounded(final / ".verified", 160).decode("ascii") == _lock_digest(final, server):
                    return final, _package_entry(final, server)
                raise MCPError("The cached MCP package changed after signature verification.")
            if offline:
                raise MCPError("This signed MCP package is not prepared for Offline Vault.")
            if _cancelled(cancellation):
                raise MCPError("Package preparation was stopped.")
            self.cache.mkdir(parents=True, exist_ok=True)
            if not _plain(self.cache, directory=True):
                raise MCPError("The private MCP cache is unavailable.")
            deadline = monotonic() + 80
            with tempfile.TemporaryDirectory(dir=self.cache, prefix=".verify-") as temporary:
                target = Path(temporary) / "package"
                target.mkdir()
                manifest = {"name": "superai-reviewed-mcp", "version": "1.0.0", "private": True,
                            "dependencies": {server.package: server.version}}
                (target / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
                await _npm(runtime, target, ("install", "--ignore-scripts", "--no-bin-links", "--no-audit",
                           "--no-fund", "--cache", str(self.cache / "registry-cache")), deadline, cancellation)
                digest = _lock_digest(target, server)
                await _npm(runtime, target, ("audit", "signatures", "--ignore-scripts", "--json",
                           "--cache", str(self.cache / "registry-cache")), deadline, cancellation)
                _package_entry(target, server)
                if _cancelled(cancellation):
                    raise MCPError("Package preparation was stopped.")
                (target / ".verified").write_text(digest, encoding="ascii")
                try:
                    target.rename(final)
                except FileExistsError as exc:
                    if not _plain(final / ".verified") or _lock_digest(final, server) != digest:
                        raise MCPError("Another MCP package cache is already present.") from exc
            return final, _package_entry(final, server)

    async def _server_call(self, server, tool, args, redactor, cancellation, offline):
        runtime = self.runtime
        if runtime is None:
            raise MCPError("The staged Node.js runtime is unavailable.")
        try:
            stage, entry = await self._stage(runtime, server, cancellation, offline)
            async with _private_scratch(self.cache) as home, AsyncExitStack() as stack:
                flags = ["--permission", f"--allow-fs-read={stage}", f"--allow-fs-read={home}", f"--allow-fs-write={home}"]
                settings = []
                if server.external or server.id == "chrome_devtools":
                    flags.append("--allow-net")
                if server.id == "chrome_devtools":
                    target = _diagnostic_url(self.workspace, args["path"], redactor)
                    endpoint = await stack.enter_async_context(_chrome_session(home, runtime, cancellation))
                    settings.extend((*_CHROME_ARGS, f"--ws-endpoint={endpoint}"))
                else:
                    target = ""
                child = await stack.enter_async_context(_process((str(runtime.node), *flags, str(entry), *settings),
                                                                home, _child_env(home, runtime.node)))
                protocol = _Stdio(child, monotonic() + 20, cancellation)
                await protocol.initialize()
                discovered = await protocol.request("tools/list", {})
                tool_rows = discovered.get("tools")
                if not isinstance(tool_rows, list) or len(tool_rows) > 512:
                    raise MCPError("The MCP server sent an invalid tool catalog.")
                names = {item.get("name") for item in tool_rows if isinstance(item, dict)
                         and isinstance(item.get("name"), str)}
                if tool not in names:
                    raise MCPError("The verified server did not expose the selected tool.")
                if target:
                    if "navigate_page" not in names:
                        raise MCPError("The isolated DevTools preview operation is unavailable.")
                    result = await protocol.request("tools/call", {"name": "navigate_page",
                                                     "arguments": {"type": "url", "url": target}})
                    if result.get("isError"):
                        raise MCPError("Chrome could not render the isolated Workspace preview.")
                    args = {"pageSize": 15}
                result = await protocol.request("tools/call", {"name": tool, "arguments": args})
                return _text_result(result, redactor, chrome_preview=bool(target))
        except OSError as exc:
            raise MCPError("The verified MCP runtime could not read its private configuration.") from exc
