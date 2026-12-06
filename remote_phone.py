"""Tailnet Serve configuration and independent password authentication."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from starlette.requests import HTTPConnection

TARGET = "http://127.0.0.1:8000"
CONFIG_NAME = ".superai_phone_access.json"
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2}ts\.net\Z")
_TAILNET_RANGES = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_VERIFY_INTERVAL = 10
_ATTEMPT_LIMIT = 5
_ATTEMPT_WINDOW = 10 * 60
_POWER_CHECK_INTERVAL = 2
_LOG = logging.getLogger(__name__)
_HTTPS_SETUP = "Enable HTTPS Certificates in Tailscale DNS settings, then check again."


class PhoneAccessError(ValueError):
    """An actionable, non-secret phone-access configuration error."""


class LoginRateLimited(PhoneAccessError):
    """The remote password attempt limit has been reached."""


@dataclass(frozen=True)
class PhoneSettings:
    enabled: bool = False
    host: str = ""
    salt: bytes = b""
    verifier: bytes = b""
    keep_awake: bool = False


@dataclass(frozen=True)
class PhonePeer:
    host: str
    login: str

    @property
    def origin(self) -> str:
        return "https://" + self.host


def _password_bytes(password: str) -> bytes:
    try:
        data = password.encode("utf-8")
    except UnicodeError as exc:
        raise PhoneAccessError("Choose a valid UTF-8 password.") from exc
    if len(password) < 8 or len(data) > 512 or not password.strip():
        raise PhoneAccessError("Choose an 8-digit or longer PIN, or a password of at least 8 characters.")
    return data


def _derive(password: bytes, salt: bytes) -> bytes:
    return hashlib.scrypt(password, salt=salt, n=2**15, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)


def _read_settings(path: Path) -> PhoneSettings:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096
                or getattr(info, "st_file_attributes", 0) & 0x400):
            return PhoneSettings()
        row = json.loads(path.read_text(encoding="utf-8"))
        host, enabled = row["host"], row["enabled"]
        keep_awake = row.get("keep_awake", False)
        salt, verifier = bytes.fromhex(row["salt"]), bytes.fromhex(row["verifier"])
        if (type(enabled) is not bool or type(keep_awake) is not bool
                or not isinstance(host, str) or (host and _HOST.fullmatch(host) is None)
                or len(salt) not in {0, 16} or len(verifier) != 2 * len(salt)
                or (enabled and not (host and verifier))):
            return PhoneSettings()
        return PhoneSettings(enabled, host, salt, verifier, keep_awake)
    except (OSError, ValueError, TypeError, KeyError):
        return PhoneSettings()


def _write_settings(path: Path, state: PhoneSettings) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".superai-phone-",
                                         delete=False) as handle:
            temporary = Path(handle.name)
            json.dump({"enabled": state.enabled, "host": state.host, "salt": state.salt.hex(),
                       "verifier": state.verifier.hex(), "keep_awake": state.keep_awake}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    except OSError as exc:
        raise PhoneAccessError("SuperAI could not save the local phone access settings.") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Tailscale:
    """Manage only SuperAI's private HTTPS root binding."""

    def __init__(self, executable: Path | None = None):
        self.executable = executable or Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale/tailscale.exe"

    def _run(self, *arguments: str, timeout: int = 10) -> str:
        if not self.executable.is_file():
            raise PhoneAccessError("Install and sign in to the Windows Tailscale app to enable phone access.")
        try:
            process = subprocess.run([str(self.executable), *arguments], stdin=subprocess.DEVNULL,
                                     capture_output=True, check=False,
                                     encoding="utf-8", errors="replace", timeout=timeout,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # nosec B603
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PhoneAccessError("Tailscale did not respond. Open the Tailscale app and check its status.") from exc
        if process.returncode:
            raise PhoneAccessError("Tailscale could not complete the request. Check its connection and private HTTPS settings.")
        return process.stdout

    def _json(self, *arguments: str) -> dict[str, Any]:
        raw = self._run(*arguments)
        try:
            value = json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            raise PhoneAccessError("Tailscale returned an unreadable status.") from exc
        if not isinstance(value, dict):
            raise PhoneAccessError("Tailscale returned an unreadable status.")
        return value

    def node(self) -> tuple[str, bool | None]:
        info = self._json("status", "--json")
        if info.get("BackendState") != "Running":
            raise PhoneAccessError("Connect this laptop to your tailnet in the Tailscale app.")
        self_info = info.get("Self")
        name = self_info.get("DNSName") if isinstance(self_info, dict) else None
        host = name.rstrip(".").lower() if isinstance(name, str) else ""
        if _HOST.fullmatch(host) is None:
            raise PhoneAccessError("Enable MagicDNS in your Tailscale tailnet to get a private phone address.")
        # The status field lists names eligible for a certificate, even before Serve provisions one.
        domains = info.get("CertDomains")
        https_ready = None
        if "CertDomains" in info:
            https_ready = isinstance(domains, list) and any(
                isinstance(domain, str) and domain.rstrip(".").lower() == host for domain in domains
            )
        return host, https_ready

    def hostname(self) -> str:
        return self.node()[0]

    def _root(self, host: str) -> tuple[bool, dict, Any]:
        endpoint = host + ":443"
        status = self._json("serve", "status", "--json")
        web = status.get("Web") or {}
        funnel = status.get("AllowFunnel") or {}
        if not isinstance(web, dict) or not isinstance(funnel, dict):
            raise PhoneAccessError("Tailscale returned an invalid Serve configuration.")
        entry = web.get(endpoint) or {}
        handlers = entry.get("Handlers") if isinstance(entry, dict) else None
        if handlers is None and not entry:
            handlers = {}
        if not isinstance(handlers, dict):
            raise PhoneAccessError("Tailscale returned an invalid Serve configuration.")
        return funnel.get(endpoint) is True, handlers, handlers.get("/")

    def verified(self, host: str) -> bool:
        current, https_ready = self.node()
        if current != host or https_ready is False:
            return False
        public, _, root = self._root(host)
        return not public and isinstance(root, dict) and root == {"Proxy": TARGET}

    def enable(self, host: str) -> bool:
        public, handlers, root = self._root(host)
        if public or (root is not None and root != {"Proxy": TARGET}):
            raise PhoneAccessError("Tailscale HTTPS already has a public or different root route. Existing routes were preserved.")
        if root is not None:
            return False
        if handlers:
            raise PhoneAccessError("Tailscale HTTPS already serves another app. Its routes were preserved.")
        self._run("serve", "--bg", "--https=443", "--set-path=/", TARGET, timeout=25)
        return True

    def disable(self, host: str) -> None:
        if self.hostname() != host:
            raise PhoneAccessError("The tailnet hostname changed. SuperAI phone login is off.")
        public, _handlers, root = self._root(host)
        if not public and root == {"Proxy": TARGET}:
            self._run("serve", "--bg", "--https=443", "--set-path=/", "off")


def _maintain_awake(is_enabled, finished: threading.Event) -> None:
    """Keep an AC-powered laptop awake for an opted-in, authenticated phone session."""
    import ctypes
    from ctypes import wintypes

    class PowerStatus(ctypes.Structure):
        _fields_ = [("ac", wintypes.BYTE), ("battery_flag", wintypes.BYTE),
                    ("battery_percent", wintypes.BYTE), ("system_status", wintypes.BYTE),
                    ("battery_life", wintypes.DWORD), ("battery_full_life", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_power = kernel.GetSystemPowerStatus
    get_power.argtypes = [ctypes.POINTER(PowerStatus)]
    get_power.restype = wintypes.BOOL
    set_execution = kernel.SetThreadExecutionState
    set_execution.argtypes = [wintypes.DWORD]
    set_execution.restype = wintypes.DWORD
    continuous = 0x80000000
    system_required = 0x00000001
    held = False
    power = PowerStatus()
    try:
        while not finished.is_set():
            wanted = bool(is_enabled() and get_power(ctypes.byref(power)) and power.ac == 1)
            if wanted != held:
                if not set_execution(continuous | (system_required if wanted else 0)):
                    raise ctypes.WinError(ctypes.get_last_error())
                held = wanted
            finished.wait(_POWER_CHECK_INTERVAL)
    except OSError:
        _LOG.warning("Windows did not accept the SuperAI phone sleep guard.")
    finally:
        if held:
            set_execution(continuous)


class RemotePhone:
    def __init__(self, state_dir: Path, tailscale: Tailscale | None = None):
        self._path = Path(state_dir) / CONFIG_NAME
        self._settings = _read_settings(self._path)
        self._tailscale = tailscale or Tailscale()
        self._lock = threading.RLock()
        self._attempts: dict[bytes, list[float]] = {}
        self._recent_failures: list[float] = []
        self._verified_until = 0.0
        self._serving = False
        self._presence_lock = threading.Lock()
        self._connected = 0
        self._awake_stop: threading.Event | None = None

    def _verify_cached(self) -> bool:
        state = self._settings
        if not state.enabled:
            return False
        now = time.monotonic()
        if now >= self._verified_until:
            try:
                self._serving = self._tailscale.verified(state.host)
            except PhoneAccessError:
                self._serving = False
            self._verified_until = now + _VERIFY_INTERVAL
        return self._serving

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = self._verify_cached()
            https_ready = None
            try:
                _, https_ready = self._tailscale.node()
                ready, detail = True, ""
            except PhoneAccessError as exc:
                ready, detail = False, str(exc)
            if https_ready is False:
                active, detail = False, _HTTPS_SETUP
            elif self._settings.enabled and not active and ready:
                detail = "The private SuperAI Serve route is inactive. Disable phone access and enable it again."
            return {"enabled": self._settings.enabled, "active": active, "configured": bool(self._settings.verifier),
                    "ready": ready, "detail": detail, "url": f"https://{self._settings.host}/" if active else None,
                    "https_ready": https_ready, "keep_awake": self._settings.keep_awake, "awake_supported": os.name == "nt"}

    def change(self, *, enabled: bool | None, password: str | None, revoke, keep_awake: bool | None = None) -> None:
        if enabled is None and password is None and keep_awake is None:
            raise PhoneAccessError("Choose a phone access setting to change.")
        with self._lock:
            state = self._settings
            if keep_awake is not None and keep_awake != state.keep_awake:
                if keep_awake and os.name != "nt":
                    raise PhoneAccessError("The phone sleep guard is available on Windows.")
                state = replace(state, keep_awake=keep_awake)
                _write_settings(self._path, state)
                self._settings = state
            if password is not None:
                salt = secrets.token_bytes(16)
                state = replace(state, salt=salt, verifier=_derive(_password_bytes(password), salt))
                _write_settings(self._path, state)
                self._settings = state
                self._attempts.clear()
                self._recent_failures.clear()
                revoke()
            if enabled is True:
                if not state.verifier:
                    raise PhoneAccessError("Save a remote PIN or password before enabling phone access.")
                host, https_ready = self._tailscale.node()
                if https_ready is False:
                    raise PhoneAccessError(_HTTPS_SETUP)
                if state.enabled and state.host == host and self._tailscale.verified(host):
                    return
                new_route = self._tailscale.enable(host)
                try:
                    if not self._tailscale.verified(host):
                        raise PhoneAccessError("Private Tailscale HTTPS is not active. Check the Tailscale app and tailnet settings.")
                    next_state = replace(state, enabled=True, host=host)
                    _write_settings(self._path, next_state)
                except PhoneAccessError:
                    if new_route:
                        try:
                            self._tailscale.disable(host)
                        except PhoneAccessError:
                            pass  # No remote authorization was activated.
                    raise
                self._settings = next_state
                self._serving = True
                self._verified_until = time.monotonic() + _VERIFY_INTERVAL
                revoke()
            elif enabled is False:
                next_state = replace(state, enabled=False)
                _write_settings(self._path, next_state)
                self._settings = next_state
                revoke()
                if state.host:
                    self._tailscale.disable(state.host)

    @contextmanager
    def connected(self):
        if os.name != "nt":
            yield
            return
        with self._presence_lock:
            if self._connected == 0:
                finished = threading.Event()
                threading.Thread(target=_maintain_awake, args=(self._should_hold_awake, finished),
                                 name="superai-phone-awake", daemon=True).start()
                self._awake_stop = finished
            self._connected += 1
        try:
            yield
        finally:
            with self._presence_lock:
                self._connected -= 1
                if self._connected == 0 and self._awake_stop is not None:
                    self._awake_stop.set()
                    self._awake_stop = None

    def _should_hold_awake(self) -> bool:
        state = self._settings
        return state.keep_awake and state.enabled and self._serving

    def peer(self, request: HTTPConnection) -> PhonePeer | None:
        with self._lock:
            state = self._settings
            headers = request.headers
            hosts = headers.getlist("host")
            if not state.enabled or len(hosts) != 1 or hosts[0].lower() not in {state.host, state.host + ":443"}:
                return None
            if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
                return None
            if headers.getlist("x-forwarded-proto") != ["https"] or headers.getlist("x-forwarded-host") != hosts:
                return None
            logins, addresses = headers.getlist("tailscale-user-login"), headers.getlist("x-forwarded-for")
            if len(logins) != 1 or not 1 <= len(logins[0]) <= 512 or len(addresses) != 1:
                return None
            if any(ord(character) < 32 or ord(character) == 127 for character in logins[0]):
                return None
            try:
                address = ipaddress.ip_address(addresses[0])
            except ValueError:
                return None
            if not any(address in network for network in _TAILNET_RANGES) or not self._verify_cached():
                return None
            return PhonePeer(state.host, logins[0].casefold())

    def sign_in(self, peer: PhonePeer, password: str, issue) -> str | None:
        with self._lock:
            state = self._settings
            if peer.host != state.host or not self._verify_cached():
                return None
            cutoff = time.monotonic() - _ATTEMPT_WINDOW
            self._attempts = {key: fresh for key, timestamps in self._attempts.items()
                              if (fresh := [stamp for stamp in timestamps if stamp > cutoff])}
            self._recent_failures = [stamp for stamp in self._recent_failures if stamp > cutoff]
            credential = hashlib.sha256(peer.login.encode("utf-8")).digest()
            attempts = self._attempts.setdefault(credential, [])
            if len(attempts) >= _ATTEMPT_LIMIT or len(self._recent_failures) >= _ATTEMPT_LIMIT * 3:
                raise LoginRateLimited("Too many attempts. Wait 10 minutes before trying again.")
            # Invalid lengths are counted with all other failed attempts.
            try:
                verified = hmac.compare_digest(_derive(_password_bytes(password), state.salt), state.verifier)
            except PhoneAccessError:
                verified = False
            if verified:
                self._attempts.pop(credential, None)
                return issue(peer.login)
            stamp = time.monotonic()
            attempts.append(stamp)
            self._recent_failures.append(stamp)
            return None

    def qr(self) -> bytes:
        with self._lock:
            if not self._verify_cached():
                raise PhoneAccessError("Enable private phone access before rendering its QR code.")
            import qrcode
            from qrcode.image.svg import SvgPathFillImage

            qr = qrcode.make(f"https://{self._settings.host}/", image_factory=SvgPathFillImage)
            return qr.to_string()
