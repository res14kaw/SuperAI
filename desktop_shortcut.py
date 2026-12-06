"""Create and verify the SuperAI launch shortcut on the Windows desktop."""

import subprocess
import tempfile
from pathlib import Path
from typing import Any

from local_state import PROJECT_DIR
from quick_bar import SHORTCUT_HOTKEY

SHORTCUT_NAME = "SuperAI.lnk"
DESCRIPTION = "SuperAI Local AI Workstation"
ICON = PROJECT_DIR / "SuperAI.ico"
TARGET = PROJECT_DIR / ".venv" / "Scripts" / "pythonw.exe"
ENTRY_POINT = PROJECT_DIR / "silent_superai.pyw"
LAUNCHER = PROJECT_DIR / "start_superai.bat"


def _same_path(value: str, expected: Path) -> bool:
    return bool(value) and Path(value).resolve() == expected.resolve()


def _same_hotkey(value: str) -> bool:
    return {part.strip().upper() for part in value.split("+")} == set(SHORTCUT_HOTKEY.split("+"))


def install_shortcut() -> Path:
    from _ctypes import COMError

    from comtypes.client import CreateObject

    if not all(path.is_file() for path in (TARGET, ENTRY_POINT, LAUNCHER, ICON)):
        raise RuntimeError("The SuperAI launcher or its desktop icon is missing.")
    arguments = subprocess.list2cmdline(["-E", "-s", "-X", "utf8", str(ENTRY_POINT)])
    try:
        shell: Any = CreateObject("WScript.Shell", dynamic=True)
        desktop = Path(shell.SpecialFolders.Item("Desktop"))
        if not desktop.is_absolute() or not desktop.is_dir():
            raise RuntimeError("Windows did not report an available desktop folder.")
        destination = desktop / SHORTCUT_NAME
        if destination.exists():
            current = shell.CreateShortcut(str(destination))
            same_target = _same_path(current.TargetPath, TARGET)
            if not same_target and current.Description != DESCRIPTION:
                raise RuntimeError("The desktop already contains a SuperAI shortcut for another launcher.")
            icon_path, separator, icon_index = current.IconLocation.rpartition(",")
            if (same_target and separator and icon_index.strip() == "0" and _same_path(icon_path, ICON)
                    and _same_path(current.WorkingDirectory, PROJECT_DIR) and current.Arguments == arguments
                    and _same_hotkey(current.Hotkey)):
                return destination

        with tempfile.TemporaryDirectory(prefix="superai-shortcut-", dir=desktop) as staging:
            new_path = Path(staging) / SHORTCUT_NAME
            link = shell.CreateShortcut(str(new_path))
            link.TargetPath = str(TARGET)
            link.WorkingDirectory = str(PROJECT_DIR)
            link.Arguments = arguments
            link.Description = DESCRIPTION
            link.WindowStyle = 1  # pythonw.exe has no console window.
            link.IconLocation = f"{ICON},0"
            link.Hotkey = SHORTCUT_HOTKEY
            link.Save()
            verified = shell.CreateShortcut(str(new_path))
            if not _same_path(verified.TargetPath, TARGET) or not _same_path(verified.WorkingDirectory, PROJECT_DIR):
                raise RuntimeError("Windows did not save the expected SuperAI shortcut target.")
            icon_path, _, icon_index = verified.IconLocation.rpartition(",")
            if (not _same_path(icon_path, ICON) or icon_index.strip() != "0" or verified.Arguments != arguments
                    or not _same_hotkey(verified.Hotkey)):
                raise RuntimeError("Windows did not save the expected SuperAI shortcut settings.")
            new_path.replace(destination)
        return destination
    except COMError as exc:
        raise RuntimeError(f"Windows could not create the SuperAI shortcut ({exc.hresult:#x}).") from exc
