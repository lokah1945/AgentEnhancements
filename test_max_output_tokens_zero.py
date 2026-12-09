#!/usr/bin/env python3
"""Test adversarial config: max_output_tokens as 0 against load_model_config.

Config: {"preflight":{"mode":3,"max_output_tokens":0}}
Expected mode: 3 (with default max_output_tokens=256 applied)
"""

import sys
import json
from pathlib import Path

# Add scripts directory to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from adaptive_preflight import load_model_config, MODE_LOCAL


def test_max_output_tokens_as_zero():
    """Test that max_output_tokens=0 for Mode 3 gets default applied."""
    config_doc = {"preflight": {"mode": 3, "max_output_tokens": 0}}
    result = load_model_config(config_doc)

    # Check the resulting mode matches expected (3)
    actual_mode = result.mode
    expected_mode = MODE_LOCAL  # 3

    # Check diagnosis field for rejected configs (should be empty since 0 gets defaulted)
    diagnosis = result.diagnosis

    # max_output_tokens should get default value (256) since 0 is falsy
    max_output_tokens = result.max_output_tokens
    expected_max_output_tokens = 256

    # Overall pass criteria
    passed = (
        actual_mode == expected_mode and
        diagnosis == "" and
        max_output_tokens == expected_max_output_tokens
    )

    return {
        "test": "max_output_tokens_as_zero",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "config_provided": config_doc["preflight"],
            "expected_mode": expected_mode,
            "actual_mode": actual_mode,
            "mode_match": actual_mode == expected_mode,
            "expected_max_output_tokens": expected_max_output_tokens,
            "actual_max_output_tokens": max_output_tokens,
            "max_output_tokens_match": max_output_tokens == expected_max_output_tokens,
            "diagnosis": diagnosis,
            "diagnosis_empty": diagnosis == "",
            "model": result.model,
            "endpoint": result.endpoint,
            "provider": result.provider,
            "device": result.device,
            "context_length": result.context_length,
        }
    }


if __name__ == "__main__":
    result = test_max_output_tokens_as_zero()
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)