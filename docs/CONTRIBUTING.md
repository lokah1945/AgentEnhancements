---
title: Contributing
version: 1.1
last_updated: 2026-11-01
audience: contributors
---

## Contributing

This repository is governed by [CONTRACT.md](../CONTRACT.md) - read it
first. This page summarizes the practical workflow.

### What lives where

- **Path:** `unified-integration/`, `docs/`, `.github/`, `README.md`,
  `CONTRACT.md`
  - **Ownership:** owned by this project

- **Path:** `agentic-awesome-skills/`, `claude-mem/`, `ECC/`, `headroom/`,
  `ponytail/`, `superpowers/`, `system-prompts-and-models-of-ai-tools/`
  - **Ownership:** vendored copies - contribute upstream

### Standard flow (CONTRACT §5.1)

```bash
# 1. read the contract and architecture docs
$EDITOR CONTRACT.md docs/ARCHITECTURE.md

# 2. create a branch
git checkout -b fix/short-description

# 3. make focused changes (edit canonical files; no *-fixed/*-new/*-v2 files)

# 4. run the required test suites
python3 unified-integration/tests/run-tests.py
cd ECC && node tests/run-all.js   # must pass (CONTRACT §6.1)

# 5. update docs/ when interfaces or configuration change

# 6. commit with conventional format + agent traceability (R201, R205-R207)
git commit -m "fix(memory): one-line description" \
           -m "Agent: <agent-name> | Session: <session-id> | Task: <task>"

# 7. push and open a PR
```

### Commit metadata (mandatory for agent-made changes)

```text
fix(memory): replace SQL string interpolation in bash hooks

Agent: Claude Code | Session: abc123 | Task: security audit fix
Context: CONTRACT R101 violation

Co-Authored-By: Claude Code <abc123>
```

CI checks these conventions in advisory mode only: it emits a warning (it
never fails the build) for a non-conventional subject or a missing `Agent:`
trailer, so reviewers must still enforce R201/R206 (human commits are exempt
from the trailer).

### Things that need human approval first (CONTRACT §4.2)

- changing the skills aggregation architecture or the index schema
- adding/removing supported agents (the `AGENTS` list)
- altering the memory database schema or the compression engine interface
- renaming/moving canonical files

### Committed files are the single source of truth

`setup.sh` does not regenerate `launch-agent.sh`, `scripts/memory.py`,
`scripts/compress.py`, `scripts/load-skills.py` or the `memory/` and
`compression/` files; it only verifies them. Edit them directly. The one
derived set is the per-agent memory hooks: edit
`memory/hooks/memory-hook.{py,sh}.template` and re-run setup (or render the
hooks) so each `<agent>-memory-hook.*` equals the template with
`AGENT_PLACEHOLDER` replaced. `tests/test_sync.py` fails the build on drift or
on any heredoc copy re-appearing in `setup.sh`.

### Hygiene

- No temp/backup files (`*.tmp.*`, `*.bak`, `*-fixed.*`) - CI blocks them.
- Machine-local state (`config/detected-agents.sh`,
  `.claude/settings.local.json`)
  is never committed; `.gitignore` enforces it.
