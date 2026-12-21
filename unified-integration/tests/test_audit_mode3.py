"""Regression tests for the Mode 3 audit (lifecycle, provisioner, benchmark).

Hermetic: temp state dirs, no network, no real Ollama, no real worker.
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as ap  # noqa: E402
import mode3_auto_provision as prov  # noqa: E402
import mode3_lifecycle as ml  # noqa: E402


# pytest's conftest swaps prov.full_provision_cycle for a no-op; keep the real
# one (captured at import, before any fixture runs).
_REAL_CYCLE = prov.full_provision_cycle


def _config(doc):
    return ap.load_model_config(doc)


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name) / "runtime"
        self.dir.mkdir()


class FingerprintTests(_Tmp):
    def test_notify_does_not_touch_worker_fingerprint(self):
        cfg = _config({"preflight": {"mode": 3}})
        ml.write_state({"worker_fingerprint": "abc", "config_fingerprint": "abc"},
                       self.dir)
        ml.notify_mode_change(3, cfg, {"preflight": {"mode": 3}}, self.dir)
        state = ml.read_state(self.dir)
        self.assertEqual(state["worker_fingerprint"], "abc")
        self.assertEqual(state["config_fingerprint"], "abc")

    def test_notify_then_ensure_does_not_request_shutdown(self):
        cfg = _config({"preflight": {"mode": 3}})
        doc = {"preflight": {"mode": 3}}
        with mock.patch.object(ml, "_is_pid_alive", return_value=True):
            ml.write_state({"worker_pid": 4242,
                            "worker_fingerprint": ml._fingerprint_from_config(cfg)},
                           self.dir)
            ml.notify_mode_change(3, cfg, doc, self.dir)
            ml.ensure_worker(cfg, self.dir)
        state = ml.read_state(self.dir)
        self.assertFalse(state.get("shutdown_requested"))

    def test_model_swap_requests_worker_restart(self):
        # mode3-2: notify_mode_change must not mask a model swap.
        cfg_a = _config({"preflight": {"mode": 3},
                         "preflight_mode3": {"model": "a:1b"}})
        cfg_b = _config({"preflight": {"mode": 3},
                         "preflight_mode3": {"model": "b:1b"}})
        self.assertNotEqual(ml._fingerprint_from_config(cfg_a),
                            ml._fingerprint_from_config(cfg_b))
        ml.write_state({"mode": 3, "worker_pid": 4242,
                        "worker_fingerprint": ml._fingerprint_from_config(cfg_a)},
                       self.dir)
        with mock.patch.object(ml, "_is_pid_alive", return_value=True):
            ml.notify_mode_change(3, cfg_b, {}, self.dir)
            self.assertFalse(ml.ensure_worker(cfg_b, self.dir))
            # A later prompt's notify must not cancel the restart request.
            ml.notify_mode_change(3, cfg_b, {}, self.dir)
        state = ml.read_state(self.dir)
        self.assertTrue(state.get("shutdown_requested"))
        self.assertEqual(state.get("worker_pid"), 4242)


class PidLivenessTests(unittest.TestCase):
    def test_reused_pid_of_unrelated_process_is_dead(self):
        # mode3-3: this very process is alive but is not the worker.
        with mock.patch.object(ml, "_pid_command", return_value="sleep 100"):
            self.assertFalse(ml._is_pid_alive(os.getpid()))

    def test_unreadable_command_fails_open(self):
        with mock.patch.object(ml, "_pid_command", return_value=None):
            self.assertTrue(ml._is_pid_alive(os.getpid()))

    def test_worker_like_process_is_alive(self):
        with mock.patch.object(ml, "_pid_command",
                               return_value="python mode3_lifecycle.py --daemon"):
            self.assertTrue(ml._is_pid_alive(os.getpid()))

    def test_permission_error_counts_as_alive(self):
        with mock.patch("os.kill", side_effect=PermissionError):
            self.assertTrue(ml._is_pid_alive(12345))

    def test_invalid_pids(self):
        for bad in (0, -1, None, True, "12"):
            self.assertFalse(ml._is_pid_alive(bad))


class CorruptStateTests(_Tmp):
    def _write_raw(self, data):
        (self.dir / "mode3-lifecycle.json").write_bytes(data)

    def test_corrupt_state_is_recovered(self):
        # mode3-4: non-UTF-8 and non-dict JSON must not raise.
        for raw in (b"\xff\xfe\x00garbage", b"null", b"[]", b'"x"', b"{bad"):
            self._write_raw(raw)
            self.assertEqual(ml.read_state(self.dir), {})
            self.assertEqual(ml.write_state({"a": 1}, self.dir), {"a": 1})
            self.assertEqual(ml.read_state(self.dir), {"a": 1})


class _TagsHandler(http.server.BaseHTTPRequestHandler):
    paths = []

    def do_GET(self):
        type(self).paths.append(self.path)
        body = json.dumps({"models": [{"name": "functiongemma:latest"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class LoopbackTests(unittest.TestCase):
    def setUp(self):
        _TagsHandler.paths = []
        self.server = http.server.HTTPServer(("127.0.0.1", 0), _TagsHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_proxy_environment_is_ignored(self):
        # mode3-5: http_proxy must not capture loopback traffic.
        env = {"http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1",
               "all_proxy": "http://127.0.0.1:1"}
        with mock.patch.dict(os.environ, env):
            for key in ("no_proxy", "NO_PROXY"):
                os.environ.pop(key, None)
            ok, _ = prov.verify_model_ready(
                "http://127.0.0.1:%d" % self.port, "functiongemma")
            self.assertTrue(ok)
            with prov._loopback_urlopen(
                    "http://127.0.0.1:%d/api/tags" % self.port, timeout=2) as r:
                self.assertEqual(r.status, 200)
            with ml._loopback_urlopen(
                    "http://127.0.0.1:%d/api/tags" % self.port, timeout=2) as r:
                self.assertEqual(r.status, 200)

    def test_trailing_slash_endpoint_is_normalized(self):
        # mode3-9: no '//api/tags' on the wire.
        endpoint = "http://127.0.0.1:%d/" % self.port
        ok, _ = prov.verify_model_ready(endpoint, "functiongemma")
        self.assertTrue(ok)
        self.assertEqual(_TagsHandler.paths, ["/api/tags"])
        cfg = _config({"preflight": {"mode": 3},
                       "preflight_mode3": {"endpoint": endpoint}})
        self.assertEqual(prov._get_state_key(cfg),
                         prov._get_state_key(_config({
                             "preflight": {"mode": 3},
                             "preflight_mode3": {"endpoint": endpoint.rstrip("/")}})))

    def test_redirect_is_not_followed(self):
        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/x")
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            prov._loopback_urlopen(
                "http://127.0.0.1:%d/api/tags" % srv.server_address[1], timeout=2)
        self.assertEqual(ctx.exception.code, 302)


class StartServiceTests(unittest.TestCase):
    def test_ollama_host_follows_endpoint_and_dead_child_fails_fast(self):
        # mode3-6
        captured = {}
        fake = mock.Mock()
        fake.poll.return_value = 3
        fake.returncode = 3

        def popen(args, **kwargs):
            captured.update(kwargs)
            return fake

        with mock.patch.object(prov.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(prov, "_loopback_urlopen", side_effect=OSError), \
                mock.patch.object(prov.time, "sleep"):
            ok, msg = prov.start_ollama_service(
                "/bin/ollama", "http://127.0.0.1:11500/")
        self.assertFalse(ok)
        self.assertIn("exited", msg)
        self.assertEqual(captured["env"]["OLLAMA_HOST"], "127.0.0.1:11500")


class InstallerTests(_Tmp):
    def test_provision_lock_is_exclusive_across_acquirers(self):
        # mode3-7: second acquirer must be refused while the first holds it.
        with mock.patch.dict(os.environ, {"AGENT_ENHANCEMENTS_STATE_DIR": self._td.name}):
            ok1, fd1 = prov._acquire_provision_lock()
            self.assertTrue(ok1)
            self.assertIsNotNone(fd1)
            try:
                ok2, fd2 = prov._acquire_provision_lock()
                self.assertFalse(ok2)
                self.assertIsNone(fd2)
            finally:
                prov._release_provision_lock(fd1)
            ok3, fd3 = prov._acquire_provision_lock()
            self.assertTrue(ok3)
            prov._release_provision_lock(fd3)

    def test_install_timeout_kills_process_group(self):
        # mode3-7: installer runs in its own session; timeout kills the group.
        proc = mock.Mock()
        proc.pid = 99999
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired("bash", 1), ("", "")]
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b"echo hi"
        with mock.patch.object(prov.urllib.request, "urlopen", return_value=resp), \
                mock.patch.object(prov.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(prov.os, "killpg") as killpg:
            ok, msg = prov.install_ollama()
        self.assertFalse(ok)
        self.assertIn("timed out", msg)
        self.assertTrue(popen.call_args.kwargs.get("start_new_session"))
        killpg.assert_called_once()
        self.assertGreaterEqual(prov.INSTALL_TIMEOUT_SECONDS, 900)

    def test_concurrent_cycle_is_refused_by_lock(self):
        with mock.patch.dict(os.environ, {"AGENT_ENHANCEMENTS_STATE_DIR": self._td.name}):
            ok, fd = prov._acquire_provision_lock()
            self.assertTrue(ok)
            try:
                cfg = _config({"preflight": {"mode": 3}})
                result = _REAL_CYCLE(cfg)
            finally:
                prov._release_provision_lock(fd)
        self.assertFalse(result.success)
        self.assertIn("in progress", result.message)


class UntaggedModelTests(unittest.TestCase):
    def test_full_cycle_does_not_pull_installed_untagged_model(self):
        # mode3-8
        cfg = _config({"preflight": {"mode": 3},
                       "preflight_mode3": {"model": "functiongemma"}})
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(
            {"models": [{"name": "functiongemma:latest"}]}).encode()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"AGENT_ENHANCEMENTS_STATE_DIR": td}), \
                mock.patch.object(prov, "check_ollama_installed",
                                  return_value=(True, "/bin/ollama")), \
                mock.patch.object(prov, "_loopback_urlopen", return_value=resp), \
                mock.patch.object(prov, "pull_model") as pull, \
                mock.patch.object(prov, "verify_model_ready",
                                  return_value=(True, "ok")):
            prov._model_states.clear() if hasattr(prov, "_model_states") else None
            result = _REAL_CYCLE(cfg)
        pull.assert_not_called()
        self.assertTrue(result.success, result.message)


class BenchmarkHermeticTests(_Tmp):
    def test_benchmark_preflight_uses_temp_state_and_spawns_no_worker(self):
        # mode3-10: run in a subprocess with a real Mode 3 config pointed at a
        # temp dir; nothing may be written to the (temp) real state dir.
        real_state = Path(self._td.name) / "realstate"
        api = Path(self._td.name) / "ui.api.json"
        api.write_text(json.dumps({"preflight": {"mode": 3}}))
        code = (
            "import sys; sys.path.insert(0, %r)\n"
            "import benchmark_mode3 as b\n"
            "import unittest.mock as m\n"
            "calls = []\n"
            "orig = b.run_benchmark_with_memory\n"
            "b.run_benchmark_with_memory = lambda name, f, i, w: orig(name, f, 3, 1)\n"
            "import mode3_lifecycle as ml\n"
            "ml.ensure_worker = lambda *a, **k: calls.append('spawn')\n"
            "r = b.benchmark_preflight_context()\n"
            "print('SPAWN', len(calls))\n"
        ) % str(SCRIPTS_DIR)
        env = dict(os.environ,
                   AGENT_ENHANCEMENTS_STATE_DIR=str(real_state),
                   AGENT_ENHANCEMENTS_API_FILE=str(api))
        out = subprocess.run([sys.executable, "-c", code], env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("SPAWN 0", out.stdout)
        self.assertNotIn("fallback (ollama_provision_failed)", out.stderr)
        self.assertFalse((real_state / "runtime" / "mode3-lifecycle.json").exists())


if __name__ == "__main__":
    unittest.main()
