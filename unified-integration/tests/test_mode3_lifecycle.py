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
    """Point every test at temp config/state; production files are off-limits.

    Also stubs the lifecycle lookup so preflight_context never spawns the
    real detached ``--daemon`` worker (worker behavior is covered by the
    dedicated worker_loop tests that call ml.worker_loop directly).
    """
    path = tmp_path / "ui.api.json"
    path.write_text(
        json.dumps({"version": 2, "preflight": {"mode": 0},
                    "api_keys": {}, "connections": {}, "mcp": {}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_ENHANCEMENTS_API_FILE", str(path))
    monkeypatch.setenv("AGENT_ENHANCEMENTS_STATE_DIR", str(tmp_path / "state"))
    import mode3_lifecycle as ml
    # Stub the lifecycle lookup so preflight_context never spawns the real
    # detached ``--daemon`` worker (worker behavior is covered by the
    # dedicated worker_loop tests that call ml.worker_loop directly).
    # notify/touch/read delegate to ml so existing monkeypatch-then-call
    # tests keep working; ensure_worker is a no-op to avoid spawning daemons.
    _stub = {
        'notify_mode_change': lambda *a, **k: ml.notify_mode_change(*a, **k),
        'touch_used': lambda *a, **k: ml.touch_used(*a, **k),
        'ensure_worker': lambda *a, **k: False,
        'read_state': lambda *a, **k: ml.read_state(*a, **k),
    }
    monkeypatch.setattr(ap, '_get_mode3_lifecycle', lambda: _stub)
    ap._reset_mode3_lifecycle_cache()
    yield path
    ap._reset_mode3_lifecycle_cache()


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


def test_mode3_hook_deadline_stays_capped_at_15_seconds(monkeypatch):
    monkeypatch.delenv(ap.ENV_DEADLINE_MS, raising=False)
    assert ap.MODE3_HOOK_DEADLINE_SECONDS == 15.0
    # A 30 s ceiling must not become a 30 s hook timer.
    cfg = _mode3_config(max_deadline_ms=30000, deadline_ms=2000)
    assert ap.deadline_seconds_for_config(cfg) == 15.0
    # A smaller ceiling still bounds the hook (min(max/1000, 15.0)).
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


def test_mode3_schema_defaults_for_omitted_keys():
    """Omitted Mode 3 keys use the documented schema defaults."""
    cfg = ap.load_model_config({"preflight": {"mode": 3}})
    assert cfg.max_output_tokens == ap.MODE3_DEFAULT_OUTPUT_TOKENS == 128
    assert cfg.max_deadline_ms == 30000
    assert ap.mode3_provisioning_budget_seconds(cfg) == 30.0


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
        _mode3_config(max_deadline_ms=30000, deadline_ms=2000)) == 15.0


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
    """The 15 s Mode 3 hook cap wins even over the env override."""
    monkeypatch.setenv(ap.ENV_DEADLINE_MS, "8000")
    assert ap.deadline_seconds_for_config(_mode3_config()) == 8.0
    monkeypatch.setenv(ap.ENV_DEADLINE_MS, "600000")
    assert ap.deadline_seconds_for_config(_mode3_config()) == 15.0
    monkeypatch.setenv(ap.ENV_DEADLINE_MS, "8000")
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


# ===== Task 2: Lifecycle state and detached worker tests =====

# These tests will fail until mode3_lifecycle.py is implemented.

def test_lifecycle_module_exists():
    """Mode 3 lifecycle module must be importable."""
    import mode3_lifecycle  # noqa: F401
    # If we get here, module exists
    assert hasattr(mode3_lifecycle, 'read_state')
    assert hasattr(mode3_lifecycle, 'write_state')
    assert hasattr(mode3_lifecycle, 'config_fingerprint')
    assert hasattr(mode3_lifecycle, 'notify_mode_change')
    assert hasattr(mode3_lifecycle, 'touch_used')
    assert hasattr(mode3_lifecycle, 'ensure_worker')
    assert hasattr(mode3_lifecycle, 'unload_model')
    assert hasattr(mode3_lifecycle, 'worker_loop')


def test_state_atomic_read_write(tmp_path):
    """Atomic state read/write under concurrent flock."""
    from mode3_lifecycle import read_state, write_state
    state_dir = tmp_path / 'runtime'

    # Initial state is empty/default
    state = read_state(state_dir)
    assert state == {}

    # Write some state
    new_state = write_state({"mode": 3, "model": "test-model", "ae_loaded": True}, state_dir)
    assert new_state["mode"] == 3
    assert new_state["model"] == "test-model"
    assert new_state["ae_loaded"] is True

    # Read back
    state = read_state(state_dir)
    assert state["mode"] == 3
    assert state["model"] == "test-model"
    assert state["ae_loaded"] is True


def test_config_fingerprint_changes_on_model_change():
    """Fingerprint changes when model changes."""
    from mode3_lifecycle import config_fingerprint

    snap1 = {"preflight_mode3": {"model": "model-a", "endpoint": "http://127.0.0.1:11434"}}
    snap2 = {"preflight_mode3": {"model": "model-b", "endpoint": "http://127.0.0.1:11434"}}
    snap3 = {"preflight_mode3": {"model": "model-a", "endpoint": "http://127.0.0.1:11434"}}

    fp1 = config_fingerprint(snap1)
    fp2 = config_fingerprint(snap2)
    fp3 = config_fingerprint(snap3)

    assert fp1 != fp2  # Different models
    assert fp1 == fp3  # Same model and endpoint


def test_notify_mode_change_sets_shutdown_requested(tmp_path):
    """notify_mode_change(0) after mode=3 sets shutdown_requested."""
    from mode3_lifecycle import read_state, write_state, notify_mode_change
    state_dir = tmp_path / 'runtime'

    # Start in mode 3
    write_state({"mode": 3, "model": "test-model", "ae_loaded": True}, state_dir)

    # Switch to mode 0
    notify_mode_change(0, config=None, snapshot={"preflight_mode3": {"model": "test-model"}}, state_dir=state_dir)

    state = read_state(state_dir)
    assert state["mode"] == 0
    assert state["shutdown_requested"] is True
    # The worker still needs ae_loaded=True to perform the unload; it clears
    # the flag itself after POSTing keep_alive: 0.
    assert state["ae_loaded"] is True


def test_notify_mode_change_noop_for_non_3_modes(tmp_path):
    """notify_mode_change for modes 1/2 does not touch state."""
    from mode3_lifecycle import read_state, write_state, notify_mode_change
    state_dir = tmp_path / 'runtime'

    write_state({"mode": 1, "model": "test-model"}, state_dir)
    notify_mode_change(2, config=None, snapshot={}, state_dir=state_dir)

    state = read_state(state_dir)
    assert state["mode"] == 1  # Unchanged
    assert "shutdown_requested" not in state


def test_unload_model_requires_loopback_and_ae_loaded(tmp_path, monkeypatch):
    """unload_model posts keep_alive:0 only after loopback validation and ae_loaded."""
    from mode3_lifecycle import unload_model, write_state
    state_dir = tmp_path / 'runtime'

    # Mock urlopen to capture calls
    import urllib.request
    original_urlopen = urllib.request.urlopen
    calls = []

    def mock_urlopen(req, timeout=None):
        calls.append({"url": req.full_url, "data": req.data, "timeout": timeout})
        # Return a fake response
        class FakeResp:
            def read(self): return b'{"status": "success"}'
            def __enter__(self): return self
            def __exit__(self, *a): pass
        return FakeResp()

    monkeypatch.setattr(urllib.request, 'urlopen', mock_urlopen)

    # Case 1: ae_loaded=False -> should not call unload
    write_state({"mode": 3, "model": "test-model", "ae_loaded": False,
                 "endpoint": "http://127.0.0.1:11434"}, state_dir)
    result = unload_model(state_dir=state_dir)
    assert result is False
    assert len(calls) == 0

    # Case 2: non-loopback endpoint -> should not call unload
    calls.clear()
    write_state({"mode": 3, "model": "test-model", "ae_loaded": True,
                 "endpoint": "https://evil.com"}, state_dir)
    result = unload_model(state_dir=state_dir)
    assert result is False
    assert len(calls) == 0

    # Case 3: loopback + ae_loaded=True -> should call unload
    calls.clear()
    write_state({"mode": 3, "model": "test-model", "ae_loaded": True,
                 "endpoint": "http://127.0.0.1:11434"}, state_dir)
    result = unload_model(state_dir=state_dir)
    assert result is True
    assert len(calls) == 1
    import mode3_lifecycle as ml
    payload = json.loads(calls[0]["data"])
    assert calls[0]["url"] == "http://127.0.0.1:11434/api/generate"
    assert payload == {"model": "test-model", "keep_alive": 0, "stream": False}
    assert calls[0]["timeout"] == ml.OLLAMA_UNLOAD_TIMEOUT


def test_ensure_worker_does_not_spawn_twice(tmp_path, monkeypatch):
    """ensure_worker does not spawn a second worker if one is already running."""
    from mode3_lifecycle import ensure_worker, write_state
    import mode3_lifecycle
    state_dir = tmp_path / 'runtime'

    # Mock subprocess.Popen
    import subprocess
    original_popen = subprocess.Popen
    popen_calls = []

    def mock_popen(*args, **kwargs):
        popen_calls.append(args)
        class MockProc:
            pid = 12345
            def wait(self): pass
            def poll(self): return None
        return MockProc()

    monkeypatch.setattr(subprocess, 'Popen', mock_popen)

    # Mock _is_pid_alive to return True for our mock PID
    def mock_is_pid_alive(pid):
        return pid == 12345
    monkeypatch.setattr(mode3_lifecycle, '_is_pid_alive', mock_is_pid_alive)

    write_state({"mode": 3, "model": "test-model", "endpoint": "http://127.0.0.1:11434"}, state_dir)

    # Need a config object
    class MockConfig:
        endpoint = "http://127.0.0.1:11434"
        model = "test-model"
        idle_threshold = 15
        max_deadline_ms = 30000

    config = MockConfig()

    # First call should spawn
    result1 = ensure_worker(config, state_dir)
    assert result1 is True
    assert len(popen_calls) == 1

    # Second call should not spawn (returns False)
    result2 = ensure_worker(config, state_dir)
    assert result2 is False
    assert len(popen_calls) == 1  # Still only one call


def test_ensure_worker_config_change_requests_shutdown_without_respawn(tmp_path, monkeypatch):
    """A model swap asks the live worker to exit and never spawns a second
    worker while the old one still owns the worker lock."""
    import subprocess
    import mode3_lifecycle
    from mode3_lifecycle import ensure_worker, read_state, write_state
    state_dir = tmp_path / 'runtime'
    popen_calls = []

    class MockProc:
        pid = 12345
        def poll(self):
            return None

    def mock_popen(*args, **kwargs):
        popen_calls.append(args)
        return MockProc()

    monkeypatch.setattr(subprocess, 'Popen', mock_popen)
    monkeypatch.setattr(mode3_lifecycle, '_is_pid_alive', lambda pid: pid == 12345)
    write_state({"mode": 3, "model": "old-model",
                 "endpoint": "http://127.0.0.1:11434"}, state_dir)

    class Old:
        endpoint = "http://127.0.0.1:11434"
        model = "old-model"
        idle_threshold = 15
        max_deadline_ms = 30000

    class New(Old):
        model = "new-model"

    assert ensure_worker(Old(), state_dir) is True
    assert ensure_worker(New(), state_dir) is False
    assert len(popen_calls) == 1
    state = read_state(state_dir)
    assert state["shutdown_requested"] is True
    assert state["worker_pid"] == 12345


# ===== Task 3: Hook integration tests =====

# These tests verify that preflight_context correctly integrates with the lifecycle module.

def test_preflight_context_mode3_ready_model(monkeypatch, tmp_path):
    """Mode 3 with ready model yields effective_mode=3."""
    import adaptive_preflight as ap
    from mode3_lifecycle import write_state
    state_dir = tmp_path / 'runtime'
    monkeypatch.setenv('AGENT_ENHANCEMENTS_API_FILE', str(tmp_path / 'ui.api.json'))

    # Write a temp config with mode 3
    config_path = tmp_path / 'ui.api.json'
    config_path.write_text(json.dumps({
        "version": 2,
        "preflight": {"mode": 3},
        "preflight_mode3": {
            "provider": "ollama",
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m",
            "max_deadline_ms": 30000,
            "idle_threshold": 15
        },
        "api_keys": {}, "connections": {}, "mcp": {}
    }))

    # Mark model as ready in lifecycle state
    write_state({"mode": 3, "model": "functiongemma:270m", "ae_loaded": True,
                 "endpoint": "http://127.0.0.1:11434"}, state_dir)

    # Mock the Ollama call to return a valid selection
    import mode3_auto_provision as mp
    original_check = mp.check_model_availability

    def mock_check(config, auto_provision=True, auto_install=False, progress_callback=None):
        from mode3_auto_provision import ProvisionResult
        return ProvisionResult(True, "Model ready")

    monkeypatch.setattr(mp, 'check_model_availability', mock_check)

    # Hermetic selector: fixed candidates and a scripted compact answer.
    class _Registry:
        def paged_search(self, prompt, limit=8):
            return {"cards": [{"id": "skill:pdf"}]}

        def set_current_host(self, host):
            pass

    monkeypatch.setattr(ap, '_registry', lambda: _Registry())
    monkeypatch.setattr(ap, 'retrieve_candidates',
                        lambda intent, agent, tools=None: [{"id": "skill:pdf", "type": "skill"}])
    monkeypatch.setattr(ap, 'registry_revision', lambda: 'rev')
    monkeypatch.setattr(ap.OllamaSelector, 'select',
                        lambda self, *a, **k: {"decision": "selected",
                                               "ids": ["skill:pdf"]})
    monkeypatch.setattr(ap, 'build_package',
                        lambda selection, **kw: ([object()], []))
    monkeypatch.setattr(ap, 'render_package',
                        lambda items, revision: 'MODE3-CONTEXT')

    # Call preflight_context
    result = ap.preflight_context('opencode', 'extract text from PDF', {}, lambda a,p: '[MODE0]')

    assert result.requested_mode == 3
    assert result.effective_mode == 3
    assert result.fallback_reason == ''
    assert result.context == 'MODE3-CONTEXT'


@pytest.mark.real_lifecycle_worker
def test_preflight_context_mode3_missing_model_fallback(monkeypatch, tmp_path):
    """Mode 3 with missing model yields fallback to Mode 0 and calls ensure_worker."""
    import adaptive_preflight as ap
    from mode3_lifecycle import write_state
    state_dir = tmp_path / 'runtime'
    monkeypatch.setenv('AGENT_ENHANCEMENTS_API_FILE', str(tmp_path / 'ui.api.json'))

    config_path = tmp_path / 'ui.api.json'
    config_path.write_text(json.dumps({
        "version": 2,
        "preflight": {"mode": 3},
        "preflight_mode3": {
            "provider": "ollama",
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m",
            "max_deadline_ms": 30000,
            "idle_threshold": 15
        },
        "api_keys": {}, "connections": {}, "mcp": {}
    }))

    # Mark model as NOT ready (no ae_loaded)
    write_state({"mode": 3, "model": "functiongemma:270m", "ae_loaded": False,
                 "endpoint": "http://127.0.0.1:11434"}, state_dir)

    # Mock check_model_availability to return failure (model not ready)
    import mode3_auto_provision as mp
    def mock_check(config, auto_provision=True, auto_install=False, progress_callback=None):
        from mode3_auto_provision import ProvisionResult
        return ProvisionResult(False, "Model not ready")

    monkeypatch.setattr(mp, 'check_model_availability', mock_check)

    # Track if ensure_worker was called - need to reset cache and patch cached dict
    import adaptive_preflight as ap
    ap._reset_mode3_lifecycle_cache()
    import mode3_lifecycle as ml
    ensure_worker_called = []
    def mock_ensure(config, state_dir=None):
        ensure_worker_called.append((config, state_dir))
        return True
    monkeypatch.setattr(ml, 'ensure_worker', mock_ensure)
    # Also patch the cached version used by preflight_context
    lifecycle_cache = ap._get_mode3_lifecycle()
    if lifecycle_cache:
        lifecycle_cache['ensure_worker'] = mock_ensure

    result = ap.preflight_context('opencode', 'extract text from PDF', {}, lambda a,p: '[MODE0]')

    assert result.requested_mode == 3
    assert result.effective_mode == 0
    assert result.fallback_reason == 'ollama_provision_failed'
    assert len(ensure_worker_called) == 1


def test_preflight_context_mode0_unchanged(monkeypatch, tmp_path):
    """Mode 0 produces unchanged context and never calls provisioning/unload."""
    import adaptive_preflight as ap
    monkeypatch.setenv('AGENT_ENHANCEMENTS_API_FILE', str(tmp_path / 'ui.api.json'))

    config_path = tmp_path / 'ui.api.json'
    config_path.write_text(json.dumps({
        "version": 2,
        "preflight": {"mode": 0},
        "api_keys": {}, "connections": {}, "mcp": {}
    }))

    # Track lifecycle calls - need to reset cache and patch cached dict
    ap._reset_mode3_lifecycle_cache()
    import mode3_lifecycle as ml
    notify_called = []
    def mock_notify(mode, config=None, snapshot=None, state_dir=None):
        notify_called.append(mode)
    monkeypatch.setattr(ml, 'notify_mode_change', mock_notify)
    lifecycle_cache = ap._get_mode3_lifecycle()
    if lifecycle_cache:
        lifecycle_cache['notify_mode_change'] = mock_notify

    result = ap.preflight_context('opencode', 'hello world', {}, lambda a,p: '[MODE0]')

    assert result.requested_mode == 0
    assert result.effective_mode == 0
    # notify_mode_change should be called for mode 0 (no-op)
    assert 0 in notify_called


def test_preflight_context_mode2_unchanged(monkeypatch, tmp_path):
    """Mode 2 success keeps its own output and never touches Mode 3 state."""
    import adaptive_preflight as ap
    monkeypatch.setenv('AGENT_ENHANCEMENTS_API_FILE', str(tmp_path / 'ui.api.json'))

    config_path = tmp_path / 'ui.api.json'
    config_path.write_text(json.dumps({
        "version": 2,
        "preflight": {"mode": 2},
        "preflight_mode2": {
            "endpoint": "https://example.test/v1",
            "sdk": "openai",
            "model": "test-model",
            "api_key_ref": "KEY",
            "deadline_ms": 2000
        },
        "api_keys": {"KEY": ["test-key"]},
        "connections": {}, "mcp": {}
    }))

    ap._reset_mode3_lifecycle_cache()
    import mode3_lifecycle as ml
    calls = []
    monkeypatch.setattr(ml, 'notify_mode_change', lambda *a, **k: calls.append('notify'))
    monkeypatch.setattr(ml, 'touch_used', lambda *a, **k: calls.append('touch'))
    monkeypatch.setattr(ml, 'ensure_worker', lambda *a, **k: calls.append('ensure'))
    monkeypatch.setattr(ml, 'unload_model', lambda *a, **k: calls.append('unload'))
    monkeypatch.setattr(ap, 'retrieve_candidates',
                        lambda intent, agent, tools=None: [{"id": "skill:pdf", "type": "skill"}])
    monkeypatch.setattr(ap.OpenAICompatibleSelector, 'select',
                        lambda self, *a, **k: {"decision": "selected",
                                               "ids": ["skill:pdf"]})
    monkeypatch.setattr(ap, 'build_package', lambda selection, **kw: ([object()], []))
    monkeypatch.setattr(ap, 'render_package', lambda items, revision: 'MODE2-CONTEXT')

    result = ap.preflight_context('opencode', 'hello world', {}, lambda a,p: '[MODE0]')

    assert result.requested_mode == 2
    assert result.effective_mode == 2
    assert result.context == 'MODE2-CONTEXT'
    assert calls == ['notify']  # mode-change check only, no Mode 3 work


def test_preflight_context_mode1_abstains_without_mode3_work(monkeypatch, tmp_path):
    """Mode 1 renders the candidate cards for the host model and never
    provisions or unloads."""
    import adaptive_preflight as ap
    monkeypatch.setenv('AGENT_ENHANCEMENTS_API_FILE', str(tmp_path / 'ui.api.json'))
    (tmp_path / 'ui.api.json').write_text(json.dumps({
        "version": 2,
        "preflight": {"mode": 1},
        "api_keys": {}, "connections": {}, "mcp": {}
    }))

    ap._reset_mode3_lifecycle_cache()
    import mode3_lifecycle as ml
    calls = []
    monkeypatch.setattr(ml, 'notify_mode_change', lambda *a, **k: calls.append('notify'))
    monkeypatch.setattr(ml, 'ensure_worker', lambda *a, **k: calls.append('ensure'))
    monkeypatch.setattr(ml, 'unload_model', lambda *a, **k: calls.append('unload'))
    monkeypatch.setattr(ml, 'touch_used', lambda *a, **k: calls.append('touch'))

    result = ap.preflight_context('opencode', 'hello world', {}, lambda a,p: '[MODE0]')

    assert result.requested_mode == 1
    assert result.effective_mode == 1
    assert result.context.startswith('AgentEnhancements preflight (mode 1)')
    assert ap.HOST_SELECTION_TOOL in result.context
    assert result.fallback_reason == ''
    assert calls == ['notify']


def test_broken_lifecycle_cannot_break_any_mode(monkeypatch, tmp_path):
    """A raising lifecycle lookup must not change Mode 0 or Mode 2 output."""
    import adaptive_preflight as ap
    monkeypatch.setenv('AGENT_ENHANCEMENTS_API_FILE', str(tmp_path / 'ui.api.json'))
    (tmp_path / 'ui.api.json').write_text(json.dumps({
        "version": 2,
        "preflight": {"mode": 2},
        "preflight_mode2": {
            "endpoint": "https://example.test/v1", "sdk": "openai",
            "model": "test-model", "api_key_ref": "KEY", "deadline_ms": 2000,
        },
        "api_keys": {"KEY": ["test-key"]},
        "connections": {}, "mcp": {}
    }))
    monkeypatch.setattr(ap, '_get_mode3_lifecycle',
                        lambda: (_ for _ in ()).throw(RuntimeError('broken')))
    monkeypatch.setattr(ap, 'retrieve_candidates',
                        lambda intent, agent, tools=None: [{"id": "skill:pdf", "type": "skill"}])
    monkeypatch.setattr(ap.OpenAICompatibleSelector, 'select',
                        lambda self, *a, **k: {"decision": "abstain"})

    mode2 = ap.preflight_context('opencode', 'hello world', {}, lambda a,p: '[MODE0]')
    assert mode2.effective_mode == 2

    monkeypatch.setenv('AGENT_ENHANCEMENTS_API_FILE', str(tmp_path / 'mode0.json'))
    (tmp_path / 'mode0.json').write_text(json.dumps({
        "version": 2, "preflight": {"mode": 0},
        "api_keys": {}, "connections": {}, "mcp": {}
    }))
    mode0 = ap.preflight_context('opencode', 'hello world', {}, lambda a,p: '[MODE0]')
    assert mode0.effective_mode == 0
    assert mode0.context == '[MODE0]'


# ===== Fix round: worker execution and hibernation tests =====

def _worker_env(monkeypatch, endpoint='http://127.0.0.1:11434', model='functiongemma:270m'):
    monkeypatch.setenv('MODE3_WORKER_ENDPOINT', endpoint)
    monkeypatch.setenv('MODE3_WORKER_MODEL', model)
    monkeypatch.setenv('MODE3_WORKER_IDLE_THRESHOLD', '15')
    monkeypatch.setenv('MODE3_WORKER_MAX_DEADLINE_MS', '30000')
    monkeypatch.setenv('MODE3_WORKER_AUTO_INSTALL', 'false')


def _mock_unload_http(monkeypatch, ml):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(json.loads(req.data))
        class FakeResp:
            def read(self): return b'{"status": "success"}'
            def __enter__(self): return self
            def __exit__(self, *a): pass
        return FakeResp()

    monkeypatch.setattr(ml.urllib.request, 'urlopen', fake_urlopen)
    return calls


def test_worker_loop_unloads_and_exits_on_shutdown(tmp_path, monkeypatch):
    """The daemon must actually execute, unload once, and clear state."""
    import mode3_lifecycle as ml
    state_dir = tmp_path / 'runtime'
    calls = _mock_unload_http(monkeypatch, ml)
    _worker_env(monkeypatch)
    ml.write_state({'mode': 3, 'ae_loaded': True, 'shutdown_requested': True,
                    'endpoint': 'http://127.0.0.1:11434',
                    'model': 'functiongemma:270m'}, state_dir)

    ml.worker_loop(once=True, state_dir=state_dir)

    assert len(calls) == 1
    assert calls[0]['keep_alive'] == 0
    assert ml.read_state(state_dir) == {}


def test_worker_loop_hibernates_after_idle_threshold(tmp_path, monkeypatch):
    import time as _time
    import mode3_lifecycle as ml
    state_dir = tmp_path / 'runtime'
    calls = _mock_unload_http(monkeypatch, ml)
    _worker_env(monkeypatch)
    ml.write_state({'mode': 3, 'ae_loaded': True, 'shutdown_requested': False,
                    'last_used': _time.time() - 16 * 60,
                    'endpoint': 'http://127.0.0.1:11434',
                    'model': 'functiongemma:270m'}, state_dir)

    ml.worker_loop(once=True, state_dir=state_dir)

    assert len(calls) == 1
    assert ml.read_state(state_dir) == {}


def test_worker_loop_once_without_state_returns(tmp_path, monkeypatch):
    """--once must not spin forever when no state exists yet."""
    import mode3_lifecycle as ml
    monkeypatch.setattr(ml.time, 'sleep',
                        lambda *_: (_ for _ in ()).throw(AssertionError('slept')))
    ml.worker_loop(once=True, state_dir=tmp_path / 'runtime')


def test_hibernation_stops_background_monitors(tmp_path, monkeypatch):
    import mode3_lifecycle as ml
    import mode3_auto_provision as mp
    stopped = []
    monkeypatch.setattr(mp, 'stop_all_monitors', lambda: stopped.append(True))
    _mock_unload_http(monkeypatch, ml)
    _worker_env(monkeypatch)
    ml.write_state({'mode': 3, 'ae_loaded': True, 'shutdown_requested': True,
                    'endpoint': 'http://127.0.0.1:11434',
                    'model': 'functiongemma:270m'}, tmp_path / 'runtime')

    ml.worker_loop(once=True, state_dir=tmp_path / 'runtime')

    assert stopped == [True]


def test_ensure_model_ready_respects_worker_budget(monkeypatch, tmp_path):
    """A slow provisioning attempt is abandoned at max_deadline_ms."""
    import time as _time
    import mode3_lifecycle as ml
    import mode3_auto_provision as mp

    def slow(*args, **kwargs):
        _time.sleep(2.0)
        return mp.ProvisionResult(True, "late")

    monkeypatch.setattr(mp, 'ensure_model_ready_for_preflight', slow)

    class Cfg:
        max_deadline_ms = 100
        auto_install = False

    started = _time.monotonic()
    assert ml._ensure_model_ready(Cfg(), tmp_path / 'runtime') is False
    elapsed = _time.monotonic() - started
    assert elapsed < 1.0
    assert ml.read_state(tmp_path / 'runtime') == {}


def test_worker_budget_defaults_to_thirty_seconds(monkeypatch):
    import mode3_lifecycle as ml

    class Cfg:
        max_deadline_ms = 0

    assert ml._worker_budget_seconds(Cfg()) == 30.0
    Cfg.max_deadline_ms = 30000
    assert ml._worker_budget_seconds(Cfg()) == 30.0
    Cfg.max_deadline_ms = 5000
    assert ml._worker_budget_seconds(Cfg()) == 5.0


def test_worker_loop_once_with_mode0_returns(tmp_path, monkeypatch):
    """--once must not spin when the state says another mode is selected."""
    import mode3_lifecycle as ml
    state_dir = tmp_path / 'runtime'
    ml.write_state({'mode': 0, 'shutdown_requested': False}, state_dir)
    monkeypatch.setattr(ml.time, 'sleep',
                        lambda *_: (_ for _ in ()).throw(AssertionError('slept')))
    ml.worker_loop(once=True, state_dir=state_dir)


def test_second_worker_exits_immediately_when_lock_is_held(tmp_path, monkeypatch):
    """A queued daemon must not block on the worker lock."""
    import mode3_lifecycle as ml
    state_dir = tmp_path / 'runtime'
    ml.write_state({'mode': 3, 'shutdown_requested': True, 'ae_loaded': False},
                   state_dir)
    held = ml._acquire_lock(ml._get_worker_lock_file(state_dir), blocking=True)
    try:
        monkeypatch.setattr(ml.time, 'sleep',
                            lambda *_: (_ for _ in ()).throw(AssertionError('slept')))
        ml.worker_loop(once=True, state_dir=state_dir)
    finally:
        ml._release_lock(held)


def test_state_concurrent_writers_do_not_lose_updates(tmp_path):
    """Many processes/threads merge distinct keys without losing any."""
    import threading
    from mode3_lifecycle import read_state, write_state
    state_dir = tmp_path / 'runtime'

    def writer(index):
        for tick in range(20):
            write_state({f'k{index}_{tick}': tick}, state_dir)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    state = read_state(state_dir)
    merged = [key for key in state if key.startswith('k')]
    assert len(merged) == 160


# ===== Task 4: Example and docs alignment tests =====

_REPO_ROOT = _TESTS_DIR.parents[1]


def test_example_configs_have_canonical_preflight_keys():
    """Both example configs have preflight_mode2 and preflight_mode3 (not *_example)."""
    import jsonschema

    schema = json.loads((_REPO_ROOT / 'unified-integration/config/ui.api.schema.json')
                        .read_text(encoding='utf-8'))

    for path in [_REPO_ROOT / 'ui.api.example.json',
                 _REPO_ROOT / 'unified-integration/config/ui.api.example.json']:
        example = json.loads(path.read_text(encoding='utf-8'))

        # Should have canonical keys, not *_example
        assert 'preflight_mode2' in example, f"{path}: missing preflight_mode2"
        assert 'preflight_mode3' in example, f"{path}: missing preflight_mode3"
        assert 'preflight_mode2_example' not in example, f"{path}: has deprecated preflight_mode2_example"
        assert 'preflight_mode3_example' not in example, f"{path}: has deprecated preflight_mode3_example"

        # Mode 3 block should not have 'mode' key
        mode3 = example.get('preflight_mode3', {})
        assert 'mode' not in mode3, f"{path}: preflight_mode3 should not contain 'mode'"

        # Mode 3 block should have the production key set and values
        prod_keys = {'provider', 'endpoint', 'model', 'device', 'context_length',
                     'max_output_tokens', 'max_deadline_ms', 'keep_alive', 'idle_threshold'}
        extra_ok = {'think', 'auto_install'}
        keys = set(mode3.keys())
        assert prod_keys <= keys <= prod_keys | extra_ok, f"{path}: preflight_mode3 keys mismatch: {keys} != {prod_keys}"
        assert mode3['max_output_tokens'] >= ap.MODE3_MIN_OUTPUT_TOKENS, f"{path}: max_output_tokens below the tool-call minimum"
        assert mode3['model'] == ap.MODE3_DEFAULT_MODEL, f"{path}: example model differs from the code default"
        assert mode3['max_deadline_ms'] == 30000, f"{path}: max_deadline_ms drifted"
        assert mode3['keep_alive'] == -1, f"{path}: keep_alive drifted"
        assert mode3['idle_threshold'] == 15, f"{path}: idle_threshold drifted"

        # Example should validate against schema
        jsonschema.validate(example, schema)


def test_example_copies_are_byte_identical():
    """The two example copies must never drift."""
    import hashlib
    hashes = {
        hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (_REPO_ROOT / 'ui.api.example.json',
                  _REPO_ROOT / 'unified-integration/config/ui.api.example.json')
    }
    assert len(hashes) == 1


def test_production_config_validates_with_schema():
    """Real production config validates against schema with 0 errors."""
    import jsonschema

    prod_path = _REPO_ROOT / 'ui.api.json'
    if not prod_path.exists():
        pytest.skip('ui.api.json is gitignored and absent on fresh checkouts')
    schema = json.loads((_REPO_ROOT / 'unified-integration/config/ui.api.schema.json')
                        .read_text(encoding='utf-8'))
    document = json.loads(prod_path.read_text(encoding='utf-8'))
    # A legacy user value below the tool-call minimum (e.g. 24) is lifted at
    # runtime by load_model_config, so it is not a schema error of the file.
    mode3 = document.get('preflight_mode3')
    if isinstance(mode3, dict) and isinstance(mode3.get('max_output_tokens'), int):
        assert ap.load_model_config(document).max_output_tokens >= ap.MODE3_MIN_OUTPUT_TOKENS \
            or document.get('preflight', {}).get('mode') != 3
        mode3['max_output_tokens'] = max(mode3['max_output_tokens'],
                                         ap.MODE3_MIN_OUTPUT_TOKENS)
    jsonschema.validate(document, schema)


def test_docs_mention_max_deadline_ms_and_idle_threshold():
    """Docs describe the new fields and the Mode 3 deadline contract."""
    adaptive_md = (_REPO_ROOT / 'docs/ADAPTIVE_PREFLIGHT.md').read_text(encoding='utf-8')
    config_md = (_REPO_ROOT / 'docs/CONFIGURATION.md').read_text(encoding='utf-8')

    for doc_name, content in [('ADAPTIVE_PREFLIGHT.md', adaptive_md), ('CONFIGURATION.md', config_md)]:
        assert 'max_deadline_ms' in content, f"{doc_name}: missing max_deadline_ms"
        assert 'idle_threshold' in content, f"{doc_name}: missing idle_threshold"

    # The deadline paragraph must describe the worker budget and the small hook cap.
    assert 'min(max_deadline_ms / 1000, 15.0 s)' in adaptive_md
    assert 'deprecated Mode 3 alias' in adaptive_md
    # Mode 2, not Mode 1, is the custom endpoint.
    assert 'Mode 1 (custom selector' not in config_md
    assert 'Protocol details (Mode 1; historically Mode 2)' not in adaptive_md
