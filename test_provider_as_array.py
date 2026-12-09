#!/usr/bin/env python3
"""Test provider as array in Mode 3 configuration."""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import load_model_config, MODE_LOCAL

def test_provider_as_array():
    """Test that provider as array is handled correctly."""
    config = {"preflight": {"mode": 3, "provider": ["ollama"]}}
    result = load_model_config(config)

    print(f"Requested mode: {result.requested_mode}")
    print(f"Effective mode: {result.mode}")
    print(f"Provider value: {repr(result.provider)}")
    print(f"Diagnosis: {repr(result.diagnosis)}")
    print(f"Endpoint: {repr(result.endpoint)}")
    print(f"Model: {repr(result.model)}")
    print(f"Device: {repr(result.device)}")
    print(f"Context length: {result.context_length}")
    print(f"Max output tokens: {result.max_output_tokens}")

    # Check if mode matches expected (3)
    passed = result.mode == MODE_LOCAL

    # Check diagnosis - if provider is array, it should be converted to string
    # or fallback to default
    if result.diagnosis:
        diagnosis = result.diagnosis
    else:
        diagnosis = "none"

    return {
        "test": "provider_as_array",
        "passed": passed,
        "actualMode": result.mode,
        "diagnosis": diagnosis,
        "details": {
            "provider": result.provider,
            "endpoint": result.endpoint,
            "model": result.model,
            "device": result.device,
            "context_length": result.context_length,
            "max_output_tokens": result.max_output_tokens
        }
    }

if __name__ == "__main__":
    result = test_provider_as_array()
    import json
    print("\n--- Result ---")
    print(json.dumps(result, indent=2))