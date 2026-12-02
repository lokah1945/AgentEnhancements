#!/usr/bin/env python3
"""Reap only orphaned AgentEnhancements MCP gateways.

A gateway is owned by the host process that spawned it. When that host
exits, a stdio gateway can survive for hours and keep idle CPU and child
processes alive. This module inspects ``/proc`` (Linux only) and treats a
gateway as stale **only** when its parent has disappeared. Live hosts are
never signalled, even when they have been running for a long time.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import time
from typing import Callable, Iterable

GATEWAY_HINT = "unified-integration/mcp-servers/gateway.py"
DEFAULT_PROC = Path("/proc")
DEFAULT_GRACE_SECONDS = 300.0


@dataclass(frozen=True)
class GatewayProcess:
    pid: int
    ppid: int
    command: str
    age_seconds: float


def _stat(proc_root: Path, pid: int) -> str | None:
    try:
        return (proc_root / str(pid) / "stat").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _parent_pid(stat_text: str) -> int | None:
    """Field 4 of /proc/<pid>/stat; ``comm`` may contain spaces."""
    tail = stat_text.rsplit(") ", 1)[-1].split()
    if len(tail) < 2:
        return None
    try:
        return int(tail[1])
    except ValueError:
        return None


def parent_alive(proc_root: Path, pid: int) -> bool:
    """False only when /proc proves the owning host is gone.

    Missing/inspectable /proc (non-Linux, containers without procfs) returns
    True so a cleanup sweep never guesses and kills a live gateway.
    """
    stat_text = _stat(proc_root, pid)
    if stat_text is None:
        return True
    ppid = _parent_pid(stat_text)
    if ppid in (None, 0, 1):
        return False
    return (proc_root / str(ppid)).is_dir()


def iter_gateways(proc_root: Path = DEFAULT_PROC) -> Iterable[GatewayProcess]:
    """Yield AE gateways visible under proc_root, with age and parent."""
    if not proc_root.is_dir():
        return
    for folder in proc_root.iterdir():
        if not folder.name.isdigit():
            continue
        pid = int(folder.name)
        stat_text = _stat(proc_root, pid)
        if stat_text is None:
            continue
        try:
            command = (folder / "cmdline").read_bytes().replace(
                b"\0", b" "
            ).decode("utf-8", "replace").strip()
        except OSError:
            continue
        if GATEWAY_HINT not in command:
            continue
        ppid = _parent_pid(stat_text)
        if ppid is None:
            continue
        try:
            age = max(0.0, time.time() - folder.stat().st_mtime)
        except OSError:
            age = 0.0
        yield GatewayProcess(pid, ppid, command, age)


def sweep(proc_root: Path = DEFAULT_PROC,
          grace_seconds: float = DEFAULT_GRACE_SECONDS,
          dry_run: bool = True,
          kill: Callable[[int, int], None] | None = None) -> dict:
    """Report and optionally SIGTERM stale gateways; keep every live host."""
    sender = kill or os.kill
    stale: list[int] = []
    kept: list[int] = []
    terminated: list[int] = []
    errors: list[list] = []
    for process in iter_gateways(proc_root):
        alive = parent_alive(proc_root, process.pid)
        if alive or process.age_seconds < grace_seconds:
            kept.append(process.pid)
            continue
        if dry_run:
            stale.append(process.pid)
            continue
        try:
            sender(process.pid, signal.SIGTERM)
            terminated.append(process.pid)
        except ProcessLookupError:
            pass
        except OSError as error:
            errors.append([process.pid, type(error).__name__])
    return {
        "stale": stale,
        "kept": kept,
        "terminated": terminated,
        "errors": errors,
        "dry_run": dry_run,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="report only (the default; kept as an explicit alias)")
    parser.add_argument("--apply", action="store_true",
                        help="send SIGTERM to stale gateways (default: report only)")
    parser.add_argument("--proc", type=Path, default=DEFAULT_PROC,
                        help=argparse.SUPPRESS)
    parser.add_argument("--grace", type=float, default=DEFAULT_GRACE_SECONDS,
                        help="minimum age in seconds before reaping (default: 300)")
    args = parser.parse_args(argv)
    dry_run = not args.apply or args.dry_run
    print(json.dumps(sweep(args.proc, args.grace, dry_run=dry_run),
                     indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
