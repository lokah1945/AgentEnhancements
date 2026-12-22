#!/usr/bin/env python3
"""Comprehensive Mode 3 (local Ollama) configuration loading tests.

Tests cover:
1. Minimal config (just mode: 3) - smart defaults applied
2. Full config (all fields) - all values respected
3. Invalid configs fall back to Mode 0 with diagnosis
4. apply_defaults() works correctly
5. Mode 3 validation at config load time
6. Edge cases: missing fields, type mismatches, invalid endpoints
"""

import json
import sys
import tempfile
from pathlib import Path

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap


def run_test(name, test_func):
    """Run a test and return result dict."""
    try:
        result = test_func()
        return {"test": name, "status": "PASS", "result": result}
    except Exception as e:
        return {"test": name, "status": "FAIL", "error": str(e)}


def test_minimal_config():
    """Test 1: Minimal config (just mode: 3) - smart defaults applied."""
    config = ap.load_model_config({"preflight": {"mode": 3}})
    assert config.mode == 3, f"Expected mode 3, got {config.mode}"
    assert config.endpoint == "http://127.0.0.1:11434", f"Expected default endpoint, got {config.endpoint}"
    assert config.model == ap.MODE3_DEFAULT_MODEL, f"Expected default model, got {config.model}"
    assert config.provider == "ollama", f"Expected default provider, got {config.provider}"
    assert config.device == "cpu", f"Expected default device, got {config.device}"
    assert config.context_length == 1024, f"Expected default context_length, got {config.context_length}"
    assert config.max_output_tokens == ap.MODE3_DEFAULT_OUTPUT_TOKENS, f"Expected default max_output_tokens, got {config.max_output_tokens}"
    assert config.diagnosis == "", f"Expected no diagnosis, got {config.diagnosis}"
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


def test_full_config():
    """Test 2: Full config (all fields) - all values respected."""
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


def test_invalid_mode_fallback():
    """Test 3: Invalid mode falls back to Mode 0 with diagnosis."""
    config = ap.load_model_config({"preflight": {"mode": 4}})
    assert config.mode == 0, f"Expected mode 0, got {config.mode}"
    assert "mode_not_0_1_2_or_3" in config.diagnosis, f"Expected mode diagnosis, got {config.diagnosis}"
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_string_mode_rejected():
    """Test 4: String mode rejected (must be exact integer)."""
    config = ap.load_model_config({"preflight": {"mode": "3"}})
    assert config.mode == 0
    assert "mode_not_0_1_2_or_3" in config.diagnosis
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_float_mode_rejected():
    """Test 5: Float mode rejected (must be exact integer)."""
    config = ap.load_model_config({"preflight": {"mode": 3.0}})
    assert config.mode == 0
    assert "mode_not_0_1_2_or_3" in config.diagnosis
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_boolean_mode_rejected():
    """Test 6: Boolean mode rejected (bool is int subclass)."""
    config = ap.load_model_config({"preflight": {"mode": True}})
    assert config.mode == 0
    assert "mode_not_0_1_2_or_3" in config.diagnosis
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_null_mode_rejected():
    """Test 7: Null mode rejected."""
    config = ap.load_model_config({"preflight": {"mode": None}})
    assert config.mode == 0
    assert "mode_not_0_1_2_or_3" in config.diagnosis
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_apply_defaults_method():
    """Test 8: apply_defaults() method works correctly."""
    # Test with empty base config
    base = ap.ModelConfig(mode=3, endpoint="", model="")
    result = base.apply_defaults()
    assert result.mode == 3
    assert result.endpoint == "http://127.0.0.1:11434"
    assert result.model == ap.MODE3_DEFAULT_MODEL
    assert result.provider == "ollama"
    assert result.device == "cpu"
    assert result.context_length == 1024
    assert result.max_output_tokens == ap.MODE3_DEFAULT_OUTPUT_TOKENS

    # Test with partial config
    base = ap.ModelConfig(mode=3, endpoint="http://custom:11434", model="custom-model")
    result = base.apply_defaults()
    assert result.endpoint == "http://custom:11434"
    assert result.model == "custom-model"
    assert result.provider == "ollama"
    assert result.device == "cpu"
    assert result.context_length == 1024
    assert result.max_output_tokens == ap.MODE3_DEFAULT_OUTPUT_TOKENS

    return {
        "default_endpoint": "http://127.0.0.1:11434",
        "default_model": ap.MODE3_DEFAULT_MODEL,
        "default_provider": "ollama",
        "default_device": "cpu",
        "default_context_length": 1024,
        "default_max_output_tokens": ap.MODE3_DEFAULT_OUTPUT_TOKENS
    }


def test_partial_config_fields():
    """Test 9: Partial config - only provided fields overridden."""
    config = ap.load_model_config({
        "preflight": {
            "mode": 3,
            "model": "custom-model",
            "context_length": 2048
        }
    })
    assert config.mode == 3
    assert config.endpoint == "http://127.0.0.1:11434"  # default
    assert config.model == "custom-model"  # provided
    assert config.provider == "ollama"  # default
    assert config.device == "cpu"  # default
    assert config.context_length == 2048  # provided
    assert config.max_output_tokens == ap.MODE3_DEFAULT_OUTPUT_TOKENS  # default
    assert config.diagnosis == ""
    return {
        "endpoint": config.endpoint,
        "model": config.model,
        "provider": config.provider,
        "device": config.device,
        "context_length": config.context_length,
        "max_output_tokens": config.max_output_tokens
    }


def test_missing_preflight_section():
    """Test 10: Missing preflight section = Mode 0, no diagnosis."""
    config = ap.load_model_config({})  # No preflight key
    assert config.mode == 0
    assert config.diagnosis == ""
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_empty_preflight_object():
    """Test 11: Empty preflight object = Mode 0, no diagnosis."""
    config = ap.load_model_config({"preflight": {}})
    assert config.mode == 0
    assert config.diagnosis == ""
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_non_object_preflight_rejected():
    """Test 12: Non-object preflight section rejected."""
    config = ap.load_model_config({"preflight": "not an object"})
    assert config.mode == 0
    assert "preflight_invalid:not_an_object" in config.diagnosis
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_mode_0_ignores_other_fields():
    """Test 13: Mode 0 ignores other fields."""
    config = ap.load_model_config({
        "preflight": {
            "mode": 0,
            "endpoint": "http://ignored:11434",
            "model": "ignored-model",
            "provider": "ignored"
        }
    })
    assert config.mode == 0
    assert config.diagnosis == ""
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_mode_1_native_no_fields_needed():
    """Test 14: Mode 1 (native) needs no additional fields."""
    config = ap.load_model_config({"preflight": {"mode": 1}})
    assert config.mode == 1
    assert config.diagnosis == ""
    # Mode 1 has special apply_defaults that clears fields
    result = config.apply_defaults()
    assert result.mode == 1
    assert result.endpoint == ""
    assert result.model == ""
    assert result.api_key_ref == ""
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_mode_2_custom_endpoint():
    """Test 15: Mode 2 (custom endpoint) loads but validation deferred."""
    config = ap.load_model_config({
        "preflight": {
            "mode": 2,
            "endpoint": "https://openrouter.ai/api/v1",
            "sdk": "openai",
            "model": "provider/model",
            "api_key_ref": "TEST_KEY"
        }
    })
    assert config.mode == 2
    assert config.diagnosis == ""
    return {"mode": config.mode, "endpoint": config.endpoint, "sdk": config.sdk, "model": config.model}


def test_mode_3_endpoint_validation_deferred():
    """Test 16: Mode 3 endpoint is validated at config load (loopback only)."""
    # HTTP loopback endpoint - allowed for local Ollama
    config = ap.load_model_config({
        "preflight": {
            "mode": 3,
            "endpoint": "http://127.0.0.1:11434",
            "model": "test"
        }
    })
    assert config.mode == 3
    assert config.diagnosis == ""

    # Malformed or non-loopback endpoints fail closed to Mode 0.
    for endpoint in ("not-a-url", "http://evil.com:11434", "ftp://127.0.0.1:11434"):
        config = ap.load_model_config({
            "preflight": {"mode": 3, "endpoint": endpoint, "model": "test"}
        })
        assert config.mode == 0
        assert config.diagnosis == "mode3_settings_invalid:endpoint"
    return {"mode": config.mode, "diagnosis": config.diagnosis}

def test_mode_3_type_coercion():
    """Test 17: Non-int numeric fields use defaults at config load (strict validation)."""
    # String numbers are NOT coerced at config load - strict validation uses defaults
    config = ap.load_model_config({
        "preflight": {
            "mode": 3,
            "context_length": "2048",  # string instead of int - uses default
            "max_output_tokens": "512",  # string instead of int - uses default
            "model": "test"
        }
    })
    assert config.mode == 3
    assert config.context_length == 1024  # Default used (strict type check)
    assert config.max_output_tokens == ap.MODE3_DEFAULT_OUTPUT_TOKENS  # Default used (strict type check)
    return {"context_length": config.context_length, "max_output_tokens": config.max_output_tokens}


def test_mode_3_device_field():
    """Test 18: Device accepts cpu/gpu/auto; anything else normalises to cpu."""
    for device in ["cpu", "gpu", "auto"]:
        config = ap.load_model_config({
            "preflight": {"mode": 3, "device": device, "model": "test"}
        })
        assert config.mode == 3
        assert config.device == device
        assert config.diagnosis == ""
    for device in ["cuda", "mps", "invalid", 123]:
        config = ap.load_model_config({
            "preflight": {"mode": 3, "device": device, "model": "test"}
        })
        assert config.mode == 3
        assert config.device == "cpu"
        assert config.diagnosis == ""
    return {"tested_devices": ["cpu", "gpu", "auto", "cuda", "mps", "invalid"]}

def test_mode_3_provider_field():
    """Test 19: Provider defaults to ollama; any other provider fails closed."""
    config = ap.load_model_config({"preflight": {"mode": 3, "model": "test"}})
    assert config.provider == "ollama"

    config = ap.load_model_config({
        "preflight": {"mode": 3, "provider": "custom", "model": "test"}
    })
    assert config.mode == 0
    assert config.diagnosis == "mode3_settings_invalid:provider"
    return {"default_provider": "ollama", "custom_provider_accepted": False}

def test_load_model_config_with_none():
    """Test 20: load_model_config(None) reads from file."""
    # This would read from the actual ui.api.json file
    # We just verify it doesn't crash
    config = ap.load_model_config(None)
    assert isinstance(config, ap.ModelConfig)
    return {"mode": config.mode, "diagnosis": config.diagnosis}


def test_ollama_endpoint_validator():
    """Test 21: _valid_ollama_endpoint validator."""
    # Valid endpoints (loopback only)
    assert ap._valid_ollama_endpoint("http://127.0.0.1:11434") == True
    assert ap._valid_ollama_endpoint("http://localhost:11434") == True
    assert ap._valid_ollama_endpoint("http://[::1]:11434") == True  # IPv6 with brackets
    assert ap._valid_ollama_endpoint("https://127.0.0.1:11434") == True

    # Invalid endpoints
    assert ap._valid_ollama_endpoint("http://evil.com:11434") == False
    assert ap._valid_ollama_endpoint("https://evil.com:11434") == False
    assert ap._valid_ollama_endpoint("ftp://127.0.0.1:11434") == False
    assert ap._valid_ollama_endpoint("http://user:pass@127.0.0.1:11434") == False
    assert ap._valid_ollama_endpoint("http://127.0.0.1:11434#fragment") == False
    # Without brackets, IPv6 is not parsed correctly
    assert ap._valid_ollama_endpoint("http://::1:11434") == False
    return {"valid_endpoints_tested": 4, "invalid_endpoints_tested": 6}


def test_model_config_dataclass_defaults():
    """Test 22: ModelConfig dataclass default values."""
    config = ap.ModelConfig()
    assert config.mode == 0
    assert config.endpoint == ""
    assert config.sdk == ""
    assert config.model == ""
    assert config.api_key_ref == "PREFLIGHT_API_KEY"
    assert config.provider == "ollama"
    assert config.device == "cpu"
    assert config.context_length == 1024
    assert config.max_output_tokens == ap.MODE3_DEFAULT_OUTPUT_TOKENS
    assert config.diagnosis == ""
    return {
        "mode": config.mode,
        "provider": config.provider,
        "device": config.device,
        "context_length": config.context_length,
        "max_output_tokens": config.max_output_tokens
    }


def test_mode_constants():
    """Test 23: Mode constants are correct."""
    assert ap.MODE_DISABLED == 0
    assert ap.MODE_NATIVE == 1
    assert ap.MODE_CUSTOM == 2
    assert ap.MODE_LOCAL == 3
    assert ap.VALID_MODES == (0, 1, 2, 3)
    return {
        "MODE_DISABLED": ap.MODE_DISABLED,
        "MODE_NATIVE": ap.MODE_NATIVE,
        "MODE_CUSTOM": ap.MODE_CUSTOM,
        "MODE_LOCAL": ap.MODE_LOCAL,
        "VALID_MODES": list(ap.VALID_MODES)
    }


def test_preflight_result_dataclass():
    """Test 24: PreflightResult dataclass."""
    result = ap.PreflightResult(
        context="test",
        requested_mode=3,
        effective_mode=3,
        fallback_reason=""
    )
    assert result.context == "test"
    assert result.requested_mode == 3
    assert result.effective_mode == 3
    assert result.fallback_reason == ""
    return {"context": result.context, "requested_mode": result.requested_mode, "effective_mode": result.effective_mode}


def run_all_tests():
    """Run all tests and return results as JSON."""
    tests = [
        ("minimal_config", test_minimal_config),
        ("full_config", test_full_config),
        ("invalid_mode_fallback", test_invalid_mode_fallback),
        ("string_mode_rejected", test_string_mode_rejected),
        ("float_mode_rejected", test_float_mode_rejected),
        ("boolean_mode_rejected", test_boolean_mode_rejected),
        ("null_mode_rejected", test_null_mode_rejected),
        ("apply_defaults_method", test_apply_defaults_method),
        ("partial_config_fields", test_partial_config_fields),
        ("missing_preflight_section", test_missing_preflight_section),
        ("empty_preflight_object", test_empty_preflight_object),
        ("non_object_preflight_rejected", test_non_object_preflight_rejected),
        ("mode_0_ignores_other_fields", test_mode_0_ignores_other_fields),
        ("mode_1_native_no_fields_needed", test_mode_1_native_no_fields_needed),
        ("mode_2_custom_endpoint", test_mode_2_custom_endpoint),
        ("mode_3_endpoint_validation_deferred", test_mode_3_endpoint_validation_deferred),
        ("mode_3_type_coercion", test_mode_3_type_coercion),
        ("mode_3_device_field", test_mode_3_device_field),
        ("mode_3_provider_field", test_mode_3_provider_field),
        ("load_model_config_with_none", test_load_model_config_with_none),
        ("ollama_endpoint_validator", test_ollama_endpoint_validator),
        ("model_config_dataclass_defaults", test_model_config_dataclass_defaults),
        ("mode_constants", test_mode_constants),
        ("preflight_result_dataclass", test_preflight_result_dataclass),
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

    # Exit with error code if any tests failed
    sys.exit(0 if results['summary']['failed'] == 0 else 1)
