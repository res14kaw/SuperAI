"""Provision and launch SuperAI and its Ollama backend on Windows."""

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

from local_state import (
    APP_URL,
    DEFAULT_MODEL,
    LEGACY_STATE_DIR,
    NATIVE_EXECUTABLE,
    PROJECT_DIR,
    STANDALONE_INSTALL,
    STATE_DIR,
    VOICE_MODEL,
    VOICE_MODEL_NAME,
    python_installation,
)
from model_download import model_progress, stage_default_blob
from native_instance import signal_existing_native
from quick_bar import (
    bind_desktop,
    browser_executables,
    close_stale_desktop,
    configure_alt_space,
    foreground_desktop,
    is_running,
)
from session_auth import TOKEN_ENV, authorize_launch, new_launch_token
from windows_backend import (
    listeners,
    remove_identity,
    shutdown_event,
    verified_backend,
    wait,
    write_identity,
)

OLLAMA_URL = "http://127.0.0.1:11434"
APP_PORT = 8000
VOICE_URL = f"https://alphacephei.com/vosk/models/{VOICE_MODEL_NAME}.zip"
VOICE_SHA256 = "30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498"
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get_json(url, timeout=2):
    try:
        with _DIRECT.open(url, timeout=timeout) as response:
            return json.load(response)
    except (OSError, ValueError):
        return {}


def occupied(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def wait_for(url, key, process=None, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = get_json(url)
        if key in data:
            return data
        if process is not None and process.poll() is not None:
            break
        time.sleep(0.4)
    return {}


def start_background(arguments, log_name, env=None):
    with (STATE_DIR / log_name).open("ab", buffering=0) as log:
        return subprocess.Popen(arguments, cwd=PROJECT_DIR, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, env=env, creationflags=subprocess.CREATE_NO_WINDOW)


@contextmanager
def launcher_lock(name, wait_milliseconds):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel.ReleaseMutex.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.CreateMutexW(None, False, f"Local\\SuperAI-{name}-v2")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    wait = kernel.WaitForSingleObject(handle, wait_milliseconds)
    acquired = wait in {0, 128}
    try:
        if not acquired and wait != 258:
            raise ctypes.WinError(ctypes.get_last_error())
        yield acquired
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def _pip(*args, quiet=False):
    output = subprocess.DEVNULL if quiet else None
    return subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", *args],
                          cwd=PROJECT_DIR, stdout=output, stderr=output, check=False).returncode == 0


def _dependencies_work():
    if not _pip("check"):
        return False
    imports = (
        "import bs4, comtypes, cryptography, ddgs, defusedxml, docx, fastapi, httpx, icalendar, "
        "json_repair, openpyxl, PIL.ImageGrab, playwright.sync_api, psutil, pypdf, python_multipart, "
        "recurring_ical_events, uvicorn, vosk, edge_tts, imageio_ffmpeg, tzdata"
    )
    return subprocess.run([sys.executable, "-c", imports], cwd=PROJECT_DIR, check=False).returncode == 0


def _cache_wheels(requirements, wheelhouse):
    with tempfile.TemporaryDirectory(prefix="package-wheels-", dir=wheelhouse) as staging:
        if not _pip("wheel", "--retries", "2", "--timeout", "20", "--find-links", str(wheelhouse),
                    "--wheel-dir", staging, "-r", str(requirements)):
            return False
        for wheel in Path(staging).glob("*.whl"):
            wheel.replace(wheelhouse / wheel.name)
    return True


def provision_packages(*, repair=False):
    requirements = PROJECT_DIR / "requirements.txt"
    fingerprint = hashlib.sha256(requirements.read_bytes()).hexdigest()
    marker = Path(sys.prefix) / ".superai-requirements"
    if not repair and marker.exists() and marker.read_text(encoding="utf-8").strip() == fingerprint:
        return
    print("Checking Python dependencies…" if repair else "Preparing Python dependencies…", flush=True)
    if not _pip("--version", quiet=True):
        subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"], cwd=PROJECT_DIR, check=True)
    wheelhouse = STATE_DIR / "package-wheels"
    wheelhouse.mkdir(parents=True, exist_ok=True)
    offline = ["--no-index", "--find-links", str(wheelhouse), "-r", str(requirements)]
    installed = _pip("install", *offline, quiet=True)
    if installed and _dependencies_work():
        marker.write_text(fingerprint, encoding="utf-8")
        return

    # Try to repair broken imports from wheels already available offline.
    if installed and repair and _pip("install", "--force-reinstall", *offline, quiet=True) and _dependencies_work():
        marker.write_text(fingerprint, encoding="utf-8")
        return

    # Resolve the full set before modifying the installed environment. Wheels
    # saved here make subsequent retries independent of package-index access.
    refreshed = _cache_wheels(requirements, wheelhouse)
    if not refreshed:
        print("Package download was interrupted. Retrying with any locally cached wheels…", flush=True)
    reinstall = ["--force-reinstall"] if installed and repair else []
    if not _pip("install", *reinstall, *offline) or not _dependencies_work():
        raise RuntimeError("Python dependency verification failed. Run repair_superai.bat to retry using cached packages.")
    marker.write_text(fingerprint, encoding="utf-8")


def locate_ollama():
    local = Path(os.environ["LOCALAPPDATA"])
    installed = local / "Programs" / "Ollama" / "ollama.exe"
    if installed.is_file():
        return str(installed)
    for state_dir in dict.fromkeys((STATE_DIR, LEGACY_STATE_DIR)):
        standalone = state_dir / "ollama-runtime" / "ollama.exe"
        if standalone.is_file():
            return str(standalone)
    return shutil.which("ollama")


def provision_ollama():
    ollama = locate_ollama()
    if ollama:
        return ollama
    winget = shutil.which("winget")
    if not winget:
        raise RuntimeError("Windows Package Manager (winget) is required to install Ollama.")
    print("Installing Ollama with Windows Package Manager…", flush=True)
    subprocess.run([winget, "install", "-e", "--id", "Ollama.Ollama", "--accept-package-agreements",
                    "--accept-source-agreements", "--disable-interactivity"], check=True)
    ollama = locate_ollama()
    if not ollama:
        raise RuntimeError("Winget finished, but the Ollama executable could not be found.")
    return ollama


def start_ollama(executable):
    if get_json(OLLAMA_URL + "/api/version").get("version"):
        return
    if occupied(11434):
        raise RuntimeError("Port 11434 is occupied by another service.")
    environment = {**os.environ, "OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1",
                   "OLLAMA_CONTEXT_LENGTH": "8192", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1",
                   "OLLAMA_VULKAN": os.environ.get("OLLAMA_VULKAN", "1"),
                   "OLLAMA_IGPU_ENABLE": os.environ.get("OLLAMA_IGPU_ENABLE", "1"), "OLLAMA_FLASH_ATTENTION": "1",
                   "OLLAMA_KV_CACHE_TYPE": "f16", "OLLAMA_ORIGINS": APP_URL}
    process = start_background([executable, "serve"], "ollama.log", environment)
    if not wait_for(OLLAMA_URL + "/api/version", "version", process, timeout=45):
        raise RuntimeError("Ollama failed to start. See ollama.log in the SuperAI data directory.")


def pull_with_ollama():
    request = urllib.request.Request(OLLAMA_URL + "/api/pull",
                                     data=json.dumps({"model": DEFAULT_MODEL, "stream": True}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    last_report = 0
    with _DIRECT.open(request, timeout=180) as response:
        for line in response:
            item = json.loads(line)
            if item.get("error"):
                raise RuntimeError("The Ollama registry transfer was interrupted.")
            if item.get("status") == "success":
                model_progress("complete")
                print(f"{DEFAULT_MODEL} is installed.", flush=True)
                return
            if item.get("total", 0) > 1_000_000 and time.monotonic() - last_report >= 15:
                done = item.get("completed", 0)
                total = item["total"]
                print(f"{DEFAULT_MODEL}: {done / 1e6:,.1f} of {total / 1e6:,.1f} MB", flush=True)
                model_progress("downloading", done, total)
                last_report = time.monotonic()
    raise RuntimeError("Ollama closed the download stream.")


def pull_default(resumable=False):
    installed = get_json(OLLAMA_URL + "/api/tags").get("models", [])
    if any(item.get("name") == DEFAULT_MODEL and item.get("size", 0) > 0 and not item.get("remote_host")
           for item in installed):
        return
    print(f"Downloading {DEFAULT_MODEL} (about 2.0 GB, one time)…", flush=True)
    if not resumable and not any((STATE_DIR / "downloads").glob("sha256-*")):
        try:
            pull_with_ollama()
            return
        except (OSError, ValueError, RuntimeError):
            print("The native transfer was interrupted. Switching to smaller resumable ranges.", flush=True)
    stage_default_blob()
    for attempt in range(3):
        try:
            pull_with_ollama()
            return
        except (OSError, ValueError, RuntimeError):
            if attempt < 2:
                time.sleep(10 * (attempt + 1))
    raise RuntimeError("The model data was saved. Relaunch SuperAI to finish registering it with Ollama.")


def unpack_voice(asset):
    with asset.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != VOICE_SHA256:
            raise ValueError("The offline speech archive did not match its expected SHA-256.")
    voice_dir = VOICE_MODEL.parent
    voice_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="extract-", dir=voice_dir) as staging, zipfile.ZipFile(asset) as archive:
        target = Path(staging)
        if sum(item.file_size for item in archive.infolist()) > 130_000_000:
            raise ValueError("Downloaded speech archive exceeded the expected size.")
        for item in archive.infolist():
            path = (target / item.filename).resolve()
            if not path.is_relative_to(target) or path.relative_to(target).parts[0] != VOICE_MODEL_NAME:
                raise ValueError("Unexpected path in the speech archive.")
        archive.extractall(target)
        extracted = target / VOICE_MODEL_NAME
        if not (extracted / "am" / "final.mdl").is_file() or not (extracted / "conf" / "model.conf").is_file():
            raise ValueError("The downloaded speech model is incomplete.")
        extracted.rename(VOICE_MODEL)


def provision_voice():
    from whisper_mic import WhisperUnavailable, provision_whisper

    try:
        if provision_whisper():
            print("Offline Whisper dictation is ready.", flush=True)
    except (OSError, WhisperUnavailable):
        print("Whisper setup could not finish. The installed dictation fallback is still available.", flush=True)
    if VOICE_MODEL.is_dir():
        return
    print("Preparing offline English dictation…", flush=True)
    asset = STATE_DIR / "voice-setup.zip"
    try:
        curl = shutil.which("curl.exe")
        if not curl:
            raise RuntimeError("curl.exe is unavailable.")
        subprocess.run([curl, "-fLsS", "--retry", "1", "--connect-timeout", "15", "--max-time", "600",
                        "--continue-at", "-", "--output", str(asset), VOICE_URL], check=True)
        unpack_voice(asset)
        asset.unlink()
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError, RuntimeError):
        print("Offline dictation could not be installed. Relaunch SuperAI to retry.", flush=True)


def _secure_server(health):
    return health.get("app") == "SuperAI" and health.get("session_auth") is True


def _build_identity():
    digest = hashlib.sha256()
    config = ["requirements.txt", "mcp_servers.json"]
    for path in sorted(PROJECT_DIR.glob("*.py")) + [PROJECT_DIR / name for name in config if (PROJECT_DIR / name).is_file()]:
        if not path.name.startswith("test_"):
            digest.update(path.name.encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _backend():
    images = {Path(sys.executable).resolve(), Path(getattr(sys, "_base_executable", sys.executable)).resolve(),
              NATIVE_EXECUTABLE.resolve(), (PROJECT_DIR / ".venv" / "Scripts" / "pythonw.exe").resolve(),
              (PROJECT_DIR / ".venv" / "Scripts" / "python.exe").resolve()}
    try:
        runtime = python_installation()
    except OSError:
        pass
    else:
        images.update((runtime / name).resolve() for name in ("python.exe", "pythonw.exe"))
    return verified_backend(STATE_DIR, PROJECT_DIR, APP_PORT, images)


def _prepare_port(build, *, debug=False, stop=False):
    if not listeners(APP_PORT):
        return False
    with _backend() as backend:
        healthy = _secure_server(get_json(APP_URL + "/health"))
        if not healthy:
            time.sleep(0.25)
            healthy = _secure_server(get_json(APP_URL + "/health"))
        if not debug and not stop and healthy and backend.identity.build == build:
            return True
        if backend.identity.debug and (not stop or not healthy):
            raise RuntimeError("Stop the active VS Code debug session to release port 8000.")
        if backend.request_exit(7000):
            return False
        if healthy or _secure_server(get_json(APP_URL + "/health")):
            raise RuntimeError("The existing SuperAI backend is still running. Wait for its current work to finish.")
        print("Recovering the verified, unresponsive SuperAI backend…", flush=True)
        if not backend.terminate_stale():
            raise RuntimeError("Windows could not release the stale SuperAI backend.")
    return False


@contextmanager
def _reserve_backend(build, *, debug=False):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, shutdown_event() as (event_name, event_handle):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", APP_PORT))
        listener.listen()
        identity = write_identity(STATE_DIR, PROJECT_DIR, build, event_name, debug)
        try:
            yield listener, event_handle
        finally:
            remove_identity(STATE_DIR, identity)


def _serve_backend(listener, event_handle, launch_token, *, show_browser=False):
    import uvicorn

    os.environ[TOKEN_ENV] = launch_token
    config = uvicorn.Config("app:app", host="127.0.0.1", port=APP_PORT, proxy_headers=False, access_log=False,
                            timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    done = threading.Event()

    def request_exit():
        while not done.is_set():
            if wait(event_handle, 200):
                server.should_exit = True
                return

    def launch_browser():
        while not done.wait(0.25):
            if server.started and _secure_server(get_json(APP_URL + "/health")):
                try:
                    open_window(launch_token)
                    print(f"SuperAI is running at {APP_URL}", flush=True)
                except (OSError, RuntimeError) as exc:
                    print(str(exc), file=sys.stderr)
                return

    shutdown = threading.Thread(target=request_exit, name="superai-shutdown", daemon=True)
    shutdown.start()
    if show_browser:
        threading.Thread(target=launch_browser, name="superai-desktop", daemon=True).start()
    try:
        server.run(sockets=[listener])
    finally:
        done.set()
        shutdown.join(timeout=1)
        os.environ.pop(TOKEN_ENV, None)


def start_server(launch_token, build=None):
    if _prepare_port(build or _build_identity()):
        return
    environment = {**os.environ, TOKEN_ENV: launch_token}
    process = start_background([sys.executable, str(PROJECT_DIR / "launcher.py"), "--server-worker"],
                               "server.log", environment)
    if not _secure_server(wait_for(APP_URL + "/health", "app", process)):
        raise RuntimeError("The SuperAI server failed to start. See server.log in the SuperAI data directory.")
    with _backend():
        return


def _browser_handoff(launch_token):
    marker = authorize_launch(STATE_DIR, launch_token)
    handoff = marker.with_suffix(".html")
    # The browser loads a short-lived private file rather than receiving a
    # credential in its process arguments or on a reusable desktop shortcut.
    destination = json.dumps(f"{APP_URL}/auth?token={launch_token}")
    page = (
        '<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
        '<title>Opening SuperAI</title><script>location.replace(' + destination + ")</script>"
    )
    try:
        with handoff.open("x", encoding="utf-8") as stream:
            stream.write(page)
    except OSError:
        marker.unlink(missing_ok=True)
        raise
    return marker, handoff


def _open_browser(url, *, app_only=False):
    for browser in browser_executables():
        if STANDALONE_INSTALL and browser.name.casefold() != "msedge.exe":
            continue
        try:
            subprocess.Popen([str(browser), f"--app={url}", f"--user-data-dir={STATE_DIR / 'browser-profile'}",
                              "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-extensions",
                              "--disable-background-networking", "--disable-background-mode"], close_fds=True)
            return True
        except OSError:
            continue
    if app_only or STANDALONE_INSTALL:
        raise RuntimeError("SuperAI could not open its dedicated desktop window in Microsoft Edge.")
    if not webbrowser.open(url):
        raise RuntimeError("SuperAI could not open the browser window.")
    return False


def open_window(launch_token, *, app_only=False):
    with launcher_lock("Desktop", 25_000) as acquired:
        if not acquired:
            raise RuntimeError("Another SuperAI desktop launch is still in progress.")
        with _backend() as backend:
            server = backend.identity.pid, backend.identity.creation_time
        if foreground_desktop(STATE_DIR, server=server):
            return
        close_stale_desktop(STATE_DIR)
        marker, handoff = _browser_handoff(launch_token)
        try:
            dedicated = _open_browser(handoff.as_uri(), app_only=app_only)
            deadline = time.monotonic() + 20
            while marker.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            if marker.exists():
                raise RuntimeError("The SuperAI window did not complete the sign-in handshake. Reopen the desktop shortcut.")
            if dedicated and not bind_desktop(STATE_DIR, server):
                print("The SuperAI window opened, but Windows did not confirm its quick-launch identity.", flush=True)
        finally:
            marker.unlink(missing_ok=True)
            try:
                handoff.unlink(missing_ok=True)
            except OSError:
                pass


def _start_quick_bar():
    if not is_running(STATE_DIR):
        try:
            start_background([sys.executable, str(PROJECT_DIR / "quick_bar.py")], "quick-bar.log")
        except OSError as exc:
            print(f"Quick-launch setup could not finish. {exc}", flush=True)


def activate_desktop():
    """Handle a keypress without running package installation or opening a second app window."""
    if signal_existing_native():
        return
    with launcher_lock("Launch", 0) as acquired:
        if not acquired:
            return
        token = new_launch_token()
        if not listeners(APP_PORT):
            start_server(token)
        open_window(token, app_only=True)


def _foreground_existing(build):
    try:
        with _backend() as backend:
            return (backend.identity.build == build and _secure_server(get_json(APP_URL + "/health", timeout=1))
                    and foreground_desktop(STATE_DIR, server=(backend.identity.pid, backend.identity.creation_time)))
    except (OSError, RuntimeError):
        return False


def create_desktop_shortcut():
    from desktop_shortcut import install_shortcut

    return install_shortcut()


def _configure_launch(args, launch_token, resources):
    with launcher_lock("Launch", 30_000) as acquired:
        if not acquired:
            if args.shortcut_only or args.repair or args.debug_desktop or args.stop_server:
                raise RuntimeError("Another SuperAI launcher is still preparing the local server.")
            if not args.no_browser and not _foreground_existing(_build_identity()):
                raise RuntimeError("Another SuperAI launcher is still opening the desktop.")
            return None, False
        if args.shortcut_only:
            print(f"SuperAI shortcut created at {create_desktop_shortcut()}", flush=True)
            return None, False
        build = _build_identity()
        if args.stop_server:
            _prepare_port(build, stop=True)
            print("The SuperAI backend is stopped.", flush=True)
            return None, False
        if not args.no_browser and not args.debug_desktop:
            if not args.repair and not args.resume_model_ranges and signal_existing_native():
                print("SuperAI is running in its native window.", flush=True)
                return None, False
            if args.alt_space is not None:
                configure_alt_space(STATE_DIR, args.alt_space)
            _start_quick_bar()
            if not args.repair and not args.resume_model_ranges and _foreground_existing(build):
                print(f"SuperAI is running at {APP_URL}", flush=True)
                return None, False
        if not args.ui_only:
            provision_packages(repair=args.repair)
        try:
            create_desktop_shortcut()
        except (OSError, ImportError, RuntimeError) as exc:
            print(f"Desktop shortcut setup could not finish. {exc}", flush=True)
        if args.debug_desktop:
            _prepare_port(build, debug=True)
            return resources.enter_context(_reserve_backend(build, debug=True)), False
        start_server(launch_token, build)
        if not args.no_browser:
            open_window(launch_token)
        print(f"SuperAI is running at {APP_URL}", flush=True)
        return None, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="start services without opening a window")
    parser.add_argument("--skip-model-download", action="store_true", help="start with the models already available")
    parser.add_argument("--skip-voice-download", action="store_true", help="start without downloading the speech model")
    parser.add_argument("--ui-only", action="store_true", help="start the UI using existing dependency and Ollama installations")
    parser.add_argument("--resume-model-ranges", action="store_true", help="resume the default model in small ranges")
    parser.add_argument("--repair", action="store_true", help="check and repair the virtual environment and local services")
    parser.add_argument("--shortcut-only", action="store_true", help="set up the desktop shortcut without starting services")
    parser.add_argument("--debug-desktop", action="store_true", help="serve the authenticated desktop in the debugger process")
    parser.add_argument("--stop-server", action="store_true", help="stop a verified SuperAI backend")
    parser.add_argument("--alt-space", action=argparse.BooleanOptionalAction, default=None,
                        help="also let Alt+Space activate the dedicated SuperAI window")
    parser.add_argument("--server-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This launcher is for Windows 11.")
    if args.repair and args.ui_only:
        parser.error("Repair prepares dependencies. Remove --ui-only to run it.")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if args.server_worker:
        launch_token = os.environ.get(TOKEN_ENV)
        if not launch_token:
            parser.error("Start the backend through the SuperAI launcher.")
        with _reserve_backend(_build_identity()) as (listener, event):
            _serve_backend(listener, event, launch_token)
        return
    launch_token = new_launch_token()
    with ExitStack() as resources:
        debug_server, launched = _configure_launch(args, launch_token, resources)
        if debug_server:
            executable = locate_ollama()
            if executable:
                start_ollama(executable)
            listener, event = debug_server
            _serve_backend(listener, event, launch_token, show_browser=not args.no_browser)
            return
    if launched and not args.ui_only:
        with launcher_lock("Setup", 0) as acquired:
            if not acquired:
                return
            with ThreadPoolExecutor(max_workers=1) as setup:
                voice_setup = setup.submit(provision_voice) if not args.skip_voice_download else None
                try:
                    executable = provision_ollama()
                    start_ollama(executable)
                    if not args.skip_model_download:
                        pull_default(resumable=args.resume_model_ranges)
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    if args.repair:
                        raise
                    print(f"Ollama setup could not finish: {exc}", flush=True)
                if voice_setup:
                    voice_setup.result()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
