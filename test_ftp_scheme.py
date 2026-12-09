#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with FTP scheme endpoint."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

# Test the FTP scheme endpoint
endpoint = "ftp://127.0.0.1:11434"
expected = False
actual = _valid_ollama_endpoint(endpoint)

result = {
    "test": "ftp_scheme",
    "passed": actual == expected,
    "actual": actual,
    "expected": expected
}

print(result)