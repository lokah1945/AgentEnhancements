#!/usr/bin/env python3
"""
Universal Context Compression Utility
Uses headroom or native fallback for token optimization
"""

import subprocess
import sys
import os
import json
import re
import shutil
from pathlib import Path
from typing import Optional

HEADROOM_BIN = os.environ.get("HEADROOM_BIN", "")


def _default_fallback_bin() -> str:
    """Locate the repo-built headroom binary without hardcoding paths."""
    base = os.environ.get("AGENT_ENHANCEMENTS_BASE_DIR")
    if base:
        return os.path.join(base, "headroom", "target", "release", "headroom")
    # Repo layout: <base>/unified-integration/scripts/compress.py
    return str(Path(__file__).resolve().parent.parent.parent / "headroom" / "target" / "release" / "headroom")


FALLBACK_BIN = _default_fallback_bin()

def get_headroom_bin() -> Optional[str]:
    """Find headroom binary"""
    for bin_path in [HEADROOM_BIN, FALLBACK_BIN]:
        if not bin_path:
            continue
        if os.sep not in bin_path and not (os.altsep and os.altsep in bin_path):
            # A bare name is looked up on PATH only, never in the cwd.
            executable = shutil.which(bin_path)
            if executable:
                return executable
            continue
        candidate = os.path.expanduser(bin_path)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return str(Path(candidate).resolve())
    return None

def compress_content(content: str, mode: str = "auto", agent: str = "claude-code") -> str:
    """Compress content using headroom or fallback"""

    headroom = get_headroom_bin()

    if headroom:
        try:
            result = subprocess.run(
                [headroom, "compress", "--mode", mode],
                input=content.encode(),
                capture_output=True,
                timeout=30
            )
            if result.returncode == 0:
                # headroom terminates its output with exactly one newline.
                out = result.stdout.decode("utf-8", errors="replace")
                return out[:-1] if out.endswith("\n") else out
        except Exception as e:
            print(f"Headroom error: {e}", file=sys.stderr)

    # Fallback compression
    return fallback_compress(content, mode)

def fallback_compress(content: str, mode: str) -> str:
    """Native Python fallback compression"""
    lines = content.split('\n')

    if mode in ("json", "auto"):
        # Try to detect and compress JSON
        if content.strip().startswith(('{', '[')):
            try:
                data = json.loads(content)
                # Whitespace is removable; nulls and empty values are data.
                return json.dumps(data, separators=(',', ':'), ensure_ascii=False)
            except:
                pass

    if mode == "logs":
        # Detect log format
        if any(re.search(r'\b(ERROR|WARN|INFO|DEBUG|TRACE)\b', line) for line in lines[:50]):
            # Keep only unique log lines, preserve first occurrence
            seen = set()
            unique = []
            for line in lines:
                # Normalize timestamps/IDs
                normalized = re.sub(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}', 'TIMESTAMP', line)
                normalized = re.sub(r'\b[0-9a-f]{8,}\b', 'ID', normalized)
                if normalized not in seen:
                    seen.add(normalized)
                    unique.append(line)
            lines = unique

    # Blank lines, whitespace and repeated code can have semantic meaning
    # (multiline strings, YAML blocks, closing braces). Preserve them.

    # Limit total size
    result = '\n'.join(lines)
    if len(result) > 50000:  # ~12k tokens
        result = result[:50000] + "\n... [truncated]"

    return result

def main():
    if len(sys.argv) < 2:
        print("Usage: compress.py <mode> [agent] < input.txt")
        print("Modes: auto, code, logs, json, markdown, generic")
        sys.exit(1)

    mode = sys.argv[1]
    agent = sys.argv[2] if len(sys.argv) > 2 else "claude-code"

    # Log dumps are often not valid UTF-8; decode leniently instead of
    # failing before either engine runs.
    content = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    compressed = compress_content(content, mode, agent)
    sys.stdout.write(compressed)

if __name__ == "__main__":
    main()
