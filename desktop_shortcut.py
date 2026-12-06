"""Create and verify the SuperAI launch shortcut on the Windows desktop."""

import subprocess
import tempfile
from pathlib import Path
from typing import Any, Literal

from local_state import NATIVE_ENTRY, NATIVE_EXECUTABLE, PROJECT_DIR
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


LaunchMode = Literal["dev", "native", "native-source"]


def _target(mode: LaunchMode) -> tuple[Path, str, tuple[Path, ...]]:
    if mode == "native":
        return NATIVE_EXECUTABLE, "", (NATIVE_EXECUTABLE, ICON)
    source = NATIVE_ENTRY if mode == "native-source" else ENTRY_POINT
    required = (TARGET, source, ICON) if mode == "native-source" else (TARGET, source, LAUNCHER, ICON)
    return TARGET, subprocess.list2cmdline(["-E", "-s", "-X", "utf8", str(source)]), required


def _matches(shortcut, target: Path, arguments: str) -> bool:
    icon_path, separator, icon_index = shortcut.IconLocation.rpartition(",")
    return (bool(separator) and icon_index.strip() == "0" and _same_path(icon_path, ICON)
            and _same_path(shortcut.TargetPath, target) and _same_path(shortcut.WorkingDirectory, PROJECT_DIR)
            and shortcut.Arguments == arguments and _same_hotkey(shortcut.Hotkey))


def install_shortcut(mode: LaunchMode | None = None) -> Path:
    from _ctypes import COMError

    from comtypes.client import CreateObject

    target, arguments, required = _target(mode or "dev")
    try:
        shell: Any = CreateObject("WScript.Shell", dynamic=True)
        desktop = Path(shell.SpecialFolders.Item("Desktop"))
        if not desktop.is_absolute() or not desktop.is_dir():
            raise RuntimeError("Windows did not report an available desktop folder.")
        destination = desktop / SHORTCUT_NAME
        if destination.exists():
            current = shell.CreateShortcut(str(destination))
            if current.Description != DESCRIPTION and not any(
                _same_path(current.TargetPath, known) for known in (TARGET, NATIVE_EXECUTABLE)
            ):
                raise RuntimeError("The desktop already contains a SuperAI shortcut for another launcher.")
            if mode is None:
                for choice in ("native", "native-source"):
                    native, native_args, native_files = _target(choice)
                    if all(path.is_file() for path in native_files) and _matches(current, native, native_args):
                        return destination
            if all(path.is_file() for path in required) and _matches(current, target, arguments):
                return destination

        if not all(path.is_file() for path in required):
            raise RuntimeError("The SuperAI launcher or its desktop icon is missing.")
        with tempfile.TemporaryDirectory(prefix="superai-shortcut-", dir=desktop) as staging:
            new_path = Path(staging) / SHORTCUT_NAME
            link = shell.CreateShortcut(str(new_path))
            link.TargetPath = str(target)
            link.WorkingDirectory = str(PROJECT_DIR)
            link.Arguments = arguments
            link.Description = DESCRIPTION
            link.WindowStyle = 1
            link.IconLocation = f"{ICON},0"
            link.Hotkey = SHORTCUT_HOTKEY
            link.Save()
            verified = shell.CreateShortcut(str(new_path))
            if not _matches(verified, target, arguments):
                raise RuntimeError("Windows did not save the expected SuperAI shortcut settings.")
            new_path.replace(destination)
        return destination
    except COMError as exc:
        raise RuntimeError(f"Windows could not create the SuperAI shortcut ({exc.hresult:#x}).") from exc
