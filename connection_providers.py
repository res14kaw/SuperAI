"""Bounded, capability-specific protocols for SuperAI connections."""

import base64
import hashlib
import imaplib
import ipaddress
import json
import re
import smtplib
import socket
import ssl
import time as monotonic_time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from threading import Lock
from urllib.parse import quote

import httpx

from web_tools import _public_url, _resolve_public


class ConnectionError(ValueError):
    """A safe, user-facing connection or integration error."""


EMAIL_PRESETS = {
    "gmail": {"imap_host": "imap.gmail.com", "imap_port": 993, "smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_security": "starttls"},
    "outlook": {"imap_host": "outlook.office365.com", "imap_port": 993, "smtp_host": "smtp-mail.outlook.com", "smtp_port": 587, "smtp_security": "starttls"},
    "yahoo": {"imap_host": "imap.mail.yahoo.com", "imap_port": 993, "smtp_host": "smtp.mail.yahoo.com", "smtp_port": 465, "smtp_security": "tls"},
}
CLOUD_PRESETS = {
    "gemini": {"label": "Google AI Studio", "default_model": "gemini-3.5-flash-lite",
               "models": ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-4-hydrogen"),
               "website": "https://aistudio.google.com/docs/pricing", "key_url": "https://aistudio.google.com/apikey",
               "note": "Use an unbilled project. Google may use Free Tier requests to improve its products."},
    "openrouter": {"label": "OpenRouter", "default_model": "openrouter/free", "models": ("openrouter/free",),
                   "website": "https://openrouter.ai/collections/free-models",
                   "key_url": "https://openrouter.ai/settings/keys",
                   "note": "Routes only to OpenRouter's free-model pool."},
    "cerebras": {"label": "Cerebras Free Trial", "default_model": "gpt-oss-120b",
                 "models": ("gpt-oss-120b", "qwen-3.8-27b"),
                 "website": "https://inference-docs.cerebras.ai/support/rate-limits#faq",
                 "key_url": "https://cloud.cerebras.ai/", "key_label": "Get Free Trial Key",
                 "note": "Use the 30-day free trial only and do not buy credits. A verified payment method is required."},
    "groq": {"label": "Groq Cloud", "default_model": "openai/gpt-oss-120b",
             "models": ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"),
             "website": "https://console.groq.com/docs/rate-limits", "key_url": "https://console.groq.com/keys",
             "note": "Use a Groq Free-plan key with no billable usage."},
    "mistral": {"label": "Mistral AI", "default_model": "", "models": (), "free_api_available": False,
                 "website": "https://docs.mistral.ai/admin/billing-usage/usage-limits/",
                 "key_url": "https://docs.mistral.ai/admin/billing-usage", "key_label": "View API Plans",
                 "note": "Mistral Free mode does not include the inference API. Cloud routing is disabled."},
    "huggingface": {"label": "Hugging Face Free Credits", "default_model": "Qwen/Qwen3-235B-A22B-Instruct-2507",
                    "models": ("Qwen/Qwen3-235B-A22B-Instruct-2507", "openai/gpt-oss-20b"),
                    "website": "https://huggingface.co/docs/inference-providers/en/pricing",
                    "key_url": "https://huggingface.co/settings/tokens",
                    "note": "Use a free account without paid credits or custom provider billing."},
    "cloudflare": {"label": "Cloudflare Workers AI", "default_model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                   "models": ("@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/meta/llama-3.2-3b-instruct"),
                   "website": "https://developers.cloudflare.com/workers-ai/platform/pricing/",
                   "key_url": "https://dash.cloudflare.com/profile/api-tokens",
                   "note": "Use Workers Free. Workers Paid bills usage beyond the daily free allocation."},
    "custom": {"label": "Custom OpenAI-compatible", "default_model": "", "models": (), "website": "",
               "note": "Use a quota-only endpoint. SuperAI cannot verify the provider's billing plan."},
}
_CLOUD_BASES = {
    "groq": "https://api.groq.com/openai/v1", "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "cerebras": "https://api.cerebras.ai/v1", "mistral": "https://api.mistral.ai/v1",
    "huggingface": "https://router.huggingface.co/v1",
    "openrouter": "https://openrouter.ai/api/v1", "cloudflare": "https://api.cloudflare.com/client/v4/accounts",
}
_DEDICATED_CLOUD_HOSTS = frozenset({"api.groq.com", "generativelanguage.googleapis.com", "openrouter.ai", "api.cloudflare.com",
                                    "api.openai.com", "api.anthropic.com", "router.huggingface.co",
                                    "api.cerebras.ai", "api.mistral.ai"})
LIVE_CLOUD_PROVIDERS = frozenset({"groq", "gemini", "openrouter", "cerebras"})
MAIL_FIELDS = {"provider", "address", "password", "imap_host", "imap_port", "smtp_host", "smtp_port", "smtp_security"}
CLOUD_FIELDS = {"provider", "api_key", "model", "priority", "account_id", "endpoint", "free_plan_confirmed"}
CONFIG_FIELDS = {
    "email": MAIL_FIELDS, "github": {"token"}, "calendar": {"provider", "url", "path", "username", "password"},
    "discord": {"url"}, "slack": {"url"}, "telegram": {"token", "chat_id"},
    "custom": {"url", "method", "api_key", "auth_header", "auth_prefix"},
    "cloud": CLOUD_FIELDS, "youtube": {"token"},
}
SECRET_FIELDS = frozenset({"url", "password", "token", "api_key", "endpoint"})
_BAD_HEADER = re.compile(r"[\x00-\x1f\x7f]")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")
_BRANCH = re.compile(r"[A-Za-z0-9]+[A-Za-z0-9_./-]{0,119}\Z")
_MAX_RESPONSE = 2 * 1024 * 1024
_CALDAV = "urn:ietf:params:xml:ns:caldav"
_TLS = ssl.create_default_context()
_MODEL_ID = re.compile(r"[A-Za-z0-9@][A-Za-z0-9_./:@+-]{0,219}\Z")
_NON_CHAT_MODEL = re.compile(
    r"(?:^|[/._:-])(?:guard|safeguard|moderation|embedding|embeddings|rerank|whisper|tts|orpheus|toolcall|"
    r"audio|live|speech|transcribe|robotics|image)(?:$|[/._:-])",
    re.IGNORECASE,
)
_CATALOG_TTL = 15 * 60
_CATALOG_STALE = 24 * 60 * 60
_CATALOG_RETRY = 60
_CATALOG_LOCK = Lock()


@dataclass(frozen=True)
class CloudModelCatalog:
    """Free-eligible model IDs and the freshness of their provider evidence."""

    models: tuple[str, ...]
    source: str
    checked_at: str | None = None
    note: str = ""


@dataclass(frozen=True)
class _CatalogEntry:
    models: tuple[str, ...]
    checked_at: str
    checked: float


_CATALOGS: dict[str, _CatalogEntry] = {}
_CATALOG_FAILURES: dict[str, float] = {}


def checked_text(value, label, maximum, *, optional=False, multiline=False):
    if (not isinstance(value, str) or len(value) > maximum or (not optional and not value.strip())
            or ("\0" in value if multiline else _BAD_HEADER.search(value))):
        raise ConnectionError(f"Enter a valid {label} of at most {maximum} characters.")
    return value if multiline else value.strip()


def checked_number(value, label, minimum, maximum):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) < 8:
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConnectionError(f"Enter a {label} between {minimum} and {maximum}.")
    return value


def email_address(value):
    value = checked_text(value, "email address", 254)
    try:
        parsed = Address(addr_spec=value)
    except (ValueError, IndexError, UnicodeError) as exc:
        raise ConnectionError("Enter an email address without a display name.") from exc
    if not parsed.username or not parsed.domain or parsed.addr_spec != value or not value.isascii():
        raise ConnectionError("Enter an email address without a display name.")
    return value


def endpoint(value):
    value = checked_text(value, "HTTPS endpoint", 2048)
    try:
        target = httpx.URL(value)
        port = 443 if target.port is None else target.port
        if (re.search(r"[\x00-\x20\x7f\\]", value) or target.scheme != "https" or target.userinfo
                or target.fragment or not 0 < port < 65536):
            raise ValueError
        _, hostname, _ = _public_url(str(target.copy_with(port=None)))
    except (ValueError, httpx.InvalidURL) as exc:
        raise ConnectionError("Enter a public HTTPS URL without credentials or a fragment.") from exc
    return target, hostname, port


def email_hostname(value):
    value = checked_text(value, "mail server hostname", 253)
    if ":" in value:
        try:
            value = f"[{ipaddress.IPv6Address(value.strip('[]'))}]"
        except ValueError as exc:
            raise ConnectionError("Enter the mail server hostname separately from its port.") from exc
    target, hostname, _ = endpoint(f"https://{value}")
    if target.path != "/" or target.port is not None or target.query:
        raise ConnectionError("Enter the mail server hostname separately from its port.")
    return hostname


def validate_cloud_config(config, *, require_eligible=True):
    provider = config.get("provider", "")
    if not isinstance(provider, str) or provider not in CLOUD_PRESETS:
        raise ConnectionError("Choose an available cloud provider.")
    preset = CLOUD_PRESETS[provider]
    if preset.get("free_api_available") is False:
        raise ConnectionError(preset["note"])
    confirmed = config.get("free_plan_confirmed")
    if type(confirmed) is not bool or (require_eligible and not confirmed):
        raise ConnectionError("Confirm that this connection is configured for free-only usage.")
    key = checked_text(config.get("api_key", ""), "cloud API key", 6000)
    if not re.fullmatch(r"[!-~]{8,6000}", key):
        raise ConnectionError("Enter the cloud API key without spaces or line breaks.")
    model = checked_text(config.get("model") or preset["default_model"], "model identifier", 220)
    if not _MODEL_ID.fullmatch(model) or key in model:
        raise ConnectionError("Enter a valid cloud model identifier.")
    if provider != "custom" and model not in preset["models"] and (
        provider not in LIVE_CLOUD_PROVIDERS or (require_eligible and not _cached_model(provider, key, model))
    ):
        raise ConnectionError("Choose a free-tier preset or refresh the live model catalog before selecting this model.")
    result = {"provider": provider, "api_key": key, "model": model, "free_plan_confirmed": confirmed,
              "priority": checked_number(config.get("priority", 10), "priority", 1, 100)}
    if provider == "cloudflare":
        account = checked_text(config.get("account_id", ""), "Cloudflare account ID", 32)
        if not re.fullmatch(r"[0-9a-fA-F]{32}", account):
            raise ConnectionError("Enter the 32-character Cloudflare account ID.")
        result["account_id"] = account.lower()
    elif provider == "custom":
        target, host, _ = endpoint(config.get("endpoint", ""))
        if host in _DEDICATED_CLOUD_HOSTS:
            raise ConnectionError("Use the free-tier preset for a supported provider or enter your own quota-only endpoint.")
        if target.query:
            raise ConnectionError("Use the base HTTPS URL or chat-completions URL without query parameters.")
        root = str(target).rstrip("/")
        if root.endswith("/chat/completions"):
            root = root.removesuffix("/chat/completions")
        result["endpoint"] = root
    return result


def cloud_url(config, *, probe=False):
    provider = config["provider"]
    if provider == "cloudflare":
        base = f"{_CLOUD_BASES[provider]}/{config['account_id']}/ai"
        if probe:
            return f"{base}/models/search?search={quote(config['model'], safe='')}"
        return f"{base}/run/{quote(config['model'], safe='@/')}"
    if probe and provider == "gemini":
        return f"https://generativelanguage.googleapis.com/v1beta/models/{quote(config['model'], safe='')}"
    if probe and provider == "openrouter":
        return f"{_CLOUD_BASES[provider]}/key"
    base = config["endpoint"] if provider == "custom" else _CLOUD_BASES[provider]
    return f"{base}/models" if probe else f"{base}/chat/completions"


def cloud_headers(config, *, probe=False):
    if probe and config["provider"] == "gemini":
        return {"x-goog-api-key": config["api_key"], "Accept": "application/json"}
    return {"Authorization": f"Bearer {config['api_key']}",
            "Accept": "application/json" if probe else "text/event-stream, application/json"}


def _catalog_key(provider, key):
    return hashlib.sha256(f"{provider}\0{key}".encode()).hexdigest()


def _cached_model(provider, key, model):
    cache_key = _catalog_key(provider, key)
    now = monotonic_time.monotonic()
    with _CATALOG_LOCK:
        entry = _CATALOGS.get(cache_key)
        backoff = _CATALOG_FAILURES.get(cache_key, 0)
    return bool(entry and backoff <= now and now - entry.checked < _CATALOG_TTL and model in entry.models)


def _groq_free_models(page):
    """Read only the active Free Plan table on Groq's first-party limits page."""
    from bs4 import BeautifulSoup

    html = BeautifulSoup(page, "html.parser")
    for header in html.find_all("table"):
        buttons = header.select("thead button")
        free = next((button for button in buttons if button.get_text(" ", strip=True) == "Free Plan Limits"), None)
        if free is None:
            continue
        selected = free.get("aria-selected") == "true" or free.get("aria-pressed") == "true" or "happy" in (free.get("class") or [])
        columns = [item.get_text(" ", strip=True).upper() for item in header.select("thead tr:last-child th")]
        if not selected or not {"MODEL ID", "RPM", "TPM"}.issubset(columns):
            return None
        table = header if header.find("tbody") else header.find_next("table")
        if table is None:
            return None
        model_index, request_index, text_index = (columns.index(name) for name in ("MODEL ID", "RPM", "TPM"))
        models = set()
        found_rows = False
        for row in table.select("tbody tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
            if len(cells) != len(columns):
                continue
            model = cells[model_index]
            found_rows |= bool(_MODEL_ID.fullmatch(model))
            has_quota = all(re.fullmatch(r"[1-9][0-9,]*(?:\.[0-9]+)?[KMB]?", cells[index], re.IGNORECASE)
                            for index in (request_index, text_index))
            if has_quota and _MODEL_ID.fullmatch(model) and not _NON_CHAT_MODEL.search(model):
                models.add(model)
        return models if found_rows else None
    return None


def _gemini_free_models(document):
    """Require explicit free input and output pricing in a Standard model table."""
    found = set()
    recognized = False
    for section in re.split(r"(?m)^##\s+", document):
        tagged = re.search(r'^.*?\{\%\s*id="(gemini-[A-Za-z0-9.-]+)"', section)
        if tagged is None:
            continue
        model = tagged.group(1)
        standard = re.search(r'\{\%\s*tab title="Standard"\s*\%\}(.*?)\{\%\s*/tab\s*\%\}', section, re.DOTALL)
        if standard is None:
            continue
        table = standard.group(1)
        if not re.search(r"(?m)^\s*\* Free Tier\s*$", table):
            continue
        recognized = True
        input_free = re.search(r"(?im)^[ \t]*\* Input price[^\r\n]*\r?\n[ \t]*\* Free of charge[ \t]*$", table)
        output_free = re.search(r"(?im)^[ \t]*\* Output price[^\r\n]*\r?\n[ \t]*\* Free of charge[ \t]*$", table)
        preamble = section[:standard.start()]
        deprecated = re.search(r"(?i)\b(?:is\s+deprecated|has\s+been\s+deprecated|will\s+be\s+shut\s+down|automatically\s+route)\b", preamble)
        if input_free and output_free and not deprecated:
            found.add(model)
    return found if recognized else None


def _openrouter_free_model(row, model):
    if not model.endswith(":free") or _NON_CHAT_MODEL.search(model):
        return False
    pricing = row.get("pricing")
    architecture = row.get("architecture")
    if not isinstance(pricing, dict) or not {"prompt", "completion"}.issubset(pricing):
        return False
    if not isinstance(architecture, dict) or not all(isinstance(architecture.get(key), list) and "text" in architecture[key]
            for key in ("input_modalities", "output_modalities")):
        return False
    try:
        return all(Decimal(str(cost)).is_zero() for cost in pricing.values())
    except (InvalidOperation, ValueError):
        return False


def _read_free_documentation(provider):
    try:
        response = request_http("GET", CLOUD_PRESETS[provider]["website"], headers={
            "Accept": "text/html" if provider == "groq" else "text/markdown",
        })
        if provider == "groq":
            return _groq_free_models(response.body)
        return _gemini_free_models(response.body.decode("utf-8"))
    except (ConnectionError, UnicodeError):
        # Vendor documentation may change without warning. Do not infer new free models from catalog rows alone.
        return None


def _online_model_ids(config):
    provider = config["provider"]
    uri = ("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000" if provider == "gemini"
           else f"{_CLOUD_BASES[provider]}/models")
    data = request_http("GET", uri, headers=cloud_headers(config, probe=True)).json()
    key = "models" if provider == "gemini" else "data"
    rows = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ConnectionError("The cloud model catalog did not return usable model records.")
    verified = _read_free_documentation(provider) if provider in {"groq", "gemini"} else None
    presets = CLOUD_PRESETS[provider]["models"]
    free_ids = set(presets) if verified is None else verified
    available = {"openrouter/free"} if provider == "openrouter" else set()
    for row in rows:
        if not isinstance(row, dict) or row.get("active") is False:
            continue
        field = row.get("name") if provider == "gemini" else row.get("id")
        if not isinstance(field, str):
            continue
        model = field.removeprefix("models/") if provider == "gemini" else field
        if not _MODEL_ID.fullmatch(model) or config["api_key"] in model or _NON_CHAT_MODEL.search(model):
            continue
        if provider == "gemini":
            methods = row.get("supportedGenerationMethods")
            if not isinstance(methods, list) or "generateContent" not in methods:
                continue
        eligible = _openrouter_free_model(row, model) if provider == "openrouter" else model in free_ids
        if eligible:
            available.add(model)
    ranked = sorted(available, key=lambda model: (presets.index(model) if model in presets else len(presets), model))
    return tuple(ranked[:60])


def cloud_model_catalog(config, *, refresh=False, allow_network=True):
    """Discover public model metadata without sending a prompt or performing inference."""
    provider = config["provider"]
    presets = CLOUD_PRESETS[provider]["models"] or (config["model"],)
    if provider not in LIVE_CLOUD_PROVIDERS:
        return CloudModelCatalog(tuple(presets), "preset", note="This connection uses configured model IDs.")
    cache_key = _catalog_key(provider, config["api_key"])
    version = monotonic_time.monotonic()
    with _CATALOG_LOCK:
        cached = _CATALOGS.get(cache_key)
        rate_limited = _CATALOG_FAILURES.get(cache_key, 0) > version
    if cached is not None and version - cached.checked < _CATALOG_TTL and not refresh and not rate_limited:
        return CloudModelCatalog(cached.models, "cached", cached.checked_at)
    if allow_network and (refresh or not rate_limited):
        try:
            models = _online_model_ids(config)
        except ConnectionError:
            with _CATALOG_LOCK:
                if len(_CATALOG_FAILURES) >= 64:
                    _CATALOG_FAILURES.pop(next(iter(_CATALOG_FAILURES)))
                _CATALOG_FAILURES[cache_key] = monotonic_time.monotonic() + _CATALOG_RETRY
                cached = _CATALOGS.get(cache_key)
        else:
            now = monotonic_time.monotonic()
            entry = _CatalogEntry(models, datetime.now(UTC).isoformat(timespec="seconds"), now)
            with _CATALOG_LOCK:
                if len(_CATALOGS) >= 64:
                    _CATALOGS.pop(next(iter(_CATALOGS)))
                _CATALOGS[cache_key] = entry
                _CATALOG_FAILURES.pop(cache_key, None)
            note = "The saved key currently reports no verified free-tier models." if not models else ""
            return CloudModelCatalog(models, "live", entry.checked_at, note)
    if cached is not None and version - cached.checked < _CATALOG_STALE:
        return CloudModelCatalog(cached.models, "stale", cached.checked_at,
                                 "The live catalog is unavailable. Newly discovered IDs require a fresh verification.")
    return CloudModelCatalog(tuple(presets), "preset", note="Showing reviewed presets until the live catalog is available.")


def resolve_cloud_model(config, *, replacement_for=None):
    """Resolve a saved preference to a verified model without rewriting the connection."""
    provider = config["provider"]
    selected = config["model"]
    if CLOUD_PRESETS[provider].get("free_api_available") is False:
        return None
    if provider not in LIVE_CLOUD_PROVIDERS:
        return selected if replacement_for is None else None
    cached = cloud_model_catalog(config, allow_network=False)
    if replacement_for is not None:
        catalog = cloud_model_catalog(config, refresh=True)
    elif cached.source in {"live", "cached"} or selected in CLOUD_PRESETS[provider]["models"]:
        catalog = cached
    else:
        catalog = cloud_model_catalog(config)
    available = catalog.models
    if catalog.source in {"stale", "preset"}:
        presets = CLOUD_PRESETS[provider]["models"]
        available = tuple(model for model in available if model in presets)
        if not available:
            available = presets
    if replacement_for is None and selected in available:
        return selected
    return next((model for model in available if model != replacement_for), None)


def cloud_test(config):
    provider = config["provider"]
    response = request_http("GET", cloud_url(config, probe=True), headers=cloud_headers(config, probe=True),
                            allowed=(404, 405) if provider == "custom" else ())
    if response.status in {404, 405}:
        return "untested", "This endpoint does not offer a read-only models check. It has been saved without calling inference."
    data = response.json()
    if not isinstance(data, dict):
        raise ConnectionError("The cloud provider returned an unexpected validation response.")
    if provider == "gemini":
        accepted = data.get("name") == f"models/{config['model']}"
    elif provider == "openrouter":
        details = data.get("data")
        accepted = isinstance(details, dict) and bool(details) and not details.get("is_management_key")
    elif provider == "cloudflare":
        accepted = data.get("success") is True and isinstance(data.get("result"), list) and any(
            isinstance(model, dict) and config["model"] in (model.get("name"), model.get("id"))
            for model in data["result"]
        )
    else:
        models = data.get("data")
        accepted = isinstance(models, list) and any(isinstance(model, dict) and model.get("id") == config["model"] for model in models)
    if not accepted:
        raise ConnectionError("The API key or selected model could not be verified for this connection.")
    return "connected", "API key and read-only check verified. Free-tier usage depends on the provider account settings."


def validate_config(kind, config, *, require_eligible=True):
    if kind not in CONFIG_FIELDS or not isinstance(config, dict) or config.keys() - CONFIG_FIELDS[kind]:
        raise ConnectionError("The connection settings include an unsupported field.")
    if kind == "cloud":
        return validate_cloud_config(config, require_eligible=require_eligible)
    if kind == "youtube":
        token = checked_text(config.get("token", ""), "YouTube OAuth access token", 4096)
        if not re.fullmatch(r"ya29\.[A-Za-z0-9_.-]{20,4080}", token):
            raise ConnectionError("Enter a Google OAuth access token with the youtube.upload scope.")
        return {"token": token}
    if kind == "email":
        provider = config.get("provider", "gmail")
        if provider not in {*EMAIL_PRESETS, "custom"}:
            raise ConnectionError("Choose Gmail, Outlook, Yahoo, or custom mail settings.")
        if provider == "custom":
            security = config.get("smtp_security", "starttls")
            if security not in {"tls", "starttls"}:
                raise ConnectionError("Choose TLS or STARTTLS for SMTP.")
            servers = {
                "imap_host": email_hostname(config.get("imap_host", "")),
                "imap_port": checked_number(config.get("imap_port", 993), "IMAP port", 1, 65535),
                "smtp_host": email_hostname(config.get("smtp_host", "")),
                "smtp_port": checked_number(config.get("smtp_port", 587), "SMTP port", 1, 65535),
                "smtp_security": security,
            }
        else:
            servers = EMAIL_PRESETS[provider]
        credential = checked_text(config.get("password", ""), "OAuth access token" if provider == "outlook" else "mail app password", 6000)
        return {"provider": provider, "address": email_address(config.get("address", "")), "password": credential, **servers}
    if kind == "github":
        token = checked_text(config.get("token", ""), "GitHub personal access token", 512)
        if not re.fullmatch(r"[A-Za-z0-9_.-]{12,512}", token):
            raise ConnectionError("Enter a valid GitHub personal access token.")
        return {"token": token}
    if kind == "calendar":
        provider = config.get("provider", "local")
        if provider not in {"local", "ics", "google", "caldav"}:
            raise ConnectionError("Choose local reminders, an ICS file or URL, Google ICS, or CalDAV.")
        if provider == "local":
            return {"provider": provider}
        url = config.get("url", "")
        path = config.get("path", "")
        if provider == "ics" and path and not url:
            path = checked_text(path, "workspace ICS file path", 220)
            if not path.lower().endswith(".ics"):
                raise ConnectionError("Choose an .ics workspace file.")
            return {"provider": provider, "path": path}
        target, host, _ = endpoint(url)
        if provider == "google" and (host != "calendar.google.com" or not target.path.startswith("/calendar/ical/") or not target.path.endswith(".ics")):
            raise ConnectionError("Paste the Google Calendar iCal feed URL, rather than its calendar view URL.")
        result = {"provider": provider, "url": str(target)}
        if provider == "caldav":
            username = checked_text(config.get("username", ""), "CalDAV username", 254, optional=True)
            password = checked_text(config.get("password", ""), "CalDAV password", 3000, optional=True)
            if bool(username) != bool(password) or ":" in username:
                raise ConnectionError("Enter both CalDAV credentials or leave both blank for a public calendar.")
            result.update(username=username, password=password)
        return result
    if kind in {"discord", "slack"}:
        target, host, port = endpoint(config.get("url", ""))
        is_slack = host == "hooks.slack.com" and re.fullmatch(r"/services/[A-Za-z0-9/_-]{10,300}", target.path)
        is_discord = host in {"discord.com", "discordapp.com"} and re.fullmatch(r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9._-]{10,300}", target.path)
        if port != 443 or target.query or not (is_slack if kind == "slack" else is_discord):
            raise ConnectionError(f"Paste the original {kind.capitalize()} incoming webhook URL.")
        return {"url": str(target)}
    if kind == "telegram":
        token = checked_text(config.get("token", ""), "Telegram bot token", 256)
        chat_id = checked_text(str(config.get("chat_id", "")), "Telegram chat ID", 128)
        if not re.fullmatch(r"[0-9]{3,20}:[A-Za-z0-9_-]{12,200}", token) or not re.fullmatch(r"(?:-?[0-9]{1,20}|@[A-Za-z0-9_]{4,48})", chat_id):
            raise ConnectionError("Enter a Telegram bot token and numeric chat ID or public @username.")
        return {"token": token, "chat_id": chat_id}
    url = str(endpoint(config.get("url", ""))[0])
    method = checked_text(config.get("method", "GET"), "HTTP method", 6).upper()
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}:
        raise ConnectionError("Choose GET, HEAD, POST, PUT, PATCH, or DELETE.")
    api_key = checked_text(config.get("api_key", ""), "API key", 6000, optional=True)
    header = checked_text(config.get("auth_header", "Authorization"), "credential header name", 64)
    reserved = {"host", "connection", "content-length", "content-type", "transfer-encoding", "upgrade", "expect", "accept-encoding", "forwarded", "te", "trailer", "via"}
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", header) or header.lower() in reserved or header.lower().startswith(("proxy-", "sec-", "x-forwarded-")):
        raise ConnectionError("Choose a credential header such as Authorization or X-API-Key.")
    prefix = checked_text(config.get("auth_prefix", "Bearer"), "credential prefix", 30, optional=True)
    if not prefix.isascii() or not api_key.isascii():
        raise ConnectionError("API keys and credential prefixes must use ASCII characters.")
    return {"url": url, "method": method, "api_key": api_key, "auth_header": header, "auth_prefix": prefix}


@dataclass(frozen=True)
class ProviderResponse:
    status: int
    body: bytes

    def json(self):
        try:
            return json.loads(self.body)
        except (UnicodeError, ValueError) as exc:
            raise ConnectionError("The provider did not return valid JSON.") from exc


def request_http(method, value, *, headers=None, body=None, content=None, allowed=(), max_size=_MAX_RESPONSE):
    url, host, port = endpoint(value)
    try:
        addresses = _resolve_public(host, port)
    except ValueError as exc:
        raise ConnectionError("The destination is unavailable or does not resolve to a public address.") from exc
    host_header = f"[{host}]" if ":" in host else host
    if port != 443:
        host_header = f"{host_header}:{port}"
    outgoing = {"User-Agent": "SuperAI/1.0", "Accept-Encoding": "identity", **(headers or {}), "Host": host_header}
    timeout = httpx.Timeout(12.0, connect=4.0)
    deadline = monotonic_time.monotonic() + 22
    for address in addresses[:3]:
        dial_target = url.copy_with(host=str(address))
        try:
            with (
                httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False, http2=False) as client,
                client.stream(method, dial_target, headers=outgoing, json=body, content=content,
                              extensions={"sni_hostname": host}) as response,
            ):
                status = response.status_code
                if 300 <= status < 400:
                    raise ConnectionError("The integration endpoint redirected. Save its final HTTPS URL explicitly.")
                if not response.is_success and status not in allowed:
                    raise ConnectionError(f"The provider returned HTTP {status}.")
                if not response.is_success or method == "HEAD":
                    return ProviderResponse(status, b"")
                if response.headers.get("content-encoding", "identity").lower().strip() != "identity":
                    raise ConnectionError("The provider returned an unsupported compressed response.")
                data = bytearray()
                for chunk in response.iter_raw():
                    if monotonic_time.monotonic() > deadline:
                        raise ConnectionError("The provider response took too long to read.")
                    if len(data) + len(chunk) > max_size:
                        raise ConnectionError("The provider response exceeded the local size limit.")
                    data.extend(chunk)
                return ProviderResponse(status, bytes(data))
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue
        except (httpx.HTTPError, UnicodeError) as exc:
            raise ConnectionError("The provider did not respond to the request.") from exc
    raise ConnectionError("The HTTPS provider could not be reached securely.")


def _dial(host, port, timeout):
    addresses = _resolve_public(host, port)
    for address in addresses[:3]:
        try:
            return socket.create_connection((str(address), port), min(timeout, 4))
        except OSError:
            continue
    raise OSError("Could not connect to the configured mail provider")


class _PinnedIMAP(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        sock = _dial(self.host, self.port, timeout)
        try:
            sock.settimeout(timeout)
            return self.ssl_context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


class _PinnedSMTP(smtplib.SMTP):
    def _get_socket(self, host, port, timeout):
        sock = _dial(host, port, timeout)
        sock.settimeout(timeout)
        return sock


class _PinnedSMTPS(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        sock = _dial(host, port, timeout)
        try:
            sock.settimeout(timeout)
            return self.context.wrap_socket(sock, server_hostname=host)
        except Exception:
            sock.close()
            raise


def _xoauth(config):
    return f"user={config['address']}\x01auth=Bearer {config['password']}\x01\x01"


def _mail_error(config):
    if config["provider"] == "outlook":
        return ConnectionError("Microsoft rejected the mail connection. Outlook requires a valid OAuth access token and enabled IMAP access.")
    return ConnectionError("The mail connection failed. Check TLS settings and the provider's app password.")


@contextmanager
def _imap_session(config):
    try:
        with _PinnedIMAP(config["imap_host"], config["imap_port"], ssl_context=_TLS, timeout=12) as client:
            if config["provider"] == "outlook":
                client.authenticate("XOAUTH2", lambda prompt: _xoauth(config).encode("ascii") if not prompt else b"")
            else:
                client.login(config["address"], config["password"])
            yield client
    except (imaplib.IMAP4.error, OSError, ValueError, UnicodeError) as exc:
        if isinstance(exc, ConnectionError):
            raise
        raise _mail_error(config) from exc


@contextmanager
def _smtp_session(config):
    try:
        if config["smtp_security"] == "tls":
            transport = _PinnedSMTPS(config["smtp_host"], config["smtp_port"], context=_TLS, timeout=12)
        else:
            transport = _PinnedSMTP(config["smtp_host"], config["smtp_port"], timeout=12)
        with transport as client:
            if config["smtp_security"] == "starttls":
                client.starttls(context=_TLS)
            if config["provider"] == "outlook":
                client.ehlo_or_helo_if_needed()
                client.auth("XOAUTH2", lambda challenge=None: _xoauth(config) if challenge is None else "")
            else:
                client.login(config["address"], config["password"])
            try:
                yield client
            finally:
                try:
                    client.quit()
                except OSError:
                    client.close()
    except (smtplib.SMTPException, OSError, ValueError, UnicodeError) as exc:
        if isinstance(exc, ConnectionError):
            raise
        raise _mail_error(config) from exc


def _mail_read(config, args):
    messages = []
    with _imap_session(config) as client:
        if client.select("INBOX", readonly=True)[0] != "OK":
            raise ConnectionError("The provider could not open the inbox in read-only mode.")
        status, data = client.uid("SEARCH", "ALL")
        if status != "OK" or not data or not isinstance(data[0], bytes):
            raise ConnectionError("The inbox did not return message IDs.")
        for uid in reversed(data[0].split()[-args["limit"]:]):
            if not uid.isdigit():
                continue
            status, records = client.uid("FETCH", uid.decode("ascii"), "(BODY.PEEK[]<0.30000>)")
            if status != "OK" or not isinstance(records, list):
                continue
            raw = next((record[1] for record in records if isinstance(record, tuple) and isinstance(record[1], bytes)), b"")
            message = BytesParser(policy=policy.default).parsebytes(raw)
            part = message.get_body(preferencelist=("plain", "html"))
            body = ""
            if part is not None:
                payload = part.get_payload(decode=True)
                decoded = payload if isinstance(payload, bytes) else b""
                try:
                    body = decoded.decode(part.get_content_charset() or "utf-8", errors="replace")
                except LookupError:
                    body = decoded.decode("utf-8", errors="replace")
                if part.get_content_type() == "text/html":
                    from bs4 import BeautifulSoup

                    body = BeautifulSoup(body, "html.parser").get_text(" ", strip=True)
            messages.append({"from": str(message.get("From", ""))[:300], "subject": str(message.get("Subject", ""))[:300],
                             "date": str(message.get("Date", ""))[:100], "text": body[:1400]})
    return {"messages": messages}


def _mail_send(config, args):
    message = EmailMessage()
    message["From"] = config["address"]
    message["To"] = ", ".join(args["to"])
    message["Subject"] = args["subject"]
    message.set_content(args["text"], charset="utf-8")
    with _smtp_session(config) as client:
        try:
            refused = client.send_message(message, from_addr=config["address"], to_addrs=args["to"])
        except (smtplib.SMTPServerDisconnected, TimeoutError) as exc:
            raise ConnectionError("The mail server did not confirm this send. Check the account before sending it again.") from exc
    return {"status": "partially_accepted" if refused else "accepted", "recipient_count": len(args["to"]) - len(refused)}


def github_repo(value):
    value = checked_text(value, "repository as owner/name", 140)
    if not _REPO.fullmatch(value) or value.split("/")[1] in {".", ".."}:
        raise ConnectionError("Enter a GitHub repository as owner/name.")
    return value


def github_branch(value):
    value = checked_text(value, "Git branch", 120)
    if (not _BRANCH.fullmatch(value) or ".." in value or "//" in value or value.endswith((".", "/"))
            or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))):
        raise ConnectionError("Enter a valid Git branch name.")
    return value


def _github(config, method, path, data=None, allowed=()):
    return request_http(method, f"https://api.github.com{path}", body=data, allowed=allowed, headers={
        "Authorization": f"Bearer {config['token']}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })


def _github_list(config, args):
    items = _github(config, "GET", f"/user/repos?sort=updated&per_page={args['limit']}").json()
    if not isinstance(items, list):
        raise ConnectionError("GitHub returned an unexpected repository list.")
    return {"repositories": [{key: item.get(key) for key in ("full_name", "private", "description", "default_branch", "html_url")}
                             for item in items[:args["limit"]] if isinstance(item, dict)]}


def _github_issues(config, args):
    items = _github(config, "GET", f"/repos/{args['repo']}/issues?per_page={args['limit']}&state={args['state']}").json()
    if not isinstance(items, list):
        raise ConnectionError("GitHub returned an unexpected issue list.")
    return {"issues": [{"number": item.get("number"), "title": str(item.get("title") or "")[:300],
                        "state": item.get("state"), "url": item.get("html_url"), "text": str(item.get("body") or "")[:1200]}
                       for item in items[:args["limit"]] if isinstance(item, dict) and "pull_request" not in item]}


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ConnectionError("GitHub returned an invalid commit or tree identifier.")
    return value


def _github_push(config, args):
    root = f"/repos/{args['repo']}"
    branch, base = (quote(args[key], safe="/") for key in ("branch", "base"))
    if _github(config, "GET", f"{root}/git/ref/heads/{branch}", allowed=(404,)).status != 404:
        raise ConnectionError("That branch already exists. Choose a new branch for this approved push.")
    try:
        base_sha = _sha(_github(config, "GET", f"{root}/git/ref/heads/{base}").json()["object"]["sha"])
        tree_sha = _sha(_github(config, "GET", f"{root}/git/commits/{base_sha}").json()["tree"]["sha"])
        tree = [{"path": item["path"], "mode": "100644", "type": "blob", "content": item["content"]} for item in args["files"]]
        created_tree = _sha(_github(config, "POST", f"{root}/git/trees", {"base_tree": tree_sha, "tree": tree}).json()["sha"])
        commit = _sha(_github(config, "POST", f"{root}/git/commits", {"message": args["commit_message"],
                       "tree": created_tree, "parents": [base_sha]}).json()["sha"])
        _github(config, "POST", f"{root}/git/refs", {"ref": f"refs/heads/{args['branch']}", "sha": commit})
    except (KeyError, TypeError) as exc:
        raise ConnectionError("GitHub returned an unexpected response while preparing the commit.") from exc
    try:
        pull = _github(config, "POST", f"{root}/pulls", {"title": args["title"], "body": args["text"],
                       "head": args["branch"], "base": args["base"]}).json()
        return {"status": "opened", "branch": args["branch"], "commit": commit,
                "number": pull.get("number"), "url": pull.get("html_url")}
    except (ConnectionError, AttributeError):
        return {"status": "branch_pushed", "branch": args["branch"], "commit": commit,
                "message": "GitHub accepted the branch and did not return an opened pull request. Check the repository before retrying."}


def parse_datetime(value, label):
    try:
        result = datetime.fromisoformat(checked_text(value, label, 45))
    except ValueError as exc:
        raise ConnectionError(f"Enter {label} in ISO 8601 with a timezone, for example 2027-01-02T09:00:00+08:00.") from exc
    if result.tzinfo is None or not 1900 <= result.year <= 2100:
        raise ConnectionError(f"Enter {label} in ISO 8601 with a timezone.")
    return result.astimezone(UTC)


def calendar_window(args):
    start = parse_datetime(args["start"], "start date") if args.get("start") else datetime.now(UTC)
    end = parse_datetime(args["end"], "end date") if args.get("end") else start + timedelta(days=30)
    if not start < end <= start + timedelta(days=366):
        raise ConnectionError("Choose a calendar range of up to 366 days, with its end after its start.")
    return start, end


def _calendar_data(config, workspace, start, end):
    provider = config["provider"]
    if config.get("path"):
        if workspace is None:
            raise ConnectionError("The local workspace is unavailable.")
        try:
            return [workspace.read(config["path"]).encode("utf-8")]
        except (ValueError, OSError) as exc:
            raise ConnectionError("The ICS file could not be opened in the workspace.") from exc
    if provider != "caldav":
        return [request_http("GET", config["url"], headers={"Accept": "text/calendar, application/octet-stream"}).body]
    from defusedxml import ElementTree

    headers = {"Depth": "1", "Content-Type": "application/xml; charset=utf-8", "Accept": "application/xml"}
    if config.get("username"):
        encoded = base64.b64encode(f"{config['username']}:{config['password']}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {encoded}"
    start_value, end_value = (value.strftime("%Y%m%dT%H%M%SZ") for value in (start, end))
    report = (f'<c:calendar-query xmlns:d="DAV:" xmlns:c="{_CALDAV}"><d:prop><c:calendar-data/></d:prop>'
              '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
              f'<c:time-range start="{start_value}" end="{end_value}"/>'
              '</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>').encode()
    payload = request_http("REPORT", config["url"], headers=headers, content=report).body
    try:
        root = ElementTree.fromstring(payload, forbid_dtd=True)
    except (ElementTree.ParseError, ValueError) as exc:
        raise ConnectionError("The CalDAV server did not return a valid calendar response.") from exc
    if root.tag != "{DAV:}multistatus":
        raise ConnectionError("Use the HTTPS URL of the CalDAV calendar collection.")
    return [item.text.encode("utf-8") for item in root.iter(f"{{{_CALDAV}}}calendar-data") if item.text][:1000]


def _ical_date(value):
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return None


def calendar_events(config, args, workspace):
    import recurring_ical_events
    from icalendar import Calendar

    start, end = calendar_window(args)
    items = []
    try:
        for payload in _calendar_data(config, workspace, start, end):
            calendar = Calendar.from_ical(payload)
            if len(calendar.walk("VEVENT")) > 2500:
                raise ConnectionError("The calendar exceeds the local event limit.")
            events = recurring_ical_events.of(calendar, skip_bad_series=True).paginate(args["limit"], earliest_end=start, latest_start=end)
            for event in next(iter(events), []):
                event_start = event.decoded("DTSTART", None)
                event_end = event.decoded("DTEND", None)
                items.append({"title": str(event.get("SUMMARY", "Calendar event"))[:300], "start": _ical_date(event_start),
                              "end": _ical_date(event_end), "location": str(event.get("LOCATION", ""))[:300],
                              "text": str(event.get("DESCRIPTION", ""))[:700]})
    except (UnicodeError, ValueError, TypeError, KeyError, IndexError) as exc:
        if isinstance(exc, ConnectionError):
            raise
        raise ConnectionError("The calendar did not return readable iCalendar events.") from exc
    items.sort(key=lambda item: item["start"] or "")
    return {"events": items[:args["limit"]]}


def _telegram(config, action, args=None):
    method = "POST" if args is not None else "GET"
    response = request_http(method, f"https://api.telegram.org/bot{config['token']}/{action}", body=args).json()
    if not isinstance(response, dict) or not response.get("ok"):
        raise ConnectionError("Telegram did not accept the bot request.")


def _notify(kind, config, args):
    if kind == "telegram":
        _telegram(config, "sendMessage", {"chat_id": config["chat_id"], "text": args["text"],
                                         "link_preview_options": {"is_disabled": True}})
    else:
        data = {"content": args["text"], "allowed_mentions": {"parse": []}} if kind == "discord" else {"text": args["text"], "mrkdwn": False, "unfurl_links": False, "unfurl_media": False}
        request_http("POST", config["url"], body=data)
    return {"status": "delivered"}


def _custom_headers(config):
    if not config["api_key"]:
        return {}
    prefix = config["auth_prefix"]
    value = f"{prefix} {config['api_key']}" if prefix else config["api_key"]
    return {config["auth_header"]: value}


def _custom(config, args):
    response = request_http(config["method"], config["url"], headers=_custom_headers(config), body=args.get("body"), max_size=120_000)
    return {"status": response.status, "text": response.body.decode("utf-8", errors="replace")[:6000]}


def test_provider(kind, config, workspace):
    if kind == "cloud":
        return cloud_test(config)
    if kind == "youtube":
        return "untested", "OAuth token saved. YouTube verifies its upload scope when you approve the first private upload."
    if kind == "email":
        with _imap_session(config) as reader:
            if reader.noop()[0] != "OK":
                raise ConnectionError("The mail provider rejected the inbox validation.")
        with _smtp_session(config) as sender:
            if sender.noop()[0] != 250:
                raise ConnectionError("The mail provider rejected the SMTP validation.")
    elif kind == "github":
        identity = _github(config, "GET", "/user").json()
        if not isinstance(identity, dict) or not identity.get("login"):
            raise ConnectionError("GitHub did not return a signed-in account.")
    elif kind == "calendar" and config["provider"] != "local":
        calendar_events(config, {"limit": 1}, workspace)
    elif kind == "discord":
        request_http("GET", config["url"])
    elif kind == "slack":
        return "untested", "Slack verifies incoming webhooks when you approve a notification. Your webhook URL was saved."
    elif kind == "telegram":
        _telegram(config, "getMe")
    elif kind == "custom":
        method = config["method"] if config["method"] in {"GET", "HEAD"} else "HEAD"
        response = request_http(method, config["url"], headers=_custom_headers(config), allowed=(405,), max_size=120_000)
        if response.status == 405 and config["method"] not in {"GET", "HEAD"}:
            return "untested", "The endpoint does not support read-only validation. Approve its first request to verify it."
        if response.status == 405:
            raise ConnectionError("The endpoint does not support the configured HTTP method.")
    return "connected", "Connection verified."


def execute_provider(kind, action, config, args, workspace):
    if action == "notify":
        return _notify(kind, config, args)
    if action == "list_events":
        return calendar_events(config, args, workspace)
    function = {"read_email": _mail_read, "send_email": _mail_send, "list_repos": _github_list,
                "read_issues": _github_issues, "push_pr": _github_push, "call": _custom}[action]
    return function(config, args)
