"""Provision and launch SuperAI and its Ollama backend on Windows."""

import argparse
from contextlib import contextmanager
import ctypes
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile

from local_state import APP_URL, PROJECT_DIR, STATE_DIR, VOICE_MODEL, VOICE_MODEL_NAME
from model_download import DEFAULT_MODEL, model_progress, stage_default_blob
from session_auth import TOKEN_ENV, authorize_launch, new_launch_token

OLLAMA_URL = "http://127.0.0.1:11434"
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
                          cwd=PROJECT_DIR, stdout=output, stderr=output).returncode == 0


def _dependencies_work():
    if not _pip("check"):
        return False
    imports = (
        "import bs4, comtypes, cryptography, ddgs, defusedxml, docx, fastapi, httpx, icalendar, "
        "json_repair, openpyxl, pypdf, python_multipart, recurring_ical_events, uvicorn, vosk"
    )
    return subprocess.run([sys.executable, "-c", imports], cwd=PROJECT_DIR).returncode == 0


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
    standalone = STATE_DIR / "ollama-runtime" / "ollama.exe"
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
    if any(item.get("size", 0) > 0 and not item.get("remote_host") and "cloud" not in item.get("name", "").lower() for item in installed):
        return
    print(f"Downloading {DEFAULT_MODEL} (about 4.7 GB, one time)…", flush=True)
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


def start_server(launch_token):
    health = get_json(APP_URL + "/health")
    if _secure_server(health):
        return
    if health.get("app") == "SuperAI":
        raise RuntimeError("An older SuperAI server is still running. Restart that server before signing in.")
    if occupied(8000):
        raise RuntimeError("Port 8000 is occupied by another service.")
    environment = {**os.environ, TOKEN_ENV: launch_token}
    process = start_background([sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "8000",
                                "--no-proxy-headers", "--no-access-log"], "server.log", environment)
    if not _secure_server(wait_for(APP_URL + "/health", "app", process)):
        raise RuntimeError("The SuperAI server failed to start. See server.log in the SuperAI data directory.")


def _browser_handoff(launch_token):
    marker = authorize_launch(STATE_DIR, launch_token)
    handoff = marker.with_suffix(".html")
    # The browser loads a short-lived private file rather than receiving a
    # credential in its process arguments or on a reusable desktop shortcut.
    destination = json.dumps(f"{APP_URL}/auth?token={launch_token}")
    page = (
        '<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
        '<title>Opening SuperAI</title><script>location.replace(' + destination + ')</script>'
    )
    try:
        with handoff.open("x", encoding="utf-8") as stream:
            stream.write(page)
    except OSError:
        marker.unlink(missing_ok=True)
        raise
    return marker, handoff


def _open_browser(url):
    roots = [Path(os.environ[path]) for path in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if path in os.environ]
    for relative in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
        for root in roots:
            browser = root / relative
            if browser.is_file():
                try:
                    subprocess.Popen([str(browser), f"--app={url}", f"--user-data-dir={STATE_DIR / 'browser-profile'}",
                                      "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-extensions",
                                      "--disable-background-networking"], close_fds=True)
                    return
                except OSError:
                    continue
    if not webbrowser.open(url):
        raise RuntimeError("SuperAI could not open the browser window.")


def open_window(launch_token):
    marker, handoff = _browser_handoff(launch_token)
    try:
        _open_browser(handoff.as_uri())
        deadline = time.monotonic() + 20
        while marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        if marker.exists():
            raise RuntimeError("The SuperAI window did not complete the sign-in handshake. Reopen the desktop shortcut.")
    finally:
        marker.unlink(missing_ok=True)
        try:
            handoff.unlink(missing_ok=True)
        except OSError:
            pass


def create_desktop_shortcut():
    from desktop_shortcut import install_shortcut

    return install_shortcut()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="start services without opening a window")
    parser.add_argument("--skip-model-download", action="store_true", help="start with the models already available")
    parser.add_argument("--skip-voice-download", action="store_true", help="start without downloading the speech model")
    parser.add_argument("--ui-only", action="store_true", help="start the UI using existing dependency and Ollama installations")
    parser.add_argument("--resume-model-ranges", action="store_true", help="resume the default model in small ranges")
    parser.add_argument("--repair", action="store_true", help="check and repair the virtual environment and local services")
    parser.add_argument("--shortcut-only", action="store_true", help="set up the desktop shortcut without starting services")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This launcher is for Windows 11.")
    if args.repair and args.ui_only:
        parser.error("Repair prepares dependencies. Remove --ui-only to run it.")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    launch_token = new_launch_token()
    with launcher_lock("Launch", 30_000) as acquired:
        if not acquired:
            if args.shortcut_only or args.repair or not _secure_server(get_json(APP_URL + "/health")):
                raise RuntimeError("Another SuperAI launcher is still preparing the local server.")
            if not args.no_browser:
                open_window(launch_token)
            return
        if args.shortcut_only:
            print(f"SuperAI shortcut created at {create_desktop_shortcut()}", flush=True)
            return
        if not args.ui_only:
            provision_packages(repair=args.repair)
        try:
            create_desktop_shortcut()
        except (OSError, ImportError, RuntimeError) as exc:
            print(f"Desktop shortcut setup could not finish. {exc}", flush=True)
        start_server(launch_token)
        if not args.no_browser:
            open_window(launch_token)
        print(f"SuperAI is running at {APP_URL}", flush=True)
    if not args.ui_only:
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
