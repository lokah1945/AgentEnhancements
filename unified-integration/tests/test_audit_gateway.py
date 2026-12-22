"""Regression tests for the gateway-area audit (task-router, graphrag, embeddings)."""
import asyncio
from contextlib import asynccontextmanager
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import REPO_DIR, load_module

SERVERS_DIR = REPO_DIR / "unified-integration" / "mcp-servers"


def load_server(slug):
    spec = importlib.util.spec_from_file_location(
        slug.replace("-", "_") + "_audit", SERVERS_DIR / slug / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Isolated(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls._env = patch.dict(os.environ, {
            "AGENT_ENHANCEMENTS_STATE_DIR": str(root / "state"),
            "AGENT_ENHANCEMENTS_API_FILE": str(root / "ui.api.json"),
            "AGENT_MEMORY_ROOT": str(root / "memory"),
        })
        cls._env.start()

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()
        cls._tmp.cleanup()


class TestTaskRouter(_Isolated):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mod = load_server("task-router-mcp")

    def _wait(self, task_id, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            entry = self.mod.TOOLS["track"](task_id)
            if entry["status"] in ("done", "failed", "cancelled"):
                return entry
            time.sleep(0.05)
        self.fail("task did not finish")

    def test_task_stdin_is_not_inherited(self):
        # A reading task must see EOF on /dev/null instead of the host's pipe.
        read_fd, write_fd = os.pipe()
        saved = os.dup(0)
        try:
            os.dup2(read_fd, 0)
            task = self.mod.TOOLS["dispatch"](kind="bash", command="cat; echo finished")
            entry = self._wait(task["task_id"], timeout=10)
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            os.close(read_fd)
            os.close(write_fd)
        self.assertEqual(entry["status"], "done")
        self.assertIn("finished", entry["stdout"])

    def test_shutdown_kills_running_tasks_and_blocks_new_ones(self):
        mod = load_server("task-router-mcp")
        task = mod.TOOLS["dispatch"](kind="bash", command="exec sleep 60")
        end = time.time() + 10
        while time.time() < end and task["task_id"] not in mod._PROCESSES:
            time.sleep(0.05)
        proc = mod._PROCESSES[task["task_id"]]
        mod._shutdown()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("task survived _shutdown")
        self.assertTrue(mod._SHUTTING_DOWN.is_set())

    def _serve_with_running_task(self, label):
        """Start the real stdio server and dispatch a long task; return (proc, task pid)."""
        marker = Path(self._tmp.name) / f"pid-{label}"
        proc = subprocess.Popen(
            [sys.executable, str(SERVERS_DIR / "task-router-mcp" / "server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=os.environ.copy())
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "dispatch", "arguments": {
                    "kind": "bash", "timeout": 60,
                    "command": f"echo $$ > {marker}; exec sleep 60"}}},
        ]
        for frame in frames:
            proc.stdin.write((json.dumps(frame) + "\n").encode())
        proc.stdin.flush()
        end = time.time() + 20
        while time.time() < end and not (marker.exists() and marker.read_text().strip()):
            time.sleep(0.1)
        self.assertTrue(marker.exists(), "task never started")
        return proc, int(marker.read_text().strip())

    def _assert_dead(self, pid):
        end = time.time() + 5
        while time.time() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
        self.fail("task outlived its server")

    @unittest.skipUnless(os.name == "posix", "posix signals")
    def test_sigterm_kills_running_task(self):
        proc, pid = self._serve_with_running_task("term")
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdin, proc.stdout):
                if stream and not stream.closed:
                    stream.close()
        self._assert_dead(pid)

    @unittest.skipUnless(os.name == "posix", "posix signals")
    def test_stdin_close_exits_promptly_and_kills_task(self):
        proc, pid = self._serve_with_running_task("eof")
        try:
            started = time.time()
            proc.stdin.close()
            proc.wait(timeout=20)
            self.assertLess(time.time() - started, 20)
        finally:
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdin, proc.stdout):
                if stream and not stream.closed:
                    stream.close()
        self._assert_dead(pid)


class TestGraphrag(_Isolated):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mod = load_server("graphrag-mcp")

    def test_mixed_and_numeric_ids_index(self):
        docs = [{"id": 1, "text": "Alice works at Acme Corp today."},
                {"id": "b", "text": "Bob joined Acme Corp last year."}]
        result = self.mod.TOOLS["index"]("mixed", docs)
        self.assertTrue(result.get("ok"), result)

    def test_bad_types_return_error_envelope(self):
        index = self.mod.TOOLS["index"]
        for doc in ({"id": ["x"], "text": "Alice met Bob at Acme Corp."},
                    {"id": True, "text": "Alice met Bob at Acme Corp."},
                    {"id": "a", "text": 12345},
                    {"id": "a", "text": ["Alice met Bob."]}):
            result = index("bad", [doc])
            self.assertIn("error", result, doc)


class TestEmbeddings(_Isolated):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mod = load_server("embeddings-mcp")

    def test_non_latin_text_is_not_a_zero_vector(self):
        for text in ("привет мир", "你好世界", "مرحبا بالعالم", "!!!", "café"):
            vec = self.mod.TOOLS["embed"](text)["embedding"]
            self.assertGreater(sum(abs(v) for v in vec), 0.0, text)

    def test_non_latin_texts_are_distinguishable(self):
        embed = self.mod.TOOLS["embed"]
        a = embed("привет мир")["embedding"]
        b = embed("добрый вечер")["embedding"]
        same = self.mod.TOOLS["cosine"](a, a)["similarity"]
        diff = self.mod.TOOLS["cosine"](a, b)["similarity"]
        self.assertAlmostEqual(same, 1.0, places=5)
        self.assertLess(diff, 0.99)

    def test_ascii_vectors_unchanged(self):
        self.assertEqual(self.mod._tokenize("Hello foo_bar 42"),
                         ["hello", "foo", "bar", "42"])


class TestGraphragIds(_Isolated):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mod = load_server("graphrag-mcp")

    def test_fallback_ids_follow_document_index(self):
        docs = [{"text": "nothing capitalised in this sentence at all."},
                {"text": "Alice met Bob in Paris today."},
                {"text": "Zed and Yan left Rome quickly."}]
        graph = self.mod._build_graph(docs)
        self.assertEqual([e["doc_id"] for e in graph["evidence"]], ["doc-1", "doc-2"])

    def test_non_latin_entities_are_indexed(self):
        entities = self.mod._entities("вчера Иван Петров встретил Анну в Москве.")
        self.assertIn("Иван Петров", entities)
        self.assertEqual(self.mod._entities("Alice met Bob in Paris today."),
                         ["Alice", "Bob", "Paris"])
        result = self.mod.TOOLS["index"]("ru", [
            {"id": "a", "text": "вчера Иван Петров встретил Анну в Москве."}])
        self.assertGreater(result["entities"], 0)
        answers = self.mod.TOOLS["query"]("ru", "Где Иван Петров?")["answers"]
        self.assertTrue(answers)


class TestTaskRouterTimeout(_Isolated):
    def test_timeout_keeps_captured_stderr(self):
        mod = load_server("task-router-mcp")
        task = mod.TOOLS["dispatch"](
            kind="bash", timeout=1,
            command="echo about-to-hang >&2; exec sleep 30")
        end = time.time() + 20
        entry = {}
        while time.time() < end:
            entry = mod.TOOLS["track"](task["task_id"])
            if entry["status"] in ("done", "failed", "cancelled"):
                break
            time.sleep(0.05)
        self.assertEqual(entry["status"], "failed")
        self.assertIn("about-to-hang", entry["stderr"])
        self.assertIn("timeout after 1s", entry["stderr"])


class _GatewayCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ae-gw-audit-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.api_file = root / "ui.api.json"
        env = patch.dict(os.environ, {
            "HOME": str(root / "home"),
            "AGENT_ENHANCEMENTS_STATE_DIR": str(root / "state"),
            "AGENT_MEMORY_ROOT": str(root / "memory"),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.api_file),
        })
        env.start()
        self.addCleanup(env.stop)
        self.config = {"version": 1, "api_keys": {}, "connections": {}, "mcp": {}}
        self.write_config()
        self.gw = load_module("gateway_audit_gateway", SERVERS_DIR / "gateway.py")

    def write_config(self):
        self.api_file.write_text(json.dumps(self.config))

    def run_worker(self, session_cls, body):
        """Run External.run against a fake session class; body(worker) is awaited."""
        gw = self.gw

        @asynccontextmanager
        async def fake_stdio(*_a, **_k):
            yield (None, None)

        async def check():
            worker = gw.External("fixture-mcp", {"command": [sys.executable]}, self.config)
            with patch.object(gw, "ClientSession", session_cls), \
                    patch.object(gw, "stdio_client", fake_stdio), \
                    patch.object(gw, "external_launch_current", lambda *_a: True), \
                    patch.object(gw, "external_command", lambda command: command):
                worker.task = asyncio.create_task(worker.run())
                await asyncio.wait_for(worker.ready.wait(), timeout=5)
                try:
                    return await asyncio.wait_for(body(worker), timeout=10)
                finally:
                    await worker.stop()

        return asyncio.run(check())

    def fake_session(self, call_tool, list_tools=None, handlers=None):
        gw = self.gw
        impl = call_tool

        class FakeSession:
            def __init__(self, *_a, **kwargs):
                if handlers is not None:
                    handlers.append(kwargs.get("message_handler"))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_e):
                return False

            async def initialize(self):
                return None

            async def list_tools(self, cursor=None):
                if list_tools:
                    return SimpleNamespace(tools=list_tools(), nextCursor=None)
                return SimpleNamespace(tools=[gw.types.Tool(
                    name="slow", inputSchema={"type": "object"})], nextCursor=None)

            async def call_tool(self, *args):
                return await impl(*args)

        return FakeSession


class TestGatewayBadEntry(_GatewayCase):
    def test_unstatable_entry_does_not_break_gateway(self):
        self.config["mcp"]["bad"] = {"command": ["python3", "x" * 300]}
        self.write_config()
        gw = self.gw

        async def check():
            gateway = gw.Gateway()
            config, _ = gw.read_config()
            await gateway.refresh(config)  # must not raise
            self.assertNotIn("bad", gateway.externals)
            self.assertFalse(gw.external_launch_current("bad", "fp", config))
            self.assertIsNone(gateway.current_external("bad", config))
            tools = await gateway.list_tools()
            self.assertIn("ae_health", [t.name for t in tools])
            response = await gateway.call_tool("ae_health", {})
            self.assertFalse(response.isError)

        asyncio.run(check())

    def test_watch_survives_a_failing_iteration(self):
        gw = self.gw

        async def check():
            gateway = gw.Gateway()
            calls = []

            async def refresh(_config):
                calls.append(1)
                if len(calls) == 1:
                    raise OSError(36, "File name too long")

            gateway.refresh = refresh
            watcher = asyncio.create_task(gateway.watch())
            await asyncio.sleep(1.4)
            running = not watcher.done()
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            return running, len(calls)

        running, count = asyncio.run(check())
        self.assertTrue(running)
        self.assertGreaterEqual(count, 2)


class TestGatewayTeardown(_GatewayCase):
    def test_teardown_runs_module_shutdown_hooks(self):
        gw = self.gw
        calls = []

        async def check():
            gateway = gw.Gateway()
            gateway.modules = {
                "a": SimpleNamespace(_shutdown=lambda: calls.append("a")),
                "b": SimpleNamespace(),
                "c": SimpleNamespace(_shutdown=lambda: 1 / 0),
            }
            await gateway.teardown()

        asyncio.run(check())
        self.assertEqual(calls, ["a"])

    def test_teardown_is_bounded(self):
        gw = self.gw

        async def check():
            gateway = gw.Gateway()
            gateway.modules = {"a": SimpleNamespace(_shutdown=lambda: time.sleep(1.5))}
            started = time.monotonic()
            await gateway.teardown(timeout=0.2)
            return time.monotonic() - started

        self.assertLess(asyncio.run(check()), 1.2)


class TestExternalWorker(_GatewayCase):
    def test_cancelled_call_frees_the_worker_slot(self):
        gw = self.gw
        cancelled = []

        async def call_tool(name, arguments=None, *_a):
            try:
                await asyncio.sleep(arguments.get("delay", 0) if arguments else 0)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise
            return gw.types.CallToolResult(content=[
                gw.types.TextContent(type="text", text=name)])

        async def body(worker):
            # Fill every concurrent slot with hung calls, queue one behind them.
            hung = [asyncio.ensure_future(worker.call("hang", {"delay": 30}))
                    for _ in range(gw.EXTERNAL_CONCURRENCY)]
            await asyncio.sleep(0.2)
            queued = asyncio.ensure_future(worker.call("ping", {}))
            await asyncio.sleep(0.1)
            self.assertFalse(queued.done())  # pool is full
            hung[0].cancel()  # cancelling a caller frees its slot
            await asyncio.gather(hung[0], return_exceptions=True)
            after = await asyncio.wait_for(queued, timeout=3)
            self.assertEqual(after.content[0].text, "ping")
            self.assertIn("hang", cancelled)
            for call in hung[1:]:
                call.cancel()
            await asyncio.gather(*hung[1:], return_exceptions=True)

        self.run_worker(self.fake_session(call_tool), body)

    def test_connection_closed_is_reported_and_ends_worker(self):
        gw = self.gw

        async def call_tool(*_a):
            raise gw.McpError(gw.types.ErrorData(
                code=gw.types.CONNECTION_CLOSED, message="closed"))

        async def body(worker):
            response = await worker.call("slow", {})
            self.assertTrue(response.isError)
            self.assertIn("request failed", response.content[0].text)
            self.assertNotIn("invalid arguments", response.content[0].text)
            await asyncio.wait_for(asyncio.shield(worker.task), timeout=5)
            self.assertTrue(worker.task.done())

        self.run_worker(self.fake_session(call_tool), body)

    def test_tool_list_changed_refreshes_tools(self):
        gw = self.gw
        handlers = []
        versions = [["one"]]

        def list_tools():
            return [gw.types.Tool(name=n, inputSchema={"type": "object"})
                    for n in versions[0]]

        async def call_tool(*_a):
            return gw.types.CallToolResult(content=[])

        async def body(worker):
            self.assertEqual([t.name for t in worker.tools], ["one"])
            versions[0] = ["one", "two"]
            notification = gw.types.ServerNotification(gw.types.ToolListChangedNotification(
                method="notifications/tools/list_changed"))
            await handlers[0](notification)
            for _ in range(50):
                if len(worker.tools) == 2:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual([t.name for t in worker.tools], ["one", "two"])

        self.run_worker(self.fake_session(call_tool, list_tools, handlers), body)

    def test_meta_survives_the_gateway(self):
        gw = self.gw
        tool = gw.types.Tool.model_validate({
            "name": "t", "inputSchema": {"type": "object"}, "_meta": {"k": 1}})
        self.assertEqual(gw.slim_schema(tool).meta, {"k": 1})

        async def check():
            gateway = gw.Gateway()
            raw = gw.types.CallToolResult.model_validate({
                "content": [{"type": "text", "text": "hi", "_meta": {"a": 2}}],
                "_meta": {"b": 3}})

            async def call(*_a):
                return raw

            self.config["mcp"]["meta"] = {"command": [sys.executable]}
            self.write_config()
            config, _ = gw.read_config()
            gateway.externals["meta"] = SimpleNamespace(
                tools=[tool], ready=asyncio.Event(), call=call,
                task=asyncio.get_running_loop().create_future())
            gateway.externals["meta"].ready.set()
            gateway.fingerprints["meta"] = gw.external_fingerprint(
                config["mcp"]["meta"], config)
            return await gateway.call_tool("meta_t", {})

        response = asyncio.run(check())
        self.assertFalse(response.isError, response)
        self.assertEqual(response.meta, {"b": 3})
        self.assertEqual(response.content[0].meta, {"a": 2})


class TestExternalHealth(_GatewayCase):
    def test_backend_without_health_tool_is_ok(self):
        gw = self.gw
        self.config["mcp"]["plain"] = {"command": [sys.executable]}
        self.write_config()

        async def check():
            gateway = gw.Gateway()
            config, _ = gw.read_config()

            async def call(*args):
                return gw.types.CallToolResult(isError=True, content=[])

            ready = asyncio.Event()
            ready.set()
            gateway.externals["plain"] = SimpleNamespace(
                tools=[gw.types.Tool(name="work", inputSchema={"type": "object"})],
                ready=ready, call=call,
                task=asyncio.get_running_loop().create_future())
            gateway.fingerprints["plain"] = gw.external_fingerprint(
                config["mcp"]["plain"], config)
            return await gateway.call_tool("ae_health", {})

        response = asyncio.run(check())
        self.assertEqual(response.structuredContent["backends"]["plain"], {"status": "ok"})
        self.assertEqual(response.structuredContent["status"], "ok")


if __name__ == "__main__":
    unittest.main()
