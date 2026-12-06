"""Media smoke tests using generated images and on-device narration."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from video_director import (
    SHORT_SIZE,
    AudioQualityError,
    MediaError,
    Runtime,
    VideoDurationError,
    audit_video,
    create_tiktok_from_photos,
    finish_video,
    media_runtime,
)
from youtube_studio import create_nature_video


class VideoDirectorTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Uses the Windows Speech runtime")
    def test_real_three_photo_tiktok_renders_narration_and_captions(self):
        with tempfile.TemporaryDirectory(prefix="short-fixture-") as folder:
            root = Path(folder)
            photos = []
            for index, color in enumerate(((136, 71, 98), (31, 92, 107), (119, 92, 51))):
                source = root / f"fixture-{index}.png"
                image = Image.new("RGB", (420, 600), color)
                ImageDraw.Draw(image).ellipse((45 + index * 20, 75, 280, 325), fill=(214, 178, 123))
                image.save(source, format="PNG")
                photos.append(source)
            output = root / "verified-short.mp4"
            with patch("video_director._cloud_narration") as cloud:
                result = create_tiktok_from_photos(
                    photos, output, title="An original fixture", duration=10,
                    script="Look closely at this place. The view is just the beginning. Take one final look.",
                )
            cloud.assert_not_called()
            self.assertTrue(output.is_file())
            self.assertGreater(output.stat().st_size, 10_000)
            self.assertIn("on-device", result["voice"])
            self.assertTrue(result["audio_ducking"])
            self.assertEqual(len(result["captions"]), 3)
            self.assertEqual(result["captions"][0]["text"], "Look closely at this place.")
            quality = result["quality"]
            self.assertTrue(quality["passed"])
            self.assertEqual((quality["width"], quality["height"]), (1080, 1920))
            self.assertAlmostEqual(quality["duration"], 10, places=1)
            self.assertEqual((quality["video_codec"], quality["audio_codec"]), ("h264", "aac"))
            self.assertEqual(quality["captions_verified"], 3)
            self.assertGreater(quality["peak_dbfs"], -29)
            self.assertLess(quality["peak_dbfs"], -0.45)
            runtime = media_runtime()
            self.assertEqual(quality["probe"], "ffprobe" if runtime.ffprobe else "ffmpeg")
            if runtime.ffprobe:
                basic = audit_video(Runtime(runtime.ffmpeg, None), output, SHORT_SIZE, 10)
                self.assertEqual(basic["probe"], "ffmpeg")
                self.assertTrue(basic["passed"])

    def test_real_wide_nature_soundscape_and_upload_metadata(self):
        with tempfile.TemporaryDirectory(prefix="nature-fixture-") as folder:
            output = Path(folder) / "coast.mp4"
            result = create_nature_video(output, duration=10, style="ocean")
            self.assertTrue(output.is_file())
            quality = result["quality"]
            self.assertTrue(quality["passed"])
            self.assertEqual((quality["width"], quality["height"]), (1920, 1080))
            self.assertAlmostEqual(quality["duration"], 10, places=1)
            self.assertGreater(quality["mean_dbfs"], -43)
            self.assertTrue(result["loop"])
            self.assertIn("ocean waves", result["tags"])
            self.assertIn("1080p", result["description"])

    def test_quality_retry_corrects_duration_and_rebalances_audio(self):
        with tempfile.TemporaryDirectory(prefix="media-retry-") as folder:
            root = Path(folder)
            initial, corrected, temporary, output = (root / f"{name}.mp4"
                                                      for name in ("initial", "corrected", "checked", "output"))
            temporary.write_bytes(b"staged video")

            with (
                patch("video_director.mux_audio", return_value=temporary) as mix,
                patch("video_director._correct_visual_length", return_value=corrected),
                patch("video_director.audit_video",
                      side_effect=[VideoDurationError(), AudioQualityError("Too quiet", 2.4), {"passed": True}]),
            ):
                result = finish_video(media_runtime(), initial, None, output, root, 10,
                                      SHORT_SIZE, "rain", (), lambda _: None)
            self.assertEqual([call.args[1] for call in mix.call_args_list], [initial, corrected, corrected])
            self.assertEqual([call.kwargs["gain"] for call in mix.call_args_list], [1, 1, 2.4])
            self.assertEqual(result, {"passed": True, "audio_remixed": True, "duration_corrected": True})
            self.assertEqual(output.read_bytes(), b"staged video")
            self.assertFalse(temporary.exists())

    def test_invalid_media_options_stop_before_render(self):
        with self.assertRaisesRegex(MediaError, "between 1 and"):
            create_tiktok_from_photos([], Path("out.mp4"))
        with self.assertRaisesRegex(MediaError, "10 and 20"):
            create_tiktok_from_photos([Path("missing.png")], Path("out.mp4"), duration=9)
        with self.assertRaisesRegex(MediaError, "Choose rain"):
            create_nature_video(Path("out.mp4"), style="none")
