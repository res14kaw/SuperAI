"""Machine-bound encrypted connection storage and approval-bound tool dispatch."""

import base64
import ctypes
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkstemp
from threading import Lock
from typing import Any
from urllib.parse import parse_qsl, unquote
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from connection_providers import (
    CLOUD_PRESETS,
    CONFIG_FIELDS,
    EMAIL_PRESETS,
    SECRET_FIELDS,
    ConnectionError,
    calendar_window,
    checked_number,
    checked_text,
    cloud_model_catalog,
    cloud_url,
    email_address,
    endpoint,
    execute_provider,
    github_branch,
    github_repo,
    parse_datetime,
    test_provider,
    validate_config,
)
from database import open_database

_KEY_NAME = ".superai_secret.key"
_STORE_NAME = "connections.enc"
_LOCK_NAME = ".connections.lock"
MAX_VAULT_BYTES = 4 * 1024 * 1024
_ACTION_TTL = 300
_DPAPI_ENTROPY = b"SuperAI Connections key v1"
_DESCRIPTIONS = {
    "read_email": "Read recent messages from this inbox in read-only mode.",
    "send_email": "Send an email from the configured address after explicit approval.",
    "list_repos": "List repositories visible to this GitHub token.",
    "read_issues": "Read issues for a GitHub owner/name repository.",
    "push_pr": "Commit selected workspace files to a new GitHub branch and open a pull request after approval.",
    "list_events": "List calendar events or local reminders in the requested date range.",
    "create_reminder": "Create a reminder on this local schedule.",
    "notify": "Send a notification to the configured destination after explicit approval.",
    "call": "Call this exact saved API endpoint. Mutations require explicit approval.",
}
_KINDS = {
    "email": ("Email", ("read_email", "send_email")),
    "github": ("GitHub", ("list_repos", "read_issues", "push_pr")),
    "calendar": ("Calendar and reminders", ("list_events", "create_reminder")),
    "discord": ("Discord", ("notify",)),
    "slack": ("Slack", ("notify",)),
    "telegram": ("Telegram", ("notify",)),
    "custom": ("Custom REST API", ("call",)),
    "cloud": ("AI Cloud Compute", ()),
    "youtube": ("YouTube Upload", ()),
}


def _parameters(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required), "additionalProperties": False}


_STRING = {"type": "string"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 25}
_ACTION_SCHEMAS = {
    "read_email": _parameters({"limit": {"type": "integer", "minimum": 1, "maximum": 12}}),
    "send_email": _parameters({"to": {"type": "array", "items": _STRING, "minItems": 1, "maxItems": 10}, "subject": _STRING,
                               "text": _STRING}, ("to", "subject", "text")),
    "list_repos": _parameters({"limit": _LIMIT}),
    "read_issues": _parameters({"repo": _STRING, "state": {"type": "string", "enum": ["open", "closed", "all"]}, "limit": _LIMIT}, ("repo",)),
    "push_pr": _parameters({"repo": _STRING, "base": _STRING, "branch": _STRING, "title": _STRING, "text": _STRING,
                             "commit_message": _STRING, "paths": {"type": "array", "items": _STRING, "minItems": 1, "maxItems": 20}},
                            ("repo", "branch", "title", "paths")),
    "list_events": _parameters({"start": _STRING, "end": _STRING, "limit": _LIMIT}),
    "create_reminder": _parameters({"title": _STRING, "at": _STRING, "text": _STRING}, ("title", "at")),
    "notify": _parameters({"text": _STRING}, ("text",)),
    "call": _parameters({"body": {"type": "object"}}),
}


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _data_blob(value):
    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    return _DataBlob(len(value), buffer), buffer


def _dpapi(value, *, protect):
    if os.name != "nt":
        raise ConnectionError("The Connections vault requires Windows data protection.")
    crypt = ctypes.WinDLL("Crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("Kernel32", use_last_error=True)
    pointer = ctypes.POINTER(_DataBlob)
    crypt32_args = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, pointer]
    function = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    function.argtypes = crypt32_args
    function.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    # The local references keep the pointer targets alive during the native call.
    source, _source_buffer = _data_blob(value)
    entropy, _entropy_buffer = _data_blob(_DPAPI_ENTROPY)
    result = _DataBlob()
    # User-scope DPAPI uses the signed-in Windows profile and prevents credential prompts.
    if not function(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 0x01, ctypes.byref(result)):
        raise ConnectionError("Windows could not unlock this Connections vault for the current account.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def _atomic_bytes(path, contents):
    descriptor, candidate = mkstemp(prefix=".connections-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(candidate, path)
    finally:
        Path(candidate).unlink(missing_ok=True)


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _utc_now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def _merge_config(kind, existing, provided):
    if not isinstance(provided, dict):
        raise ConnectionError("Enter an object of connection settings.")
    if not existing:
        return validate_config(kind, provided)
    config = {**existing, **provided}
    profile_changed = provided.get("provider", existing.get("provider")) != existing.get("provider")
    if kind == "calendar":
        if profile_changed:
            config = provided
        elif provided.get("path") and "url" not in provided:
            config.pop("url", None)
        elif provided.get("url") and "path" not in provided:
            config.pop("path", None)
    if kind == "cloud" and profile_changed:
        config = provided
    unchanged_cloud_model = kind == "cloud" and all(config.get(key) == existing.get(key)
        for key in ("provider", "api_key", "endpoint", "account_id", "model"))
    normalized = validate_config(kind, config, require_eligible=not unchanged_cloud_model)
    secret = ""
    changed = False
    if kind == "email":
        secret = "password"
        changed = any(normalized.get(key) != existing.get(key) for key in CONFIG_FIELDS[kind] - {secret})
    elif kind == "calendar" and normalized.get("provider") == "caldav":
        secret = "password"
        changed = any(normalized.get(key) != existing.get(key) for key in ("provider", "url", "username"))
    elif kind == "custom":
        secret = "api_key"
        changed = any(normalized.get(key) != existing.get(key) for key in ("url", "auth_header", "auth_prefix"))
    elif kind == "cloud":
        secret = "api_key"
        changed = any(normalized.get(key) != existing.get(key) for key in ("provider", "endpoint", "account_id"))
    if changed and existing.get(secret) and secret not in provided:
        raise ConnectionError("Re-enter the credential when changing its destination or authentication settings.")
    return normalized


def _destination(kind, config):
    if kind == "email":
        return config["smtp_host"]
    if kind == "github":
        return "github.com"
    if kind == "youtube":
        return "youtube.googleapis.com"
    if kind == "telegram":
        return f"Telegram chat {config['chat_id']}"
    target = cloud_url(config) if kind == "cloud" else config.get("url")
    if target:
        _, host, port = endpoint(target)
        return f"{host}:{port}" if port != 443 else host
    return "Local workspace" if config.get("path") else "Local SQLite schedule"


def _public(record):
    config = record["config"]
    return {"id": record["id"], "kind": record["kind"], "label": record["label"], "enabled": record["enabled"],
            "status": record["status"], "test_note": record["test_note"],
            "config": {key: value for key, value in config.items() if key not in SECRET_FIELDS},
            "endpoint_hint": _destination(record["kind"], config),
            "has_secret": any(config.get(field) for field in SECRET_FIELDS),
            "created_at": record["created_at"], "updated_at": record["updated_at"]}


def _secrets(config):
    values = {config[name] for name in SECRET_FIELDS if config.get(name)}
    for name in ("url", "endpoint"):
        if not config.get(name):
            continue
        url, _, _ = endpoint(config[name])
        values.update(value for _, value in parse_qsl(url.query.decode("ascii")) if len(value) >= 4)
        for part in url.path.split("/"):
            decoded = unquote(part)
            if len(decoded) >= 16:
                values.add(decoded)
            if decoded.startswith("private-") and len(decoded) >= 14:
                values.add(decoded.removeprefix("private-"))
    if config.get("username") and config.get("password"):
        values.add(base64.b64encode(f"{config['username']}:{config['password']}".encode()).decode("ascii"))
    return tuple(sorted(values, key=len, reverse=True))


def _redact(value, hidden):
    if isinstance(value, str):
        for secret in hidden:
            value = value.replace(secret, "[redacted]")
    elif isinstance(value, list):
        value = [_redact(item, hidden) for item in value]
    elif isinstance(value, dict):
        value = {key: _redact(item, hidden) for key, item in value.items()}
    return value


def _files(workspace, paths):
    if workspace is None:
        raise ConnectionError("The local workspace is unavailable.")
    if not isinstance(paths, list) or not 1 <= len(paths) <= 20:
        raise ConnectionError("Choose one to twenty workspace files for the commit.")
    items = []
    seen = set()
    total = 0
    for entry in paths:
        path = checked_text(entry, "workspace file path", 220).replace("\\", "/")
        if any(part.casefold() in {"", ".", "..", ".git"} for part in path.split("/")) or ":" in path or path.casefold() in seen:
            raise ConnectionError("Use unique relative paths within the workspace.")
        try:
            contents = workspace.read(path)
        except (ValueError, OSError, UnicodeError) as exc:
            raise ConnectionError("A selected commit file could not be read as UTF-8 inside the workspace.") from exc
        data = contents.encode("utf-8")
        total += len(data)
        if total > 48_000:
            raise ConnectionError("Commit selections are limited to 48 KB of UTF-8 text per approval.")
        items.append({"path": path, "content": contents, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        seen.add(path.casefold())
    return items


@dataclass(frozen=True, slots=True)
class PreparedAction:
    connection_id: str
    action: str
    preview: str
    needs_approval: bool
    _revision: str = field(repr=False)
    _payload: str = field(repr=False)
    _nonce: str = field(repr=False)
    _expires: float = field(repr=False)
    _signature: bytes = field(repr=False)


class ConnectionsHub:
    def __init__(self, state_dir, workspace=None):
        self.state_dir = Path(state_dir)
        self.workspace = workspace
        self._mutex = Lock()
        self._execution_key = secrets.token_bytes(32)
        self._used = {}

    @staticmethod
    def catalog():
        return {"kinds": [{"id": kind, "label": label, "actions": list(actions), "fields": sorted(CONFIG_FIELDS[kind])}
                          for kind, (label, actions) in _KINDS.items()],
                "email_presets": {provider: dict(config) for provider, config in EMAIL_PRESETS.items()},
                "cloud_presets": {provider: {**preset, "models": list(preset["models"])} for provider, preset in CLOUD_PRESETS.items()}}

    @contextmanager
    def _locked(self):
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                with self._mutex:
                    yield
                return
            import msvcrt
            with self._mutex, (self.state_dir / _LOCK_NAME).open("a+b") as stream:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError as exc:
            raise ConnectionError("The local Connections vault storage is unavailable.") from exc

    def _cipher(self, *, create=False):
        key_path = self.state_dir / _KEY_NAME
        if key_path.exists():
            wrapped_key = key_path.read_bytes()
            if not 1 <= len(wrapped_key) <= 4096:
                raise ConnectionError("The machine-bound Connections vault key is invalid.")
            key = _dpapi(wrapped_key, protect=False)
        elif create:
            key = Fernet.generate_key()
            _atomic_bytes(key_path, _dpapi(key, protect=True))
        else:
            raise ConnectionError("The machine-bound Connections vault key is missing.")
        try:
            return Fernet(key)
        except ValueError as exc:
            raise ConnectionError("The machine-bound Connections vault key is invalid.") from exc

    def _decode_vault(self, payload):
        try:
            if not 1 <= len(payload) <= MAX_VAULT_BYTES:
                raise ValueError
            data = json.loads(self._cipher().decrypt(payload))
            if data["version"] != 1 or not isinstance(data["connections"], dict):
                raise ValueError
            return data["connections"]
        except (InvalidToken, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, ConnectionError):
                raise
            raise ConnectionError("The local Connections vault could not be verified or decrypted.") from exc

    def _load(self):
        payload = self.backup_vault_payload()
        return {} if payload is None else self._decode_vault(payload)

    @contextmanager
    def backup_lock(self):
        """Keep encrypted vault reads and replacements in one storage epoch."""
        with self._locked():
            yield

    def backup_vault_payload(self) -> bytes | None:
        """Read ciphertext while the caller holds the vault storage lock."""
        try:
            with (self.state_dir / _STORE_NAME).open("rb") as stream:
                payload = stream.read(MAX_VAULT_BYTES + 1)
        except FileNotFoundError:
            return None
        if not 1 <= len(payload) <= MAX_VAULT_BYTES:
            raise ConnectionError("The local Connections vault has an invalid size.")
        return payload

    def backup_vault_secrets(self, payload: bytes | None) -> tuple[str, ...]:
        """Check a backup's ciphertext and return literals for local redaction."""
        if payload is None:
            return ()
        records = self._decode_vault(payload)
        try:
            if len(records) > 50:
                raise ValueError
            values = set()
            for identifier, record in records.items():
                if (record["id"] != identifier or record["kind"] not in _KINDS or type(record["enabled"]) is not bool
                        or not all(isinstance(record[field], str) for field in
                                   ("label", "status", "test_note", "created_at", "updated_at", "revision"))):
                    raise ValueError
                validate_config(record["kind"], record["config"], require_eligible=False)
                values.update(_secrets(record["config"]))
        except (ConnectionError, ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise ConnectionError("The Connections vault does not contain valid SuperAI records.") from exc
        return tuple(sorted(values, key=len, reverse=True))

    def write_backup_vault(self, payload: bytes | None) -> None:
        """Atomically replace previously checked ciphertext under backup_lock."""
        path = self.state_dir / _STORE_NAME
        if payload is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_bytes(path, payload)

    def invalidate_backup_approvals(self) -> None:
        """Invalidate prepared actions after the restore commits."""
        self._execution_key = secrets.token_bytes(32)
        self._used.clear()

    def _save(self, records):
        payload = _json({"version": 1, "connections": records}).encode("utf-8")
        token = self._cipher(create=True).encrypt(payload)
        if len(token) > MAX_VAULT_BYTES:
            raise ConnectionError("The local Connections vault has reached its storage limit.")
        _atomic_bytes(self.state_dir / _STORE_NAME, token)

    @staticmethod
    def _found(records, identifier):
        if not isinstance(identifier, str) or identifier not in records:
            raise ConnectionError("Connection not found.")
        return records[identifier]

    def list(self):
        with self._locked():
            return [_public(item) for item in self._load().values()]

    def get(self, identifier):
        with self._locked():
            record = self._load().get(identifier)
            return _public(record) if record else None

    def secret_values(self):
        """Return known credential values for the server-side scrubber only."""
        with self._locked():
            values = {secret for record in self._load().values() for secret in _secrets(record["config"])}
        return tuple(sorted(values, key=len, reverse=True))

    def cloud_providers(self):
        """Load explicitly enabled cloud records for the server-side router only."""
        with self._locked():
            candidates = [{"id": record["id"], "label": record["label"], **record["config"]}
                          for record in self._load().values() if record["kind"] == "cloud" and record["enabled"]
                          and record["config"].get("free_plan_confirmed") is True]
        return sorted(candidates, key=lambda record: record["priority"])

    def youtube_revision(self, identifier):
        with self._locked():
            record = self._found(self._load(), identifier)
            if record["kind"] != "youtube" or not record["enabled"]:
                raise ConnectionError("The YouTube upload connection is disabled.")
            return hashlib.sha256(record["config"]["token"].encode("utf-8")).hexdigest()

    def youtube_token(self, identifier, revision):
        with self._locked():
            record = self._found(self._load(), identifier)
            if record["kind"] != "youtube" or not record["enabled"]:
                raise ConnectionError("The YouTube upload connection is disabled.")
            token = record["config"]["token"]
            if hashlib.sha256(token.encode("utf-8")).hexdigest() != revision:
                raise ConnectionError("The YouTube connection changed. Review the upload again.")
            return token

    def import_legacy_cloud_keys(self, credentials) -> int:
        """Copy validated provider keys into the vault without network tests or enabling usage."""
        with self._locked():
            records = self._load()
            existing = {(entry["config"].get("provider"), entry["config"].get("api_key"))
                        for entry in records.values() if entry["kind"] == "cloud"}
            now = _utc_now()
            added = 0
            for provider, key in credentials:
                if provider not in {"gemini", "openrouter"} or (provider, key) in existing:
                    continue
                if len(records) >= 50:
                    raise ConnectionError("The vault needs a free slot before importing additional cloud keys.")
                config = validate_config("cloud", {"provider": provider, "api_key": key, "free_plan_confirmed": False},
                                         require_eligible=False)
                identifier = uuid4().hex
                records[identifier] = {"id": identifier, "kind": "cloud", "label": CLOUD_PRESETS[provider]["label"] + " (imported)",
                                       "config": config, "enabled": False, "status": "untested",
                                       "test_note": "Confirm free-tier eligibility before enabling this imported connection.",
                                       "created_at": now, "updated_at": now, "revision": uuid4().hex}
                existing.add((provider, key))
                added += 1
            if added:
                self._save(records)
            return added

    def cloud_models(self, identifier, *, refresh=False):
        """Discover models using a saved cloud key and return public catalog metadata."""
        with self._locked():
            record = self._found(self._load(), identifier)
        if record["kind"] != "cloud":
            raise ConnectionError("Model discovery requires a saved AI Cloud Compute connection.")
        config = record["config"]
        catalog = cloud_model_catalog(config, refresh=refresh)
        with self._locked():
            current = self._found(self._load(), identifier)
            if current["revision"] != record["revision"]:
                raise ConnectionError("The connection changed during model discovery. Refresh it again.")
        provider = config["provider"]
        selected = config["model"]
        selectable = catalog.models
        if catalog.source == "stale":
            presets = CLOUD_PRESETS[provider]["models"]
            selectable = tuple(model for model in catalog.models if model in presets)
        recommended = selectable[0] if selectable else None
        return {"provider": provider, "models": [{"id": model, "label": model, "selectable": model in selectable}
                                                   for model in catalog.models], "selected": selected,
                "selected_available": selected in selectable, "recommended": recommended,
                "source": catalog.source, "checked_at": catalog.checked_at, "note": catalog.note}

    def save(self, kind, label, config, *, enabled=True, connection_id=None, test=True):
        label = checked_text(label, "connection name", 120)
        if not isinstance(kind, str) or kind not in _KINDS or type(enabled) is not bool or type(test) is not bool:
            raise ConnectionError("Choose a supported connection and enabled state.")
        with self._locked():
            if connection_id is None:
                previous = None
            else:
                previous = self._found(self._load(), connection_id)
                if previous["kind"] != kind:
                    raise ConnectionError("Add a new connection to switch its type.")
        try:
            normalized = _merge_config(kind, previous["config"] if previous else None, config)
        except TypeError as exc:
            raise ConnectionError("The connection settings contain an unsupported value.") from exc
        if test:
            status, note = test_provider(kind, normalized, self.workspace)
        elif previous and normalized == previous["config"]:
            status, note = previous["status"], previous["test_note"]
        else:
            status, note = "untested", "Use Test & Connect to verify these settings."
        now = _utc_now()
        identifier = connection_id or uuid4().hex
        record = {"id": identifier, "kind": kind, "label": label, "config": normalized, "enabled": enabled,
                  "status": status, "test_note": note, "created_at": previous["created_at"] if previous else now,
                  "updated_at": now, "revision": uuid4().hex}
        with self._locked():
            records = self._load()
            if previous and self._found(records, identifier)["revision"] != previous["revision"]:
                raise ConnectionError("The connection changed while it was being saved. Reload it before retrying.")
            if len(records) >= 50 and not previous:
                raise ConnectionError("The local vault supports up to 50 connections.")
            records[identifier] = record
            self._save(records)
        return _public(record)

    def test(self, identifier):
        with self._locked():
            record = self._found(self._load(), identifier)
        status, note = test_provider(record["kind"], record["config"], self.workspace)
        with self._locked():
            records = self._load()
            current = self._found(records, identifier)
            if current["revision"] != record["revision"]:
                raise ConnectionError("The connection changed while it was being tested. Reload it before retrying.")
            current.update(status=status, test_note=note, updated_at=_utc_now())
            self._save(records)
        return _public(current)

    def set_enabled(self, identifier, enabled):
        if type(enabled) is not bool:
            raise ConnectionError("Enter an enabled or disabled state.")
        with self._locked():
            records = self._load()
            record = self._found(records, identifier)
            if record["enabled"] != enabled:
                record.update(enabled=enabled, revision=uuid4().hex, updated_at=_utc_now())
                self._save(records)
            return _public(record)

    def delete(self, identifier):
        with self._locked():
            records = self._load()
            if identifier not in records:
                return False
            del records[identifier]
            self._save(records)
            return True

    @staticmethod
    def _actions(record):
        kind = record["kind"]
        if kind == "calendar" and record["config"]["provider"] != "local":
            return ("list_events",)
        return _KINDS[kind][1]

    @staticmethod
    def _schema(record, action):
        if action == "call" and record["config"]["method"] in {"GET", "HEAD"}:
            return _parameters()
        return _ACTION_SCHEMAS[action]

    def tool_specs(self):
        with self._locked():
            records = self._load()
        return [{"connection_id": record["id"], "connection_label": record["label"], "action": action,
                 "description": _DESCRIPTIONS[action], "parameters": json.loads(_json(self._schema(record, action)))}
                for record in records.values() if record["enabled"] for action in self._actions(record)]

    def _normalized_action(self, record, action, arguments):
        if not isinstance(arguments, dict) or arguments.keys() - self._schema(record, action)["properties"].keys():
            raise ConnectionError("This tool received an argument outside its configured capability.")
        config = record["config"]
        limit = (lambda maximum: checked_number(arguments.get("limit", min(maximum, 10)), "result limit", 1, maximum))
        if action in {"read_email", "list_repos"}:
            return {"limit": limit(12 if action == "read_email" else 25)}
        if action == "read_issues":
            state = arguments.get("state", "open")
            if state not in ("open", "closed", "all"):
                raise ConnectionError("Choose open, closed, or all GitHub issues.")
            return {"repo": github_repo(arguments.get("repo", "")), "state": state, "limit": limit(25)}
        if action == "send_email":
            recipients = arguments.get("to", [])
            if isinstance(recipients, str):
                recipients = [recipients]
            if not isinstance(recipients, list) or not 1 <= len(recipients) <= 10:
                raise ConnectionError("Enter one to ten explicit email recipients.")
            to = list(dict.fromkeys(email_address(recipient) for recipient in recipients))
            return {"to": to, "subject": checked_text(arguments.get("subject", ""), "email subject", 350),
                    "text": checked_text(arguments.get("text", ""), "email body", 16_000, multiline=True)}
        if action == "push_pr":
            base = github_branch(arguments.get("base", "main"))
            branch = github_branch(arguments.get("branch", ""))
            if branch == base:
                raise ConnectionError("Choose a new branch different from the PR base branch.")
            title = checked_text(arguments.get("title", ""), "pull request title", 220)
            return {"repo": github_repo(arguments.get("repo", "")), "base": base, "branch": branch, "title": title,
                    "text": checked_text(arguments.get("text", ""), "pull request description", 7000, optional=True, multiline=True),
                    "commit_message": checked_text(arguments.get("commit_message", title), "commit message", 240),
                    "files": _files(self.workspace, arguments.get("paths", []))}
        if action == "list_events":
            start, end = calendar_window(arguments)
            return {"start": start.isoformat(timespec="seconds"), "end": end.isoformat(timespec="seconds"), "limit": limit(25)}
        if action == "create_reminder":
            when = parse_datetime(arguments.get("at", ""), "reminder time")
            if when <= datetime.now(UTC):
                raise ConnectionError("Choose a reminder time in the future.")
            return {"title": checked_text(arguments.get("title", ""), "reminder title", 300), "at": when.isoformat(timespec="seconds"),
                    "text": checked_text(arguments.get("text", ""), "reminder note", 3500, optional=True, multiline=True)}
        if action == "notify":
            maximum = 2000 if record["kind"] == "discord" else 3800
            return {"text": checked_text(arguments.get("text", ""), "notification", maximum, multiline=True)}
        if config["method"] in {"GET", "HEAD"} or "body" not in arguments:
            return {}
        body = arguments["body"]
        try:
            if not isinstance(body, dict) or len(_json(body).encode("utf-8")) > 16_000:
                raise ValueError
        except (ValueError, TypeError, RecursionError) as exc:
            raise ConnectionError("Use a JSON object of at most 16 KB for this request body.") from exc
        return {"body": body}

    def _sign(self, identifier, action, preview, requires, revision, payload, nonce, expires):
        message = _json([identifier, action, preview, requires, revision, payload, nonce, expires]).encode("utf-8")
        return hmac.digest(self._execution_key, message, "sha256")

    def prepare(self, connection_id, action, arguments):
        with self._locked():
            record = self._found(self._load(), connection_id)
        if not record["enabled"] or action not in self._actions(record):
            raise ConnectionError("This connection or capability is disabled.")
        config = record["config"]
        data = self._normalized_action(record, action, arguments)
        requires = action in {"send_email", "push_pr", "notify"} or (action == "call" and config["method"] not in {"GET", "HEAD"})
        description = {"connection": record["label"], "destination": _destination(record["kind"], config),
                       "effect": _DESCRIPTIONS[action], **data}
        if action == "send_email":
            description["from"] = config["address"]
        if action == "call":
            description["method"] = config["method"]
        payload = _json(data)
        if requires and any(len(secret) >= 8 and secret in payload for secret in _secrets(config)):
            raise ConnectionError("The proposed operation contains a saved connection secret. Remove it before proceeding.")
        preview = json.dumps(description, ensure_ascii=False, indent=2)
        expires, nonce = time.monotonic() + _ACTION_TTL, uuid4().hex
        revision = record["revision"]
        signature = self._sign(connection_id, action, preview, requires, revision, payload, nonce, expires)
        return PreparedAction(connection_id, action, preview, requires, revision, payload, nonce, expires, signature)

    def execute(self, prepared, *, approved=False) -> dict[str, Any]:
        if not isinstance(prepared, PreparedAction):
            raise ConnectionError("Prepare the connection operation before executing it.")
        expected = self._sign(prepared.connection_id, prepared.action, prepared.preview, prepared.needs_approval,
                              prepared._revision, prepared._payload, prepared._nonce, prepared._expires)
        now = time.monotonic()
        if now >= prepared._expires or not hmac.compare_digest(expected, prepared._signature):
            raise ConnectionError("This prepared operation is no longer valid. Prepare it again.")
        if prepared.needs_approval and approved is not True:
            raise ConnectionError("Approve this external operation before executing it.")
        with self._locked():
            record = self._found(self._load(), prepared.connection_id)
            if not record["enabled"] or record["revision"] != prepared._revision:
                raise ConnectionError("The connection changed after preparation. Review and prepare the operation again.")
            if prepared.needs_approval:
                self._used = {key: expiry for key, expiry in self._used.items() if expiry > now}
                if prepared._nonce in self._used:
                    raise ConnectionError("This approved operation was already attempted. Review a new operation to retry.")
                self._used[prepared._nonce] = prepared._expires
        args = json.loads(prepared._payload)
        config = record["config"]
        if record["kind"] == "calendar" and config["provider"] == "local":
            return self._local_reminders(prepared.action, args, prepared._nonce)
        result = execute_provider(record["kind"], prepared.action, config, args, self.workspace)
        if record["status"] == "untested":
            self._verified_after_use(prepared.connection_id, prepared._revision)
        hidden = _secrets(config)
        return {key: _redact(value, hidden) for key, value in result.items()}

    def _verified_after_use(self, identifier, revision):
        try:
            with self._locked():
                records = self._load()
                current = records.get(identifier)
                if current and current["revision"] == revision and current["status"] == "untested":
                    current.update(status="connected", test_note="Verified by a successful request.", updated_at=_utc_now())
                    self._save(records)
        except ConnectionError:
            # A local status update must not turn a successful external request into a reported failure.
            pass

    @contextmanager
    def _schedule(self):
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with closing(open_database(self.state_dir / "superai.db")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, at TEXT NOT NULL, text TEXT NOT NULL, dismissed_at TEXT
                )""")
                if "dismissed_at" not in {row[1] for row in db.execute("PRAGMA table_info(reminders)")}:
                    db.execute("ALTER TABLE reminders ADD COLUMN dismissed_at TEXT")
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise ConnectionError("The local schedule could not be opened.") from exc

    @staticmethod
    def _reminder_rows(rows):
        return [{"id": identifier, "title": title, "start": at, "text": text} for identifier, title, at, text in rows]

    def _local_reminders(self, action, arguments, identifier):
        with self._schedule() as db:
            if action == "create_reminder":
                db.execute("INSERT OR IGNORE INTO reminders(id,title,at,text) VALUES (?,?,?,?)",
                           (identifier, arguments["title"], arguments["at"], arguments["text"]))
                return {"status": "scheduled", "id": identifier, **arguments}
            rows = db.execute("SELECT id,title,at,text FROM reminders WHERE at >= ? AND at < ? ORDER BY at, id LIMIT ?",
                              (arguments["start"], arguments["end"], arguments["limit"]))
            return {"events": self._reminder_rows(rows)}

    def due_reminders(self):
        with self._schedule() as db:
            return self._reminder_rows(db.execute("""SELECT id,title,at,text FROM reminders
                WHERE at <= ? AND dismissed_at IS NULL ORDER BY at,id LIMIT 25""", (_utc_now(),)))

    def dismiss_reminder(self, identifier):
        with self._schedule() as db:
            return db.execute("UPDATE reminders SET dismissed_at = ? WHERE id = ? AND dismissed_at IS NULL",
                              (_utc_now(), identifier)).rowcount > 0
