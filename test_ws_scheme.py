#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with ws:// scheme."""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import _valid_ollama_endpoint

# Test the ws:// scheme endpoint
endpoint = "ws://127.0.0.1:11434"
expected = False
actual = _valid_ollama_endpoint(endpoint)
passed = actual == expected

result = {
    "test": "ws_scheme",
    "passed": passed,
    "actual": actual,
    "expected": expected
}

print(result)
sys.exit(0 if passed else 1)