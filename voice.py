"""On-device dictation and Windows SAPI speech synthesis."""

import io
import json
import os
import tempfile
import wave
from contextlib import ExitStack
from pathlib import Path
from threading import Lock

from local_state import VOICE_MODEL

MAX_AUDIO_BYTES = 9_000_000
_recognizing = Lock()
_speaking = Lock()


def transcribe(audio, model_path=VOICE_MODEL):
    from vosk import KaldiRecognizer, Model, SetLogLevel

    with ExitStack() as stack:
        try:
            recording = stack.enter_context(wave.open(io.BytesIO(audio), "rb"))
        except (wave.Error, EOFError) as exc:
            raise ValueError("Send a mono 16-bit PCM WAV recording.") from exc
        rate = recording.getframerate()
        if recording.getnchannels() != 1 or recording.getsampwidth() != 2 or not 16000 <= rate <= 48000:
            raise ValueError("Send a mono 16-bit PCM WAV recording between 16 and 48 kHz.")
        if not 0 < recording.getnframes() <= 90 * rate:
            raise ValueError("Record between 1 frame and 90 seconds per transcription.")
        if not model_path.is_dir():
            raise ValueError("The offline English speech model is missing. Relaunch SuperAI to install it.")
        with _recognizing:
            SetLogLevel(-1)
            model = Model(model_path=str(model_path))
            recognizer = KaldiRecognizer(model, rate)
            parts = []
            while frames := recording.readframes(4000):
                if recognizer.AcceptWaveform(frames):
                    parts.append(json.loads(recognizer.Result()).get("text", ""))
            parts.append(json.loads(recognizer.FinalResult()).get("text", ""))
            return " ".join(part for part in parts if part)


def speak(text):
    if os.name != "nt":
        raise ValueError("Windows Speech is unavailable on this host.")
    import comtypes
    from comtypes.client import CreateObject

    with _speaking, tempfile.TemporaryDirectory(prefix="superai-speech-") as directory:
        output = Path(directory) / "speech.wav"
        comtypes.CoInitialize()
        voice = stream = None
        try:
            voice = CreateObject("SAPI.SpVoice", dynamic=True)
            stream = CreateObject("SAPI.SpFileStream", dynamic=True)
            stream.Open(str(output), 3, False)
            try:
                voice.AudioOutputStream = stream
                voice.Speak(text, 16)  # SVSFIsNotXML keeps text literal.
            finally:
                stream.Close()
        finally:
            voice = stream = None
            comtypes.CoUninitialize()
        return output.read_bytes()
