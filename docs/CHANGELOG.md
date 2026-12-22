---
title: Changelog
version: 1.10
last_updated: 2026-12-22
audience: all
---

## Changelog

## 2026-12-22 - Dependency audit gate for unfixed advisories

- `pip_audit_gate.py` runs pip-audit on both Python locks and fails on any
  advisory not listed in `unified-integration/accepted-advisories.json`. A
  listed advisory passes only while upstream has no fixed release; the gate
  fails again once a fix ships or the advisory disappears.
- Accepted: Pillow 13.0.0 GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940, ImageMath
  integer overflow, no fixed release). No project code imports `ImageMath`;
  `test_dependency_audit_gate` enforces that. Pillow 12.x is not an option:
  it carries advisories fixed in 13.0.0.
- `headroom/e2e/wrap/tools` overrides parse5 to 8.1.1 (GHSA for < 8.1.1).
  The remaining tar, glob, minimatch and promzard alerts there are copies
  bundled inside npm 12.2.3, which OpenClaw runs for plugin installs; no npm
  release ships patched copies yet.

## 2026-12-22 - Runtime audit: OpenCode Code Mode, agent-browser, health

Fixes for failures seen in real OpenCode and Claude Code sessions:

- OpenCode: models called the direct gateway tools from `execute` code
  (`Unknown tool 'agent_enhancements_task_router_dispatch'`). The plugin now
  names the boundary in every request that offers `execute` beside direct
  `agent-enhancements_*` tools; the native smoke asserts it on OpenCode.
- The gateway lists `ae_select_capabilities` only while the effective
  preflight mode is 1 (it cost about 240 schema tokens per cold start in
  Modes 0, 2 and 3 and pushed the tool budget past 1,800).
- External MCP calls wait `timeout_seconds` (default 90 s); agent-browser
  gets 31 min so its own watchdog (120 s default) answers first instead of
  a generic gateway timeout while the browser was still working.
- agent-browser: `npm run install-browsers` installs the Chromium build the
  locked Playwright needs into the gateway's browser directory; a missing
  build names that command; `doctor.py` reports lockfile drift (the
  Dependabot bump to Playwright 1.66.1 needed Chromium 1260). `get_text`
  takes an optional `selector`/`xpath` (it ignored a selector and returned
  the whole page), and selector/`waitUntil` schemas explain CSS-only
  selectors and `networkIdle`.
- A rejected `ui.api.json` is no longer silent: `ae_health` adds an
  `ae_config` entry and `doctor.py` prints the secret-free reason.
- Smokes updated to current hosts: OpenCode 2.4 partial Code Mode catalog,
  abstain with a non-empty candidate set, version 2 credential arrays,
  Claude Code tool deferral and catalog snapshots.

## 2026-12-22 - Adaptive preflight: Modes 1-3 are one pipeline

- Mode 0 is unchanged (the baseline cards loader). Modes 1, 2 and 3 now run
  ONE pipeline (`run_selection_pipeline`) and differ only in which model
  makes the `select_capabilities` function call: the host model through the
  MCP tool `ae_select_capabilities` (Mode 1), a custom HTTPS endpoint
  (Mode 2) or a local Ollama model (Mode 3).
- Shared steps: the same redaction and 2000-character intent bound, the same
  8-card candidate set from `registry.paged_search` (host-scoped, persisted
  atomically with 0600/0700 permissions under
  `<state>/preflight/candidate-sets/`, 2 h TTL, pruned and capped at 256),
  one function definition and schema (`decision`, at most 3 `ids` from the
  candidate set, `reason` <= 120), one validator, and the existing
  `build_package`/`render_package`. Every selected id is required: an
  undeliverable id means Mode 0.
- New public API in `adaptive_preflight.py`: `HOST_SELECTION_TOOL`,
  `host_selection_tool_definition()` and `host_selection()` for Mode 1.
  Mode 1 previously re-rendered the Mode 0 cards and made no selection.
- Mode 2 uses a forced function call (`tools` + `tool_choice`, or Anthropic
  `tool_use`); Mode 3 uses Ollama `/api/chat` function calling. A JSON object
  in the message content is accepted only if it passes the same validator.
- The candidate set contains only cards deliverable in this host session
  (same `_resolve_entry` check as delivery, host tools included; up to 3x the
  limit is fetched so C still fills to 8), so a selector can no longer pick a
  plugin or unproven MCP id that would force a Mode 0 fallback.
- Removed: the `lookup`/`unresolved` decisions, the second inference round
  (`MAX_INFERENCE_ROUNDS`), `run_custom_selection`, `run_local_selection`,
  `run_native_selection`, the compact Mode 3 schema and parser, the six
  candidate cap, the duplicate `Selection*` dataclasses.
- Mode 3: `max_output_tokens` default and minimum are now 128 (a tool call
  with three ids needs about 60-90 tokens; the old 24-32 token cap cannot
  work, and lower configured values are lifted at runtime); the request uses
  at least 2048 context tokens; `think` is a config field; default model is
  `qwen3:0.6b` (fits the 15 s hook deadline on CPU; compact text answers
  are mapped to the same arguments and validated). Every host hook timeout
  is 20 s so a Mode 3 turn can still fall back to Mode 0.
- `status_report()` now reports the backend, readiness and the shared
  pipeline parameters.

## 2026-12-22 - Committed files are the single source of truth for setup

- `setup.sh` no longer embeds heredoc copies of committed files
  (`scripts/{memory,compress,load-skills}.py`, `launch-agent.sh`,
  `memory/{config.yaml,init-memory.sh}`, `compression/*`, `skills/README.md`,
  `prompts/universal-system-prompt.txt`). It verifies they exist, applies
  `chmod +x` where needed and fails clearly when one is missing. A fix to a
  committed file can no longer be reverted by a setup run.
- The nine per-agent memory hooks are rendered from one committed template
  pair, `memory/hooks/memory-hook.{py,sh}.template`, atomically (temp file in
  the same directory, then `mv`) and only when content differs; a second setup
  run changes no tracked file.
- `delete` of a missing key now exits `1` with `Not found: <key>` on stderr in
  both `memory.py` and the per-agent hooks (previously `memory.py` exited `0`
  and the hooks printed to stdout). No in-repo caller used `delete`.
- `tests/test_sync.py` now asserts no embedded copies, hook == template render
  and a two-run idempotent generation step.

## 2026-12-21 — Adaptive preflight Modes 0-3 production hardening

Verified live on this host: Mode 0 and Mode 1 render the discovery cards,
Mode 2 selects through OpenRouter (`openai/gpt-4o-mini`, ~4-5 s) and Mode 3
selects through local Ollama (`functiongemma:270m`, ~2-4 s warm); `doctor`
passes 7/7 native targets.

- Security: Mode 2 settings are validated when loaded again (HTTPS origin
  without credentials or fragment, SDK, model, key reference); an invalid
  origin now runs Mode 0 instead of receiving the bearer key over plain
  HTTP. Mode 3 accepts only `provider: ollama` and a loopback endpoint; one
  canonical loopback validator (port range, no query, IPv4-mapped loopback)
  replaces three drifted copies. Production code no longer branches on
  `unittest.mock`.
- Mode 1 renders the Mode 0 candidate cards for the host model instead of an
  empty context. Mode 2 defaults to a 6 s deadline (2 s never fit a remote
  schema-bound selector). Mode 3 is single-round and schema-bound again
  (enum of the six candidates plus `none`, `num_predict` <= 24); the prompt
  path never blocks on install/start/pull, and a config change no longer
  spawns a worker that immediately exits.
- `adaptive_preflight.py --status` reports live Ollama readiness and the
  lifecycle worker; `--mode 0|1|2|3` overrides the mode for one run;
  `doctor` shows readiness.
- Tests: the six Mode 3 pytest suites (previously never run, 10 failing) run
  from `tests/run-tests.py` with a hash-locked `requirements-dev.txt`;
  `conftest.py` keeps them hermetic. The suite no longer reads a developer's
  private `ui.api.json`. New `test_preflight_config_hardening.py` replaces 54
  one-off root probe scripts.
- Hygiene: root audit reports and the unrelated `wrappers-go` patches moved
  to `docs/audit/archive/2026-12/`; generated host config snapshots and the
  dead `ollama_provider.py` removed; `neo4j-mcp` uses `NEO4J_USERNAME` /
  `NEO4J_DATABASE` consistently; markdownlint is clean.

## 2026-11-23 — End-to-end audit, branch consolidation and enterprise gates

Consolidates every branch into `master`: `fix/enterprise-release-gates` and
its duplicate `fix/production-certification` were fast-forwarded (nine
credential-boundary, config-migration, discovery and OpenCode fixes plus the
[enterprise release record](audit/ENTERPRISE_RELEASE_2026-11-23.md)).
`origin/Windows` is superseded: it forked at PR #12 and its useful parts were
ported by hand (relative root update scripts, gating dependency scanning,
private smoke-test logs, honest host list in the universal prompt); the rest
(stray `C/` trees, `*_v2` modules, the `setup.sh` rewrite) regressed master.
Its history is kept by a no-content merge and the `archive/windows-2026-11`
tag. A 69-finding audit (59 confirmed after adversarial verification) was
fixed; each code fix carries a regression test (486 → 613 tests).

- Security: Mode 2 preflight enforces one wall-clock deadline covering DNS,
  TLS and slow headers; OpenAI-compatible base URLs must be HTTPS (loopback
  HTTP allowed) before a bearer key is sent; memory recall redacts before
  truncating; preflight `tool:` IDs bind only to exact `mcp:` entries.
- Data safety: task-observer rollback picks only the exact skill's backup;
  `merge_agents_md` leaves files with unbalanced markers untouched and keeps
  symlinked instruction files; native config writes keep dotfile symlinks;
  Hermes `config.yaml` comments are preserved; `link-skills.sh --migrate`
  quotes stale link paths.
- Installer: an OpenCode 1.x CLI on PATH skips only OpenCode instead of
  aborting setup; multi-host installs continue past one failing host;
  macOS `sed -i` and Python >= 3.11 are checked explicitly.
- Discovery: `registry.py show --json` always emits valid JSON; bare-prefix
  and typed lookups are exact; `--limit` and `AE_MAX_SKILL_CARDS` reject
  malformed values; compress.py accepts non-UTF-8 input and preserves
  output bytes; catalog-validate checks manifest coverage.
- MCP servers: google-news honours non-English editions and returns errors
  instead of raising on transport failures; graphrag corpus IDs no longer
  collide; task-router reaps children and workspaces; ffmpeg thumbnail/concat
  report missing output; video timeline rejects NaN/Infinity and null text
  positions; vision detects the real image type; macOS `/tmp` media roots
  resolve; the smoke test runs in an isolated state directory.
- CI/ops: new gating `dependency-audit.yml` (pip-audit, npm audit, cargo
  audit) and Dependabot for actions and lock files; timeouts on every job;
  the commit-message check also covers pull requests; `cadence.sh` uses the
  checkout-local observer workspace and builds the registry before the map.
- Docs: corrected server counts, storage paths, Mode 1 support, launcher
  opt-in, hook lists and requirements; historical reports that claimed
  readiness now point to the current release record
  ([audit index](audit/README.md)).

A final assurance pass (diff review of the above plus a second audit of
untouched areas, 35 findings confirmed by a 3-vote adversarial panel) added:

- agent_browser: the in-house browser MCP server is repaired — valid
  JSON-RPC 2.0 framing over buffered stdio, logs on stderr, every advertised
  tool wired, one session manager, no navigation/router leaks; secure
  defaults (web security, site isolation and TLS checks stay on unless
  `AGENT_BROWSER_INSECURE` is set; HTTP binds 127.0.0.1 with Origin check,
  body limit and optional bearer token); Node >= 20; 63 offline tests.
- Gateway: a cancelled bundled call keeps its module lock until the worker
  ends; external timeouts are reported as timeouts; `ae_health` probes run
  concurrently under one deadline.
- Memory and hooks share one TTL rule (CLI accepts 1-36500 days, bounded
  list limit, no tracebacks); skill frontmatter closes only on a bare `---`
  line; `launch-agent.sh` refuses to start without the isolated state.
- ffmpeg-mcp renders into private staging so a failed run never deletes an
  existing output, and a directory `out` is a structured error;
  `native-integration.py --agent all` explains skipped hosts; Hermes and
  OpenCode session caches evict least-recently-used entries; dispatch.sh
  matches whole words; mcp-test.sh survives a malformed host config;
  gen_agency_catalog.py refreshes existing entries.
- Supply chain: cargo-audit 0.23.0 reads the current RustSec database;
  semver-compatible lock updates (url 2.5.9, form_urlencoded 1.2.3,
  cookie 0.18.3) clear RUSTSEC-2026-0592 and RUSTSEC-2026-0594.
- Governance: SECURITY.md, CODEOWNERS, pull request and issue templates,
  `.editorconfig`.
- Coverage now meets CONTRACT §6.2: runtime lifecycle, skills loader and
  memory 100%, compression 87.5% (777 tests).

## 2026-11-22 — Final production readiness audit remediation

Branch `fix/final-audit-remediation`. Every fix carries a regression test
that fails on `fc893cf4`.

- video-mcp (P0/P1): overlay text can no longer escape into the ffmpeg
  filtergraph (file truncation, SSRF); clip and output paths follow the
  media allowed roots. vision-mcp reads only images inside those roots.
- Hermes (P0/P1): AE session notes are isolated per profile and per
  messaging sender; the real-CLI smoke no longer writes the checkout's
  host selection; a same-name user plugin is never enabled by setup.
- Redaction: no false positives inside words (`task-…`, `risk-…`); common
  provider token formats, JWTs, PEM keys and URI passwords are redacted
  before memory and the Mode 2 selector.
- OpenCode: absolute registry command in the injected L0 map; Stop runs
  once per final answer; no inert command hooks in `opencode.json`.
- Preflight/config: selector IDs resolve only by exact typed ID; legacy
  preflight files are imported once; Mode 1 is reported as falling back.
- Codex: re-running setup keeps hook positions, so trusted hooks stay
  trusted. doctor checks AE lifecycle wiring on every host.
- Registry: honest plugin readiness ("guide only"), readiness reason on
  cards, offensive risk label, absolute `show` paths, no run command for
  unverified roadmap packages, L0 text matches MCP hiding.
- Gateway: external servers cannot shadow built-in tool names and survive
  JSON-RPC errors. Setup no longer rewrites tracked prompt files; private
  audit logs are git-ignored.

## 2026-11-20 — Single ui.api.json configuration, multi-key pool, search-mcp

Branch `feat/ui-api-v2-credential-pool`; CONTRACT §8.2/§8.5/§8.6 amendment
approved by the maintainer on 2026-11-20 (CONTRACT v2.4), see the
[audit report](audit/CONFIG_MULTIKEY_SEARCH_2026-11-20.md).

- `ui.api.json` schema version 2: every `api_keys` reference is an array;
  `api_config.py migrate` upgrades version 1 once with a private backup.
- Credential pool in `api_config.py`: per-request round-robin, bounded
  cooldown, readiness probes that never rotate, redaction of every key.
- Adaptive preflight reads the `preflight` section and
  `api_keys[api_key_ref]` of `ui.api.json`; `model.json`,
  `AGENT_ENHANCEMENTS_MODEL_FILE`, `AGENT_ENHANCEMENTS_PREFLIGHT_API_KEY`,
  keyring and `preflight.key` are no longer runtime sources.
- New built-in `search-mcp` (gateway tool `search_web`) with adapters for
  You.com, Tavily, Exa, Firecrawl and NewsAPI per their official docs and
  Serper per authorized live observation; all six providers live-verified
  (Firecrawl and NewsAPI after the merge of PR #11).
- CONTRACT v2.4 (maintainer-approved): §8.2/§8.5/§8.6 amended.
- All runtime use of the personal `search_providers.json` removed; the
  unverifiable `npx -y you-mcp` / `npx -y serper-mcp` template commands
  removed.
- `any_of` credential requirements for MCP entries and built-ins.

## 2026-11-20 — Audit and checkout-local execution

Generated from the committed audit history through `1b3951ed` using
`git log --reverse --format="%h %s" b6e1c056..HEAD`. The maintainer explicitly
requested checkout-local venv/cache/memory. State defaults changed with
that approval; data schemas and supported host lists remain compatible.
Regression evidence and remaining limitations are recorded in
[the dated audit report](../AuditReport/ae-end-to-end-audit-report-20261119.md)
and [YAML followup](../AuditReport/ae-idempotence-followup-20261120.md).

- `a37a6fb7` chore(audit): integrate additional upstream audit reports
- `b1e4fc23` fix(security): protect runtime credentials and private storage
- `8c792325` fix(compression): build a usable CLI and preserve standalone
  content
- `902da7e4` fix(discovery): unify bilingual ranking and verify live skill
  readiness
- `a7f61f16` fix(installer): fail safely on invalid revisions and stale
  runtimes
- `fc74ce70` fix(native): refresh managed entry points after moving the
  checkout
- `2c051703` fix(deps): update vulnerable Rust dependencies in headroom and
  ECC2
- `0e1de429` fix(catalog): align REA orchestration metadata with its actual
  guide
- `37acee88` feat(runtime): keep AE dependencies and state inside the active
  checkout
- `88211d7e` fix(browser): isolate profile storage and validate session
  identifiers
- `026e1994` docs(inventory): generate capability counts and correct
  integration claims
- `320c0205` ci(audit): enforce inventory discovery compression and
  documentation checks
- `5842dc7d` docs(setup): recommend installation from the project checkout
- `3948fe95` fix(native): replace stale managed environment paths on reinstall
- `cba4e255` fix(context): keep optional token counting offline on cold caches
- `3c5e7949` docs(changelog): generate the audit change log from committed
  history
- `cf9a4ffe` docs(audit): record end-to-end findings and clean-clone evidence
- `8d2b1526` fix(ci): use supported contexts for job-level isolation paths
- `6d3cc309` fix(ci): install all command tools required by the integration
  suite
- `57b96a97` fix(runtime): keep inherited Cargo targets inside the checkout
- `2ea786cd` docs(audit): finalize verified CI evidence and runtime contract
- `115b65b3` chore(audit): merge verified project-local runtime and audit
  fixes (#9)
- `1b3951ed` fix(installer): preserve unchanged YAML on first reinstall

## 2026-11-16 — Native Hermes profiles and installation verification

- Add a Hermes profile adapter and native lifecycle plugin using the shared
  runtime/MCP gateway; persist selected hosts and profiles outside the checkout.
- Preserve managed gateway approvals, timeouts and custom environment values;
  stabilize venv command paths across Python aliases and check OpenCode 2 before
  rewriting its configuration.
- Keep an unchanged library map byte-identical across tokenizer/timestamp
  differences while enforcing its current token budget.
- Serialize observation targets and proposed skills as YAML lists.
- Repair native CLI fixtures for absent optional MCP entries and native result
  envelopes; add a native doctor and real Hermes CLI fixtures.
- Include Superpowers in the bounded default native set and verify its metadata
  budget; keep profile-aware Hermes root discovery consistent with the host.
- Return a structured tool error when arXiv requests time out, and keep malformed
  identifier tests entirely offline.
- Preserve explicit OpenCode gateway disabled/codemode settings on reinstall.
- Verify 265 integration tests, 8,289 ECC tests, 10 MCP protocol targets, five
  native installations and five real provider responses. Detailed local
  evidence: [native host verification](audit/NATIVE_HOSTS_E2E_2026-11-16.md).

## 2026-11-15 (later) — Audit remediation closure (19/22 findings closed)

Five-commit remediation on `fix/audit-remediation-2026-11-15` from
`a88efe65`; full report: `docs/audit/REMEDIATION_CLOSURE_2026-11-15.md`.

- **Catalog integrity**: 5 dangling catalog->roadmap MCP refs repaired
  (typescript-language-server-mcp rename; tokenizer/llm-cache/voice-clone
  removed); nexus sub_skills now point at real vendored files;
  `catalog-validate.py` validates catalog<->roadmap cross-refs,
  index<->manifest sync and sub_skill paths; `catalog-test.sh` reads
  categories from catalog.json (agency covered; `nexus` exits 0).
- **REA identity corrected** to the real upstream: morluto/rea is
  "Reverse Engineer Anything" (binary/app analysis MCP server, MIT,
  verified) — manifest/SKILL/guides/index/routing rewritten; dispatch
  fallback now honestly abstains to ordinary tools; generic "investigate"
  routes to understand-anything (ROUTER_POLICY 1.2).
- **Security**: task-router-mcp hidden by default (opt-in via ui.api.json,
  SAFETY.md 1.2 section 0), destructive-pattern denylist extended to
  python payloads incl. quoted shell-outs; vision-mcp image upload to
  OpenAI documented (SAFETY/ENV_VARS/MCP_SERVERS).
- **Setup hygiene**: idempotent index/registry writes (timestamp
  preserved when content unchanged - verified live), backup-on-change
  only, opt-in INSTALL_SYSTEM_LAUNCHER, AGENT_ENHANCEMENTS_REF pinning +
  ff-only refresh for piped installs, honest init-memory messages, dead
  merge_json_config + impossible claude-mem rebuild removed, mcp-test.sh
  --prepare side effect removed.
- **Docs/licenses**: root LICENSE (MIT owned layer + NOTICE for 11 vendored
  dirs), README license table corrected from in-tree metadata
  (claude-mem Apache-2.0, system-prompts GPL-3.0, headroom Apache-2.0,
  AAS MIT+CC-BY-4.0), LICENSE_AUDIT v2.0 covers vendored dirs; stale
  numbers swept (149->249 tests, 21->40 plugins, 36->38 MCP, 3,094->3,378
  skills, Continue removed); UPDATING.md v2.1 re-vendor reality;
  CONTRACT v2.2 (vendoring + two-dimension capability status contract).
- **Tests**: new test_audit_remediation module; suite 235 -> 249, all
  passing locally; task-router gateway exposure 36 -> 31 tools until
  opt-in.

## 2026-11-15 — Integrate Task Observer (task-observer) ambient skill-usage observation

- Vendored `task-observer/` from
  `github.com/rebelytics/one-skill-to-rule-them-all` (CC-BY-4.0, © Eoghan Henn
  and contributors), pinned at `d61bc31f7857948710a947673c0e373bef4ed3d0`
  (skill version 3.10.0); provenance + checksums in
  `task-observer/VENDORED.md` / `VENDORED.json`. The upstream optional
  Claude-Code plugin, marketplace metadata and CI templates are excluded —
  activation goes through the shared runtime, as with every other capability.
- `setup.sh` `process_skills_source` now handles **root-layout sources**
  (SKILL.md at the source root) — task-observer is aggregated as a single
  skill through the same pipeline (3,377 -> 3,378 skills, new source
  `task-observer`); scan stays one level deep so `references/` and `scripts/`
  never register as separate skills.
- New `unified-integration/scripts/task-observer.py` host adapter: status /
  enable / disable (persisted marker, survives setup re-runs), workspace
  bootstrap (upstream four-artefact layout), structured observation logging
  through the upstream helper (validated header, id derivation, collision
  guards, atomic claims), per-skill lookup, read-only review, staging with
  PROPOSAL.md provenance (base commit, candidate + source digests), stale
  candidate refusal, validator-gated promotion to the canonical source with
  rollback backups, and secret redaction before persist.
- `scripts/runtime.py` bootstraps the observer workspace and injects a
  bounded context on every `SessionStart` (not keyword-matched) for
  Claude Code, Codex and OpenCode; observer failures stay advisory.
- Default native curated set: anthropic-skills + replica-skill +
  **task-observer** (31 skills); registry gains the `capability:task-observer`
  entry (7 -> 8 built-in capabilities).
- `update-skills.sh` warns that task-observer is vendored + pinned; the
  refresh procedure is documented (never silent to a new upstream HEAD).
- Tests: `unified-integration/tests/test_task_observer.py` (38 tests:
  aggregation, linking, bootstrap, observations, no-signal, cross-session,
  concurrency, redaction, injection-inertness, spaced paths, staging,
  promotion, rollback, stale refusal, disable/enable, error recovery,
  upstream-guard preservation). Suite: 223 tests OK.
- Docs: new `docs/TASK_OBSERVER.md` (usage, capability matrix with honest
  evidence levels, staging/promotion flow, privacy, reproducible demo);
  README.md, README_INTEGRATION.md, docs/SKILLS.md, docs/ARCHITECTURE.md,
  docs/CONFIGURATION.md (`TASK_OBSERVER_WORKSPACE`), docs/UPDATING.md,
  docs/AGENTS.md updated.

## 2026-11-15 — Integrate The Agency (agency-agents) persona collection

- Vendored `agency-agents/` from `github.com/msitarzewski/agency-agents` (MIT):
  283 specialist personas across 18 divisions plus the NEXUS orchestration
  playbooks (`strategy/`).
- Added `scripts/convert_agency_agents.py`: converts every persona into Agent
  Skills format at `agency-agents/skills/<division>/<slug>/SKILL.md` (frontmatter
  `name/category/description/risk/tags/tools`, names prefixed `agency-`).
- Added `scripts/gen_agency_catalog.py`: generates the 19 `plugin-catalog/agency/`
  manifests + integration guides (18 divisions + `nexus`) and registers them in
  `plugin-catalog/catalog.json` under the new `agency` category (21 -> 40 plugins).
- `setup.sh` aggregates the converted personas into the unified index
  (3,094 -> 3,377 skills, +283; new source `agency-agents`); each division
  directory is scanned separately because the tree is division-nested.
- `dispatch.sh` routes persona intents to the 19 agency packs; `catalog-wire.sh`
  and the modular tree scaffold cover the new `agency` category.
- Docs updated: README.md, README_INTEGRATION.md, docs/SKILLS.md,
  docs/ARCHITECTURE.md, .cursorrules, plugin-catalog/README.md.

## 2026-11-15 — Keep credential centralization within MCP scope

- Removed Claude auth migration, the project key helper and all agent/provider
  credential fields from the central template. Existing native credentials,
  provider endpoints and user helpers are preserved.
- Scoped `ui.api.json` to MCP service requirements shared by any compatible
  agent; missing-key tool hiding and MCP environment-reference mappings remain.
- Removed Linux CLI process/readiness-file coordination from shared runtime.
- Added regression coverage that native agent credentials remain unchanged
  and never populate the MCP credential file.

## 2026-11-15 — Central credentials and automatic MCP availability

- Added private root `ui.api.json`, an empty template/schema and all catalog
  credential mappings. Empty keys override inherited API environment values.
- Added the native gateway with live tool-list notifications, current-call
  credential/schema checks, optional external subprocesses and key rotation.
- Corrected GraphRAG's API metadata; kept local embeddings by default and
  gated cloud vision/embeddings through the central file.
- Fixed OpenCode 2's MCP shape/fields and its first-prompt connection race.
- Redacted configured secrets in lifecycle notes and MCP diagnostics.
- Fixed stale GraphRAG reads, concurrent video manifest updates and image
  comparison's incorrect original-size flag.
- Preserved custom Claude gateway auth without requiring claude.ai login.

## 2026-11-14 — Native automation audit

- Sync the local checkout with GitHub while preserving the original dirty
  state in a stash and backup branch.
- Install native Claude/Codex lifecycle hooks, an OpenCode 2 plugin, and all
  nine built MCP servers in the configuration each CLI actually consumes.
- Preserve user hooks/config arrays, isolate memory by canonical project
  path, enforce expiry, and avoid persisting raw tool bodies.
- Repair destructive compression fallback, unrelated skill ranking, updater
  SIGPIPE, piped installation, task cancellation/timeout, and private MCP state.
- Make Rust builds opt-in; install Python dependencies in an isolated environment.
- Validation: 173 integration tests passed (including live network cases),
  nine stdio MCP probes passed, and all three real CLIs passed a localhost
  model-fixture smoke test with automatic notes. The vendored ECC suite remains
  at 8,246 passed / 43 failed; its ten failing files were reproduced unchanged.
- Account limitations and the local credential finding are documented in the
  [native automation audit](audit/NATIVE_AUTOMATION_AUDIT_2026-11-14.md).

All notable changes to the owned integration layer of this repository.
Vendored projects change upstream; see their own histories.

## [Unreleased] — 2026-11-13 — anthropic-skills all-in-one integration

### Added (historical entry 1)

- **anthropic-skills vendored** (19 official Anthropic skills: docx, pdf,
  pptx, xlsx, skill-creator, mcp-builder, webapp-testing, claude-api,
  design & comms; Apache-2.0 per-skill LICENSE.txt). Aggregated through
  the standard pipeline, processed last so official copies win the 13
  name collisions with third-party versions in agentic-awesome-skills.
- **Capability registry** (`scripts/registry.py` + committed
  `skills/agent-registry.json`): one queryable index across skills,
  21 catalog plugins, 38 MCP roadmap servers and 7 built-in capabilities.
  `map "<task>"` returns an activation plan; scoring handles EN/ID stop
  words and format-family aliases (word->docx, excel->xlsx,
  powerpoint->pptx). Rebuilt automatically by `setup.sh`.
- **Native runtime activation** (`scripts/link-skills.sh`): `setup.sh`
  now symlinks the curated set (anthropic-skills 19 + replica-skill 11)
  into `~/.claude/skills/` and `~/.agents/skills/`, so every Agent Skills
  compatible harness discovers them automatically after ONE install.
  Ownership-safe (`--set`/`--all`/names/`--status`/`--unlink`); user data
  is never touched.
- **Dispatch routing** for the official skills: mcp server, skill
  creation, webapp testing, claude api and document formats (docx, pdf,
  pptx, xlsx incl. Indonesian phrasings) resolve to the vendored SKILL.md.
- 28 new tests (77 total): registry unit+CLI, native linking in an
  isolated HOME, dispatch routing table.

### Fixed (historical entry 1)

- **Index frontmatter parsing**: YAML block scalars (`>-`) left 64 skills
  with a literal marker as their description (and one empty). The index
  builder now re-parses frontmatter from the file (PyYAML or built-in
  parser): 0 placeholders, 0 empty descriptions.
- **Index duplicates**: the index kept one entry per (source, name) - the
  13 colliding Anthropic names appeared twice and agentic-awesome-skills
  carried 39 internal duplicates. The index is now keyed by name (later
  source wins, mirroring the directory overwrite): 3,146 raw records
  collapse to 3,094 unique skills.
- **Catalog accuracy**: the anthropic-skills manifest described an
  abstract "structured output / tool use / multimodal" set that never
  matched upstream; rewritten for the real content, status `integrated`,
  `vendored: true` with `vendored_path`.

### Changed (historical entry 1)

- Index schema (additive, v1.0 -> v1.1): new `path` and `source_path`
  fields per skill for capability mapping; `sources` list derived from
  records instead of hardcoded.
- `AGENT_SKILLS_NATIVE_TARGETS` env var (colon-separated link targets).
- Agent instruction files now advertise native activation and the
  registry mapper.

## [Unreleased] — 2026-11-13 — Production readiness

### Fixed (historical entry 2)

- **Merge**: `audit/deep-review` remediation (13 commits) merged into the
  master line; master had continued on the broken pipeline (all 21 findings
  of the 2026-11-01 audit were still live). Conflicts resolved to keep both
  the fixes and the plugin-catalog/replica-skill features.
- **Codex activation was a no-op**: setup wrote `~/.codex/config.yaml`,
  which Codex never reads. Setup now writes a marker-guarded integration
  section into `~/.codex/AGENTS.md` (Codex's real instruction channel) and
  removes the stale YAML (signature-checked).
- **OpenCode activation was a no-op**: setup wrote `config.json` with
  fictional keys; OpenCode only reads `opencode.json` per its official
  schema. Setup now merges a schema-valid `opencode.json`
  (`instructions` + `skills` arrays) plus a marker-guarded `AGENTS.md`.
- **Cursor**: no longer pollutes the real `~/.cursor/settings.json` with
  fictional keys; writes `~/.cursor/rules/agent-enhancements.mdc` instead.
- **Windsurf**: writes `~/.codeium/windsurf/rules/agent-enhancements.md`
  (Windsurf never read `~/.windsurf/config.yaml`).
- **Gemini CLI**: activation now also writes `~/.gemini/GEMINI.md` (the
  hierarchical global context file), not just the reference YAML.
- **README install instructions**: one-liner now points at
  `AgentEnhancements/master` (was `agent-enhancements/main` - 404).

### Changed (historical entry 2)

- **Plugin catalog URLs**: 13 manifests + `catalog.json` + category READMEs
  updated with verified repository URLs (12 org-root-only placeholders, 3
  typos: `heygen-con`→`heygen-com`, `Egomex-AI`→`Egonex-AI`,
  `marloto/REA`→`morluto/rea`).
- **Unified index regenerated**: 3,127 skills from 5 sources
  (replica-skill now included); prompt files refreshed from the vendored
  collection; memory-hook files synced with the generator (trailing
  newline).
- **`.gitignore`**: generated registry trees (`by-agent/`,
  `by-category/*` except the committed flat samples) ignored so a setup
  run no longer dirties `git status`.

### Added (historical entry 2)

- `docs/audit/PRODUCTION_READINESS_AUDIT.md` - end-to-end audit report
  (19 findings: 3 critical, 5 high, 6 medium, 5 low; all fixable ones
  remediated).
- `merge_agents_md` helper in `setup.sh`: marker-guarded, idempotent
  merging of instruction files (user content preserved across re-runs).

## [Unreleased] — 2026-11-13 — Plugin Catalog + Replica Skill

### Added (historical entry 3)

- **replica-skill/** (vendored, MIT, by Jake Schincariol): 11 skill clone-app
  clean-room — recon, architect, design, build, backend, test, diff,
  entrepreneur, brand, launch, deploy. Terdaftar di pipeline agregasi
  `setup.sh` (source "replica-skill") dan `update-skills.sh`.
- **plugin-catalog/**: katalog 21 plugin sources (5 kategori):
  - code (4): mattpocock-skills, karpathy-skills, agent-skills-addyosmani,
    replica-skill
  - research (5): graphify, agent-reach, understand-anything, last-30-days, rea
  - tokens-optimization (4): gstack, caveman, gsd, bmad-method
  - design (4): ui-ux-pro-max, impeccable, ppt-master, diagram-design
  - multimedia-writing (4): anthropic-skills, openmontage, hyperframes,
    humanizer
  - `catalog.json` — index katalog (terpisah dari unified index, patuh R304)
  - `mcp-servers.json` — roadmap 38 MCP server (4 P0, 20 P1, 14 P2)
  - 21 manifest JSON + 21 SKILL.md panduan integrasi
- **unified-integration/scripts/** (7 script baru):
  - `catalog-validate.py` — validasi manifest + guide + path reference
  - `catalog-wire.sh` — symlink guide katalog ke skills/by-category/
  - `catalog-test.sh` — smoke test per plugin
  - `mcp-test.sh` — smoke test MCP per priority/plugin/server
  - `consent-gate.sh` — consent gate voice clone (UU PDP 22-23, GDPR Art 9)
  - `audit-trail.sh` — audit log (mcp-call / video / decision)
  - `dispatch.sh` — orchestrator dispatcher (heuristic + override)
- **unified-integration/prompts/consolidated-system-prompt.txt**: filosofi
  Karpathy (minimal) + Anthropic (safe) + GSD (atomic).
- **docs/**: QUICKSTART.md, COOKBOOK.md (11 resep), SAFETY.md, ADR.md (8 ADR),
  MCP_SERVERS.md, LICENSE_AUDIT.md, ROUTER_POLICY.md, INTEGRATION_CHECKLIST.md.

### Changed (historical entry 3)

- `unified-integration/setup.sh`: aggregate_skills menambahkan source
  "replica-skill" (11 sub-skill masuk unified index otomatis).
- `unified-integration/update-skills.sh`: replica-skill ditambahkan ke daftar
  repo update.
- `README.md`: section Plugin Catalog + Replica Skill + diagram arsitektur
  diperbarui.

### Compliance (CONTRACT.md v2.1)

- R001: tidak ada file *-fixed/*-new/*-v2 (patch di-rename: consolidated-system-prompt.txt)
- R002: semua dokumentasi di docs/ dengan frontmatter (title, version,
  last_updated, audience)
- 2.1: single setup script dipertahankan (wiring via catalog-wire.sh,
  bukan setup.sh baru)
- R304: unified index all-skills.json TIDAK diedit manual — hanya via pipeline
- 2.2: .cursorrules manual TIDAK ditambahkan — rules masuk shared prompt source
- R201/R202: conventional commits, satu perubahan logis per commit
- R205/R206: setiap commit menyertakan Agent/Session/Task/Context metadata
- ECC tests: 819/819 pass saat integrasi

### Verified

- replica-skill LICENSE (MIT) terverifikasi dan ter-vendor utuh
- catalog-validate.py: 21/21 plugin valid
- catalog-wire.sh: 21 guide ter-wire
- catalog-test.sh replica-skill: PASS
- dispatch.sh --dry-run: classify benar (clone app → replica-skill)

All notable changes to the owned integration layer of this repository.
Vendored projects change upstream; see their own histories.

## [2.1.1] - 2026-11-01 - Audit remediation

### Fixed (historical entry 3)

- **setup.sh aborts on the first aggregated skill** - bash arithmetic
  post-increment from zero returns exit status 1 under `set -e`, so
  skills aggregation could never complete (audit F-25).
- **setup.sh only worked from `/root/agent-enhancements`** - the install
  root is now derived from the script location; `AGENT_ENHANCEMENTS_BASE_DIR`
  still overrides it (F-24). `update-skills.sh` behaves the same.
- **setup.sh aborts when `cargo` is missing** - headroom build failures now
  degrade to the fallback compression instead of killing the script (F-27).
- **Per-agent prompts were never found** - prompt globs require
  `shopt -s globstar` (now enabled with `nullglob`); added the missing Kiro
  prompt case (F-05).
- **Skills aggregation duplicated/nested directories on every re-run** -
  targets are now removed before copying; re-running `setup.sh` is
  idempotent (F-04).
- **Code injection via SKILL.md metadata** - frontmatter values were spliced
  into `python3 -c` source; they now travel through a record file, and the
  index is built in a single pass (F-02, F-19).
- **SQL injection in memory hooks** - all eight bash hooks built SQL by
  string interpolation (R101 violation). They are now thin wrappers over
  the Python hooks (parameterized SQL); Python hooks added for the agents
  that lacked them (F-01).
- **Wrong argument mapping in Claude Code hook commands** - tool input was
  stored as the memory *type*; commands now pass key/value/type correctly
  and produce valid JSON (no invalid `\$` escapes) (F-10).
- **`compress.py` NameError** - `re` was used but never imported (F-03).
- **`compress.sh` consumed stdin during content detection** - stdin is
  captured once into a temp file; script is self-locating and honors
  `AGENT_ENHANCEMENTS_BASE_DIR` (F-08).
- **`launch-agent.sh` ignored environment overrides** - stale committed
  copy replaced with the generator version: `set -euo pipefail`, self-locating
  paths, env overrides (F-06).
- **`load-skills.py` hardcoded the skills directory** - honors
  `AGENT_SKILLS_DIR`, defaults inside the repo, and loads both directory
  and flat skill layouts; missing PyYAML degrades gracefully (F-09, F-21).
- **`memory.py` exited 0 for missing memories on load** - now exits 1,
  matching the hooks (F-12).
- **Expired memories were cleaned up ~a day late** - `expires_at` now uses
  the SQLite timestamp format so comparisons against `datetime('now')`
  work (F-26).
- **`update-skills.sh` always reported "Already up to date"** - compares
  against `FETCH_HEAD` instead of the usually-unset `origin/HEAD`; one
  failing source no longer aborts the whole update (F-15, F-16).
- **Corrupted glyph in the generated skills README** (F-11).
- **README install instructions** - one-line installer pointed at the wrong
  repository name and branch (`agent-enhancements/main`); `cd` path fixed;
  skill counts aligned with the index (F-13).

### Changed (historical entry 4)

- `all-skills.json` regenerated with the fixed pipeline (2,884 → 3,116
  skills; schema now includes `agent_skill_counts`).
- `by-agent/` is populated only for the eight canonical agents; unknown
  `tools:` values remain in the index but no longer create directories.
- `memory/config.yaml` plugin paths use `${AGENT_ENHANCEMENTS_BASE_DIR}`
  references instead of hardcoded `/root` paths (R003).
- `merge_json_config`/`merge_yaml_config` pass payloads via environment
  variables instead of Python string literals (escapes and paths with
  quotes now survive).

### Added (historical entry 4)

- Regression test suite: `unified-integration/tests/` (49 tests) covering
  compression, memory, the loader, hooks, index invariants, generator/artifact
  sync and setup policy checks.
- CI workflow (`.github/workflows/ci.yml`) implementing CONTRACT §9.1:
  syntax checks, JSON validity, filename policy, commit policy (advisory),
  both test suites and advisory markdownlint.
- Documentation set completed per CONTRACT §7.2: ARCHITECTURE, API,
  CONFIGURATION, SKILLS, AGENTS, TROUBLESHOOTING, CONTRIBUTING, CHANGELOG.
- `.gitignore` for machine-local state and temp artifacts.

### Removed

- Committed temp file `.claude/settings.local.json.tmp.898491.d5c14c07c983`.

## [2.1.0] - 2026-11-01

- Agent traceability rules R205-R208 added to the contract; project renamed
  to AgentEnhancements.

## [2.0.0] - 2026-11-01

- Initial contract, replaces ad-hoc rules.

## [1.0.0] - 2026-10-15

- Implicit conventions, later formalized.
