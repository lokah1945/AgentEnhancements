#!/usr/bin/env python3
"""Mode 3 runtime contract tests: function-calling backend, deadline, readiness.

These tests are hermetic: a local HTTP fixture stands in for Ollama and the
registry is replaced by a fixed candidate list. They exercise the runtime
path used by preflight_context, not the provisioning CLI.
"""

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap
from preflight_local import (pick_from_candidates, select_with_ollama,
                             tool_call_message)


@pytest.fixture(autouse=True)
def _hermetic_lifecycle(tmp_path, monkeypatch):
    """Keep runtime tests off production state and out of the real worker.

    test_mode3_runtime.py exercises preflight_context for Mode 3, which would
    otherwise call the real lifecycle ``ensure_worker`` and spawn a detached
    ``--daemon`` process against the production state dir. Lifecycle behavior
    is covered by test_mode3_lifecycle.py; here it is a no-op.
    """
    monkeypatch.setenv("AGENT_ENHANCEMENTS_STATE_DIR", str(tmp_path / "state"))
    ap._reset_mode3_lifecycle_cache()
    monkeypatch.setattr(ap, "_get_mode3_lifecycle", lambda: {})
    ap._reset_mode3_lifecycle_cache()
    yield
    ap._reset_mode3_lifecycle_cache()


class FakeRegistry:
    """Fixed candidate cards + request log."""

    def __init__(self, ids):
        self.ids = list(ids)
        self.queries = []

    def set_current_host(self, host):
        pass

    def paged_search(self, prompt, offset=0, limit=8):
        self.queries.append({"prompt": prompt, "offset": offset, "limit": limit})
        page = self.ids[offset:offset + limit]
        return {"cards": [{"id": item} for item in page],
                "has_more": offset + limit < len(self.ids)}

    def find_entry(self, identifier):
        # Deliverable built-in so the shared deliverability filter keeps it.
        return {"id": identifier, "type": "capability", "description": "",
                "usage": "fixture usage"}


class FakeApiConfig:
    def redact(self, text, snapshot=None):
        return text


class FakeOllama:
    """Minimal Ollama HTTP fixture: /api/tags + scripted /api/chat."""

    def __init__(self, chat_responses=(), delay=0.0):
        self.chat_responses = list(chat_responses)
        self.delay = delay
        self.requests = []
        self.tags = ["functiongemma:270m"]
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, document):
                raw = json.dumps(document).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.requests.append({"method": "GET", "path": self.path})
                if self.path == "/api/tags":
                    self._send(200, {"models": [{"name": name}
                                                for name in outer.tags]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else {}
                outer.requests.append(
                    {"method": "POST", "path": self.path, "payload": body}
                )
                if outer.delay:
                    time.sleep(outer.delay)
                document = (outer.chat_responses.pop(0)
                            if outer.chat_responses else {})
                if callable(document):
                    document = document(body)
                self._send(200, document)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.port}"

    def chat_requests(self):
        return [item for item in self.requests
                if item["method"] == "POST" and item["path"] == "/api/chat"]

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def ollama_reply(payload):
    """Content-JSON reply (compatibility path: a model that ignored tools)."""
    return {
        "model": "functiongemma:270m",
        "message": {"role": "assistant", "content": json.dumps(payload)},
        "done": True,
    }


def mode3_config(endpoint="http://127.0.0.1:9", **overrides):
    values = dict(
        mode=ap.MODE_LOCAL,
        endpoint=endpoint,
        model="functiongemma:270m",
        context_length=1024,
        max_output_tokens=256,
    )
    values.update(overrides)
    return ap.ModelConfig(**values)


IDS = ["skill:alpha", "skill:beta"]


def parse(payload, ids=IDS):
    return ap.parse_selection(payload, list(ids))


def run_selection(fixture, ids, prompt="write alpha tests", **config):
    with patch.object(ap, "_registry", return_value=FakeRegistry(ids)), \
            patch.object(ap, "_api_config", return_value=FakeApiConfig()):
        return select_with_ollama(
            ap, prompt, mode3_config(fixture.endpoint, **config),
            ap.Deadline(5.0))


# ---------------------------------------------------------------------------
# Shared output contract (the same parser serves every mode)
# ---------------------------------------------------------------------------

def test_parser_selects_candidates():
    selection = parse({"decision": "selected", "ids": ["skill:beta"],
                       "reason": "fits"})
    assert selection.decision == "selected"
    assert [item.id for item in selection.items] == ["skill:beta"]
    assert selection.items[0].required is True


def test_parser_explicit_abstain():
    selection = parse({"decision": "abstain", "ids": []})
    assert selection.decision == "abstain"
    assert selection.items == []


def test_parser_rejects_unknown_id():
    with pytest.raises(ap.PreflightError) as excinfo:
        parse({"decision": "selected", "ids": ["skill:does-not-exist"]})
    assert excinfo.value.code == "selection_invalid:id_not_in_candidates"


def test_parser_rejects_missing_ids():
    with pytest.raises(ap.PreflightError) as excinfo:
        parse({"decision": "selected"})
    assert excinfo.value.code == "selection_invalid:selected_without_ids"


def test_parser_rejects_legacy_compact_shape():
    for payload in ({"id": "skill:alpha"},
                    {"decision": "selected", "id": "skill:alpha"}):
        with pytest.raises(ap.PreflightError):
            parse(payload)


def test_parser_rejects_unknown_decision():
    with pytest.raises(ap.PreflightError) as excinfo:
        parse({"decision": "lookup", "ids": ["skill:alpha"]})
    assert excinfo.value.code == "selection_invalid:decision"


def test_parser_rejects_non_object():
    with pytest.raises(ap.PreflightError) as excinfo:
        parse(["not", "an", "object"])
    assert excinfo.value.code == "selection_invalid:not_an_object"


# ---------------------------------------------------------------------------
# Request shape: tools, no format, keep_alive, num_ctx, token lift, 8 candidates
# ---------------------------------------------------------------------------

def test_request_is_a_function_call_over_the_candidate_enum():
    ids = ["skill:alpha", "skill:beta", "skill:gamma"]
    fixture = FakeOllama([tool_call_message("selected", ["skill:gamma"])])
    try:
        selection = run_selection(fixture, ids, context_length=4096,
                                  max_output_tokens=256, think=False)
        assert selection.decision == "selected"
        assert selection.items[0].id == "skill:gamma"

        chats = fixture.chat_requests()
        assert len(chats) == 1, "single round: no lookup"
        payload = chats[0]["payload"]
        assert "format" not in payload
        function = payload["tools"][0]["function"]
        assert payload["tools"][0]["type"] == "function"
        assert function["name"] == "select_capabilities"
        assert function["parameters"]["properties"]["ids"]["items"]["enum"] == ids
        assert payload["messages"][0]["content"] == ap.SELECTOR_SYSTEM
        assert payload["keep_alive"] == -1
        assert payload["stream"] is False
        assert payload["think"] is False
        assert payload["options"]["num_ctx"] == 4096
        assert payload["options"]["num_predict"] == 256
        user = payload["messages"][-1]["content"]
        assert "write alpha tests" in user
        assert all(item in user for item in ids)
    finally:
        fixture.stop()


def test_think_flag_is_forwarded():
    fixture = FakeOllama([tool_call_message("abstain")])
    try:
        run_selection(fixture, ["skill:alpha"], think=True)
        assert fixture.chat_requests()[0]["payload"]["think"] is True
    finally:
        fixture.stop()


def test_low_output_tokens_and_context_are_lifted():
    fixture = FakeOllama([tool_call_message("abstain")])
    try:
        run_selection(fixture, ["skill:alpha"], max_output_tokens=24,
                      context_length=1024)
        options = fixture.chat_requests()[0]["payload"]["options"]
        assert options["num_predict"] == ap.MODE3_MIN_OUTPUT_TOKENS
        assert options["num_ctx"] == ap.MODE3_MIN_CONTEXT_LENGTH
    finally:
        fixture.stop()


def test_request_offers_eight_candidates():
    ids = [f"skill:item-{index}" for index in range(12)]
    registry = FakeRegistry(ids)
    fixture = FakeOllama([pick_from_candidates("abstain")])
    try:
        with patch.object(ap, "_registry", return_value=registry), \
                patch.object(ap, "_api_config", return_value=FakeApiConfig()):
            select_with_ollama(ap, "anything", mode3_config(fixture.endpoint),
                               ap.Deadline(5.0))
        assert ap.CANDIDATE_LIMIT == 8
        assert registry.queries[0]["limit"] * 3 >= ap.CANDIDATE_FETCH_LIMIT >= 3 * ap.CANDIDATE_LIMIT
        payload = fixture.chat_requests()[0]["payload"]
        enum = payload["tools"][0]["function"]["parameters"][
            "properties"]["ids"]["items"]["enum"]
        assert enum == ids[:8]
    finally:
        fixture.stop()


def test_selector_makes_no_model_call_when_no_candidates():
    fixture = FakeOllama()
    try:
        selection = run_selection(fixture, [], prompt="say hello")
        assert selection.decision == "abstain"
        assert fixture.chat_requests() == []
    finally:
        fixture.stop()


def test_selector_rejects_id_outside_candidates():
    fixture = FakeOllama([tool_call_message("selected", ["skill:not-listed"])])
    try:
        with pytest.raises(ap.PreflightError) as excinfo:
            run_selection(fixture, ["skill:alpha"], prompt="task")
        assert excinfo.value.code == "selection_invalid:id_not_in_candidates"
    finally:
        fixture.stop()


def test_content_json_must_validate_against_the_same_schema():
    good = FakeOllama([ollama_reply({"decision": "selected",
                                     "ids": ["skill:alpha"]})])
    bad = FakeOllama([ollama_reply({"decision": "selected",
                                    "ids": ["skill:zzz"]})])
    try:
        assert run_selection(good, ["skill:alpha"]).items[0].id == "skill:alpha"
        with pytest.raises(ap.PreflightError):
            run_selection(bad, ["skill:alpha"])
    finally:
        good.stop()
        bad.stop()


# ---------------------------------------------------------------------------
# Deadline selection
# ---------------------------------------------------------------------------

def test_mode3_deadline_defaults_to_15_seconds(monkeypatch):
    monkeypatch.delenv(ap.ENV_DEADLINE_MS, raising=False)
    assert ap.deadline_seconds_for_config(mode3_config()) == 15.0
    assert ap.deadline_seconds_for_config(
        mode3_config(mode=ap.MODE_CUSTOM)) == ap.MODE2_DEFAULT_DEADLINE_SECONDS == 6.0
    assert ap.deadline_seconds_for_config(
        mode3_config(mode=ap.MODE_CUSTOM, deadline_ms=2500)) == 2.5
    assert ap.deadline_seconds_for_config() == 2.0


def test_deadline_env_override_wins(monkeypatch):
    monkeypatch.setenv(ap.ENV_DEADLINE_MS, "3000")
    assert ap.deadline_seconds_for_config(mode3_config()) == 3.0


def test_deadline_config_override_is_bounded(monkeypatch):
    monkeypatch.delenv(ap.ENV_DEADLINE_MS, raising=False)
    assert ap.deadline_seconds_for_config(
        mode3_config(deadline_ms=4000)) == 4.0
    # Mode 3 is capped at MODE3_HOOK_DEADLINE_SECONDS (15.0s) even via deadline_ms alias.
    assert ap.deadline_seconds_for_config(
        mode3_config(deadline_ms=99999)) == ap.MODE3_HOOK_DEADLINE_SECONDS
    assert ap.deadline_seconds_for_config(
        mode3_config(deadline_ms=1)) == ap.MIN_DEADLINE_SECONDS


# ---------------------------------------------------------------------------
# Fast readiness: /api/tags only, no chat test on the prompt path
# ---------------------------------------------------------------------------

def _provision_module():
    import mode3_auto_provision
    return mode3_auto_provision


def test_fast_readiness_uses_tags_only_and_sets_status():
    provision = _provision_module()
    fixture = FakeOllama()
    try:
        config = mode3_config(fixture.endpoint)
        started = time.monotonic()
        result = provision.check_model_availability(config, auto_provision=True)
        elapsed = time.monotonic() - started

        assert result.success is True
        assert elapsed < 0.5, f"readiness took {elapsed:.2f}s"
        assert fixture.chat_requests() == [], "readiness must not chat-test"
        status = provision.get_model_status(config)
        assert status["ollama_installed"] is True
        assert status["service_running"] is True
        assert status["model_available"] is True
        assert status["last_success"] is True
    finally:
        fixture.stop()


def test_missing_model_starts_background_pull_and_returns_fast():
    provision = _provision_module()
    fixture = FakeOllama()
    fixture.tags = []
    try:
        config = mode3_config(fixture.endpoint)
        started = time.monotonic()
        result = provision.check_model_availability(config, auto_provision=True)
        elapsed = time.monotonic() - started

        assert result.success is False
        assert "background" in result.message.lower()
        assert elapsed < 0.5, f"missing model blocked for {elapsed:.2f}s"
        status = provision.get_model_status(config)
        assert status["service_running"] is True
        assert status["model_available"] is False
    finally:
        fixture.stop()


def test_unreachable_service_marks_status_and_returns_fast():
    provision = _provision_module()
    # Port 9 is normally closed; auto_provision=False keeps this hermetic.
    config = mode3_config("http://127.0.0.1:9")
    started = time.monotonic()
    result = provision.check_model_availability(config, auto_provision=False)
    elapsed = time.monotonic() - started

    assert result.success is False
    assert elapsed < 0.5, f"unreachable service blocked for {elapsed:.2f}s"
    status = provision.get_model_status(config)
    assert status["service_running"] is False
    assert status["model_available"] is False


# ---------------------------------------------------------------------------
# preflight_context integration: readiness must not consume the deadline
# ---------------------------------------------------------------------------

def test_deadline_starts_after_mode3_readiness(monkeypatch):
    monkeypatch.setenv(ap.ENV_DEADLINE_MS, "1000")
    config = mode3_config()
    remaining_at_selection = []

    def slow_ready(_config, auto_install=False):
        time.sleep(0.8)
        return ap.ProvisionResult(True, "ready")

    def forbidden_monitor(*_args, **_kwargs):
        raise AssertionError("per-prompt background monitor must not start")

    def fake_select(_selector, _intent, _cards, _tool, deadline):
        remaining_at_selection.append(deadline.remaining())
        time.sleep(0.3)
        return {"decision": "abstain", "ids": []}

    mode3 = {
        "ensure_model_ready_for_preflight": slow_ready,
        "start_background_monitor": forbidden_monitor,
        "stop_all_monitors": lambda: None,
        "get_model_status": lambda _config: {},
    }
    if hasattr(ap.preflight_context, "_mode3_monitor_started"):
        delattr(ap.preflight_context, "_mode3_monitor_started")

    with patch.object(ap, "_read_model_snapshot", return_value=(config, {})), \
            patch.object(ap, "_mode3_available", return_value=True), \
            patch.object(ap, "_get_mode3_auto_provision", return_value=mode3), \
            patch.object(ap, "_registry", return_value=FakeRegistry(["skill:alpha"])), \
            patch.object(ap.OllamaSelector, "select", autospec=True,
                         side_effect=fake_select), \
            patch.object(ap, "registry_revision", return_value="rev"):
        result = ap.preflight_context("opencode", "task", {},
                                      fallback=lambda a, p: "legacy")

    assert result.effective_mode == ap.MODE_LOCAL
    assert remaining_at_selection, "selector was never called"
    assert remaining_at_selection[0] > 0.85, (
        "readiness consumed the selection budget: "
        f"{remaining_at_selection[0]:.2f}s left"
    )
