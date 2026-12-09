#!/usr/bin/env python3
"""Test script for max_output_tokens very large value in Mode 3."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import load_model_config, ModelConfig


def test_max_output_tokens_very_large():
    """Test load_model_config with very large max_output_tokens value."""
    config = {
        "preflight": {
            "mode": 3,
            "max_output_tokens": 999999999999
        }
    }

    result = load_model_config(config)

    # Check mode
    actual_mode = result.mode
    expected_mode = 3

    # Check diagnosis
    diagnosis = result.diagnosis

    # The config should be accepted (mode 3 is valid)
    # max_output_tokens gets defaulted in apply_defaults() for Mode 3
    passed = (actual_mode == expected_mode)

    details = {
        "requested_max_output_tokens": 999999999999,
        "actual_max_output_tokens": result.max_output_tokens,
        "config": config
    }

    return {
        "test": "max_output_tokens_very_large",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": details
    }


if __name__ == "__main__":
    result = test_max_output_tokens_very_large()
    import json
    print(json.dumps(result, indent=2))