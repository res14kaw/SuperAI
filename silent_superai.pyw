"""Run the existing Windows batch launcher without a console window."""

import ctypes
import os
import subprocess
from pathlib import Path

from local_state import PROJECT_DIR, STATE_DIR


def main() -> None:
    log_path = STATE_DIR / "desktop-launch.log"
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        shell = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
        environment = {**os.environ, "SUPERAI_NO_PAUSE": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        with log_path.open("ab") as log:
            subprocess.run([str(shell), "/d", "/c", r".\start_superai.bat"], cwd=PROJECT_DIR, env=environment,
                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                           creationflags=subprocess.CREATE_NO_WINDOW, check=True)
    except (OSError, KeyError, subprocess.SubprocessError):
        ctypes.windll.user32.MessageBoxW(None, f"SuperAI could not open. See {log_path} for details.", "SuperAI", 0x10)


if __name__ == "__main__":
    main()
