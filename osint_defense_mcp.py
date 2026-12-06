"""Small, read-only defensive evidence tools exposed through SuperAI's MCP bridge."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import urlencode, urlsplit

import httpx

from tools import WorkspaceError
from web_tools import _public_url, _resolve_public

SERVER_ID = "osint_defense"
EXTERNAL = frozenset({"dns_lookup", "rdap_domain"})
_BOOTSTRAP = "https://data.iana.org/rdap/dns.json"
_RESOLVER = "https://cloudflare-dns.com/dns-query"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_TYPES = frozenset({"A", "AAAA", "MX", "NS", "TXT", "CAA"})
_PRIVATE_TLDS = frozenset({"arpa", "example", "home", "internal", "invalid", "lan", "local", "localhost", "onion", "test"})
_PROFILE_HOSTS = frozenset({"github.com", "gitlab.com", "codeberg.org", "www.linkedin.com"})
_MAX_FILE = 12 * 1024 * 1024


def _schema(required, optional=()):
    return {"type": "object", "required": list(required), "additionalProperties": False,
            "properties": {key: {"type": "string", "minLength": 1, "maxLength": 300} for key in (*required, *optional)}}


TOOLS = {
    "domain_summary": ("Validate a public domain name and describe its labels locally.", _schema(("domain",))),
    "dns_lookup": ("Read one standard DNS record type for an explicitly requested public hostname.", _schema(("domain",), ("record_type",))),
    "rdap_domain": ("Read public registration dates and status for an explicitly requested domain.", _schema(("domain",))),
    "inspect_profile_link": ("Validate one explicitly supplied public profile URL locally.", _schema(("url",))),
    "inspect_exif": ("Read camera metadata and check for location metadata in a workspace image.", _schema(("path",))),
    "audit_workspace_code": ("Review a bounded set of workspace Python files for defensive code hygiene findings.", _schema((), ("path",))),
    "review_dependency_manifest": ("Review a workspace dependency manifest for unpinned requirements.", _schema(("path",))),
    "sha256_file": ("Calculate the SHA-256 of one bounded workspace file.", _schema(("path",))),
}


def public_domain(value: str) -> str:
    try:
        name = value.strip().removesuffix(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("Enter a valid public DNS domain.") from exc
    parts = name.split(".")
    if (len(name) > 253 or len(parts) < 2 or not all(_LABEL.fullmatch(part) for part in parts)
            or parts[-1] in _PRIVATE_TLDS or not any(char.isalpha() for char in parts[-1])):
        raise ValueError("Enter one public domain name, such as example.com.")
    return name


def normalize(tool, arguments):
    """Canonicalize requested fields before attaching any network approval."""
    if "domain" in arguments:
        arguments = {**arguments, "domain": public_domain(arguments["domain"])}
    if tool == "dns_lookup":
        kind = arguments.get("record_type", "A").upper()
        if kind not in _TYPES:
            raise ValueError("Use A, AAAA, MX, NS, TXT or CAA.")
        arguments = {**arguments, "record_type": kind}
    return arguments


def _public_json(address, accept="application/json"):
    target, host, port = _public_url(address)
    if target.scheme != "https" or port != 443:
        raise ValueError("The public evidence endpoint must use HTTPS.")
    addresses = _resolve_public(host, port)
    if not addresses:
        raise ValueError("The public evidence endpoint could not be resolved.")
    try:
        with (httpx.Client(timeout=httpx.Timeout(8, connect=4), follow_redirects=False, trust_env=False) as client,
              client.stream("GET", target.copy_with(host=str(addresses[0])),
                            headers={"Host": host, "Accept": accept, "Accept-Encoding": "identity"},
                            extensions={"sni_hostname": host}) as response):
            if response.status_code == 404:
                return {}
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=32 * 1024):
                data.extend(chunk)
                if len(data) > 1024 * 1024:
                    raise ValueError("The public evidence response exceeded its size limit.")
            output = json.loads(data)
    except (httpx.HTTPError, OSError, json.JSONDecodeError) as exc:
        raise ValueError("The public evidence endpoint did not return a usable response.") from exc
    return output if isinstance(output, dict) else {}


def _dns(domain, record_type):
    query = urlencode({"name": domain, "type": record_type})
    reply = _public_json(f"{_RESOLVER}?{query}", "application/dns-json")
    entries = reply.get("Answer", [])
    if not isinstance(entries, list):
        entries = []
    return {"domain": domain, "record_type": record_type, "status": reply.get("Status"),
            "answers": [{key: entry[key] for key in ("name", "type", "TTL", "data") if key in entry}
                        for entry in entries[:30] if isinstance(entry, dict)]}


def _rdap(domain):
    suffix = domain.rsplit(".", 1)[1]
    registry = _public_json(_BOOTSTRAP).get("services", [])
    for entry in registry if isinstance(registry, list) else []:
        if not (isinstance(entry, list) and len(entry) == 2 and all(isinstance(item, list) for item in entry)
                and suffix in entry[0]):
            continue
        for base in entry[1]:
            if isinstance(base, str) and base.startswith("https://"):
                reply = _public_json(base.rstrip("/") + "/domain/" + domain, "application/rdap+json")
                events = reply.get("events", [])
                return {"domain": domain, "found": bool(reply), "status": reply.get("status", []),
                        "events": [{key: row[key] for key in ("eventAction", "eventDate") if key in row}
                                   for row in events[:16] if isinstance(row, dict)] if isinstance(events, list) else []}
    raise ValueError("The IANA bootstrap registry has no supported HTTPS endpoint for this suffix.")


def _profile(url):
    target = urlsplit(url)
    if (target.scheme != "https" or target.hostname not in _PROFILE_HOSTS or target.port not in {None, 443}
            or target.username or target.password or target.query or target.fragment
            or not re.fullmatch(r"/(?:in/)?[A-Za-z0-9][A-Za-z0-9_.-]{0,70}/?", target.path)):
        raise ValueError("Provide an exact public HTTPS profile URL from a supported site.")
    return {"profile": f"https://{target.hostname}{target.path.rstrip('/')}", "check": "format only"}


def _file(workspace, path):
    with workspace._open_file(path) as (info, stream):
        if info.st_size > _MAX_FILE:
            raise ValueError("Choose a workspace file of at most 12 MiB.")
        data = stream.read(_MAX_FILE + 1)
    if len(data) > _MAX_FILE:
        raise ValueError("The workspace file exceeds the inspection limit.")
    return data


def _exif(data):
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 25_000_000:
                raise ValueError("The image exceeds the metadata inspection limit.")
            tags = image.getexif()
            values = {name: str(tags[number])[:150] for number, name in
                      ((271, "make"), (272, "model"), (274, "orientation"), (305, "software")) if number in tags}
            return {"width": image.width, "height": image.height, "format": image.format, "camera": values,
                    "contains_gps_metadata": 34853 in tags}
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Choose a supported workspace image.") from exc


def _findings(path, source):
    try:
        syntax = ast.parse(source, filename=path)
    except (SyntaxError, RecursionError):
        return [{"path": path, "rule": "parse", "guidance": "Resolve the syntax error to complete static review."}]
    warnings = []
    for node in ast.walk(syntax):
        if not isinstance(node, ast.Call):
            continue
        function = ast.unparse(node.func) if isinstance(node.func, (ast.Name, ast.Attribute)) else ""
        if function in {"eval", "exec"}:
            warning = "Replace dynamic code evaluation with a parser or explicitly allowed operations."
        elif function.startswith("subprocess.") and any(
            item.arg == "shell" and isinstance(item.value, ast.Constant) and item.value.value is True for item in node.keywords
        ):
            warning = "Pass fixed executable arguments with shell execution disabled."
        elif function in {"pickle.load", "pickle.loads"}:
            warning = "Use a data-only format for input whose provenance is unknown."
        else:
            continue
        warnings.append({"path": path, "line": node.lineno, "guidance": warning})
    return warnings


def _audit(workspace, path="."):
    if path == ".":
        files = [name for name in workspace.list() if PurePosixPath(name).suffix == ".py"][:20]
    else:
        if PurePosixPath(path).suffix != ".py":
            raise ValueError("Choose a workspace Python file or use the default workspace scope.")
        files = [path]
    findings, skipped = [], 0
    for name in files:
        try:
            source = workspace.read(name)
            if len(source) > 150_000:
                skipped += 1
                continue
            findings.extend(_findings(name, source))
        except WorkspaceError:
            if path != ".":
                raise
            skipped += 1
    return {"files_reviewed": len(files) - skipped, "files_skipped": skipped, "findings": findings[:40],
            "scope": "Static Python hygiene review"}


def _dependencies(workspace, path):
    name = PurePosixPath(path).name.casefold()
    source = workspace.read(path)
    if len(source) > 128_000:
        raise ValueError("Choose a dependency manifest of at most 128 KB.")
    if name == "package.json":
        data = json.loads(source)
        entries = data.get("dependencies", {})
        if not isinstance(entries, dict):
            raise ValueError("The manifest dependencies must be an object.")
        unpinned = [key[:100] for key, value in entries.items() if
                    not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", value)]
    elif name.startswith("requirements") and name.endswith(".txt"):
        unpinned = [line.split()[0][:100] for line in source.splitlines()
                    if line.strip() and not line.lstrip().startswith("#") and "==" not in line]
    else:
        raise ValueError("Choose a workspace package.json or requirements.txt file.")
    return {"path": path, "unpinned": unpinned[:40]}


def execute(workspace, tool, args):
    if tool == "domain_summary":
        domain = args["domain"]
        return {"domain": domain, "suffix": domain.split(".")[-1], "labels": domain.split(".")}
    if tool == "dns_lookup":
        return _dns(args["domain"], args["record_type"])
    if tool == "rdap_domain":
        return _rdap(args["domain"])
    if tool == "inspect_profile_link":
        return _profile(args["url"])
    if tool == "audit_workspace_code":
        return _audit(workspace, args.get("path", "."))
    path = args["path"]
    if tool == "review_dependency_manifest":
        return _dependencies(workspace, path)
    data = _file(workspace, path)
    if tool == "inspect_exif":
        return _exif(data)
    if tool == "sha256_file":
        return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    raise ValueError("This defensive tool is unavailable.")
