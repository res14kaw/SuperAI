"""Read public upgrade catalogs and apply verified SuperAI presets."""

import asyncio
import json
import re
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx

from database import DEFAULT_SETTINGS, Database
from ollama_client import Ollama, OllamaError
from tools import WorkspaceConflict, WorkspaceError, _validate_node

_OPENROUTER = "https://openrouter.ai/api/v1/models"
_RELEASES = {"Aider": "Aider-AI/aider", "Ollama": "ollama/ollama"}
_LOCAL_MODEL = "llama3.2:3b"
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*/[a-zA-Z0-9][a-zA-Z0-9_.-]*:free")
_RELEASE_TAG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,59}")
_MAX_CATALOG = 4 * 1024 * 1024


@dataclass(frozen=True)
class _Offer:
    model: str
    previous: str
    expires: float


async def _catalog(client: httpx.AsyncClient, url: str) -> dict:
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > _MAX_CATALOG:
                raise ValueError("Catalog exceeds the size limit.")
            data.extend(chunk)
    decoded = json.loads(data)
    if not isinstance(decoded, dict):
        raise TypeError("Unexpected catalog response.")
    return decoded


def _free_models(payload: dict) -> list[dict]:
    data = payload.get("data", [])
    if not isinstance(data, list):
        return []
    models = []
    seen = set()
    for record in data:
        if not isinstance(record, dict):
            continue
        identifier, pricing = record.get("id"), record.get("pricing")
        if (not isinstance(identifier, str) or not _MODEL_ID.fullmatch(identifier) or len(identifier) > 130
                or identifier in seen or not isinstance(pricing, dict)
                or pricing.get("prompt") not in ("0", 0) or pricing.get("completion") not in ("0", 0)):
            continue
        context = record.get("context_length")
        if type(context) is not int or not 1 <= context <= 10_000_000:
            continue
        seen.add(identifier)
        models.append({"title": identifier, "source": "OpenRouter", "detail": f"{context:,} token context",
                       "url": "https://openrouter.ai/" + identifier, "context": context})
    models.sort(key=lambda card: (-card["context"], card["title"]))
    return models[:6]


async def _public_cards() -> tuple[list[dict], list[str]]:
    urls = [_OPENROUTER, *(f"https://api.github.com/repos/{repo}/releases/latest" for repo in _RELEASES.values())]
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=httpx.Timeout(8, connect=3),
        headers={"User-Agent": "SuperAI-Upgrade-Scout", "Accept": "application/json"},
    ) as client:
        replies = await asyncio.gather(*(_catalog(client, url) for url in urls), return_exceptions=True)
    cards = _free_models(replies[0]) if isinstance(replies[0], dict) else []
    unavailable = [] if isinstance(replies[0], dict) else ["OpenRouter"]
    for (title, repo), response in zip(_RELEASES.items(), replies[1:], strict=True):
        tag = response.get("tag_name") if isinstance(response, dict) else None
        if not isinstance(tag, str) or not _RELEASE_TAG.fullmatch(tag):
            unavailable.append(title)
            continue
        cards.append({"title": f"{title} {tag}", "source": "GitHub", "detail": "Latest published release",
                      "url": f"https://github.com/{repo}/releases/tag/{tag}"})
    return cards, unavailable


class UpgradeScout:
    def __init__(self, state_dir: Path):
        self._state_dir = state_dir
        self._offers: OrderedDict[str, _Offer] = OrderedDict()

    async def scan(self, database: Database, ollama: Ollama) -> dict:
        catalogs, local = await asyncio.gather(_public_cards(), ollama.model_list(), return_exceptions=True)
        cards, unavailable = catalogs if isinstance(catalogs, tuple) else ([], ["Public catalogs"])
        previous = database.get_settings()["model"]
        if isinstance(local, list) and any(model["name"] == _LOCAL_MODEL for model in local):
            local_card = {
                "title": _LOCAL_MODEL, "source": "Local Ollama",
                "detail": "Fast local fallback" if previous != _LOCAL_MODEL else "Current local fallback",
            }
            if previous != _LOCAL_MODEL:
                while len(self._offers) >= 20:
                    self._offers.popitem(last=False)
                ticket = uuid4().hex
                self._offers[ticket] = _Offer(_LOCAL_MODEL, previous, monotonic() + 900)
                local_card["id"] = ticket
            cards.insert(0, local_card)
        elif isinstance(local, BaseException):
            unavailable.append("Local Ollama")
        return {"cards": cards, "unavailable": unavailable}

    def _snapshot(self, offer: _Offer) -> str:
        directory = self._state_dir / "upgrade-snapshots"
        _validate_node(directory)
        directory.mkdir(mode=0o700, exist_ok=True)
        _validate_node(directory)
        path = directory / f"model-{uuid4().hex}.json"
        payload = json.dumps({"version": 1, "setting": "model", "previous": offer.previous,
                              "proposed": offer.model}, ensure_ascii=False).encode("utf-8")
        with path.open("xb") as target:
            target.write(payload)
        if path.read_bytes() != payload:
            raise WorkspaceError("The upgrade settings backup could not be verified.")
        return path.name

    async def _verify(self, offer: _Offer, ollama: Ollama) -> None:
        models = await ollama.model_list()
        if not any(model["name"] == offer.model for model in models):
            raise WorkspaceError("The recommended local model is no longer installed.")

    async def apply(self, ticket: str, database: Database, ollama: Ollama) -> dict:
        offer = self._offers.pop(ticket, None)
        if offer is None or monotonic() >= offer.expires:
            raise WorkspaceConflict("This upgrade review expired or was already used. Scan again.")
        if database.get_settings()["model"] != offer.previous:
            raise WorkspaceConflict("The current local model changed. Scan again before applying.")
        try:
            await self._verify(offer, ollama)
            snapshot = await asyncio.to_thread(self._snapshot, offer)
        except (OSError, OllamaError) as exc:
            raise WorkspaceError("SuperAI could not verify the local model and create the settings backup.") from exc

        def set_model(current):
            effective = DEFAULT_SETTINGS["model"] if current is None else current
            if effective != offer.previous:
                raise WorkspaceConflict("The current local model changed. Scan again before applying.")
            return offer.model

        database.change_setting("model", set_model)
        try:
            await self._verify(offer, ollama)
            if database.get_settings()["model"] != offer.model:
                raise WorkspaceConflict("The local model changed during verification.")
        except (WorkspaceError, OllamaError, sqlite3.Error, asyncio.CancelledError) as exc:
            def rollback(current):
                if current != offer.model:
                    raise WorkspaceConflict("The local model changed during verification. Your newer setting was kept.")
                return offer.previous

            database.change_setting("model", rollback)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise WorkspaceError("Upgrade verification failed. The previous local model was restored.") from exc
        return {"model": offer.model, "backup": snapshot, "checks": ["Model installed", "Saved setting verified"]}
