"""Wire format for observable chat progress and server-sent events."""

import json
from unicodedata import category


def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def progress(step: str, detail: str, *, state: str | None = None) -> tuple[str, dict[str, str]]:
    payload = {"type": "status", "step": step, "detail": detail}
    if state is not None:
        payload["state"] = state
    return "status", payload


def short_detail(value: str, limit: int = 80) -> str:
    """Compact display text and strip controls, including bidi overrides."""
    clean = " ".join("".join(char for char in value if char.isspace() or not category(char).startswith("C")).split())
    return clean if len(clean) <= limit else clean[:limit - 3].rstrip() + "..."
