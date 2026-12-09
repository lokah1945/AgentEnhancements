#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with IPv6 loopback without brackets."""

import sys
import json

# Add the scripts directory to the path
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import _valid_ollama_endpoint

def test_ipv6_loopback_no_brackets():
    """Test that IPv6 loopback without brackets returns False."""
    endpoint = "http://::1:11434"
    expected = False
    actual = _valid_ollama_endpoint(endpoint)
    passed = actual == expected

    result = {
        "test": "ipv6_loopback_no_brackets",
        "passed": passed,
        "actual": actual,
        "expected": expected
    }

    print(json.dumps(result, indent=2))
    return result

if __name__ == "__main__":
    result = test_ipv6_loopback_no_brackets()
    sys.exit(0 if result["passed"] else 1)