"""Orphan gateway detection: sweep stale servers without touching live hosts."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import UI_DIR, load_module

SCRIPTS = UI_DIR / "scripts"


class GatewayCleanupTests(unittest.TestCase):
    """A fake /proc tree keeps these tests independent of real processes."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ae-proc-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "proc"
        self.root.mkdir()
        self.cleanup = load_module("gateway_cleanup", SCRIPTS / "gateway_cleanup.py")

    def make_process(self, pid: int, ppid: int, command: str = "/venv/python3 /repo/unified-integration/mcp-servers/gateway.py") -> None:
        folder = self.root / str(pid)
        folder.mkdir()
        (folder / "stat").write_text(f"{pid} (python3) S {ppid} 0 0 0 0 0\n")
        (folder / "cmdline").write_bytes(command.replace(" ", "\0").encode() + b"\0")
        if ppid not in (0, 1):
            (self.root / str(ppid)).mkdir(exist_ok=True)

    def test_parent_alive_is_false_for_reparented_process(self) -> None:
        self.make_process(100, 1)
        self.assertFalse(self.cleanup.parent_alive(self.root, 100))

    def test_parent_alive_is_true_while_host_alive(self) -> None:
        self.make_process(100, 999)
        self.assertTrue(self.cleanup.parent_alive(self.root, 100))

    def test_parent_alive_is_conservative_without_proc(self) -> None:
        missing = self.root / "missing"
        self.assertTrue(self.cleanup.parent_alive(missing, 100))

    def test_sweep_dry_run_reports_only_stale_gateways(self) -> None:
        self.make_process(100, 1)
        self.make_process(200, 999)
        with patch.object(self.cleanup.os, "kill") as kill:
            report = self.cleanup.sweep(self.root, grace_seconds=0, dry_run=True)
            self.assertEqual(report["stale"], [100])
            self.assertEqual(report["kept"], [200])
            kill.assert_not_called()

    def test_sweep_apply_signals_only_stale_gateways(self) -> None:
        self.make_process(100, 1)
        self.make_process(200, 999)
        with patch.object(self.cleanup.os, "kill") as kill:
            report = self.cleanup.sweep(self.root, grace_seconds=0, dry_run=False)
            self.assertEqual(report["terminated"], [100])
            kill.assert_called_once_with(100, self.cleanup.signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
