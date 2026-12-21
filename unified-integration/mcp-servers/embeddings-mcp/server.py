#!/usr/bin/env python3
"""embeddings-mcp — AgentEnhancements in-house MCP server.

Uniform embedding service for every skill that needs vectors (graphify,
understand-anything, agent-reach per plugin-catalog/mcp-servers.json).

Backends:
- "openai": text-embedding-3-small via the OpenAI REST API (needs
  OPENAI_API_KEY). Called with stdlib urllib; no SDK dependency.
- "local": deterministic hashed bag-of-words embedder (256-dim,
  L2-normalized). Zero deps, offline, stable across runs - good for
  tests, clustering, and cosine workflows that do not need semantic nuance.

House pattern: anthropic-skills/skills/mcp-builder - schema'd tools,
deterministic outputs, actionable errors, health probe, no secret logging.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from api_config import cloud_available, read_config, safe_service_url, value

VERSION = "1.0.0"
LOCAL_DIM = 256
OPENAI_URL = "https://api.openai.com/v1/embeddings"
OPENAI_MODEL = "text-embedding-3-small"
OPENAI_TIMEOUT = 30

mcp = FastMCP("embeddings-mcp")

TOOLS: dict[str, Callable] = {}


def _tool(fn):
    """Register in FastMCP and in the module-level TOOLS registry (tests)."""
    TOOLS[fn.__name__] = fn
    return mcp.tool()(fn)


# Scripts written without spaces (CJK, kana, hangul) become one token per
# character; every other script uses Unicode word runs. ASCII text tokenizes
# exactly as before ([a-z0-9]+), so existing vectors stay stable.
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"
_TOKEN_RE = re.compile(rf"[^\W_{_CJK}]+|[{_CJK}]")


def _tokenize(text: str) -> list[str]:
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        # Punctuation/symbol-only input: fall back to its visible characters
        # so the vector is never silently all-zero.
        tokens = [c for c in text if not c.isspace()]
    return tokens


def _local_embed(text: str) -> list[float]:
    """Deterministic hashed bag-of-words vector, L2-normalized."""
    vec = [0.0] * LOCAL_DIM
    for token in _tokenize(text):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % LOCAL_DIM
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 8) for v in vec]


class _NoCredentialRedirect(urllib.request.HTTPRedirectHandler):
    """Keep API keys and request data on the explicitly configured endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _openai_embed(texts: list[str]) -> list[list[float]] | dict:
    config, _ = read_config()
    api_key = value("OPENAI_API_KEY", config)
    if not cloud_available("embeddings-mcp", config=config):
        return {
            "error": "OPENAI_API_KEY is empty or disabled in ui.api.json",
            "hint": "edit ui.api.json or pass backend='local' "
                    "for the deterministic offline embedder",
        }
    base = (value("OPENAI_BASE_URL", config) or "https://api.openai.com/v1").rstrip("/")
    if not safe_service_url(base):
        # Refuse before any socket opens: an http:// typo would otherwise
        # put the bearer key on the wire in cleartext.
        return {
            "error": "OPENAI_BASE_URL must be https (or loopback http)",
            "hint": "fix connections.OPENAI_BASE_URL in ui.api.json",
        }
    payload = json.dumps({"model": value("OPENAI_EMBEDDING_MODEL", config) or OPENAI_MODEL, "input": texts}).encode()
    request = urllib.request.Request(
        base + "/embeddings",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    request.add_header("Authorization", f"Bearer {api_key}")
    try:
        opener = urllib.request.build_opener(_NoCredentialRedirect())
        with opener.open(request, timeout=OPENAI_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        vectors = [item["embedding"] for item in body["data"]]
        if len(vectors) != len(texts) or not all(isinstance(v, list) and v for v in vectors):
            raise ValueError("embedding count or shape does not match the request")
    except urllib.error.HTTPError as exc:
        return {
            "error": f"OpenAI API returned HTTP {exc.code}",
            "hint": "check the endpoint, key validity and quota in ui.api.json",
        }
    except urllib.error.URLError:
        return {
            "error": "cannot reach the configured embeddings API",
            "hint": "check network / proxy settings, or use backend='local'",
        }
    # URLError (above) subclasses OSError, so it must be matched first. A
    # read timeout or dropped connection raises TimeoutError/OSError or an
    # http.client exception instead.
    except (TimeoutError, OSError, http.client.HTTPException):
        return {
            "error": "embeddings API timed out or dropped the connection",
            "hint": "retry, or use backend='local'",
        }
    except (ValueError, KeyError, TypeError):
        return {
            "error": "embeddings API returned an unexpected response",
            "hint": "check OPENAI_BASE_URL / model in ui.api.json",
        }
    return vectors


def _resolve_backend(requested: str | None) -> str:
    return requested or "local"


@_tool
def health() -> dict:
    """Liveness + capability probe. Never exposes the API key itself."""
    return {
        "status": "ok",
        "server": "embeddings-mcp",
        "version": VERSION,
        "backends": {
            "openai": cloud_available("embeddings-mcp"),
            "local": True,
        },
        "local_dim": LOCAL_DIM,
        "openai_model": OPENAI_MODEL,
    }


@_tool
def embed(text: str, backend: str | None = None) -> dict:
    """Embed one text.

    Args:
        text: the string to embed.
        backend: "openai" (needs OPENAI_API_KEY) or "local" (deterministic,
            offline). Defaults to local; cloud use must choose openai explicitly.
    """
    if not isinstance(text, str) or not text.strip():
        return {"error": "text must be a non-empty string"}
    chosen = _resolve_backend(backend)
    if chosen not in ("local", "openai"):
        return {"error": "backend must be local or openai"}
    if chosen == "local":
        return {"backend": "local", "dim": LOCAL_DIM, "embedding": _local_embed(text)}
    result = _openai_embed([text])
    if isinstance(result, dict):  # error envelope
        return result
    return {"backend": "openai", "dim": len(result[0]), "embedding": result[0]}


@_tool
def embed_batch(texts: list[str], backend: str | None = None) -> dict:
    """Embed a batch of texts (same backend rules as embed)."""
    if not isinstance(texts, list) or not texts:
        return {"error": "texts must be a non-empty list of strings"}
    if not all(isinstance(t, str) and t.strip() for t in texts):
        return {"error": "every item in texts must be a non-empty string"}
    chosen = _resolve_backend(backend)
    if chosen not in ("local", "openai"):
        return {"error": "backend must be local or openai"}
    if chosen == "local":
        return {
            "backend": "local",
            "dim": LOCAL_DIM,
            "embeddings": [_local_embed(t) for t in texts],
        }
    result = _openai_embed(texts)
    if isinstance(result, dict):
        return result
    return {"backend": "openai", "dim": len(result[0]), "embeddings": result}


@_tool
def cosine(a: list[float], b: list[float]) -> dict:
    """Cosine similarity between two vectors (any backend, same length)."""
    if not a or not b or len(a) != len(b):
        return {"error": "a and b must be non-empty vectors of equal length"}
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return {"similarity": round(dot / (na * nb), 8)}


if __name__ == "__main__":
    mcp.run(transport="stdio")
