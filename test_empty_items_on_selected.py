#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection.

Input: {"decision":"selected","items":[]}
Expected error: selection_invalid:selected_without_items
"""

import sys
import json

# Add the scripts directory to path
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import parse_selection, PreflightError


def main():
    # Test input
    test_input = {"decision": "selected", "items": []}
    expected_error_code = "selection_invalid:selected_without_items"

    try:
        # Call parse_selection with the test input
        result = parse_selection(test_input)

        # If no exception is raised, the test fails
        return {
            "test": "empty_items_on_selected",
            "passed": False,
            "errorCode": "no_error_raised",
            "details": {
                "expected_error": expected_error_code,
                "actual_result": "Selection object returned instead of error",
                "result": {
                    "decision": result.decision,
                    "items_count": len(result.items),
                    "queries_count": len(result.queries)
                }
            }
        }

    except PreflightError as e:
        # Check if the error code matches expected
        passed = e.code == expected_error_code
        return {
            "test": "empty_items_on_selected",
            "passed": passed,
            "errorCode": e.code if not passed else expected_error_code,
            "details": {
                "expected_error": expected_error_code,
                "actual_error": e.code,
                "error_detail": e.detail,
                "match": passed
            }
        }

    except Exception as e:
        # Unexpected exception type
        return {
            "test": "empty_items_on_selected",
            "passed": False,
            "errorCode": type(e).__name__,
            "details": {
                "expected_error": expected_error_code,
                "actual_error": str(e),
                "exception_type": type(e).__name__
            }
        }


if __name__ == "__main__":
    result = main()
    print(json.dumps(result, indent=2))