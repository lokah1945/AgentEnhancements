#!/usr/bin/env python3
"""Config Reload Stress Test for Mode 3 (Ollama).

Rapidly changes config and calls load_model_config.
Iterations: 1000

Measures:
- Success rate
- Average latency
- Max latency
- Error types
- Resource leaks (file handles, memory growth)
"""

import gc
import json
import os
import sys
import tempfile
import time
import threading
import resource
import tracemalloc
from pathlib import Path
from typing import Dict, List, Any
from unittest.mock import patch, MagicMock

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap


class TestEnvironment:
    """Isolated test environment with temp ui.api.json."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.api_file = self.root / "ui.api.json"
        self.env = {
            "AGENT_ENHANCEMENTS_STATE_DIR": str(self.root / 'ae-state'),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.api_file),
            "AGENT_MEMORY_ROOT": str(self.root / "memory"),
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "home" / ".config"),
        }
        for key, value in self.env.items():
            os.environ[key] = value

    def cleanup(self):
        for key in self.env:
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def write_model(self, document):
        """Write the ui.api.json "preflight" section."""
        doc = {
            "version": 2,
            "api_keys": {"PREFLIGHT_API_KEY": ["fixture-key"]},
            "connections": {},
            "mcp": {},
            "preflight": document
        }
        self.api_file.write_text(json.dumps(doc))


def get_process_info():
    """Get current process file handles and memory."""
    try:
        # File descriptors count
        fd_count = len(os.listdir(f"/proc/{os.getpid()}/fd"))
    except (OSError, FileNotFoundError):
        fd_count = -1

    # Memory usage (RSS in MB)
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        rss_mb = usage.ru_maxrss / 1024.0  # Linux returns KB
    except Exception:
        rss_mb = -1.0

    return {
        "fd_count": fd_count,
        "rss_mb": rss_mb,
    }


def run_stress_test(iterations: int = 1000) -> Dict[str, Any]:
    """Run the config reload stress test."""
    tc = TestEnvironment()

    # Track metrics
    latencies: List[float] = []
    errors: List[str] = []
    success_count = 0

    # Resource tracking
    initial_resources = get_process_info()
    resource_samples: List[Dict[str, Any]] = [initial_resources]

    # Memory tracking with tracemalloc
    tracemalloc.start()
    initial_memory = tracemalloc.take_snapshot()

    # Different config variations to cycle through
    configs = [
        {"mode": 3, "endpoint": "http://127.0.0.1:11434", "model": "functiongemma:270m"},
        {"mode": 3, "endpoint": "http://localhost:11434", "model": "llama3.2:3b"},
        {"mode": 3, "endpoint": "http://127.0.0.1:11434", "model": "functiongemma:270m", "context_length": 2048, "max_output_tokens": 512},
        {"mode": 3, "provider": "ollama", "endpoint": "http://[::1]:11434", "model": "functiongemma:270m", "device": "gpu"},
        {"mode": 0},  # Mode 0 (disabled)
        {"mode": 1},  # Mode 1 (native)
    ]

    # Mock provision_ollama_if_needed to avoid actual Ollama calls
    with patch.object(ap, 'provision_ollama_if_needed',
                      return_value=ap.ProvisionResult(True, "OK")):
        for i in range(iterations):
            # Cycle through configs
            config = configs[i % len(configs)]
            tc.write_model(config)

            # Measure latency
            start = time.perf_counter()
            try:
                result = ap.load_model_config()
                elapsed_ms = (time.perf_counter() - start) * 1000
                latencies.append(elapsed_ms)

                if result.diagnosis:
                    errors.append(f"iteration_{i}: diagnosis={result.diagnosis}")
                else:
                    success_count += 1

            except Exception as e:
                elapsed_ms = (time.perf_counter() - start) * 1000
                latencies.append(elapsed_ms)
                errors.append(f"iteration_{i}: {type(e).__name__}: {e}")

            # Sample resources every 100 iterations
            if i % 100 == 0:
                resource_samples.append(get_process_info())

            # Force garbage collection every 200 iterations to check for leaks
            if i % 200 == 0:
                gc.collect()

    # Final resource sample
    final_resources = get_process_info()
    resource_samples.append(final_resources)

    # Memory comparison
    final_memory = tracemalloc.take_snapshot()
    tracemalloc.stop()

    # Calculate memory growth
    top_stats = final_memory.compare_to(initial_memory, 'lineno')
    total_memory_growth = sum(stat.size_diff for stat in top_stats) / (1024 * 1024)  # MB

    # Check for file descriptor leaks
    fd_leak = False
    if initial_resources["fd_count"] > 0 and final_resources["fd_count"] > 0:
        fd_growth = final_resources["fd_count"] - initial_resources["fd_count"]
        fd_leak = fd_growth > 10  # Allow some variance

    # Check for memory leaks
    memory_leak = total_memory_growth > 50  # 50 MB growth threshold

    resource_leaks = fd_leak or memory_leak

    # Calculate statistics
    if latencies:
        avg_latency = sum(latencies) / len(latencies)
        max_latency = max(latencies)
    else:
        avg_latency = 0.0
        max_latency = 0.0

    success_rate = success_count / iterations if iterations > 0 else 0.0

    # Error type counts
    error_types: Dict[str, int] = {}
    for err in errors:
        # Extract error type
        if ":" in err:
            err_type = err.split(":")[1].strip().split(" ")[0]
        else:
            err_type = "unknown"
        error_types[err_type] = error_types.get(err_type, 0) + 1

    passed = success_rate >= 0.99 and not resource_leaks  # 99% success rate and no leaks

    return {
        "test": "config_reload_stress",
        "passed": passed,
        "successRate": round(success_rate, 4),
        "avgLatencyMs": round(avg_latency, 2),
        "maxLatencyMs": round(max_latency, 2),
        "errors": list(set(errors)),  # Unique errors
        "resourceLeaks": resource_leaks,
        "details": {
            "iterations": iterations,
            "success_count": success_count,
            "error_count": len(errors),
            "error_types": error_types,
            "initial_fd_count": initial_resources["fd_count"],
            "final_fd_count": final_resources["fd_count"],
            "initial_rss_mb": initial_resources["rss_mb"],
            "final_rss_mb": final_resources["rss_mb"],
            "memory_growth_mb": round(total_memory_growth, 2),
            "fd_leak_detected": fd_leak,
            "memory_leak_detected": memory_leak,
            "resource_samples": resource_samples,
        }
    }


def main():
    """Main entry point."""
    # Allow iteration count override via env
    iterations = int(os.environ.get("STRESS_ITERATIONS", "1000"))

    print(f"Running config_reload_stress with {iterations} iterations...")
    result = run_stress_test(iterations)

    print(f"Success rate: {result['successRate']*100:.2f}%")
    print(f"Avg latency: {result['avgLatencyMs']:.2f} ms")
    print(f"Max latency: {result['maxLatencyMs']:.2f} ms")
    print(f"Errors: {result['details']['error_count']}")
    print(f"Resource leaks: {result['resourceLeaks']}")
    print(f"Passed: {result['passed']}")

    # Output structured JSON for workflow
    print("\n---STRUCTURED_OUTPUT---")
    print(json.dumps(result, indent=2))

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())