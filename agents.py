"""Plan a local task and dispatch bounded workspace and connection actions."""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agent import coding_events, has_private_connection_data, parse_model_output
from connections_hub import ConnectionError
from ollama_client import OllamaError


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    steps: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=220)]] = Field(
        min_length=1, max_length=6
    )
    focus: Literal["workspace", "connections", "mixed", "answer"] = "mixed"


def stage(agent, status, summary):
    return {"agent": agent, "status": status, "summary": summary}


async def plan_task(ollama, model, message, settings, available_roles, *, identity_prompt=""):
    instructions = (
        "Plan the user's task in one to six plain action steps, within the available roles. "
        "Keep straightforward work to one to three steps. Each step should describe observable work, "
        "with no private deliberation. Use focus 'connections' if the task only needs enabled connected tools, "
        "'workspace' for local files and scripts, 'mixed' when it needs both, or 'answer' to answer from context. "
        "This pass only returns the plan as JSON. Available roles: "
        + ", ".join(available_roles)
    )
    if identity_prompt.strip():
        identity = identity_prompt.encode("utf-8")[:min(6000, settings["num_ctx"] // 2)].decode("utf-8", "ignore")
        instructions = f"{identity}\n\n{instructions}"
    prompt = [{"role": "system", "content": instructions}, {"role": "user", "content": message[:3000]}]
    payload = ollama.chat_payload(model, prompt, settings, stream=False, schema=Plan.model_json_schema())
    payload["options"]["num_predict"] = min(450, payload["options"]["num_predict"])
    try:
        output = await ollama.request("POST", "/api/chat", payload)
        return parse_model_output(output["message"]["content"], Plan)
    except (OllamaError, KeyError, TypeError, ValueError, RecursionError):
        return Plan(steps=["Identify the requested outcome and choose the relevant tools.",
                           "Carry out the task and report the results."])


def connected_specs(hub, message, context_length):
    words = set(re.findall(r"\w+", message.casefold()))
    available = sorted(hub.tool_specs(), key=lambda item: -len(words.intersection(re.findall(
        r"\w+", f"{item['connection_label']} {item['action'].replace('_', ' ')} {item['description']}".casefold()
    ))))
    budget = min(7000, context_length * 3 // 4)
    tools = []
    for item in available:
        size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
        if size <= budget:
            tools.append(item)
            budget -= size
    return tools


def connection_focus(plan, specs, message):
    if not specs:
        return False
    request = message.casefold()
    names_tool = any(item["action"] in request or item["connection_label"].casefold() in request for item in specs)
    mentions_workspace = re.search(r"\bworkspace\b|\.(?:py|bat|cmd|js|css|html)\b", request) is not None
    return plan.focus == "connections" or (names_tool and not mentions_workspace)


async def connected_events(hub, approvals, advertised, step, cancellation=None, lock_private=None):
    label = advertised.get((step.connection_id, step.tool))
    if label is None:
        yield "extension_result", {"error": "This action is unavailable in the enabled connections."}
        return
    yield "stage", stage("Connected Extensions", "running", f"Preparing {step.tool.replace('_', ' ')} via {label}.")
    try:
        prepared = await asyncio.to_thread(hub.prepare, step.connection_id, step.tool, step.arguments)
        approved = False
        if prepared.needs_approval:
            identifier, future = approvals.create()
            try:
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

        result, lock_changed = await asyncio.to_thread(dispatch)
    except ConnectionError as exc:
        yield "stage", stage("Connected Extensions", "failed", f"{label} could not complete the action.")
        yield "extension_result", {"error": str(exc)}
        return
    if lock_changed:
        yield "privacy", {"private_locked": True}
    yield "stage", stage("Connected Extensions", "done", f"{label} completed {step.tool.replace('_', ' ')}.")
    yield "extension_result", result


async def swarm_events(ollama, workspace, approvals, hub, model, messages, settings, current_mode, plan, specs,
                       *, lock_private=None, **controls) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    focused = connection_focus(plan, specs, messages[-1]["content"])
    task_instructions = "Approved task scope is the user's request. Use this working plan:\n" + "\n".join(
        f"{index}. {step}" for index, step in enumerate(plan.steps, 1)
    )
    extension_handler: Callable[..., AsyncIterator[tuple[str, dict[str, Any]]]] | None = None
    if specs:
        advertised = {(item["connection_id"], item["action"]): item["connection_label"] for item in specs}

        def dispatch_extension(step):
            return connected_events(hub, approvals, advertised, step, controls.get("cancellation"), lock_private)

        extension_handler = dispatch_extension
        task_instructions += ("\n\nEnabled connected tools for this request. For an extension action, populate the exact "
                              "connection_id, tool (action name), and arguments defined below. Use an extension only when "
                              "the user asked for related data or an external action. Keep local information out of unrelated tools.\n"
                              + json.dumps(specs, ensure_ascii=False))

    worker = "Connected Extensions" if focused else "Coder & Terminal"
    yield "stage", stage(worker, "running", "Executing the plan with the tools relevant to this request.")
    async for event, payload in coding_events(ollama, workspace, approvals, model, messages, settings, current_mode,
                                             task_instructions=task_instructions, extension_handler=extension_handler,
                                             connection_focus=focused, **controls):
        yield event, payload
    yield "stage", stage(worker, "done", "The agent finished this task.")
