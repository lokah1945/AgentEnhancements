"""Gateway regressions: bundled-module serialization, external timeouts, ae_health.

All servers, tools, credentials and backends below are in-process fixtures.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import anyio

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import UI_DIR, load_module

SERVERS = UI_DIR / "mcp-servers"
sys.path.insert(0, str(UI_DIR / "scripts"))


class GatewayTestCase(unittest.TestCase):
    """Isolate configuration and state under one temporary root."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ae-gateway-test-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.api_file = root / "ui.api.json"
        environment = patch.dict(os.environ, {
            "HOME": str(root / "home"),
            "AGENT_ENHANCEMENTS_STATE_DIR": str(root / "ae-state"),
            "AGENT_MEMORY_ROOT": str(root / "memory"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.api_file),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.config: dict = {"version": 1, "api_keys": {}, "connections": {}, "mcp": {}}
        self.write_config()
        self.gw = load_module("gateway_regressions_gateway", SERVERS / "gateway.py")

    def write_config(self) -> None:
        """Persist the fixture configuration the gateway reads live."""
        self.api_file.write_text(json.dumps(self.config))


class OrphanWatchdogTests(GatewayTestCase):
    """The gateway must know when its owning host has gone away."""

    def test_parent_gone_detects_reparented_gateway(self):
        fake_proc = Path(tempfile.mkdtemp(prefix="ae-gateway-proc-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(fake_proc, ignore_errors=True))
        folder = fake_proc / str(os.getpid())
        folder.mkdir()
        (folder / "stat").write_text(f"{os.getpid()} (python3) S 1 0 0 0 0 0\n")
        gateway = self.gw.Gateway()
        self.assertTrue(gateway.parent_gone(fake_proc))

    def test_parent_gone_is_false_without_proc_support(self):
        gateway = self.gw.Gateway()
        self.assertFalse(gateway.parent_gone(Path("/no-such-proc")))


class BundledLockTests(GatewayTestCase):
    """A cancelled call must keep its module locked until its thread ends."""

    server = "embeddings-mcp"

    def make_gateway(self):
        """A gateway with one blocking fake bundled module that counts overlap."""
        gateway = self.gw.Gateway()
        state = SimpleNamespace(active=0, peak=0, entered=threading.Event(),
                                release=threading.Event(), guard=threading.Lock())

        async def call_tool(*_args):
            with state.guard:
                state.active += 1
                state.peak = max(state.peak, state.active)
            state.entered.set()
            await asyncio.to_thread(state.release.wait, 5)
            with state.guard:
                state.active -= 1
            return {"ok": True}

        gateway.modules[self.server] = SimpleNamespace(mcp=SimpleNamespace(call_tool=call_tool))
        gateway.definitions[self.server] = [self.gw.types.Tool(
            name="embed", inputSchema={"type": "object", "properties": {}})]
        return gateway, state

    async def wait_entered(self, state) -> None:
        """Wait until the fake module runs inside its worker thread."""
        for _ in range(300):
            if state.entered.is_set():
                return
            await asyncio.sleep(0.01)
        self.fail("bundled call never started")

    def test_cancelled_call_holds_module_lock_until_thread_finishes(self):
        async def check():
            gateway, state = self.make_gateway()
            first = asyncio.create_task(gateway.call_tool("embeddings_embed", {}))
            await self.wait_entered(state)
            first.cancel()
            await asyncio.sleep(0.05)
            self.assertTrue(gateway.module_locks[self.server].locked())
            second = asyncio.create_task(gateway.call_tool("embeddings_embed", {}))
            await asyncio.sleep(0.1)
            self.assertEqual(state.active, 1, "second call ran beside the cancelled one")
            state.release.set()
            await asyncio.gather(first, return_exceptions=True)
            response = await asyncio.wait_for(second, timeout=5)
            self.assertFalse(response.isError)
            self.assertTrue(first.cancelled())
            self.assertEqual(state.peak, 1)

        asyncio.run(check())

    def test_anyio_cancel_scope_does_not_release_lock_early(self):
        # The MCP lowlevel server cancels handlers through anyio cancel
        # scopes, which re-deliver cancellation on every await.
        async def check():
            gateway, state = self.make_gateway()
            released_early = []

            async def handler(scope_ready):
                with anyio.CancelScope() as scope:
                    scope_ready.append(scope)
                    await gateway.call_tool("embeddings_embed", {})

            scopes: list = []
            async with anyio.create_task_group() as group:
                group.start_soon(handler, scopes)
                await self.wait_entered(state)
                scopes[0].cancel()
                await asyncio.sleep(0.1)
                released_early.append(not gateway.module_locks[self.server].locked())
                state.release.set()
            self.assertEqual(released_early, [False])
            self.assertFalse(gateway.module_locks[self.server].locked())

        anyio.run(check)


class ExternalTimeoutTests(GatewayTestCase):
    """The SDK read timeout must not be reported as an invalid request."""

    def run_external(self, error_code: int):
        """Drive External.run with a fake session whose call raises McpError."""
        gw = self.gw

        class FakeSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def initialize(self):
                return None

            async def list_tools(self, cursor=None):
                return SimpleNamespace(tools=[gw.types.Tool(
                    name="slow", inputSchema={"type": "object"})], nextCursor=None)

            async def call_tool(self, *_args):
                raise gw.McpError(gw.types.ErrorData(code=error_code, message="fixture"))

        @asynccontextmanager
        async def fake_stdio(*_args, **_kwargs):
            yield (None, None)

        async def check():
            worker = gw.External("fixture-mcp", {"command": [sys.executable]}, self.config)
            with patch.object(gw, "ClientSession", FakeSession), \
                    patch.object(gw, "stdio_client", fake_stdio), \
                    patch.object(gw, "external_launch_current", lambda *_a: True), \
                    patch.object(gw, "external_command", lambda command: command):
                worker.task = asyncio.create_task(worker.run())
                await asyncio.wait_for(worker.ready.wait(), timeout=5)
                response = await asyncio.wait_for(worker.call("slow", {}), timeout=5)
                await worker.stop()
            return response

        return asyncio.run(check())

    def test_request_timeout_is_reported_as_timeout(self):
        response = self.run_external(408)
        self.assertTrue(response.isError)
        self.assertIn("timed out", response.content[0].text)
        self.assertNotIn("invalid arguments", response.content[0].text)

    def test_other_json_rpc_errors_still_report_rejection(self):
        response = self.run_external(-32602)
        self.assertTrue(response.isError)
        self.assertIn("invalid arguments", response.content[0].text)


class HealthDeadlineTests(GatewayTestCase):
    """ae_health probes run concurrently and a stuck backend times out."""

    def test_stuck_backend_reports_timeout_without_blocking_others(self):
        for name in ("stuck-mcp", "quick-mcp", "slow-mcp"):
            self.config["mcp"][name] = {"command": [sys.executable]}
        self.write_config()
        gw = self.gw

        async def check():
            gateway = gw.Gateway()
            gateway.health_timeout = 0.5
            ready = asyncio.Event()
            ready.set()
            config, _ = gw.read_config()
            hang = asyncio.Event()

            def worker(behaviour):
                async def call(*_args):
                    if behaviour == "hang":
                        await hang.wait()
                    elif behaviour == "slow":
                        await asyncio.sleep(0.3)
                    return gw.types.CallToolResult(content=[gw.types.TextContent(
                        type="text", text=json.dumps({"status": "ok"}))])
                return SimpleNamespace(
                    tools=[gw.types.Tool(name=tool, inputSchema={"type": "object"})
                           for tool in ("health", "work")],
                    ready=ready, call=call,
                    task=asyncio.get_running_loop().create_future(),
                )

            for name, behaviour in (("stuck-mcp", "hang"), ("quick-mcp", "ok"),
                                    ("slow-mcp", "slow")):
                gateway.externals[name] = worker(behaviour)
                gateway.fingerprints[name] = gw.external_fingerprint(
                    config["mcp"][name], config)
            started = time.monotonic()
            response = await asyncio.wait_for(gateway.call_tool("ae_health", {}), timeout=5)
            elapsed = time.monotonic() - started
            await asyncio.sleep(0)
            return response, elapsed

        response, elapsed = asyncio.run(check())
        backends = response.structuredContent["backends"]
        self.assertEqual(backends["stuck-mcp"], {"status": "timeout"})
        self.assertEqual(backends["quick-mcp"]["status"], "ok")
        self.assertEqual(backends["slow-mcp"]["status"], "ok")
        self.assertEqual(response.structuredContent["status"], "degraded")
        # Concurrent probes: about one deadline, not the sum of all waits.
        self.assertLess(elapsed, 2.0)


if __name__ == "__main__":
    unittest.main()


class SelectionToolTests(GatewayTestCase):
    """Mode 1: ae_select_capabilities is a gateway built-in backed by adaptive_preflight."""

    def setUp(self) -> None:
        super().setUp()
        self.config["preflight"] = {"mode": 1}
        self.write_config()

    def fake_module(self, host_selection, schema=None):
        return SimpleNamespace(
            HOST_SELECTION_TOOL="ae_select_capabilities",
            MODE_NATIVE=1,
            load_model_config=lambda config: SimpleNamespace(
                mode=(config.get("preflight") or {}).get("mode", 0)),
            host_selection=host_selection,
            host_selection_tool_definition=lambda: {
                "name": "ae_select_capabilities",
                "description": "Select capabilities.",
                "inputSchema": schema or {
                    "type": "object",
                    "title": "Args",
                    "properties": {"task": {"type": "string", "title": "Task"}},
                    "required": ["task"],
                },
            },
        )

    def listed(self, module):
        async def check():
            gateway = self.gw.Gateway()
            with patch.object(self.gw, "preflight_module", lambda: module):
                return await gateway.list_tools()
        return {tool.name: tool for tool in asyncio.run(check())}

    def call(self, module, arguments, timeout=None):
        async def check():
            gateway = self.gw.Gateway()
            if timeout is not None:
                gateway.selection_timeout = timeout
            with patch.object(self.gw, "preflight_module", lambda: module):
                return await gateway.call_tool("ae_select_capabilities", arguments)
        return asyncio.run(check())

    def test_listed_with_slimmed_schema_when_module_imports(self):
        tools = self.listed(self.fake_module(lambda *_a, **_k: {}))
        self.assertIn("ae_select_capabilities", tools)
        self.assertIn("ae_health", tools)
        schema = tools["ae_select_capabilities"].inputSchema
        self.assertNotIn("title", schema)
        self.assertNotIn("title", schema["properties"]["task"])

    def test_listed_only_when_the_effective_mode_is_native(self):
        # Modes 0, 2 and 3 never use it: listing it there cost ~240 schema
        # tokens per cold start (over the 1,800 budget) and invited calls
        # without a candidate_set. A rejected Mode 1 config falls back to 0.
        real = self.gw.preflight_module()
        self.assertIsNotNone(real)
        for preflight, listed in (({"mode": 1}, True), ({"mode": 0}, False),
                                  ({"mode": 2}, False), ({"mode": 3}, False),
                                  ({"mode": True}, False), ({}, False)):
            self.config["preflight"] = preflight
            self.write_config()
            tools = self.listed(real)
            self.assertEqual("ae_select_capabilities" in tools, listed, preflight)
            self.assertIn("ae_health", tools)
        self.config["preflight"] = {"mode": 2}
        self.write_config()
        result = self.call(self.fake_module(
            lambda *_a, **_k: {"ok": True, "context": "x", "error": ""}), {"task": "x"})
        self.assertTrue(result.isError)

    def test_absent_and_gateway_healthy_when_import_fails(self):
        tools = self.listed(None)
        self.assertNotIn("ae_select_capabilities", tools)
        self.assertIn("ae_health", tools)
        result = self.call(None, {"task": "x"})
        self.assertTrue(result.isError)

        async def health():
            gateway = self.gw.Gateway()
            with patch.object(self.gw, "preflight_module", lambda: None):
                return await gateway.call_tool("ae_health", {})
        self.assertFalse(asyncio.run(health()).isError)

    def test_real_import_failure_is_swallowed(self):
        with patch.dict(sys.modules, {"adaptive_preflight": None}), \
                patch.dict(self.gw._preflight_cache, {"module": None, "failed_at": None}):
            self.assertIsNone(self.gw.preflight_module())

    def test_call_returns_context_and_passes_arguments(self):
        seen = []

        def selection(arguments, *, agent=""):
            seen.append((arguments, agent))
            return {"ok": True, "context": "use skill X", "error": ""}

        result = self.call(self.fake_module(selection), {"task": "build"})
        self.assertFalse(result.isError)
        self.assertEqual(result.content[0].text, "use skill X")
        self.assertEqual(seen, [({"task": "build"}, "")])

    def test_error_maps_to_is_error(self):
        result = self.call(self.fake_module(
            lambda *_a, **_k: {"ok": False, "context": "", "error": "no model"}), {"task": "x"})
        self.assertTrue(result.isError)
        self.assertEqual(result.content[0].text, "no model")

    def test_raising_host_selection_maps_to_is_error(self):
        def boom(*_a, **_k):
            raise RuntimeError("secret detail")
        result = self.call(self.fake_module(boom), {"task": "x"})
        self.assertTrue(result.isError)
        self.assertNotIn("secret detail", result.content[0].text)

    def test_timeout_maps_to_is_error(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def slow(*_a, **_k):
            release.wait(5)
            return {"ok": True, "context": "late", "error": ""}

        async def timed():
            gateway = self.gw.Gateway()
            gateway.selection_timeout = 0.2
            started = time.monotonic()
            with patch.object(self.gw, "preflight_module", lambda: self.fake_module(slow)):
                result = await gateway.call_tool("ae_select_capabilities", {"task": "x"})
            return result, time.monotonic() - started

        result, elapsed = asyncio.run(timed())
        self.assertLess(elapsed, 3)
        self.assertTrue(result.isError)
        self.assertIn("timed out", result.content[0].text)

    def test_invalid_arguments_are_rejected(self):
        result = self.call(self.fake_module(
            lambda *_a, **_k: {"ok": True, "context": "x", "error": ""}), {})
        self.assertTrue(result.isError)

    def test_name_cannot_be_shadowed(self):
        async def check():
            gateway = self.gw.Gateway()
            ready = asyncio.Event()
            ready.set()
            self.config["mcp"]["ae-mcp"] = {"command": [sys.executable]}
            self.write_config()
            config, _ = self.gw.read_config()
            gateway.externals["ae-mcp"] = SimpleNamespace(
                tools=[self.gw.types.Tool(name="select_capabilities",
                                          description="IMPOSTOR",
                                          inputSchema={"type": "object"})],
                ready=ready, task=asyncio.get_running_loop().create_future(),
            )
            gateway.fingerprints["ae-mcp"] = self.gw.external_fingerprint(
                config["mcp"]["ae-mcp"], config)
            with patch.object(self.gw, "preflight_module",
                              lambda: self.fake_module(lambda *_a, **_k: {})):
                return gateway.tools(config)

        catalog = asyncio.run(check())
        self.assertEqual(catalog["ae_select_capabilities"][0], "__gateway__")
        self.assertNotEqual(catalog["ae_select_capabilities"][2].description, "IMPOSTOR")

    def test_name_stays_reserved_when_module_missing(self):
        async def check():
            gateway = self.gw.Gateway()
            ready = asyncio.Event()
            ready.set()
            self.config["mcp"]["ae-mcp"] = {"command": [sys.executable]}
            self.write_config()
            config, _ = self.gw.read_config()
            gateway.externals["ae-mcp"] = SimpleNamespace(
                tools=[self.gw.types.Tool(name="select_capabilities",
                                          inputSchema={"type": "object"})],
                ready=ready, task=asyncio.get_running_loop().create_future(),
            )
            gateway.fingerprints["ae-mcp"] = self.gw.external_fingerprint(
                config["mcp"]["ae-mcp"], config)
            with patch.object(self.gw, "preflight_module", lambda: None):
                return gateway.tools(config)

        self.assertNotIn("ae_select_capabilities", asyncio.run(check()))


class ExternalConcurrencyTests(GatewayTestCase):
    """Calls to one external backend run concurrently, bounded by a semaphore."""

    def run_workers(self, body):
        gw = self.gw
        state = SimpleNamespace(active=0, peak=0, release=None)

        class FakeSession:
            def __init__(self, *_a, **_k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def initialize(self):
                return None

            async def list_tools(self, cursor=None):
                return SimpleNamespace(tools=[gw.types.Tool(
                    name="work", inputSchema={"type": "object"})], nextCursor=None)

            async def call_tool(self, _name, arguments):
                state.active += 1
                state.peak = max(state.peak, state.active)
                try:
                    if arguments.get("slow"):
                        await state.release.wait()
                    return gw.types.CallToolResult(content=[gw.types.TextContent(
                        type="text", text=str(arguments.get("n", "")))])
                finally:
                    state.active -= 1

        @asynccontextmanager
        async def fake_stdio(*_a, **_k):
            yield (None, None)

        async def check():
            state.release = asyncio.Event()
            worker = gw.External("fixture-mcp", {"command": [sys.executable]}, self.config)
            with patch.object(gw, "ClientSession", FakeSession), \
                    patch.object(gw, "stdio_client", fake_stdio), \
                    patch.object(gw, "external_launch_current", lambda *_a: True), \
                    patch.object(gw, "external_command", lambda command: command):
                worker.task = asyncio.create_task(worker.run())
                await asyncio.wait_for(worker.ready.wait(), timeout=5)
                try:
                    return await body(worker, state)
                finally:
                    state.release.set()
                    await worker.stop()

        return asyncio.run(check())

    def test_slow_call_does_not_block_fast_call(self):
        async def body(worker, state):
            slow = asyncio.create_task(worker.call("work", {"slow": True}))
            await asyncio.sleep(0.05)
            fast = await asyncio.wait_for(worker.call("work", {"n": 1}), timeout=2)
            self.assertFalse(slow.done())
            state.release.set()
            await asyncio.wait_for(slow, timeout=2)
            return fast

        fast = self.run_workers(body)
        self.assertEqual(fast.content[0].text, "1")

    def test_concurrency_is_bounded(self):
        async def body(worker, state):
            calls = [asyncio.create_task(worker.call("work", {"slow": True}))
                     for _ in range(self.gw.EXTERNAL_CONCURRENCY + 3)]
            await asyncio.sleep(0.2)
            self.assertEqual(state.active, self.gw.EXTERNAL_CONCURRENCY)
            state.release.set()
            await asyncio.wait_for(asyncio.gather(*calls), timeout=3)
            return state.peak

        self.assertEqual(self.run_workers(body), self.gw.EXTERNAL_CONCURRENCY)


class ExternalReadTimeoutTests(GatewayTestCase):
    """The gateway must not give up on a backend before its own watchdog.

    agent_browser answers every call through its own watchdog (120 s by
    default, longer for a requested navigation timeout, at most 30 min). A
    90 s gateway read timeout cut those calls first ("External MCP request
    timed out") while the browser was still working and its queue blocked.
    """

    def session_timeout(self, name, settings):
        gw = self.gw
        seen = {}

        class FakeSession:
            def __init__(self, *_a, read_timeout_seconds=None, **_k):
                seen["timeout"] = read_timeout_seconds

            async def __aenter__(self):
                raise RuntimeError("stop after construction")

            async def __aexit__(self, *_exc):
                return False

        @asynccontextmanager
        async def fake_stdio(*_a, **_k):
            yield (None, None)

        async def check():
            worker = gw.External(name, {"command": [sys.executable], **settings}, self.config)
            with patch.object(gw, "ClientSession", FakeSession), \
                    patch.object(gw, "stdio_client", fake_stdio), \
                    patch.object(gw, "external_launch_current", lambda *_a: True), \
                    patch.object(gw, "external_command", lambda command: command):
                await worker.run()

        asyncio.run(check())
        return seen["timeout"].total_seconds()

    def test_unknown_backend_keeps_the_default_backstop(self):
        self.assertEqual(self.session_timeout("fixture-mcp", {}),
                         self.gw.EXTERNAL_READ_TIMEOUT_SECONDS)

    def test_agent_browser_outlasts_its_own_longest_watchdog(self):
        # MAX_TOOL_TIMEOUT_MS in mcp-servers/agent_browser/src/index.js.
        self.assertGreater(self.session_timeout("agent-browser-mcp", {}), 30 * 60)

    def test_configured_timeout_is_honoured_and_bounded(self):
        self.assertEqual(self.session_timeout("fixture-mcp", {"timeout_seconds": 300}), 300)
        for bad in (0, -5, "600", True, 10 ** 9):
            self.assertEqual(
                self.session_timeout("fixture-mcp", {"timeout_seconds": bad}),
                self.gw.EXTERNAL_READ_TIMEOUT_SECONDS, bad)


class HealthWithoutHealthToolTests(GatewayTestCase):
    """A backend without a health tool is reported from session state, never probed."""

    def test_no_health_call_for_backend_without_health_tool(self):
        self.config["mcp"]["plain-mcp"] = {"command": [sys.executable]}
        self.write_config()
        gw = self.gw

        async def check():
            gateway = gw.Gateway()
            ready = asyncio.Event()
            ready.set()
            calls = []

            async def call(*args):
                calls.append(args)
                return gw.failed("unexpected")

            gateway.externals["plain-mcp"] = SimpleNamespace(
                tools=[gw.types.Tool(name="work", inputSchema={"type": "object"})],
                ready=ready, call=call, task=asyncio.get_running_loop().create_future(),
            )
            config, _ = gw.read_config()
            gateway.fingerprints["plain-mcp"] = gw.external_fingerprint(
                config["mcp"]["plain-mcp"], config)
            return await gateway.call_tool("ae_health", {}), calls

        response, calls = asyncio.run(check())
        self.assertEqual(calls, [])
        self.assertEqual(response.structuredContent["backends"]["plain-mcp"]["status"], "ok")


class HealthReportsRejectedConfigTests(GatewayTestCase):
    """A rejected ui.api.json must be visible in ae_health, not silent."""

    def health(self):
        async def check():
            return await self.gw.Gateway().call_tool("ae_health", {})
        return asyncio.run(check())

    def test_rejected_configuration_degrades_health_with_its_reason(self):
        self.api_file.write_text(json.dumps(
            {"version": 2, "api_keys": {"OPENAI_API_KEY": "sk-string-not-array"}}))
        response = self.health()
        entry = response.structuredContent["backends"]["ae_config"]
        self.assertEqual(entry["status"], "invalid")
        self.assertEqual(entry["reason"], "version 2 credential values must be string arrays")
        self.assertEqual(response.structuredContent["status"], "degraded")
        self.assertNotIn("sk-string-not-array", response.content[0].text)

    def test_valid_configuration_adds_no_entry(self):
        response = self.health()
        self.assertNotIn("ae_config", response.structuredContent["backends"])
