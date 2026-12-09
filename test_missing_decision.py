#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection:
Input: {"decision": null}
Expected error: selection_invalid:decision
"""

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from adaptive_preflight import parse_selection, PreflightError


def test_missing_decision():
    """Test that null decision raises PreflightError with code selection_invalid:decision."""
    test_input = {"decision": None}

    try:
        result = parse_selection(test_input)
        # If no exception, test fails
        return {
            "test": "missing_decision",
            "passed": False,
            "errorCode": "no_error_raised",
            "details": {
                "decision": result.decision,
                "items_count": len(result.items),
                "queries_count": len(result.queries),
                "reason": result.reason,
                "input": test_input
            }
        }
    except PreflightError as e:
        # Check if error code matches expected
        expected_code = "selection_invalid:decision"
        passed = (e.code == expected_code)
        return {
            "test": "missing_decision",
            "passed": passed,
            "errorCode": e.code,
            "details": {
                "expectedCode": expected_code,
                "actualCode": e.code,
                "detail": e.detail,
                "codeMatches": passed,
                "input": test_input
            }
        }
    except Exception as e:
        return {
            "test": "missing_decision",
            "passed": False,
            "errorCode": type(e).__name__,
            "details": {
                "detail": str(e),
                "input": test_input
            }
        }


if __name__ == "__main__":
    result = test_missing_decision()
    import json
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)