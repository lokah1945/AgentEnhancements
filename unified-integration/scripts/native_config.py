"""Private, atomic configuration updates shared by native host adapters."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

import json5


class ConfigChanged(ValueError):
    """A file changed between read_json() and write(); nothing was written."""


# Stat signature of each JSON file at read time, so write() can refuse to
# overwrite edits a running agent made in between (e.g. ~/.claude.json).
_READ_STATE: dict[str, tuple[int, int]] = {}


def _signature(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def managed_integration_path(value: object, *suffix: str) -> bool:
    """Recognize our canonical entry points even after a checkout moves."""
    if not isinstance(value, (str, Path)):
        return False
    try:
        path = Path(value).expanduser()
    except RuntimeError:
        # "~unknownuser/..." cannot be expanded and is never ours.
        return False
    parts = ("unified-integration", *suffix)
    return path.is_absolute() and path.parts[-len(parts):] == parts


def write(path: Path, content: str) -> None:
    """Preserve unchanged files and keep private backups of actual changes.

    A symlinked config (e.g. managed dotfiles) is updated at its target so
    the link survives; replacing the link itself would silently detach the
    user's managed copy. resolve() is non-strict, so a dangling link still
    writes to its intended target. The original mode (and, for root, owner)
    and CRLF line endings of an existing file are preserved.
    """
    if path.is_symlink():
        path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    content = content.replace("\r\n", "\n")
    original = None
    expected = _READ_STATE.pop(str(path), None)
    if path.exists():
        raw = path.read_bytes()
        if expected is not None and _signature(path) != expected:
            raise ConfigChanged(f"{path} changed while it was being updated; rerun to retry")
        if raw.count(b"\r\n") > raw.count(b"\n") - raw.count(b"\r\n"):
            content = content.replace("\n", "\r\n")
        if raw.decode("utf-8").replace("\r\n", "\n") == content.replace("\r\n", "\n"):
            return
        original = path.stat()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup = path.with_name(path.name + ".backup." + stamp)
        shutil.copy2(path, backup)
        backup.chmod(0o600)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            if original is not None:
                os.fchmod(stream.fileno(), stat.S_IMODE(original.st_mode))
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    try:
                        os.fchown(stream.fileno(), original.st_uid, original.st_gid)
                    except OSError:
                        pass
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path: Path) -> dict:
    """Reject invalid or non-object configuration without overwriting it.

    Strict JSON is parsed natively (json5 is pure Python and takes minutes on
    a multi-MB ~/.claude.json); JSON5/JSONC is only the fallback.
    """
    doc = {}
    if path.exists():
        real = path.resolve() if path.is_symlink() else path
        _READ_STATE[str(real)] = _signature(real)
        text = path.read_text(encoding="utf-8")
        if text.strip():
            try:
                doc = json.loads(text)
            except ValueError:
                doc = json5.loads(text)
    if not isinstance(doc, dict):
        raise ValueError(f"configuration must be an object: {path}")
    return doc


def write_json(path: Path, doc: dict) -> None:
    """Write JSON; original JSONC comments remain in the private backup."""
    write(path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


def merge_instructions(path: Path, content: str) -> None:
    """Refresh only our marked block, preserving personal instructions."""
    begin = "<!-- agent-enhancements:begin -->"
    end = "<!-- agent-enhancements:end -->"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if existing.count(begin) != existing.count(end) or existing.count(begin) > 1:
        raise ValueError(f"ambiguous instruction markers: {path}")
    if begin in existing and existing.index(begin) > existing.index(end):
        raise ValueError(f"reversed instruction markers: {path}")
    block = f"{begin}\n{content.rstrip()}\n{end}"
    if begin in existing:
        merged = re.sub(re.escape(begin) + r".*?" + re.escape(end),
                        lambda _: block, existing, flags=re.S)
    else:
        merged = existing + ("\n\n" if existing else "") + block + "\n"
    write(path, merged)
