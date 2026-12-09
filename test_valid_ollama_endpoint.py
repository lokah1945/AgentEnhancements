#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with malformed URL."""
import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

# Test the validator
endpoint = "not-a-url"
expected = False
actual = _valid_ollama_endpoint(endpoint)
passed = actual == expected

result = {
    "test": "malformed_url",
    "passed": passed,
    "actual": actual,
    "expected": expected
}

print(result)

# Exit with appropriate code
sys.exit(0 if passed else 1)