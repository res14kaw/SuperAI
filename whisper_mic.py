"""Local microphone transcription and explicit setup for Whisper tiny."""

from __future__ import annotations

import io
import logging
import os
import wave
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any

from local_state import STATE_DIR, VOICE_MODEL
from voice import MAX_AUDIO_BYTES, transcribe

WHISPER_MODEL = STATE_DIR / "voice" / "faster-whisper-tiny"
SAMPLE_RATE = 16_000
_MAX_DURATION = 90
_MODEL_URL = "https://huggingface.co/Systran/faster-whisper-tiny/resolve/d90ca5fe260221311c53c58e660288d3deb8d356"
_MODEL_FILES = {
    "config.json": (2249, "a73a28cdfe1c43ccc7202fa333d1f89c202477271407ae9a7f19afa52039cac8"),
    "model.bin": (75538270, "dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1"),
    "tokenizer.json": (2203239, "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
    "vocabulary.txt": (459861, "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
}
_logger = logging.getLogger(__name__)
_recognizing = Lock()


class WhisperUnavailable(ValueError):
    """A safe microphone availability error."""


def _has_model(path: Path) -> bool:
    try:
        directory = path.resolve(strict=True)
        return directory == path.absolute() and directory.is_dir() and all(
            (directory / name).is_file()
            and not (directory / name).is_symlink()
            and (directory / name).stat().st_size == size
            for name, (size, _) in _MODEL_FILES.items()
        )
    except OSError:
        return False


@lru_cache(maxsize=1)
def _runtime_available() -> bool:
    try:
        from faster_whisper import WhisperModel
    except (ImportError, OSError, RuntimeError):
        return False
    return callable(WhisperModel)


def whisper_available(path: Path = WHISPER_MODEL) -> bool:
    return _has_model(path) and _runtime_available()


def provision_whisper(path: Path = WHISPER_MODEL) -> bool:
    """Install pinned model data before dictation is used. Does not process audio."""
    import httpx

    if whisper_available(path):
        return False
    if not _runtime_available():
        raise WhisperUnavailable("Install the local faster-whisper runtime before setting up its model.")
    path = path.absolute()
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve() != directory or path.exists() or path.is_symlink():
        raise WhisperUnavailable("The Whisper model directory is occupied or unsafe.")
    try:
        with (
            TemporaryDirectory(prefix=".whisper-", dir=directory) as staging,
            httpx.Client(follow_redirects=True, trust_env=False, timeout=30) as client,
        ):
            stage = Path(staging).resolve()
            if stage.parent != directory:
                raise WhisperUnavailable("The Whisper download directory is unsafe.")
            downloaded = stage / "model"
            downloaded.mkdir()
            for name, (size, expected_digest) in _MODEL_FILES.items():
                received = 0
                digest = sha256()
                with client.stream("GET", f"{_MODEL_URL}/{name}") as response:
                    response.raise_for_status()
                    with (downloaded / name).open("xb") as output:
                        for chunk in response.iter_bytes(256 * 1024):
                            received += len(chunk)
                            if received > size:
                                raise WhisperUnavailable("The downloaded Whisper model failed verification.")
                            digest.update(chunk)
                            output.write(chunk)
                if received != size or digest.hexdigest() != expected_digest:
                    raise WhisperUnavailable("The downloaded Whisper model failed verification.")
            try:
                downloaded.rename(path)
            except OSError:
                if _has_model(path):
                    return False
                raise
    except (httpx.HTTPError, OSError) as exc:
        raise WhisperUnavailable("The local Whisper model download did not finish. Retry setup when online.") from exc
    return True


def _read_recording(audio: bytes) -> tuple[bytes, int]:
    if len(audio) > MAX_AUDIO_BYTES:
        raise ValueError("The microphone recording is too large.")
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            rate = wav.getframerate()
            if (wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getcomptype() != "NONE"
                    or not SAMPLE_RATE <= rate <= 48_000):
                raise ValueError("Send a mono 16-bit PCM WAV recording between 16 and 48 kHz.")
            frames = wav.getnframes()
            if not 0 < frames <= _MAX_DURATION * rate:
                raise ValueError("Record between 1 frame and 90 seconds per transcription.")
            data = wav.readframes(frames)
    except (wave.Error, EOFError) as exc:
        raise ValueError("Send a mono 16-bit PCM WAV recording.") from exc
    if len(data) != frames * 2:
        raise ValueError("The microphone WAV recording is incomplete.")
    return data, rate


@lru_cache(maxsize=1)
def _whisper_model(path: Path) -> Any:
    from faster_whisper import WhisperModel

    threads = max(1, min(4, (os.cpu_count() or 2) // 2))
    return WhisperModel(str(path), device="cpu", compute_type="int8", cpu_threads=threads, num_workers=1,
                        local_files_only=True)


def _whisper_text(pcm: bytes, rate: int, model: Path) -> str:
    import numpy as np

    waveform = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if np.max(np.abs(waveform)) < 0.0025:
        return ""
    if rate != SAMPLE_RATE:
        frame_count = max(1, len(waveform) * SAMPLE_RATE // rate)
        waveform = np.interp(np.arange(frame_count) * rate / SAMPLE_RATE,
                             np.arange(len(waveform)), waveform).astype(np.float32)
    segments, _ = _whisper_model(model).transcribe(
        waveform, beam_size=2, condition_on_previous_text=False, vad_filter=False,
    )
    return " ".join(segment.text.strip() for segment in segments if segment.text.strip()).strip()


def transcribe_mic(audio: bytes, model_path: Path = WHISPER_MODEL, *, vosk_path: Path = VOICE_MODEL) -> str:
    """Transcribe an authenticated local WAV upload without making network requests."""
    pcm, rate = _read_recording(audio)
    if not _recognizing.acquire(blocking=False):
        raise WhisperUnavailable("A microphone recording is already being transcribed.")
    try:
        if whisper_available(model_path):
            try:
                return _whisper_text(pcm, rate, model_path)
            except (ImportError, OSError, RuntimeError, ValueError):
                _logger.warning("Local Whisper could not transcribe this recording. Trying the offline fallback.")
        if vosk_path.is_dir():
            try:
                return transcribe(audio, model_path=vosk_path)
            except (ImportError, OSError, RuntimeError, ValueError):
                _logger.warning("The offline microphone fallback is unavailable.")
        raise WhisperUnavailable("Local dictation is unavailable. Use an installed Edge speech language pack or repair the local speech model.")
    finally:
        _recognizing.release()
