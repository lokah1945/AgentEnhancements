#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with credentials in URL."""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import _valid_ollama_endpoint

# Test case
endpoint = "http://user:pass@127.0.0.1:11434"
expected = False

# Call the function
actual = _valid_ollama_endpoint(endpoint)

# Compare result with expected
passed = actual == expected

# Return result as dict
result = {
    "test": "credentials_in_url",
    "passed": passed,
    "actual": actual,
    "expected": expected
}

print(result)