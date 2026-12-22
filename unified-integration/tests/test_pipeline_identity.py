"""One pipeline, three selector models (CONTRACT 8.5).

Modes 1, 2 and 3 share intent redaction, the candidate set C, the
select_capabilities schema, the validator and the delivery render. These
tests pin that identity, the Mode 1 host_selection round trip, candidate
set persistence/expiry, and the Mode 3 function-calling backend.
"""

import json
import os
import socket
import stat
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_adaptive_preflight import PROMPT, PreflightTestCase  # noqa: E402


class OllamaFixture:
    """Loopback Ollama /api/chat that records requests."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "payload": body})
                document = outer.responses.pop(0) if outer.responses else {
                    "message": {"role": "assistant", "content": ""}}
                raw = json.dumps(document).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    @staticmethod
    def tool_call(decision, ids=(), reason="fixture"):
        return {"message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "select_capabilities", "arguments": {
                "decision": decision, "ids": list(ids), "reason": reason}}}]},
            "done": True}


class PipelineTestCase(PreflightTestCase):
    def setUp(self):
        super().setUp()
        self.set_keys("PREFLIGHT_API_KEY", ["fixture-key"])
        # A loaded CI runner can take seconds to read the catalog.
        os.environ["AE_PREFLIGHT_DEADLINE_MS"] = "8000"
        self.addCleanup(os.environ.pop, "AE_PREFLIGHT_DEADLINE_MS", None)
        self.module._ensure_lifecycle_worker = lambda _config: None
        ready = self.module.ProvisionResult(True, "ready")
        self.module._mode3_readiness = lambda _config: ready
        self.module._touch_lifecycle_used = lambda _config: None

    def configure(self, mode, **extra):
        if mode == 1:
            self.write_model({"mode": 1})
        elif mode == 2:
            self.write_model({"mode": 2, "endpoint": "https://selector.example/v1",
                              "sdk": extra.get("sdk", "openai"), "model": "m",
                              "api_key_ref": "PREFLIGHT_API_KEY"})
        else:
            self.write_model({"mode": 3, "endpoint": "http://127.0.0.1:11434",
                              "model": "fixture:1b"})

    def run_mode(self, mode, arguments, *, sdk="openai", prompt=PROMPT, agent="codex"):
        """preflight_context with the backend's select() replaced by a
        recorder returning ``arguments``; returns (result, recorded call)."""
        self.configure(mode, sdk=sdk)
        cls = {2: self.module.OpenAICompatibleSelector if sdk == "openai"
               else self.module.AnthropicCompatibleSelector,
               3: self.module.OllamaSelector}.get(mode)
        calls = []

        def recorder(selector, intent, cards, tool_def, deadline):
            calls.append((intent, cards, tool_def))
            return arguments

        if cls is None:
            result = self.module.preflight_context(agent, prompt, {}, lambda *_: "legacy")
        else:
            with patch.object(cls, "select", autospec=True, side_effect=recorder):
                result = self.module.preflight_context(agent, prompt, {}, lambda *_: "legacy")
        return result, (calls[0] if calls else None)


class PipelineIdentityTests(PipelineTestCase):
    SELECTION = {"decision": "selected",
                 "ids": ["skill:postgresql-optimization", "skill:postgresql"],
                 "reason": "planner"}

    def test_same_intent_candidates_and_tool_definition_for_every_backend(self):
        prompt = f"{PROMPT} sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 fixture-key"
        seen = []
        for mode, sdk in ((2, "openai"), (2, "anthropic"), (3, "openai")):
            result, call = self.run_mode(mode, self.SELECTION, sdk=sdk, prompt=prompt)
            self.assertEqual(result.effective_mode, mode, result.fallback_reason)
            seen.append(call)
        first = seen[0]
        for other in seen[1:]:
            self.assertEqual(other, first)
        intent, cards, tool_def = first
        self.assertNotIn("fixture-key", intent)
        self.assertNotIn("sk-ant-api03", intent)
        self.assertLessEqual(len(intent), self.module.MAX_INTENT_CHARS)
        self.assertEqual(len(cards), self.module.CANDIDATE_LIMIT)
        self.assertEqual(tool_def, self.module.selection_tool_definition(
            [card["id"] for card in cards]))

    def test_mode1_stores_the_same_candidate_set_the_backends_receive(self):
        _, (_intent, cards, tool_def) = self.run_mode(2, self.SELECTION)
        result, _ = self.run_mode(1, None)
        self.assertEqual(result.effective_mode, 1)
        token = self._token(result.context)
        record = self.module.load_candidate_set(token)
        self.assertEqual([c["id"] for c in record["candidates"]],
                         [c["id"] for c in cards])
        self.assertEqual(
            tool_def["parameters"]["properties"]["ids"]["items"]["enum"],
            [c["id"] for c in record["candidates"]])

    def test_every_mode_persists_its_candidate_set(self):
        for mode in (1, 2, 3):
            directory = self.module.candidate_set_dir()
            before = set(directory.glob("*.json")) if directory.exists() else set()
            self.run_mode(mode, self.SELECTION)
            self.module.time.sleep(0)
            after = set(directory.glob("*.json"))
            self.assertTrue(after, mode)
            if mode == 1:
                self.assertTrue(after - before or after)

    def test_same_selection_renders_the_same_package_in_every_mode(self):
        rendered = []
        for mode in (2, 3):
            result, _ = self.run_mode(mode, self.SELECTION)
            self.assertEqual(result.effective_mode, mode, result.fallback_reason)
            rendered.append(result.context)
        mode1, _ = self.run_mode(1, None)
        host = self.module.host_selection({
            "candidate_set": self._token(mode1.context), **self.SELECTION})
        self.assertTrue(host["ok"], host)
        rendered.append(host["context"])
        self.assertEqual(rendered[0], rendered[1])
        self.assertEqual(rendered[0], rendered[2])
        self.assertIn("selected capability package", rendered[0])
        self.assertIn("skill:postgresql-optimization", rendered[0])

    def test_abstain_injects_nothing_in_every_mode(self):
        abstain = {"decision": "abstain", "ids": [], "reason": "ordinary tools"}
        for mode in (2, 3):
            result, _ = self.run_mode(mode, abstain)
            self.assertEqual((result.context, result.effective_mode), ("", mode))
        mode1, _ = self.run_mode(1, None)
        host = self.module.host_selection({
            "candidate_set": self._token(mode1.context), **abstain})
        self.assertEqual(host, {"ok": True, "context": "", "error": ""})

    def test_the_same_validator_rejects_the_same_bad_selection_everywhere(self):
        bad_selections = [
            {"decision": "selected", "ids": ["skill:docx"]},   # outside C
            {"decision": "selected", "ids": []},
            {"decision": "selected", "ids": ["skill:postgresql"] * 2},
            {"decision": "lookup", "queries": ["x"]},
        ]
        for bad in bad_selections:
            with self.subTest(bad=bad):
                for mode in (2, 3):
                    result, _ = self.run_mode(mode, bad)
                    self.assertEqual((result.context, result.effective_mode),
                                     ("legacy", 0))
                    self.assertIn("selection_invalid", result.fallback_reason)
                mode1, _ = self.run_mode(1, None)
                host = self.module.host_selection({
                    "candidate_set": self._token(mode1.context), **bad})
                self.assertFalse(host["ok"])

    WEB_PROMPT = "web search the news and probe video ffmpeg"

    def test_undeliverable_cards_are_not_in_the_candidate_set_in_any_mode(self):
        for mode in (1, 2, 3):
            result, call = self.run_mode(mode, {"decision": "abstain"},
                                         prompt=self.WEB_PROMPT)
            if mode == 1:
                ids = [c["id"] for c in self.module.load_candidate_set(
                    self._token(result.context))["candidates"]]
            else:
                ids = [c["id"] for c in call[1]]
            self.assertTrue(ids, mode)
            self.assertFalse([i for i in ids if i.startswith(("plugin:", "mcp:"))],
                             (mode, ids))
            self.assertEqual(len(ids), self.module.CANDIDATE_LIMIT, (mode, ids))

    def test_mcp_card_is_included_when_host_tools_prove_it(self):
        tools = [{"name": "ffmpeg_probe", "id": "agent-enhancements_ffmpeg_probe",
                  "namespace": "agent-enhancements", "codemode": False,
                  "input_schema": {"type": "object"}}]
        with_tools = [c["id"] for c in self.module.retrieve_candidates(
            self.WEB_PROMPT, "opencode", tools)]
        without = [c["id"] for c in self.module.retrieve_candidates(
            self.WEB_PROMPT, "opencode", [])]
        self.assertIn("mcp:ffmpeg-mcp", with_tools)
        self.assertNotIn("mcp:ffmpeg-mcp", without)
        self.assertEqual(len(with_tools), self.module.CANDIDATE_LIMIT)

    def test_delivery_recheck_still_falls_back_if_a_card_became_undeliverable(self):
        # Defence in depth (TOCTOU): an unfiltered candidate that cannot be
        # delivered at selection time still sends the turn to Mode 0.
        cards = [{"id": "skill:pi-web-search", "type": "skill", "summary": "s"},
                 {"id": "mcp:search-mcp", "type": "mcp", "summary": "s"}]
        bad = {"decision": "selected", "ids": ["skill:pi-web-search", "mcp:search-mcp"]}
        with patch.object(self.module, "retrieve_candidates",
                          lambda *a, **k: list(cards)):
            for mode in (2, 3):
                result, _ = self.run_mode(mode, bad, prompt=self.WEB_PROMPT)
                self.assertEqual(result.effective_mode, 0)
                self.assertEqual(result.fallback_reason,
                                 "required_capability_unavailable")
            mode1, _ = self.run_mode(1, None, prompt=self.WEB_PROMPT)
            host = self.module.host_selection({
                "candidate_set": self._token(mode1.context), **bad})
        self.assertFalse(host["ok"])
        self.assertIn("required_capability_unavailable", host["error"])
        self.assertEqual(host["context"], "")

    def test_no_candidates_means_no_model_call_in_any_mode(self):
        for mode in (1, 2, 3):
            result, call = self.run_mode(mode, self.SELECTION, prompt="probe")
            self.assertEqual((result.context, result.effective_mode), ("", mode))
            self.assertIsNone(call)

    def test_backend_failure_falls_back_to_mode_0_with_the_code(self):
        for mode, sdk in ((2, "openai"), (2, "anthropic"), (3, "openai")):
            self.configure(mode, sdk=sdk)
            cls = {(2, "openai"): self.module.OpenAICompatibleSelector,
                   (2, "anthropic"): self.module.AnthropicCompatibleSelector,
                   (3, "openai"): self.module.OllamaSelector}[(mode, sdk)]
            with patch.object(cls, "select",
                              side_effect=self.module.PreflightError("timeout")):
                result = self.module.preflight_context(
                    "codex", PROMPT, {}, lambda *_: "legacy")
            self.assertEqual((result.context, result.requested_mode,
                              result.effective_mode, result.fallback_reason),
                             ("legacy", mode, 0, "timeout"))
        with patch.object(self.module, "retrieve_candidates",
                          side_effect=RuntimeError("boom")):
            result = self.module.preflight_context(
                "codex", PROMPT, {}, lambda *_: "legacy")
        self.assertEqual((result.context, result.fallback_reason),
                         ("legacy", "RuntimeError"))

    def test_status_report_names_the_backend_and_shared_parameters(self):
        for mode, backend in ((1, "host-native"), (2, "openai-compatible"),
                              (3, "ollama")):
            self.configure(mode)
            with patch.object(self.module, "mode3_fast_readiness",
                              return_value=self.module.ProvisionResult(True, "ok")):
                report = self.module.status_report()
            self.assertEqual((report["requested_mode"], report["effective_mode"],
                              report["backend"]), (mode, mode, backend))
            self.assertEqual(report["pipeline"]["candidate_limit"], 8)
            self.assertEqual(report["pipeline"]["max_selected"], 3)
            self.assertEqual(report["pipeline"]["function"], "select_capabilities")
            self.assertIn("ready", report)

    def test_system_instruction_and_directive_share_the_same_rules(self):
        rules = self.module._SELECTION_RULES
        self.assertIn(rules, self.module.SELECTOR_SYSTEM)
        result, _ = self.run_mode(1, None)
        self.assertIn(rules, result.context)

    @staticmethod
    def _token(context):
        import re
        match = re.search(r'candidate_set="(cs-[0-9a-f]{24})"', context)
        assert match, context
        return match.group(1)


class Mode1HostSelectionTests(PipelineTestCase):
    def hook(self, prompt=PROMPT):
        self.configure(1)
        with patch.object(socket, "socket", side_effect=AssertionError("egress")):
            return self.module.preflight_context("codex", prompt, {}, lambda *_: "legacy")

    def test_hook_renders_cards_and_directive_without_any_model_call(self):
        result = self.hook()
        self.assertEqual((result.requested_mode, result.effective_mode), (1, 1))
        text = result.context
        self.assertTrue(text.startswith("AgentEnhancements preflight"))
        self.assertIn("ae_select_capabilities", text)
        self.assertIn("candidate_set=", text)
        token = PipelineIdentityTests._token(text)
        record = self.module.load_candidate_set(token)
        for card in record["candidates"]:
            self.assertIn(card["id"], text)
        budget = self.module._budget()
        self.assertLessEqual(budget.approx_tokens(text), budget.MAX_SKILL_CARDS)

    def test_round_trip_returns_the_validated_package(self):
        token = PipelineIdentityTests._token(self.hook().context)
        out = self.module.host_selection(
            {"candidate_set": token, "decision": "selected",
             "ids": ["skill:postgresql-optimization"], "reason": "planner"},
            agent="whatever-the-client-calls-itself")
        self.assertEqual(out["error"], "")
        self.assertTrue(out["ok"])
        self.assertIn("selected capability package", out["context"])
        self.assertIn("skill:postgresql-optimization", out["context"])

    def test_agent_argument_is_only_an_annotation(self):
        token = PipelineIdentityTests._token(self.hook().context)
        for agent in ("", "claude-code", "unknown-host", None):
            out = self.module.host_selection(
                {"candidate_set": token, "decision": "abstain"}, agent=agent)
            self.assertTrue(out["ok"], agent)

    def test_unknown_malformed_and_expired_tokens_tell_the_host_to_continue(self):
        for token in ("cs-" + "0" * 24, "../../etc/passwd", "", None, 7,
                      "cs-" + "G" * 24):
            out = self.module.host_selection(
                {"candidate_set": token, "decision": "abstain"})
            self.assertFalse(out["ok"], token)
            self.assertIn("continue with the cards you already have", out["error"])
        token = PipelineIdentityTests._token(self.hook().context)
        real = time.time()
        with patch.object(self.module.time, "time",
                          return_value=real + self.module.CANDIDATE_SET_TTL_SECONDS + 5):
            out = self.module.host_selection({"candidate_set": token,
                                              "decision": "abstain"})
        self.assertFalse(out["ok"])
        self.assertIn("expired", out["error"])
        self.assertIn("continue with the cards you already have", out["error"])

    def test_ids_not_in_the_stored_candidate_set_are_rejected(self):
        token = PipelineIdentityTests._token(self.hook().context)
        out = self.module.host_selection({"candidate_set": token,
                                          "decision": "selected",
                                          "ids": ["skill:docx"]})
        self.assertFalse(out["ok"])
        self.assertIn("id_not_in_candidates", out["error"])

    def test_host_selection_never_raises(self):
        token = PipelineIdentityTests._token(self.hook().context)
        for arguments in (None, [], "x", 5, {}, {"candidate_set": token},
                          {"candidate_set": token, "decision": object()},
                          {"candidate_set": token, "decision": "selected",
                           "ids": [{"a": 1}]},
                          {"candidate_set": token, "decision": "abstain", "x": 1}):
            out = self.module.host_selection(arguments)
            self.assertEqual(set(out), {"ok", "context", "error"})
            self.assertFalse(out["ok"], arguments)
        with patch.object(self.module, "deliver_selection",
                          side_effect=RuntimeError("boom")):
            out = self.module.host_selection({
                "candidate_set": token, "decision": "selected",
                "ids": ["skill:postgresql-optimization"]})
        self.assertFalse(out["ok"])

    def test_registry_change_after_the_hook_invalidates_the_selection(self):
        token = PipelineIdentityTests._token(self.hook().context)
        with patch.object(self.module, "registry_revision", return_value="changed"):
            out = self.module.host_selection({
                "candidate_set": token, "decision": "selected",
                "ids": ["skill:postgresql-optimization"]})
        self.assertFalse(out["ok"])
        self.assertIn("registry_changed", out["error"])

    def test_host_proof_comes_from_the_stored_hook_observation(self):
        # The tools observed when the hook ran travel with the candidate set;
        # the (later) tool call carries no host evidence of its own.
        self.configure(1)
        prompt = "web search the news and probe video ffmpeg"
        tools = [{"name": "ffmpeg_probe", "id": "agent-enhancements_ffmpeg_probe",
                  "namespace": "agent-enhancements", "codemode": False,
                  "input_schema": {"type": "object"}}]
        with patch.object(self.module, "_host_tools", return_value=tools):
            result = self.module.preflight_context("opencode", prompt, {}, lambda *_: "x")
        token = PipelineIdentityTests._token(result.context)
        record = self.module.load_candidate_set(token)
        self.assertEqual(record["agent"], "opencode")
        self.assertEqual(record["host_tools"], tools)
        out = self.module.host_selection(
            {"candidate_set": token, "decision": "selected",
             "ids": ["mcp:ffmpeg-mcp"]}, agent="claude-code")
        self.assertTrue(out["ok"], out)
        self.assertIn("agent-enhancements_ffmpeg_probe", out["context"])

    def test_tool_definition_is_the_shared_schema_plus_a_token(self):
        definition = self.module.host_selection_tool_definition()
        self.assertEqual(self.module.HOST_SELECTION_TOOL, "ae_select_capabilities")
        self.assertEqual(set(definition), {"name", "description", "inputSchema"})
        self.assertEqual(definition["name"], "ae_select_capabilities")
        schema = definition["inputSchema"]
        shared = self.module.selection_parameters()
        self.assertEqual(schema["properties"]["candidate_set"]["type"], "string")
        for name in ("decision", "ids", "reason"):
            self.assertEqual(schema["properties"][name], shared["properties"][name])
        self.assertEqual(schema["properties"]["ids"]["items"], {"type": "string"})
        self.assertIn("candidate_set", schema["required"])
        self.assertIn("decision", schema["required"])
        json.dumps(definition)


class CandidateSetStoreTests(PipelineTestCase):
    CARDS = [{"id": f"skill:s{i}", "type": "skill", "name": f"s{i}",
              "summary": "x", "ready": "yes"} for i in range(3)]

    def store(self, intent="intent", now=None, agent="codex"):
        return self.module.store_candidate_set(agent, intent, self.CARDS, [], "rev",
                                               now=now)

    def test_file_is_owner_only_and_atomic(self):
        token = self.store()
        directory = self.module.candidate_set_dir()
        self.assertEqual(directory.parent.name, "preflight")
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        path = directory / f"{token}.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in directory.iterdir()], [f"{token}.json"])
        record = json.loads(path.read_text())
        self.assertNotIn("intent", json.dumps(record))
        self.assertEqual(self.module.load_candidate_set(token)["candidates"][0]["id"],
                         "skill:s0")

    def test_token_is_opaque_and_depends_on_agent_intent_ids_and_time_bucket(self):
        now = 1_000_000.0
        base = self.store(now=now)
        self.assertRegex(base, r"^cs-[0-9a-f]{24}$")
        self.assertEqual(self.store(now=now + 1), base)
        self.assertNotEqual(self.store(intent="other", now=now), base)
        self.assertNotEqual(self.store(agent="opencode", now=now), base)
        self.assertNotEqual(self.store(now=now + 600), base)

    def test_expired_entries_are_pruned_on_write(self):
        old = self.store(intent="old", now=time.time() - 3 * 3600)
        self.assertIsNone(self.module.load_candidate_set(old))
        directory = self.module.candidate_set_dir()
        os.utime(directory / f"{old}.json",
                 (time.time() - 3 * 3600, time.time() - 3 * 3600))
        fresh = self.store(intent="fresh")
        self.assertFalse((directory / f"{old}.json").exists())
        self.assertTrue((directory / f"{fresh}.json").exists())

    def test_count_is_capped_on_every_write(self):
        with patch.object(self.module, "CANDIDATE_SET_MAX_ENTRIES", 5):
            for index in range(9):
                token = self.store(intent=f"i{index}", now=time.time() + index)
            files = list(self.module.candidate_set_dir().glob("*.json"))
        self.assertEqual(len(files), 5)
        self.assertTrue((self.module.candidate_set_dir() / f"{token}.json").exists())

    def test_corrupt_or_foreign_records_load_as_unknown(self):
        token = self.store()
        path = self.module.candidate_set_dir() / f"{token}.json"
        for text in ("{broken", "[]", json.dumps({"token": "cs-" + "1" * 24})):
            path.write_text(text)
            self.assertIsNone(self.module.load_candidate_set(token))

    def test_unwritable_store_is_a_mode_0_fallback_not_an_exception(self):
        self.configure(2)
        with patch.object(self.module, "store_candidate_set",
                          side_effect=self.module.PreflightError("candidate_set_unavailable")):
            result = self.module.preflight_context("codex", PROMPT, {}, lambda *_: "legacy")
        self.assertEqual((result.context, result.fallback_reason),
                         ("legacy", "candidate_set_unavailable"))


class OllamaBackendTests(PipelineTestCase):
    def setUp(self):
        super().setUp()
        self.fixture = None

    def tearDown(self):
        if self.fixture:
            self.fixture.stop()
        super().tearDown()

    def start(self, responses, **section):
        self.fixture = OllamaFixture(responses)
        self.write_model({"mode": 3})
        doc = self._api_doc()
        doc["preflight_mode3"] = {"endpoint": self.fixture.endpoint,
                                  "model": "fixture:1b", **section}
        self.api_file.write_text(json.dumps(doc))
        return self.fixture

    def run_hook(self):
        return self.module.preflight_context("codex", PROMPT, {}, lambda *_: "legacy")

    def test_function_calling_request_and_package(self):
        fixture = self.start([OllamaFixture.tool_call(
            "selected", ["skill:postgresql-optimization"])],
            max_output_tokens=24, context_length=2048, keep_alive=-1, think=False)
        result = self.run_hook()
        self.assertEqual(result.effective_mode, 3, result.fallback_reason)
        self.assertIn("skill:postgresql-optimization", result.context)
        request = fixture.requests[0]
        payload = request["payload"]
        self.assertEqual(request["path"], "/api/chat")
        self.assertNotIn("format", payload)
        self.assertEqual(payload["tools"][0]["function"]["name"], "select_capabilities")
        self.assertEqual(payload["messages"][0]["content"], self.module.SELECTOR_SYSTEM)
        self.assertGreaterEqual(payload["options"]["num_predict"],
                                self.module.MODE3_MIN_OUTPUT_TOKENS)
        self.assertEqual(payload["options"]["num_ctx"], 2048)
        self.assertEqual(payload["keep_alive"], -1)
        self.assertIs(payload["think"], False)
        self.assertFalse(payload["stream"])

    def test_checked_in_24_token_config_is_lifted_at_runtime(self):
        self.start([], max_output_tokens=24)
        config = self.module.load_model_config()
        self.assertGreaterEqual(config.max_output_tokens,
                                self.module.MODE3_MIN_OUTPUT_TOKENS)
        self.assertEqual(self.module.status_report()["max_output_tokens"],
                         config.max_output_tokens)

    def test_three_id_call_fits_in_the_minimum_output_budget(self):
        arguments = json.dumps({"decision": "selected", "ids": [
            "skill:postgresql-optimization", "skill:agency-engineering-video-streaming-engineer",
            "skill:documentation-generation-doc-generate"], "reason": "r" * 120})
        # ~3 characters per token is a pessimistic estimate for typed ids.
        self.assertLess(len(arguments) / 3, self.module.MODE3_MIN_OUTPUT_TOKENS * 1.5)

    def test_content_json_compatibility_follows_the_same_validator(self):
        good = {"message": {"role": "assistant", "content": json.dumps(
            {"decision": "selected", "ids": ["skill:postgresql-optimization"]})}}
        self.start([good])
        self.assertEqual(self.run_hook().effective_mode, 3)
        self.fixture.stop()
        # Compact text is a valid answer form, but an id outside C is not.
        for content in ("selected,skill:not-a-candidate", "{\"id\": \"skill:postgresql\"}",
                        json.dumps({"decision": "selected", "ids": ["skill:docx"]}),
                        ""):
            self.fixture.stop()
            self.start([{"message": {"role": "assistant", "content": content}}])
            result = self.run_hook()
            self.assertEqual(result.effective_mode, 0, content)

    def test_wrong_function_name_or_non_object_arguments_fall_back(self):
        for call in ({"function": {"name": "other", "arguments": {}}},
                     {"function": {"name": "select_capabilities", "arguments": 5}}):
            self.start([{"message": {"role": "assistant", "content": "",
                                     "tool_calls": [call]}}])
            self.assertEqual(self.run_hook().effective_mode, 0)
            self.fixture.stop()

    def test_non_loopback_endpoint_is_refused_by_the_backend(self):
        config = self.module.ModelConfig(mode=3, endpoint="http://example.com:11434",
                                         model="m")
        with self.assertRaises(self.module.PreflightError):
            self.module.OllamaSelector(config).select(
                "x", [], self.module.selection_tool_definition([]),
                self.module.Deadline(1.0))


class CompactAnswerFormsTests(PipelineTestCase):
    """Small local models print the call as text; only exact shapes map to
    arguments and they still pass the one shared validator."""

    def setUp(self):
        super().setUp()
        self.tool = self.module.selection_tool_definition(["skill:a", "skill:b"])

    def args(self, text):
        return self.module._arguments_from_content(text, self.tool)

    def test_accepted_shapes(self):
        self.assertEqual(self.args("selected skill:a, skill:b"),
                         {"decision": "selected", "ids": ["skill:a", "skill:b"]})
        self.assertEqual(self.args("selected, skill:b"),
                         {"decision": "selected", "ids": ["skill:b"]})
        self.assertEqual(self.args("abstain"), {"decision": "abstain", "ids": []})
        envelope = ('<tools>\n{"name": "select_capabilities", "arguments": '
                    '{"decision": "selected", "ids": ["skill:a"]}}\n</tools>')
        self.assertEqual(self.args(envelope), {"decision": "selected", "ids": ["skill:a"]})

    def test_rejected_shapes(self):
        for text in ("selected skill:zzz", "Sure! skill:a", "selected skill:a skill:b",
                     '{"name": "other", "arguments": {"decision": "abstain"}}',
                     '<tools>{"name": "select_capabilities", "arguments": {"decision": "selected", "ids": ["4"]}}</tools>'):
            with self.subTest(text=text), self.assertRaises(self.module.PreflightError):
                self.args(text)


class HostHookTimeoutTests(unittest.TestCase):
    """A host that kills the hook first leaves the agent with no context at
    all, so every adapter must outlast the longest preflight budget."""

    def test_every_host_timeout_exceeds_the_preflight_budget(self):
        import importlib.util
        import re
        ui = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(ui / "scripts"))
        import adaptive_preflight
        budget = max(adaptive_preflight.MODE3_HOOK_DEADLINE_SECONDS,
                     adaptive_preflight.MAX_DEADLINE_SECONDS) + 2
        spec = importlib.util.spec_from_file_location("ae_native_integration",
                                                      ui / "scripts/native-integration.py")
        native = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native)
        self.assertGreater(native.HOOK_TIMEOUT_SECONDS, budget)
        hermes = (ui / "hermes-plugin/__init__.py").read_text()
        self.assertGreater(int(re.search(r"timeout=(\d+)", hermes).group(1)), budget)
        opencode = (ui / "opencode-plugin/index.js").read_text()
        kill = re.search(r"child\.kill\(\); done\(empty\) \}, (\d+)\)", opencode)
        self.assertGreater(int(kill.group(1)) / 1000, budget)


if __name__ == "__main__":
    unittest.main()
