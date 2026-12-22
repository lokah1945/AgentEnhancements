---
title: Adaptive Preflight Capability Selection
version: 2.0
last_updated: 2026-12-22
audience: users, maintainers
---

## Adaptive Preflight Capability Selection

Implementation of the 2026-11-19 architecture review
("Audit Arsitektur Pemilihan Capability"). The runtime hook can delegate
capability selection to an isolated selector before the main agent's first
inference, instead of only listing heuristic candidates.

### Concept

- **Mode 0 is the original baseline**: the registry's candidate cards loader
  (`runtime.skill_context`, the `fallback` argument of `preflight_context`).
  It is byte-identical to the pre-preflight behavior, reads no credentials,
  imports no SDK and opens no socket.
- **Modes 1, 2 and 3 run ONE identical pipeline.** The only difference is
  which model makes the selection function call (tool call):
  - **Mode 1** - the host agent's own native model (Claude Code, Codex,
    OpenCode, Hermes, ...). AE makes no model call; the host model calls the
    MCP tool `ae_select_capabilities`.
  - **Mode 2** - a custom HTTPS endpoint (OpenAI-compatible, e.g.
    OpenRouter, or Anthropic-compatible).
  - **Mode 3** - a local model via Ollama (loopback only).
- **Any failure falls back to Mode 0**, the effective mode is reported, and
  the hook never raises.

`VALID_MODES` is `(0, 1, 2, 3)`: four implemented modes.

### The shared pipeline

`adaptive_preflight.run_selection_pipeline` (Modes 1-3):

1. **Intent.** `api_config.redact` (plus removal of the Mode 2 key string)
   and the same `MAX_INTENT_CHARS` (2000) bound for every mode.
2. **Candidate set C.** `registry.paged_search` (up to 3x `CANDIDATE_LIMIT`
   cards, in bounded pages), host-scoped through
   `registry.set_current_host(agent)`, filtered to what is deliverable in
   this host session and cut to `CANDIDATE_LIMIT = 8`. A card stays only if the
   resolution `build_package` uses (`_resolve_entry`, required, with the hook's
   host tools) proves it with cheap local checks (no network): skills need a
   readable SKILL.md, MCP servers need observed host tools, built-in
   capabilities are always deliverable, and plugin ids never are (no runtime
   entry point is proven), so the selector cannot pick something that would
   force a Mode 0 fallback. `deliver_selection` re-checks at delivery time. C is
   persisted atomically (0600 file
   in a 0700 directory) under
   `<state root>/preflight/candidate-sets/<token>.json`, together with the
   host tools observed in the hook event (the delivery proof) and the
   registry revision. The token is an opaque `cs-<24 hex>` sha256 prefix over
   (agent, intent, ids, minute bucket); the intent itself is not stored.
   Entries expire after 2 h; expired entries are pruned and the count is
   capped at 256 on every write. This happens for every mode.
3. **Selection function**, one definition for all modes:

   <!-- markdownlint-disable MD013 -->

   ```json
   {"name": "select_capabilities",
    "description": "Choose the AgentEnhancements capabilities this task needs from the candidate list, or abstain when ordinary tools are enough.",
    "parameters": {"type": "object", "additionalProperties": false,
      "required": ["decision"],
      "properties": {
        "decision": {"type": "string", "enum": ["selected", "abstain"]},
        "ids": {"type": "array", "uniqueItems": true, "maxItems": 3,
                "items": {"type": "string", "enum": ["<the ids of C>"]}},
        "reason": {"type": "string", "maxLength": 120}}}}
   ```

   <!-- markdownlint-enable MD013 -->

   The arguments are deliberately flat so sub-1B local models can fill them.
   One shared system instruction (`SELECTOR_SYSTEM`) is sent to every
   backend; Mode 1's directive repeats the same rules in host-directed words.
4. **Selector backend**, one small class each with the same interface
   `select(intent, candidates, tool_def, deadline) -> arguments`:
   `OpenAICompatibleSelector`, `AnthropicCompatibleSelector` (Mode 2) and
   `OllamaSelector` (Mode 3). In Mode 1 the host model makes the call.
5. **Validation.** One parser (`parse_selection`) for all modes: decision
   enum; ids unique strings, each in C, at most `MAX_SELECTED = 3`; reason
   at most 120 characters; no unknown fields. Anything else is a
   `PreflightError` and a Mode 0 fallback.
6. **Resolution, delivery proof and render.** `build_package` and
   `render_package` (400-token budget, registry-revision re-check). Every
   selected id is required: one undeliverable id means Mode 0, never silent
   partial output.
7. **Result.** Modes 2 and 3 inject the package; `abstain` injects nothing.
   Mode 1 injects the cards plus a directive with effective mode 1, and the
   package is the result of the `ae_select_capabilities` tool call.

Per-mode deadlines are backend latency parameters, not pipeline differences:
Mode 1 2 s (no model call), Mode 2 6 s, Mode 3 15 s.

### Mode 1: the host model makes the call

The hook renders the candidate set as cards (`- <typed id>: <summary>`, the
same text the Mode 2/3 backends receive) and a short directive:

```text
AgentEnhancements preflight (mode 1): candidate capabilities (registry rev ...):
- skill:postgresql: ...
Select: call MCP tool ae_select_capabilities once with candidate_set="cs-..." and
decision "selected" with ids (at most 3, ...) ... or decision "abstain" ...
```

`adaptive_preflight.host_selection(arguments, *, agent="")` is the tool
body (wired into the MCP gateway; `host_selection_tool_definition()` is its
MCP definition: the shared schema plus a required `candidate_set` string,
ids as plain strings with membership in C enforced at validation). It
never raises, does no network I/O and returns
`{"ok": bool, "context": str, "error": str}`:

- unknown, malformed or expired token: `ok=false` with an error telling the
  host model to continue with the cards it already has;
- invalid selection (including ids outside C): `ok=false`;
- `abstain`: `ok=true`, empty context;
- success: `ok=true` and the same package Modes 2 and 3 would inject.

`agent` is only an annotation (the gateway passes the MCP client's raw
name); the host used for filtering and delivery proof is the one stored with
the candidate set by the hook.

### Implementation of each mode

- **Mode 0** - disabled (default). The legacy loader only.
- **Mode 1** - native (host agent model). No extra config. No egress.
- **Mode 2** - custom endpoint from `preflight_mode2` (endpoint, sdk, model,
  api_key_ref), validated when loaded.
- **Mode 3** - local Ollama from `preflight_mode3` (default model
  `qwen3:0.6b`), endpoint `http://127.0.0.1:11434` (loopback only).
  A detached lifecycle worker starts the service and pulls the model in the
  background (installing Ollama requires `auto_install: true`); the prompt
  path never blocks on it. No API key.

The selector never executes anything and never sees history, tool payloads,
memory, observations or credentials. Its input is the bounded, redacted task
intent and the eight candidate cards.

The main agent keeps every decision and every permission: preflight only
prepares guidance and names; execution stays with the host.

### Configuration

The `preflight` section of the private, ignored `<checkout>/ui.api.json`
(the single AE configuration file, see [configuration](CONFIGURATION.md)):

**Recommended layout:** the `preflight` section holds only `mode`;
mode-specific settings live in `preflight_mode2` and `preflight_mode3`.

```json
"preflight": {"mode": 0}
```

```json
"preflight": {"mode": 1}
```

```json
"preflight": {"mode": 2},
"preflight_mode2": {
  "endpoint": "https://openrouter.ai/api/v1",
  "sdk": "openai",
  "model": "openai/gpt-4o-mini",
  "api_key_ref": "PREFLIGHT_API_KEY",
  "deadline_ms": 6000
}
```

```json
"preflight": {"mode": 3},
"preflight_mode3": {
  "provider": "ollama",
  "endpoint": "http://127.0.0.1:11434",
  "model": "qwen3:0.6b",
  "device": "cpu",
  "context_length": 2048,
  "max_output_tokens": 128,
  "max_deadline_ms": 30000,
  "keep_alive": -1,
  "think": false,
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
  (100-8000). A model that cannot answer a forced function call in time
  falls back to Mode 0 (`timeout` or `empty_response`).

#### Mode 3 field reference (`preflight_mode3`)

- **`provider`** (default `ollama`): must be `ollama`.
- **`endpoint`** (default `http://127.0.0.1:11434`): loopback only.
- **`model`** (default `qwen3:0.6b`): Ollama model name.
- **`device`** (default `cpu`): `cpu`, `gpu` or `auto`.
- **`context_length`** (default 1024): 256-32768. The request uses at least
  2048 (`MODE3_MIN_CONTEXT_LENGTH`): the shared prompt (system, tool schema,
  intent, 8 candidates) measures 600-800 tokens and would be truncated
  otherwise.
- **`max_output_tokens`** (default 128): 128-8192. A `select_capabilities`
  call with three ids needs about 60-90 tokens, so the old 24-32 token cap
  cannot work; smaller configured values (including the legacy 24 and 32)
  are lifted to 128 at runtime instead of breaking selection.
- **`think`** (default false): the Ollama `think` flag sent with the call.
- **`max_deadline_ms`** (default 30000): ceiling for the whole operation;
  the hook uses at most 15 s and the provisioning worker gets the full
  budget.
- **`keep_alive`** (default -1): Ollama `keep_alive` (-1 pins the runner).
- **`idle_threshold`** (default 15): idle minutes before hibernate,
  1-1440.
- **`auto_install`** (default false): allow the worker to install Ollama.

#### Mode 3 runtime (local Ollama)

- Ollama `/api/chat` with `tools=[{type: function, function: <the shared
  definition>}]` (function calling, no `format`). The arguments are read from
  `message.tool_calls[0].function.arguments`. For models that ignore tools, a
  JSON object in the message content is accepted only if it passes the same
  validator.
- Loopback only, no redirects, no proxy for loopback targets, size caps.
- `num_ctx` is at least 2048, `num_predict` at least 128, `keep_alive: -1`
  pins the runner.
- Readiness uses `/api/tags` only (0.5 s timeout). A missing service or
  model starts one daemon provisioning thread and returns immediately; the
  prompt falls back to Mode 0 while service start/pull (and install only with
  `auto_install: true`) continues in the background. The deadline starts
  after readiness, so provisioning cannot consume the selector's budget.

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
  `model` and an `api_key_ref` naming an `api_keys` reference. Any invalid
  field runs Mode 0 with `mode2_settings_invalid:<field>`, so a key is never
  sent to an unvalidated origin. On other modes these fields are stored but
  ignored, so switching modes never loses the custom setup.
- Mode 3 accepts only `provider: "ollama"` and a loopback `endpoint`
  (`127.0.0.1`, `localhost`, `::1`); anything else runs Mode 0 with
  `mode3_settings_invalid:<field>`. `device` values other than
  `cpu`/`gpu`/`auto` become `cpu`; non-integer numbers use the default and
  integers are clamped to the documented range.
- Mode 1 needs no endpoint, SDK, model or key.
- Each selector invocation uses one validated snapshot for its endpoint,
  key and prompt redaction. Save configuration with an atomic replacement
  to apply edits to subsequent prompts.
- A legacy `.agentenhancements/config/model.json` is no longer read;
  `api_config.py migrate` imports it once (see below).

#### Protocol details (Mode 2)

- `sdk: "openai"` - Chat Completions at `<endpoint>/chat/completions` with
  `tools=[{type: function, function: ...}]` and a forced `tool_choice` for
  `select_capabilities`; the arguments come from
  `choices[0].message.tool_calls[0].function.arguments`. If the endpoint
  answers HTTP 400 (for example it rejects a forced `tool_choice`), exactly
  one immediate re-issue is made without `tool_choice`. That is a
  protocol-compatibility fallback, not an automatic retry: HTTP 429/5xx,
  timeouts, refusals and invalid arguments fall back to Mode 0 for the turn
  with no second request.
- `sdk: "anthropic"` - Messages API at `<endpoint>/v1/messages` (base URL
  without `/v1`) with `tools` and `tool_choice {type: "tool", name}`; the
  arguments are the `tool_use` block's `input`.
- For endpoints or models that ignore tools, a JSON object in the message
  content is accepted only if it passes the same validator.
- HTTPS only, redirects are refused, responses are capped at 1 MiB,
  `temperature` is 0 and output is capped at 500 tokens.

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

#### Retired host-native payload (historical)

An earlier AE release exposed a separate host-native selection payload
(`ae_native_selection`). It is ignored. Mode 1 is now the host model calling
`ae_select_capabilities`; selector IDs resolve only by their exact typed
registry ID.

### Output contract

The selector's one function call is `select_capabilities`:

- `selected` - 1 to 3 ids from the candidate set C.
- `abstain` - ordinary tools are enough; nothing is injected.

The former `lookup` and `unresolved` decisions, the second inference round
and the per-id `required`/`reason` items no longer exist: every selected id is
required and must be deliverable.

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

Anything that cannot be proven is `unavailable`. Because every selected id is
required, one unavailable id sends the whole turn back to Mode 0 with a
`required_capability_unavailable` diagnosis. Ids outside C are rejected by the
validator (`selection_invalid:id_not_in_candidates`), and ids resolve only by
their exact typed registry ID (typed IDs never bind through the name-surface
alias that `registry.py show` allows).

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

The whole preflight phase shares one monotonic deadline: 2 seconds for
Mode 1 (no model call), 6 seconds for Mode 2 (`deadline_ms` overrides it) and
15 seconds for Mode 3 (`min(max_deadline_ms / 1000, 15.0 s)`; the detached
provisioning worker gets the full budget, 30 s in production).
`AE_PREFLIGHT_DEADLINE_MS` overrides every mode (bounded 0.1-8.0 s, Mode 3
0.1-15 s). The older `deadline_ms` field remains a deprecated Mode 3 alias.
Late results are discarded. Every failure path (missing or broken preflight
config, invalid settings, missing key, timeout, HTTP error, refusal, invalid
arguments, id outside C, unprovable selection, unwritable candidate store)
renders the legacy candidate cards byte-identically, reports effective
Mode 0 with the diagnosis code and prints one bounded diagnosis line to
stderr. Stdout stays reserved for the context channel (OpenCode and Hermes
read it as the injection surface). Memory effects run exactly once per prompt
regardless of mode.

Mode 0 makes no selector request and does not resolve the Custom key. The
regression suite blocks sockets on the runtime path.

`status_report()` (and `adaptive_preflight.py --status x y`) reports the
requested and effective mode, the backend (`host-native`,
`openai-compatible`, `anthropic-compatible`, `ollama`), readiness and the
shared pipeline parameters (function name, host tool, candidate limit,
max selected, intent bound, candidate-set TTL, deadline).

### Live Ollama measurements (2026-12-22)

Mode 3 backend (`OllamaSelector`, `think: false`, `num_ctx` 2048, 128 output
tokens). Valid = the arguments pass `parse_selection` (every id in C).
Measured on 2026-12-22 on a CPU-only host.

Idle host, the real 15 s hook deadline, 8 prompts (video probe, pytest for
FastAPI, grant budget narrative, "reply with 4", slow PostgreSQL join,
PowerPoint deck, Next.js hydration bug, Dockerfile security audit):

<!-- markdownlint-disable MD013 -->
| Model | Valid | Median / max latency (s) | Failure mode |
| --- | ---: | ---: | --- |
| `qwen3:0.6b` (default) | 5/8 | 10.3 / 15.0 | one id outside C, two deadline expiries (each falls back to Mode 0) |

Without a deadline (4 prompts each, same host):

<!-- markdownlint-disable MD013 -->
| Model | Valid | Latency (s) | Failure mode |
| --- | ---: | ---: | --- |
| `hf.co/ajvikram/toolcall-2b-gguf:Q4_K_M` | 3/3 with candidates | 34-62 | always valid, but far beyond the 15 s hook deadline |
| `functiongemma:270m` | 0/4 | 29-47 | arguments without a valid `decision` |
| `lfm2.5-thinking:1.2b` | 0/4 | 31-50 | reasoning consumes the output budget |

Small local models often print the call as text instead of a structured tool
call. Three exact shapes are mapped to the same arguments and then pass the
same validator: `selected, <id>, <id>` / `selected <id>, <id>` / `abstain`,
and a `{"name": "select_capabilities", "arguments": {...}}` envelope
(optionally wrapped in `<tools>`). Anything else is rejected.

A three-id call measured 62-90 output tokens, which is why the minimum is 128.
The prompt is 600-800 tokens (`prompt_eval_count`), which is why the request
uses at least 2048 context tokens. On CPU-only hosts expect some Mode 3 turns
to fall back to Mode 0; prefer Mode 1 or Mode 2 where the local model cannot
answer within 15 s, or run Ollama on a GPU (`device: gpu`).

### Cost notes

Preflight replaces the existing candidate slot; abstain leaves it empty.
Modes 2 and 3 make one model call per prompt (Mode 2 capped at 500 output
tokens, Mode 3 at the configured 128+). Mode 1 makes none; the host model's
own `ae_select_capabilities` call costs one tool round trip.

### Verification

- `tests/test_adaptive_preflight.py` - config contract, Mode 0 parity
  (byte-identical renders, single memory effect, zero egress), the selection
  validator, exact-ID resolution, package rendering inside the 400-token slot
  and a full Mode 2 end-to-end run against a local TLS fixture (forced
  function call, compatibility re-issue, no-retry, deadline, refusal,
  invalid arguments, ids outside C, OpenCode `--text` bridge).
- `tests/test_pipeline_identity.py` - the identity of the pipeline across
  modes (same intent, candidate set, tool definition, validator and render),
  the Mode 1 `host_selection` round trip, token expiry/unknown cases,
  candidate-set persistence and the Ollama function-calling backend.
- `tests/test_preflight_config_hardening.py` - fail-closed Mode 2/3 settings,
  the loopback origin matrix and "no key to an invalid origin".
- `tests/test_mode3_*.py` (pytest) - the Mode 3 backend, lifecycle worker,
  provisioning and security; `tests/run-tests.py` runs them after the
  unittest suite.
- Live check of the configured mode against the real host configuration:
  `python3 unified-integration/scripts/adaptive_preflight.py --status x y`
  and `adaptive_preflight.py claude-code "<prompt>" [--mode 0|1|2|3]`.
- Live model check: `AE_PREFLIGHT_LIVE=1` with a real checkout-local
  ui.api.json preflight mode 2 and key.
- `scripts/doctor.py` prints an advisory preflight summary (requested
  and effective mode, diagnosis code, key presence - never the key).

The original OpenCode Code Mode pilot (OpenCode v2.3.2, HTTPS selector
fixture, one AE gateway) proved the delivery path: the first main request
contains the unchanged user prompt, the selected package and the exact Code
Mode declaration, and fixture database triggers establish one task write per
prompt. Its single-sample token table described the former two-round Mode 2
protocol and is archived in the release evidence, not reproduced here:
[Release evidence](audit/ENTERPRISE_RELEASE_2026-11-23.md). The smoke script
still runs the same scenarios against the unified pipeline:

```bash
AE_PYTHON=".agentenhancements/runtime/venv/bin/python"
AE_SMOKE_OUTPUT="$(mktemp -d)"
"$AE_PYTHON" unified-integration/tests/smoke-adaptive-preflight.py \
  --output "$AE_SMOKE_OUTPUT/direct" --mode 2 --tool-mode direct
"$AE_PYTHON" unified-integration/tests/smoke-adaptive-preflight.py \
  --output "$AE_SMOKE_OUTPUT/code" --mode 0 --tool-mode code
```

### What is deliberately not claimed

- Only the demonstrated OpenCode version/path and simple exact tool declaration
  have actual first-request proof. Other hosts need their own supported session
  inventory and delivery checks; MCP-only installation remains ordinary MCP.
- Plugin delivery is guidance. Reading an integration guide is not
  activating a plugin runtime; the package says so explicitly.
- Selector relevance, abstain precision and native Auto authentication remain
  unmeasured. No real model comparison or user-credential inference was run.
<!-- markdownlint-enable MD013 -->
<!-- markdownlint-enable MD013 -->
