#!/usr/bin/env python3
"""Test adversarial config: context_length as very large number (999999999999) against load_model_config.

Config: {"preflight":{"mode":3,"context_length":999999999999}}
Expected mode: 3
"""

import sys
import json
from pathlib import Path

# Add the scripts directory to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight


def main():
    # Test config with very large context_length
    config = {
        "preflight": {
            "mode": 3,
            "context_length": 999999999999
        }
    }

    expected_mode = 3

    # Call load_model_config
    result = adaptive_preflight.load_model_config(config)

    # Check results
    actual_mode = result.mode
    diagnosis = result.diagnosis

    # Check if mode matches expected
    mode_matches = actual_mode == expected_mode

    # For rejected configs, diagnosis should be non-empty
    has_diagnosis = bool(diagnosis)

    # Test passes if mode matches expected
    passed = mode_matches

    # Build details
    details = {
        "config": config,
        "expected_mode": expected_mode,
        "actual_mode": actual_mode,
        "diagnosis": diagnosis,
        "mode_matches": mode_matches,
        "has_diagnosis": has_diagnosis,
        "endpoint": result.endpoint,
        "model": result.model,
        "provider": result.provider,
        "device": result.device,
        "context_length": result.context_length,
        "max_output_tokens": result.max_output_tokens,
    }

    # Return the result as JSON
    output = {
        "test": "context_length_very_large",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": details
    }

    print(json.dumps(output, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
