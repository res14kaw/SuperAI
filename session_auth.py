"""One-use launcher authentication and in-memory browser sessions."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path

COOKIE_NAME = "superai_session"
TOKEN_ENV = "SUPERAI_SESSION_TOKEN"
LAUNCH_TTL = 60
SESSION_TTL = 24 * 60 * 60
PHONE_SESSION_TTL = 8 * 60 * 60
MAX_SESSIONS = 64
_CLOCK_TOLERANCE = 1
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_HANDOFF_FILE = re.compile(r"[0-9a-f]{64}\.(?:pending|html)\Z")


def new_launch_token() -> str:
    return secrets.token_urlsafe(32)


def _digest(token: str | None) -> bytes | None:
    if not isinstance(token, str) or _TOKEN.fullmatch(token) is None:
        return None
    return hashlib.sha256(token.encode("ascii")).digest()


def _auth_directory(state_dir: Path, *, create: bool) -> Path:
    directory = state_dir / "launch-auth"
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError("The private SuperAI launch directory is unavailable.")
    if os.name != "nt" and info.st_mode & 0o077:
        raise OSError("The SuperAI launch directory must be private to the current user.")
    return directory


def authorize_launch(state_dir: Path, token: str) -> Path:
    """Register one launch through the Windows-user-private data directory."""
    digest = _digest(token)
    if digest is None:
        raise ValueError("Invalid SuperAI launch credential.")
    directory = _auth_directory(Path(state_dir), create=True)
    now = time.time()
    for pending in directory.iterdir():
        if _HANDOFF_FILE.fullmatch(pending.name) is None:
            continue
        try:
            if now - pending.lstat().st_mtime > LAUNCH_TTL:
                pending.unlink(missing_ok=True)
        except OSError:
            continue
    marker = directory / f"{digest.hex()}.pending"
    marker.touch(mode=0o600, exist_ok=False)
    return marker


class SessionAuth:
    def __init__(self, bootstrap_token: str | None = None, *, state_dir: Path | None = None):
        self._bootstrap = _digest(bootstrap_token)
        self._bootstrap_expires = time.monotonic() + LAUNCH_TTL
        self._state_dir = Path(state_dir) if state_dir is not None else None
        self._sessions: dict[bytes, float] = {}
        self._phone_sessions: dict[bytes, tuple[bytes, float]] = {}
        self._exchanged: dict[bytes, float] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_environment(cls, state_dir: Path) -> SessionAuth:
        return cls(os.environ.pop(TOKEN_ENV, None), state_dir=state_dir)

    def _consume_marker(self, digest: bytes) -> bool:
        if self._state_dir is None:
            return False
        try:
            marker = _auth_directory(self._state_dir, create=False) / f"{digest.hex()}.pending"
            info = marker.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0:
                return False
            if getattr(info, "st_file_attributes", 0) & 0x400:
                return False
            marker.unlink()  # Atomic ownership of this launch even across processes.
            try:
                marker.with_suffix(".html").unlink(missing_ok=True)
            except OSError:
                pass  # The browser can still be closing its local handoff file.
            # NTFS write times and Python's wall clock can differ slightly at
            # creation. Allow that rounding without extending the expiry.
            return -_CLOCK_TOLERANCE <= time.time() - info.st_mtime <= LAUNCH_TTL
        except OSError:
            return False

    def exchange(self, token: str | None) -> str | None:
        digest = _digest(token)
        if digest is None:
            return None
        with self._lock:
            now = time.monotonic()
            if self._exchanged.get(digest, 0) > now:
                return None
            matched_bootstrap = self._bootstrap is not None and hmac.compare_digest(self._bootstrap, digest)
            if matched_bootstrap:
                self._bootstrap = None
            pending = self._consume_marker(digest)
            if not ((matched_bootstrap and now <= self._bootstrap_expires) or pending):
                return None
            self._exchanged = {key: expires for key, expires in self._exchanged.items() if expires > now}
            self._exchanged[digest] = now + LAUNCH_TTL
            self._sessions = {key: expires for key, expires in self._sessions.items() if expires > now}
            if len(self._sessions) >= MAX_SESSIONS:
                del self._sessions[min(self._sessions, key=self._sessions.__getitem__)]
            cookie = new_launch_token()
            self._sessions[hashlib.sha256(cookie.encode("ascii")).digest()] = now + SESSION_TTL
            return cookie

    def valid(self, cookie: str | None) -> bool:
        digest = _digest(cookie)
        if digest is None:
            return False
        with self._lock:
            now = time.monotonic()
            expires = self._sessions.get(digest)
            if expires is None:
                return False
            if expires <= now:
                del self._sessions[digest]
                return False
            self._sessions[digest] = now + SESSION_TTL
            return True

    def issue_phone(self, login: str) -> str:
        identity = hashlib.sha256(login.encode("utf-8")).digest()
        with self._lock:
            now = time.monotonic()
            self._phone_sessions = {key: value for key, value in self._phone_sessions.items() if value[1] > now}
            if len(self._phone_sessions) >= MAX_SESSIONS:
                self._phone_sessions.pop(next(iter(self._phone_sessions)))
            cookie = new_launch_token()
            self._phone_sessions[hashlib.sha256(cookie.encode("ascii")).digest()] = (identity, now + PHONE_SESSION_TTL)
            return cookie

    def valid_phone(self, cookie: str | None, login: str) -> bool:
        digest = _digest(cookie)
        if digest is None:
            return False
        identity = hashlib.sha256(login.encode("utf-8")).digest()
        with self._lock:
            session = self._phone_sessions.get(digest)
            if session is None:
                return False
            if session[1] <= time.monotonic():
                self._phone_sessions.pop(digest)
                return False
            return hmac.compare_digest(session[0], identity)

    def revoke_phone(self) -> None:
        with self._lock:
            self._phone_sessions.clear()
