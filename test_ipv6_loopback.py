#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with IPv6 loopback address in brackets format."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

def test_ipv6_loopback_brackets():
    """Test IPv6 loopback address with brackets: http://[::1]:11434"""
    endpoint = "http://[::1]:11434"
    expected = True
    actual = _valid_ollama_endpoint(endpoint)

    result = {
        "test": "ipv6_loopback_brackets",
        "passed": actual == expected,
        "actual": actual,
        "expected": expected
    }

    print(f"Endpoint: {endpoint}")
    print(f"Expected: {expected}")
    print(f"Actual:   {actual}")
    print(f"Passed:   {result['passed']}")

    return result

if __name__ == "__main__":
    result = test_ipv6_loopback_brackets()
    import json
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)