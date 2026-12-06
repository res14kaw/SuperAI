"""Consent-gated text-only cloud inference with local Ollama fallback."""

import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from datetime import UTC
from email.utils import parsedate_to_datetime
from functools import partial
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from connection_providers import (
    CLOUD_FIELDS,
    CLOUD_PRESETS,
    ConnectionError,
    cloud_headers,
    cloud_url,
    endpoint,
    resolve_cloud_model,
    validate_cloud_config,
)
from privacy import SafeStream, SecretRedactor
from web_tools import _resolve_public

_MODES = frozenset({"auto", "turbo"})
_FLAGSHIP_POOL = ("gemini", "openrouter", "cerebras", "groq", "mistral", "huggingface", "cloudflare")
_STUDIO_POOL = ("gemini", "openrouter", "huggingface", "cloudflare")
_PREFERRED_WITHOUT_GROQ = frozenset({"gemini", "openrouter"})
_TEXT_ROLES = frozenset({"system", "user", "assistant"})
_MAX_INPUT_BYTES = 64_000
_MAX_STREAM_BYTES = 3 * 1024 * 1024
_MAX_SSE_FRAME = 512 * 1024
_MAX_TOKENS = 2048
_PROVIDER_TIMEOUT = 75
_DEFAULT_RATE_LIMIT_WAIT = 60
_MAX_RATE_LIMIT_WAIT = 86_400
_BILLING_WAIT = 300
_LATENCIES = {}


class CloudFailure(RuntimeError):
    """A provider failure described without upstream messages or credentials."""

    def __init__(self, message, *, model_unavailable=False, cooldown: float = 0):
        super().__init__(message)
        self.model_unavailable = model_unavailable
        self.cooldown = cooldown


class _NoProviderCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


class CloudHTTPPool:
    """Own pooled HTTPS clients for the lifetime of one app event loop."""

    def __init__(self):
        self._clients: dict[tuple[str, int], httpx.AsyncClient] = {}
        self._cooldowns: dict[str, float] = {}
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


def _public_input(messages, redactor):
    if not isinstance(messages, (list, tuple)) or not 1 <= len(messages) <= 64:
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
        if total > _MAX_INPUT_BYTES:
            return None
        result.append({"role": role, "content": content})
    return result if any(item["role"] == "user" and item["content"].strip() for item in result) else None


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
        return CloudFailure("the provider requested billing or credits", cooldown=_BILLING_WAIT)
    if status in {401, 403}:
        return CloudFailure("the API key or free-tier access was rejected")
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


async def _stream_provider(config, messages, temperature, *, pool=None):
    provider = config["provider"]
    native = provider == "cloudflare"
    payload = {"messages": messages, "stream": True}
    if provider != "gemini":
        payload["temperature"] = temperature
    if not native:
        payload["model"] = config["model"]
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
                async for token in _response_tokens(response, native):
                    yield token
                return
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue
        except httpx.TimeoutException:
            raise CloudFailure("the provider timed out") from None
        except httpx.HTTPError:
            raise CloudFailure("its response stream was interrupted") from None
    raise CloudFailure("its HTTPS service could not be reached securely")


async def stream_cascade(messages, providers, local_stream, *, mode, private, allow_cloud, temperature=0.6,
                         local_model="", secret_values=(), cloud_attempt=None,
                         cloud_pool: CloudHTTPPool | None = None) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    """Yield route/token/reset/warning/done events. The caller owns privacy assessment and local prompting."""
    candidates = []
    if private is False and allow_cloud is True and isinstance(mode, str) and mode in _MODES:
        candidates = _ordered_providers(providers, mode, flagship=cloud_pool is not None)
    hidden = {secret for secret in secret_values if isinstance(secret, str) and secret}
    hidden.update(item["api_key"] for item in candidates)
    redactor = SecretRedactor(hidden)
    public = _public_input(messages, redactor) if candidates else None
    providers_present = {candidate["provider"] for candidate in candidates}
    if (cloud_pool is None and public is not None and "huggingface" not in providers_present and providers_present & _PREFERRED_WITHOUT_GROQ
            and providers_present - _PREFERRED_WITHOUT_GROQ):
        await _prefer_groq_alternatives(candidates)
    attempt = cloud_attempt or (partial(_stream_provider, pool=cloud_pool) if cloud_pool is not None else _stream_provider)
    deferred = set()
    pending: deque[tuple[dict[str, Any], str | None]] = deque((candidate, None) for candidate in candidates if public is not None)
    while pending:
        candidate, replacement = pending.popleft()
        provider = candidate["provider"]
        scope = candidate["endpoint"] if provider == "custom" else provider
        if scope in deferred or (cloud_pool is not None and cloud_pool.cooling_down(scope)):
            continue
        selected = replacement or (candidate["resolved_model"] if "resolved_model" in candidate
                                   else await asyncio.to_thread(resolve_cloud_model, candidate))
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
        yield "route", route
        redact = SafeStream(redactor)
        exposed = False
        first_token = None
        try:
            started = time.monotonic()
            async with asyncio.timeout(_PROVIDER_TIMEOUT):
                async with aclosing(attempt(candidate, public, float(max(0.0, min(1.0, temperature))))) as stream:
                    async for chunk in stream:
                        text = redact.push(chunk)
                        if text:
                            if first_token is None:
                                first_token = time.monotonic() - started
                            exposed = True
                            yield "token", {"content": text}
            remainder = redact.finish()
            if len(remainder) >= 8 and any(secret.startswith(remainder) for secret in redactor.values):
                remainder = "[redacted]"
            if remainder:
                exposed = True
                yield "token", {"content": remainder}
            if not exposed:
                raise CloudFailure("the provider returned no text")
        except (CloudFailure, httpx.HTTPError, OSError) as exc:
            if exposed:
                yield "reset", {"provider": provider}
            if isinstance(exc, CloudFailure):
                reason = str(exc)
                if exc.cooldown:
                    deferred.add(scope)
                    if cloud_pool is not None:
                        cloud_pool.defer(scope, exc.cooldown)
            elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                reason = "the provider timed out"
            else:
                reason = "its response stream was interrupted"
            alternative = None
            if isinstance(exc, CloudFailure) and exc.model_unavailable and replacement is None:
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
    yield "route", local
    async with aclosing(local_stream()) as stream:
        async for token in stream:
            yield "token", {"content": token}
    yield "done", local
