#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with empty string."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

# Test with empty string
endpoint = ""
result = _valid_ollama_endpoint(endpoint)
expected = False

print(f"Test: empty_url")
print(f"Endpoint: {repr(endpoint)}")
print(f"Result: {result}")
print(f"Expected: {expected}")
print(f"Passed: {result == expected}")

# Return structured output
import json
output = {
    "test": "empty_url",
    "passed": result == expected,
    "actual": result,
    "expected": expected
}
print(json.dumps(output))