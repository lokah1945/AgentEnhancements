#!/usr/bin/env python3
"""google-news-mcp — AgentEnhancements in-house MCP server.

RSS fallback for NewsAPI outages, feeding the last-30-days skill
(plugin-catalog/mcp-servers.json → google-news-mcp, P2, news).
No API key required. Private 10-minute response cache under AGENT_MEMORY_ROOT.
"""
from __future__ import annotations

import hashlib
import http.client
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

from mcp.server.fastmcp import FastMCP

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from project_paths import memory_root

VERSION = "1.0.0"
BASE = "https://news.google.com/rss"
# lang key -> (hl, gl, ceid) of the canonical Google News edition. A
# mismatched hl/gl/ceid triple is redirected to the English US feed.
LANGS = {
    "en": ("en-US", "US", "US:en"),
    "id": ("id", "ID", "ID:id"),
    "jp": ("ja", "JP", "JP:ja"),
    "kr": ("ko", "KR", "KR:ko"),
    "de": ("de", "DE", "DE:de"),
    "fr": ("fr", "FR", "FR:fr"),
    "es": ("es-419", "US", "US:es-419"),
    "pt": ("pt-BR", "BR", "BR:pt-419"),
    "zh": ("zh-CN", "CN", "CN:zh-Hans"),
}
CACHE_DIR = memory_root() / "mcp" / "news-cache"
CACHE_TTL = 600
TIMEOUT = 30
MAX_LIMIT = 50

mcp = FastMCP("google-news-mcp")

TOOLS: dict[str, Callable] = {}


def _tool(fn):
    TOOLS[fn.__name__] = fn
    return mcp.tool()(fn)


def _cache_get(key: str) -> str | None:
    path = CACHE_DIR / f"{key}.xml"
    try:
        if (not path.is_symlink() and path.is_file()
                and time.time() - path.stat().st_mtime < CACHE_TTL):
            return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        pass  # the cache is optional: any read problem is a miss
    return None


def _prune_cache() -> None:
    """Drop expired entries so the cache cannot grow without bound."""
    now = time.time()
    for old in CACHE_DIR.glob("*.xml"):
        try:
            if now - old.stat().st_mtime >= CACHE_TTL:
                old.unlink()
        except OSError:
            pass


def _cache_put(key: str, body: str) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    CACHE_DIR.chmod(0o700)
    _prune_cache()
    descriptor, temporary = tempfile.mkstemp(dir=CACHE_DIR, prefix=".response-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(body)
        os.replace(temporary, CACHE_DIR / f"{key}.xml")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _usable(body: str) -> bool:
    """True for a well-formed RSS document that holds at least one item."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return False
    return root.tag == "rss" and root.find(".//item") is not None


def _fetch(url: str) -> str | dict:
    key = hashlib.sha256(url.encode()).hexdigest()[:24]
    cached = _cache_get(key)
    if cached is not None:
        return cached
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "AgentEnhancements-google-news-mcp/1.0"})
        with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return {"error": f"Google News RSS returned HTTP {exc.code}",
                "hint": "retry shortly or fall back to newsapi-mcp"}
    except urllib.error.URLError as exc:
        return {"error": f"cannot reach Google News RSS: {exc.reason}",
                "hint": "check network connectivity"}
    except (TimeoutError, OSError, http.client.HTTPException) as exc:
        # Read timeouts, connection resets and truncated/malformed responses
        # escape the URLError branch; keep the tool's normal error shape.
        return {"error": f"Google News RSS request failed: {type(exc).__name__}: {exc}",
                "hint": "retry shortly or fall back to newsapi-mcp"}
    if _usable(body):
        # Only cache a feed that parses and has content: a consent/rate-limit
        # page or an empty feed must not stick for the whole TTL.
        try:
            _cache_put(key, body)
        except OSError:
            pass  # the cache is optional; the fetch itself succeeded
    return body


def _parse_items(body: str, limit: int) -> list[dict]:
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        source = item.find("source")
        items.append({
            "title": title,
            "link": link,
            "published": pub,
            "source": source.text.strip() if source is not None and source.text else "",
        })
        if len(items) >= limit:
            break
    return items


@_tool
def health() -> dict:
    """Liveness probe + supported languages + cache stats."""
    entries = list(CACHE_DIR.glob("*.xml")) if CACHE_DIR.is_dir() else []
    return {
        "status": "ok",
        "server": "google-news-mcp",
        "version": VERSION,
        "base": BASE,
        "auth_required": False,
        "languages": sorted(LANGS),
        "cache_dir": str(CACHE_DIR),
        "cache_entries": len(entries),
    }


@_tool
def top(topic: str | None = None, lang: str = "en", limit: int = 10) -> dict:
    """Top headlines, optionally filtered by topic / search term.

    Args:
        topic: optional search topic (e.g. 'AI agents'); omit for the
            language's front-page headlines.
        lang: one of en, id, jp, kr, de, fr, es, pt, zh.
        limit: 1..50 (default 10).
    """
    lang_key = lang.lower()
    if lang_key not in LANGS:
        return {"error": f"unsupported lang {lang!r}",
                "hint": f"choose one of {sorted(LANGS)}"}
    limit = min(max(limit, 1), MAX_LIMIT)
    hl, gl, ceid = LANGS[lang_key]
    edition = f"hl={hl}&gl={gl}&ceid={ceid}"
    if topic and topic.strip():
        url = f"{BASE}/search?q={urllib.parse.quote(topic.strip())}&{edition}"
    else:
        url = f"{BASE}?{edition}"
    body = _fetch(url)
    if isinstance(body, dict):
        return body
    items = _parse_items(body, limit)
    if not items:
        return {"error": "RSS returned no parseable items",
                "hint": "the feed may have changed; verify in a browser"}
    return {
        "lang": lang_key,
        "topic": topic or None,
        "count": len(items),
        "items": items,
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
