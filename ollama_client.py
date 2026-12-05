"""The local Ollama protocol and the model memory budget."""

import ctypes
import json
import os
import re

import httpx

OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen2.5-coder:7b"
PRESETS = [
    {"name": DEFAULT_MODEL, "label": "Coding", "description": "Qwen 2.5 Coder 7B · about 4.7 GB"},
    {"name": "llama3.1:8b", "label": "General", "description": "Llama 3.1 8B · about 4.9 GB"},
    {"name": "huihui_ai/qwen2.5-coder-abliterate:7b", "label": "Huihui Qwen Coder", "description": "Qwen 2.5 Coder 7B community variant"},
    {"name": "huihui_ai/dolphin3-abliterated:8b", "label": "Huihui Llama 3.1 (Dolphin 3)", "description": "Llama 3.1 8B community variant"},
    {"name": "gemma2:9b", "label": "Writing", "description": "Gemma 2 9B · about 5.4 GB"},
    {"name": "llama3.2:3b", "label": "Lightweight", "description": "Llama 3.2 3B · about 2 GB"},
]
MODEL_BUDGET = 9_000_000_000
MODEL_OVERHEAD = 1_250_000_000
WINDOWS_HEADROOM = 900_000_000
MODEL_NAME = re.compile(r"(?:[a-zA-Z0-9][a-zA-Z0-9._-]*/)?[a-zA-Z0-9][a-zA-Z0-9._-]*(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)?\Z")


class OllamaError(RuntimeError):
    pass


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
    if not MODEL_NAME.fullmatch(name) or "cloud" in name.lower().split(":")[-1] or name.lower().endswith("-cloud"):
        raise OllamaError("Enter a local Ollama model name such as llama3.2:3b.")
    return name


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

    async def check_budget(self, model, context):
        validate_model_name(model)
        models = await self.model_list()
        installed = next((item for item in models if item["name"] == model or item["name"] == model + ":latest"), None)
        if not installed:
            raise OllamaError(f"{model} is not installed. Download it from the model manager first.")
        details = await self.request("POST", "/api/show", {"model": model})
        if details.get("remote_host") or details.get("remote_model"):
            raise OllamaError("This model delegates inference to a remote service. Choose a local model.")
        info = details.get("model_info", {})
        try:
            arch = info["general.architecture"]
            layers = int(info[f"{arch}.block_count"])
            per_head = int(info[f"{arch}.embedding_length"]) // int(info[f"{arch}.attention.head_count"])
            key = int(info.get(f"{arch}.attention.key_length", per_head))
            value = int(info.get(f"{arch}.attention.value_length", per_head))
            kv_heads = info[f"{arch}.attention.head_count_kv"]
            total_heads = sum(kv_heads) if isinstance(kv_heads, list) else layers * int(kv_heads)
            max_context = int(info.get(f"{arch}.context_length", context))
            context = min(context, max_context)
            cache = 2 * (key + value) * total_heads * context
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            cache = 2_500_000_000 * context // 8192
        weights = installed.get("size", 0)
        estimated = weights + cache + MODEL_OVERHEAD
        if weights <= 0 or estimated > MODEL_BUDGET:
            raise OllamaError(f"Estimated model allocation is {estimated / 1e9:.1f} GB. Choose a smaller model or lower the context window to stay within 9 GB.")
        available = available_physical_memory()
        resident = installed["loaded_size"]
        if resident and installed["context_length"] == context:
            if resident > MODEL_BUDGET:
                raise OllamaError("The loaded model exceeds the 9 GB resident memory budget.")
            if available is not None and available < 500_000_000:
                raise OllamaError("Windows has less than 0.5 GB of RAM available. Free memory before generating another response.")
            return context
        reclaimable = sum(item["loaded_size"] for item in models)
        required = weights + cache + WINDOWS_HEADROOM
        if available is not None and required > available + reclaimable:
            remaining = available + reclaimable - weights - WINDOWS_HEADROOM
            fitted = (remaining * context // cache // 512) * 512 if cache and remaining > 0 else 0
            if fitted < 2048:
                raise OllamaError(f"Windows has {available / 1e9:.1f} GB of RAM available. Free memory or choose a smaller model to continue.")
            return fitted
        return context

    @staticmethod
    def chat_payload(model, messages, settings, *, stream=True, schema=None):
        payload = {"model": model, "messages": messages, "stream": stream, "keep_alive": "90s", "options": {
            "temperature": settings["temperature"], "num_ctx": settings["num_ctx"],
            "num_predict": min(2048, settings["num_ctx"] // 4), "num_batch": 128,
        }}
        if schema:
            payload["format"] = schema
            payload["options"]["temperature"] = min(settings["temperature"], 0.3)
        return payload
