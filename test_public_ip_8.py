#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with public IP 8.8.8.8"""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

# Test the endpoint
endpoint = "http://8.8.8.8:11434"
expected = False

actual = _valid_ollama_endpoint(endpoint)
passed = (actual == expected)

result = {
    "test": "public_ip_8",
    "passed": passed,
    "actual": actual,
    "expected": expected
}

print(result)