"""Read legacy Open WebUI provider credentials without sourcing its settings."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

_KEYS = {
    "gemini": re.compile(r"AIza[A-Za-z0-9_-]{20,180}\Z"),
    "openrouter": re.compile(r"sk-or-v1-[A-Za-z0-9_-]{16,180}\Z"),
}
_ENV_NAMES = {
    "gemini": ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_AI_STUDIO_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY",),
}
_BASE_HOSTS = {"generativelanguage.googleapis.com": "gemini", "openrouter.ai": "openrouter"}
_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*?)\s*$")


def _ordinary(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return path.is_file() and not path.is_symlink() and not (getattr(info, "st_file_attributes", 0) & 0x400)


def _env(path: Path):
    if not _ordinary(path):
        return {}
    if path.stat().st_size > 128 * 1024:
        raise ValueError("Legacy environment file exceeds the import limit.")
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = _ASSIGNMENT.fullmatch(line)
        if match:
            name, value = match.groups()
            if value[:1] not in {"'", '"'}:
                value = value.partition(" #")[0].strip()
            values[name] = value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'} else value
    return values


def _provider(url):
    if not isinstance(url, str) or len(url) > 500:
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and not (parsed.username or parsed.password):
            return _BASE_HOSTS.get(parsed.hostname or "")
    except ValueError:
        pass
    return None


def _paired(keys, urls):
    if isinstance(keys, list) and isinstance(urls, list):
        for key, url in zip(keys[:50], urls[:50]):
            if (provider := _provider(url)) is not None:
                yield provider, key


def _database(path: Path):
    if not _ordinary(path):
        return []
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as database:
        database.execute("PRAGMA trusted_schema=OFF")
        if database.execute("SELECT type FROM sqlite_schema WHERE name=?", ("config",)).fetchone() != ("table",):
            return []
        values = {}
        for key, value in database.execute("""SELECT key,value FROM config
                WHERE key IN (?,?) AND length(value) <= 64000""", ("openai.api_keys", "openai.api_base_urls")):
            values[key] = json.loads(value)
    return list(_paired(values.get("openai.api_keys"), values.get("openai.api_base_urls")))


def read_legacy_keys(env_path: Path, database_path: Path | None = None):
    config = _env(env_path)
    candidates = [(provider, config.get(name)) for provider, names in _ENV_NAMES.items() for name in names]
    keys = config.get("OPENAI_API_KEYS", config.get("OPENAI_API_KEY", "")).split(";")
    urls = config.get("OPENAI_API_BASE_URLS", config.get("OPENAI_API_BASE_URL", "")).split(";")
    candidates.extend(_paired(keys, urls))
    if database_path is not None:
        candidates.extend(_database(database_path))
    return tuple(dict.fromkeys((provider, value) for provider, value in candidates
                               if isinstance(value, str) and _KEYS[provider].fullmatch(value)))


def migrate_legacy_keys(state_dir, hub):
    """Automatic deployment migration, scoped to the requested Windows installation."""
    if os.name != "nt" or state_dir.resolve() != Path("C:/SuperAI").resolve():
        return None
    marker = state_dir / ".legacy-webui-imported"
    if marker.exists():
        return None
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
    credentials = read_legacy_keys(Path("C:/SuperAI_OpenWebUI/.env"),
                                  local / "SuperAI_OpenWebUI/data/webui.db")
    imported = hub.import_legacy_cloud_keys(credentials)
    marker.write_text(f"{len(credentials)} credential(s) found, {imported} imported.\n", encoding="utf-8")
    return imported
