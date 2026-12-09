#!/usr/bin/env python3
"""Test adversarial config: empty model string for Mode 3.

Config: {"preflight":{"mode":3,"model":""}}
Expected: mode 3 with default model applied, no diagnosis
"""

import sys
from pathlib import Path

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap


def test_empty_model_mode3():
    """Test that empty model string for Mode 3 gets default applied."""
    config = ap.load_model_config({"preflight": {"mode": 3, "model": ""}})

    # Check mode is 3 (not falling back to 0)
    actual_mode = config.mode
    expected_mode = 3
    mode_match = (actual_mode == expected_mode)

    # Check model gets default value
    expected_model = "functiongemma:270m"
    model_match = (config.model == expected_model)

    # Check diagnosis is empty (config is valid)
    diagnosis = config.diagnosis
    diagnosis_empty = (diagnosis == "")

    # Overall pass
    passed = mode_match and model_match and diagnosis_empty

    details = {
        "config_provided": {"preflight": {"mode": 3, "model": ""}},
        "expected_mode": expected_mode,
        "actual_mode": actual_mode,
        "mode_match": mode_match,
        "expected_model": expected_model,
        "actual_model": config.model,
        "model_match": model_match,
        "diagnosis": diagnosis,
        "diagnosis_empty": diagnosis_empty,
        "endpoint": config.endpoint,
        "provider": config.provider,
        "device": config.device,
        "context_length": config.context_length,
        "max_output_tokens": config.max_output_tokens,
    }

    return {
        "test": "empty_model",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": details
    }


if __name__ == "__main__":
    result = test_empty_model_mode3()

    # Print JSON result
    import json
    print(json.dumps(result, indent=2))

    # Exit code
    sys.exit(0 if result["passed"] else 1)