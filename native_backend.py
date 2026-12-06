"""Embedded loopback FastAPI server and watchdog for the native Windows shell."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import TYPE_CHECKING

from local_state import PROJECT_DIR, STATE_DIR
from session_auth import SessionAuth, authorize_launch, new_launch_token
from windows_backend import remove_identity, shutdown_event, wait, write_identity

if TYPE_CHECKING:
    import uvicorn
    from fastapi import FastAPI

_LOG = logging.getLogger(__name__)
_HOST = "127.0.0.1"
_PORT = 8000
_RECOVERY_ATTEMPTS = 3


@dataclass
class _Worker:
    listener: socket.socket
    server: uvicorn.Server
    application: FastAPI
    finished: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def request_stop(self, timeout: float) -> bool:
        self.server.should_exit = True
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout)
        return not self.alive()


class NativeBackend:
    """Own one Uvicorn worker and replace it only after its socket is closed."""

    def __init__(
        self,
        *,
        state_dir: Path = STATE_DIR,
        project_dir: Path = PROJECT_DIR,
        build: str = "native",
        port: int = _PORT,
        startup_timeout: float = 40,
        shutdown_timeout: float = 8,
        probe_interval: float = 2,
        probe_timeout: float = 1,
        app_factory: Callable[[SessionAuth], FastAPI] | None = None,
        on_restarted: Callable[[str], None] | None = None,
        on_unrecoverable: Callable[[], None] | None = None,
        on_external_stop: Callable[[], None] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self._project_dir = project_dir
        self._build = build
        self._port = port
        self._startup_timeout = startup_timeout
        self._shutdown_timeout = shutdown_timeout
        self._probe_interval = probe_interval
        self._probe_timeout = probe_timeout
        self._app_factory = app_factory or self._default_app
        self._on_restarted = on_restarted
        self._on_unrecoverable = on_unrecoverable
        self._on_external_stop = on_external_stop
        self._closing = threading.Event()
        self._external_stop = threading.Event()
        self._ready = threading.Event()
        self._lock = threading.RLock()
        self._worker: _Worker | None = None
        self._watchdog: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{_HOST}:{self._port}"

    @property
    def ready(self) -> bool:
        worker = self._worker
        return (self._ready.is_set() and worker is not None and worker.alive()
                and not self._closing.is_set() and not self._external_stop.is_set())

    @property
    def application(self) -> FastAPI | None:
        worker = self._worker
        return worker.application if self.ready and worker is not None else None

    def _default_app(self, auth: SessionAuth) -> FastAPI:
        from app import create_app

        return create_app(state_dir=self.state_dir, session_auth=auth)

    def _probe(self, worker: _Worker) -> bool:
        if not worker.alive() or not worker.server.started:
            return False
        connection = HTTPConnection(_HOST, self._port, timeout=self._probe_timeout)
        try:
            connection.request("GET", "/health")
            response = connection.getresponse()
            if response.status != 200:
                return False
            health = json.loads(response.read(1024))
            return (
                isinstance(health, dict)
                and health.get("app") == "SuperAI"
                and health.get("ok") is True
                and health.get("session_auth") is True
                and worker.alive()
            )
        except (OSError, HTTPException, ValueError):
            return False
        finally:
            connection.close()

    def _observe_external_shutdown(self, worker: _Worker, handle: int) -> None:
        try:
            while not worker.finished.is_set():
                if wait(handle, 100):
                    self._external_stop.set()
                    worker.server.should_exit = True
                    return
        except OSError:
            if not worker.finished.is_set():
                _LOG.exception("The Windows backend shutdown event failed.")

    def _serve(self, worker: _Worker) -> None:
        try:
            with worker.listener:
                if os.name == "nt" and self._port == _PORT:
                    with shutdown_event() as (event_name, event_handle):
                        identity = write_identity(self.state_dir, self._project_dir, self._build, event_name, False)
                        shutdown_monitor = threading.Thread(
                            target=self._observe_external_shutdown,
                            args=(worker, event_handle),
                            name="superai-native-shutdown",
                            daemon=True,
                        )
                        shutdown_monitor.start()
                        try:
                            worker.server.run(sockets=[worker.listener])
                        finally:
                            worker.finished.set()
                            shutdown_monitor.join(1)
                            remove_identity(self.state_dir, identity)
                else:
                    worker.server.run(sockets=[worker.listener])
        except Exception:  # noqa: BLE001 - worker boundary, reported by the watchdog
            _LOG.exception("The native SuperAI backend stopped unexpectedly.")
        finally:
            worker.finished.set()

    def _spawn(self) -> _Worker:
        import uvicorn

        with self._lock:
            if self._closing.is_set() or self._external_stop.is_set():
                raise RuntimeError("The SuperAI backend is shutting down.")
            if self._worker is not None and self._worker.alive():
                raise RuntimeError("A SuperAI backend worker is still running.")
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if os.name == "nt":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((_HOST, self._port))
                self._port = listener.getsockname()[1]
                listener.listen()
                auth = SessionAuth(state_dir=self.state_dir)
                application = self._app_factory(auth)
                config = uvicorn.Config(
                    application,
                    host=_HOST,
                    port=self._port,
                    loop="asyncio",
                    http="h11",
                    lifespan="on",
                    proxy_headers=False,
                    access_log=False,
                    log_config=None,
                    timeout_graceful_shutdown=min(max(1, int(self._shutdown_timeout)), 5),
                )
                worker = _Worker(listener, uvicorn.Server(config), application)
                worker.thread = threading.Thread(
                    target=self._serve, args=(worker,), name="superai-native-backend", daemon=True,
                )
                self._worker = worker
                worker.thread.start()
                return worker
            except BaseException:  # close the reservation if configuration or thread launch fails
                listener.close()
                raise

    def _await_healthy(self, worker: _Worker) -> bool:
        deadline = time.monotonic() + self._startup_timeout
        while (
            worker.alive()
            and not self._closing.is_set()
            and not self._external_stop.is_set()
            and time.monotonic() < deadline
        ):
            if self._probe(worker):
                self._ready.set()
                return True
            self._closing.wait(0.1)
        return False

    def authenticated_url(self) -> str:
        worker = self._worker
        if worker is None or not self.ready or not self._probe(worker):
            raise RuntimeError("The local SuperAI server is not ready.")
        return self._issue_auth()

    def _issue_auth(self) -> str:
        token = new_launch_token()
        authorize_launch(self.state_dir, token)
        return f"{self.base_url}/auth?token={token}"

    def start(self) -> str:
        """Start the listener and return its one-use URL after HTTP health succeeds."""
        if self._watchdog is not None:
            return self.authenticated_url()
        worker = self._spawn()
        if not self._await_healthy(worker):
            self.stop()
            raise RuntimeError("The native SuperAI backend did not start. Check the local log.")
        self._watchdog = threading.Thread(target=self._watch, name="superai-native-watchdog", daemon=True)
        self._watchdog.start()
        return self._issue_auth()

    def stop(self) -> bool:
        """Request graceful shutdown without ever killing an unrelated process."""
        self._ready.clear()
        self._closing.set()
        with self._lock:
            worker = self._worker
        stopped = worker is None or worker.request_stop(self._shutdown_timeout)
        if self._watchdog is not None and self._watchdog is not threading.current_thread():
            self._watchdog.join(min(2, self._shutdown_timeout))
        return stopped

    def _recover_worker(self, worker: _Worker) -> bool:
        self._ready.clear()
        if not worker.request_stop(self._shutdown_timeout):
            _LOG.error("The native backend could not stop its unhealthy worker.")
            return False
        for _ in range(_RECOVERY_ATTEMPTS):
            if self._closing.is_set() or self._external_stop.is_set():
                return True
            try:
                replacement = self._spawn()
            except (ImportError, OSError, RuntimeError, ValueError):
                _LOG.exception("The native backend could not reopen its loopback listener.")
            else:
                if self._await_healthy(replacement):
                    if self._on_restarted is not None:
                        try:
                            self._on_restarted(self.authenticated_url())
                        except Exception:  # noqa: BLE001 - never log a callback URL containing a launch token
                            _LOG.warning("The native backend restarted, but its window could not be reconnected.")
                    return True
                if not replacement.request_stop(self._shutdown_timeout):
                    return False
            self._closing.wait(self._probe_interval)
        return False

    def _watch(self) -> None:
        failures = 0
        while not self._closing.wait(self._probe_interval):
            if self._external_stop.is_set():
                break
            worker = self._worker
            if worker is None:
                break
            if self._probe(worker):
                failures = 0
                continue
            failures += 1
            if worker.alive() and failures < 3:
                continue
            if not self._recover_worker(worker):
                break
            failures = 0
        if self._closing.is_set():
            return
        self._ready.clear()
        if self._external_stop.is_set():
            if self._on_external_stop is not None:
                self._on_external_stop()
        elif self._on_unrecoverable is not None:
            self._on_unrecoverable()
