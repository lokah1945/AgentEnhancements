#!/usr/bin/env python3
"""
Stress Test: large_catalog_search
Test with maximum search hints and lookup queries
Iterations: 10

Measures: success rate, avg latency, max latency, error types
Checks for resource leaks (file handles, memory growth)
"""

import sys
import os
import json
import time
import tempfile
import threading
import gc
import resource
import psutil
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch, MagicMock
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, asdict

# Add scripts to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap


@dataclass
class IterationResult:
    iteration: int
    success: bool
    latency_ms: float
    error: str = ""
    memory_mb: float = 0.0
    fds_open: int = 0


@dataclass
class StressTestResult:
    test: str
    passed: bool
    successRate: float
    avgLatencyMs: float
    maxLatencyMs: float
    errors: List[str]
    resourceLeaks: bool
    details: Dict[str, Any]


class MockOllamaServer:
    """Scripted Ollama /api/chat endpoint for stress testing."""

    def __init__(self, responses, delay=0.0):
        self.responses = list(responses)
        self.delay = delay
        self.requests = []
        self._lock = threading.Lock()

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
                with outer._lock:
                    outer.requests.append(record)
                if outer.delay:
                    time.sleep(outer.delay)
                with outer._lock:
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
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=1.0)

    @staticmethod
    def selection(decision, **extra):
        """Create an Ollama-format response with a selection."""
        content = json.dumps({"decision": decision, **extra})
        return {
            "model": "functiongemma:270m",
            "message": {"role": "assistant", "content": content},
            "done": True
        }

    @staticmethod
    def selection_max_items():
        """Selection with MAX_ITEMS (12) to stress test."""
        items = [{"id": f"skill:skill-{i}", "reason": f"reason {i}"} for i in range(12)]
        return MockOllamaServer.selection("selected", items=items)

    @staticmethod
    def selection_max_queries():
        """Selection with lookup and MAX_LOOKUP_QUERIES (4)."""
        return MockOllamaServer.selection("lookup", queries=[f"query {i}" for i in range(4)])


class StressTestEnvironment:
    """Isolated test environment with temp ui.api.json and resource tracking."""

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

        # Baseline resource measurements
        self.process = psutil.Process()
        self.baseline_memory = self.process.memory_info().rss / 1024 / 1024  # MB
        self.baseline_fds = self.process.num_fds() if hasattr(self.process, 'num_fds') else 0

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

    def get_resource_usage(self):
        """Get current resource usage."""
        gc.collect()
        mem = self.process.memory_info().rss / 1024 / 1024  # MB
        fds = self.process.num_fds() if hasattr(self.process, 'num_fds') else 0
        return {
            "memory_mb": mem,
            "memory_delta_mb": mem - self.baseline_memory,
            "fds": fds,
            "fds_delta": fds - self.baseline_fds
        }


def run_single_iteration(iteration: int, tc: StressTestEnvironment, mock_ollama: MockOllamaServer) -> IterationResult:
    """Run a single stress test iteration with max search hints and lookup queries."""
    start_time = time.monotonic()

    try:
        # Configure for maximum search hints and lookup queries
        tc.write_model({
            "mode": 3,
            "endpoint": mock_ollama.endpoint,
            "model": "functiongemma:270m"
        })
        config = ap.load_model_config()

        # Create a complex prompt that will trigger max search hints and lookup
        prompt = (
            "I need to optimize a complex PostgreSQL query that joins 15 tables with "
            "multiple subqueries, window functions, and CTEs. The query is running "
            "slowly on a 500GB database. I also need to set up monitoring for query "
            "performance, create indexes, analyze execution plans, and implement "
            "caching strategies. Additionally, I need to write documentation for the "
            "optimization process, create a deployment script, set up CI/CD pipelines, "
            "configure logging and alerting, and implement automated testing for the "
            "database changes."
        )

        # Mock provisioning to succeed
        with patch.object(ap, 'provision_ollama_if_needed',
                          return_value=ap.ProvisionResult(True, "OK")):
            deadline = ap.Deadline(10.0)
            selection = ap.run_local_selection(prompt, config, deadline)

        latency_ms = (time.monotonic() - start_time) * 1000

        # Verify we got a valid selection
        if selection.decision not in ("selected", "abstain", "lookup", "unresolved"):
            return IterationResult(
                iteration=iteration,
                success=False,
                latency_ms=latency_ms,
                error=f"Invalid decision: {selection.decision}"
            )

        # Get resource usage
        resources = tc.get_resource_usage()

        return IterationResult(
            iteration=iteration,
            success=True,
            latency_ms=latency_ms,
            memory_mb=resources["memory_mb"],
            fds_open=resources["fds"]
        )

    except ap.PreflightError as e:
        latency_ms = (time.monotonic() - start_time) * 1000
        resources = tc.get_resource_usage()
        return IterationResult(
            iteration=iteration,
            success=False,
            latency_ms=latency_ms,
            error=f"PreflightError: {e.code}",
            memory_mb=resources["memory_mb"],
            fds_open=resources["fds"]
        )
    except Exception as e:
        latency_ms = (time.monotonic() - start_time) * 1000
        resources = tc.get_resource_usage()
        return IterationResult(
            iteration=iteration,
            success=False,
            latency_ms=latency_ms,
            error=f"{type(e).__name__}: {str(e)[:200]}",
            memory_mb=resources["memory_mb"],
            fds_open=resources["fds"]
        )


def run_stress_test(iterations: int = 10) -> StressTestResult:
    """Run the large catalog search stress test."""
    print(f"Starting stress test: large_catalog_search with {iterations} iterations")

    tc = StressTestEnvironment()
    mock_ollama = None
    results = []
    errors = []

    try:
        # Create mock Ollama server with responses for each iteration
        # Each iteration needs up to 2 responses (selection + optional lookup)
        responses = []
        for _ in range(iterations):
            # First response: either selected with max items or lookup
            responses.append(MockOllamaServer.selection_max_items())
            # Second response (if lookup): selected with items
            responses.append(MockOllamaServer.selection_max_items())

        mock_ollama = MockOllamaServer(responses)

        # Warm-up iteration (not counted)
        print("Running warm-up...")
        warmup = run_single_iteration(0, tc, mock_ollama)

        # Actual stress test iterations
        print(f"Running {iterations} stress test iterations...")
        for i in range(1, iterations + 1):
            print(f"  Iteration {i}/{iterations}...", end=" ", flush=True)
            result = run_single_iteration(i, tc, mock_ollama)
            results.append(result)

            if result.success:
                print(f"OK ({result.latency_ms:.1f}ms)")
            else:
                print(f"FAILED: {result.error}")
                errors.append(f"Iteration {i}: {result.error}")

            # Small delay between iterations
            time.sleep(0.05)

        # Calculate metrics
        successful = [r for r in results if r.success]
        success_rate = len(successful) / len(results) if results else 0

        if successful:
            latencies = [r.latency_ms for r in successful]
            avg_latency = sum(latencies) / len(latencies)
            max_latency = max(latencies)
        else:
            avg_latency = 0
            max_latency = 0

        # Check for resource leaks
        final_resources = tc.get_resource_usage()
        memory_leak = final_resources["memory_delta_mb"] > 50  # >50MB growth
        fd_leak = final_resources["fds_delta"] > 10  # >10 FD growth
        resource_leaks = memory_leak or fd_leak

        # Overall pass/fail
        passed = success_rate >= 0.8 and not resource_leaks  # 80% success rate threshold

        return StressTestResult(
            test="large_catalog_search",
            passed=passed,
            successRate=round(success_rate * 100, 2),
            avgLatencyMs=round(avg_latency, 2),
            maxLatencyMs=round(max_latency, 2),
            errors=errors,
            resourceLeaks=resource_leaks,
            details={
                "iterations": iterations,
                "successful": len(successful),
                "failed": len(results) - len(successful),
                "latencies_ms": [r.latency_ms for r in successful],
                "memory_delta_mb": round(final_resources["memory_delta_mb"], 2),
                "fd_delta": final_resources["fds_delta"],
                "memory_leak_detected": memory_leak,
                "fd_leak_detected": fd_leak,
                "final_memory_mb": round(final_resources["memory_mb"], 2),
                "final_fds": final_resources["fds"]
            }
        )

    finally:
        if mock_ollama:
            mock_ollama.stop()
        tc.cleanup()


def main():
    """Run the stress test and output structured result."""
    result = run_stress_test(10)

    # Print summary
    print("\n" + "=" * 60)
    print("STRESS TEST RESULTS: large_catalog_search")
    print("=" * 60)
    print(f"Test: {result.test}")
    print(f"Passed: {result.passed}")
    print(f"Success Rate: {result.successRate}%")
    print(f"Avg Latency: {result.avgLatencyMs} ms")
    print(f"Max Latency: {result.maxLatencyMs} ms")
    print(f"Errors: {len(result.errors)}")
    print(f"Resource Leaks: {result.resourceLeaks}")
    if result.errors:
        print("\nErrors:")
        for e in result.errors:
            print(f"  - {e}")
    print("\nDetails:")
    for k, v in result.details.items():
        print(f"  {k}: {v}")

    # Output structured result
    print("\n---STRUCTURED_OUTPUT---")
    print(json.dumps(asdict(result), indent=2))

    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())