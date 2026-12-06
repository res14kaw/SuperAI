"""WebView2 window and Windows system tray for the authenticated desktop app."""
from __future__ import annotations

import ctypes
import ipaddress
import logging
import os
import webbrowser
from collections.abc import Callable
from concurrent.futures import Future
from ctypes import wintypes
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any
from urllib.parse import SplitResult, parse_qs, urlsplit

import pystray
import webview
from PIL import Image
from pystray._base import Icon as TrayIcon

_LOG = logging.getLogger("superai.desktop")
_BACKGROUND = "#101419"
_STARTUP_TIMEOUT = 30
_WINDOW_X, _WINDOW_Y, _WINDOW_WIDTH, _WINDOW_HEIGHT = 80, 60, 1360, 860
_SPI_GETWORKAREA = 0x0030
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
TrayAction = Callable[[], str | None]


class NativeWindowError(RuntimeError):
    """The Windows window or tray failed to start."""


def _split_url(url: str) -> SplitResult | None:
    if not url or any(ord(character) < 33 or character == "\\" for character in url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.hostname and parsed.username is None and parsed.password is None:
            _ = parsed.port  # Reject malformed authorities.
            return parsed
    except ValueError:
        pass
    return None


def _loopback_url(url: str) -> SplitResult:
    parsed = _split_url(url)
    if parsed is None or parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
        raise NativeWindowError("SuperAI needs an authenticated loopback address.")
    return parsed


def _auth_origin(url: str) -> tuple[str, str, int]:
    parsed = _loopback_url(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (parsed.path != "/auth" or parsed.fragment or set(query) != {"token"}
            or len(query["token"]) != 1 or not query["token"][0]):
        raise NativeWindowError("SuperAI needs a fresh launch session.")
    assert parsed.port is not None
    return parsed.scheme, "127.0.0.1", parsed.port


def _external_link(url: str) -> bool:
    parsed = _split_url(url)
    if parsed is None or parsed.scheme not in {"https", "http"}:
        return False
    host = parsed.hostname or ""
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host.rstrip(".") and not host.rstrip(".").endswith(".localhost")


def _dark_title_bar(form: Any) -> None:
    apply = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
    apply.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    apply.restype = ctypes.c_long
    dark = wintypes.BOOL(True)
    if apply(form.Handle.ToInt64(), 20, ctypes.byref(dark), ctypes.sizeof(dark)) != 0:
        apply(form.Handle.ToInt64(), 19, ctypes.byref(dark), ctypes.sizeof(dark))


def _place_on_primary_monitor(user32: ctypes.WinDLL, form: Any, hwnd: int) -> None:
    work_area = wintypes.RECT()
    query = user32.SystemParametersInfoW
    query.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    query.restype = wintypes.BOOL
    if not query(_SPI_GETWORKAREA, 0, ctypes.byref(work_area), 0):
        # GetSystemMetrics indices 0 and 1 refer to the primary display.
        work_area = wintypes.RECT(0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))

    available_width = work_area.right - work_area.left
    available_height = work_area.bottom - work_area.top
    if available_width <= 0 or available_height <= 0:
        return
    width = min(_WINDOW_WIDTH, available_width)
    height = min(_WINDOW_HEIGHT, available_height)
    minimum = form.MinimumSize
    if minimum.Width > width or minimum.Height > height:
        from System.Drawing import Size  # type: ignore[reportMissingImports]

        form.MinimumSize = Size(min(minimum.Width, width), min(minimum.Height, height))
    x = min(max(_WINDOW_X, work_area.left), work_area.right - width)
    y = min(max(_WINDOW_Y, work_area.top), work_area.bottom - height)
    position = user32.SetWindowPos
    position.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, wintypes.UINT]
    position.restype = wintypes.BOOL
    if not position(hwnd, None, x, y, width, height, _SWP_NOZORDER | _SWP_NOACTIVATE):
        raise ctypes.WinError(ctypes.get_last_error())


class NativeWindow:
    """Expose window actions to Python only. The local page has no privileged JS bridge."""

    def __init__(
        self, window: webview.Window, origin: tuple[str, str, int], toggle_phone: TrayAction,
        backup_vault: TrayAction, restart_updated: TrayAction, on_quit: Callable[[], None],
        on_ready: Callable[[NativeWindow], None] | None,
    ) -> None:
        self.window = window
        self._origin = origin
        self._on_quit = on_quit
        self._on_ready = on_ready
        self._preview: webview.Window | None = None
        self._ready = Event()
        self._renderer_ready = Event()
        self._closed = Event()
        self._tray_ready = Event()
        self._failed = Event()
        self._quitting = Event()
        self._lifecycle_lock = Lock()
        self._tray_lock = Lock()
        self._failure = ""
        self._tray: TrayIcon | None = None
        self._toggle_phone = toggle_phone
        self._backup_vault = backup_vault
        self._restart_updated = restart_updated

        window.events.initialized += self._verify_renderer
        window.events.before_show += self._configure_main_form
        window.events.loaded += self._on_loaded
        window.events.restored += self._on_restored
        window.events.closing += self._on_close
        window.events.closed += self._closed.set

    def show(self) -> None:
        self._present(restore=True)

    def _on_restored(self) -> None:
        self._present(restore=False)

    def _present(self, *, restore: bool) -> None:
        if not self._ready.is_set() or self._quitting.is_set() or self._closed.is_set():
            return
        form: Any = self.window.native
        if form is None:
            return
        if restore:
            self.window.restore()

        def present() -> None:
            if self._quitting.is_set() or self._closed.is_set() or form.IsDisposed:
                return
            hwnd = int(form.Handle.ToInt64())
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            try:
                _place_on_primary_monitor(user32, form, hwnd)
            except OSError:
                _LOG.warning("SuperAI could not reposition its window.")
            self.window.show()
            foreground = user32.SetForegroundWindow
            foreground.argtypes = [wintypes.HWND]
            foreground.restype = wintypes.BOOL
            foreground(hwnd)

        if form.InvokeRequired:
            from System import Action  # type: ignore[reportMissingImports]

            form.Invoke(Action(present))
        else:
            present()

    def reload(self, auth_url: str) -> None:
        if _auth_origin(auth_url) != self._origin:
            raise NativeWindowError("SuperAI's replacement server is on an unexpected address.")
        if not self._quitting.is_set() and not self._closed.is_set():
            self.window.load_url(auth_url)

    def quit(self) -> None:
        with self._lifecycle_lock:
            if self._quitting.is_set():
                return
            self._quitting.set()
        Thread(target=self._finish_quit, name="superai-window-quit", daemon=True).start()

    def _finish_quit(self) -> None:
        try:
            self._on_quit()
        except Exception:  # noqa: BLE001
            _LOG.exception("Desktop quit callback failed.")
        finally:
            preview = self._preview
            try:
                if preview is not None and preview in webview.windows:
                    preview.destroy()
            finally:
                if not self._closed.is_set():
                    self.window.destroy()

    def _verify_renderer(self, renderer: str) -> bool:
        if renderer == "edgechromium":
            return True
        self._failure = "SuperAI requires the installed Microsoft WebView2 Runtime."
        self._failed.set()
        return False

    def _configure_main_form(self) -> None:
        form: Any = self.window.native
        _dark_title_bar(form)
        control = form.webview
        control.NavigationStarting += self._on_navigation

        def ready(sender: Any, args: Any) -> None:
            if not args.IsSuccess:
                self._record_start_failure("Windows WebView2 could not initialize.")
                return
            try:
                self._bind_core(form, sender.CoreWebView2)
            except Exception:  # noqa: BLE001
                _LOG.exception("SuperAI could not configure WebView2 navigation.")
                self._record_start_failure("SuperAI could not secure the WebView2 session.")

        if control.CoreWebView2 is None:
            control.CoreWebView2InitializationCompleted += ready
        else:
            self._bind_core(form, control.CoreWebView2)

    def _bind_core(self, form: Any, core: Any) -> None:
        # The pinned pywebview WinForms renderer installs a default popup handler.
        # Use the application-specific policy before any user can open a link.
        core.NewWindowRequested -= form.browser.on_new_window_request
        core.NewWindowRequested += self._on_popup
        core.PermissionRequested += self._on_permission
        self._renderer_ready.set()

    def _on_navigation(self, _sender: Any, args: Any) -> None:
        uri = str(args.Uri)
        if uri == "about:blank" or self._is_app_url(uri):
            return
        args.Cancel = True
        if args.IsUserInitiated and _external_link(uri):
            Thread(target=webbrowser.open, args=(uri,), name="superai-open-link", daemon=True).start()

    def _on_popup(self, _sender: Any, args: Any) -> None:
        args.Handled = True
        if not args.IsUserInitiated:
            return
        uri = str(args.Uri)
        parsed = _split_url(uri)
        if parsed is not None and self._is_app_url(uri) and parsed.path == "/api/workspace/image":
            Thread(target=self._open_image, args=(uri,), name="superai-image-preview", daemon=True).start()
        elif not self._is_app_url(uri) and _external_link(uri):
            Thread(target=webbrowser.open, args=(uri,), name="superai-open-link", daemon=True).start()

    def _on_permission(self, _sender: Any, args: Any) -> None:
        if (self._is_app_url(str(args.Uri))
                and str(args.PermissionKind) in {"Microphone", "ClipboardRead"}):
            return  # Let WebView2 and Windows present their standard user permission UI.
        from Microsoft.Web.WebView2.Core import CoreWebView2PermissionState  # type: ignore[reportMissingImports]

        args.State = CoreWebView2PermissionState.Deny

    def _is_app_url(self, uri: str) -> bool:
        parsed = _split_url(uri)
        return parsed is not None and (parsed.scheme, parsed.hostname, parsed.port) == self._origin

    def _open_image(self, uri: str) -> None:
        try:
            with self._lifecycle_lock:
                if self._quitting.is_set():
                    return
                preview = self._preview
                if preview is not None and preview in webview.windows:
                    preview.load_url(uri)
                    preview.show()
                    return
                self._preview = webview.create_window(
                    "SuperAI Capture", uri, width=900, height=650, resizable=True, background_color=_BACKGROUND,
                )
        except Exception:  # noqa: BLE001
            _LOG.exception("Could not open the SuperAI capture preview.")

    def _on_loaded(self) -> None:
        if self._ready.is_set() or self._quitting.is_set() or self._failed.is_set():
            return
        value = self.window.get_current_url()
        parsed = _split_url(str(value or ""))
        if parsed is None or not self._is_app_url(str(value)) or parsed.path not in {"", "/"}:
            return
        self._ready.set()
        self.show()
        if self._on_ready is not None:
            try:
                self._on_ready(self)
            except Exception:  # noqa: BLE001
                _LOG.exception("SuperAI window-ready callback failed.")
                self._record_start_failure("The SuperAI desktop window could not finish starting.")

    def _on_close(self) -> bool:
        if self._quitting.is_set() or self._failed.is_set() or not self._tray_ready.is_set():
            return True
        native: Any = self.window.native
        native.Hide()
        return False

    def _record_start_failure(self, message: str) -> None:
        self._failure = message
        self._failed.set()
        self.quit()

    def _wait_for_page(self, startup: Future[str]) -> None:
        deadline = monotonic() + _STARTUP_TIMEOUT
        try:
            auth_url = startup.result(timeout=_STARTUP_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - backend worker boundary; omit URLs and tokens from logs
            if not (self._closed.is_set() or self._quitting.is_set()):
                _LOG.warning("The local backend did not complete startup (%s).", type(exc).__name__)
                self._record_start_failure("The local SuperAI server did not start.")
            return

        if not self._renderer_ready.wait(max(0, deadline - monotonic())):
            if not (self._closed.is_set() or self._quitting.is_set()):
                self._record_start_failure("Windows WebView2 did not finish initializing.")
            return

        try:
            self.reload(auth_url)  # pywebview marshals navigation to the WinForms thread.
        except Exception as exc:  # noqa: BLE001 - native navigation errors can include the one-use URL
            if not (self._closed.is_set() or self._quitting.is_set()):
                _LOG.warning("The initial authenticated navigation failed (%s).", type(exc).__name__)
                self._record_start_failure("SuperAI could not open the authenticated desktop page.")
            return

        if not self._ready.wait(max(0, deadline - monotonic())) and not (self._closed.is_set() or self._quitting.is_set()):
            self._record_start_failure("SuperAI could not load the authenticated desktop page.")

    def _notify(self, message: str) -> None:
        tray = self._tray
        if tray is not None and self._tray_ready.is_set() and not self._quitting.is_set() and tray.HAS_NOTIFICATION:
            tray.notify(message, "SuperAI")

    def _run_tray_action(self, action: TrayAction, failure_message: str) -> None:
        def perform() -> None:
            if not self._tray_lock.acquire(blocking=False):
                self._notify("Another tray action is still running.")
                return
            try:
                if not self._quitting.is_set() and (message := action()):
                    self._notify(message)
            except Exception:  # noqa: BLE001
                _LOG.exception("SuperAI tray action failed.")
                self._notify(failure_message)
            finally:
                self._tray_lock.release()

        Thread(target=perform, name="superai-tray-action", daemon=True).start()

    def _run(self, icon_path: Path, profile_dir: Path, startup: Future[str]) -> None:
        try:
            with Image.open(icon_path) as source:
                image = source.convert("RGBA")
        except OSError as exc:
            raise NativeWindowError("The SuperAI desktop icon is unavailable.") from exc

        def setup(tray: TrayIcon) -> None:
            tray.visible = True
            self._tray_ready.set()

        tray = pystray.Icon("SuperAI", image, "SuperAI", pystray.Menu(
            pystray.MenuItem("Open SuperAI", self.show, default=True),
            pystray.MenuItem("Toggle Phone Access (Tailscale)", lambda: self._run_tray_action(
                self._toggle_phone, "Phone access could not be changed. Check SuperAI Settings.")),
            pystray.MenuItem("Backup Vault Now", lambda: self._run_tray_action(
                self._backup_vault, "SuperAI could not create a vault backup.")),
            pystray.MenuItem("Restart to Apply App Updates", lambda: self._run_tray_action(
                self._restart_updated, "SuperAI could not apply the latest local update.")),
            pystray.MenuItem("Quit SuperAI Completely", self.quit),
        ))
        self._tray = tray
        tray.run_detached(setup=setup)
        try:
            if not self._tray_ready.wait(5):
                raise NativeWindowError("Windows could not register the SuperAI tray icon.")
            Thread(target=self._wait_for_page, args=(startup,), name="superai-webview-startup", daemon=True).start()
            webview.start(gui="edgechromium", icon=str(icon_path), private_mode=False, storage_path=str(profile_dir))
        finally:
            self._closed.set()
            tray.stop()
        if self._failed.is_set():
            raise NativeWindowError(self._failure)


def run_native_window(
    backend_url: str, startup: Future[str], *, icon_path: Path, profile_dir: Path,
    on_ready: Callable[[NativeWindow], None] | None = None,
    toggle_phone: TrayAction, backup_vault: TrayAction, restart_updated: TrayAction, on_quit: Callable[[], None],
) -> None:
    """Run the supervised native shell on the main thread."""
    if os.name != "nt":
        raise NativeWindowError("The SuperAI desktop shell requires Windows.")
    parsed = _loopback_url(backend_url)
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise NativeWindowError("SuperAI needs a loopback server origin.")
    assert parsed.port is not None
    origin = (parsed.scheme, "127.0.0.1", parsed.port)
    icon_path = icon_path.resolve(strict=True)
    profile_dir = profile_dir.absolute()
    profile_dir.mkdir(parents=True, exist_ok=True)
    if profile_dir.resolve() != profile_dir or not profile_dir.is_dir():
        raise NativeWindowError("SuperAI's WebView2 profile must be a local directory.")
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["ALLOW_FILE_URLS"] = False
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
    webview.settings["REMOTE_DEBUGGING_PORT"] = None
    window = webview.create_window(
        "SuperAI", html="<!doctype html><title>SuperAI</title>",
        width=_WINDOW_WIDTH, height=_WINDOW_HEIGHT, x=_WINDOW_X, y=_WINDOW_Y,
        min_size=(640, 460), hidden=True, resizable=True,
        text_select=True, background_color=_BACKGROUND,
    )
    if window is None:
        raise NativeWindowError("Windows did not create the SuperAI window.")
    NativeWindow(window, origin, toggle_phone, backup_vault, restart_updated, on_quit, on_ready)._run(
        icon_path, profile_dir, startup,
    )
