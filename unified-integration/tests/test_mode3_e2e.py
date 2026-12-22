#!/usr/bin/env python3
"""Mode 3 (local Ollama) end-to-end tests.

Tests the full Mode 3 pipeline:
- OllamaSelector function-calling selection with mocked Ollama endpoint
- provision_ollama_if_needed behavior
- preflight_context integration
- Fallback behavior on failures
"""

import os
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adaptive_preflight as ap
from preflight_local import (pick_from_candidates, select_with_ollama,
                             tool_call_message)


class OllamaFixture:
    """Scripted Ollama /api/chat endpoint recording every request."""

    def __init__(self, responses, delay=0.0):
        self.responses = list(responses)
        self.delay = delay
        self.requests = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                content_length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(content_length)) if content_length else {}
                record = {
                    "received_at": time.monotonic(),
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "payload": body,
                }
                outer.requests.append(record)
                if outer.delay:
                    time.sleep(outer.delay)
                item = outer.responses.pop(0) if outer.responses else None
                if callable(item):
                    item = item(body)
                if item is None:
                    status, document = 200, {"message": {"content": "{}"}}
                elif isinstance(item, tuple):
                    status, document = item
                else:
                    status, document = 200, item
                raw = json.dumps(document).encode()
                record["response"] = document
                record["status"] = status
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    record["completed_at"] = time.monotonic()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    @staticmethod
    def selection(decision, **extra):
        """Content-JSON reply (compatibility path: a model that ignored tools)."""
        content = json.dumps({"decision": decision, **extra})
        return {
            "model": "functiongemma:270m",
            "message": {"role": "assistant", "content": content},
            "done": True
        }

    @staticmethod
    def pick_skill():
        """Callable response: call select_capabilities with the first skill
        id of the candidate enum (deliverable by direct read)."""
        def respond(payload):
            enum = payload["tools"][0]["function"]["parameters"][
                "properties"]["ids"]["items"]["enum"]
            skill = next(i for i in enum if i.startswith("skill:"))
            return tool_call_message("selected", [skill])
        return respond

    @staticmethod
    def refusal():
        return {
            "model": "functiongemma:270m",
            "message": {"role": "assistant", "content": "I cannot help with that"},
            "done": True
        }

    @staticmethod
    def invalid_json():
        return {
            "model": "functiongemma:270m",
            "message": {"role": "assistant", "content": "definitely not json"},
            "done": True
        }


class PreflightTestCase:
    """Common isolation: fresh module, temp ui.api.json."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.api_file = self.root / "ui.api.json"
        self.env = {
            "AGENT_ENHANCEMENTS_STATE_DIR": str(self.root / 'ae-state'),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.api_file),
            "AGENT_MEMORY_ROOT": str(self.root / "memory"),
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "home" / ".config"),
        }
        self._saved_env = {key: os.environ.get(key) for key in self.env}
        for key, value in self.env.items():
            os.environ[key] = value
        self.module = ap

    def cleanup(self):
        for key in self.env:
            previous = getattr(self, '_saved_env', {}).get(key)
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
        self.tmp.cleanup()

    def write_model(self, document):
        """Write the ui.api.json "preflight" section."""
        doc = {
            "version": 2,
            "api_keys": {"PREFLIGHT_API_KEY": ["fixture-key"]},
            "connections": {},
            "mcp": {},
            "preflight": document
        }
        self.api_file.write_text(json.dumps(doc))

    def _api_doc(self):
        if self.api_file.exists():
            return json.loads(self.api_file.read_text())
        return {"version": 2, "api_keys": {"PREFLIGHT_API_KEY": ["fixture-key"]},
                "connections": {}, "mcp": {}}


def run_test(name, test_func):
    """Run a test and return result dict."""
    try:
        result = test_func()
        return {"test": name, "status": "PASS", "result": result}
    except Exception as e:
        import traceback
        return {"test": name, "status": "FAIL", "error": str(e), "traceback": traceback.format_exc()}


def test_local_selection_selected():
    """The backend returns a validated selection from the candidate set."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([pick_from_candidates("selected", 2)])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()
        selection = select_with_ollama(
            tc.module, "optimize slow query", config, tc.module.Deadline(5.0))
        enum = fixture.requests[0]["payload"]["tools"][0]["function"][
            "parameters"]["properties"]["ids"]["items"]["enum"]
        assert 2 <= len(enum) <= tc.module.CANDIDATE_LIMIT
        assert selection.decision == "selected"
        assert [i.id for i in selection.items] == enum[:2]
        assert all(i.required for i in selection.items)
        return {"decision": selection.decision, "items": [i.id for i in selection.items]}
    finally:
        fixture.stop()
        tc.cleanup()


def test_local_selection_abstain():
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([pick_from_candidates("abstain")])
        tc.write_model({"mode": 3, "endpoint": fixture.endpoint,
                        "model": "functiongemma:270m"})
        config = tc.module.load_model_config()
        selection = select_with_ollama(
            tc.module, "simple task", config, tc.module.Deadline(5.0))
        assert selection.decision == "abstain"
        return {"decision": selection.decision}
    finally:
        fixture.stop()
        tc.cleanup()


def test_local_selection_rejects_lookup_decision():
    """There is no lookup round: the decision enum is selected|abstain."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([tool_call_message("lookup")])
        tc.write_model({"mode": 3, "endpoint": fixture.endpoint,
                        "model": "functiongemma:270m"})
        config = tc.module.load_model_config()
        try:
            select_with_ollama(tc.module, "optimize query", config,
                               tc.module.Deadline(5.0))
            assert False, "lookup is not part of the selection contract"
        except tc.module.PreflightError as e:
            assert e.code == "selection_invalid:decision"
        assert len(fixture.requests) == 1
        return {"rounds": len(fixture.requests)}
    finally:
        fixture.stop()
        tc.cleanup()


def test_local_selection_invalid_json_fallback():
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([OllamaFixture.invalid_json()])
        tc.write_model({"mode": 3, "endpoint": fixture.endpoint,
                        "model": "functiongemma:270m"})
        config = tc.module.load_model_config()
        try:
            select_with_ollama(tc.module, "test", config, tc.module.Deadline(5.0))
            assert False, "Should have raised PreflightError"
        except tc.module.PreflightError as e:
            assert e.code == "invalid_json"
        return {"error_code": "invalid_json"}
    finally:
        fixture.stop()
        tc.cleanup()


def test_local_selection_id_outside_candidates_rejected():
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([tool_call_message("selected", ["skill:not-in-c"])])
        tc.write_model({"mode": 3, "endpoint": fixture.endpoint,
                        "model": "functiongemma:270m"})
        config = tc.module.load_model_config()
        try:
            select_with_ollama(tc.module, "optimize slow query", config,
                               tc.module.Deadline(5.0))
            assert False, "Should have raised PreflightError"
        except tc.module.PreflightError as e:
            assert e.code == "selection_invalid:id_not_in_candidates"
        return {"error_code": "id_not_in_candidates"}
    finally:
        fixture.stop()
        tc.cleanup()


def test_local_selection_request_is_function_calling():
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([pick_from_candidates("abstain")])
        tc.write_model({"mode": 3, "endpoint": fixture.endpoint,
                        "model": "functiongemma:270m", "max_output_tokens": 24,
                        "context_length": 1024, "think": False})
        config = tc.module.load_model_config()
        select_with_ollama(tc.module, "optimize slow query", config,
                           tc.module.Deadline(5.0))
        payload = fixture.requests[0]["payload"]
        assert fixture.requests[0]["path"] == "/api/chat"
        assert "format" not in payload
        assert payload["tools"][0]["function"]["name"] == "select_capabilities"
        assert payload["options"]["num_predict"] >= tc.module.MODE3_MIN_OUTPUT_TOKENS
        assert payload["options"]["num_ctx"] >= tc.module.MODE3_MIN_CONTEXT_LENGTH
        assert payload["think"] is False
        assert payload["keep_alive"] == -1
        return {"num_predict": payload["options"]["num_predict"]}
    finally:
        fixture.stop()
        tc.cleanup()


def test_local_selection_deadline_enforced():
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([pick_from_candidates("selected")], delay=2.0)
        tc.write_model({"mode": 3, "endpoint": fixture.endpoint,
                        "model": "functiongemma:270m"})
        config = tc.module.load_model_config()
        try:
            select_with_ollama(tc.module, "test", config,
                               tc.module.Deadline(0.5))
            assert False, "Should have raised PreflightError"
        except tc.module.PreflightError as e:
            assert e.code == "timeout"
        return {"error_code": "timeout"}
    finally:
        fixture.stop()
        tc.cleanup()


def test_provision_ollama_if_needed_not_installed():
    """Test provision_ollama_if_needed when Ollama not installed."""
    tc = PreflightTestCase()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()
        # Mock shutil.which to return None (Ollama not installed)
        with patch('shutil.which', return_value=None):
            result = tc.module.provision_ollama_if_needed(config)
            assert result.success == False
            assert "not installed" in result.message.lower()
        return {"success": result.success, "message": result.message}
    finally:
        tc.cleanup()


def test_provision_ollama_if_needed_mock_success():
    """Test provision_ollama_if_needed with mocked success."""
    tc = PreflightTestCase()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        # Mock the entire provisioning process
        import urllib.request
        original_urlopen = urllib.request.urlopen

        def mock_urlopen(req, timeout=None):
            url = req.get_full_url() if hasattr(req, 'get_full_url') else req
            if "/api/tags" in url:
                response = MagicMock()
                response.status = 200
                response.read.return_value = json.dumps({"models": []}).encode()
                response.__enter__ = lambda self: self
                response.__exit__ = lambda *args: None
                return response
            elif "/api/pull" in url:
                response = MagicMock()
                response.read.return_value = json.dumps({"status": "success"}).encode()
                response.__enter__ = lambda self: self
                response.__exit__ = lambda *args: None
                return response
            return original_urlopen(req, timeout)

        with patch('shutil.which', return_value='/usr/bin/ollama'), \
             patch('urllib.request.urlopen', side_effect=mock_urlopen), \
             patch('subprocess.Popen'), \
             patch('time.sleep'):

            result = tc.module.provision_ollama_if_needed(config)
            assert result.success == True
            assert "ready" in result.message.lower()
        return {"success": result.success, "message": result.message}
    finally:
        tc.cleanup()


def test_preflight_context_mode3_fallback_on_provision_fail():
    """Test preflight_context falls back to Mode 0 when Ollama provisioning fails."""
    tc = PreflightTestCase()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        # Mock provisioning to fail
        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(False, "Ollama not available")):
            result = tc.module.preflight_context(
                "codex", "test prompt", {},
                fallback=lambda a, p: "legacy context"
            )
            assert result.effective_mode == 0
            assert result.requested_mode == 3
            assert "ollama_provision_failed" in result.fallback_reason
            assert result.context == "legacy context"
        return {"effective_mode": result.effective_mode, "fallback_reason": result.fallback_reason}
    finally:
        tc.cleanup()


def test_preflight_context_mode3_abstain():
    """Test preflight_context returns empty context on abstain."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([pick_from_candidates("abstain")])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            result = tc.module.preflight_context(
                "codex", "optimize slow query", {},
                fallback=lambda a, p: "legacy context"
            )
            assert result.effective_mode == 3
            assert result.context == ""
        return {"effective_mode": result.effective_mode, "context": result.context}
    finally:
        fixture.stop()
        tc.cleanup()


def test_preflight_context_mode3_selected():
    """Test preflight_context returns package on successful selection."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([OllamaFixture.pick_skill()])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            result = tc.module.preflight_context(
                "codex", "optimize slow query", {},
                fallback=lambda a, p: "legacy context"
            )
            assert result.effective_mode == 3
            assert "preflight: selected capability package" in result.context
            chosen = fixture.requests[0]["response"]["message"]["tool_calls"][0][
                "function"]["arguments"]["ids"][0]
            assert chosen in result.context
        return {"effective_mode": result.effective_mode, "context_contains_package": True}
    finally:
        fixture.stop()
        tc.cleanup()


def test_preflight_context_mode3_unresolved_fallback():
    """A decision outside the shared schema falls back cleanly."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([tool_call_message("unresolved", reason="no capability")])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            result = tc.module.preflight_context(
                "codex", "optimize slow query", {},
                fallback=lambda a, p: "legacy context"
            )
            assert result.effective_mode == 0
            assert result.context == "legacy context"
            assert "selection_invalid:decision" in result.fallback_reason
        return {"effective_mode": result.effective_mode, "fallback_reason": result.fallback_reason}
    finally:
        fixture.stop()
        tc.cleanup()


def test_status_report_mode3():
    """Test status_report for Mode 3."""
    tc = PreflightTestCase()
    try:
        tc.write_model({
            "mode": 3,
            "provider": "ollama",
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m",
            "device": "cpu",
            "context_length": 1024,
            "max_output_tokens": 256
        })
        report = tc.module.status_report()
        assert report["requested_mode"] == 3
        assert report["effective_mode"] == 3
        assert report["provider"] == "ollama"
        assert report["endpoint"] == "http://127.0.0.1:11434"
        assert report["model"] == "functiongemma:270m"
        assert report["device"] == "cpu"
        assert report["context_length"] == 1024
        assert report["max_output_tokens"] == 256
        assert "diagnosis" not in report or report["diagnosis"] == ""
        return {
            "requested_mode": report["requested_mode"],
            "effective_mode": report["effective_mode"],
            "provider": report["provider"],
            "model": report["model"]
        }
    finally:
        tc.cleanup()


def test_mode3_config_reload_per_prompt():
    """Test Mode 3 config is re-read per prompt (no caching)."""
    tc = PreflightTestCase()
    try:
        # First config
        tc.write_model({"mode": 3, "model": "model-a"})
        config1 = tc.module.load_model_config()
        assert config1.model == "model-a"

        # Change config
        tc.write_model({"mode": 3, "model": "model-b"})
        config2 = tc.module.load_model_config()
        assert config2.model == "model-b"

        # Remove config
        tc.api_file.unlink()
        config3 = tc.module.load_model_config()
        assert config3.mode == 0

        return {"config1_model": config1.model, "config2_model": config2.model, "config3_mode": config3.mode}
    finally:
        tc.cleanup()


def run_all_tests():
    """Run all tests and return results as JSON."""
    tests = [
        ("local_selection_selected", test_local_selection_selected),
        ("local_selection_abstain", test_local_selection_abstain),
        ("local_selection_rejects_lookup_decision", test_local_selection_rejects_lookup_decision),
        ("local_selection_invalid_json_fallback", test_local_selection_invalid_json_fallback),
        ("local_selection_id_outside_candidates_rejected", test_local_selection_id_outside_candidates_rejected),
        ("local_selection_request_is_function_calling", test_local_selection_request_is_function_calling),
        ("local_selection_deadline_enforced", test_local_selection_deadline_enforced),
        ("provision_ollama_if_needed_not_installed", test_provision_ollama_if_needed_not_installed),
        ("provision_ollama_if_needed_mock_success", test_provision_ollama_if_needed_mock_success),
        ("preflight_context_mode3_fallback_on_provision_fail", test_preflight_context_mode3_fallback_on_provision_fail),
        ("preflight_context_mode3_abstain", test_preflight_context_mode3_abstain),
        ("preflight_context_mode3_selected", test_preflight_context_mode3_selected),
        ("preflight_context_mode3_unresolved_fallback", test_preflight_context_mode3_unresolved_fallback),
        ("status_report_mode3", test_status_report_mode3),
        ("mode3_config_reload_per_prompt", test_mode3_config_reload_per_prompt),
    ]

    results = []
    passed = 0
    failed = 0

    for name, test_func in tests:
        result = run_test(name, test_func)
        results.append(result)
        if result["status"] == "PASS":
            passed += 1
        else:
            failed += 1
        print(f"{'✓' if result['status'] == 'PASS' else '✗'} {name}")
        if result["status"] == "FAIL":
            print(f"  Error: {result.get('error', 'Unknown')}")

    summary = {
        "total": len(tests),
        "passed": passed,
        "failed": failed,
        "success_rate": f"{passed/len(tests)*100:.1f}%"
    }

    return {
        "summary": summary,
        "tests": results
    }


if __name__ == "__main__":
    results = run_all_tests()
    print("\n" + "="*50)
    print(f"Summary: {results['summary']['passed']}/{results['summary']['total']} passed ({results['summary']['success_rate']})")
    print("="*50)
    print(json.dumps(results, indent=2))

    import sys
    sys.exit(0 if results['summary']['failed'] == 0 else 1)
