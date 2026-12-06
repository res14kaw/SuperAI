"""Offline nature-loop production and YouTube metadata."""

from __future__ import annotations

import math
import random
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter

from video_director import (
    STYLES,
    WIDE_SIZE,
    MediaError,
    finish_video,
    media_runtime,
    render_nature_visual,
)

_STORY = {
    "rain": ("Rain Over the Valley", "steady rain over a quiet mountain valley",
             ["rain sounds", "rain ambience", "mountain rain", "study ambience"]),
    "ocean": ("Calm Waves at Dusk", "slow waves along a quiet coastline at dusk",
              ["ocean waves", "ocean sounds", "coastal ambience", "relaxation"]),
    "forest": ("Forest at First Light", "a secluded forest as the morning light comes through",
               ["forest sounds", "forest ambience", "nature sounds", "focus ambience"]),
}
_PALETTES = {
    "rain": ((39, 64, 87), (107, 132, 146), (24, 55, 73), (129, 166, 167)),
    "ocean": ((49, 48, 90), (185, 135, 147), (32, 68, 102), (249, 194, 145)),
    "forest": ((27, 70, 62), (159, 171, 108), (26, 55, 46), (245, 222, 143)),
}


def _color(start: tuple[int, int, int], finish: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    red, green, blue = (round(left + (right - left) * amount) for left, right in zip(start, finish, strict=True))
    return red, green, blue


def _pines(draw: ImageDraw.ImageDraw, x: int, foot: int, height: int, color: tuple[int, int, int]) -> None:
    for branch in range(4):
        gap = height * (0.19 + 0.072 * branch)
        base = foot - (3 - branch) * height * 0.16
        tip = base - 0.46 * height
        draw.polygon(((x, tip), (x - gap, base), (x + gap, base)), fill=color)
    draw.rectangle((x - height * 0.019, foot - height * 0.20, x + height * 0.019, foot + height * 0.08), fill=color)


def _nature_plate(style: str, destination: Path) -> None:
    size = (2048, 1152)
    width, height = size
    horizon = round(height * 0.57)
    sky, sunset, shadow, light = _PALETTES[style]
    canvas = Image.new("RGB", size)
    draw = ImageDraw.Draw(canvas)
    # A fixed seed keeps the illustrated landscape reproducible.
    rng = random.Random(5893)  # nosec B311
    waterline = _color(shadow, sunset, 0.56)
    for y in range(height):
        if y < horizon:
            color = _color(sky, sunset, (y / horizon) ** 1.5)
        else:
            color = _color(waterline, shadow, (y - horizon) / (height - horizon))
        draw.line((0, y, width, y), fill=color)
    glow = Image.new("RGBA", size)
    halo = ImageDraw.Draw(glow)
    if style == "rain":
        halo.ellipse((490, 152, 1630, 546), fill=(*light, 38))
    else:
        halo.ellipse((1180, 288, 1450, 556), fill=(*light, 130))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), glow.filter(ImageFilter.GaussianBlur(52))).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    for layer in range(4):
        if style == "ocean" and layer > 1:
            break
        offset = layer * 33
        center = horizon - 35 + offset
        color = _color(sunset, shadow, 0.41 + layer * 0.16)
        ridge = []
        wave_height = 54 + layer * 12
        for x in range(0, width + 49, 48):
            wave = math.sin(x * 0.0032 + layer * 0.96) * wave_height * 0.65
            detail = math.cos(x * 0.009 + layer) * wave_height * 0.16 + rng.randrange(-13, 14)
            ridge.append((x, round(center - wave - detail)))
        draw.polygon([*ridge, (width, horizon + 45 + offset), (0, horizon + 45 + offset)], fill=color)
    for _ in range(245):
        distance = rng.random() ** 1.15
        y = round(horizon + 30 + (height - horizon - 10) * distance)
        x = rng.randrange(-150, width)
        length = rng.randrange(18, 175) * (0.31 + distance)
        color = _color(shadow, light, rng.uniform(0.14, 0.33))
        draw.line((x, y, x + length, y), fill=color, width=1 + round(distance * 2))
    if style in {"forest", "rain"}:
        for _ in range(72 if style == "forest" else 36):
            x = rng.randrange(-70, width + 40)
            if style == "rain" and width * 0.22 < x < width * 0.80:
                continue
            base = height - rng.randrange(-66, 95)
            tree = rng.randrange(105, 333) if style == "forest" else rng.randrange(87, 248)
            _pines(draw, x, base, tree, _color(shadow, sky, rng.uniform(0.08, 0.27)))
    if style == "rain":
        droplets = Image.new("RGBA", size)
        rain = ImageDraw.Draw(droplets)
        for _ in range(560):
            x, y = rng.randrange(width), rng.randrange(height)
            length = rng.randrange(4, 40)
            rain.line((x, y, x + length // 5, y + length), fill=(189, 217, 228, rng.randrange(9, 30)))
        canvas = Image.alpha_composite(canvas.convert("RGBA"), droplets).convert("RGB")
    canvas.save(destination, format="PNG")


def create_nature_video(output: Path, *, title: str = "", duration: int = 30, style: str = "rain",
                        progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    if style not in STYLES:
        raise MediaError("Choose rain, ocean, or forest for the soundscape.")
    if type(duration) is not int or not 10 <= duration <= 300:
        raise MediaError("Choose a duration between 10 and 300 seconds for the nature loop.")
    if output.suffix.casefold() != ".mp4":
        raise MediaError("Choose an MP4 output file.")
    update = progress if progress is not None else lambda _: None
    runtime = media_runtime()
    base, scene, tags = _STORY[style]
    label = " ".join(title.split())[:100] or f"{base} | Nature Sounds for Relaxing & Focus"
    description = (f"Settle in with {scene}. This original {duration}-second 1080p soundscape loops for a quiet background "
                   "while working, studying, or winding down. The visuals and sound were created for this video.")
    with tempfile.TemporaryDirectory(prefix=".nature-", dir=output.parent) as folder:
        staging = Path(folder)
        update("Illustrating and animating a seamless landscape loop")
        photo = staging / "nature.png"
        _nature_plate(style, photo)
        visual = render_nature_visual(runtime, photo, staging, duration)
        quality = finish_video(runtime, visual, None, output, staging, duration, WIDE_SIZE, style, (), update)
    return {"title": label, "description": description, "tags": tags, "quality": quality, "captions": [],
            "style": style, "duration": duration, "loop": True}
