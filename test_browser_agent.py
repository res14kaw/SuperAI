"""Offline fixtures for the dedicated browser and one-shot form approvals."""

import ipaddress
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from browser_agent import BrowserAgent, BrowserError
from tools import ExecutionCancellation, Workspace

FIXTURE = b"""<!doctype html><title>SuperAI fixture</title>
<h1>Browser fixture</h1><p>Passive webpage text.</p>
<h2>Details</h2><a href='/second'>Next page</a>
<table><tr><th>Name</th><th>Status</th></tr><tr><td>Fixture</td><td>Ready</td></tr></table>
<img src='/automatic-image' alt='Image'>
<script>fetch('/automatic-script-request'); console.log('Page script');</script>
<form action='/submit' method='post'><input name='message' value='default'>
<textarea name='details'>fixture note</textarea><input name='csrf_token' type='hidden' value='fixture-001'>
<button type='submit'>Send</button></form>
<form action='/search' method='get'><input name='term'><button type='submit'>Search</button></form>
<form action='/submit' method='post'><input name='file' type='file'></form>
<form action='/login' method='post'><input name='account'><input name='password' type='password' required>
<button type='submit'>Sign in</button></form>
"""


def serve_fixture(recorded):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            recorded.append(("GET", self.path, ""))
            if self.path.startswith("/search?"):
                self.send_html(b"<title>Search submitted</title><p>Fixture result</p>")
            elif self.path == "/signed-in":
                marker = b"Signed in" if self.headers.get("Cookie") == "fixture_session=fixture-cookie-value" else b"Signed out"
                self.send_html(b"<h1>" + marker + b"</h1><p>fixture-cookie-value</p>")
            elif self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/second")
                self.end_headers()
            elif self.path == "/cross-origin":
                self.send_response(302)
                self.send_header("Location", "https://example.org/")
                self.end_headers()
            else:
                self.send_html(FIXTURE if self.path == "/" else b"<h1>Second fixture page</h1>")

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            recorded.append(("POST", self.path, body.decode("ascii")))
            if self.path == "/login":
                self.send_response(303)
                self.send_header("Set-Cookie", "fixture_session=fixture-cookie-value; Path=/; HttpOnly")
                self.send_header("Location", "/signed-in")
                self.end_headers()
            else:
                self.send_html(b"<h1>Fixture received</h1><p>approved message</p>")

        def send_html(self, content):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()
    return server, worker


class BrowserFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(TemporaryDirectory(prefix="superai-browser-test-")))
        self.recorded: list[tuple[str, str, str]] = []
        server, worker = serve_fixture(self.recorded)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        self.workspace = Workspace(directory / "workspace")
        self.agent = BrowserAgent(directory / "browser_profile", self.workspace, headless=True, fixture_origin=self.origin)
        self.addAsyncCleanup(self.agent.close)
        try:
            self.assertEqual((await self.run_action("navigate", {"url": self.origin}))["http_status"], 200)
        except BrowserError as exc:
            if str(exc).startswith("Could not open the dedicated browser"):
                self.skipTest(str(exc))
            raise

    async def run_action(self, operation, arguments):
        return await self.agent.execute(await self.agent.prepare(operation, arguments))

    async def test_read_operations_and_capture_have_no_automatic_egress(self):
        inspected = await self.run_action("inspect", {})
        self.assertTrue(inspected["untrusted"])
        self.assertIn("Passive webpage text.", inspected["content"])
        headings = await self.run_action("extract", {"kind": "headings"})
        self.assertEqual(headings["items"], [{"level": 1, "text": "Browser fixture"}, {"level": 2, "text": "Details"}])
        self.assertEqual((await self.run_action("extract", {"kind": "links"}))["items"][0]["url"], self.origin + "/second")
        self.assertEqual((await self.run_action("extract", {"kind": "tables"}))["items"][0][1], ["Fixture", "Ready"])
        forms = await self.run_action("extract", {"kind": "forms"})
        self.assertEqual(forms["items"][0]["fields"], [{"name": "message", "type": "text"},
                                                      {"name": "details", "type": "textarea"}])
        self.assertNotIn("fixture-001", str(forms))
        self.assertNotIn("Page script", str(await self.run_action("console", {})))
        capture = await self.run_action("screenshot", {"path": "fixture.png"})
        self.assertTrue(capture["path"].startswith("captures/fixture-"))
        self.assertEqual(self.workspace.read_capture(capture["path"])[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(self.recorded, [("GET", "/", "")])

    async def test_fill_and_submit_require_fresh_approval_and_send_exact_fields_once(self):
        input_values = {"form": 0, "fields": {"message": "approved message", "details": "line one\nline two"}}
        denied = await self.agent.prepare("fill_form", input_values)
        self.assertTrue(denied.requires_approval)
        with self.assertRaisesRegex(BrowserError, "Approve the exact"):
            await self.agent.execute(denied)
        accepted_fill = await self.agent.prepare("fill_form", input_values)
        filled = await self.agent.execute(accepted_fill, approved=True)
        self.assertEqual(filled["status"], "filled")
        self.assertNotIn("approved message", str(filled))
        self.assertEqual(self.recorded, [("GET", "/", "")])

        submit = await self.agent.prepare("submit_form", {"form": 0, "fields": {}})
        self.assertEqual(submit.target, self.origin + "/submit")
        self.assertEqual(submit.preview["command"], "POST " + submit.target)
        self.assertEqual(submit.preview["fields"][0], {"label": "message", "value": "approved message"})
        self.assertEqual(submit.preview["fields"][2], {"label": "csrf_token", "value": "[page verification token]"})
        self.assertNotIn("fixture-001", str(submit.preview))
        sent = await self.agent.execute(submit, approved=True)
        self.assertEqual(sent["status"], "submitted")
        self.assertNotIn("approved message", str(sent))
        self.assertNotIn("approved message", str(await self.run_action("inspect", {})))
        with self.assertRaisesRegex(BrowserError, "already been used"):
            await self.agent.execute(submit, approved=True)
        self.assertEqual(len(self.recorded), 2)
        method, path, encoded = self.recorded[-1]
        self.assertEqual((method, path), ("POST", "/submit"))
        self.assertEqual(parse_qs(encoded), {"message": ["approved message"], "details": ["line one\r\nline two"],
                                             "csrf_token": ["fixture-001"]})

    async def test_get_submission_has_one_approved_egress_and_omits_query_from_result(self):
        action = await self.agent.prepare("submit_form", {"form": 1, "fields": {"term": "bread & butter"}})
        response = await self.agent.execute(action, approved=True)
        self.assertEqual(response["url"], self.origin + "/search")
        self.assertEqual(self.recorded, [("GET", "/", ""), ("GET", "/search?term=bread+%26+butter", "")])

    async def test_manual_password_is_masked_and_session_stays_in_the_dedicated_browser(self):
        with self.assertRaisesRegex(BrowserError, "editable text field"):
            await self.agent.prepare("submit_form", {"form": 3, "fields": {"password": "agent-provided-value"}})
        with self.assertRaisesRegex(BrowserError, "directly in the dedicated browser"):
            await self.agent.prepare("submit_form", {"form": 3, "fields": {}})

        def type_as_fixture_user():
            self.agent._managed_page().locator('input[type="password"]').fill("fixture-manual-value")

        self.agent._worker.submit(type_as_fixture_user).result(timeout=5)
        login = await self.agent.prepare("submit_form", {"form": 3, "fields": {"account": "test-account"}})
        self.assertNotIn("fixture-manual-value", str(login.preview))
        self.assertEqual(login.preview["fields"][1], {"label": "password", "value": "[entered in dedicated browser]"})
        result = await self.agent.execute(login, approved=True)
        self.assertEqual(result["http_status"], 303)
        self.assertEqual(result["next_url"], self.origin + "/signed-in")
        self.assertNotIn("fixture-manual-value", str(result))
        self.assertEqual([path for _, path, _ in self.recorded], ["/", "/login"])
        self.assertEqual(parse_qs(self.recorded[-1][2])["password"], ["fixture-manual-value"])

        await self.run_action("navigate", {"url": result["next_url"]})
        inspected = await self.run_action("inspect", {})
        self.assertIn("Signed in", inspected["content"])
        self.assertNotIn("fixture-cookie-value", inspected["content"])
        with self.assertRaisesRegex(BrowserError, "sign-in value"):
            await self.run_action("screenshot", {"path": "fixture-sign-in.png"})

    async def test_cancelled_stale_and_unsupported_operations_send_nothing(self):
        arguments = {"form": 0, "fields": {"message": "blocked action"}}
        cancelled = await self.agent.prepare("submit_form", arguments)
        stop = ExecutionCancellation()
        stop.cancel()
        with self.assertRaises(BrowserError):
            await self.agent.execute(cancelled, approved=True, cancellation=stop)
        discarded = await self.agent.prepare("submit_form", arguments)
        await self.agent.discard(discarded)
        with self.assertRaisesRegex(BrowserError, "already been used"):
            await self.agent.execute(discarded, approved=True)
        stale = await self.agent.prepare("submit_form", arguments)
        await self.run_action("navigate", {"url": self.origin})
        with self.assertRaisesRegex(BrowserError, "page changed"):
            await self.agent.execute(stale, approved=True)
        with self.assertRaisesRegex(BrowserError, "unsupported controls"):
            await self.agent.prepare("submit_form", {"form": 2, "fields": {}})
        with self.assertRaisesRegex(BrowserError, "capture filename"):
            await self.agent.prepare("screenshot", {"path": "../outside.png"})
        self.assertEqual(self.recorded, [("GET", "/", ""), ("GET", "/", "")])

    async def test_only_explicit_navigation_can_follow_same_origin_redirects(self):
        redirected = await self.run_action("navigate", {"url": self.origin + "/redirect"})
        self.assertEqual(redirected["url"], self.origin + "/second")
        with self.assertRaisesRegex(BrowserError, "another origin"):
            await self.run_action("navigate", {"url": self.origin + "/cross-origin"})
        self.assertEqual([path for _, path, _ in self.recorded], ["/", "/redirect", "/second", "/cross-origin"])


class BrowserDestinationTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_profile_rejects_local_and_nonweb_destinations_before_opening(self):
        with TemporaryDirectory(prefix="superai-browser-url-test-") as folder:
            agent = BrowserAgent(Path(folder) / "profile", Workspace(Path(folder) / "workspace"), headless=True)
            self.addAsyncCleanup(agent.close)
            for url in ("http://127.0.0.1/", "https://localhost/", "file:///C:/Users/", "data:text/html,hello",
                        "https://user:password@example.org/", "https://example.org:8000/"):
                with self.subTest(url=url), self.assertRaises(BrowserError):
                    await agent.prepare("navigate", {"url": url})
            self.assertFalse((Path(folder) / "profile").exists())

    async def test_public_requests_use_pinned_address_and_tls_name(self):
        seen = []
        base_client = httpx.Client

        def answer(request):
            seen.append(request)
            headers = {"Content-Type": "text/html"}
            if len(seen) == 1:
                headers["Set-Cookie"] = "site_key=fixture-host-cookie; Domain=public.example; Path=/; Secure"
            return httpx.Response(200, headers=headers, stream=httpx.ByteStream(b"<p>Fixture</p>"))

        folder = Path(self.enterContext(TemporaryDirectory(prefix="superai-browser-pin-test-")))
        agent = BrowserAgent(folder / "profile", Workspace(folder / "workspace"), headless=True)
        self.addAsyncCleanup(agent.close)
        with (
            patch("browser_agent._resolve_public", return_value=[ipaddress.ip_address("8.8.8.8")]) as resolve,
            patch("browser_agent.httpx.Client", side_effect=lambda **options: base_client(
                transport=httpx.MockTransport(answer), **options)),
        ):
            plan = await agent.prepare("navigate", {"url": "https://public.example"})
            try:
                result = await agent.execute(plan)
            except BrowserError as exc:
                if str(exc).startswith("Could not open the dedicated browser"):
                    self.skipTest(str(exc))
                raise
            for url in ("https://public.example/second", "https://sub.public.example/third"):
                await agent.execute(await agent.prepare("navigate", {"url": url}))
        self.assertEqual(result["url"], "https://public.example/")
        self.assertEqual([invocation.args for invocation in resolve.call_args_list],
                         [("public.example", 443), ("public.example", 443), ("sub.public.example", 443)])
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0].url.host, "8.8.8.8")
        self.assertEqual(seen[0].headers["host"], "public.example")
        self.assertEqual(seen[0].extensions["sni_hostname"], "public.example")
        self.assertEqual(seen[1].headers.get("cookie"), "site_key=fixture-host-cookie")
        self.assertNotIn("cookie", seen[2].headers)
