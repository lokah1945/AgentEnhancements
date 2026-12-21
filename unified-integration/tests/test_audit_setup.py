"""Regression tests for the setup-area audit (launcher, hooks, generators).

Hermetic: temp HOME and directories only, no network, setup.sh is never run
against the real HOME (only individual functions in a disposable copy).
"""
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from helpers import UI_DIR

SETUP = (UI_DIR / "setup.sh").read_text()
AGENTS = ["claude-code", "codex", "copilot", "cursor", "gemini-cli",
          "hermes", "kiro", "opencode", "windsurf"]


def heredoc(marker, terminator="EOF"):
    start = SETUP.index(marker) + len(marker)
    end = SETUP.index("\n" + terminator + "\n", start) + 1
    return SETUP[start:end]


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("AGENT_ENHANCEMENTS_") and k not in
           ("AGENT_MEMORY_ROOT", "HEADROOM_BIN", "TASK_OBSERVER_WORKSPACE")}
    env.update(extra)
    return env


class TmpCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ae audit setup ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()


class GeneratedFilesInSyncTests(unittest.TestCase):
    """A second setup run must not dirty the tree: committed copies == generator."""

    def test_launcher_matches_generator(self):
        self.assertEqual((UI_DIR / "launch-agent.sh").read_text(),
                         heredoc('cat > "$UNIFIED_DIR/launch-agent.sh" << \'EOF\'\n'))

    def test_memory_cli_matches_generator(self):
        self.assertEqual((UI_DIR / "scripts/memory.py").read_text(),
                         heredoc('cat > "$UNIFIED_DIR/scripts/memory.py" << \'EOF\'\n'))

    def test_compress_wrapper_matches_generator(self):
        self.assertEqual((UI_DIR / "compression/compress.sh").read_text(),
                         heredoc('cat > "$COMPRESSION_DIR/compress.sh" << \'EOF\'\n'))

    def test_memory_hooks_match_generator(self):
        template = heredoc(
            'cat > "$MEMORY_DIR/hooks/${agent}-memory-hook.py" << \'PYEOF\'\n', "PYEOF")
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assertEqual(
                    (UI_DIR / f"memory/hooks/{agent}-memory-hook.py").read_text(),
                    template.replace("AGENT_PLACEHOLDER", agent))


class LauncherTests(TmpCase):
    def setUp(self):
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "claude"
        stub.write_text('#!/bin/sh\necho "AGENT-RAN $*"\n')
        stub.chmod(0o755)
        self.env = clean_env(
            HOME=str(self.home),
            PATH=os.pathsep.join([str(self.bin), str(Path(sys.executable).parent),
                                  os.environ["PATH"]]),
            AGENT_ENHANCEMENTS_STATE_DIR=str(self.root / "state"))

    def launch(self, script, *args, env=None):
        return subprocess.run([str(script), *args], env=env or self.env,
                              capture_output=True, text=True, timeout=60)

    def test_symlinked_launcher_resolves_real_directory(self):
        link_dir = self.root / "usr-local-bin"
        link_dir.mkdir()
        link = link_dir / "agent-enhanced"
        link.symlink_to(UI_DIR / "launch-agent.sh")
        # also a chain of relative links
        chain = link_dir / "ae"
        chain.symlink_to("agent-enhanced")
        for entry in (link, chain):
            with self.subTest(entry=entry.name):
                result = self.launch(entry, "claude-code", "hi")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("project_paths.py unavailable", result.stderr)
                # setup-3: only the agent's own output reaches stdout
                self.assertEqual(result.stdout, "AGENT-RAN hi\n")

    def fake_tree(self, project_paths_body):
        unified = self.root / "fake" / "unified-integration"
        (unified / "scripts").mkdir(parents=True)
        shutil.copy(UI_DIR / "launch-agent.sh", unified / "launch-agent.sh")
        (unified / "scripts/project_paths.py").write_text(project_paths_body)
        return unified / "launch-agent.sh"

    def test_fallback_path_never_evals_error_text(self):
        launcher = self.fake_tree(
            'import sys\nprint("Traceback (most recent call last): it\'s \\"broken", '
            'file=sys.stderr)\nsys.exit(1)\n')
        result = self.launch(launcher, "claude-code", "hi")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("using minimal local environment", result.stderr)
        self.assertEqual(result.stdout, "AGENT-RAN hi\n")

    def test_invalid_state_dir_error_still_fails_closed(self):
        launcher = self.fake_tree(
            'import sys\nprint("AE installation requires an absolute path", file=sys.stderr)\n'
            'sys.exit(1)\n')
        result = self.launch(launcher, "claude-code", "hi")
        self.assertEqual(result.returncode, 1)
        self.assertIn("AE state environment unavailable", result.stderr)

    def test_stderr_warnings_on_success_are_not_eval_ed(self):
        launcher = self.fake_tree(
            'import sys\nprint("export AE_PROBE=ok")\n'
            'print("DeprecationWarning: it\'s unbalanced (", file=sys.stderr)\n')
        result = self.launch(launcher, "claude-code", "hi")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DeprecationWarning", result.stderr)
        self.assertEqual(result.stdout, "AGENT-RAN hi\n")


class SymlinkResolutionTests(TmpCase):
    def test_compress_wrapper_works_through_symlink(self):
        link = self.root / "compress-link"
        link.symlink_to(UI_DIR / "compression/compress.sh")
        result = subprocess.run([str(link), "-", "generic"], input="hello\nworld\n",
                                env=clean_env(HOME=str(self.home)),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("hello", result.stdout)

    def test_update_skills_default_base_dir_through_symlink(self):
        text = (UI_DIR / "update-skills.sh").read_text()
        head = text[:text.index('UNIFIED_DIR="$BASE_DIR/unified-integration"')]
        script = self.root / "repo/unified-integration/probe.sh"
        script.parent.mkdir(parents=True)
        script.write_text(head + 'echo "$BASE_DIR"\n')
        script.chmod(0o755)
        link = self.root / "elsewhere/probe-link"
        link.parent.mkdir()
        link.symlink_to(script)
        result = subprocess.run(["bash", str(link)], env=clean_env(HOME=str(self.home)),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.root / "repo"))

    def test_setup_resolves_symlink_before_deriving_base_dir(self):
        self.assertIn('SCRIPT_SOURCE_DIR="$(cd "$(dirname "$_ae_src")" && pwd)"', SETUP)
        self.assertIn("while [ -L \"$_ae_src\" ]", SETUP)


class SetupPortabilityTests(unittest.TestCase):
    def test_globstar_is_optional_and_empty_agent_arrays_are_guarded(self):
        self.assertNotRegex(SETUP, r"(?m)^shopt -s globstar nullglob")
        self.assertIn("shopt -s globstar 2>/dev/null", SETUP)
        self.assertNotIn('in "${AGENTS[@]}"; do', SETUP)
        self.assertNotIn('("${selected[@]}")', SETUP)


class MemoryHookTests(TmpCase):
    def hook(self, *args, status=0):
        env = clean_env(HOME=str(self.home),
                        AGENT_ENHANCEMENTS_STATE_DIR=str(self.root / "state"),
                        AGENT_MEMORY_ROOT=str(self.root / "memory"))
        result = subprocess.run(
            [sys.executable, str(UI_DIR / "memory/hooks/codex-memory-hook.py"), *args],
            env=env, cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout

    def test_empty_project_placeholder_means_default_project(self):
        self.hook("save", "tkey", "tval", "session_context", "", "3")
        self.assertEqual(self.hook("load", "tkey"), "tval\n")
        self.assertEqual(self.hook("load", "tkey", "session_context", ""), "tval\n")
        self.assertIn("tkey", self.hook("list", "session_context", ""))
        db = sqlite3.connect(self.root / "memory/memory.db")
        rows = db.execute("select project, expires_at from memories where key='tkey'").fetchall()
        db.close()
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0][0], "")
        self.assertIsNotNone(rows[0][1])
        self.assertIn("Deleted", self.hook("delete", "tkey", "session_context", ""))

    def test_load_returns_empty_stored_value_like_memory_py(self):
        self.hook("save", "empty", "")
        self.assertEqual(self.hook("load", "empty"), "\n")


class CursorSettingsCleanupTests(TmpCase):
    def run_cursor(self):
        source = SETUP.rsplit('\nmain "$@"', 1)[0]
        repo = self.root / "repo" / "unified-integration"
        repo.mkdir(parents=True)
        (repo / "setup.sh").write_text(source + "\ncreate_cursor_config\n")
        env = clean_env(HOME=str(self.home), AGENT_ENHANCEMENTS_BASE_DIR=str(self.root / "repo"),
                        PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        return subprocess.run(["bash", str(repo / "setup.sh")], env=env,
                              capture_output=True, text=True, timeout=60)

    def settings(self):
        path = self.home / ".cursor/settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_jsonc_settings_do_not_abort_setup_and_stay_untouched(self):
        path = self.settings()
        original = '{\n  // my editor\n  "systemPrompt": "mine",\n  "skills": 1,\n}\n'
        path.write_text(original)
        result = self.run_cursor()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(path.read_text(), original)
        self.assertTrue((self.home / ".cursor/rules/agent-enhancements.mdc").exists())

    def test_foreign_system_prompt_key_is_not_removed(self):
        path = self.settings()
        original = json.dumps({"systemPrompt": "be nice", "skills": {"a": 1}})
        path.write_text(original)
        self.assertEqual(self.run_cursor().returncode, 0)
        self.assertEqual(path.read_text(), original)

    def test_legacy_keys_are_removed_with_backup(self):
        path = self.settings()
        legacy = {"systemPrompt": "@/x/unified-integration/prompts/cursor-system-prompt.txt",
                  "skills": {"autoLoad": True}, "editor.fontSize": 14}
        path.write_text(json.dumps(legacy))
        result = self.run_cursor()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(path.read_text()), {"editor.fontSize": 14})
        backup = path.with_name("settings.json.agentenhancements.bak")
        self.assertEqual(json.loads(backup.read_text()), legacy)


class QuotedInstallPathTests(TmpCase):
    def test_rules_quote_install_path_with_spaces(self):
        source = SETUP.rsplit('\nmain "$@"', 1)[0]
        repo = self.root / "my repo" / "unified-integration"
        repo.mkdir(parents=True)
        (repo / "setup.sh").write_text(
            source + "\ncreate_cursor_config\ncreate_gemini_config\ncreate_windsurf_config\n")
        env = clean_env(HOME=str(self.home),
                        AGENT_ENHANCEMENTS_BASE_DIR=str(self.root / "my repo"),
                        PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        result = subprocess.run(["bash", str(repo / "setup.sh")], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        escaped = str(repo).replace(" ", "\\ ")
        for rel in (".cursor/rules/agent-enhancements.mdc", ".gemini/GEMINI.md",
                    ".codeium/windsurf/rules/agent-enhancements.md"):
            with self.subTest(rel=rel):
                text = (self.home / rel).read_text()
                self.assertIn("python3 " + escaped + "/scripts/load-skills.py", text)
                self.assertIn(escaped + "/compression/compress.sh", text)
                self.assertNotRegex(text, re.escape("python3 " + str(repo)))


if __name__ == "__main__":
    unittest.main()
