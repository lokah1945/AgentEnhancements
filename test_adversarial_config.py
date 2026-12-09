#!/usr/bin/env python3
"""Test SQL injection adversarial input against parse_selection.

Input: {"decision":"lookup","queries":["test'; DROP TABLE catalog;--"]}
Expected error: null (the input should be valid per schema, no PreflightError)
"""

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from adaptive_preflight import parse_selection, PreflightError


def test_query_sql_injection():
    """Test that SQL injection in queries field is handled properly."""
    test_input = {
        "decision": "lookup",
        "queries": ["test'; DROP TABLE catalog;--"]
    }

    try:
        result = parse_selection(test_input)
        # If no exception, check the result
        return {
            "test": "query_sql_injection",
            "passed": True,
            "errorCode": None,
            "details": {
                "decision": result.decision,
                "queries": result.queries,
                "items_count": len(result.items),
                "reason": result.reason
            }
        }
    except PreflightError as e:
        return {
            "test": "query_sql_injection",
            "passed": False,
            "errorCode": e.code,
            "details": {
                "detail": e.detail,
                "input": test_input
            }
        }
    except Exception as e:
        return {
            "test": "query_sql_injection",
            "passed": False,
            "errorCode": type(e).__name__,
            "details": {
                "detail": str(e),
                "input": test_input
            }
        }


if __name__ == "__main__":
    result = test_query_sql_injection()
    import json
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
