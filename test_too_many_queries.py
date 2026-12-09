#!/usr/bin/env python3
"""Test adversarial input: too many queries in lookup decision."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import parse_selection, PreflightError

def test_too_many_queries():
    """Test that parse_selection rejects > MAX_LOOKUP_QUERIES queries."""
    test_input = {
        "decision": "lookup",
        "queries": ["query0", "query1", "query2", "query3", "query4"]
    }
    expected_error_code = "selection_invalid:too_many_queries"

    try:
        result = parse_selection(test_input)
        # If no exception, test failed
        return {
            "test": "too_many_queries",
            "passed": False,
            "errorCode": "no_error_raised",
            "details": {"expected": expected_error_code, "got": "no exception"}
        }
    except PreflightError as e:
        passed = e.code == expected_error_code
        return {
            "test": "too_many_queries",
            "passed": passed,
            "errorCode": e.code,
            "details": {"expected": expected_error_code, "detail": e.detail}
        }
    except Exception as e:
        return {
            "test": "too_many_queries",
            "passed": False,
            "errorCode": type(e).__name__,
            "details": {"expected": expected_error_code, "error": str(e)}
        }

if __name__ == "__main__":
    result = test_too_many_queries()
    import json
    print(json.dumps(result, indent=2))