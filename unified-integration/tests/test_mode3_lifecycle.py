"""Mode 3 production lifecycle — config-contract tests (Task 1).

Evidence for `max_deadline_ms` (worker provisioning ceiling) and
`idle_threshold` (minutes). Every test reads a temporary ui.api.json through
AGENT_ENHANCEMENTS_API_FILE, so the read-only production config is never
opened. No Ollama process or network call is made: these are pure config
tests that stay importable without live services. Later lifecycle tasks
append their tests to this module.
"""

import json
import sys
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _TESTS_DIR.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import adaptive_preflight as ap  # noqa: E402


PROD_LIKE_MODE3 = {
    "provider": "ollama",
    "endpoint": "http://127.0.0.1:11434",
    "model": "functiongemma:270m",
    "max_deadline_ms": 30000,
    "idle_threshold": 15,
}


@pytest.fixture(autouse=True)
def isolated_api_file(tmp_path, monkeypatch):
    """Point every test at a temp config; production ui.api.json is off-limits."""
    path = tmp_path / "ui.api.json"
    path.write_text(
        json.dumps({"version": 2, "preflight": {"mode": 0},
                    "api_keys": {}, "connections": {}, "mcp": {}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_ENHANCEMENTS_API_FILE", str(path))
    return path


def _write_config(path, **sections):
    doc = {"version": 2, "preflight": {"mode": 0},
           "api_keys": {}, "connections": {}, "mcp": {}}
    doc.update(sections)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return doc


def _mode3_config(**overrides):
    section = dict(PROD_LIKE_MODE3)
    section.update(overrides)
    return ap.load_model_config({"preflight": {"mode": 3},
                                 "preflight_mode3": section})


def test_mode3_max_deadline_ms_parsed_from_temp_config(isolated_api_file):
    """The full read path honours production keys without touching production."""
    _write_config(isolated_api_file,
                  preflight={"mode": 3},
                  preflight_mode3=dict(PROD_LIKE_MODE3))
    cfg = ap.load_model_config()
    assert cfg.mode == ap.MODE_LOCAL
    assert cfg.max_deadline_ms == 30000
    # Direct-dict path used by callers that already hold a snapshot.
    assert _mode3_config().max_deadline_ms == 30000


def test_mode3_hook_deadline_stays_capped_at_7_2_seconds(monkeypatch):
    monkeypatch.delenv(ap.ENV_DEADLINE_MS, raising=False)
    assert ap.MODE3_HOOK_DEADLINE_SECONDS == 7.2
    # A 30 s ceiling must not become a 30 s hook timer.
    cfg = _mode3_config(max_deadline_ms=30000, deadline_ms=2000)
    assert ap.deadline_seconds_for_config(cfg) == 7.2
    # A smaller ceiling still bounds the hook (min(max/1000, 7.2)).
    assert ap.deadline_seconds_for_config(
        _mode3_config(max_deadline_ms=1000)) == 1.0


def test_mode3_provisioning_budget_uses_full_max_deadline():
    assert ap.mode3_provisioning_budget_seconds(
        _mode3_config(max_deadline_ms=30000)) == 30.0
    # Zero/legacy configs have no provisioning budget of their own.
    assert ap.mode3_provisioning_budget_seconds(
        _mode3_config(max_deadline_ms=0)) == 0.0
    # Other modes keep the existing per-phase deadline.
    mode2 = ap.load_model_config({
        "preflight": {"mode": 2},
        "preflight_mode2": {"endpoint": "https://example.test/v1",
                            "sdk": "openai", "model": "m",
                            "api_key_ref": "KEY", "deadline_ms": 2000},
    })
    assert ap.mode3_provisioning_budget_seconds(mode2) == \
        ap.deadline_seconds_for_config(mode2)


def test_idle_threshold_is_parsed_and_clamped_to_minutes():
    assert _mode3_config().idle_threshold == 15
    assert _mode3_config(idle_threshold=7).idle_threshold == 7
    assert _mode3_config(idle_threshold=0).idle_threshold == 1
    assert _mode3_config(idle_threshold=5000).idle_threshold == 1440
    # bool is an int subclass; it is not a valid minute count.
    assert _mode3_config(idle_threshold=True).idle_threshold == 15
    assert _mode3_config(idle_threshold="15").idle_threshold == 15


def test_legacy_mode3_deadline_ms_still_parsed(monkeypatch):
    monkeypatch.delenv(ap.ENV_DEADLINE_MS, raising=False)
    legacy = ap.load_model_config({
        "preflight": {"mode": 3},
        "preflight_mode3": {"provider": "ollama", "deadline_ms": 7200},
    })
    assert legacy.deadline_ms == 7200
    assert legacy.max_deadline_ms == 0
    assert ap.deadline_seconds_for_config(legacy) == 7.2
    # When both are present, max_deadline_ms wins for the Mode 3 hook.
    assert ap.deadline_seconds_for_config(
        _mode3_config(max_deadline_ms=30000, deadline_ms=2000)) == 7.2


def test_mode2_deadline_ms_unchanged(monkeypatch):
    monkeypatch.delenv(ap.ENV_DEADLINE_MS, raising=False)
    cfg = ap.load_model_config({
        "preflight": {"mode": 2, "deadline_ms": 2000},
        "preflight_mode2": {"endpoint": "https://example.test/v1",
                            "sdk": "openai", "model": "m",
                            "api_key_ref": "KEY", "deadline_ms": 2500},
        "preflight_mode3": {"provider": "ollama", "max_deadline_ms": 30000},
    })
    assert cfg.deadline_ms == 2500
    assert cfg.max_deadline_ms == 0
    assert ap.deadline_seconds_for_config(cfg) == 2.5


def test_mode3_env_override_never_exceeds_hook_cap(monkeypatch):
    """The host's 7.2 s Mode 3 hook cap wins even over the env override."""
    monkeypatch.setenv(ap.ENV_DEADLINE_MS, "8000")
    assert ap.deadline_seconds_for_config(_mode3_config()) == 7.2
    # The worker budget is unaffected: max_deadline_ms is still the full 30 s.
    assert ap.mode3_provisioning_budget_seconds(_mode3_config()) == 30.0
    # Other modes keep the pre-existing 8.0 s env-override ceiling.
    mode2 = ap.load_model_config({
        "preflight": {"mode": 2},
        "preflight_mode2": {"endpoint": "https://example.test/v1",
                            "sdk": "openai", "model": "m",
                            "api_key_ref": "KEY", "deadline_ms": 2000},
    })
    assert ap.deadline_seconds_for_config(mode2) == 8.0
    # And a small env override is still honoured for Mode 3.
    monkeypatch.setenv(ap.ENV_DEADLINE_MS, "3000")
    assert ap.deadline_seconds_for_config(_mode3_config()) == 3.0
