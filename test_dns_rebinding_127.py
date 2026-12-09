#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator for DNS rebinding protection."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

def test_dns_rebinding_127():
    """Test that localtest.me (which resolves to 127.0.0.1) is rejected."""
    endpoint = "http://localtest.me:11434"
    expected = False
    actual = _valid_ollama_endpoint(endpoint)
    passed = actual == expected

    result = {
        "test": "dns_rebinding_127",
        "passed": passed,
        "actual": actual,
        "expected": expected
    }

    print(result)
    return result

if __name__ == "__main__":
    test_dns_rebinding_127()