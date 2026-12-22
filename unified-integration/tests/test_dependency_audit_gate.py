"""pip_audit_gate.py tolerates only reviewed, still-unfixed advisories."""
import ast
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_DIR = TESTS_DIR.parents[1]
sys.path.insert(0, str(REPO_DIR / "unified-integration" / "scripts"))

import pip_audit_gate as gate  # noqa: E402

ENTRY = {"package": "pillow", "ids": ["GHSA-x", "CVE-1"],
         "reviewed": "2026-12-22", "reason": "unreachable"}


def report(*vulns, name="Pillow"):
    return {"dependencies": [
        {"name": "mcp", "version": "1.0", "vulns": []},
        {"name": name, "version": "13.0.0", "vulns": list(vulns)}]}


class EvaluateTests(unittest.TestCase):
    def test_accepted_unfixed_advisory_passes_by_alias(self):
        failures, notices = gate.evaluate(
            {"lock": report({"id": "CVE-1", "aliases": ["GHSA-x"], "fix_versions": []})},
            [ENTRY])
        self.assertEqual(failures, [])
        self.assertEqual(len(notices), 1)

    def test_unreviewed_advisory_fails(self):
        failures, _ = gate.evaluate(
            {"lock": report({"id": "CVE-2", "aliases": [], "fix_versions": ["14"]})},
            [ENTRY])
        self.assertTrue(any("not reviewed" in f for f in failures))

    def test_accepted_advisory_fails_once_a_fix_ships(self):
        failures, _ = gate.evaluate(
            {"lock": report({"id": "CVE-1", "aliases": [], "fix_versions": ["13.0.1"]})},
            [ENTRY])
        self.assertTrue(any("now has a fix (13.0.1)" in f for f in failures))

    def test_stale_acceptance_fails(self):
        failures, _ = gate.evaluate({"lock": report()}, [ENTRY])
        self.assertTrue(any("no longer reported" in f for f in failures))

    def test_acceptance_is_scoped_to_its_package(self):
        failures, _ = gate.evaluate(
            {"lock": report({"id": "CVE-1", "aliases": [], "fix_versions": []},
                            name="other")}, [ENTRY])
        self.assertTrue(any("not reviewed" in f for f in failures))

    def test_missing_json_report_fails_closed(self):
        done = subprocess.CompletedProcess([], 2, stdout="", stderr="boom\n")
        with mock.patch.object(gate.subprocess, "run", return_value=done), \
                mock.patch.object(gate.sys, "stderr"):
            with self.assertRaises(RuntimeError):
                gate.run_pip_audit("lock")


class AcceptedFileTests(unittest.TestCase):
    def test_every_entry_is_complete(self):
        entries = gate.load_accepted()
        for entry in entries:
            with self.subTest(entry=entry["ids"][0]):
                self.assertTrue(entry["reason"].strip())

    def test_incomplete_entry_is_rejected(self):
        bad = TESTS_DIR / "_accepted_tmp.json"
        bad.write_text(json.dumps({"advisories": [{"package": "x", "ids": ["A"]}]}))
        try:
            with self.assertRaises(ValueError):
                gate.load_accepted(bad)
        finally:
            bad.unlink()


class PillowReachabilityTests(unittest.TestCase):
    """GHSA-rr9w-vmjp-9cg9 lives in PIL.ImageMath; keep it unreachable."""

    def test_no_project_code_imports_imagemath(self):
        tracked = subprocess.run(
            ["git", "ls-files", "*.py"], cwd=REPO_DIR, capture_output=True,
            text=True, check=False).stdout.split()
        if not tracked:
            self.skipTest("not a git checkout")
        offenders = []
        for rel in tracked:
            path = REPO_DIR / rel
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if "ImageMath" not in source:
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                offenders.append(rel)
                continue
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module] + [a.name for a in node.names]
                elif isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.Attribute):
                    names = [node.attr]
                if any(n.split(".")[-1] == "ImageMath" for n in names):
                    offenders.append(rel)
                    break
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
