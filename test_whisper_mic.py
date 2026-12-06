from __future__ import annotations

import io
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from whisper_mic import (
    WhisperUnavailable,
    _read_recording,
    _whisper_model,
    transcribe_mic,
)


def recording(*, channels: int = 1, framerate: int = 16_000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(channels)
        output.setsampwidth(2)
        output.setframerate(framerate)
        output.writeframes(b"\x17\x21" * channels * 500)
    return buffer.getvalue()


class WhisperMicTests(unittest.TestCase):
    def test_recording_limits_prevent_invalid_audio_from_reaching_inference(self):
        valid = recording()
        self.assertEqual(_read_recording(valid), (b"\x17\x21" * 500, 16_000))
        for audio in (b"not a wav", recording(channels=2), recording(framerate=8_000), valid[:-2]):
            with self.subTest(length=len(audio)), patch("whisper_mic.whisper_available") as available:
                with self.assertRaises(ValueError):
                    transcribe_mic(audio)
                available.assert_not_called()

    def test_cpu_int8_model_is_initialized_from_a_local_directory(self):
        library = ModuleType("faster_whisper")
        constructor = Mock()
        library.__dict__["WhisperModel"] = constructor
        _whisper_model.cache_clear()
        self.addCleanup(_whisper_model.cache_clear)
        with patch.dict(sys.modules, {"faster_whisper": library}):
            self.assertIs(_whisper_model(Path("local-weights")), constructor.return_value)
            self.assertIs(_whisper_model(Path("local-weights")), constructor.return_value)
        self.assertEqual(constructor.call_count, 1)
        args, options = constructor.call_args
        self.assertEqual(args, ("local-weights",))
        self.assertEqual(options["device"], "cpu")
        self.assertEqual(options["compute_type"], "int8")
        self.assertIs(options["local_files_only"], True)

    def test_whisper_runtime_failure_reuses_the_same_audio_with_vosk(self):
        audio = recording()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("whisper_mic.whisper_available", return_value=True),
            patch("whisper_mic._whisper_text", side_effect=OSError("Incompatible runtime")),
            patch("whisper_mic.transcribe", return_value="offline transcription") as fallback,
        ):
            path = Path(directory)
            with self.assertLogs("whisper_mic", level="WARNING"):
                self.assertEqual(transcribe_mic(audio, vosk_path=path), "offline transcription")
            fallback.assert_called_once_with(audio, model_path=path)

    def test_missing_local_engines_surface_the_browser_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing"
            with self.assertRaises(WhisperUnavailable):
                transcribe_mic(recording(), model_path=missing, vosk_path=missing)


if __name__ == "__main__":
    unittest.main()
