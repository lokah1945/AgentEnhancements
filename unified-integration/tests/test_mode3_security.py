#!/usr/bin/env python3
"""Mode 3 (local Ollama) SECURITY tests.

Tests cover the security requirements from the adaptive preflight contract:
1. Verify Ollama endpoint only accepts localhost (127.0.0.1, ::1)
2. Test rejection of non-localhost endpoints
3. Verify no credentials in prompts (redaction works)
4. Test Mode 3 falls back to Mode 0 on:
   - Ollama not running
   - Model pull failure
   - Timeout
   - Invalid JSON output
   - Schema validation failure
   - Registry validation failure (fictitious IDs)
5. Verify no credentials leak in stderr diagnostics
6. Test deadline enforcement
"""

import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch, MagicMock
import os
import subprocess
import ipaddress

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap
sys.path.insert(0, str(Path(__file__).resolve().parent))
from preflight_local import (pick_from_candidates, select_with_ollama,  # noqa: E402
                             tool_call_message)

SELECT_PROMPT = "write python unit tests with pytest"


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

    @staticmethod
    def schema_invalid():
        """Return a response with valid JSON but invalid schema (missing required fields)."""
        return {
            "model": "functiongemma:270m",
            "message": {"role": "assistant", "content": '{"decision": "selected", "ids": []}'},
            "done": True
        }

    @staticmethod
    def fictitious_id():
        """Return a response with a fictitious capability ID."""
        return {
            "model": "functiongemma:270m",
            **tool_call_message("selected", ["skill:nonexistent-skill-12345"])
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


# ==============================================================================
# SECURITY TESTS
# ==============================================================================

# 1. Verify Ollama endpoint only accepts localhost (127.0.0.1, ::1)
def test_ollama_endpoint_validator_localhost_only():
    """Test that _valid_ollama_endpoint only accepts loopback addresses."""
    # Valid endpoints (loopback only)
    assert ap._valid_ollama_endpoint("http://127.0.0.1:11434") == True, "127.0.0.1 should be valid"
    assert ap._valid_ollama_endpoint("http://localhost:11434") == True, "localhost should be valid"
    assert ap._valid_ollama_endpoint("http://[::1]:11434") == True, "IPv6 loopback with brackets should be valid"
    assert ap._valid_ollama_endpoint("https://127.0.0.1:11434") == True, "HTTPS 127.0.0.1 should be valid"
    assert ap._valid_ollama_endpoint("https://localhost:11434") == True, "HTTPS localhost should be valid"

    # Invalid endpoints - non-loopback
    assert ap._valid_ollama_endpoint("http://evil.com:11434") == False, "evil.com should be rejected"
    assert ap._valid_ollama_endpoint("https://evil.com:11434") == False, "HTTPS evil.com should be rejected"
    assert ap._valid_ollama_endpoint("http://192.168.1.100:11434") == False, "LAN IP should be rejected"
    assert ap._valid_ollama_endpoint("http://10.0.0.1:11434") == False, "Private IP should be rejected"
    assert ap._valid_ollama_endpoint("http://8.8.8.8:11434") == False, "Public IP should be rejected"
    assert ap._valid_ollama_endpoint("http://0.0.0.0:11434") == False, "0.0.0.0 should be rejected"

    # Invalid - credentials in URL
    assert ap._valid_ollama_endpoint("http://user:pass@127.0.0.1:11434") == False, "Credentials in URL should be rejected"

    # Invalid - fragment
    assert ap._valid_ollama_endpoint("http://127.0.0.1:11434#fragment") == False, "Fragment should be rejected"

    # Invalid - wrong scheme
    assert ap._valid_ollama_endpoint("ftp://127.0.0.1:11434") == False, "FTP scheme should be rejected"
    assert ap._valid_ollama_endpoint("ws://127.0.0.1:11434") == False, "WebSocket scheme should be rejected"

    # Without brackets, IPv6 is not parsed correctly
    assert ap._valid_ollama_endpoint("http://::1:11434") == False, "IPv6 without brackets should be rejected"

    return {
        "valid_endpoints_tested": 5,
        "invalid_endpoints_tested": 11
    }


# 2. Test rejection of non-localhost endpoints at config load time (deferred validation)
def test_mode3_rejects_non_localhost_endpoint_at_runtime():
    """Test that non-localhost endpoints are rejected at runtime (provisioning time)."""
    tc = PreflightTestCase()
    try:
        # Configure with non-localhost endpoint
        tc.write_model({
            "mode": 3,
            "endpoint": "http://evil.com:11434",
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        # Fail closed at load: no request may reach a non-loopback host.
        assert config.mode == 0
        assert config.diagnosis == "mode3_settings_invalid:endpoint"
        assert ap._valid_ollama_endpoint("http://evil.com:11434") is False

        result = tc.module.preflight_context(
            "codex", "test prompt", {}, fallback=lambda a, p: "legacy context")
        assert result.effective_mode == 0
        assert result.context == "legacy context"
        return {"config_mode": config.mode, "validator_result": False}
    finally:
        tc.cleanup()


# 3. Verify no credentials in prompts (redaction works)
def test_no_credentials_in_prompts_redaction():
    """Test that credentials are redacted from prompts before sending to LLM."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([pick_from_candidates("abstain")])
        # Add a configured API key to the config
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        # Mock provisioning success
        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            deadline = tc.module.Deadline(5.0)

            # Create a prompt with fake credentials that match known patterns
            # The redaction catches:
            # 1. Configured keys from api_keys in config
            # 2. Known patterns like sk-..., ghp_..., password=xxx, api_key=xxx, etc.
            prompt = "write python unit tests. My API key is sk-1234567890abcdef and password=secret123"
            event = {"ae_host_inventory": None}

            # Capture what gets sent to the LLM
            original_select = tc.module.OllamaSelector.select
            captured_prompts = []

            def capture_call(selector, intent, cards, tool_def, deadline):
                captured_prompts.append(
                    tc.module.selection_user_message(intent, cards))
                return original_select(selector, intent, cards, tool_def, deadline)

            with patch.object(tc.module.OllamaSelector, 'select',
                              autospec=True, side_effect=capture_call):
                result = tc.module.preflight_context(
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


# 4a. Test Mode 3 falls back to Mode 0 on Ollama not running
def test_fallback_on_ollama_not_running():
    """Test fallback when Ollama service is not running.

    Uses a closed loopback port and disables background provisioning so
    the test never touches a real Ollama service on 11434.
    """
    import mode3_auto_provision

    tc = PreflightTestCase()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:9",
            "model": "functiongemma:270m"
        })

        with patch.object(mode3_auto_provision,
                          "_start_background_provision",
                          return_value=False):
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


# 4b. Test Mode 3 falls back to Mode 0 on Model pull failure
def test_fallback_on_model_pull_failure():
    """Test fallback when model pull fails."""
    tc = PreflightTestCase()
    try:
        tc.write_model({
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        # Mock provisioning to fail on model pull
        def mock_provision(config):
            return tc.module.ProvisionResult(False, "Failed to pull model: connection refused")

        with patch.object(tc.module, '_mode3_readiness', side_effect=mock_provision):
            result = tc.module.preflight_context(
                "codex", "test prompt", {},
                fallback=lambda a, p: "legacy context"
            )

        assert result.effective_mode == 0
        assert result.requested_mode == 3
        assert "ollama_provision_failed" in result.fallback_reason

        return {"effective_mode": result.effective_mode, "fallback_reason": result.fallback_reason}
    finally:
        tc.cleanup()


# 4c. Test Mode 3 falls back to Mode 0 on Timeout
def test_fallback_on_timeout():
    """Test fallback when Ollama request times out."""
    tc = PreflightTestCase()
    try:
        # Create a slow fixture that exceeds deadline
        fixture = OllamaFixture([
            pick_from_candidates()
        ], delay=2.0)  # 2 second delay

        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            deadline = tc.module.Deadline(0.5)  # 500ms deadline

            try:
                select_with_ollama(tc.module, SELECT_PROMPT, config, deadline)
                assert False, "Should have raised PreflightError"
            except tc.module.PreflightError as e:
                assert e.code == "timeout"

        return {"error_code": "timeout"}
    finally:
        fixture.stop()
        tc.cleanup()


# 4d. Test Mode 3 falls back to Mode 0 on Invalid JSON output
def test_fallback_on_invalid_json():
    """Test fallback when LLM returns invalid JSON."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([OllamaFixture.invalid_json()])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            deadline = tc.module.Deadline(5.0)

            try:
                select_with_ollama(tc.module, SELECT_PROMPT, config, deadline)
                assert False, "Should have raised PreflightError"
            except tc.module.PreflightError as e:
                assert e.code == "invalid_json"

        return {"error_code": "invalid_json"}
    finally:
        fixture.stop()
        tc.cleanup()


# 4e. Test Mode 3 falls back to Mode 0 on Schema validation failure
def test_fallback_on_schema_validation_failure():
    """Test fallback when LLM returns JSON that fails schema validation."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([OllamaFixture.schema_invalid()])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            deadline = tc.module.Deadline(5.0)

            try:
                select_with_ollama(tc.module, SELECT_PROMPT, config, deadline)
                assert False, "Should have raised PreflightError"
            except tc.module.PreflightError as e:
                assert e.code == "selection_invalid:selected_without_ids"

        return {"error_code": "selection_invalid:selected_without_ids"}
    finally:
        fixture.stop()
        tc.cleanup()


# 4f. Test Mode 3 falls back to Mode 0 on Registry validation failure (fictitious IDs)
def test_fallback_on_fictitious_ids():
    """Test fallback when LLM returns fictitious capability IDs."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([OllamaFixture.fictitious_id()])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            deadline = tc.module.Deadline(5.0)

            # The schema enum only offers ranked candidates, so a
            # fictitious id is rejected before any package is built.
            try:
                select_with_ollama(tc.module, SELECT_PROMPT, config, deadline)
                assert False, "Should have raised PreflightError"
            except tc.module.PreflightError as e:
                assert e.code == "selection_invalid:id_not_in_candidates"

        return {"error_code": "selection_invalid:id_not_in_candidates"}
    finally:
        fixture.stop()
        tc.cleanup()


# 5. Verify no credentials leak in stderr diagnostics
def test_no_credentials_in_stderr_diagnostics():
    """Test that credentials don't leak in stderr diagnostic messages."""
    tc = PreflightTestCase()
    try:
        import io
        import sys

        # Capture stderr
        old_stderr = sys.stderr
        captured_stderr = io.StringIO()
        sys.stderr = captured_stderr

        try:
            tc.write_model({
                "mode": 3,
                "endpoint": "http://127.0.0.1:11434",
                "model": "functiongemma:270m"
            })
            config = tc.module.load_model_config()

            # Mock provisioning to fail with a message containing a fake secret
            def mock_provision(config):
                return tc.module.ProvisionResult(False, "Failed: api_key=sk-secret123")

            with patch.object(tc.module, '_mode3_readiness', side_effect=mock_provision):
                result = tc.module.preflight_context(
                    "codex", "test prompt", {},
                    fallback=lambda a, p: "legacy context"
                )

            stderr_output = captured_stderr.getvalue()

            # Verify no credentials in stderr
            assert "sk-secret123" not in stderr_output, "API key leaked in stderr"
            assert "secret" not in stderr_output.lower() or "secret" in "fallback", "Secret leaked in stderr"

            # Verify diagnosis message is bounded
            assert "[AgentEnhancements] preflight:" in stderr_output
            assert "ollama_provision_failed" in stderr_output

        finally:
            sys.stderr = old_stderr

        return {"stderr_clean": True, "stderr_output": captured_stderr.getvalue()[:200]}
    finally:
        tc.cleanup()


# 6. Test deadline enforcement
def test_deadline_enforcement():
    """Test that deadline is strictly enforced throughout the pipeline."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([
            pick_from_candidates()
        ], delay=0.5)  # 500ms delay

        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            # Test 1: Deadline shorter than delay
            deadline = tc.module.Deadline(0.1)  # 100ms deadline

            try:
                select_with_ollama(tc.module, SELECT_PROMPT, config, deadline)
                assert False, "Should have raised PreflightError"
            except tc.module.PreflightError as e:
                assert e.code == "timeout"

            # Test 2: a second slow response against a 150 ms budget
            fixture2 = OllamaFixture([pick_from_candidates()], delay=0.5)

            tc.write_model({
                "mode": 3,
                "endpoint": fixture2.endpoint,
                "model": "functiongemma:270m"
            })
            config2 = tc.module.load_model_config()

            with patch.object(tc.module, '_mode3_readiness',
                              return_value=tc.module.ProvisionResult(True, "OK")):
                deadline2 = tc.module.Deadline(0.15)  # 150ms deadline
                try:
                    select_with_ollama(tc.module, SELECT_PROMPT, config2, deadline2)
                    assert False, "Should have raised PreflightError"
                except tc.module.PreflightError as e:
                    assert e.code == "timeout"

        return {"deadline_enforced": True}
    finally:
        fixture.stop()
        tc.cleanup()


# Additional: Test that api_key is never sent to Ollama
def test_no_api_key_sent_to_ollama():
    """Verify that no API key is sent to local Ollama endpoint."""
    tc = PreflightTestCase()
    try:
        fixture = OllamaFixture([pick_from_candidates("abstain")])
        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        with patch.object(tc.module, '_mode3_readiness',
                          return_value=tc.module.ProvisionResult(True, "OK")):
            deadline = tc.module.Deadline(5.0)

            # Capture the actual HTTP request
            original_post_json = tc.module._post_json
            captured_requests = []

            def capture_post_json(url, headers, payload, timeout):
                captured_requests.append({
                    "url": url,
                    "headers": dict(headers),
                    "payload": payload
                })
                return original_post_json(url, headers, payload, timeout)

            with patch.object(tc.module, '_post_json', side_effect=capture_post_json):
                select_with_ollama(tc.module, SELECT_PROMPT, config, deadline)

            # Verify no Authorization header was sent
            assert len(captured_requests) > 0
            for req in captured_requests:
                assert "Authorization" not in req["headers"], "Authorization header should not be sent to Ollama"
                assert "x-api-key" not in req["headers"], "x-api-key should not be sent to Ollama"
                assert "api_key" not in str(req).lower(), "api_key should not appear in request"

        return {"requests_captured": len(captured_requests), "no_auth_header": True}
    finally:
        fixture.stop()
        tc.cleanup()


# Additional: Test that IPv6 loopback works
def test_ipv6_loopback_endpoint():
    """Test that IPv6 loopback (::1) is accepted."""
    # This test verifies the validator accepts IPv6 loopback
    assert ap._valid_ollama_endpoint("http://[::1]:11434") == True
    assert ap._valid_ollama_endpoint("https://[::1]:11434") == True
    return {"ipv6_loopback_accepted": True}


# Additional: Test that config with non-loopback endpoint is rejected at runtime
def test_non_loopback_endpoint_rejected_at_runtime():
    """Test that config with non-loopback endpoint fails at provisioning."""
    tc = PreflightTestCase()
    try:
        # Use a non-loopback endpoint
        tc.write_model({
            "mode": 3,
            "endpoint": "http://192.168.1.100:11434",
            "model": "functiongemma:270m"
        })
        config = tc.module.load_model_config()

        # Fail closed at load: a private-network host is not loopback.
        assert config.mode == 0
        assert config.diagnosis == "mode3_settings_invalid:endpoint"
        assert ap._valid_ollama_endpoint("http://192.168.1.100:11434") is False

        # Even a hand-built config cannot provision against it.
        forced = ap.ModelConfig(mode=3, endpoint="http://192.168.1.100:11434",
                                model="functiongemma:270m")
        assert tc.module.mode3_fast_readiness(forced).success is False
        assert tc.module.provision_ollama_if_needed(forced).success is False
        return {"endpoint": forced.endpoint, "validator_result": False}
    finally:
        tc.cleanup()


def run_all_tests():
    """Run all tests and return results as JSON."""
    tests = [
        ("ollama_endpoint_validator_localhost_only", test_ollama_endpoint_validator_localhost_only),
        ("mode3_rejects_non_localhost_endpoint_at_runtime", test_mode3_rejects_non_localhost_endpoint_at_runtime),
        ("no_credentials_in_prompts_redaction", test_no_credentials_in_prompts_redaction),
        ("fallback_on_ollama_not_running", test_fallback_on_ollama_not_running),
        ("fallback_on_model_pull_failure", test_fallback_on_model_pull_failure),
        ("fallback_on_timeout", test_fallback_on_timeout),
        ("fallback_on_invalid_json", test_fallback_on_invalid_json),
        ("fallback_on_schema_validation_failure", test_fallback_on_schema_validation_failure),
        ("fallback_on_fictitious_ids", test_fallback_on_fictitious_ids),
        ("no_credentials_in_stderr_diagnostics", test_no_credentials_in_stderr_diagnostics),
        ("deadline_enforcement", test_deadline_enforcement),
        ("no_api_key_sent_to_ollama", test_no_api_key_sent_to_ollama),
        ("ipv6_loopback_endpoint", test_ipv6_loopback_endpoint),
        ("non_loopback_endpoint_rejected_at_runtime", test_non_loopback_endpoint_rejected_at_runtime),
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