"""Single-source-of-truth guard for files setup.sh used to regenerate.

Committed files (scripts/memory.py, compress.py, load-skills.py,
launch-agent.sh, memory/*, compression/*, ...) are the only source: setup.sh
must not embed copies of them (that dual source of truth once silently
reverted a fix). The nine per-agent memory hooks are rendered from the
committed memory-hook.{py,sh}.template and must equal that render; setup's
generation step must be idempotent.
"""
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import UI_DIR, REPO_DIR, isolate_host_environment

SETUP = UI_DIR / "setup.sh"
HOOKS = UI_DIR / "memory" / "hooks"
BASH = shutil.which("bash") or "/bin/bash"

AGENTS = ["claude-code", "codex", "opencode", "cursor", "gemini-cli",
          "windsurf", "copilot", "kiro", "hermes"]

COMMITTED = {
    "scripts/memory.py": True,
    "scripts/compress.py": True,
    "scripts/load-skills.py": True,
    "launch-agent.sh": True,
    "compression/compress.sh": True,
    "compression/config.yaml": False,
    "memory/init-memory.sh": True,
    "memory/config.yaml": False,
    "skills/README.md": False,
    "prompts/universal-system-prompt.txt": False,
}


def render(template: Path, agent: str) -> bytes:
    return template.read_bytes().replace(b"AGENT_PLACEHOLDER", agent.encode())


def tree_digest(root: Path) -> dict:
    digest = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            digest[str(path.relative_to(root))] = (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                stat.S_IMODE(path.stat().st_mode))
    return digest


def setup_function_block() -> str:
    """The helper functions setup.sh uses for committed artifacts."""
    src = SETUP.read_text()
    match = re.search(r"^AE_MEMORY_HOOK_AGENTS=.*?(?=^# Detect which agents)",
                      src, re.DOTALL | re.MULTILINE)
    assert match, "committed-artifact helpers not found in setup.sh"
    return match.group(0)


class NoEmbeddedCopiesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = SETUP.read_text()

    def test_committed_files_are_tracked(self):
        tracked = subprocess.run(
            ["git", "ls-files", "--", *COMMITTED], cwd=UI_DIR,
            capture_output=True, text=True).stdout.split()
        if not tracked and not (REPO_DIR / ".git").exists():
            self.skipTest("not a git checkout")
        self.assertEqual(sorted(tracked), sorted(COMMITTED))

    def test_setup_does_not_write_committed_files_from_heredocs(self):
        names = [Path(rel).name for rel in COMMITTED] + [
            f"{agent}-memory-hook" for agent in AGENTS] + ["-memory-hook."]
        for m in re.finditer(r"(cat|tee)\b[^\n]*?>[^\n]*<<-?\s*['\"]?\w+", self.src):
            line = m.group(0)
            for name in names:
                self.assertNotIn(name, line, f"setup.sh embeds a copy: {line}")

    def test_no_embedded_python_or_hook_bodies(self):
        for needle in ("AGENT_PLACEHOLDER\nThis script", "class AgentMemory",
                       "def delete_memory", "def create_memory", "#!/usr/bin/env python3"):
            self.assertNotIn(needle, self.src)
        # AGENT_PLACEHOLDER only appears in the template renderer.
        for line in self.src.splitlines():
            if "AGENT_PLACEHOLDER" in line and not line.lstrip().startswith("#"):
                self.assertIn("sed ", line)

    def test_setup_verifies_every_committed_file(self):
        for rel, needs_exec in COMMITTED.items():
            if rel.startswith(("skills/", "prompts/", "memory/", "compression/")):
                var = {"skills": "$SKILLS_DIR", "prompts": "$UNIFIED_DIR/prompts",
                       "memory": "$MEMORY_DIR", "compression": "$COMPRESSION_DIR"}[rel.split("/")[0]]
                path = f"{var}/{rel.split('/', 1)[1]}"
            else:
                path = f"$UNIFIED_DIR/{rel}"
            suffix = " exec" if needs_exec else ""
            self.assertIn(f'require_committed_file "{path}"{suffix}', self.src, rel)


class CommittedFileTests(unittest.TestCase):
    def test_committed_files_exist_and_are_executable(self):
        for rel, needs_exec in COMMITTED.items():
            path = UI_DIR / rel
            self.assertTrue(path.is_file(), rel)
            if needs_exec:
                self.assertTrue(os.access(path, os.X_OK), f"{rel} must be executable")

    def test_no_mojibake_in_skills_readme(self):
        self.assertNotIn("�", (UI_DIR / "skills" / "README.md").read_text())


class HookTemplateTests(unittest.TestCase):
    def test_hooks_equal_template_render(self):
        for ext in ("py", "sh"):
            template = HOOKS / f"memory-hook.{ext}.template"
            self.assertTrue(template.is_file())
            for agent in AGENTS:
                with self.subTest(agent=agent, ext=ext):
                    target = HOOKS / f"{agent}-memory-hook.{ext}"
                    self.assertEqual(
                        target.read_bytes(), render(template, agent),
                        f"{target.name} drifted from {template.name}; edit the "
                        "template and re-run setup (never edit the hook directly)")
                    self.assertTrue(os.access(target, os.X_OK))
                    self.assertNotIn(b"AGENT_PLACEHOLDER", target.read_bytes())

    def test_no_unexpected_hook_files(self):
        expected = {f"{a}-memory-hook.{e}" for a in AGENTS for e in ("py", "sh")}
        expected |= {"memory-hook.py.template", "memory-hook.sh.template"}
        actual = {p.name for p in HOOKS.iterdir() if p.name != "__pycache__"}
        self.assertEqual(actual, expected)

    def test_template_is_not_executable_nor_globbed_as_hook(self):
        for ext in ("py", "sh"):
            self.assertFalse(os.access(HOOKS / f"memory-hook.{ext}.template", os.X_OK))


class SetupGenerationStepTests(unittest.TestCase):
    """Run setup's artifact step twice in an isolated HOME and work tree."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.unified = self.root / "unified-integration"
        for rel in list(COMMITTED) + ["launch-agent.sh"]:
            dst = self.unified / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(UI_DIR / rel, dst)
        shutil.copytree(HOOKS, self.unified / "memory" / "hooks",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.env = dict(os.environ)
        isolate_host_environment(self.env)
        home = self.root / "h"
        (home / ".config").mkdir(parents=True)
        self.env.update({
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "AGENT_ENHANCEMENTS_BUILD_HEADROOM": "0",
        })

    def step(self, *extra, agents="") -> subprocess.CompletedProcess:
        script = f'''set -euo pipefail
UNIFIED_DIR="{self.unified}"
MEMORY_DIR="$UNIFIED_DIR/memory"
COMPRESSION_DIR="$UNIFIED_DIR/compression"
SKILLS_DIR="$UNIFIED_DIR/skills"
AGENTS=({agents})
log_error() {{ echo "$1" >&2; }}
{setup_function_block()}
sync_memory_hooks
require_committed_file "$MEMORY_DIR/config.yaml"
require_committed_file "$MEMORY_DIR/init-memory.sh" exec
require_committed_file "$COMPRESSION_DIR/compress.sh" exec
require_committed_file "$UNIFIED_DIR/launch-agent.sh" exec
require_committed_file "$UNIFIED_DIR/scripts/load-skills.py" exec
require_committed_file "$UNIFIED_DIR/scripts/memory.py" exec
require_committed_file "$UNIFIED_DIR/scripts/compress.py" exec
'''
        return subprocess.run([BASH, "-c", script], env=self.env, cwd=self.root,
                              capture_output=True, text=True, timeout=60)

    def test_two_runs_change_no_tracked_file(self):
        before = tree_digest(self.unified)
        first = self.step()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(tree_digest(self.unified), before)
        second = self.step()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(tree_digest(self.unified), before)
        self.assertEqual([p.name for p in (self.unified / "memory" / "hooks").glob(".*")], [])

    def test_drifted_hook_is_restored_from_template_atomically(self):
        victim = self.unified / "memory" / "hooks" / "codex-memory-hook.py"
        good = victim.read_bytes()
        victim.write_bytes(b"#!/usr/bin/env python3\nprint('stale')\n")
        victim.chmod(0o644)
        result = self.step()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(victim.read_bytes(), good)
        self.assertTrue(os.access(victim, os.X_OK))
        self.assertEqual([p.name for p in victim.parent.glob(".*")], [])

    def test_missing_committed_file_fails_clearly_and_is_not_recreated(self):
        for rel in ("scripts/memory.py", "memory/hooks/memory-hook.py.template"):
            with self.subTest(rel=rel):
                path = self.unified / rel
                saved = path.read_bytes()
                path.unlink()
                result = self.step()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(path), result.stderr)
                self.assertFalse(path.exists())
                path.write_bytes(saved)
                path.chmod(0o755)

    def test_non_executable_committed_script_gets_chmod(self):
        path = self.unified / "scripts" / "compress.py"
        path.chmod(0o644)
        self.assertEqual(self.step().returncode, 0)
        self.assertTrue(os.access(path, os.X_OK))

    def test_detected_agent_gets_hooks_and_bad_name_is_rejected(self):
        result = self.step(agents="newagent")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.unified / "memory/hooks/newagent-memory-hook.py").is_file())
        result = self.step(agents="'bad/name'")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid agent name", result.stderr)


if __name__ == "__main__":
    unittest.main()
