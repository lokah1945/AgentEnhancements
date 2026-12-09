# Mode 3 Production Lifecycle — Design

**Date:** 2026-12-07
**Status:** Approved approach C (hybrid) by human partner

## Intent

Make Adaptive Preflight Mode 3 (local Ollama) production-ready end to end:
when `ui.api.json` selects `preflight.mode = 3`, AE must auto-configure, auto-deploy
and immediately use the local model on subsequent prompts; when another mode is
selected, or Mode 3 has been idle longer than `idle_threshold` minutes, AE must
hibernate the local model without touching other modes. All of this must work
while `ui.api.json` stays byte-for-byte unchanged.

## Goals

- `max_deadline_ms` and `idle_threshold` in `ui.api.json` become real, documented settings.
- Mode 3 readiness/provisioning/reconfiguration happens in a detached worker so the
  8 s host hook budget is never exceeded.
- First prompt after a cold start may fall back to Mode 0 while the worker provisions;
  the next prompt uses the local model.
- Mode change to 0/1/2, or idle > `idle_threshold`, unloads the Ollama runner and stops
  Mode 3 background work.
- Schema, both example copies and docs match production structure.
- Evidence is produced by tests, checksums and live smoke runs, not claims.

## Non-goals

- No edits to `ui.api.json` (read-only production reference).
- No change to registry build/CI, gateway MCP refresh, or skill catalog semantics.
- No automatic download/execution of `ollama.com/install.sh` unless `auto_install: true`
  is explicitly configured; production omits it and Ollama is already installed.
- No reading of PDF bytes: preflight only ranks registry metadata and candidate IDs.

## Constraints

- Host hook hard kill: 8000 ms (`unified-integration/opencode-plugin/index.js:169`).
- `MAX_DEADLINE_SECONDS = 8.0`; Mode 3 hook budget stays 7.2 s.
- Config is read fresh per prompt (`api_config.py:245-257`); no config cache to invalidate.
- Registry entries are read live from JSON (`registry.py:321-351,493-505`); no runtime rebuild needed.
- Loopback-only Ollama endpoint (`mode3_auto_provision.py:116-139`).
- All lifecycle state must be process-independent: hooks are one Python process per event.

## Approaches considered

- **A (rejected):** in-hook deadline raised to 30 s — violates the 8 s kill timer.
- **B (rejected for now):** full lifecycle manager in a new always-on process — correct but larger blast radius.
- **C (chosen):** bounded hook fast path + detached lifecycle worker + persisted state.
  Keeps other modes untouched; first cold prompt can fall back while provisioning.

## Decisions (builder's calls, recorded)

- `max_deadline_ms` is a **ceiling**, not an absolute timer. For Mode 3:
  - hook inference deadline = `min(max_deadline_ms / 1000, 7.2 s)`, bounded to `[0.1, 8.0]`
  - worker provisioning budget = full `max_deadline_ms` (production: 30 s)
  - `deadline_ms` remains a deprecated alias for backwards compatibility and for Mode 2.
- `idle_threshold` is **minutes**, default 15, clamped to `[1, 1440]`. It is already in
  production config; no new variable is required.
- State file: `<state_root()>/runtime/mode3-lifecycle.json`, atomic write via temp +
  `os.replace`, guarded by `fcntl.flock` on a sibling `.lock`.
- Worker uniqueness: separate flock on `mode3-lifecycle.worker.lock`; a second
  `--ensure-worker` exits immediately if the lock is held.
- Worker polls every `min(15 s, max(1 s, idle_threshold * 60 / 4))`.
- Hibernation action: `POST /api/generate` with `{"model": ..., "keep_alive": 0}`
  (validated loopback), plus `stop_all_monitors()`. The `ollama serve` process itself
  is never killed: it may belong to the user.
- Unload only when state says `ae_loaded: true`, so AE never evicts a model it did not load.
- Mode change is written to state by the hook; the worker observes it on its next poll
  and exits after hibernating. A `shutdown_requested` flag allows immediate acknowledgement.
- `auto_install` stays opt-in (default false) to avoid running a remote install script silently.
- `ui.api.example.json` (both copies) gets its preflight section aligned to production
  key names and values; secret values and unrelated MCP drift are left alone.

## File map

- Create `unified-integration/scripts/mode3_lifecycle.py` — state, locking, worker, unload.
- Modify `unified-integration/scripts/adaptive_preflight.py` — config alias, `idle_threshold`,
  hook integration, mode-change notification, state touch.
- Modify `unified-integration/scripts/runtime.py` — mode-0 early-return notification.
- Modify `unified-integration/config/ui.api.schema.json` — accept new keys.
- Modify both `ui.api.example.json` copies — align preflight structure.
- Modify `docs/ADAPTIVE_PREFLIGHT.md`, `docs/CONFIGURATION.md` — document semantics.
- Create `unified-integration/tests/test_mode3_lifecycle.py` — unit/integration evidence.

## Evidence required before completion

- `sha256sum ui.api.json` identical to `d4d4899266075810511fec9ce4f2067ba0c1c51fa1e51c1a1a721c1e9c0c91d1`.
- Schema validates real production config with zero errors.
- New lifecycle tests pass with temp state dir and mocked HTTP, no live service mutation.
- Existing current suites pass: `test_mode3_runtime.py`, `test_mode3_comprehensive.py`,
  `test_adaptive_preflight.py`, `test_docs_regressions.py::PreflightModeTests`.
- Live smoke: `status_report()` exposes the new settings; `preflight_context()` returns
  `effective_mode == 3` with the local model; no new `ollama serve` PID and no config drift.
- Mode-switch smoke with temp config: `preflight.mode = 0` causes unload call and worker exit
  within one poll, while Mode 0 context output remains identical.
