#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection.

Input: {"decision":"lookup","queries":[""]}
Expected error: selection_invalid:query
"""

import json
import sys
sys.path.insert(0, "/root/project/AgentEnhancements/unified-integration/scripts")

from adaptive_preflight import parse_selection, PreflightError


def run_test():
    """Run the adversarial test case."""
    test_name = "query_empty_string"
    input_payload = {"decision": "lookup", "queries": [""]}
    expected_error_code = "selection_invalid:query"

    try:
        # Call parse_selection with the adversarial input
        result = parse_selection(input_payload)
        # If no exception raised, test failed
        return {
            "test": test_name,
            "passed": False,
            "errorCode": "no_exception_raised",
            "details": {
                "input": input_payload,
                "expected_error": expected_error_code,
                "actual_result": {
                    "decision": result.decision,
                    "items": [{"id": i.id, "required": i.required, "reason": i.reason} for i in result.items],
                    "queries": result.queries,
                    "reason": result.reason
                }
            }
        }
    except PreflightError as exc:
        # Check if the error code matches expected
        passed = exc.code == expected_error_code
        return {
            "test": test_name,
            "passed": passed,
            "errorCode": exc.code,
            "details": {
                "input": input_payload,
                "expected_error": expected_error_code,
                "actual_error_code": exc.code,
                "actual_error_detail": exc.detail,
                "error_message": str(exc)
            }
        }
    except Exception as exc:
        # Unexpected exception type
        return {
            "test": test_name,
            "passed": False,
            "errorCode": f"unexpected_exception_{type(exc).__name__}",
            "details": {
                "input": input_payload,
                "expected_error": expected_error_code,
                "exception_type": type(exc).__name__,
                "exception_message": str(exc)
            }
        }


if __name__ == "__main__":
    result = run_test()
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)