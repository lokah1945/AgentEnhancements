#!/usr/bin/env python3
"""
Stress test: concurrent_mocked_calls
Run 50 concurrent preflight_context calls with mocked Ollama
"""

import json
import sys
import tempfile
import time
import threading
import concurrent.futures
import psutil
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch, MagicMock
from typing import List, Dict, Any
from dataclasses import dataclass

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap


@dataclass
class StressTestResult:
    test: str
    passed: bool
    success_rate: float
    avg_latency_ms: float
    max_latency_ms: float
    errors: List[str]
    resource_leaks: bool
    details: Dict[str, Any]


class OllamaFixture:
    """Scripted Ollama /api/chat endpoint recording every request."""

    def __init__(self, responses, delay=0.0):
        self.responses = list(responses)
        self.delay = delay
        self.requests = []
        self.lock = threading.Lock()

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                content_length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(content_length)) if content_length else {}
                record = {
                    "received_at": time.monotonic(),
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "payload": body,
                }
                with outer.lock:
                    outer.requests.append(record)
                if outer.delay:
                    time.sleep(outer.delay)
                item = None
                with outer.lock:
                    item = outer.responses.pop(0) if outer.responses else None
                if item is None:
                    status, document = 200, {"message": {"content": "{}"}}
                elif isinstance(item, tuple):
                    status, document = item
                else:
                    status, document = 200, item
                raw = json.dumps(document).encode()
                record["response"] = document
                record["status"] = status
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    record["completed_at"] = time.monotonic()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=1.0)

    @staticmethod
    def selection(decision, **extra):
        """Create an Ollama-format response with a selection."""
        content = json.dumps({"decision": decision, **extra})
        return {
            "model": "functiongemma:270m",
            "message": {"role": "assistant", "content": content},
            "done": True
        }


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


def run_single_preflight(fixture, test_env, iteration: int) -> Dict[str, Any]:
    """Run a single preflight_context call and return timing/result."""
    start_time = time.monotonic()
    error = None
    result_data = None

    try:
        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):
            result = ap.preflight_context(
                "codex", f"test prompt iteration {iteration}", {},
                fallback=lambda a, p: "legacy context"
            )
            result_data = {
                "effective_mode": result.effective_mode,
                "requested_mode": result.requested_mode,
                "fallback_reason": result.fallback_reason,
                "context_length": len(result.context) if result.context else 0
            }
    except Exception as e:
        error = f"{type(e).__name__}: {e}"

    end_time = time.monotonic()
    latency_ms = (end_time - start_time) * 1000

    return {
        "iteration": iteration,
        "latency_ms": latency_ms,
        "error": error,
        "result": result_data
    }


def monitor_resources(process, interval=0.01, stop_event=None) -> Dict[str, Any]:
    """Monitor file handles and memory for the current process."""
    max_fds = 0
    max_memory_mb = 0
    samples = 0

    while not (stop_event and stop_event.is_set()):
        try:
            max_fds = max(max_fds, process.num_fds())
            max_memory_mb = max(max_memory_mb, process.memory_info().rss / 1024 / 1024)
            samples += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            break
        time.sleep(interval)

    return {
        "max_file_descriptors": max_fds,
        "max_memory_mb": max_memory_mb,
        "samples": samples
    }


def run_stress_test(iterations: int = 50) -> StressTestResult:
    """Run the concurrent mocked calls stress test."""

    # Set longer deadline for testing (15 seconds)
    os.environ["AE_PREFLIGHT_DEADLINE_MS"] = "15000"

    # Create shared fixture with enough responses for all iterations
    # Each call needs 1 response (abstain decision)
    responses = [OllamaFixture.selection("abstain") for _ in range(iterations)]
    fixture = OllamaFixture(responses, delay=0.001)  # 1ms delay per response

    # Create test environment
    test_env = TestEnvironment()
    test_env.write_model({
        "mode": 3,
        "endpoint": fixture.endpoint,
        "model": "functiongemma:270m"
    })

    # Monitor resources in background
    process = psutil.Process(os.getpid())
    stop_monitor = threading.Event()
    monitor_thread = threading.Thread(target=monitor_resources,
                                       args=(process, 0.01, stop_monitor),
                                       daemon=True)
    monitor_thread.start()

    # Record initial resource state
    initial_fds = process.num_fds()
    initial_memory_mb = process.memory_info().rss / 1024 / 1024

    latencies = []
    errors = []
    successful_calls = 0
    results = []

    try:
        # Run concurrent calls
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor:
            futures = [
                executor.submit(run_single_preflight, fixture, test_env, i)
                for i in range(iterations)
            ]

            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                results.append(result)

                if result["error"]:
                    errors.append(result["error"])
                else:
                    successful_calls += 1
                    latencies.append(result["latency_ms"])

    finally:
        # Stop monitoring
        stop_monitor.set()
        monitor_thread.join(timeout=2.0)

        # Clean up
        fixture.stop()
        test_env.cleanup()

    # Record final resource state
    final_fds = process.num_fds()
    final_memory_mb = process.memory_info().rss / 1024 / 1024

    # Calculate statistics
    success_rate = successful_calls / iterations if iterations > 0 else 0.0
    avg_latency_ms = sum(latencies) / len(latencies) if latencies else 0.0
    max_latency_ms = max(latencies) if latencies else 0.0

    # Check for resource leaks
    fd_leak = final_fds - initial_fds > 10  # Allow small variance
    memory_leak = final_memory_mb - initial_memory_mb > 50  # Allow 50MB variance
    resource_leaks = fd_leak or memory_leak

    # Determine if test passed
    passed = (
        success_rate >= 0.95 and  # At least 95% success rate
        len(errors) == 0 and       # No errors
        not resource_leaks         # No resource leaks
    )

    return StressTestResult(
        test="concurrent_mocked_calls",
        passed=passed,
        success_rate=success_rate,
        avg_latency_ms=avg_latency_ms,
        max_latency_ms=max_latency_ms,
        errors=errors,
        resource_leaks=resource_leaks,
        details={
            "iterations": iterations,
            "successful_calls": successful_calls,
            "failed_calls": len(errors),
            "initial_fds": initial_fds,
            "final_fds": final_fds,
            "fd_delta": final_fds - initial_fds,
            "initial_memory_mb": initial_memory_mb,
            "final_memory_mb": final_memory_mb,
            "memory_delta_mb": final_memory_mb - initial_memory_mb,
            "latencies": latencies,
            "all_results": results
        }
    )


def main():
    """Main entry point for the stress test."""
    print(f"Running concurrent_mocked_calls stress test (50 iterations)...")
    print("=" * 60)

    # Run the stress test
    result = run_stress_test(50)

    # Print results
    print(f"\nTest: {result.test}")
    print(f"Passed: {result.passed}")
    print(f"Success Rate: {result.success_rate:.2%}")
    print(f"Avg Latency: {result.avg_latency_ms:.2f} ms")
    print(f"Max Latency: {result.max_latency_ms:.2f} ms")
    print(f"Errors: {len(result.errors)}")
    print(f"Resource Leaks: {result.resource_leaks}")

    if result.errors:
        print("\nError details:")
        for err in result.errors[:10]:  # Show first 10 errors
            print(f"  - {err}")

    print(f"\nResource Details:")
    details = result.details
    print(f"  Initial FDs: {details['initial_fds']}")
    print(f"  Final FDs: {details['final_fds']}")
    print(f"  FD Delta: {details['fd_delta']}")
    print(f"  Initial Memory: {details['initial_memory_mb']:.1f} MB")
    print(f"  Final Memory: {details['final_memory_mb']:.1f} MB")
    print(f"  Memory Delta: {details['memory_delta_mb']:.1f} MB")

    # Output structured result
    structured_output = {
        "test": result.test,
        "passed": result.passed,
        "successRate": result.success_rate,
        "avgLatencyMs": result.avg_latency_ms,
        "maxLatencyMs": result.max_latency_ms,
        "errors": result.errors,
        "resourceLeaks": result.resource_leaks,
        "details": result.details
    }

    print("\n---STRUCTURED_OUTPUT---")
    print(json.dumps(structured_output, indent=2))

    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())