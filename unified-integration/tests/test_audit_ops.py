"""Regression coverage for the ops audit (runtime hook, ae CLI, doctor, dispatch,
consent gate, catalog validator, gateway cleanup, runtime preparation).

Hermetic: temp HOME/state dirs, no network, no crontab, no Task Scheduler.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from helpers import UI_DIR, load_module

SCRIPTS = UI_DIR / "scripts"
PYTHON = sys.executable


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ae-audit-ops-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "home").mkdir()
        self.env = {
            "AGENT_MEMORY_ROOT": str(self.root / "memory"),
            "AGENT_ENHANCEMENTS_STATE_DIR": str(self.root / "state"),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.root / "ui.api.json"),
            "HOME": str(self.root / "home"),
            "TASK_OBSERVER_WORKSPACE": str(self.root / "observer"),
        }
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def load(self, name, filename):
        return load_module(f"{name}_{id(self)}", SCRIPTS / filename)


class RuntimeHookRobustnessTests(IsolatedCase):
    def runtime(self):
        return self.load("ops_runtime", "runtime.py")

    def test_lone_surrogate_prompt_keeps_context(self):
        runtime = self.runtime()
        with mock.patch.object(runtime, "prompt_context", return_value="CTX"):
            out = runtime.handle("claude-code", {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "fix pdf \ud800", "session_id": "s", "cwd": str(self.root)})
        self.assertEqual(out, "CTX")

    def test_storage_failure_never_drops_prompt_context(self):
        runtime = self.runtime()
        with mock.patch.object(runtime, "prompt_context", return_value="CTX"), \
                mock.patch.object(runtime.AgentMemory, "save", side_effect=OSError("disk full")), \
                mock.patch.object(runtime.AgentMemory, "cleanup_expired",
                                  side_effect=OSError("locked")):
            out = runtime.handle("codex", {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "hello", "session_id": "s", "cwd": str(self.root)})
        self.assertEqual(out, "CTX")

    def test_stop_with_failing_memory_still_returns(self):
        runtime = self.runtime()
        with mock.patch.object(runtime.AgentMemory, "save", side_effect=OSError("disk full")):
            out = runtime.handle("claude-code", {
                "hook_event_name": "Stop", "last_assistant_message": "done \ud800",
                "session_id": "s", "cwd": str(self.root)})
        self.assertEqual(out, "")

    def test_real_memory_accepts_surrogate_prompt(self):
        runtime = self.runtime()
        runtime.handle("claude-code", {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "fix pdf \ud800", "session_id": "s", "cwd": str(self.root)})
        saved = runtime.AgentMemory("claude-code", project=str(self.root.resolve())).list(
            "session_context", limit=5)
        self.assertTrue(any("fix pdf" in item["value"] for item in saved))


class LearningCliTests(IsolatedCase):
    def ae(self):
        return self.load("ops_ae", "ae.py")

    def test_lock_dead_pid_is_taken_over_and_live_pid_is_kept(self):
        ae = self.ae()
        lock = ae.SCHEDULE_STATE_DIR / "learning.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([PYTHON, "-c", "pass"])
        proc.wait()
        stamp = datetime.now(timezone.utc).isoformat()
        lock.write_text(f"{proc.pid}\n{stamp}\n")
        self.assertEqual(ae._acquire_learning_lock(), lock)
        self.assertEqual(lock.read_text().split("\n")[0], str(os.getpid()))
        # Our own (live) PID: a second run must not steal it.
        self.assertIsNone(ae._acquire_learning_lock())
        self.assertFalse((lock.parent / "learning.lock.heal").exists())

    def test_release_only_removes_own_lock(self):
        ae = self.ae()
        lock = ae.SCHEDULE_STATE_DIR / "learning.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(f"{os.getpid() + 1}\n{datetime.now(timezone.utc).isoformat()}\n")
        ae._release_learning_lock(lock)
        self.assertTrue(lock.exists())
        lock.write_text(f"{os.getpid()}\nx\n")
        ae._release_learning_lock(lock)
        self.assertFalse(lock.exists())

    def test_old_lock_with_live_foreign_pid_is_not_stolen(self):
        ae = self.ae()
        lock = ae.SCHEDULE_STATE_DIR / "learning.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(f"{os.getppid()}\n{datetime.now(timezone.utc).isoformat()}\n")
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()
        os.utime(lock, (old, old))
        if ae._pid_alive(os.getppid()):
            self.assertIsNone(ae._acquire_learning_lock())

    def _run_learning(self, ae):
        import io
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), self.assertRaises(SystemExit):
            ae.cmd_learning(mock.Mock())
        return json.loads(out.getvalue())

    def _observation(self, ae, name, status):
        log = ae.get_observer_workspace() / "skill-observations" / "observation-log"
        log.mkdir(parents=True, exist_ok=True)
        (log / name).write_text(
            f"---\ntitle: t\nstatus: {status}\nskill: [pdf]\n---\nbody\n")

    def test_closed_observations_are_not_evidence(self):
        ae = self.ae()
        self._observation(ae, "20260101-closed.md", "actioned")
        result = self._run_learning(ae)
        self.assertEqual(result["status"], "NO_NEW_EVIDENCE")
        self.assertEqual(result["staged"], 0)

    def test_restage_does_not_discard_reviewer_edits(self):
        ae = self.ae()
        self._observation(ae, "20260101-open.md", "open")
        first = self._run_learning(ae)
        if not first.get("staged_candidates"):
            self.skipTest("pdf skill source not vendored in this checkout")
        stage = Path(first["staged_candidates"][0]["stage_path"])
        mine = stage / "MY_EDIT.txt"
        mine.write_text("reviewed")
        second = self._run_learning(ae)
        self.assertTrue(mine.is_file())
        self.assertEqual(second["staged"], 0)

    def test_schedule_status_without_which_or_crontab(self):
        ae = self.ae()
        with mock.patch.object(ae, "is_windows", return_value=False), \
                mock.patch.object(ae.shutil, "which", return_value=None):
            self.assertFalse(ae.get_schedule_status()["supported"])

    def test_schedule_status_when_crontab_listing_denied(self):
        ae = self.ae()
        denied = subprocess.CompletedProcess(
            ["crontab", "-l"], 1, "", "you (u) are not allowed to use this program")
        with mock.patch.object(ae, "is_windows", return_value=False), \
                mock.patch.object(ae.shutil, "which", return_value="/usr/bin/crontab"), \
                mock.patch.object(ae, "run_cmd", return_value=denied):
            status = ae.get_schedule_status()
        self.assertFalse(status["supported"])
        self.assertIn("not allowed", status["reason"])

    def test_windows_triggers_use_full_datetimes_and_daily_interval(self):
        ae = self.ae()
        for expr in ("0 0 * * *", "0 0 * * 0", "0 0 1 * *", "0 0 1 1 *",
                     "30 9 * * 1-5", "15 4 * * 3", "0 6 15 * *", "0 8,20 * * *"):
            with self.subTest(expr=expr):
                xml = ae._cron_to_windows_trigger(expr)
                self.assertIsNotNone(xml)
                for chunk in xml.split("<StartBoundary>")[1:]:
                    value = chunk.split("</StartBoundary>")[0]
                    datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
        multi = ae._cron_to_windows_trigger("0 8,20 * * *")
        self.assertEqual(multi.count("<DaysInterval>1</DaysInterval>"), 2)

    def test_windows_trigger_unsupported_fields_return_none(self):
        ae = self.ae()
        self.assertIsNone(ae._cron_to_windows_trigger("*/5 */2 * * 1-5"))
        self.assertIsNone(ae._cron_to_windows_trigger("*/5 8,9 * * *"))


class DoctorTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(SCRIPTS))
        self.addCleanup(sys.path.remove, str(SCRIPTS))

    def doctor(self):
        return self.load("ops_doctor", "doctor.py")

    def test_hermes_null_plugin_lists_report_instead_of_crashing(self):
        home = self.root / "home"
        (home / ".hermes").mkdir()
        (home / ".hermes/config.yaml").write_text(
            "plugins:\n  enabled: [agent-enhancements]\n  disabled:\n")
        with mock.patch.dict(os.environ, {"HERMES_HOME": ""}):
            doctor = self.doctor()
            rows = doctor.targets(["hermes"])
        self.assertTrue(rows)
        self.assertIn("diagnosis", rows[0][2])

    def test_bad_hermes_profiles_selection_is_a_row_not_a_traceback(self):
        doctor = self.doctor()
        with mock.patch.object(doctor, "hermes_roots", side_effect=ValueError("bad")):
            rows = doctor.targets(["hermes"])
        self.assertEqual(len(rows), 1)
        self.assertIn("diagnosis", rows[0][2])

    def test_corrupt_host_selection_is_a_parser_error(self):
        doctor = self.doctor()
        with mock.patch.object(doctor, "read_json", side_effect=ValueError("corrupt")), \
                mock.patch.object(sys, "argv", ["doctor.py"]), \
                self.assertRaises(SystemExit) as caught:
            doctor.main()
        self.assertEqual(caught.exception.code, 2)

    def test_empty_config_env_vars_fall_back_to_home(self):
        home = self.root / "home"
        (home / ".codex").mkdir()
        (home / ".codex/hooks.json").write_text("{}")
        doctor = self.doctor()
        cwd = Path.cwd()
        os.chdir(self.root)
        try:
            with mock.patch.dict(os.environ, {"CODEX_HOME": "", "CLAUDE_CONFIG_DIR": "",
                                              "XDG_CONFIG_HOME": ""}), \
                    mock.patch.object(Path, "home", return_value=home):
                # A hooks file in HOME must be consulted, not ./hooks.json.
                (self.root / "hooks.json").write_text(json.dumps({"hooks": {
                    e: [{"hooks": [{"command": str(UI_DIR / "scripts/runtime.py")}]}]
                    for e in ("SessionStart", "UserPromptSubmit", "Stop")}}))
                self.assertEqual(
                    doctor.lifecycle_hooks_missing("codex"),
                    ["SessionStart", "UserPromptSubmit", "Stop"])
        finally:
            os.chdir(cwd)


class DispatchTests(unittest.TestCase):
    def dispatch(self, prompt):
        return subprocess.run(["bash", str(SCRIPTS / "dispatch.sh"), "--dry-run", prompt],
                              capture_output=True, text=True, timeout=30)

    def test_multiline_override_keeps_single_slug(self):
        result = self.dispatch("[skill:pdf] summarize\nsecond line")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Skill match : pdf\n", result.stdout)

    def test_override_on_later_line_is_not_a_slug(self):
        result = self.dispatch("hello there\n[skill:nonexistent-zz] x")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Skill match : none", result.stdout)

    def test_script_avoids_bash4_only_constructs(self):
        text = (SCRIPTS / "dispatch.sh").read_text()
        code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
        self.assertFalse([l for l in code if "declare -A" in l or "mapfile -t" in l])


def run_on_pty(argv, answer, env, timeout=20, stdin_text=None):
    """Run argv with a real controlling terminal (pty.fork = setsid + TIOCSCTTY).

    `answer` is typed on the terminal once the prompt appears. `stdin_text`,
    when given, is placed on fd 0 through a pipe to prove stdin is ignored.
    Returns (exit_status, terminal_output).
    """
    import time
    pid, master = pty.fork()
    if pid == 0:
        try:
            if stdin_text is not None:
                r, w = os.pipe()
                os.write(w, stdin_text.encode())
                os.close(w)
                os.dup2(r, 0)
            os.execve(argv[0], argv, env)
        finally:
            os._exit(127)
    out = b""
    sent = False
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        ready, _, _ = select.select([master], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                chunk = b""
            if not chunk:
                break
            out += chunk
            if not sent and b"(y/n)" in out:
                os.write(master, answer.encode())
                sent = True
    while time.time() < deadline:
        done, st = os.waitpid(pid, os.WNOHANG)
        if done:
            status = st
            break
        time.sleep(0.05)
    os.close(master)
    if status is None:
        os.kill(pid, 9)
        _, status = os.waitpid(pid, 0)
        raise AssertionError("timeout; output=" + out.decode(errors="replace"))
    return os.waitstatus_to_exitcode(status), out.decode(errors="replace")


class ConsentGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ae-consent-")
        self.addCleanup(self.tmp.cleanup)
        self.scripts = Path(self.tmp.name) / "installation/scripts"
        self.scripts.mkdir(parents=True)
        for name in ("consent-gate.sh", "api_config.py"):
            shutil.copyfile(SCRIPTS / name, self.scripts / name)
        self.env = dict(os.environ, HOME=self.tmp.name,
                        AGENT_ENHANCEMENTS_API_FILE=str(Path(self.tmp.name) / "ui.api.json"))

    def test_gate_works_without_sha256sum(self):
        if shutil.which("shasum") is None and shutil.which("python3") is None:
            self.skipTest("no hashing fallback available")
        # PATH with only jq, python3, awk, date, bash builtins: no sha256sum.
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        for tool in ("jq", "python3", "awk", "date", "mkdir", "chmod", "touch",
                     "dirname", "cat", "tr", "sed", "grep", "env"):
            found = shutil.which(tool)
            if found:
                (bindir / tool).symlink_to(found)
        if not (bindir / "jq").exists():
            self.skipTest("jq not installed")
        sample = Path(self.tmp.name) / "voice.wav"
        sample.write_bytes(b"data")
        env = dict(self.env, PATH=str(bindir))
        result = subprocess.run(
            [shutil.which("bash"), str(self.scripts / "consent-gate.sh"), "fixture", str(sample)],
            input="", text=True, capture_output=True, env=env, timeout=20,
            start_new_session=True)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        log = self.scripts.parent / "memory/audit/consent.jsonl"
        entry = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(entry["decision"], "denied")
        self.assertRegex(entry["sample_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(entry["approval_channel"], "none")

    # --- ops-7: confirmation only from the controlling terminal -------------
    def gate(self, *args):
        return [shutil.which("bash"), str(self.scripts / "consent-gate.sh"), *args]

    def last_entry(self):
        log = self.scripts.parent / "memory/audit/consent.jsonl"
        return json.loads(log.read_text().splitlines()[-1])

    def test_piped_y_without_tty_is_denied_and_logged(self):
        result = subprocess.run(self.gate("fixture", "ref"), input="y\n", text=True,
                                capture_output=True, env=self.env, timeout=20,
                                start_new_session=True)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("DENIED", result.stderr)
        self.assertNotIn("Approved", result.stdout)
        entry = self.last_entry()
        self.assertEqual(entry["decision"], "denied")
        self.assertEqual(entry["approval_channel"], "none")
        self.assertEqual(entry["approver_tty"], "none")

    def test_tty_y_is_approved(self):
        code, out = run_on_pty(self.gate("fixture", "ref"), "y\n", self.env)
        self.assertEqual(code, 0, out)
        entry = self.last_entry()
        self.assertEqual(entry["decision"], "approved")
        self.assertEqual(entry["approval_channel"], "tty")
        self.assertRegex(entry["approver_tty"], r"^/dev/")

    def test_tty_n_is_refused(self):
        code, out = run_on_pty(self.gate("fixture", "ref"), "n\n", self.env)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.last_entry()["decision"], "refused")

    def test_stdin_y_never_approves_even_with_tty_present(self):
        code, out = run_on_pty(self.gate("fixture", "ref"), "n\n", self.env, stdin_text="y\n")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.last_entry()["decision"], "refused")

    def test_identity_is_os_user_and_label_is_only_an_annotation(self):
        code, out = run_on_pty(self.gate("fixture", "ref", "root-admin-spoof"), "y\n", self.env)
        self.assertEqual(code, 0, out)
        entry = self.last_entry()
        os_user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(entry["approver"], os_user)
        self.assertEqual(entry["approver_label"], "root-admin-spoof")
        self.assertNotEqual(entry["approver"], "root-admin-spoof")


class CatalogValidateTests(unittest.TestCase):
    def test_non_object_manifest_and_missing_keys_report_errors(self):
        with tempfile.TemporaryDirectory(prefix="ae-catalog-") as temp:
            root = Path(temp)
            code = root / "plugin-catalog/code"
            code.mkdir(parents=True)
            (code / "x.json").write_text("[]")
            (code / "y.json").write_bytes(b"\xff\xfe\x00")
            (code / "z.json").write_text(json.dumps({"skill_files": [{}], "category": "code"}))
            (root / "plugin-catalog/catalog.json").write_text(json.dumps(
                {"total_plugins": 1, "skills": [{"id": "a"}, "junk"]}))
            result = subprocess.run(
                [PYTHON, str(SCRIPTS / "catalog-validate.py"), "--root", str(root)],
                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("harus berupa objek JSON", result.stdout)
        self.assertIn("manifest_path hilang", result.stdout)


class GatewayCleanupPidOneTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ae-proc-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cleanup = load_module("ops_gateway_cleanup", SCRIPTS / "gateway_cleanup.py")
        gateway = self.root / "100"
        gateway.mkdir()
        (gateway / "stat").write_text("100 (python3) S 1 0 0 0 0 0\n")

    def pid1(self, argv0):
        (self.root / "1").mkdir(exist_ok=True)
        (self.root / "1/cmdline").write_bytes(argv0.encode() + b"\0")

    def test_host_running_as_pid_one_is_a_live_parent(self):
        self.pid1("/usr/local/bin/claude")
        self.assertTrue(self.cleanup.parent_alive(self.root, 100))

    def test_real_init_adopting_orphan_still_means_host_gone(self):
        for init in ("/sbin/init", "/usr/bin/tini", "/lib/systemd/systemd"):
            with self.subTest(init=init):
                self.pid1(init)
                self.assertFalse(self.cleanup.parent_alive(self.root, 100))


class RuntimeDependenciesTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SCRIPTS))
        self.addCleanup(sys.path.remove, str(SCRIPTS))
        self.module = load_module("ops_runtime_dependencies",
                                  SCRIPTS / "runtime_dependencies.py")

    def test_installer_commands_have_a_timeout(self):
        calls = []
        module = self.module
        with tempfile.TemporaryDirectory(prefix="ae-deps-") as temp:
            directory = Path(temp) / "venv-x"
            directory.mkdir()
            with mock.patch.object(module.subprocess, "run",
                                   side_effect=lambda *a, **k: calls.append(k)), \
                    mock.patch.object(module, "packages", return_value={}):
                module.install(directory, {"requirements_sha256": "x"}, b"")
        self.assertTrue(calls)
        self.assertTrue(all(call.get("timeout") for call in calls))

    def test_lock_wait_is_bounded(self):
        module = self.module
        with tempfile.TemporaryFile() as handle, \
                mock.patch.object(module, "LOCK_WAIT", 0), \
                mock.patch.object(module.fcntl, "flock", side_effect=BlockingIOError):
            with self.assertRaises(OSError):
                module.acquire_lock(handle)

    def test_prune_keeps_only_requested_generations(self):
        with tempfile.TemporaryDirectory(prefix="ae-prune-") as temp:
            generations = Path(temp)
            for name in ("venv-a", "venv-b", "venv-c"):
                (generations / name).mkdir()
            self.module.prune(generations, {generations / "venv-b", generations / "venv-c"})
            self.assertEqual(sorted(p.name for p in generations.iterdir()),
                             ["venv-b", "venv-c"])


if __name__ == "__main__":
    unittest.main()
