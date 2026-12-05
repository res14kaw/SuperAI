"""Windows vault and extension tests using deterministic network fixtures."""

import json
import os
import socket
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet

from connection_providers import (
    ConnectionError,
    ProviderResponse,
    endpoint,
    request_http,
)
from connections_hub import ConnectionsHub, _dpapi
from tools import Workspace

ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//SuperAI//Tests//EN
BEGIN:VEVENT
UID:test@example.org
DTSTAMP:20260101T090000Z
DTSTART:20270101T090000Z
DTEND:20270101T100000Z
SUMMARY:Daily planning
RRULE:FREQ=DAILY;COUNT=3
END:VEVENT
END:VCALENDAR
"""
GITHUB_TOKEN = "github_pat_fixture_token_0000"
EMAIL_SECRET = "fixtureappsecret"
REST_KEY = "fixtureRestApiKey"


def json_response(value, status=200):
    return ProviderResponse(status, json.dumps(value).encode("utf-8"))


@unittest.skipUnless(os.name == "nt", "Windows DPAPI is required for the live local vault")
class ConnectionsTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = Workspace(self.state / "workspace")
        self.hub = ConnectionsHub(self.state, self.workspace)

    def save_email(self, provider="gmail"):
        return self.hub.save("email", "Mailbox", {"provider": provider, "address": "you@example.org", "password": EMAIL_SECRET}, test=False)

    def save_custom(self, method="GET"):
        return self.hub.save("custom", "Status API", {"url": "https://api.example.org/v1/status?auth=privateQuerySecret",
                             "method": method, "api_key": REST_KEY, "auth_header": "X-API-Key", "auth_prefix": ""}, test=False)

    def test_current_user_dpapi_wraps_fernet_and_save_survives_restart(self):
        record = self.save_email()
        vault = self.state / "connections.enc"
        wrapped = (self.state / ".superai_secret.key").read_bytes()
        seal = vault.read_bytes()
        self.assertNotIn(EMAIL_SECRET.encode(), seal)
        self.assertNotIn(EMAIL_SECRET.encode(), wrapped)
        self.assertNotIn(EMAIL_SECRET, json.dumps(record))
        with self.assertRaises((ValueError, TypeError)):
            Fernet(wrapped)
        key = _dpapi(wrapped, protect=False)
        self.assertIn(EMAIL_SECRET.encode(), Fernet(key).decrypt(seal))
        reopened = ConnectionsHub(self.state, self.workspace)
        self.assertEqual(reopened.get(record["id"]), record)
        self.assertEqual(reopened.list(), [record])
        tampered = seal[:-20] + b"C" * 20
        vault.write_bytes(tampered)
        with self.assertRaisesRegex(ConnectionError, "verified or decrypted"):
            reopened.list()

    def test_edits_retain_omitted_secrets_only_for_same_destination(self):
        original = self.save_custom()
        identifier = original["id"]
        renamed = self.hub.save("custom", "Renamed", {}, connection_id=identifier, test=False)
        self.assertTrue(renamed["has_secret"])
        self.assertNotIn("url", renamed["config"])
        self.assertEqual(renamed["endpoint_hint"], "api.example.org")
        with self.assertRaisesRegex(ConnectionError, "Re-enter"):
            self.hub.save("custom", "Renamed", {"url": "https://other.example.org/new"}, connection_id=identifier, test=False)
        self.assertEqual(self.hub.get(identifier), renamed)
        updated = self.hub.save("custom", "Renamed", {"url": "https://other.example.org/new", "api_key": "newFixtureKey"},
                                connection_id=identifier, test=False)
        self.assertEqual(updated["endpoint_hint"], "other.example.org")

    def test_disabled_or_edited_record_invalidates_previous_operation(self):
        record = self.save_email()
        identifier = record["id"]
        params = {"to": ["recipient@example.org"], "subject": "Hello", "text": "Approved body"}
        prepared = self.hub.prepare(identifier, "send_email", params)
        self.hub.set_enabled(identifier, False)
        self.assertEqual(self.hub.tool_specs(), [])
        self.hub.set_enabled(identifier, True)
        with patch("connections_hub.execute_provider") as execute:
            with self.assertRaisesRegex(ConnectionError, "changed after preparation"):
                self.hub.execute(prepared, approved=True)
            execute.assert_not_called()
        self.assertTrue(self.hub.delete(identifier))
        self.assertIsNone(self.hub.get(identifier))

    def test_smtp_send_is_exact_approved_once_and_no_headers_can_be_injected(self):
        record = self.save_email()
        receiver = "recipient@example.org"
        args = {"to": [receiver], "subject": "Hello", "text": "Only the original text."}
        prepared = self.hub.prepare(record["id"], "send_email", args)
        self.assertTrue(prepared.needs_approval)
        self.assertEqual(json.loads(prepared.preview)["to"], [receiver])
        self.assertNotIn(EMAIL_SECRET, prepared.preview)
        args["text"] = "Modified after approval preview."
        with patch("connection_providers._smtp_session") as smtp:
            client = smtp.return_value.__enter__.return_value
            client.send_message.return_value = {}
            with self.assertRaisesRegex(ConnectionError, "Approve"):
                self.hub.execute(prepared)
            forged = replace(prepared, _payload='{"text":"forged"}')
            with self.assertRaisesRegex(ConnectionError, "no longer valid"):
                self.hub.execute(forged, approved=True)
            smtp.assert_not_called()
            self.assertEqual(self.hub.execute(prepared, approved=True), {"status": "accepted", "recipient_count": 1})
            message = client.send_message.call_args.args[0]
            self.assertEqual(message.get_content().strip(), "Only the original text.")
            self.assertEqual(client.send_message.call_args.kwargs["to_addrs"], [receiver])
            with self.assertRaisesRegex(ConnectionError, "already attempted"):
                self.hub.execute(prepared, approved=True)
            client.send_message.assert_called_once()
        with self.assertRaises(ConnectionError):
            self.hub.prepare(record["id"], "send_email", {**args, "subject": "hello\nBcc: test@example.org"})

    def test_mail_test_uses_read_only_imap_and_validated_starttls(self):
        mail = self.save_email()
        with patch("connection_providers._PinnedIMAP") as imap, patch("connection_providers._PinnedSMTP") as smtp:
            reader = imap.return_value.__enter__.return_value
            sender = smtp.return_value.__enter__.return_value
            reader.noop.return_value = ("OK", [])
            sender.noop.return_value = (250, b"OK")
            sender.quit.side_effect = OSError("Connection closed after accepted response")
            status = self.hub.test(mail["id"])
            self.assertEqual(status["status"], "connected")
            self.assertEqual(imap.call_args.args, ("imap.gmail.com", 993))
            self.assertEqual(smtp.call_args.args, ("smtp.gmail.com", 587))
            self.assertEqual(sender.mock_calls[0][0], "starttls")
            sender.login.assert_called_once_with("you@example.org", EMAIL_SECRET)
            sender.send_message.assert_not_called()
            sender.close.assert_called_once()
            reader.select.return_value = ("OK", [])
            raw_message = b"From: Person <a@example.org>\r\nSubject: Sample\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nHello there."
            reader.uid.side_effect = [("OK", [b"9 10"]), ("OK", [(b"10", raw_message)])]
            result = self.hub.execute(self.hub.prepare(mail["id"], "read_email", {"limit": 1}))
            reader.select.assert_called_once_with("INBOX", readonly=True)
            self.assertIn("BODY.PEEK", reader.uid.call_args.args[2])
            self.assertEqual(result["messages"][0]["text"], "Hello there.")

    def test_outlook_uses_xoauth2_and_outlook_hosts(self):
        mail = self.save_email("outlook")
        with patch("connection_providers._PinnedIMAP") as imap, patch("connection_providers._PinnedSMTP") as smtp:
            reader = imap.return_value.__enter__.return_value
            sender = smtp.return_value.__enter__.return_value
            reader.noop.return_value = ("OK", [])
            sender.noop.return_value = (250, b"OK")
            self.hub.test(mail["id"])
            self.assertEqual(imap.call_args.args, ("outlook.office365.com", 993))
            self.assertEqual(smtp.call_args.args, ("smtp-mail.outlook.com", 587))
            self.assertEqual(reader.authenticate.call_args.args[0], "XOAUTH2")
            self.assertEqual(sender.auth.call_args.args[0], "XOAUTH2")
            self.assertIn(EMAIL_SECRET.encode(), reader.authenticate.call_args.args[1](b""))
            reader.login.assert_not_called()
            sender.login.assert_not_called()

    def test_github_commit_uses_only_approved_workspace_snapshot_and_branch(self):
        record = self.hub.save("github", "Repo", {"token": GITHUB_TOKEN}, test=False)
        self.workspace.write("src/main.py", "print('approved content')\n")
        params = {"repo": "owner/repo", "branch": "superai/fix", "base": "main", "title": "Approved update", "paths": ["src/main.py"]}
        prepared = self.hub.prepare(record["id"], "push_pr", params)
        self.assertIn("approved content", prepared.preview)
        self.workspace.write("src/main.py", "print('changed after prepare')\n")
        base, tree, new_tree, commit = (character * 40 for character in "abcd")
        responses = [ProviderResponse(404, b""), json_response({"object": {"sha": base}}), json_response({"tree": {"sha": tree}}),
                     json_response({"sha": new_tree}), json_response({"sha": commit}), ProviderResponse(201, b""),
                     json_response({"number": 1, "html_url": "https://github.com/owner/repo/pull/1"})]
        with patch("connection_providers.request_http", side_effect=responses) as request:
            with self.assertRaises(ConnectionError):
                self.hub.execute(prepared)
            request.assert_not_called()
            result = self.hub.execute(prepared, approved=True)
        self.assertEqual(result["status"], "opened")
        self.assertEqual(result["commit"], commit)
        self.assertTrue(all(call.args[1].startswith("https://api.github.com/repos/owner/repo/") for call in request.call_args_list))
        tree_body = request.call_args_list[3].kwargs["body"]
        self.assertEqual(tree_body["tree"][0]["content"], "print('approved content')\n")
        self.assertEqual(request.call_args_list[5].kwargs["body"], {"ref": "refs/heads/superai/fix", "sha": commit})
        with self.assertRaises(ConnectionError):
            self.hub.prepare(record["id"], "push_pr", {**params, "paths": ["../superai.db"]})

    def test_custom_read_uses_only_exact_fixed_url_and_redacts_echoed_credentials(self):
        record = self.save_custom()
        for invalid in ({"body": {"private": "text"}}, {"params": {"private": "text"}}, {"url": "https://other.example.org"}):
            with self.assertRaisesRegex(ConnectionError, "outside"):
                self.hub.prepare(record["id"], "call", invalid)
        ready = self.hub.prepare(record["id"], "call", {})
        self.assertFalse(ready.needs_approval)
        fake_body = f"API response references {REST_KEY} and privateQuerySecret".encode()
        with patch("connection_providers.request_http", return_value=ProviderResponse(200, fake_body)) as request:
            result = self.hub.execute(ready)
        self.assertEqual(request.call_args.args, ("GET", "https://api.example.org/v1/status?auth=privateQuerySecret"))
        self.assertEqual(request.call_args.kwargs["headers"], {"X-API-Key": REST_KEY})
        self.assertIsNone(request.call_args.kwargs["body"])
        self.assertEqual(result["text"], "API response references [redacted] and [redacted]")

    def test_custom_mutation_binds_exact_body_and_does_not_test_a_write(self):
        record = self.save_custom("PATCH")
        with patch("connection_providers.request_http", return_value=ProviderResponse(405, b"")) as request:
            tested = self.hub.test(record["id"])
        self.assertEqual(tested["status"], "untested")
        self.assertEqual(request.call_args.args[0], "HEAD")
        options = {"body": {"message": "reviewed"}}
        prepared = self.hub.prepare(record["id"], "call", options)
        view = json.loads(prepared.preview)
        self.assertEqual((view["destination"], view["method"], view["body"]), ("api.example.org", "PATCH", options["body"]))
        options["body"]["message"] = "updated after review"
        with patch("connection_providers.request_http", return_value=ProviderResponse(204, b"")) as request:
            with self.assertRaises(ConnectionError):
                self.hub.execute(prepared)
            request.assert_not_called()
            self.hub.execute(prepared, approved=True)
        self.assertEqual(request.call_args.kwargs["body"], {"message": "reviewed"})
        stored = self.hub.get(record["id"])
        if stored is None:
            self.fail("The tested custom connection was not saved.")
        self.assertEqual(stored["status"], "connected")

    def test_slack_discord_and_telegram_never_notify_on_connect_test(self):
        slack = self.hub.save("slack", "Slack test", {"url": "https://hooks.slack.com/services/AAA/BBB/fixtureToken1"}, test=False)
        discord = self.hub.save("discord", "Discord test", {"url": "https://discord.com/api/webhooks/123/fixtureToken2"}, test=False)
        telegram = self.hub.save("telegram", "Telegram test", {"token": "1234:fixtureToken3_long", "chat_id": "-100456"}, test=False)
        responses = [json_response({"id": "123"}), json_response({"ok": True})]
        with patch("connection_providers.request_http", side_effect=responses) as request:
            self.assertEqual(self.hub.test(slack["id"])["status"], "untested")
            self.assertEqual(self.hub.test(discord["id"])["status"], "connected")
            self.assertEqual(self.hub.test(telegram["id"])["status"], "connected")
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "GET"])
        self.assertTrue(request.call_args.args[1].endswith("/getMe"))
        prepared = self.hub.prepare(discord["id"], "notify", {"text": "Task complete @everyone"})
        self.assertNotIn("fixtureToken2", prepared.preview)
        with patch("connection_providers.request_http", return_value=ProviderResponse(204, b"")) as request:
            with self.assertRaises(ConnectionError):
                self.hub.execute(prepared)
            request.assert_not_called()
            self.assertEqual(self.hub.execute(prepared, approved=True), {"status": "delivered"})
        self.assertEqual(request.call_args.kwargs["body"]["allowed_mentions"], {"parse": []})

    def test_ics_and_caldav_return_recurrences_without_write_capability(self):
        self.workspace.write("calendar.ics", ICS.decode("utf-8"))
        local = self.hub.save("calendar", "ICS file", {"provider": "ics", "path": "calendar.ics"})
        caldav = self.hub.save("calendar", "Work calendar", {"provider": "caldav", "url": "https://dav.example.org/schedule/",
                               "username": "you", "password": "davFixturePassword"}, test=False)
        args = {"start": "2027-01-01T00:00:00Z", "end": "2027-01-04T00:00:00Z"}
        results = self.hub.execute(self.hub.prepare(local["id"], "list_events", args))
        self.assertEqual(len(results["events"]), 3)
        self.assertEqual(results["events"][1]["start"], "2027-01-02T09:00:00+00:00")
        with self.assertRaises(ConnectionError):
            self.hub.prepare(caldav["id"], "create_reminder", {"title": "No external writes", "at": args["end"]})
        xml = b'<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><c:calendar-data>' + ICS + b'</c:calendar-data></d:multistatus>'
        with patch("connection_providers.request_http", return_value=ProviderResponse(207, xml)) as request:
            self.assertEqual(self.hub.execute(self.hub.prepare(caldav["id"], "list_events", args)), results)
        self.assertEqual(request.call_args.args[0], "REPORT")
        self.assertIn(b'20270104T000000Z', request.call_args.kwargs["content"])

    def test_local_reminders_persist_and_can_be_dismissed(self):
        calendar = self.hub.save("calendar", "Local schedule", {"provider": "local"})
        prepared = self.hub.prepare(calendar["id"], "create_reminder", {"title": "Upcoming", "text": "Local detail",
                                    "at": (datetime.now(UTC) + timedelta(days=1)).isoformat()})
        self.assertFalse(prepared.needs_approval)
        reminder = self.hub.execute(prepared)
        self.hub.execute(prepared)
        reopened = ConnectionsHub(self.state)
        self.assertEqual(reopened.due_reminders(), [])
        result = reopened.execute(reopened.prepare(calendar["id"], "list_events", {}))
        self.assertEqual(len(result["events"]), 1)
        with closing(sqlite3.connect(self.state / "superai.db")) as database, database:
            database.execute("UPDATE reminders SET at = ?", ("2000-01-01T00:00:00+00:00",))
        due = reopened.due_reminders()
        self.assertEqual(due[0]["title"], "Upcoming")
        self.assertTrue(reopened.dismiss_reminder(reminder["id"]))
        self.assertFalse(reopened.dismiss_reminder(reminder["id"]))
        self.assertEqual(reopened.due_reminders(), [])


class PublicTransportTests(unittest.TestCase):
    def test_custom_endpoints_reject_unsafe_url_syntax(self):
        for url in ("https://localhost/", "https://127.0.0.1/api", "https://[::1]/", "http://api.example.org/",
                    "https://user:password@api.example.org/", "https://api.example.org/#metadata", "https://api.example.org:0/",
                    "https://api.example.org\\service"):
            with self.subTest(url=url), self.assertRaises(ConnectionError):
                endpoint(url)

    def test_transport_preserves_endpoint_and_pins_public_dns_without_following_redirect(self):
        requests = []

        def receive(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://other.example.org/redirect"})

        client = httpx.Client
        ip = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 8443))
        with (
            patch("web_tools.socket.getaddrinfo", return_value=[ip]),
            patch("connection_providers.httpx.Client", side_effect=lambda **options: client(transport=httpx.MockTransport(receive), **options)),
            self.assertRaisesRegex(ConnectionError, "redirected"),
        ):
            request_http("POST", "https://api.example.org:8443/webhook", headers={"Authorization": "Bearer fixture"}, body={"ping": True})
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.host, "8.8.8.8")
        self.assertEqual(requests[0].headers["host"], "api.example.org:8443")
        self.assertEqual(requests[0].extensions["sni_hostname"], "api.example.org")
        self.assertEqual(json.loads(requests[0].content), {"ping": True})

    def test_transport_blocks_nonpublic_resolution_before_attaching_credentials(self):
        private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.168.1.10", 443))
        with patch("web_tools.socket.getaddrinfo", return_value=[private]), patch("connection_providers.httpx.Client") as client:
            with self.assertRaisesRegex(ConnectionError, "public address"):
                request_http("GET", "https://api.example.org/private", headers={"Authorization": "Bearer fixture"})
            client.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
