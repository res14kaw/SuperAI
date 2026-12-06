"""Exercise MCP boundaries without downloading packages or sending real user data."""

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest
import zlib
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import cast
from unittest.mock import AsyncMock, patch

from mcp_bridge import (
    MCPBridge,
    MCPError,
    NodeRuntime,
    _process,
    _Stdio,
    _text_result,
    load_mcp_config,
)
from privacy import DEFAULT_REDACTOR
from tools import ExecutionCancellation, Workspace

_FAKE_SERVER = """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if request.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {
            "protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
            "serverInfo": {"name": "fixture", "version": "1"}}}), flush=True)
    elif request.get("method") == "tools/list":
        mode = sys.argv[1]
        if mode == "normal":
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                              "result": {"tools": [{"name": "fixture"}]}}), flush=True)
        elif mode == "callback":
            print(json.dumps({"jsonrpc": "2.0", "id": "fixture-request", "method": "sampling/createMessage"}), flush=True)
        elif mode == "invalid":
            print('{"jsonrpc":"2.0","id":2,"id":2,"result":{}}', flush=True)
        elif mode == "oversize":
            print(" " * 300000, flush=True)
        elif mode == "stopped":
            import time
            time.sleep(60)
"""


class MCPBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = Workspace(self.root / "workspace")
        standin = self.root / "node.exe"
        runtime = NodeRuntime(standin, self.root / "npm.js", self.root / "npx.js")
        with patch("mcp_bridge.find_node_runtime", return_value=runtime) as probe:
            self.bridge = MCPBridge(self.root / "state", self.workspace)
            probe.assert_not_called()
        self.bridge.runtime = runtime
        self.addAsyncCleanup(self.bridge.close)

    async def test_configuration_and_discovery_do_not_start_processes(self):
        self.assertEqual(set(load_mcp_config()),
                         {"context7", "chrome_devtools", "sequential_thinking", "workspace_files", "workspace_git",
                          "osint_defense"})
        altered = self.root / "mcp_servers.json"
        altered.write_text(json.dumps({"servers": {"context7": {"package": "not-the-reviewed-package",
                            "command": "cmd.exe"}}}), encoding="utf-8")
        self.assertEqual(set(load_mcp_config(altered)), {"workspace_files", "workspace_git", "osint_defense"})
        with patch("mcp_bridge._process") as process:
            current = {value["id"]: value for value in self.bridge.catalog()}
            self.assertEqual(current["context7"]["status"], "lazy")
            discovered = await self.bridge.discover("context7")
            self.assertEqual(discovered["status"], "lazy")
            self.assertEqual({entry["name"] for entry in discovered["tools"]}, {"resolve-library-id", "query-docs"})
            self.assertEqual((await self.bridge.discover("context7", offline=True))["status"], "offline")
            self.assertFalse(self.bridge.cache.exists())
            process.assert_not_called()

    async def test_context7_needs_an_exact_single_use_approval(self):
        options = {"libraryName": "fastapi", "query": "Examples for APIRouter"}
        action = self.bridge.prepare("context7", "resolve-library-id", options)
        self.assertTrue(action.requires_approval)
        self.assertEqual(action.preview["fields"][1], {"name": "query", "value": options["query"]})
        action.preview["fields"][1]["value"] = "changed preview"
        options["query"] = "changed submitted dictionary"
        with patch.object(self.bridge, "_server_call", new=AsyncMock(return_value={"content": [], "untrusted": True})) as dispatch:
            for approval in (False, cast("bool", 1)):
                with self.assertRaises(MCPError):
                    await self.bridge.execute(action, approved=approval)
            with self.assertRaises(MCPError):
                await self.bridge.execute(replace(action, requires_approval=False), approved=True)
            with self.assertRaises(MCPError):
                await self.bridge.execute(action, approved=True, offline=True)
            dispatch.assert_not_awaited()
            self.assertTrue((await self.bridge.execute(action, approved=True))["untrusted"])
            captured = dispatch.await_args
            assert captured is not None
            self.assertEqual(captured.args[2]["query"], "Examples for APIRouter")
            with self.assertRaises(MCPError):
                await self.bridge.execute(action, approved=True)
        with self.assertRaises(MCPError):
            self.bridge.prepare("context7", "query-docs", {"libraryId": "/py/fastapi", "query": "Read my private documents"})
        with self.assertRaises(MCPError):
            self.bridge.prepare("context7", "query-docs", {"libraryId": "/py/fastapi", "query": "api_key=fixture_secret"})

    async def test_workspace_file_tools_jail_reads_and_hide_credentials(self):
        self.workspace.write("src/example.py", "print('fixture')")
        self.workspace.write(".env", "FIXTURE=never expose")
        self.workspace.write("other.txt", "api_key=fixture_credential")
        def prepare(tool, **arguments):
            return self.bridge.prepare("workspace_files", tool, arguments)
        files = await self.bridge.execute(prepare("list_files"))
        self.assertEqual(set(files["files"]), {"src/example.py", "other.txt"})
        self.assertTrue(files["untrusted"])
        result = await self.bridge.execute(prepare("read_file", path="other.txt"))
        self.assertNotIn("fixture_credential", result["text"])
        for name in (".env", "../outside.txt", "C:/outside.txt", "src\\..\\..\\other.txt", "src/example.py:stream"):
            with self.subTest(name=name), self.assertRaises(MCPError):
                await self.bridge.execute(prepare("read_file", path=name))
        with self.assertRaises(MCPError):
            self.bridge.prepare("workspace_files", "write_file", {"path": "src/example.py"})

    async def test_workspace_git_reads_only_ordinary_scoped_metadata(self):
        commit = b"tree 0000000000000000000000000000000000000000\n\nFixture commit subject\n"
        raw = b"commit " + str(len(commit)).encode() + b"\0" + commit
        identifier = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
        self.workspace.write("repo/.git/HEAD", "ref: refs/heads/main\n")
        self.workspace.write("repo/.git/refs/heads/main", identifier)
        path = self.workspace.root / "repo" / ".git" / "objects" / identifier[:2] / identifier[2:]
        path.parent.mkdir(parents=True)
        path.write_bytes(zlib.compress(raw))
        prepared = self.bridge.prepare("workspace_git", "recent_commits", {"repository": "repo", "limit": 1})
        outcome = await self.bridge.execute(prepared)
        self.assertEqual(outcome["commits"], [{"id": identifier, "subject": "Fixture commit subject"}])
        self.assertEqual(outcome["reference"], "refs/heads/main")
        self.workspace.write("outside/.git", "gitdir: C:\\not-workspace")
        with self.assertRaises(MCPError):
            await self.bridge.execute(self.bridge.prepare("workspace_git", "read_head", {"repository": "outside"}))

    async def test_stdio_matches_ids_rejects_callbacks_and_bounds_output(self):
        fixture = self.root / "fake_server.py"
        fixture.write_text(_FAKE_SERVER, encoding="utf-8")
        for mode in ("normal", "callback", "invalid", "oversize", "stopped"):
            with self.subTest(mode=mode):
                cancellation = ExecutionCancellation()
                async with _process((sys.executable, "-I", "-u", str(fixture), mode), self.root, dict(os.environ)) as child:
                    client = _Stdio(child, monotonic() + 4, cancellation)
                    await client.initialize()
                    if mode == "normal":
                        self.assertEqual((await client.request("tools/list", {}))["tools"], [{"name": "fixture"}])
                    else:
                        if mode == "stopped":
                            asyncio.get_running_loop().call_later(.15, cancellation.cancel)
                        with self.assertRaises(MCPError):
                            await client.request("tools/list", {})
                self.assertIsNotNone(child.returncode)

    def test_tool_result_keeps_only_redacted_bounded_text(self):
        result = _text_result({"content": [{"type": "resource", "uri": "file:///secret"},
                    {"type": "text", "text": "api_key=fixture_secret " + "x" * 20_000}]}, DEFAULT_REDACTOR)
        self.assertTrue(result["untrusted"])
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["content"]), 1)
        self.assertNotIn("fixture_secret", result["content"][0]["text"])
