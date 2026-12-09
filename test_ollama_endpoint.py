#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with DNS rebinding protection."""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import _valid_ollama_endpoint

def test_dns_rebinding_nip_io():
    """Test that nip.io endpoints are rejected (DNS rebinding protection)."""
    endpoint = "http://127.0.0.1.nip.io:11434"
    expected = False
    actual = _valid_ollama_endpoint(endpoint)

    result = {
        "test": "dns_rebinding_nip_io",
        "passed": actual == expected,
        "actual": actual,
        "expected": expected
    }
    return result

if __name__ == "__main__":
    result = test_dns_rebinding_nip_io()
    print(result)

    # Exit with appropriate code
    sys.exit(0 if result["passed"] else 1)