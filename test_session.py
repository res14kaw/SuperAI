"""Regression checks for one-use local sessions and the native stop switch."""

import ctypes
import json
import os
import socket
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from unittest.mock import patch

from session_auth import (
    LAUNCH_TTL,
    TOKEN_ENV,
    SessionAuth,
    authorize_launch,
    new_launch_token,
)
from tools import ExecutionCancellation, Workspace, WorkspaceError
from windows_backend import verified_backend


class LocalSessionTests(unittest.TestCase):
    def test_bootstrap_is_single_use_and_cookie_is_independent(self):
        token = new_launch_token()
        issuer = SessionAuth(token)
        self.assertIsNone(issuer.exchange(new_launch_token()))
        self.assertFalse(issuer.valid(token))
        cookie = issuer.exchange(token)
        self.assertIsNotNone(cookie)
        self.assertNotEqual(cookie, token)
        self.assertTrue(issuer.valid(cookie))
        self.assertIsNone(issuer.exchange(token))
        self.assertFalse(SessionAuth().valid(cookie))

    def test_relaunch_marker_expires_and_is_consumed_by_one_request(self):
        with TemporaryDirectory() as name:
            state = Path(name)
            issuer = SessionAuth(state_dir=state)
            expired = new_launch_token()
            stale = authorize_launch(state, expired)
            old = time() - LAUNCH_TTL - 10
            os.utime(stale, (old, old))
            self.assertIsNone(issuer.exchange(expired))
            fresh = new_launch_token()
            marker = authorize_launch(state, fresh)
            self.assertEqual(marker.read_bytes(), b"")
            self.assertNotIn(fresh, marker.name)
            clock = time()
            os.utime(marker, (clock + 0.25, clock + 0.25))
            with patch("session_auth.time.time", return_value=clock), ThreadPoolExecutor(max_workers=6) as pool:
                issued = list(pool.map(issuer.exchange, [fresh] * 12))
            self.assertEqual(sum(cookie is not None for cookie in issued), 1)
            self.assertFalse(marker.exists())
            authorize_launch(state, fresh)
            self.assertIsNone(issuer.exchange(fresh))

    def test_environment_handoff_is_removed_after_initialization(self):
        with TemporaryDirectory() as name, patch.dict(os.environ, {TOKEN_ENV: new_launch_token()}):
            token = os.environ[TOKEN_ENV]
            issuer = SessionAuth.from_environment(Path(name))
            self.assertNotIn(TOKEN_ENV, os.environ)
            self.assertIsNotNone(issuer.exchange(token))


@unittest.skipUnless(os.name == "nt", "Windows AppContainer and Job Object test")
class NativeCancellationTests(unittest.TestCase):
    def test_concurrent_processes_share_runtime_without_losing_permissions(self):
        script = r"""
from pathlib import Path
from tempfile import TemporaryDirectory
from tools import Workspace
import json

outcomes = []
for _ in range(3):
    with TemporaryDirectory() as directory:
        workspace = Workspace(Path(directory) / 'workspace')
        outcomes.append(workspace.write_and_run('boot.py', 'import encodings, pathlib\nprint("booted")'))
print(json.dumps(outcomes))
"""

        def run_worker(_):
            process = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, encoding="utf-8",
                                     creationflags=subprocess.CREATE_NO_WINDOW, timeout=60, check=False)
            self.assertEqual(process.returncode, 0, process.stderr)
            return json.loads(process.stdout)

        with ThreadPoolExecutor(max_workers=4) as pool:
            batches = list(pool.map(run_worker, range(4)))
        for batch in batches:
            for outcome in batch:
                self.assertEqual(outcome["exit_code"], 0, outcome)
                self.assertEqual(outcome["stdout"].strip(), "booted")

    def test_stop_terminates_job_tree_and_next_run_succeeds(self):
        self._check_tree_stop()

    def test_job_close_stops_the_tree_when_explicit_termination_fails(self):
        with patch("sandbox._terminate_job", return_value=False):
            self._check_tree_stop()

    def test_taskkill_fallback_targets_the_verified_tree(self):
        import sandbox

        jobs = set()
        close_native = sandbox._close_handle
        fallback = sandbox._taskkill_verified_tree

        def refuse_job_stop(handle, _exit_code):
            jobs.add(handle)
            return False

        def hold_job(handle):
            value = handle.value if isinstance(handle, ctypes.c_void_p) else handle
            if value in jobs and taskkill.call_count == 0:
                return False
            return close_native(handle)

        with (patch("sandbox._terminate_job", side_effect=refuse_job_stop),
              patch("sandbox._close_handle", side_effect=hold_job),
              patch("sandbox._taskkill_verified_tree", wraps=fallback) as taskkill):
            self._check_tree_stop(limit=3.5)
            self.assertEqual(taskkill.call_count, 1)

    def _check_tree_stop(self, limit=0.5):
        with TemporaryDirectory() as name:
            workspace = Workspace(Path(name) / "workspace")
            workspace.write("child.py", "from pathlib import Path\nimport os, time\n"
                            "Path('child.pid').write_text(str(os.getpid()), encoding='utf-8')\ntime.sleep(30)\n")
            workspace.write("parent.py", "import subprocess, sys, time\n"
                            "subprocess.Popen([sys.executable, 'child.py'])\ntime.sleep(30)\n")
            windows = ctypes.WinDLL("kernel32", use_last_error=True)
            windows.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            windows.OpenProcess.restype = wintypes.HANDLE
            windows.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            windows.WaitForSingleObject.restype = wintypes.DWORD
            windows.CloseHandle.argtypes = (wintypes.HANDLE,)
            independent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                           creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(workspace.run, "parent.py")
                    child_pid_file = workspace.root / "child.pid"
                    deadline = monotonic() + 8
                    pid_text = ""
                    while not future.done() and monotonic() < deadline:
                        try:
                            pid_text = child_pid_file.read_text(encoding="utf-8")
                        except FileNotFoundError:
                            pass
                        if pid_text.isdecimal():
                            break
                        sleep(0.02)
                    self.assertTrue(pid_text.isdecimal(), future.result() if future.done() else "child did not start")
                    child_pid = int(pid_text)
                    handle = windows.OpenProcess(0x100000, False, child_pid)  # SYNCHRONIZE
                    self.assertTrue(handle, "could not track the test child")
                    try:
                        started = monotonic()
                        self.assertEqual(workspace.cancel_all(), 1)
                        self.assertLess(monotonic() - started, limit)
                        self.assertEqual(windows.WaitForSingleObject(handle, 1000), 0)
                        self.assertTrue(future.result(timeout=3)["cancelled"])
                    finally:
                        windows.CloseHandle(handle)
                    self.assertIsNone(independent.poll())
                self.assertEqual(workspace.cancel_all(), 0)
                result = workspace.write_and_run("next.py", "print('ready')")
                self.assertFalse(result["cancelled"])
                self.assertEqual(result["stdout"].strip(), "ready")
            finally:
                independent.terminate()
                independent.wait(timeout=3)

    def test_prelaunch_cancellation_and_thirty_second_cap(self):
        with TemporaryDirectory() as name:
            workspace = Workspace(Path(name) / "workspace")
            ticket = ExecutionCancellation()
            ticket.cancel()
            self.assertTrue(workspace.write_and_run("cancelled.py", "print('never')", cancellation=ticket)["cancelled"])
            self.assertFalse((workspace.root / "cancelled.py").exists())
            with self.assertRaises(WorkspaceError):
                workspace.run("cancelled.py", timeout=31)


@unittest.skipUnless(os.name == "nt", "Windows native listener ownership test")
class BackendOwnershipTests(unittest.TestCase):
    def test_unrelated_listener_remains_untouched(self):
        with TemporaryDirectory() as directory, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with self.assertRaisesRegex(RuntimeError, "left running"), verified_backend(
                Path(directory), Path.cwd(), port, {Path(sys.executable).resolve()}
            ):
                self.fail("Unexpected process ownership")
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                connected, _ = listener.accept()
                connected.close()

    def test_verified_listener_can_stop_gracefully_or_recover_when_stale(self):
        code = """
from pathlib import Path
import socket
import sys
from time import sleep
from windows_backend import shutdown_event, wait, write_identity

state = Path(sys.argv[1])
with socket.socket() as listener, shutdown_event() as (name, shutdown):
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    write_identity(state, Path.cwd(), 'fixture', name, False)
    (state / 'ready').write_text(str(listener.getsockname()[1]), encoding='utf-8')
    if sys.argv[2] == 'responsive':
        wait(shutdown, 20_000)
    else:
        sleep(20)
"""
        allowed = {Path(sys.executable).resolve(), Path(getattr(sys, "_base_executable", sys.executable)).resolve()}
        for responsive in (True, False):
            with self.subTest(responsive=responsive), TemporaryDirectory() as directory:
                state = Path(directory)
                process = subprocess.Popen(
                    [sys.executable, "-c", code, directory, "responsive" if responsive else "stale"],
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                try:
                    address = state / "ready"
                    deadline = monotonic() + 6
                    port = 0
                    while monotonic() < deadline and process.poll() is None:
                        try:
                            value = address.read_text(encoding="utf-8")
                        except FileNotFoundError:
                            sleep(0.02)
                            continue
                        if value.isdecimal():
                            port = int(value)
                            break
                    self.assertGreater(port, 0)
                    with verified_backend(state, Path.cwd(), port, allowed) as backend:
                        if responsive:
                            self.assertTrue(backend.request_exit(3000))
                        else:
                            identity_file = state / "server-identity.json"
                            original = identity_file.read_text(encoding="utf-8")
                            tampered = json.loads(original)
                            tampered["creation_time"] += 1
                            identity_file.write_text(json.dumps(tampered), encoding="utf-8")
                            with self.assertRaisesRegex(RuntimeError, "left running"), verified_backend(
                                state, Path.cwd(), port, allowed
                            ):
                                self.fail("An incorrect creation time verified")
                            identity_file.write_text(original, encoding="utf-8")
                            self.assertFalse(backend.request_exit(100))
                            self.assertTrue(backend.terminate_stale())
                    self.assertEqual(process.wait(timeout=3), 0 if responsive else 1)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
