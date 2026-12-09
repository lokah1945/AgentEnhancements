#!/usr/bin/env python3
"""Test adversarial config: mode as array [3] should be rejected and fall back to Mode 0."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import load_model_config, MODE_DISABLED

def test_mode_as_array():
    """Test that mode=[3] (array) is rejected and falls back to Mode 0."""
    config = {"preflight": {"mode": [3]}}

    result = load_model_config(config)

    # Check resulting mode matches expected (0 = MODE_DISABLED)
    actual_mode = result.mode
    expected_mode = MODE_DISABLED  # 0

    # Check diagnosis field for rejected configs
    diagnosis = result.diagnosis

    passed = (actual_mode == expected_mode and
              diagnosis == "preflight_invalid:mode_not_0_1_2_or_3")

    return {
        "test": "mode_as_array",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "input_config": config,
            "expected_mode": expected_mode,
            "result_mode": result.mode,
            "result_diagnosis": result.diagnosis,
            "result_requested_mode": result.requested_mode,
        }
    }

if __name__ == "__main__":
    result = test_mode_as_array()
    import json
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
