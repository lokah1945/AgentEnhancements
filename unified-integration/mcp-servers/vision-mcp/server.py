#!/usr/bin/env python3
"""vision-mcp — AgentEnhancements in-house MCP server.

Multimodal image understanding for anthropic-skills, impeccable and
replica-skill (plugin-catalog/mcp-servers.json → vision-mcp, P1, core).

- compare: fully offline (PIL histogram + normalized pixel diff).
- ocr: tesseract binary when installed; actionable error otherwise.
- describe: gpt-4o vision when OPENAI_API_KEY is set; honest
  basic-metadata fallback (size, format, dominant colors) when not.
  The active mode is always reported in the response - never faked.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from api_config import cloud_available, read_config, safe_service_url, value

VERSION = "1.0.0"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_MODEL = "gpt-4o-mini"
MAX_BYTES = 8 * 1024 * 1024
# Decoded size matters more than file size: a tiny PNG can declare a huge
# canvas. 40 Mpixel is ~120 MB as RGB, well above any screenshot or photo
# an agent needs to compare or describe.
MAX_PIXELS = 40_000_000
DETAIL_LEVELS = ("auto", "low", "high")

mcp = FastMCP("vision-mcp")

TOOLS: dict[str, Callable] = {}


class _NoCredentialRedirect(urllib.request.HTTPRedirectHandler):
    """Do not forward image data or API credentials to redirect targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _tool(fn):
    TOOLS[fn.__name__] = fn
    return mcp.tool()(fn)


def _allowed_roots() -> list[Path]:
    """Media roots shared with ffmpeg-mcp: cwd, /tmp, AE_FFMPEG_ALLOWED_ROOTS."""
    # Resolve /tmp like candidates are resolved (macOS: /tmp -> /private/tmp).
    roots = [Path.cwd().resolve(), Path("/tmp").resolve()]
    for item in os.environ.get("AE_FFMPEG_ALLOWED_ROOTS", "").split(os.pathsep):
        if item.strip():
            roots.append(Path(item.strip()).resolve())
    return roots


# Leading bytes of the formats Pillow/tesseract/vision models accept here.
_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a",
                b"BM", b"II*\x00", b"MM\x00*")


def _is_image(data: bytes) -> bool:
    return data.startswith(_IMAGE_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")


def _media_type(data: bytes) -> str | None:
    """MIME type from magic bytes for the formats the cloud vision API accepts.

    BMP and TIFF pass _is_image (Pillow/tesseract read them) but return None:
    the OpenAI vision endpoint rejects them, so they are never uploaded.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _load_image(raw: str) -> tuple[Path | None, bytes | None, str | None]:
    if not raw or not isinstance(raw, str):
        return None, None, "image_path must be a non-empty string"
    try:
        path = Path(raw).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        # NUL bytes, unknown ~user, symlink loops: a tool error, not a crash.
        return None, None, f"invalid path: {raw!r}"
    if not path.is_file():
        return None, None, f"file not found: {raw}"
    allowed = _allowed_roots()
    if not any(path.is_relative_to(root) for root in allowed):
        return None, None, (f"path {raw} is outside the allowed roots "
                            f"({', '.join(str(r) for r in allowed)}); extend via "
                            f"AE_FFMPEG_ALLOWED_ROOTS")
    if path.stat().st_size > MAX_BYTES:
        return None, None, (f"file larger than {MAX_BYTES // (1024 * 1024)} MB; "
                            f"downscale first")
    data = path.read_bytes()
    if not _is_image(data):
        # Never hand arbitrary files to tesseract or a cloud vision API.
        return None, None, f"{raw} is not a supported image (png, jpeg, gif, bmp, tiff, webp)"
    # Pillow import is deferred: health() must work without PIL installed.
    return path, data, None


class _ImageTooLarge(ValueError):
    pass


def _open_rgb(path: Path, image_module: Any) -> tuple[Any, str | None]:
    """Decode ``path`` to RGB after checking the declared pixel count.

    ``Image.open`` only reads the header, so the size check runs before any
    pixel memory is allocated. Returns the RGB image and the real format.
    """
    with image_module.open(path) as opened:
        width, height = opened.size
        if width * height > MAX_PIXELS:
            raise _ImageTooLarge(
                f"image is {width}x{height} px (max {MAX_PIXELS // 1_000_000} "
                f"Mpixel); downscale first")
        detected = opened.format
        return opened.convert("RGB"), detected


@_tool
def health() -> dict:
    """Liveness probe: PIL / tesseract / OpenAI-key availability (booleans)."""
    try:
        import PIL  # noqa: F401
        pil = True
    except ImportError:
        pil = False
    return {
        "status": "ok",
        "server": "vision-mcp",
        "version": VERSION,
        "pil": pil,
        "tesseract": bool(shutil.which("tesseract")),
        "openai_key": cloud_available("vision-mcp"),
    }


@_tool
def compare(a: str, b: str) -> dict:
    """Offline image similarity (0–1), combining histogram and pixel differences."""
    try:
        from PIL import Image
    except ImportError:
        return {"error": "Pillow is not installed",
                "hint": "pip install pillow"}
    path_a, data_a, err = _load_image(a)
    if err:
        return {"error": err}
    path_b, data_b, err = _load_image(b)
    if err:
        return {"error": err}
    try:
        img_a, _fmt = _open_rgb(path_a, Image)
        img_b, _fmt = _open_rgb(path_b, Image)
    except Exception as exc:
        return {"error": f"cannot decode images: {exc}"}
    same_size = img_a.size == img_b.size
    if not same_size:
        img_b = img_b.resize(img_a.size)
    hist_a = img_a.histogram()
    hist_b = img_b.histogram()
    intersections = []
    for channel in range(3):
        ha = hist_a[channel * 256:(channel + 1) * 256]
        hb = hist_b[channel * 256:(channel + 1) * 256]
        total = sum(max(x, y) for x, y in zip(ha, hb)) or 1
        intersections.append(sum(min(x, y) for x, y in zip(ha, hb)) / total)
    hist_sim = sum(intersections) / 3
    from PIL import ImageChops, ImageStat
    diff = ImageChops.difference(img_a, img_b)
    stat = ImageStat.Stat(diff.convert("L")).mean[0]
    pixel_sim = 1.0 - min(stat / 255.0, 1.0)
    similarity = round(0.5 * hist_sim + 0.5 * pixel_sim, 6)
    return {"similarity": similarity, "same_size": same_size,
            "histogram_similarity": round(hist_sim, 6),
            "pixel_similarity": round(pixel_sim, 6)}


@_tool
def ocr(image_path: str, lang: str = "eng") -> dict:
    """OCR via the tesseract binary (installable separately)."""
    path, _data, err = _load_image(image_path)
    if err:
        return {"error": err}
    if not shutil.which("tesseract"):
        return {"error": "tesseract binary not found on PATH",
                "hint": "apt install tesseract-ocr (or brew install tesseract)"}
    # '+' combines languages in tesseract ('eng+fra'); validate each part.
    parts = lang.split("+") if isinstance(lang, str) else []
    if not parts or not all(
            part and part.replace("-", "").replace("_", "").isalnum()
            for part in parts):
        return {"error": "lang must be a tesseract language code, e.g. 'eng' or 'eng+fra'"}
    try:
        proc = subprocess.run(
            ["tesseract", str(path), "stdout", "-l", lang],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"error": "tesseract timed out after 120s"}
    if proc.returncode != 0:
        return {"error": "tesseract failed",
                "hint": proc.stderr[-600:]}
    return {"text": proc.stdout.strip(), "lang": lang}


@_tool
def describe(image_path: str, detail: str = "auto") -> dict:
    """Describe an image. Uses gpt-4o vision when OPENAI_API_KEY is set
    (mode "openai"); otherwise returns honest basic metadata (mode
    "basic_metadata": size, format, dominant colors). The mode field in
    the response always states which path was taken."""
    if detail not in DETAIL_LEVELS:
        return {"error": f"detail must be one of {', '.join(DETAIL_LEVELS)}"}
    path, data, err = _load_image(image_path)
    if err:
        return {"error": err}
    config, _ = read_config()
    api_key = value("OPENAI_API_KEY", config)
    if cloud_available("vision-mcp", config=config):
        model = value("OPENAI_VISION_MODEL", config) or OPENAI_MODEL
        media = _media_type(data)
        if media is None:
            return {"error": "describe via the cloud API supports png, jpeg, gif and webp only; "
                             "convert bmp/tiff first"}
        base = (value("OPENAI_BASE_URL", config) or "https://api.openai.com/v1").rstrip("/")
        if not safe_service_url(base):
            # Refuse before any socket opens: an http:// typo would otherwise
            # send the bearer key and the image in cleartext.
            return {"error": "OPENAI_BASE_URL must be https (or loopback http)",
                    "hint": "fix connections.OPENAI_BASE_URL in ui.api.json"}
        b64 = base64.b64encode(data).decode("ascii")
        image_url = {"url": f"data:{media};base64,{b64}"}
        if detail != "auto":  # "auto" is the API default
            image_url["detail"] = detail
        body = json.dumps({
            "model": model,
            "max_tokens": 400,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text",
                     "text": "Describe this image precisely and concisely."},
                    {"type": "image_url",
                     "image_url": image_url},
                ],
            }],
        }).encode()
        request = urllib.request.Request(
            base + "/chat/completions", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        request.add_header("Authorization", f"Bearer {api_key}")
        try:
            opener = urllib.request.build_opener(_NoCredentialRedirect())
            with opener.open(request, timeout=60) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            return {"mode": "openai", "model": model,
                    "description": payload["choices"][0]["message"]["content"]}
        # URLError and HTTPError subclass OSError; read timeouts and dropped
        # connections raise TimeoutError/OSError or http.client exceptions.
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException, KeyError, IndexError, TypeError, ValueError):
            return {"error": "Vision API call failed; check ui.api.json endpoint, key and model",
                    "hint": "falling back is explicit - re-run with the key "
                            "unset to get basic_metadata mode"}
    # Honest offline fallback: real metadata, no fabricated description.
    try:
        from PIL import Image
        img, detected_format = _open_rgb(path, Image)
    except ImportError:
        return {"error": "OPENAI_API_KEY is empty in ui.api.json and Pillow is not installed",
                "hint": "either edit ui.api.json or install pillow"}
    except _ImageTooLarge as exc:
        return {"error": f"cannot decode image {image_path}: {exc}"}
    except Exception:
        # UnidentifiedImageError, OSError (truncated data), DecompressionBombError.
        return {"error": f"cannot decode image {image_path}",
                "hint": "file has valid image magic bytes but is truncated or corrupt"}
    small = img.resize((64, 64))
    colors = sorted(small.getcolors(64 * 64) or [], reverse=True)[:5]
    total = 64 * 64
    return {
        "mode": "basic_metadata",
        "note": "Set OPENAI_API_KEY in ui.api.json for a semantic description",
        "size": list(img.size),
        "format": detected_format or path.suffix.lstrip("."),
        "dominant_colors": [
            {"rgb": list(color), "share": round(count / total, 4)}
            for count, color in colors
        ],
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
