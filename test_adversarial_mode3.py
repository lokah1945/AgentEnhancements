#!/usr/bin/env python3
"""Test adversarial config: api_key_ref as number instead of string for Mode 3."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import load_model_config, MODE_LOCAL

def test_api_key_ref_as_number():
    """Test that api_key_ref as number (42) is handled correctly for Mode 3.

    For Mode 3 (local Ollama), api_key_ref should be empty string since
    Ollama doesn't require an API key. The number 42 should be ignored.
    """
    config = {"preflight": {"mode": 3, "api_key_ref": 42}}
    expected_mode = MODE_LOCAL  # 3

    result = load_model_config(config)

    # Check mode
    actual_mode = result.mode
    mode_matches = (actual_mode == expected_mode)

    # Check diagnosis - should be empty since mode 3 is valid
    diagnosis = result.diagnosis

    # For Mode 3, api_key_ref should be empty string (Ollama doesn't use it)
    # The number 42 should be silently ignored/overridden by apply_defaults
    api_key_ref_correct = (result.api_key_ref == "")

    passed = mode_matches and api_key_ref_correct and not diagnosis

    return {
        "test": "api_key_ref_as_number",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "expectedMode": expected_mode,
            "apiKeyRef": result.api_key_ref,
            "apiKeyRefCorrect": api_key_ref_correct,
            "modeMatches": mode_matches,
            "config": config
        }
    }

if __name__ == "__main__":
    result = test_api_key_ref_as_number()
    print(result)

    # Exit with appropriate code
    sys.exit(0 if result["passed"] else 1)