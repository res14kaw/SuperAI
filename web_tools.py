"""Explicit public web requests for the loopback-only SuperAI application."""

import ipaddress
import re
import socket
import time
from xml.etree.ElementTree import ParseError

import httpx
from ddgs import DDGS
from ddgs.exceptions import DDGSException
from defusedxml import ElementTree

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_CONTENT_CHARS = 12_000
_MAX_REDIRECTS = 4
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_SPECIAL_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".home.arpa", ".invalid", ".test", ".onion")
_TRANSITION_NETWORKS = tuple(ipaddress.ip_network(network) for network in (
    "64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16",
))
_DISALLOWED_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_PUBLIC_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_PLAIN_TYPES = frozenset({"text/plain", "text/markdown", "text/csv", "application/json"})
_RSS_TYPES = frozenset({"application/rss+xml", "application/xml", "text/xml"})


def _url_value(value):
    if not value or len(value) > 2048 or _DISALLOWED_URL_CHARS.search(value):
        raise ValueError("Enter a valid public HTTP or HTTPS URL.")


def _is_public(address):
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        return (address.scope_id is None and address.ipv4_mapped is None
                and not any(address in network for network in _TRANSITION_NETWORKS))
    return True


def _public_url(value):
    _url_value(value)
    try:
        url = httpx.URL(value).copy_with(fragment=None)
    except httpx.InvalidURL as exc:
        raise ValueError("Enter a valid public HTTP or HTTPS URL.") from exc
    if url.scheme not in {"http", "https"} or not url.raw_host or url.userinfo:
        raise ValueError("Use a public HTTP or HTTPS URL without embedded credentials.")
    default_port = 443 if url.scheme == "https" else 80
    if url.port is not None and url.port != default_port:
        raise ValueError("The web reader uses standard HTTP and HTTPS ports.")
    hostname = url.raw_host.decode("ascii").rstrip(".")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        if len(hostname) > 253 or hostname.endswith(_SPECIAL_SUFFIXES) or not _PUBLIC_DOMAIN.fullmatch(hostname):
            raise ValueError("Only public internet hostnames are allowed.") from None
    else:
        if not _is_public(address):
            raise ValueError("Private and special-use addresses are blocked.")
    return url, hostname, default_port


def _resolve_public(hostname, port):
    try:
        return [ipaddress.ip_address(hostname)]
    except ValueError:
        pass
    try:
        # The terminal dot prevents a local DNS suffix from expanding the hostname.
        records = socket.getaddrinfo(hostname + ".", port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError("The public hostname could not be resolved.") from exc
    addresses = list(dict.fromkeys(ipaddress.ip_address(record[4][0]) for record in records))
    if not addresses or any(not _is_public(address) for address in addresses):
        raise ValueError("The hostname resolved to a private or special-use address.")
    # IPv4 first, with IPv6 available for IPv6-only public sites.
    return sorted(addresses, key=lambda address: address.version)


def search_web(query, limit=5):
    query = query.strip()
    if not query or len(query) > 400:
        raise ValueError("Enter a web search query of 1–400 characters.")
    limit = min(10, max(1, limit))
    try:
        search = DDGS(timeout=5)
        for backend in ("duckduckgo", "yahoo"):
            try:
                sources = _search_sources(search.text(query, max_results=limit, backend=backend))
            except DDGSException:
                continue
            if sources:
                return sources[:limit]
    except (ImportError, OSError):
        # Windows Application Control can block the optional DDGS native client.
        pass
    try:
        # Bing's public RSS format provides direct links when DuckDuckGo is unavailable.
        feed = ElementTree.fromstring(_bing_rss(query), forbid_dtd=True)
        sources = _search_sources({"href": item.findtext("link"), "title": item.findtext("title"),
                                   "body": item.findtext("description")} for item in feed.findall("./channel/item"))
        if sources:
            return sources[:limit]
    except (ParseError, httpx.HTTPError, ValueError):
        pass
    raise ValueError("The public search engines returned no results or are temporarily unavailable.")


def _search_sources(results):
    sources = []
    for result in results:
        try:
            url, hostname, _ = _public_url(result.get("href") or "")
        except ValueError:
            continue
        sources.append({
            "title": (result.get("title") or hostname)[:300],
            "url": str(url),
            "content": (result.get("body") or "")[:1200],
        })
    return sources


def _bing_rss(query):
    timeout = httpx.Timeout(14, connect=8)
    with (
        httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as client,
        client.stream("GET", "https://www.bing.com/search", params={"q": query, "format": "rss"},
                      headers={"Accept-Encoding": "identity"}) as response,
    ):
        response.raise_for_status()
        body, _, _ = _read_body(response, time.monotonic() + 15, _RSS_TYPES)
        return body


def _read_body(response, deadline, readable_types):
    content_type, _, _ = response.headers.get("content-type", "").partition(";")
    content_type = content_type.strip().lower()
    if content_type not in readable_types:
        raise ValueError("This URL does not serve readable web text.")
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise ValueError("The site returned a compressed response instead of plain web text.")
    length = response.headers.get("content-length", "")
    if length.isascii() and length.isdigit() and (len(length) > 10 or int(length) > _MAX_RESPONSE_BYTES):
        raise ValueError("The webpage exceeds the 2 MB reader limit.")
    body = bytearray()
    for chunk in response.iter_raw():
        if time.monotonic() > deadline:
            raise ValueError("The webpage took too long to read.")
        if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise ValueError("The webpage exceeds the 2 MB reader limit.")
        body.extend(chunk)
    return bytes(body), content_type, response.charset_encoding


def _request(url, hostname, port, deadline):
    addresses = _resolve_public(hostname, port)
    headers = {
        "Host": f"[{hostname}]" if ":" in hostname else hostname,
        "Accept": "text/html, application/xhtml+xml, text/plain, text/markdown, application/json",
        "Accept-Encoding": "identity",
        "User-Agent": "SuperAI/1.0 (local webpage reader)",
    }
    # Connect to the exact validated IP. Host and TLS name still identify the public site.
    # A fresh client per hop prevents pooled connections or cookies crossing site boundaries.
    last_error = None
    for address in addresses[:4]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("The webpage took too long to read.")
        dial_url = url.copy_with(host=str(address))
        timeout = httpx.Timeout(min(10.0, remaining), connect=min(5.0, remaining))
        try:
            with (
                httpx.Client(trust_env=False, follow_redirects=False, http2=False, timeout=timeout) as client,
                client.stream("GET", dial_url, headers=headers, extensions={"sni_hostname": hostname}) as response,
            ):
                if response.status_code in _REDIRECTS:
                    location = response.headers.get("location", "")
                    _url_value(location)
                    try:
                        return str(url.join(location)), None
                    except httpx.InvalidURL as exc:
                        raise ValueError("The website returned an invalid redirect URL.") from exc
                if not response.is_success:
                    raise ValueError(f"The website returned HTTP {response.status_code}.")
                return None, _read_body(response, deadline, _HTML_TYPES | _PLAIN_TYPES)
        except (httpx.NetworkError, httpx.TimeoutException) as exc:
            last_error = exc
        except httpx.HTTPError as exc:
            raise ValueError("The public webpage could not be read.") from exc
    raise ValueError("The public website could not be reached securely.") from last_error


def _extract_text(payload, url, hostname):
    body, content_type, encoding = payload
    title = hostname
    if content_type in _HTML_TYPES:
        from bs4 import BeautifulSoup

        page = BeautifulSoup(body, "html.parser", from_encoding=encoding)
        if page.title:
            title = page.title.get_text(" ", strip=True) or title
        for element in page(["script", "style", "noscript", "template", "iframe", "svg", "header", "footer", "nav"]):
            element.decompose()
        document = page.find("main") or page.find("article") or page.body or page
        content = " ".join(document.stripped_strings)
    else:
        content = body.decode(encoding or "utf-8", errors="replace").strip()
    if not content:
        raise ValueError("The webpage contains no readable text.")
    return {"title": title[:300], "url": str(url), "content": content[:_MAX_CONTENT_CHARS]}


def read_url(value):
    value = value.strip()
    deadline = time.monotonic() + 30
    for _ in range(_MAX_REDIRECTS + 1):
        url, hostname, port = _public_url(value)
        location, payload = _request(url, hostname, port, deadline)
        if location is None:
            return _extract_text(payload, url, hostname)
        value = location
    raise ValueError("The webpage redirected too many times.")
