"""Cloud routing, free-model validation, and credential boundary tests."""

import ipaddress
import json
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from connection_providers import (
    CLOUD_PRESETS,
    ConnectionError,
    ProviderResponse,
    cloud_model_catalog,
    validate_cloud_config,
)
from connections_hub import ConnectionsHub
from llm_router import CloudFailure, CloudHTTPPool, stream_cascade, stream_tool_turn

PUBLIC_MESSAGES = [{"role": "system", "content": "You are SuperAI."}, {"role": "user", "content": "Write a haiku."}]
ACCOUNT = "a" * 32
GROQ_FREE_LIMITS = b"""<table><thead><tr><th colspan="4"><button aria-pressed="true">Free Plan Limits</button>
<button aria-pressed="false">Developer Plan Limits</button></th></tr>
<tr><th>MODEL ID</th><th>RPM</th><th>RPD</th><th>TPM</th></tr></thead></table><table><tbody>
<tr><td>openai/gpt-oss-120b</td><td>30</td><td>100</td><td>8K</td></tr>
<tr><td>openai/gpt-oss-20b</td><td>30</td><td>100</td><td>8K</td></tr>
<tr><td>fixture/new-free-chat</td><td>30</td><td>100</td><td>8K</td></tr>
<tr><td>fixture/embedding</td><td>30</td><td>100</td><td>8K</td></tr></tbody></table>"""
GEMINI_PRICING = b"""## Fixture Free Model {% id="gemini-fixture-free" %}
{% tab title="Standard" %}
* Feature
* Free Tier
* Paid Tier
* Input price
* Free of charge
* $1.00
* Output price (including thinking tokens)
* Free of charge
* $2.00
{% /tab %}
## Fixture Paid Model {% id="gemini-fixture-paid" %}
{% tab title="Standard" %}
* Feature
* Free Tier
* Paid Tier
* Input price
* Free of charge
* $1.00
* Output price
* Not available
* $2.00
{% /tab %}
"""


def cloud(provider, priority=10, **changes):
    defaults = {"provider": provider, "id": provider, "priority": priority,
                "api_key": f"fixture_{provider}_credential", "free_plan_confirmed": True}
    if provider == "cloudflare":
        defaults["account_id"] = ACCOUNT
    if provider == "custom":
        defaults.update(model="public/model", endpoint="https://api.example.org:8443/v1")
    return defaults | changes


def fresh_caches(case):
    case.enterContext(patch.dict("connection_providers._CATALOGS", clear=True))
    case.enterContext(patch.dict("connection_providers._CATALOG_FAILURES", clear=True))


def catalog_config(provider, **changes):
    record = cloud(provider, **changes)
    record.pop("id")
    return validate_cloud_config(record)


def catalog_response(value):
    return ProviderResponse(200, json.dumps(value).encode("utf-8"))


async def local_tokens():
    yield "local answer"


def sse_text(text):
    return b"data: " + json.dumps({"choices": [{"delta": {"content": text}}]}).encode("utf-8") + b"\n\n"


def native_frame(delta, finish=None, *, model="fixture/live-tools:free"):
    return b"data: " + json.dumps({"model": model, "choices": [{"delta": delta, "finish_reason": finish}]}).encode() + b"\n\n"


class ResponseBody(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


def provider_stream(*chunks):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ResponseBody(*chunks))


@contextmanager
def http_fixture(responder):
    make_client = httpx.AsyncClient
    with patch("llm_router._resolve_public", return_value=[ipaddress.ip_address("8.8.8.8")]) as resolve, patch(
        "llm_router.httpx.AsyncClient", side_effect=lambda **options: make_client(transport=httpx.MockTransport(responder), **options)
    ) as client:
        yield resolve, client


class RouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fresh_caches(self)

    async def run_router(self, providers, **changes):
        options = {"mode": "auto", "private": False, "allow_cloud": True, "local_model": "local-text:7b"} | changes
        messages = options.pop("messages", PUBLIC_MESSAGES)
        return [(event, payload) async for event, payload in stream_cascade(messages, providers, local_tokens, **options)]

    async def test_http_429_cascades_to_next_provider_before_local(self):
        requests = []

        def responder(request):
            requests.append(request)
            if request.headers["host"] == "api.groq.com":
                return httpx.Response(429, text="Upstream error body should stay private")
            return provider_stream(sse_text("cloud answer"), b"data: [DONE]\n\n")

        with http_fixture(responder):
            frames = await self.run_router([cloud("gemini", 20), cloud("groq", 10)])
        self.assertEqual([body["provider"] for event, body in frames if event == "route"], ["groq", "gemini"])
        self.assertEqual("".join(body["content"] for event, body in frames if event == "token"), "cloud answer")
        self.assertEqual(frames[-1][1]["provider"], "gemini")
        self.assertIn("rate limit", str(frames))
        self.assertNotIn("Upstream error body", str(frames))
        self.assertEqual(requests[1].extensions["sni_hostname"], "generativelanguage.googleapis.com")
        self.assertEqual(requests[0].headers["authorization"], "Bearer fixture_groq_credential")
        wire = json.loads(requests[1].content)
        self.assertEqual(wire["messages"], PUBLIC_MESSAGES)
        self.assertNotIn("tools", wire)
        self.assertNotIn("temperature", wire)
        self.assertIn("temperature", json.loads(requests[0].content))
        self.assertEqual(wire["model"], CLOUD_PRESETS["gemini"]["default_model"])

    async def test_unavailable_cloud_cascades_to_ollama_without_paid_retry(self):
        requested = []

        def responder(request):
            requested.append(json.loads(request.content)["model"])
            return httpx.Response(429 if len(requested) == 1 else 503)

        with http_fixture(responder):
            frames = await self.run_router([cloud("groq", 1), cloud("openrouter", 2)])
        self.assertEqual(requested, ["openai/gpt-oss-120b", "openrouter/free"])
        self.assertEqual([body["provider"] for event, body in frames if event == "route"], ["groq", "openrouter", "ollama"])
        self.assertEqual(frames[-1], ("done", {"provider": "ollama", "label": "Local Ollama", "model": "local-text:7b"}))

    async def test_retired_model_retries_a_verified_replacement_before_changing_providers(self):
        models = []

        def inference(request):
            model = json.loads(request.content)["model"]
            models.append(model)
            if len(models) == 1:
                body = ResponseBody(b'{"error":{"code":"model_decommissioned","message":"fixture credential"}}')
                return httpx.Response(400, headers={"content-type": "application/json"}, stream=body)
            return provider_stream(sse_text("Replacement answer"), b"data: [DONE]\n\n")

        catalog = catalog_response({"data": [{"id": "fixture/new-free-chat"}, {"id": "fixture/paid-only"}]})
        with http_fixture(inference), patch("connection_providers.request_http", side_effect=[catalog, ProviderResponse(200, GROQ_FREE_LIMITS)]):
            frames = await self.run_router([cloud("groq", 1), cloud("openrouter", 2)])
            later = await self.run_router([cloud("groq", 1)])
        self.assertEqual(models, ["openai/gpt-oss-120b", "fixture/new-free-chat", "fixture/new-free-chat"])
        self.assertIn("verified free replacement", str(frames))
        self.assertNotIn("fixture credential", str(frames))
        self.assertEqual(later[-1][1]["model"], "fixture/new-free-chat")

    async def test_private_offline_and_unconfirmed_never_create_http_client(self):
        cases = [
            {"private": True, "mode": "turbo"}, {"private": None, "mode": "turbo"},
            {"mode": "offline"}, {"allow_cloud": False, "mode": "turbo"},
            {"messages": [{"role": "tool", "content": "Private result"}]},
            {"messages": [{"role": "user", "content": "Read gsk_fixture-token-000000"}]},
            {"messages": [{"role": "user", "content": "Read named-secret"}], "secret_values": ("named-secret",)},
        ]
        with http_fixture(lambda request: self.fail("A private or offline prompt reached HTTP")) as (_, client):
            for changes in cases:
                with self.subTest(changes=changes):
                    frames = await self.run_router([cloud("groq")], **changes)
                    self.assertEqual(frames[0], ("status", {"type": "status", "step": "provider.local",
                                                            "detail": "Using Local Ollama..."}))
                    self.assertEqual(next(data for event, data in frames if event == "route")["provider"], "ollama")
            denied = await self.run_router([cloud("groq", free_plan_confirmed=False), cloud("openrouter", enabled=False)])
            self.assertEqual(next(data for event, data in denied if event == "route")["provider"], "ollama")
            client.assert_not_called()

    async def test_partial_output_is_reset_before_successful_provider(self):
        def responder(request):
            if request.headers["host"] == "api.groq.com":
                return provider_stream(sse_text("discard me"))
            return provider_stream(sse_text("keep me"), b"data: [DONE]\n\n")

        with http_fixture(responder):
            frames = await self.run_router([cloud("groq", 1), cloud("openrouter", 2)])
        self.assertEqual([event for event, _ in frames if event not in {"token", "status"}],
                         ["route", "reset", "warning", "route", "done"])
        attempts = [payload for event, payload in frames if event == "status" and payload["step"] == "provider.connect"]
        self.assertEqual(len(attempts), 3)
        self.assertTrue(attempts[0]["detail"].startswith("Connecting to Groq"))
        self.assertEqual(attempts[1]["state"], "failed")
        self.assertTrue(attempts[2]["detail"].startswith("Connecting to OpenRouter"))
        visible = []
        for event, data in frames:
            if event == "token":
                visible.append(data["content"])
            elif event == "reset":
                visible.clear()
        self.assertEqual("".join(visible), "keep me")

    async def test_turbo_uses_observed_speed_and_auto_uses_priority(self):
        providers = [cloud("groq", 1), cloud("gemini", 2)]

        def answer(request):
            return provider_stream(sse_text("Fast answer"), b"data: [DONE]\n\n")

        with patch.dict("llm_router._LATENCIES", {"groq": 2.0, "gemini": 0.2}, clear=True), http_fixture(answer):
            turbo = await self.run_router(providers, mode="turbo")
            automatic = await self.run_router(providers)
        self.assertEqual(next(body for event, body in turbo if event == "route")["provider"], "gemini")
        self.assertEqual(next(body for event, body in automatic if event == "route")["provider"], "groq")

    async def test_auto_prefers_gemini_and_openrouter_when_no_groq_is_configured(self):
        providers = [cloud("cloudflare", 1), cloud("custom", 2), cloud("openrouter", 15), cloud("gemini", 10)]
        groq_settings = [[], [cloud("groq", 1, enabled=False)], [cloud("groq", 1, free_plan_confirmed=False)]]

        with http_fixture(lambda request: httpx.Response(429)):
            for groq in groq_settings:
                with self.subTest(groq=bool(groq)):
                    frames = await self.run_router(providers + groq)
                    self.assertEqual([data["provider"] for event, data in frames if event == "route"],
                                     ["gemini", "openrouter", "cloudflare", "custom", "ollama"])

    async def test_turbo_prefers_primary_alternatives_when_groq_has_no_eligible_free_model(self):
        providers = [cloud("groq"), cloud("cloudflare", 1), cloud("gemini", 2), cloud("openrouter", 3)]

        def resolve_model(config):
            return None if config["provider"] == "groq" else config["model"]

        with (
            patch("llm_router.resolve_cloud_model", side_effect=resolve_model) as resolve,
            patch.dict("llm_router._LATENCIES", {"cloudflare": 0.1, "gemini": 0.4, "openrouter": 0.2}, clear=True),
            http_fixture(lambda request: httpx.Response(429)),
        ):
            frames = await self.run_router(providers, mode="turbo")

        self.assertEqual([data["provider"] for event, data in frames if event == "route"],
                         ["openrouter", "gemini", "cloudflare", "ollama"])
        self.assertEqual([invocation.args[0]["provider"] for invocation in resolve.call_args_list].count("groq"), 1)

    async def test_timeout_falls_back_and_never_shows_upstream_exception(self):
        async def attempt(config, messages, temperature):
            raise httpx.ReadTimeout(f"secret: {config['api_key']}")
            yield

        frames = await self.run_router([cloud("groq")], cloud_attempt=attempt)
        self.assertIn("timed out", str(frames))
        self.assertNotIn("fixture_groq_credential", str(frames))
        self.assertEqual(frames[-1][1]["provider"], "ollama")

    async def test_cloudflare_native_sse_and_stream_credential_redaction(self):
        requests = []

        def response(request):
            requests.append(request)
            return provider_stream(b'data: {"response":"Before fixture_cloud"}\r\n\r\n',
                                   b'data: {"response":"flare_credential after"}\r\n\r\n', b"data: [DONE]\n\n")

        with http_fixture(response):
            frames = await self.run_router([cloud("cloudflare")], mode="turbo")
        self.assertEqual(requests[0].url.path, f"/client/v4/accounts/{ACCOUNT}/ai/run/@cf/meta/llama-3.3-70b-instruct-fp8-fast")
        self.assertNotIn("model", json.loads(requests[0].content))
        self.assertEqual("".join(body["content"] for event, body in frames if event == "token"), "Before [redacted] after")

    async def test_custom_pin_blocks_redirect_and_does_not_send_to_second_host(self):
        requests = []

        def response(request):
            requests.append(request)
            return httpx.Response(307, headers={"location": "https://exfil.example.org/"})

        with http_fixture(response) as (resolve, _client):
            frames = await self.run_router([cloud("custom")])
        resolve.assert_called_once_with("api.example.org", 8443)
        self.assertEqual(requests[0].url.host, "8.8.8.8")
        self.assertEqual(requests[0].headers["host"], "api.example.org:8443")
        self.assertEqual(requests[0].url.path, "/v1/chat/completions")
        self.assertEqual(len(requests), 1)
        self.assertIn("redirected", str(frames))
        self.assertEqual(frames[-1][1]["provider"], "ollama")

    async def test_http2_pool_reuses_provider_client_does_not_share_origins_or_cookies(self):
        requests = []

        def responder(request):
            requests.append(request)
            if request.headers["host"] == "generativelanguage.googleapis.com":
                response = provider_stream(sse_text("Google answer"), b"data: [DONE]\n\n")
                response.headers["set-cookie"] = "upstream=fixture; Path=/"
                return response
            return provider_stream(sse_text("OpenRouter answer"), b"data: [DONE]\n\n")

        pool = CloudHTTPPool()
        self.addAsyncCleanup(pool.aclose)
        with http_fixture(responder) as (resolve, client):
            for key in ("fixture_first_key", "fixture_second_key"):
                frames = await self.run_router([cloud("gemini", api_key=key)], cloud_pool=pool)
                self.assertEqual(frames[-1][1]["provider"], "gemini")
            await self.run_router([cloud("openrouter")], cloud_pool=pool)
            self.assertEqual(client.call_count, 2)
            self.assertTrue(all(call.kwargs["http2"] for call in client.call_args_list))
            self.assertEqual(resolve.call_count, 3)

        self.assertEqual([request.headers.get("cookie") for request in requests], [None] * 3)
        self.assertEqual([request.headers["authorization"] for request in requests], [
            "Bearer fixture_first_key", "Bearer fixture_second_key", "Bearer fixture_openrouter_credential",
        ])
        self.assertEqual({request.url.host for request in requests}, {"8.8.8.8"})
        opened = list(pool._clients.values())
        await pool.aclose()
        self.assertTrue(all(client.is_closed for client in opened))

    async def test_rate_limit_cascades_without_cycling_provider_keys_until_retry_after(self):
        requests = []

        def responder(request):
            requests.append(request)
            if request.headers["host"] == "api.groq.com":
                return httpx.Response(429, headers={"Retry-After": "45"})
            return provider_stream(sse_text("Fallback answer"), b"data: [DONE]\n\n")

        pool = CloudHTTPPool()
        self.addAsyncCleanup(pool.aclose)
        candidates = [cloud("groq", 1), cloud("groq", 2, api_key="fixture_backup_groq_key"), cloud("openrouter", 3)]
        with http_fixture(responder), patch("llm_router.time") as clock:
            now = 100
            clock.monotonic.side_effect = lambda: now
            first = await self.run_router(candidates, cloud_pool=pool)
            now = 144
            during = await self.run_router(candidates, cloud_pool=pool)
            now = 145
            after = await self.run_router(candidates, cloud_pool=pool)
        self.assertEqual([body["provider"] for event, body in first if event == "route"], ["groq", "openrouter"])
        self.assertEqual([body["provider"] for event, body in during if event == "route"], ["openrouter"])
        self.assertEqual([body["provider"] for event, body in after if event == "route"], ["groq", "openrouter"])
        self.assertNotIn("Bearer fixture_backup_groq_key", [request.headers["authorization"] for request in requests])

    async def test_rejected_key_can_fail_over_to_another_saved_key(self):
        tested = []
        pool = CloudHTTPPool()
        self.addAsyncCleanup(pool.aclose)

        def responder(request):
            tested.append(request.headers["authorization"])
            if request.headers["authorization"] == "Bearer fixture_groq_credential":
                return httpx.Response(401)
            return provider_stream(sse_text("Authorized answer"), b"data: [DONE]\n\n")

        primary = cloud("groq", 1)
        secondary = cloud("groq", 2, api_key="fixture_backup_groq_key")
        with http_fixture(responder) as (_, client):
            frames = await self.run_router([primary, primary, secondary], cloud_pool=pool)
            client.assert_called_once()
        self.assertEqual(tested, ["Bearer fixture_groq_credential", "Bearer fixture_backup_groq_key"])
        self.assertEqual(frames[-1][1]["provider"], "groq")

    async def test_default_pool_order_routes_trial_only_cerebras_and_skips_mistral(self):
        requests = []
        pool = CloudHTTPPool()
        self.addAsyncCleanup(pool.aclose)

        def responder(request):
            requests.append(request)
            return httpx.Response(402) if request.headers["host"] == "api.cerebras.ai" else httpx.Response(429)

        with http_fixture(responder):
            frames = await self.run_router([
                cloud("cloudflare"), cloud("mistral"), cloud("groq"), cloud("huggingface"),
                cloud("cerebras"), cloud("openrouter"), cloud("gemini"),
            ], cloud_pool=pool)
            await self.run_router([cloud("cerebras")], cloud_pool=pool, private=True)
        self.assertEqual([body["provider"] for event, body in frames if event == "route"],
                         ["gemini", "openrouter", "cerebras", "groq", "huggingface", "cloudflare", "ollama"])
        cerebras = requests[2]
        self.assertEqual(cerebras.url.path, "/v1/chat/completions")
        self.assertEqual(cerebras.extensions["sni_hostname"], "api.cerebras.ai")
        self.assertEqual(json.loads(cerebras.content)["model"], "gpt-oss-120b")
        self.assertEqual(len(requests), 6)

    def test_cerebras_trial_catalog_filters_other_models_and_mistral_is_unavailable(self):
        catalog = catalog_response({"data": [{"id": "qwen-3.8-27b"}, {"id": "future-paid-only"}]})
        with patch("connection_providers.request_http", return_value=catalog) as request:
            models = cloud_model_catalog(catalog_config("cerebras"), refresh=True)
        self.assertEqual(models.models, ("qwen-3.8-27b",))
        self.assertEqual(request.call_args.args[:2], ("GET", "https://api.cerebras.ai/v1/models"))
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer fixture_cerebras_credential")
        with self.assertRaisesRegex(ConnectionError, "Free mode"):
            catalog_config("mistral")
        with self.assertRaisesRegex(ConnectionError, "free-tier preset"):
            catalog_config("custom", endpoint="https://api.mistral.ai/v1")

    async def test_cancelling_a_provider_stream_closes_response_body(self):
        response = provider_stream(sse_text("First token."), b"data: [DONE]\n\n")
        stream = stream_cascade(PUBLIC_MESSAGES, [cloud("openrouter")], local_tokens, mode="turbo", private=False, allow_cloud=True)
        with http_fixture(lambda request: response):
            self.assertEqual((await anext(stream))[1]["step"], "provider.catalog")
            self.assertEqual((await anext(stream))[0], "route")
            self.assertEqual((await anext(stream))[1]["step"], "provider.connect")
            self.assertEqual((await anext(stream))[0], "token")
            await stream.aclose()
        self.assertTrue(response.stream.closed if isinstance(response.stream, ResponseBody) else response.is_closed)


class NativeToolRouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fresh_caches(self)
        self.tools = [{"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}]

    async def turn(self, providers, **options):
        options = {"mode": "auto", "private": False, "allow_cloud": True} | options
        messages = options.pop("messages", PUBLIC_MESSAGES)
        tools = options.pop("tools", self.tools)
        return [event async for event in stream_tool_turn(messages, providers, tools, **options)]

    async def test_auto_tries_gemini_first_and_uses_the_retired_flash_replacement(self):
        calls = []

        def responder(request):
            calls.append((request.headers["host"], json.loads(request.content)["model"]))
            return provider_stream(native_frame({"content": "Gemini answer."}, "stop"))

        with http_fixture(responder), patch("connection_providers._online_model_ids") as catalog:
            frames = await self.turn([cloud("openrouter", 1), cloud("gemini", 20, model="gemini-2.5-flash")])

        catalog.assert_not_called()
        self.assertEqual(calls, [("generativelanguage.googleapis.com", "gemini-3.5-flash-lite")])
        self.assertEqual(frames[0][1]["model"], "gemini-3.5-flash-lite")

    async def test_auto_falls_back_to_openrouter_when_gemini_is_down(self):
        calls = []

        def responder(request):
            calls.append(request.headers["host"])
            if request.headers["host"] == "generativelanguage.googleapis.com":
                return httpx.Response(503)
            return provider_stream(native_frame({"content": "OpenRouter answer."}, "stop"))

        with http_fixture(responder):
            frames = await self.turn([cloud("openrouter", 1), cloud("gemini", 20)])

        self.assertEqual(calls, ["generativelanguage.googleapis.com", "openrouter.ai"])
        self.assertEqual([body["provider"] for event, body in frames if event == "route"], ["openrouter"])

    async def test_explicit_sol_ultra_still_tries_openrouter_before_gemini(self):
        calls = []

        def responder(request):
            calls.append(request.headers["host"])
            return provider_stream(native_frame({"content": "Sol-Ultra answer."}, "stop"))

        with http_fixture(responder), patch("llm_router.get_live_sol_ultra_models", return_value=()):
            frames = await self.turn([cloud("gemini", 1), cloud("openrouter", 20)], mode="sol-ultra")

        self.assertEqual(calls, ["openrouter.ai"])
        self.assertEqual(frames[0][1]["provider"], "openrouter")

    async def test_split_tool_call_pins_free_model_and_sends_result_once(self):
        requests = []
        reasoning = {"type": "reasoning.encrypted", "data": "provider-metadata", "index": 0}

        def responder(request):
            wire = json.loads(request.content)
            requests.append(wire)
            if len(requests) == 2:
                return provider_stream(native_frame({"content": "The answer."}, "stop"), b"data: [DONE]\n\n")
            return provider_stream(
                native_frame({"tool_calls": [{"index": 0, "id": "fixture_call", "type": "function",
                                             "function": {"name": "web_search", "arguments": '{"query":'}}],
                              "reasoning_details": [reasoning]}),
                native_frame({"tool_calls": [{"index": 0, "function": {"arguments": '"fixture"}'}}]}),
                native_frame({}, "tool_calls"),
                b"data: [DONE]\n\n",
            )

        providers = [cloud("openrouter")]
        with http_fixture(responder):
            initial = await self.turn(providers)
            self.assertEqual([event for event, _ in initial], ["route", "tool_calls", "done"])
            assistant = initial[1][1]["message"]
            self.assertEqual(assistant["tool_calls"][0]["function"], {"name": "web_search", "arguments": '{"query":"fixture"}'})
            self.assertEqual(assistant["reasoning_details"], [reasoning])
            result = {"role": "tool", "tool_call_id": "fixture_call", "content": "Public answer."}
            followup = await self.turn(providers, tools=[], route=initial[-1][1], messages=[*PUBLIC_MESSAGES, assistant, result])
        self.assertEqual(requests[0]["model"], "openrouter/free")
        self.assertEqual(requests[0]["tools"], self.tools)
        self.assertEqual(requests[0]["tool_choice"], "auto")
        self.assertTrue(requests[0]["provider"]["require_parameters"])
        self.assertEqual(requests[0]["provider"]["max_price"]["completion"], 0)
        self.assertEqual(requests[1]["model"], "fixture/live-tools:free")
        self.assertEqual(requests[1]["messages"][-2:], [assistant, result])
        self.assertNotIn("tools", requests[1])
        self.assertNotIn("tool_choice", requests[1])
        self.assertEqual("".join(payload["content"] for event, payload in followup if event == "token"), "The answer.")

    async def test_incomplete_tool_call_fails_over_without_dispatching(self):
        def responder(request):
            if request.headers["host"] == "openrouter.ai":
                return provider_stream(native_frame({"tool_calls": [{"id": "0",
                    "function": {"name": "web_search", "arguments": "{"}}]}))
            return provider_stream(native_frame({"content": "Gemini answer."}, "stop"), b"data: [DONE]\n\n")

        with http_fixture(responder), patch.dict("llm_router._LATENCIES", clear=True):
            frames = await self.turn([cloud("openrouter", 1), cloud("gemini", 2)], mode="turbo")
        self.assertEqual([body["provider"] for event, body in frames if event == "route"], ["gemini"])
        self.assertNotIn("tool_calls", [name for name, _ in frames])

    async def test_native_privacy_gates_run_before_dns_or_http(self):
        providers = [cloud("gemini"), cloud("openrouter")]
        with http_fixture(lambda _: self.fail("No unreachable provider should be contacted")) as (resolve, client):
            with self.assertRaises(CloudFailure):
                await self.turn(providers, private=True)
            with self.assertRaises(CloudFailure):
                await self.turn(providers, allow_cloud=False)
            with self.assertRaises(CloudFailure):
                await self.turn(providers, mode="offline")
            with self.assertRaises(CloudFailure):
                await self.turn(providers, route={"provider": "gemini", "model": "unknown", "connection_id": "gemini"})
        resolve.assert_not_called()
        client.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows DPAPI vault")
class CloudVaultTests(unittest.TestCase):
    def setUp(self):
        fresh_caches(self)
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.hub = ConnectionsHub(self.directory)

    def save(self, provider, priority=10, *, enabled=True, test=False, **changes):
        config = cloud(provider, priority, **changes)
        config.pop("id")
        return self.hub.save("cloud", provider, config, enabled=enabled, test=test)

    def test_priority_toggle_vault_redaction_and_no_model_tool_capability(self):
        groq = self.save("groq", 20)
        custom = self.save("custom", 10)
        self.save("gemini", 1, enabled=False)
        reopened = ConnectionsHub(self.directory)
        self.assertEqual([row["provider"] for row in reopened.cloud_providers()], ["custom", "groq"])
        self.assertIn("fixture_gemini_credential", reopened.secret_values())
        self.assertIn("fixture_groq_credential", reopened.secret_values())
        self.assertEqual(reopened.tool_specs(), [])
        data = json.dumps(reopened.list())
        self.assertNotIn("api_key", data)
        self.assertNotIn("https://api.example.org:8443/v1", data)
        self.assertNotIn("fixture_groq_credential", data)
        self.assertNotIn(b"fixture_groq_credential", (self.directory / "connections.enc").read_bytes())
        self.assertEqual(custom["endpoint_hint"], "api.example.org:8443")
        self.hub.set_enabled(groq["id"], False)
        self.assertEqual(len(reopened.cloud_providers()), 1)

    def test_test_connection_probes_only_read_endpoints(self):
        groq_model = CLOUD_PRESETS["groq"]["default_model"]
        gemini_model = CLOUD_PRESETS["gemini"]["default_model"]
        cf_model = CLOUD_PRESETS["cloudflare"]["default_model"]
        bodies = [{"data": [{"id": groq_model}]}, {"name": f"models/{gemini_model}"}, {"data": {"is_free_tier": True}},
                  {"success": True, "result": [{"name": cf_model}]}, {"data": [{"id": "public/model"}]}]
        replies = [ProviderResponse(200, json.dumps(body).encode()) for body in bodies]
        with patch("connection_providers.request_http", side_effect=replies) as transport:
            for provider in ("groq", "gemini", "openrouter", "cloudflare", "custom"):
                self.assertEqual(self.save(provider, test=True)["status"], "connected")
        self.assertEqual([call.args[0] for call in transport.call_args_list], ["GET"] * 5)
        self.assertTrue(transport.call_args_list[1].args[1].endswith(f"/models/{gemini_model}"))
        self.assertIn("x-goog-api-key", transport.call_args_list[1].kwargs["headers"])
        self.assertTrue(transport.call_args_list[2].args[1].endswith("/key"))
        self.assertIn(f"/accounts/{ACCOUNT}/ai/models/search", transport.call_args_list[3].args[1])

    def test_paid_defaults_are_rejected_and_endpoint_change_requires_a_key(self):
        with self.assertRaisesRegex(ConnectionError, "free-tier"):
            self.save("openrouter", model="openai/gpt-4o")
        with self.assertRaisesRegex(ConnectionError, "free-only"):
            self.save("groq", free_plan_confirmed=False)
        for unsafe in ("https://127.0.0.1/v1", "https://openrouter.ai/api/v1", "https://api.openai.com/v1"):
            with self.subTest(endpoint=unsafe), self.assertRaises(ConnectionError):
                validate_cloud_config(cloud("custom", endpoint=unsafe))
        record = self.save("custom")
        with self.assertRaisesRegex(ConnectionError, "Re-enter"):
            self.hub.save("cloud", "custom", {"endpoint": "https://other.example.org/v1"}, connection_id=record["id"], test=False)

    def test_refresh_and_save_a_new_verified_model_with_the_saved_key(self):
        saved = self.save("groq")
        catalog = catalog_response({"data": [{"id": "openai/gpt-oss-20b"}, {"id": "fixture/new-free-chat"},
                                             {"id": "fixture/paid-only"}, {"id": "fixture/embedding"}]})
        configuration = {"model": "fixture/new-free-chat"}
        with self.assertRaisesRegex(ConnectionError, "refresh"):
            self.hub.save("cloud", "groq", configuration, connection_id=saved["id"], test=False)
        with patch("connection_providers.request_http", side_effect=[catalog, ProviderResponse(200, GROQ_FREE_LIMITS)]) as request:
            result = self.hub.cloud_models(saved["id"], refresh=True)
        self.assertEqual(result["source"], "live")
        self.assertFalse(result["selected_available"])
        self.assertEqual(result["recommended"], "openai/gpt-oss-20b")
        self.assertEqual([item["id"] for item in result["models"]], ["openai/gpt-oss-20b", "fixture/new-free-chat"])
        self.assertIn("Authorization", request.call_args_list[0].kwargs["headers"])
        self.assertNotIn("Authorization", request.call_args_list[1].kwargs["headers"])
        self.assertNotIn("fixture_groq_credential", json.dumps(result))
        self.assertEqual(self.hub.cloud_models(saved["id"])["source"], "cached")
        updated = self.hub.save("cloud", "groq", configuration, connection_id=saved["id"], test=False)
        self.assertEqual(updated["config"]["model"], "fixture/new-free-chat")

    def test_stale_discovery_displays_but_cannot_authorize_new_model_selection(self):
        saved = self.save("groq")
        catalog = catalog_response({"data": [{"id": "openai/gpt-oss-20b"}, {"id": "fixture/new-free-chat"}]})
        with patch("connection_providers.request_http", side_effect=[catalog, ProviderResponse(200, GROQ_FREE_LIMITS)]):
            self.hub.cloud_models(saved["id"], refresh=True)
        with patch("connection_providers.request_http", side_effect=ConnectionError("upstream unavailable")):
            stale = self.hub.cloud_models(saved["id"], refresh=True)
        self.assertEqual(stale["source"], "stale")
        self.assertFalse(next(item for item in stale["models"] if item["id"] == "fixture/new-free-chat")["selectable"])
        with self.assertRaises(ConnectionError):
            self.hub.save("cloud", "groq", {"model": "fixture/new-free-chat"}, connection_id=saved["id"], test=False)


class CatalogMetadataTests(unittest.TestCase):
    def setUp(self):
        fresh_caches(self)

    def test_gemini_requires_text_generation_and_both_zero_free_tier_legs(self):
        models = [{"name": f"models/{name}", "supportedGenerationMethods": ["generateContent"]}
                  for name in ("gemini-fixture-free", "gemini-fixture-paid", "gemini-undocumented-chat")]
        catalog = catalog_response({"models": models})
        with patch("connection_providers.request_http", side_effect=[catalog, ProviderResponse(200, GEMINI_PRICING)]) as request:
            result = cloud_model_catalog(catalog_config("gemini"), refresh=True)
        self.assertEqual(result.models, ("gemini-fixture-free",))
        self.assertIn("x-goog-api-key", request.call_args_list[0].kwargs["headers"])
        self.assertNotIn("x-goog-api-key", request.call_args_list[1].kwargs["headers"])

    def test_groq_paid_or_unrecognized_table_never_proves_new_free_models(self):
        catalog = catalog_response({"data": [{"id": "fixture/new-free-chat"}, {"id": "openai/gpt-oss-120b"}]})
        marked_paid = GROQ_FREE_LIMITS.replace(b'aria-pressed="true">Free Plan', b'aria-pressed="false">Free Plan')
        with patch("connection_providers.request_http", side_effect=[catalog, ProviderResponse(200, marked_paid)]):
            result = cloud_model_catalog(catalog_config("groq"), refresh=True)
        self.assertEqual(result.models, ("openai/gpt-oss-120b",))

    def test_openrouter_requires_explicit_free_variant_zero_prices_and_text(self):
        text = {"input_modalities": ["text"], "output_modalities": ["text"]}
        zero = {"prompt": "0", "completion": "0.0"}
        models = [{"id": "fixture/good:free", "architecture": text, "pricing": zero},
                  {"id": "fixture/funded", "architecture": text, "pricing": zero},
                  {"id": "fixture/paid:free", "architecture": text, "pricing": {**zero, "request": "0.1"}},
                  {"id": "fixture/audio:free", "architecture": {**text, "output_modalities": ["audio"]}, "pricing": zero}]
        with patch("connection_providers.request_http", return_value=catalog_response({"data": models})):
            result = cloud_model_catalog(catalog_config("openrouter"), refresh=True)
        self.assertEqual(result.models, ("openrouter/free", "fixture/good:free"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
