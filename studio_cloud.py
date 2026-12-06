"""Explicit Studio cloud actions with fixed provider destinations."""

from __future__ import annotations

import base64
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx

from connection_providers import cloud_headers, cloud_url, resolve_cloud_model
from image_editor import normalize_for_vision

_VISION_ORDER = {"gemini": 0, "openrouter": 1, "huggingface": 2}
_VISION_MODELS = {"openrouter": "openrouter/free", "huggingface": "Qwen/Qwen3-VL-8B-Instruct"}
_YOUTUBE = "https://youtube.googleapis.com/upload/youtube/v3/videos"
_YOUTUBE_HOSTS = {"youtube.googleapis.com", "www.googleapis.com"}
_YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


class StudioCloudError(ValueError):
    """A message suitable for the Studio UI."""


def _image_part(photo: Path) -> dict:
    encoded = base64.b64encode(normalize_for_vision(photo)).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}


def vision_text(photos: Iterable[Path], prompt: str, candidates: Iterable[dict]) -> str:
    """Send resized images without metadata only to explicitly enabled Vision providers."""
    user_parts = [{"type": "text", "text": prompt}, *(_image_part(item) for item in photos)]
    ordered = sorted(
        (candidate for candidate in candidates if candidate.get("provider") in _VISION_ORDER
         and candidate.get("free_plan_confirmed") is True),
        key=lambda candidate: _VISION_ORDER[candidate["provider"]],
    )
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(15, connect=5)) as client:
        for candidate in ordered[:4]:
            model = _VISION_MODELS.get(candidate["provider"]) or resolve_cloud_model(candidate)
            if not model:
                continue
            headers = cloud_headers(candidate) | {"Accept": "application/json", "Accept-Encoding": "identity"}
            payload = {"model": model, "messages": [{"role": "user", "content": user_parts}], "max_tokens": 420}
            try:
                with client.stream("POST", cloud_url(candidate), headers=headers, json=payload) as response:
                    response.raise_for_status()
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        if len(raw) + len(chunk) > 96_000:
                            break
                        raw.extend(chunk)
                    else:
                        data = httpx.Response(200, content=bytes(raw)).json()
                        result = data["choices"][0]["message"]["content"]
                        if isinstance(result, str) and result.strip():
                            return result.strip()[:1800]
            except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError):
                continue
    raise StudioCloudError("No configured free Vision provider completed the request.")


def youtube_upload(path: Path, metadata: dict[str, Any], token: str) -> str:
    """Send a reviewed video to YouTube as private via a fixed resumable endpoint."""
    size = path.stat().st_size
    payload = {
        "snippet": {
            "title": metadata["title"][:100],
            "description": metadata["description"][:4800],
            "tags": [str(tag)[:60] for tag in metadata["tags"][:15]],
            "categoryId": "22",
        },
        "status": {"privacyStatus": "private"},
    }
    headers = {"Authorization": f"Bearer {token}"}
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(90, connect=8)) as client:
            start = client.post(
                _YOUTUBE, params={"uploadType": "resumable", "part": "snippet,status"}, json=payload,
                headers=headers | {"X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
            )
            start.raise_for_status()
            location = httpx.URL(start.headers.get("location", ""))
            if (location.scheme != "https" or location.host not in _YOUTUBE_HOSTS or location.port not in {None, 443}
                    or location.userinfo or location.fragment or location.path != "/upload/youtube/v3/videos"):
                raise StudioCloudError("YouTube returned an unrecognized upload destination.")
            with path.open("rb") as data:
                chunks = iter(lambda: data.read(256 * 1024), b"")
                reply = client.put(location, content=chunks,
                                   headers=headers | {"Content-Type": "video/mp4", "Content-Length": str(size)})
            reply.raise_for_status()
            identifier = reply.json().get("id")
            if not isinstance(identifier, str) or not _YOUTUBE_ID.fullmatch(identifier):
                raise StudioCloudError("YouTube did not return a verifiable video ID. Check your channel before retrying.")
            return identifier
    except (httpx.HTTPError, OSError, ValueError) as exc:
        if isinstance(exc, StudioCloudError):
            raise
        raise StudioCloudError("YouTube could not confirm the upload. Verify your OAuth token and channel before retrying.") from exc
