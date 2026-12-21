---
title: Adaptive Preflight Capability Selection
version: 1.7
last_updated: 2026-12-21
audience: users, maintainers
---

## Adaptive Preflight Capability Selection

Implementation of the 2026-11-19 architecture review
("Audit Arsitektur Pemilihan Capability", roadmap stage 1: one shared
handler with fixtures). The runtime hook can now delegate capability
selection to an isolated selector before the main agent's first
inference, instead of only listing heuristic candidates.

### Implementation status

Modes 0-3 are implemented and aligned with CONTRACT §8.5 (version 2.5):

- **Mode 0** = disabled (default)
- **Mode 1** = native: the host agent's own model selects
- **Mode 2** = custom OpenAI- or Anthropic-compatible HTTPS endpoint
- **Mode 3** = local LLM via Ollama (loopback only)

`VALID_MODES` is `(0, 1, 2, 3)`. Historical note: AE-003 (2026-11-25) used
Mode 1 for the custom endpoint; the 2026-12-03 restructure moved it to
Mode 2 and made Mode 1 the native host mode.

### Model

One selector role, four implemented modes, one validated package:

- **Mode:** 0 - disabled (default)
  - **Who assigns:** The hook uses the existing loader.
  - **Model used by the selector:** None: the main agent decides from the
    candidate cards.

- **Mode:** 1 - native (host agent model)
  - **Who assigns:** The host agent's own model (Claude Code, Codex,
    OpenCode, Hermes), inside its normal turn.
  - **What AE does:** No selector call and no egress. The hook renders the
    same bounded candidate cards as Mode 0 and reports effective Mode 1;
    the host model chooses from them.
  - **No extra config needed.**

- **Mode:** 2 - custom (HTTPS endpoint)
  - **Who assigns:** The AE hook calls the user-configured endpoint.
  - **Model used by the selector:** The endpoint/sdk/model/api_key_ref in the
    `ui.api.json` `preflight_mode2` section, validated when loaded.

- **Mode:** 3 - local LLM via Ollama
  - **Who assigns:** The AE hook calls a local Ollama instance.
  - **Model used by the selector:** The local model configured in
    `preflight_mode3` (default: `functiongemma:270m`).
  - **Endpoint:** `http://127.0.0.1:11434` (default, loopback only).
  - **Provisioning:** A detached lifecycle worker starts the service and
    pulls the model in the background (installing Ollama requires
    `auto_install: true`); the prompt path itself never blocks on it.
  - **No API key required.**

The selector never executes anything and never sees history, tool
payloads, memory, observations or credentials. Its input is the task
intent (bounded), a compact catalog view, and - on request - focused
lookup pages served by the local registry. Its output is a small JSON
document that names typed registry IDs. AgentEnhancements then:

1. resolves every ID to its canonical entry (exact typed-ID match),
2. proves delivery (readable skill references, exact tools observed in the
   current host session, built-ins),
3. renders one bounded package for the main agent, inside the same
   UserPromptSubmit slot the legacy cards occupied (400 tokens).

The main agent keeps every decision and every permission: preflight
only prepares guidance and names; execution stays with the host.

### Configuration

The `preflight` section of the private, ignored `<checkout>/ui.api.json`
(the single AE configuration file, see [configuration](CONFIGURATION.md)):

**Recommended layout:** the `preflight` section holds only `mode`;
mode-specific settings live in `preflight_mode2` (Mode 2) and
`preflight_mode3` (Mode 3).

```json
"preflight": {"mode": 0}
```

```json
"preflight": {
  "mode": 1
}
```

```json
"preflight": {
  "mode": 2
},
"preflight_mode2": {
  "endpoint": "https://openrouter.ai/api/v1",
  "sdk": "openai",
  "model": "openai/gpt-4o-mini",
  "api_key_ref": "PREFLIGHT_API_KEY",
  "deadline_ms": 6000
}
```

```json
"preflight": {
  "mode": 3
},
"preflight_mode3": {
  "provider": "ollama",
  "endpoint": "http://127.0.0.1:11434",
  "model": "functiongemma:270m",
  "device": "cpu",
  "context_length": 1024,
  "max_output_tokens": 32,
  "max_deadline_ms": 30000,
  "keep_alive": -1,
  "idle_threshold": 15
}
```

**Backward compatibility:** the legacy layout (all fields directly in
`preflight`) still works; the mode-specific section wins when both are
present.

#### Mode 2 field reference (`preflight_mode2`)

- **`sdk`** (required): `openai` or `anthropic`.
- **`endpoint`** (required): HTTPS origin without credentials or
  fragment, e.g. `https://openrouter.ai/api/v1`.
- **`model`** (required): model name, e.g. `openai/gpt-4o-mini`.
- **`api_key_ref`** (default `PREFLIGHT_API_KEY`): reference into
  `api_keys`.
- **`deadline_ms`** (default 6000): selector deadline in milliseconds
  (100-8000). Remote selectors with a strict JSON schema typically answer
  in 3-5 s; reasoning-only or free-tier models may not answer in time and
  then fall back to Mode 0 (`timeout` or `empty_response`).

#### Mode 3 field reference (`preflight_mode3`)

- **`provider`** (default `ollama`): must be `ollama`.
- **`endpoint`** (default `http://127.0.0.1:11434`): loopback only.
- **`model`** (default `functiongemma:270m`): Ollama model name.
- **`device`** (default `cpu`): `cpu`, `gpu` or `auto`.
- **`context_length`** (default 1024): context window, 256-32768.
- **`max_output_tokens`** (default 32): 32-8192; one selector round is
  capped at 24.
- **`max_deadline_ms`** (default 30000): provisioning budget for the
  worker; the hook is capped at 7200.
- **`keep_alive`** (default -1): Ollama `keep_alive` (-1 pins the runner).
- **`idle_threshold`** (default 15): idle minutes before hibernate,
  1-1440.
- **`auto_install`** (default false): allow the worker to install Ollama.

#### Mode 3 runtime (local Ollama)

A CPU-only 270M model cannot serve the full two-round catalog protocol.
Mode 3 therefore uses a compact single-round path:

- The registry returns the six lexically ranked candidate IDs for the
  prompt; the model sees only those typed IDs, never catalog summaries.
- The request uses Ollama structured outputs with a real JSON schema:
  `id` is an enum of the candidate IDs plus `none`. The schema is what
  fixes the 270M model's tendency to echo the prompt's placeholder JSON.
  `id=none` (or an explicit `decision=abstain`) means ordinary tools are
  enough.
- `num_ctx` is `context_length` (default 1024) and `num_predict` is capped
  at 24, so the runner is not reloaded between the selector and later
  prompts. `keep_alive: -1` pins the runner.
- Readiness uses `/api/tags` only (0.5 s timeout). A missing service or
  model starts one daemon provisioning thread and returns immediately;
  the prompt falls back to Mode 0 while service start/pull (and install
  only with `auto_install: true`) continues in the background. There is
  no 1-token chat probe on the prompt path.
- The deadline starts after readiness, so provisioning cannot consume the
  selector's budget.

Rules (enforced by `scripts/adaptive_preflight.py` and its tests):

- A missing file or missing `preflight` section is Mode 0 without a
  diagnosis.
- `mode` must be the exact integer 0, 1, 2 or 3. Booleans, numeric
  strings, floats, `-1` and other out-of-range values fall back to Mode 0
  with `preflight_invalid:mode_not_0_1_2_or_3` on stderr. Malformed JSON,
  duplicate fields or a non-object section make the whole `ui.api.json`
  invalid (`ui_api_json_invalid`), which also hides credentialed MCP tools:
  fail closed.
- Mode 2 additionally requires `endpoint` (an HTTPS base URL without
  credentials or fragments), `sdk` (`openai` or `anthropic`), a non-empty
  `model` and an `api_key_ref` naming an `api_keys` reference (default
  `PREFLIGHT_API_KEY`). These are validated when the configuration loads:
  any invalid field runs Mode 0 with `mode2_settings_invalid:<field>`, so
  a key is never sent to an unvalidated origin. On other modes these
  fields are stored but ignored, so switching modes never loses the custom
  setup.
- Mode 3 accepts only `provider: "ollama"` and a loopback `endpoint`
  (`127.0.0.1`, `localhost`, `::1`); anything else runs Mode 0 with
  `mode3_settings_invalid:<field>`. Omitted fields use the defaults in
  the table above; `device` values other than `cpu`/`gpu`/`auto` become
  `cpu`; non-integer numbers use the default and integers are clamped to
  the documented range.
- Mode 1 needs no endpoint, SDK, model or key: the host agent's own model
  selects from the Mode 0 candidate cards.
- Each selector invocation uses one validated snapshot for its endpoint,
  key and prompt redaction. Save configuration with an atomic replacement
  to apply edits to subsequent prompts.
- A legacy `.agentenhancements/config/model.json` is no longer read;
  `api_config.py migrate` imports it once (see below).

#### Protocol details (Mode 2; historically Mode 1 in AE-003)

- `sdk: "openai"` - Chat Completions at `<endpoint>/chat/completions`
  (OpenAI-compatible; for OpenRouter use `https://openrouter.ai/api/v1`).
  The request asks for a strict `response_format` JSON schema; if the
  endpoint answers HTTP 400 (unsupported parameter), exactly one
  immediate re-issue is made without `response_format` and the JSON is
  validated locally in full. That is a protocol-compatibility
  fallback, not an automatic retry: HTTP 429/5xx, timeouts, refusals
  and invalid JSON fall back to Mode 0 for the turn with no second
  request.
- `sdk: "anthropic"` - Messages API at `<endpoint>/v1/messages` (base
  URL without `/v1`, mirroring the Anthropic SDK). JSON is enforced
  through the prompt and validated locally.
- Redirects are refused: the validated origin must not silently move.
- `temperature` is 0 and output is capped at 500 tokens.

#### Credentials (Mode 2; historically Mode 1 in AE-003)

The key is `api_keys[api_key_ref]` in the same `ui.api.json` (an array;
one key is chosen per prompt, round-robin when several are listed). It is
never read from the shell environment, an OS keyring, a key file or
`model.json`, and it never enters the selector prompt or the main-agent
context. The previous sources (`AGENT_ENHANCEMENTS_PREFLIGHT_API_KEY`,
keyring service `agentenhancements.preflight`, `<config dir>/preflight.key`)
are retired; `python3 unified-integration/scripts/api_config.py migrate`
imports an owner-only `preflight.key` and the legacy `model.json` once when
`ui.api.json` has no `preflight` section. Keyring entries are not imported:
copy that key into `api_keys.PREFLIGHT_API_KEY` by hand.

A missing `api_keys` reference falls back to Mode 0 before any network
attempt. Status reports `api_key_unavailable` and effective Mode 0.

#### Retired host-native mode (historical)

An earlier AE release exposed a separate host-native selection payload. No
shipped adapter ever supplied `ae_native_selection`; Claude Code and Codex
expose no pre-inference selection surface, and OpenCode/Hermes were
unsupported. Commit `095fc19d` removed that payload rather than leave a
configuration that always fell back. A payload with `ae_native_selection`
is now ignored; configure Mode 0, Mode 1 (native host model selecting
from the cards), Mode 2 (custom endpoint) or Mode 3 (local Ollama).
Selector IDs resolve only by their exact typed registry ID, and every
failure falls back to Mode 0 for that turn.

### Output contract

The selector returns one of:

- `selected` - 1 to 12 typed registry IDs, ordered by importance.
  `required` defaults to true; false marks optional contributions.
- `abstain` - ordinary tools are enough; nothing is injected.
- `lookup` - 1 to 4 focused catalog queries; AE answers from the local
  registry and a second (final) inference round follows.
- `unresolved` - the catalog cannot satisfy a stated requirement.

Validation and resolution then prove, per item:

- **Type:** skill
  - **Proof before the main request:** the SKILL.md exists under an allowed root
  - **Delivery:** `direct_read` with the exact path and a read-before-work
    instruction. Directory links do not prove the body was loaded into this
    request. No current adapter supplies enough proof to emit `loaded`.

- **Type:** plugin
  - **Proof before the main request:** the optional guide file exists
  - **Delivery:** optional `direct_read` guidance only. Required plugin IDs
    conservatively fall back because a catalog-plugin runtime entry point is
    not proven. This also limits required guide-only contributions; request
    such guidance through the existing discovery/read workflow. Nothing is
    installed or enabled from a selector result.

- **Type:** mcp
  - **Proof before the main request:** current configuration permits the
    server and exact tools from it occur in a session-bound host inventory
  - **Delivery:** `callable` references name only those observed tools

- **Type:** `tool:<server>/<name>`
  - **Proof before the main request:** the exact gateway tool name, server
    mapping, host name/namespace, schema and current availability agree
  - **Delivery:** `callable` with the host's executable reference, e.g.
    `tools["agent-enhancements"].ffmpeg_probe` in OpenCode Code Mode

- **Type:** capability
  - **Proof before the main request:** built-in descriptor
  - **Delivery:** `callable` with the documented usage line

Anything that cannot be proven is `unavailable`. One unavailable
**required** item sends the whole turn back to Mode 0 with a
`required_capability_unavailable` diagnosis; optional items are simply
dropped. Fictitious or ambiguous IDs are rejected the same way - the
selector cannot talk AgentEnhancements into loading something the
registry cannot resolve exactly (typed IDs never bind through the
name-surface alias that `registry.py show` used to allow).

The rendered package carries the local `registry_revision` digest so a
host can detect catalog changes between selection and dispatch.
The renderer keeps complete required IDs and references together. It drops
notes and optional items, then uses a compact required render. If that still
exceeds 400 tokens, the whole turn falls back with `package_budget_exceeded`;
there is no final text truncation. Twelve compact items can fit. Registry
changes during selection or rendering also discard the package.

### OpenCode 2 delivery boundary

The existing bridge obtains private evidence from supported `ctx.tool.list()`
and `ctx.mcp.list()` APIs, bound to the current session and configuration
revision. It starts no second gateway. Exact naming and cloud-tool gates reuse
the gateway implementation. A host inventory is not sent to the selector.

The prompt hook runs `UserPromptSubmit` once. A private runtime envelope
also prepares the legacy fallback without another lifecycle/memory effect;
existing native JSON and `--text` outputs are unchanged. The context hook
checks the snapshot and outgoing declaration before injecting the package.
Schema drift, missing declarations or changed snapshots use the prepared
fallback. Host reads have 750 ms bounds; MCP readiness uses a 1.5 s polling
window. The existing runtime subprocess timeout remains eight seconds.

Private inventories are capped at 64,000 characters and are omitted if they
would exceed the existing hook input limit. Large metadata cannot suppress a
normally valid Mode 0 prompt. Direct tools require matching JSON schemas.
Code Mode proof is currently limited to primitive object signatures without
unsupported constraints, as exercised by `ffmpeg_probe(path: string)`; complex
or hidden Code Mode declarations fall back. This is not certification of every
tool advertised by the gateway. See the supported
[OpenCode plugin APIs](https://opencode.ai/docs/build/plugins/server/).

### Fallbacks and deadline

The whole preflight phase shares one monotonic deadline: 6 seconds by
default for Mode 2 (`deadline_ms` overrides it) and 7.2 seconds for
Mode 3. Mode 2 allows at most two inference rounds; Mode 3 is
single-round; Modes 0 and 1 make no selector call. `AE_PREFLIGHT_DEADLINE_MS`
overrides every mode; for Mode 3 the hook uses
`min(max_deadline_ms / 1000, 7.2 s)`, while the detached provisioning
worker gets the full `max_deadline_ms` budget (30 s in production).
Mode 2 is bounded to 0.1-8.0 seconds and Mode 3 to 0.1-7.2 seconds,
leaving room for the Mode 0 render inside the hosts' 10 second hook
budget. The older `deadline_ms` field remains a deprecated Mode 3 alias.
Late results are discarded. Every failure path (missing or broken
preflight config, invalid settings, missing key, timeout, HTTP error,
refusal, invalid JSON, truncation, unprovable selection) renders the
legacy candidate
cards byte-identically and prints one bounded diagnosis line to
stderr. Stdout stays reserved for the context channel (OpenCode and
Hermes read it as the injection surface). Memory effects run exactly
once per prompt regardless of mode.

Mode 0 makes no selector request and does not resolve the Custom key. The
regression suite blocks sockets on the runtime path; ordinary host MCP startup
and the existing memory redactor retain their normal behavior.

### Cost notes

Preflight replaces the existing candidate slot; abstain leaves it empty.
Custom also consumes up to two selector inference rounds, each capped at
500 output tokens. The following scripted fixtures measure wiring and actual
host actions, not semantic relevance, inference quality or provider pricing.

### Verification

- `tests/test_adaptive_preflight.py` - regression tests covering: config
  contract, Mode 0 parity (byte-identical renders, single memory
  effect, zero egress), selection parsing, exact-ID resolution,
  package rendering inside the 400-token slot, and a full custom-mode
  end-to-end run against a local TLS fixture (structured output,
  lookup round, compatibility re-issue, no-retry, deadline, refusal,
  invalid JSON, required-vs-optional, OpenCode `--text` bridge).
- `tests/test_preflight_config_hardening.py` - fail-closed Mode 2/3
  settings, the loopback origin matrix and "no key to an invalid origin".
- `tests/test_mode3_*.py` (pytest) - the compact Mode 3 protocol,
  lifecycle worker, provisioning and security; `tests/run-tests.py` runs
  them after the unittest suite.
- Live check of the configured mode against the real host configuration:
  `python3 unified-integration/scripts/adaptive_preflight.py --status x y`
  and `adaptive_preflight.py claude-code "<prompt>" [--mode 0|1|2|3]`.
- Live model check: `AE_PREFLIGHT_LIVE=1` with a real checkout-local
  ui.api.json preflight mode 2 and key (mirrors `AE_MCP_NETWORK_TESTS`).
- `scripts/doctor.py` prints an advisory preflight summary (requested
  and effective mode, diagnosis code, key presence - never the key).

The original Code Mode pilot used OpenCode v2.3.2, one AE gateway per
standalone host, an
HTTPS selector fixture (`fixture-selector`) and a separate local main-model
fixture (`ae-fixture/fixture`, OpenAI-compatible streaming). The first main
request contains the unchanged decoded user prompt, the selected package and
the exact Code Mode declaration. The host reads the selected SKILL.md before
calling the gateway; its 32×32 synthetic video result returns to the main
endpoint. Fixture database triggers count task INSERT/UPDATE operations,
including replacements, and establish one task write per prompt.

Columns: requested/effective mode; selector/main-agent requests; main-agent
catalog searches; detail reads; prompt-slot / AE cold-start tokens.

Mode `2` in the table below is the custom HTTPS selector (the same mode
number is current). These are archived single-sample measurements from the
original pilot.

| Mode | Scenario | Sel/main req | Searches | Reads | Slot/cold tokens |
| --- | --- | ---: | ---: | ---: | ---: |
| 0 / 0 | Paired baseline | 0 / 4 | 1 | 1 | 269 / 3,943 |
| 2 / 2 | Same prompt and profile | 1 / 3 | 0 | 1 | 186 / 3,483 |
| 2 / 2 | Abstain | 1 / 1 | 0 | 0 | 0 / 3,296 |
| 2 / 2 | Cross-domain focused lookup | 2 / 4 | 0 | 2 | 256 / 3,552 |
| 2 / 0 | Toolset changed after selection | 1 / 4 | 1 | 1 | 269 / 3,971 |
| 2 / 0 | Nonexistent required tool | 1 / 4 | 1 | 1 | 269 / 3,945 |
| 2 / 2 | Optional plugin guide | 1 / 4 | 0 | 2 | 238 / 3,534 |

Each row has one sample. Paired time from CLI launch to the first main request
was 5.222 s (Mode 0) and 6.875 s (Mode 2), including host startup. No p50/p95 is
inferred from those single samples. Token figures use the existing documented
chars/4 counter; raw provider usage and costs are unavailable. Per-request input
and output proxies are retained separately. The cold ledger includes duplicate
bootstrap pointers, all native skill descriptions conservatively, AE Code Mode
declarations plus the shared execute schema, observer/memory, prompt slot and
actual additional catalog results. Task detail bodies arrive after selection.

The lookup case verifies that `skill:postgresql-optimization` is absent from
the first eight candidates, finds it through the same registry's focused page,
and delivers only the selected capabilities to the main agent. The guide case
reads OpenMontage's integration file; it does not prove an OpenMontage runtime.
`ctx.plugin.list()` and actual prompt/context effects prove the existing AE
OpenCode bridge entry point is active. Catalog-plugin runtime readiness is
explicitly not certified.

Run with the checkout venv, a private temporary output directory, OpenCode 2
and ffmpeg. The release report covers both delivery profiles and independent
token measurements. [Release evidence](audit/ENTERPRISE_RELEASE_2026-11-23.md)

```bash
AE_PYTHON=".agentenhancements/runtime/venv/bin/python"
AE_SMOKE_OUTPUT="$(mktemp -d)"
"$AE_PYTHON" unified-integration/tests/smoke-adaptive-preflight.py \
  --output "$AE_SMOKE_OUTPUT/direct" --mode 2 --tool-mode direct
"$AE_PYTHON" unified-integration/tests/smoke-adaptive-preflight.py \
  --output "$AE_SMOKE_OUTPUT/code" --mode 0 --tool-mode code
# Additional independent cases: --scenario abstain|lookup|stale|unavailable|guide
```

Synthetic main/selector bodies are redacted and saved privately without auth
headers. Host metadata identifies the session and active bridge. The 50-case
discovery benchmark passes with a maximum 304-token hook slot and unchanged
sources during measurement; its lexical ranking quality is not a selector
quality evaluation.

### What is deliberately not claimed

- Only the demonstrated OpenCode version/path and simple exact tool declaration
  have actual first-request proof. Other hosts need their own supported session
  inventory and delivery checks; MCP-only installation remains ordinary MCP.
- Plugin delivery is guidance. Reading an integration guide is not
  activating a plugin runtime; the package says so explicitly.
- Selector relevance, abstain precision and native Auto authentication remain
  unmeasured. No real model comparison or user-credential inference was run.
