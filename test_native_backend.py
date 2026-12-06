"""Exercise native backend startup, one-use auth, and bounded watchdog recovery."""

from __future__ import annotations

import asyncio
import json
import queue
import sys
import threading
import unittest
from collections.abc import AsyncGenerator
from concurrent.futures import Future
from contextlib import asynccontextmanager
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from desktop_app import Desktop, _prioritize_installation
from native_backend import NativeBackend
from session_auth import COOKIE_NAME, SessionAuth


def request(url: str, cookie: str = "") -> tuple[int, bytes, str]:
    address = urlsplit(url)
    assert address.hostname is not None
    connection = HTTPConnection(address.hostname, address.port, timeout=2)
    try:
        path = address.path
        if address.query:
            path += "?" + address.query
        connection.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        response = connection.getresponse()
        return response.status, response.read(), response.getheader("Set-Cookie", "")
    finally:
        connection.close()


def fixture_app(
    auth: SessionAuth, *, healthy: threading.Event | None = None, shutdown_gate: threading.Event | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield
        if shutdown_gate is not None:
            await asyncio.to_thread(shutdown_gate.wait, 4)

    application = FastAPI(lifespan=lifespan)

    @application.get("/health")
    def health() -> JSONResponse:
        valid = healthy is None or healthy.is_set()
        return JSONResponse({"app": "SuperAI", "ok": valid, "session_auth": True}, 200 if valid else 503)

    @application.get("/")
    def root(request: Request) -> JSONResponse:
        valid = auth.valid(request.cookies.get(COOKIE_NAME))
        return JSONResponse({"authorized": valid}, 200 if valid else 403)

    @application.get("/auth", response_model=None)
    def authenticate(token: str) -> RedirectResponse | JSONResponse:
        cookie = auth.exchange(token)
        if cookie is None:
            return JSONResponse({"error": "unauthorized"}, 403)
        response = RedirectResponse("/", status_code=302)
        response.set_cookie(COOKIE_NAME, cookie, httponly=True, samesite="strict")
        return response

    return application


class NativeBackendTests(unittest.TestCase):
    def init_backend(self, **kwargs) -> NativeBackend:
        state = Path(self.enterContext(TemporaryDirectory(prefix="superai-native-")))
        backend = NativeBackend(state_dir=state, port=0, probe_interval=0.05, probe_timeout=0.2,
                                startup_timeout=4, **kwargs)
        self.addCleanup(backend.stop)
        return backend

    def assert_handoff(self, url: str) -> str:
        status, _, set_cookie = request(url)
        self.assertEqual(status, 302)
        self.assertIn("HttpOnly", set_cookie)
        cookie = set_cookie.partition(";")[0]
        self.assertTrue(cookie.startswith(COOKIE_NAME + "="))
        self.assertEqual(request(url)[0], 403)
        return cookie

    def test_start_waits_for_health_and_returns_one_use_auth(self) -> None:
        backend = self.init_backend(app_factory=fixture_app)
        auth_url = backend.start()
        self.assertTrue(backend.ready)
        self.assertIsNotNone(backend.application)
        self.assertEqual(urlsplit(auth_url).hostname, "127.0.0.1")
        status, body, _ = request(backend.base_url + "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"app": "SuperAI", "ok": True, "session_auth": True})
        self.assertEqual(request(backend.base_url + "/")[0], 403)
        cookie = self.assert_handoff(auth_url)
        self.assertEqual(request(backend.base_url + "/", cookie)[0], 200)
        self.assertTrue(backend.stop())
        self.assertFalse(backend.ready)
        self.assertIsNone(backend.application)

    def test_watchdog_restarts_closed_worker_with_fresh_auth(self) -> None:
        restarted: queue.Queue[str] = queue.Queue()
        backend = self.init_backend(app_factory=fixture_app, on_restarted=restarted.put)
        original = backend.start()
        old_cookie = self.assert_handoff(original)
        worker = backend._worker
        self.assertIsNotNone(worker)
        assert worker is not None
        worker.server.should_exit = True
        updated = restarted.get(timeout=6)
        self.assertNotEqual(original, updated)
        self.assertEqual(urlsplit(original).netloc, urlsplit(updated).netloc)
        self.assertEqual(request(backend.base_url + "/", old_cookie)[0], 403)
        cookie = self.assert_handoff(updated)
        self.assertEqual(request(backend.base_url + "/", cookie)[0], 200)

    def test_watchdog_replaces_unhealthy_worker_after_clean_shutdown(self) -> None:
        healthy = threading.Event()
        healthy.set()
        restarted: queue.Queue[str] = queue.Queue()
        launches = []

        def factory(auth: SessionAuth) -> FastAPI:
            launches.append(True)
            return fixture_app(auth, healthy=healthy if len(launches) == 1 else None)

        backend = self.init_backend(app_factory=factory, on_restarted=restarted.put)
        backend.start()
        healthy.clear()
        updated = restarted.get(timeout=6)
        self.assertEqual(len(launches), 2)
        self.assert_handoff(updated)

    def test_watchdog_requests_process_recovery_if_worker_cannot_stop(self) -> None:
        healthy = threading.Event()
        healthy.set()
        gate = threading.Event()
        recover = threading.Event()
        launches = []

        def factory(auth: SessionAuth) -> FastAPI:
            launches.append(True)
            return fixture_app(auth, healthy=healthy, shutdown_gate=gate)

        backend = self.init_backend(
            app_factory=factory, on_unrecoverable=recover.set, shutdown_timeout=0.1,
        )
        backend.start()
        try:
            healthy.clear()
            self.assertTrue(recover.wait(4))
            self.assertFalse(backend.ready)
            self.assertEqual(len(launches), 1)
        finally:
            gate.set()
            worker = backend._worker
            if worker is not None and worker.thread is not None:
                worker.thread.join(timeout=3)


class NativeSourceTests(unittest.TestCase):
    def test_installation_path_precedes_packaged_imports_without_duplicates(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory(prefix="superai-source-"))).resolve()
        with patch.object(sys, "path", ["packaged", str(root)]):
            _prioritize_installation(root)
            self.assertEqual(sys.path, [str(root), "packaged"])
            with self.assertRaises(OSError):
                _prioritize_installation(root / "missing")

    def test_tray_restart_requires_a_changed_installation_and_idle_backend(self) -> None:
        with patch("launcher._build_identity", side_effect=["running", "running", "updated", "updated"]):
            desktop = Desktop(0)
            application = FastAPI()
            application.state.generation = threading.Lock()
            application.state.pulling = threading.Lock()
            application.state.activities = SimpleNamespace(active=set())
            application.state.studio = SimpleNamespace(active=None, upload_lock=threading.Lock())
            with patch.object(NativeBackend, "application", application):
                self.assertIn("already running", desktop._restart_updated_source())
                with application.state.generation:
                    self.assertIn("finish", desktop._restart_updated_source())
                self.assertFalse(desktop._restart_requested.is_set())
                self.assertEqual(desktop._restart_updated_source(), "")
                self.assertTrue(desktop._restart_requested.is_set())


@unittest.skipUnless(sys.platform == "win32", "WebView2 shell requires Windows")
class NativeWindowStartupTests(unittest.TestCase):
    def make_window(self):
        from native_window import NativeWindow

        browser = MagicMock()

        def no_action():
            return None

        window = NativeWindow(
            browser, ("http", "127.0.0.1", 8000), no_action, no_action, no_action, no_action, None,
        )
        return window, browser

    def test_window_bounds_stay_in_the_primary_work_area(self):
        from ctypes import POINTER, cast, wintypes

        from native_window import _place_on_primary_monitor

        for area, expected in (
            ((0, 0, 1920, 1040), (80, 60, 1360, 860)),
            ((88, 30, 1280, 780), (88, 30, 1192, 750)),
            ((0, 0, 1440, 900), (80, 40, 1360, 860)),
        ):
            with self.subTest(work_area=area):
                user32 = MagicMock()
                form = SimpleNamespace(MinimumSize=SimpleNamespace(Width=640, Height=460))

                def get_work_area(_action, _parameter, result, _flags, area=area):
                    cast(result, POINTER(wintypes.RECT))[0] = wintypes.RECT(*area)
                    return True

                user32.SystemParametersInfoW.side_effect = get_work_area
                _place_on_primary_monitor(user32, form, 1234)
                user32.SetWindowPos.assert_called_once_with(1234, None, *expected, 0x0014)

    def test_open_or_restore_repositions_shows_and_requests_foreground(self):
        window, browser = self.make_window()
        form = browser.native
        form.IsDisposed = False
        form.InvokeRequired = False
        form.Handle.ToInt64.return_value = 1234
        user32 = MagicMock()
        actions = []
        browser.restore.side_effect = lambda: actions.append("restore")
        browser.show.side_effect = lambda: actions.append("show")
        user32.SetForegroundWindow.side_effect = lambda _handle: actions.append("foreground")
        with (
            patch("native_window.ctypes.WinDLL", return_value=user32),
            patch("native_window._place_on_primary_monitor", side_effect=lambda *_: actions.append("position")),
        ):
            window.show()
            self.assertEqual(actions, [])
            window._ready.set()
            window.show()
            self.assertEqual(actions, ["restore", "position", "show", "foreground"])
            actions.clear()
            window._on_restored()
            self.assertEqual(actions, ["position", "show", "foreground"])
        self.assertEqual(user32.SetForegroundWindow.call_count, 2)
        user32.SetForegroundWindow.assert_called_with(1234)

    def test_navigation_waits_for_backend_and_renderer(self):
        url = "http://127.0.0.1:8000/auth?token=one-use"
        for backend_first in (False, True):
            with self.subTest(backend_first=backend_first):
                window, browser = self.make_window()
                startup: Future[str] = Future()
                navigated = threading.Event()

                def finish(_url, navigated=navigated, window=window):
                    navigated.set()
                    window._ready.set()

                browser.load_url.side_effect = finish
                waiter = threading.Thread(target=window._wait_for_page, args=(startup,), daemon=True)
                waiter.start()
                try:
                    if backend_first:
                        startup.set_result(url)
                    else:
                        window._renderer_ready.set()
                    self.assertFalse(navigated.wait(0.05))

                    if backend_first:
                        window._renderer_ready.set()
                    else:
                        startup.set_result(url)
                    self.assertTrue(navigated.wait(2))
                    browser.load_url.assert_called_once_with(url)
                finally:
                    if not startup.done():
                        startup.set_result(url)
                    window._renderer_ready.set()
                    window._ready.set()
                    waiter.join(2)

    def test_startup_refuses_an_auth_url_outside_the_owned_listener(self):
        window, browser = self.make_window()
        startup: Future[str] = Future()
        startup.set_result("http://127.0.0.1:8001/auth?token=one-use")
        window._renderer_ready.set()
        with patch.object(window, "_record_start_failure") as failed:
            with self.assertLogs("superai.desktop", level="WARNING") as logs:
                window._wait_for_page(startup)
            failed.assert_called_once()
            self.assertNotIn("one-use", " ".join(logs.output))
        browser.load_url.assert_not_called()


if __name__ == "__main__":
    unittest.main()
