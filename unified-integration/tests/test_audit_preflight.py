"""Audit regressions for the preflight area (adaptive_preflight, api_config).

Hermetic: temporary directories, loopback sockets only, no external network.
"""

import http.server
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import UI_DIR, load_module

SCRIPTS = UI_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS))
import api_config as api  # noqa: E402


class TempApiFile(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="ae-audit-pf-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "ui.api.json"
        env = patch.dict(os.environ, {"AGENT_ENHANCEMENTS_API_FILE": str(self.path)})
        env.start()
        self.addCleanup(env.stop)
        with api._pool_lock:
            api._rotation.clear()
            api._cooldown.clear()


class ConfigPathTests(TempApiFile):
    def test_empty_env_var_uses_the_default_path(self):
        with patch.dict(os.environ, {"AGENT_ENHANCEMENTS_API_FILE": ""}):
            self.assertEqual(api.config_path(), api.ROOT / "ui.api.json")

    def test_init_never_chmods_a_directory(self):
        target = self.root / "adir"
        target.mkdir()
        target.chmod(0o755)
        with patch.dict(os.environ, {"AGENT_ENHANCEMENTS_API_FILE": str(target)}):
            api.initialize()
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)

    def test_init_is_atomic_and_repairs_a_zero_byte_leftover(self):
        api.initialize()
        self.assertEqual(self.path.read_text(), api.TEMPLATE.read_text())
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.root.iterdir()], ["ui.api.json"])
        self.path.write_text("")
        api.initialize()
        self.assertEqual(self.path.read_text(), api.TEMPLATE.read_text())
        self.path.write_text('{"version": 2, "user": "edit"}')
        api.initialize()
        self.assertEqual(self.path.read_text(), '{"version": 2, "user": "edit"}')

    def test_init_does_not_leave_an_empty_file_when_the_template_is_unreadable(self):
        with patch.object(api, "TEMPLATE", self.root / "missing-template.json"):
            with self.assertRaises(OSError):
                api.initialize()
        self.assertFalse(self.path.exists())


class RedactTests(unittest.TestCase):
    def test_unterminated_pem_headers_are_not_quadratic(self):
        text = ("-----BEGIN PRIVATE KEY-----\n" + "x" * 20) * 4000
        started = time.monotonic()
        api.redact(text, {"api_keys": {}})
        self.assertLess(time.monotonic() - started, 5.0)

    def test_long_jwt_like_input_is_bounded(self):
        text = "eyJ-" * 50000
        started = time.monotonic()
        api.redact(text, {"api_keys": {}})
        self.assertLess(time.monotonic() - started, 5.0)

    def test_complete_pem_block_and_jwt_are_still_redacted(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nQUJD\nREVG\n-----END RSA PRIVATE KEY-----"
        self.assertEqual(api.redact("a " + pem + " b", {"api_keys": {}}), "a [redacted] b")
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlMTIz"
        self.assertEqual(api.redact(jwt, {"api_keys": {}}), "[redacted]")

    def test_prose_with_basic_or_bearer_keeps_its_words(self):
        cfg = {"api_keys": {}}
        self.assertEqual(api.redact("write a basic python parser with pytest", cfg),
                         "write a basic python parser with pytest")
        self.assertEqual(api.redact("Basic usage of the aws s3 cli", cfg),
                         "Basic usage of the aws s3 cli")

    def test_credential_shaped_bearer_and_basic_tokens_are_redacted(self):
        cfg = {"api_keys": {}}
        for text in ("Authorization: Bearer abc123def456", "Basic dXNlcjpwYXNzd29yZA==",
                     "bearer A1b2C3d4E5f6G7h8I9j0"):
            self.assertNotIn(text.split()[-1], api.redact(text, cfg))


class MigrateTests(TempApiFile):
    def test_infinity_in_legacy_model_json_does_not_crash(self):
        api.initialize()
        document = json.loads(self.path.read_text())
        document.pop("preflight", None)
        self.path.write_text(json.dumps(document))
        legacy = self.root / "legacy"
        legacy.mkdir()
        (legacy / "model.json").write_text('{"adaptive_preflight_mode": Infinity}')
        result = api.migrate(legacy_dir=legacy)
        self.assertEqual(result.get("legacy_model_json"), "imported")
        self.assertEqual(json.loads(self.path.read_text())["preflight"]["mode"], 0)


    def test_legacy_custom_endpoint_mode_migrates_to_mode2_section(self):
        api.initialize()
        document = json.loads(self.path.read_text())
        document.pop("preflight", None)
        self.path.write_text(json.dumps(document))
        legacy = self.root / "legacy"
        legacy.mkdir()
        (legacy / "model.json").write_text(json.dumps({
            "adaptive_preflight_mode": 2, "endpoint": "https://sel.invalid/v1",
            "sdk": "openai", "model": "m"}))
        api.migrate(legacy_dir=legacy)
        migrated = json.loads(self.path.read_text())
        self.assertEqual(migrated["preflight"], {"mode": 2})
        self.assertEqual(migrated["preflight_mode2"]["endpoint"], "https://sel.invalid/v1")
        self.assertEqual(migrated["preflight_mode2"]["api_key_ref"], "PREFLIGHT_API_KEY")

    def test_legacy_mode_one_or_zero_stays_disabled(self):
        api.initialize()
        document = json.loads(self.path.read_text())
        document.pop("preflight", None)
        self.path.write_text(json.dumps(document))
        legacy = self.root / "legacy"
        legacy.mkdir()
        (legacy / "model.json").write_text('{"adaptive_preflight_mode": 1}')
        api.migrate(legacy_dir=legacy)
        migrated = json.loads(self.path.read_text())
        self.assertEqual(migrated["preflight"], {"mode": 0})
        self.assertNotEqual(migrated["preflight_mode2"]["endpoint"], "https://sel.invalid/v1")


class RotationTests(TempApiFile):
    def test_rotation_advances_across_fresh_processes(self):
        config = {"api_keys": {"REF": ["k1", "k2", "k3"]}}
        picked = []
        for _ in range(4):
            with api._pool_lock:
                api._rotation.clear()  # a new hook process starts empty
            picked.append(api.select_key_across_processes("REF", config))
        self.assertEqual(picked, ["k1", "k2", "k3", "k1"])
        self.assertNotIn("k1", (self.root / ".ui-api-rotation.json").read_text())

    def test_single_key_and_unwritable_state_fall_back(self):
        self.assertEqual(api.select_key_across_processes("REF", {"api_keys": {"REF": ["only"]}}), "only")
        self.assertFalse((self.root / ".ui-api-rotation.json").exists())
        config = {"api_keys": {"REF": ["k1", "k2"]}}
        with api._pool_lock:
            api._rotation.clear()
        with patch.object(api, "_write_private_atomic", side_effect=OSError):
            self.assertEqual(api.select_key_across_processes("REF", config), "k1")


class _ProxyRecorder(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):  # noqa: N802
        type(self).seen.append(self.path)
        self.send_response(502)
        self.end_headers()

    do_POST = do_GET

    def log_message(self, *args):
        pass


class _Tags(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = json.dumps({"models": [{"name": "m:latest"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class LoopbackProxyTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module("adaptive_preflight_audit", SCRIPTS / "adaptive_preflight.py")
        self.servers = []
        for handler in (_ProxyRecorder, _Tags):
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers.append(server)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        _ProxyRecorder.seen = []
        proxy = f"http://127.0.0.1:{self.servers[0].server_port}"
        env = patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy})
        env.start()
        self.addCleanup(env.stop)
        for name in ("no_proxy", "NO_PROXY"):
            os.environ.pop(name, None)

    def test_mode3_readiness_bypasses_the_env_proxy(self):
        config = self.module.ModelConfig(
            mode=3, endpoint=f"http://127.0.0.1:{self.servers[1].server_port}", model="m")
        result = self.module.mode3_fast_readiness(config)
        self.assertTrue(result.success, result.message)
        self.assertEqual(_ProxyRecorder.seen, [])

    def test_loopback_post_bypasses_the_env_proxy(self):
        url = f"http://127.0.0.1:{self.servers[1].server_port}/x"
        with self.assertRaises(self.module.PreflightError):
            self.module._request_json(url, {}, {"p": 1}, 2.0)  # tags handler has no POST
        self.assertEqual(_ProxyRecorder.seen, [])

    def test_loopback_detection(self):
        for url in ("http://127.0.0.1:1/", "http://localhost/", "http://[::1]:5/"):
            self.assertTrue(self.module._is_loopback_url(url), url)
        for url in ("https://api.example.com/", "http://10.0.0.1/", "not a url"):
            self.assertFalse(self.module._is_loopback_url(url), url)


class SelectionDedupTests(unittest.TestCase):
    def test_duplicate_ids_are_rejected_not_collapsed(self):
        module = load_module("adaptive_preflight_dedup", SCRIPTS / "adaptive_preflight.py")
        ids = ["skill:a", "capability:memory"]
        with self.assertRaises(module.PreflightError) as caught:
            module.parse_selection({"decision": "selected",
                                    "ids": ["skill:a", "skill:a"]}, ids)
        self.assertEqual(caught.exception.code, "selection_invalid:duplicate_ids")
        selection = module.parse_selection(
            {"decision": "selected", "ids": ["skill:a", "capability:memory"]}, ids)
        self.assertEqual([i.id for i in selection.items], ids)
        self.assertTrue(all(i.required for i in selection.items))


class LaunchBlockerTests(unittest.TestCase):
    def test_unresolvable_entry_point_is_reported_not_raised(self):
        with patch.object(api.shutil, "which", side_effect=OSError(36, "File name too long")):
            self.assertEqual(api.external_launch_blocker(["x" * 5000]), "executable_not_installed")

    def test_valid_command_still_passes(self):
        self.assertEqual(api.external_launch_blocker([sys.executable, "-V"]), "")


if __name__ == "__main__":
    unittest.main()
