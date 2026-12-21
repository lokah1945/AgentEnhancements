"""Regressions for the tooling audit: test hermeticity, cadence.sh exit
handling, catalog generator drift, UTF-8 generators and CI workflow guards."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

import helpers

REPO_DIR = helpers.REPO_DIR
CADENCE = REPO_DIR / "scripts/cadence.sh"
WORKFLOWS = REPO_DIR / ".github/workflows"


class HostEnvironmentIsolation(unittest.TestCase):
    """tooling-1: inherited host-agent variables must not reach the tests."""

    def test_isolate_removes_host_state_variables(self):
        env = {name: "/somewhere" for name in helpers.HOST_STATE_ENV_VARS}
        env["KEEP_ME"] = "1"
        removed = helpers.isolate_host_environment(env)
        self.assertEqual(sorted(removed), sorted(helpers.HOST_STATE_ENV_VARS))
        self.assertEqual(env, {"KEEP_ME": "1"})

    def test_expected_variables_are_covered(self):
        for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "HERMES_HOME",
                     "TASK_OBSERVER_WORKSPACE", "AGENT_MEMORY_ROOT"):
            self.assertIn(name, helpers.HOST_STATE_ENV_VARS)

    def test_importing_helpers_scrubs_the_process_environment(self):
        env = dict(os.environ)
        for name in helpers.HOST_STATE_ENV_VARS:
            env[name] = "/should/not/survive"
        code = ("import os, helpers;"
                "print(','.join(n for n in helpers.HOST_STATE_ENV_VARS if n in os.environ))")
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(Path(helpers.__file__).parent),
            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "")


class CadenceAllContinuesTests(unittest.TestCase):
    """tooling-3: `all` must still run the registry audit; help exits 0."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        shutil.copy2(CADENCE, scripts / "cadence.sh")
        ui_scripts = self.root / "unified-integration/scripts"
        ui_scripts.mkdir(parents=True)
        (ui_scripts / "task-observer.py").write_text(
            "import os\nfrom pathlib import Path\n"
            "def workspace_root():\n    return Path(os.environ['FAKE_WORKSPACE'])\n",
            encoding="utf-8")
        for name in ("registry.py", "build-library-map.py", "catalog-validate.py", "doctor.py"):
            (ui_scripts / name).write_text("print('stub %s')\n" % name, encoding="utf-8")
        env = {k: v for k, v in os.environ.items()
               if k not in helpers.HOST_STATE_ENV_VARS}
        env["HOME"] = str(self.root / "home")
        env["FAKE_WORKSPACE"] = str(self.root / "missing-workspace")
        self.env = env

    def _run(self, *args):
        return subprocess.run(
            ["bash", str(self.root / "scripts/cadence.sh"), *args],
            capture_output=True, text=True, env=self.env, timeout=60)

    def test_all_runs_registry_audit_without_observer_workspace(self):
        result = self._run("all")
        self.assertIn("Running monthly registry audit", result.stdout)
        self.assertIn("not found", result.stderr)
        self.assertEqual(result.returncode, 1, "the missing workspace is still reported")

    def test_all_stage_failure_is_not_masked(self):
        workspace = self.root / "ws"
        workspace.mkdir()
        self.env["FAKE_WORKSPACE"] = str(workspace)
        (self.root / "unified-integration/scripts/registry.py").write_text(
            "import sys\nsys.exit(3)\n", encoding="utf-8")
        result = self._run("all")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Registry audit complete", result.stdout)

    def test_explicit_help_exits_zero_and_unknown_exits_nonzero(self):
        for flag in ("help", "--help", "-h"):
            result = self._run(flag)
            self.assertEqual(result.returncode, 0, flag)
            self.assertIn("Usage:", result.stdout)
        self.assertEqual(self._run("bogus").returncode, 1)
        self.assertEqual(self._run().returncode, 1)


class CatalogGeneratorsStayInSync(unittest.TestCase):
    """tooling-2: re-running the generators must not desync the catalog."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.checkout = Path(cls._tmp.name)
        shutil.copytree(REPO_DIR / "plugin-catalog", cls.checkout / "plugin-catalog")
        (cls.checkout / "scripts").mkdir()
        for rel in ("update_catalog.py", "update_mcp_servers.py",
                    "scripts/gen_agency_catalog.py"):
            shutil.copy2(REPO_DIR / rel, cls.checkout / rel)
        # Generators only read the vendored personas; link instead of copying.
        (cls.checkout / "agency-agents").symlink_to(REPO_DIR / "agency-agents")
        # update_mcp_servers.py resolves manifest paths relative to the root.
        for entry in json.loads(
                (REPO_DIR / "plugin-catalog/catalog.json").read_text(encoding="utf-8"))["skills"]:
            src = REPO_DIR / entry["manifest_path"]
            dst = cls.checkout / entry["manifest_path"]
            if src.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _snapshot(self):
        catalog = json.loads(
            (self.checkout / "plugin-catalog/catalog.json").read_text(encoding="utf-8"))
        out = {}
        for entry in catalog["skills"]:
            manifest = json.loads(
                (self.checkout / entry["manifest_path"]).read_text(encoding="utf-8"))
            out[entry["id"]] = (entry.get("mcp_servers"),
                                manifest.get("mcp_servers_suggested"))
        return out

    def _run(self, rel):
        result = subprocess.run([sys.executable, str(self.checkout / rel)],
                                cwd=str(self.checkout), capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_generators_leave_mcp_lists_valid_and_in_sync(self):
        known = {s["id"] for s in json.loads(
            (self.checkout / "plugin-catalog/mcp-servers.json").read_text(
                encoding="utf-8"))["servers"]}
        before = self._snapshot()
        self._run("scripts/gen_agency_catalog.py")
        self._run("update_mcp_servers.py")
        self._run("update_catalog.py")
        after = self._snapshot()
        self.assertEqual(after, before, "generators must not change committed MCP lists")
        for plugin_id, (catalog_servers, manifest_servers) in after.items():
            self.assertEqual(set(catalog_servers), set(manifest_servers), plugin_id)
            self.assertLessEqual(set(manifest_servers), known, plugin_id)

    def test_no_generator_mentions_removed_brave_server(self):
        for rel in ("update_catalog.py", "update_mcp_servers.py",
                    "scripts/gen_agency_catalog.py"):
            self.assertNotIn("brave-search-mcp",
                             (REPO_DIR / rel).read_text(encoding="utf-8"), rel)

    def test_update_scripts_write_trailing_newline(self):
        self._run("update_mcp_servers.py")
        self._run("update_catalog.py")
        self.assertTrue(
            (self.checkout / "plugin-catalog/catalog.json").read_bytes().endswith(b"\n"))
        self.assertTrue(
            (self.checkout / "plugin-catalog/research/rea.json").read_bytes().endswith(b"\n"))


class GeneratorsAreUtf8Explicit(unittest.TestCase):
    """tooling-5: generated files must not depend on the locale encoding."""

    def test_no_locale_dependent_text_io(self):
        import re
        pattern = re.compile(r"\.(read_text|write_text)\(")
        for name in ("generate_skills_index.py", "generate_capability_counts.py",
                     "gen_agency_catalog.py", "convert_agency_agents.py"):
            text = (REPO_DIR / "scripts" / name).read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                depth, i = 1, match.end()
                while depth and i < len(text):
                    depth += {"(": 1, ")": -1}.get(text[i], 0)
                    i += 1
                call = text[match.start():i]
                self.assertIn("encoding=", call, f"{name}: {call[:60]!r}")

    def test_skills_index_survives_ascii_locale(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            (checkout / "scripts").mkdir()
            shutil.copy2(REPO_DIR / "scripts/generate_skills_index.py",
                         checkout / "scripts/generate_skills_index.py")
            shutil.copytree(REPO_DIR / "plugin-catalog", checkout / "plugin-catalog")
            for category in ("code", "research", "tokens-optimization", "design",
                             "multimedia-writing", "agency"):
                (checkout / "skills" / category).mkdir(parents=True)
            env = dict(os.environ, LC_ALL="C", LANG="C", PYTHONUTF8="0",
                       PYTHONCOERCECLOCALE="0")
            env.pop("PYTHONIOENCODING", None)
            result = subprocess.run(
                [sys.executable, str(checkout / "scripts/generate_skills_index.py")],
                cwd=str(checkout), capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = checkout / "skills/manifest.json"
            self.assertGreater(manifest.stat().st_size, 0)
            json.loads(manifest.read_text(encoding="utf-8"))


class WorkflowGuards(unittest.TestCase):
    """tooling-4 / tooling-6."""

    def test_live_description_check_is_default_branch_only(self):
        workflow = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
        step = next(s for s in workflow["jobs"]["static-checks"]["steps"]
                    if s.get("name") == "Verify public repository description")
        condition = step.get("if", "")
        self.assertIn("default_branch", condition)
        self.assertIn("push", condition)
        # The checkout-vs-generator comparison stays unconditional.
        counts = next(s for s in workflow["jobs"]["static-checks"]["steps"]
                      if "generate_capability_counts.py --check" in s.get("run", ""))
        self.assertNotIn("if", counts)

    def test_registry_artifacts_upload_after_drift_failure(self):
        workflow = yaml.safe_load(
            (WORKFLOWS / "registry-regeneration.yml").read_text(encoding="utf-8"))
        steps = next(iter(workflow["jobs"].values()))["steps"]
        names = [s.get("name") for s in steps]
        upload = steps[names.index("Upload registry artifacts")]
        self.assertGreater(names.index("Upload registry artifacts"),
                           names.index("Check for drift"))
        self.assertIn("cancelled()", str(upload.get("if", "")))


if __name__ == "__main__":
    unittest.main()
