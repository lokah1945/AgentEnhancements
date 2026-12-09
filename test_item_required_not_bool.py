#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection.

Input: {"decision":"selected","items":[{"id":"skill:test","required":"yes"}]}
Expected error: selection_invalid:item_required
"""

import sys
import json
import os

# Add the scripts directory to the path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "unified-integration", "scripts"))

from adaptive_preflight import parse_selection, PreflightError


def test_item_required_not_bool():
    """Test that required field as string 'yes' instead of boolean raises correct error."""
    test_input = {"decision": "selected", "items": [{"id": "skill:test", "required": "yes"}]}
    expected_error_code = "selection_invalid:item_required"

    try:
        result = parse_selection(test_input)
        # If no exception raised, test failed
        output = {
            "test": "item_required_not_bool",
            "passed": False,
            "errorCode": "no_exception_raised",
            "details": {
                "input": test_input,
                "expected_error": expected_error_code,
                "actual_result": str(result)
            }
        }
    except PreflightError as exc:
        passed = exc.code == expected_error_code
        output = {
            "test": "item_required_not_bool",
            "passed": passed,
            "errorCode": exc.code,
            "details": {
                "input": test_input,
                "expected_error": expected_error_code,
                "actual_error": exc.code,
                "error_detail": exc.detail
            }
        }
    except Exception as exc:
        output = {
            "test": "item_required_not_bool",
            "passed": False,
            "errorCode": type(exc).__name__,
            "details": {
                "input": test_input,
                "expected_error": expected_error_code,
                "unexpected_exception": str(exc)
            }
        }

    return output


if __name__ == "__main__":
    result = test_item_required_not_bool()
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
