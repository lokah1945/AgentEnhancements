"""pytest guards shared by the Mode 3 suites.

The Mode 3 tests must be hermetic: no detached lifecycle worker may be
spawned against a real Ollama, and no background provisioning thread may
start a service, pull a model or download an installer. Tests that verify
those mechanisms patch the lower layers themselves and opt back in with
``@pytest.mark.real_lifecycle_worker``.
"""

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Never let a test inherit the host agent's real config/memory locations.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import isolate_host_environment  # noqa: E402

isolate_host_environment()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_lifecycle_worker: let preflight_context call the real "
        "mode3_lifecycle.ensure_worker (the test must patch process spawn)",
    )


@pytest.fixture(autouse=True, scope="session")
def _no_background_provisioning():
    """Background provisioning threads become no-ops (no egress).

    Session scoped: a daemon thread may start late in one test and run
    after that test's own patches are undone.
    """
    try:
        import mode3_auto_provision as provision
    except Exception:  # pragma: no cover - provisioner optional
        yield
        return

    def disabled_cycle(config, *_args, **_kwargs):
        return provision.ProvisionResult(False, "provisioning disabled in tests")

    patcher = pytest.MonkeyPatch()
    patcher.setattr(provision, "full_provision_cycle", disabled_cycle)
    yield
    provision.stop_all_monitors()
    patcher.undo()


@pytest.fixture(autouse=True)
def _no_detached_worker(request, monkeypatch):
    """preflight_context must not spawn a real detached worker in tests."""
    if request.node.get_closest_marker("real_lifecycle_worker"):
        yield
        return
    import adaptive_preflight as ap

    monkeypatch.setattr(ap, "_ensure_lifecycle_worker", lambda _config: None)
    yield
