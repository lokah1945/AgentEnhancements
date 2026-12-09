#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with DNS rebinding attempt via sslip.io."""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import _valid_ollama_endpoint

# Test the endpoint
endpoint = "http://127-0-0-1.sslip.io:11434"
expected = False
actual = _valid_ollama_endpoint(endpoint)

result = {
    "test": "dns_rebinding_sslip_io",
    "passed": actual == expected,
    "actual": actual,
    "expected": expected
}

print(result)

# Exit with appropriate code
sys.exit(0 if result["passed"] else 1)