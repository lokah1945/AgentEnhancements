#!/usr/bin/env python3
"""Test _valid_ollama_endpoint with IPv6-mapped IPv4 address."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import _valid_ollama_endpoint

endpoint = "http://[::ffff:127.0.0.1]:11434"
expected = True

actual = _valid_ollama_endpoint(endpoint)

result = {
    "test": "ipv6_mapped_ipv4",
    "passed": actual == expected,
    "actual": actual,
    "expected": expected
}

print(result)

# Also test with ipaddress module to understand the behavior
import ipaddress
host = "::ffff:127.0.0.1"
try:
    ip = ipaddress.ip_address(host)
    print(f"ipaddress.ip_address('{host}') = {ip}, is_loopback = {ip.is_loopback}")
except ValueError as e:
    print(f"ipaddress.ip_address('{host}') raised ValueError: {e}")
