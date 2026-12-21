#!/usr/bin/env python3
"""video-mcp — AgentEnhancements in-house MCP server.

Shot-list / timeline semantics layered on ffmpeg for openmontage and
hyperframes (plugin-catalog/mcp-servers.json → video-mcp, P2, media).

Timelines are JSON documents (clips with in/out points, optional text
overlays) persisted privately per project in
$AGENT_MEMORY_ROOT/mcp/video/<project-key>/timelines.json. render()
compiles a timeline into a single ffmpeg invocation (concat filter +
drawtext overlays). Rendering needs the ffmpeg binary; timeline
construction and EDL export are fully offline.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from mcp.server.fastmcp import FastMCP
from filelock import FileLock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from project_paths import memory_root

VERSION = "1.0.0"
STATE_ROOT = memory_root()
PROJECT_KEY = hashlib.sha256(str(Path.cwd().resolve()).encode()).hexdigest()[:24]
STORE_DIR = STATE_ROOT / "mcp" / "video" / PROJECT_KEY
TIMELINES = STORE_DIR / "timelines.json"
MAX_CLIPS = 64
FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
# ffmpeg echoes metadata and file names verbatim; never fail on bad UTF-8.
_TEXT = {"text": True, "encoding": "utf-8", "errors": "replace"}

mcp = FastMCP("video-mcp")

TOOLS: dict[str, Callable] = {}


def _tool(fn):
    TOOLS[fn.__name__] = fn
    return mcp.tool()(fn)


def _load_all() -> dict:
    if TIMELINES.is_file():
        return json.loads(TIMELINES.read_text())
    return {}


def _save_all(data: dict) -> None:
    STORE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    STORE_DIR.chmod(0o700)
    fd, temporary = tempfile.mkstemp(dir=STORE_DIR, prefix=".timelines-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(temporary, TIMELINES)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _safe_name(name: str) -> bool:
    return bool(re.match(r"^[a-zA-Z0-9_-]{1,48}$", name))


def _validate_clip(clip: dict, index: int) -> str | None:
    if not isinstance(clip, dict):
        return f"clips[{index}] must be an object"
    path = clip.get("path")
    if not path or not isinstance(path, str):
        return f"clips[{index}].path is required"
    _, problem = _validate_media_path(path, must_exist=True)
    if problem:
        return f"clips[{index}].{problem}"
    times: dict[str, float] = {}
    for field in ("start", "end"):
        value = clip.get(field, 0.0)
        if isinstance(value, bool):
            return f"clips[{index}].{field} must be a number of seconds"
        try:
            number = float(value)
        except (TypeError, ValueError):
            return f"clips[{index}].{field} must be a number of seconds"
        # NaN/Infinity would defeat the end > start check and serialize as
        # non-standard JSON; negative offsets are meaningless to ffmpeg.
        if not math.isfinite(number) or number < 0:
            return (f"clips[{index}].{field} must be a finite, "
                    f"non-negative number of seconds")
        times[field] = number
    if times["end"] <= times["start"]:
        return f"clips[{index}] needs end > start"
    clip["start"], clip["end"] = times["start"], times["end"]
    text = clip.get("text")
    if text is not None and (not isinstance(text, str) or len(text) > 120):
        return f"clips[{index}].text must be a string of <= 120 chars"
    return None


def _allowed_roots() -> list[Path]:
    """Media roots shared with ffmpeg-mcp: cwd, /tmp, AE_FFMPEG_ALLOWED_ROOTS."""
    # Resolve /tmp like candidates are resolved (macOS: /tmp -> /private/tmp).
    roots = [Path.cwd().resolve(), Path("/tmp").resolve()]
    extra = os.environ.get("AE_FFMPEG_ALLOWED_ROOTS", "")
    for item in extra.split(os.pathsep):
        if item.strip():
            roots.append(Path(item.strip()).resolve())
    return roots


def _validate_media_path(raw: str, must_exist: bool) -> tuple[Path | None, str | None]:
    """Resolve a clip/output path and keep it inside the media allowed roots."""
    try:
        path = Path(raw).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        # NUL bytes, unknown ~user, symlink loops: a tool error, not a crash.
        return None, f"invalid path: {raw!r}"
    if must_exist and not path.is_file():
        return None, f"path not found: {raw}"
    allowed = _allowed_roots()
    if not any(path.is_relative_to(root) for root in allowed):
        return None, (f"path {raw} is outside the allowed roots "
                      f"({', '.join(str(r) for r in allowed)}); extend via "
                      f"AE_FFMPEG_ALLOWED_ROOTS")
    return path, None


# drawtext reads overlay text from a private file with expansion disabled,
# so user text never becomes filtergraph or option syntax. Only the file
# path itself is embedded, and it must be made of inert characters.
_INERT_PATH = re.compile(r"^[A-Za-z0-9/._-]+$")


@_tool
def health() -> dict:
    """Liveness probe: ffmpeg availability + timeline store."""
    return {
        "status": "ok",
        "server": "video-mcp",
        "version": VERSION,
        "ffmpeg": bool(shutil.which(FFMPEG)),
        "store": str(TIMELINES),
        "timelines": len(_load_all()),
    }


@_tool
def timeline(name: str, clips: list[dict]) -> dict:
    """Create or replace a named timeline.

    Args:
        name: timeline id (letters/digits/-/_, <= 48 chars).
        clips: list of {path, start, end, text?, position?} where start/end
            are seconds, text is an optional overlay (<= 120 chars) and
            position is one of top|center|bottom.
    """
    if not _safe_name(name):
        return {"error": "name must match ^[a-zA-Z0-9_-]{1,48}$"}
    if not isinstance(clips, list) or not clips:
        return {"error": "clips must be a non-empty list"}
    if len(clips) > MAX_CLIPS:
        return {"error": f"too many clips (max {MAX_CLIPS})"}
    for index, clip in enumerate(clips):
        problem = _validate_clip(clip, index)
        if problem:
            return {"error": problem}
        if clip.get("position") not in (None, "top", "center", "bottom"):
            return {"error": f"clips[{index}].position must be top|center|bottom"}
        if "position" in clip and clip["position"] is None:
            del clip["position"]
    total = round(sum(float(c["end"]) - float(c["start"]) for c in clips), 3)
    doc = {"name": name, "clips": clips, "total_s": total}
    STORE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    STORE_DIR.chmod(0o700)
    # Read/update/replace is a transaction across simultaneous CLI processes.
    with FileLock(str(STORE_DIR / ".timelines.lock"), mode=0o600, timeout=10):
        store = _load_all()
        store[name] = doc
        _save_all(store)
    return {
        "ok": True, "timeline": name, "clips": len(clips), "total_s": total,
        "hint": f"call render('{name}', '<out.mp4>') to produce the video",
    }


@_tool
def edl(name: str) -> dict:
    """Export a timeline as an edit-decision-list (JSON + human-readable)."""
    store = _load_all()
    doc = store.get(name)
    if doc is None:
        return {"error": f"unknown timeline {name!r}",
                "hint": "create it with timeline() first"}
    lines = [f"EDL {name}  total={doc['total_s']}s"]
    for i, clip in enumerate(doc["clips"], start=1):
        overlay = f"  text='{clip['text']}'" if clip.get("text") else ""
        lines.append(
            f"{i:03d}  {clip['path']}  "
            f"in={clip['start']}s out={clip['end']}s{overlay}")
    return {"timeline": name, "total_s": doc["total_s"],
            "clips": doc["clips"], "edl": "\n".join(lines)}


@_tool
def render(name: str, out: str) -> dict:
    """Render one MP4 with FFmpeg trims, joins and text overlays."""
    store = _load_all()
    doc = store.get(name)
    if doc is None:
        return {"error": f"unknown timeline {name!r}"}
    if not shutil.which(FFMPEG):
        return {"error": "ffmpeg binary not found on PATH",
                "hint": "install ffmpeg to render; timeline()/edl() work offline"}
    if not isinstance(out, str) or not out:
        return {"error": "out must be a non-empty .mp4 path"}
    out_path, problem = _validate_media_path(out, must_exist=False)
    if problem:
        return {"error": f"out {problem}"}
    if out_path.suffix.lower() != ".mp4":
        return {"error": "out must end with .mp4"}
    clips = doc["clips"]
    # Re-check stored clips: the store may predate the roots policy.
    sources: list[Path] = []
    for index, clip in enumerate(clips):
        source, problem = _validate_media_path(clip["path"], must_exist=True)
        if problem:
            return {"error": f"clips[{index}].{problem}"}
        sources.append(source)
    if out_path in sources:
        return {"error": "out must differ from the clip files"}
    if out_path.exists() and not out_path.is_file():
        return {"error": "out must be a file path, not a directory"}
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"error": f"cannot prepare output {out_path}: {exc.strerror or exc}"}
    work = Path(tempfile.mkdtemp(prefix="ae-video-text-"))
    try:
        if not _INERT_PATH.match(str(work)):
            return {"error": "temporary directory path is not usable by drawtext",
                    "hint": "set TMPDIR to a path made of letters, digits, '/', '.', '_' or '-'"}
        return _render(name, doc, clips, sources, out_path, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _media_duration(path: Path) -> float | None:
    """Container duration in seconds, or None when ffprobe cannot tell."""
    try:
        proc = subprocess.Popen(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, **_TEXT)
    except OSError:
        return None
    try:
        stdout, _ = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return None
    try:
        value = float(stdout.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _render(name: str, doc: dict, clips: list[dict], sources: list[Path],
            out_path: Path, work: Path) -> dict:
    """Build and run the single ffmpeg invocation for render().

    ffmpeg writes into a private staging directory next to ``out_path`` and
    only a successful run is moved onto it, so a failure, timeout or crash
    never leaves a truncated file or destroys an earlier good render.
    """
    # Reject clips that start past the end of their source and clamp ends
    # to the real duration, so the render matches what is reported.
    effective: list[tuple[float, float]] = []
    for i, clip in enumerate(clips):
        start, end = float(clip["start"]), float(clip["end"])
        duration = _media_duration(sources[i])
        if duration is not None:
            if start >= duration:
                return {"error": f"clips[{i}].start={start}s is at or beyond the "
                                 f"media duration ({duration:.3f}s)"}
            end = min(end, duration)
        effective.append((start, end))
    inputs: list[str] = []
    filters: list[str] = []
    for i, clip in enumerate(clips):
        start, end = effective[i]
        inputs += ["-ss", str(start), "-t", str(end - start),
                   "-i", str(sources[i])]
        parts = [f"[{i}:v]scale=1280:720:force_original_aspect_ratio=decrease,"
                 f"pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1"]
        if clip.get("text"):
            y = {"top": "40", "center": "(h-text_h)/2", "bottom": "h-text_h-40"}[
                clip.get("position") or "bottom"]
            text_file = work / f"overlay-{i}.txt"
            text_file.write_text(clip["text"], encoding="utf-8")
            parts.append(
                f"drawtext=textfile={text_file}:expansion=none:"
                f"fontcolor=white:fontsize=36:box=1:boxcolor=black@0.5:"
                f"x=(w-text_w)/2:y={y}")
        filters.append(",".join(parts) + f"[v{i}]")
    concat_in = "".join(f"[v{i}]" for i in range(len(clips)))
    filters.append(f"{concat_in}concat=n={len(clips)}:v=1:a=0[vout]")
    try:
        staging = Path(tempfile.mkdtemp(prefix=".video-", dir=out_path.parent))
    except OSError as exc:
        return {"error": f"cannot prepare output {out_path}: {exc.strerror or exc}"}
    try:
        staged = staging / "output.mp4"
        staged.touch()  # ffmpeg -y overwrites the placeholder
        # -nostdin + DEVNULL: ffmpeg must not read the gateway's JSON-RPC stdin.
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-y", *inputs,
               "-filter_complex", ";".join(filters),
               "-map", "[vout]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
               str(staged)]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=600,
                                  stdin=subprocess.DEVNULL, **_TEXT)
        except subprocess.TimeoutExpired:
            return {"error": "render timed out after 600s"}
        if proc.returncode != 0:
            return {"error": f"ffmpeg exited with code {proc.returncode}",
                    "hint": proc.stderr[-1500:]}
        try:
            os.replace(staged, out_path)
        except OSError as exc:
            return {"error": f"cannot write output {out_path}: {exc.strerror or exc}"}
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    total = round(sum(end - start for start, end in effective), 3)
    return {"ok": True, "timeline": name, "out": str(out_path),
            "clips": len(clips), "total_s": total}


if __name__ == "__main__":
    mcp.run(transport="stdio")
