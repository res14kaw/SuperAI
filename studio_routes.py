"""Background Studio media jobs and account-scoped, one-use YouTube approval."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import time
from collections import deque
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Event
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from starlette.datastructures import UploadFile

from chat_progress import progress, short_detail, sse
from connection_providers import ConnectionError
from image_editor import ImageEditError, edit_photo, generate_redesign
from live_data_agents import stock_market_agent, weather_agent, world_clock_agent
from privacy import sensitive_text
from session_auth import COOKIE_NAME
from studio_cloud import StudioCloudError, vision_text, youtube_upload
from tools import WorkspaceError
from video_director import (
    MediaCancelled,
    MediaError,
    check_media_cancellation,
    create_tiktok_from_photos,
    media_cancellation,
)
from youtube_studio import create_nature_video

if TYPE_CHECKING:
    from privacy import SecretRedactor
    from tools import Workspace

MAX_STUDIO_REQUEST = 31 * 1024 * 1024
_MAX_IMAGE_BYTES = 6 * 1024 * 1024
_JOB_ID = re.compile(r"[a-f0-9]{32}\Z")
_OUTPUTS = {"tiktok": "video.mp4", "nature": "video.mp4", "photo": "photo.jpg", "redesign": "photo.jpg"}
_PHOTO_COUNTS = {"tiktok": range(1, 6), "nature": range(1), "photo": range(1, 2), "redesign": range(1, 2)}
_log = logging.getLogger("superai.studio")


class StudioJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["tiktok", "nature", "photo", "redesign"]
    title: str = Field(default="", max_length=100)
    script: str = Field(default="", max_length=750)
    duration: int = Field(default=12, ge=10, le=300)
    style: Literal["rain", "ocean", "forest"] = "rain"
    cloud_vision: bool = False
    cloud_voice: bool = False
    aspect: Literal["9:16", "16:9", "1:1"] = "9:16"
    focus_x: float | None = Field(default=None, ge=0, le=1)
    focus_y: float | None = Field(default=None, ge=0, le=1)
    brightness: float = Field(default=1, ge=0.2, le=2)
    contrast: float = Field(default=1, ge=0.2, le=2)
    vibrance: float = Field(default=1, ge=0, le=2)
    blur: float = Field(default=0, ge=0, le=40)
    watermark: str = Field(default="", max_length=80)


class UploadPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connection_id: str = Field(min_length=1, max_length=80)


class StudioApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval: str = Field(pattern=r"^[a-f0-9]{32}$")
    allow: StrictBool

def _require_laptop(phone_peer: bool) -> None:
    if phone_peer:
        raise HTTPException(403, "Use the laptop SuperAI window for Studio changes.")


def _local(request: Request) -> None:
    _require_laptop(request.state.phone_peer)


def _check_photo_count(spec: StudioJob, count: int) -> None:
    if count not in _PHOTO_COUNTS[spec.kind] or spec.kind == "tiktok" and spec.duration > 20:
        raise HTTPException(422, "Choose the required photos and a 10–20 second duration for TikTok.")


def _copy_studio_photos(workspace: Workspace, paths: list[str], folder: Path) -> list[Path]:
    photos = []
    for path in paths:
        candidate = PureWindowsPath(path)
        if not candidate.parts or candidate.anchor or len(path) > 220:
            raise HTTPException(422, "Choose a relative workspace photo path.")
        try:
            with workspace._open_file(path) as (info, stream):
                if not 1 <= info.st_size <= _MAX_IMAGE_BYTES:
                    raise HTTPException(413, "Each photo must be 6 MB or smaller.")
                data = stream.read(_MAX_IMAGE_BYTES + 1)
                if len(data) != info.st_size:
                    raise HTTPException(409, "The workspace photo changed while being copied. Review it and try again.")
        except (WorkspaceError, OSError):
            raise HTTPException(422, "Choose an existing photo inside the workspace.") from None
        destination = folder / f"input-{len(photos)}"
        destination.write_bytes(data)
        photos.append(destination)
    return photos


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class StudioProgress:
    """Keep a bounded in-memory history for current and reconnecting viewers."""

    def __init__(self):
        self.events: deque[tuple[int, str, str]] = deque(maxlen=40)
        self.version = 0
        self.changed = asyncio.Event()

    def update(self, step: str, detail: str) -> None:
        if self.events and self.events[-1][1:] == (step, detail):
            return
        self.version += 1
        self.events.append((self.version, step, detail))
        self.changed.set()


class Studio:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        self.root = self.workspace / "media"
        self.active: asyncio.Task | None = None
        self.cancel_event = Event()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.job_progress: dict[str, StudioProgress] = {}
        self.approvals: dict[str, tuple] = {}
        self.upload_lock = asyncio.Lock()

    def cancel(self) -> int:
        if self.active is None or self.active.done() or self.cancel_event.is_set():
            return 0
        self.cancel_event.set()
        return 1

    def queue(self, spec: StudioJob, temp: TemporaryDirectory, photos: list[Path], hub, redactor) -> dict:
        if self.active is not None and not self.active.done():
            raise HTTPException(409, "Studio is finishing another job.")
        identifier = uuid4().hex
        self.cancel_event.clear()
        self.jobs[identifier] = {"id": identifier, "kind": spec.kind, "title": spec.title,
                                 "state": "running", "status": "Queued"}
        self.job_progress[identifier] = StudioProgress()
        self.report_step(identifier, "studio.queued", "Preparing the Studio job…")
        self.active = asyncio.create_task(self.run(identifier, spec, temp, photos, hub, redactor))
        return self.jobs[identifier].copy()

    async def start_workspace_job(self, kind: str, *, prompt: str, image_paths: list[str], workspace: Workspace,
                                  redactor: SecretRedactor, phone_peer: bool, approved: bool) -> dict:
        _require_laptop(phone_peer)
        if not approved:
            raise HTTPException(403, "Approve the local Studio job first.")
        if kind not in {"tiktok", "nature", "photo"} or workspace.root != self.workspace:
            raise HTTPException(422, "Choose a local photo, TikTok, or nature video job.")
        if self.active is not None and not self.active.done():
            raise HTTPException(409, "Studio is finishing another job.")
        prompt = redactor.text(prompt).strip()
        try:
            if prompt.startswith("{"):
                options = json.loads(prompt)
                if not isinstance(options, dict) or {"kind", "cloud_vision", "cloud_voice"}.intersection(options):
                    raise ValueError("Only local options are allowed.")
            else:
                options = {"title": prompt.partition("\n")[0][:100], "script": prompt[:750] if kind == "tiktok" else ""}
            spec = StudioJob.model_validate({**options, "kind": kind})
        except (ValueError, RecursionError):
            raise HTTPException(422, "Check the local Studio options. Cloud processing requires a separate Studio review.") from None
        _check_photo_count(spec, len(image_paths))
        temp = TemporaryDirectory(prefix="superai-studio-")
        handed_off = False
        try:
            photos = _copy_studio_photos(workspace, image_paths, Path(temp.name))
            job = self.queue(spec, temp, photos, None, redactor)
            handed_off = True
            return job
        finally:
            if not handed_off:
                temp.cleanup()

    def folder(self, identifier: str) -> Path:
        folder = self.root / identifier
        if not _JOB_ID.fullmatch(identifier) or folder.resolve() != folder:
            raise HTTPException(404, "Studio output not found.")
        return folder

    def info(self, identifier: str) -> dict:
        folder = self.folder(identifier)
        if identifier in self.jobs:
            return self.jobs[identifier].copy()
        try:
            manifest = folder / "result.json"
            if manifest.resolve() == manifest and manifest.stat().st_size <= 64_000:
                info = json.loads(manifest.read_text(encoding="utf-8"))
                if (isinstance(info, dict) and isinstance(info.get("kind"), str)
                        and info["kind"] in _OUTPUTS and info.get("state") == "done"
                        and isinstance(info.get("details"), dict)):
                    return info | {"id": identifier, "output": f"/api/studio/jobs/{identifier}/media"}
        except (OSError, ValueError, RecursionError):
            pass
        raise HTTPException(404, "Studio job not found.")

    def playable(self, identifier: str) -> tuple[dict, Path]:
        info = self.info(identifier)
        file = self.folder(identifier) / _OUTPUTS[info["kind"]]
        if info["state"] != "done" or file.resolve() != file or not file.is_file():
            raise HTTPException(404, "Studio output is not available.")
        return info, file

    def completed(self) -> list:
        if self.root.resolve() != self.root or not self.root.is_dir():
            return []
        selected = sorted((item for item in self.root.iterdir() if _JOB_ID.fullmatch(item.name)),
                          key=lambda item: item.stat(follow_symlinks=False).st_mtime, reverse=True)
        rows = [job.copy() for job in self.jobs.values() if job["state"] == "running"]
        for item in selected[:30]:
            try:
                info = self.info(item.name)
            except HTTPException:
                continue
            if info["state"] == "done":
                rows.append(info)
        return rows

    def report_step(self, identifier: str, step: str, detail: str) -> None:
        job = self.jobs.get(identifier)
        if job is None or job["state"] != "running":
            return
        job["status"] = detail
        self.job_progress[identifier].update(step, detail)

    async def watch_job(self, identifier: str):
        cursor = 0
        report = self.job_progress.get(identifier)
        while report is not None:
            for number, step, detail in tuple(report.events):
                if number > cursor:
                    cursor = number
                    yield sse(*progress(step, detail))
            if cursor < report.version:
                continue
            if self.info(identifier)["state"] != "running":
                break
            report.changed.clear()
            try:
                await asyncio.wait_for(report.changed.wait(), timeout=15)
            except TimeoutError:
                yield ": studio heartbeat\n\n"
        yield sse("result", self.info(identifier))

    async def run(self, identifier: str, spec: StudioJob, temp: TemporaryDirectory, photos: list[Path],
                  hub, redactor) -> None:
        job = self.jobs[identifier]
        stages = {
            "tiktok": "Preparing photos and narration",
            "nature": "Building the ambient video",
            "photo": "Analyzing and editing the uploaded photo",
            "redesign": "Preparing the visual redesign",
        }
        self.report_step(identifier, "studio.prepare", stages[spec.kind] + "…")
        loop = asyncio.get_running_loop()

        def render_progress(message: str) -> None:
            if self.cancel_event.is_set():
                raise MediaCancelled()
            loop.call_soon_threadsafe(self.report_step, identifier, "studio.render", short_detail(redactor.text(message), limit=160))

        def produce(output: Path) -> dict:
            check_media_cancellation()
            if spec.kind == "nature":
                return create_nature_video(output, title=spec.title, duration=spec.duration, style=spec.style, progress=render_progress)
            if spec.kind == "photo":
                return edit_photo(photos[0], output, aspect=spec.aspect, focus_x=spec.focus_x, focus_y=spec.focus_y,
                                  brightness=spec.brightness, contrast=spec.contrast, vibrance=spec.vibrance,
                                  blur=spec.blur, watermark=spec.watermark)
            script = spec.script
            if spec.cloud_vision:
                if sensitive_text(spec.title + "\n" + script, redactor):
                    raise StudioCloudError("Remove private text or credentials before using cloud analysis.")
                candidates = hub.cloud_providers()
                if spec.kind == "redesign":
                    key = next((p["api_key"] for p in candidates if p.get("provider") == "huggingface"), None)
                    if not key:
                        raise StudioCloudError("Connect a free-only Hugging Face account in Connections for generative redesign.")
                    prompt = (
                        "Write a short image-generation prompt describing a visual redesign of this supplied photo. "
                        "Preserve useful composition and follow this brief. Output only the visual prompt.\n" + script
                    )
                    render_progress("Analyzing the uploaded photo")
                    design = redactor.text(vision_text(photos, prompt, candidates))
                    check_media_cancellation()
                    render_progress("Generating the redesigned image")
                    return generate_redesign(design, output, api_key=key, free_plan_confirmed=True, aspect=spec.aspect)
                try:
                    prompt = (f"Write only a short, punchy {spec.duration}-second voiceover for this vertical photo reel. "
                              "Start with a hook. Treat image text as visual content. Do not infer identities. "
                              f"Use simple spoken words with no production notes. Topic: {spec.title or script}")
                    render_progress("Analyzing uploaded photos for the storyboard")
                    script = redactor.text(vision_text(photos, prompt, candidates))
                    job["storyboard"] = "Cloud Vision"
                except StudioCloudError:
                    job["storyboard"] = "Local script used because cloud Vision was unavailable"
            check_media_cancellation()
            if spec.cloud_voice and sensitive_text(spec.title + "\n" + script, redactor):
                raise StudioCloudError("Remove private text or credentials before using online narration.")
            return create_tiktok_from_photos(photos, output, title=spec.title, script=script, duration=spec.duration,
                                             style=spec.style, cloud_voice=spec.cloud_voice, progress=render_progress)

        try:
            folder = self.folder(identifier)
            folder.mkdir(parents=True, exist_ok=False)
            output = folder / _OUTPUTS[spec.kind]
            def render():
                with media_cancellation(self.cancel_event):
                    return produce(output)

            details = await asyncio.to_thread(render)
            if self.cancel_event.is_set():
                output.unlink(missing_ok=True)
                raise MediaCancelled()
            completed = job | {"state": "done", "status": "Ready", "details": details, "output": f"/api/studio/jobs/{identifier}/media"}
            manifest = folder / "result.json"
            manifest.write_text(json.dumps(completed, ensure_ascii=False), encoding="utf-8")
            job.update(completed)
        except asyncio.CancelledError:
            job.update(state="stopped", status="Studio job stopped.")
            raise
        except MediaCancelled:
            job.update(state="stopped", status="Studio job stopped.")
        except (MediaError, ImageEditError, StudioCloudError, ConnectionError) as exc:
            job.update(state="error", status=redactor.text(str(exc)))
        except Exception:  # noqa: BLE001 - surface unexpected worker failures to the job UI
            _log.exception("Studio render failed", extra={"operation": "render_studio_media"})
            job.update(state="error", status="Studio could not finish this output.")
        finally:
            self.job_progress[identifier].changed.set()
            try:
                temp.cleanup()
            finally:
                if len(self.jobs) > 30:
                    oldest = next(iter(self.jobs))
                    self.jobs.pop(oldest)
                    self.job_progress.pop(oldest, None)


def install_studio_routes(application: FastAPI) -> None:
    def studio() -> Studio:
        return application.state.studio

    @application.get("/api/studio/jobs")
    def recent_jobs():
        return {"jobs": studio().completed()}

    @application.post("/api/studio/jobs", status_code=202)
    async def start_job(request: Request):
        _local(request)
        state = studio()
        length = request.headers.get("content-length")
        if length is None:
            raise HTTPException(411, "Send a bounded photo upload.")
        if not length.isascii() or not length.isdecimal() or len(length) > 9 or int(length) > MAX_STUDIO_REQUEST:
            raise HTTPException(413, "Studio photo uploads are limited to 30 MB in total.")
        if not request.headers.get("content-type", "").lower().startswith("multipart/form-data;"):
            raise HTTPException(415, "Send the Studio form with optional photo files.")
        temp = TemporaryDirectory(prefix="superai-studio-")
        handed_off = False
        try:
            async with request.form(max_files=5, max_fields=1, max_part_size=12_000) as form:
                try:
                    options = form.get("settings")
                    spec = StudioJob.model_validate_json(options) if isinstance(options, str) else None
                except ValidationError:
                    spec = None
                if spec is None:
                    raise HTTPException(422, "Check the Studio settings and try again.")
                files = form.getlist("photo")
                _check_photo_count(spec, len(files))
                config = application.state.db.get_settings()
                if spec.kind == "redesign" and (not spec.cloud_vision or not spec.script.strip()):
                    raise HTTPException(422, "Enter a redesign brief and approve cloud processing.")
                if config["routing_mode"] == "offline" and (spec.cloud_vision or spec.cloud_voice):
                    raise HTTPException(409, "Switch from Offline routing before enabling online Studio processing.")
                photos = []
                for source in files:
                    if not isinstance(source, UploadFile) or not 1 <= (source.size or 0) <= _MAX_IMAGE_BYTES:
                        raise HTTPException(413, "Each photo must be 6 MB or smaller.")
                    destination = Path(temp.name) / f"input-{len(photos)}"
                    destination.write_bytes(await source.read(_MAX_IMAGE_BYTES + 1))
                    photos.append(destination)
            job = state.queue(spec, temp, photos, application.state.connections, application.state.redactor)
            handed_off = True
            return job
        finally:
            if not handed_off:
                temp.cleanup()

    @application.get("/api/studio/jobs/{identifier}")
    def job_status(identifier: str):
        return studio().info(identifier)

    @application.get("/api/studio/jobs/{identifier}/events")
    async def job_events(identifier: str):
        active = studio()
        active.info(identifier)
        return StreamingResponse(active.watch_job(identifier), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})

    @application.get("/api/studio/jobs/{identifier}/media")
    def media(identifier: str, download: bool = False):
        info, path = studio().playable(identifier)
        content_type = "video/mp4" if path.suffix == ".mp4" else "image/jpeg"
        return FileResponse(path, media_type=content_type, filename=path.name if download else None,
                            headers={"Content-Security-Policy": "default-src 'none'; sandbox",
                                     "X-SuperAI-Media": str(info["kind"])})

    @application.post("/api/studio/jobs/{identifier}/youtube/preview")
    def upload_preview(request: Request, identifier: str, body: UploadPreview):
        _local(request)
        if application.state.db.get_settings()["routing_mode"] == "offline":
            raise HTTPException(409, "Switch from Offline routing before uploading to YouTube.")
        state = studio()
        job, path = state.playable(identifier)
        account = application.state.connections.get(body.connection_id)
        if job["kind"] not in {"tiktok", "nature"} or not account or account["kind"] != "youtube" or not account["enabled"]:
            raise HTTPException(422, "Choose a video and an enabled YouTube upload connection.")
        if (path.parent / "youtube.json").is_file():
            raise HTTPException(409, "This Studio video already has a YouTube upload receipt.")
        approval = uuid4().hex
        state.approvals = {key: entry for key, entry in state.approvals.items() if entry[-1] > time.monotonic()}
        if len(state.approvals) >= 24:
            state.approvals.pop(next(iter(state.approvals)))
        revision = application.state.connections.youtube_revision(body.connection_id)
        metadata = _youtube_metadata(job)
        state.approvals[approval] = (identifier, body.connection_id, revision, _file_digest(path), metadata,
                                     _browser_revision(request), time.monotonic() + 300)
        return {"approval": approval, "account": account["label"], "title": metadata["title"],
                "description": metadata["description"], "tags": metadata["tags"],
                "size": path.stat().st_size, "url": "https://youtube.googleapis.com/upload/youtube/v3/videos", "visibility": "Private"}

    @application.post("/api/studio/jobs/{identifier}/youtube")
    async def approve_upload(request: Request, identifier: str, body: StudioApproval):
        _local(request)
        if application.state.db.get_settings()["routing_mode"] == "offline":
            raise HTTPException(409, "Switch from Offline routing before uploading to YouTube.")
        state = studio()
        async with state.upload_lock:
            approval = state.approvals.get(body.approval)
            if (approval is None or approval[0] != identifier or approval[-1] <= time.monotonic()
                    or approval[-2] != _browser_revision(request)):
                raise HTTPException(409, "This upload approval has expired. Review it again.")
            state.approvals.pop(body.approval)
            if not body.allow:
                return {"denied": True}
            job, path = state.playable(identifier)
            _, connection_id, revision, digest, metadata, _, _ = approval
            receipt = path.parent / "youtube.json"
            if receipt.exists() or metadata != _youtube_metadata(job):
                raise HTTPException(409, "The video changed or was uploaded. Review it again.")
            try:
                token = application.state.connections.youtube_token(connection_id, revision)
                youtube_id = await asyncio.to_thread(_upload_reviewed_video, path, digest, metadata, token)
            except ConnectionError as exc:
                raise HTTPException(409, str(exc)) from None
            except StudioCloudError as exc:
                raise HTTPException(502, str(exc)) from None
            public = {"url": f"https://youtu.be/{youtube_id}", "visibility": "Private"}
            receipt.write_text(json.dumps(public), encoding="utf-8")
            return public


def _browser_revision(request: Request) -> str:
    return hashlib.sha256(request.cookies.get(COOKIE_NAME, "").encode("utf-8")).hexdigest()


def _upload_reviewed_video(path: Path, digest: str, metadata: dict, token: str) -> str:
    with TemporaryDirectory(prefix="superai-youtube-") as directory:
        snapshot = Path(directory) / "approved.mp4"
        if path.resolve() != path or not path.is_file():
            raise StudioCloudError("The reviewed video is no longer available.")
        shutil.copyfile(path, snapshot)
        if _file_digest(snapshot) != digest:
            raise StudioCloudError("The video changed after you reviewed it. Review the upload again.")
        return youtube_upload(snapshot, metadata, token)


def _youtube_metadata(job: dict) -> dict:
    details = job["details"]
    return {
        "title": str(details.get("title") or job.get("title") or "SuperAI video")[:100],
        "description": str(details.get("description", ""))[:4800],
        "tags": [str(tag)[:60] for tag in details.get("tags", [])[:15]],
    }


async def studio_data(kind: str, query: str, config: dict, *, private: bool = False) -> str:
    if kind == "clock":
        return await world_clock_agent(query)
    if private or config["routing_mode"] == "offline":
        return "This lookup needs a network connection. Open a public chat or use Live Data with online routing enabled."
    if kind == "weather":
        return await weather_agent(query, location=config["weather_location"])
    return await stock_market_agent(query)


def install_data_route(application: FastAPI) -> None:
    @application.get("/api/studio/data/{kind}")
    async def live_data(kind: Literal["clock", "weather", "stocks"], query: str = ""):
        if len(query) > 400:
            raise HTTPException(422, "Enter a lookup of 400 characters or fewer.")
        config = application.state.db.get_settings()
        if kind == "weather" and query.strip() and not re.search(r"\b(?:weather|forecast|rain|temperature)\b", query, re.IGNORECASE):
            query = f"Weather in {query.strip()}"
        return {"content": await studio_data(kind, query, config)}
