"""Regression tests for the registry-area audit (registry-1 .. registry-8).

Hermetic: temp HOME and directories, no network.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import UI_DIR, run  # noqa: E402

SCRIPTS = UI_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS))
import registry  # noqa: E402
import project_paths  # noqa: E402

LINKER = SCRIPTS / "link-skills.sh"


def _load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _skill(name, description="debugging failing builds"):
    return {"type": "skill", "name": name, "id": f"skill:{name}",
            "description": description, "category": "general", "tags": []}


class QueryBoundTests(unittest.TestCase):
    """registry-1: long prompts must not stall ranking."""

    def test_bounded_query_caps_chars_and_tokens(self):
        text, tokens = registry._bounded_query(" ".join(f"tok{i}x" for i in range(20000)))
        self.assertLessEqual(len(text), registry.MAX_QUERY_CHARS)
        self.assertLessEqual(len(tokens), registry.MAX_QUERY_TOKENS)

    def test_bounded_query_dedupes_in_order(self):
        _, tokens = registry._bounded_query("zeta alpha zeta beta alpha")
        self.assertEqual(tokens, ["zeta", "alpha", "beta"])

    def test_rank_entries_is_fast_on_huge_query(self):
        entries = [_skill(f"skill-{i}", f"handles topic{i} workflow") for i in range(1500)]
        query = "debugging " + " ".join(f"ident{i}h" for i in range(30000))
        start = time.monotonic()
        registry.rank_entries(entries, query)
        self.assertLess(time.monotonic() - start, 3.0)

    def test_normal_query_still_ranks(self):
        entries = [_skill("systematic-debugging", "debugging any failing build or bug"),
                   _skill("cooking", "recipes for dinner")]
        ranked = registry.rank_entries(entries, "my build fails, need debugging")
        self.assertTrue(ranked)
        self.assertEqual(ranked[0][1]["name"], "systematic-debugging")


class SkillReadinessHomeTests(unittest.TestCase):
    """registry-2: no resolvable home must not crash readiness."""

    def test_no_home_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "SKILL.md"
            skill.write_text("---\nname: x\n---\n")
            entry = {"name": "x", "path": str(skill), "natively_linked_by_default": True}
            env = {k: v for k, v in os.environ.items()
                   if k not in ("AGENT_SKILLS_NATIVE_TARGETS",)}
            env["AGENT_SKILLS_DIR"] = tmp
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(Path, "home", side_effect=RuntimeError("no home")):
                result = registry._skill_readiness(entry)
            self.assertEqual(result["ready"], "yes")
            self.assertEqual(result["how"], "on-demand read of SKILL.md")

    def test_env_targets_win_without_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            skill = tmp_path / "src" / "x" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\nname: x\n---\n")
            native = tmp_path / "native"
            native.mkdir()
            (native / "x").symlink_to(skill.parent)
            entry = {"name": "x", "path": str(skill), "natively_linked_by_default": True}
            env = {"AGENT_SKILLS_DIR": str(tmp_path), "AGENT_SKILLS_NATIVE_TARGETS": str(native)}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(Path, "home", side_effect=RuntimeError("no home")):
                result = registry._skill_readiness(entry)
            self.assertEqual(result["how"], "natively linked")


class ProjectPathsTests(unittest.TestCase):
    """registry-3: empty/relative env paths must not resolve to the cwd."""

    def _env(self, **extra):
        env = {"AGENT_ENHANCEMENTS_STATE_DIR": str(Path(tempfile.gettempdir()) / "ae-state-x")}
        env.update(extra)
        return env

    def test_empty_values_count_as_unset(self):
        env = self._env(AGENT_MEMORY_ROOT="", TASK_OBSERVER_WORKSPACE="",
                        AGENT_ENHANCEMENTS_API_FILE="")
        with mock.patch.dict(os.environ, env):
            self.assertEqual(project_paths.memory_root(),
                             project_paths.state_root() / "memory")
            self.assertTrue(project_paths._env_path(
                "AGENT_ENHANCEMENTS_API_FILE", project_paths.ROOT / "ui.api.json").is_absolute())

    def test_relative_values_are_refused(self):
        # TASK_OBSERVER_WORKSPACE stays relative-tolerant: the observer itself
        # rejects it and the runtime degrades instead of skipping the hook.
        for name in ("AGENT_MEMORY_ROOT", "AGENT_ENHANCEMENTS_API_FILE"):
            with self.subTest(name=name), mock.patch.dict(os.environ, self._env(**{name: "relmem"})):
                with self.assertRaisesRegex(ValueError, "must be absolute"):
                    if name == "AGENT_MEMORY_ROOT":
                        project_paths.memory_root()
                    else:
                        project_paths._env_path(name, "/x")

    def test_shell_export_never_dot(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_ENHANCEMENTS_STATE_DIR=str(Path(tmp) / "state"),
                       AGENT_MEMORY_ROOT="", TASK_OBSERVER_WORKSPACE="",
                       AGENT_ENHANCEMENTS_API_FILE="")
            proc = subprocess.run([sys.executable, str(SCRIPTS / "project_paths.py"), "shell"],
                                  env=env, capture_output=True, text=True, cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for line in proc.stdout.splitlines():
                self.assertNotRegex(line, r"=\.?$", line)
            self.assertIn(str(Path(tmp) / "state" / "memory"), proc.stdout)


class LinkSkillsAuditTests(unittest.TestCase):
    """registry-4 and registry-7."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.skills = self.root / "registry"
        self.skills.mkdir()
        self.target = self.root / "target"
        self.target.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _registry(self, names, source="Superpowers"):
        entries = []
        for name in names:
            d = self.skills / "by-category" / "general" / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
            entries.append({"name": name, "category": "general", "source": source})
        (self.skills / "all-skills.json").write_text(json.dumps({"skills": entries}))

    def _link(self, *args):
        env = {"HOME": str(self.home), "AGENT_SKILLS_DIR": str(self.skills),
               "AGENT_SKILLS_NATIVE_TARGETS": str(self.target)}
        return run(["bash", str(LINKER), *args], env=env)

    def _owned_links(self, count):
        for i in range(count):
            d = self.skills / "by-category" / "general" / f"bulk{i}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text("x")
            (self.target / f"bulk{i}").symlink_to(d)

    def test_migrate_without_index_keeps_links(self):
        self._owned_links(55)
        self.assertFalse((self.skills / "all-skills.json").exists())
        code, out, err = self._link("--migrate", "--quiet")
        self.assertEqual(code, 0, err)
        self.assertEqual(len([p for p in self.target.iterdir() if p.is_symlink()]), 55)
        self.assertNotIn("default set kept", out + err)

    def test_migrate_with_corrupt_index_keeps_links(self):
        self._owned_links(55)
        (self.skills / "all-skills.json").write_text("{not json")
        code, _, err = self._link("--migrate", "--quiet")
        self.assertEqual(code, 0, err)
        self.assertEqual(len([p for p in self.target.iterdir() if p.is_symlink()]), 55)

    def test_migrate_with_index_still_keeps_default_only(self):
        self._registry(["keepme"])
        self._owned_links(55)
        (self.target / "keepme").symlink_to(self.skills / "by-category" / "general" / "keepme")
        code, _, err = self._link("--migrate", "--quiet")
        self.assertEqual(code, 0, err)
        names = sorted(p.name for p in self.target.iterdir())
        self.assertEqual(names, ["keepme"])

    def test_unlink_removes_owned_links_missing_from_index(self):
        self._registry(["current"])
        ghost = self.skills / "by-category" / "general" / "renamed-away"
        (self.target / "renamed-away").symlink_to(ghost)  # dangling, not in index
        (self.target / "current").symlink_to(self.skills / "by-category" / "general" / "current")
        foreign = self.root / "foreign"
        foreign.mkdir()
        (self.target / "foreign-link").symlink_to(foreign)
        (self.target / "user-dir").mkdir()
        code, _, err = self._link("--unlink", "--quiet")
        self.assertEqual(code, 0, err)
        names = sorted(p.name for p in self.target.iterdir())
        self.assertEqual(names, ["foreign-link", "user-dir"])


class CliParsingTests(unittest.TestCase):
    """registry-5 and registry-6."""

    def _main(self, *argv):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = registry.main(["registry.py", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_limit_equals_form(self):
        code, out, err = self._main("search", "debug", "--limit=2", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)["cards"]), 2)

    def test_dash_dash_query_is_not_dropped(self):
        code, _, err = self._main("search", "--dry-run flags")
        self.assertNotEqual(code, 2, err)
        code, _, err = self._main("search", "--", "--dry-run")
        self.assertNotEqual(code, 2, err)

    def test_empty_query_still_usage_error(self):
        code, _, err = self._main("search", "--limit", "3")
        self.assertEqual(code, 2)
        self.assertIn("usage", err)

    def test_bad_limit_still_rejected(self):
        code, _, err = self._main("search", "debug", "--limit=0")
        self.assertEqual(code, 2)

    def test_usage_quotes_path_with_spaces(self):
        spaced = Path("/tmp/Jane Doe/AgentEnhancements/unified-integration")
        with mock.patch.object(registry, "UNIFIED_DIR", spaced):
            usages = [e["usage"] for e in registry.load_capability_entries()]
        self.assertTrue(usages)
        import shlex
        for usage in usages:
            if str(spaced) in usage or "Jane" in usage:
                self.assertIn(shlex.quote(str(spaced)), usage)
                self.assertNotIn(f" {spaced}/", usage)


class AtomicWriteTests(unittest.TestCase):
    """registry-8."""

    def test_registry_atomic_write_replaces_without_truncating(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "agent-registry.json"
            target.write_text("old")
            observed = []
            real_replace = os.replace

            def spy(src, dst):
                observed.append(Path(dst).read_text())  # target intact until replace
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=spy):
                registry._atomic_write_text(target, "new")
            self.assertEqual(observed, ["old"])
            self.assertEqual(target.read_text(), "new")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["agent-registry.json"])

    def test_library_map_atomic_write_cleans_temp_on_failure(self):
        module = _load_script("ae_build_library_map", "build-library-map.py")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "library-map.json"
            target.write_text("old")
            with mock.patch("os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    module._atomic_write_text(target, "new")
            self.assertEqual(target.read_text(), "old")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["library-map.json"])

    def test_build_writes_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "r.json"
            self.assertEqual(registry.cmd_build(str(out), quiet=True), 0)
            self.assertIn("entries", json.loads(out.read_text()))


class HeadroomBinResolutionTests(unittest.TestCase):
    """Second audit pass: HEADROOM_BIN bare name vs cwd and PATH."""

    def test_bare_name_never_resolves_in_cwd(self):
        compress = _load_script("compress_audit", "compress.py")
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "headroom"
            fake.write_text("#!/bin/sh\nexit 0\n")
            fake.chmod(0o755)
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(compress, "HEADROOM_BIN", "headroom"), \
                     mock.patch.object(compress, "FALLBACK_BIN", ""), \
                     mock.patch.object(compress.shutil, "which", return_value=None):
                    self.assertIsNone(compress.get_headroom_bin())
            finally:
                os.chdir(cwd)

    def test_bare_name_uses_path_and_absolute_still_works(self):
        compress = _load_script("compress_audit2", "compress.py")
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "hr"
            fake.write_text("#!/bin/sh\n")
            fake.chmod(0o755)
            with mock.patch.object(compress, "FALLBACK_BIN", ""):
                with mock.patch.object(compress, "HEADROOM_BIN", "hr"), \
                     mock.patch.dict(os.environ, {"PATH": tmp}):
                    self.assertEqual(compress.get_headroom_bin(), str(fake.resolve()))
                with mock.patch.object(compress, "HEADROOM_BIN", str(fake)):
                    self.assertEqual(compress.get_headroom_bin(), str(fake.resolve()))


class ValidateBareHeadroomTests(unittest.TestCase):
    """HEADROOM_BIN as a bare command name on PATH is an allowed override."""

    def test_bare_name_is_allowed_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            exe = bindir / "hr-audit"
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
            env = dict(os.environ, HEADROOM_BIN="hr-audit",
                       PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                       AGENT_ENHANCEMENTS_STATE_DIR=str(project_paths.ROOT / ".agentenhancements"),
                       AGENT_ENHANCEMENTS_API_FILE="", AGENT_MEMORY_ROOT="",
                       TASK_OBSERVER_WORKSPACE="")
            proc = subprocess.run([sys.executable, str(SCRIPTS / "project_paths.py"), "validate"],
                                  env=env, capture_output=True, text=True, cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("HEADROOM_BIN points outside checkout", proc.stderr)


class LinkSkillsPathTests(LinkSkillsAuditTests):
    """Relative AGENT_SKILLS_DIR, unset HOME and previous-checkout links."""

    def test_relative_skills_dir_links_resolve(self):
        self._registry(["rel-skill"])
        env = {"HOME": str(self.home), "AGENT_SKILLS_DIR": "registry/",
               "AGENT_SKILLS_NATIVE_TARGETS": str(self.target)}
        code, _, err = run(["bash", str(LINKER), "--set", "Superpowers", "--quiet"],
                           env=env, cwd=self.root)
        self.assertEqual(code, 0, err)
        link = self.target / "rel-skill"
        self.assertTrue(link.is_symlink())
        self.assertTrue(os.path.isabs(os.readlink(link)))
        self.assertTrue(link.exists())

    def test_missing_relative_skills_dir_is_an_error(self):
        env = {"HOME": str(self.home), "AGENT_SKILLS_DIR": "nope",
               "AGENT_SKILLS_NATIVE_TARGETS": str(self.target)}
        code, _, err = run(["bash", str(LINKER), "--status"], env=env, cwd=self.root)
        self.assertEqual(code, 1)
        self.assertIn("AGENT_SKILLS_DIR not found", err)

    def test_unset_home_without_override_is_a_clear_error(self):
        env = dict(os.environ, AGENT_SKILLS_DIR=str(self.skills))
        env.pop("HOME", None)
        env.pop("AGENT_SKILLS_NATIVE_TARGETS", None)
        proc = subprocess.run(["bash", str(LINKER), "--status"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("HOME is not set", proc.stderr)
        self.assertNotIn("unbound variable", proc.stderr)

    def test_unset_home_with_override_works(self):
        env = dict(os.environ, AGENT_SKILLS_DIR=str(self.skills),
                   AGENT_SKILLS_NATIVE_TARGETS=str(self.target))
        env.pop("HOME", None)
        proc = subprocess.run(["bash", str(LINKER), "--status"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def _old_link(self, name="task-observer"):
        old = self.root / "old" / "unified-integration" / "skills" / "by-category" / "general" / name
        (self.target / name).symlink_to(old)  # dangling: old checkout is gone

    def test_previous_checkout_dangling_link_is_recognized(self):
        self._registry(["other"])
        self._old_link()
        code, out, _ = self._link("--status")
        self.assertEqual(code, 0)
        self.assertIn("managed by AgentEnhancements: 1", out)
        code, _, err = self._link("--unlink", "task-observer", "--quiet")
        self.assertEqual(code, 0, err)
        self.assertNotIn("not owned", err)
        self.assertFalse((self.target / "task-observer").is_symlink())

    def test_previous_checkout_dangling_link_is_audited_and_swept(self):
        self._registry(["other"])
        self._old_link()
        code, _, err = self._link("--audit")
        self.assertIn("stale link", err)
        code, _, err = self._link("--unlink", "--quiet")
        self.assertEqual(code, 0, err)
        self.assertFalse((self.target / "task-observer").is_symlink())

    def test_previous_checkout_live_link_is_left_alone(self):
        self._registry(["other"])
        live = self.root / "old2" / "unified-integration" / "skills" / "by-category" / "general" / "keepme"
        live.mkdir(parents=True)
        (self.target / "keepme").symlink_to(live)
        self._link("--unlink", "keepme", "--quiet")
        self.assertTrue((self.target / "keepme").is_symlink())


class RegistryLoaderRobustnessTests(unittest.TestCase):
    """Damaged index/catalog files must not crash discovery."""

    def _entries(self, index_text, catalog_text=None, raw=False):
        with tempfile.TemporaryDirectory() as tmp:
            idx = Path(tmp) / "all-skills.json"
            cat = Path(tmp) / "catalog.json"
            (idx.write_bytes if raw else idx.write_text)(index_text)
            if catalog_text is not None:
                (cat.write_bytes if raw else cat.write_text)(catalog_text)
            with mock.patch.object(registry, "SKILLS_INDEX", idx), \
                 mock.patch.object(registry, "CATALOG_JSON", cat):
                return registry.load_skill_entries(), registry.load_plugin_entries("claude-code")

    def test_non_dict_top_level_and_null_fields(self):
        for text in ("[]", "null", '{"skills": null}', '{"skills": [1, "x", null]}'):
            with self.subTest(text=text):
                skills, plugins = self._entries(text, text)
                self.assertEqual((skills, plugins), ([], []))

    def test_invalid_utf8_is_default(self):
        skills, plugins = self._entries(b"\xff\xfe{", b"\xff", raw=True)
        self.assertEqual((skills, plugins), ([], []))

    def test_null_tags_and_keywords_and_bare_source_url(self):
        skills, plugins = self._entries(
            json.dumps({"skills": [{"name": "s", "tags": None}, "junk"]}),
            json.dumps({"skills": [{"name": "p", "trigger_keywords": None,
                                    "source_url": "nourl", "host_eligibility": None}]}))
        self.assertEqual([s["name"] for s in skills], ["s"])
        self.assertEqual(skills[0]["tags"], [])
        self.assertEqual(plugins[0]["provenance"]["vendor"], "unknown")
        self.assertEqual(plugins[0]["trigger_keywords"], [])

    def test_vendor_from_url_unchanged(self):
        _, plugins = self._entries("{}", json.dumps({"skills": [
            {"name": "p", "source_url": "https://github.com/acme/repo"}]}))
        self.assertEqual(plugins[0]["provenance"]["vendor"], "acme")


class UndecodableArgvTests(unittest.TestCase):
    """A query with invalid UTF-8 bytes must not crash --json output."""

    def test_search_and_map_json_survive_bad_bytes(self):
        for cmd in ("search", "map"):
            with self.subTest(cmd=cmd):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPTS / "registry.py"), cmd, "--json",
                     os.fsdecode(b"\xff docx")],
                    capture_output=True, env=dict(os.environ, LC_ALL="C.UTF-8"))
                self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
                json.loads(proc.stdout.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
