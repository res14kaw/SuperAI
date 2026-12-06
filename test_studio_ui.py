"""Drive the authenticated Studio and its Workbench player in an isolated Edge session."""

from __future__ import annotations

import socket
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

import uvicorn
from PIL import Image, ImageDraw
from playwright.sync_api import Error, expect, sync_playwright

from app import create_app
from session_auth import SessionAuth, new_launch_token
from test_superai import FakeOllama
from test_superai_ui import authenticate_browser


def make_photos(directory: Path) -> list[Path]:
    photos = []
    for index, color in enumerate(("#695247", "#286471", "#596c4d")):
        photo = directory / f"camera-{index}.png"
        frame = Image.new("RGB", (350, 500), color)
        ImageDraw.Draw(frame).ellipse((50 + index * 12, 45, 300, 350), fill="#efc199")
        frame.save(photo)
        photos.append(photo)
    return photos


def wait_for_server(port: int) -> None:
    for _ in range(60):
        try:
            with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as health:
                health.request("GET", "/health")
                if health.getresponse().status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.15)
    raise RuntimeError("Studio browser fixture did not start")


def exercise_studio(origin: str, token: str, photos: list[Path]) -> None:
    with sync_playwright() as browser_runtime:
        browser = browser_runtime.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 950})
        try:
            authenticate_browser(page, expect, Error, origin, token)
            errors = []
            status_errors = []
            page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("response", lambda response: status_errors.append(response.status) if response.status >= 400 else None)
            page.get_by_role("button", name="Studio", exact=True).click()
            dialog = page.get_by_role("dialog", name="Studio")
            dialog.get_by_label("Photos (1–5)").set_input_files(photos)
            dialog.get_by_label("Duration (seconds)").fill("10")
            dialog.get_by_label("Narration script (optional)").fill("Take a closer look. Three scenes make one vivid story.")
            with page.expect_response(lambda response: "/api/studio/jobs/" in response.url and response.url.endswith("/events")) as activity:
                dialog.get_by_role("button", name="Render video").click()
            assert "text/event-stream" in activity.value.headers["content-type"]
            player = page.locator("#workbench-media video")
            expect(player).to_be_visible(timeout=30000)
            frames = activity.value.text()
            assert '"step": "studio.prepare"' in frames
            assert "Mixing original audio and checking the rendered video" in frames
            assert "event: result" in frames
            for _ in range(40):
                playback = player.evaluate("""element => ({
                    ready: element.readyState, source: element.getAttribute('src'),
                    width: element.videoWidth, height: element.videoHeight, duration: element.duration,
                })""")
                if playback["ready"] >= 2:
                    break
                time.sleep(0.15)
            else:
                raise AssertionError("Edge could not decode the Workbench video.")
            assert (playback["width"], playback["height"], playback["duration"]) == (1080, 1920, 10)
            assert playback["source"].startswith("/api/studio/jobs/")
            response = page.request.get(origin + playback["source"], headers={"Range": "bytes=0-63"})
            assert response.status == 206 and response.headers["content-type"] == "video/mp4"
            assert response.body()[4:8] == b"ftyp"
            player.evaluate("element => element.play()")
            for _ in range(25):
                if player.evaluate("element => element.currentTime") > 0.35:
                    break
                time.sleep(0.15)
            else:
                raise AssertionError("Playback did not advance in the Workbench.")
            page.get_by_role("button", name="Project details").click()
            expect(page.get_by_role("dialog", name="A closer look")).to_be_visible()
            assert not errors, errors
            assert not status_errors, status_errors
        finally:
            browser.close()
    print("Edge rendered and played the 10-second 1080×1920 Studio video in Workbench, served byte ranges, and reported zero console, page, or HTTP errors.")


def main() -> None:
    with TemporaryDirectory(prefix="studio-edge-") as path, socket.create_server(("127.0.0.1", 0)) as listener:
        directory = Path(path)
        token = new_launch_token()
        port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        raw_port = f":{port}".encode("ascii")
        app = create_app(directory, ollama_factory=FakeOllama, session_auth=SessionAuth(token, state_dir=directory))

        async def fixture(scope, receive, send):
            if scope["type"] == "http":
                scope["headers"] = [(key, value.replace(raw_port, b":8000")) if key in (b"host", b"origin") else (key, value)
                                    for key, value in scope["headers"]]
            await app(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(fixture, log_level="warning", access_log=False))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            wait_for_server(port)
            exercise_studio(origin, token, make_photos(directory))
        finally:
            server.should_exit = True
            worker.join(timeout=6)


if __name__ == "__main__":
    main()
