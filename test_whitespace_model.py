#!/usr/bin/env python3
"""Test whitespace_model config against load_model_config.

Config: {"preflight":{"mode":3,"model":"   "}}
Expected mode: 3
"""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import load_model_config, ModelConfig, MODE_LOCAL

def test_whitespace_model():
    """Test that whitespace-only model falls back to default."""
    config = {"preflight": {"mode": 3, "model": "   "}}
    result = load_model_config(config)

    # Check the resulting mode matches expected (3)
    actual_mode = result.mode

    # Check diagnosis field for rejected configs
    diagnosis = result.diagnosis

    # Model should be stripped and default applied since whitespace becomes empty
    model = result.model

    passed = (
        actual_mode == MODE_LOCAL and  # mode 3
        diagnosis == "" and  # no diagnosis (valid config, just whitespace)
        model == "functiongemma:270m"  # default model applied
    )

    return {
        "test": "whitespace_model",
        "passed": passed,
        "actualMode": actual_mode,
        "diagnosis": diagnosis,
        "details": {
            "model": model,
            "requested_mode": result.requested_mode,
            "endpoint": result.endpoint,
            "provider": result.provider,
            "device": result.device,
            "context_length": result.context_length,
            "max_output_tokens": result.max_output_tokens
        }
    }

if __name__ == "__main__":
    result = test_whitespace_model()
    import json
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
