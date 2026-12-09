#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection:
Input: {"decision":"lookup","queries":[]}
Expected error: selection_invalid:lookup_without_queries"""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import parse_selection, PreflightError


def test_lookup_without_queries():
    """Test that lookup decision with empty queries array raises PreflightError."""
    payload = {"decision": "lookup", "queries": []}
    expected_error_code = "selection_invalid:lookup_without_queries"

    try:
        parse_selection(payload)
        # If no exception raised, test fails
        return {
            "test": "lookup_without_queries",
            "passed": False,
            "errorCode": "",
            "details": {
                "input": payload,
                "expected_error": expected_error_code,
                "actual_error": "No exception raised",
            }
        }
    except PreflightError as e:
        passed = (e.code == expected_error_code)
        return {
            "test": "lookup_without_queries",
            "passed": passed,
            "errorCode": e.code,
            "details": {
                "input": payload,
                "expected_error": expected_error_code,
                "actual_error": e.code,
                "detail": e.detail,
            }
        }
    except Exception as e:
        # Unexpected exception type
        return {
            "test": "lookup_without_queries",
            "passed": False,
            "errorCode": type(e).__name__,
            "details": {
                "input": payload,
                "expected_error": expected_error_code,
                "actual_error": f"{type(e).__name__}: {e}",
            }
        }


if __name__ == "__main__":
    import json
    result = test_lookup_without_queries()
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
