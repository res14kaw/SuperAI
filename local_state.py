"""Locations for private data and logs."""

import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "SuperAI"
VOICE_MODEL_NAME = "vosk-model-small-en-us-0.15"
VOICE_MODEL = STATE_DIR / "voice" / VOICE_MODEL_NAME
APP_URL = "http://127.0.0.1:8000"
