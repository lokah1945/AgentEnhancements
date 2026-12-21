#!/usr/bin/env python3
"""Adaptive preflight capability selection (CONTRACT 8.5).

One isolated selector role, one inference source, one validated
package (architecture review 2026-11-19, "Adaptive Preflight"):

  Mode 0  disabled/missing config - the existing discovery cards
          (runtime.skill_context) run unchanged. No credentials are
          read, no SDK is imported, no network call is made.
  Mode 1  native - the host agent's own model selects. AE makes no
          selector call; it renders the same bounded candidate cards
          as Mode 0 and the host model chooses from them.
  Mode 2  custom endpoint - this module calls the user-configured
          OpenAI- or Anthropic-compatible HTTPS endpoint
          (ui.api.json "preflight_mode2") with a bounded, structured
          request.
  Mode 3  local LLM via Ollama - this module calls a loopback Ollama
          instance (http://127.0.0.1:11434 by default) with one compact,
          schema-bound request over the top ranked candidate ids.

The selector never executes anything. It returns typed registry IDs;
AgentEnhancements resolves each ID to its canonical source, checks
live readiness, and renders a bounded package for the main agent.
Every failure path - invalid settings, timeout, invalid JSON, refusal,
fictitious ID, unavailable capability, missing key - falls back to
Mode 0 for that turn and reports a local diagnosis on stderr (never on
stdout, which OpenCode/Hermes use as the context channel).

Configuration: the private ui.api.json (the single AE configuration
file, api_config.config_path()):

    "preflight": {"mode": 0}                          # disabled
    "preflight": {"mode": 1}                          # native host model
    "preflight": {"mode": 2},                         # custom endpoint
    "preflight_mode2": {"endpoint": "https://openrouter.ai/api/v1",
                        "sdk": "openai",              # or anthropic
                        "model": "provider/model-id",
                        "api_key_ref": "PREFLIGHT_API_KEY"}
    "preflight": {"mode": 3},                         # local Ollama
    "preflight_mode3": {"provider": "ollama",
                        "endpoint": "http://127.0.0.1:11434",
                        "model": "functiongemma:270m"}

  Settings may also sit directly in "preflight" (legacy layout); the
  mode-specific section wins. Mode 2 settings are validated when loaded
  (HTTPS origin without credentials or fragment, sdk, model, key
  reference); Mode 3 accepts only a loopback endpoint. Invalid settings
  run Mode 0 with a diagnosis, so a key is never sent to an unvalidated
  origin. The Mode 2 key is api_keys[api_key_ref] of the same file
  (round-robin across that reference's keys). No environment variable,
  keyring, key file or legacy model.json is consulted at runtime;
  `api_config.py migrate` imports a legacy model.json/preflight.key once.

Deadline: the whole preflight phase shares one monotonic deadline
(6.0 s for Mode 2, 7.2 s for Mode 3; deadline_ms / max_deadline_ms or
AE_PREFLIGHT_DEADLINE_MS override it)
and at most two inference rounds, leaving room for the Mode 0 fallback
render inside the host's 8-10 s hook budget. Late results are discarded.

The rendered package shares the UserPromptSubmit injection slot with
the legacy cards (context_budget.MAX_SKILL_CARDS, 400 tokens): on a
successful preflight the candidate cards are replaced, never stacked.
"""

from __future__ import annotations

import hashlib
import ipaddress
import importlib.util
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

# Lazy import for Mode 3 lifecycle (avoid circular imports)
_MODE3_LIFECYCLE = None
_MODE3_LIFECYCLE_IMPORT_ERROR = None

def _get_mode3_lifecycle():
    """Lazy import of Mode 3 lifecycle functions."""
    global _MODE3_LIFECYCLE, _MODE3_LIFECYCLE_IMPORT_ERROR
    if _MODE3_LIFECYCLE is not None or _MODE3_LIFECYCLE_IMPORT_ERROR is not None:
        return _MODE3_LIFECYCLE
    try:
        import mode3_lifecycle as ml
        _MODE3_LIFECYCLE = {
            'notify_mode_change': ml.notify_mode_change,
            'touch_used': ml.touch_used,
            'ensure_worker': ml.ensure_worker,
            'read_state': ml.read_state,
        }
    except Exception as e:  # noqa: BLE001 - a broken lifecycle must not break hooks
        _MODE3_LIFECYCLE_IMPORT_ERROR = e
        _MODE3_LIFECYCLE = {}
    return _MODE3_LIFECYCLE


def _reset_mode3_lifecycle_cache() -> None:
    """Reset the lifecycle cache for testing purposes."""
    global _MODE3_LIFECYCLE, _MODE3_LIFECYCLE_IMPORT_ERROR
    _MODE3_LIFECYCLE = None
    _MODE3_LIFECYCLE_IMPORT_ERROR = None

# Mode constants
MODE_DISABLED = 0
MODE_NATIVE = 1
MODE_CUSTOM = 2
MODE_LOCAL = 3
VALID_MODES = (MODE_DISABLED, MODE_NATIVE, MODE_CUSTOM, MODE_LOCAL)
VALID_SDKS = ("openai", "anthropic")
DEFAULT_KEY_REF = "PREFLIGHT_API_KEY"

SELECTION_DECISIONS = ("selected", "abstain", "lookup", "unresolved")
DELIVERIES = ("loaded", "callable", "direct_read", "unavailable")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent

#: Pilot deadline for the whole preflight phase (review 12): the host
#: hooks allow 8-10s, the fallback render needs ~100ms, so 2s leaves
#: generous headroom while bounding added latency.
DEFAULT_DEADLINE_SECONDS = 2.0
#: Mode 2 default: a remote selector with a strict JSON schema needs ~3-5 s
#: (measured on OpenRouter, 2026-12-21); 6 s stays inside the host hook
#: budget with room for the Mode 0 fallback render.
MODE2_DEFAULT_DEADLINE_SECONDS = 6.0
MIN_DEADLINE_SECONDS = 0.1
MAX_DEADLINE_SECONDS = 8.0

MAX_INFERENCE_ROUNDS = 2
MAX_ITEMS = 12
MAX_LOOKUP_QUERIES = 4
MAX_QUERY_CHARS = 200
MAX_INTENT_CHARS = 2_000
MAX_OUTPUT_TOKENS = 500
MAX_SEARCH_HINTS = 8
HTTP_TIMEOUT_CAP_SECONDS = 10.0

#: Mode 3 (local Ollama) in-hook budget. The OpenCode plugin kills a prompt
#: hook at 8000 ms; 7200 ms leaves room for validation and rendering. The
#: detached worker may use the full ``max_deadline_ms`` budget instead.
MODE3_HOOK_DEADLINE_SECONDS = 7.2
#: Deprecated alias kept for callers written against the older constant name.
MODE3_DEADLINE_SECONDS = MODE3_HOOK_DEADLINE_SECONDS
MODE3_MAX_CANDIDATES = 6
MODE3_MAX_OUTPUT_TOKENS = 24
MODE3_KEEP_ALIVE = -1
MODE3_DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
MODE3_DEFAULT_MODEL = "functiongemma:270m"
#: Schema default for the compact Mode 3 protocol (docs: 32, range 32-8192).
MODE3_DEFAULT_OUTPUT_TOKENS = 32
MODE3_DEVICES = ("cpu", "gpu", "auto")

ENV_DEADLINE_MS = "AE_PREFLIGHT_DEADLINE_MS"
DEFAULT_KEY_REF = "PREFLIGHT_API_KEY"

SELECTION_DECISIONS = ("selected", "abstain", "lookup", "unresolved")
DELIVERIES = ("loaded", "callable", "direct_read", "unavailable")

# Lazy import for Mode 3 auto-provisioning to avoid circular imports
_MODE3_AUTO_PROVISION = None
_MODE3_IMPORT_ERROR = None

def _get_mode3_auto_provision():
    """Lazy import of Mode 3 auto-provisioning functions."""
    global _MODE3_AUTO_PROVISION, _MODE3_IMPORT_ERROR
    if _MODE3_AUTO_PROVISION is not None or _MODE3_IMPORT_ERROR is not None:
        return _MODE3_AUTO_PROVISION
    try:
        from mode3_auto_provision import (
            ensure_model_ready_for_preflight,
            start_background_monitor,
            stop_all_monitors,
            get_model_status,
        )
        _MODE3_AUTO_PROVISION = {
            'ensure_model_ready_for_preflight': ensure_model_ready_for_preflight,
            'start_background_monitor': start_background_monitor,
            'stop_all_monitors': stop_all_monitors,
            'get_model_status': get_model_status,
        }
    except ImportError as e:
        _MODE3_IMPORT_ERROR = e
        _MODE3_AUTO_PROVISION = {}
    return _MODE3_AUTO_PROVISION


def _mode3_available() -> bool:
    """Check if Mode 3 auto-provisioning is available."""
    return bool(_get_mode3_auto_provision())

_SELECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {
            "type": "string",
            "enum": list(SELECTION_DECISIONS),
        },
        "items": {
            "type": "array",
            "maxItems": MAX_ITEMS,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "required": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        "queries": {
            "type": "array",
            "maxItems": MAX_LOOKUP_QUERIES,
            "items": {"type": "string", "minLength": 1},
        },
        "reason": {"type": "string"},
    },
    "required": ["decision"],
    "additionalProperties": False,
}

SELECTOR_SYSTEM = (
    "You are the capability selector for AgentEnhancements. You cannot "
    "execute anything; you only choose capabilities. Given a task intent "
    "and catalog cards, pick the minimal set of registry capabilities the "
    "task actually needs, or abstain when ordinary tools are enough. "
    "Merge needs that one capability already covers; prefer fewer items. "
    "Respond with JSON only, no prose, matching this schema: "
    '{"decision":"selected|abstain|lookup|unresolved",'
    '"items":[{"id":"<registry id>","required":true,'
    '"reason":"<short>"}],"queries":["<focused query>"]}. '
    "Rules: items only with decision=selected (0-"
    f"{MAX_ITEMS} items, ordered by importance, typed registry ids only: "
    "skill:<name>, plugin:<slug>, mcp:<server>, capability:<name>, "
    "tool:<server>/<tool-name>); queries only with decision=lookup "
    f"(1-{MAX_LOOKUP_QUERIES} focused catalog queries when the cards shown "
    "are not enough); decision=abstain when no catalog capability is "
    "needed; decision=unresolved when the catalog cannot satisfy a stated "
    "requirement. Plugin catalog entries are integration guides, not proof "
    "of an installed runtime. Mark guide-only plugin suggestions optional; "
    "a required plugin runtime without host evidence must be unresolved."
)

#: Compact single-round prompt for small local models (Mode 3). The model
#: sees only typed candidate ids, never catalog summaries, to keep prompt
#: evaluation short on CPU-only hosts.
MODE3_SELECTOR_SYSTEM = (
    "You are the AgentEnhancements capability selector. Return JSON only.\n"
    "Choose at most one capability id from the candidates. Use ordinary "
    "tools (abstain) if none fits.\n"
    "Candidate ids are typed: skill:<name>, plugin:<slug>, mcp:<server>, "
    "capability:<name>, tool:<server>/<tool>.\n"
    'Schema: {"id":"<candidate id or none>"}\n'
    "Example: Task: write Python tests. Candidates: skill:python-testing, "
    'skill:aws-s3. Output: {"id":"skill:python-testing"}\n'
    "Example: Task: say hello. Candidates: skill:aws-s3. Output: "
    '{"id":"none"}'
)


@dataclass
class ModelConfig:
    """One snapshot of ui.api.json "preflight", read fresh per prompt.

    Only 'mode' is required in config. All other fields use smart defaults per mode:
    - Mode 0: disabled, no other fields needed
    - Mode 1: native/host agent model - routes to host agent's model automatically
    - Mode 2: custom endpoint - requires endpoint, sdk, model, api_key_ref
    - Mode 3: local Ollama - auto-provisions with defaults, auto-starts Ollama
    """

    mode: int = MODE_DISABLED
    endpoint: str = ""
    sdk: str = ""
    model: str = ""
    api_key_ref: str = DEFAULT_KEY_REF
    # Mode 3 (local Ollama) fields
    provider: str = "ollama"
    device: str = "cpu"
    context_length: int = 1024
    max_output_tokens: int = MODE3_DEFAULT_OUTPUT_TOKENS
    #: Optional per-config budget; 0 means "use the mode default".
    #: Deprecated for Mode 3: ``max_deadline_ms`` is preferred there.
    deadline_ms: int = 0
    #: Mode 3 only: ceiling for the whole operation (hook + worker), in ms.
    max_deadline_ms: int = 0
    #: Mode 3 only: idle hibernation threshold in minutes, clamped [1, 1440].
    idle_threshold: int = 15
    #: Ollama keep_alive (-1 pins the runner, avoiding reload latency).
    keep_alive: Any = MODE3_KEEP_ALIVE
    # Auto-install Ollama if not present (requires user consent / explicit config)
    auto_install: bool = False
    #: non-empty when a requested mode was rejected and Mode 0 runs
    diagnosis: str = ""

    @property
    def requested_mode(self) -> int:
        return self.mode

    def apply_defaults(self) -> "ModelConfig":
        """Apply smart defaults based on mode. Only 'mode' is required from config."""
        if self.mode == MODE_DISABLED:
            return self
        elif self.mode == MODE_NATIVE:
            # Mode 1: Native/host agent model - routes to host agent's model
            # No additional config needed - uses host agent's model automatically
            return ModelConfig(
                mode=MODE_NATIVE,
                endpoint="", sdk="", model="", api_key_ref="",
                provider="", device="", context_length=0, max_output_tokens=0,
                diagnosis=""
            )
        elif self.mode == MODE_CUSTOM:
            # Mode 2: Custom endpoint - requires explicit config
            # endpoint, sdk, model, api_key_ref must be provided
            return self
        elif self.mode == MODE_LOCAL:
            # Mode 3: Local Ollama - apply smart defaults
            return ModelConfig(
                mode=MODE_LOCAL,
                endpoint=self.endpoint or MODE3_DEFAULT_ENDPOINT,
                sdk="",
                model=self.model or MODE3_DEFAULT_MODEL,
                api_key_ref="",
                provider=self.provider or "ollama",
                device=self.device or "cpu",
                context_length=self.context_length or 1024,
                max_output_tokens=(self.max_output_tokens
                                   or MODE3_DEFAULT_OUTPUT_TOKENS),
                deadline_ms=self.deadline_ms,
                max_deadline_ms=self.max_deadline_ms,
                idle_threshold=self.idle_threshold,
                keep_alive=self.keep_alive,
                auto_install=self.auto_install,
                diagnosis=""
            )
        return self


@dataclass
class ProvisionResult:
    success: bool
    message: str


@dataclass
class PreflightResult:
    context: str
    requested_mode: int
    effective_mode: int
    fallback_reason: str = ""


@dataclass
class SelectionItem:
    id: str
    required: bool = True
    reason: str = ""


@dataclass
class Selection:
    decision: str
    items: List[SelectionItem] = field(default_factory=list)
    queries: List[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class ResolvedItem:
    """One validated package item."""
    id: str
    type: str
    ref: str
    delivery: str
    purpose: str
    note: str = ""
    required: bool = True


class PreflightError(Exception):
    """Bounded, code-first failure that triggers the Mode 0 fallback.

    The code is safe for stderr diagnostics; ``detail`` must already
    be free of secrets (it is built from our own strings and HTTP
    status codes, never from response bodies).
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# Sibling module loading (importlib, like runtime.py's loader usage)
# ---------------------------------------------------------------------------

_MODULE_CACHE: Dict[str, Any] = {}


def _sibling(name: str):
    """Load a scripts/ sibling by file path, cached per process.

    The module is registered in sys.modules while it executes so any
    future dataclass or annotation resolution in a sibling keeps
    working (same contract as tests/helpers.load_module)."""
    if name not in _MODULE_CACHE:
        spec = importlib.util.spec_from_file_location(
            f"ae_preflight_{name}", SCRIPT_DIR / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"ae_preflight_{name}"] = module
        spec.loader.exec_module(module)
        _MODULE_CACHE[name] = module
    return _MODULE_CACHE[name]


def _budget():
    return _sibling("context_budget")


def _registry():
    return _sibling("registry")


def _api_config():
    return _sibling("api_config")


# ---------------------------------------------------------------------------
# Preflight configuration contract: ui.api.json "preflight" (review 9)
# ---------------------------------------------------------------------------


def config_dir() -> Path:
    """Private configuration in the active checkout, independent of cwd/XDG."""
    from project_paths import config_root
    return config_root()


def model_config_path() -> Path:
    """The single AE configuration file that carries the preflight section."""
    return _api_config().config_path()


def _valid_endpoint(endpoint: str) -> bool:
    """HTTPS origin, no credentials, no fragment (review 14)."""
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.netloc)
        and parts.username is None
        and parts.password is None
        and not parts.fragment
    )


def _valid_ollama_endpoint(endpoint: str) -> bool:
    """Canonical Mode 3 origin check (shared by provisioning and lifecycle).

    HTTP/HTTPS base URL to a loopback host (``localhost``, 127.0.0.0/8,
    ``::1`` or IPv4-mapped loopback), with a valid port, no credentials,
    no query and no fragment. Hostnames that merely resolve to loopback
    (``*.nip.io``, ``localtest.me``) are refused: DNS can be rebound.
    """
    if not isinstance(endpoint, str):
        return False
    try:
        parts = urlsplit(endpoint)
        port = parts.port  # raises ValueError for 0-65535 overflow
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.query or parts.fragment:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    host = (parts.hostname or "").lower()
    if host == "localhost":
        return True
    try:
        import ipaddress
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def _valid_custom_endpoint(endpoint: str) -> bool:
    """HTTPS origin, no credentials, no fragment (for Mode 2 custom endpoints)."""
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.netloc)
        and parts.username is None
        and parts.password is None
        and not parts.fragment
    )


def load_model_config(config: Optional[Dict[str, Any]] = None) -> ModelConfig:
    """Validate the preflight section; every rejection falls back to
    Mode 0 with a diagnosis code.

    Only 'mode' is required in config. All other fields use smart defaults per mode:
    - Mode 0: disabled, no other fields needed
    - Mode 1: native/host agent model - routes to host agent's model automatically
    - Mode 2: custom endpoint - uses smart defaults, validated at runtime
    - Mode 3: local Ollama - auto-provisions with defaults, auto-starts Ollama

    New config structure (preferred):
      "preflight": { "mode": 2 },
      "preflight_mode2": { "endpoint": "...", "sdk": "...", "model": "...", "api_key_ref": "...", "deadline_ms": 2000 },
      "preflight_mode3": { "provider": "ollama", "endpoint": "...", "model": "...", "device": "cpu", "context_length": 1024, "max_output_tokens": 32, "max_deadline_ms": 30000, "idle_threshold": 15, "keep_alive": -1 }

    Backward compatibility: if old format (fields directly in "preflight"), still works but new format takes precedence.
    """
    if config is None:
        return _read_model_snapshot()[0]
    
    # Read the full document to access all sections
    full_doc = config if config is not None else {}
    preflight_doc = full_doc.get("preflight", {})
    if not isinstance(preflight_doc, dict):
        return ModelConfig(diagnosis="preflight_invalid:not_an_object")
    if not preflight_doc:
        return ModelConfig()  # absent section == Mode 0, no diagnosis

    mode = preflight_doc.get("mode", MODE_DISABLED)
    # bool is an int subclass; the contract requires an exact integer.
    if type(mode) is not int or mode not in VALID_MODES:
        return ModelConfig(diagnosis="preflight_invalid:mode_not_0_1_2_or_3")

    # Start with values from the main preflight section (for backward compatibility)
    # These will be overridden by mode-specific sections if present
    endpoint = preflight_doc.get("endpoint", "")
    sdk = preflight_doc.get("sdk", "")
    model = preflight_doc.get("model", "")
    key_ref = preflight_doc.get("api_key_ref", DEFAULT_KEY_REF)
    provider = preflight_doc.get("provider", "")
    device = preflight_doc.get("device", "cpu")
    context_length = preflight_doc.get("context_length", 1024)
    max_output_tokens = preflight_doc.get("max_output_tokens",
                                          MODE3_DEFAULT_OUTPUT_TOKENS)
    deadline_ms = preflight_doc.get("deadline_ms", 0)
    max_deadline_ms = preflight_doc.get("max_deadline_ms", 0)
    idle_threshold = preflight_doc.get("idle_threshold", 15)
    keep_alive = preflight_doc.get("keep_alive", MODE3_KEEP_ALIVE)
    auto_install = preflight_doc.get("auto_install", False)

    # Now merge mode-specific config sections (new format takes precedence)
    if mode == MODE_CUSTOM:
        mode2_doc = full_doc.get("preflight_mode2", {})
        if isinstance(mode2_doc, dict) and mode2_doc:
            endpoint = mode2_doc.get("endpoint", endpoint)
            sdk = mode2_doc.get("sdk", sdk)
            model = mode2_doc.get("model", model)
            key_ref = mode2_doc.get("api_key_ref", key_ref)
            deadline_ms = mode2_doc.get("deadline_ms", deadline_ms)
    elif mode == MODE_LOCAL:
        mode3_doc = full_doc.get("preflight_mode3", {})
        if isinstance(mode3_doc, dict) and mode3_doc:
            provider = mode3_doc.get("provider", provider)
            endpoint = mode3_doc.get("endpoint", endpoint)
            model = mode3_doc.get("model", model)
            device = mode3_doc.get("device", device)
            context_length = mode3_doc.get("context_length", context_length)
            max_output_tokens = mode3_doc.get("max_output_tokens", max_output_tokens)
            deadline_ms = mode3_doc.get("deadline_ms", deadline_ms)
            max_deadline_ms = mode3_doc.get("max_deadline_ms", max_deadline_ms)
            idle_threshold = mode3_doc.get("idle_threshold", idle_threshold)
            keep_alive = mode3_doc.get("keep_alive", keep_alive)
            auto_install = mode3_doc.get("auto_install", auto_install)
        # Schema default: omitted Mode 3 budgets use the documented 30 s
        # ceiling. An explicit 0 or the deprecated alias still wins.
        if not any(key in preflight_doc for key in ("max_deadline_ms", "deadline_ms")) \
                and not any(key in (mode3_doc if isinstance(mode3_doc, dict) else {})
                            for key in ("max_deadline_ms", "deadline_ms")):
            max_deadline_ms = 30000

    def _int_field(value: Any, default: int, low: int, high: int) -> int:
        """Non-integers use the default; integers clamp to the range."""
        if type(value) is not int:
            return default
        return min(max(value, low), high)

    if mode == MODE_CUSTOM:
        # Fail closed before any key can be selected: a Mode 2 key must
        # only ever travel to a validated HTTPS origin (CONTRACT 8.5).
        if not isinstance(endpoint, str) or not _valid_custom_endpoint(endpoint):
            return ModelConfig(diagnosis="mode2_settings_invalid:endpoint")
        if sdk not in VALID_SDKS:
            return ModelConfig(diagnosis="mode2_settings_invalid:sdk")
        if not isinstance(model, str) or not model.strip():
            return ModelConfig(diagnosis="mode2_settings_invalid:model")
        if (not isinstance(key_ref, str)
                or not _api_config().REFERENCE_PATTERN.match(key_ref)):
            return ModelConfig(diagnosis="mode2_settings_invalid:api_key_ref")
    elif mode == MODE_LOCAL:
        if provider not in ("", "ollama"):
            return ModelConfig(diagnosis="mode3_settings_invalid:provider")
        if endpoint in ("", None):
            endpoint = MODE3_DEFAULT_ENDPOINT
        if not isinstance(endpoint, str) or not _valid_ollama_endpoint(endpoint):
            return ModelConfig(diagnosis="mode3_settings_invalid:endpoint")
        if model is not None and not isinstance(model, str):
            return ModelConfig(diagnosis="mode3_settings_invalid:model")

    base_config = ModelConfig(
        mode=mode,
        endpoint=endpoint if isinstance(endpoint, str) else "",
        sdk=sdk if isinstance(sdk, str) else "",
        model=model.strip() if isinstance(model, str) else "",
        api_key_ref=key_ref if isinstance(key_ref, str) else DEFAULT_KEY_REF,
        provider=provider if isinstance(provider, str) else "",
        device=device if device in MODE3_DEVICES else "cpu",
        context_length=_int_field(context_length, 1024, 256, 32768),
        max_output_tokens=_int_field(max_output_tokens,
                                     MODE3_DEFAULT_OUTPUT_TOKENS, 32, 8192),
        deadline_ms=(deadline_ms if type(deadline_ms) is int
                     and deadline_ms > 0 else 0),
        max_deadline_ms=(max_deadline_ms if type(max_deadline_ms) is int
                         and max_deadline_ms >= 0 else 0),
        idle_threshold=_int_field(idle_threshold, 15, 1, 1440),
        keep_alive=(keep_alive if isinstance(keep_alive, (int, str))
                    and not isinstance(keep_alive, bool) else MODE3_KEEP_ALIVE),
        auto_install=auto_install if isinstance(auto_install, bool) else False,
    )

    # Apply per-mode defaults (only "mode" is required from config).
    return base_config.apply_defaults()


def _read_model_snapshot() -> tuple[ModelConfig, Dict[str, Any]]:
    """Pair validated settings with the document that supplied them."""
    api = _api_config()
    snapshot, error = api.read_config()
    if error and api.config_path().exists():
        return ModelConfig(diagnosis="ui_api_json_invalid"), snapshot
    return load_model_config(snapshot), snapshot


def deadline_seconds_for_config(config: Optional[ModelConfig] = None) -> float:
    """Deadline for one in-hook preflight phase.

    Precedence: AE_PREFLIGHT_DEADLINE_MS > Mode 3 ``max_deadline_ms`` >
    deprecated ``deadline_ms`` alias > mode default (7.2 s for Mode 3,
    6.0 s for Mode 2, 2.0 s otherwise). Everything is bounded by MIN/MAX_DEADLINE_SECONDS.
    For Mode 3 the env override is additionally capped at
    MODE3_HOOK_DEADLINE_SECONDS (7.2 s), so no external knob can push the
    hook past the host's budget; other modes keep the pre-existing 8.0 s
    ceiling. The deprecated ``deadline_ms`` path keeps its historical
    bound, and the detached worker still gets the full ``max_deadline_ms``
    budget.
    """
    mode3 = config is not None and config.mode == MODE_LOCAL
    if mode3:
        mode_default = MODE3_HOOK_DEADLINE_SECONDS
    elif config is not None and config.mode == MODE_CUSTOM:
        mode_default = MODE2_DEFAULT_DEADLINE_SECONDS
    else:
        mode_default = DEFAULT_DEADLINE_SECONDS
    raw = os.environ.get(ENV_DEADLINE_MS, "")
    if raw:
        try:
            value = float(raw) / 1000.0
        except ValueError:
            value = mode_default
    elif mode3 and config.max_deadline_ms > 0:
        value = min(config.max_deadline_ms / 1000.0,
                    MODE3_HOOK_DEADLINE_SECONDS)
    elif config is not None and config.deadline_ms > 0:
        value = config.deadline_ms / 1000.0
    else:
        value = mode_default
    if not math.isfinite(value):
        value = mode_default
    # Mode 3 must never exceed the hook budget, even via an env override.
    if mode3:
        value = min(value, MODE3_HOOK_DEADLINE_SECONDS)
    return min(max(value, MIN_DEADLINE_SECONDS), MAX_DEADLINE_SECONDS)


def mode3_provisioning_budget_seconds(
        config: Optional[ModelConfig] = None) -> float:
    """Full Mode 3 ceiling for the detached provisioning worker.

    ``max_deadline_ms`` is a ceiling for the whole operation, not an
    absolute hook timer: production's 30000 ms yields 30.0 s here while
    the hook still stops at 7.2 s. Other modes keep their phase deadline.
    """
    if config is not None and config.mode == MODE_LOCAL:
        return max(config.max_deadline_ms, 0) / 1000.0
    return deadline_seconds_for_config(config)


def deadline_seconds() -> float:
    """Backwards-compatible pilot deadline (Mode 0/2 default)."""
    return deadline_seconds_for_config()


class Deadline:
    """One monotonic deadline shared by catalog reads, connection,
    inference and validation inside a preflight phase."""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds

    def remaining(self) -> float:
        return max(0.0, self._end - time.monotonic())

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def timeout(self) -> float:
        """Socket timeout for the next call, capped for safety."""
        remaining = self.remaining()
        if remaining <= 0:
            raise PreflightError("timeout")
        return min(remaining, HTTP_TIMEOUT_CAP_SECONDS)


# ---------------------------------------------------------------------------
# Selection output contract (review 11)
# ---------------------------------------------------------------------------


@dataclass
class SelectionItem:
    id: str
    required: bool = True
    reason: str = ""


@dataclass
class Selection:
    decision: str
    items: List[SelectionItem] = field(default_factory=list)
    queries: List[str] = field(default_factory=list)
    reason: str = ""


def parse_selection(payload: Any) -> Selection:
    """Validate a selector payload against the output contract.

    Raises PreflightError for anything malformed: the caller falls
    back to Mode 0 rather than guessing (review 12).
    """
    if not isinstance(payload, dict):
        raise PreflightError("selection_invalid:not_an_object")
    decision = payload.get("decision")
    if decision not in SELECTION_DECISIONS:
        raise PreflightError("selection_invalid:decision")

    items: List[SelectionItem] = []
    raw_items = payload.get("items", [])
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list):
        raise PreflightError("selection_invalid:items")
    if decision == "selected":
        if not raw_items:
            raise PreflightError("selection_invalid:selected_without_items")
        if len(raw_items) > MAX_ITEMS:
            raise PreflightError("selection_invalid:too_many_items")
    for raw in raw_items:
        if not isinstance(raw, dict):
            raise PreflightError("selection_invalid:item")
        item_id = raw.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            raise PreflightError("selection_invalid:item_id")
        required = raw.get("required", True)
        if not isinstance(required, bool):
            raise PreflightError("selection_invalid:item_required")
        reason = raw.get("reason", "")
        if not isinstance(reason, str):
            reason = ""
        item_id = item_id.strip()
        # A looping selector may repeat an id: keep the first occurrence
        # (a repeat can only raise it to required) so it renders once.
        duplicate = next((i for i in items if i.id == item_id), None)
        if duplicate is not None:
            duplicate.required = duplicate.required or required
            continue
        items.append(
            SelectionItem(id=item_id, required=required, reason=reason[:120])
        )

    queries: List[str] = []
    raw_queries = payload.get("queries", [])
    if raw_queries is None:
        raw_queries = []
    if not isinstance(raw_queries, list):
        raise PreflightError("selection_invalid:queries")
    if decision == "lookup":
        if not raw_queries:
            raise PreflightError("selection_invalid:lookup_without_queries")
        if len(raw_queries) > MAX_LOOKUP_QUERIES:
            raise PreflightError("selection_invalid:too_many_queries")
        for query in raw_queries:
            if not isinstance(query, str) or not query.strip():
                raise PreflightError("selection_invalid:query")
            queries.append(query.strip()[:MAX_QUERY_CHARS])

    reason = payload.get("reason", "")
    if not isinstance(reason, str):
        reason = ""
    return Selection(decision=decision, items=items, queries=queries,
                     reason=reason[:200])


def parse_compact_local_selection(payload: Any,
                                  candidate_ids: List[str]) -> Selection:
    """Validate the compact Mode 3 output contract.

    The schema offers one ``id`` from the ranked candidates plus the
    literal ``"none"``. ``decision=selected`` with ``id=none`` is treated
    as abstain because the 270M model emits that shape in practice.
    """
    if not isinstance(payload, dict):
        raise PreflightError("selection_invalid:not_an_object")
    decision = payload.get("decision")
    if decision is not None and decision not in ("selected", "abstain"):
        raise PreflightError("selection_invalid:decision")
    if decision == "abstain":
        return Selection(decision="abstain")

    item_id = payload.get("id")
    if not isinstance(item_id, str) or not item_id.strip():
        raise PreflightError("selection_invalid:id")
    item_id = item_id.strip()
    if item_id == "none":
        return Selection(decision="abstain")
    if item_id not in candidate_ids:
        raise PreflightError("selection_invalid:id")
    return Selection(
        decision="selected",
        items=[SelectionItem(id=item_id, required=True)],
    )


def _compact_selection_schema(candidate_ids: List[str]) -> Dict[str, Any]:
    """Ollama structured-output schema bound to the ranked candidate ids."""
    return {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "enum": list(candidate_ids) + ["none"],
            },
        },
        "required": ["id"],
    }


def _compact_round_user(prompt: str, candidate_ids: List[str]) -> str:
    return (
        "Task: " + prompt[:300] + "\nCandidates:\n"
        + "\n".join(f"- {item}" for item in candidate_ids)
        + '\nAnswer with JSON: {"id":"<candidate id or none>"}'
    )


# ---------------------------------------------------------------------------
# Registry revision + item resolution (review 11/12)
# ---------------------------------------------------------------------------

_REGISTRY_SOURCES = (
    SCRIPT_DIR.parent / "skills" / "all-skills.json",
    REPO_ROOT / "plugin-catalog" / "catalog.json",
    REPO_ROOT / "plugin-catalog" / "mcp-servers.json",
)


def registry_revision() -> str:
    """Content revision of the catalog sources (size+mtime digest) so a
    host can detect source changes between selection and dispatch."""
    parts = []
    for path in _REGISTRY_SOURCES:
        try:
            stat = path.stat()
            parts.append(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}")
        except OSError:
            parts.append(f"{path.name}:missing")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:12]


def _allowed_skill_roots() -> List[Path]:
    roots = [REPO_ROOT.resolve()]
    override = os.environ.get("AGENT_SKILLS_DIR")
    if override:
        roots.append(Path(override).expanduser().resolve())
    return roots


def _file_under_roots(candidate: Path, roots: List[Path]) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return any(resolved.is_relative_to(root) for root in roots)


def api_revision() -> str:
    """Nonsecret file identity, shared with the private host bridge."""
    try:
        info = _api_config().config_path().stat()
        return f"{info.st_size}:{info.st_mtime_ns}"
    except OSError:
        return "missing"


def _host_tools(agent: str, event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Consume session-bound host observations, never a static tool catalog.

    OpenCode's supported tool.list surface is currently the only adapter
    supplying this private metadata. Other hosts fail closed for MCP delivery
    until their own session tool observation is demonstrated.
    """
    inventory = event.get("ae_host_inventory")
    if inventory is None:
        return []
    if (not isinstance(inventory, dict) or agent != "opencode"
            or inventory.get("host") != agent
            or not event.get("session_id")
            or inventory.get("session_id") != event["session_id"]
            or inventory.get("source") != "ctx.tool.list"
            or inventory.get("gateway") != "agent-enhancements"):
        print("[AgentEnhancements] preflight: host_inventory_invalid -> fallback", file=sys.stderr)
        return []
    observed = inventory.get("observed_at")
    if (type(observed) not in (float, int)
            or not 0 <= time.time() - observed <= MAX_DEADLINE_SECONDS + 1
            or inventory.get("api_revision") != api_revision()):
        print("[AgentEnhancements] preflight: host_inventory_stale -> fallback", file=sys.stderr)
        return []
    tools = inventory.get("tools")
    if not isinstance(tools, list):
        print("[AgentEnhancements] preflight: host_inventory_invalid (tools) -> fallback", file=sys.stderr)
        return []
    return [tool for tool in tools if isinstance(tool, dict)
            and isinstance(tool.get("name"), str)
            and tool.get("namespace") == "agent-enhancements"
            and tool.get("id") == f"agent-enhancements_{tool['name']}"
            and type(tool.get("codemode")) is bool
            and isinstance(tool.get("input_schema"), dict)]


def _server_tools(server: str, tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Match observed tool names using the shared gateway naming policy."""
    if not tools:
        return []
    api = _api_config()
    public_name = api.public_name
    config, _ = api.read_config()
    prefix = public_name(server, "")
    return [tool for tool in tools if tool["name"].startswith(prefix)
            and tool["name"] == public_name(server, tool["name"][len(prefix):])
            and api.tool_available(server, tool["name"][len(prefix):], config)]


def _tool_ref(tool: Dict[str, Any]) -> str:
    """Preserve the host's direct name or Code Mode namespace exactly."""
    if not tool["codemode"]:
        return tool["id"]
    name = tool["name"]
    access = "." + name if name.isidentifier() else "[" + json.dumps(name) + "]"
    return 'tools["agent-enhancements"]' + access


@dataclass
class ResolvedItem:
    """One validated package item (review 11 field table)."""

    id: str
    type: str
    ref: str
    delivery: str
    purpose: str
    note: str = ""
    required: bool = True


def _resolve_entry(entry: Dict[str, Any], required: bool,
                   tools: Optional[List[Dict[str, Any]]] = None) -> ResolvedItem:
    registry = _registry()
    entry_type = entry.get("type", "")
    purpose = (entry.get("description") or "").strip().split("\n")[0][:100]

    if entry_type == "skill":
        roots = _allowed_skill_roots()
        for key in ("source_path", "path"):
            value = entry.get(key) or ""
            if not value:
                continue
            candidate = (REPO_ROOT / value) if not value.startswith("/") else Path(value)
            if candidate.is_file() and _file_under_roots(candidate, roots):
                return ResolvedItem(
                    id=entry["id"], type="skill", ref=str(candidate),
                    delivery="direct_read", purpose=purpose,
                    note="read the SKILL.md before the related work",
                    required=required,
                )
        return ResolvedItem(
            id=entry["id"], type="skill", ref="", delivery="unavailable",
            purpose=purpose, note="skill file missing from this installation",
            required=required,
        )

    if entry_type == "plugin":
        if required:
            return ResolvedItem(
                id=entry["id"], type="plugin", ref="", delivery="unavailable",
                purpose=purpose, required=True,
                note="required plugin runtime entry point is not proven in this host session",
            )
        guide = entry.get("path") or ""
        candidate = (REPO_ROOT / guide) if guide else None
        if candidate and candidate.is_file() and _file_under_roots(candidate, [REPO_ROOT.resolve()]):
            return ResolvedItem(
                id=entry["id"], type="plugin", ref=str(candidate),
                delivery="direct_read", purpose=purpose,
                note=f"guide only ({entry.get('status', 'unknown')}); runtime "
                     "entry points follow the guide and host permissions",
                required=required,
            )
        return ResolvedItem(
            id=entry["id"], type="plugin", ref="", delivery="unavailable",
            purpose=purpose, note="plugin guide missing from this installation",
            required=required,
        )

    if entry_type == "mcp":
        api = _api_config()
        config, _ = api.read_config()
        state = api.server_state(str(entry.get("name", "")), config)
        observed = _server_tools(str(entry.get("name", "")), tools or [])
        if state.get("visible") and observed:
            return ResolvedItem(
                id=entry["id"], type="mcp", ref=", ".join(_tool_ref(tool) for tool in observed),
                delivery="callable", purpose=purpose,
                note="exact tools observed in this host session; calls retain gateway permission checks",
                required=required,
            )
        return ResolvedItem(
            id=entry["id"], type="mcp", ref="", delivery="unavailable",
            purpose=purpose,
            note="no exact tools proven in this host session",
            required=required,
        )

    if entry_type == "capability":
        return ResolvedItem(
            id=entry["id"], type="capability",
            ref=str(entry.get("usage", "")),
            delivery="callable", purpose=purpose,
            note="built-in; invoke through the documented usage line",
            required=required,
        )
    return ResolvedItem(
        id=str(entry.get("id", "")), type=entry_type, ref="",
        delivery="unavailable", purpose=purpose, note="unknown type",
        required=required,
    )


def _resolve_tool_id(item: SelectionItem, tools: List[Dict[str, Any]]) -> ResolvedItem:
    """Resolve an exact gateway tool name against this host's current view."""
    server, _, tool = item.id[len("tool:"):].partition("/")
    server = server.strip()
    tool = tool.strip()
    if not server or not tool or "/" in tool:
        raise PreflightError("selection_invalid:tool_id", item.id[:80])
    entry = _registry().find_entry(f"mcp:{server}")
    # CONTRACT 8.5: exact IDs only. The name surface would otherwise bind
    # tool:pdf/... to skill:pdf or tool:memory/... to capability:memory.
    if entry is not None and entry.get("id") != f"mcp:{server}":
        entry = None
    if entry is None:
        return ResolvedItem(
            id=item.id, type="tool", ref="", delivery="unavailable",
            purpose=f"tool {tool} on {server}",
            note="unknown MCP server", required=item.required,
        )
    resolved = _resolve_entry(entry, item.required, tools)
    if resolved.delivery == "unavailable":
        return ResolvedItem(
            id=item.id, type="tool", ref="", delivery="unavailable",
            purpose=f"tool {tool} on {server}", note=resolved.note,
            required=item.required,
        )
    match = next((observed for observed in _server_tools(server, tools)
                  if observed["name"] == tool), None)
    if match is None:
        return ResolvedItem(
            id=item.id, type="tool", ref="", delivery="unavailable",
            purpose=f"tool {tool} on {server}",
            note="exact tool absent from this host session", required=item.required,
        )
    return ResolvedItem(
        id=item.id, type="tool", ref=_tool_ref(match),
        delivery="callable", purpose=f"tool {tool} on {server} "
        f"({resolved.purpose[:60]})",
        note=resolved.note, required=item.required,
    )


def build_package(selection: Selection, *, agent: str = "",
                  event: Optional[Dict[str, Any]] = None) -> Tuple[List[ResolvedItem], List[str]]:
    """Resolve every selected ID to a canonical, readiness-checked item.

    Returns (package_items, unmet) where unmet lists required items
    that could not be verified - the caller falls back to Mode 0 when
    unmet is non-empty (review 12: required vs optional distinction).
    Optional items that fail are simply dropped, with a note.
    """
    registry = _registry()
    tools = _host_tools(agent, event or {})
    package: List[ResolvedItem] = []
    unmet: List[str] = []
    for item in selection.items:
        if item.id.startswith("tool:"):
            resolved = _resolve_tool_id(item, tools)
        else:
            entry = registry.find_entry(item.id)
            # CONTRACT 8.5: typed IDs resolve exactly. find_entry also serves
            # the CLI name surface (case-insensitive, untyped, cross-type),
            # which must never turn a wrong selector ID into another entry.
            if entry is not None and entry.get("id") != item.id:
                entry = None
            if entry is None:
                resolved = ResolvedItem(
                    id=item.id, type="unknown", ref="",
                    delivery="unavailable", purpose="",
                    note="id not found in the registry",
                    required=item.required,
                )
            else:
                resolved = _resolve_entry(entry, item.required, tools)
        if resolved.delivery == "unavailable":
            if item.required:
                unmet.append(f"{item.id} ({resolved.note})")
            continue
        package.append(resolved)
    return package, unmet


# ---------------------------------------------------------------------------
# Package rendering (review 7C / 11)
# ---------------------------------------------------------------------------


def render_package(items: List[ResolvedItem], revision: str,
                   budget: Optional[int] = None) -> str:
    """One compact render for the main agent inside the shared
    UserPromptSubmit slot (MAX_SKILL_CARDS). Shrink structured items,
    never serialized text: every required ID and reference is atomic.
    An oversized minimum package must take the ordinary Mode 0 fallback.
    """
    ctx_budget = _budget()
    limit = budget if budget is not None else ctx_budget.MAX_SKILL_CARDS

    def render(all_items: List[ResolvedItem], with_notes: bool,
               compact: bool = False) -> str:
        lines = [
            "AgentEnhancements preflight: selected capability package "
            f"(validated locally; registry rev {revision})."
        ]
        if compact:
            lines = [f"AgentEnhancements preflight: registry rev {revision}. "
                     "Read files before related work; use exact callable names."]
        for item in all_items:
            tag = "" if item.required else " (optional)"
            if compact:
                verb = "read" if item.delivery == "direct_read" else "use"
                lines.append(f"- {item.id} [{item.delivery}] {verb}: {item.ref}")
                continue
            lines.append(f"- {item.id} [{item.type}]{tag}: {item.purpose}")
            if item.delivery == "direct_read":
                lines.append(f"  read before related work: {item.ref}")
            elif item.delivery == "loaded":
                lines.append("  already active (natively linked)")
            else:  # callable
                lines.append(f"  use: {item.ref}")
                if with_notes and item.note:
                    lines.append(f"  note: {item.note[:110]}")
        if not compact:
            lines.append(
                "Everything else: ordinary tools. Detail pages stay on disk; "
                "the registry (registry.py show <id>) is unchanged."
            )
        return "\n".join(lines)

    remaining = list(items)
    for with_notes in (True, False):
        text = render(remaining, with_notes)
        if ctx_budget.approx_tokens(text) <= limit:
            return text
    for item in reversed(items):
        if not item.required:
            remaining.remove(item)
            if not remaining:
                return ""
            text = render(remaining, with_notes=False)
            if ctx_budget.approx_tokens(text) <= limit:
                return text
    text = render(remaining, with_notes=False, compact=True)
    if ctx_budget.approx_tokens(text) <= limit:
        return text
    raise PreflightError("package_budget_exceeded")


# ---------------------------------------------------------------------------
# Credential resolution: ui.api.json api_keys only
# ---------------------------------------------------------------------------


def resolve_api_key(config: ModelConfig, snapshot: Optional[Dict[str, Any]] = None) -> str:
    """Mode 2 key from ui.api.json ``api_keys[config.api_key_ref]``.

    One key per prompt, chosen by the shared credential pool (round-robin
    across the reference's keys, persisted across hook processes). Shell
    environment variables, keyrings, key files and model.json are never consulted; the key never enters
    the selector prompt or the main-agent context.
    """
    api = _api_config()
    if snapshot is None:
        snapshot, _ = api.read_config()
    return api.select_key_across_processes(config.api_key_ref, {
        "api_keys": snapshot.get("api_keys", {}),
    })


# ---------------------------------------------------------------------------
# Mode 2 custom inference clients (stdlib HTTP, no SDK dependency, no retries)
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the preflight origin was validated at config
    time and must not silently move (review 14, redirect bounds)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _is_loopback_url(url: str) -> bool:
    """True when ``url`` targets a loopback literal or ``localhost``."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    """No-redirect opener; loopback targets never use the env proxy.

    urllib does not bypass loopback for http_proxy without no_proxy, which
    would leak Mode 3 prompts to the proxy and break local readiness.
    """
    handlers: List[Any] = [_NoRedirectHandler()]
    if _is_loopback_url(url):
        handlers.insert(0, urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _request_json(url: str, headers: Dict[str, str], payload: Dict[str, Any],
                  timeout: float) -> Any:
    """Perform one bounded HTTP request in the selector transport process."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 **headers},
        method="POST",
    )
    opener = _build_opener(url)
    try:
        with opener.open(request, timeout=timeout) as response:
            limit = 1024 * 1024
            body = response.read(limit + 1)
            if len(body) > limit:
                raise PreflightError("response_too_large")
            return json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # A refused redirect surfaces here as a 30x code.
        raise PreflightError(f"http_{exc.code}") from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError) or (
                isinstance(reason, OSError) and "timed out" in str(reason)):
            raise PreflightError("timeout") from None
        raise PreflightError("network_error") from None
    except TimeoutError:
        raise PreflightError("timeout") from None
    except (ValueError, UnicodeError) as exc:
        raise PreflightError("invalid_response_json",
                             type(exc).__name__) from None


def _serve_http_request() -> None:
    """Exchange one private request over stdio and return only coded errors."""
    try:
        request = json.load(sys.stdin.buffer)
        result = {"response": _request_json(**request)}
    except PreflightError as exc:
        result = {"error": exc.code}
    except (OSError, ValueError, TypeError, RecursionError):
        result = {"error": "network_error"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


def _post_json(url: str, headers: Dict[str, str], payload: Dict[str, Any],
               timeout: float) -> Any:
    """Bound worker lifetime by the remaining deadline, including DNS and TLS."""
    request = json.dumps({"url": url, "headers": headers, "payload": payload,
                          "timeout": timeout}).encode("utf-8")
    try:
        # Authentication material travels through the private pipe. A timed-out
        # worker is killed and reaped by subprocess.run before fallback.
        worker = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--http-worker"],
            input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        raise PreflightError("timeout") from None
    except OSError:
        raise PreflightError("network_error") from None
    if worker.returncode:
        raise PreflightError("network_error")
    try:
        result = json.loads(worker.stdout)
    except (ValueError, UnicodeError, RecursionError):
        raise PreflightError("network_error") from None
    if isinstance(result, dict) and "response" in result:
        return result["response"]
    error = result.get("error") if isinstance(result, dict) else None
    raise PreflightError(error if isinstance(error, str) else "network_error")


def _extract_json_text(payload: Dict[str, Any]) -> str:
    """OpenAI Chat Completions / Anthropic Messages text extraction with
    explicit refusal detection (review 9 provider table)."""
    if not isinstance(payload, dict):
        raise PreflightError("invalid_response_shape")
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(message, dict):
            refusal = message.get("refusal")
            if isinstance(refusal, str) and refusal.strip():
                raise PreflightError("refusal")
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content
    content = payload.get("content")
    if isinstance(content, list) and content:
        text = "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if payload.get("stop_reason") == "refusal":
            raise PreflightError("refusal")
        if text.strip():
            return text
    raise PreflightError("empty_response")


def parse_json_payload(text: str) -> Any:
    """Strict-ish local JSON validation: fenced or bare (review 9,
    'validasi lokal penuh')."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise PreflightError("invalid_json")
    try:
        return json.loads(cleaned[start:end + 1])
    except ValueError as exc:
        raise PreflightError("invalid_json", type(exc).__name__) from None


def call_openai_compatible(endpoint: str, api_key: str, model: str,
                           system: str, user: str,
                           deadline: Deadline) -> Any:
    """Chat Completions on the configured base URL. Requests a strict
    json_schema response_format; a 400 (unsupported parameter on many
    OpenAI-compatible endpoints) triggers exactly ONE immediate
    compatibility re-issue without response_format - a protocol
    fallback inside the same round, never an automatic retry of a
    failed request (review 12: SDK auto-retry stays off)."""
    url = endpoint.rstrip("/") + "/chat/completions"
    base_messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    payload: Dict[str, Any] = {
        "model": model,
        "messages": base_messages,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "temperature": 0,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "capability_selection",
                "schema": _SELECTION_SCHEMA,
                "strict": True,
            },
        },
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        response = _post_json(url, headers, payload, deadline.timeout())
    except PreflightError as exc:
        if exc.code != "http_400":
            raise
        payload.pop("response_format")
        payload["messages"] = [
            {"role": "system", "content": system + " Output JSON only."},
            {"role": "user", "content": user},
        ]
        response = _post_json(url, headers, payload, deadline.timeout())
    return parse_json_payload(_extract_json_text(response))


def call_anthropic_compatible(endpoint: str, api_key: str, model: str,
                              system: str, user: str,
                              deadline: Deadline) -> Any:
    """Messages API on the configured base URL (append /v1/messages,
    mirroring the Anthropic SDK base-URL semantics). JSON is enforced
    through the prompt and validated locally in full (review 9)."""
    url = endpoint.rstrip("/") + "/v1/messages"
    payload = {
        "model": model,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "temperature": 0,
        "system": system + " Output JSON only.",
        "messages": [{"role": "user", "content": user}],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    response = _post_json(url, headers, payload, deadline.timeout())
    return parse_json_payload(_extract_json_text(response))


def call_ollama_compatible(endpoint: str, model: str, system: str, user: str,
                           deadline: Deadline, config: ModelConfig,
                           format_schema: Optional[Dict[str, Any]] = None) -> Any:
    """Ollama Chat API at /api/chat. JSON enforced through prompt and
    validated locally. No authentication required for local instance."""
    url = endpoint.rstrip("/") + "/api/chat"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system + " Output JSON only."},
            {"role": "user", "content": user},
        ],
        "options": {
            "temperature": 0,
            "num_predict": config.max_output_tokens,
            "num_ctx": config.context_length,
        },
        "keep_alive": config.keep_alive,
        "stream": False,
        "format": format_schema if format_schema is not None else "json",
    }
    headers = {"Content-Type": "application/json"}
    response = _post_json(url, headers, payload, deadline.timeout())
    # Ollama returns: {"model": "...", "message": {"role": "assistant", "content": "..."}, "done": true}
    if not isinstance(response, dict):
        raise PreflightError("invalid_response_shape")
    message = response.get("message")
    if not isinstance(message, dict):
        raise PreflightError("invalid_response_shape")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise PreflightError("empty_response")
    return parse_json_payload(content)


def call_model(config: ModelConfig, system: str, user: str,
               deadline: Deadline, api_key: str) -> Any:
    if config.mode == MODE_CUSTOM:
        if config.sdk == "openai":
            return call_openai_compatible(
                config.endpoint, api_key, config.model, system, user, deadline)
        if config.sdk == "anthropic":
            return call_anthropic_compatible(
                config.endpoint, api_key, config.model, system, user, deadline)
        raise PreflightError("mode2_settings_invalid:sdk")
    if config.mode == MODE_LOCAL:
        return call_ollama_compatible(
            config.endpoint, config.model, system, user, deadline, config)
    raise PreflightError("invalid_mode")


# ---------------------------------------------------------------------------
# Catalog view for the selector (review 8: compact catalog, staged access)
# ---------------------------------------------------------------------------


def _catalog_overview() -> str:
    registry = _registry()
    counts: Dict[str, int] = {}
    for entry in registry.load_all_entries():
        counts[entry["type"]] = counts.get(entry["type"], 0) + 1
    parts = [f"{count} {kind}s" for kind, count in sorted(counts.items())]
    return "Catalog: " + ", ".join(parts) + "."


def _cards_text(cards: List[Dict[str, Any]]) -> str:
    lines = []
    for card in cards:
        ready = card.get("ready", "unknown")
        blocker = f" - {card['blocker']}" if card.get("blocker") else ""
        lines.append(
            f"- {card['id']} [{card['type']}] "
            f"{(card.get('summary') or '')[:90]} (ready: {ready}{blocker})"
        )
    return "\n".join(lines)


def _round_one_user(prompt: str, candidates: Dict[str, Any]) -> str:
    return (
        "Task intent (bounded excerpt):\n"
        f"{prompt[:MAX_INTENT_CHARS]}\n\n"
        f"{_catalog_overview()}\n"
        "Initial candidate cards (ranked locally):\n"
        f"{_cards_text(candidates['cards'])}\n"
        "Answer with the JSON selection. Use decision=lookup with focused "
        "queries if these cards are not enough to decide."
    )


def _round_two_user(prompt: str, lookups: List[Dict[str, Any]]) -> str:
    sections = []
    for lookup in lookups:
        header = (f"Query {lookup['query'][:MAX_QUERY_CHARS]!r}: "
                  f"{lookup['matched']} matched, showing {lookup['sent']}"
                  + (", more available" if lookup.get("has_more") else ""))
        sections.append(header + "\n" + _cards_text(lookup["cards"]))
    return (
        "Task intent (bounded excerpt):\n"
        f"{prompt[:MAX_INTENT_CHARS]}\n\n"
        "Additional catalog cards you requested:\n"
        + "\n\n".join(sections)
        + "\n\nAnswer with the JSON selection (lookup is no longer "
          "available in this round)."
    )


def run_custom_selection(prompt: str, config: ModelConfig,
                         deadline: Deadline, api_key: str, *,
                         snapshot: Optional[Dict[str, Any]] = None) -> Selection:
    """Mode 2: at most two inference rounds, bounded catalog reads,
    every failure mapped to a PreflightError code."""
    # The selector gets intent, never credentials embedded in a prompt. Redact
    # before ranking/truncation so a credential cannot survive as a prefix or
    # reappear on the optional lookup round.
    redact = _api_config().redact
    prompt = redact(prompt, snapshot)
    if api_key:
        prompt = prompt.replace(api_key, "[redacted]")
    prompt = prompt[:MAX_INTENT_CHARS]
    registry = _registry()
    candidates = registry.paged_search(prompt, limit=MAX_SEARCH_HINTS)
    user = _round_one_user(prompt, candidates)
    for round_no in range(MAX_INFERENCE_ROUNDS):
        if deadline.expired:
            raise PreflightError("timeout")
        payload = call_model(config, SELECTOR_SYSTEM, user, deadline, api_key)
        if deadline.expired:
            raise PreflightError("timeout")
        selection = parse_selection(payload)
        if selection.decision != "lookup":
            return selection
        if round_no == MAX_INFERENCE_ROUNDS - 1:
            # A second lookup request cannot be served: unresolved.
            raise PreflightError("lookup_round_exceeded")
        lookups = []
        for query in selection.queries:
            if deadline.expired:
                raise PreflightError("timeout")
            lookups.append(registry.paged_search(query, limit=5))
        user = _round_two_user(prompt, lookups)
    raise PreflightError("lookup_round_exceeded")  # unreachable guard


def run_local_selection(prompt: str, config: ModelConfig,
                        deadline: Deadline, *,
                        snapshot: Optional[Dict[str, Any]] = None) -> Selection:
    """Mode 3: one compact Ollama round over the top ranked candidate ids.

    A CPU-only 270M model needs a short prompt and a schema-bound answer;
    the full two-round catalog protocol is too slow and too ambiguous for
    it. Every failure still maps to a PreflightError code.
    """
    # The selector gets intent, never credentials embedded in a prompt.
    redact = _api_config().redact
    prompt = redact(prompt, snapshot)[:MAX_INTENT_CHARS]
    registry = _registry()
    candidates = registry.paged_search(prompt, limit=MODE3_MAX_CANDIDATES)
    cards = candidates.get("cards") if isinstance(candidates, dict) else None
    ids = [card["id"] for card in (cards or [])
           if isinstance(card, dict) and isinstance(card.get("id"), str)]
    if not ids:
        # Nothing local to offer; calling the model would only burn latency.
        return Selection(decision="abstain", reason="no_candidates")

    if deadline.expired:
        raise PreflightError("timeout")
    compact_config = replace(
        config,
        max_output_tokens=min(config.max_output_tokens,
                              MODE3_MAX_OUTPUT_TOKENS),
    )
    payload = call_ollama_compatible(
        config.endpoint, config.model, MODE3_SELECTOR_SYSTEM,
        _compact_round_user(prompt, ids), deadline, compact_config,
        format_schema=_compact_selection_schema(ids),
    )
    if deadline.expired:
        raise PreflightError("timeout")
    return parse_compact_local_selection(payload, ids)


def run_native_selection(prompt: str, config: ModelConfig,
                         deadline: Deadline, *,
                         snapshot: Optional[Dict[str, Any]] = None) -> Selection:
    """Mode 1: native - the host agent's own model selects.

    AE makes no selector call of its own. preflight_context renders the
    bounded candidate cards (the Mode 0 render) and the host model picks
    from them inside its normal turn, so Mode 1 never injects less
    guidance than Mode 0 and never adds network egress.
    """
    return Selection(decision="native", items=[], queries=[],
                     reason="native mode: host agent selects from cards")


def mode3_fast_readiness(config: ModelConfig) -> ProvisionResult:
    """Fast Mode 3 readiness check used when mode3_auto_provision is
    unavailable.

    Runs on the prompt path, so it never installs, starts a service or
    pulls a model (that is the detached lifecycle worker's job): one
    loopback ``/api/tags`` read with a 0.5 s timeout decides readiness.
    """
    if not _valid_ollama_endpoint(config.endpoint):
        return ProvisionResult(False, "invalid endpoint (non-loopback)")
    try:
        tags_url = config.endpoint.rstrip("/") + "/api/tags"
        opener = _build_opener(tags_url)
        with opener.open(tags_url, timeout=0.5) as response:
            data = json.loads(response.read(1024 * 1024).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - readiness is advisory
        return ProvisionResult(False, f"service unavailable: {type(exc).__name__}")
    models = data.get("models", []) if isinstance(data, dict) else []
    names = {item.get("name", "") for item in models if isinstance(item, dict)}
    wanted = config.model
    if wanted in names or (":" not in wanted and f"{wanted}:latest" in names):
        return ProvisionResult(True, f"Ollama ready with model {wanted}")
    return ProvisionResult(False, f"model {wanted} not available")


def provision_ollama_if_needed(config: ModelConfig) -> ProvisionResult:
    """Explicit Mode 3 provisioning: start the service and pull the model.

    Blocking (a pull may take minutes), so it is for setup and the CLI,
    never the prompt path: preflight_context uses the non-blocking
    ``mode3_fast_readiness`` and leaves provisioning to the detached
    lifecycle worker. Idempotent - safe to call multiple times.
    """
    import subprocess
    import shutil
    import time

    endpoint = config.endpoint
    model = config.model

    # Never start, probe or pull against a non-loopback origin.
    if not _valid_ollama_endpoint(endpoint):
        return ProvisionResult(False, f"Invalid endpoint (non-loopback): {endpoint}")

    # Check if ollama binary exists
    ollama_path = shutil.which("ollama")
    if not ollama_path:
        return ProvisionResult(False, "Ollama not installed. Install from https://ollama.com")

    # Check if service is running
    try:
        import urllib.request
        import json as json_module
        response = urllib.request.urlopen(f"{endpoint}/api/tags", timeout=2)
        if response.status != 200:
            raise Exception("Ollama service not responding")
    except Exception:
        # Try to start ollama serve
        try:
            subprocess.Popen([ollama_path, "serve"],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,
                           start_new_session=True)
            # Wait for service to start
            for _ in range(10):
                time.sleep(0.5)
                try:
                    urllib.request.urlopen(f"{endpoint}/api/tags", timeout=1)
                    break
                except Exception:
                    continue
            else:
                return ProvisionResult(False, "Failed to start Ollama service")
        except Exception as e:
            return ProvisionResult(False, f"Failed to start Ollama: {e}")

    # Check if model exists, pull if needed
    try:
        import urllib.request
        import json as json_module
        req = urllib.request.Request(f"{endpoint}/api/tags")
        response = urllib.request.urlopen(req, timeout=5)
        data = json_module.loads(response.read().decode())
        models = data.get("models", [])
        model_names = [m.get("name", "") for m in models]

        if model not in model_names:
            # Pull the model
            pull_payload = {"name": model, "stream": False}
            pull_req = urllib.request.Request(
                f"{endpoint}/api/pull",
                data=json_module.dumps(pull_payload).encode(),
                headers={"Content-Type": "application/json"}
            )
            pull_response = urllib.request.urlopen(pull_req, timeout=300)  # 5 min timeout
            pull_data = json_module.loads(pull_response.read().decode())
            if pull_data.get("status") != "success":
                return ProvisionResult(False, f"Failed to pull model {model}: {pull_data}")
    except Exception as e:
        return ProvisionResult(False, f"Model provisioning failed: {e}")

    return ProvisionResult(True, f"Ollama ready with model {model}")


def _mode3_readiness(config: ModelConfig) -> ProvisionResult:
    """The one Mode 3 readiness seam on the prompt path (non-blocking).

    Uses the enhanced provisioner (cached /api/tags check that hands a
    missing service or model to background provisioning) when it imports,
    otherwise the stdlib ``mode3_fast_readiness`` check.
    """
    if _mode3_available():
        mode3 = _get_mode3_auto_provision()
        return mode3['ensure_model_ready_for_preflight'](
            config, auto_install=config.auto_install)
    return mode3_fast_readiness(config)


def _diagnose(message: str) -> None:
    """Bounded stderr diagnosis; stdout is the context channel on
    OpenCode/Hermes and must stay clean (review 12)."""
    message = " ".join(message.split())[:200]
    print(f"[AgentEnhancements] preflight: {message}", file=sys.stderr)


def preflight_context(
    agent: str,
    prompt: str,
    event: Dict[str, Any],
    fallback: Callable[[str, str], str],
) -> PreflightResult:
    """The one entry point runtime.py calls on UserPromptSubmit.

    Never raises: any failure returns the Mode 0 render (the caller's
    legacy ``skill_context``) with a diagnosis. Memory effects stay in
    runtime.py and run exactly once regardless of the mode.
    """
    # Set current host for registry host-scoped filtering
    registry = _registry()
    if hasattr(registry, 'set_current_host'):
        registry.set_current_host(agent)

    config, snapshot = _read_model_snapshot()
    if config.diagnosis:
        _diagnose(f"preflight config rejected ({config.diagnosis}); running Mode 0")
    if config.mode == MODE_DISABLED:
        # Notify lifecycle of mode 0 (no-op safe)
        _notify_lifecycle_mode_change(0, config, snapshot)
        return PreflightResult(
            context=fallback(agent, prompt),
            requested_mode=MODE_DISABLED,
            effective_mode=MODE_DISABLED,
            fallback_reason=config.diagnosis,
        )

    try:
        revision = registry_revision()
        # Notify lifecycle of mode change (for all modes)
        _notify_lifecycle_mode_change(config.mode, config, snapshot)

        # Mode 1: Native (host agent model) - routes to host agent's model
        # Mode 2: Custom endpoint
        # Mode 3: Local Ollama (auto-provisions)
        if config.mode == MODE_NATIVE:
            # Mode 1: no AE selector call. The host agent's own model picks
            # from the bounded candidate cards (the Mode 0 render), so Mode 1
            # never injects less guidance than Mode 0 and adds no egress.
            deadline = Deadline(deadline_seconds_for_config(config))
            run_native_selection(prompt, config, deadline, snapshot=snapshot)
            return PreflightResult(
                context=fallback(agent, prompt),
                requested_mode=MODE_NATIVE,
                effective_mode=MODE_NATIVE,
            )
        if config.mode == MODE_CUSTOM:
            deadline = Deadline(deadline_seconds_for_config(config))
            # Mode 2: Custom endpoint
            api_key = resolve_api_key(config, snapshot)
            if not api_key:
                raise PreflightError("api_key_unavailable")
            selection = run_custom_selection(prompt, config, deadline, api_key,
                                             snapshot=snapshot)
        elif config.mode == MODE_LOCAL:
            # Mode 3: readiness first; the selection budget starts after it,
            # so a slow /api/tags check cannot consume the model's deadline.
            # Ensure worker is running for background provisioning
            _ensure_lifecycle_worker(config)

            provision_result = _mode3_readiness(config)
            if not provision_result.success:
                raise PreflightError("ollama_provision_failed",
                                     provision_result.message)

            deadline = Deadline(deadline_seconds_for_config(config))
            selection = run_local_selection(prompt, config, deadline, snapshot=snapshot)
        else:
            raise PreflightError("invalid_mode")

        if selection.decision == "abstain":
            return PreflightResult(
                context="", requested_mode=config.mode,
                effective_mode=config.mode,
            )
        if selection.decision == "unresolved":
            raise PreflightError("selection_unresolved", selection.reason[:80])

        items, unmet = build_package(selection, agent=agent, event=event)
        if unmet:
            raise PreflightError(
                "required_capability_unavailable",
                "; ".join(unmet)[:160],
            )
        if not items:
            # selected with zero usable items behaves like abstain
            return PreflightResult(
                context="", requested_mode=config.mode,
                effective_mode=config.mode,
            )
        if registry_revision() != revision:
            raise PreflightError("registry_changed")
        if deadline.expired:
            raise PreflightError("timeout")
        context = render_package(items, revision)
        _host_tools(agent, event)
        if registry_revision() != revision:
            raise PreflightError("registry_changed")
        if deadline.expired:
            raise PreflightError("timeout")
        # Mark the local model as loaded only after a successful Mode 3 render.
        if config.mode == MODE_LOCAL:
            _touch_lifecycle_used(config)
        return PreflightResult(
            context=context,
            requested_mode=config.mode,
            effective_mode=config.mode,
        )
    except PreflightError as exc:
        _diagnose(
            f"mode {config.mode} -> 0 fallback ({exc.code})"
        )
        return PreflightResult(
            context=fallback(agent, prompt),
            requested_mode=config.mode,
            effective_mode=MODE_DISABLED,
            fallback_reason=exc.code,
        )
    except Exception as exc:  # noqa: BLE001 - the hook must never fail
        _diagnose(f"mode {config.mode} -> 0 fallback "
                  f"({type(exc).__name__})")
        return PreflightResult(
            context=fallback(agent, prompt),
            requested_mode=config.mode,
            effective_mode=MODE_DISABLED,
            fallback_reason=type(exc).__name__,
        )


# ---------------------------------------------------------------------------
# Mode 3 lifecycle integration helpers
# ---------------------------------------------------------------------------

def _notify_lifecycle_mode_change(mode: int, config: Any = None, snapshot: Optional[Dict[str, Any]] = None) -> None:
    """Notify lifecycle module of mode change. No-op if lifecycle not available."""
    try:
        notify = _get_mode3_lifecycle().get('notify_mode_change')
        if notify:
            notify(mode, config, snapshot)
    except Exception:
        pass  # Lifecycle failure must never affect preflight output


def _ensure_lifecycle_worker(config: Any) -> None:
    """Ensure background worker is running for Mode 3. No-op if lifecycle not available."""
    try:
        ensure_worker = _get_mode3_lifecycle().get('ensure_worker')
        if ensure_worker:
            ensure_worker(config)
    except Exception:
        pass  # Worker failure must never affect preflight output


def _touch_lifecycle_used(config: Any) -> None:
    """Mark model as loaded after successful package render. No-op if lifecycle not available."""
    try:
        touch_used = _get_mode3_lifecycle().get('touch_used')
        if touch_used:
            touch_used(config)
    except Exception:
        pass  # Lifecycle failure must never affect preflight output


def status_report() -> Dict[str, Any]:
    """Redacted, doctor-friendly summary of the preflight config."""
    config, snapshot = _read_model_snapshot()
    report: Dict[str, Any] = {
        "config_file": str(model_config_path()),
        "requested_mode": config.mode,
        "effective_mode": config.mode if not config.diagnosis else MODE_DISABLED,
        "diagnosis": config.diagnosis,
    }
    if config.mode == MODE_NATIVE and not config.diagnosis:
        # Mode 1: Native - uses host agent's model automatically
        report["note"] = "uses host agent's model automatically"
    elif config.mode == MODE_CUSTOM and not config.diagnosis:
        report["endpoint"] = config.endpoint
        report["sdk"] = config.sdk
        report["model"] = config.model
        report["api_key_ref"] = config.api_key_ref
        report["api_key_present"] = bool(snapshot.get("api_keys", {}).get(config.api_key_ref))
        if not report["api_key_present"]:
            report["effective_mode"] = MODE_DISABLED
            report["diagnosis"] = "api_key_unavailable"
    elif config.mode == MODE_LOCAL and not config.diagnosis:
        report["provider"] = config.provider
        report["endpoint"] = config.endpoint
        report["model"] = config.model
        report["device"] = config.device
        report["context_length"] = config.context_length
        report["max_output_tokens"] = config.max_output_tokens
        report["auto_install"] = config.auto_install if hasattr(config, 'auto_install') else False

        # Live readiness (one loopback /api/tags read, 0.5 s): in-process
        # monitor state is empty in a fresh doctor/status process.
        readiness = mode3_fast_readiness(config)
        report["ready"] = readiness.success
        report["readiness"] = readiness.message
        try:
            state = _get_mode3_lifecycle().get("read_state", lambda: {})()
        except Exception:  # noqa: BLE001 - status is advisory
            state = {}
        pid = state.get("worker_pid") if isinstance(state, dict) else None
        alive = False
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        report["lifecycle_worker"] = {
            "running": alive,
            "model_loaded": bool(isinstance(state, dict) and state.get("ae_loaded")),
        }
    return report


if __name__ == "__main__":  # pragma: no cover - subprocess and manual inspection
    if sys.argv[1:] == ["--http-worker"]:
        _serve_http_request()
        raise SystemExit(0)

    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", choices=["claude-code", "codex", "opencode",
                                          "hermes"])
    parser.add_argument("prompt")
    parser.add_argument("--mode", type=int, choices=list(VALID_MODES), default=None,
                        help="Override the configured mode for this run "
                             "(0=disabled, 1=native, 2=custom endpoint, "
                             "3=local Ollama); other settings still come "
                             "from ui.api.json")
    parser.add_argument("--status", action="store_true",
                        help="Print the redacted configuration status and exit")
    args = parser.parse_args()
    if args.status:
        print(json.dumps(status_report(), indent=2))
        raise SystemExit(0)
    if args.mode is not None:
        _real_snapshot = _read_model_snapshot

        def _read_model_snapshot():  # noqa: F811 - manual CLI override only
            _, snapshot = _real_snapshot()
            document = dict(snapshot)
            section = document.get("preflight")
            document["preflight"] = {**(section if isinstance(section, dict) else {}),
                                     "mode": args.mode}
            return load_model_config(document), snapshot

    def _manual_fallback(agent: str, prompt: str) -> str:
        sys.path.insert(0, str(SCRIPT_DIR))
        try:
            from runtime import skill_context
            return skill_context(agent, prompt)
        except Exception as exc:  # noqa: BLE001 - manual inspection only
            return f"(mode 0 cards unavailable: {type(exc).__name__})"

    result = preflight_context(args.agent, args.prompt, {},
                               fallback=_manual_fallback)
    print(json.dumps({
        "context": result.context,
        "requested_mode": result.requested_mode,
        "effective_mode": result.effective_mode,
        "fallback_reason": result.fallback_reason,
    }, indent=2))
