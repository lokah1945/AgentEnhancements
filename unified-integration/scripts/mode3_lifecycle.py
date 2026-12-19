#!/usr/bin/env python3
"""
Mode 3 (Local Ollama) Lifecycle Manager

Manages persistent state, worker process, and idle/hibernate logic for
Adaptive Preflight Mode 3. This module is designed to be called from
short-lived hook processes (one per prompt) and coordinates with a
detached background worker that handles long-running provisioning.

State is stored in a JSON file under AGENT_ENHANCEMENTS_STATE_DIR/runtime/
with atomic writes and flock-based locking for cross-process safety.

The worker is a separate Python process (spawned via subprocess.Popen)
that runs `mode3_lifecycle.py --daemon` and polls state periodically.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

# ---------------------------------------------------------------------------
# Constants and configuration
# ---------------------------------------------------------------------------

try:
    from project_paths import state_root
except Exception:
    # Fallback for isolated test environments
    def state_root() -> Path:
        return Path(os.environ.get('AGENT_ENHANCEMENTS_STATE_DIR',
                                   Path(__file__).resolve().parents[2] / '.agentenhancements')).expanduser()


def _get_state_dir() -> Path:
    """Get the state directory. Can be monkeypatched for tests."""
    return state_root() / 'runtime'


def _get_state_file(state_dir: Optional[Path] = None) -> Path:
    """Get the state file path."""
    return (state_dir or _get_state_dir()) / 'mode3-lifecycle.json'


def _get_state_lock_file(state_dir: Optional[Path] = None) -> Path:
    """Get the state lock file path."""
    return (state_dir or _get_state_dir()) / 'mode3-lifecycle.lock'


def _get_worker_lock_file(state_dir: Optional[Path] = None) -> Path:
    """Get the worker lock file path."""
    return (state_dir or _get_state_dir()) / 'mode3-lifecycle.worker.lock'


# Worker poll interval: min(15s, max(1s, idle_threshold * 60 / 4))
DEFAULT_IDLE_THRESHOLD_MIN = 15
MIN_POLL_INTERVAL = 1
MAX_POLL_INTERVAL = 15

# Ollama API timeouts
OLLAMA_UNLOAD_TIMEOUT = 2.0

# Fallback provisioning ceiling when max_deadline_ms is absent or zero.
DEFAULT_WORKER_BUDGET_SECONDS = 30.0


@dataclass
class _WorkerConfig:
    """Config snapshot passed to the detached worker via the environment."""
    endpoint: str
    model: str
    idle_threshold: int
    max_deadline_ms: int
    auto_install: bool
    context_length: int = 1024
    max_output_tokens: int = 32
    device: str = 'cpu'
    keep_alive: Any = -1


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _ensure_state_dir(state_dir: Optional[Path] = None) -> None:
    """Create state directory if it doesn't exist."""
    (state_dir or _get_state_dir()).mkdir(parents=True, exist_ok=True)


def _acquire_lock(lock_file: Path, blocking: bool = True) -> Optional[int]:
    """Acquire a flock on the lock file. Returns fd on success, None on non-blocking failure."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        flags = fcntl.LOCK_EX
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(fd, flags)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise


def _release_lock(fd: Optional[int]) -> None:
    """Release a flock."""
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_state_file(state_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Read state file without locking (caller must hold lock)."""
    state_file = _get_state_file(state_dir)
    if not state_file.exists():
        return {}
    try:
        with state_file.open('r', encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _write_state_file(data: Dict[str, Any], state_dir: Optional[Path] = None) -> None:
    """Write state file atomically (caller must hold lock)."""
    _ensure_state_dir(state_dir)
    state_file = _get_state_file(state_dir)
    tmp_file = state_file.with_suffix('.tmp')
    with tmp_file.open('w', encoding='utf-8') as f:
        json.dump(data, f, separators=(',', ':'))
    tmp_file.replace(state_file)


# ---------------------------------------------------------------------------
# Public API: State management
# ---------------------------------------------------------------------------

def read_state(state_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Read the current lifecycle state. Thread-safe and process-safe."""
    lock_file = _get_state_lock_file(state_dir)
    fd = _acquire_lock(lock_file)
    try:
        return _read_state_file(state_dir)
    finally:
        _release_lock(fd)


def write_state(patch: Dict[str, Any], state_dir: Optional[Path] = None) -> Dict[str, Any]:
    """
    Atomically update state with the given patch (merge).
    Returns the new complete state.
    """
    lock_file = _get_state_lock_file(state_dir)
    fd = _acquire_lock(lock_file)
    try:
        current = _read_state_file(state_dir)
        current.update(patch)
        _write_state_file(current, state_dir)
        return current
    finally:
        _release_lock(fd)


def clear_state(state_dir: Optional[Path] = None) -> None:
    """Atomically remove all lifecycle state (hibernation completed)."""
    lock_file = _get_state_lock_file(state_dir)
    fd = _acquire_lock(lock_file)
    try:
        _write_state_file({}, state_dir)
    finally:
        _release_lock(fd)


def config_fingerprint(snapshot: Dict[str, Any]) -> str:
    """
    Compute a fingerprint of the Mode 3 config that matters for provisioning.
    Changes when any provisioning-relevant field changes.
    """
    mode3 = snapshot.get('preflight_mode3', {})
    # Include all fields that affect model provisioning or runner behavior
    key_parts = [
        mode3.get('endpoint', ''),
        mode3.get('model', ''),
        str(mode3.get('context_length', 1024)),
        str(mode3.get('max_output_tokens', 32)),
        str(mode3.get('device', 'cpu')),
        str(mode3.get('keep_alive', -1)),
    ]
    key = "::".join(key_parts)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _fingerprint_from_config(config: Any) -> str:
    """Fingerprint a live config object with the same fields as state."""
    return config_fingerprint({'preflight_mode3': {
        'endpoint': getattr(config, 'endpoint', ''),
        'model': getattr(config, 'model', ''),
        'context_length': getattr(config, 'context_length', 1024),
        'max_output_tokens': getattr(config, 'max_output_tokens', 32),
        'device': getattr(config, 'device', 'cpu'),
        'keep_alive': getattr(config, 'keep_alive', -1),
    }})


# ---------------------------------------------------------------------------
# Public API: Mode change notification
# ---------------------------------------------------------------------------

def notify_mode_change(mode: int,
                       config: Optional[Any] = None,
                       snapshot: Optional[Dict[str, Any]] = None,
                       state_dir: Optional[Path] = None) -> None:
    """
    Called from preflight_context when the effective mode changes.
    Handles Mode 3 -> 0/1/2 transition by requesting shutdown.

    The worker, not the hook, performs the unload; ``ae_loaded`` therefore
    stays true until the unload POST succeeds. If the recorded worker is no
    longer alive, the hook offers a bounded fallback unload so a mode switch
    cannot leave a pinned runner behind.
    """
    if mode == 3:
        # Mode 3 activated: ensure state reflects current config
        patch: Dict[str, Any] = {
            "mode": 3,
            "shutdown_requested": False,
            "last_used": time.time(),
        }
        if snapshot:
            mode3 = snapshot.get('preflight_mode3', {}) or {}
            patch["config_fingerprint"] = config_fingerprint(snapshot)
            for key in ("endpoint", "model"):
                value = mode3.get(key)
                if isinstance(value, str) and value:
                    patch[key] = value
        write_state(patch, state_dir)
    else:
        # Mode 0/1/2: if we were in Mode 3, request shutdown
        state = read_state(state_dir)
        if state.get('mode') == 3:
            write_state({
                "mode": mode,
                "shutdown_requested": True,
            }, state_dir)
            worker_pid = state.get('worker_pid')
            if state.get('ae_loaded') and not (
                    worker_pid and _is_pid_alive(worker_pid)):
                # Best effort: no worker will observe the request.
                unload_model(None, state_dir)


def touch_used(config: Any, state_dir: Optional[Path] = None) -> None:
    """Called when Mode 3 successfully completes a preflight_context call."""
    write_state({
        "last_used": time.time(),
        "ae_loaded": True,
    }, state_dir)


# ---------------------------------------------------------------------------
# Public API: Worker management
# ---------------------------------------------------------------------------

def _is_pid_alive(pid: int) -> bool:
    """Check if a process with the given PID is still alive."""
    try:
        os.kill(pid, 0)  # Signal 0 doesn't kill, just checks existence
        return True
    except OSError:
        return False


def ensure_worker(config: Any, state_dir: Optional[Path] = None) -> bool:
    """
    Ensure the background worker is running for this config.
    Returns True if a worker was started, False if one was already running.
    Uses atomic check-and-set to avoid TOCTOU race.
    """
    lock_file = _get_state_lock_file(state_dir)
    fd = _acquire_lock(lock_file, blocking=True)
    try:
        state = _read_state_file(state_dir)
        new_fp = _fingerprint_from_config(config)

        # Check if worker is already running via PID (atomic within lock)
        existing_pid = state.get('worker_pid')
        if existing_pid and _is_pid_alive(existing_pid):
            current_fp = state.get('config_fingerprint')
            if current_fp and current_fp != new_fp:
                # Configuration changed (e.g., model swapped). Ask the live
                # worker to exit, then spawn a replacement with the new
                # fingerprint so auto-deploy happens on the fly without a
                # process restart.
                state['shutdown_requested'] = True
                _write_state_file(state, state_dir)
                # Clear the stale PID so a fresh worker is spawned below.
                state.pop('worker_pid', None)
                state.pop('config_fingerprint', None)
            else:
                return False
        
        # Spawn detached worker process
        script_path = Path(__file__).resolve()
        worker_args = [sys.executable, str(script_path), '--daemon']

        # Pass config via environment for the worker
        env = os.environ.copy()
        env['MODE3_WORKER_ENDPOINT'] = config.endpoint
        env['MODE3_WORKER_MODEL'] = config.model
        env['MODE3_WORKER_IDLE_THRESHOLD'] = str(getattr(config, 'idle_threshold', DEFAULT_IDLE_THRESHOLD_MIN))
        env['MODE3_WORKER_MAX_DEADLINE_MS'] = str(getattr(config, 'max_deadline_ms', 30000))
        env['MODE3_WORKER_AUTO_INSTALL'] = str(getattr(config, 'auto_install', False)).lower()
        env['MODE3_WORKER_CONTEXT_LENGTH'] = str(getattr(config, 'context_length', 1024))
        env['MODE3_WORKER_MAX_OUTPUT_TOKENS'] = str(getattr(config, 'max_output_tokens', 32))
        env['MODE3_WORKER_DEVICE'] = str(getattr(config, 'device', 'cpu'))
        env['MODE3_WORKER_KEEP_ALIVE'] = str(getattr(config, 'keep_alive', -1))

        # Start detached process
        proc = subprocess.Popen(
            worker_args,
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Wait briefly to see if it starts successfully
        time.sleep(0.2)
        if proc.poll() is not None:
            # Process died immediately
            return False

        # Store worker PID, config identity and fingerprint in state.
        state['worker_pid'] = proc.pid
        state['config_fingerprint'] = new_fp
        state['endpoint'] = getattr(config, 'endpoint', '')
        state['model'] = getattr(config, 'model', '')
        _write_state_file(state, state_dir)
        return True
    finally:
        _release_lock(fd)


def unload_model(config: Optional[Any] = None, state_dir: Optional[Path] = None) -> bool:
    """
    Unload the Ollama model by sending keep_alive: 0.
    Only proceeds if state shows ae_loaded=True and endpoint is loopback.
    """
    state = read_state(state_dir)

    # Check preconditions
    if not state.get('ae_loaded'):
        return False

    endpoint = config.endpoint if config else state.get('endpoint')
    model = config.model if config else state.get('model')

    if not endpoint or not model:
        return False

    # Validate loopback
    if not _is_loopback_endpoint(endpoint):
        return False

    # Send unload request
    try:
        url = endpoint.rstrip('/') + '/api/generate'
        payload = {
            "model": model,
            "keep_alive": 0,
            "stream": False,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=OLLAMA_UNLOAD_TIMEOUT) as resp:
            resp.read()
    except Exception:
        return False

    # Clear ae_loaded on success
    write_state({"ae_loaded": False}, state_dir)
    return True


def _is_loopback_endpoint(endpoint: str) -> bool:
    """Validate endpoint is a local loopback address (shared validator)."""
    try:
        from mode3_auto_provision import _valid_ollama_endpoint
        return bool(_valid_ollama_endpoint(endpoint))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Worker daemon loop
# ---------------------------------------------------------------------------

def _compute_poll_interval(idle_threshold_min: int) -> int:
    """Compute worker poll interval from idle threshold."""
    interval = idle_threshold_min * 60 // 4
    return max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, interval))


def _stop_background_monitors() -> None:
    """Stop provisioner monitor threads before the worker exits."""
    try:
        from mode3_auto_provision import stop_all_monitors
        stop_all_monitors()
    except Exception:
        pass


def _hibernate(config: Any, state_dir: Optional[Path] = None) -> None:
    """Unload the runner and stop Mode 3 background work."""
    if config is not None:
        unload_model(config, state_dir)
    else:
        unload_model(None, state_dir)
    _stop_background_monitors()


def _worker_iteration(config: Any, state: Dict[str, Any], state_dir: Optional[Path] = None) -> bool:
    """
    Run one iteration of the worker loop.
    Returns True if worker should continue, False if it should exit.
    """
    # Check for shutdown request
    if state.get('shutdown_requested'):
        _hibernate(config, state_dir)
        # Clear state and exit
        clear_state(state_dir)
        return False

    # Check idle timeout
    last_used = state.get('last_used')
    idle_threshold = getattr(config, 'idle_threshold', DEFAULT_IDLE_THRESHOLD_MIN)
    if last_used is not None:
        idle_seconds = time.time() - last_used
        if idle_seconds > idle_threshold * 60:
            # Idle timeout exceeded - hibernate
            _hibernate(config, state_dir)
            clear_state(state_dir)
            return False

    # Check if provisioning is needed
    if not state.get('ae_loaded'):
        # Try to provision
        _ensure_model_ready(config, state_dir)

    return True


def _worker_budget_seconds(config: Any) -> float:
    """Provisioning budget for the detached worker.

    ``max_deadline_ms`` is the full ceiling (30 s by policy). A missing or
    zero value falls back to the mode default; the bound covers the
    worker's synchronous readiness attempt while install/pull continues in
    its own daemon thread.
    """
    raw = getattr(config, 'max_deadline_ms', 0)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return DEFAULT_WORKER_BUDGET_SECONDS
    return (raw / 1000.0) if raw > 0 else DEFAULT_WORKER_BUDGET_SECONDS


def _run_with_budget(fn: Any, budget_seconds: float) -> Any:
    """Run ``fn`` in a daemon thread and give up after the budget."""
    outcome: Dict[str, Any] = {}

    def run() -> None:
        try:
            outcome['value'] = fn()
        except Exception as exc:  # noqa: BLE001 - surfaced as a failed attempt
            outcome['error'] = exc

    thread = threading.Thread(target=run, daemon=True, name='mode3-provision-check')
    thread.start()
    thread.join(max(budget_seconds, 0.0))
    if thread.is_alive():
        return None
    return outcome.get('value')


def _ensure_model_ready(config: Any, state_dir: Optional[Path] = None) -> bool:
    """Try to ensure model is ready via mode3_auto_provision."""
    try:
        from mode3_auto_provision import ensure_model_ready_for_preflight
        auto_install = getattr(config, 'auto_install', False)
        result = _run_with_budget(
            lambda: ensure_model_ready_for_preflight(
                config, auto_install=auto_install),
            _worker_budget_seconds(config),
        )
        if result is not None and result.success:
            write_state({"ae_loaded": True, "last_used": time.time()}, state_dir)
            return True
    except Exception:
        pass
    return False


def worker_loop(once: bool = False, state_dir: Optional[Path] = None) -> None:
    """
    Main worker loop. Runs until shutdown requested or idle timeout.

    Args:
        once: If True, run one iteration and exit (for testing).
    """
    # Acquire worker lock (exclusive). A second daemon exits immediately.
    lock_file = _get_worker_lock_file(state_dir)
    fd = _acquire_lock(lock_file, blocking=False)
    if fd is None:
        return  # Another worker is running

    try:
        # Read config from environment
        config = _WorkerConfig(
            endpoint=os.environ.get('MODE3_WORKER_ENDPOINT', 'http://127.0.0.1:11434'),
            model=os.environ.get('MODE3_WORKER_MODEL', 'functiongemma:270m'),
            idle_threshold=int(os.environ.get(
                'MODE3_WORKER_IDLE_THRESHOLD', str(DEFAULT_IDLE_THRESHOLD_MIN))),
            max_deadline_ms=int(os.environ.get(
                'MODE3_WORKER_MAX_DEADLINE_MS', '30000')),
            auto_install=os.environ.get(
                'MODE3_WORKER_AUTO_INSTALL', 'false').lower() == 'true',
            context_length=int(os.environ.get('MODE3_WORKER_CONTEXT_LENGTH', '1024')),
            max_output_tokens=int(os.environ.get('MODE3_WORKER_MAX_OUTPUT_TOKENS', '32')),
            device=os.environ.get('MODE3_WORKER_DEVICE', 'cpu'),
            keep_alive=os.environ.get('MODE3_WORKER_KEEP_ALIVE', '-1'),
        )

        poll_interval = _compute_poll_interval(config.idle_threshold)

        while True:
            state = read_state(state_dir)

            # If no state, wait and retry (--once must still terminate)
            if not state:
                if once:
                    break
                time.sleep(poll_interval)
                continue

            # Always check for shutdown request first, regardless of mode
            if state.get('shutdown_requested'):
                _hibernate(config, state_dir)
                # Clear state and exit
                clear_state(state_dir)
                break

            # If mode is not 3, wait and retry (but keep checking shutdown)
            if state.get('mode') != 3:
                if once:
                    break
                time.sleep(poll_interval)
                continue

            # Run one iteration
            continue_loop = _worker_iteration(config, state, state_dir)

            if not continue_loop or once:
                break

            time.sleep(poll_interval)

    finally:
        _release_lock(fd)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> int:
    """CLI entry point for mode3_lifecycle."""
    import argparse

    parser = argparse.ArgumentParser(description="Mode 3 Lifecycle Manager")
    parser.add_argument('--daemon', action='store_true', help='Run as background worker')
    parser.add_argument('--once', action='store_true', help='Run one worker iteration and exit')
    parser.add_argument('--ensure-worker', action='store_true', help='Ensure worker is running')
    parser.add_argument('--unload', action='store_true', help='Unload model')
    parser.add_argument('--status', action='store_true', help='Print current state')

    args = parser.parse_args()

    # Use default state dir for CLI commands
    state_dir = _get_state_dir()

    if args.daemon:
        worker_loop(once=args.once, state_dir=state_dir)
        return 0

    if args.once:
        # Run one iteration with config from env
        worker_loop(once=True, state_dir=state_dir)
        return 0

    if args.ensure_worker:
        # Need a config - read from current ui.api.json
        try:
            from adaptive_preflight import load_model_config
            config = load_model_config()
            if config.mode != 3:
                print("Mode is not 3")
                return 1
            result = ensure_worker(config, state_dir)
            print("started" if result else "already running")
            return 0
        except Exception as e:
            print(f"Error: {e}")
            return 1

    if args.unload:
        try:
            from adaptive_preflight import load_model_config
            config = load_model_config()
            result = unload_model(config, state_dir)
            print("unloaded" if result else "no action")
            return 0
        except Exception as e:
            print(f"Error: {e}")
            return 1

    if args.status:
        state = read_state(state_dir)
        print(json.dumps(state, indent=2))
        return 0

    parser.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())