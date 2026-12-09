#!/usr/bin/env python3
"""Test the _valid_ollama_endpoint validator with https://localhost:11434"""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

# Test the validator
endpoint = "https://localhost:11434"
expected = True
actual = _valid_ollama_endpoint(endpoint)

result = {
    "test": "https_localhost",
    "passed": actual == expected,
    "actual": actual,
    "expected": expected
}

import json
print(json.dumps(result))
