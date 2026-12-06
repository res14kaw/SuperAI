"""Verify hotkey metadata and window binding without touching the real desktop shortcut."""

import os
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from desktop_shortcut import ENTRY_POINT, LAUNCHER, TARGET, install_shortcut
from launcher import open_window
from quick_bar import (
    _bound_window,
    _mutex_name,
    _owned_command,
    _Window,
    bind_desktop,
    configure_alt_space,
)


class QuickBarTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="superai-quick-bar-test-")))

    def test_window_identity_requires_the_exact_profile_and_private_handoff(self):
        state = self.directory
        profile = f"--user-data-dir={state / 'browser-profile'}"
        handoff = f"--app={(state / 'launch-auth' / ('a' * 64 + '.html')).as_uri()}"
        self.assertTrue(_owned_command(("browser", profile, handoff), state))
        self.assertFalse(_owned_command(("browser", profile, "--app=https://example.org/"), state))
        self.assertFalse(_owned_command(("browser", profile, handoff, profile), state))
        self.assertFalse(_owned_command(("browser", profile.replace("browser-profile", "browser_profile"), handoff), state))
        self.assertFalse(_owned_command(("browser", profile, handoff), state / "other-installation"))

    def test_binding_rejects_a_different_backend_and_expired_session(self):
        window = _Window(21, 22, 23)
        with patch("quick_bar._desktops", return_value=[window]), patch("quick_bar._same_window", return_value=True):
            self.assertTrue(bind_desktop(self.directory, (17, 18)))
        self.assertEqual(_bound_window(self.directory, (17, 18)), window)
        self.assertIsNone(_bound_window(self.directory, (17, 19)))
        with patch("quick_bar.time", return_value=1):
            self.assertIsNone(_bound_window(self.directory, (17, 18)))

    def test_optional_alt_space_is_local_and_scopes_the_singleton(self):
        configure_alt_space(self.directory, True)
        self.assertTrue((self.directory / "quick-bar-alt-space").is_file())
        configure_alt_space(self.directory, False)
        self.assertFalse((self.directory / "quick-bar-alt-space").exists())
        self.assertNotEqual(_mutex_name(self.directory), _mutex_name(self.directory / "elsewhere"))

    def test_normal_launch_reuses_the_bound_desktop_without_new_handoff(self):
        backend = SimpleNamespace(identity=SimpleNamespace(pid=17, creation_time=19))
        with (
            patch("launcher.STATE_DIR", self.directory),
            patch("launcher.launcher_lock", return_value=nullcontext(True)),
            patch("launcher._backend", return_value=nullcontext(backend)),
            patch("launcher.foreground_desktop", return_value=True) as foreground,
            patch("launcher._browser_handoff") as new_handoff,
            patch("launcher._open_browser") as open_browser,
        ):
            open_window("fixture-never-used")
        foreground.assert_called_once_with(self.directory, server=(17, 19))
        new_handoff.assert_not_called()
        open_browser.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows shortcut COM fixture")
    def test_native_shortcut_has_ctrl_shift_space_and_stays_idempotent(self):
        from comtypes.client import CreateObject

        desk = self.directory / "Desktop"
        desk.mkdir()
        native = CreateObject("WScript.Shell", dynamic=True)
        fixture = SimpleNamespace(SpecialFolders=SimpleNamespace(Item=lambda name: str(desk)),
                                  CreateShortcut=native.CreateShortcut)
        with patch("comtypes.client.CreateObject", return_value=fixture):
            link = install_shortcut()
            first = link.stat().st_mtime_ns
            self.assertEqual(install_shortcut(), link)
        self.assertEqual(link.parent, desk)
        self.assertEqual(link.stat().st_mtime_ns, first)
        shortcut = native.CreateShortcut(str(link))
        self.assertEqual(shortcut.Hotkey.casefold(), "ctrl+shift+space")
        self.assertEqual(Path(shortcut.TargetPath).resolve(), TARGET.resolve())
        self.assertEqual(Path(shortcut.WorkingDirectory).resolve(), LAUNCHER.parent.resolve())
        self.assertIn(str(ENTRY_POINT), shortcut.Arguments)
        self.assertTrue(shortcut.Arguments.startswith("-E -s -X utf8 "))
