"""Exercise phone access through the app with a simulated private tailnet."""

import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from PIL import Image

from app import create_app
from remote_phone import CONFIG_NAME, TARGET, RemotePhone, Tailscale
from session_auth import COOKIE_NAME, SessionAuth, new_launch_token

HOST = "laptop.example-tailnet.ts.net"
ORIGIN = "https://" + HOST
PASSWORD = "fixture access code"
PHONE = {
    "X-Forwarded-Host": HOST,
    "X-Forwarded-Proto": "https",
    "X-Forwarded-For": "100.100.100.7",
    "Tailscale-User-Login": "fixture@example.test",
}


class FakeTailscale(Tailscale):
    def __init__(self):
        self.public = False
        self.online = True
        self.cert_domains = [HOST]
        self.handlers = {}
        self.commands = []

    def _run(self, *arguments: str, timeout: int = 10) -> str:
        if arguments == ("status", "--json"):
            return json.dumps({"BackendState": "Running" if self.online else "NoState",
                               "Self": {"DNSName": HOST + "."}, "CertDomains": self.cert_domains})
        if arguments == ("serve", "status", "--json"):
            return json.dumps({"Web": {HOST + ":443": {"Handlers": self.handlers}},
                               "AllowFunnel": {HOST + ":443": self.public}})
        if arguments[:4] != ("serve", "--bg", "--https=443", "--set-path=/") or len(arguments) != 5:
            raise AssertionError(f"Unexpected Tailscale arguments: {arguments}")
        target = arguments[-1]
        self.commands.append(target)
        if target == "off":
            self.handlers.pop("/", None)
        elif target == TARGET:
            self.handlers["/"] = {"Proxy": target}
        else:
            raise AssertionError(f"Unexpected Tailscale target: {target}")
        return ""


class RemotePhoneTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.state_dir = Path(temporary)
        self.cli = FakeTailscale()
        self.launch = new_launch_token()
        self.auth = SessionAuth(self.launch)
        app = create_app(self.state_dir, session_auth=self.auth, phone_factory=lambda path: RemotePhone(path, self.cli))
        self.app = app
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.transport = httpx.ASGITransport(app, client=("127.0.0.1", 43201))
        self.local = await self.enterAsyncContext(httpx.AsyncClient(transport=self.transport, base_url="http://127.0.0.1:8000"))
        self.phone = await self.enterAsyncContext(httpx.AsyncClient(transport=self.transport, base_url=ORIGIN, headers=PHONE))

    async def authorize_laptop(self):
        result = await self.local.get("/auth", params={"token": self.launch})
        self.assertEqual(result.status_code, 302)

    async def enable_phone(self):
        await self.authorize_laptop()
        response = await self.local.patch("/api/remote-phone", json={"password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.cli.commands, [])
        response = await self.local.patch("/api/remote-phone", json={"enabled": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["url"], ORIGIN + "/")
        self.assertEqual(self.cli.commands, [TARGET])

    async def login(self, password=PASSWORD):
        return await self.phone.post("/remote-login", headers={"Origin": ORIGIN}, json={"password": password})

    async def test_independent_auth_origin_and_private_qr(self):
        self.assertEqual((await self.phone.get("/")).status_code, 403)
        await self.enable_phone()
        stored = (self.state_dir / CONFIG_NAME).read_text(encoding="utf-8")
        self.assertNotIn(PASSWORD, stored)
        self.assertEqual(len(bytes.fromhex(json.loads(stored)["verifier"])), 32)
        for header, bad in (("X-Forwarded-Host", "other.example-tailnet.ts.net"), ("X-Forwarded-Proto", "http"),
                            ("X-Forwarded-For", "203.0.113.10"), ("Tailscale-User-Login", "")):
            with self.subTest(header=header):
                self.assertEqual((await self.phone.get("/", headers={header: bad})).status_code, 403)
        self.assertEqual((await self.phone.get("/auth", params={"token": self.launch})).status_code, 403)
        response = await self.phone.get("/", headers={"Cookie": f"{COOKIE_NAME}={self.local.cookies[COOKIE_NAME]}"})
        self.assertEqual(response.headers.get("location"), "/remote-login")
        response = await self.phone.get("/remote-login")
        self.assertIn('id="phone-login"', response.text)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertEqual((await self.phone.post("/remote-login", json={"password": PASSWORD})).status_code, 403)
        bad = await self.phone.post("/remote-login", headers={"Origin": "https://outside.test"}, json={"password": PASSWORD})
        self.assertEqual(bad.status_code, 403)
        self.assertEqual((await self.phone.get("/api/settings")).json()["code"], "remote_session_required")
        self.assertEqual((await self.login("wrong password")).status_code, 401)
        result = await self.login()
        self.assertEqual(result.status_code, 200)
        cookie = result.headers["set-cookie"].lower()
        for flag in ("httponly", "secure", "samesite=strict", "max-age=28800"):
            self.assertIn(flag, cookie)
        self.assertEqual((await self.phone.get("/")).status_code, 200)
        self.assertEqual((await self.phone.get("/api/settings")).status_code, 200)
        other = await self.phone.get("/api/settings", headers={"Tailscale-User-Login": "different@example.test"})
        self.assertEqual(other.status_code, 403)
        laptop = await self.local.get("/api/settings", headers={"Cookie": f"{COOKIE_NAME}={self.phone.cookies[COOKIE_NAME]}"})
        self.assertEqual(laptop.status_code, 403)
        self.assertEqual((await self.phone.get("/api/remote-phone/qr")).status_code, 403)
        qr = await self.local.get("/api/remote-phone/qr")
        self.assertEqual(qr.status_code, 200, qr.text)
        self.assertEqual(qr.headers["content-type"], "image/svg+xml")
        self.assertIn("<svg", qr.text)
        self.assertNotIn(PASSWORD, qr.text)

    async def test_phone_install_metadata_and_icons_preserve_sign_in(self):
        await self.enable_phone()
        locked = await self.phone.get("/")
        self.assertEqual(locked.status_code, 302)
        self.assertEqual(locked.headers.get("location"), "/remote-login")
        self.assertEqual((await self.login()).status_code, 200)

        page = await self.phone.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers.get("cache-control"), "no-store")
        for token in ('href="/static/manifest.json"', 'href="/static/icons/superai-180.png"',
                      'name="apple-mobile-web-app-capable"', 'name="apple-mobile-web-app-status-bar-style"',
                      "black-translucent", "viewport-fit=cover"):
            self.assertIn(token, page.text)

        manifest_response = await self.phone.get("/static/manifest.json")
        self.assertEqual(manifest_response.status_code, 200)
        self.assertNotIn("set-cookie", manifest_response.headers)
        manifest = manifest_response.json()
        for field in ("id", "start_url", "scope"):
            self.assertEqual(manifest[field], "/")
        self.assertEqual(manifest["display"], "standalone")

        self.assertEqual(manifest["orientation"], "portrait")
        expected_icons = {f"/static/icons/superai-{size}.png": size for size in (180, 192, 512)}
        self.assertEqual({icon["src"] for icon in manifest["icons"]}, set(expected_icons))
        for icon in manifest["icons"]:
            with self.subTest(icon=icon["src"]):
                size = expected_icons[icon["src"]]
                self.assertEqual(icon["sizes"], f"{size}x{size}")
                response = await self.phone.get(icon["src"])
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "image/png")
                self.assertNotIn("set-cookie", response.headers)
                with Image.open(BytesIO(response.content)) as image:
                    self.assertEqual(image.size, (size, size))
                    self.assertEqual(image.format, "PNG")
                    image.verify()

    async def test_phone_snap_is_authenticated_and_uses_only_local_vision(self):
        await self.enable_phone()
        created = await self.local.post("/api/threads", json={"title": "Phone capture"})
        path = f"/api/threads/{created.json()['id']}"
        request = {"message": "Describe the laptop screen", "snap_screen": True}
        image = BytesIO()
        Image.new("RGB", (32, 32), "#174050").save(image, "PNG")
        capture_path = self.app.state.workspace.write_capture(image.getvalue())
        capture = AsyncMock(return_value={"path": capture_path, "private_image": image.getvalue()})

        async def analyze(*_args):
            yield "token", {"content": "The capture was analyzed locally."}

        with (patch.object(self.app.state.system_agents, "capture_screen", capture),
              patch("app.analyze_screen_capture", analyze),
              patch.object(self.app.state.connections, "cloud_providers") as cloud):
            rejected = await self.phone.post(path + "/chat", headers={"Origin": ORIGIN}, json=request)
            self.assertEqual(rejected.status_code, 403)
            self.assertEqual((await self.login()).status_code, 200)
            self.assertEqual((await self.phone.post(path + "/chat", json=request)).status_code, 403)
            capture.assert_not_awaited()
            completed = await self.phone.post(path + "/chat", headers={"Origin": ORIGIN}, json=request)
            self.assertEqual(completed.status_code, 200)
            self.assertIn("event: done", completed.text)
            self.assertIn("Local Vision", completed.text)
            cloud.assert_not_called()
            capture.assert_awaited_once()

        thread = (await self.local.get(path)).json()
        self.assertTrue(thread["thread"]["private_locked"])
        self.assertEqual(thread["messages"][0]["sources"][0]["kind"], "snap_screen")
        self.assertEqual(thread["messages"][0]["sources"][0]["capture_path"], capture_path)

    @unittest.skipUnless(os.name == "nt", "Windows power API")
    async def test_phone_sleep_preference_is_local_admin_only_and_persists(self):
        await self.enable_phone()
        self.assertEqual((await self.login()).status_code, 200)
        remote = await self.phone.patch("/api/remote-phone", headers={"Origin": ORIGIN}, json={"keep_awake": True})
        self.assertEqual(remote.status_code, 403)
        local = await self.local.patch("/api/remote-phone", json={"keep_awake": True})
        self.assertTrue(local.json()["keep_awake"])
        self.assertTrue(RemotePhone(self.state_dir, self.cli).status()["keep_awake"])
        self.assertEqual((await self.phone.get("/api/settings")).status_code, 200)
        off = await self.local.patch("/api/remote-phone", json={"keep_awake": False})
        self.assertFalse(off.json()["keep_awake"])

    async def test_password_rotation_disable_and_preserve_unrelated_routes(self):
        await self.enable_phone()
        self.assertEqual((await self.login()).status_code, 200)
        rejected = await self.phone.patch("/api/remote-phone", headers={"Origin": ORIGIN}, json={"enabled": False})
        self.assertEqual(rejected.status_code, 403)
        changed = await self.local.patch("/api/remote-phone", json={"password": "a new fixture passcode"})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual((await self.phone.get("/api/settings")).status_code, 403)
        self.assertEqual((await self.local.get("/api/settings")).status_code, 200)
        self.assertEqual((await self.login(PASSWORD)).status_code, 401)
        self.assertEqual((await self.login("a new fixture passcode")).status_code, 200)
        self.cli.handlers["/another-app"] = {"Proxy": "http://127.0.0.1:9000"}
        result = await self.local.patch("/api/remote-phone", json={"enabled": False})
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["enabled"])
        self.assertEqual(self.cli.commands, [TARGET, "off"])
        self.assertEqual(set(self.cli.handlers), {"/another-app"})
        self.assertEqual((await self.phone.get("/")).status_code, 403)

    async def test_enable_requires_password_and_preserves_public_configuration(self):
        await self.authorize_laptop()
        self.assertEqual((await self.local.patch("/api/remote-phone", json={"enabled": True})).status_code, 409)
        self.assertEqual((await self.local.patch("/api/remote-phone", json={"password": "short"})).status_code, 422)
        self.cli.public = True
        self.cli.handlers["/"] = {"Proxy": "http://127.0.0.1:9000"}
        result = await self.local.patch("/api/remote-phone", json={"password": PASSWORD, "enabled": True})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.cli.commands, [])
        self.assertEqual(self.cli.handlers["/"], {"Proxy": "http://127.0.0.1:9000"})
        self.assertFalse((await self.local.get("/api/remote-phone")).json()["enabled"])

    async def test_phone_setup_reports_missing_https_before_starting_serve(self):
        self.cli.cert_domains = []
        await self.authorize_laptop()
        saved = await self.local.patch("/api/remote-phone", json={"password": PASSWORD})
        self.assertTrue(saved.json()["configured"])
        self.assertFalse(saved.json()["https_ready"])
        self.assertIsNone(saved.json()["url"])
        self.assertIn("HTTPS Certificates", saved.json()["detail"])
        failed = await self.local.patch("/api/remote-phone", json={"enabled": True})
        self.assertEqual(failed.status_code, 409)
        self.assertIn("HTTPS Certificates", failed.json()["detail"])
        self.assertEqual(self.cli.commands, [])
        self.assertEqual((await self.local.get("/api/remote-phone/qr")).status_code, 409)

        self.cli.cert_domains = [HOST + "."]
        self.assertTrue((await self.local.get("/api/remote-phone")).json()["https_ready"])
        enabled = await self.local.patch("/api/remote-phone", json={"enabled": True})
        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(enabled.json()["url"], ORIGIN + "/")
        self.assertEqual((await self.local.get("/api/remote-phone/qr")).status_code, 200)

    async def test_password_attempts_are_rate_limited(self):
        await self.enable_phone()
        for _ in range(5):
            self.assertEqual((await self.login("wrong password")).status_code, 401)
        limited = await self.login()
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.headers["retry-after"], "600")
        self.assertNotIn("set-cookie", limited.headers)


@unittest.skipUnless(os.name == "nt", "Windows power API")
class PhoneSleepGuardTests(unittest.TestCase):
    def test_sleep_hold_releases_on_battery_and_after_disconnect(self):
        from remote_phone import _maintain_awake

        kernel = MagicMock()
        finished = MagicMock()
        finished.is_set.side_effect = [False, False, False, True]
        power_states = iter((1, 0, 1))

        def read_power(pointer):
            pointer._obj.ac = next(power_states)
            return True

        kernel.GetSystemPowerStatus.side_effect = read_power
        with patch("ctypes.WinDLL", return_value=kernel):
            _maintain_awake(lambda: True, finished)
        self.assertEqual([call.args[0] for call in kernel.SetThreadExecutionState.call_args_list],
                         [0x80000001, 0x80000000, 0x80000001, 0x80000000])
