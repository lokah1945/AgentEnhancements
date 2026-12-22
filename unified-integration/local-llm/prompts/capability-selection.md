# Capability Selection Prompt Template

One round, one function call. Every backend receives the same messages.

## User message

Source of truth: `selection_user_message` in `scripts/adaptive_preflight.py`.

```
Task:
{intent}

Candidates:
- {id}: {summary}
- ...

Call select_capabilities.
```

- `{intent}`: the redacted task intent, at most 2000 characters.
- Candidates: the candidate set C (8 cards from `registry.paged_search`),
  one `- <typed id>: <summary>` line each.

## Function

`select_capabilities` (see `schemas/capability-selection.schema.json`); the
`ids` enum is bound to the ids of C.

```json
{"decision": "selected", "ids": ["skill:postgresql-optimization"], "reason": "slow query"}
{"decision": "abstain", "ids": [], "reason": "ordinary tools are enough"}
```

## Registry ID Format
- skill:<name> - e.g., skill:postgresql-optimization
- plugin:<slug> - e.g., plugin:openmontage
- mcp:<server> - e.g., mcp:ffmpeg-mcp
- capability:<name> - e.g., capability:memory
