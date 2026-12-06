"""Run SuperAI as a native Windows app with WebView2, a tray, and a local server."""

from __future__ import annotations

import argparse
import ctypes as ct
import logging
import os
import runpy
import subprocess
import sys
import time
from concurrent.futures import Future
from contextlib import contextmanager
from ctypes import wintypes as wt
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import psutil

    from native_window import NativeWindow

_LOG = logging.getLogger("superai.desktop")
_MAX_FAST_RECOVERIES = 2
_RECOVERY_RESET_SECONDS = 300
_BOOT_STARTED = time.monotonic()


def _prioritize_installation(root: Path) -> None:
    """Give the fixed installation directory precedence over frozen modules."""
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise OSError("The SuperAI installation must be a direct local directory.")
    directory = os.path.normcase(str(root))
    sys.path[:] = [str(root), *(entry for entry in sys.path if os.path.normcase(os.path.abspath(entry)) != directory)]


def _boot() -> int:
    if getattr(sys, "frozen", False):
        root = Path(r"C:\SuperAI")
        _prioritize_installation(root)
        entry = root / "desktop_app.py"
        if entry.is_file() and entry.resolve() == entry:
            return runpy.run_path(str(entry))["main"]()
        raise OSError("SuperAI's desktop source is missing from C:\\SuperAI.")
    _prioritize_installation(Path(__file__).resolve().parent)
    return main()


@contextmanager
def _windowed_logging():
    from local_state import STATE_DIR

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    stdout, stderr = sys.stdout, sys.stderr
    with open(os.devnull, "w", encoding="utf-8") as sink:
        sys.stdout, sys.stderr = stdout or sink, stderr or sink
        output = RotatingFileHandler(STATE_DIR / "native-desktop.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8")
        logging.basicConfig(level=logging.INFO, handlers=[output], format="%(asctime)s %(levelname)s %(name)s %(message)s")
        try:
            yield
        finally:
            sys.stdout, sys.stderr = stdout, stderr


def _message(text: str) -> None:
    notice = ct.WinDLL("user32", use_last_error=True).MessageBoxW
    notice.argtypes = (wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT)
    notice.restype = ct.c_int
    notice(None, text, "SuperAI", 0x00000010)


def _owned_children() -> list[psutil.Process]:
    import psutil

    try:
        return psutil.Process().children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []


def _stop_owned_children(children: list[psutil.Process]) -> None:
    """Clean up verified descendants after normal shutdown has run."""
    import psutil

    for child in reversed(children):
        try:
            child.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    _, alive = psutil.wait_procs(children, timeout=2)
    for child in alive:
        try:
            child.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    psutil.wait_procs(alive, timeout=2)


def _relaunch_arguments(attempt: int = 0) -> list[str]:
    from local_state import FROZEN, NATIVE_ENTRY

    command = [sys.executable]
    if not FROZEN:
        command.extend(["-E", "-s", "-X", "utf8", str(NATIVE_ENTRY)])
    if attempt:
        return [*command, "--recovery-attempt", str(attempt)]
    return [*command, "--source-restart"]


def _start_replacement(attempt: int = 0) -> None:
    from local_state import FROZEN, PROJECT_DIR

    environment = dict(os.environ)
    if FROZEN:
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    subprocess.Popen(
        _relaunch_arguments(attempt), cwd=PROJECT_DIR, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
    )


class Desktop:
    def __init__(self, recovery_attempt: int) -> None:
        from launcher import _build_identity
        from native_backend import NativeBackend

        self._attempt = recovery_attempt
        self._started = time.monotonic()
        self._stopping = Event()
        self._state_lock = Lock()
        self._window: NativeWindow | None = None
        self._replacement_url: str | None = None
        self._restart_requested = Event()
        self._running_build = _build_identity()
        self.backend = NativeBackend(
            build=self._running_build,
            on_restarted=self._reconnect,
            on_external_stop=self._request_quit,
            on_unrecoverable=self._recover_process,
        )

    def _reconnect(self, url: str) -> None:
        with self._state_lock:
            window = self._window
            if window is None:
                self._replacement_url = url
        if window is not None and not self._stopping.is_set():
            window.reload(url)

    def _window_ready(self, window: NativeWindow) -> None:
        import psutil

        with self._state_lock:
            self._window = window
            replacement = self._replacement_url
            self._replacement_url = None
        if self._stopping.is_set():
            window.quit()
        elif replacement is not None:
            window.reload(replacement)
        _LOG.info("Authenticated native window ready in %.2f s (desktop RSS %.1f MiB).",
                  time.monotonic() - _BOOT_STARTED, psutil.Process().memory_info().rss / 1_048_576)

    def _request_quit(self) -> None:
        self._stopping.set()
        with self._state_lock:
            window = self._window
        if window is not None:
            window.quit()

    def _recover_process(self) -> None:
        with self._state_lock:
            if self._stopping.is_set():
                return
            self._stopping.set()
        attempt = self._attempt if time.monotonic() - self._started < _RECOVERY_RESET_SECONDS else 0
        if attempt >= _MAX_FAST_RECOVERIES:
            _LOG.error("SuperAI exhausted its fast restart budget.")
            self._request_quit()
            return
        existing_children = _owned_children()
        try:
            _start_replacement(attempt + 1)
        except OSError:
            _LOG.exception("The stalled SuperAI process could not start its replacement.")
            self._request_quit()
            return
        _LOG.warning("SuperAI is replacing an unresponsive process.")
        _stop_owned_children(existing_children)
        # A stuck Python worker cannot be safely killed and reused in the same process.
        os._exit(1)

    def _show_on_signal(self, handle: int) -> None:
        from native_instance import activation_requested

        pending = False
        while not self._stopping.is_set():
            pending = activation_requested(handle, 200) or pending
            with self._state_lock:
                window = self._window
            if pending and window is not None:
                pending = False
                try:
                    window.show()
                except (OSError, RuntimeError):
                    _LOG.warning("SuperAI could not restore its window.")

    def _toggle_phone(self) -> str:
        from remote_phone import PhoneAccessError

        app = self.backend.application
        if app is None or self._stopping.is_set():
            return "The local server is restarting. Try again when SuperAI is ready."
        phone = app.state.remote_phone
        try:
            before = phone.status()
            if not before["enabled"] and not before["configured"]:
                return "Set a phone PIN or password in SuperAI Settings first."
            enabled = not before["enabled"]
            phone.change(enabled=enabled, password=None, revoke=app.state.session_auth.revoke_phone)
            return "Private Tailscale phone access is on." if enabled else "Phone access is off."
        except PhoneAccessError as exc:
            return str(exc)

    def _backup_vault(self) -> str:
        from local_state import STATE_DIR
        from vault_backup import VaultBackupError, create_vault_backup

        if self._stopping.is_set():
            return "SuperAI is shutting down."
        try:
            report = create_vault_backup(STATE_DIR)
        except VaultBackupError as exc:
            return str(exc)
        return f"Saved {report['filename']} to {report['directory']}."

    def _restart_updated_source(self) -> str:
        from launcher import _build_identity
        from local_state import PROJECT_DIR

        if _build_identity() == self._running_build:
            return "SuperAI is already running the installed source."
        app = self.backend.application
        if app is None or self._stopping.is_set():
            return "Wait for the local SuperAI server to become ready."
        state = app.state
        studio_job = state.studio.active
        if (state.generation.locked() or state.pulling.locked() or state.activities.active
                or state.studio.upload_lock.locked() or (studio_job is not None and not studio_job.done())):
            return "Let the current chat, download, or workspace task finish, then restart SuperAI."
        for source in sorted(PROJECT_DIR.glob("*.py")):
            if source.name.startswith("test_") or source.resolve() != source:
                continue
            try:
                compile(source.read_bytes(), str(source), "exec", dont_inherit=True)
            except SyntaxError:
                return f"Fix the Python syntax in {source.name} before restarting SuperAI."
        self._restart_requested.set()
        self._request_quit()
        return ""

    def run(self, activation_handle: int) -> None:
        from launcher import _prepare_port, launcher_lock, locate_ollama, start_ollama
        from local_state import PROJECT_DIR, STATE_DIR
        from quick_bar import close_stale_desktop

        def start_local_models() -> None:
            executable = locate_ollama()
            if executable is not None and not self._stopping.is_set():
                try:
                    start_ollama(executable)
                except (OSError, RuntimeError):
                    _LOG.warning("The local Ollama service could not start. SuperAI will use its available providers.")

        startup: Future[str] = Future()
        model_service = Thread(target=start_local_models, name="superai-ollama-service", daemon=True)

        def start_backend() -> None:
            if not startup.set_running_or_notify_cancel():
                return
            try:
                with launcher_lock("Launch", 30_000) as acquired:
                    if not acquired:
                        raise RuntimeError("Another SuperAI launcher is still preparing the app.")
                    if self._stopping.is_set():
                        raise RuntimeError("SuperAI is shutting down.")
                    _prepare_port(self._running_build, stop=True)
                    close_stale_desktop(STATE_DIR)
                    if self._stopping.is_set():
                        raise RuntimeError("SuperAI is shutting down.")
                    model_service.start()
                    auth_url = self.backend.start()
                _LOG.info("Native loopback server ready in %.2f s.", time.monotonic() - _BOOT_STARTED)
            except Exception as exc:  # noqa: BLE001 - transfer backend startup errors out of the worker
                startup.set_exception(exc)
            else:
                startup.set_result(auth_url)

        bootstrap = Thread(target=start_backend, name="superai-native-bootstrap", daemon=True)
        watcher = Thread(target=self._show_on_signal, args=(activation_handle,), name="superai-native-activation", daemon=True)
        try:
            bootstrap.start()
            watcher.start()
            from native_window import run_native_window

            run_native_window(
                self.backend.base_url, startup, icon_path=PROJECT_DIR / "SuperAI.ico",
                profile_dir=STATE_DIR / "runtime" / "webview2", on_ready=self._window_ready,
                toggle_phone=self._toggle_phone, backup_vault=self._backup_vault,
                restart_updated=self._restart_updated_source, on_quit=self._stopping.set,
            )
        finally:
            self._stopping.set()
            startup.cancel()
            if watcher.ident is not None:
                watcher.join(1)
            stopped = self.backend.stop()
            if bootstrap.ident is not None:
                bootstrap.join(1)
            if model_service.ident is not None:
                model_service.join(1)
            _stop_owned_children(_owned_children())
            if not stopped:
                _LOG.error("The native backend did not join during desktop shutdown.")
                os._exit(1)
        if self._restart_requested.is_set():
            _LOG.info("Restarting SuperAI to load the updated local installation.")
            _start_replacement()


def main() -> int:
    from launcher import launcher_lock
    from native_instance import activation_event, signal_existing_native

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recovery-attempt", type=int, choices=range(_MAX_FAST_RECOVERIES + 1), default=0,
                        help=argparse.SUPPRESS)
    parser.add_argument("--source-restart", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("The native SuperAI app requires Windows.")
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    with _windowed_logging():
        try:
            with launcher_lock("NativeShell", 12_000 if args.recovery_attempt or args.source_restart else 0) as acquired:
                if not acquired:
                    for _ in range(20):
                        if signal_existing_native():
                            return 0
                        time.sleep(0.1)
                    _LOG.warning("SuperAI already owns the native shell but did not accept activation.")
                    return 1
                with activation_event() as handle:
                    Desktop(args.recovery_attempt).run(handle)
            return 0
        except (ImportError, OSError, RuntimeError, subprocess.SubprocessError):
            _LOG.exception("SuperAI could not start the native desktop.")
            _message("SuperAI could not start its native window. See native-desktop.log in the SuperAI folder.")
            return 1


if __name__ == "__main__":
    try:
        raise SystemExit(_boot())
    except (ImportError, OSError, SyntaxError):
        _message("SuperAI could not load its desktop source. Check the local C:\\SuperAI installation.")
        raise SystemExit(1) from None
