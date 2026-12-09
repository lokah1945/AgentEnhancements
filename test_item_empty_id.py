#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection.

Input: {"decision":"selected","items":[{"id":""}]}
Expected error: selection_invalid:item_id
"""

import sys
import json
import os

# Add the scripts directory to the path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "unified-integration", "scripts"))

from adaptive_preflight import parse_selection, PreflightError


def main():
    test_input = {"decision": "selected", "items": [{"id": ""}]}
    expected_error_code = "selection_invalid:item_id"

    try:
        result = parse_selection(test_input)
        # If no exception raised, test failed
        output = {
            "test": "item_empty_id",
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
            "test": "item_empty_id",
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
            "test": "item_empty_id",
            "passed": False,
            "errorCode": type(exc).__name__,
            "details": {
                "input": test_input,
                "expected_error": expected_error_code,
                "unexpected_exception": str(exc)
            }
        }

    print(json.dumps(output, indent=2))
    return output


if __name__ == "__main__":
    main()