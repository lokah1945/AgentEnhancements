#!/usr/bin/env python3
"""Run pip-audit on hash-pinned locks and fail on any unreviewed advisory.

An advisory listed in unified-integration/accepted-advisories.json passes
only while upstream has no fixed release. The gate fails when:

* pip-audit reports an advisory that is not listed;
* a listed advisory gains a fix version (upgrade the lock, drop the entry);
* a listed advisory no longer appears in any audited lock (drop the entry);
* pip-audit does not produce a readable JSON report.

Usage: pip_audit_gate.py LOCK [LOCK ...]
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ACCEPTED_FILE = ROOT / "unified-integration" / "accepted-advisories.json"
REQUIRED_FIELDS = ("package", "ids", "reviewed", "reason")


def load_accepted(path: Path = ACCEPTED_FILE) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get("advisories")
    if not isinstance(entries, list):
        raise ValueError(f"{path}: 'advisories' must be a list")
    for entry in entries:
        missing = [f for f in REQUIRED_FIELDS if not entry.get(f)]
        if missing:
            raise ValueError(f"{path}: entry {entry!r} lacks {', '.join(missing)}")
        if not isinstance(entry["ids"], list):
            raise ValueError(f"{path}: 'ids' must be a list in {entry!r}")
    return entries


def run_pip_audit(lock: str) -> dict:
    cmd = [sys.executable, "-m", "pip_audit", "--progress-spinner", "off",
           "--require-hashes", "--disable-pip", "--format", "json", "-r", lock]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    # Exit status 1 also means "vulnerabilities found"; the JSON decides.
    try:
        report = json.loads(proc.stdout)
        report["dependencies"]
    except (ValueError, KeyError, TypeError):
        sys.stderr.write(proc.stderr)
        raise RuntimeError(f"pip-audit gave no JSON report for {lock} "
                           f"(exit {proc.returncode})") from None
    return report


def _match(entries: list[dict], package: str, vuln: dict) -> dict | None:
    ids = {vuln.get("id"), *(vuln.get("aliases") or [])}
    for entry in entries:
        if entry["package"].lower() == package.lower() and ids & set(entry["ids"]):
            return entry
    return None


def evaluate(reports: dict[str, dict], entries: list[dict]) -> tuple[list[str], list[str]]:
    """Return (failures, notices) for pip-audit reports keyed by lock path."""
    failures: list[str] = []
    notices: list[str] = []
    used: set[int] = set()
    for lock, report in reports.items():
        for dep in report["dependencies"]:
            for vuln in dep.get("vulns") or []:
                label = f"{lock}: {dep['name']} {dep.get('version', '?')} {vuln.get('id')}"
                entry = _match(entries, dep["name"], vuln)
                if entry is None:
                    fixes = ", ".join(vuln.get("fix_versions") or []) or "none yet"
                    failures.append(f"{label} is not reviewed (fix versions: {fixes})")
                    continue
                used.add(id(entry))
                if vuln.get("fix_versions"):
                    failures.append(
                        f"{label} now has a fix ({', '.join(vuln['fix_versions'])}): "
                        "upgrade the lock and remove the accepted entry")
                else:
                    notices.append(f"{label} accepted, no fix released: {entry['reason']}")
    for entry in entries:
        if id(entry) not in used:
            failures.append(f"accepted advisory {entry['ids'][0]} ({entry['package']}) "
                            "no longer reported: remove it from accepted-advisories.json")
    return failures, notices


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    entries = load_accepted()
    reports = {lock: run_pip_audit(lock) for lock in argv}
    failures, notices = evaluate(reports, entries)
    for line in notices:
        print(f"::notice::{line}")
    for line in failures:
        print(f"::error::{line}")
    if not failures:
        print(f"pip-audit gate passed for {', '.join(argv)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
