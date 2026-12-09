#!/usr/bin/env python3
"""
Test script for adaptive_preflight load_model_config with mode 3 and endpoint as number.

Tests the config: {"preflight":{"mode":3,"endpoint":12345}}
Expected mode: 3
"""

import sys
import os

# Add the scripts directory to path
SCRIPTS_DIR = "/root/project/AgentEnhancements/unified-integration/scripts"
sys.path.insert(0, SCRIPTS_DIR)

# Import the adaptive_preflight module
import adaptive_preflight

def test_endpoint_as_number():
    """Test load_model_config with mode 3 and endpoint as number."""

    # Test config: endpoint as number (12345) instead of string
    test_config = {"preflight": {"mode": 3, "endpoint": 12345}}

    # Call load_model_config with the config
    config = adaptive_preflight.load_model_config(test_config)

    # Check the resulting mode matches expected (3 = MODE_LOCAL)
    expected_mode = 3
    actual_mode = config.mode
    mode_matches = (actual_mode == expected_mode)

    # Check diagnosis field
    diagnosis = config.diagnosis

    # Check endpoint value after apply_defaults (should use default since endpoint is not a string)
    # In apply_defaults for MODE_LOCAL, endpoint defaults to "http://127.0.0.1:11434" if empty
    effective_endpoint = config.endpoint

    # Determine if test passed
    # The mode should be 3, and since endpoint is a number (not string), it becomes ""
    # Then apply_defaults sets it to the default "http://127.0.0.1:11434"
    # No diagnosis should be present since mode 3 is valid
    passed = mode_matches and diagnosis == ""

    result = {
        "test": "endpoint_as_number",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "expectedMode": expected_mode,
            "inputConfig": test_config,
            "effectiveEndpoint": effective_endpoint,
            "modeMatches": mode_matches,
            "hasDiagnosis": bool(diagnosis),
            "model": config.model,
            "provider": config.provider,
            "device": config.device,
            "context_length": config.context_length,
            "max_output_tokens": config.max_output_tokens
        }
    }

    return result


if __name__ == "__main__":
    result = test_endpoint_as_number()

    # Print result as JSON
    import json
    print(json.dumps(result, indent=2))

    # Exit with appropriate code
    sys.exit(0 if result["passed"] else 1)