# Mode 3 (Local Ollama) Live Test Report

**Date:** 2026-12-03
**Status:** ❌ Mode 3 is not usable on this host with default settings (real Ollama, no mocks)
**Scope:** AE `preflight.mode = 3` against the Ollama instance installed on this machine

---

## Test environment

| Item | Value |
|------|-------|
| Host CPU | Intel Xeon E5-2665 @ 2.40 GHz, 16 vCPU |
| RAM | 9.5 GiB (no GPU, CPU-only inference) |
| OS | Debian (systemd PID 1) |
| Ollama | `0.40.19`, service `ollama.service` active + enabled |
| Listener | `127.0.0.1:11434` only |
| AE config | `ui.api.json` -> `{"preflight": {"mode": 3}}` (all other fields use defaults) |
| Effective model config | `functiongemma:270m`, `num_ctx=1024`, `max_output_tokens=256`, deadline `2.0 s` |
| Python client | `ollama 0.6.1` (not used by AE Mode 3; AE calls the HTTP API directly) |

### Installation state before the test

Ollama was **not actually installed**:

- `which ollama` -> not found
- `systemctl status ollama` -> unit not found
- `127.0.0.1:11434` -> connection refused
- Only leftovers existed: `/usr/local/lib/ollama/*.so`, `/usr/share/ollama`, and the Python client
- `/usr/share/ollama/.ollama` and `/root/.ollama` had keys/history but no models or server binary

The official installer was used to install Ollama 0.40.19. The service is now active and enabled at boot. The default model was pulled:

```text
functiongemma:270m   7c19b650567a   300 MB   Q8_0, 268.10M params
```

Extra models (`gemma3:270m`, `qwen2.5:0.5b-instruct`) were pulled only for comparison and were removed after the test. Only `functiongemma:270m` remains.

---

## Results summary

| Check | Result | Evidence |
|-------|--------|----------|
| Ollama install + systemd service | ✅ PASS | `0.40.19`, `active`, `enabled`, listener on `127.0.0.1:11434` |
| `/api/version`, `/api/tags`, `/api/ps` | ✅ PASS | Valid JSON; model listed with `completion` + `tools` capabilities |
| Pull `functiongemma:270m` | ✅ PASS | 300 MB, digest verified |
| Direct `/api/chat` inference | ✅ PASS | Cold run 10.64 s (2.0 s load, 29 output tokens); warm 3-4 s |
| AE Mode 3 with default settings | ❌ FAIL | `timeout` fallback; default `2 s` deadline always expires |
| AE Mode 3 with extended `8 s` deadline | ❌ FAIL | `timeout` / `selection_invalid:decision` |
| Selector JSON contract with default model | ❌ FAIL | Model echoes schema placeholders: `{"items":[{"id":"<registry id>"...}]}` with no `decision` |
| Mode 0 fallback safety | ✅ PASS | Returns fallback context, `effective_mode=0`, no crash, bounded diagnosis on stderr |
| Loopback-only endpoint validation | ✅ PASS | AE rejects non-loopback Ollama endpoints (existing security tests) |
| Provisioning health state reporting | ⚠️ BUG | `get_model_status()` still reports `ollama_installed=false`, `service_running=false` after a successful check |
| Existing mocked Mode 3 suite with live Ollama | ⚠️ 84/85 | `test_mode3_security.py::fallback_on_ollama_not_running` is non-hermetic (assumes port 11434 is closed) |

---

## Detailed findings

### 1. Direct Ollama API works, but CPU inference is slow

`POST /api/chat` with `functiongemma:270m` returned correct content:

```json
{"message": {"role": "assistant", "content": "OK"}, "done": true, "done_reason": "stop"}
```

Measured latency:

| Scenario | Wall time | Details |
|----------|-----------|---------|
| Cold model load, 2 output tokens | 2.67 s | `load_duration` 2.26 s |
| Cold selector-shaped prompt (629 tokens), 64 output tokens | 10.64 s | load 2.0 s, prompt eval ~8.6 s |
| Warm selector prompt, 30-50 output tokens | 3-8 s | ~7-10 output tokens/s on this CPU |

A new task prompt is normally not in Ollama's prompt cache, so the **first** selector request after a restart or task change is in the 10-16 s range. That alone exceeds both the default `2 s` deadline and the code's maximum `8 s` deadline.

### 2. Default `format: "json"` does not enforce the selection contract

`adaptive_preflight.call_ollama_compatible()` sends:

```python
payload = {
    ...
    "stream": False,
    "format": "json",
}
```

For a 270M model this is not enough. The model copied the schema text from the system prompt instead of producing a decision:

```json
{"items":[{"id":"<registry id>","required":true,"reason":"<short>"}],"queries":["<focused query>"]}
```

`parse_selection()` correctly rejects it:

```text
PreflightError: selection_invalid:decision
```

The same failure was reproduced with `gemma3:270m` (`format: "json"`) and with `qwen2.5:0.5b-instruct` (literal `"decision":"selected|unresolved|lookup|abstain"`, plus hallucinated IDs, 42-70 s wall time).

### 3. A JSON-schema enum fixes the model output (not shipped in AE)

When the request used Ollama structured outputs with a real JSON schema:

- `decision` enum: `selected|abstain|lookup|unresolved`
- `items[].id` enum: the 8 candidate registry IDs shown on the cards
- `items` required

the default `functiongemma:270m` produced a valid selection:

```json
{"decision":"selected","items":[{"id":"skill:python-testing-patterns","required":true,"reason":"..."}]}
```

AE resolved and rendered it successfully:

```text
AgentEnhancements preflight: selected capability package (validated locally; registry rev 1c8aecca8641).
- skill:python-testing-patterns [skill]: Implement comprehensive testing strategies with pytest...
  read before related work: /root/project/AgentEnhancements/agentic-awesome-skills/skills/python-testing-patterns/SKILL.md
```

This proves the resolver/renderer path is sound. The failure is in the request contract and latency, not in package resolution.

Latency with the schema enum was still **6-8 s warm** (50 output tokens at ~7-8 tokens/s); cold was >10 s.

### 4. The provisioning health check consumes the preflight deadline

`preflight_context()` creates the deadline **before** provisioning:

```text
adaptive_preflight.py:1502   deadline = Deadline(deadline_seconds())
...
mode3.ensure_model_ready_for_preflight(config, ...)
...
run_local_selection(...)
```

`ensure_model_ready_for_preflight()` -> `check_model_availability()` performs a synchronous 1-token `/api/chat` test with a **5 s** timeout:

```text
mode3_auto_provision.py:441+   quick health check
mode3_auto_provision.py:479    state.model_available = True
```

Measured on this host:

- Warm health check: **2.77 s** — already longer than the default 2 s preflight deadline
- Cold health check: ~5 s; if the 5 s client timeout fires, it triggers `full_provision_cycle()`, which runs another chat verification before the selector starts

Result: by the time `run_local_selection()` starts, the deadline is often already expired, so Mode 3 falls back without ever making a real selection request. This was observed directly:

```text
[AgentEnhancements] preflight: mode 3 -> 0 fallback (timeout)
wall=3.44s requested=3 effective=0
```

#### 4.1 The health check also forces a model reload because of `num_ctx`

The health check sends no `num_ctx`, so Ollama uses its default (`4096`). The selector sends `num_ctx=1024` (`config.context_length`). Switching between them reloads the runner:

| Request | Measured `load_duration` | Loaded context after request |
|---------|--------------------------|------------------------------|
| Health-check shape, `num_ctx=1024` | 2.02 s | 1024 |
| Health-check shape, no `num_ctx` (default) | 2.04 s | 4096 |

So every prompt can pay a ~2 s reload for the health check *and* another ~2 s reload when the selector asks for 1024, on top of prompt evaluation. This makes the deadline problem much worse. The health check should use the configured `context_length` (or be removed/backgrounded).

### 5. Cold-start behavior after `systemctl restart ollama`

With no model loaded and no prompt cache:

- Provisioning quick check: ~3 s (model load)
- Deadline 2 s was already expired
- Fallback to Mode 0 at 3.44 s wall time

The fallback is safe and fast enough for the host hook, but Mode 3 produces no package.

### 6. State reporting bug

After `ensure_model_ready_for_preflight()` succeeds, `get_model_status()` reports:

```json
{
  "last_success": true,
  "model_available": true,
  "ollama_installed": false,
  "service_running": false
}
```

`check_model_availability()` sets `model_available` but never sets `ollama_installed` / `service_running`; those flags are only set by `full_provision_cycle()`. Doctor/status diagnostics therefore under-report a healthy installation.

### 7. Fallback behavior is correct

Every failure produced the Mode 0 fallback context with a bounded diagnosis:

```text
[AgentEnhancements] preflight: mode 3 -> 0 fallback (timeout)
[AgentEnhancements] preflight: mode 3 -> 0 fallback (selection_invalid:decision)
```

No crash, no stdout contamination. The existing safety contract works.

---

## Verdict

**Do not use `preflight.mode = 3` on this host with the default configuration.**

The blocking issues are independent:

1. **Output contract:** `format: "json"` lets a 270M model echo the schema; AE then rejects the result.
2. **Latency:** CPU-only `functiongemma:270m` needs ~10-16 s for a cold selector prompt and ~6-8 s warm. The default deadline is 2 s; the code maximum is 8 s.
3. **Deadline ordering:** the synchronous 1-token provisioning health check alone takes ~2.8 s warm and can consume the whole preflight deadline before selection starts.
4. **Context thrash:** the health check uses Ollama's default 4096 context while the selector uses 1024, forcing a ~2 s runner reload in each direction on every prompt.

The existing mocked Mode 3 suite is mostly green, but the live environment exposed one non-hermetic test:

- `test_mode3_ollama.py`: 19/19 PASS
- `test_mode3_comprehensive.py`: PASS
- `test_mode3_e2e.py`: PASS
- `test_mode3_security.py`: 13/14 PASS; `fallback_on_ollama_not_running` FAIL
- `test_provision_ollama_comprehensive.py`: PASS

`fallback_on_ollama_not_running` writes a Mode 3 config pointing at `127.0.0.1:11434`, patches `shutil.which` to `None`, and expects `ollama_provision_failed`. With a real Ollama service running, the enhanced `ensure_model_ready_for_preflight()` path ignores that patch, reaches the live service, and then times out on the selector. The actual fallback is:

```text
[AgentEnhancements] preflight: mode 3 -> 0 fallback (timeout)
```

The test passed in the previous report because no Ollama service was running. It needs an unused port or a proper provisioning mock. This is a test-isolation bug, not a Mode 3 runtime regression.

## Recommended next steps

### Short term (no code change)

Keep Mode 3 disabled on this host:

```json
"preflight": {"mode": 0}
```

or use Mode 1 (native host model) / Mode 2 (custom HTTPS endpoint) if capability selection is required.

### If Mode 3 must be used on this host

1. **Use Ollama structured outputs with a JSON schema**, not `format: "json"`:
   - `decision` enum: `selected|abstain|lookup|unresolved`
   - `items[].id` enum: the exact candidate registry IDs from the current cards
   - require `items`; cap `maxItems` to 2 and `reason` length to ~40 chars
2. **Remove the synchronous 1-token health check from the prompt path.** Use a persistent readiness cache, a background monitor, or skip the chat test when `/api/tags` already lists the model. If a chat test remains, use the same `num_ctx` as the selector. Start the preflight deadline **after** provisioning.
3. **Reduce the prompt and output budget:** fewer candidate cards (8 -> 3), shorter system prompt, `max_output_tokens` ~32-64.
4. **Pin the model loaded:** `keep_alive: -1` (or an equivalent service setting), so the 2 s model load is not paid on every cold start.
5. Accept that even with all of the above, this CPU is marginal at the 8 s cap. A GPU or faster host is the reliable fix.
6. Fix `check_model_availability()` to set `ollama_installed` and `service_running` on success.
7. Make `fallback_on_ollama_not_running` hermetic: point it at an unused port or patch the enhanced provisioning entry point, not only `shutil.which`.

### Suggested live test to add

Add an opt-in (`AE_PREFLIGHT_LIVE=1`-style) test that:

- requires a real Ollama endpoint and model,
- asserts a valid `decision` and exact typed registry IDs,
- records cold/warm latency and fails when the configured deadline is exceeded.

---

## Reproduction commands

```bash
# Service and model
ollama --version
systemctl is-active ollama
curl -sS http://127.0.0.1:11434/api/version
curl -sS http://127.0.0.1:11434/api/tags
ollama ps

# Direct chat (cold-ish)
curl -sS http://127.0.0.1:11434/api/chat \
  -d '{"model":"functiongemma:270m","messages":[{"role":"user","content":"Reply with exactly: OK"}],"stream":false,"options":{"num_predict":8,"temperature":0}}'

# AE status + real Mode 3 preflight
cd unified-integration/scripts
python3 -c 'import adaptive_preflight as ap, json; print(json.dumps(ap.status_report(), indent=2))'
python3 - <<'PY'
import adaptive_preflight as ap
res = ap.preflight_context("opencode", "Analyze this Python repository and fix the failing pytest.", {}, lambda a, p: "FALLBACK")
print(res.requested_mode, res.effective_mode, res.fallback_reason)
PY

# Same with a larger deadline (still capped at 8 s)
AE_PREFLIGHT_DEADLINE_MS=8000 python3 - <<'PY'
import adaptive_preflight as ap
res = ap.preflight_context("opencode", "Analyze this Python repository and fix the failing pytest.", {}, lambda a, p: "FALLBACK")
print(res.requested_mode, res.effective_mode, res.fallback_reason)
PY
```
