# Intent Extraction Prompt Template

Extract the core intent and capability requirements from the user's task.

## Input
- User prompt (bounded to 2000 characters, redacted)
- Compact catalog overview

## Output
Structured intent with:
- Primary goal
- Domain/category
- Required capability types
- Constraints

## Template
```
Task intent (bounded excerpt):
{prompt}

{catalog_overview}

Extract the core intent as JSON:
{
  "primary_goal": "<one sentence>",
  "domain": "<category>",
  "capability_types": ["skill", "plugin", "mcp", "capability", "tool"],
  "constraints": ["<any constraints>"]
}
```