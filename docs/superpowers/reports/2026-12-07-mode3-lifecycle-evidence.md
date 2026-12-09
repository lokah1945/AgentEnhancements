# Mode 3 lifecycle evidence report

Date: 2026-12-10
Scope: Mode 3 (local Ollama) production lifecycle — worker execution, mode-switch hibernation, idle hibernation, provisioning budget, test isolation, docs/example alignment.

## Requirements contract (unchanged)

- `ui.api.json` is byte-identical: `d4d4899266075810511fec9ce4f2067ba0c1c51fa1e51c1a1a721c1e9c0c91d1`.
- `max_deadline_ms` is a maximum wait before fallback, not an absolute timeout. Mode 3 hook cap stays 7.2 s; worker gets the full `max_deadline_ms` budget (30 s in production).
- `idle_threshold` unit is minutes, default 15, clamp `[1, 1440]`.
- Never kill `ollama serve`; only unload runner via `POST /api/generate` with `keep_alive: 0`, loopback only, only when `ae_loaded=true`.
- `auto_install` stays opt-in, default false.
- Mode 3 auto-deploys, auto-configures, usable; hibernates on mode switch or idle timeout.
- `ui.api.example.json` and `unified-integration/config/ui.api.example.json` are byte-identical; only the preflight section aligned.
- Tests that touch services use temp state dirs and mocked HTTP; no live mutation.

## Checksums (verified with `sha256sum`)

```
d4d4899266075810511fec9ce4f2067ba0c1c51fa1e51c1a1a721c1e9c0c91d1  ui.api.json
c73e7ebcc4765f1ce64657f3a9ab74f891dca7cc41ae113567bfdbea43d429eb  ui.api.example.json
c73e7ebcc4765f1ce64657f3a9ab74f891dca7cc41ae113567bfdbea43d429eb  unified-integration/config/ui.api.example.json
```

Both example copies are byte-identical. Schema validation: production config + both examples validate against `unified-integration/config/ui.api.schema.json` with 0 errors.

## Services (unmodified baseline)

```
2553853  6-06:40:49 /usr/local/bin/ollama serve
664008   2-16:40:51 /usr/local/lib/ollama/llama-server --model ... --port 39711 ...
```

No service was killed, installed, or reconfigured during this fix round.

## Focused test results

Combined focused run (lifecycle, runtime, comprehensive, adaptive preflight, docs regressions):

```
175 passed, 1 skipped, 21 subtests passed
```

Mode 3 e2e + security + adaptive preflight:

```
102 passed, 1 skipped, 21 subtests passed
```

All Mode 3 tests run against temp `AGENT_ENHANCEMENTS_STATE_DIR` / `AGENT_ENHANCEMENTS_API_FILE` dirs; HTTP is mocked; the production `ui.api.json` is never opened by tests.

## Fixed defects (this round)

1. **Worker `NameError` (critical).** `worker_loop` defined `WorkerConfig` with class-body assignments (`endpoint = endpoint`) that could not see enclosing locals, crashing the detached daemon at startup (`NameError: name 'endpoint' is not defined`). Replaced with a module-level `@dataclass _WorkerConfig` populated from environment. Confirmed fixed: `ensure_worker()` now returns `True` and spawns a live `--daemon` process.

2. **Mode-switch unload order (critical).** `notify_mode_change(0/1/2)` wrote `ae_loaded: False` together with `shutdown_requested: True`, so the worker's shutdown branch skipped the `keep_alive: 0` POST and exited without hibernating. Removed `ae_loaded: False` from the mode-transition patch; the worker now unloads first and clears `ae_loaded` only after a successful POST. Confirmed by smoke: Mode 3 → Mode 0 sends exactly one `POST /api/generate {"keep_alive": 0, ...}` and the worker exits with state cleared to `{}`.

3. **State never cleared.** `write_state({})` merges, so "clear state" left `shutdown_requested`/`worker_pid` behind. Added `clear_state()` that writes `{}` under the lock; hibernation and shutdown now use it.

4. **`stop_all_monitors()` never called.** Added `_stop_background_monitors()` (wraps `mode3_auto_provision.stop_all_monitors`) to the hibernate path, so hibernation = `keep_alive: 0` + monitor stop, per spec lines 64-66.

5. **Worker ignored `max_deadline_ms`.** Added `_worker_budget_seconds()` (reads `max_deadline_ms`, 30 s fallback) and `_run_with_budget()` which runs the provisioning readiness call in a bounded daemon thread and abandons it at the budget. Install/pull continues in its own daemon thread and is not killed.

6. **Fingerprint inconsistency.** `ensure_worker` now computes the full six-field fingerprint (`endpoint, model, context_length, max_output_tokens, device, keep_alive`) instead of endpoint+model only, matching `config_fingerprint()` and `notify_mode_change`.

7. **Second worker blocked.** `worker_loop` now acquires the worker lock with `blocking=False`; a queued daemon exits immediately instead of blocking.

8. **`--once` could hang.** Empty-state and non-Mode-3 branches now respect `once` and break.

9. **Tests mutated live state / spawned real workers.** The autouse fixture now sets `AGENT_ENHANCEMENTS_STATE_DIR` to `tmp_path/state` and resets the private lifecycle cache; hook tests mock `ensure_worker`/`unload_model`/`urlopen`; no live HTTP or repository-state mutation.

10. **Added executed `worker_loop` coverage:** shutdown unload + exit, idle-threshold hibernation, `--once` empty-state return, `--once` Mode-0 return, second-worker exits immediately, concurrent state writers, worker budget enforcement, exact unload payload/URL/timeout.

## Docs/example alignment

- `docs/ADAPTIVE_PREFLIGHT.md`: deadline paragraph now describes `min(max_deadline_ms / 1000, 7.2 s)` hook cap and the full worker budget; `deadline_ms` labelled deprecated Mode 3 alias; Modes 0-2 bounded 0.1-8.0 s, Mode 3 0.1-7.2 s; `last_updated` set to 2026-12-10; auto-provision wording qualified ("install only when `auto_install: true`").
- `docs/CONFIGURATION.md`: Mode 1 = host agent model (no endpoint/key); Mode 2 = custom endpoint; corrected the Mode 1/Mode 2 contradiction.
- Both `ui.api.example.json` copies aligned to the canonical Mode 3 key set/values and byte-identical (`c73e7ebc...`); auto-provision note qualified.
- `test_docs_regressions.py`: class docstring updated to 0/1/2/3; test renamed to `test_example_config_uses_canonical_mode_sections`.

## Live smoke (real `ui.api.json`, Mode 3, real loopback Ollama)

`status_report()`:
```json
{"auto_install": false, "config_file": "/root/project/AgentEnhancements/ui.api.json", "context_length": 1024, "device": "cpu", "diagnosis": "", "effective_mode": 3, "endpoint": "http://127.0.0.1:11434", "max_output_tokens": 32, "model": "functiongemma:270m", "monitor": {"active": false, ...}, "provider": "ollama", "requested_mode": 3}
```

`preflight_context("opencode", prompt, {}, fallback)`:
- requested_mode: 3, effective_mode: 3, latency ~6.5 s (under the 7.2 s hook cap), fallback_reason: ""

Post-smoke runtime state was reset to `{}` and the spawned daemon terminated, leaving production state clean.

## Temp-state mode-switch smoke (no production mutation)

Mode 3 → Mode 0 with a fake loopback Ollama:
- `notify_mode_change(0)` writes `mode=0, shutdown_requested=true` while keeping `ae_loaded=true` (worker still owns unload).
- `worker_loop(once=True)` sends exactly one `POST /api/generate` with `{"keep_alive": 0, "model": "functiongemma:270m", "stream": false}` and exits; state becomes `{}`.
- `ensure_worker()` spawns a live `--daemon`; after shutdown request the worker exits and state clears to `{}`.
- RESULT: `UNLOAD_SENT` (previously `NO_UNLOAD`).

## Residual items (noted, not blocking this fix round)

- Canonical suite `tests/run-tests.py`: 7 environment failures are OpenCode 1.x version-gated or depend on the live Mode 3 config; not masked or fixed, per earlier ruling.
- `test_mode3_comprehensive.py` emits 24 pre-existing `PytestReturnNotNoneWarning`s (noise, not regressions).

## Conclusion

Mode 3 worker actually runs, hibernates on mode switch and idle timeout, respects the `max_deadline_ms` worker budget while the hook stays capped at 7.2 s, never kills `ollama serve`, and all tests are isolated with temp state and mocked HTTP. `ui.api.json` remains byte-identical. Mode 3 is production-ready end to end.
