"""Temporary-file tests for Settings archive validation and recovery."""

from __future__ import annotations

import io
import os
import sqlite3
import stat
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backup import (
    BackupError,
    create_backup,
    recover_interrupted_restore,
    restore_backup,
)
from connections_hub import ConnectionsHub
from database import Database


def _members(payload: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return {item.filename: archive.read(item) for item in archive.infolist()}


def _archive(*members: tuple[str | zipfile.ZipInfo, bytes]) -> bytes:
    with io.BytesIO() as buffer:
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, payload in members:
                archive.writestr(name, payload)
        return buffer.getvalue()


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name)
        self.db = Database(self.state / "superai.db")
        self.addCleanup(lambda: self.db.close())
        self.hub = ConnectionsHub(self.state)

    def test_wal_backup_restore_keeps_interrupted_history_and_search(self):
        thread = self.db.create_thread("Searchable résumé")
        self.db.add_message(thread["id"], "assistant", "Saved earlier text", interrupted=True)
        self.db.add_document(thread["id"], "notes.txt", ["project context"])

        payload = create_backup(self.db, self.hub)
        members = _members(payload)
        self.assertEqual(set(members), {"superai.db"})
        with closing(sqlite3.connect(":memory:")) as copy:
            copy.deserialize(members["superai.db"])
            self.assertEqual(copy.execute("SELECT count(*) FROM messages").fetchone()[0], 1)
        self.db.create_thread("Created after export")

        self.assertEqual(restore_backup(payload, self.db, self.hub), {"restored": True, "vault_restored": False})
        self.assertEqual(len(self.db.list_threads()), 1)
        self.assertEqual(self.db.list_threads("résumé")[0]["id"], thread["id"])
        self.assertTrue(self.db.list_messages(thread["id"])[0]["interrupted"])
        self.assertEqual(self.db.list_documents(thread["id"])[0]["name"], "notes.txt")

    def test_rejects_unsafe_members_and_an_unexpected_database_schema(self):
        self.db.create_thread("Keep this record")
        db = _members(create_backup(self.db, self.hub))["superai.db"]
        linked_db = zipfile.ZipInfo("superai.db")
        linked_db.create_system = 3
        linked_db.external_attr = (stat.S_IFLNK | 0o600) << 16
        altered = self.state / "altered.sqlite"
        altered.write_bytes(db)
        with sqlite3.connect(altered) as foreign:
            foreign.execute("CREATE TABLE unexpected (value TEXT)")
        foreign.close()

        for candidate in (
            b"not-a-zip",
            _archive(("superai.db", db), ("unexpected/extra.txt", b"fixture")),
            _archive(("unexpected.db", db)),
            _archive((linked_db, db)),
            _archive(("superai.db", altered.read_bytes())),
        ):
            with self.subTest(size=len(candidate)), self.assertRaises(BackupError):
                restore_backup(candidate, self.db, self.hub)
        self.assertEqual(self.db.list_threads()[0]["title"], "Keep this record")
        self.assertFalse(recover_interrupted_restore(self.db, self.hub))

    @unittest.skipUnless(os.name == "nt", "User-scoped Windows vault verification")
    def test_encrypted_vault_roundtrip_preserves_no_plaintext_credentials(self):
        sensitive = "fixture-connection-" + "A" * 24
        item = self.hub.save("github", "Backup fixture", {"token": sensitive}, test=False)
        thread = self.db.create_thread("Fixture thread")
        self.db.add_message(thread["id"], "user", f"A previous message contains {sensitive}.")
        cipher = (self.state / "connections.enc").read_bytes()

        payload = create_backup(self.db, self.hub)
        members = _members(payload)
        self.assertEqual(set(members), {"superai.db", "connections.enc"})
        self.assertEqual(members["connections.enc"], cipher)
        self.assertNotIn(sensitive.encode(), members["superai.db"])
        self.hub.delete(item["id"])

        self.assertTrue(restore_backup(payload, self.db, self.hub)["vault_restored"])
        self.assertEqual(self.hub.list()[0]["id"], item["id"])
        self.assertNotIn(sensitive, str(self.db.list_messages(thread["id"])[0]["content"]))

    @unittest.skipUnless(os.name == "nt", "User-scoped Windows vault verification")
    def test_no_vault_preserves_connections_and_mismatched_key_is_rejected(self):
        db_only = create_backup(self.db, self.hub)
        item = self.hub.save("github", "Keep connection", {"token": "fixture-current-key"}, test=False)
        self.assertFalse(restore_backup(db_only, self.db, self.hub)["vault_restored"])
        other = self.state / "other-instance"
        other_db = Database(other / "superai.db")
        try:
            other_hub = ConnectionsHub(other)
            other_hub.save("github", "Other local key", {"token": "fixture-different-key"}, test=False)
            archive = create_backup(other_db, other_hub)
        finally:
            other_db.close()
        with self.assertRaises(BackupError):
            restore_backup(archive, self.db, self.hub)
        self.assertEqual(self.hub.list()[0]["id"], item["id"])

    @unittest.skipUnless(os.name == "nt", "Windows vault rollback and recovery")
    def test_failed_vault_write_and_restarted_recovery_preserve_previous_state(self):
        saved = self.hub.save("github", "Saved fixture", {"token": "fixture-saved-connection"}, test=False)
        self.db.create_thread("Saved chat")
        payload = create_backup(self.db, self.hub)
        self.hub.set_enabled(saved["id"], False)
        self.db.create_thread("Keep this after recovery")

        with patch.object(self.hub, "write_backup_vault", side_effect=OSError("fixture")), self.assertRaises(BackupError):
            restore_backup(payload, self.db, self.hub)
        self.assertEqual(len(self.db.list_threads()), 2)
        self.assertFalse(recover_interrupted_restore(self.db, self.hub))

        with patch.object(self.hub, "write_backup_vault", side_effect=SystemExit), self.assertRaises(SystemExit):
            restore_backup(payload, self.db, self.hub)
        self.db.close()
        self.db = Database(self.state / "superai.db")
        self.assertTrue(recover_interrupted_restore(self.db, self.hub))
        self.assertEqual(len(self.db.list_threads()), 2)
        self.assertFalse(self.hub.list()[0]["enabled"])
        self.assertFalse(recover_interrupted_restore(self.db, self.hub))


if __name__ == "__main__":
    unittest.main()
