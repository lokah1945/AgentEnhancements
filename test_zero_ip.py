#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with 0.0.0.0 endpoint."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

endpoint = "http://0.0.0.0:11434"
expected = False
actual = _valid_ollama_endpoint(endpoint)
passed = actual == expected

result = {
    "test": "zero_ip",
    "passed": passed,
    "actual": actual,
    "expected": expected
}

print(result)