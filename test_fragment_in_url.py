#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with fragment in URL."""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import _valid_ollama_endpoint

# Test the validator
endpoint = "http://127.0.0.1:11434#frag"
expected = False
actual = _valid_ollama_endpoint(endpoint)
passed = (actual == expected)

# Return structured output
import json
result = {
    "test": "fragment_in_url",
    "passed": passed,
    "actual": actual,
    "expected": expected
}
print(json.dumps(result))