"""Consent-gated text-only cloud inference with local Ollama fallback."""

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from functools import partial
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from chat_progress import progress
from connection_providers import (
    _MODEL_ID,
    CLOUD_FIELDS,
    CLOUD_PRESETS,
    ConnectionError,
    _openrouter_free_model,
    cloud_headers,
    cloud_model_catalog,
    cloud_url,
    endpoint,
    resolve_cloud_model,
    validate_cloud_config,
)
from privacy import SafeStream, SecretRedactor
from web_tools import _resolve_public

_MODES = frozenset({"auto", "turbo", "sol-ultra"})
_FLAGSHIP_POOL = ("gemini", "openrouter", "cerebras", "groq", "mistral", "huggingface", "cloudflare")
_STUDIO_POOL = ("gemini", "openrouter", "huggingface", "cloudflare")
_PREFERRED_WITHOUT_GROQ = frozenset({"gemini", "openrouter"})
_TEXT_ROLES = frozenset({"system", "user", "assistant"})
_MAX_INPUT_BYTES = 64_000
_MAX_STREAM_BYTES = 3 * 1024 * 1024
_MAX_SSE_FRAME = 512 * 1024
_MAX_TOKENS = 2048
_PROVIDER_TIMEOUT = 75
SOL_ULTRA_CONTEXT = 1_000_000
SOL_ULTRA_FIRST_TOKEN_TIMEOUT = 3.5
SOL_ULTRA_CATALOG_TTL = 15 * 60
_SOL_ULTRA_CATALOG_TIMEOUT = 5
_SOL_ULTRA_CATALOG_RETRY = 60
_SOL_ULTRA_CATALOG_URL = httpx.URL("https://openrouter.ai/api/v1/models")
_SOL_ULTRA_CATALOG_BYTES = 4 * 1024 * 1024
_SOL_ULTRA_COLD_WAIT = 0.4
_SOL_ULTRA_DIRECT_MODELS = 4
_SOL_ULTRA_FREE_ROUTER = "openrouter/free"
_SOL_ULTRA_FLASH = ("gemini-3.8-flash", "gemini-3.5-flash-lite")
_DEFAULT_RATE_LIMIT_WAIT = 60
_MAX_RATE_LIMIT_WAIT = 86_400
_BILLING_WAIT = 300
_LATENCIES = {}
_TOOL_PROVIDERS = frozenset({"gemini", "openrouter"})
_TOOL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}\Z")
_CALL_ID = re.compile(r"[!-~]{1,256}\Z")
_MAX_TOOL_CALLS = 5
_MAX_TOOL_ARGUMENT_BYTES = 72_000
_MAX_TOOL_METADATA_BYTES = 64_000


class CloudFailure(RuntimeError):
    """A provider failure described without upstream messages or credentials."""

    def __init__(self, message, *, model_unavailable=False, cooldown: float = 0, status=None, partial=False):
        super().__init__(message)
        self.model_unavailable = model_unavailable
        self.cooldown = cooldown
        self.status = status
        self.partial = partial


class _NoProviderCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


@dataclass(frozen=True)
class SolUltraModel:
    id: str
    context_length: int
    tool_capable: bool = field(default=False, compare=False)


class CloudHTTPPool:
    """Own pooled HTTPS clients for the lifetime of one app event loop."""

    def __init__(self):
        self._clients: dict[tuple[str, int], httpx.AsyncClient] = {}
        self._cooldowns: dict[str, float] = {}
        self._sol_models: tuple[SolUltraModel, ...] = ()
        self._sol_refresh_at = 0.0
        self._sol_refresh_lock = asyncio.Lock()
        self._closed = False

    def client(self, host: str, port: int) -> httpx.AsyncClient:
        if self._closed:
            raise CloudFailure("the cloud connection pool is shutting down")
        origin = (host, port)
        if origin not in self._clients:
            # The request URL is a pinned IP. Separate clients keep TLS sessions
            # isolated when different providers resolve to the same IP.
            self._clients[origin] = httpx.AsyncClient(
                timeout=httpx.Timeout(24, connect=4), trust_env=False, follow_redirects=False, http2=True,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=90),
                cookies=CookieJar(policy=_NoProviderCookies()),
            )
        return self._clients[origin]

    def cooling_down(self, scope: str) -> bool:
        until = self._cooldowns.get(scope, 0)
        if until > time.monotonic():
            return True
        self._cooldowns.pop(scope, None)
        return False

    def defer(self, scope: str, seconds: float) -> None:
        if len(self._cooldowns) >= 64 and scope not in self._cooldowns:
            for key in list(self._cooldowns):
                if not self.cooling_down(key):
                    break
            else:
                return
        self._cooldowns[scope] = max(self._cooldowns.get(scope, 0), time.monotonic() + seconds)

    async def refresh_sol_ultra_catalog(self, is_enabled) -> None:
        """Refresh public metadata in the background while Sol-Ultra is selected."""
        while not self._closed:
            if is_enabled():
                await get_live_sol_ultra_models(cloud_pool=self)
            await asyncio.sleep(5)

    async def aclose(self) -> None:
        self._closed = True
        clients = list(self._clients.values())
        self._clients.clear()
        await asyncio.gather(*(client.aclose() for client in clients))


@asynccontextmanager
async def _provider_client(host, port, pool):
    # Custom addresses can change arbitrarily. Keep their transport bounded to
    # the request and revalidate public DNS before sending any prompt or key.
    if pool is None:
        async with httpx.AsyncClient(timeout=httpx.Timeout(24, connect=4), trust_env=False,
                                     follow_redirects=False, http2=False) as client:
            yield client
    else:
        yield pool.client(host, port)


def _sol_family(model: str) -> int:
    name = model.casefold()
    if "nemotron-3-ultra" in name:
        return 0
    if "inkling" in name:
        return 1
    if "nemotron-3" in name and "super" in name:
        return 2
    if "gemma-4-31b" in name:
        return 3
    if "gemma-4" in name:
        return 4
    return 5


def _rank_sol_ultra_models(payload) -> tuple[SolUltraModel, ...]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise CloudFailure("the OpenRouter model catalog was invalid")
    models: dict[str, SolUltraModel] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("active") is False:
            continue
        model, length = row.get("id"), row.get("context_length")
        top_provider = row.get("top_provider")
        endpoint_length = top_provider.get("context_length") if isinstance(top_provider, dict) else None
        if type(length) is int and type(endpoint_length) is int and endpoint_length > 0:
            length = min(length, endpoint_length)
        if (not isinstance(model, str) or not _MODEL_ID.fullmatch(model)
                or type(length) is not int or length < 256_000 or not _openrouter_free_model(row, model)):
            continue
        if row.get("is_open_weight") is False:
            continue
        context = min(length, SOL_ULTRA_CONTEXT)
        if model not in models or context < models[model].context_length:
            parameters = row.get("supported_parameters")
            models[model] = SolUltraModel(model, context, isinstance(parameters, list) and "tools" in parameters)
    return tuple(sorted(models.values(), key=lambda entry: (
        _sol_family(entry.id), -entry.context_length, entry.id,
    )))


async def _fetch_sol_ultra_catalog(cloud_pool):
    host = _SOL_ULTRA_CATALOG_URL.host
    addresses = await asyncio.to_thread(_resolve_public, host, 443)
    async with _provider_client(host, 443, cloud_pool) as client:
        for address in addresses[:3]:
            try:
                async with client.stream(
                    "GET", _SOL_ULTRA_CATALOG_URL.copy_with(host=str(address)),
                    headers={"Host": host, "Accept": "application/json", "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": host},
                ) as response:
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                        raise CloudFailure("the OpenRouter model catalog was unexpectedly compressed")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > _SOL_ULTRA_CATALOG_BYTES:
                            raise CloudFailure("the OpenRouter model catalog exceeded the local size limit")
                        data.extend(chunk)
                    return _parse_response(data)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                continue
    raise CloudFailure("the OpenRouter model catalog could not be reached securely")


async def get_live_sol_ultra_models(*, cloud_pool: CloudHTTPPool | None = None) -> tuple[SolUltraModel, ...]:
    """Discover free text models from OpenRouter without sending prompts or credentials."""
    if cloud_pool is None:
        pool = CloudHTTPPool()
        try:
            return await get_live_sol_ultra_models(cloud_pool=pool)
        finally:
            await pool.aclose()
    if time.monotonic() < cloud_pool._sol_refresh_at:
        return cloud_pool._sol_models
    async with cloud_pool._sol_refresh_lock:
        if time.monotonic() < cloud_pool._sol_refresh_at:
            return cloud_pool._sol_models
        try:
            async with asyncio.timeout(_SOL_ULTRA_CATALOG_TIMEOUT):
                cloud_pool._sol_models = _rank_sol_ultra_models(await _fetch_sol_ultra_catalog(cloud_pool))
        except (CloudFailure, httpx.HTTPError, OSError, ValueError):
            cloud_pool._sol_models = ()
            cloud_pool._sol_refresh_at = time.monotonic() + _SOL_ULTRA_CATALOG_RETRY
        else:
            cloud_pool._sol_refresh_at = time.monotonic() + SOL_ULTRA_CATALOG_TTL
        return cloud_pool._sol_models


def _public_input(messages, redactor, *, sol_ultra=False):
    max_messages = 2048 if sol_ultra else 64
    max_bytes = 4 * SOL_ULTRA_CONTEXT if sol_ultra else _MAX_INPUT_BYTES
    if not isinstance(messages, (list, tuple)) or not 1 <= len(messages) <= max_messages:
        return None
    result = []
    total = 0
    for item in messages:
        if not isinstance(item, dict) or set(item) != {"role", "content"}:
            return None
        role, content = item["role"], item["content"]
        if not isinstance(role, str) or role not in _TEXT_ROLES or not isinstance(content, str) or "\0" in content:
            return None
        if redactor.contains(content):
            return None
        try:
            total += len(content.encode("utf-8"))
        except UnicodeError:
            return None
        if total > max_bytes:
            return None
        result.append({"role": role, "content": content})
    return result if any(item["role"] == "user" and item["content"].strip() for item in result) else None


def _fit_sol_context(messages, context_length):
    # Match the app's UTF-8 estimate, reserving room for response and chat framing.
    budget = int((context_length - _MAX_TOKENS - 256) * 2.45)
    if messages[-1]["role"] != "user":
        return None
    start = 0
    while start < len(messages) - 1 and messages[start]["role"] == "system":
        start += 1

    def cost(message):
        return len(message["content"].encode("utf-8")) + 32

    required = messages[:start]
    last = messages[-1]
    budget -= cost(last) + sum(map(cost, required))
    if budget < 0:
        return None
    selected = []
    for index in range(len(messages) - 2, start - 1, -1):
        item = messages[index]
        size = cost(item)
        if size > budget:
            break
        selected.append(item)
        budget -= size
    while selected and selected[-1]["role"] == "assistant":
        selected.pop()
    return [*required, *reversed(selected), last]


async def _sol_ultra_candidates(configured, cloud_pool, *, require_tools=False):
    openrouter, gemini = {}, {}
    for item in configured:
        if item["provider"] == "openrouter":
            openrouter.setdefault(item["api_key"], item)
        elif item["provider"] == "gemini":
            gemini.setdefault(item["api_key"], item)
    ranked = ()
    if openrouter:
        # The periodic refresh normally warms this cache. Bound a cold request's
        # catalog wait separately from each inference candidate's token deadline.
        try:
            async with asyncio.timeout(_SOL_ULTRA_COLD_WAIT):
                ranked = await get_live_sol_ultra_models(cloud_pool=cloud_pool)
        except TimeoutError:
            pass
    direct = [model for model in ranked if not require_tools or model.tool_capable]
    selected = [*direct[:_SOL_ULTRA_DIRECT_MODELS], SolUltraModel(_SOL_ULTRA_FREE_ROUTER, 200_000)]
    candidates = [
        {**config, "model": model.id, "resolved_model": model.id, "context_length": model.context_length}
        for model in selected for config in openrouter.values()
    ]
    for config in gemini.values():
        catalog = cloud_model_catalog(config, allow_network=False)
        # Reviewed presets are the cold-start fallback. New models require a
        # live catalog intersected with Google's own free pricing documentation.
        eligible = set(catalog.models) if catalog.source in {"live", "cached"} else set(_SOL_ULTRA_FLASH)
        fast = [model for model in _SOL_ULTRA_FLASH if model in eligible]
        other = sorted(model for model in eligible - set(fast) if model.startswith("gemini-")
                       and ("flash" in model or "pro" in model))
        for model in (*fast, *other[:1]):
            context = SOL_ULTRA_CONTEXT if model in _SOL_ULTRA_FLASH else 128_000
            candidates.append({**config, "model": model, "resolved_model": model, "context_length": context})
    return candidates


def _ordered_providers(providers, mode, *, flagship=False):
    configured = []
    seen = set()
    for record in providers or ():
        if (not isinstance(record, dict) or record.get("enabled", True) is not True
                or record.get("free_plan_confirmed") is not True):
            continue
        try:
            config = validate_cloud_config({key: record[key] for key in CLOUD_FIELDS & record.keys()}, require_eligible=False)
        except (ConnectionError, TypeError):
            continue
        identity = (config["provider"], config.get("endpoint"), config.get("account_id"), config["api_key"], config["model"])
        if identity in seen:
            continue
        seen.add(identity)
        config["id"] = str(record.get("id") or config["provider"])
        configured.append(config)
    if mode == "turbo":
        return sorted(configured, key=lambda item: (_LATENCIES.get(item["id"], float("inf")), item["priority"]))
    if flagship:
        order = {provider: index for index, provider in enumerate(_FLAGSHIP_POOL)}
        return sorted(configured, key=lambda item: (item["priority"], order.get(item["provider"], len(order))))
    if any(item["provider"] == "huggingface" for item in configured):
        return sorted(configured, key=lambda item: (
            _STUDIO_POOL.index(item["provider"]) if item["provider"] in _STUDIO_POOL else len(_STUDIO_POOL),
            item["priority"],
        ))
    return sorted(configured, key=lambda item: item["priority"])


async def _prefer_groq_alternatives(candidates):
    for candidate in candidates:
        if candidate["provider"] == "groq":
            candidate["resolved_model"] = await asyncio.to_thread(resolve_cloud_model, candidate)
            if candidate["resolved_model"] is not None:
                return
    candidates.sort(key=lambda candidate: candidate["provider"] not in _PREFERRED_WITHOUT_GROQ)


def _record_latency(identifier, elapsed):
    if len(_LATENCIES) >= 64 and identifier not in _LATENCIES:
        del _LATENCIES[next(iter(_LATENCIES))]
    previous = _LATENCIES.get(identifier, elapsed)
    _LATENCIES[identifier] = 0.7 * previous + 0.3 * elapsed


def _rate_limit_wait(retry_after: str) -> float:
    retry_after = retry_after.strip()
    if retry_after.isascii() and retry_after.isdecimal():
        if len(retry_after) > 5:
            return _MAX_RATE_LIMIT_WAIT
        seconds = float(retry_after)
    else:
        try:
            resume = parsedate_to_datetime(retry_after)
            if resume.tzinfo is None:
                resume = resume.replace(tzinfo=UTC)
            seconds = resume.timestamp() - time.time()
        except (ValueError, OverflowError, OSError):
            return _DEFAULT_RATE_LIMIT_WAIT
    return max(1, min(seconds, _MAX_RATE_LIMIT_WAIT))


def _status_failure(status, *, model_unavailable=False, retry_after=""):
    if model_unavailable or status in {404, 410}:
        return CloudFailure("the selected model is unavailable", model_unavailable=True)
    if status == 429:
        return CloudFailure("its rate limit or free quota was reached", cooldown=_rate_limit_wait(retry_after))
    if status == 402:
        return CloudFailure("the provider requested billing or credits", cooldown=_BILLING_WAIT, status=status)
    if status in {401, 403}:
        return CloudFailure("the API key or free-tier access was rejected", status=status)
    if 300 <= status < 400:
        return CloudFailure("the endpoint redirected")
    if status >= 500:
        return CloudFailure(f"the provider returned HTTP {status}")
    return CloudFailure(f"the request was rejected with HTTP {status}")


async def _model_error(response):
    if response.status_code not in {400, 422}:
        return False
    payload = bytearray()
    async for chunk in response.aiter_raw():
        if len(payload) + len(chunk) > 8192:
            return False
        payload.extend(chunk)
    try:
        data = json.loads(payload)
    except (UnicodeError, ValueError, RecursionError):
        return False
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return False
    return error.get("code") in ("model_decommissioned", "model_not_found", "model_disabled", "model_unavailable", "unsupported_model")


def _output_piece(item, native):
    if not isinstance(item, dict):
        raise CloudFailure("the provider returned an invalid response")
    if item.get("error") or item.get("success") is False:
        raise CloudFailure("the provider reported an inference error")
    if native:
        data = item.get("result", item)
        if not isinstance(data, dict):
            raise CloudFailure("the provider returned an invalid response")
        text = data.get("response", "")
        finished = data.get("done") is True or bool(data.get("finish_reason"))
    else:
        choices = item.get("choices") or []
        if not isinstance(choices, list) or (choices and not isinstance(choices[0], dict)):
            raise CloudFailure("the provider returned an invalid response")
        choice = choices[0] if choices else {}
        message = choice.get("delta", choice.get("message", {}))
        if not isinstance(message, dict):
            raise CloudFailure("the provider returned an invalid response")
        text = message.get("content") or ""
        finished = bool(choice.get("finish_reason"))
    if not isinstance(text, str):
        raise CloudFailure("the provider returned a non-text response")
    return text, finished


async def _sse_frames(response):
    buffer = b""
    fields = []
    event_size = total = 0
    async for chunk in response.aiter_raw():
        total += len(chunk)
        if total > _MAX_STREAM_BYTES:
            raise CloudFailure("the cloud response exceeded the local size limit")
        rows = (buffer + chunk).split(b"\n")
        buffer = rows.pop()
        if len(buffer) > _MAX_SSE_FRAME:
            raise CloudFailure("the cloud response contained an oversized frame")
        for row in rows:
            row = row.removesuffix(b"\r")
            if not row:
                if fields:
                    yield b"\n".join(fields)
                fields, event_size = [], 0
            elif row.startswith(b"data:"):
                field = row[5:].removeprefix(b" ")
                event_size += len(field) + 1
                if event_size > _MAX_SSE_FRAME:
                    raise CloudFailure("the cloud response contained an oversized frame")
                fields.append(field)
    if buffer.startswith(b"data:"):
        fields.append(buffer[5:].removeprefix(b" "))
    if fields:
        yield b"\n".join(fields)


def _parse_response(data):
    try:
        return json.loads(data)
    except (UnicodeError, ValueError, RecursionError):
        raise CloudFailure("the provider returned malformed JSON") from None


async def _response_tokens(response, native):
    content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise CloudFailure("the provider returned an unsupported compressed response")
    if content_type == "application/json":
        data = bytearray()
        async for chunk in response.aiter_raw():
            if len(data) + len(chunk) > _MAX_STREAM_BYTES:
                raise CloudFailure("the cloud response exceeded the local size limit")
            data.extend(chunk)
        text, _ = _output_piece(_parse_response(data), native)
        if not text.strip():
            raise CloudFailure("the provider returned no text")
        yield text
        return
    if content_type != "text/event-stream":
        raise CloudFailure("the cloud endpoint did not return a text stream")
    had_text = finished = False
    async for frame in _sse_frames(response):
        if frame.strip() == b"[DONE]":
            finished = True
            break
        text, marker = _output_piece(_parse_response(frame), native)
        finished |= marker
        if text:
            had_text |= bool(text.strip())
            yield text
    if not finished:
        raise CloudFailure("its response stream ended early")
    if not had_text:
        raise CloudFailure("the provider returned no text")


def _argument_text(value):
    try:
        if isinstance(value, str) and len(value.encode("utf-8")) <= _MAX_TOOL_ARGUMENT_BYTES:
            return value
    except UnicodeError:
        pass
    raise CloudFailure("the provider returned oversized or invalid tool arguments")


def _tool_call(raw):
    function = raw.get("function") if isinstance(raw, dict) else None
    if not isinstance(function, dict) or raw.get("type") != "function":
        raise CloudFailure("the provider returned an invalid function call")
    identifier, name = raw.get("id"), function.get("name")
    if not isinstance(identifier, str) or not _CALL_ID.fullmatch(identifier):
        raise CloudFailure("the provider returned an invalid tool call identifier")
    if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
        raise CloudFailure("the provider returned an invalid tool name")
    call = {"type": "function", "id": identifier,
            "function": {"name": name, "arguments": _argument_text(function.get("arguments"))}}
    # Gemini may require the opaque thought signature on the next turn. Never expose it as chat text.
    extra = raw.get("extra_content")
    google = extra.get("google") if isinstance(extra, dict) else None
    signature = google.get("thought_signature") if isinstance(google, dict) else None
    if isinstance(signature, str) and signature.isascii() and 0 < len(signature) <= _MAX_TOOL_METADATA_BYTES:
        call["extra_content"] = {"google": {"thought_signature": signature}}
    return call


def _merge_tool_chunk(calls, fragments):
    if not isinstance(fragments, list) or len(fragments) > _MAX_TOOL_CALLS:
        raise CloudFailure("the provider returned invalid tool-call deltas")
    for position, fragment in enumerate(fragments):
        if not isinstance(fragment, dict) or fragment.get("type", "function") != "function":
            raise CloudFailure("the provider returned an unsupported tool call")
        # Gemini OpenAI compatibility can omit `index` for a complete call.
        identifier = fragment.get("id")
        index = fragment.get("index")
        if "index" not in fragment:
            index = position
            if isinstance(identifier, str):
                previous = next((offset for offset, call in calls.items() if call.get("id") == identifier), None)
                if previous is not None:
                    index = previous
                elif index in calls and calls[index].get("id") is not None:
                    index = next((offset for offset in range(_MAX_TOOL_CALLS) if offset not in calls), -1)
        if type(index) is not int or not 0 <= index < _MAX_TOOL_CALLS:
            raise CloudFailure("the provider returned an invalid tool call index")
        call = calls.setdefault(index, {"type": "function", "function": {"name": "", "arguments": ""}})
        if identifier is not None:
            if not isinstance(identifier, str) or not _CALL_ID.fullmatch(identifier) or call.get("id", identifier) != identifier:
                raise CloudFailure("the provider returned a mismatched tool call identifier")
            call["id"] = identifier
        if fragment.get("extra_content") is not None:
            call["extra_content"] = fragment["extra_content"]
        function = fragment.get("function")
        if function is None:
            continue
        if not isinstance(function, dict):
            raise CloudFailure("the provider returned invalid function deltas")
        for key, limit in (("name", 64), ("arguments", _MAX_TOOL_ARGUMENT_BYTES)):
            chunk = function.get(key)
            if chunk is None:
                continue
            if not isinstance(chunk, str) or len(call["function"][key]) + len(chunk) > limit:
                raise CloudFailure("the provider exceeded the tool call size limit")
            call["function"][key] += chunk


def _reasoning_details(values):
    if not isinstance(values, list) or len(values) > 1024:
        raise CloudFailure("the provider returned invalid reasoning metadata")
    if any(not isinstance(detail, dict) for detail in values):
        raise CloudFailure("the provider returned invalid reasoning metadata")
    if len(json.dumps(values, ensure_ascii=True)) > _MAX_TOOL_METADATA_BYTES:
        raise CloudFailure("the provider exceeded the reasoning metadata size limit")
    return values


async def _tool_frames(response):
    content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise CloudFailure("the provider returned an unsupported compressed response")
    if content_type == "text/event-stream":
        async for frame in _sse_frames(response):
            yield frame
    elif content_type == "application/json":
        data = bytearray()
        async for chunk in response.aiter_raw():
            if len(data) + len(chunk) > _MAX_STREAM_BYTES:
                raise CloudFailure("the cloud response exceeded the local size limit")
            data.extend(chunk)
        yield data
    else:
        raise CloudFailure("the cloud endpoint did not return a supported response")


async def _response_tool_events(response) -> AsyncGenerator[tuple[str, Any], None]:
    calls = {}
    reasoning = []
    model = None
    had_text = ended = False
    finish_reason = None
    async for frame in _tool_frames(response):
        if frame.strip() == b"[DONE]":
            ended = True
            break
        packet = _parse_response(frame)
        if not isinstance(packet, dict) or packet.get("error"):
            raise CloudFailure("the provider reported an inference error")
        if model is None and isinstance(identifier := packet.get("model"), str) and _MODEL_ID.fullmatch(identifier):
            model = identifier
        choices = packet.get("choices") or []
        if not isinstance(choices, list) or len(choices) > 1 or (choices and not isinstance(choices[0], dict)):
            raise CloudFailure("the provider returned an invalid completion")
        if not choices:
            continue
        choice = choices[0]
        message = choice.get("delta", choice.get("message", {}))
        if not isinstance(message, dict):
            raise CloudFailure("the provider returned an invalid message")
        if (fragments := message.get("tool_calls")) is not None:
            _merge_tool_chunk(calls, fragments)
            if fragments:
                yield "tool_delta", None
        if (details := message.get("reasoning_details")) is not None:
            reasoning = _reasoning_details([*reasoning, *_reasoning_details(details)])
        chunk = message.get("content")
        if chunk is not None:
            if not isinstance(chunk, str):
                raise CloudFailure("the provider returned a non-text message")
            had_text |= bool(chunk.strip())
            if chunk:
                yield "token", chunk
        if reason := choice.get("finish_reason"):
            finish_reason = reason
            if finish_reason not in ("stop", "tool_calls", "function_call"):
                raise CloudFailure("the provider stopped before completing the turn")
    if calls:
        if finish_reason is None or sorted(calls) != list(range(len(calls))):
            raise CloudFailure("the provider ended before completing its tool calls")
        completed = [_tool_call(calls[index]) for index in sorted(calls)]
        if len({call["id"] for call in completed}) != len(completed):
            raise CloudFailure("the provider repeated a tool call identifier")
        yield "tool_calls", {"tool_calls": completed, "reasoning_details": reasoning, "model": model}
    elif finish_reason in ("tool_calls", "function_call") or not had_text or (not ended and finish_reason != "stop"):
        raise CloudFailure("the provider ended before producing a complete reply")


async def _stream_provider(config, messages, temperature, *, pool=None, tools=None) -> AsyncGenerator[Any, None]:
    provider = config["provider"]
    native = provider == "cloudflare"
    payload = {"messages": messages, "stream": True}
    if provider != "gemini":
        payload["temperature"] = temperature
    if not native:
        payload["model"] = config["model"]
    if provider == "openrouter" and "context_length" in config:
        payload["provider"] = {"sort": "latency", "max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0}}
    if tools is not None:
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        if provider == "openrouter":
            payload.setdefault("provider", {"max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0}})
            if tools:
                payload["provider"]["require_parameters"] = True
    limit_parameter = "max_completion_tokens" if provider == "groq" else "max_tokens"
    payload[limit_parameter] = _MAX_TOKENS
    try:
        url, host, port = endpoint(cloud_url(config))
        addresses = await asyncio.to_thread(_resolve_public, host, port)
    except (ValueError, OSError):
        raise CloudFailure("its public HTTPS endpoint could not be resolved") from None
    host_header = f"[{host}]" if ":" in host else host
    if port != 443:
        host_header += f":{port}"
    headers = {**cloud_headers(config), "Host": host_header, "Accept-Encoding": "identity", "User-Agent": "SuperAI/1.0"}
    for address in addresses[:3]:
        target = url.copy_with(host=str(address))
        try:
            async with (
                _provider_client(host, port, None if provider == "custom" else pool) as client,
                client.stream("POST", target, headers=headers, json=payload,
                              extensions={"sni_hostname": host}) as response,
            ):
                if not response.is_success:
                    raise _status_failure(response.status_code, model_unavailable=await _model_error(response),
                                          retry_after=response.headers.get("retry-after", ""))
                parser = _response_tokens(response, native) if tools is None else _response_tool_events(response)
                async for token in parser:
                    yield token
                return
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue
        except httpx.TimeoutException:
            raise CloudFailure("the provider timed out") from None
        except httpx.HTTPError:
            raise CloudFailure("its response stream was interrupted") from None
    raise CloudFailure("its HTTPS service could not be reached securely")


def has_tool_provider(providers):
    """Check local configuration without performing network requests."""
    return any(item["provider"] in _TOOL_PROVIDERS for item in _ordered_providers(providers, "auto"))


def _tool_secret(call, redactor):
    raw = call["function"]["arguments"]
    if any(redactor.contains(value) for value in (call["id"], raw)):
        return True
    try:
        pending = [json.loads(raw)]
    except (ValueError, RecursionError):
        return False  # The tool dispatcher sends an invalid-arguments result without executing it.
    while pending:
        item = pending.pop()
        if isinstance(item, str) and redactor.contains(item):
            return True
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _public_tool_input(messages, redactor, *, sol_ultra):
    count_limit = 2048 if sol_ultra else 80
    byte_limit = 4 * SOL_ULTRA_CONTEXT if sol_ultra else 160_000
    if not isinstance(messages, (list, tuple)) or not 1 <= len(messages) <= count_limit:
        return None
    checked = []
    remaining: set[str] = set()
    for item in messages:
        if not isinstance(item, dict):
            return None
        role, content = item.get("role"), item.get("content")
        if not isinstance(role, str) or (content is not None and (
                not isinstance(content, str) or "\0" in content or redactor.contains(content))):
            return None
        if remaining:
            identifier = item.get("tool_call_id")
            if (role != "tool" or not isinstance(content, str) or set(item) != {"role", "content", "tool_call_id"}
                    or not isinstance(identifier, str) or identifier not in remaining):
                return None
            remaining.remove(identifier)
            checked.append({"role": role, "content": content, "tool_call_id": identifier})
        elif role == "assistant" and "tool_calls" in item:
            raw = item["tool_calls"]
            if (not isinstance(raw, list) or not 1 <= len(raw) <= _MAX_TOOL_CALLS
                    or set(item) - {"role", "content", "tool_calls", "reasoning_details"}):
                return None
            calls = [_tool_call(call) for call in raw]
            remaining = {call["id"] for call in calls}
            if len(remaining) != len(calls) or any(_tool_secret(call, redactor) for call in calls):
                return None
            message: dict[str, Any] = {"role": role, "content": content, "tool_calls": calls}
            if "reasoning_details" in item:
                message["reasoning_details"] = _reasoning_details(item["reasoning_details"])
            checked.append(message)
        elif role in _TEXT_ROLES and isinstance(content, str) and set(item) == {"role", "content"}:
            checked.append({"role": role, "content": content})
        else:
            return None
    if remaining or not any(item["role"] == "user" and item["content"].strip() for item in checked):
        return None
    wire = json.dumps(checked, ensure_ascii=False, separators=(",", ":"))
    try:
        size = len(wire.encode("utf-8"))
    except UnicodeError:
        return None
    if size > byte_limit or redactor.contains(wire):
        return None
    return checked


async def _native_candidates(configured, mode, cloud_pool, tools, route):
    if route is not None:
        for item in _pinned_tool_candidate(configured, route):
            yield item
        return
    if mode == "sol-ultra":
        for item in await _sol_ultra_candidates(configured, cloud_pool, require_tools=bool(tools)):
            yield item
        return
    if mode == "auto":
        configured = sorted(configured, key=lambda item: item["provider"] != "gemini")
    for item in configured:
        if item["provider"] == "gemini" and item["model"] == "gemini-2.5-flash":
            # Google routes the retired 2.5 model ID to its successor.
            item = {**item, "model": "gemini-3.5-flash-lite"}
        model = await asyncio.to_thread(resolve_cloud_model, item)
        if model:
            yield {**item, "model": model, "resolved_model": model}
        if item["provider"] == "openrouter" and model != _SOL_ULTRA_FREE_ROUTER:
            yield {**item, "model": _SOL_ULTRA_FREE_ROUTER, "resolved_model": _SOL_ULTRA_FREE_ROUTER}


def _pinned_tool_candidate(configured, route):
    for item in configured:
        if item["provider"] != route.get("provider") or item["id"] != route.get("connection_id"):
            continue
        model = route.get("model")
        if not isinstance(model, str) or not _MODEL_ID.fullmatch(model) or item["api_key"] in model:
            return []
        if item["provider"] == "gemini" and model not in cloud_model_catalog(item, allow_network=False).models:
            return []
        return [{**item, "model": model, "resolved_model": model}]
    return []


async def stream_tool_turn(messages, providers, tools, *, mode, private, allow_cloud, temperature=0.6,
                           secret_values=(), cloud_pool=None, route=None) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    """Stream one consent-gated turn, keeping continuation requests pinned to their provider."""
    if private is not False or allow_cloud is not True or not isinstance(mode, str) or mode not in _MODES:
        raise CloudFailure("cloud tools are unavailable for this conversation")
    configured = [item for item in _ordered_providers(providers, mode, flagship=cloud_pool is not None)
                  if item["provider"] in _TOOL_PROVIDERS]
    redactor = SecretRedactor([*secret_values, *(item["api_key"] for item in configured)])
    public = _public_tool_input(messages, redactor, sol_ultra=mode == "sol-ultra")
    if public is None or not configured:
        raise CloudFailure("no eligible native tool route was available")
    if route is None and any(item["role"] == "tool" for item in public):
        raise CloudFailure("the tool result has no matching cloud route")
    names = {definition["function"]["name"] for definition in tools}
    async for candidate in _native_candidates(configured, mode, cloud_pool, tools, route):
        provider = candidate["provider"]
        scope = f"{provider}:tools:{candidate['model']}" if provider == "openrouter" else provider
        if cloud_pool is not None and (cloud_pool.cooling_down(provider) or cloud_pool.cooling_down(scope)):
            continue
        selected = {"provider": provider, "label": CLOUD_PRESETS[provider]["label"],
                    "model": candidate["model"], "connection_id": candidate["id"]}
        context_length = candidate.get("context_length")
        request = public
        if type(context_length) is int and route is None:
            request = _fit_sol_context(public, context_length)
            if request is None:
                continue
            selected["context_length"] = context_length
        elif route is not None and type(route.get("context_length")) is int:
            selected["context_length"] = route["context_length"]
        filtered = SafeStream(redactor)
        text = []
        prefix = ""
        batch = None
        first = True
        exposed = False
        try:
            loop = asyncio.get_running_loop()
            started = loop.time()
            target = SOL_ULTRA_FIRST_TOKEN_TIMEOUT if mode == "sol-ultra" else _PROVIDER_TIMEOUT
            async with asyncio.timeout(target) as deadline, aclosing(_stream_provider(
                    candidate, request, float(max(0.0, min(1.0, temperature))), pool=cloud_pool, tools=tools)) as stream:
                async for kind, data in stream:
                    if first and (kind == "tool_delta" or (kind == "token" and data.strip())):
                        first = False
                        deadline.reschedule(started + _PROVIDER_TIMEOUT)
                        _record_latency(candidate["id"], loop.time() - started)
                    if kind == "tool_calls":
                        batch = data
                    elif kind == "token" and (piece := filtered.push(data)):
                        if not exposed:
                            if not piece.strip():
                                prefix = (prefix + piece)[-1024:]
                                continue
                            yield "route", selected
                            exposed = True
                            piece = prefix + piece
                        text.append(piece)
                        yield "token", {"content": piece}
            if remainder := filtered.finish():
                if len(remainder) >= 8 and any(secret.startswith(remainder) for secret in redactor.values):
                    remainder = "[redacted]"
                if not exposed and remainder.strip():
                    yield "route", selected
                    exposed = True
                    remainder = prefix + remainder
                if exposed:
                    text.append(remainder)
                    yield "token", {"content": remainder}
            if batch is not None:
                calls = batch["tool_calls"]
                if any(call["function"]["name"] not in names or _tool_secret(call, redactor) for call in calls):
                    raise CloudFailure("the provider proposed an unsupported or credential-bearing tool call")
                # Preserve the model that produced the tool call. The continuation retains the hard $0 price cap.
                actual = batch["model"]
                if (provider == "openrouter" and selected["model"] == _SOL_ULTRA_FREE_ROUTER and actual
                        and not redactor.contains(actual)):
                    selected = {**selected, "model": actual}
                assistant: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None, "tool_calls": calls}
                if provider == "openrouter" and batch["reasoning_details"]:
                    assistant["reasoning_details"] = batch["reasoning_details"]
                if not exposed:
                    yield "route", selected
                yield "tool_calls", {"message": assistant}
            elif not exposed:
                raise CloudFailure("the provider returned no visible reply")
            yield "done", selected
            return
        except (CloudFailure, httpx.HTTPError, OSError) as exc:
            if exposed:
                raise CloudFailure("the cloud provider could not finish the reply", partial=True) from None
            if isinstance(exc, CloudFailure) and exc.cooldown and cloud_pool is not None:
                cloud_pool.defer(provider if exc.status == 402 else scope, exc.cooldown)
    raise CloudFailure("no eligible native tool route returned a response")


async def stream_cascade(messages, providers, local_stream, *, mode, private, allow_cloud, temperature=0.6,
                         local_model="", secret_values=(), cloud_attempt=None,
                         cloud_pool: CloudHTTPPool | None = None) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    """Yield route, progress and output events. The caller owns privacy assessment and local prompting."""
    sol_ultra = mode == "sol-ultra"
    candidates = []
    if private is False and allow_cloud is True and isinstance(mode, str) and mode in _MODES:
        candidates = _ordered_providers(providers, mode, flagship=cloud_pool is not None)
    hidden = {secret for secret in secret_values if isinstance(secret, str) and secret}
    hidden.update(item["api_key"] for item in candidates)
    redactor = SecretRedactor(hidden)
    public = _public_input(messages, redactor, sol_ultra=sol_ultra) if candidates else None
    providers_present = {candidate["provider"] for candidate in candidates}
    if sol_ultra and public is not None:
        candidates = await _sol_ultra_candidates(candidates, cloud_pool)
    elif (cloud_pool is None and public is not None and "huggingface" not in providers_present
            and providers_present & _PREFERRED_WITHOUT_GROQ and providers_present - _PREFERRED_WITHOUT_GROQ):
        if "groq" in providers_present:
            yield progress("provider.catalog", "Checking Groq model availability...")
        await _prefer_groq_alternatives(candidates)
    attempt = cloud_attempt or (partial(_stream_provider, pool=cloud_pool) if cloud_pool is not None else _stream_provider)
    deferred = set()
    rejected_keys = set()
    pending: deque[tuple[dict[str, Any], str | None]] = deque((candidate, None) for candidate in candidates if public is not None)
    while pending:
        candidate, replacement = pending.popleft()
        provider = candidate["provider"]
        if sol_ultra and (provider, candidate["api_key"]) in rejected_keys:
            continue
        scope = candidate["endpoint"] if provider == "custom" else provider
        model_scope = f"{scope}:{candidate['model']}" if sol_ultra and provider == "openrouter" else scope
        if (model_scope in deferred or scope in deferred or (cloud_pool is not None
                and (cloud_pool.cooling_down(scope) or cloud_pool.cooling_down(model_scope)))):
            continue
        label = CLOUD_PRESETS[provider]["label"]
        if replacement is None and "resolved_model" not in candidate:
            yield progress("provider.catalog", f"Checking {label} model availability...")
            selected = await asyncio.to_thread(resolve_cloud_model, candidate)
        else:
            selected = replacement or candidate["resolved_model"]
        if selected is None:
            yield "warning", {"message": "The provider catalog offers no verified free model. Trying the next route."}
            continue
        if candidate["model"] != selected:
            if replacement is None:
                yield "warning", {"message": "The saved model is unavailable. Trying a verified free model from this provider."}
            candidate = {**candidate, "model": selected}
        if cloud_pool is not None and cloud_pool.cooling_down(scope):
            continue
        route = {"provider": provider, "label": CLOUD_PRESETS[provider]["label"], "model": candidate["model"]}
        request_messages = public
        if sol_ultra:
            context_length = candidate["context_length"]
            request_messages = _fit_sol_context(public, context_length)
            if request_messages is None:
                continue
            route["context_length"] = context_length
        yield "route", route
        if provider == "gemini":
            label = "Google Gemini Flash" if "flash" in selected.casefold() else "Google Gemini"
        yield progress("provider.connect", f"Connecting to {label}...")
        redact = SafeStream(redactor)
        exposed = False
        first_token = None
        prefix = ""
        first_token_deadline = SOL_ULTRA_FIRST_TOKEN_TIMEOUT if sol_ultra else _PROVIDER_TIMEOUT
        try:
            started = time.monotonic()
            event_loop = asyncio.get_running_loop()
            finished_by = event_loop.time() + _PROVIDER_TIMEOUT
            async with asyncio.timeout(first_token_deadline) as deadline:
                async with aclosing(attempt(candidate, request_messages, float(max(0.0, min(1.0, temperature))))) as stream:
                    async for chunk in stream:
                        text = redact.push(chunk)
                        if sol_ultra and first_token is None:
                            if not text.strip():
                                prefix = (prefix + text)[-1024:]
                                continue
                            text, prefix = prefix + text, ""
                            deadline.reschedule(finished_by)
                        if text:
                            if first_token is None:
                                first_token = time.monotonic() - started
                            exposed = True
                            yield "token", {"content": text}
            remainder = redact.finish()
            if len(remainder) >= 8 and any(secret.startswith(remainder) for secret in redactor.values):
                remainder = "[redacted]"
            if sol_ultra and not exposed:
                if not remainder.strip():
                    raise CloudFailure("the provider returned no text")
                first_token = time.monotonic() - started
                remainder = prefix + remainder
            if remainder:
                exposed = True
                yield "token", {"content": remainder}
            if not exposed:
                raise CloudFailure("the provider returned no text")
        except (CloudFailure, httpx.HTTPError, OSError) as exc:
            yield progress("provider.connect", f"{label} could not finish the reply.", state="failed")
            if exposed:
                if sol_ultra:
                    raise CloudFailure(f"{label} could not finish the reply.") from None
                yield "reset", {"provider": provider}
            if isinstance(exc, CloudFailure):
                reason = str(exc)
                if exc.cooldown:
                    cooldown_scope = model_scope if sol_ultra and exc.status != 402 else scope
                    deferred.add(cooldown_scope)
                    if cloud_pool is not None:
                        cloud_pool.defer(cooldown_scope, exc.cooldown)
                if sol_ultra and exc.status in {401, 403}:
                    rejected_keys.add((provider, candidate["api_key"]))
            elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                reason = "the provider timed out"
                if sol_ultra and provider == "openrouter":
                    deferred.add(model_scope)
            else:
                reason = "its response stream was interrupted"
            alternative = None
            if not sol_ultra and isinstance(exc, CloudFailure) and exc.model_unavailable and replacement is None:
                yield progress("provider.catalog", f"Looking for another {label} model...")
                alternative = await asyncio.to_thread(resolve_cloud_model, candidate, replacement_for=selected)
            if alternative:
                pending.appendleft((candidate, alternative))
                next_step = "Trying a verified free replacement."
            else:
                next_step = "Trying the next route."
            yield "warning", {"message": f"{route['label']} could not finish because {redactor.text(reason)}. {next_step}"}
            continue
        if first_token is not None:
            _record_latency(candidate["id"], first_token)
        yield "done", route
        return
    local = {"provider": "ollama", "label": "Local Ollama", "model": local_model}
    yield progress("provider.local", "Using Local Ollama...")
    yield "route", local
    async with aclosing(local_stream()) as stream:
        async for token in stream:
            yield "token", {"content": token}
    yield "done", local
