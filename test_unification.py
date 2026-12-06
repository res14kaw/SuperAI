"""Focused verification of key handoff and the unified defensive tools."""

import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from connections_hub import ConnectionsHub
from intent_router import defensive_intent, defensive_target_matches
from legacy_key_import import read_legacy_keys
from mcp_bridge import MCPBridge, MCPError
from tools import Workspace


class UnifiedKeyTests(unittest.TestCase):
    def test_supported_keys_are_deduplicated_encrypted_and_unconfirmed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            env = root / ".env"
            google = "AIza" + "sample-google-key" * 2
            router = "sk-or-v1-" + "sample-router-key" * 2
            unwanted = "sk-or-v1-" + "unrelated-host-key" * 2
            env.write_text(f"GOOGLE_API_KEY='{google}'\nUNUSED_COMMAND=$(invalid)\n", encoding="utf-8")
            database = root / "webui.db"
            with closing(sqlite3.connect(database)) as db:
                db.execute("CREATE TABLE config(key TEXT PRIMARY KEY, value TEXT)")
                db.executemany("INSERT INTO config VALUES (?, ?)", (
                    ("openai.api_base_urls", json.dumps(["https://openrouter.ai/api/v1", "https://unrelated.invalid/v1"])),
                    ("openai.api_keys", json.dumps([router, unwanted])),
                ))
                db.commit()
            keys = read_legacy_keys(env, database)
            self.assertEqual(keys, (("gemini", google), ("openrouter", router)))
            hub = ConnectionsHub(root / "state")
            with patch("connections_hub.test_provider") as network:
                self.assertEqual(hub.import_legacy_cloud_keys(keys), 2)
                self.assertEqual(hub.import_legacy_cloud_keys(keys), 0)
            network.assert_not_called()
            records = hub.list()
            self.assertTrue(all(not item["enabled"] and item["has_secret"] for item in records))
            self.assertEqual(hub.cloud_providers(), [])
            view = json.dumps(records)
            self.assertNotIn(google, view)
            self.assertNotIn(router, view)
            with hub.backup_lock():
                vault = hub.backup_vault_payload()
                assert vault is not None
                self.assertNotIn(google.encode(), vault)
                self.assertNotIn(router.encode(), vault)
                self.assertEqual(set(hub.backup_vault_secrets(vault)), {google, router})


class DefensiveMCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = Workspace(self.directory / "workspace")
        self.bridge = MCPBridge(self.directory, self.workspace)
        self.addAsyncCleanup(self.bridge.close)

    async def test_lookup_requires_public_target_and_explicit_approval(self):
        operations = await self.bridge.discover("osint_defense")
        self.assertEqual(len(operations["tools"]), 8)
        self.assertEqual(defensive_intent("Check the WHOIS for example.com"), "rdap_domain")
        self.assertEqual(defensive_intent("Audit my code for security."), "audit_workspace_code")
        self.assertTrue(defensive_target_matches("dns_lookup", {"domain": "example.com"}, "Read DNS for example.com."))
        self.assertFalse(defensive_target_matches("dns_lookup", {"domain": "example.com"}, "Read DNS for unrelated.example.com."))
        with self.assertRaises(MCPError):
            self.bridge.prepare("osint_defense", "dns_lookup", {"domain": "cache.internal"})
        with self.assertRaises(MCPError):
            self.bridge.prepare("osint_defense", "dns_lookup", {"domain": "example.com"}, offline=True)
        action = self.bridge.prepare("osint_defense", "dns_lookup", {"domain": "example.com", "record_type": "mx"})
        self.assertTrue(action.requires_approval)
        self.assertEqual(action.preview["target"], "Cloudflare DNS over HTTPS")
        with patch("osint_defense_mcp._public_json", return_value={"Status": 0, "Answer": []}) as network:
            with self.assertRaises(MCPError):
                await self.bridge.execute(action)
            network.assert_not_called()
            result = await self.bridge.execute(action, approved=True)
            self.assertEqual(result["record_type"], "MX")
            self.assertTrue(result["untrusted"])
            network.assert_called_once()

    async def test_local_audit_reports_remediation_inside_workspace(self):
        self.workspace.write("sample.py", "def transform(value):\n    return eval(value)\n")
        action = self.bridge.prepare("osint_defense", "audit_workspace_code", {"path": "sample.py"})
        self.assertFalse(action.requires_approval)
        report = await self.bridge.execute(action, offline=True)
        self.assertEqual(report["findings"][0]["line"], 2)
        self.assertEqual(report["files_reviewed"], 1)
        escaped = self.bridge.prepare("osint_defense", "sha256_file", {"path": "../private.txt"})
        with self.assertRaises(ValueError):
            await self.bridge.execute(escaped)
