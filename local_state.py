"""Locations for private data and logs."""

import os
import sys
from pathlib import Path

WINDOWS_INSTALL_DIR = Path(r"C:\SuperAI")


def installation_root(*, frozen: bool, executable: Path, source: Path) -> Path:
    if not frozen:
        return source.resolve().parent
    if os.name == "nt":
        return WINDOWS_INSTALL_DIR
    bundle = executable.resolve().parent
    if bundle.name.casefold() == "superai" and bundle.parent.name.casefold() == "dist":
        return bundle.parent.parent
    return bundle


FROZEN = bool(getattr(sys, "frozen", False))
PROJECT_DIR = installation_root(frozen=FROZEN, executable=Path(sys.executable), source=Path(__file__))
NATIVE_EXECUTABLE = PROJECT_DIR / "dist" / "SuperAI" / "SuperAI.exe"
NATIVE_ENTRY = PROJECT_DIR / "desktop_app.py"


def python_installation() -> Path:
    """Locate the installed interpreter used by the existing workspace sandbox."""
    if not FROZEN:
        return Path(sys.base_prefix)
    settings = PROJECT_DIR / ".venv" / "pyvenv.cfg"
    try:
        for line in settings.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip().casefold() == "home":
                root = Path(value.strip())
                if root.is_absolute() and (root / "python.exe").is_file():
                    return root.resolve()
                break
    except OSError:
        pass
    raise OSError("The workspace runner needs the Python installation recorded by SuperAI’s .venv.")
LEGACY_STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "SuperAI"
STANDALONE_INSTALL = os.name == "nt" and PROJECT_DIR == WINDOWS_INSTALL_DIR
STATE_DIR = PROJECT_DIR if STANDALONE_INSTALL else LEGACY_STATE_DIR
VOICE_MODEL_NAME = "vosk-model-small-en-us-0.15"
VOICE_MODEL = STATE_DIR / "voice" / VOICE_MODEL_NAME
APP_URL = "http://127.0.0.1:8000"
DEFAULT_MODEL = "llama3.2:3b"
