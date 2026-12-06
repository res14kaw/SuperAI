"""Run the optional Windows Edge smoke test with local provider fixtures."""

import asyncio
import json
import secrets
import socket
import time
from base64 import b64decode
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from importlib import import_module
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch
from zipfile import ZipFile

import uvicorn

from app import create_app
from connection_providers import ConnectionError as ProviderError
from llm_router import CloudFailure, stream_cascade
from ollama_client import DEFAULT_MODEL, LocalModelChoice, Ollama
from session_auth import SessionAuth
from system_agents import SystemAgents

PROJECT_DIR = Path(__file__).resolve().parent
FENCE = chr(96) * 3
FIXTURE_PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGOoCDP5DwAETgICIRib+AAAAABJRU5ErkJggg==")

def verify_provider(kind, config, workspace):
    return "connected", "Verified against the local browser fixture."


class FixtureWindows:
    def __init__(self, calls):
        self.calls = calls

    def specs(self):
        return [{"action": "network_repair", "description": "Prepare a mocked DNS repair.", "arguments": {}}]

    def prepare(self, action, arguments):
        assert action == "network_repair" and arguments == {"operation": "flush_dns"}
        return SimpleNamespace(action=action, needs_approval=True, preview={
            "command": "ipconfig /flushdns", "target": "Windows DNS cache", "impact": "Clear cached address lookups."
        })

    def execute(self, request, *, approved, cancellation, offline):
        assert approved and not cancellation.cancelled and not offline
        self.calls.append(request.action)
        return {"completed": True}

    def discard(self, request):
        pass


class FixtureBrowser:
    def __init__(self, workspace, calls):
        self.workspace = workspace
        self.calls = calls

    async def close(self):
        pass

    async def discard(self, request):
        pass

    async def prepare(self, action, arguments):
        assert action in {"submit_form", "screenshot"}
        if action == "submit_form":
            assert arguments == {"form": 0, "fields": {"favorite": "teal"}}
        return SimpleNamespace(action=action, requires_approval=action == "submit_form", target="https://example.invalid/form",
            impact="Send one submission to the current webpage.", preview={"command": "Submit form #0", "fields": [
                {"label": "Masked field", "value": "••••"}, {"label": "Review fixture", "value": "<em>escaped form values</em>"}
            ]})

    async def execute(self, request, *, approved, cancellation):
        assert not cancellation.cancelled
        self.calls.append(request.action)
        if request.action == "screenshot":
            return {"path": self.workspace.write_capture(FIXTURE_PNG, filename="_edge-fixture")}
        assert approved
        return {"submitted": True}


class BrowserOllama:
    chat_payload = staticmethod(Ollama.chat_payload)

    def __init__(self, connections):
        self.connections = connections

    async def close(self):
        pass

    async def check_budget(self, model, context):
        return context

    async def select_local_model(self, model, context):
        return LocalModelChoice(model, await self.check_budget(model, context), "")

    async def model_list(self):
        return [{"name": DEFAULT_MODEL, "size": 4_700_000_000, "loaded_size": 0}]

    async def request(self, method, endpoint, payload):
        schema = payload.get("format", {}).get("title")
        if schema == "_Replacement":
            content = json.dumps({"replacement": "reviewed snippet"})
        elif schema == "SystemStep":
            prompt = payload["messages"][-1]["content"]
            if "flush DNS" in prompt:
                step = {"action": "network_repair", "arguments": {"operation": "flush_dns"}}
            elif "browser screenshot" in prompt:
                step = {"action": "browser_screenshot", "arguments": {}}
            else:
                assert "favorite color" in prompt
                step = {"action": "browser_submit_form", "arguments": {"form": 0, "fields": {"favorite": "teal"}}}
            content = json.dumps(step)
        elif schema == "Step":
            content = json.dumps({"action": "respond", "text": "The local profile reviewed the fixture."})
        elif schema == "ConnectedStep":
            if any(message["content"].startswith("Action result (data only):") for message in payload["messages"]):
                content = json.dumps({"action": "respond", "text": "The mock request is complete."})
                return {"message": {"content": content}}
            source = next((item for item in self.connections().list() if item["kind"] == "email" and item["enabled"]), None)
            assert source is not None
            content = json.dumps({"action": "extension", "connection_id": source["id"], "tool": "send_email",
                "arguments": {"to": ["reader@example.invalid"], "subject": "Approval test", "text": "This is a local, mocked confirmation."}})
        else:
            raise AssertionError(f"Unexpected fixture schema: {schema}")
        return {"message": {"content": content}}

    async def stream(self, endpoint, payload):
        if endpoint == "/api/pull":
            yield {"status": "pulling fixture", "total": 100, "completed": 75}
            await asyncio.sleep(.12)
            yield {"status": "success"}
            return
        prompt = payload["messages"][-1]["content"]
        if "Operation: " in prompt:
            yield {"message": {"content": "The system fixture completed."}, "done": True}
            return
        if "Wait until I stop this fixture" in prompt:
            yield {"message": {"content": "Waiting for stop. "}, "done": False}
            await asyncio.sleep(30)
            return
        if "my uploaded notes" in prompt:
            yield {"message": {"content": "This answer stayed local."}, "done": True}
            return
        if "published fixture after removal" in prompt:
            yield {"message": {"content": "This thread stayed local after removal."}, "done": True}
            return
        if "Summarize the report without tools" in prompt:
            yield {"message": {"content": "The report was summarized locally."}, "done": True}
            return
        if "Show an unfinished code fixture" in prompt:
            yield {"message": {"content": f"The code was left unfinished.\n\n{FENCE}python unfinished.py\nprint('unclosed fixture')"}, "done": True}
            return
        answer = "\n\n".join([
            "Browser workspace **fixture**.",
            "<em>Raw markup fixture</em>",
            FENCE + 'html app.html\n<h1>Live app fixture</h1><button id="fixture-action" onclick="this.dataset.clicked=true">Change text</button>\n' + FENCE,
            FENCE + "css style.css\nbody { background: rgb(23, 45, 67); }\n" + FENCE,
            FENCE + 'js app.js\nwindow.addEventListener("load", () => { document.getElementById("fixture-action").onclick = function () { this.textContent="Changed"; }; });\n' + FENCE,
        ])
        html_split = answer.index("<button")
        html_detail = answer.index(" onclick=", html_split)
        css_split = answer.index("\n" + FENCE, answer.index("body {"))
        if "Make a browser app fixture" in prompt:
            await asyncio.sleep(0.9)
        yield {"message": {"content": answer[:html_split]}, "done": False}
        await asyncio.sleep(1.3)
        yield {"message": {"content": answer[html_split:html_detail]}, "done": False}
        await asyncio.sleep(1.3)
        yield {"message": {"content": answer[html_detail:css_split]}, "done": False}
        await asyncio.sleep(1.3)
        yield {"message": {"content": answer[css_split:]}, "done": True}

def authenticate_browser(page, expect, browser_error, root, bootstrap):
    launch_errors = []

    def console_handler(message):
        if message.type == "error":
            launch_errors.append(message.type)

    page.on("console", console_handler)
    page.goto(root)
    expect(page.get_by_role("heading", name="Open SuperAI from your desktop")).to_be_visible()
    denied = page.request.get(f"{root}/api/status")
    assert denied.status == 403 and denied.json().get("code") == "session_required"
    with TemporaryDirectory(prefix="superai-browser-launch-") as launch_dir:
        handoff = Path(launch_dir) / "handoff.html"
        handoff.write_text("<!doctype html><title>Local launcher fixture</title>", encoding="utf-8")
        page.goto(handoff.as_uri())
        try:
            with page.expect_response(lambda response: response.url.startswith(f"{root}/auth?")) as exchange:
                page.evaluate("url => { setTimeout(() => location.replace(url), 0); }", f"{root}/auth?token={bootstrap}")
            result = exchange.value
            assert result.status == 302 and result.headers.get("location") == "/"
            expect(page.locator("#welcome-title")).to_be_visible()
        except (browser_error, AssertionError):
            raise AssertionError("The file-origin launcher could not complete its one-time session handoff.") from None
    cookie = next((item for item in page.context.cookies() if item["name"] == "superai_session"), {})
    assert cookie.get("httpOnly") and cookie.get("sameSite") == "Strict" and cookie.get("path") == "/"
    assert page.url == f"{root}/"
    assert not page.evaluate("document.cookie.includes('superai_session')")
    page.remove_listener("console", console_handler)
    assert not launch_errors, "The browser console reported a launcher error."


def check_cloud_research_and_stop(page, expect, root, cloud_calls):
    dialog = page.get_by_role("dialog")
    send = page.get_by_role("button", name="Send message", exact=True)
    draft = page.locator("#message")
    agent = page.get_by_role("button", name="Agent Mode", exact=True)
    agent.click()
    expect(agent).to_have_attribute("aria-pressed", "false")
    page.locator("#new-thread").click()

    page.keyboard.press("Control+e")
    dialog.get_by_role("button", name="AI Cloud Compute & Free GPUs").click()
    providers = dialog.get_by_label("Cloud provider")
    model = dialog.get_by_label("Model ID")
    providers.select_option("groq")
    expect(model).to_have_value("openai/gpt-oss-120b")
    providers.select_option("gemini")
    assert model.input_value().startswith("gemini-")
    providers.select_option("cloudflare")
    expect(dialog.get_by_label("Cloudflare account ID")).to_be_visible()
    providers.select_option("custom")
    expect(dialog.get_by_label("OpenAI-compatible base URL")).to_be_visible()
    providers.select_option("cerebras")
    expect(dialog.get_by_role("link", name="Get Free Trial Key", exact=False)).to_have_attribute("href", "https://cloud.cerebras.ai/")
    providers.select_option("mistral")
    expect(dialog.get_by_role("link", name="View API Plans", exact=False)).to_be_visible()
    expect(dialog.get_by_role("button", name="Test & Connect")).to_be_disabled()

    for provider, label, priority, key in (("groq", "Fixture Groq", "1", "gsk_browser_fixture_groq_key"),
                                           ("openrouter", "Fixture OpenRouter", "2", "sk-or-v1-browser_fixture_router_key"),
                                           ("gemini", "Fixture Gemini", "3", "AIza_browser_fixture_gemini_key")):
        providers.select_option(provider)
        dialog.get_by_label("Connection name").fill(label)
        dialog.get_by_label("Cloud API key").fill(key)
        dialog.get_by_label("Provider priority").fill(priority)
        dialog.get_by_text("I verified this account and model", exact=False).click()
        if provider == "gemini":
            dialog.get_by_label("Use this provider for cloud inference").uncheck()
        dialog.get_by_role("button", name="Test & Connect").click()
        expect(dialog.get_by_text(f"{label} is connected.")).to_be_visible()
    groq = dialog.locator(".hub-entry").filter(has_text="Fixture Groq")
    groq.get_by_role("button", name="Test Connection", exact=True).click()
    expect(dialog.get_by_text("Fixture Groq is connected.")).to_be_visible()
    groq.get_by_label("Enable Fixture Groq").uncheck()
    expect(groq.get_by_label("Enable Fixture Groq")).not_to_be_checked()
    groq.get_by_label("Enable Fixture Groq").check()
    expect(groq.get_by_label("Enable Fixture Groq")).to_be_checked()
    groq.get_by_role("button", name="Refresh Models", exact=True).click()
    models = dialog.get_by_label("Available models", exact=True)
    expect(models.get_by_role("option", name="openai/gpt-oss-20b", exact=True)).to_be_attached()
    expect(dialog.get_by_text("The saved model is unavailable", exact=False)).to_be_visible()
    models.select_option("openai/gpt-oss-20b")
    expect(model).to_have_value("openai/gpt-oss-20b")
    with page.expect_response(lambda item: "/api/connections/" in item.url and item.request.method == "PATCH") as preference:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert preference.value.ok
    assert preference.value.request.post_data_json["config"] == {"model": "openai/gpt-oss-20b"}
    expect(dialog.get_by_text("Fixture Groq is connected.")).to_be_visible()

    groq.get_by_role("button", name="Refresh Models", exact=True).click()
    expect(models.get_by_role("option", name="fixture/groq-preview", exact=True)).to_be_disabled()
    expect(models.get_by_role("option", name="openai/gpt-oss-20b", exact=True)).to_be_enabled()
    dialog.get_by_role("button", name="Cancel edit", exact=True).click()

    for label, model_id in (("Fixture Gemini", "gemini-3.8-flash"), ("Fixture OpenRouter", "openrouter/free")):
        connection = dialog.locator(".hub-entry").filter(has_text=label)
        connection.get_by_role("button", name="Refresh Models", exact=True).click()
        expect(models.get_by_role("option", name=model_id, exact=True)).to_be_attached()
        dialog.get_by_role("button", name="Cancel edit", exact=True).click()

    dialog.get_by_role("button", name="Close dialog").click()
    public_vault = page.request.get(root + "/api/connections").json()
    assert len([item for item in public_vault["connections"] if item["kind"] == "cloud"]) == 3
    assert "browser_fixture_groq_key" not in json.dumps(public_vault)

    def open_composer_tools():
        if not page.locator("#composer-tools").evaluate("(details) => details.open"):
            page.locator("#composer-tools-toggle").click()

    def select_routing(previous, choice, current):
        open_composer_tools()
        page.get_by_role("button", name=f"Inference routing, {previous}", exact=True).click()
        sol_ultra_choice = dialog.locator(".route-choice").first
        expect(sol_ultra_choice).to_have_accessible_name(sol_ultra)
        expect(sol_ultra_choice).to_have_attribute("aria-pressed", str(previous == sol_ultra).lower())
        with page.expect_response(lambda item: item.url == f"{root}/api/settings" and item.request.method == "PATCH") as update:
            dialog.get_by_role("button", name=choice, exact=True).click()
        assert update.value.ok
        expect(dialog).not_to_be_visible()
        open_composer_tools()
        expect(page.get_by_role("button", name=f"Inference routing, {current}", exact=True)).to_be_visible()

    sol_ultra = "⚡ Sol-Ultra (1M Free)"
    default_routing = "Gemini Flash first"
    research = page.locator("#research-toggle")
    select_routing(default_routing, "100% Offline Vault", "Offline")
    expect(research).to_be_disabled()
    expect(page.get_by_role("button", name="Web", exact=True)).to_be_disabled()
    expect(page.get_by_role("button", name="Read web URLs", exact=True)).to_be_disabled()
    page.keyboard.press("Control+k")
    expect(dialog.get_by_role("heading", name="Command Palette")).to_be_visible()
    query = dialog.get_by_role("searchbox")
    query.fill("Sol-Ultra")
    expect(dialog.get_by_role("button", name=sol_ultra)).to_be_visible()
    with page.expect_response(lambda item: item.url == f"{root}/api/settings" and item.request.method == "PATCH") as update:
        query.press("Enter")
    assert update.value.json()["routing_mode"] == "sol-ultra"
    expect(dialog).not_to_be_visible()
    expect(draft).to_be_focused()
    select_routing(sol_ultra, "Auto-Smart Cascade", default_routing)
    agent.click()
    open_composer_tools()
    research.click()
    draft.fill("Compare the published release notes for Example Project and provide a research report.")
    send.click()
    draft_code = page.get_by_label("Streaming temporary.py", exact=True)
    expect(draft_code).to_contain_text("fallback fixture")
    expect(page.locator(".message-routing").get_by_text("OpenRouter", exact=False)).to_be_visible()
    expect(draft_code).not_to_be_visible()
    expect(page.get_by_role("complementary", name="Workbench")).not_to_be_visible()
    expect(page.locator(".route-fallback")).to_contain_text("Groq Cloud")
    source = page.get_by_role("link", name="[1] Primary fixture", exact=True)
    expect(source).to_have_attribute("href", "https://example.com/release")
    expect(source).to_have_attribute("rel", "noopener noreferrer")
    expect(page.locator(".inline-citation").filter(has_text="[1]")).to_have_attribute("href", "https://example.com/release")
    expect(send).to_be_visible()
    expect(page.get_by_text("Partial draft from the first provider", exact=False)).not_to_be_visible()
    cloud_activity = page.locator(".reply-status-history").last
    cloud_activity.locator("summary").click()
    expect(cloud_activity.locator('[data-outcome="failed"]').first).to_be_visible()
    expect(cloud_activity.locator('[data-outcome="completed"]').last).to_contain_text("Writing reply")
    cloud_activity.locator("summary").click()
    assert cloud_calls == ["groq", "openrouter"]

    quarantined = page.locator(".route-quarantine")
    expect(quarantined.locator("summary")).to_have_text("Quarantined content")
    expect(page.locator(".markdown").get_by_text("Tools paused for quarantined content")).not_to_be_visible()
    quarantined.locator("summary").click()
    expect(quarantined.get_by_text("Tools paused for quarantined content", exact=True)).to_be_visible()
    agent.click()
    draft.fill("Tell me one thing you can help with in this public follow-up fixture.")
    send.click()
    follow_up = page.locator(".message.assistant").last
    expect(follow_up.get_by_text("I can help you plan a project.", exact=True)).to_be_visible()
    expect(follow_up.locator(".message-routing")).not_to_be_visible()
    expect(follow_up.locator(".reply-status-history")).not_to_be_visible()
    expect(send).to_be_visible()
    assert cloud_calls == ["groq", "openrouter", "groq", "openrouter"]
    public_calls = list(cloud_calls)

    page.locator("#new-thread").click()
    select_routing(default_routing, "Cloud Turbo", "Turbo")
    vault_badge = page.get_by_text("Private Vault Thread (Local Locked)", exact=True)
    expect(vault_badge).not_to_be_visible()
    page.locator("#document-input").set_input_files({"name": "test-notes.txt", "mimeType": "text/plain", "buffer": b"My notes say to keep this local."})
    expect(send).to_be_disabled()
    expect(page.get_by_text("test-notes.txt", exact=True)).to_be_visible()
    expect(vault_badge).not_to_be_visible()
    draft.fill("Summarize my uploaded notes.")
    send.click()
    expect(page.get_by_text("This answer stayed local.", exact=True)).to_be_visible()
    expect(vault_badge).to_be_visible()
    expect(research).to_be_disabled()
    expect(page.locator(".route-result.private")).to_contain_text("Local Ollama")
    expect(send).to_be_visible()
    assert cloud_calls == public_calls

    page.get_by_role("button", name="Remove test-notes.txt", exact=True).click()
    expect(page.get_by_text("test-notes.txt", exact=True)).not_to_be_visible()
    page.reload()
    expect(vault_badge).to_be_visible()
    expect(research).to_be_disabled()
    draft.fill("Compare this published fixture after removal.")
    send.click()
    expect(page.get_by_text("This thread stayed local after removal.", exact=True)).to_be_visible()
    expect(send).to_be_visible()
    assert cloud_calls == public_calls

    unlock = page.get_by_role("button", name="Unlock Cloud Routing", exact=True)
    expect(unlock).to_be_enabled()
    expect(unlock).to_have_accessible_description("New eligible prompts can use cloud models after unlocking. Earlier private context stays local.")
    with page.expect_response(lambda item: item.url.endswith("/cloud-unlock") and item.request.method == "POST") as unlocked:
        unlock.click()
    thread = unlocked.value.json()["thread"]
    assert thread["cloud_override"] and thread["private_locked"]
    expect(page.get_by_text("Cloud routing unlocked", exact=True)).to_be_visible()
    expect(unlock).not_to_be_visible()
    expect(draft).to_be_focused()
    page.reload()
    expect(page.get_by_text("Cloud routing unlocked", exact=True)).to_be_visible()
    expect(research).to_be_enabled()
    draft.fill("Compare the published pricing example for the stateless browser fixture.")
    send.click()
    expect(page.get_by_text("This public prompt used the cloud.", exact=True)).to_be_visible()
    expect(page.locator(".message.assistant").last.locator(".message-routing")).not_to_be_visible()
    expect(send).to_be_visible()
    calls_after_unlock = list(cloud_calls)
    page.locator("#document-input").set_input_files({"name": "more-notes.txt", "mimeType": "text/plain", "buffer": b"Uploaded notes after unlocking belong only on this computer."})
    expect(page.get_by_text("more-notes.txt", exact=True)).to_be_visible()
    expect(page.get_by_text("Cloud routing unlocked", exact=True)).to_be_visible()
    draft.fill("Summarize my uploaded notes again.")
    send.click()
    expect(page.get_by_text("This answer stayed local.", exact=True).last).to_be_visible()
    expect(vault_badge).to_be_visible()
    expect(unlock).to_be_enabled()
    expect(research).to_be_disabled()
    assert cloud_calls == calls_after_unlock
    page.locator("#new-thread").click()
    expect(vault_badge).not_to_be_visible()

    select_routing("Turbo", "100% Offline Vault", "Offline")
    for keyboard in (False, True):
        page.locator("#new-thread").click()
        draft.fill("Wait until I stop this fixture")
        send.click()
        expect(page.get_by_text("Waiting for stop.", exact=True)).to_be_visible()
        stop = page.get_by_role("button", name="Stop / kill switch", exact=True)
        with page.expect_response(lambda item: item.url == f"{root}/api/stop" and item.request.method == "POST") as stopped:
            if keyboard:
                page.keyboard.press("Escape")
            else:
                stop.click()
        assert stopped.value.json()["cancelled"] >= 1
        expect(page.get_by_text("Active work stopped.", exact=True)).to_be_visible()
        expect(stop).to_be_enabled()
        expect(send).to_be_visible()
        partial = page.get_by_text("Waiting for stop.", exact=True)
        recovery = page.get_by_role("button", name="Retry / Continue", exact=True)
        expect(partial).to_be_visible()
        expect(recovery).to_be_visible()
        stopped_reply = page.locator(".message.assistant").last
        expect(stopped_reply.locator(".reply-status-live")).not_to_be_visible()
        expect(stopped_reply.locator(".reply-status-history")).not_to_be_visible()
        if keyboard:
            page.reload()
            expect(partial).to_be_visible()
            expect(recovery).to_be_visible()


def check_system_agent_controls(page, expect, root):
    dialog = page.get_by_role("dialog", name="Connections & Extensions")
    page.keyboard.press("Control+e")
    section = dialog.get_by_role("button", name="System Agents", exact=True)
    with page.expect_response(lambda response: response.url == f"{root}/api/system-agents") as loaded:
        section.click()
    assert loaded.value.ok
    agents = loaded.value.json()
    assert {agent["id"] for agent in agents} == {"network", "browser", "health", "organizer", "screen"}
    assert all(not agent["enabled"] for agent in agents)

    def control(agent):
        return dialog.get_by_role("checkbox", name=f"Enable {agent['label']}", exact=True)

    for agent in agents:
        toggle = control(agent)
        expect(toggle).not_to_be_checked()
        if not agent["available"]:
            expect(toggle).to_be_disabled()

    available = next(agent for agent in agents if agent["available"])
    toggle_url = f"{root}/api/system-agents/{available['id']}"
    with page.expect_response(lambda response: response.url == toggle_url and response.request.method == "PATCH") as enabled:
        control(available).check()
        dialog.get_by_role("button", name="Email accounts", exact=True).click()
        section.click()
    assert enabled.value.ok and enabled.value.json()["enabled"]
    expect(control(available)).to_be_enabled()
    expect(control(available)).to_be_checked()
    for agent in agents:
        if agent["id"] != available["id"]:
            expect(control(agent)).not_to_be_checked()

    with page.expect_response(lambda response: response.url == toggle_url and response.request.method == "PATCH") as disabled:
        control(available).uncheck()
    assert disabled.value.ok and not disabled.value.json()["enabled"]
    expect(control(available)).to_be_enabled()
    for agent in agents:
        if agent["id"] in {"network", "browser"}:
            control(agent).check()
            expect(control(agent)).to_be_enabled()
            expect(control(agent)).to_be_checked()
    dialog.get_by_role("button", name="Close dialog").click()


def check_system_agent_actions(page, expect, root, calls):
    send = page.get_by_role("button", name="Send message", exact=True)
    card = page.get_by_role("region", name="System action approval", exact=True)
    network_prompt = "Please flush DNS for the fixture."
    browser_prompt = "Submit the browser web form with favorite color teal."

    def start(prompt):
        page.locator("#new-thread").click()
        page.locator("#message").fill(prompt)
        chat = f"{root}/api/threads/*/chat"

        def select_system_agent(route):
            body = route.request.post_data_json
            body["system_agent"] = "network" if prompt == network_prompt else "browser"
            route.continue_(post_data=body)

        page.route(chat, select_system_agent, times=1)
        send.click()

    def decide(allow):
        identifier = card.get_attribute("data-approval-id")
        button = "Approve & Execute" if allow else "Deny"
        with page.expect_response(lambda response: response.url == f"{root}/api/approvals/{identifier}") as result:
            card.get_by_role("button", name=button, exact=True).click()
        assert result.value.ok and result.value.request.post_data_json == {"allow": allow}
        expect(card).not_to_be_visible()
        expect(send).to_be_visible()

    start(browser_prompt)
    waiting = page.locator(".message.assistant .reply-status-live").last
    expect(waiting).to_contain_text("Waiting for your approval")
    expect(waiting).to_have_attribute("data-phase", "waiting")
    expect(card.get_by_label("Command or operation preview")).to_have_text("Submit form #0")
    expect(card.get_by_text("https://example.invalid/form", exact=True)).to_be_visible()
    expect(card.get_by_text("Send one submission to the current webpage.", exact=True)).to_be_visible()
    expect(card.get_by_text("••••", exact=True)).to_be_visible()
    expect(card.get_by_text("<em>escaped form values</em>", exact=True)).to_be_visible()
    expect(card.locator("em")).to_have_count(0)
    assert not calls
    decide(False)
    expect(page.get_by_text("Approval was declined or expired.", exact=False)).to_be_visible()
    assert not calls

    start(network_prompt)
    expect(card.get_by_label("Command or operation preview")).to_have_text("ipconfig /flushdns")
    expect(card.get_by_text("Windows DNS cache", exact=True)).to_be_visible()
    expect(card.get_by_text("Clear cached address lookups.", exact=True)).to_be_visible()
    assert not calls
    decide(True)
    expect(page.get_by_text("The system fixture completed.", exact=True)).to_be_visible()
    assert calls == ["network_repair"]

    start(browser_prompt)
    expect(card).to_be_visible()
    assert calls == ["network_repair"]
    decide(True)
    expect(page.get_by_text("The system fixture completed.", exact=True)).to_be_visible()
    assert calls == ["network_repair", "submit_form"]
    thread = page.evaluate("localStorage.getItem('superai-thread')")
    history = page.request.get(f"{root}/api/threads/{thread}").json()
    assert "Review fixture" not in json.dumps(history)

    start(network_prompt)
    expect(card).to_be_visible()
    cancelled = card.get_attribute("data-approval-id")
    stop = page.get_by_role("button", name="Stop / kill switch", exact=True)
    stop.click()
    expect(stop).to_be_enabled()
    expect(send).to_be_visible()
    expect(card).not_to_be_visible()
    assert page.request.post(f"{root}/api/approvals/{cancelled}", data={"allow": True}).status == 404
    assert calls == ["network_repair", "submit_form"]

    start("Capture a browser screenshot for the fixture.")
    image = page.get_by_role("img", name="Browser screenshot", exact=True)
    expect(image).to_be_visible()
    src = image.get_attribute("src")
    assert src and src.startswith("/api/workspace/image?path=captures%2F_edge-fixture-")
    expect(page.get_by_role("link", name="Open Browser screenshot at full size")).to_have_attribute("href", src)
    assert image.evaluate("(node) => node.decode().then(() => node.naturalWidth)") == 1
    expect(send).to_be_visible()
    page.reload()
    expect(image).to_have_attribute("src", src)
    assert calls == ["network_repair", "submit_form", "screenshot"]
    agent = page.get_by_role("button", name="Agent Mode", exact=True)
    expect(agent).to_have_attribute("aria-pressed", "false")
    agent.click()


def check_selection_editor(page, expect, root):
    path = "selection-fixture.txt"
    file_url = f"{root}/api/workspace/file?path={path}"
    prefix, original, suffix = "🙂 before ", "replace me", " after\n"
    content = prefix + original + suffix
    revised = prefix + "reviewed snippet" + suffix
    saved_content = content.replace("\n", "\r\n")
    saved_rewrite = revised.replace("\n", "\r\n")
    assert page.request.put(file_url, data={"content": saved_content}).ok
    page.locator("#new-thread").click()
    page.get_by_role("button", name="Toggle workbench").click()
    page.get_by_role("button", name="Workspace Files", exact=True).click()
    page.get_by_role("button", name=f"Open {path}", exact=True).click()
    editor = page.get_by_label(f"Edit {path}", exact=True)
    edit_selection = page.get_by_role("button", name="Edit Selection with SuperAI", exact=True)
    review = page.get_by_role("region", name="Edit Selection with SuperAI", exact=True)
    expect(editor).to_have_value(content)
    expect(edit_selection).not_to_be_visible()

    def preview(expected_path):
        editor.evaluate("""(node, marker) => {
            const start = node.value.indexOf(marker);
            node.focus();
            node.setSelectionRange(start, start + marker.length);
            node.dispatchEvent(new Event('select'));
        }""", original)
        expect(edit_selection).to_be_visible()
        edit_selection.click()
        review.get_by_label("Selection instructions").fill("Rewrite the selected phrase only.")
        with page.expect_response(lambda response: response.url == f"{root}/api/workspace/selection/preview") as response:
            review.get_by_role("button", name="Preview rewrite", exact=True).click()
        assert response.value.ok, response.value.text()
        request = response.value.request.post_data_json
        assert request.get("path") == expected_path
        assert request["start"] == len(prefix.encode("utf-16-le")) // 2
        assert request["end"] - request["start"] == len(original)
        diff = review.get_by_label("Selection diff")
        expect(diff.locator(".diff-removed")).to_contain_text(original)
        expect(diff.locator(".diff-added")).to_contain_text("reviewed snippet")

    accept = review.get_by_role("button", name="Accept", exact=True)
    revert = review.get_by_role("button", name="Revert", exact=True)
    preview(path)
    revert.click()
    expect(editor).to_have_value(content)
    assert page.request.get(file_url).json()["content"] == saved_content

    preview(path)
    with page.expect_response(lambda response: response.url == f"{root}/api/workspace/selection/apply") as saved:
        accept.click()
    assert saved.value.ok and set(saved.value.request.post_data_json) == {"id"}
    expect(editor).to_have_value(revised)
    assert page.request.get(file_url).json()["content"] == saved_rewrite

    draft = content + "unsaved extra text\n"
    editor.fill(draft)
    preview(None)
    editor.fill(draft + "another edit\n")
    accept.click()
    expect(review.get_by_role("alert")).to_contain_text("editor or selection changed")
    expect(editor).to_have_value(draft + "another edit\n")
    revert.click()

    editor.fill(draft)
    preview(None)
    accept.click()
    expect(editor).to_have_value(revised + "unsaved extra text\n")
    assert page.request.get(file_url).json()["content"] == saved_rewrite


def check_custom_agents_and_mcp(page, expect, root):
    create = page.get_by_role("button", name="+ Create Custom Agent", exact=True)
    with page.expect_response(lambda response: response.url == f"{root}/api/custom-agents") as loaded, \
         page.expect_response(lambda response: response.url == f"{root}/api/custom-agents/tools") as catalog:
        create.click()
    dialog = page.get_by_role("dialog", name="Create Custom Agent")
    starters = [agent for agent in loaded.value.json() if agent["starter"]]
    assert len(starters) == 3
    for agent in starters:
        expect(dialog.get_by_role("button", name=f"Edit {agent['name']}", exact=True)).to_be_visible()
    tool = next(tool for tool in catalog.value.json() if tool["id"] == "search_symbols")
    dialog.get_by_label("Agent Name").fill("UI patch reviewer")
    dialog.get_by_label("Instructions / Persona").fill("Review the selected patch carefully.")
    dialog.get_by_label("Profile keywords").fill("ui fixture patch, ui fixture review")
    dialog.get_by_role("checkbox", name=tool["label"], exact=True).check()
    with page.expect_response(lambda response: response.url == f"{root}/api/custom-agents" and response.request.method == "POST") as created:
        dialog.get_by_role("button", name="Create agent", exact=True).click()
    assert created.value.ok and created.value.json()["tools"] == ["search_symbols"]
    expect(dialog.get_by_text("Saved UI patch reviewer.", exact=True)).to_be_visible()
    identifier = created.value.json()["id"]
    dialog.get_by_role("button", name="Use for next message", exact=True).click()
    expect(page.locator("#active-custom-agent")).to_contain_text("UI patch reviewer")
    page.locator("#new-thread").click()
    page.locator("#message").fill("Run the explicit profile browser fixture.")
    with page.expect_response(lambda response: response.url.endswith("/chat") and response.request.method == "POST") as sent:
        page.get_by_role("button", name="Send message", exact=True).click()
    assert sent.value.ok and sent.value.request.post_data_json["custom_agent_id"] == identifier
    expect(page.get_by_text("The local profile reviewed the fixture.", exact=True)).to_be_visible()
    expect(page.locator("#active-custom-agent")).not_to_be_visible()

    create.click()
    dialog.get_by_role("button", name="Edit UI patch reviewer", exact=True).click()
    dialog.get_by_role("button", name="Use for next message", exact=True).click()
    create.click()
    dialog.get_by_role("button", name="Edit UI patch reviewer", exact=True).click()
    dialog.get_by_role("button", name="Cancel next use", exact=True).click()
    expect(page.locator("#active-custom-agent")).not_to_be_visible()

    create.click()
    dialog.get_by_role("button", name="Edit UI patch reviewer", exact=True).click()
    expect(dialog.get_by_label("Profile keywords")).to_have_value("ui fixture patch, ui fixture review")
    dialog.get_by_role("checkbox", name="Enable this agent", exact=True).uncheck()
    with page.expect_response(lambda response: response.url == f"{root}/api/custom-agents/{identifier}" and response.request.method == "PATCH") as updated:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert updated.value.ok and not updated.value.json()["enabled"]
    expect(dialog.get_by_role("button", name="Edit UI patch reviewer", exact=True).get_by_text("Disabled")).to_be_visible()
    dialog.get_by_role("button", name="Close dialog").click()

    page.keyboard.press("Control+e")
    hub = page.get_by_role("dialog", name="Connections & Extensions")
    with page.expect_response(lambda response: response.url == f"{root}/api/mcp/servers") as listed:
        hub.get_by_role("button", name="MCP Servers", exact=True).click()
    response = listed.value.json()
    servers = response if isinstance(response, list) else response["servers"]
    assert {"context7", "chrome_devtools", "sequential_thinking", "workspace_files", "workspace_git"} <= {server["id"] for server in servers}
    built_in = next(server for server in servers if server["transport"] == "local" and server["enabled"] and server["available"])
    discover = page.get_by_role("button", name=f"Discover tools from {built_in['label']}", exact=True)
    with page.expect_response(lambda response: response.url == f"{root}/api/mcp/servers/{built_in['id']}/discover") as discovered:
        discover.click()
    assert discovered.value.ok and discovered.value.json()["status"] == "ready" and discovered.value.json()["tools"]
    first_tool = discovered.value.json()["tools"][0]["name"]
    server_row = hub.locator(".hub-entry").filter(has=discover)
    server_row.locator("summary").click()
    expect(server_row.get_by_text(first_tool, exact=True)).to_be_visible()
    hub.get_by_role("button", name="Close dialog").click()


def check_native_tool_ui(page, expect, root):
    path = "native-fixture.py"
    source = "print('native Workbench fixture')\n"
    change = "+<script>window.nativeDiffExecuted = true</script>"
    diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{source}{change}\n"
    assert page.request.put(f"{root}/api/workspace/file?path={path}", data={"content": source}).ok
    chat = f"{root}/api/threads/*/chat"

    def native_stream(route):
        payload = route.request.post_data_json
        assert not {"routing_mode", "web_query", "urls", "deep_research"}.intersection(payload)
        request = payload["message"]
        frames: list[tuple[str, dict[str, object]]] = [
            ("execution_mode", {"mode": "native"}),
            ("status", {"step": "routing", "detail": "Choosing a route"}),
            ("route", {"provider": "gemini", "model": "fixture", "label": "Gemini"}),
        ]
        reply = "This reply needed no tools."
        if request.startswith("Open"):
            reply = "The fixture is open."
            frames.extend([
                ("status", {"step": "native-tool:fixture", "detail": f"Reading {path}"}),
                ("tool", {"action": "read", "path": path, "result": {"content": source}}),
                ("workbench", {"view": "file", "path": path}),
            ])
        elif request.startswith("Preview"):
            reply = "The proposed changes are ready for review."
            frames.extend([
                ("status", {"step": "native-tool:fixture", "detail": f"Previewing changes to {path}"}),
                ("workbench", {"view": "diff", "path": path, "diff": diff, "limited": False}),
            ])
        frames.extend([("token", {"content": reply}), ("done", {"message": {"content": reply}})])
        sse = "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in frames)
        route.fulfill(status=200, content_type="text/event-stream", body=sse)

    page.route(chat, native_stream)
    try:
        send = page.get_by_role("button", name="Send message", exact=True)
        replies = [
            ("Write a plain native reply.", "This reply needed no tools.", None),
            ("Open the native Workbench fixture.", "The fixture is open.", f"Reading {path}"),
            ("Preview a Workbench edit.", "The proposed changes are ready for review.", f"Previewing changes to {path}"),
        ]
        for prompt, expected, step in replies:
            page.locator("#new-thread").click()
            page.locator("#message").fill(prompt)
            send.click()
            reply = page.locator(".message.assistant").last
            expect(reply.get_by_text(expected, exact=True)).to_be_visible()
            expect(send).to_be_visible()
            expect(reply.locator(".reply-status-live")).not_to_be_visible()
            expect(reply.locator(".message-routing")).not_to_be_visible()
            expect(reply.locator(".activity-panel")).to_have_count(0)
            history = reply.locator(".reply-status-history")
            if step is None:
                expect(history).not_to_be_visible()
            else:
                expect(history).to_be_visible()
                history.locator("summary").click()
                expect(history.locator("li")).to_have_count(1)
                expect(history.locator("li")).to_contain_text(step)
            if prompt.startswith("Open"):
                expect(page.get_by_label(f"Edit {path}")).to_have_value(source)
            if prompt.startswith("Preview"):
                expect(page.locator("#workspace-diff-summary")).to_have_text(f"Proposed changes · {path}")
                expect(page.locator("#workspace-diff-code")).to_contain_text(change)
                expect(page.locator("#workspace-diff-code script")).to_have_count(0)
                expect(page.locator("#workspace-undo")).to_be_disabled()
    finally:
        page.unroute(chat, native_stream)


def check_flagship_ui(page, expect, root):
    original = page.request.post(f"{root}/api/threads", data={"title": "Flagship edit fixture"}).json()["id"]
    thread = f"{root}/api/threads/{original}"
    response = page.request.post(thread + "/chat", data={"message": "Show an unfinished code fixture"})
    assert response.ok
    page.evaluate("(id) => localStorage.setItem('superai-thread', id)", original)
    paused = []
    background = (f"{root}/api/status", f"{root}/api/connections")

    def pause(route):
        paused.append(route)

    for url in background:
        page.route(url, pause)
    try:
        page.reload()
        first = page.get_by_role("article", name="Your message")
        expect(first).to_contain_text("Show an unfinished code fixture")
        assert {route.request.url for route in paused} == set(background)
        model = page.get_by_label("Chat model", exact=True)
        expect(model).to_be_disabled()
        expect(model).to_have_value("")
    finally:
        for route in paused:
            route.continue_()
        for url in background:
            page.unroute(url, pause)
    first.hover()
    first.get_by_role("button", name="Edit", exact=True).click()
    first.get_by_label("Edit message text").fill("Summarize the report without tools")
    first.get_by_role("button", name="Save & regenerate").click()
    expect(page.get_by_text("The report was summarized locally.", exact=True)).to_be_visible()
    send = page.get_by_role("button", name="Send message", exact=True)
    expect(send).to_be_visible()
    edited = page.evaluate("localStorage.getItem('superai-thread')")
    assert str(original) != edited
    assert page.request.get(thread).json()["messages"][0]["content"] == "Show an unfinished code fixture"
    reply = page.get_by_role("article", name="SuperAI message").last
    reply.hover()
    with page.expect_response(lambda item: item.url.endswith("/branch") and item.request.method == "POST") as branch:
        reply.get_by_role("button", name="Regenerate", exact=True).click()
    assert branch.value.status == 201
    branched_id = str(branch.value.json()["thread"]["id"])
    assert branched_id != edited
    page.wait_for_function("(id) => localStorage.getItem('superai-thread') === id", arg=branched_id)
    expect(page.get_by_text("The report was summarized locally.", exact=True)).to_be_visible()
    expect(send).to_be_visible()

    page.keyboard.press("Control+k")
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("heading", name="Command Palette")).to_be_visible()
    query = dialog.get_by_role("searchbox")
    query.fill("world clock")
    query.press("Enter")
    expect(dialog.get_by_label("Lookup")).to_have_value("clock")
    dialog.get_by_role("button", name="Close dialog").click()
    page.keyboard.press("Control+k")
    query.fill("3d house")
    query.press("Enter")
    viewer = page.get_by_role("region", name="3D house model")
    expect(viewer.get_by_label("Interactive 3D model")).to_be_visible()
    expect(viewer.get_by_label("Floors")).to_have_value("2")
    viewer.get_by_label("Floors").fill("3")
    viewer.get_by_label("Floors").press("Tab")
    viewer.get_by_label("Open OBJ").set_input_files({
        "name": "triangle.obj", "mimeType": "text/plain", "buffer": b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n",
    })
    expect(viewer.get_by_role("status")).to_contain_text("triangle.obj")
    page.get_by_role("button", name="Close workbench").click()
    expect(viewer).not_to_be_visible()


def check_home_actions(page, expect, root):
    page.locator("#new-thread").click()
    welcome = page.locator("#welcome")
    expect(welcome).to_be_visible()
    expect(welcome.locator("[data-home-action]")).to_have_count(6)
    expect(page.get_by_role("complementary", name="Workbench")).not_to_be_visible()

    tools = page.locator("#composer-tools")
    page.locator("#composer-tools-toggle").click()
    assert tools.evaluate("(details) => details.open")
    expect(page.get_by_role("button", name="Attach photos", exact=True)).to_be_visible()
    expect(page.get_by_role("combobox", name="Chat model")).to_be_visible()
    page.locator("#message").click()
    assert not tools.evaluate("(details) => details.open")

    dialog = page.get_by_role("dialog")
    page.locator('[data-home-action="tiktok"]').click()
    expect(dialog.get_by_label("Choose 3 photos")).to_be_visible()
    dialog.get_by_role("button", name="Close dialog").click()

    def data_fixture(route):
        route.fulfill(json={"content": "Weather fixture" if "/weather" in route.request.url else "Stocks fixture"})

    page.route(root + "/api/studio/data/**", data_fixture)
    with page.expect_request(lambda req: req.url == root + "/api/studio/data/weather?query=Pasig"):
        page.locator('[data-home-action="live-data"]').click()
    expect(dialog.get_by_text("Weather fixture")).to_be_visible()
    expect(dialog.get_by_text("Stocks fixture")).to_be_visible()
    dialog.get_by_role("button", name="Close dialog").click()
    page.unroute(root + "/api/studio/data/**", data_fixture)

    page.locator('[data-home-action="code"]').click()
    expect(page.get_by_role("button", name="Agent Mode", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#message")).to_be_focused()
    expect(page.get_by_role("complementary", name="Workbench")).not_to_be_visible()

    page.set_viewport_size({"width": 390, "height": 740})
    expect(page.locator("#live-voice")).to_be_visible()
    assert page.locator("body").evaluate("(node) => node.scrollWidth === innerWidth")
    page.evaluate("""() => {
        navigator.mediaDevices.getUserMedia = async () => { throw new DOMException('Denied in fixture', 'NotAllowedError'); };
    }""")
    page.locator("#live-voice").click()
    voice = page.get_by_role("dialog", name="Live voice")
    expect(voice).to_be_visible()
    expect(voice.get_by_role("status")).to_contain_text("Allow microphone access")
    voice.get_by_role("button", name="End", exact=True).click()
    expect(voice).not_to_be_visible()
    page.locator('[data-home-action="design"]').click()
    expect(page.get_by_role("complementary", name="Workbench")).to_be_visible()
    page.get_by_role("button", name="Close workbench").click()
    expect(page.get_by_role("complementary", name="Workbench")).not_to_be_visible()


def run_test(page, expect, root, hub, workspace, provider_calls, cloud_calls, system_calls):
    errors, console, bad_http, remote = [], [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: console.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda response: bad_http.append((response.status, response.url)) if response.status >= 400 else None)
    page.on("request", lambda request: remote.append(request.url) if request.url.startswith("http") and not request.url.startswith(root + "/") else None)

    page.reload()
    expect(page.get_by_text("Ollama connected")).to_be_visible()
    for asset in (PROJECT_DIR / "static").rglob("*"):
        if asset.is_file():
            response = page.request.get(f"{root}/{asset.relative_to(PROJECT_DIR).as_posix()}")
            assert response.status == 200, (asset, response.status)
            if asset.name == "preview.html":
                policy = response.headers["content-security-policy"]
                assert all(value in policy for value in ("frame-ancestors 'self'", "connect-src 'none'", "form-action 'none'"))

    for label, heading in (("Settings", "Settings"), ("Pinned prompts", "Pinned prompts"), ("Long-term memory", "Long-term memory")):
        page.get_by_role("button", name=label, exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        if label == "Settings":
            expect(dialog.get_by_role("button", name="Export Backup (.zip)", exact=True)).to_be_visible()
            expect(dialog.get_by_role("button", name="Restore Backup", exact=True)).to_be_visible()
            expect(dialog.get_by_label("Persona preset").get_by_role("option", name="Direct Unfiltered Assistant", exact=True)).to_be_attached()
            expect(dialog.get_by_role("button", name="Use Direct Unfiltered Assistant", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Close dialog", exact=True).click()

    page.keyboard.press("Control+e")
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("heading", name="Connections & Extensions")).to_be_visible()
    expect(dialog.get_by_label("IMAP host")).to_have_value("imap.gmail.com")
    dialog.get_by_label("Email provider").select_option("outlook")
    expect(dialog.get_by_label("SMTP host")).to_have_value("smtp-mail.outlook.com")
    expect(dialog.get_by_label("Outlook OAuth access token")).to_be_visible()
    dialog.get_by_label("Email provider").select_option("yahoo")
    expect(dialog.get_by_label("SMTP port")).to_have_value("465")
    dialog.get_by_label("Email provider").select_option("custom")
    expect(dialog.get_by_label("IMAP host")).to_have_value("")
    dialog.get_by_label("Email provider").select_option("gmail")
    dialog.get_by_label("Connection name").fill("Fixture Gmail")
    dialog.get_by_label("Email address").fill("operator@example.invalid")
    dialog.get_by_label("App password").fill("fake-browser-only-secret")
    dialog.get_by_role("button", name="Test & Connect").click()
    expect(dialog.get_by_text("Fixture Gmail is connected.")).to_be_visible()

    dialog.get_by_role("button", name="GitHub", exact=True).click()
    dialog.get_by_label("GitHub personal access token").fill("fake_browser_github_token")
    dialog.get_by_role("button", name="Test & Connect").click()
    expect(dialog.get_by_text("GitHub is connected.")).to_be_visible()
    dialog.get_by_role("button", name="Test", exact=True).click()
    expect(dialog.get_by_text("GitHub is connected.")).to_be_visible()
    dialog.get_by_label("Enable GitHub", exact=True).uncheck()
    expect(dialog.get_by_label("Enable GitHub", exact=True)).not_to_be_checked()
    dialog.get_by_role("button", name="Edit", exact=True).click()
    expect(dialog.get_by_label("GitHub personal access token")).to_have_value("")
    dialog.get_by_role("button", name="Cancel edit").click()

    dialog.get_by_role("button", name="Calendar & reminders", exact=True).click()
    dialog.get_by_label("Calendar source").select_option("ics")
    expect(dialog.get_by_label("Workspace ICS path")).to_be_visible()
    dialog.get_by_label("Calendar source").select_option("google")
    expect(dialog.get_by_label("Google Calendar ICS URL", exact=True)).to_be_visible()
    dialog.get_by_label("Calendar source").select_option("caldav")
    expect(dialog.get_by_label("Calendar username")).to_be_visible()
    dialog.get_by_label("Calendar source").select_option("local")
    dialog.get_by_role("button", name="Test & Connect").click()
    expect(dialog.get_by_text("Calendar is connected.")).to_be_visible()

    dialog.get_by_role("button", name="Messaging webhooks", exact=True).click()
    for provider, credential in [
        ("discord", "https://discord.com/api/webhooks/123456789/fake_discord_token_browser"),
        ("slack", "https://hooks.slack.com/services/TEST/FIXTURE/FakeBrowserToken"),
        ("telegram", "123456:FakeBrowserTokenNoNetwork"),
    ]:
        dialog.get_by_label("Messaging service").select_option(provider)
        if provider == "telegram":
            dialog.get_by_label("Telegram bot token").fill(credential)
            dialog.get_by_label("Chat ID").fill("-123456")
        else:
            dialog.get_by_label("Webhook URL").fill(credential)
        dialog.get_by_role("button", name="Test & Connect").click()
        name = "Telegram Bot" if provider == "telegram" else provider.title()
        expect(dialog.get_by_text(f"{name} is connected.")).to_be_visible()

    dialog.get_by_role("button", name="Custom API", exact=True).click()
    dialog.get_by_label("Endpoint URL").fill("https://example.com/v1/fixture")
    dialog.get_by_label("API key", exact=True).fill("fake_browser_api_key")
    dialog.get_by_label("Auth header").fill("X-API-Key")
    dialog.get_by_label("Auth prefix").fill("")
    dialog.get_by_role("button", name="Test & Connect").click()
    expect(dialog.get_by_text("Custom REST API is connected.")).to_be_visible()
    dialog.get_by_role("button", name="Close dialog").click()
    expect(page.locator("#extension-badge")).not_to_be_visible()
    page.locator("#composer-tools-toggle").click()
    expect(page.get_by_role("button", name="Open 6 active extensions")).to_be_visible()
    page.locator("#composer-tools-toggle").click()
    vault = page.request.get(root + "/api/connections").json()
    assert len(vault["connections"]) == 7
    assert "fake-browser-only-secret" not in json.dumps(vault)
    assert "FakeBrowserToken" not in json.dumps(vault)
    assert not provider_calls

    calendar = next(row for row in hub.list() if row["kind"] == "calendar")
    local_reminder = hub.prepare(calendar["id"], "create_reminder", {"title": "Browser reminder", "text": "Reminder fixture", "at": (datetime.now(UTC) + timedelta(seconds=2)).isoformat()})
    hub.execute(local_reminder)
    page.wait_for_timeout(2100)
    page.reload()
    expect(page.get_by_text("Browser reminder", exact=True)).to_be_visible()
    page.get_by_role("button", name="Dismiss Browser reminder", exact=True).click()
    expect(page.get_by_text("Browser reminder", exact=True)).not_to_be_visible()

    page.get_by_role("button", name="Model manager").click()
    expect(dialog.get_by_text("Disk 4.4 GB", exact=False)).to_be_visible()
    dialog.get_by_label("Model preset").select_option("llama3.2:3b")
    dialog.get_by_role("button", name="Pull model").click()
    expect(page.get_by_text("Downloaded llama3.2:3b.")).to_be_visible()
    dialog.get_by_role("button", name="Close dialog").click()

    page.get_by_role("button", name="New project folder").click()
    dialog.get_by_label("Folder name").fill("Browser project")
    dialog.get_by_role("button", name="Create project").click()
    expect(page.get_by_text("Browser project", exact=True)).to_be_visible()

    page.locator("#message").fill("Make a browser app fixture")
    page.get_by_role("button", name="Send message").click()
    live_reply = page.locator(".message.assistant").last
    activity_pill = live_reply.locator(".reply-status-live")
    expect(page.get_by_text("Browser workspace fixture.", exact=True)).to_be_visible()
    expect(page.get_by_text("<em>Raw markup fixture</em>", exact=True)).to_be_visible()
    assert page.locator(".markdown em").count() == 0
    expect(page.get_by_role("complementary", name="Workbench")).to_be_visible()
    streaming_code = page.get_by_label("Streaming app.html", exact=True)
    expect(streaming_code).to_contain_text("<h1>Live app fixture</h1>")
    code_text = streaming_code.evaluate_handle("element => element.firstChild")
    prose = page.get_by_text("Browser workspace fixture.", exact=True)
    prose_element = prose.element_handle()
    expect(streaming_code).to_contain_text('<button id="fixture-action"')
    assert streaming_code.evaluate("(element, text) => element.firstChild === text", code_text)
    assert prose.evaluate("(element, prior) => element === prior", prose_element)
    expect(page.get_by_role("button", name="Run artifact", exact=True)).to_be_disabled()
    expect(page.get_by_role("button", name="Save to workspace", exact=True)).to_be_disabled()
    expect(page.locator("#artifact-view iframe")).to_have_count(0)
    expect(page.get_by_label("Streaming style.css", exact=True)).to_contain_text("background: rgb(23, 45, 67)")
    expect(page.locator("#artifact-view iframe")).to_have_attribute("data-preview-state", "ready")
    expect(activity_pill).not_to_be_visible()
    history = live_reply.locator(".reply-status-history")
    expect(history).not_to_be_visible()
    expect(page.locator(".markdown pre")).to_have_count(0)
    iframe = page.frame_locator("#artifact-view iframe")
    expect(iframe.get_by_role("heading", name="Live app fixture")).to_be_visible()
    assert iframe.get_by_role("button", name="Change text").get_attribute("onclick") is None
    assert iframe.locator("body").evaluate("(node) => getComputedStyle(node).backgroundColor") == "rgb(23, 45, 67)"
    page.get_by_role("button", name="Code Editor", exact=True).click()
    expect(page.get_by_label("Edit app.html")).to_have_value('<h1>Live app fixture</h1><button id="fixture-action" onclick="this.dataset.clicked=true">Change text</button>')
    page.get_by_role("button", name="Run artifact", exact=True).click()
    dialog.get_by_role("button", name="Run interactive preview").click()
    expect(dialog).not_to_be_visible()
    expect(page.locator("#artifact-view iframe")).to_have_attribute("data-preview-state", "ready")
    iframe.get_by_role("button", name="Change text").click()
    expect(iframe.get_by_role("button", name="Changed")).to_be_visible()
    page.get_by_role("button", name="Chat options").click()
    dialog.get_by_label("Project folder").select_option(label="Browser project")
    dialog.get_by_role("button", name="Save chat options").click()
    expect(page.locator(".project-threads").get_by_role("button", name="Make a browser app fixture")).to_be_visible()

    fixture = "print('workspace run verified')\n"
    response = page.request.put(root + "/api/workspace/file?path=fixture.py", data={"content": fixture})
    assert response.ok, response.text()
    page.get_by_role("button", name="Workspace Files", exact=True).click()
    page.get_by_role("button", name="Open fixture.py").click()
    editor = page.get_by_label("Edit fixture.py")
    diff_view = page.get_by_role("button", name="Diff View", exact=True)
    undo = page.get_by_role("button", name="Undo Last Edit", exact=True)
    diff = page.locator("#workspace-diff-code")
    expect(editor).to_have_value(fixture)
    editor.fill("print('edited workspace result')\n")
    diff_view.click()
    expect(page.get_by_text("Unsaved changes · fixture.py", exact=True)).to_be_visible()
    expect(diff.locator(".diff-removed")).to_contain_text("workspace run verified")
    expect(diff.locator(".diff-added")).to_contain_text("edited workspace result")
    expect(undo).to_be_disabled()
    page.get_by_role("button", name="Code Editor", exact=True).click()
    page.get_by_role("button", name="Save to workspace").click()
    expect(page.get_by_text("Saved fixture.py.")).to_be_visible()
    page.get_by_role("button", name="Run artifact", exact=True).click()
    dialog.get_by_role("button", name="Run in sandbox").click()
    expect(page.locator("#run-output")).to_contain_text("edited workspace result")
    expect(page.get_by_role("button", name="Terminal Output")).to_have_attribute("aria-pressed", "true")
    with page.expect_download() as data:
        page.get_by_role("button", name="Export ZIP").click()
    archive = data.value.path().read_bytes()
    with ZipFile(BytesIO(archive)) as package:
        assert package.read("fixture.py") == b"print('edited workspace result')\n"

    diff_view.click()
    expect(page.get_by_text("Edited · fixture.py", exact=True)).to_be_visible()
    expect(diff.locator(".diff-removed")).to_contain_text("workspace run verified")
    expect(diff.locator(".diff-added")).to_contain_text("edited workspace result")
    undo.click()
    dialog.get_by_role("button", name="Undo edit", exact=True).click()
    expect(editor).to_have_value(fixture)
    assert page.request.get(f"{root}/api/workspace/file?path=fixture.py").json()["content"] == fixture

    # Exercise the conflict through the authenticated request context without an expected console resource error.
    file_url = f"{root}/api/workspace/file?path=fixture.py"
    assert page.request.put(file_url, data={"content": "print('reviewed edit')\n"}).ok
    stale = page.request.get(f"{root}/api/workspace/diff?path=fixture.py").json()
    replacement = "print('newer edit remains')\n"
    assert page.request.put(file_url, data={"content": replacement}).ok
    rejected = page.request.post(f"{root}/api/workspace/undo", data={"path": "fixture.py", "edit_id": stale["edit_id"]})
    assert rejected.status == 409
    assert page.request.get(file_url).json()["content"] == replacement

    page.get_by_role("button", name="Workspace Files", exact=True).click()
    page.get_by_role("button", name="Open fixture.py").click()
    expect(editor).to_have_value(replacement)
    edited_run = "print('run from an unsaved edit')\n"
    editor.fill(edited_run)
    page.get_by_role("button", name="Run artifact", exact=True).click()
    with page.expect_response(lambda item: item.url == f"{root}/api/workspace/run" and item.request.method == "POST") as executed:
        dialog.get_by_role("button", name="Run in sandbox", exact=True).click()
    assert executed.value.ok and executed.value.request.post_data_json["expected_content"] == replacement
    expect(page.locator("#run-output")).to_contain_text("run from an unsaved edit")

    workspace.delete("fixture.py")  # The same managed mutation used by the coding agent.
    page.locator("#new-thread").click()
    page.get_by_role("button", name="Toggle workbench", exact=True).click()
    diff_view.click()
    expect(page.get_by_text("Deleted · fixture.py", exact=True)).to_be_visible()
    undo.click()
    dialog.get_by_role("button", name="Undo edit", exact=True).click()
    expect(editor).to_have_value(edited_run)

    page.keyboard.press("Control+n")
    expect(page.locator("#welcome-title")).to_be_visible()
    page.locator("#message").fill("Show an unfinished code fixture")
    page.get_by_role("button", name="Send message", exact=True).click()
    expect(page.get_by_text("The code was left unfinished.", exact=True)).to_be_visible()
    expect(page.locator(".markdown pre")).to_contain_text("print('unclosed fixture')")
    expect(page.locator(".artifact-link")).to_have_count(0)
    expect(page.get_by_role("complementary", name="Workbench")).not_to_be_visible()
    page.keyboard.press("Control+n")
    page.get_by_role("button", name="Toggle sidebar").click()
    expect(page.get_by_role("button", name="Toggle sidebar")).to_have_attribute("aria-expanded", "false")
    page.get_by_role("button", name="Toggle sidebar").click()
    page.get_by_role("button", name="Agent Mode", exact=True).click()
    expect(page.get_by_role("button", name="Agent Mode", exact=True)).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Safe Mode", exact=True).click()
    with page.expect_response(lambda response: response.url == f"{root}/api/settings" and response.request.method == "PATCH") as mode_update:
        dialog.get_by_role("button", name="Autonomous Agent Mode", exact=True).click()
    assert mode_update.value.json()["mode"] == "autonomous"
    expect(dialog).not_to_be_visible()
    expect(page.get_by_role("button", name="Autonomous Agent Mode", exact=True)).to_have_attribute("aria-pressed", "true")
    replies = page.get_by_text("The mock request is complete.", exact=True)
    for approved in (False, True):
        draft = "Use the saved email account to send the browser fixture message"
        page.locator("#message").fill(draft)
        expect(page.locator("#message")).to_have_value(draft)
        with page.expect_response(lambda response: response.url.endswith("/chat") and response.request.method == "POST") as chat:
            page.get_by_role("button", name="Send message").click()
        assert chat.value.ok
        expect(page.get_by_text("External action approval")).to_be_visible()
        expect(page.locator(".approval-card").get_by_text("reader@example.invalid", exact=False)).to_be_visible()
        assert not provider_calls
        prior_replies = replies.count()
        page.get_by_role("button", name="Approve & Execute" if approved else "Deny", exact=True).click()
        expect(replies).to_have_count(prior_replies + 1)
        expect(page.get_by_role("button", name="Send message", exact=True)).to_be_visible()
    assert len(provider_calls) == 1
    assert provider_calls[0][0:2] == ("email", "send_email")
    expect(page.get_by_text("Agent activity", exact=True).last).to_be_visible()

    check_system_agent_controls(page, expect, root)
    check_system_agent_actions(page, expect, root, system_calls)
    check_selection_editor(page, expect, root)
    check_custom_agents_and_mcp(page, expect, root)
    check_cloud_research_and_stop(page, expect, root, cloud_calls)
    check_flagship_ui(page, expect, root)
    check_native_tool_ui(page, expect, root)
    check_home_actions(page, expect, root)
    page.get_by_role("button", name="Toggle sidebar").click()
    expect(page.get_by_role("button", name="Connections & Extensions")).to_be_visible()
    assert page.locator("body").evaluate("(node) => node.scrollWidth === innerWidth")
    assert page.evaluate("""() => {
        const ids = [...document.querySelectorAll('[id]')].map(node => node.id);
        return ids.length === new Set(ids).size;
    }""")
    assert not errors, errors
    assert not console, console
    assert not bad_http, bad_http
    assert not remote, remote
    print("Edge confirmed launcher authentication, system-agent approvals, cloud routing, Workbench selection editing, custom agents, and MCP discovery. No unexpected browser errors or external browser requests.")

def main():
    try:
        playwright_api = import_module("playwright.sync_api")
    except ImportError as exc:
        raise SystemExit("Install the optional Playwright package to run this browser check.") from exc

    provider_calls = []
    cloud_calls = []
    catalog_calls = []
    system_calls = []

    def execute_provider(kind, action, config, arguments, workspace):
        provider_calls.append((kind, action, arguments))
        return {"sent": True, "fixture": "No network call was made."}

    async def cloud_attempt(config, messages, temperature, *, pool=None):
        assert pool is not None
        cloud_calls.append(config["provider"])
        prompt = messages[-1]["content"]
        unlocked = "stateless browser fixture" in prompt
        follow_up = "public follow-up fixture" in prompt
        if unlocked:
            assert len(messages) == 2
            assert "notes" not in messages[0]["content"]
        if follow_up:
            context = json.dumps(messages)
            assert "The research summary cites" not in context
            assert "The Example Project published its release notes" not in context
        if config["provider"] == "groq":
            yield f"Partial draft from the first provider.\n\n{FENCE}python temporary.py\nprint('fallback fixture')\n"
            await asyncio.sleep(1.1)
            raise CloudFailure("its rate limit or free quota was reached")
        if unlocked:
            yield "This public prompt used the cloud."
        elif follow_up:
            yield "I can help you plan a project."
        else:
            yield "The research summary cites the primary fixture [1]."

    def search_fixture(query, limit=5):
        return [{"title": "Primary fixture", "url": "https://example.com/release", "content": "Published release notes."}]

    def read_fixture(url):
        return {"title": "Primary fixture", "url": url, "content": "The Example Project published its release notes."}

    def catalog_fixture(config):
        provider = config["provider"]
        catalog_calls.append(provider)
        if provider == "groq":
            if catalog_calls.count(provider) > 1:
                raise ProviderError("The fixture catalog is unavailable.")
            return "openai/gpt-oss-20b", "fixture/groq-preview"
        if provider == "gemini":
            return ("gemini-3.8-flash",)
        return ("openrouter/free",)

    with (TemporaryDirectory(prefix="superai-browser-check-") as directory,
          socket.create_server(("127.0.0.1", 0)) as listener,
          patch("connections_hub.test_provider", verify_provider),
          patch("connections_hub.execute_provider", execute_provider),
          patch("llm_router._stream_provider", cloud_attempt),
          patch("connection_providers._online_model_ids", catalog_fixture),
          patch("app.search_web", search_fixture), patch("app.read_url", read_fixture)):
        port = listener.getsockname()[1]
        root = f"http://127.0.0.1:{port}"
        local_port = f":{port}".encode("ascii")
        bootstrap = secrets.token_urlsafe(32)
        # The application accepts a duck-typed local replacement for its Ollama client.
        fake_ollama_factory = cast("type[Ollama]", lambda: BrowserOllama(lambda: application.state.connections))

        async def legacy_cascade(*args, **kwargs):
            kwargs.setdefault("cloud_pool", application.state.cloud_pool)
            async for item in stream_cascade(*args, **kwargs):
                yield item

        application = create_app(Path(directory), ollama_factory=fake_ollama_factory,
                                 cascade_stream=legacy_cascade,
                                 session_auth=SessionAuth(bootstrap, state_dir=Path(directory)),
                                 system_agents_factory=lambda state_dir, workspace: SystemAgents(state_dir, workspace,
                                     windows=FixtureWindows(system_calls), browser=FixtureBrowser(workspace, system_calls), windows_available=True))

        async def rewrite_scope(scope, receive, send):
            if scope["type"] == "http":
                scope["headers"] = [(key, value.replace(local_port, b":8000")) if key in (b"host", b"origin") else (key, value)
                                    for key, value in scope["headers"]]
                if scope["method"] == "PATCH" and (scope["path"] == "/api/settings" or scope["path"].startswith("/api/connections/")):
                    await asyncio.sleep(.12)
                if scope["method"] == "PATCH" and scope["path"].startswith("/api/system-agents/"):
                    await asyncio.sleep(.2)
                if scope["method"] == "POST" and scope["path"].endswith("/documents"):
                    await asyncio.sleep(.2)
            await application(scope, receive, send)

        config = uvicorn.Config(rewrite_scope, host="127.0.0.1", port=port, log_level="warning", access_log=False)
        server = uvicorn.Server(config)
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            for _ in range(80):
                try:
                    with closing(HTTPConnection("127.0.0.1", port, timeout=0.5)) as connection:
                        connection.request("GET", "/health")
                        if connection.getresponse().status == 200:
                            break
                except OSError:
                    time.sleep(.1)
            else:
                raise RuntimeError("Temporary FastAPI browser fixture did not start")
            with playwright_api.sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1340, "height": 870}, accept_downloads=True)
                    page.set_default_timeout(8000)
                    authenticate_browser(page, playwright_api.expect, playwright_api.Error, root, bootstrap)
                    run_test(page, playwright_api.expect, root, application.state.connections, application.state.workspace,
                             provider_calls, cloud_calls, system_calls)
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            worker.join(timeout=6)


if __name__ == "__main__":
    main()
