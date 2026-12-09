#!/usr/bin/env python3
"""Test empty endpoint config for Mode 3 against load_model_config."""
import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import load_model_config, MODE_LOCAL

def test_empty_endpoint_mode3():
    """Test that Mode 3 with empty endpoint gets defaults applied."""
    config = {"preflight": {"mode": 3, "endpoint": ""}}

    result = load_model_config(config)

    # Check mode matches expected
    passed = result.mode == MODE_LOCAL

    return {
        "test": "empty_endpoint",
        "passed": passed,
        "actualMode": result.mode,
        "diagnosis": result.diagnosis,
        "details": {
            "endpoint": result.endpoint,
            "model": result.model,
            "provider": result.provider,
            "device": result.device,
            "context_length": result.context_length,
            "max_output_tokens": result.max_output_tokens,
        }
    }

if __name__ == "__main__":
    result = test_empty_endpoint_mode3()
    import json
    print(json.dumps(result, indent=2))

    # Exit with appropriate code
    sys.exit(0 if result["passed"] else 1)