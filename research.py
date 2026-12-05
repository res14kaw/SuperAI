"""Bounded parallel public research using the existing search and URL reader."""

import asyncio
import re
from itertools import zip_longest
from urllib.parse import urlsplit

_QUERY_INSTRUCTIONS = frozenset(["about", "and", "compare", "docs", "documentation", "explain", "find", "from", "official", "please", "research", "show", "sources", "summarize", "the", "what", "with", "write"])


def _words(text):
    return set(re.findall(r"[^\W_]{3,}", text.casefold()))


def select_pages(result_sets, topics, limit=5):
    unique = []
    visited = set()
    for group in zip_longest(*(rows for rows in result_sets if isinstance(rows, list))):
        for result in group:
            if not result or not result.get("url"):
                continue
            url = urlsplit(result["url"])
            key = (url.hostname, url.path.rstrip("/"), url.query)
            if url.scheme not in {"http", "https"} or not url.hostname or key in visited:
                continue
            visited.add(key)
            unique.append(result)
    ranked = []
    hosts = set()
    for result in unique:
        host = urlsplit(result["url"]).hostname.removeprefix("www.")
        heading = _words(f'{result.get("title", "")} {result["url"]}')
        evidence = heading | _words(result.get("content", ""))
        # Prefer topic coverage, using source diversity to break ties.
        score = (len(topics & evidence), len(topics & heading), host not in hosts)
        ranked.append((score, result))
        hosts.add(host)
    ranked.sort(key=lambda entry: entry[0], reverse=True)
    return [result for _, result in ranked[:limit]]


def _research_excerpt(result, page, topics):
    if not isinstance(page, dict):
        return {**result, "snippet_only": True}
    content = page.get("content", "")
    excerpts = (content[start:start + 1050] for start in range(0, max(1, len(content) - 350), 700))
    focused = max(excerpts, key=lambda part: len(topics & _words(part)))
    snippet = result.get("content", "")[:350]
    if snippet and snippet not in focused:
        focused += "\nSearch excerpt: " + snippet
    return {**page, "content": focused}


async def research_events(query, search, read):
    clean = " ".join(query.split())[:345]
    if not clean:
        return
    topics = _words(clean) - _QUERY_INSTRUCTIONS
    queries = [clean, f"{clean} primary sources", f"{clean} evidence limitations"]
    yield "research", {"stage": "search", "status": "running", "summary": "Searching for public sources in parallel."}
    results = await asyncio.gather(*(asyncio.to_thread(search, term, 5) for term in queries), return_exceptions=True)
    candidates = select_pages(results, topics)
    if not candidates:
        yield "research", {"stage": "done", "status": "failed", "summary": "No public search results were available."}
        yield "research_result", []
        return
    yield "research", {"stage": "fetch", "status": "running", "summary": f"Reading {len(candidates)} public pages in parallel."}
    pages = await asyncio.gather(*(asyncio.to_thread(read, item["url"]) for item in candidates), return_exceptions=True)
    sources = [_research_excerpt(item, page, topics)
               for item, page in zip(candidates, pages, strict=True)]
    read_count = sum(not item.get("snippet_only") for item in sources)
    summary = f"Read {read_count} pages and collected {len(sources)} citation sources."
    yield "research", {"stage": "done", "status": "done", "summary": summary}
    yield "research_result", sources
