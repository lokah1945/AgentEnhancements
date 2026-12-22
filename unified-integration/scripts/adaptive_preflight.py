#!/usr/bin/env python3
"""Adaptive preflight capability selection (CONTRACT 8.5).

Mode 0 is the original baseline; Modes 1, 2 and 3 run ONE identical
pipeline and differ only in which model makes the selection function call:

  Mode 0  disabled/missing config - the registry candidate cards loader
          (runtime.skill_context) runs unchanged. No credentials are read,
          no SDK is imported, no network call is made.
  Mode 1  native - the host agent's own model (Claude Code, Codex, OpenCode,
          Hermes, ...) calls the MCP tool ae_select_capabilities itself.
  Mode 2  custom HTTPS endpoint ("preflight_mode2", OpenAI-compatible or
          Anthropic-compatible) calls the function select_capabilities.
  Mode 3  local model via a loopback Ollama ("preflight_mode3") calls the
          function select_capabilities.

The shared pipeline (run_selection_pipeline):

  1. intent   redacted (api_config.redact + the Mode 2 key), bounded to
              MAX_INTENT_CHARS
  2. C        registry.paged_search(intent, limit=CANDIDATE_LIMIT), scoped
              to the host; persisted atomically (0600 file, 0700 directory)
              under state_root()/preflight/candidate-sets/<token>.json with
              a 2 h TTL, pruned and capped on every write
  3. function ONE definition, select_capabilities {decision: selected |
              abstain, ids: <= MAX_SELECTED ids from C, reason}
  4. backend  select(intent, candidates, tool_def, deadline) -> arguments
              (Modes 2/3), or the host model's own call (Mode 1)
  5. validate one parser (parse_selection) for every mode
  6. deliver  build_package (every selected id is required; one
              undeliverable id means Mode 0) and render_package (400 tokens,
              registry-revision re-check)
  7. result   Modes 2/3 inject the package, abstain injects nothing; Mode 1
              injects the cards plus a directive and the package is the tool
              result of host_selection()

The selector never executes anything. Every failure path - invalid
settings, timeout, invalid arguments, id outside C, unavailable capability,
missing key - falls back to Mode 0 for that turn, the effective mode is
reported, and a local diagnosis goes to stderr (never stdout, which
OpenCode/Hermes use as the context channel). The hook never raises.

Configuration: the private ui.api.json (api_config.config_path()):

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
                        "model": "qwen3:0.6b"}

Settings may also sit directly in "preflight" (legacy layout); the
mode-specific section wins. Mode 2 settings are validated when loaded
(HTTPS origin without credentials or fragment, sdk, model, key reference,
no redirects); Mode 3 accepts only a loopback endpoint. The Mode 2 key is
api_keys[api_key_ref] of the same file. No environment variable, keyring,
key file or legacy model.json is consulted at runtime.

Deadlines are backend latency parameters, not pipeline differences: Mode 1
2 s (no model call), Mode 2 6 s, Mode 3 15 s (deadline_ms / max_deadline_ms
or AE_PREFLIGHT_DEADLINE_MS override). Late results are discarded.

The rendered package shares the UserPromptSubmit injection slot with the
legacy cards (context_budget.MAX_SKILL_CARDS, 400 tokens): on success the
candidate cards are replaced, never stacked.
"""

from __future__ import annotations

import hashlib
import ipaddress
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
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

#: Mode 1 has no model call in the hook (render + persist only), so its
#: latency parameter is small.
MODE1_DEADLINE_SECONDS = 2.0

# Shared pipeline parameters: identical for Modes 1, 2 and 3.
MAX_INTENT_CHARS = 2_000
#: Size of the candidate set C.
CANDIDATE_LIMIT = 8
#: Cards fetched from the registry (3x) so C still fills after the
#: deliverability filter.
CANDIDATE_FETCH_LIMIT = 3 * CANDIDATE_LIMIT
#: Most ids one selection may deliver.
MAX_SELECTED = 3
MAX_REASON_CHARS = 120
CANDIDATE_SET_TTL_SECONDS = 2 * 60 * 60
CANDIDATE_SET_MAX_ENTRIES = 256
#: Mode 2 output cap (a tool call is a few dozen tokens; reasoning models
#: need headroom).
MAX_OUTPUT_TOKENS = 500
# Per-request socket timeout ceiling. The Deadline already bounds every
# call; this only guards against a mis-sized deadline, so it must not be
# shorter than the longest selector deadline (Mode 3 allows up to 30 s).
HTTP_TIMEOUT_CAP_SECONDS = 30.0

#: Mode 3 (local Ollama) in-hook selection budget. Every host adapter's hook
#: timeout is 20 s (native-integration HOOK_TIMEOUT_SECONDS, the Hermes and
#: OpenCode plugins), which leaves room for readiness, validation and render.
MODE3_HOOK_DEADLINE_SECONDS = 15.0
#: Maximum deadline seconds for the detached Mode 3 worker (full budget).
MODE3_MAX_DEADLINE_SECONDS = 30.0
#: Deprecated alias kept for callers written against the older constant name.
MODE3_DEADLINE_SECONDS = MODE3_HOOK_DEADLINE_SECONDS
MODE3_KEEP_ALIVE = -1
MODE3_DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
MODE3_DEFAULT_MODEL = "qwen3:0.6b"
#: A select_capabilities call with MAX_SELECTED typed ids needs ~60-90 output
#: tokens (measured); smaller configured values are lifted to this minimum.
MODE3_MIN_OUTPUT_TOKENS = 128
MODE3_DEFAULT_OUTPUT_TOKENS = 128
#: The shared prompt (system + tool schema + up to MAX_INTENT_CHARS of intent
#: + CANDIDATE_LIMIT cards) measures 600-800 tokens with short intents and
#: more with long ones; a smaller num_ctx would silently truncate it.
MODE3_MIN_CONTEXT_LENGTH = 2048
MODE3_DEVICES = ("cpu", "gpu", "auto")

ENV_DEADLINE_MS = "AE_PREFLIGHT_DEADLINE_MS"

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
    #: Ollama ``think`` flag (False disables reasoning so the token budget
    #: goes to the function call).
    think: bool = False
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
                max_output_tokens=max(self.max_output_tokens
                                      or MODE3_DEFAULT_OUTPUT_TOKENS,
                                      MODE3_MIN_OUTPUT_TOKENS),
                deadline_ms=self.deadline_ms,
                max_deadline_ms=self.max_deadline_ms,
                idle_threshold=self.idle_threshold,
                keep_alive=self.keep_alive,
                think=self.think,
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
      "preflight_mode3": { "provider": "ollama", "endpoint": "...", "model": "...", "device": "cpu", "context_length": 1024, "max_output_tokens": 128, "max_deadline_ms": 30000, "idle_threshold": 15, "keep_alive": -1 }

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
    think = preflight_doc.get("think", False)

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
            think = mode3_doc.get("think", think)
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
        # A tool call needs more than the legacy 24-32 tokens: lift low values.
        max_output_tokens=_int_field(max_output_tokens,
                                     MODE3_DEFAULT_OUTPUT_TOKENS,
                                     MODE3_MIN_OUTPUT_TOKENS, 8192),
        deadline_ms=(deadline_ms if type(deadline_ms) is int
                     and deadline_ms > 0 else 0),
        max_deadline_ms=(max_deadline_ms if type(max_deadline_ms) is int
                         and max_deadline_ms >= 0 else 0),
        idle_threshold=_int_field(idle_threshold, 15, 1, 1440),
        keep_alive=(keep_alive if isinstance(keep_alive, (int, str))
                    and not isinstance(keep_alive, bool) else MODE3_KEEP_ALIVE),
        think=think if isinstance(think, bool) else False,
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
    deprecated ``deadline_ms`` alias > mode default (15.0 s for Mode 3,
    6.0 s for Mode 2, 2.0 s otherwise). Everything is bounded by MIN/MAX_DEADLINE_SECONDS.
    For Mode 3 the env override is additionally capped at
    MODE3_HOOK_DEADLINE_SECONDS (15.0 s), so no external knob can push the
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
    elif config is not None and config.mode == MODE_NATIVE:
        mode_default = MODE1_DEADLINE_SECONDS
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
    return min(max(value, MIN_DEADLINE_SECONDS),
                    MODE3_HOOK_DEADLINE_SECONDS if mode3 else MAX_DEADLINE_SECONDS)


def mode3_provisioning_budget_seconds(
        config: Optional[ModelConfig] = None) -> float:
    """Full Mode 3 ceiling for the detached provisioning worker.

    ``max_deadline_ms`` is a ceiling for the whole operation, not an
    absolute hook timer: production's 30000 ms yields 30.0 s here while
    the hook still stops at 15.0 s. Other modes keep their phase deadline.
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


# ---------------------------------------------------------------------------
# The ONE selection function (shared by Modes 1, 2 and 3)
# ---------------------------------------------------------------------------

#: Name of the function every selector model calls (Mode 2 / Mode 3 backends
#: pass it as a function tool; in Mode 1 the host model calls the MCP tool
#: HOST_SELECTION_TOOL, which carries the same arguments plus a token).
SELECTION_FUNCTION = "select_capabilities"
HOST_SELECTION_TOOL = "ae_select_capabilities"
SELECTION_DECISIONS = ("selected", "abstain")

#: Rules shared word for word by the selector system instruction (Modes 2/3)
#: and the host directive (Mode 1).
_SELECTION_RULES = (
    f'either decision "selected" and ids (at most {MAX_SELECTED}, most '
    "important first, only ids from the candidate list) that the task "
    'actually needs, or decision "abstain" and ids [] when ordinary tools '
    f"are enough, plus a short reason (at most {MAX_REASON_CHARS} characters)"
)

SELECTION_DESCRIPTION = (
    "Choose the AgentEnhancements capabilities this task needs from the "
    "candidate list, or abstain when ordinary tools are enough."
)

#: One system instruction for every selector backend.
SELECTOR_SYSTEM = (
    "You are the capability selector for AgentEnhancements. You cannot "
    "execute anything; you only choose capabilities. Given a task and a "
    f"list of candidate capability ids, call the function {SELECTION_FUNCTION} "
    f"exactly once with {_SELECTION_RULES}. Do not answer in prose."
)


@dataclass
class SelectionItem:
    id: str
    required: bool = True
    reason: str = ""


@dataclass
class Selection:
    decision: str
    items: List[SelectionItem] = field(default_factory=list)
    reason: str = ""


def selection_parameters(candidate_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """The one JSON schema for the selection arguments.

    Deliberately flat so sub-1B local models can fill it: a decision, up to
    MAX_SELECTED ids and a short reason. ``candidate_ids`` binds the id enum
    to the stored candidate set; without it (host tool definition) ids are
    plain strings and membership is enforced at validation.
    """
    id_schema: Dict[str, Any] = {"type": "string"}
    if candidate_ids is not None:
        id_schema["enum"] = list(candidate_ids)
    return {
        "type": "object",
        "properties": {
            "decision": {
                "type": "string",
                "enum": list(SELECTION_DECISIONS),
                "description": "selected, or abstain when no candidate is needed",
            },
            "ids": {
                "type": "array",
                "items": id_schema,
                "maxItems": MAX_SELECTED,
                "uniqueItems": True,
                "description": "candidate ids to deliver, empty when abstaining",
            },
            "reason": {
                "type": "string",
                "maxLength": MAX_REASON_CHARS,
                "description": "short justification",
            },
        },
        "required": ["decision"],
        "additionalProperties": False,
    }


def selection_tool_definition(candidate_ids: List[str]) -> Dict[str, Any]:
    """The function definition handed to every in-process backend."""
    return {
        "name": SELECTION_FUNCTION,
        "description": SELECTION_DESCRIPTION,
        "parameters": selection_parameters(candidate_ids),
    }


def host_selection_tool_definition() -> Dict[str, Any]:
    """MCP tool definition for Mode 1 (the host model makes the call).

    The ``inputSchema`` is the shared selection schema plus a required
    ``candidate_set`` token; ids are plain strings and membership in the
    stored candidate set is enforced by :func:`host_selection`.
    """
    schema = selection_parameters(None)
    schema["properties"] = {
        "candidate_set": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": "candidate_set token printed with the preflight cards",
        },
        **schema["properties"],
    }
    schema["required"] = ["candidate_set", "decision"]
    return {
        "name": HOST_SELECTION_TOOL,
        "description": (
            SELECTION_DESCRIPTION + " Pass the candidate_set token from the "
            "AgentEnhancements preflight cards. Returns the validated "
            "capability package."
        ),
        "inputSchema": schema,
    }


def parse_selection(arguments: Any, candidate_ids: List[str]) -> Selection:
    """The one validator for every mode.

    Raises PreflightError for anything malformed (decision enum; ids unique
    strings, each in the candidate set, at most MAX_SELECTED; bounded
    reason; no unknown fields): the caller falls back to Mode 0 rather
    than guessing.
    """
    if not isinstance(arguments, dict):
        raise PreflightError("selection_invalid:not_an_object")
    if set(arguments) - {"decision", "ids", "reason"}:
        raise PreflightError("selection_invalid:unexpected_field")
    decision = arguments.get("decision")
    if decision not in SELECTION_DECISIONS:
        raise PreflightError("selection_invalid:decision")
    ids = arguments.get("ids", [])
    if ids is None:
        ids = []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise PreflightError("selection_invalid:ids")
    if len(ids) > MAX_SELECTED:
        raise PreflightError("selection_invalid:too_many_ids")
    if len(set(ids)) != len(ids):
        raise PreflightError("selection_invalid:duplicate_ids")
    allowed = set(candidate_ids)
    for item_id in ids:
        if item_id not in allowed:
            raise PreflightError("selection_invalid:id_not_in_candidates",
                                 item_id[:80])
    if decision == "selected" and not ids:
        raise PreflightError("selection_invalid:selected_without_ids")
    if decision == "abstain" and ids:
        raise PreflightError("selection_invalid:abstain_with_ids")
    reason = arguments.get("reason", "")
    if not isinstance(reason, str) or len(reason) > MAX_REASON_CHARS:
        raise PreflightError("selection_invalid:reason")
    return Selection(
        decision=decision,
        items=[SelectionItem(id=item_id, required=True) for item_id in ids],
        reason=reason,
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
                  event: Optional[Dict[str, Any]] = None,
                  tools: Optional[List[Dict[str, Any]]] = None) -> Tuple[List[ResolvedItem], List[str]]:
    """Resolve every selected ID to a canonical, readiness-checked item.

    Returns (package_items, unmet) where unmet lists required items
    that could not be verified - the caller falls back to Mode 0 when
    unmet is non-empty (review 12: required vs optional distinction).
    Optional items that fail are simply dropped, with a note.
    """
    registry = _registry()
    if tools is None:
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


# ---------------------------------------------------------------------------
# Selector backends: same interface, one model call each (Modes 2 and 3)
# ---------------------------------------------------------------------------


def _cards_text(cards: List[Dict[str, Any]], summary_chars: int = 90) -> str:
    """One card line per candidate; the same text in every mode."""
    lines = []
    for card in cards:
        summary = (card.get("summary") or "")[:summary_chars]
        line = f"- {card['id']}"
        if summary:
            line += f": {summary}"
        if card.get("ready", "yes") not in ("yes", "unknown") and card.get("blocker"):
            line += f" (not ready: {card['blocker'][:60]})"
        lines.append(line)
    return "\n".join(lines)


def selection_user_message(intent: str, cards: List[Dict[str, Any]]) -> str:
    """The one user message every backend receives."""
    return (
        f"Task:\n{intent}\n\nCandidates:\n{_cards_text(cards)}\n\n"
        f"Call {SELECTION_FUNCTION}."
    )


def _tool_candidate_ids(tool_def: Dict[str, Any]) -> List[str]:
    return list(tool_def["parameters"]["properties"]["ids"]["items"].get("enum", []))


def _arguments_from_content(text: str, tool_def: Dict[str, Any]) -> Dict[str, Any]:
    """Compatibility for endpoints/models that ignore tools: a JSON object in
    the message content is accepted only if it passes the same validator."""
    ids = _tool_candidate_ids(tool_def)
    try:
        payload = parse_json_payload(_strip_tool_tags(text))
        # Some models print the whole call envelope as text.
        if (isinstance(payload, dict) and payload.get("name") == tool_def["name"]
                and isinstance(payload.get("arguments"), dict)
                and set(payload) <= {"name", "arguments"}):
            payload = payload["arguments"]
    except PreflightError:
        payload = _compact_text_arguments(text)
        if payload is None:
            raise
    parse_selection(payload, ids)
    return payload


def _strip_tool_tags(text: str) -> str:
    """Drop one surrounding <tools>/<tool_call> wrapper some models emit."""
    match = re.fullmatch(r"\s*<(tools|tool_call)>(.*)</\1>\s*", text, re.S)
    return match.group(2) if match else text


_COMPACT_ARGUMENTS = re.compile(
    r"\s*(selected|abstain)(?:\s*[,:]\s*|\s+)?([^\s,]+(?:\s*,\s*[^\s,]+)*)?\s*\.?\s*")


def _compact_text_arguments(text: str) -> Optional[Dict[str, Any]]:
    """Small local models often render the select_capabilities call as
    ``selected, <id>, <id>`` text instead of a structured tool call. That
    exact shape maps to the same arguments; anything else is rejected, and
    the result still has to pass the shared validator (ids must be in C)."""
    match = _COMPACT_ARGUMENTS.fullmatch(text.strip()[:2000])
    if not match:
        return None
    ids = [part.strip() for part in (match.group(2) or "").split(",") if part.strip()]
    return {"decision": match.group(1), "ids": ids}


def _arguments_from_message(message: Any, tool_def: Dict[str, Any]) -> Dict[str, Any]:
    """Read the arguments of the selection call from an OpenAI/Ollama style
    assistant message (tool call first, validated content JSON second)."""
    if not isinstance(message, dict):
        raise PreflightError("invalid_response_shape")
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal.strip():
        raise PreflightError("refusal")
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        function = calls[0].get("function") if isinstance(calls[0], dict) else None
        if not isinstance(function, dict) or function.get("name") != tool_def["name"]:
            raise PreflightError("unexpected_tool_call")
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                raise PreflightError("invalid_json") from None
        if not isinstance(arguments, dict):
            raise PreflightError("invalid_tool_arguments")
        return arguments
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return _arguments_from_content(content, tool_def)
    raise PreflightError("empty_response")


class SelectorBackend:
    """``select(intent, candidates, tool_def, deadline) -> arguments dict``."""

    name = ""

    def select(self, intent: str, candidates: List[Dict[str, Any]],
               tool_def: Dict[str, Any], deadline: Deadline) -> Dict[str, Any]:
        raise NotImplementedError


class OpenAICompatibleSelector(SelectorBackend):
    """Chat Completions on the configured base URL with a forced function
    call. A 400 (some endpoints reject a forced tool_choice) triggers exactly
    ONE immediate protocol re-issue without tool_choice, never a retry of a
    failed request (SDK auto-retry stays off)."""

    name = "openai-compatible"

    def __init__(self, endpoint: str, api_key: str, model: str) -> None:
        self.endpoint, self.api_key, self.model = endpoint, api_key, model

    def select(self, intent, candidates, tool_def, deadline):
        url = self.endpoint.rstrip("/") + "/chat/completions"
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SELECTOR_SYSTEM},
                {"role": "user",
                 "content": selection_user_message(intent, candidates)},
            ],
            "max_tokens": MAX_OUTPUT_TOKENS,
            "temperature": 0,
            "tools": [{"type": "function", "function": tool_def}],
            "tool_choice": {"type": "function",
                            "function": {"name": tool_def["name"]}},
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            response = _post_json(url, headers, payload, deadline.timeout())
        except PreflightError as exc:
            if exc.code != "http_400":
                raise
            payload.pop("tool_choice")
            response = _post_json(url, headers, payload, deadline.timeout())
        choices = response.get("choices") if isinstance(response, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise PreflightError("invalid_response_shape")
        return _arguments_from_message(choices[0].get("message"), tool_def)


class AnthropicCompatibleSelector(SelectorBackend):
    """Messages API (base URL + /v1/messages) with a forced tool_use."""

    name = "anthropic-compatible"

    def __init__(self, endpoint: str, api_key: str, model: str) -> None:
        self.endpoint, self.api_key, self.model = endpoint, api_key, model

    def select(self, intent, candidates, tool_def, deadline):
        url = self.endpoint.rstrip("/") + "/v1/messages"
        payload = {
            "model": self.model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "temperature": 0,
            "system": SELECTOR_SYSTEM,
            "messages": [{"role": "user",
                          "content": selection_user_message(intent, candidates)}],
            "tools": [{"name": tool_def["name"],
                       "description": tool_def["description"],
                       "input_schema": tool_def["parameters"]}],
            "tool_choice": {"type": "tool", "name": tool_def["name"]},
        }
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}
        response = _post_json(url, headers, payload, deadline.timeout())
        blocks = response.get("content") if isinstance(response, dict) else None
        if not isinstance(blocks, list):
            raise PreflightError("invalid_response_shape")
        if response.get("stop_reason") == "refusal":
            raise PreflightError("refusal")
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                if block.get("name") != tool_def["name"] \
                        or not isinstance(block.get("input"), dict):
                    raise PreflightError("unexpected_tool_call")
                return block["input"]
        text = "".join(block.get("text", "") for block in blocks
                       if isinstance(block, dict) and block.get("type") == "text")
        if text.strip():
            return _arguments_from_content(text, tool_def)
        raise PreflightError("empty_response")


class OllamaSelector(SelectorBackend):
    """Ollama ``/api/chat`` with function calling (loopback only)."""

    name = "ollama"

    def __init__(self, config: ModelConfig) -> None:
        self.config = config

    def select(self, intent, candidates, tool_def, deadline):
        config = self.config
        if not _valid_ollama_endpoint(config.endpoint):
            raise PreflightError("mode3_settings_invalid:endpoint")
        url = config.endpoint.rstrip("/") + "/api/chat"
        payload: Dict[str, Any] = {
            "model": config.model,
            "messages": [
                {"role": "system", "content": SELECTOR_SYSTEM},
                {"role": "user",
                 "content": selection_user_message(intent, candidates)},
            ],
            "tools": [{"type": "function", "function": tool_def}],
            "options": {
                "temperature": 0,
                "num_predict": max(config.max_output_tokens,
                                   MODE3_MIN_OUTPUT_TOKENS),
                "num_ctx": max(config.context_length,
                               MODE3_MIN_CONTEXT_LENGTH),
            },
            "keep_alive": config.keep_alive,
            "stream": False,
            "think": bool(config.think),
        }
        response = _post_json(url, {"Content-Type": "application/json"},
                              payload, deadline.timeout())
        if not isinstance(response, dict):
            raise PreflightError("invalid_response_shape")
        return _arguments_from_message(response.get("message"), tool_def)


def _make_selector(config: ModelConfig, snapshot: Dict[str, Any]
                   ) -> Tuple[Optional[SelectorBackend], str]:
    """The backend for a mode (None for Mode 1: the host model selects) and
    the Mode 2 key string to strip from the intent."""
    if config.mode == MODE_NATIVE:
        return None, ""
    if config.mode == MODE_CUSTOM:
        api_key = resolve_api_key(config, snapshot)
        if not api_key:
            raise PreflightError("api_key_unavailable")
        if config.sdk == "openai":
            return OpenAICompatibleSelector(config.endpoint, api_key, config.model), api_key
        if config.sdk == "anthropic":
            return AnthropicCompatibleSelector(config.endpoint, api_key, config.model), api_key
        raise PreflightError("mode2_settings_invalid:sdk")
    if config.mode == MODE_LOCAL:
        # Readiness first; the selection budget starts after it, so a slow
        # /api/tags check cannot consume the model's deadline.
        _ensure_lifecycle_worker(config)
        provision_result = _mode3_readiness(config)
        if not provision_result.success:
            raise PreflightError("ollama_provision_failed",
                                 provision_result.message)
        return OllamaSelector(config), ""
    raise PreflightError("invalid_mode")


# ---------------------------------------------------------------------------
# Candidate sets: persisted per prompt, uniformly for every mode
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"^cs-[0-9a-f]{24}$")
_MAX_RECORD_BYTES = 256 * 1024


def candidate_set_dir() -> Path:
    from project_paths import state_root
    return state_root() / "preflight" / "candidate-sets"


def _candidate_token(agent: str, intent: str, ids: List[str], now: float) -> str:
    bucket = int(now // 60)
    raw = "\0".join([agent, intent, ",".join(ids), str(bucket)])
    return "cs-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _prune_candidate_sets(directory: Path, now: float, keep: Path) -> None:
    """Drop expired entries and keep at most CANDIDATE_SET_MAX_ENTRIES
    (newest first); the entry just written is never pruned."""
    entries = []
    for path in directory.glob("*.json"):
        if path == keep:
            continue
        try:
            entries.append((path.stat().st_mtime, path))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0], reverse=True)
    for index, (mtime, path) in enumerate(entries):
        if (now - mtime > CANDIDATE_SET_TTL_SECONDS
                or index >= CANDIDATE_SET_MAX_ENTRIES - 1):
            try:
                path.unlink()
            except OSError:
                pass


def store_candidate_set(agent: str, intent: str, cards: List[Dict[str, Any]],
                        host_tools: List[Dict[str, Any]], revision: str,
                        *, now: Optional[float] = None) -> str:
    """Atomically persist the candidate set (0600 file in a 0700 directory),
    prune expired entries and cap the count. The intent itself is not stored."""
    now = time.time() if now is None else now
    ids = [card["id"] for card in cards]
    token = _candidate_token(agent, intent, ids, now)
    record = {
        "version": 1,
        "token": token,
        "agent": agent,
        "created_at": now,
        "expires_at": now + CANDIDATE_SET_TTL_SECONDS,
        "registry_revision": revision,
        "candidates": [
            {key: card[key] for key in ("id", "type", "name", "summary", "ready", "blocker")
             if key in card} for card in cards],
        "host_tools": host_tools,
    }
    directory = candidate_set_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory.parent, 0o700)
        os.chmod(directory, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
                handle.flush()
                os.fsync(handle.fileno())
            target = directory / f"{token}.json"
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _prune_candidate_sets(directory, time.time(), target)
    except OSError:
        raise PreflightError("candidate_set_unavailable") from None
    return token


def load_candidate_set(token: Any, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The stored record, or None when the token is malformed, unknown or expired."""
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        return None
    now = time.time() if now is None else now
    path = candidate_set_dir() / f"{token}.json"
    try:
        if path.is_symlink():
            return None
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_RECORD_BYTES + 1)
        if len(raw) > _MAX_RECORD_BYTES:
            return None
        record = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if (not isinstance(record, dict) or record.get("token") != token
            or type(record.get("expires_at")) not in (int, float)
            or record["expires_at"] <= now
            or not isinstance(record.get("agent"), str)
            or not isinstance(record.get("registry_revision"), str)
            or not isinstance(record.get("host_tools"), list)
            or not isinstance(record.get("candidates"), list)
            or not all(isinstance(c, dict) and isinstance(c.get("id"), str)
                       for c in record["candidates"])):
        return None
    return record


# ---------------------------------------------------------------------------
# The shared pipeline (steps 1-7); only the selector model differs per mode
# ---------------------------------------------------------------------------


def prepare_intent(prompt: str, snapshot: Optional[Dict[str, Any]],
                   secret: str = "") -> str:
    """Redacted, bounded intent: identical for every mode."""
    intent = _api_config().redact(prompt, snapshot)
    if secret:
        intent = intent.replace(secret, "[redacted]")
    return intent[:MAX_INTENT_CHARS]


def retrieve_candidates(intent: str, agent: str,
                        tools: Optional[List[Dict[str, Any]]] = None
                        ) -> List[Dict[str, Any]]:
    """Candidate set C: the same registry retrieval for every mode, scoped
    to the host and limited to what is deliverable in this host session.

    A card stays only if the resolution ``build_package`` uses
    (``_resolve_entry`` with required=True and the same host ``tools``)
    proves it: cheap local file and configuration checks, no network. More
    than CANDIDATE_LIMIT cards are fetched (up to CANDIDATE_FETCH_LIMIT, in
    bounded pages) so C still fills after filtering. ``deliver_selection``
    re-checks at delivery time (defence in depth).
    """
    registry = _registry()
    try:
        registry.set_current_host(agent)
    except ValueError:
        registry.set_current_host(None)
    tools = tools or []
    page_size = 10
    seen = set()
    cards: List[Dict[str, Any]] = []
    for offset in range(0, CANDIDATE_FETCH_LIMIT, page_size):
        found = registry.paged_search(intent, offset=offset, limit=page_size)
        for card in (found.get("cards") if isinstance(found, dict) else None) or []:
            if not (isinstance(card, dict) and isinstance(card.get("id"), str)
                    and card["id"]) or card["id"] in seen:
                continue
            seen.add(card["id"])
            entry = registry.find_entry(card["id"])
            if entry is None or entry.get("id") != card["id"]:
                continue
            if _resolve_entry(entry, True, tools).delivery == "unavailable":
                continue
            cards.append(card)
            if len(cards) >= CANDIDATE_LIMIT:
                return cards
        if not (isinstance(found, dict) and found.get("has_more")):
            break
    return cards


def deliver_selection(selection: Selection, record: Dict[str, Any],
                      deadline: Deadline) -> str:
    """Steps 6-7: resolve, prove delivery, render. ``""`` means abstain.

    Every selected id is required: one undeliverable id raises (Mode 0
    fallback) instead of producing partial output.
    """
    if selection.decision == "abstain":
        return ""
    revision = record["registry_revision"]
    items, unmet = build_package(selection, agent=record["agent"],
                                 tools=record["host_tools"])
    if unmet:
        raise PreflightError("required_capability_unavailable",
                             "; ".join(unmet)[:160])
    if not items:
        return ""
    if registry_revision() != revision:
        raise PreflightError("registry_changed")
    if deadline.expired:
        raise PreflightError("timeout")
    context = render_package(items, revision)
    if registry_revision() != revision:
        raise PreflightError("registry_changed")
    if deadline.expired:
        raise PreflightError("timeout")
    return context


def render_host_cards(token: str, cards: List[Dict[str, Any]], revision: str) -> str:
    """Mode 1 injection: the candidate cards plus the directive that tells
    the host model to make the selection call itself."""
    ctx_budget = _budget()
    directive = (
        f"Select: call MCP tool {HOST_SELECTION_TOOL} once with "
        f'candidate_set="{token}" and {_SELECTION_RULES}. It returns the '
        "validated package; if the tool is unavailable, work from these cards."
    )
    for summary_chars in (80, 60, 40, 0):
        text = (
            f"AgentEnhancements preflight (mode 1): candidate capabilities "
            f"(registry rev {revision}):\n"
            f"{_cards_text(cards, summary_chars)}\n{directive}"
        )
        if ctx_budget.approx_tokens(text) <= ctx_budget.MAX_SKILL_CARDS:
            return text
    raise PreflightError("package_budget_exceeded")


def run_selection_pipeline(agent: str, prompt: str, event: Dict[str, Any],
                           selector: Optional[SelectorBackend],
                           deadline: Deadline, *, secret: str = "",
                           snapshot: Optional[Dict[str, Any]] = None) -> str:
    """Steps 1-7 for every mode. ``selector`` is the only difference:
    None means the host model makes the call (Mode 1, via host_selection)."""
    revision = registry_revision()
    intent = prepare_intent(prompt, snapshot, secret)
    tools = _host_tools(agent, event)
    cards = retrieve_candidates(intent, agent, tools)
    if not cards:
        return ""  # nothing to offer; a model call would only burn latency
    token = store_candidate_set(agent, intent, cards, tools, revision)
    if selector is None:
        return render_host_cards(token, cards, revision)
    ids = [card["id"] for card in cards]
    if deadline.expired:
        raise PreflightError("timeout")
    arguments = selector.select(intent, cards, selection_tool_definition(ids),
                                deadline)
    if deadline.expired:
        raise PreflightError("timeout")
    selection = parse_selection(arguments, ids)
    record = {"agent": agent, "registry_revision": revision, "host_tools": tools}
    return deliver_selection(selection, record, deadline)


def host_selection(arguments: Dict[str, Any], *, agent: str = "") -> Dict[str, Any]:
    """Mode 1 tool body (MCP ``ae_select_capabilities``). Never raises.

    ``agent`` is an annotation only: the authoritative host is the one stored
    with the candidate set. No network; one bounded file read.
    Returns ``{"ok": bool, "context": str, "error": str}``.
    """
    stale = ("candidate_set unknown or expired; continue with the cards you "
             "already have")
    try:
        if not isinstance(arguments, dict):
            raise PreflightError("selection_invalid:not_an_object")
        record = load_candidate_set(arguments.get("candidate_set"))
        if record is None:
            return {"ok": False, "context": "", "error": stale}
        ids = [card["id"] for card in record["candidates"]]
        payload = {k: v for k, v in arguments.items() if k != "candidate_set"}
        selection = parse_selection(payload, ids)
        try:
            _registry().set_current_host(record["agent"])
        except ValueError:
            _registry().set_current_host(None)
        context = deliver_selection(selection, record,
                                    Deadline(MODE1_DEADLINE_SECONDS))
        return {"ok": True, "context": context, "error": ""}
    except PreflightError as exc:
        _diagnose(f"host selection rejected ({exc.code})")
        return {"ok": False, "context": "",
                "error": f"{exc.code}: use only ids from the cards; or continue "
                         "with the cards you already have"}
    except Exception as exc:  # noqa: BLE001 - the tool must never raise
        _diagnose(f"host selection failed ({type(exc).__name__})")
        return {"ok": False, "context": "",
                "error": "selection failed; continue with the cards you already have"}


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

    Mode 0 renders the caller's legacy ``skill_context``. Modes 1-3 run the
    one shared pipeline (run_selection_pipeline); they differ only in which
    model makes the select_capabilities call. Never raises: any failure
    returns the Mode 0 render with a diagnosis. Memory effects stay in
    runtime.py and run exactly once regardless of the mode.
    """
    config, snapshot = _read_model_snapshot()
    if config.diagnosis:
        _diagnose(f"preflight config rejected ({config.diagnosis}); running Mode 0")
    if config.mode == MODE_DISABLED:
        _notify_lifecycle_mode_change(0, config, snapshot)
        try:
            _registry().set_current_host(agent)
        except ValueError:
            pass
        return PreflightResult(
            context=fallback(agent, prompt),
            requested_mode=MODE_DISABLED,
            effective_mode=MODE_DISABLED,
            fallback_reason=config.diagnosis,
        )

    try:
        _notify_lifecycle_mode_change(config.mode, config, snapshot)
        selector, secret = _make_selector(config, snapshot)
        deadline = Deadline(deadline_seconds_for_config(config))
        context = run_selection_pipeline(
            agent, prompt, event, selector, deadline,
            secret=secret, snapshot=snapshot)
        if config.mode == MODE_LOCAL and context:
            _touch_lifecycle_used(config)
        return PreflightResult(
            context=context,
            requested_mode=config.mode,
            effective_mode=config.mode,
        )
    except PreflightError as exc:
        _diagnose(f"mode {config.mode} -> 0 fallback ({exc.code})")
        return PreflightResult(
            context=fallback(agent, prompt),
            requested_mode=config.mode,
            effective_mode=MODE_DISABLED,
            fallback_reason=exc.code,
        )
    except Exception as exc:  # noqa: BLE001 - the hook must never fail
        _diagnose(f"mode {config.mode} -> 0 fallback ({type(exc).__name__})")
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
    active = not config.diagnosis
    report: Dict[str, Any] = {
        "config_file": str(model_config_path()),
        "requested_mode": config.mode,
        "effective_mode": config.mode if active else MODE_DISABLED,
        "diagnosis": config.diagnosis,
    }
    if config.mode != MODE_DISABLED and active:
        report["backend"] = {
            MODE_NATIVE: "host-native",
            MODE_CUSTOM: f"{config.sdk}-compatible",
            MODE_LOCAL: "ollama",
        }[config.mode]
        report["pipeline"] = {
            "function": SELECTION_FUNCTION,
            "host_tool": HOST_SELECTION_TOOL,
            "candidate_limit": CANDIDATE_LIMIT,
            "max_selected": MAX_SELECTED,
            "max_intent_chars": MAX_INTENT_CHARS,
            "candidate_set_ttl_seconds": CANDIDATE_SET_TTL_SECONDS,
            "deadline_seconds": deadline_seconds_for_config(config),
        }
    if config.mode == MODE_NATIVE and active:
        report["note"] = ("the host agent's own model calls "
                          f"{HOST_SELECTION_TOOL}; no AE model call")
        report["ready"] = True
        report["readiness"] = "host model selects; no AE model call"
    elif config.mode == MODE_CUSTOM and active:
        report["endpoint"] = config.endpoint
        report["sdk"] = config.sdk
        report["model"] = config.model
        report["api_key_ref"] = config.api_key_ref
        report["api_key_present"] = bool(snapshot.get("api_keys", {}).get(config.api_key_ref))
        report["ready"] = report["api_key_present"]
        report["readiness"] = ("api key present" if report["ready"]
                               else "api key missing")
        if not report["api_key_present"]:
            report["effective_mode"] = MODE_DISABLED
            report["diagnosis"] = "api_key_unavailable"
    elif config.mode == MODE_LOCAL and active:
        report["provider"] = config.provider
        report["endpoint"] = config.endpoint
        report["model"] = config.model
        report["device"] = config.device
        report["context_length"] = config.context_length
        report["effective_context_length"] = max(config.context_length,
                                                 MODE3_MIN_CONTEXT_LENGTH)
        report["max_output_tokens"] = max(config.max_output_tokens,
                                          MODE3_MIN_OUTPUT_TOKENS)
        report["think"] = config.think
        report["auto_install"] = config.auto_install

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
