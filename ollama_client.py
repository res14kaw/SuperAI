"""The local Ollama protocol and the model memory budget."""

import asyncio
import ctypes
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from local_state import DEFAULT_MODEL

OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_REPEAT_PENALTY = 1.1
LOW_MEMORY_MODEL = "qwen2.5-coder:1.5b"
PRESETS = [
    {"name": DEFAULT_MODEL, "label": "Fast local", "description": "Llama 3.2 3B · about 2.0 GB"},
    {"name": "qwen2.5-coder:7b", "label": "Coding", "description": "Qwen 2.5 Coder 7B · about 4.7 GB"},
    {"name": "llama3.1:8b", "label": "General", "description": "Llama 3.1 8B · about 4.9 GB"},
    {"name": "moondream:1.8b", "label": "Local vision", "description": "Moondream 1.8B · about 1.7 GB"},
    {"name": "huihui_ai/qwen2.5-coder-abliterate:7b", "label": "Huihui Qwen Coder", "description": "Qwen 2.5 Coder 7B community variant"},
    {"name": "huihui_ai/dolphin3-abliterated:8b", "label": "Huihui Llama 3.1 (Dolphin 3)", "description": "Llama 3.1 8B community variant"},
    {"name": "gemma2:9b", "label": "Writing", "description": "Gemma 2 9B · about 5.4 GB"},
    {"name": LOW_MEMORY_MODEL, "label": "Lightweight coding", "description": "Qwen 2.5 Coder 1.5B · about 1 GB"},
]
MODEL_BUDGET = 9_000_000_000
MODEL_OVERHEAD = 1_250_000_000
WINDOWS_HEADROOM = 900_000_000
MODEL_NAME = re.compile(r"(?:[a-zA-Z0-9][a-zA-Z0-9._-]*/)?[a-zA-Z0-9][a-zA-Z0-9._-]*(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)?\Z")


class OllamaError(RuntimeError):
    pass


class OllamaMemoryError(OllamaError):
    """A local model could not fit the configured or physically available memory."""


@dataclass(frozen=True, slots=True)
class LocalModelChoice:
    model: str
    context: int
    fallback_reason: str = ""


def available_physical_memory():
    if os.name != "nt":
        return None

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32), *[
            (name, ctypes.c_uint64) for name in ("total_phys", "available_phys", "total_page", "available_page",
                                               "total_virtual", "available_virtual", "available_extended")]]

    status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return status.available_phys
    return None


def validate_model_name(name):
    if (not isinstance(name, str) or not MODEL_NAME.fullmatch(name) or "cloud" in name.lower().split(":")[-1]
            or name.lower().endswith("-cloud")):
        raise OllamaError("Enter a local Ollama model name such as llama3.2:3b.")
    return name


def _installed_model(models, name):
    match = next((item for item in models if item.get("name") in (name, name + ":latest")), None)
    if match is None:
        raise OllamaError(f"{name} is not installed. Download it from the model manager first.")
    return match


def _family(item):
    details = item.get("details")
    return details.get("family") if isinstance(details, dict) else None


def _fallbacks(models, selected):
    size = selected["size"]
    selected_name = selected["name"].rsplit("/", 1)[-1].split(":", 1)[0].casefold()
    family = _family(selected)

    def preference(item):
        name = item["name"].rsplit("/", 1)[-1].split(":", 1)[0].casefold()
        same_name = name == selected_name or name.startswith(selected_name + "-") or selected_name.startswith(name + "-")
        return item["name"] != DEFAULT_MODEL, not same_name, not (family and _family(item) == family), -item["size"]

    smaller = [item for item in models if isinstance(item.get("name"), str) and type(item.get("size")) is int
               and 0 < item["size"] < size and not (item.get("remote_host") or item.get("remote_model"))]
    return sorted(smaller, key=preference)


def _estimated_cache(details, context):
    info = details.get("model_info")
    if not isinstance(info, dict):
        return context, 2_500_000_000 * context // 8192
    try:
        arch = info["general.architecture"]
        layers = int(info[f"{arch}.block_count"])
        per_head = int(info[f"{arch}.embedding_length"]) // int(info[f"{arch}.attention.head_count"])
        key = int(info.get(f"{arch}.attention.key_length", per_head))
        value = int(info.get(f"{arch}.attention.value_length", per_head))
        kv_heads = info[f"{arch}.attention.head_count_kv"]
        total_heads = sum(kv_heads) if isinstance(kv_heads, list) else layers * int(kv_heads)
        max_context = int(info.get(f"{arch}.context_length", context))
        if min(layers, key, value, total_heads, max_context) <= 0:
            raise ValueError("Invalid model dimensions")
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return context, 2_500_000_000 * context // 8192
    context = min(context, max_context)
    return context, 2 * (key + value) * total_heads * context


def _fit_budget(installed, models, details, context):
    weights = installed.get("size", 0)
    if type(weights) is not int or weights <= 0:
        raise OllamaError("Ollama did not return a usable size for the selected model.")
    context, cache = _estimated_cache(details, context)
    if context < 2048:
        raise OllamaError("This model cannot provide the minimum 2,048-token context window.")
    estimated = weights + cache + MODEL_OVERHEAD
    if estimated > MODEL_BUDGET:
        raise OllamaMemoryError(f"Estimated model allocation is {estimated / 1e9:.1f} GB. Choose a smaller model or lower the context window to stay within 9 GB.")
    available = available_physical_memory()
    resident = installed.get("loaded_size", 0)
    if resident and installed.get("context_length") == context:
        if resident > MODEL_BUDGET:
            raise OllamaMemoryError("The loaded model exceeds the 9 GB resident memory budget.")
        if available is not None and available < 500_000_000:
            raise OllamaMemoryError("Windows has less than 0.5 GB of RAM available. Free memory before generating another response.")
        return context
    reclaimable = sum(item.get("loaded_size", 0) for item in models)
    required = weights + cache + WINDOWS_HEADROOM
    if available is not None and required > available + reclaimable:
        remaining = available + reclaimable - weights - WINDOWS_HEADROOM
        fitted = (remaining * context // cache // 512) * 512 if cache and remaining > 0 else 0
        if fitted < 2048:
            raise OllamaMemoryError(f"Windows has {available / 1e9:.1f} GB of RAM available. Free memory or choose a smaller model to continue.")
        return fitted
    return context


class Ollama:
    def __init__(self):
        self.client = httpx.AsyncClient(base_url=OLLAMA_URL, trust_env=False, timeout=httpx.Timeout(150, connect=3))

    async def close(self):
        await self.client.aclose()

    async def get(self, endpoint):
        return await self.request("GET", endpoint)

    async def request(self, method, endpoint, payload=None):
        try:
            response = await self.client.request(method, endpoint, json=payload)
            data = response.json()
        except httpx.RequestError as exc:
            raise OllamaError("Could not reach local Ollama. Check the Ollama log or relaunch SuperAI.") from exc
        except ValueError as exc:
            raise OllamaError("The service on port 11434 did not return an Ollama response.") from exc
        if response.is_error or data.get("error"):
            raise OllamaError(str(data.get("error") or f"Ollama returned HTTP {response.status_code}.")[:500])
        return data

    async def stream(self, endpoint, payload):
        try:
            async with self.client.stream("POST", endpoint, json=payload) as response:
                if response.is_error:
                    await response.aread()
                    try:
                        detail = response.json().get("error")
                    except ValueError:
                        detail = None
                    raise OllamaError(str(detail or f"Ollama returned HTTP {response.status_code}.")[:500])
                async for line in response.aiter_lines():
                    if line:
                        item = json.loads(line)
                        if item.get("error"):
                            raise OllamaError(str(item["error"])[:500])
                        yield item
        except httpx.RequestError as exc:
            raise OllamaError("The local Ollama stream was interrupted or timed out.") from exc
        except ValueError as exc:
            raise OllamaError("Ollama returned an invalid stream.") from exc

    async def model_list(self):
        installed = (await self.get("/api/tags")).get("models", [])
        running = {item["name"]: item for item in (await self.get("/api/ps")).get("models", [])}
        models = []
        for item in installed:
            if item.get("remote_host") or item.get("remote_model"):
                continue
            try:
                name = validate_model_name(item["name"])
            except OllamaError:
                continue
            resident = running.get(name, {})
            loaded_size = resident.get("size", 0)
            size_vram = resident.get("size_vram", 0)
            gpu = min(100, round(size_vram / loaded_size * 100)) if loaded_size else 0
            processor = f"{100-gpu}% CPU / {gpu}% GPU" if 0 < gpu < 100 else f"100% {'GPU' if gpu else 'CPU'}"
            models.append({**item, "name": name, "loaded_size": loaded_size, "size_vram": size_vram,
                           "processor": processor if loaded_size else "", "context_length": resident.get("context_length")})
        return models

    async def _local_details(self, model):
        validate_model_name(model)
        details = await self.request("POST", "/api/show", {"model": model})
        if details.get("remote_host") or details.get("remote_model"):
            raise OllamaError("This model delegates inference to a remote service. Choose a local model.")
        return details

    async def check_budget(self, model, context):
        validate_model_name(model)
        models = await self.model_list()
        installed = _installed_model(models, model)
        return _fit_budget(installed, models, await self._local_details(model), context)

    async def prewarm_local(self, context: int, *, preferred: str = DEFAULT_MODEL,
                            still_idle: Callable[[], bool] | None = None) -> bool:
        """Warm one installed chat model while the workstation is idle."""
        if still_idle is not None and not still_idle():
            return False
        try:
            async with asyncio.timeout(12):
                models = await self.model_list()
                if any(item.get("loaded_size") for item in models):
                    return False
                for model in dict.fromkeys((preferred, DEFAULT_MODEL)):
                    try:
                        installed = _installed_model(models, model)
                        details = await self._local_details(model)
                        capabilities = details.get("capabilities")
                        if isinstance(capabilities, list) and "completion" not in capabilities:
                            continue
                        budget = _fit_budget(installed, models, details, max(2048, min(context, 8192)))
                    except OllamaError:
                        continue
                    if (await self.get("/api/ps")).get("models") != [] or (still_idle is not None and not still_idle()):
                        return False
                    payload = self.chat_payload(model, [], {"temperature": 0.6, "num_ctx": budget}, stream=False)
                    return (await self.request("POST", "/api/chat", payload)).get("done") is True
        except (OllamaError, TimeoutError):
            pass
        return False

    async def select_local_model(self, requested_model: str, requested_context: int) -> LocalModelChoice:
        """Find a model for this generation without changing the saved selection."""
        validate_model_name(requested_model)
        models = await self.model_list()
        selected = _installed_model(models, requested_model)
        details = await self._local_details(requested_model)
        try:
            return LocalModelChoice(requested_model, _fit_budget(selected, models, details, requested_context))
        except OllamaMemoryError as preferred_error:
            for candidate in _fallbacks(models, selected):
                name = candidate["name"]
                try:
                    details = await self._local_details(name)
                    capabilities = details.get("capabilities")
                    if not isinstance(capabilities, list) or "completion" not in capabilities:
                        continue
                    context = _fit_budget(candidate, models, details, requested_context)
                except OllamaError:
                    continue
                reason = f"{requested_model} could not fit the current memory budget. Using {name} for this reply."
                return LocalModelChoice(name, context, reason)
            raise OllamaMemoryError(f"{preferred_error} No compatible smaller installed model could fit.") from preferred_error

    async def select_vision_model(self, requested_model: str, requested_context: int) -> LocalModelChoice | None:
        models = await self.model_list()
        candidates = sorted(models, key=lambda item: (item["name"] != requested_model, item.get("size", 0)))
        for item in candidates:
            name = item["name"]
            try:
                details = await self._local_details(name)
                capabilities = details.get("capabilities")
                if not isinstance(capabilities, list) or "vision" not in capabilities:
                    continue
                context = _fit_budget(item, models, details, requested_context)
            except OllamaError:
                continue
            return LocalModelChoice(name, context)
        return None

    @staticmethod
    def chat_payload(model, messages, settings, *, stream=True, schema=None):
        payload = {"model": model, "messages": messages, "stream": stream, "keep_alive": "90s", "options": {
            "temperature": settings["temperature"], "num_ctx": settings["num_ctx"],
            "repeat_penalty": settings.get("repeat_penalty", DEFAULT_REPEAT_PENALTY),
            "num_predict": min(2048, settings["num_ctx"] // 4), "num_batch": 128,
        }}
        if schema:
            payload["format"] = schema
            payload["options"]["temperature"] = min(settings["temperature"], 0.3)
        return payload
