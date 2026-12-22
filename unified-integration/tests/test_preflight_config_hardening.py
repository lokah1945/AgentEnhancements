#!/usr/bin/env python3
"""Adaptive preflight configuration hardening (CONTRACT 8.5, version 2.5).

Consolidates the one-off adversarial probes that used to live at the
checkout root: the Mode 3 loopback origin matrix, Mode 2/3 settings that
must fail closed, numeric edge cases that must clamp, and the guarantee
that an invalid Mode 2 origin never receives a key. Hermetic: no network,
no real ui.api.json, no lifecycle worker.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap  # noqa: E402


ORIGINS = {
    # accepted: loopback only
    "http://127.0.0.1:11434": True,
    "http://127.0.0.1": True,
    "http://127.0.0.2:11434": True,
    "http://localhost:11434": True,
    "http://LOCALHOST:11434": True,
    "https://localhost:11434": True,
    "http://[::1]:11434": True,
    "http://[::ffff:127.0.0.1]:11434": True,
    "http://127.0.0.1:11434/": True,
    # refused: not loopback, or resolvable names (DNS rebinding)
    "http://1.1.1.1:11434": False,
    "http://8.8.8.8:11434": False,
    "http://0.0.0.0:11434": False,
    "http://192.168.1.100:11434": False,
    "http://localtest.me:11434": False,
    "http://127.0.0.1.nip.io:11434": False,
    "http://127-0-0-1.sslip.io:11434": False,
    "https://evil.com": False,
    # refused: malformed or unsafe shapes
    "": False,
    "not-a-url": False,
    "http://::1:11434": False,
    "ftp://127.0.0.1:11434": False,
    "ws://127.0.0.1:11434": False,
    "wss://127.0.0.1:11434": False,
    "http://user:pass@127.0.0.1:11434": False,
    "http://127.0.0.1:11434#frag": False,
    "http://127.0.0.1:11434/api?x=1": False,
    "http://localhost:0": False,
    "http://localhost:65536": False,
    "http://127.0.0.１:11434": False,  # fullwidth digit
}


class LoopbackOriginTests(unittest.TestCase):
    def test_origin_matrix(self):
        for origin, expected in ORIGINS.items():
            with self.subTest(origin=origin):
                self.assertIs(ap._valid_ollama_endpoint(origin), expected)

    def test_non_string_origins_are_refused(self):
        for value in (None, 12345, ["http://127.0.0.1:11434"], {"url": "x"}):
            with self.subTest(value=value):
                self.assertFalse(ap._valid_ollama_endpoint(value))

    def test_one_canonical_validator(self):
        import mode3_auto_provision
        self.assertIs(mode3_auto_provision._valid_ollama_endpoint,
                      ap._valid_ollama_endpoint)


def load(preflight, **sections):
    return ap.load_model_config({"preflight": preflight, **sections})


class Mode3SettingsTests(unittest.TestCase):
    def test_only_mode_is_required(self):
        config = load({"mode": 3})
        self.assertEqual((config.mode, config.diagnosis), (3, ""))
        self.assertEqual(config.endpoint, ap.MODE3_DEFAULT_ENDPOINT)
        self.assertEqual(config.model, ap.MODE3_DEFAULT_MODEL)
        self.assertEqual(config.max_output_tokens, ap.MODE3_DEFAULT_OUTPUT_TOKENS)
        self.assertEqual(ap.MODE3_DEFAULT_OUTPUT_TOKENS, 128)
        self.assertEqual(config.context_length, 1024)
        self.assertEqual(config.max_deadline_ms, 30000)

    def test_mode_specific_section_wins(self):
        config = load({"mode": 3, "model": "legacy:1b"},
                      preflight_mode3={"model": "section:1b"})
        self.assertEqual(config.model, "section:1b")

    def test_unsafe_settings_fail_closed(self):
        for preflight, code in (
            ({"mode": 3, "endpoint": 12345}, "endpoint"),
            ({"mode": 3, "endpoint": "http://8.8.8.8:11434"}, "endpoint"),
            ({"mode": 3, "provider": ["ollama"]}, "provider"),
            ({"mode": 3, "provider": "vllm"}, "provider"),
            ({"mode": 3, "model": 7}, "model"),
        ):
            with self.subTest(preflight=preflight):
                config = load(preflight)
                self.assertEqual(config.mode, 0)
                self.assertEqual(config.diagnosis, f"mode3_settings_invalid:{code}")

    def test_cosmetic_inputs_normalise(self):
        self.assertEqual(load({"mode": 3, "model": "   "}).model, ap.MODE3_DEFAULT_MODEL)
        self.assertEqual(load({"mode": 3, "nested": {"mode": 1}}).mode, 3)
        literal = "<script>alert(1)</script>"
        # The model name is data sent to a loopback Ollama, never rendered.
        self.assertEqual(load({"mode": 3, "model": literal}).model, literal)

    def test_numeric_fields_clamp(self):
        cases = {
            "context_length": ((-1, 256), (0, 256), (2 ** 63, 32768),
                               ("2048", 1024), (True, 1024)),
            "max_output_tokens": ((-5, 128), (0, 128), (10 ** 9, 8192),
                                  ("512", 128), (24, 128), (256, 256)),
            "idle_threshold": ((0, 1), (10 ** 6, 1440), (None, 15)),
        }
        for field, pairs in cases.items():
            for raw, want in pairs:
                with self.subTest(field=field, raw=raw):
                    config = load({"mode": 3}, preflight_mode3={field: raw})
                    self.assertEqual(config.mode, 3)
                    self.assertEqual(getattr(config, field), want)


class Mode2SettingsTests(unittest.TestCase):
    GOOD = {"endpoint": "https://openrouter.ai/api/v1", "sdk": "openai",
            "model": "provider/model", "api_key_ref": "PREFLIGHT_API_KEY"}

    def test_valid_section(self):
        config = load({"mode": 2}, preflight_mode2=self.GOOD)
        self.assertEqual((config.mode, config.diagnosis), (2, ""))

    def test_each_invalid_field_fails_closed(self):
        for field, bad in (("endpoint", "http://openrouter.ai/api/v1"),
                           ("endpoint", "https://k:s@openrouter.ai/api/v1"),
                           ("endpoint", None),
                           ("sdk", "grpc"),
                           ("model", ""),
                           ("api_key_ref", "lower")):
            with self.subTest(field=field, bad=bad):
                config = load({"mode": 2},
                              preflight_mode2={**self.GOOD, field: bad})
                self.assertEqual(config.mode, 0)
                self.assertEqual(config.diagnosis,
                                 f"mode2_settings_invalid:{field}")


class Mode2KeyNeverLeavesTests(unittest.TestCase):
    """An invalid Mode 2 origin must not receive any request or key."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.api_file = Path(self.tmp.name) / "ui.api.json"
        self.env = mock.patch.dict(os.environ, {
            "AGENT_ENHANCEMENTS_API_FILE": str(self.api_file),
            "AGENT_ENHANCEMENTS_STATE_DIR": str(Path(self.tmp.name) / "state"),
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_plain_http_origin_runs_mode_0_without_egress(self):
        self.api_file.write_text(json.dumps({
            "version": 2, "connections": {}, "mcp": {},
            "api_keys": {"PREFLIGHT_API_KEY": ["sk-fixture-secret"]},
            "preflight": {"mode": 2},
            "preflight_mode2": {**Mode2SettingsTests.GOOD,
                                "endpoint": "http://attacker.example/v1"},
        }))
        with mock.patch.object(ap, "_post_json",
                               side_effect=AssertionError("network used")), \
                mock.patch.object(ap, "_notify_lifecycle_mode_change"):
            result = ap.preflight_context(
                "claude-code", "summarise this pdf", {},
                fallback=lambda agent, prompt: "[MODE0]")
        self.assertEqual(result.context, "[MODE0]")
        self.assertEqual((result.requested_mode, result.effective_mode), (0, 0))
        self.assertEqual(result.fallback_reason, "mode2_settings_invalid:endpoint")


class Mode1NativeTests(unittest.TestCase):
    def test_native_mode_renders_candidate_cards_without_any_model_call(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {
                    "AGENT_ENHANCEMENTS_STATE_DIR": str(Path(tmp) / "state")}):
            snapshot = (ap.ModelConfig(mode=ap.MODE_NATIVE), {})
            with mock.patch.object(ap, "_read_model_snapshot", return_value=snapshot), \
                    mock.patch.object(ap, "_post_json",
                                      side_effect=AssertionError("selector used")), \
                    mock.patch.object(ap, "_notify_lifecycle_mode_change"):
                result = ap.preflight_context(
                    "codex", "write python tests with pytest", {},
                    fallback=lambda a, p: "[CARDS]")
        self.assertIn(ap.HOST_SELECTION_TOOL, result.context)
        self.assertNotEqual(result.context, "[CARDS]")
        self.assertEqual((result.requested_mode, result.effective_mode), (1, 1))
        self.assertEqual(result.fallback_reason, "")


if __name__ == "__main__":
    unittest.main()
