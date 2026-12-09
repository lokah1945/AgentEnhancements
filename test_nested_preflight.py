#!/usr/bin/env python3
"""Test nested preflight config against load_model_config.

Config: {"preflight":{"mode":3,"nested":{"mode":1}}}
Expected mode: 3
"""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import load_model_config

def test_nested_preflight():
    config = {"preflight": {"mode": 3, "nested": {"mode": 1}}}

    result = load_model_config(config)

    # Check the resulting mode matches expected (mode 3)
    actual_mode = result.mode
    expected_mode = 3

    passed = actual_mode == expected_mode

    # Check diagnosis field for rejected configs
    diagnosis = result.diagnosis

    # Return structured output
    return {
        "test": "nested_preflight",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "config": config,
            "expected_mode": expected_mode,
            "requested_mode": result.requested_mode,
            "endpoint": result.endpoint,
            "model": result.model,
            "provider": result.provider,
        }
    }

if __name__ == "__main__":
    result = test_nested_preflight()
    import json
    print(json.dumps(result, indent=2))