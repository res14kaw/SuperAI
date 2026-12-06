"""Resume the default Ollama model in small ranges on unreliable connections."""

import hashlib
import http.client
import json
import os
import re
import tempfile
import time
import urllib.request
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from pathlib import Path

from local_state import DEFAULT_MODEL, STATE_DIR

REGISTRIES = ("https://registry.ollama.ai", "https://registry.ollama.com")
MODEL_NAME, MODEL_TAG = DEFAULT_MODEL.split(":", 1)
REPOSITORY = f"/v2/library/{MODEL_NAME}"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
CHUNK = 4 * 1024 * 1024
READ_SIZE = 64 * 1024
TRANSFER_WORKERS = 16
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class RangeUnavailable(RuntimeError):
    pass


def official_layer():
    for registry in REGISTRIES:
        try:
            with OPENER.open(registry + REPOSITORY + f"/manifests/{MODEL_TAG}", timeout=20) as response:
                manifest = json.loads(response.read(64_000))
            layer, = (item for item in manifest["layers"] if item["mediaType"] == "application/vnd.ollama.image.model")
            digest, size = layer["digest"], int(layer["size"])
            if DIGEST.fullmatch(digest) and 0 < size <= 6_000_000_000:
                return digest, size
        except (KeyError, ValueError, OSError):
            pass
    raise RuntimeError("The official Ollama model manifest is temporarily unavailable.")


def fetch_segment(file, digest, total, start, end, *, attempts=4):
    expected = end - start + 1
    for attempt in range(attempts):
        existing = file.stat().st_size if file.exists() else 0
        if existing == expected:
            return existing
        if existing > expected:
            raise RuntimeError(f"Invalid size for staged model range {start}–{end}.")
        remaining_start = start + existing
        request = urllib.request.Request(REGISTRIES[attempt % len(REGISTRIES)] + REPOSITORY + "/blobs/" + digest,
                                         headers={"Range": f"bytes={remaining_start}-{end}", "Accept-Encoding": "identity"})
        try:
            with OPENER.open(request, timeout=30) as response:
                if (response.status != 206 or response.geturl().partition(":")[0] != "https"
                        or response.headers.get("Content-Range") != f"bytes {remaining_start}-{end}/{total}"):
                    raise OSError("The registry did not honor the exact byte range.")
                with file.open("ab") as staged:
                    remaining = expected - existing
                    while remaining:
                        try:
                            block = response.read(min(READ_SIZE, remaining))
                        except http.client.IncompleteRead as exc:
                            staged.write(exc.partial[:remaining])
                            raise OSError("The range transfer was disconnected.") from exc
                        if not block:
                            raise OSError("The range ended before the requested byte count.")
                        staged.write(block)
                        remaining -= len(block)
                return expected
        except (OSError, http.client.HTTPException):
            if attempt < attempts - 1:
                time.sleep(min(2 ** attempt, 30))
    raise RangeUnavailable(f"The registry interrupted range {start}–{end}. Its saved bytes will be reused.")


def reusable_spans(native_file, total):
    spans = []
    for marker in native_file.parent.glob(native_file.name + "-*"):
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
            offset, completed, size = (int(record[key]) for key in ("Offset", "Completed", "Size"))
            if 0 <= offset < total and 0 < completed <= size and offset + size <= total:
                spans.append((offset, offset + completed))
        except (OSError, ValueError, KeyError):
            continue
    return spans


def seed_ranges(parts, native, total):
    spans = reusable_spans(native, total)
    if not spans or not native.is_file():
        return
    with native.open("rb") as existing:
        for file, start, end in parts:
            if file.exists():
                continue
            containing = next((right for left, right in spans if left <= start < right), None)
            if containing is None:
                continue
            existing.seek(start)
            expected = min(containing, end + 1) - start
            data = existing.read(expected)
            if len(data) == expected:
                file.write_bytes(data)


def assemble(parts, final, digest):
    checksum = hashlib.sha256()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=final.parent, delete=False, prefix="superai-model-") as output:
            temporary = Path(output.name)
            for file, start, end in parts:
                if file.stat().st_size != end - start + 1:
                    raise RuntimeError("A downloaded model range has the wrong size.")
                with file.open("rb") as source:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        checksum.update(block)
                        output.write(block)
            output.flush()
            os.fsync(output.fileno())
        if checksum.hexdigest() != digest.removeprefix("sha256:"):
            raise RuntimeError("The complete model failed its official SHA-256 check. No model was installed.")
        os.replace(temporary, final)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def model_progress(status, completed=0, total=0, error=""):
    status_file = STATE_DIR / "model-setup.json"
    progress = {"model": DEFAULT_MODEL, "status": status, "completed": completed, "total": total,
                "error": error, "updated_at": time.time()}
    temporary = status_file.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(progress, ensure_ascii=False), encoding="utf-8")
        temporary.replace(status_file)
    except OSError:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def stage_default_blob():
    digest, size = official_layer()
    ollama_models = Path(os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama" / "models")
    blob_dir = ollama_models / "blobs"
    blob_dir.mkdir(parents=True, exist_ok=True)
    blob_name = digest.replace(":", "-", 1)
    final = blob_dir / blob_name
    if final.is_file() and final.stat().st_size == size:
        return
    directory = STATE_DIR / "downloads" / blob_name
    directory.mkdir(parents=True, exist_ok=True)
    parts = [(directory / f"{start:012d}.part", start, min(start + CHUNK, size) - 1) for start in range(0, size, CHUNK)]
    seed_ranges(parts, blob_dir / (blob_name + "-partial"), size)

    def saved_bytes():
        return sum(file.stat().st_size for file, _, _ in parts if file.exists())

    completed = saved_bytes()
    print(f"Resuming from {completed / 1e6:,.1f} of {size / 1e6:,.1f} MB saved.", flush=True)
    model_progress("downloading", completed, size)
    try:
        workers = ThreadPoolExecutor(max_workers=TRANSFER_WORKERS)
        try:
            pending = deque((file, start, end) for file, start, end in parts
                            if not file.exists() or file.stat().st_size < end - start + 1)
            active = {}
            next_report = time.monotonic() + 15
            last_byte = time.monotonic()
            while pending or active:
                while pending and len(active) < TRANSFER_WORKERS:
                    part = pending.popleft()
                    file, start, end = part
                    active[workers.submit(fetch_segment, file, digest, size, start, end)] = part
                done, _ = wait(active, timeout=15, return_when=FIRST_COMPLETED)
                for future in done:
                    part = active.pop(future)
                    try:
                        future.result()
                    except RangeUnavailable:
                        pending.append(part)
                if time.monotonic() >= next_report:
                    next_report = time.monotonic() + 15
                    advanced = saved_bytes()
                    if advanced > completed:
                        completed = advanced
                        last_byte = time.monotonic()
                        print(f"{DEFAULT_MODEL}: {completed / 1e6:,.1f} of {size / 1e6:,.1f} MB saved", flush=True)
                    model_progress("downloading", completed, size)
                    if time.monotonic() - last_byte > 900:
                        raise RuntimeError("The registry sent no model data for 15 minutes. Saved bytes can be resumed.")
        finally:
            workers.shutdown(cancel_futures=True)
        model_progress("verifying", size, size)
        assemble(parts, final, digest)
    except (OSError, RuntimeError) as exc:
        model_progress("interrupted", saved_bytes(), size, str(exc)[:250])
        raise
    for file, _, _ in parts:
        file.unlink()
    directory.rmdir()
