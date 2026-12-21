"""Audit regressions for scripts/task-observer.py (hermetic, temp dirs)."""

import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import UI_DIR, load_module

SCRIPT = UI_DIR / "scripts/task-observer.py"

ENTRY = """---
id: {id}
title: "{title}"
status: {status}
type: internal
skill: {skill}
target_file: []
---

body
"""


class ObserverAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.ws = base / "memory" / "task-observer"
        self.mod = load_module(
            "task_observer_audit_test", SCRIPT,
            env={"AGENT_MEMORY_ROOT": str(base / "memory")},
        )
        self.mod.bootstrap_workspace(self.ws)
        self.log = self.mod.log_dir(self.ws)

    def tearDown(self):
        self.tmp.cleanup()

    def _entry(self, n, status="open", skill="[foo]", title="t"):
        (self.log / f"{n:03d}-x.md").write_text(
            ENTRY.format(id=f"{n:03d}", status=status, skill=skill, title=title),
            encoding="utf-8",
        )

    def test_frontmatter_trailing_comment_stripped(self):
        self._entry(1, status="open            # open | actioned | declined",
                    skill="[foo]   # which skill")
        fm = self.mod._read_frontmatter(next(self.log.glob("001-*.md")))
        self.assertEqual(fm["status"], "open")
        self.assertEqual(fm["skill"], "[foo]")
        self.assertEqual(self.mod.status(self.ws)["open_observations"], 1)
        self.assertEqual(len(self.mod.lookup_skill(self.ws, "foo")["open_observations"]), 1)
        self.assertIn("foo", self.mod.review(self.ws)["open_by_skill"])

    def test_frontmatter_quoted_hash_kept(self):
        self._entry(1, title="fix #12 now")
        fm = self.mod._read_frontmatter(next(self.log.glob("001-*.md")))
        self.assertEqual(fm["title"], "fix #12 now")

    def test_status_survives_non_utf8_last_review(self):
        (self.mod.state_dir(self.ws) / "last-review-date.txt").write_bytes(b"\xff\xfe")
        info = self.mod.status(self.ws)
        self.assertIn("last_review", info)
        self.assertTrue(self.mod.bootstrap_context(self.ws, "claude"))

    def test_review_survives_non_utf8_pending(self):
        upd = self.mod.updates_dir(self.ws)
        upd.mkdir(parents=True, exist_ok=True)
        (upd / "PENDING.md").write_bytes(b"- \xff\xfe staged\n")
        self.assertEqual(len(self.mod.review(self.ws)["staged_candidates"]), 1)

    def test_card_shows_newest_and_counts_omitted(self):
        for n in range(1, 9):
            self._entry(n, title=f"obs{n}")
        self._entry(9, status="actioned", title="obs9")
        ctx = self.mod.bootstrap_context(self.ws, "claude")
        self.assertIn("obs8", ctx)
        self.assertNotIn("obs1:", ctx)
        self.assertNotIn("obs9", ctx)
        self.assertIn("(3 older open entries omitted", ctx)

    def test_card_no_omission_line_when_all_fit(self):
        for n in range(1, 5):
            self._entry(n)
        self._entry(5, status="actioned")
        self._entry(6, status="actioned")
        ctx = self.mod.bootstrap_context(self.ws, "claude")
        self.assertNotIn("omitted", ctx)

    def test_card_command_is_shell_quoted(self):
        weird = Path(self.tmp.name) / "my ws" / "it's"
        self.mod.bootstrap_workspace(weird)
        ctx = self.mod.bootstrap_context(weird, "claude")
        cmd = next(l for l in ctx.splitlines() if l.startswith("python3 "))
        words = shlex.split(cmd)
        self.assertEqual(words[1], str(SCRIPT.resolve()))
        self.assertEqual(words[words.index("--workspace") + 1], str(weird))

    def test_rejected_skill_name_is_reported(self):
        out = self.mod.log_observation(
            self.ws, title="t", issue="i", improvement="", principle="p",
            skill=["a", "superpowers:brainstorming"],
        )
        self.assertTrue(out.startswith("observation written"), out)
        self.assertIn("superpowers:brainstorming", out)
        self.assertIn("warning", out)

    def test_valid_skill_names_give_no_warning(self):
        out = self.mod.log_observation(
            self.ws, title="t", issue="i", improvement="", principle="p",
            skill=["a", "b"],
        )
        self.assertNotIn("warning", out)

    def test_checkpoints_append_per_stop_and_rotate(self):
        cp = self.mod.state_dir(self.ws) / "checkpoints.log"
        self.mod.stop_backstop(self.ws, "s1")
        self.mod.stop_backstop(self.ws, "s1")
        # One line per Stop event (test_native_automation pins this).
        self.assertEqual(len(cp.read_text().splitlines()), 2)
        cp.write_text("".join(f"old line {i} " + "x" * 200 + "\n" for i in range(3000)))
        self.assertGreater(cp.stat().st_size, self.mod._CHECKPOINT_MAX_BYTES)
        self.mod.stop_backstop(self.ws, "s3")
        lines = cp.read_text().splitlines()
        self.assertLessEqual(len(lines), self.mod._CHECKPOINT_KEEP_LINES + 1)
        self.assertIn("session=s3", lines[-1])
        self.assertEqual(sorted(p.name for p in cp.parent.glob("checkpoints.log.*")), [])


if __name__ == "__main__":
    unittest.main()
