"""Native event/configuration regression tests; no model or API calls."""

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import UI_DIR, load_module, run

RUNTIME = UI_DIR / "scripts/runtime.py"


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.memory = self.root / "memory"
        self.observer = self.memory / "task-observer"
        self.skills = self.root / "skills"
        self.api_file = self.root / "ui.api.json"
        home = self.root / "home"
        home.mkdir()
        self.env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "AGENT_MEMORY_ROOT": str(self.memory),
            "TASK_OBSERVER_WORKSPACE": str(self.observer),
            "AGENT_ENHANCEMENTS_STATE_DIR": str(self.root / "ae-state"),
            "AGENT_SKILLS_DIR": str(self.skills),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.api_file),
            "AE_MAX_SKILL_CARDS": "8",
        }
        skill = self.skills / "by-category/security/security-audit"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: security-audit\ndescription: security audit\n---\nAudit carefully"
        )
        (self.skills / "all-skills.json").write_text(
            json.dumps(
                {
                    "skills": [
                        {
                            "name": "security-audit",
                            "category": "security",
                            "description": "security audit",
                            "tools": [],
                            "tags": ["security"],
                        }
                    ]
                }
            )
        )

    def tearDown(self):
        self.tmp.cleanup()

    def runtime(self, raw, agent="claude-code", *, flags=(), env=None):
        return run(
            [sys.executable, str(RUNTIME), agent, *flags],
            env={**self.env, **(env or {})},
            input_text=raw,
        )

    def run_event(self, name, agent="claude-code", project="a/repo", *,
                  flags=(), env=None, **data):
        payload = {
            "hook_event_name": name,
            "session_id": "fixture-session",
            "cwd": str(self.root / project),
            **data,
        }
        return self.runtime(json.dumps(payload), agent, flags=flags, env=env)

    def event(self, *args, **kwargs):
        rc, out, err = self.run_event(*args, **kwargs)
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        return json.loads(out) if out.strip() else {}

    def rows(self):
        with sqlite3.connect(self.memory / "memory.db") as conn:
            return conn.execute("SELECT key, value, project FROM memories").fetchall()

    def test_all_native_agents_accept_stdin_events_and_restore_sessions(self):
        for agent in ["claude-code", "codex", "opencode", "hermes"]:
            with self.subTest(agent=agent):
                self.event("UserPromptSubmit", agent, prompt="Run a security audit")
                self.event("Stop", agent, last_assistant_message="Fixed the parser bug")
                output = self.event("SessionStart", agent)
                self.assertIn(
                    "Fixed the parser bug",
                    output["hookSpecificOutput"]["additionalContext"],
                )

    def test_prompt_routes_skill_without_a_manual_command(self):
        result = self.event("UserPromptSubmit", prompt="security audit")
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(
            result["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit"
        )
        # Cards are bounded pointers: name + one-line summary, with the
        # catalog search command for full detail (context contract §8.4).
        self.assertIn("security-audit", context)
        self.assertIn("registry.py search", context)

    def test_unmatched_prompt_persists_without_injecting_context(self):
        prompt = "zzqvxx hjkxqz"
        self.assertEqual(self.run_event("UserPromptSubmit", prompt=prompt), (0, "", ""))
        self.assertEqual([value for _, value, _ in self.rows()], [prompt])

    def test_unavailable_preflight_uses_local_cards(self):
        baseline = self.event("UserPromptSubmit", prompt="security audit")
        expected = baseline["hookSpecificOutput"]["additionalContext"]
        self.assertIn("security-audit", expected)
        with patch.dict(os.environ, self.env), \
                patch.object(sys, "path", [str(RUNTIME.parent), *sys.path]), \
                patch.dict(sys.modules, {"adaptive_preflight": None}):
            runtime = load_module("runtime_preflight_unavailable_test", RUNTIME)
            context = runtime.prompt_context("claude-code", "security audit", {})
        self.assertEqual(context, expected)

    def test_opencode_bridge_keeps_mode_zero_cards_for_a_selected_package(self):
        from test_adaptive_preflight import SelectorFixture

        prompt = "security audit"
        rc, plain, err = self.run_event(
            "UserPromptSubmit", "opencode", flags=("--text",), prompt=prompt,
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("security-audit", plain)
        legacy = plain.removesuffix("\n")
        self.assertEqual(
            self.event("UserPromptSubmit", "opencode", flags=("--bridge",), prompt=prompt),
            {"context": legacy, "fallback": legacy},
        )

        fixture = SelectorFixture([SelectorFixture.tool_call(
            "selected", ["skill:skill-security-audit"])])
        self.addCleanup(shutil.rmtree, fixture.ca.parent)
        self.addCleanup(fixture.stop)
        self.api_file.write_text(json.dumps({
            "version": 2,
            "api_keys": {"PREFLIGHT_API_KEY": ["local-test-key"]},
            "connections": {},
            "mcp": {},
            "preflight": {"mode": 2, "endpoint": fixture.endpoint,
                          "sdk": "openai", "model": "fixture/selector",
                          "api_key_ref": "PREFLIGHT_API_KEY"},
        }))
        result = self.event(
            "UserPromptSubmit", "opencode", flags=("--bridge",), prompt=prompt,
            env={"SSL_CERT_FILE": str(fixture.ca), "AE_PREFLIGHT_DEADLINE_MS": "5000",
                 "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
        )
        self.assertIn("preflight: selected capability package", result["context"])
        self.assertIn("skill:skill-security-audit", result["context"])
        self.assertEqual(result["fallback"], legacy)
        self.assertEqual(len(fixture.requests), 1)

    def test_same_basename_repositories_do_not_share_memory(self):
        self.event(
            "UserPromptSubmit", project="first/repo", prompt="private project note"
        )
        output = self.event("SessionStart", project="second/repo")
        context = output.get("hookSpecificOutput", {}).get("additionalContext", "")
        # The observer bootstrap may be present (it is session-scoped), but
        # the other project's memory notes must never leak into it.
        self.assertNotIn("private project note", context)

    def test_tool_input_and_output_are_never_stored(self):
        self.event(
            "PostToolUse",
            tool_name="Bash",
            tool_input={"command": "PRIVATE_INPUT"},
            tool_response="PRIVATE_OUTPUT",
        )
        values = json.dumps(self.rows())
        self.assertIn("Bash", values)
        self.assertNotIn("PRIVATE_INPUT", values)
        self.assertNotIn("PRIVATE_OUTPUT", values)

    def test_credentials_are_redacted_in_prompt_and_summary(self):
        secret = "github_pat_" + "x" * 35
        self.event("UserPromptSubmit", prompt=f"Fix auth with {secret}")
        self.event("Stop", last_assistant_message="password=hidden-password")
        values = json.dumps(self.rows())
        self.assertNotIn(secret, values)
        self.assertNotIn("hidden-password", values)
        self.assertIn("[redacted]", values)

    def test_invalid_events_are_advisory_and_produce_no_memory(self):
        private = "private-fixture-payload"
        for raw, error in (
            (f"invalid JSON: {private}", "JSONDecodeError"),
            (json.dumps([private]), "ValueError"),
            (json.dumps({"hook_event_name": "UserPromptSubmit", "prompt":
                         private + "x" * 2_000_000}), "ValueError"),
        ):
            with self.subTest(error=error, size=len(raw)):
                rc, out, err = self.runtime(raw, "codex")
                self.assertEqual((rc, out), (0, ""))
                self.assertIn(f"hook skipped: {error}", err)
                self.assertNotIn(private, err)
                self.assertFalse(self.memory.joinpath("memory.db").exists())

    def test_unknown_event_produces_no_output_or_notes(self):
        self.assertEqual(self.run_event("UnknownFixtureEvent"), (0, "", ""))
        self.assertEqual(self.rows(), [])

    def test_disabled_observer_with_no_notes_produces_no_start_context(self):
        self.observer.mkdir(parents=True)
        (self.observer / ".task-observer-disabled").touch()
        self.assertEqual(self.run_event("SessionStart"), (0, "", ""))

    def test_start_replays_notes_if_observer_is_unavailable(self):
        self.event("UserPromptSubmit", prompt="Saved project note")
        private = "relative-fixture-observer-path"
        rc, out, err = self.run_event(
            "SessionStart", env={"TASK_OBSERVER_WORKSPACE": private},
        )
        self.assertEqual(rc, 0)
        self.assertIn("task-observer unavailable: ValueError", err)
        self.assertNotIn(private, err)
        self.assertIn("Saved project note", json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_stop_persists_summary_if_observer_is_unavailable(self):
        self.assertEqual(
            self.run_event("Stop", last_assistant_message="Finished local checks",
                           env={"TASK_OBSERVER_WORKSPACE": "relative-observer"}),
            (0, "{}\n", ""),
        )
        self.assertEqual([value for _, value, _ in self.rows()], ["Finished local checks"])

    def test_empty_summary_preserves_previous_summary_and_checkpoints(self):
        self.event("SessionStart")
        self.event("Stop", last_assistant_message="Finished local checks")
        log = self.observer / "skill-observations/checkpoints.log"
        before = log.read_text().splitlines()
        self.assertEqual(
            self.run_event("Stop", "claude-code", flags=("--text",), last_assistant_message="  "),
            (0, "", ""),
        )
        self.assertEqual([value for _, value, _ in self.rows()], ["Finished local checks"])
        after = log.read_text().splitlines()
        self.assertEqual(after[:-1], before)
        self.assertIn("stop-flush", after[-1])

    def test_expired_notes_are_not_replayed(self):
        self.event("UserPromptSubmit", prompt="expired note")
        with sqlite3.connect(self.memory / "memory.db") as conn:
            conn.execute("UPDATE memories SET expires_at='2000-01-01 00:00:00'")
        output = self.event("SessionStart")
        context = output.get("hookSpecificOutput", {}).get("additionalContext", "")
        # Expired memory notes are gone; the observer bootstrap is
        # session-scoped and may still be present.
        self.assertNotIn("expired note", context)


class UpdateFlowTests(unittest.TestCase):
    def test_piped_installer_bootstraps_the_complete_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            binaries = base / "bin"
            binaries.mkdir()
            git = binaries / "git"
            git.write_text(
                "#!/bin/bash\nset -euo pipefail\n"
                'mkdir -p "$3/unified-integration"\n'
                'printf \'#!/bin/bash\\nprintf "bootstrap-complete\\\\n"\\n\' > "$3/unified-integration/setup.sh"\n'
            )
            git.chmod(0o755)
            rc, out, err = run(
                ["bash"],
                input_text=(UI_DIR / "setup.sh").read_text(),
                env={
                    "AGENT_ENHANCEMENTS_BASE_DIR": str(base / "clone"),
                    "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                },
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("bootstrap-complete", out)

    def test_setup_is_fully_drained_and_failures_propagate(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            setup = base / "unified-integration/setup.sh"
            setup.parent.mkdir()
            marker = base / "finished"
            setup.write_text(
                '#!/bin/bash\nfor i in {1..50}; do echo "skill $i"; done\n'
                + f'touch "{marker}"\nexit 7\n'
            )
            setup.chmod(0o755)
            rc, out, err = run(
                ["bash", str(UI_DIR / "update-skills.sh")],
                env={"AGENT_ENHANCEMENTS_BASE_DIR": str(base)},
            )
            self.assertNotEqual(rc, 0)
            self.assertTrue(marker.exists())
            self.assertIn("update is incomplete", out)


class OpenCodePluginTests(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("node"), "node is required for the OpenCode plugin test"
    )
    def test_prompt_context_and_idle_hooks_use_the_shared_runtime(self):
        rc, out, err = run(["node", str(UI_DIR / "tests/test-opencode-plugin.mjs")])
        self.assertEqual(rc, 0, err)
        self.assertIn("integration: OK", out)


@unittest.skipUnless(
    importlib.util.find_spec("tomlkit") and importlib.util.find_spec("json5"),
    "run with the isolated runtime prepared by setup-mcp.sh",
)
class NativeConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ae config's ")
        self.home = Path(self.tmp.name)
        self.env = {
            "HOME": str(self.home),
            "AGENT_ENHANCEMENTS_STATE_DIR": str(self.home / 'ae-state'),
            "CODEX_HOME": str(self.home / ".codex"),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.home / "ui.api.json"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def install(self, agent="all"):
        rc, out, err = run(
            [
                sys.executable,
                str(UI_DIR / "scripts/native-integration.py"),
                "--agent",
                agent,
            ],
            env=self.env,
        )
        self.assertEqual(rc, 0, err)

    def test_claude_preserves_hooks_and_uses_user_mcp_location(self):
        path = self.home / ".claude/settings.json"
        path.parent.mkdir()
        user_hook = {"type": "command", "command": "echo user-owned"}
        path.write_text(
            json.dumps(
                {
                    "env": {"CUSTOM": "unchanged"},
                    "hooks": {
                        "Stop": [{"hooks": [user_hook]}],
                    },
                }
            )
        )
        self.install("claude-code")
        self.install("claude-code")
        config = json.loads(path.read_text())
        handlers = [h for g in config["hooks"]["Stop"] for h in g["hooks"]]
        self.assertIn(user_hook, handlers)
        self.assertEqual(len(handlers), 2)
        self.assertEqual(config["env"]["CUSTOM"], "unchanged")
        self.assertEqual(
            len(json.loads((self.home / ".claude.json").read_text())["mcpServers"]), 1
        )
        self.assertFalse((self.home / ".claude/mcp.json").exists())

    def test_codex_preserves_toml_comments_and_existing_server(self):
        import tomlkit

        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        path.write_text(
            '# personal comment\nmodel = "personal-model"\n'
            '[model_providers.owner]\nbase_url = "https://owner.invalid/v1"\n'
            'experimental_bearer_token = "codex-provider-secret"\n'
            '[mcp_servers.personal]\ncommand = "custom"\n'
        )
        self.install("codex")
        content = path.read_text()
        self.install("codex")
        self.assertEqual(path.read_text(), content)
        doc = tomlkit.parse(content)
        self.assertIn("# personal comment", content)
        self.assertEqual(doc["model"], "personal-model")
        self.assertEqual(
            doc["model_providers"]["owner"]["experimental_bearer_token"],
            "codex-provider-secret",
        )
        self.assertNotIn(
            "codex-provider-secret",
            Path(self.env["AGENT_ENHANCEMENTS_API_FILE"]).read_text(),
        )
        self.assertEqual(doc["mcp_servers"]["personal"]["command"], "custom")
        self.assertEqual(len(doc["mcp_servers"]), 2)
        hooks = json.loads((path.parent / "hooks.json").read_text())["hooks"]
        self.assertIn("SessionStart", hooks)
        self.assertIn("UserPromptSubmit", hooks)

    def test_codex_rerun_keeps_every_hook_position_and_command_stable(self):
        # Final audit 2026-11-20 (P1): Codex keys hook trust by event, group
        # and handler index plus a hash. Re-appending AE at the end moved the
        # user's later hook and silently untrusted it; an unset
        # AGENT_ENHANCEMENTS_API_FILE also changed AE's command.
        self.install("codex")
        path = self.home / ".codex/hooks.json"
        doc = json.loads(path.read_text())
        mine = lambda name: {"hooks": [{"type": "command", "command": f"/home/me/{name}.sh"}]}
        doc["hooks"]["Stop"] = [mine("first-stop"), *doc["hooks"]["Stop"], mine("second-stop")]
        path.write_text(json.dumps(doc, indent=2) + "\n")
        before = path.read_text()
        self.install("codex")
        self.assertEqual(path.read_text(), before)
        stop = json.loads(before)["hooks"]["Stop"]
        self.assertIn("first-stop", json.dumps(stop[0]))
        self.assertIn("runtime.py", json.dumps(stop[1]))
        self.assertIn("second-stop", json.dumps(stop[2]))
        # Truly unset: the runner itself exports an isolated API file.
        implicit = {**os.environ, **self.env}
        implicit.pop("AGENT_ENHANCEMENTS_API_FILE", None)
        proc = subprocess.run([sys.executable, str(UI_DIR / "scripts/native-integration.py"),
                               "--agent", "codex"], env=implicit, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        command = json.loads(path.read_text())["hooks"]["Stop"][1]["hooks"][0]["command"]
        self.assertIn(f"AGENT_ENHANCEMENTS_API_FILE={UI_DIR.parent / 'ui.api.json'}", command)
        self.assertIn("second-stop", json.dumps(json.loads(path.read_text())["hooks"]["Stop"][2]))

    def test_claude_credentials_and_helper_remain_native(self):
        path = self.home / ".claude/settings.json"
        path.parent.mkdir()
        provider_env = {
            "ANTHROPIC_AUTH_TOKEN": "fixture-custom-token",
            "ANTHROPIC_API_KEY": "fixture-custom-key",
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:1234",
            "ANTHROPIC_MODEL": "custom-model",
            "OPENAI_API_KEY": "agent-owned-provider-key",
        }
        for helper in (None, "/owner/native-auth-helper"):
            with self.subTest(helper=helper):
                original = {"env": provider_env}
                if helper:
                    original["apiKeyHelper"] = helper
                path.write_text(json.dumps(original))
                self.install("claude-code")
                self.install("claude-code")
                doc = json.loads(path.read_text())
                self.assertEqual(doc["env"], provider_env)
                self.assertEqual(doc.get("apiKeyHelper"), helper)
                api = json.loads(
                    Path(self.env["AGENT_ENHANCEMENTS_API_FILE"]).read_text()
                )
                # Schema v2: an unconfigured reference is an empty array.
                self.assertTrue(all(value == [] for value in api["api_keys"].values()))
                self.assertNotIn("ANTHROPIC_API_KEY", api["api_keys"])
                self.assertNotIn("ANTHROPIC_BASE_URL", api["connections"])

    def test_opencode_provider_credentials_remain_native(self):
        path = self.home / ".config/opencode/opencode.json"
        path.parent.mkdir(parents=True)
        providers = {
            "owner": {
                "settings": {
                    "apiKey": "opencode-owner-key",
                    "baseURL": "https://owner.invalid/v1",
                }
            }
        }
        path.write_text(json.dumps({"providers": providers}))
        self.install("opencode")
        self.assertEqual(json.loads(path.read_text())["providers"], providers)
        api = Path(self.env["AGENT_ENHANCEMENTS_API_FILE"]).read_text()
        self.assertNotIn("opencode-owner-key", api)

    def test_opencode_edits_existing_jsonc_and_preserves_user_arrays(self):
        path = self.home / ".config/opencode/opencode.jsonc"
        path.parent.mkdir(parents=True)
        path.write_text(
            '// user config\n{"instructions":["personal.md"],"plugins":["custom"],"skills":["team"],}'
        )
        self.install("opencode")
        content = path.read_text()
        self.install("opencode")
        self.assertEqual(path.read_text(), content)
        doc = json.loads(content)
        self.assertIn("personal.md", doc["instructions"])
        self.assertIn("custom", doc["plugins"])
        self.assertIn("team", doc["skills"])
        self.assertEqual(len(doc["mcp"]["servers"]), 1)
        self.assertTrue(
            all(
                c["type"] == "local" and isinstance(c["command"], list)
                for c in doc["mcp"]["servers"].values()
            )
        )
        self.assertFalse(path.with_suffix(".json").exists())
        self.assertTrue(list(path.parent.glob("*.backup.*")))

    def test_opencode_gets_no_inert_command_hooks_and_old_ones_are_removed(self):
        # Final audit 2026-11-20 (P3): OpenCode 2 drops Claude-style command
        # hooks from its config; the AE plugin is the only active channel.
        path = self.home / ".config/opencode/opencode.json"
        path.parent.mkdir(parents=True)
        stale = {"type": "command", "command":
                 "python3 /old/unified-integration/scripts/runtime.py opencode"}
        mine = {"type": "command", "command": "echo personal"}
        path.write_text(json.dumps({"hooks": {
            "Stop": [{"hooks": [stale]}], "PreToolUse": [{"hooks": [mine, stale]}]}}))
        self.install("opencode")
        doc = json.loads(path.read_text())
        self.assertNotIn("runtime.py", json.dumps(doc.get("hooks", {})))
        self.assertEqual(doc["hooks"], {"PreToolUse": [{"hooks": [mine]}]})
        self.assertTrue(any(str(p).endswith("opencode-plugin") for p in doc["plugins"]))

    def test_opencode_migrates_v1_server_shape_and_environment(self):
        path = self.home / ".config/opencode/opencode.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "mcp": {
                        "personal": {
                            "type": "local",
                            "command": ["custom"],
                            "enabled": False,
                            "env": {"CUSTOM": "preserved"},
                        }
                    }
                }
            )
        )
        self.install("opencode")
        mcp = json.loads(path.read_text())["mcp"]
        self.assertEqual(list(mcp), ["servers"])
        self.assertTrue(mcp["servers"]["personal"]["disabled"])
        self.assertEqual(
            mcp["servers"]["personal"]["environment"], {"CUSTOM": "preserved"}
        )
        self.assertFalse(mcp["servers"]["agent-enhancements"]["codemode"])

    def test_user_server_name_collision_is_preserved(self):
        path = self.home / ".claude.json"
        path.write_text(
            json.dumps({"mcpServers": {"style-mcp": {"command": "custom-user"}}})
        )
        self.install("claude-code")
        self.assertEqual(
            json.loads(path.read_text())["mcpServers"]["style-mcp"]["command"],
            "custom-user",
        )

    def test_custom_claude_config_dir_uses_its_inner_global_file(self):
        custom = self.home / "custom-claude"
        self.env["CLAUDE_CONFIG_DIR"] = str(custom)
        self.install("claude-code")
        doc = json.loads((custom / ".claude.json").read_text())
        self.assertIn("agent-enhancements", doc["mcpServers"])
        self.assertFalse(self.home.joinpath("custom-claude.json").exists())

    def test_malformed_user_config_is_untouched_and_setup_reports_failure(self):
        path = self.home / ".claude/settings.json"
        path.parent.mkdir()
        path.write_text("{INVALID USER FILE")
        rc, out, err = run(
            [
                sys.executable,
                str(UI_DIR / "scripts/native-integration.py"),
                "--agent",
                "claude-code",
            ],
            env=self.env,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(path.read_text(), "{INVALID USER FILE")


if __name__ == "__main__":
    unittest.main()
