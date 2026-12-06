"""Bounded local tools for explicitly selected workspace and connection workflows."""

import asyncio
import json
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import Any

from agent import coding_events, has_private_connection_data
from chat_progress import progress, short_detail
from connections_hub import ConnectionError
from osint_defense_mcp import EXTERNAL, public_domain

_MCP_PROGRESS = {
    "sha256_file": "Checking the file's SHA-256 checksum...",
    "inspect_exif": "Inspecting the image metadata...",
    "review_dependency_manifest": "Checking the dependency manifest...",
    "audit_workspace_code": "Reviewing the workspace code...",
    "rdap_domain": "Looking up public domain registration...",
    "dns_lookup": "Checking public DNS records...",
    "inspect_profile_link": "Inspecting the public profile link...",
    "domain_summary": "Gathering public domain information...",
    "resolve-library-id": "Finding the public documentation for the library...",
    "query-docs": "Fetching public library documentation...",
    "list_console_messages": "Checking console messages in the workspace preview...",
    "list_network_requests": "Checking requests in the offline workspace preview...",
    "sequentialthinking": "Recording the next task-plan step...",
    "list_files": "Listing workspace files...",
    "read_file": "Reading a workspace file...",
    "read_head": "Checking the local Git reference...",
    "recent_commits": "Reading local Git history...",
}


def stage(agent, status, summary):
    return {"agent": agent, "status": status, "summary": summary}


def connected_specs(hub, context_length):
    budget = min(7000, context_length * 3 // 4)
    tools = []
    for item in hub.tool_specs():
        size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
        if size <= budget:
            tools.append(item)
            budget -= size
    return tools


_DOMAIN_MENTION = re.compile(r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*(?![\w-])")


def defensive_target_matches(tool, arguments, message):
    if tool not in EXTERNAL:
        return True
    try:
        domain = public_domain(arguments.get("domain", ""))
    except (ValueError, AttributeError):
        return False
    return domain in {mention.casefold() for mention in _DOMAIN_MENTION.findall(message)}


async def connected_events(hub, approvals, advertised, step, cancellation=None,
                           lock_private=None) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    label = advertised.get((step.connection_id, step.tool))
    if label is None:
        yield "extension_result", {"error": "This action is unavailable in the enabled connections."}
        return
    yield "stage", stage("Connected Extensions", "running", f"Preparing {step.tool.replace('_', ' ')} via {label}.")
    try:
        yield progress("connection.prepare", "Preparing the connected action...")
        prepared = await asyncio.to_thread(hub.prepare, step.connection_id, step.tool, step.arguments)
        approved = False
        if prepared.needs_approval:
            identifier, future = approvals.create()
            try:
                yield progress("approval.wait", "Waiting for connected action approval...")
                yield "approval", {"id": identifier, "path": "", "action": step.tool, "preview": prepared.preview,
                                   "external": True, "label": label}
                try:
                    approved = await asyncio.wait_for(future, timeout=180)
                except TimeoutError:
                    pass
            finally:
                approvals.pending.pop(identifier, None)
            if not approved:
                yield "stage", stage("Connected Extensions", "skipped", "The external action was declined or expired.")
                yield "extension_result", {"denied": True, "error": "No approval was granted. Do not repeat this action."}
                return
        def dispatch():
            if cancellation is not None and cancellation.cancelled:
                return {"error": "Stopped before the connected action started.", "cancelled": True}, False
            result = hub.execute(prepared, approved=approved)
            lock_changed = bool(lock_private and has_private_connection_data(step.tool, result) and lock_private())
            return result, lock_changed

        action = short_detail(step.tool.replace("_", " "), 50)
        if cancellation is None or not cancellation.cancelled:
            yield progress("connection.execute", f"Using the connected tool to {action}...")
        result, lock_changed = await asyncio.to_thread(dispatch)
    except ConnectionError as exc:
        yield "stage", stage("Connected Extensions", "failed", f"{label} could not complete the action.")
        yield "extension_result", {"error": str(exc)}
        return
    if lock_changed:
        yield "privacy", {"private_locked": True}
    yield "stage", stage("Connected Extensions", "done", f"{label} completed {step.tool.replace('_', ' ')}.")
    yield "extension_result", result


async def mcp_action_events(bridge, approvals, spec, step, cancellation, redactor, *,
                            offline, message="") -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    prepared = None
    try:
        if cancellation is not None and cancellation.cancelled:
            yield "extension_result", {"cancelled": True, "error": "The MCP operation was stopped."}
            return
        if spec["server"] == "osint_defense" and not defensive_target_matches(spec["action"], step.arguments, message):
            yield "extension_result", {"error": "Include the exact public hostname in your current request."}
            return
        yield progress("mcp.prepare", "Preparing the connected tool request...")
        prepared = bridge.prepare(spec["server"], spec["action"], step.arguments, offline=offline, redactor=redactor)
        approved = False
        if prepared.requires_approval:
            preview = prepared.preview
            fields = preview.get("fields", [])
            if isinstance(fields, dict):
                fields = [{"label": label, "value": value} for label, value in fields.items()]
            else:
                fields = [{"label": field.get("label") or field.get("name"), "value": field.get("value")}
                          for field in fields if isinstance(field, dict)]
            identifier, future = approvals.create()
            try:
                yield progress("approval.wait", "Waiting for connected tool approval...")
                yield "approval_required", {"id": identifier, "action": spec["action"], "label": spec["connection_label"],
                    "external": True, "target": preview["target"], "preview": preview.get("command") or spec["action"],
                    "impact": preview["impact"], "fields": fields}
                try:
                    approved = await asyncio.wait_for(future, timeout=180) is True
                except TimeoutError:
                    pass
            finally:
                approvals.pending.pop(identifier, None)
            if not approved:
                yield "extension_result", {"denied": True, "error": "The MCP request was declined or expired."}
                return
        if cancellation is None or not cancellation.cancelled:
            detail = _MCP_PROGRESS.get(spec["action"], "Using the connected tool...")
            yield progress("mcp.execute", detail)
        result = await bridge.execute(prepared, approved=approved, cancellation=cancellation, offline=offline)
        yield "extension_result", result
    except (ValueError, OSError) as exc:
        yield "extension_result", {"error": redactor.text(str(exc))}
    finally:
        if prepared is not None:
            bridge.discard(prepared)


async def local_agent_events(ollama, workspace, approvals, hub, model, messages, settings, current_mode, specs,
                             *, lock_private=None, mcp=None, mcp_specs=(), offline=False,
                             **controls) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    task_instructions = "The user selected this local workflow. Choose tools only as needed for the request."
    extension_handler: Callable[..., AsyncGenerator[tuple[str, dict[str, Any]], None]] | None = None
    if specs or mcp_specs:
        advertised = {(item["connection_id"], item["action"]): item["connection_label"] for item in specs}
        mcp_advertised = {(item["connection_id"], item["action"]): item for item in mcp_specs}

        def dispatch_extension(step):
            key = (step.connection_id, step.tool)
            if mcp is not None and key in mcp_advertised:
                return mcp_action_events(mcp, approvals, mcp_advertised[key], step, controls.get("cancellation"),
                                         controls["redactor"], offline=offline, message=messages[-1]["content"])
            return connected_events(hub, approvals, advertised, step, controls.get("cancellation"), lock_private)

        extension_handler = dispatch_extension
        task_instructions += ("\n\nEnabled connected tools for this request. For an extension action, populate the exact "
                              "connection_id, tool (action name), and arguments defined below. Use an extension only when "
                              "the user asked for related data or an external action. Keep local information out of unrelated tools.\n"
                              + json.dumps([*specs, *mcp_specs], ensure_ascii=False))

    stream = coding_events(ollama, workspace, approvals, model, messages, settings, current_mode,
                           task_instructions=task_instructions, extension_handler=extension_handler,
                           **controls)
    async with aclosing(stream):
        async for event, payload in stream:
            yield event, payload
