"""Private photo-to-video rendering, local narration, and output verification."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

from voice import speak

FPS = 24
SHORT_SIZE = (1080, 1920)
WIDE_SIZE = (1920, 1080)
STYLES = ("rain", "ocean", "forest")
CAPTION_POS = (91, 1340)
CAPTION_SAMPLE = (115, 1367)
CAPTION_COLOR = (255, 214, 76)
VOICE_START = 0.24
VOICE_GAP = 0.13
MAX_SHORT_PHOTOS = 6
logger = logging.getLogger(__name__)
_cancel_event: ContextVar[Event | None] = ContextVar("studio_media_cancellation", default=None)

_BEDS = {
    "rain": ("pink", 420, 6800, 1.5),
    "ocean": ("brown", 80, 1050, 2.8),
    "forest": ("pink", 290, 4600, 1.9),
}


class MediaError(ValueError):
    """An actionable message suitable for the Studio status panel."""


class MediaCancelled(MediaError):
    """A Studio render was stopped before completion."""

    def __init__(self):
        super().__init__("Studio render stopped.")


@contextlib.contextmanager
def media_cancellation(event: Event) -> Iterator[None]:
    """Scope a stop event to this Studio job and its media subprocesses."""
    current = _cancel_event.set(event)
    try:
        check_media_cancellation()
        yield
    finally:
        _cancel_event.reset(current)


def check_media_cancellation() -> None:
    event = _cancel_event.get()
    if event is not None and event.is_set():
        raise MediaCancelled()


class AudioQualityError(MediaError):
    """A mix can be corrected without encoding the video again."""

    def __init__(self, message: str, gain: float):
        super().__init__(message)
        self.gain = gain


class VideoDurationError(MediaError):
    """The rendered visual track needs one duration correction."""

    def __init__(self):
        super().__init__("The rendered video did not match the selected duration.")


@dataclass(frozen=True)
class Runtime:
    ffmpeg: str
    ffprobe: str | None


@dataclass(frozen=True)
class Cue:
    text: str
    start: float
    end: float

    def as_dict(self) -> dict[str, str | float]:
        return {"text": self.text, "start": round(self.start, 3), "end": round(self.end, 3)}


def media_runtime() -> Runtime:
    """Use the installed FFmpeg/FFprobe pair, or the private bundled executable."""
    probe = shutil.which("ffprobe")
    executable = shutil.which("ffmpeg")
    if executable is None:
        try:
            import imageio_ffmpeg

            executable = imageio_ffmpeg.get_ffmpeg_exe()
        except (ImportError, OSError, RuntimeError):
            raise MediaError("FFmpeg is unavailable. Install the reviewed FFmpeg package or restore the bundled runtime.") from None
    return Runtime(executable, probe)


def _wait_for_media(process: subprocess.Popen[bytes], timeout: int) -> tuple[bytes, bytes]:
    deadline = time.monotonic() + timeout
    cancellable = _cancel_event.get() is not None
    while True:
        check_media_cancellation()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MediaError("The media step timed out. Try fewer photos or a shorter video.")
        try:
            return process.communicate(timeout=min(remaining, 0.15) if cancellable else remaining)
        except subprocess.TimeoutExpired:
            continue


def run_media(executable: str, args: Sequence[str], directory: Path, *, timeout: int) -> subprocess.CompletedProcess[bytes]:
    check_media_cancellation()
    command = [executable, *args]
    try:
        # This process owns only the fixed encoder/probe and sends user text through staged files.
        with subprocess.Popen(  # nosec B603
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=directory,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            try:
                stdout, stderr = _wait_for_media(process, timeout)
            except BaseException:
                if process.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                raise
            check_media_cancellation()
            result = subprocess.CompletedProcess(command, process.wait(), stdout, stderr)
            result.check_returncode()
            return result
    except subprocess.CalledProcessError as exc:
        raise MediaError("FFmpeg could not complete the media step.") from exc
    except OSError:
        raise MediaError("Windows could not launch the media runtime.") from None


def run_ffmpeg(runtime: Runtime, args: Sequence[str], directory: Path, *, timeout: int = 120) -> subprocess.CompletedProcess[bytes]:
    return run_media(runtime.ffmpeg, ["-hide_banner", "-nostdin", *args], directory, timeout=timeout)


def _wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as audio:
        return audio.getnframes() / audio.getframerate()


def _paragraphs(title: str, script: str, duration: int) -> list[str]:
    if not script.strip():
        subject = title.strip()[:108]
        first = f"Take a closer look at {subject}." if subject else "Take a closer look."
        script = f"{first} Start with the big picture. Then watch how the smaller details change the story. What caught your eye first?"
    text = " ".join(script.split())[:1200]
    phrases = []
    remaining = max(18, int(duration * 3.1))
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        words = sentence.split()[:remaining]
        for start in range(0, len(words), 7):
            phrases.append(" ".join(words[start:start + 7]))
        remaining -= len(words)
        if remaining == 0:
            break
    if not phrases:
        raise MediaError("Enter a script with words to narrate.")
    return phrases


async def _fetch_edge_voice(text: str, output: Path, metadata: Path) -> None:
    import edge_tts

    async with asyncio.timeout(18):
        voice = edge_tts.Communicate(text, "en-US-AriaNeural", boundary="WordBoundary",
                                     connect_timeout=6, receive_timeout=8, max_retries=0)
        if _cancel_event.get() is None:
            await voice.save(str(output), str(metadata))
            return
        download = asyncio.create_task(voice.save(str(output), str(metadata)))
        try:
            while not download.done():
                check_media_cancellation()
                await asyncio.wait({download}, timeout=0.15)
            await download
            check_media_cancellation()
        finally:
            if not download.done():
                download.cancel()
                await asyncio.gather(download, return_exceptions=True)


def _cloud_narration(runtime: Runtime, phrases: list[str], directory: Path) -> tuple[Path, list[Cue]] | None:
    from aiohttp import ClientError
    from edge_tts.exceptions import EdgeTTSException

    output, metadata = directory / "online.mp3", directory / "word-timing.jsonl"
    try:
        asyncio.run(_fetch_edge_voice(" ".join(phrases), output, metadata))
        if not output.is_file() or not metadata.is_file():
            return None
        words = [json.loads(line) for line in metadata.read_text(encoding="utf-8").splitlines()]
        boundaries = [(row["offset"] / 10_000_000, (row["offset"] + row["duration"]) / 10_000_000)
                      for row in words if row.get("type") == "WordBoundary"]
        if not boundaries or any(end <= start or start < 0 for start, end in boundaries):
            return None
        if len(boundaries) == sum(len(phrase.split()) for phrase in phrases):
            counts = [len(phrase.split()) for phrase in phrases]
            display = phrases
        else:
            counts = [min(7, len(boundaries) - start) for start in range(0, len(boundaries), 7)]
            written = [row["text"] for row in words if row.get("type") == "WordBoundary"]
            display = [" ".join(written[start:start + 7]) for start in range(0, len(written), 7)]
        cues = []
        index = 0
        for text, count in zip(display, counts, strict=True):
            cues.append(Cue(text, boundaries[index][0], boundaries[index + count - 1][1]))
            index += count
        decoded = directory / "online.wav"
        run_ffmpeg(runtime, ["-y", "-v", "error", "-i", output.name,
                             "-ar", "22050", "-ac", "1", "-c:a", "pcm_s16le", decoded.name], directory)
        return decoded, cues
    except MediaCancelled:
        raise
    except (ClientError, EdgeTTSException, ImportError, MediaError, OSError, RuntimeError, ValueError):
        logger.info("Online narration was unavailable. Using on-device speech.")
        return None


def _offline_narration(phrases: list[str], directory: Path) -> tuple[Path, list[Cue]]:
    output, cues, cursor = directory / "offline.wav", [], 0.0
    try:
        with wave.open(str(output), "wb") as merged:
            waveform = None
            for phrase in phrases:
                check_media_cancellation()
                with wave.open(io.BytesIO(speak(phrase)), "rb") as segment:
                    shape = (segment.getnchannels(), segment.getsampwidth(), segment.getframerate())
                    if waveform is None:
                        waveform = shape
                        merged.setnchannels(shape[0])
                        merged.setsampwidth(shape[1])
                        merged.setframerate(shape[2])
                    channels, width, rate = shape
                    if shape != waveform or width != 2:
                        raise MediaError("The Windows voice returned an unsupported audio format.")
                    frames = segment.getnframes()
                    data = segment.readframes(frames)
                if not data or frames < rate * 0.10:
                    raise MediaError("The Windows voice could not narrate one of the script lines.")
                merged.writeframesraw(data)
                cues.append(Cue(phrase, cursor, cursor + frames / rate))
                gap = round(rate * VOICE_GAP)
                merged.writeframesraw(b"\0" * gap * channels * width)
                cursor += (frames + gap) / rate
    except (OSError, RuntimeError, ValueError, wave.Error) as exc:
        if isinstance(exc, MediaError):
            raise
        raise MediaError("On-device narration failed. Enable a Windows speech voice or choose online narration.") from exc
    return output, cues


def _voice_track(runtime: Runtime, phrases: list[str], directory: Path, duration: int,
                 cloud_voice: bool) -> tuple[Path, list[Cue], str]:
    online = None
    if cloud_voice:
        try:
            online = _cloud_narration(runtime, phrases, directory)
        except ImportError:
            logger.info("The online narration package is unavailable. Using on-device speech.")
    source, cues = online or _offline_narration(phrases, directory)
    source_duration = _wav_seconds(source)
    tempo = max(1.0, source_duration / (duration - 0.72))
    if not 0.3 < source_duration < 90 or tempo > 3:
        raise MediaError("The narration is too long for the chosen duration. Shorten the script.")
    normalized = directory / "voice.wav"
    tempo_parts = [f"atempo={tempo:.9f}"] if tempo <= 2 else ["atempo=2", f"atempo={tempo / 2:.9f}"]
    effects = ",".join([*tempo_parts, "adelay=240:all=1", "apad", f"atrim=duration={duration}"])
    run_ffmpeg(runtime, ["-y", "-v", "error", "-i", source.name, "-af", effects, "-ar", "48000", "-ac", "2",
                         "-c:a", "pcm_s16le", normalized.name], directory)
    timed = [Cue(cue.text, VOICE_START + cue.start / tempo,
                 min(duration - 0.12, VOICE_START + cue.end / tempo + 0.05)) for cue in cues]
    return normalized, timed, "Microsoft Edge online" if online else "Windows Speech (on-device)"


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "segoeuib.ttf",
                  Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]
    for path in candidates:
        with contextlib.suppress(OSError):
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default(size=size)


def _wrapped_caption(draw: ImageDraw.ImageDraw, text: str) -> tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]:
    # Caption lines are bounded by the actual font width, including long unspaced text.
    for size in (62, 55, 47, 39):
        font = _font(size)
        lines: list[str] = []
        current = ""
        for word in text.split():
            line = f"{current} {word}".strip()
            if current and draw.textlength(line, font=font) > 765:
                lines.append(current)
                current = word
            else:
                current = line
        if current:
            lines.append(current)
        if len(lines) <= 3 and all(draw.textlength(line, font=font) <= 765 for line in lines):
            return "\n".join(lines), font
    # Remove portions of pathological strings which otherwise sit beyond the safe area.
    return "\n".join(text[:126][index:index + 31] for index in range(0, len(text[:126]), 31))[:94], _font(31)


def _caption_png(text: str, target: Path) -> None:
    layer = Image.new("RGBA", (898, 250))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle((0, 0, 897, 249), radius=34, fill=(9, 13, 21, 235))
    draw.rounded_rectangle((16, 16, 27, 237), radius=5, fill=(*CAPTION_COLOR, 255))
    caption, font = _wrapped_caption(draw, text)
    bounds = draw.multiline_textbbox((0, 0), caption, font=font, align="center", spacing=7)
    width, height = bounds[2] - bounds[0], bounds[3] - bounds[1]
    draw.multiline_text(((898 - width) / 2 - bounds[0], (250 - height) / 2 - bounds[1]), caption,
                        font=font, align="center", spacing=7, fill=(250, 252, 255, 255),
                        stroke_width=1, stroke_fill=(11, 17, 25, 255))
    layer.save(target, format="PNG")


def _prepare_photo(source: Path, destination: Path, size: tuple[int, int]) -> None:
    from image_editor import open_photo

    try:
        with open_photo(source) as photo:
            crop = ImageOps.fit(photo, size, method=Image.Resampling.LANCZOS, centering=(0.5, 0.44))
            crop = ImageEnhance.Color(crop).enhance(1.08)
            crop = ImageEnhance.Contrast(crop).enhance(1.04)
            crop.save(destination, format="PNG")
    except (OSError, ValueError) as exc:
        raise MediaError("An uploaded photo could not be opened. Use a valid JPEG, PNG, or WebP image.") from exc


def _video_encoder(*, crf: int = 19) -> list[str]:
    return ["-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-threads", "3", "-movflags", "+faststart"]


def _render_short(runtime: Runtime, photos: Sequence[Path], cues: Sequence[Cue], directory: Path,
                  duration: int) -> Path:
    total = duration * FPS
    overlap = min(12, total // (len(photos) * 4))
    per_clip, remainder = divmod(total + (len(photos) - 1) * overlap, len(photos))
    frames = [per_clip + (index < remainder) for index in range(len(photos))]
    inputs, graph = [], []
    output = directory / "visual.mp4"
    for index, (photo, count) in enumerate(zip(photos, frames, strict=True)):
        check_media_cancellation()
        prepared = directory / f"photo-{index}.png"
        _prepare_photo(photo, prepared, (1350, 2400))
        inputs.extend(("-i", prepared.name))
        fraction = f"on/{max(count - 1, 1)}"
        zoom = f"1.014+0.09*{fraction}" if index % 2 == 0 else f"1.104-0.09*{fraction}"
        x = f"0.36+0.26*{fraction}" if index % 2 == 0 else f"0.64-0.26*{fraction}"
        graph.append(f"[{index}:v]zoompan=z='{zoom}':x='(iw-iw/zoom)*({x})':"
                     f"y='(ih-ih/zoom)*(0.44+0.09*{fraction})':d={count}:"
                     f"s={SHORT_SIZE[0]}x{SHORT_SIZE[1]}:fps={FPS},format=yuv444p,settb=1/{FPS}[z{index}]")
    label, previous = "z0", frames[0]
    for index in range(1, len(photos)):
        offset = (previous - overlap) / FPS
        graph.append(f"[{label}][z{index}]xfade=transition=fade:duration={overlap / FPS:.6f}:"
                     f"offset={offset:.9f}[t{index}]")
        label = f"t{index}"
        previous += frames[index] - overlap
    for index, cue in enumerate(cues):
        check_media_cancellation()
        cap = directory / f"caption-{index}.png"
        _caption_png(cue.text, cap)
        inputs.extend(("-i", cap.name))
        graph.append(f"[{label}][{len(photos) + index}:v]overlay=x={CAPTION_POS[0]}:y={CAPTION_POS[1]}:"
                     f"enable='between(t,{cue.start:.6f},{cue.end:.6f})'[c{index}]")
        label = f"c{index}"
    run_ffmpeg(runtime, ["-y", "-v", "error", *inputs, "-filter_complex_threads", "1", "-filter_complex", ";".join(graph),
                         "-map", f"[{label}]", "-frames:v", str(total), *_video_encoder(), output.name], directory)
    return output


def render_nature_visual(runtime: Runtime, photo: Path, directory: Path, duration: int) -> Path:
    total = duration * FPS
    output = directory / "visual.mp4"
    zoompan = (f"zoompan=z='1.044-0.024*cos(2*PI*on/{total})':"
               f"x='(iw-iw/zoom)*(0.5+0.1*sin(2*PI*on/{total}))':"
               f"y='(ih-ih/zoom)*(0.5+0.1*sin(2*PI*on/{total}))':d={total}:s={WIDE_SIZE[0]}x{WIDE_SIZE[1]}:fps={FPS}")
    run_ffmpeg(runtime, ["-y", "-v", "error", "-i", photo.name, "-vf", zoompan, "-frames:v", str(total),
                         *_video_encoder(crf=23), output.name], directory, timeout=max(120, duration * 3))
    return output


def _audio_inputs(style: str, duration: int) -> tuple[str, str]:
    color, highpass, lowpass, motion = _BEDS[style]
    filter_input = f"anoisesrc=sample_rate=48000:amplitude=0.7:color={color}:seed=79427:d={duration + 1}"
    # A one-second tail overlaps the first second, making the noise bed periodic.
    filters = (f"highpass=f={highpass},lowpass=f={lowpass},aformat=channel_layouts=stereo,asplit=2[n0][n1];"
               f"[n0]atrim=end=1,asetpts=PTS-STARTPTS[head];"
               f"[n1]atrim=start=1:end={duration + 1},asetpts=PTS-STARTPTS[body];"
               f"[body][head]acrossfade=d=1:c1=tri:c2=tri,"
               f"volume='0.72+0.23*sin(2*PI*floor({duration}/{motion})*t/{duration})':eval=frame")
    return filter_input, filters


def mux_audio(runtime: Runtime, visual: Path, voice: Path | None, directory: Path, duration: int,
              style: str, *, gain: float = 1) -> Path:
    noise, filtered = _audio_inputs(style, duration)
    output = directory / "checked.mp4"
    voice_input = ["-i", voice.name] if voice else []
    if voice:
        # Music/noise falls under actual utterances and recovers in the pauses.
        graph = (f"[2:a]{filtered},volume=0.44[bed];"
                 "[1:a]highpass=f=85,acompressor=threshold=0.13:ratio=2.1,volume=2.0,asplit=2[spoken][key];"
                 "[bed][key]sidechaincompress=threshold=0.018:ratio=9:attack=14:release=260[duck];"
                 f"[duck][spoken]amix=inputs=2:duration=longest:normalize=0,volume={gain:.6f},"
                 "alimiter=limit=0.77:level=false:latency=1[audio]")
    else:
        graph = f"[1:a]{filtered},volume={gain:.6f},alimiter=limit=0.70:level=false:latency=1[audio]"
    run_ffmpeg(runtime, ["-y", "-v", "error", "-i", visual.name, *voice_input, "-f", "lavfi", "-i", noise,
                         "-filter_complex_threads", "1", "-filter_complex", graph, "-map", "0:v:0",
                         "-map", "[audio]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                         "-t", str(duration), "-movflags", "+faststart", output.name],
               directory, timeout=max(120, duration * 2))
    return output


def _fallback_probe(runtime: Runtime, path: Path) -> tuple[tuple[int, int], float, float, str, str]:
    args = ["-nostats", "-progress", "pipe:1", "-i", path.name, "-map", "0:v:0",
            "-an", "-f", "null", "-"]
    probe = run_ffmpeg(runtime, args, path.parent, timeout=300)
    logs = probe.stderr.decode("utf-8", "replace")
    video = re.search(r"Video: (\w+)[^\r\n]*?\b([1-9]\d{2,3})x([1-9]\d{2,3})\b", logs)
    audio = re.search(r"Audio: (\w+)", logs)
    duration = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", logs)
    visual_times = re.findall(rb"out_time_us=(\d+)", probe.stdout)
    if not (video and audio and duration and visual_times):
        raise MediaError("FFmpeg could not verify the video and audio tracks.")
    seconds = 3600 * int(duration[1]) + 60 * int(duration[2]) + float(duration[3])
    visual_duration = int(visual_times[-1]) / 1_000_000
    return (int(video[2]), int(video[3])), seconds, visual_duration, video[1], audio[1]


def _metadata(runtime: Runtime, path: Path) -> tuple[tuple[int, int], float, float, str, str]:
    if not runtime.ffprobe:
        return _fallback_probe(runtime, path)
    data = run_media(runtime.ffprobe, [
        "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height,duration:format=duration",
        "-of", "json", path.name,
    ], path.parent, timeout=30)
    try:
        metadata = json.loads(data.stdout)
        video = next(stream for stream in metadata["streams"] if stream["codec_type"] == "video")
        audio = next(stream for stream in metadata["streams"] if stream["codec_type"] == "audio")
        resolution = (int(video["width"]), int(video["height"]))
        return resolution, float(metadata["format"]["duration"]), float(video["duration"]), video["codec_name"], audio["codec_name"]
    except (ValueError, KeyError, StopIteration, TypeError) as exc:
        raise MediaError("FFprobe could not verify the video and audio tracks.") from exc


def _caption_checks(runtime: Runtime, path: Path, cues: Sequence[Cue]) -> bool:
    if not cues:
        return True
    # Decode a real frame inside every cue. Check the marker and white lettering against the dark plate.
    frame_numbers = {round((cue.start + (cue.end - cue.start) / 2) * FPS) for cue in cues}
    expression = "+".join(f"eq(n,{frame})" for frame in sorted(frame_numbers))
    x, y = CAPTION_SAMPLE
    marker_width = 4 * 4 * 3
    marker_args = ["-v", "error", "-i", path.name, "-an",
                   "-vf", f"select='{expression}',crop=4:4:{x}:{y}", "-fps_mode", "passthrough",
                   "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    marker_pixels = run_ffmpeg(runtime, marker_args, path.parent).stdout
    if len(marker_pixels) != len(frame_numbers) * marker_width:
        return False
    for offset in range(0, len(marker_pixels), marker_width):
        # Color matrices and chroma subsampling slightly change the decoded colors.
        if sum(marker_pixels[i] >= 165 and marker_pixels[i + 1] >= 130 and marker_pixels[i + 2] < 155
               for i in range(offset, offset + marker_width, 3)) < 12:
            return False
    glyph_width, glyph_height = 390, 105
    glyph_args = ["-v", "error", "-i", path.name, "-an",
                  "-vf", f"select='{expression}',crop=780:210:149:1360,scale={glyph_width}:{glyph_height}",
                  "-fps_mode", "passthrough", "-pix_fmt", "gray", "-f", "rawvideo", "-"]
    glyphs = run_ffmpeg(runtime, glyph_args, path.parent).stdout
    glyph_frame = glyph_width * glyph_height
    return (len(glyphs) == len(frame_numbers) * glyph_frame
            and all(sum(value > 190 for value in glyphs[offset:offset + glyph_frame]) >= 40
                    for offset in range(0, len(glyphs), glyph_frame)))


def audit_video(runtime: Runtime, path: Path, dimensions: tuple[int, int], duration: int,
                cues: Sequence[Cue] = ()) -> dict[str, Any]:
    resolution, actual, video_duration, video_codec, audio_codec = _metadata(runtime, path)
    if resolution != dimensions:
        raise MediaError("The rendered video did not match the selected resolution.")
    if any(not math.isfinite(value) or abs(value - duration) > 0.14 for value in (actual, video_duration)):
        raise VideoDurationError()
    if (video_codec, audio_codec) != ("h264", "aac"):
        raise MediaError("The rendered video lacks browser-compatible H.264 and AAC tracks.")
    # This pass decodes both streams and catches errors a container metadata probe cannot see.
    diagnostic = run_ffmpeg(runtime, ["-xerror", "-i", path.name, "-vf", "blackdetect=d=0.4:pix_th=0.09:pic_th=0.985",
                                     "-af", "volumedetect,silencedetect=noise=-52dB:d=1.5", "-f", "null", "-"],
                            path.parent, timeout=max(100, duration * 2)).stderr.decode("utf-8", "replace")
    peak = re.search(r"max_volume:\s*(-?[\d.]+) dB", diagnostic)
    mean = re.search(r"mean_volume:\s*(-?[\d.]+) dB", diagnostic)
    if not peak or not mean:
        raise AudioQualityError("The audio mix could not be measured. Try a different soundscape.", 1.8)
    peak_db = float(peak[1])
    mean_db = float(mean[1])
    if peak_db > -0.45:
        raise AudioQualityError("The audio mix was too loud.", 0.60)
    if peak_db < -29.0 or mean_db < -43.0 or "silence_start:" in diagnostic:
        raise AudioQualityError("The audio mix was too quiet or contained a silent section.", 2.4)
    if "black_start:" in diagnostic:
        raise MediaError("One or more video frames were blank. Try brighter source photos.")
    if not _caption_checks(runtime, path, cues):
        raise MediaError("The quality check could not verify all burned-in captions.")
    return {"passed": True, "width": resolution[0], "height": resolution[1], "duration": round(actual, 3),
            "video_codec": video_codec, "audio_codec": audio_codec, "peak_dbfs": peak_db, "mean_dbfs": mean_db,
            "captions_verified": len(cues), "probe": "ffprobe" if runtime.ffprobe else "ffmpeg"}


def _correct_visual_length(runtime: Runtime, visual: Path, directory: Path, duration: int) -> Path:
    output = directory / "retimed.mp4"
    correction = f"tpad=stop_mode=clone:stop_duration={duration},trim=duration={duration},setpts=PTS-STARTPTS"
    run_ffmpeg(runtime, ["-y", "-v", "error", "-i", visual.name, "-vf", correction,
                         "-frames:v", str(duration * FPS), *_video_encoder(), output.name],
               directory, timeout=max(120, duration * 3))
    return output


def finish_video(runtime: Runtime, visual: Path, voice: Path | None, output: Path, directory: Path, duration: int,
                 dimensions: tuple[int, int], style: str, cues: Sequence[Cue],
                 progress: Callable[[str], None]) -> dict[str, Any]:
    progress("Mixing original audio and checking the rendered video")
    remix, retimed = False, False
    gain = 1.0
    while True:
        mixed = mux_audio(runtime, visual, voice, directory, duration, style, gain=gain)
        try:
            quality = audit_video(runtime, mixed, dimensions, duration, cues)
            break
        except AudioQualityError as exc:
            if remix:
                raise
            progress("Adjusting the audio mix and repeating the quality check")
            gain, remix = exc.gain, True
        except VideoDurationError:
            if retimed:
                raise
            progress("Correcting the video duration and repeating the quality check")
            visual = _correct_visual_length(runtime, visual, directory, duration)
            retimed = True
    check_media_cancellation()
    quality.update(audio_remixed=remix, duration_corrected=retimed)
    os.replace(mixed, output)
    return quality


def create_tiktok_from_photos(photos: Sequence[Path], output: Path, *, title: str = "", script: str = "",
                              duration: int = 12, style: str = "rain", cloud_voice: bool = False,
                              progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Write a verified vertical short from photos and an optional vision-authored script."""
    if not 1 <= len(photos) <= MAX_SHORT_PHOTOS:
        raise MediaError(f"Choose between 1 and {MAX_SHORT_PHOTOS} photos.")
    if type(duration) is not int or not 10 <= duration <= 20:
        raise MediaError("Choose a duration between 10 and 20 seconds.")
    if style not in STYLES:
        raise MediaError("Choose rain, ocean, or forest for the soundscape.")
    if output.suffix.casefold() != ".mp4":
        raise MediaError("Choose an MP4 output file.")
    update = progress if progress is not None else lambda _: None
    runtime = media_runtime()
    label = " ".join(title.split())[:100] or "A closer look"
    phrases = _paragraphs(title, script, duration)
    with tempfile.TemporaryDirectory(prefix=".render-", dir=output.parent) as folder:
        staging = Path(folder)
        update("Preparing narration and timed captions")
        voice, cues, provider = _voice_track(runtime, phrases, staging, duration, cloud_voice)
        update("Animating photos, crossfading scenes, and burning in captions")
        visual = _render_short(runtime, photos, cues, staging, duration)
        quality = finish_video(runtime, visual, voice, output, staging, duration, SHORT_SIZE, style, cues, update)
    return {"title": label, "description": " ".join(phrases), "tags": ["short video", "photo story"],
            "captions": [cue.as_dict() for cue in cues], "quality": quality, "voice": provider,
            "style": style, "duration": duration, "audio_ducking": True}
