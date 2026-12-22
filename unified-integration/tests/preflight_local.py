"""Shared helpers for tests that drive the Mode 3 / Mode 2 selector backends.

The production pipeline is ``adaptive_preflight.run_selection_pipeline``;
these helpers run its selection step (intent -> candidate set C -> backend
call -> validation) in isolation so a backend test does not need delivery.
"""

import json


def tool_call_message(decision, ids=(), reason="fixture"):
    """Ollama /api/chat response carrying one select_capabilities call."""
    return {"model": "fixture", "done": True, "message": {
        "role": "assistant", "content": "", "tool_calls": [{"function": {
            "name": "select_capabilities",
            "arguments": {"decision": decision, "ids": list(ids),
                          "reason": reason}}}]}}


def pick_from_candidates(decision="selected", count=1, reason="fixture"):
    """A fixture response *callable*: picks the first ``count`` ids of the
    candidate enum found in the request's tool definition, so a test does not
    depend on registry ranking. Fixtures call it with the request payload."""
    def respond(payload):
        enum = payload["tools"][0]["function"]["parameters"][
            "properties"]["ids"]["items"]["enum"]
        ids = enum[:count] if decision == "selected" else []
        return tool_call_message(decision, ids, reason)
    return respond


def select_with_ollama(ap, prompt, config, deadline, agent="codex"):
    """intent -> C -> OllamaSelector -> parse_selection (no delivery).

    Returns a Selection; ``abstain`` with reason ``no_candidates`` when the
    registry offers nothing (the pipeline makes no model call then)."""
    return select_with_backend(ap, ap.OllamaSelector(config), prompt, deadline, agent)


def select_with_backend(ap, selector, prompt, deadline, agent="codex"):
    intent = ap.prepare_intent(prompt, None)
    cards = ap.retrieve_candidates(intent, agent)
    ids = [card["id"] for card in cards]
    if not ids:
        return ap.Selection(decision="abstain", reason="no_candidates")
    arguments = selector.select(intent, cards,
                                ap.selection_tool_definition(ids), deadline)
    return ap.parse_selection(arguments, ids)


__all__ = ["tool_call_message", "pick_from_candidates", "select_with_ollama",
           "select_with_backend", "json"]
