#!/usr/bin/env python3
"""Comprehensive performance benchmarks for Mode 3 components.

Benchmarks the core functions in adaptive_preflight.py and registry.py
with statistical analysis (min, max, mean, median, p50, p95, p99, stddev, ops/sec).
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch, MagicMock

# Add script directory to path
SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import adaptive_preflight
import registry
import context_budget
import api_config


@dataclass
class BenchmarkResult:
    name: str
    iterations: int
    min_ms: float
    max_ms: float
    mean_ms: float
    median_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    stddev_ms: float
    ops_per_second: float
    peak_memory_mb: Optional[float] = None
    current_memory_mb: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        result = {
            "name": self.name,
            "iterations": self.iterations,
            "min_ms": round(self.min_ms, 4),
            "max_ms": round(self.max_ms, 4),
            "mean_ms": round(self.mean_ms, 4),
            "median_ms": round(self.median_ms, 4),
            "p50_ms": round(self.p50_ms, 4),
            "p95_ms": round(self.p95_ms, 4),
            "p99_ms": round(self.p99_ms, 4),
            "stddev_ms": round(self.stddev_ms, 4),
            "ops_per_second": round(self.ops_per_second, 2),
        }
        if self.peak_memory_mb is not None:
            result["peak_memory_mb"] = round(self.peak_memory_mb, 2)
        if self.current_memory_mb is not None:
            result["current_memory_mb"] = round(self.current_memory_mb, 2)
        return result


def percentile(data: List[float], p: float) -> float:
    """Calculate percentile (0-100)."""
    if not data:
        return 0.0
    sorted_data = sorted(data)
    k = (len(sorted_data) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_data) - 1)
    if f == c:
        return sorted_data[f]
    return sorted_data[f] + (sorted_data[c] - sorted_data[f]) * (k - f)


def run_benchmark(
    name: str,
    func: Callable,
    iterations: int,
    warmup: int = 100,
    *args,
    **kwargs
) -> BenchmarkResult:
    """Run a benchmark with warmup and statistical analysis."""
    # Warmup
    for _ in range(warmup):
        func(*args, **kwargs)

    # Measured runs
    times = []
    for _ in range(iterations):
        start = time.perf_counter()
        func(*args, **kwargs)
        end = time.perf_counter()
        times.append((end - start) * 1000)  # Convert to milliseconds

    times.sort()
    total_time = sum(times) / 1000.0  # Total time in seconds
    ops_per_sec = iterations / total_time if total_time > 0 else 0

    return BenchmarkResult(
        name=name,
        iterations=iterations,
        min_ms=times[0],
        max_ms=times[-1],
        mean_ms=statistics.mean(times),
        median_ms=statistics.median(times),
        p50_ms=percentile(times, 50),
        p95_ms=percentile(times, 95),
        p99_ms=percentile(times, 99),
        stddev_ms=statistics.stdev(times) if len(times) > 1 else 0.0,
        ops_per_second=ops_per_sec,
    )


def run_benchmark_with_memory(
    name: str,
    func: Callable,
    iterations: int,
    warmup: int = 100,
    *args,
    **kwargs
) -> BenchmarkResult:
    """Run a benchmark with memory tracking."""
    # Warmup
    for _ in range(warmup):
        func(*args, **kwargs)

    # Measured runs with memory tracking
    times = []
    peak_memory = 0
    current_memory = 0

    for _ in range(iterations):
        tracemalloc.start()
        start = time.perf_counter()
        func(*args, **kwargs)
        end = time.perf_counter()
        current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        times.append((end - start) * 1000)
        peak_memory = max(peak_memory, peak)
        current_memory = max(current_memory, current)

    times.sort()
    total_time = sum(times) / 1000.0
    ops_per_sec = iterations / total_time if total_time > 0 else 0

    return BenchmarkResult(
        name=name,
        iterations=iterations,
        min_ms=times[0],
        max_ms=times[-1],
        mean_ms=statistics.mean(times),
        median_ms=statistics.median(times),
        p50_ms=percentile(times, 50),
        p95_ms=percentile(times, 95),
        p99_ms=percentile(times, 99),
        stddev_ms=statistics.stdev(times) if len(times) > 1 else 0.0,
        ops_per_second=ops_per_sec,
        peak_memory_mb=peak_memory / (1024 * 1024),
        current_memory_mb=current_memory / (1024 * 1024),
    )


# =============================================================================
# Benchmark 1: load_model_config
# =============================================================================

def benchmark_load_model_config():
    """Benchmark load_model_config with various configs."""
    configs = [
        {},  # Empty config -> Mode 0
        {"preflight": {"mode": 0}},
        {"preflight": {"mode": 1}},
        {"preflight": {"mode": 2, "endpoint": "https://api.openai.com/v1", "sdk": "openai", "model": "gpt-4", "api_key_ref": "TEST_KEY"}},
        {"preflight": {"mode": 3, "model": "functiongemma:270m", "endpoint": "http://127.0.0.1:11434"}},
    ]

    def run_all_configs():
        for config in configs:
            adaptive_preflight.load_model_config(config)

    return run_benchmark("load_model_config", run_all_configs, 10000, 100)


# =============================================================================
# Benchmark 2: Deadline creation + remaining()
# =============================================================================

def benchmark_deadline():
    """Benchmark Deadline creation and remaining() calls."""

    def create_and_check():
        deadline = adaptive_preflight.Deadline(2.0)
        _ = deadline.remaining()
        _ = deadline.remaining()
        _ = deadline.expired
        _ = deadline.timeout()

    return run_benchmark("Deadline creation + remaining()", create_and_check, 100000, 100)


# =============================================================================
# Benchmark 3: parse_json_payload
# =============================================================================

def benchmark_parse_json_payload():
    """Benchmark parse_json_payload with various JSON sizes."""
    payloads = [
        '{"decision": "selected", "items": [{"id": "skill:test", "required": true, "reason": "test"}]}',  # Small
        '{"decision": "selected", "items": ' + json.dumps([{"id": f"skill:test{i}", "required": True, "reason": "test"} for i in range(10)]) + '}',  # Medium (10 items)
        '```json\n{"decision": "selected", "items": ' + json.dumps([{"id": f"skill:test{i}", "required": True, "reason": "test"} for i in range(12)]) + '}\n```',  # Fenced
        '  \n  \n  {"decision": "abstain", "items": [], "reason": "no capabilities needed"}  \n  ',  # With whitespace
    ]

    def parse_all():
        for payload in payloads:
            adaptive_preflight.parse_json_payload(payload)

    return run_benchmark("parse_json_payload", parse_all, 10000, 100)


def benchmark_parse_selection():
    """Benchmark the one selection validator shared by Modes 1-3."""
    ids = [f"skill:test{i}" for i in range(adaptive_preflight.CANDIDATE_LIMIT)]
    payloads = [
        {"decision": "selected", "ids": ids[:1], "reason": "test"},
        {"decision": "selected", "ids": ids[:3], "reason": "x" * 120},
        {"decision": "abstain", "ids": [], "reason": "ordinary tools"},
    ]

    def parse_all():
        for payload in payloads:
            adaptive_preflight.parse_selection(payload, ids)

    return run_benchmark("parse_selection", parse_all, 10000, 100)


# =============================================================================
# Benchmark 4: _valid_ollama_endpoint
# =============================================================================

def benchmark_valid_ollama_endpoint():
    """Benchmark _valid_ollama_endpoint with various endpoints."""
    endpoints = [
        "http://127.0.0.1:11434",
        "http://localhost:11434",
        "http://[::1]:11434",
        "https://127.0.0.1:11434",
        "http://127.0.0.1:11434/",
        "http://127.0.0.1:11434/api",
        "http://192.168.1.1:11434",  # Invalid - not loopback
        "https://api.openai.com/v1",  # Invalid - not loopback
        "http://user:pass@127.0.0.1:11434",  # Invalid - credentials
        "http://127.0.0.1:11434#fragment",  # Invalid - fragment
        "ftp://127.0.0.1:11434",  # Invalid - wrong scheme
        "::ffff:127.0.0.1",  # IPv4-mapped IPv6
    ]

    def check_all():
        for endpoint in endpoints:
            adaptive_preflight._valid_ollama_endpoint(endpoint)

    return run_benchmark("_valid_ollama_endpoint", check_all, 100000, 100)


# =============================================================================
# Benchmark 5: registry_revision
# =============================================================================

def benchmark_registry_revision():
    """Benchmark registry_revision."""

    return run_benchmark("registry_revision", adaptive_preflight.registry_revision, 1000, 100)


# =============================================================================
# Benchmark 6: build_package
# =============================================================================

def benchmark_build_package():
    """Benchmark build_package with various item counts."""
    # Create test selections with different item counts
    selections = []
    for count in [1, 3, 6, 9, 12]:
        items = [
            adaptive_preflight.SelectionItem(id=f"skill:test-skill-{i}", required=True, reason=f"reason {i}")
            for i in range(count)
        ]
        selections.append(adaptive_preflight.Selection(decision="selected", items=items))

    # Mock registry.find_entry to avoid filesystem operations
    from unittest.mock import patch

    def build_all():
        with patch('adaptive_preflight._registry') as mock_registry_module:
            mock_registry = MagicMock()
            mock_registry_module.return_value = mock_registry

            def mock_find_entry(item_id):
                # Return a mock entry for any skill: ID
                if item_id.startswith("skill:"):
                    return {
                        "id": item_id,
                        "type": "skill",
                        "name": item_id[6:],  # Remove "skill:" prefix
                        "description": f"Mock skill {item_id}",
                        "source_path": "/mock/path.md",
                    }
                return None

            mock_registry.find_entry.side_effect = mock_find_entry

            for selection in selections:
                adaptive_preflight.build_package(selection, agent="claude-code", event={})

    # Reduced iterations because even mocked, it does registry lookups
    return run_benchmark("build_package (mocked registry)", build_all, 1000, 100)


# =============================================================================
# Benchmark 7: render_package
# =============================================================================

def benchmark_render_package():
    """Benchmark render_package with various item counts."""
    # Create test packages with different item counts
    packages = []
    for count in [1, 3, 6, 9, 12]:
        items = [
            adaptive_preflight.ResolvedItem(
                id=f"skill:test-skill-{i}",
                type="skill",
                ref=f"/path/to/skill-{i}.md",
                delivery="direct_read",
                purpose=f"Test skill {i}",
                required=True,
            )
            for i in range(count)
        ]
        packages.append(items)

    revision = "abc123def456"

    def render_all():
        for package in packages:
            adaptive_preflight.render_package(package, revision)

    return run_benchmark("render_package", render_all, 5000, 100)


# =============================================================================
# Benchmark 8: Full preflight_context with a stubbed selector backend
# =============================================================================

def benchmark_preflight_context():
    """Benchmark full preflight_context with the Mode 3 seams mocked."""
    # The OllamaSelector backend is replaced by a stub that picks the first
    # candidate of the shared tool definition: no network, same pipeline.
    def stub_select(self, intent, candidates, tool_def, deadline):
        return {"decision": "selected", "ids": [candidates[0]["id"]],
                "reason": "benchmark"}

    def fallback(agent, prompt):
        return "fallback context"

    event = {"session_id": "test-session"}

    def run_preflight():
        adaptive_preflight.preflight_context(
            agent="claude-code",
            prompt="Test prompt for benchmarking mode 3 preflight",
            event=event,
            fallback=fallback
        )

    # Hermetic: a throwaway state dir and Mode 3 config, and every seam that
    # would touch Ollama or the lifecycle worker (readiness probe, selection,
    # worker spawn, state writes) replaced. Without this a user whose real
    # ui.api.json is Mode 3 would get a real detached worker and real state.
    with tempfile.TemporaryDirectory(prefix="ae-bench-mode3-") as tmp:
        api_file = Path(tmp) / "ui.api.json"
        api_file.write_text(json.dumps({
            "version": 2, "api_keys": {}, "connections": {}, "mcp": {},
            "preflight": {"mode": 3, "provider": "ollama",
                          "endpoint": "http://127.0.0.1:11434",
                          "model": "functiongemma:270m"},
        }), encoding="utf-8")
        env = {
            "AGENT_ENHANCEMENTS_STATE_DIR": str(Path(tmp) / "state"),
            "AGENT_ENHANCEMENTS_API_FILE": str(api_file),
        }
        with patch.dict(os.environ, env), \
                patch('adaptive_preflight._mode3_readiness',
                      return_value=adaptive_preflight.ProvisionResult(True, "OK")), \
                patch.object(adaptive_preflight.OllamaSelector, 'select', stub_select), \
                patch('adaptive_preflight._ensure_lifecycle_worker'), \
                patch('adaptive_preflight._notify_lifecycle_mode_change'), \
                patch('adaptive_preflight._touch_lifecycle_used'):
            return run_benchmark_with_memory(
                "preflight_context (full, mocked)", run_preflight, 100, 10)


# =============================================================================
# Additional benchmarks for registry functions
# =============================================================================

def benchmark_registry_load_all():
    """Benchmark registry.load_all_entries."""

    return run_benchmark("registry.load_all_entries", registry.load_all_entries, 20, 5)


def benchmark_registry_rank_entries():
    """Benchmark registry.rank_entries."""
    # Pre-load entries once
    entries = registry.load_all_entries()
    queries = [
        "debug failing test",
        "write documentation",
        "create MCP server",
        "compress context",
        "memory recall",
    ]

    def rank_all():
        for query in queries:
            registry.rank_entries(entries, query, limit=8)

    # Reduced iterations because ranking is expensive
    return run_benchmark("registry.rank_entries", rank_all, 100, 10)


def benchmark_registry_find_entry():
    """Benchmark registry.find_entry."""
    # Pre-load entries and mock load_all_entries to return cached entries
    cached_entries = registry.load_all_entries()
    identifiers = [
        "skill:debugging",
        "capability:memory",
        "plugin:some-plugin",
        "mcp:search-mcp",
        "nonexistent",
    ]

    def find_all():
        with patch('registry.load_all_entries', return_value=cached_entries):
            for ident in identifiers:
                registry.find_entry(ident)

    return run_benchmark("registry.find_entry (cached)", find_all, 10000, 100)


def benchmark_context_budget_approx_tokens():
    """Benchmark context_budget.approx_tokens."""
    texts = [
        "Short text",
        "Medium text " * 100,
        "Long text " * 1000,
        "Very long text " * 10000,
    ]

    def approx_all():
        for text in texts:
            context_budget.approx_tokens(text)

    return run_benchmark("context_budget.approx_tokens", approx_all, 10000, 100)


def benchmark_context_budget_clamp():
    """Benchmark context_budget.clamp_to_budget."""
    texts = [
        ("Short text", 10),
        ("Medium text " * 100, 50),
        ("Long text " * 1000, 200),
        ("Very long text " * 10000, 500),
    ]

    def clamp_all():
        for text, budget in texts:
            context_budget.clamp_to_budget(text, budget)

    return run_benchmark("context_budget.clamp_to_budget", clamp_all, 10000, 100)


def benchmark_api_config_read():
    """Benchmark api_config.read_config."""

    return run_benchmark("api_config.read_config", api_config.read_config, 1000, 100)


def benchmark_api_config_redact():
    """Benchmark api_config.redact."""
    texts = [
        "No secrets here",
        "API key: sk-test12345678901234567890",
        "Multiple keys: ghp_abc123 and sk-xyz789 and AIzaSyBlaBlaBlaBlaBlaBlaBlaBlaBlaBla",
    ]

    def redact_all():
        for text in texts:
            api_config.redact(text)

    return run_benchmark("api_config.redact", redact_all, 10000, 100)


# =============================================================================
# Main benchmark runner
# =============================================================================

def run_all_benchmarks() -> List[BenchmarkResult]:
    """Run all benchmarks and return results."""
    benchmarks = [
        ("load_model_config", benchmark_load_model_config),
        ("Deadline creation + remaining()", benchmark_deadline),
        ("parse_json_payload", benchmark_parse_json_payload),
        ("parse_selection", benchmark_parse_selection),
        ("_valid_ollama_endpoint", benchmark_valid_ollama_endpoint),
        ("registry_revision", benchmark_registry_revision),
        ("build_package", benchmark_build_package),
        ("render_package", benchmark_render_package),
        ("preflight_context (full, mocked)", benchmark_preflight_context),
        # Additional registry benchmarks
        ("registry.load_all_entries", benchmark_registry_load_all),
        ("registry.rank_entries", benchmark_registry_rank_entries),
        ("registry.find_entry", benchmark_registry_find_entry),
        # Additional context_budget benchmarks
        ("context_budget.approx_tokens", benchmark_context_budget_approx_tokens),
        ("context_budget.clamp_to_budget", benchmark_context_budget_clamp),
        # Additional api_config benchmarks
        ("api_config.read_config", benchmark_api_config_read),
        ("api_config.redact", benchmark_api_config_redact),
    ]

    results = []
    for name, func in benchmarks:
        print(f"Running {name}...", file=sys.stderr)
        try:
            result = func()
            results.append(result)
            print(f"  Completed: {result.ops_per_second:.0f} ops/sec, mean={result.mean_ms:.4f}ms", file=sys.stderr)
        except Exception as e:
            print(f"  FAILED: {e}", file=sys.stderr)
            import traceback
            traceback.print_exc(file=sys.stderr)

    return results


def main():
    print("=" * 70, file=sys.stderr)
    print("Mode 3 Performance Benchmarks", file=sys.stderr)
    print("=" * 70, file=sys.stderr)

    results = run_all_benchmarks()

    print("\n" + "=" * 70, file=sys.stderr)
    print("BENCHMARK RESULTS", file=sys.stderr)
    print("=" * 70, file=sys.stderr)

    # Print summary table
    print(f"\n{'Benchmark':<45} {'Iterations':>10} {'Mean(ms)':>10} {'P95(ms)':>10} {'P99(ms)':>10} {'Ops/sec':>12}", file=sys.stderr)
    print("-" * 105, file=sys.stderr)
    for r in results:
        print(f"{r.name:<45} {r.iterations:>10} {r.mean_ms:>10.4f} {r.p95_ms:>10.4f} {r.p99_ms:>10.4f} {r.ops_per_second:>12.0f}", file=sys.stderr)

    # Output structured JSON for programmatic consumption
    output = {
        "benchmarks": [r.to_dict() for r in results],
        "summary": {
            "total_benchmarks": len(results),
            "timestamp": time.time(),
        }
    }

    print("\n" + json.dumps(output, indent=2))

    return 0


if __name__ == "__main__":
    sys.exit(main())
