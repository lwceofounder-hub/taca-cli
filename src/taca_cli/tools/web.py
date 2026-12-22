"""Web tools: web_search (ddgs, with optional Tavily/Brave) and fetch_url."""

from __future__ import annotations

import html
import json
import os
import re
import urllib.parse
import urllib.request

from .base import ToolError, truncate

_UA = "taca-cli/0.1"
_MAX_BYTES = 200_000


def _http_json(url: str, api_key: str, payload: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 (https only)
        return json.loads(resp.read(_MAX_BYTES).decode("utf-8", "replace"))


def _tavily_search(query: str, max_results: int) -> dict | None:
    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        return None
    data = _http_json(
        "https://api.tavily.com/search",
        key,
        {"api_key": key, "query": query, "max_results": max_results},
    )
    return [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("content", "")}
        for r in data.get("results", [])
    ][:max_results] or None


def _brave_search(query: str, max_results: int) -> dict | None:
    key = os.environ.get("BRAVE_API_KEY")
    if not key:
        return None
    url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode(
        {"q": query, "count": max_results}
    )
    req = urllib.request.Request(url, headers={"X-Subscription-Token": key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
        data = json.loads(resp.read(_MAX_BYTES).decode("utf-8", "replace"))
    results = [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("description", "")}
        for r in data.get("web", {}).get("results", [])
    ][:max_results]
    return results or None


def web_search(workspace, query: str, max_results: int = 5) -> dict:
    """Search the web, preferring Tavily/Brave keys if present, then ddgs."""
    max_results = max(1, min(int(max_results or 5), 10))
    if not query.strip():
        raise ToolError("web_search: query must be a non-empty string.")
    provider = "tavily"
    try:
        results = _tavily_search(query, max_results)
        if not results:
            provider = "brave"
            results = _brave_search(query, max_results)
    except (OSError, ValueError, KeyError):
        results = None

    if not results:
        provider = "ddgs"
        try:
            from ddgs import DDGS

            raw = DDGS().text(query, max_results=max_results)
            results = [
                {
                    "title": r.get("title", ""),
                    "url": r.get("href", r.get("url", "")),
                    "snippet": r.get("body", r.get("snippet", "")),
                }
                for r in raw
            ]
        except ImportError as exc:
            raise ToolError(
                "web_search failed: no TAVILY_API_KEY/BRAVE_API_KEY set and the "
                f"'ddgs' package is unavailable ({exc})."
            ) from exc
        except Exception as exc:  # ddgs network errors
            raise ToolError(f"web_search failed ({provider}): {exc}") from exc

    if not results:
        raise ToolError(f"web_search returned no results for {query!r}.")
    return {"provider": provider, "query": query, "results": results}


_TAG_RX = re.compile(
    r"(?is)<(script|style)\b.*?</\1>|<!--.*?-->|<(br|/p|/div|/li|/h[1-6]|/tr)[^>]*>"
)


def fetch_url(workspace, url: str, max_results: int = 0) -> dict:
    """Fetch a URL over HTTP(S) and return text content with HTML stripped."""
    if not url.strip():
        raise ToolError("fetch_url: url must be a non-empty string.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ToolError(f"fetch_url supports only http/https, got: {parsed.scheme or '(none)'}")
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read(_MAX_BYTES + 1).decode("utf-8", "replace")
    except (OSError, ValueError) as exc:
        raise ToolError(f"fetch_url failed for {url}: {exc}") from exc
    content = raw
    if "html" in ctype or raw.lstrip()[:15].lower().startswith("<!doctype") or "<html" in raw[:1000].lower():
        content = _TAG_RX.sub("\n", raw)
        content = re.sub(r"<[^>]+>", "", content)
        lines = [ln.strip() for ln in html.unescape(content).splitlines()]
        content = "\n".join(ln for ln in lines if ln)
    return {
        "url": url,
        "status": status,
        "content_type": ctype,
        "truncated": len(raw) > _MAX_BYTES,
        "content": truncate(content.strip(), 30_000),
    }
