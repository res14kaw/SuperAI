"""Regression tests for per-reply local model selection."""

import unittest
from unittest.mock import AsyncMock, call, patch

from ollama_client import (
    DEFAULT_MODEL,
    LOW_MEMORY_MODEL,
    LocalModelChoice,
    Ollama,
    OllamaError,
    OllamaMemoryError,
)

CODER_MODEL = "qwen2.5-coder:7b"
CODER = {"name": CODER_MODEL, "size": 4_683_087_561, "details": {"family": "qwen2"}}
LIGHT_CODER = {"name": LOW_MEMORY_MODEL, "size": 986_000_000, "details": {"family": "qwen2"}}
FAST_LOCAL = {"name": DEFAULT_MODEL, "size": 2_019_377_376, "details": {"family": "llama"}}
TEXT = {"capabilities": ["completion"], "model_info": {
    "general.architecture": "qwen2", "qwen2.block_count": 28,
    "qwen2.embedding_length": 3584, "qwen2.attention.head_count": 28,
    "qwen2.attention.head_count_kv": 4,
}}


class LocalModelSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ollama = Ollama()
        self.addAsyncCleanup(self.ollama.close)

    async def test_cold_load_falls_back_without_weakening_single_model_check(self):
        with patch.object(self.ollama, "model_list", AsyncMock(return_value=[CODER, LIGHT_CODER])), patch.object(
            self.ollama, "request", AsyncMock(return_value=TEXT),
        ), patch("ollama_client.available_physical_memory", return_value=5_300_000_000):
            with self.assertRaises(OllamaMemoryError):
                await self.ollama.check_budget(CODER_MODEL, 8192)
            choice = await self.ollama.select_local_model(CODER_MODEL, 8192)

        self.assertEqual(choice.model, LOW_MEMORY_MODEL)
        self.assertEqual(choice.context, 8192)
        self.assertIn(CODER_MODEL, choice.fallback_reason)
        self.assertIn(LOW_MEMORY_MODEL, choice.fallback_reason)

    async def test_model_priority_keeps_requested_model_when_shorter_context_fits(self):
        with patch.object(self.ollama, "model_list", AsyncMock(return_value=[CODER, LIGHT_CODER])), patch.object(
            self.ollama, "request", AsyncMock(return_value=TEXT),
        ) as show, patch("ollama_client.available_physical_memory", return_value=6_000_000_000):
            choice = await self.ollama.select_local_model(CODER_MODEL, 8192)

        self.assertEqual(choice, LocalModelChoice(CODER_MODEL, 7168))
        show.assert_awaited_once_with("POST", "/api/show", {"model": CODER_MODEL})

    async def test_prefers_the_fast_default_when_the_requested_model_exceeds_memory(self):
        with patch.object(self.ollama, "model_list", AsyncMock(return_value=[CODER, LIGHT_CODER, FAST_LOCAL])), patch.object(
            self.ollama, "request", AsyncMock(return_value=TEXT),
        ) as show, patch("ollama_client.available_physical_memory", return_value=5_300_000_000):
            choice = await self.ollama.select_local_model(CODER_MODEL, 8192)

        self.assertEqual(choice.model, DEFAULT_MODEL)
        self.assertEqual(show.await_args_list, [
            call("POST", "/api/show", {"model": model}) for model in [CODER_MODEL, DEFAULT_MODEL]
        ])

    async def test_prefers_same_model_family_and_skips_noncompletion_and_remote_models(self):
        embedding = "qwen2.5-coder-embedding:1b"
        remote = "qwen2.5-coder-external:2b"
        models = [
            CODER, LIGHT_CODER,
            {"name": "gemma2:2b", "size": 1_600_000_000, "details": {"family": "gemma2"}},
            {"name": embedding, "size": 1_300_000_000, "details": {"family": "qwen2"}},
            {"name": remote, "size": 1_400_000_000, "details": {"family": "qwen2"}},
        ]
        with patch.object(self.ollama, "model_list", AsyncMock(return_value=models)), patch.object(
            self.ollama, "request", AsyncMock(side_effect=[
                TEXT, {**TEXT, "remote_model": "hosted"}, {"capabilities": ["embedding"]}, TEXT,
            ]),
        ) as show, patch("ollama_client.available_physical_memory", return_value=5_300_000_000):
            choice = await self.ollama.select_local_model(CODER_MODEL, 8192)

        self.assertEqual(choice.model, LOW_MEMORY_MODEL)
        self.assertEqual(show.await_args_list, [
            call("POST", "/api/show", {"model": model})
            for model in [CODER_MODEL, remote, embedding, LOW_MEMORY_MODEL]
        ])

    async def test_no_fallback_when_every_smaller_model_exceeds_available_memory(self):
        with (
            patch.object(self.ollama, "model_list", AsyncMock(return_value=[CODER, LIGHT_CODER])),
            patch.object(self.ollama, "request", AsyncMock(return_value=TEXT)),
            patch("ollama_client.available_physical_memory", return_value=900_000_000),
            self.assertRaisesRegex(OllamaMemoryError, "No compatible smaller installed model could fit"),
        ):
            await self.ollama.select_local_model(CODER_MODEL, 8192)

    async def test_startup_prewarm_uses_an_empty_prompt_with_a_bounded_context(self):
        with (
            patch.object(self.ollama, "model_list", AsyncMock(return_value=[FAST_LOCAL])),
            patch.object(self.ollama, "request", AsyncMock(side_effect=[TEXT, {"models": []}, {"done": True}])) as request,
            patch("ollama_client.available_physical_memory", return_value=8_000_000_000),
        ):
            self.assertTrue(await self.ollama.prewarm_local(32768))

        self.assertEqual(request.await_args_list[:2], [
            call("POST", "/api/show", {"model": DEFAULT_MODEL}), call("GET", "/api/ps"),
        ])
        method, endpoint, payload = request.await_args_list[-1].args
        self.assertEqual((method, endpoint), ("POST", "/api/chat"))
        self.assertEqual(payload["model"], DEFAULT_MODEL)
        self.assertEqual(payload["messages"], [])
        self.assertEqual(payload["options"]["num_ctx"], 8192)
        self.assertEqual(payload["keep_alive"], "90s")

    async def test_startup_prewarm_skips_resident_models_and_yields_to_chat(self):
        with (
            patch.object(self.ollama, "model_list", AsyncMock(return_value=[FAST_LOCAL, {**CODER, "loaded_size": CODER["size"]}])),
            patch.object(self.ollama, "request", AsyncMock()) as request,
        ):
            self.assertFalse(await self.ollama.prewarm_local(8192))
            request.assert_not_awaited()
        with (
            patch.object(self.ollama, "model_list", AsyncMock(return_value=[FAST_LOCAL])),
            patch.object(self.ollama, "request", AsyncMock(side_effect=[TEXT, {"models": []}])) as request,
            patch("ollama_client.available_physical_memory", return_value=8_000_000_000),
        ):
            self.assertFalse(await self.ollama.prewarm_local(8192, still_idle=lambda: False))
            request.assert_not_awaited()

    async def test_startup_prewarm_prefers_the_saved_model_and_falls_back_when_memory_is_low(self):
        for available, expected in ((8_000_000_000, CODER_MODEL), (4_000_000_000, DEFAULT_MODEL)):
            with (
                self.subTest(available=available),
                patch.object(self.ollama, "model_list", AsyncMock(return_value=[CODER, FAST_LOCAL])),
                patch.object(self.ollama, "request", AsyncMock(return_value=TEXT)) as request,
                patch.object(self.ollama, "get", AsyncMock(return_value={"models": []})),
                patch("ollama_client.available_physical_memory", return_value=available),
            ):
                request.side_effect = lambda _method, endpoint, _payload: {"done": True} if endpoint == "/api/chat" else TEXT
                self.assertTrue(await self.ollama.prewarm_local(8192, preferred=CODER_MODEL))
                self.assertEqual(request.await_args_list[0], call("POST", "/api/show", {"model": CODER_MODEL}))
                self.assertEqual(request.await_args_list[-1].args[2]["model"], expected)
                self.assertEqual(sum(args.args[1] == "/api/chat" for args in request.await_args_list), 1)

    async def test_does_not_fallback_after_an_unrelated_ollama_error(self):
        with (
            patch.object(self.ollama, "model_list", AsyncMock(return_value=[CODER, LIGHT_CODER])),
            patch.object(self.ollama, "request", AsyncMock(side_effect=OllamaError("Ollama unavailable"))) as show,
            self.assertRaisesRegex(OllamaError, "Ollama unavailable") as exc,
        ):
            await self.ollama.select_local_model(CODER_MODEL, 8192)

        self.assertNotIsInstance(exc.exception, OllamaMemoryError)
        show.assert_awaited_once_with("POST", "/api/show", {"model": CODER_MODEL})


class OllamaPayloadTests(unittest.TestCase):
    def test_chat_uses_default_repeat_penalty_for_older_settings(self):
        payload = Ollama.chat_payload(DEFAULT_MODEL, [], {"temperature": 0.6, "num_ctx": 8192})

        self.assertEqual(payload["options"], {"temperature": 0.6, "num_ctx": 8192, "repeat_penalty": 1.1,
                                              "num_predict": 2048, "num_batch": 128})

    def test_structured_chat_passes_configured_repeat_penalty(self):
        schema = {"type": "object"}
        payload = Ollama.chat_payload(DEFAULT_MODEL, [], {"temperature": 0.6, "num_ctx": 4096,
                                           "repeat_penalty": 1.2}, stream=False, schema=schema)

        self.assertEqual(payload["options"]["repeat_penalty"], 1.2)
        self.assertEqual(payload["options"]["temperature"], 0.3)
        self.assertEqual(payload["options"]["num_ctx"], 4096)
        self.assertEqual(payload["format"], schema)
        self.assertFalse(payload["stream"])
