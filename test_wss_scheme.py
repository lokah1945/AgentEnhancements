#!/usr/bin/env python3
"""Test _valid_ollama_endpoint validator with WSS scheme."""

import json
import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

endpoint = "wss://127.0.0.1:11434"
expected = False
actual = _valid_ollama_endpoint(endpoint)
passed = actual == expected

result = {
    "test": "wss_scheme",
    "passed": passed,
    "actual": actual,
    "expected": expected
}

print(json.dumps(result))

if not passed:
    sys.exit(1)