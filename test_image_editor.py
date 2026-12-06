"""Image Studio coverage through the same file and provider boundaries as the app."""

import base64
import json
import unittest
from functools import partial
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from PIL import Image, ImageChops, ImageDraw
from PIL.PngImagePlugin import PngInfo

from image_editor import (
    ImageEditError,
    edit_photo,
    generate_redesign,
    normalize_for_vision,
    open_photo,
)
from studio_cloud import StudioCloudError, vision_text


class ImageEditorTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory(prefix="superai-test-image-"))
        self.root = Path(self.directory)
        self.source = self.root / "source.png"
        photo = Image.new("RGB", (600, 300), "#eb3322")
        ImageDraw.Draw(photo).rectangle((300, 0, 599, 299), fill="#122eee")
        metadata = PngInfo()
        metadata.add_text("comment", "Private original caption")
        photo.save(self.source, pnginfo=metadata)

    def test_visual_focus_and_export_profiles(self):
        saved_original = self.source.read_bytes()
        cases = (
            ("left.png", "9:16", 0, (1080, 1920), (235, 51, 34)),
            ("right.jpg", "9:16", 1, (1080, 1920), (18, 46, 238)),
            ("square.png", "1:1", 1, (1080, 1080), (18, 46, 238)),
            ("wide.jpg", "16:9", .5, (1920, 1080), None),
        )
        for filename, aspect, x, expected, sample in cases:
            with self.subTest(filename=filename):
                target = self.root / filename
                info = edit_photo(self.source, target, aspect=aspect, focus_x=x)
                self.assertEqual((info["width"], info["height"]), expected)
                with Image.open(target) as edited:
                    self.assertEqual(edited.size, expected)
                    self.assertNotIn("comment", edited.info)
                    if sample:
                        actual = edited.convert("RGB").getpixel((expected[0] // 2, expected[1] // 2))
                        assert isinstance(actual, tuple)
                        self.assertTrue(all(abs(channel - reference) <= 3 for channel, reference in zip(actual, sample)))
        self.assertEqual(self.source.read_bytes(), saved_original)

    def test_automatic_crop_retains_off_center_detail(self):
        wide = Image.new("RGB", (600, 300), "#808080")
        ImageDraw.Draw(wide).rectangle((530, 70, 580, 230), fill="#1921ee")
        wide.save(self.source)
        automatic = self.root / "automatic.png"
        centered = self.root / "centered.png"
        edit_photo(self.source, automatic)
        edit_photo(self.source, centered, focus_x=.5, focus_y=.5)
        with Image.open(automatic) as focused, Image.open(centered) as center:
            self.assertEqual(focused.getpixel((760, 900)), (25, 33, 238))
            self.assertEqual(center.getpixel((760, 900)), (128, 128, 128))

    def test_enhancement_and_watermark(self):
        plain, edited = self.root / "plain.png", self.root / "enhanced.png"
        edit_photo(self.source, plain, aspect="1:1", focus_x=0)
        edit_photo(self.source, edited, aspect="1:1", focus_x=0, brightness=.5, contrast=.9, vibrance=0,
                   blur=25, watermark="Garden Studio")
        with Image.open(plain) as original, Image.open(edited) as result:
            pixel = result.convert("RGB").getpixel((500, 500))
            assert isinstance(pixel, tuple)
            self.assertEqual(len(set(pixel)), 1)
            self.assertNotEqual(original.getpixel((500, 500)), pixel)
            self.assertIsNotNone(ImageChops.difference(result.crop((580, 990, 1050, 1050)),
                                                      result.crop((580, 920, 1050, 980))).getbbox())

    def test_orientation_and_metadata_free_vision_input(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "Private original caption"
        source = BytesIO()
        Image.new("RGB", (1800, 900), "gray").save(source, "JPEG", exif=exif)
        self.assertEqual(open_photo(source.getvalue()).size, (900, 1800))
        with Image.open(BytesIO(normalize_for_vision(source.getvalue()))) as normalized:
            self.assertEqual(normalized.size, (512, 1024))
            self.assertFalse(normalized.getexif())

    def test_hugging_face_vision_uses_approved_credits_and_normalized_photo(self):
        calls = []

        def respond(request):
            calls.append(request)
            self.assertEqual(str(request.url), "https://router.huggingface.co/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer hf_test_only")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "Qwen/Qwen3-VL-8B-Instruct")
            image_url = payload["messages"][0]["content"][1]["image_url"]["url"]
            with Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))) as resized:
                self.assertNotIn("comment", resized.info)
                self.assertFalse(resized.getexif())
            return httpx.Response(200, json={"choices": [{"message": {"content": "Review the garden layout."}}]})

        provider = {"provider": "huggingface", "api_key": "hf_test_only", "model": "chat-only-model"}
        client = partial(httpx.Client, transport=httpx.MockTransport(respond))
        with patch("studio_cloud.httpx.Client", client):
            with self.assertRaises(StudioCloudError):
                vision_text([self.source], "Analyze this photo.", [provider])
            self.assertEqual(calls, [])
            approved = provider | {"free_plan_confirmed": True}
            self.assertEqual(vision_text([self.source], "Analyze this photo.", [approved]), "Review the garden layout.")
        self.assertEqual(len(calls), 1)

    def test_validation_never_overwrites_source_or_existing_output(self):
        bad = self.root / "bad.jpg"
        bad.write_bytes(b"Not a JPEG")
        target = self.root / "invalid.png"
        for name, check in (
            ("source", partial(edit_photo, self.source, self.source)),
            ("existing", partial(edit_photo, self.source, bad)),
            ("extension", partial(edit_photo, self.source, self.root / "not-photo.html")),
            ("aspect ratio", partial(edit_photo, self.source, target, aspect="3:1")),
            ("focus", partial(edit_photo, self.source, target, focus_x=float("nan"))),
            ("watermark", partial(edit_photo, self.source, target, watermark="First\nSecond")),
            ("malformed data", partial(edit_photo, bad, target)),
        ):
            with self.subTest(name=name), self.assertRaises(ImageEditError):
                check()
        self.assertEqual(bad.read_bytes(), b"Not a JPEG")
        self.assertFalse((self.root / "invalid.png").exists())
        too_wide = BytesIO()
        Image.new("RGB", (12001, 2)).save(too_wide, "PNG")
        with self.assertRaisesRegex(ImageEditError, "12,000 pixels"):
            open_photo(too_wide.getvalue())
        animated = BytesIO()
        Image.new("RGB", (4, 4), "red").save(animated, "PNG", save_all=True,
                                            append_images=[Image.new("RGB", (4, 4), "blue")])
        with self.assertRaisesRegex(ImageEditError, "still photo"):
            open_photo(animated.getvalue())

    def test_flux_pins_provider_uses_inline_image_and_obeys_free_account(self):
        key = "hf_studioTestToken"
        target = self.root / "flux.png"
        with patch("image_editor.httpx.Client") as client:
            with self.assertRaisesRegex(ImageEditError, "free-only"):
                generate_redesign("A garden", target, api_key=key)
            client.assert_not_called()

        requests = []
        png = base64.b64encode(self.source.read_bytes()).decode("ascii")
        body = json.dumps({"images": [{"url": f"data:image/png;base64,{png}"}], "has_nsfw_concepts": [False]}).encode()

        def fixture(request):
            requests.append(request)
            return httpx.Response(200, stream=httpx.ByteStream(body))

        client = httpx.Client
        with patch("image_editor.httpx.Client", side_effect=lambda **opts: client(transport=httpx.MockTransport(fixture), **opts)):
            info = generate_redesign("A garden", target, api_key=key, free_plan_confirmed=True, aspect="16:9")
        self.assertEqual(info["model"], "FLUX.1-schnell")
        self.assertEqual((info["width"], info["height"]), (1920, 1080))
        with Image.open(target) as result:
            self.assertNotIn("comment", result.info)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(str(request.url), "https://router.huggingface.co/fal-ai/fal-ai/flux/schnell")
        self.assertEqual(request.headers["authorization"], f"Bearer {key}")
        payload = json.loads(request.content)
        self.assertEqual(payload["prompt"], "A garden")
        self.assertIs(payload["sync_mode"], True)
        self.assertIs(payload["enable_safety_checker"], True)

    def test_flux_declines_remote_image_links_and_exhausted_quota(self):
        client = httpx.Client
        for status, body, message in (
            (200, {"images": [{"url": "https://unexpected.example/jpg"}]}, "inline image"),
            (302, {}, "currently unavailable"),
            (402, {}, "free capacity"),
            (429, {}, "free capacity"),
        ):
            with self.subTest(status=status):
                requests = []

                def fixture(request, received=requests, reply_status=status, reply_body=body):
                    received.append(request)
                    headers = {"Location": "https://unexpected.example/redirect"} if reply_status == 302 else {}
                    return httpx.Response(reply_status, headers=headers,
                                          stream=httpx.ByteStream(json.dumps(reply_body).encode()))

                with (
                    patch("image_editor.httpx.Client",
                          side_effect=lambda **opts: client(transport=httpx.MockTransport(fixture), **opts)),
                    self.assertRaisesRegex(ImageEditError, message),
                ):
                    generate_redesign("A garden", self.root / "unsaved.png", api_key="hf_studioTestToken",
                                      free_plan_confirmed=True)
                self.assertFalse((self.root / "unsaved.png").exists())
                self.assertEqual(len(requests), 1)
