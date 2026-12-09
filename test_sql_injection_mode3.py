#!/usr/bin/env python3
"""Test SQL injection in model field for Mode 3."""

import sys
import os

# Add scripts to path
SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "unified-integration", "scripts")
sys.path.insert(0, SCRIPTS_DIR)

import adaptive_preflight as ap


def test_model_with_sql_injection():
    """Test load_model_config with SQL injection in model field."""
    config = {
        "preflight": {
            "mode": 3,
            "model": "test'; DROP TABLE users;--"
        }
    }

    result = ap.load_model_config(config)

    # Check the results
    passed = True
    actual_mode = result.mode
    diagnosis = result.diagnosis
    expected_mode = 3

    # The mode should be 3 (valid mode), but let's check if there's any validation
    if result.mode != expected_mode:
        passed = False

    # Check diagnosis - for Mode 3, there should be no diagnosis at config load time
    # (validation is deferred to runtime)
    if result.diagnosis:
        passed = False

    return {
        "test": "model_with_sql_injection",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "config": config,
            "model": result.model,
            "endpoint": result.endpoint,
            "provider": result.provider,
            "device": result.device,
            "context_length": result.context_length,
            "max_output_tokens": result.max_output_tokens
        }
    }


if __name__ == "__main__":
    result = test_model_with_sql_injection()
    print(result)
    sys.exit(0 if result["passed"] else 1)