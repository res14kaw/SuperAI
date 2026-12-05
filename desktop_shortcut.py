"""Create and verify the SuperAI launch shortcut on the Windows desktop."""

import tempfile
from pathlib import Path
from typing import Any

from local_state import PROJECT_DIR

SHORTCUT_NAME = "SuperAI.lnk"
DESCRIPTION = "SuperAI Local AI Workstation"
ICON = PROJECT_DIR / "SuperAI.ico"
TARGET = PROJECT_DIR / "start_superai.bat"


def _same_path(value: str, expected: Path) -> bool:
    return bool(value) and Path(value).resolve() == expected.resolve()


def install_shortcut() -> Path:
    from _ctypes import COMError

    from comtypes.client import CreateObject

    if not TARGET.is_file() or not ICON.is_file():
        raise RuntimeError("The SuperAI launcher or its desktop icon is missing.")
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
                    and _same_path(current.WorkingDirectory, PROJECT_DIR) and not current.Arguments):
                return destination

        with tempfile.TemporaryDirectory(prefix="superai-shortcut-", dir=desktop) as staging:
            new_path = Path(staging) / SHORTCUT_NAME
            link = shell.CreateShortcut(str(new_path))
            link.TargetPath = str(TARGET)
            link.WorkingDirectory = str(PROJECT_DIR)
            link.Arguments = ""
            link.Description = DESCRIPTION
            link.WindowStyle = 7  # Show the launcher minimized and leave focus with the app window.
            link.IconLocation = f"{ICON},0"
            link.Save()
            verified = shell.CreateShortcut(str(new_path))
            if not _same_path(verified.TargetPath, TARGET) or not _same_path(verified.WorkingDirectory, PROJECT_DIR):
                raise RuntimeError("Windows did not save the expected SuperAI shortcut target.")
            icon_path, _, icon_index = verified.IconLocation.rpartition(",")
            if not _same_path(icon_path, ICON) or icon_index.strip() != "0" or verified.Arguments:
                raise RuntimeError("Windows did not save the expected SuperAI shortcut settings.")
            new_path.replace(destination)
        return destination
    except COMError as exc:
        raise RuntimeError(f"Windows could not create the SuperAI shortcut ({exc.hresult:#x}).") from exc
