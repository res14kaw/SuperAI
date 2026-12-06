"""Locations for private data and logs."""

import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
LEGACY_STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "SuperAI"
STANDALONE_INSTALL = os.name == "nt" and PROJECT_DIR == Path(r"C:\SuperAI")
STATE_DIR = PROJECT_DIR if STANDALONE_INSTALL else LEGACY_STATE_DIR
VOICE_MODEL_NAME = "vosk-model-small-en-us-0.15"
VOICE_MODEL = STATE_DIR / "voice" / VOICE_MODEL_NAME
APP_URL = "http://127.0.0.1:8000"
DEFAULT_MODEL = "llama3.2:3b"
