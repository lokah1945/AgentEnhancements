#!/usr/bin/env python3
"""
Stress Test: Rapid Sequential Calls to preflight_context with mocked Ollama

Tests the adaptive preflight Mode 3 (local Ollama) under rapid sequential load:
- 100 rapid sequential calls
- Measures success rate, avg latency, max latency, error types
- Checks for resource leaks (file handles, memory growth)
"""

import sys
import os
import json
import tempfile
import time
import threading
import gc
import resource
import psutil
import tracemalloc
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch, MagicMock
from typing import Dict, List, Any, Optional, Callable
from dataclasses import dataclass, asdict

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap


# =============================================================================
# TEST INFRASTRUCTURE
# =============================================================================

@dataclass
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
                with outer.lock:
                    record = {
                        "received_at": time.monotonic(),
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "payload": body,
                    }
                    outer.requests.append(record)

                if outer.delay:
                    time.sleep(outer.delay)

                with outer.lock:
                    item = outer.responses.pop(0) if outer.responses else None

                if item is None:
                    status, document = 200, {"message": {"content": "{}"}}
                elif isinstance(item, tuple):
                    status, document = item
                else:
                    status, document = 200, item

                raw = json.dumps(document).encode()
                with outer.lock:
                    record["response"] = document
                    record["status"] = status
                    record["completed_at"] = time.monotonic()

                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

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


# =============================================================================
# RESOURCE MONITORING
# =============================================================================

class ResourceMonitor:
    """Monitor file handles, memory, and other resources during test."""

    def __init__(self):
        self.process = psutil.Process()
        self.start_fds = self._get_fd_count()
        self.start_memory_mb = self.process.memory_info().rss / (1024 * 1024)
        self.peak_memory_mb = self.start_memory_mb
        self.fd_samples = []
        self.memory_samples = []
        self._monitoring = False
        self._monitor_thread = None

    def _get_fd_count(self):
        """Get current file descriptor count."""
        try:
            return len(self.process.open_files())
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            return 0

    def start(self):
        """Start background monitoring."""
        self._monitoring = True
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor_thread.start()

    def stop(self):
        """Stop background monitoring."""
        self._monitoring = False
        if self._monitor_thread:
            self._monitor_thread.join(timeout=1.0)

    def _monitor_loop(self):
        """Background loop to sample resources."""
        while self._monitoring:
            try:
                fds = self._get_fd_count()
                mem_mb = self.process.memory_info().rss / (1024 * 1024)
                self.fd_samples.append(fds)
                self.memory_samples.append(mem_mb)
                self.peak_memory_mb = max(self.peak_memory_mb, mem_mb)
            except Exception:
                pass
            time.sleep(0.01)  # 10ms sampling

    def sample(self):
        """Take a manual sample."""
        fds = self._get_fd_count()
        mem_mb = self.process.memory_info().rss / (1024 * 1024)
        self.fd_samples.append(fds)
        self.memory_samples.append(mem_mb)
        self.peak_memory_mb = max(self.peak_memory_mb, mem_mb)

    def get_stats(self) -> Dict[str, Any]:
        """Get resource statistics."""
        end_fds = self._get_fd_count()
        end_memory_mb = self.process.memory_info().rss / (1024 * 1024)

        return {
            "start_fds": self.start_fds,
            "end_fds": end_fds,
            "fd_leaked": end_fds - self.start_fds,
            "max_fds": max(self.fd_samples) if self.fd_samples else self.start_fds,
            "start_memory_mb": round(self.start_memory_mb, 2),
            "end_memory_mb": round(end_memory_mb, 2),
            "peak_memory_mb": round(self.peak_memory_mb, 2),
            "memory_growth_mb": round(end_memory_mb - self.start_memory_mb, 2),
            "memory_samples": len(self.memory_samples),
        }

    def has_resource_leak(self) -> bool:
        """Check if there's a resource leak (FD leak > 5 or memory growth > 50MB)."""
        stats = self.get_stats()
        fd_leak = stats["fd_leaked"] > 5
        memory_leak = stats["memory_growth_mb"] > 50
        return fd_leak or memory_leak


# =============================================================================
# STRESS TEST
# =============================================================================

def run_rapid_sequential_calls(iterations: int = 100) -> Dict[str, Any]:
    """Run rapid sequential calls to preflight_context and measure performance."""

    # Create test environment
    tc = TestEnvironment()
    fixture = None
    monitor = ResourceMonitor()

    try:
        # Create Ollama fixture with fast responses
        fixture = OllamaFixture([
            OllamaFixture.selection("selected", items=[
                {"id": "skill:postgresql-optimization", "reason": "query optimization"}
            ])
        ] * iterations)  # Pre-populate with enough responses

        tc.write_model({
            "mode": 3,
            "endpoint": fixture.endpoint,
            "model": "functiongemma:270m"
        })

        # Warm up - ensure config is loaded
        config = ap.load_model_config()
        assert config.mode == 3

        # Start resource monitoring
        monitor.start()

        # Metrics collection
        latencies = []
        errors = []
        success_count = 0

        # Mock provisioning to always succeed
        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):

            for i in range(iterations):
                start = time.perf_counter()

                try:
                    result = ap.preflight_context(
                        "codex",
                        f"test prompt iteration {i}",
                        {},
                        fallback=lambda a, p: "legacy context"
                    )

                    elapsed_ms = (time.perf_counter() - start) * 1000
                    latencies.append(elapsed_ms)

                    if result.effective_mode == 3:
                        success_count += 1
                    else:
                        errors.append({
                            "iteration": i,
                            "error": f"fallback to mode 0: {result.fallback_reason}",
                            "fallback_reason": result.fallback_reason
                        })

                except Exception as e:
                    elapsed_ms = (time.perf_counter() - start) * 1000
                    latencies.append(elapsed_ms)
                    errors.append({
                        "iteration": i,
                        "error": type(e).__name__,
                        "message": str(e)
                    })

                # Periodic resource sampling
                if i % 10 == 0:
                    monitor.sample()

        # Stop monitoring
        monitor.stop()

        # Final sample
        monitor.sample()

        # Calculate metrics
        total_calls = iterations
        success_rate = success_count / total_calls if total_calls > 0 else 0
        avg_latency_ms = sum(latencies) / len(latencies) if latencies else 0
        max_latency_ms = max(latencies) if latencies else 0
        min_latency_ms = min(latencies) if latencies else 0

        # Error analysis
        error_types = {}
        for err in errors:
            err_type = err.get("error", "unknown")
            error_types[err_type] = error_types.get(err_type, 0) + 1

        # Resource stats
        resource_stats = monitor.get_stats()
        resource_leak = monitor.has_resource_leak()

        # Force garbage collection and check again
        gc.collect()
        time.sleep(0.1)
        final_resource_stats = monitor.get_stats()

        return {
            "test": "rapid_sequential_calls",
            "passed": success_rate == 1.0 and not resource_leak and len(errors) == 0,
            "successRate": round(success_rate, 4),
            "avgLatencyMs": round(avg_latency_ms, 2),
            "maxLatencyMs": round(max_latency_ms, 2),
            "minLatencyMs": round(min_latency_ms, 2),
            "totalCalls": total_calls,
            "successCount": success_count,
            "errorCount": len(errors),
            "errors": errors[:20],  # Limit to first 20 errors
            "errorTypes": error_types,
            "resourceLeaks": resource_leak,
            "resourceStats": resource_stats,
            "finalResourceStats": final_resource_stats,
            "details": {
                "iterations": iterations,
                "latencyPercentiles": {
                    "p50": round(sorted(latencies)[len(latencies)//2], 2) if latencies else 0,
                    "p90": round(sorted(latencies)[int(len(latencies)*0.9)], 2) if latencies else 0,
                    "p95": round(sorted(latencies)[int(len(latencies)*0.95)], 2) if latencies else 0,
                    "p99": round(sorted(latencies)[int(len(latencies)*0.99)], 2) if latencies else 0,
                } if latencies else {},
                "fixtureRequests": len(fixture.requests) if fixture else 0,
            }
        }

    finally:
        if fixture:
            fixture.stop()
        tc.cleanup()


# =============================================================================
# MAIN
# =============================================================================

def main():
    """Run the stress test and output structured results."""
    print("=" * 70)
    print("STRESS TEST: Rapid Sequential Calls (100 iterations)")
    print("=" * 70)
    print()

    iterations = 100
    print(f"Running {iterations} rapid sequential calls to preflight_context...")
    print()

    result = run_rapid_sequential_calls(iterations)

    print(f"Success Rate: {result['successRate']*100:.1f}%")
    print(f"Avg Latency: {result['avgLatencyMs']:.2f} ms")
    print(f"Max Latency: {result['maxLatencyMs']:.2f} ms")
    print(f"Min Latency: {result['minLatencyMs']:.2f} ms")
    print(f"Total Calls: {result['totalCalls']}")
    print(f"Successful: {result['successCount']}")
    print(f"Errors: {result['errorCount']}")
    print(f"Resource Leaks: {'YES' if result['resourceLeaks'] else 'NO'}")
    print()

    if result['errors']:
        print("Errors (first 20):")
        for err in result['errors']:
            print(f"  Iteration {err['iteration']}: {err['error']} - {err.get('message', err.get('fallback_reason', ''))}")
        print()

    if result['errorTypes']:
        print("Error Types:")
        for err_type, count in result['errorTypes'].items():
            print(f"  {err_type}: {count}")
        print()

    print("Resource Stats:")
    rs = result['resourceStats']
    print(f"  Start FDs: {rs['start_fds']}, End FDs: {rs['end_fds']}, Leaked: {rs['fd_leaked']}")
    print(f"  Start Memory: {rs['start_memory_mb']:.2f} MB, End: {rs['end_memory_mb']:.2f} MB")
    print(f"  Peak Memory: {rs['peak_memory_mb']:.2f} MB, Growth: {rs['memory_growth_mb']:.2f} MB")
    print()

    if result['details'].get('latencyPercentiles'):
        print("Latency Percentiles:")
        for p, v in result['details']['latencyPercentiles'].items():
            print(f"  {p}: {v:.2f} ms")
        print()

    print(f"Fixture Requests Captured: {result['details'].get('fixtureRequests', 0)}")
    print()
    print("=" * 70)
    print(f"TEST {'PASSED' if result['passed'] else 'FAILED'}")
    print("=" * 70)

    # Output structured result
    print("\n---STRUCTURED_OUTPUT---")
    print(json.dumps(result, indent=2))

    return 0 if result['passed'] else 1


if __name__ == "__main__":
    sys.exit(main())