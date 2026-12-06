"""Windows operations exercise temporary fixtures and mocked OS commands."""

import os
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from ipaddress import IPv4Address
from pathlib import Path
from time import time
from typing import cast
from unittest.mock import patch

from PIL import Image

from tools import ExecutionCancellation, Workspace
from windows_agents import WindowsToolError, WindowsTools, _App, _ping_targets


@unittest.skipUnless(os.name == "nt", "Windows native filesystem tests")
class WindowsAgentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.downloads = self.root / "Downloads"
        self.downloads.mkdir()
        self.workspace = Workspace(self.root / "Workspace")
        self.windows = WindowsTools(self.workspace)
        known = patch("windows_agents._known_folder", return_value=self.downloads)
        known.start()
        self.addCleanup(known.stop)

    def test_approval_binds_exact_command_and_cannot_be_forged_or_reused(self):
        with patch("windows_agents._run", return_value={"exit_code": 0}) as run:
            prepared = self.windows.prepare("network_repair", {"operation": "flush_dns"})
            preview = prepared.preview
            self.assertEqual(Path(preview["command"][0]).name, "ipconfig.exe")
            self.assertEqual(preview["command"][1:], ["/flushdns"])
            preview["command"][1] = "/release"
            with self.assertRaises(WindowsToolError):
                self.windows.execute(prepared, approved=cast("bool", 1))
            with self.assertRaises(WindowsToolError):
                self.windows.execute(replace(prepared, needs_approval=False), approved=True)
            run.assert_not_called()
            self.assertEqual(self.windows.execute(prepared, approved=True)["exit_code"], 0)
            self.assertEqual(run.call_args.args[0][1:], ("/flushdns",))
            with self.assertRaises(WindowsToolError):
                self.windows.execute(prepared, approved=True)
            self.assertEqual(run.call_count, 1)

    def test_discard_retires_only_the_original_prepared_operation(self):
        pending = self.windows.prepare("pc_system_repair", {"operation": "scan_system_files"})
        with patch("windows_agents._run", return_value={"exit_code": 0}) as run:
            self.windows.discard(replace(pending))
            self.windows.discard(pending)
            with self.assertRaises(WindowsToolError):
                self.windows.execute(pending, approved=True)
            run.assert_not_called()

    def test_repair_denies_offline_and_validates_cancel_before_start(self):
        with patch("windows_agents._run") as run:
            pending = self.windows.prepare("network_repair", {"operation": "reset_winsock"})
            with self.assertRaisesRegex(WindowsToolError, "Offline Vault"):
                self.windows.execute(pending, approved=True, offline=True)
            stopped = ExecutionCancellation()
            stopped.cancel()
            pending = self.windows.prepare("pc_system_repair", {"operation": "scan_system_files"})
            self.assertEqual(self.windows.execute(pending, approved=True, cancellation=stopped), {"cancelled": True})
            run.assert_not_called()

    def test_adapter_repairs_complete_the_exact_restoration_step_after_stop(self):
        record = {"name": "Wi-Fi", "id": "decb1107-0b72-4fa2-ac46-9c2503d68d16", "index": 7, "hardware": True,
                  "status": "Up", "dhcp": True, "wireless": True}
        for operation, options in (
                ("renew_dhcp", [("/release", "Wi-Fi"), ("/renew", "Wi-Fi")]),
                ("toggle_wifi", [("interface", "set", "interface", "name=Wi-Fi", "admin=disabled"),
                                 ("interface", "set", "interface", "name=Wi-Fi", "admin=enabled")])):
            with self.subTest(operation=operation), patch("windows_agents._adapters", return_value=[record]), patch(
                "windows_agents._same_adapter", return_value=True
            ):
                stopped = ExecutionCancellation()

                def native(argv, child_cancellation, *, initial=options[0], stop=stopped, **unused):
                    self.assertIsNone(child_cancellation)
                    if argv[1:] == initial:
                        stop.cancel()
                    return {"exit_code": 0}

                action = self.windows.prepare("network_repair", {"operation": operation, "adapter": "Wi-Fi"})
                self.assertEqual([tuple(cmd[1:]) for cmd in action.preview["command"]], options)
                with patch("windows_agents._run", side_effect=native) as run:
                    result = self.windows.execute(action, approved=True, cancellation=stopped)
                self.assertTrue(result["cancelled"])
                self.assertEqual([call.args[0][1:] for call in run.call_args_list], options)

    def test_wifi_operation_cannot_target_virtual_or_nonwireless_adapter(self):
        record = {"name": "Virtual", "id": "decb1107-0b72-4fa2-ac46-9c2503d68d16", "index": 7, "hardware": False,
                  "status": "Up", "dhcp": True, "wireless": True}
        for candidate in (record, record | {"hardware": True, "wireless": False}):
            with patch("windows_agents._adapters", return_value=[candidate]), self.assertRaises(WindowsToolError):
                self.windows.prepare("network_repair", {"operation": "toggle_wifi", "adapter": "Virtual"})

    def test_only_reviewed_ordinary_files_move_and_can_be_restored(self):
        original = self.downloads / "fixture.txt"
        original.write_bytes(b"fixture bytes")
        duplicate = self.downloads / "another.txt"
        duplicate.write_bytes(b"fixture bytes")
        before = self.windows.execute(self.windows.prepare("organizer_preview", {"root": "downloads"}))
        self.assertEqual({*before["duplicates"][0]}, {original.name, duplicate.name})
        self.assertTrue(original.exists())
        self.assertFalse((self.downloads / "Documents").exists())

        arguments = {"root": "downloads", "moves": [{"source": original.name, "destination": "Documents/renamed.txt"}]}
        pending = self.windows.prepare("organizer_move", arguments)
        with self.assertRaises(WindowsToolError):
            self.windows.execute(pending)
        self.assertTrue(original.exists())
        result = self.windows.execute(pending, approved=True)
        destination = self.downloads / "Documents/renamed.txt"
        self.assertFalse(original.exists())
        self.assertEqual(destination.read_bytes(), b"fixture bytes")
        self.assertEqual(duplicate.read_bytes(), b"fixture bytes")
        undo = self.windows.prepare("organizer_undo", {"receipt": result["receipt"]})
        self.windows.execute(undo, approved=True)
        self.assertFalse(destination.exists())
        self.assertEqual(original.read_bytes(), b"fixture bytes")

    def test_organizer_rejects_traversal_hardlinks_and_stale_review(self):
        original = self.downloads / "fixture.txt"
        original.write_bytes(b"fixture bytes")
        for source, destination in (("..\\fixture.txt", "renamed.txt"), ("fixture.txt", "../renamed.txt"),
                                    ("fixture.txt", "Documents/renamed.txt:stream"), ("fixture.txt", "NUL.txt")):
            with self.subTest(source=source, destination=destination), self.assertRaises(WindowsToolError):
                self.windows.prepare("organizer_move", {"root": "downloads",
                                     "moves": [{"source": source, "destination": destination}]})
        alias = self.downloads / "alias.txt"
        os.link(original, alias)
        args = {"root": "downloads", "moves": [{"source": original.name, "destination": "renamed.txt"}]}
        with self.assertRaises(WindowsToolError):
            self.windows.prepare("organizer_move", args)
        alias.unlink()
        pending = self.windows.prepare("organizer_move", args)
        original.write_bytes(b"changed")
        with self.assertRaises(WindowsToolError):
            self.windows.execute(pending, approved=True)
        self.assertEqual(original.read_bytes(), b"changed")
        pending = self.windows.prepare("organizer_move", args)
        target = self.downloads / "renamed.txt"
        target.write_bytes(b"never overwrite")
        with self.assertRaises(WindowsToolError):
            self.windows.execute(pending, approved=True)
        self.assertEqual(target.read_bytes(), b"never overwrite")

    def test_temp_cleanup_requires_exact_approved_old_files(self):
        path = self.root / "Temp"
        path.mkdir()
        old = path / "old.tmp"
        recent = path / "recent.tmp"
        safe = path / "keep.txt"
        for entry in (old, recent, safe):
            entry.write_bytes(b"fixture")
        old_time = time() - 8 * 86400
        os.utime(old, (old_time, old_time))
        os.utime(safe, (old_time, old_time))
        with patch("windows_agents._temp_root", return_value=path):
            pending = self.windows.prepare("pc_cleanup_temp", {})
        self.assertEqual(pending.preview["files"], [str(old)])
        with self.assertRaises(WindowsToolError):
            self.windows.execute(pending)
        self.assertTrue(old.exists())
        result = self.windows.execute(pending, approved=True)
        self.assertEqual(result["deleted"], [old.name])
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(safe.exists())

    def test_protects_current_process_and_rejects_extra_arguments(self):
        with self.assertRaises(WindowsToolError):
            self.windows.prepare("pc_close_app", {"pid": os.getpid()})
        with self.assertRaises(WindowsToolError):
            self.windows.prepare("screen_capture", {"window": 42})
        with self.assertRaises(WindowsToolError):
            self.windows.prepare("network_diagnose", {"host": "192.0.2.5"})

    def test_force_close_rechecks_the_bound_process_creation_time(self):
        app = _App(98765, 123, self.root / "sample.exe", (2468,))
        with patch("windows_agents._open_process", return_value=nullcontext(789)) as opened, patch(
            "windows_agents._verified_app", return_value=app
        ) as verify, patch("windows_agents._kernel") as kernel:
            pending = self.windows.prepare("pc_close_app", {"pid": 98765, "force": True})
            self.assertIn("Unsaved work", pending.preview["impact"])
            with self.assertRaises(WindowsToolError):
                self.windows.execute(pending)
            verify.return_value = replace(app, created=456)
            with self.assertRaises(WindowsToolError):
                self.windows.execute(pending, approved=True)
            opened.assert_called_with(98765, terminate=True)
            kernel.assert_not_called()

    def test_capture_is_the_bound_foreground_window_and_kept_in_workspace(self):
        app = _App(98765, 123, self.root / "sample.exe", (2468,))

        def native(_, name, *args):
            if name == "GetWindowDisplayAffinity":
                return lambda *_: False

            def window_rect(window, output):
                self.assertEqual(window, app.windows[0])
                output._obj.right = 40
                output._obj.bottom = 30
                return True

            return window_rect

        with patch("windows_agents._foreground", return_value=app), patch("windows_agents._native", side_effect=native), patch(
            "PIL.ImageGrab.grab", return_value=Image.new("RGB", (40, 30), "orange")
        ) as grab:
            pending = self.windows.prepare("screen_capture", {})
            result = self.windows.execute(pending)
        grab.assert_called_once_with(window=2468)
        self.assertEqual(result["private_image"], (self.workspace.root / result["path"]).read_bytes())
        self.assertTrue(result["path"].startswith("captures/"))
        self.assertEqual((result["width"], result["height"]), (40, 30))


class PingScopeTests(unittest.TestCase):
    def test_diagnostic_targets_are_configured_and_offline_excludes_public_dns(self):
        adapters = [{"status": "Up", "index": 7, "gateway": ["192.168.20.1", "fe80::1"],
                     "dns": ["8.8.8.8", "192.168.20.1", "-n", str(IPv4Address(0)), "224.0.0.1", "fe80::1%bad-scope"]},
                    {"status": "Down", "dns": ["1.1.1.1"]}]
        expected = [("192.168.20.1", "gateway"), ("fe80::1%7", "gateway")]
        self.assertEqual(_ping_targets(adapters), [*expected, ("8.8.8.8", "dns")])
        self.assertEqual(_ping_targets(adapters, offline=True), expected)
