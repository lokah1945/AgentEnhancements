# Capability Selection Prompt Template

Select the minimal set of capabilities needed for the task.

## Round 1 - Initial Selection

Input:
- Task intent (bounded excerpt)
- Catalog overview
- Initial candidate cards (ranked locally, max 8)

Template:
```
Task intent (bounded excerpt):
{prompt}

{catalog_overview}
Initial candidate cards (ranked locally):
{cards_text}

Answer with the JSON selection. Use decision=lookup with focused queries if these cards are not enough to decide.
```

## Round 2 - After Lookup

Input:
- Task intent (bounded excerpt)
- Additional catalog cards from lookup queries

Template:
```
Task intent (bounded excerpt):
{prompt}

Additional catalog cards you requested:
{lookup_sections}

Answer with the JSON selection (lookup is no longer available in this round).
```

## Output Format (Both Rounds)

```json
{
  "decision": "selected|abstain|lookup|unresolved",
  "items": [
    {"id": "<registry id>", "required": true, "reason": "<short>"}
  ],
  "queries": ["<focused query>"],
  "reason": "<brief explanation>"
}
```

## Registry ID Format
- skill:<name> - e.g., skill:postgresql-optimization
- plugin:<slug> - e.g., plugin:openmontage
- mcp:<server> - e.g., mcp:ffmpeg-mcp
- capability:<name> - e.g., capability:memory
- tool:<server>/<tool-name> - e.g., tool:ffmpeg-mcp/ffmpeg_probe