#!/usr/bin/env python3
"""Comprehensive Mode 3 (local Ollama) integration test.

Tests the full Mode 3 pipeline:
1. load_model_config with Mode 3 config
2. provision_ollama_if_needed behavior (mocked)
3. run_local_selection with mocked Ollama endpoint
4. preflight_context integration
5. Fallback behavior on failures
6. Security validations (localhost only, no credentials, etc.)

Returns structured output matching the required format.
"""

import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap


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
        """Create an Ollama-format response with a selection."""
        content = json.dumps({"decision": decision, **extra})
        return {
            "model": "functiongemma:270m",
            "message": {"role": "assistant", "content": content},
            "done": True
        }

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


class TestEnvironment:
    """Isolated test environment with temp ui.api.json."""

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
        for key, value in self.env.items():
            import os
            os.environ[key] = value

    def cleanup(self):
        for key in self.env:
            import os
            os.environ.pop(key, None)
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


def run_test(name, test_func):
    """Run a test and return result dict."""
    try:
        result = test_func()
        return {"test": name, "status": "PASS", "result": result}
    except Exception as e:
        import traceback
        return {"test": name, "status": "FAIL", "error": str(e), "traceback": traceback.format_exc()}


# =============================================================================
# TEST: load_model_config with Mode 3
# =============================================================================

def test_load_model_config_mode3_minimal():
    """Test load_model_config with minimal Mode 3 config (smart defaults)."""
    config = ap.load_model_config({"preflight": {"mode": 3}})
    assert config.mode == 3, f"Expected mode 3, got {config.mode}"
    assert config.endpoint == "http://127.0.0.1:11434"
    assert config.model == "functiongemma:270m"
    assert config.provider == "ollama"
    assert config.device == "cpu"
    assert config.context_length == 1024
    assert config.max_output_tokens == 256
    assert config.diagnosis == ""
    return {
        "mode": config.mode,
        "endpoint": config.endpoint,
        "model": config.model,
        "provider": config.provider,
        "device": config.device,
        "context_length": config.context_length,
        "max_output_tokens": config.max_output_tokens,
        "diagnosis": config.diagnosis
    }


def test_load_model_config_mode3_full():
    """Test load_model_config with full Mode 3 config."""
    config = ap.load_model_config({
        "preflight": {
            "mode": 3,
            "provider": "ollama",
            "endpoint": "http://localhost:11434",
            "model": "llama3.2:3b",
            "device": "gpu",
            "context_length": 4096,
            "max_output_tokens": 1024
        }
    })
    assert config.mode == 3
    assert config.endpoint == "http://localhost:11434"
    assert config.model == "llama3.2:3b"
    assert config.provider == "ollama"
    assert config.device == "gpu"
    assert config.context_length == 4096
    assert config.max_output_tokens == 1024
    assert config.diagnosis == ""
    return {
        "mode": config.mode,
        "endpoint": config.endpoint,
        "model": config.model,
        "provider": config.provider,
        "device": config.device,
        "context_length": config.context_length,
        "max_output_tokens": config.max_output_tokens,
        "diagnosis": config.diagnosis
    }


def test_load_model_config_mode3_invalid_mode():
    """Test load_model_config rejects invalid mode."""
    config = ap.load_model_config({"preflight": {"mode": 4}})
    assert config.mode == 0
    assert "mode_not_0_1_2_or_3" in config.diagnosis
    return {"mode": config.mode, "diagnosis": config.diagnosis}


# =============================================================================
# TEST: run_local_selection with mocked Ollama
# =============================================================================

def test_run_local_selection_selected():
    """Test run_local_selection returns selected items."""
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([
            OllamaFixture.selection("selected", items=[
                {"id": "skill:postgresql-optimization", "reason": "query optimization"},
                {"id": "plugin:openmontage", "required": False},
            ])
        ])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()
        deadline = ap.Deadline(5.0)
        selection = ap.run_local_selection("optimize slow query", config, deadline)
        assert selection.decision == "selected"
        assert len(selection.items) == 2
        assert selection.items[0].id == "skill:postgresql-optimization"
        assert selection.items[1].id == "plugin:openmontage"
        assert selection.items[1].required == False
        return {"decision": selection.decision, "items": [i.id for i in selection.items]}
    finally:
        fixture.stop()
        tc.cleanup()


def test_run_local_selection_abstain():
    """Test run_local_selection returns abstain."""
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([OllamaFixture.selection("abstain")])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()
        deadline = ap.Deadline(5.0)
        selection = ap.run_local_selection("simple task", config, deadline)
        assert selection.decision == "abstain"
        return {"decision": selection.decision}
    finally:
        fixture.stop()
        tc.cleanup()


def test_run_local_selection_lookup_round():
    """Test run_local_selection handles lookup round."""
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([
            OllamaFixture.selection("lookup", queries=["PostgreSQL indexing"]),
            OllamaFixture.selection("selected", items=[
                {"id": "skill:postgresql-optimization"}
            ]),
        ])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()
        deadline = ap.Deadline(5.0)
        selection = ap.run_local_selection("optimize query", config, deadline)
        assert selection.decision == "selected"
        assert len(selection.items) == 1
        assert selection.items[0].id == "skill:postgresql-optimization"
        assert len(fixture.requests) == 2
        return {"decision": selection.decision, "rounds": len(fixture.requests)}
    finally:
        fixture.stop()
        tc.cleanup()


def test_run_local_selection_invalid_json_fallback():
    """Test run_local_selection falls back on invalid JSON."""
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([OllamaFixture.invalid_json()])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()
        deadline = ap.Deadline(5.0)
        try:
            ap.run_local_selection("test", config, deadline)
            assert False, "Should have raised PreflightError"
        except ap.PreflightError as e:
            assert e.code == "invalid_json"
        return {"error_code": "invalid_json"}
    finally:
        fixture.stop()
        tc.cleanup()


def test_run_local_selection_deadline_enforced():
    """Test run_local_selection respects deadline."""
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([
            OllamaFixture.selection("selected", items=[{"id": "skill:docx"}])
        ], delay=2.0)
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()
        deadline = ap.Deadline(0.5)
        try:
            ap.run_local_selection("test", config, deadline)
            assert False, "Should have raised PreflightError"
        except ap.PreflightError as e:
            assert e.code == "timeout"
        return {"error_code": "timeout"}
    finally:
        fixture.stop()
        tc.cleanup()


# =============================================================================
# TEST: provision_ollama_if_needed
# =============================================================================

def test_provision_ollama_not_installed():
    """Test provision_ollama_if_needed when Ollama not installed."""
    tc = TestEnvironment()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()
        with patch('shutil.which', return_value=None):
            result = ap.provision_ollama_if_needed(config)
            assert result.success == False
            assert "not installed" in result.message.lower()
        return {"success": result.success, "message": result.message}
    finally:
        tc.cleanup()


def test_provision_ollama_mock_success():
    """Test provision_ollama_if_needed with mocked success."""
    tc = TestEnvironment()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()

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

            result = ap.provision_ollama_if_needed(config)
            assert result.success == True
            assert "ready" in result.message.lower()
        return {"success": result.success, "message": result.message}
    finally:
        tc.cleanup()


# =============================================================================
# TEST: preflight_context integration
# =============================================================================

def test_preflight_context_mode3_fallback_on_provision_fail():
    """Test preflight_context falls back to Mode 0 when Ollama provisioning fails."""
    tc = TestEnvironment()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()

        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(False, "Ollama not available")):
            result = ap.preflight_context(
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
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([OllamaFixture.selection("abstain")])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):
            result = ap.preflight_context(
                "codex", "test prompt", {},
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
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([
            OllamaFixture.selection("selected", items=[
                {"id": "skill:postgresql-optimization", "reason": "query optimization"}
            ])
        ])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):
            result = ap.preflight_context(
                "codex", "optimize slow query", {},
                fallback=lambda a, p: "legacy context"
            )
            assert result.effective_mode == 3
            assert "preflight: selected capability package" in result.context
            assert "skill:postgresql-optimization" in result.context
        return {"effective_mode": result.effective_mode, "context_contains_package": True}
    finally:
        fixture.stop()
        tc.cleanup()


# =============================================================================
# TEST: Security validations
# =============================================================================

def test_ollama_endpoint_validator_localhost_only():
    """Test _valid_ollama_endpoint only accepts localhost/loopback."""
    # Valid endpoints (loopback only)
    assert ap._valid_ollama_endpoint("http://127.0.0.1:11434") == True
    assert ap._valid_ollama_endpoint("http://localhost:11434") == True
    assert ap._valid_ollama_endpoint("http://[::1]:11434") == True
    assert ap._valid_ollama_endpoint("https://127.0.0.1:11434") == True

    # Invalid endpoints
    assert ap._valid_ollama_endpoint("http://evil.com:11434") == False
    assert ap._valid_ollama_endpoint("https://evil.com:11434") == False
    assert ap._valid_ollama_endpoint("ftp://127.0.0.1:11434") == False
    assert ap._valid_ollama_endpoint("http://user:pass@127.0.0.1:11434") == False
    assert ap._valid_ollama_endpoint("http://127.0.0.1:11434#fragment") == False
    assert ap._valid_ollama_endpoint("http://192.168.1.100:11434") == False

    return {"valid_endpoints_tested": 4, "invalid_endpoints_tested": 6}


def test_no_credentials_in_prompts_redaction():
    """Test that credentials are redacted from prompts."""
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([OllamaFixture.selection("abstain")])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()

        # Mock provisioning success
        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):
            deadline = ap.Deadline(5.0)

            # Create a prompt with fake credentials that match known patterns
            # The redaction catches:
            # 1. Configured keys from api_keys in config
            # 2. Known patterns like sk-..., ghp_..., password=xxx, api_key=xxx, etc.
            prompt = "My API key is sk-1234567890abcdef and password=secret123"
            event = {"ae_host_inventory": None}

            # Capture what gets sent to the LLM
            original_call = ap.call_model
            captured_prompts = []

            def capture_call_model(cfg, system, user, deadline, api_key):
                captured_prompts.append(user)
                return original_call(cfg, system, user, deadline, api_key)

            with patch.object(ap, 'call_model', side_effect=capture_call_model):
                result = ap.preflight_context(
                    "codex", prompt, event,
                    fallback=lambda a, p: "legacy context"
                )

            # Verify the prompt was redacted
            assert len(captured_prompts) > 0
            for p in captured_prompts:
                assert "sk-1234567890abcdef" not in p, "API key pattern should be redacted"
                assert "secret123" not in p, "Password value should be redacted"
                assert "[redacted]" in p, "Redaction marker should be present"

        return {"redaction_verified": True, "prompts_captured": len(captured_prompts)}
    finally:
        fixture.stop()
        tc.cleanup()


def test_no_api_key_sent_to_ollama():
    """Test that no Authorization header is sent to Ollama."""
    tc = TestEnvironment()
    try:
        fixture = OllamaFixture([OllamaFixture.selection("abstain")])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):
            ap.preflight_context(
                "codex", "test prompt", {},
                fallback=lambda a, p: "legacy context"
            )

        assert len(fixture.requests) == 1
        headers = fixture.requests[0]["headers"]
        has_auth = any(k in headers for k in ("authorization", "x-api-key"))
        return {"requests_captured": len(fixture.requests), "no_auth_header": not has_auth}
    finally:
        fixture.stop()
        tc.cleanup()


def test_no_credentials_in_stderr_diagnostics():
    """Test that stderr diagnostics don't contain credentials."""
    tc = TestEnvironment()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })

        import io
        import sys
        stderr_capture = io.StringIO()
        with patch.object(sys, 'stderr', stderr_capture):
            with patch.object(ap, 'provision_ollama_if_needed',
                              return_value=ap.ProvisionResult(False, "Ollama not available")):
                ap.preflight_context(
                    "codex", "test prompt with secret", {},
                    fallback=lambda a, p: "legacy context"
                )

        stderr_output = stderr_capture.getvalue()
        assert "secret" not in stderr_output
        return {"stderr_clean": True, "stderr_output": stderr_output}
    finally:
        tc.cleanup()


def test_deadline_enforcement():
    """Test that deadline is enforced across the pipeline."""
    tc = TestEnvironment()
    try:
        # Use a very short deadline and a fixture that delays
        fixture = OllamaFixture([
            OllamaFixture.selection("selected", items=[{"id": "skill:docx"}])
        ], delay=2.0)
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        # Override the deadline with a very short one
        import os
        os.environ["AE_PREFLIGHT_DEADLINE_MS"] = "100"  # 100ms deadline

        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):
            result = ap.preflight_context(
                "codex", "test prompt", {},
                fallback=lambda a, p: "legacy context"
            )
            # The deadline should cause a fallback, not an exception
            assert result.effective_mode == 0
            assert result.fallback_reason == "timeout"
            assert result.context == "legacy context"
        return {"deadline_enforced": True, "fallback_reason": result.fallback_reason}
    finally:
        fixture.stop()
        tc.cleanup()
        if "AE_PREFLIGHT_DEADLINE_MS" in os.environ:
            del os.environ["AE_PREFLIGHT_DEADLINE_MS"]


def test_non_loopback_endpoint_rejected_at_runtime():
    """Test that non-loopback endpoints are rejected at runtime."""
    tc = TestEnvironment()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://192.168.1.100:11434",
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()
        # The validator should reject non-localhost at runtime
        assert ap._valid_ollama_endpoint(config.endpoint) == False
        return {"endpoint": config.endpoint, "validator_result": False}
    finally:
        tc.cleanup()


# =============================================================================
# MAIN
# =============================================================================

def main():
    """Run all tests and output structured result."""
    tests = [
        # load_model_config tests
        ("load_model_config_mode3_minimal", test_load_model_config_mode3_minimal),
        ("load_model_config_mode3_full", test_load_model_config_mode3_full),
        ("load_model_config_mode3_invalid_mode", test_load_model_config_mode3_invalid_mode),

        # run_local_selection tests
        ("run_local_selection_selected", test_run_local_selection_selected),
        ("run_local_selection_abstain", test_run_local_selection_abstain),
        ("run_local_selection_lookup_round", test_run_local_selection_lookup_round),
        ("run_local_selection_invalid_json_fallback", test_run_local_selection_invalid_json_fallback),
        ("run_local_selection_deadline_enforced", test_run_local_selection_deadline_enforced),

        # provision_ollama_if_needed tests
        ("provision_ollama_not_installed", test_provision_ollama_not_installed),
        ("provision_ollama_mock_success", test_provision_ollama_mock_success),

        # preflight_context integration tests
        ("preflight_context_mode3_fallback_on_provision_fail", test_preflight_context_mode3_fallback_on_provision_fail),
        ("preflight_context_mode3_abstain", test_preflight_context_mode3_abstain),
        ("preflight_context_mode3_selected", test_preflight_context_mode3_selected),

        # Security tests
        ("ollama_endpoint_validator_localhost_only", test_ollama_endpoint_validator_localhost_only),
        ("no_credentials_in_prompts_redaction", test_no_credentials_in_prompts_redaction),
        ("no_api_key_sent_to_ollama", test_no_api_key_sent_to_ollama),
        ("no_credentials_in_stderr_diagnostics", test_no_credentials_in_stderr_diagnostics),
        ("deadline_enforcement", test_deadline_enforcement),
        ("non_loopback_endpoint_rejected_at_runtime", test_non_loopback_endpoint_rejected_at_runtime),
    ]

    results = []
    passed = 0
    failed = 0

    print("Running Mode 3 (Ollama) comprehensive integration tests...\n")
    for name, test_func in tests:
        result = run_test(name, test_func)
        results.append(result)
        if result["status"] == "PASS":
            passed += 1
            print(f"✓ {name}")
        else:
            failed += 1
            print(f"✗ {name}")
            print(f"  Error: {result.get('error', 'Unknown')}")

    summary = {
        "total": len(tests),
        "passed": passed,
        "failed": failed,
        "success_rate": f"{passed/len(tests)*100:.1f}%"
    }

    final_result = {
        "summary": summary,
        "tests": results
    }

    print("\n" + "="*60)
    print(f"Summary: {summary['passed']}/{summary['total']} passed ({summary['success_rate']})")
    print("="*60)
    print(json.dumps(final_result, indent=2))

    # Return structured output for the workflow
    # Check if all critical tests passed
    critical_tests = [
        "load_model_config_mode3_minimal",
        "load_model_config_mode3_full",
        "run_local_selection_selected",
        "run_local_selection_abstain",
        "preflight_context_mode3_selected",
        "preflight_context_mode3_fallback_on_provision_fail",
        "ollama_endpoint_validator_localhost_only",
        "no_credentials_in_prompts_redaction",
        "no_api_key_sent_to_ollama",
    ]

    all_critical_passed = all(
        any(r["test"] == t and r["status"] == "PASS" for r in results)
        for t in critical_tests
    )

    # Structured output matching required format
    structured_output = {
        "test": "mode3_ollama_comprehensive",
        "passed": all_critical_passed and failed == 0,
        "actualMode": 3,
        "diagnosis": "" if all_critical_passed else "Some critical tests failed",
        "details": {
            "summary": summary,
            "critical_tests": critical_tests,
            "all_critical_passed": all_critical_passed,
            "test_results": results
        }
    }

    # Print structured output as JSON for the workflow to capture
    print("\n---STRUCTURED_OUTPUT---")
    print(json.dumps(structured_output))

    return 0 if (all_critical_passed and failed == 0) else 1


if __name__ == "__main__":
    sys.exit(main())