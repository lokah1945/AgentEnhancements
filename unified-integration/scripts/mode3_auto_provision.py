#!/usr/bin/env python3
"""
Mode 3 (Local Ollama) Automatic Provisioning & Health Monitoring

Provides:
1. On-demand model availability check before each preflight_context call
2. Background periodic health check every 5 minutes
3. Automatic provisioning (install Ollama, start service, pull model) until ready
4. State tracking to avoid redundant work
5. Graceful degradation with detailed diagnostics

Usage:
    from mode3_auto_provision import ensure_model_ready, start_background_monitor

    # Before each preflight_context call
    result = ensure_model_ready(config)
    if not result.success:
        # Handle fallback

    # Start background monitor (once per process)
    stop_monitor = start_background_monitor(config, interval_seconds=300)
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

# Import from adaptive_preflight (no circular import since we don't import back)
from adaptive_preflight import (  # noqa: F401 - re-exported for lifecycle
    ModelConfig,
    ProvisionResult,
    MODE_LOCAL,
    _valid_ollama_endpoint,
)

# Configure logging
logger = logging.getLogger("mode3_auto_provision")
if not logger.handlers:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(
        "[AgentEnhancements] mode3-provision: %(levelname)s: %(message)s"
    ))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: a loopback listener must not bounce us out."""

    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


# Loopback requests must ignore http_proxy/HTTP_PROXY: a proxy cannot reach
# 127.0.0.1 and would answer 403/502 for a healthy local Ollama.
_LOOPBACK_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirectHandler())
_REAL_URLOPEN = urllib.request.urlopen


def _loopback_urlopen(req: Any, timeout: Optional[float] = None) -> Any:
    """Open a loopback Ollama request without proxies or redirects.

    A replaced ``urllib.request.urlopen`` (test instrumentation) is honoured.
    """
    current = urllib.request.urlopen
    if current is not _REAL_URLOPEN:
        return current(req, timeout=timeout)
    return _LOOPBACK_OPENER.open(req, timeout=timeout)


def _base_url(endpoint: str) -> str:
    """Endpoint without a trailing slash, so ``f"{base}/api/..."`` is exact."""
    return endpoint.rstrip("/")


# Cross-process provisioning guard (hook processes and the worker share it).
INSTALL_TIMEOUT_SECONDS = 900
_provision_lock_fd: Optional[int] = None


def _provision_lock_path() -> Path:
    try:
        from project_paths import state_root
        root = state_root()
    except Exception:
        root = Path(os.environ.get(
            "AGENT_ENHANCEMENTS_STATE_DIR",
            Path(__file__).resolve().parents[2] / ".agentenhancements")).expanduser()
    return root / "runtime" / "mode3-provision.lock"


def _acquire_provision_lock() -> Tuple[bool, Optional[int]]:
    """Non-blocking flock. Returns (may_proceed, fd).

    ``(False, None)`` means another process is provisioning. If the lock
    cannot be created at all it fails open: provisioning must stay possible.
    """
    try:
        path = _provision_lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return True, None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True, fd
    except BlockingIOError:
        os.close(fd)
        return False, None
    except OSError:
        os.close(fd)
        return True, None


def _release_provision_lock(fd: Optional[int]) -> None:
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@dataclass
class ProvisionProgress:
    """Progress information during provisioning."""
    stage: str  # "checking", "installing_ollama", "starting_service", "pulling_model", "verifying", "complete", "failed"
    message: str
    progress_percent: int = 0
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelState:
    """Tracks the state of a local model."""
    endpoint: str
    model: str
    last_check: float = 0
    last_success: bool = False
    last_error: str = ""
    consecutive_failures: int = 0
    provision_in_progress: bool = False
    ollama_installed: bool = False
    service_running: bool = False
    model_available: bool = False


# Global state for background monitoring
_background_monitors: Dict[str, threading.Thread] = {}
_monitor_stop_events: Dict[str, threading.Event] = {}
_provision_threads: Dict[str, threading.Thread] = {}
_model_states: Dict[str, ModelState] = {}
_state_lock = threading.RLock()


def _get_state_key(config: ModelConfig) -> str:
    """Generate a unique key for model state tracking."""
    return f"{_base_url(config.endpoint)}::{config.model}"


def _get_model_state(config: ModelConfig) -> ModelState:
    """Get or create model state for config."""
    key = _get_state_key(config)
    with _state_lock:
        if key not in _model_states:
            _model_states[key] = ModelState(
                endpoint=config.endpoint,
                model=config.model
            )
        return _model_states[key]


def check_ollama_installed() -> Tuple[bool, Optional[str]]:
    """Check if Ollama binary is installed. Returns (installed, path)."""
    path = shutil.which("ollama")
    return (path is not None, path)


def install_ollama(progress_callback: Optional[Callable[[ProvisionProgress], None]] = None) -> Tuple[bool, str]:
    """
    Install Ollama automatically.
    Returns (success, message).
    """
    def report(stage: str, msg: str, pct: int = 0, details: Dict = None):
        if progress_callback:
            progress_callback(ProvisionProgress(stage, msg, pct, details or {}))

    report("installing_ollama", "Downloading and installing Ollama...", 10)

    try:
        # Use official install script
        install_script = "https://ollama.com/install.sh"
        logger.info(f"Downloading Ollama install script from {install_script}")

        # Download and execute
        req = urllib.request.Request(install_script, headers={"User-Agent": "AgentEnhancements/1.0"})
        with urllib.request.urlopen(req, timeout=30) as response:
            script_content = response.read().decode()

        report("installing_ollama", "Running Ollama installer...", 30)

        # Execute install script in its own process group so a timeout can
        # take down curl/tar/sudo grandchildren, not just the bash PID. The
        # provisioning flock (if held) is inherited, so a hook process that
        # exits cannot release it while the installer is still running.
        pass_fds = ((_provision_lock_fd,)
                    if _provision_lock_fd is not None else ())
        proc = subprocess.Popen(
            ["bash", "-c", script_content],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            pass_fds=pass_fds,
        )
        try:
            _stdout, stderr = proc.communicate(timeout=INSTALL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            raise

        if proc.returncode != 0:
            logger.error(f"Ollama install failed: {stderr}")
            return False, f"Ollama installation failed: {stderr[:200]}"

        report("installing_ollama", "Ollama installed successfully", 50)

        # Verify installation
        installed, path = check_ollama_installed()
        if installed:
            logger.info(f"Ollama installed at {path}")
            return True, f"Ollama installed at {path}"
        else:
            return False, "Ollama installation completed but binary not found in PATH"

    except subprocess.TimeoutExpired:
        return False, f"Ollama installation timed out ({INSTALL_TIMEOUT_SECONDS}s)"
    except urllib.error.URLError as e:
        return False, f"Failed to download Ollama installer: {e}"
    except Exception as e:
        return False, f"Ollama installation error: {e}"


def start_ollama_service(ollama_path: str, endpoint: str,
                         progress_callback: Optional[Callable[[ProvisionProgress], None]] = None) -> Tuple[bool, str]:
    """
    Start Ollama service and wait for it to be ready.
    Returns (success, message).
    """
    def report(stage: str, msg: str, pct: int = 0, details: Dict = None):
        if progress_callback:
            progress_callback(ProvisionProgress(stage, msg, pct, details or {}))

    report("starting_service", "Starting Ollama service...", 10)

    try:
        # Start ollama serve in background, listening where the configured
        # endpoint says (a bare ``serve`` would bind OLLAMA_HOST's default).
        env = os.environ.copy()
        try:
            parts = urllib.parse.urlsplit(endpoint)
            if parts.hostname and parts.port:
                host = parts.hostname
                if ":" in host:
                    host = f"[{host}]"
                env["OLLAMA_HOST"] = f"{host}:{parts.port}"
        except ValueError:
            pass
        process = subprocess.Popen(
            [ollama_path, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )

        report("starting_service", "Waiting for service to respond...", 20)

        # Wait for service to be ready
        max_wait = 30  # seconds
        start_time = time.time()
        while time.time() - start_time < max_wait:
            try:
                _loopback_urlopen(f"{_base_url(endpoint)}/api/tags", timeout=2)
                report("starting_service", "Ollama service is ready", 100)
                return True, "Ollama service started successfully"
            except Exception:
                if process.poll() is not None:
                    return False, (
                        f"Ollama service exited immediately "
                        f"(exit code {process.returncode})")
                time.sleep(0.5)
                continue

        return False, "Ollama service failed to start within 30 seconds"

    except Exception as e:
        return False, f"Failed to start Ollama service: {e}"


def pull_model(endpoint: str, model: str,
               progress_callback: Optional[Callable[[ProvisionProgress], None]] = None) -> Tuple[bool, str]:
    """
    Pull a model from Ollama registry.
    Returns (success, message).
    """
    def report(stage: str, msg: str, pct: int = 0, details: Dict = None):
        if progress_callback:
            progress_callback(ProvisionProgress(stage, msg, pct, details or {}))

    report("pulling_model", f"Pulling model {model}...", 10)

    try:
        pull_payload = {"name": model, "stream": False}
        pull_req = urllib.request.Request(
            f"{_base_url(endpoint)}/api/pull",
            data=json.dumps(pull_payload).encode(),
            headers={"Content-Type": "application/json"}
        )

        # Long timeout for model pull (can take several minutes)
        pull_response = _loopback_urlopen(pull_req, timeout=600)  # 10 min timeout

        # Read streaming response
        for line in pull_response:
            try:
                data = json.loads(line.decode())
                status = data.get("status", "")
                if "progress" in data:
                    # Could parse progress here if needed
                    pass
                if status == "success":
                    report("pulling_model", f"Model {model} pulled successfully", 100)
                    return True, f"Model {model} pulled successfully"
            except json.JSONDecodeError:
                continue

        return False, f"Model pull completed but no success status received"

    except urllib.error.HTTPError as e:
        return False, f"Model pull failed with HTTP {e.code}: {e.reason}"
    except urllib.error.URLError as e:
        return False, f"Model pull failed: {e}"
    except Exception as e:
        return False, f"Model pull error: {e}"


def _model_listed(model: str, model_names: list) -> bool:
    """Match an exact tag, or an untagged name against its default tag."""
    if model in model_names:
        return True
    if ":" not in model:
        return any(name.split(":", 1)[0] == model for name in model_names)
    return False


def verify_model_ready(endpoint: str, model: str) -> Tuple[bool, str]:
    """Verify the model is listed by /api/tags.

    Deliberately no chat probe: a 1-token request with Ollama's default
    num_ctx reloads the runner and steals seconds from the prompt budget.
    The selector itself is the first real request; a broken model fails
    there with a bounded fallback.
    """
    try:
        req = urllib.request.Request(f"{_base_url(endpoint)}/api/tags")
        response = _loopback_urlopen(req, timeout=2)
        data = json.loads(response.read().decode())
        models = data.get("models", [])
        model_names = [m.get("name", "") for m in models]
        if _model_listed(model, model_names):
            return True, f"Model {model} is available"
        return False, f"Model {model} not found in available models: {model_names}"
    except Exception as e:
        return False, f"Model verification failed: {e}"


def full_provision_cycle(config: ModelConfig,
                         progress_callback: Optional[Callable[[ProvisionProgress], None]] = None,
                         auto_install: bool = False) -> ProvisionResult:
    """
    Run complete provisioning cycle: check -> install (if needed) -> start -> pull -> verify.

    Args:
        config: ModelConfig with endpoint and model
        progress_callback: Optional callback for progress updates
        auto_install: If True, automatically install Ollama if not present

    Returns:
        ProvisionResult with success status and message
    """
    endpoint = _base_url(config.endpoint)
    model = config.model
    state = _get_model_state(config)

    # Prevent concurrent provisioning
    with _state_lock:
        if state.provision_in_progress:
            return ProvisionResult(False, "Provisioning already in progress")
        state.provision_in_progress = True

    # ...and across processes (hook processes and the worker share the lock).
    global _provision_lock_fd
    may_proceed, lock_fd = _acquire_provision_lock()
    if not may_proceed:
        with _state_lock:
            state.provision_in_progress = False
        return ProvisionResult(False, "Provisioning already in progress (another process)")
    _provision_lock_fd = lock_fd

    def report(stage: str, msg: str, pct: int = 0, details: Dict = None):
        if progress_callback:
            progress_callback(ProvisionProgress(stage, msg, pct, details or {}))

    try:
        report("checking", "Checking Ollama installation...", 5)

        # Step 1: Check/Install Ollama
        installed, ollama_path = check_ollama_installed()
        state.ollama_installed = installed

        if not installed:
            if auto_install:
                report("installing_ollama", "Ollama not found, installing automatically...", 10)
                success, msg = install_ollama(progress_callback)
                if not success:
                    return ProvisionResult(False, msg)
                installed, ollama_path = check_ollama_installed()
                state.ollama_installed = installed
            else:
                return ProvisionResult(False, "Ollama not installed. Set auto_install=True or install manually from https://ollama.com")

        report("checking", "Checking Ollama service...", 20)

        # Step 2: Check/Start Service
        try:
            _loopback_urlopen(f"{endpoint}/api/tags", timeout=2)
            state.service_running = True
        except Exception:
            state.service_running = False
            report("starting_service", "Service not running, starting...", 30)
            success, msg = start_ollama_service(ollama_path, endpoint, progress_callback)
            if not success:
                return ProvisionResult(False, msg)
            state.service_running = True

        report("checking", "Checking model availability...", 50)

        # Step 3: Check/Pull Model
        try:
            req = urllib.request.Request(f"{endpoint}/api/tags")
            response = _loopback_urlopen(req, timeout=5)
            data = json.loads(response.read().decode())
            models = data.get("models", [])
            model_names = [m.get("name", "") for m in models]

            if not _model_listed(model, model_names):
                report("pulling_model", f"Model {model} not found, pulling...", 60)
                success, msg = pull_model(endpoint, model, progress_callback)
                if not success:
                    return ProvisionResult(False, msg)
            state.model_available = True
        except Exception as e:
            return ProvisionResult(False, f"Failed to check/pull model: {e}")

        # Step 4: Verify
        report("verifying", "Verifying model is ready...", 90)
        success, msg = verify_model_ready(endpoint, model)
        if not success:
            return ProvisionResult(False, msg)

        report("complete", f"Ollama ready with model {model}", 100)

        # Update state
        with _state_lock:
            state.last_check = time.time()
            state.last_success = True
            state.last_error = ""
            state.consecutive_failures = 0
            state.provision_in_progress = False

        return ProvisionResult(True, f"Ollama ready with model {model}")

    except Exception as e:
        with _state_lock:
            state.last_check = time.time()
            state.last_success = False
            state.last_error = str(e)
            state.consecutive_failures += 1
            state.provision_in_progress = False
        return ProvisionResult(False, f"Provisioning failed: {e}")

    finally:
        _provision_lock_fd = None
        _release_provision_lock(lock_fd)
        with _state_lock:
            state.provision_in_progress = False


def _start_background_provision(config: ModelConfig, auto_install: bool) -> bool:
    """Start one daemon provisioning thread for this endpoint+model.

    Returns True when this call started a thread, False when one is
    already alive. The prompt path never waits for install/start/pull.
    """
    key = _get_state_key(config)
    with _state_lock:
        existing = _provision_threads.get(key)
        if existing is not None and existing.is_alive():
            return False

        def run() -> None:
            try:
                full_provision_cycle(config, None, auto_install)
            except Exception as exc:  # noqa: BLE001 - daemon must not crash
                logger.warning(f"Background provisioning failed: {exc}")
            finally:
                with _state_lock:
                    if _provision_threads.get(key) is current:
                        _provision_threads.pop(key, None)

        current = threading.Thread(
            target=run,
            daemon=True,
            name=f"mode3-provision-{config.model}",
        )
        _provision_threads[key] = current
    current.start()
    return True


def check_model_availability(config: ModelConfig,
                            auto_provision: bool = True,
                            auto_install: bool = False,
                            progress_callback: Optional[Callable[[ProvisionProgress], None]] = None) -> ProvisionResult:
    """
    Fast readiness check for the preflight prompt path.

    Reads /api/tags only. A missing service or model starts a daemon
    provisioning thread and returns immediately so this prompt can fall
    back to Mode 0 without consuming the selection deadline.
    """
    state = _get_model_state(config)
    endpoint = _base_url(config.endpoint)
    model = config.model

    # Quick check first (cached if recent)
    now = time.time()
    if state.last_success and (now - state.last_check) < 60:  # Cache for 60 seconds
        return ProvisionResult(True, f"Model {model} available (cached)")

    # Fast readiness: tags only, short timeout. No chat probe.
    try:
        req = urllib.request.Request(f"{endpoint}/api/tags")
        response = _loopback_urlopen(req, timeout=0.5)
        data = json.loads(response.read().decode())
        models = data.get("models", [])
        model_names = [m.get("name", "") for m in models]
    except Exception as e:
        logger.debug(f"Quick check failed: {type(e).__name__}: {e}")
        with _state_lock:
            state.last_check = now
            state.last_success = False
            state.service_running = False
            state.model_available = False
            state.last_error = type(e).__name__
            state.consecutive_failures += 1
        if auto_provision and _start_background_provision(config, auto_install):
            return ProvisionResult(
                False,
                f"Service unavailable; background provisioning started for {model}",
            )
        return ProvisionResult(False, f"Service unavailable: {type(e).__name__}")

    with _state_lock:
        state.last_check = now
        state.ollama_installed = True
        state.service_running = True
        state.last_error = ""

    if _model_listed(model, model_names):
        with _state_lock:
            state.last_success = True
            state.model_available = True
            state.consecutive_failures = 0
        return ProvisionResult(True, f"Model {model} verified and ready")

    with _state_lock:
        state.last_success = False
        state.model_available = False
        state.last_error = f"model_missing:{model}"
        state.consecutive_failures += 1
    if auto_provision and _start_background_provision(config, auto_install):
        return ProvisionResult(
            False,
            f"Model {model} not available; background provisioning started",
        )
    return ProvisionResult(
        False,
        f"Model {model} not available and auto-provisioning disabled",
    )


# Background monitoring

def _background_monitor_loop(config: ModelConfig, interval_seconds: int,
                            stop_event: threading.Event,
                            auto_install: bool = False):
    """Background thread that periodically checks model availability."""
    logger.info(f"Starting background monitor for {config.model} (interval: {interval_seconds}s)")

    while not stop_event.is_set():
        try:
            # Run quick check
            result = check_model_availability(
                config,
                auto_provision=True,
                auto_install=auto_install
            )

            if result.success:
                logger.debug(f"Background check: {result.message}")
            else:
                logger.warning(f"Background check failed: {result.message}")

        except Exception as e:
            logger.error(f"Background monitor error: {e}")

        # Wait for interval or stop signal
        stop_event.wait(interval_seconds)

    logger.info(f"Background monitor stopped for {config.model}")


def start_background_monitor(config: ModelConfig,
                            interval_seconds: int = 300,
                            auto_install: bool = False) -> Callable[[], None]:
    """
    Start background periodic health monitoring.

    Args:
        config: ModelConfig to monitor
        interval_seconds: Check interval (default 300 = 5 minutes)
        auto_install: Whether to auto-install Ollama if missing

    Returns:
        Stop function to call when shutting down
    """
    key = _get_state_key(config)

    with _state_lock:
        if key in _background_monitors:
            logger.warning(f"Background monitor already running for {key}")
            # Return existing stop function
            def stop_existing():
                stop_monitor(config)
            return stop_existing

        stop_event = threading.Event()
        monitor_thread = threading.Thread(
            target=_background_monitor_loop,
            args=(config, interval_seconds, stop_event, auto_install),
            daemon=True,
            name=f"mode3-monitor-{config.model}"
        )

        _background_monitors[key] = monitor_thread
        _monitor_stop_events[key] = stop_event
        monitor_thread.start()

        logger.info(f"Background monitor started for {key}")

        def stop():
            stop_monitor(config)

        return stop


def stop_monitor(config: ModelConfig) -> bool:
    """Stop background monitor for a config."""
    key = _get_state_key(config)

    with _state_lock:
        if key in _monitor_stop_events:
            _monitor_stop_events[key].set()
            del _monitor_stop_events[key]

        if key in _background_monitors:
            thread = _background_monitors[key]
            thread.join(timeout=5)
            del _background_monitors[key]
            return True

    return False


def stop_all_monitors():
    """Stop all background monitors."""
    with _state_lock:
        for key in list(_monitor_stop_events.keys()):
            _monitor_stop_events[key].set()

        for key, thread in list(_background_monitors.items()):
            thread.join(timeout=5)

        _background_monitors.clear()
        _monitor_stop_events.clear()


def get_model_status(config: ModelConfig) -> Dict[str, Any]:
    """Get current status of model."""
    state = _get_model_state(config)
    with _state_lock:
        return {
            "endpoint": state.endpoint,
            "model": state.model,
            "last_check": state.last_check,
            "last_success": state.last_success,
            "last_error": state.last_error,
            "consecutive_failures": state.consecutive_failures,
            "ollama_installed": state.ollama_installed,
            "service_running": state.service_running,
            "model_available": state.model_available,
            "provision_in_progress": state.provision_in_progress,
            "monitor_active": _get_state_key(config) in _background_monitors
        }


# Integration with adaptive_preflight

def ensure_model_ready_for_preflight(config: ModelConfig,
                                     auto_install: bool = False) -> ProvisionResult:
    """
    Main integration point for preflight_context.
    Call this at the start of preflight_context when mode == MODE_LOCAL.
    Non-blocking: a missing service or model starts background
    provisioning and returns immediately (the prompt runs Mode 0).
    """
    # Validate endpoint security
    if not _valid_ollama_endpoint(config.endpoint):
        return ProvisionResult(False, f"Invalid endpoint (non-loopback): {config.endpoint}")

    # Check and provision if needed
    return check_model_availability(
        config,
        auto_provision=True,
        auto_install=auto_install
    )


# Convenience function for one-shot provisioning (e.g., during setup)
def provision_model_once(config: ModelConfig,
                        auto_install: bool = False,
                        progress_callback: Optional[Callable[[ProvisionProgress], None]] = None) -> ProvisionResult:
    """One-shot provisioning without caching, for explicit setup."""
    return full_provision_cycle(config, progress_callback, auto_install)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Mode 3 Auto Provisioning CLI")
    parser.add_argument("--endpoint", default="http://127.0.0.1:11434")
    parser.add_argument("--model", default="functiongemma:270m")
    parser.add_argument("--auto-install", action="store_true")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--monitor", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--status", action="store_true")

    args = parser.parse_args()

    config = ModelConfig(mode=MODE_LOCAL, endpoint=args.endpoint, model=args.model)

    def progress_cb(p: ProvisionProgress):
        print(f"  [{p.stage}] {p.message} ({p.progress_percent}%)")

    if args.status:
        status = get_model_status(config)
        print(json.dumps(status, indent=2))
    elif args.check_only:
        result = check_model_availability(config, auto_provision=False)
        print(f"Success: {result.success}")
        print(f"Message: {result.message}")
    elif args.monitor:
        print(f"Starting monitor for {args.model} (interval: {args.interval}s)...")
        stop = start_background_monitor(config, args.interval, args.auto_install)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            stop()
            print("Monitor stopped")
    else:
        result = provision_model_once(config, args.auto_install, progress_cb)
        print(f"Success: {result.success}")
        print(f"Message: {result.message}")