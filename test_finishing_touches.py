"""Authenticated Windows convenience workflow tests."""

import base64
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

import httpx
from PIL import Image

from app import create_app
from ollama_client import LocalModelChoice, OllamaError
from session_auth import SessionAuth, new_launch_token
from test_superai import FakeOllama, events


class ScreenOllama(FakeOllama):
    async def select_vision_model(self, requested_model, context):
        return LocalModelChoice("moondream:1.8b", 2048)


class FinishingTouchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.state_dir = root / "app"
        self.vault_dir = root / "vault"
        token = new_launch_token()
        self.ollama = ScreenOllama()
        self.cloud = Mock(side_effect=AssertionError("A screen capture reached cloud routing"))
        self.application = create_app(self.state_dir, ollama_factory=lambda: self.ollama, cascade_stream=self.cloud,
                                      session_auth=SessionAuth(token, state_dir=self.state_dir),
                                      vault_backup_dir=self.vault_dir)
        await self.enterAsyncContext(self.application.router.lifespan_context(self.application))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.application), base_url="http://127.0.0.1:8000",
        ))
        response = await self.client.get("/auth", params={"token": token})
        self.assertEqual(response.status_code, 302)

    async def test_snap_screen_attaches_to_user_message_and_remains_local(self):
        image = io.BytesIO()
        Image.new("RGB", (40, 50), "#123456").save(image, "PNG")
        path = self.application.state.workspace.write_capture(image.getvalue())
        capture = AsyncMock(return_value={"path": path, "private_image": image.getvalue()})
        thread = (await self.client.post("/api/threads", json={})).json()["id"]
        with patch.object(self.application.state.system_agents, "capture_screen", capture):
            response = await self.client.post(f"/api/threads/{thread}/chat", json={
                "message": "Look at my screen and help me fix this.", "snap_screen": True,
                "web_query": "this must stay local", "agent": True, "routing_mode": "turbo",
            })
        frames = events(response)
        self.assertIn(("capture", {"path": path, "label": "Screen capture", "attachment": "user"}), frames)
        self.assertEqual(frames[-1][0], "done")
        capture.assert_awaited_once()
        self.cloud.assert_not_called()
        payload = self.ollama.payloads[-1]
        self.assertEqual(payload["model"], "moondream:1.8b")
        self.assertEqual([item["role"] for item in payload["messages"]], ["user"])
        self.assertEqual(base64.b64decode(payload["messages"][-1]["images"][0]), image.getvalue())
        snapshot = (await self.client.get(f"/api/threads/{thread}")).json()
        self.assertTrue(snapshot["thread"]["private_locked"])
        self.assertEqual(snapshot["messages"][0]["sources"][0]["capture_path"], path)
        self.assertEqual(snapshot["messages"][1]["sources"], [])

    async def test_snap_screen_retries_a_blank_vision_answer_with_a_short_question(self):
        fixture = io.BytesIO()
        Image.new("RGB", (32, 32)).save(fixture, "PNG")
        image = fixture.getvalue()
        path = self.application.state.workspace.write_capture(image)
        thread = (await self.client.post("/api/threads", json={})).json()["id"]
        requests = []

        async def vision(_endpoint, payload):
            requests.append(payload["messages"][0]["content"])
            if len(requests) == 2:
                yield {"message": {"content": "A local description."}, "done": False}
            yield {"done": True}

        with (
            patch.object(self.application.state.system_agents, "capture_screen",
                         new=AsyncMock(return_value={"path": path, "private_image": image})),
            patch.object(self.ollama, "stream", new=vision),
        ):
            response = await self.client.post(f"/api/threads/{thread}/chat", json={
                "message": "Look at my screen", "snap_screen": True,
            })
        self.assertEqual(events(response)[-1][0], "done")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[-1], "Describe this screenshot.")
        self.cloud.assert_not_called()

    async def test_interrupted_snap_reuses_original_image(self):
        fixture = io.BytesIO()
        Image.new("RGB", (32, 32)).save(fixture, "PNG")
        image = fixture.getvalue()
        path = self.application.state.workspace.write_capture(image)
        thread = (await self.client.post("/api/threads", json={})).json()["id"]
        with (
            patch.object(self.application.state.system_agents, "capture_screen",
                         new=AsyncMock(return_value={"path": path, "private_image": image})) as capture,
            patch.object(self.ollama, "select_vision_model", new=AsyncMock(side_effect=OllamaError("Model busy"))),
        ):
            initial = await self.client.post(f"/api/threads/{thread}/chat", json={"message": "Check my screen", "snap_screen": True})
        self.assertEqual(events(initial)[-1][0], "error")
        saved = events(initial)[-1][1]["reply"]
        self.assertTrue(saved["interrupted"])
        resumed = await self.client.post(f"/api/threads/{thread}/messages/{saved['id']}/continue")
        self.assertEqual(events(resumed)[-1][0], "done")
        self.assertEqual(events(resumed)[-1][1]["message"]["id"], saved["id"])
        capture.assert_awaited_once()
        self.cloud.assert_not_called()
        self.assertEqual(base64.b64decode(self.ollama.payloads[-1]["messages"][-1]["images"][0]), image)

    async def test_startup_and_backup_now_create_local_zip_snapshots(self):
        self.assertEqual(len(list(self.vault_dir.glob("superai-vault-*.zip"))), 1)
        response = await self.client.post("/api/backup/now")
        self.assertEqual(response.status_code, 200, response.text)
        receipt = response.json()
        self.assertEqual(receipt["retained"], 2)
        with ZipFile(self.vault_dir / receipt["filename"]) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("superai.db", archive.namelist())
            self.assertIn("mcp_servers.json", archive.namelist())

    async def test_mic_endpoint_requires_a_session_and_passes_recording_locally(self):
        sound = b"fixture recording"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.application), base_url="http://127.0.0.1:8000") as other:
            self.assertEqual((await other.post("/api/transcribe_mic", content=sound)).status_code, 403)
        with patch("app.transcribe_mic", return_value="Local speech") as transcribe:
            response = await self.client.post("/api/transcribe_mic", content=sound, headers={"Content-Type": "audio/wav"})
        self.assertEqual(response.json(), {"text": "Local speech"})
        transcribe.assert_called_once_with(sound)
