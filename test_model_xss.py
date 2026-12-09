#!/usr/bin/env python3
"""Test adversarial config against load_model_config with XSS payload in model name."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import load_model_config, MODE_LOCAL

def test_model_with_xss():
    """Test load_model_config with XSS payload in model field for Mode 3."""
    config = {
        "preflight": {
            "mode": 3,
            "model": "<script>alert(1)</script>"
        }
    }

    result = load_model_config(config)

    # Check results
    actual_mode = result.mode
    diagnosis = result.diagnosis
    expected_mode = MODE_LOCAL  # 3

    # The model field should be sanitized/stripped but mode should remain 3
    # since the XSS payload is in the model field, not the mode field
    passed = (actual_mode == expected_mode)

    # Check if diagnosis contains any rejection info
    has_diagnosis = bool(diagnosis)

    return {
        "test": "model_with_xss",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "expectedMode": expected_mode,
            "inputModel": "<script>alert(1)</script>",
            "resultModel": result.model,
            "resultEndpoint": result.endpoint,
            "resultProvider": result.provider,
            "hasDiagnosis": has_diagnosis,
            "configMode": config["preflight"]["mode"]
        }
    }

if __name__ == "__main__":
    result = test_model_with_xss()
    import json
    print(json.dumps(result, indent=2))

    # Exit with appropriate code
    sys.exit(0 if result["passed"] else 1)
