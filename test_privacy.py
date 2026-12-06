"""Routing controls and durable provenance for private tool results."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from agents import connected_events
from backup import create_backup, restore_backup
from connections_hub import ConnectionError, ConnectionsHub
from database import Database
from privacy import DEFAULT_REDACTOR, chat_history_for_prompt, decide_routing


class RoutingPrivacyTests(unittest.TestCase):
    def test_public_requests_and_explicit_override(self):
        settings = {"mode": "auto", "message": "Hello", "redactor": DEFAULT_REDACTOR, "has_documents": False, "agent": False}
        public = decide_routing(**settings)
        self.assertTrue(public.allow_cloud)
        self.assertFalse(public.exclude_local_context)

        restricted = settings | {"private_locked": True}
        self.assertFalse(decide_routing(**restricted).allow_cloud)
        overridden = restricted | {"cloud_override": True}
        decision = decide_routing(**overridden)
        self.assertTrue(decision.allow_cloud)
        self.assertTrue(decision.exclude_local_context)

        for blocked in ({"mode": "offline"}, {"has_attachment": True}, {"has_documents": True}, {"agent": True},
                        {"message": "Read my inbox"}, {"message": "My API key is api_token_value, api_key=fixture_secret"}):
            with self.subTest(blocked=blocked):
                self.assertFalse(decide_routing(**(overridden | blocked)).allow_cloud)

    def test_public_prompt_omits_private_and_sourced_history(self):
        public = {"role": "user", "content": "Public question", "cloud_safe": True}
        reply = {"role": "assistant", "content": "Earlier answer", "cloud_safe": True}
        sourced = {**reply, "content": "Old weather brief", "sources": [{"external": True}]}
        wrapped = {**reply, "content": "<untrusted_external_data>Old tool output</untrusted_external_data>"}
        private = {**public, "content": "Local conversation", "cloud_safe": False}
        history = [public, reply, sourced, wrapped, private]
        self.assertEqual(chat_history_for_prompt(history, public_only=True, previously_quarantined=False), [public, reply])
        self.assertEqual(chat_history_for_prompt(history, public_only=True, previously_quarantined=True), [public])

    def test_override_persists_and_new_access_revokes_it(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.db"
            database = Database(path)
            try:
                identifier = database.create_thread()["id"]
                local_message = database.add_message(identifier, "user", "Locally retained fixture")
                self.assertIs(local_message["cloud_safe"], False)
                database.add_document(identifier, "fixture.txt", ["Fixture reference text."])
                thread = database.get_thread(identifier)
                assert thread is not None
                self.assertFalse(thread["private_locked"])
                self.assertTrue(database.lock_private_thread(identifier))
                database.quarantine_thread(identifier)
                database.set_cloud_override(identifier)
            finally:
                database.close()
            database = Database(path)
            try:
                thread = database.get_thread(identifier)
                assert thread is not None
                self.assertTrue(thread["private_locked"])
                self.assertTrue(thread["quarantined"])
                self.assertTrue(thread["cloud_override"])
                self.assertTrue(database.lock_private_thread(identifier))
                self.assertFalse(database.lock_private_thread(identifier))
                updated = database.get_thread(identifier)
                assert updated is not None
                self.assertTrue(updated["private_locked"])
                self.assertTrue(updated["quarantined"])
                self.assertFalse(updated["cloud_override"])
            finally:
                database.close()

    def test_backup_restores_provenance_without_transferring_cloud_permission(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            database = Database(state / "superai.db")
            try:
                hub = ConnectionsHub(state)
                identifier = database.create_thread()["id"]
                database.lock_private_thread(identifier)
                database.quarantine_thread(identifier)
                database.set_cloud_override(identifier)
                backup = create_backup(database, hub)
                restore_backup(backup, database, hub)
                restored = database.get_thread(identifier)
                assert restored is not None
                self.assertTrue(restored["private_locked"])
                self.assertTrue(restored["quarantined"])
                self.assertFalse(restored["cloud_override"])
            finally:
                database.close()


class ConnectedPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_privacy_is_recorded_only_after_private_data_is_returned(self):
        cases = (
            ("read_email", {"messages": [{"subject": "Example subject"}]}, None, False, True),
            ("list_events", {"events": [{"start": "2030-01-02"}]}, None, False, True),
            ("read_email", {"messages": []}, None, False, False),
            ("list_events", {"events": [{"title": ""}]}, None, False, False),
            ("read_email", {"messages": [{"subject": "Example subject"}]}, None, True, False),
            ("read_email", {}, ConnectionError("Fixture provider failure"), False, False),
            ("send_email", {"status": "accepted"}, None, False, False),
        )
        for action, result, error, cancelled, private in cases:
            with self.subTest(action=action, result=result, error=error, cancelled=cancelled):
                hub = Mock()
                hub.prepare.return_value = SimpleNamespace(needs_approval=False)
                hub.execute.return_value = result
                hub.execute.side_effect = error
                lock = Mock(return_value=True)
                step = SimpleNamespace(connection_id="fixture", tool=action, arguments={})
                events = [event async for event in connected_events(
                    hub, None, {("fixture", action): "Fixture"}, step,
                    cancellation=SimpleNamespace(cancelled=cancelled), lock_private=lock,
                )]
                self.assertEqual(hub.execute.called, not cancelled)
                self.assertEqual(lock.called, private)
                lock_frames = [index for index, (event, _) in enumerate(events) if event == "privacy"]
                self.assertEqual(bool(lock_frames), private)
                if private:
                    self.assertLess(lock_frames[0], len(events) - 1)
                    self.assertEqual(events[-1], ("extension_result", result))
