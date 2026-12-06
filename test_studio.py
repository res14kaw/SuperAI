"""Exercise approved local Studio renders from native workspace jobs."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from PIL import Image

from privacy import DEFAULT_REDACTOR
from studio_routes import Studio
from tools import Workspace


class WorkspaceStudioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(prefix="workspace-studio-tests-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.workspace = Workspace(self.root / "workspace")
        self.studio = Studio(self.workspace.root)
        self.photo = self.workspace.root / "approved.png"
        with Image.new("RGB", (120, 90), (42, 129, 120)) as image:
            image.save(self.photo)

    async def start(self, kind, paths, *, prompt="", approved=True, phone=False):
        return await self.studio.start_workspace_job(kind, prompt=prompt, image_paths=paths, workspace=self.workspace,
                                                     redactor=DEFAULT_REDACTOR, phone_peer=phone, approved=approved)

    async def wait_for_render(self, job):
        task = self.studio.active
        assert task is not None
        await task
        return self.studio.playable(job["id"])

    async def test_workspace_photo_uses_live_local_editor_and_serves_result(self):
        job = await self.start("photo", [self.photo.name], prompt='{"title":"Landscape","aspect":"16:9","brightness":1.1}')
        self.assertEqual(job["state"], "running")
        info, output = await self.wait_for_render(job)
        self.assertEqual(info["title"], "Landscape")
        with Image.open(output) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.width * 9, image.height * 16)

    async def test_workspace_video_jobs_never_enable_cloud_or_upload(self):
        def render_short(photos, output, **settings):
            self.assertEqual(photos[0].read_bytes(), self.photo.read_bytes())
            self.assertFalse(settings["cloud_voice"])
            self.assertEqual(settings["script"], "A short narration.")
            output.write_bytes(b"TikTok render fixture")
            return {"quality": {"passed": True}}

        def render_nature(output, **settings):
            self.assertEqual(settings["style"], "ocean")
            output.write_bytes(b"Nature render fixture")
            return {"quality": {"passed": True}}

        with (patch("studio_routes.create_tiktok_from_photos", side_effect=render_short),
              patch("studio_routes.create_nature_video", side_effect=render_nature),
              patch("studio_routes.vision_text") as vision, patch("studio_routes.youtube_upload") as publish):
            short = await self.start("tiktok", [self.photo.name], prompt='{"script":"A short narration."}')
            _, short_output = await self.wait_for_render(short)
            nature = await self.start("nature", [], prompt='{"style":"ocean"}')
            _, nature_output = await self.wait_for_render(nature)
        self.assertTrue(short_output.is_file() and nature_output.is_file())
        vision.assert_not_called()
        publish.assert_not_called()

    async def test_approval_phone_and_workspace_boundaries_fail_before_queueing(self):
        outside = self.root / "outside.png"
        outside.write_bytes(self.photo.read_bytes())
        cases = [
            (403, "photo", [self.photo.name], {"approved": False}),
            (403, "photo", [self.photo.name], {"phone": True}),
            (422, "photo", [str(outside)], {}),
            (422, "photo", ["../outside.png"], {}),
            (422, "photo", [self.photo.name], {"prompt": '{"cloud_vision":true}'}),
            (422, "redesign", [self.photo.name], {}),
            (422, "nature", [self.photo.name], {}),
        ]
        for status, kind, paths, options in cases:
            with self.subTest(kind=kind, paths=paths, options=options):
                with self.assertRaises(HTTPException) as error:
                    await self.start(kind, paths, **options)
                self.assertEqual(error.exception.status_code, status)
        self.assertIsNone(self.studio.active)
        self.assertEqual(self.studio.jobs, {})
