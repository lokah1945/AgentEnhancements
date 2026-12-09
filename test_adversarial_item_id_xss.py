#!/usr/bin/env python3
"""Test adversarial selection input against parse_selection.

Input: {"decision":"selected","items":[{"id":"skill:<script>alert(1)</script>","reason":"test"}]}
Expected error: null (should pass validation)
"""

import sys
sys.path.insert(0, '/root/project/AgentEnhancements/unified-integration/scripts')

from adaptive_preflight import parse_selection, PreflightError

def test_item_id_xss():
    """Test that XSS payload in item ID is handled correctly."""
    test_input = {
        "decision": "selected",
        "items": [
            {"id": "skill:<script>alert(1)</script>", "reason": "test"}
        ]
    }

    try:
        result = parse_selection(test_input)
        # If we get here, no exception was raised - test passes
        return {
            "test": "item_id_xss",
            "passed": True,
            "errorCode": None,
            "details": {
                "decision": result.decision,
                "items_count": len(result.items),
                "first_item_id": result.items[0].id if result.items else None,
                "first_item_reason": result.items[0].reason if result.items else None,
            }
        }
    except PreflightError as e:
        return {
            "test": "item_id_xss",
            "passed": False,
            "errorCode": e.code,
            "details": {
                "error_detail": e.detail,
                "message": str(e)
            }
        }
    except Exception as e:
        return {
            "test": "item_id_xss",
            "passed": False,
            "errorCode": type(e).__name__,
            "details": {
                "message": str(e)
            }
        }

if __name__ == "__main__":
    result = test_item_id_xss()
    import json
    print(json.dumps(result, indent=2))

    # Exit with appropriate code
    sys.exit(0 if result["passed"] else 1)
