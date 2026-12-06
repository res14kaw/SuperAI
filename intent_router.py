"""Select custom agents and their bounded agent actions from current user intent."""

from __future__ import annotations

import re
from unicodedata import normalize

from chat_progress import progress, short_detail
from custom_skills import AgentProfile
from osint_defense_mcp import EXTERNAL as PUBLIC_DEFENSE_TOOLS
from osint_defense_mcp import public_domain

REPO_ACTIONS = frozenset({"get_repo_map", "search_symbols"})
_CODING = re.compile(
    r"\b(?:repo(?:sitory)?|codebase|project files|source code|symbols?|route handler|"
    r"get_repo_map|search_symbols|locate (?:the )?(?:function|class)|refactor|implementation|"
    r"review (?:the |my )?code)\b", re.IGNORECASE,
)
_WORKSPACE_ACTIONS = {
    "workspace_list": "list",
    "workspace_read": "read",
    "workspace_write": "write",
    "get_repo_map": "get_repo_map",
    "search_symbols": "search_symbols",
    "mcp_docs": "extension",
}
_MCP_INTENT = {
    "context7": re.compile(r"\b(?:context7|docs|documentation|library reference)\b", re.IGNORECASE),
    "chrome_devtools": re.compile(r"\b(?:chrome|devtools|browser diagnostics|console messages|network requests)\b", re.IGNORECASE),
    "sequential_thinking": re.compile(r"\b(?:sequential thinking|plan|roadmap|step-by-step)\b", re.IGNORECASE),
    "workspace_files": re.compile(r"\b(?:filesystem|workspace files|list files|read file)\b", re.IGNORECASE),
    "workspace_git": re.compile(r"\b(?:git|commit history|recent commits|branch head)\b", re.IGNORECASE),
}
_DEFENSE_INTENTS = tuple((re.compile(pattern, re.IGNORECASE), tool) for pattern, tool in (
    (r"\b(?:rdap|whois|domain registration|domain registered)\b", "rdap_domain"),
    (r"\b(?:dns|nameserver|mx record|txt record)\b", "dns_lookup"),
    (r"\b(?:exif|image metadata|photo metadata)\b", "inspect_exif"),
    (r"\b(?:dependency manifest|dependency audit|unpinned dependencies)\b", "review_dependency_manifest"),
    (r"\b(?:security audit|defensive code audit|audit (?:my |the )?code|security review of (?:my |the )?code)\b", "audit_workspace_code"),
    (r"\b(?:username footprints?|public profile link)\b", "inspect_profile_link"),
    (r"\b(?:sha-?256|hash this file|file integrity)\b", "sha256_file"),
    (r"\b(?:domain summary|inspect (?:this |the )?domain|domain details)\b", "domain_summary"),
))
_STUDIO_INTENTS = tuple((re.compile(pattern, re.IGNORECASE), kind) for pattern, kind in (
    (r"\b(?:what time (?:is it|in)|time zones?|time in (?:America|the US|Manila)|world clock|convert .{1,60} time)\b", "clock"),
    (r"\b(?:weather|forecast|will it rain|chance of rain|temperature in)\b", "weather"),
    (r"\b(?:stocks?|stock market|top (?:gainers|movers)|movers|crypto|ticker)\b|\bup\s+\d+(?:\.\d+)?\s*%|^check\s+(?-i:[A-Z]{1,6})\b(?=\s*(?:and\b|price\b|,|[?.!]|$))", "stocks"),
    (r"\b(?:landscap(?:e|ing)|interior (?:design|redesign)|3d house|visual redesign)\b", "redesign"),
    (r"\b(?:make|create|render|build|produce|generate)\b.{0,70}\b(?:youtube|nature sounds?|ambient video)\b|^nature sounds?$", "nature"),
    (r"\b(?:make|create|render|build|produce|generate)\b.{0,70}\b(?:tiktok|video|photo reel)\b|^tiktok$", "tiktok"),
    (r"\b(?:edit|crop|resize|enhance|retouch)\b.{0,70}\b(?:photo|image|picture|thumbnail)s?\b", "photo"),
))
_STUDIO_PROGRESS = {
    "nature": "Engaging YouTube Nature Studio...",
    "tiktok": "Engaging TikTok Video Director...",
    "photo": "Engaging Photo Studio...",
    "redesign": "Engaging Landscaping Photo Vision...",
    "clock": "Checking the world clock...",
    "weather": "Checking live weather...",
    "stocks": "Fetching live stock movers...",
}
_DOMAIN_MENTION = re.compile(r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*(?![\w-])")


def studio_intent(message: str) -> str | None:
    if re.search(r"\b(?:write|debug|implement|fix|refactor|test)\b.{0,60}\b(?:code|script|python|javascript|api|function)\b",
                 message, re.IGNORECASE):
        return None
    return next((kind for pattern, kind in _STUDIO_INTENTS if pattern.search(message)), None)


def studio_progress(kind: str, *, location: str = "", stock_movers: bool = True):
    detail = _STUDIO_PROGRESS.get(kind, "Preparing the requested Studio action...")
    if kind == "weather" and (label := short_detail(location, 60)):
        detail = f"Checking {label} weather..."
    if kind == "stocks" and not stock_movers:
        detail = "Fetching live stock prices..."
    return progress(f"studio.{kind}", detail)


def defensive_intent(message: str) -> str | None:
    return next((tool for pattern, tool in _DEFENSE_INTENTS if pattern.search(message)), None)


def defensive_target_matches(tool, arguments, message):
    if tool not in PUBLIC_DEFENSE_TOOLS:
        return True
    try:
        domain = public_domain(arguments.get("domain", ""))
    except (ValueError, AttributeError):
        return False
    return domain in {mention.casefold() for mention in _DOMAIN_MENTION.findall(message)}


def match_custom_agent(message: str, profiles: list[AgentProfile]) -> AgentProfile | None:
    """Prefer the most specific keyword. A user profile wins a tie with a starter."""
    message = normalize("NFKC", message).casefold()
    picked = None
    score = (0, False)
    for profile in profiles:
        if not profile.enabled:
            continue
        for keyword in profile.keywords:
            phrase = normalize("NFKC", keyword).casefold()
            candidate = (len(phrase), not profile.starter)
            if candidate > score and re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", message):
                picked, score = profile, candidate
    return picked


def agent_actions(profile: AgentProfile | None) -> frozenset[str] | None:
    if profile is None:
        return None
    return frozenset({"respond", *(_WORKSPACE_ACTIONS[name] for name in profile.tools)})


def repo_actions(message: str, profile: AgentProfile | None) -> frozenset[str]:
    if profile is not None:
        return REPO_ACTIONS.intersection(profile.tools)
    return REPO_ACTIONS if _CODING.search(message) else frozenset()


def mcp_actions(message: str, profile: AgentProfile | None, specs: list[dict]) -> list[dict]:
    if profile is not None:
        servers = {"context7"} if "mcp_docs" in profile.tools else set()
    else:
        servers = {server for server, matcher in _MCP_INTENT.items() if matcher.search(message)}
    return [spec for spec in specs if spec["server"] in servers]
