"""Local, bounded photo editing for the SuperAI media workspace."""

import base64
import binascii
import json
import re
import time
import unicodedata
from io import BytesIO
from math import isfinite
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

PHOTO_SIZES = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080)}
MAX_PHOTO_BYTES = 20 * 1024 * 1024
_MAX_PIXELS = 24_000_000
_MAX_DIMENSION = 12_000
_PHOTO_FORMATS = ("JPEG", "PNG", "WEBP")
_FILE_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG"}
_FLUX_ROUTE = "https://router.huggingface.co/fal-ai/fal-ai/flux/schnell"
_FLUX_SIZES = {"9:16": (576, 1024), "16:9": (1024, 576), "1:1": (768, 768)}
_IMAGE_DATA_PREFIXES = {"data:image/jpeg;base64", "data:image/png;base64"}
_MAX_FLUX_RESPONSE_BYTES = ((MAX_PHOTO_BYTES + 2) // 3 * 4) + 128 * 1024


class ImageEditError(ValueError):
    """Input or output cannot be processed as a supported photo."""


def open_photo(source: Path | bytes) -> Image.Image:
    """Decode one bounded photo, orient it correctly, and discard source metadata."""
    try:
        if isinstance(source, Path):
            with source.open("rb") as stream:
                data = stream.read(MAX_PHOTO_BYTES + 1)
        else:
            data = source
        if not data or len(data) > MAX_PHOTO_BYTES:
            raise ImageEditError("Use a JPEG, PNG, or WebP photo no larger than 20 MB.")
        with BytesIO(data) as stream, Image.open(stream, formats=_PHOTO_FORMATS) as original:
            width, height = original.size
            if width * height > _MAX_PIXELS or max(width, height) > _MAX_DIMENSION:
                raise ImageEditError("Photos must have at most 24 megapixels and 12,000 pixels on either side.")
            if getattr(original, "n_frames", 1) != 1:
                raise ImageEditError("Use a still photo. Animated images are unsupported.")
            oriented = ImageOps.exif_transpose(original)
            if oriented.mode in ("RGBA", "LA", "PA") or "transparency" in oriented.info:
                transparent = oriented.convert("RGBA")
                photo = Image.new("RGB", transparent.size, "white")
                photo.paste(transparent, mask=transparent.getchannel("A"))
            else:
                photo = oriented.convert("RGB")
            photo.info.clear()
            return photo
    except (Image.DecompressionBombError, OSError, OverflowError, SyntaxError) as exc:
        raise ImageEditError("Use a valid JPEG, PNG, or WebP photo that SuperAI can open.") from exc


def normalize_for_vision(source: Path | bytes) -> bytes:
    """Produce a resized JPEG for a separately approved image-analysis request."""
    photo = open_photo(source)
    photo.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    with BytesIO() as buffer:
        photo.save(buffer, format="JPEG", quality=85)
        return buffer.getvalue()


def _number(value: float, low: float, high: float, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not low <= value <= high or not isfinite(value):
        raise ImageEditError(f"{label} must be between {low:g} and {high:g}.")


def _salient_focus(photo: Image.Image) -> tuple[float, float]:
    sample = ImageOps.contain(photo, (96, 96), Image.Resampling.LANCZOS).convert("L")
    if min(sample.size) <= 2:
        return .5, .5
    inner = sample.filter(ImageFilter.FIND_EDGES).crop((1, 1, sample.width - 1, sample.height - 1))
    edges = inner.tobytes()
    detail = sum(edges)
    if not detail:
        return .5, .5
    x = sum((i % inner.width + 1.5) * edge for i, edge in enumerate(edges)) / (detail * sample.width)
    y = sum((i // inner.width + 1.5) * edge for i, edge in enumerate(edges)) / (detail * sample.height)
    return x, y


def _vibrance(photo: Image.Image, factor: float) -> Image.Image:
    adjusted = ImageEnhance.Color(photo).enhance(factor)
    if factor <= 1:
        return adjusted
    saturation = photo.convert("HSV").getchannel("S")
    return Image.composite(adjusted, photo, ImageOps.invert(saturation))


def _crop(photo: Image.Image, size: tuple[int, int], x: float, y: float) -> tuple[Image.Image, tuple[float, float]]:
    width, height = photo.size
    target_width, target_height = size
    scale = min(width / target_width, height / target_height)
    crop_width, crop_height = min(width, target_width * scale), min(height, target_height * scale)
    focus_x, focus_y = x * width, y * height
    left = max(0, min(width - crop_width, focus_x - crop_width / 2))
    top = max(0, min(height - crop_height, focus_y - crop_height / 2))
    box = (left, top, min(width, left + crop_width), min(height, top + crop_height))
    resized = photo.resize(size, Image.Resampling.LANCZOS, box=box)
    return resized, ((focus_x - left) / crop_width * target_width,
                     (focus_y - top) / crop_height * target_height)


def _background_blur(photo: Image.Image, radius: float, center: tuple[float, float]) -> Image.Image:
    width, height = photo.size
    x, y = center
    focus_width, focus_height = width * .24, height * .26
    mask = Image.new("L", photo.size)
    ImageDraw.Draw(mask).ellipse((x - focus_width, y - focus_height, x + focus_width, y + focus_height), fill=255)
    feathered = mask.filter(ImageFilter.GaussianBlur(min(photo.size) / 18))
    return Image.composite(photo, photo.filter(ImageFilter.GaussianBlur(radius)), feathered)


def _watermark(photo: Image.Image, text: str) -> None:
    canvas = ImageDraw.Draw(photo)
    font_size = max(22, min(photo.size) // 20)
    font = ImageFont.load_default(size=font_size)
    fit_width = photo.width * .86
    length = canvas.textlength(text, font=font)
    if length > fit_width:
        font_size = max(8, int(font_size * fit_width / length))
        font = ImageFont.load_default(size=font_size)
    margin = max(16, min(photo.size) // 26)
    canvas.text((photo.width - margin, photo.height - margin), text, font=font, fill="white",
                anchor="rs", stroke_width=max(2, font_size // 18), stroke_fill="black")


def edit_photo(source: Path, destination: Path, *, aspect: str = "9:16", focus_x: float | None = None,
               focus_y: float | None = None, brightness: float = 1, contrast: float = 1, vibrance: float = 1,
               blur: float = 0, watermark: str = "") -> dict[str, str | int]:
    """Save a newly rendered image without changing the source photo."""
    if aspect not in PHOTO_SIZES:
        raise ImageEditError("Choose TikTok (9:16), YouTube (16:9), or square (1:1).")
    file_format = _output_format(destination)
    if source.resolve() == destination.resolve():
        raise ImageEditError("Choose a new file for the edited photo.")
    for value, low, high, label in (
        (brightness, 0.2, 2, "Brightness"), (contrast, 0.2, 2, "Contrast"),
        (vibrance, 0, 2, "Vibrance"), (blur, 0, 40, "Background blur"),
    ):
        _number(value, low, high, label)
    if focus_x is not None:
        _number(focus_x, 0, 1, "Horizontal focus")
    if focus_y is not None:
        _number(focus_y, 0, 1, "Vertical focus")
    watermark = unicodedata.normalize("NFC", watermark.strip())
    if len(watermark) > 80 or any(not char.isprintable() for char in watermark):
        raise ImageEditError("Watermarks must be one line and at most 80 characters.")

    source_photo = open_photo(source)
    auto_x, auto_y = _salient_focus(source_photo) if focus_x is None or focus_y is None else (.5, .5)
    photo, center = _crop(source_photo, PHOTO_SIZES[aspect],
                          auto_x if focus_x is None else focus_x, auto_y if focus_y is None else focus_y)
    if brightness != 1:
        photo = ImageEnhance.Brightness(photo).enhance(brightness)
    if contrast != 1:
        photo = ImageEnhance.Contrast(photo).enhance(contrast)
    if vibrance != 1:
        photo = _vibrance(photo, vibrance)
    if blur:
        photo = _background_blur(photo, blur, center)
    if watermark:
        _watermark(photo, watermark)

    return _save_photo(photo, destination, file_format)


def _output_format(destination: Path) -> str:
    file_format = _FILE_FORMATS.get(destination.suffix.lower())
    if not file_format:
        raise ImageEditError("Save edited photos as JPEG or PNG.")
    return file_format


def _save_photo(photo: Image.Image, destination: Path, file_format: str) -> dict[str, str | int]:
    wrote_output = False
    try:
        with destination.open("xb") as stream:
            wrote_output = True
            photo.save(stream, format=file_format, quality=92)
    except FileExistsError as exc:
        raise ImageEditError("Choose a new file for the edited photo.") from exc
    except OSError as exc:
        if wrote_output:
            destination.unlink(missing_ok=True)
        raise ImageEditError("SuperAI could not save the edited photo.") from exc
    return {"width": photo.width, "height": photo.height, "format": file_format}


def _flux_response(prompt: str, api_key: str, size: tuple[int, int]) -> bytes:
    deadline = time.monotonic() + 50
    payload = {
        "prompt": prompt,
        "image_size": {"width": size[0], "height": size[1]},
        "num_inference_steps": 4,
        "num_images": 1,
        "sync_mode": True,
        "enable_safety_checker": True,
        "output_format": "jpeg",
    }
    try:
        with (
            httpx.Client(timeout=httpx.Timeout(38, connect=6), follow_redirects=False, trust_env=False) as client,
            client.stream("POST", _FLUX_ROUTE, json=payload,
                          headers={"Authorization": f"Bearer {api_key}", "Accept-Encoding": "identity"}) as response,
        ):
            if response.status_code in (402, 429):
                raise ImageEditError("The Hugging Face account is out of free capacity or rate limited.")
            if response.status_code in (401, 403):
                raise ImageEditError("Hugging Face denied the configured image-generation key.")
            if not response.is_success:
                raise ImageEditError("Hugging Face FLUX image generation is currently unavailable.")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ImageEditError("FLUX returned an unsupported image response.")
            buffer = bytearray()
            for chunk in response.iter_raw():
                if time.monotonic() > deadline or len(buffer) + len(chunk) > _MAX_FLUX_RESPONSE_BYTES:
                    raise ImageEditError("FLUX image generation exceeded the response limit.")
                buffer.extend(chunk)
    except httpx.HTTPError:
        raise ImageEditError("Hugging Face FLUX could not be reached.") from None
    try:
        body = json.loads(buffer)
        flagged = body.get("has_nsfw_concepts")
        if isinstance(flagged, list) and any(flag is True for flag in flagged):
            raise ImageEditError("The image provider declined this design prompt.")
        prefix, _, encoded = body["images"][0]["url"].partition(",")
        if prefix not in _IMAGE_DATA_PREFIXES or not encoded:
            raise ImageEditError("FLUX did not return an inline image.")
        return base64.b64decode(encoded, validate=True)
    except (UnicodeError, json.JSONDecodeError, AttributeError, IndexError, KeyError, TypeError, binascii.Error):
        raise ImageEditError("FLUX returned an invalid image response.") from None


def generate_redesign(prompt: str, destination: Path, *, api_key: str, free_plan_confirmed: bool = False,
                      aspect: str = "16:9") -> dict[str, str | int]:
    """Generate a concept image after the caller approves a free-account request."""
    if free_plan_confirmed is not True or not re.fullmatch(r"hf_[A-Za-z0-9]{8,256}", api_key):
        raise ImageEditError("Configure a confirmed free-only Hugging Face account for design concepts.")
    if aspect not in PHOTO_SIZES:
        raise ImageEditError("Choose TikTok (9:16), YouTube (16:9), or square (1:1).")
    if not (prompt := prompt.strip()) or len(prompt) > 2400:
        raise ImageEditError("Use a design prompt between 1 and 2,400 characters.")
    file_format = _output_format(destination)
    if destination.exists() or not destination.parent.is_dir():
        raise ImageEditError("Choose a new file for the design concept.")
    photo = open_photo(_flux_response(prompt, api_key, _FLUX_SIZES[aspect]))
    rendered, _ = _crop(photo, PHOTO_SIZES[aspect], .5, .5)
    result = _save_photo(rendered, destination, file_format)
    return {**result, "provider": "Hugging Face", "model": "FLUX.1-schnell"}
