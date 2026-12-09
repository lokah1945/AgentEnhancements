#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection.

Input: {"decision":"selected","items":"not-an-array"}
Expected error: selection_invalid:items
"""

import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import parse_selection, PreflightError


def test_items_not_array():
    """Test that parse_selection raises PreflightError with code 'selection_invalid:items'
    when items is not an array."""
    test_input = {"decision": "selected", "items": "not-an-array"}
    expected_error_code = "selection_invalid:items"

    try:
        parse_selection(test_input)
        # If no exception raised, test failed
        return {
            "test": "items_not_array",
            "passed": False,
            "errorCode": "no_exception_raised",
            "details": {"input": test_input, "expected": expected_error_code}
        }
    except PreflightError as e:
        # Check if error code matches expected
        passed = e.code == expected_error_code
        return {
            "test": "items_not_array",
            "passed": passed,
            "errorCode": e.code,
            "details": {
                "input": test_input,
                "expected": expected_error_code,
                "actual_code": e.code,
                "actual_detail": e.detail
            }
        }
    except Exception as e:
        # Unexpected exception type
        return {
            "test": "items_not_array",
            "passed": False,
            "errorCode": type(e).__name__,
            "details": {"input": test_input, "expected": expected_error_code, "exception": str(e)}
        }


if __name__ == "__main__":
    result = test_items_not_array()
    import json
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
