"""Audit regressions for native host config helpers (native-1 .. native-9)."""

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from helpers import UI_DIR

sys.path.insert(0, str(UI_DIR / "scripts"))
import native_config  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "native_integration_audit", UI_DIR / "scripts/native-integration.py")
native_integration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(native_integration)


class NativeAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ae-audit-native-")
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    # native-1
    def test_large_strict_json_is_fast(self):
        path = self.dir / "big.json"
        path.write_text(json.dumps({"p": {str(i): {"h": "x" * 50} for i in range(20000)}}))
        start = time.monotonic()
        doc = native_config.read_json(path)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(len(doc["p"]), 20000)

    def test_jsonc_fallback_still_works(self):
        path = self.dir / "o.jsonc"
        path.write_text('{\n // c\n "a": 1,\n}\n')
        self.assertEqual(native_config.read_json(path), {"a": 1})

    # native-3
    def test_blank_json_is_empty_document(self):
        for text in ("", "  \n"):
            path = self.dir / "blank.json"
            path.write_text(text)
            self.assertEqual(native_config.read_json(path), {})
        path.write_text("[1]")
        with self.assertRaises(ValueError):
            native_config.read_json(path)

    # native-2
    def test_env_dir_ignores_empty_and_relative(self):
        default = self.dir / "d"
        with mock.patch.dict(os.environ, {"X_DIR": ""}):
            self.assertEqual(native_integration.env_dir("X_DIR", default), default)
        with mock.patch.dict(os.environ, {"X_DIR": "rel/path"}):
            self.assertEqual(native_integration.env_dir("X_DIR", default, absolute=True), default)
            self.assertEqual(native_integration.env_dir("X_DIR", default), Path("rel/path"))
        with mock.patch.dict(os.environ, {"X_DIR": str(self.dir / "abs")}):
            self.assertEqual(native_integration.env_dir("X_DIR", default, absolute=True),
                             self.dir / "abs")

    # native-4
    def test_write_preserves_mode(self):
        path = self.dir / "c.json"
        path.write_text("{}\n")
        path.chmod(0o664)
        native_config.write_json(path, {"a": 1})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o664)
        new = self.dir / "new.json"
        native_config.write_json(new, {"a": 1})
        self.assertEqual(stat.S_IMODE(new.stat().st_mode), 0o600)

    # native-7
    def test_unknown_user_tilde_is_not_managed(self):
        self.assertFalse(native_config.managed_integration_path("~nosuchuserzz/x", "skills"))

    # native-8
    def test_crlf_is_preserved(self):
        path = self.dir / "AGENTS.md"
        path.write_bytes(b"line1\r\nline2\r\n")
        native_config.merge_instructions(path, "hello")
        data = path.read_bytes()
        self.assertTrue(data.startswith(b"line1\r\nline2\r\n"))
        before = data
        native_config.merge_instructions(path, "hello")
        self.assertEqual(path.read_bytes(), before)

    # native-9
    def test_concurrent_change_is_not_overwritten(self):
        path = self.dir / "claude.json"
        path.write_text('{"a": 1}\n')
        doc = native_config.read_json(path)
        time.sleep(0.01)
        path.write_text('{"a": 1, "history": [1, 2]}\n')
        doc["mcp"] = True
        with self.assertRaises(native_config.ConfigChanged):
            native_config.write_json(path, doc)
        self.assertIn("history", path.read_text())

    def test_update_json_retries_after_concurrent_change(self):
        path = self.dir / "claude.json"
        path.write_text('{"a": 1}\n')
        calls = []

        def edit(doc):
            if not calls:
                path.write_text('{"a": 1, "history": 1}\n')
            calls.append(1)
            doc["mcp"] = True

        native_integration.update_json(path, edit)
        final = json.loads(path.read_text())
        self.assertEqual(final, {"a": 1, "history": 1, "mcp": True})

    # native-5 / native-6 helpers
    def test_comment_detection_ignores_urls_in_strings(self):
        self.assertFalse(native_integration.has_jsonc_comments('{"$schema": "https://x/y"}'))
        self.assertTrue(native_integration.has_jsonc_comments('{"a": 1} // c'))
        self.assertTrue(native_integration.has_jsonc_comments('/* c */ {"a": "//"}'))

    def _run_opencode(self, config_text, name="opencode.json", extra_env=None):
        home = self.dir / "home"
        cfg = home / ".config/opencode"
        cfg.mkdir(parents=True)
        (cfg / name).write_text(config_text)
        env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
               "AGENT_ENHANCEMENTS_STATE_DIR": str(home / "ae-state"),
               "AGENT_MEMORY_ROOT": str(home / "memory"),
               "AGENT_ENHANCEMENTS_API_FILE": str(home / "api.json"),
               "PATH": str(self.dir / "nobin"), **(extra_env or {})}
        proc = subprocess.run(
            [sys.executable, str(UI_DIR / "scripts/native-integration.py"), "--agent", "opencode"],
            env=env, cwd=str(self.dir), capture_output=True, text=True, timeout=120)
        return proc, cfg / name

    # native-5
    def test_opencode_rejects_non_list_values(self):
        proc, path = self._run_opencode('{"instructions": "my/RULES.md"}')
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("instructions must be a list", proc.stderr)
        self.assertEqual(json.loads(path.read_text()), {"instructions": "my/RULES.md"})

    def test_opencode_does_not_add_skills_key(self):
        proc, path = self._run_opencode("{}")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("skills", json.loads(path.read_text()))

    # native-2
    def test_empty_xdg_config_home_does_not_write_into_cwd(self):
        proc, path = self._run_opencode("{}", extra_env={"XDG_CONFIG_HOME": ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((self.dir / "opencode").exists())
        self.assertIn("mcp", json.loads(path.read_text()))


if __name__ == "__main__":
    unittest.main()
