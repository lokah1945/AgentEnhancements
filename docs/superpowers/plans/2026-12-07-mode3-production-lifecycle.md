# Mode 3 Production Lifecycle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make Mode 3 auto-deploy, auto-reconfigure, immediately usable, and idle/hibernate safely without changing `ui.api.json`.

**Architecture:** A bounded hook fast path keeps the 8 s host budget; a detached, flocked worker owns provisioning/reconfiguration/idle unload using persisted state. Config remains read fresh per prompt; only lifecycle state is written, under `state_root()/runtime/`.

**Tech Stack:** Python 3 (stdlib: `urllib`, `fcntl`, `json`, `hashlib`, `threading`/`subprocess`), pytest, Ollama HTTP API, JSON schema.

**Spec:** `docs/superpowers/specs/2026-12-07-mode3-production-lifecycle-design.md`

## Global Constraints

- `ui.api.json` must remain byte-identical: `d4d4899266075810511fec9ce4f2067ba0c1c51fa1e51c1a1a721c1e9c0c91d1`.
- `ui.api.example.json` may be aligned only in its preflight section; never change secret values.
- Hook inference deadline for Mode 3 stays `<= 7.2 s`; worker provisioning uses full `max_deadline_ms`.
- `idle_threshold` unit is minutes, default 15, clamp `[1, 1440]`.
- Ollama endpoint must be loopback; no credentials in Ollama requests.
- Mode 0/1/2 output and latency must not change except a tiny no-op state check.
- Never kill `ollama serve`; only unload the runner via `keep_alive: 0`.
- All tests that touch services must use temp state dirs and mocked HTTP; no live mutation.

## Review Focus

- A `max_deadline_ms` value above 8000 must be honored by the worker, not by the hook — test with 30000.
- `idle_threshold` in minutes must not be mistaken for seconds — test 1 minute boundary.
- Mode 0/1/2 must never trigger Ollama provisioning or unload — test all three.
- First cold prompt must degrade to Mode 0 promptly, not block — test missing-model path.
- Config file checksums must not drift after any lifecycle operation — test and final smoke.

---

### Task 1: Config contract — `max_deadline_ms` alias and `idle_threshold`

**Files:**
- Modify: `unified-integration/scripts/adaptive_preflight.py:226-292,466-590`
- Modify: `unified-integration/config/ui.api.schema.json:138-195`
- Test: `unified-integration/tests/test_mode3_lifecycle.py`

**Interfaces:**
- Consumes: `ModelConfig`, `load_model_config(config)`, `deadline_seconds_for_config(config)`.
- Produces: `ModelConfig.max_deadline_ms: int`, `ModelConfig.idle_threshold: int`,
  `MODE3_HOOK_DEADLINE_SECONDS = 7.2`, `mode3_provisioning_budget_seconds(config) -> float`.

- [ ] **Step 1: Write failing tests** for: config with `max_deadline_ms=30000` yields
  `config.max_deadline_ms == 30000`; `deadline_seconds_for_config(config) == 7.2`;
  `mode3_provisioning_budget_seconds(config) == 30.0`; `idle_threshold=15` parsed and
  clamped; legacy `deadline_ms=7200` still parsed; Mode 2 `deadline_ms` unchanged.
- [ ] **Step 2: Run them and confirm FAIL** (`AttributeError`/missing function).
- [ ] **Step 3: Implement fields, merge logic and helpers** in `adaptive_preflight.py`,
  preferring `max_deadline_ms` over `deadline_ms` only for Mode 3.
- [ ] **Step 4: Add schema properties** `max_deadline_ms` (100..600000) and
  `idle_threshold` (1..1440); keep `deadline_ms` as deprecated alias.
- [ ] **Step 5: Run tests and confirm PASS** for Task 1 only.
- [ ] **Step 6: Commit** `adaptive_preflight.py`, schema, new test file.

### Task 2: Lifecycle state and detached worker

**Files:**
- Create: `unified-integration/scripts/mode3_lifecycle.py`
- Test: `unified-integration/tests/test_mode3_lifecycle.py`

**Interfaces:**
- Consumes: `api_config.read_config()`, `mode3_auto_provision.ensure_model_ready_for_preflight`,
  `full_provision_cycle`, `stop_all_monitors`, `_valid_ollama_endpoint`.
- Produces: `read_state() -> dict`, `write_state(patch: dict) -> dict`,
  `config_fingerprint(snapshot: dict) -> str`, `notify_mode_change(mode: int, config=None, snapshot=None)`,
  `touch_used(config)`, `ensure_worker(config)`, `unload_model(config) -> bool`,
  `worker_loop(once: bool = False)`.

- [ ] **Step 1: Write failing tests** using `AGENT_ENHANCEMENTS_STATE_DIR` temp dir:
  atomic state read/write under concurrent flock; fingerprint changes when `model` changes;
  `notify_mode_change(0)` after state `mode=3` sets `shutdown_requested` and mode 0;
  `unload_model` posts `keep_alive: 0` only after loopback validation and only when
  `ae_loaded` is true; `ensure_worker` does not spawn twice (mocked `Popen`).
- [ ] **Step 2: Run them and confirm FAIL** (module missing).
- [ ] **Step 3: Implement the module** with flock + atomic replace, bounded `urlopen`
  timeouts, and a `main()` supporting `--ensure-worker`, `--once`, `--daemon`.
- [ ] **Step 4: Run tests and confirm PASS** for Task 2.
- [ ] **Step 5: Commit** new module and tests.

### Task 3: Hook integration without disturbing other modes

**Files:**
- Modify: `unified-integration/scripts/adaptive_preflight.py:1613-1735`
- Modify: `unified-integration/scripts/runtime.py:98-120`
- Test: `unified-integration/tests/test_mode3_lifecycle.py`

**Interfaces:**
- Consumes: Task 1 config fields; Task 2 `notify_mode_change`, `touch_used`, `ensure_worker`, `read_state`.
- Produces: Mode 3 branch behavior and no-op mode-change calls for 0/1/2.

- [ ] **Step 1: Write failing tests** with mocked lifecycle/HTTP: mode 3 + ready model yields
  `requested_mode=3, effective_mode=3`; mode 3 + missing model yields `effective_mode=0,
  fallback_reason="ollama_provisioning"` and calls `ensure_worker`; mode 0/1/2 produce
  unchanged context and never call provisioning/unload.
- [ ] **Step 2: Run them and confirm FAIL**.
- [ ] **Step 3: Wire hooks** — in `preflight_context()` call `notify_mode_change` for
  non-3 modes; in Mode 3 branch call `notify_mode_change(3, ...)`, `touch_used(...)`,
  `ensure_worker(...)`, then existing fast readiness; mark `ae_loaded` after a successful
  package render. In `runtime.py` mode-0 early return, call the same no-op-safe notification.
  Every call wrapped in `try/except` and bounded, so failure never changes host output.
- [ ] **Step 4: Run new tests and confirm PASS**.
- [ ] **Step 5: Run existing suites** `test_mode3_runtime.py`, `test_mode3_comprehensive.py`,
  `test_adaptive_preflight.py`, `test_docs_regressions.py::PreflightModeTests`; expect no failures.
- [ ] **Step 6: Commit** code and tests.

### Task 4: Example and docs alignment

**Files:**
- Modify: `ui.api.example.json`, `unified-integration/config/ui.api.example.json`
- Modify: `docs/ADAPTIVE_PREFLIGHT.md`, `docs/CONFIGURATION.md`
- Test: `unified-integration/tests/test_mode3_lifecycle.py`

**Interfaces:**
- Consumes: production `ui.api.json` as read-only reference.
- Produces: both example copies byte-identical; docs describe `max_deadline_ms` and
  `idle_threshold`.

- [ ] **Step 1: Write failing tests** asserting both examples have `preflight_mode2` and
  `preflight_mode3` (not `*_example`), that Mode 3 block contains exactly the production
  key set plus no `mode`, and that `jsonschema` validates real production config with 0 errors.
- [ ] **Step 2: Run them and confirm FAIL**.
- [ ] **Step 3: Align both examples** in the preflight section only; update docs prose.
- [ ] **Step 4: Run tests and confirm PASS**.
- [ ] **Step 5: Commit** examples, docs, tests.

### Task 5: Evidence run — no claims without proof

**Files:**
- Report only: `docs/superpowers/reports/2026-12-07-mode3-lifecycle-evidence.md`

- [ ] **Step 1: Record baseline** `sha256sum ui.api.json <two examples> <schema>`.
- [ ] **Step 2: Run full test set** from Tasks 1–4 plus existing current suites.
- [ ] **Step 3: Live smoke with real config** `status_report()` and `preflight_context()`
  with real Ollama; capture requested/effective mode and latency.
- [ ] **Step 4: Mode-switch smoke with temp config** mode 0 after mode 3; capture unload
  evidence from mocked state or real `/api/ps` before/after if safe.
- [ ] **Step 5: Re-record checksums and process list**; assert no drift and no new service PID.
- [ ] **Step 6: Write evidence report with exact command outputs** and commit.
