#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with port 65536 (out of range)."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

# Test the validator
endpoint = "http://localhost:65536"
result = _valid_ollama_endpoint(endpoint)
expected = False

test_name = "localhost_with_port_65536"
passed = (result == expected)

output = {
    "test": test_name,
    "passed": passed,
    "actual": result,
    "expected": expected
}

print(output)

# Exit with appropriate code
sys.exit(0 if passed else 1)