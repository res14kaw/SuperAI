"""Exercise rolling vault archives without opening any installed SuperAI data."""

from __future__ import annotations

import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from zipfile import ZipFile

from connections_hub import ConnectionsHub
from vault_backup import VaultBackupError, create_vault_backup


class VaultBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.state = self.root / "app"
        self.state.mkdir()
        self.backups = self.root / "backups"
        self.config = self.state / "mcp_servers.json"
        self.config.write_bytes(b'{"fixture":true}')
        self.database = self.state / "superai.db"
        live = sqlite3.connect(self.database)
        self.addCleanup(live.close)
        self.live = live
        self.live.execute("PRAGMA journal_mode=WAL")
        self.live.execute("PRAGMA wal_autocheckpoint=0")
        self.live.execute("CREATE TABLE messages (text TEXT)")
        self.live.commit()
        self.live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.live.execute("INSERT INTO messages VALUES (?)", ("Synthetic message in the live WAL.",))
        self.live.commit()

    def backup(self):
        return create_vault_backup(self.state, config_path=self.config, backup_dir=self.backups)

    def test_includes_committed_wal_and_exact_vault_members(self):
        ciphertext = b"fixture vault ciphertext"
        wrapped_key = b"fixture machine-wrapped key"
        (self.state / "connections.enc").write_bytes(ciphertext)
        (self.state / ".superai_secret.key").write_bytes(wrapped_key)
        self.assertGreater(self.database.with_name("superai.db-wal").stat().st_size, 0)
        receipt = self.backup()
        self.assertEqual(receipt["retained"], 1)
        self.assertEqual(receipt["omitted"], [])
        with ZipFile(self.backups / receipt["filename"]) as archive:
            self.assertEqual(set(archive.namelist()), {"superai.db", "connections.enc", ".superai_secret.key", "mcp_servers.json"})
            self.assertEqual(archive.read("connections.enc"), ciphertext)
            self.assertEqual(archive.read(".superai_secret.key"), wrapped_key)
            self.assertEqual(archive.read("mcp_servers.json"), self.config.read_bytes())
            snapshot = self.root / "restored.db"
            snapshot.write_bytes(archive.read("superai.db"))
        with closing(sqlite3.connect(snapshot)) as restored:
            self.assertEqual(restored.execute("SELECT text FROM messages").fetchall(), [("Synthetic message in the live WAL.",)])
            self.assertEqual(restored.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_first_run_records_missing_vault_and_retains_existing_on_failed_backup(self):
        receipt = self.backup()
        self.assertEqual(set(receipt["omitted"]), {"connections.enc", ".superai_secret.key"})
        initial = self.backups / receipt["filename"]
        with ZipFile(initial) as archive:
            self.assertEqual(set(archive.namelist()), {"superai.db", "mcp_servers.json"})
        (self.state / "connections.enc").write_bytes(b"orphaned synthetic ciphertext")
        with self.assertRaisesRegex(VaultBackupError, "vault key is missing"):
            self.backup()
        self.assertEqual(list(self.backups.glob("*.zip")), [initial])
        self.assertFalse(list(self.backups.glob(".superai-vault-*")))

    def test_rolling_limit_applies_across_concurrent_requests(self):
        initial = self.backup()
        unrelated = self.backups / "other-backup.zip"
        unrelated.write_bytes(b"fixture file outside rotation")
        with ThreadPoolExecutor(max_workers=4) as workers:
            subsequent = list(workers.map(lambda _: self.backup(), range(8)))
        names = sorted(item["filename"] for item in [initial, *subsequent])
        self.assertEqual(sorted(path.name for path in self.backups.glob("superai-vault-*.zip")), names[-5:])
        self.assertEqual(unrelated.read_bytes(), b"fixture file outside rotation")

    def test_backup_uses_same_lock_as_connection_updates(self):
        key = self.state / ".superai_secret.key"
        vault = self.state / "connections.enc"
        editing = Event()
        allow_save = Event()

        def edit() -> None:
            with ConnectionsHub(self.state).backup_lock():
                key.write_bytes(b"new synthetic key")
                editing.set()
                if not allow_save.wait(5):
                    raise AssertionError("Connection update was not allowed to finish.")
                vault.write_bytes(b"new synthetic ciphertext")

        with ThreadPoolExecutor(max_workers=2) as workers:
            writer = workers.submit(edit)
            self.assertTrue(editing.wait(5))
            request = workers.submit(self.backup)
            try:
                with self.assertRaises(TimeoutError):
                    request.result(timeout=0.25)
            finally:
                allow_save.set()
            writer.result(timeout=15)
            receipt = request.result(timeout=15)
        with ZipFile(self.backups / receipt["filename"]) as archive:
            self.assertEqual(archive.read(key.name), b"new synthetic key")
            self.assertEqual(archive.read(vault.name), b"new synthetic ciphertext")

    def test_existing_unprotected_directory_is_rejected(self):
        self.backups.mkdir(mode=0o755)
        if os.name != "nt":
            self.backups.chmod(0o755)
        with self.assertRaisesRegex(VaultBackupError, "private"):
            self.backup()
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_backup_directory_cannot_overlap_installation(self):
        with self.assertRaisesRegex(VaultBackupError, "separate"):
            create_vault_backup(self.state, config_path=self.config, backup_dir=self.state / "vault")
        self.assertFalse((self.state / "vault").exists())


if __name__ == "__main__":
    unittest.main()
