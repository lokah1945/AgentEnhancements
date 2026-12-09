#!/usr/bin/env python3
"""Test load_model_config with negative max_output_tokens in mode 3."""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import load_model_config, MODE_LOCAL

def test_negative_max_output_tokens():
    """Test load_model_config with max_output_tokens = -50"""
    config = {
        "preflight": {
            "mode": 3,
            "max_output_tokens": -50
        }
    }

    result = load_model_config(config)

    # Check the results
    passed = True
    details = {}

    # Check mode
    actual_mode = result.mode
    if actual_mode != MODE_LOCAL:
        passed = False
        details["mode_check"] = f"Expected mode {MODE_LOCAL}, got {actual_mode}"
    else:
        details["mode_check"] = "OK"

    # Check max_output_tokens value
    actual_tokens = result.max_output_tokens
    details["max_output_tokens"] = actual_tokens

    # Check diagnosis
    diagnosis = result.diagnosis
    details["diagnosis"] = diagnosis

    # For this test, we expect mode 3 to be accepted but with negative tokens
    # The diagnosis should be empty since the mode is valid
    # But max_output_tokens should be -50 (no validation at config load time)

    return {
        "test": "max_output_tokens_as_negative",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": details
    }

if __name__ == "__main__":
    result = test_negative_max_output_tokens()
    import json
    print(json.dumps(result, indent=2))