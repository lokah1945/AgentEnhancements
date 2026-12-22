#!/usr/bin/env python3
"""Regression test suite for the unified-integration layer.

Run:  python3 tests/run-tests.py
Exit code is non-zero when any test fails.
"""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))

# Hermetic by construction: never inherit the host agent's real config/memory
# locations (CODEX_HOME, CLAUDE_CONFIG_DIR, HERMES_HOME, TASK_OBSERVER_WORKSPACE,
# AGENT_MEMORY_ROOT, XDG_*, ...). Fixtures create their own HOME; the pytest
# subprocess below inherits this scrubbed environment.
from helpers import isolate_host_environment  # noqa: E402

isolate_host_environment()

# Hermetic default: the suite must never read the developer's private
# checkout ui.api.json (keys, live preflight mode). Tests that need a
# configuration write their own file and override this variable.
if "AGENT_ENHANCEMENTS_API_FILE" not in os.environ:
    _isolated = tempfile.mkdtemp(prefix="ae-tests-")
    atexit.register(shutil.rmtree, _isolated, ignore_errors=True)
    os.environ["AGENT_ENHANCEMENTS_API_FILE"] = str(Path(_isolated) / "ui.api.json")

loader = unittest.TestLoader()
suite = unittest.TestSuite()

for mod in [
    "test_compress",
    "test_memory",
    "test_load_skills",
    "test_hooks",
    "test_index",
    "test_sync",
    "test_setup_static",
    "test_ci",
    "test_registry",
    "test_adaptive_preflight",
    "test_link_skills",
    "test_dispatch_anthropic",
    "test_hardening",
    "test_modular_tree",
    "test_mcp_servers",
    "test_native_automation",
    "test_api_config",
    "test_task_observer",
    "test_audit_remediation",
    "test_native_hosts",
    "test_context_budget_boundaries",
    "test_setup_safety",
    "test_security_regressions",
    "test_capability_counts",
    "test_registry_workflow",
    "test_runtime_dependencies",
    "test_discovery_quality",
    "test_modular_docs",
    "test_project_local_state",
    "test_credential_pool",
    "test_service_url_regressions",
    "test_setup_regressions",
    "test_runtime_regressions",
    "test_task_observer_regressions",
    "test_link_skills_regressions",
    "test_native_regressions",
    "test_registry_regressions",
    "test_mcp_network_regressions",
    "test_mcp_media_regressions",
    "test_ops_regressions",
    "test_docs_regressions",
    "test_maintenance_scripts_regressions",
    "test_memory_coverage",
    "test_load_skills_coverage",
    "test_runtime_coverage",
    "test_gateway_regressions",
    "test_gateway_cleanup",
    "test_plugin_cache_regressions",
    "test_ops_scripts_regressions",
    "test_ae_regressions",
    "test_preflight_config_hardening",
    "test_audit_tooling",
    "test_audit_setup",
    "test_audit_preflight",
    "test_audit_mode3",
    "test_audit_registry",
    "test_audit_ops",
    "test_audit_native",
    "test_audit_observer",
    "test_audit_gateway",
    "test_dependency_audit_gate",
    "test_audit_media",
    "test_pipeline_identity",
]:
    suite.addTests(loader.loadTestsFromName(mod))

# Mode 3 (local Ollama) contract, lifecycle and security suites use pytest
# fixtures; unittest would silently collect nothing from them.
PYTEST_MODULES = [
    "test_mode3_runtime.py",
    "test_mode3_lifecycle.py",
    "test_mode3_e2e.py",
    "test_mode3_security.py",
    "test_mode3_comprehensive.py",
    "test_provision_ollama_comprehensive.py",
]


def run_pytest_modules() -> bool:
    """Run the pytest-style suites; required when AE_REQUIRE_PYTEST=1."""
    import importlib.util
    import subprocess

    if importlib.util.find_spec("pytest") is None:
        message = ("pytest is not installed; Mode 3 suites skipped "
                   "(pip install -r unified-integration/requirements-dev.txt)")
        if os.environ.get("AE_REQUIRE_PYTEST") == "1":
            print(f"ERROR: {message}", file=sys.stderr)
            return False
        print(f"WARNING: {message}", file=sys.stderr)
        return True
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
               "-W", "ignore::pytest.PytestReturnNotNoneWarning",
               *(str(TESTS_DIR / name) for name in PYTEST_MODULES)]
    return subprocess.run(command, cwd=str(TESTS_DIR), check=False).returncode == 0


runner = unittest.TextTestRunner(verbosity=2)
result = runner.run(suite)
pytest_ok = run_pytest_modules()
sys.exit(0 if result.wasSuccessful() and pytest_ok else 1)
