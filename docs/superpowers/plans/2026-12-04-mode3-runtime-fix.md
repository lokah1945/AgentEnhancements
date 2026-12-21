# Mode 3 Runtime Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make AE preflight Mode 3 (local Ollama) deliver a validated capability package at runtime within the OpenCode 8-second hook budget.

**Architecture:** Mode 3 gets a compact single-round selector: 8 lexically ranked candidate IDs, a short few-shot system prompt, and an Ollama JSON-schema enum (`decision` + `id`). The synchronous 1-token health check is replaced by a fast `/api/tags` readiness check; the model is kept loaded with `keep_alive`; the deadline starts after readiness and defaults to 6.5 s for Mode 3 only (2 s for other modes).

**Tech Stack:** Python 3.11, Ollama HTTP API (`/api/chat`, structured outputs), unittest/pytest, existing AE registry.

**Spec:** `docs/audit/archive/2026-12/MODE3_OLLAMA_LIVE_TEST_REPORT_2026-12-03.md` (measured findings), `docs/ADAPTIVE_PREFLIGHT.md` (contract).

## Global Constraints

- Modes 0/1/2 keep the existing 2.0 s default deadline and prompt/output contract.
- Mode 3 must fit inside the OpenCode plugin's 8000 ms kill timer: use a 6500 ms default, bounded 100–8000 ms.
- Mode 3 must never send credentials; endpoint must stay loopback-only.
- Every failure path still returns the Mode 0 fallback and a bounded stderr diagnosis.
- No real model download or install on the prompt path; background pull only.
- `ui.api.json` must be updated atomically and preserve all other keys.

## File Structure

- `unified-integration/scripts/adaptive_preflight.py` - compact Mode 3 selector, schema, deadline, fast readiness call.
- `unified-integration/scripts/mode3_auto_provision.py` - fast `/api/tags` check, status flags, background pull.
- `unified-integration/tests/test_mode3_runtime.py` - new fake-Ollama regression tests.
- `unified-integration/tests/test_mode3_security.py` - make the not-running test hermetic.
- `docs/ADAPTIVE_PREFLIGHT.md` - document the Mode 3 runtime contract.
- `ui.api.json` - explicit tested Mode 3 settings.

---

### Task 1: Compact Mode 3 request + parser

**Files:**
- Modify: `unified-integration/scripts/adaptive_preflight.py`
- Test: `unified-integration/tests/test_mode3_runtime.py`

**Interfaces:**
- Produces: `MODE3_DEADLINE_SECONDS = 6.5`, `deadline_seconds_for_config(config: ModelConfig) -> float`, `parse_compact_local_selection(payload: Any, candidate_ids: Sequence[str]) -> Selection`, `run_local_selection(...)` using a JSON-schema enum request.

- [ ] Write failing tests for: schema enum contains candidate IDs; `keep_alive` and `num_ctx` are sent; selected ID resolves; `id=none` abstains; unknown ID raises `selection_invalid:id`; Mode 3 deadline is 6.5 s while Mode 2 stays 2.0 s.
- [ ] Run the new tests and confirm they fail against the current full-prompt/mocked path.
- [ ] Implement the compact system prompt, candidate limit 8, schema enum, compact parser, and mode-specific deadline.
- [ ] Run the new tests; confirm all pass.

### Task 2: Fast readiness + non-blocking provisioning

**Files:**
- Modify: `unified-integration/scripts/mode3_auto_provision.py`
- Test: `unified-integration/tests/test_mode3_runtime.py`

**Interfaces:**
- Produces: `check_model_availability()` returns in <0.5 s when `/api/tags` lists the model; sets `ollama_installed`, `service_running`, `model_available`; missing model starts a daemon pull thread and returns failure immediately.

- [ ] Write failing tests: fast check timing, status flags, missing model does not block.
- [ ] Implement the `/api/tags` fast path, bounded service start, background pull, and status flags.
- [ ] Run the tests; confirm pass.

### Task 3: Deadline ordering + runtime integration

**Files:**
- Modify: `unified-integration/scripts/adaptive_preflight.py`
- Test: `unified-integration/tests/test_mode3_runtime.py`

**Interfaces:**
- `preflight_context()` creates the deadline after Mode 3 readiness, so the readiness check cannot consume the selection budget. Removes the per-prompt background monitor start.

- [ ] Write a failing test with a slow readiness check and a fast selector: the selector must still get its full deadline.
- [ ] Implement deadline-after-readiness and remove the prompt-path monitor start.
- [ ] Run the tests; confirm pass.

### Task 4: Config, status, and hermetic tests

**Files:**
- Modify: `unified-integration/scripts/mode3_auto_provision.py`
- Modify: `unified-integration/tests/test_mode3_security.py`
- Modify: `ui.api.json` (atomic preflight-only update)
- Modify: `docs/ADAPTIVE_PREFLIGHT.md`

- [ ] Fix `fallback_on_ollama_not_running` to use an unused loopback port / explicit provisioning failure.
- [ ] Add `deadline_ms`, `keep_alive`, `context_length=1024`, `max_output_tokens=32`, explicit endpoint/model to `ui.api.json`.
- [ ] Document the compact Mode 3 path and 6.5 s budget.
- [ ] Run the existing mode 3 suites and the adaptive preflight suite.

### Task 5: Live verification

- [ ] Run a real `preflight_context` with `ui.api.json` for 5 prompts; assert `effective_mode=3` and a package, not fallback.
- [ ] Run `runtime.py opencode --text` for a real prompt and measure wall time < 8 s.
- [ ] Record cold/warm latency and write `MODE3_OLLAMA_FIX_VERIFICATION_2026-12-04.md`.

## Review Focus

- A compact prompt may select a wrong but resolvable ID: package must still be validated and must never claim a runtime that is not present.
- `id=none` must abstain even when `decision=selected` (observed model behavior).
- A missing model must not block the hook for minutes; the turn falls back and a later turn succeeds once the pull completes.
- A cold model must still fit the 6.5 s deadline; if not, the fallback must remain fast and clean.
- The 8 s OpenCode kill must never truncate the package or leave a broken bridge payload.
