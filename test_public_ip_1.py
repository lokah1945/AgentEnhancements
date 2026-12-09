#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with public IP 1.1.1.1"""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

# Test the endpoint
endpoint = "http://1.1.1.1:11434"
expected = False
actual = _valid_ollama_endpoint(endpoint)
passed = actual == expected

result = {
    "test": "public_ip_1",
    "passed": passed,
    "actual": actual,
    "expected": expected
}

print(result)