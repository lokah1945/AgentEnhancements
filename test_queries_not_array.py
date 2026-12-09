#!/usr/bin/env python3
"""Test adversarial selection input: queries not an array."""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import parse_selection, PreflightError

def test_queries_not_array():
    """Test that parse_selection rejects queries that is not an array."""
    input_payload = {"decision": "lookup", "queries": "not-an-array"}
    expected_error_code = "selection_invalid:queries"

    try:
        result = parse_selection(input_payload)
        return {
            "test": "queries_not_array",
            "passed": False,
            "errorCode": "no_error_raised",
            "details": {
                "input": input_payload,
                "expected_error": expected_error_code,
                "actual_result": str(result),
                "message": "Expected PreflightError but none was raised"
            }
        }
    except PreflightError as exc:
        passed = exc.code == expected_error_code
        return {
            "test": "queries_not_array",
            "passed": passed,
            "errorCode": exc.code,
            "details": {
                "input": input_payload,
                "expected_error": expected_error_code,
                "actual_error": exc.code,
                "error_detail": exc.detail,
                "message": "PreflightError raised as expected" if passed else f"Wrong error code: got {exc.code}, expected {expected_error_code}"
            }
        }
    except Exception as exc:
        return {
            "test": "queries_not_array",
            "passed": False,
            "errorCode": type(exc).__name__,
            "details": {
                "input": input_payload,
                "expected_error": expected_error_code,
                "actual_error": type(exc).__name__,
                "error_message": str(exc),
                "message": "Unexpected exception type"
            }
        }

if __name__ == "__main__":
    result = test_queries_not_array()
    import json
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
