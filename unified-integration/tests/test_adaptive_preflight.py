"""Adaptive preflight regression tests.

Mode 0 is the baseline cards loader; Modes 1, 2 and 3 run one identical
pipeline and differ only in which model makes the select_capabilities call.

- ui.api.json preflight contract: strict mode typing, per-mode field
  validation, duplicate-field rejection, reload-per-prompt, diagnosis.
- Mode 0 parity: missing file, explicit 0 and every failure path render
  the legacy discovery cards byte-identically; memory effects run
  exactly once; zero egress.
- Selection contract: one parser (decision enum, unique ids inside the
  candidate set, bounded reason) shared by every mode.
- Exact-ID resolution: typed ids never bind to a same-named entry,
  server-level MCP visibility, skill file proof.
- Mode 2 end-to-end against a local TLS fixture: forced function call,
  compatibility re-issue, no-retry on HTTP errors, deadline, refusal.
- Pipeline identity across modes, the Mode 1 host_selection round trip,
  candidate-set persistence and expiry (test_pipeline_identity.py).
- Live-model tests are opt-in (AE_PREFLIGHT_LIVE=1), mirroring the
  AE_MCP_NETWORK_TESTS pattern.
"""

import json
import os
import socket
import sqlite3
import subprocess
import ssl
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import UI_DIR, REPO_DIR, load_module, run

SCRIPTS = UI_DIR / "scripts"
RUNTIME = SCRIPTS / "runtime.py"
sys.path.insert(0, str(SCRIPTS))

PROMPT = ("Query laporan melambat. Periksa kenapa planner memilih scan "
          "tabel dan ukur pengaruh penambahan indeks. Stack PostgreSQL.")


def fixture_ca(directory: Path):
    """A local CA + server certificate so the https endpoint contract is
    exercised against 127.0.0.1 without touching any system trust.

    The CA carries explicit CA:TRUE + keyCertSign extensions: OpenSSL
    3.5.7 (the bundled TLS of Python 3.13) rejects CA certificates
    without a key usage extension when they vouch for a server cert.
    """
    if subprocess.run(["which", "openssl"], capture_output=True).returncode:
        raise unittest.SkipTest("openssl unavailable for the TLS fixture")
    cert, key = directory / "srv.pem", directory / "srv-key.pem"
    ca, ca_key = directory / "ca.pem", directory / "ca-key.pem"
    ext = directory / "ext.cnf"
    ext.write_text(
        "subjectAltName=IP:127.0.0.1\n"
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
    )
    commands = [
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(ca_key), "-out", str(ca), "-days", "2",
         "-subj", "/CN=AE test CA",
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(directory / "srv.csr"),
         "-subj", "/CN=127.0.0.1"],
        ["openssl", "x509", "-req", "-in", str(directory / "srv.csr"),
         "-CA", str(ca), "-CAkey", str(ca_key), "-CAcreateserial",
         "-out", str(cert), "-days", "2", "-extfile", str(ext)],
    ]
    for command in commands:
        done = subprocess.run(command, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[:200]
    for path in (cert, key, ca, ca_key):
        path.chmod(0o600)
    return cert, key, ca


class SelectorFixture:
    """Scripted https chat-completions endpoint recording every request."""

    def __init__(self, responses, delay=0.0):
        self.responses = list(responses)
        self.delay = delay
        self.requests = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                record = {
                    "received_at": time.monotonic(),
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "payload": body,
                }
                outer.requests.append(record)
                if outer.delay:
                    time.sleep(outer.delay)
                item = outer.responses.pop(0) if outer.responses else None
                if item is None:
                    status, document = 200, {"choices": [
                        {"message": {"content": "{}"}}]}
                elif isinstance(item, tuple):
                    status, document = item
                else:  # a bare response document means HTTP 200
                    status, document = 200, item
                raw = json.dumps(document).encode()
                record["response"] = document
                record["status"] = status
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    record["completed_at"] = time.monotonic()
                except (BrokenPipeError, ConnectionResetError):
                    # A client that hit its deadline walks away; the
                    # response nobody reads must not spam the suite.
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.cert, self.key, self.ca = fixture_ca(Path(tempfile.mkdtemp()))
        context.load_cert_chain(self.cert, self.key)
        self.httpd.socket = context.wrap_socket(self.httpd.socket,
                                                server_side=True)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()

    @property
    def endpoint(self):
        """OpenAI-protocol base (includes /v1)."""
        return f"https://127.0.0.1:{self.port}/v1"

    @property
    def endpoint_base(self):
        """Anthropic-protocol base (the SDK appends /v1/messages)."""
        return f"https://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    @staticmethod
    def selection(decision, **extra):
        """Content-JSON compatibility response (endpoint ignored tools)."""
        return {"choices": [{"message": {"content": json.dumps(
            {"decision": decision, **extra})}}]}

    @staticmethod
    def tool_call(decision, ids=(), reason="fixture"):
        """OpenAI-style forced function call response."""
        return {"choices": [{"message": {"content": None, "tool_calls": [{
            "id": "call_1", "type": "function", "function": {
                "name": "select_capabilities",
                "arguments": json.dumps({"decision": decision,
                                         "ids": list(ids),
                                         "reason": reason})}}]}}]}


class PreflightTestCase(unittest.TestCase):
    """Common isolation: fresh module, temp ui.api.json carrying the
    preflight section and a fixture PREFLIGHT_API_KEY."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.api_file = self.root / "ui.api.json"
        self.env = {
            "AGENT_ENHANCEMENTS_STATE_DIR": str(self.root / 'ae-state'),
            "AGENT_ENHANCEMENTS_API_FILE": str(self.api_file),
            "AGENT_MEMORY_ROOT": str(self.root / "memory"),
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "home" / ".config"),
        }
        self._saved_env = {key: os.environ.get(key) for key in self.env}
        for key, value in self.env.items():
            os.environ[key] = value
        self.module = load_module("adaptive_preflight_test", SCRIPTS / "adaptive_preflight.py")

    def tearDown(self):
        for key in self.env:
            previous = getattr(self, '_saved_env', {}).get(key)
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous

    def _api_doc(self):
        if self.api_file.exists():
            return json.loads(self.api_file.read_text())
        return {"version": 2, "api_keys": {"PREFLIGHT_API_KEY": ["fixture-key"]},
                "connections": {}, "mcp": {}}

    def write_model(self, document):
        """Write the ui.api.json "preflight" section (key kept separately)."""
        doc = self._api_doc()
        doc["preflight"] = document
        self.api_file.write_text(json.dumps(doc))

    def write_preflight_text(self, text):
        """Raw section text, for parser-level cases (broken JSON, duplicates)."""
        self.api_file.write_text(
            '{"version": 2, "api_keys": {"PREFLIGHT_API_KEY": ["fixture-key"]}, '
            '"connections": {}, "mcp": {}, "preflight": ' + text + '}')

    def set_keys(self, reference, keys):
        doc = self._api_doc()
        doc["api_keys"][reference] = list(keys)
        self.api_file.write_text(json.dumps(doc))

    def runtime_event(self, event, agent="codex", env=None):
        merged = dict(self.env)
        merged.update(env or {})
        return run(
            [sys.executable, str(RUNTIME), agent],
            env=merged, input_text=json.dumps(event),
        )

    @staticmethod
    def context_of(stdout):
        if not stdout.strip():
            return ""
        return json.loads(stdout)["hookSpecificOutput"]["additionalContext"]

    def memory_rows(self):
        database = Path(self.env["AGENT_MEMORY_ROOT"]) / "memory.db"
        with sqlite3.connect(database) as conn:
            return conn.execute(
                "SELECT key FROM memories WHERE key LIKE 'session:%'"
            ).fetchall()


# ---------------------------------------------------------------------------
# model.json contract (review 9)
# ---------------------------------------------------------------------------


class ModelConfigTests(PreflightTestCase):
    def _check(self, content, mode, diagnosis=""):
        self.write_preflight_text(content)
        config = self.module.load_model_config()
        self.assertEqual(config.mode, mode, content)
        if diagnosis:
            self.assertIn(diagnosis, config.diagnosis, content)
        else:
            self.assertEqual(config.diagnosis, "", content)

    def test_missing_file_is_silent_mode_0(self):
        self.assertEqual(self.module.load_model_config().mode, 0)
        self.assertEqual(self.module.load_model_config().diagnosis, "")

    def test_valid_modes(self):
        self._check('{"mode": 0}', 0)
        # Mode 1: native - no config needed
        self._check('{"mode": 1}', 1)
        # Mode 2: custom endpoint
        self._check('{"mode": 2, "endpoint": '
                    '"https://openrouter.ai/api/v1", "sdk": "openai", '
                    '"model": "provider/model", "api_key_ref": "TEST"}', 2)
        # Mode 3: local Ollama
        self._check('{"mode": 3, "endpoint": "http://127.0.0.1:11434", "model": "functiongemma:270m"}', 3)

    def test_mode_must_be_exact_integer(self):
        for bad in ("true", '"0"', "2.0", "-1", "null", "4"):
            self._check(f'{{"mode": {bad}}}', 0,
                        "mode_not_0_1_2_or_3")
        # Valid modes: 0, 1, 2, 3 (Mode 2 still needs its settings)
        self._check('{"mode": 0}', 0)
        self._check('{"mode": 1}', 1)
        self._check('{"mode": 2}', 0, "mode2_settings_invalid:endpoint")
        self._check('{"mode": 3, "provider": "ollama", "endpoint": "http://127.0.0.1:11434", "model": "functiongemma:270m"}', 3)
        # Mode 3 needs nothing beyond the mode: loopback defaults apply.
        self._check('{"mode": 3}', 3)

    def test_mode1_custom_field_validation(self):
        # Mode 1 (native) requires no fields - should succeed
        self._check('{"mode": 1}', 1)
        # But if someone provides invalid fields, they should be ignored or cause error
        self._check('{"mode": 1, "endpoint": "http://h.example"}', 1)

    def test_duplicate_fields_rejected(self):
        self._check('{"mode": 0, '
                    '"mode": 1}', 0, "ui_api_json_invalid")

    def test_broken_json_and_non_object_rejected(self):
        self._check("{broken", 0, "ui_api_json_invalid")
        # A non-object section invalidates the whole file (fail closed).
        self._check("[]", 0, "ui_api_json_invalid")
        self._check('"mode 2 please"', 0, "ui_api_json_invalid")

    def test_missing_section_is_silent_mode_0(self):
        self.set_keys("PREFLIGHT_API_KEY", ["fixture-key"])
        config = self.module.load_model_config()
        self.assertEqual((config.mode, config.diagnosis), (0, ""))

    def test_mode2_key_reference_validation(self):
        base = ('{"mode": 2, "endpoint": "https://h.example", "sdk": "openai", '
                '"model": "x", "api_key_ref": %s}')
        self._check(base % '"CUSTOM_SELECTOR_KEY"', 2)
        for bad in ('123', '""', '"lower_case"', '"HAS SPACE"'):
            self._check(base % bad, 0, "mode2_settings_invalid:api_key_ref")

    def test_mode2_custom_field_validation(self):
        # Mode 2 fails closed at load: a key may only ever be sent to a
        # validated HTTPS origin (CONTRACT 8.5).
        self._check('{"mode": 2, "endpoint": "https://h.example", "sdk": "openai", "model": "x", "api_key_ref": "TEST"}', 2)
        self._check('{"mode": 2, "endpoint": "https://h.example", "sdk": "anthropic", "model": "x"}', 2)
        for endpoint in ('"http://h.example"', '"ftp://h.example"',
                         '"https://user:pw@h.example"', '"https://h.example/#frag"',
                         '"https://"', '123', '""'):
            self._check('{"mode": 2, "endpoint": %s, "sdk": "openai", '
                        '"model": "x", "api_key_ref": "TEST"}' % endpoint,
                        0, "mode2_settings_invalid:endpoint")
        self._check('{"mode": 2, "endpoint": "https://h.example", "sdk": "grpc", "model": "x"}',
                    0, "mode2_settings_invalid:sdk")
        self._check('{"mode": 2, "endpoint": "https://h.example", "sdk": 123, "model": "x"}',
                    0, "mode2_settings_invalid:sdk")
        for model in ('123', '""', '"   "'):
            self._check('{"mode": 2, "endpoint": "https://h.example", "sdk": "openai", "model": %s}' % model,
                        0, "mode2_settings_invalid:model")

    def test_mode3_custom_field_validation(self):
        # Device: cpu/gpu/auto kept; anything else normalises to cpu.
        base = ('{"mode": 3, "provider": "ollama", "endpoint": "http://127.0.0.1:11434", '
                '"model": "functiongemma:270m", "device": %s, "context_length": 1024, "max_output_tokens": 256}')
        for device in ('"cpu"', '"gpu"', '"auto"', '123', '"cuda"'):
            self._check(base % device, 3)
        self.assertEqual(self.module.load_model_config().device, "cpu")

        # Numeric fields: non-integers use the default, integers clamp.
        base2 = ('{"mode": 3, "provider": "ollama", "endpoint": "http://127.0.0.1:11434", '
                 '"model": "functiongemma:270m", "device": "cpu", "context_length": %s, "max_output_tokens": %s}')
        for ctx, out, want in (("1024", "256", (1024, 256)),
                               ('"invalid"', '"invalid"', (1024, 128)),
                               # legacy 24/32 values are lifted: a tool call
                               # needs more than 24 output tokens
                               ("1", "24", (256, 128)),
                               ("999999", "999999", (32768, 8192)),
                               ("true", "false", (1024, 128))):
            self._check(base2 % (ctx, out), 3)
            config = self.module.load_model_config()
            self.assertEqual((config.context_length, config.max_output_tokens), want)

        # Endpoint and provider fail closed: loopback Ollama only.
        for endpoint in ('123', '"https://evil.com"', '"http://192.168.1.10:11434"',
                         '"http://user:pw@127.0.0.1:11434"', '"not-a-url"'):
            self._check('{"mode": 3, "endpoint": %s, "model": "x"}' % endpoint,
                        0, "mode3_settings_invalid:endpoint")
        self._check('{"mode": 3, "provider": "vllm"}', 0,
                    "mode3_settings_invalid:provider")

        # Model and endpoint default when omitted; a non-string model fails.
        self._check('{"mode": 3, "endpoint": "http://127.0.0.1:11434"}', 3)
        self.assertEqual(self.module.load_model_config().model,
                         self.module.MODE3_DEFAULT_MODEL)
        self._check('{"mode": 3, "model": "custom:1b"}', 3)
        self.assertEqual(self.module.load_model_config().endpoint, "http://127.0.0.1:11434")
        self._check('{"mode": 3, "endpoint": "http://127.0.0.1:11434", "model": 123}',
                    0, "mode3_settings_invalid:model")

    def test_mode_0_ignores_custom_fields(self):
        # Mode 0 ignores custom fields
        self._check('{"mode": 0, "endpoint": "nope"}', 0)
        # Mode 1 (MODE_CUSTOM) validates custom fields
        self._check('{"mode": 1, "endpoint": '
                    '"https://valid.example", "sdk": "openai", "model": "x"}', 1)

    def test_config_is_reread_per_call(self):
        self._check('{"mode": 0}', 0)
        self._check('{"mode": 1, "endpoint": '
                    '"https://valid.example", "sdk": "openai", "model": "x"}', 1)
        self.api_file.unlink()
        self.assertEqual(self.module.load_model_config().mode, 0)

    def test_legacy_checkout_model_json_is_never_read(self):
        home = self.root / 'ae-state/config'
        home.mkdir(parents=True, exist_ok=True)
        (home / "model.json").write_text('{"adaptive_preflight_mode": 1}')
        self.assertEqual(self.module.load_model_config().mode, 0)
        self.assertEqual(self.module.model_config_path(), self.api_file)


# ---------------------------------------------------------------------------
# Selection output contract (review 11)
# ---------------------------------------------------------------------------


class SelectionContractTests(PreflightTestCase):
    IDS = ["skill:docx", "skill:pdf", "mcp:ffmpeg-mcp", "skill:other"]

    def parse(self, payload):
        return self.module.parse_selection(payload, self.IDS)

    def test_valid_shapes(self):
        selection = self.parse({"decision": "selected",
                                "ids": ["skill:docx", "mcp:ffmpeg-mcp"],
                                "reason": "doc work"})
        self.assertEqual([i.id for i in selection.items],
                         ["skill:docx", "mcp:ffmpeg-mcp"])
        self.assertTrue(all(i.required for i in selection.items))
        self.assertEqual(self.parse({"decision": "abstain"}).decision, "abstain")
        self.assertEqual(self.parse({"decision": "abstain", "ids": []}).items, [])

    def test_invalid_shapes_rejected(self):
        bad_payloads = [
            None, [], "selected", {},
            {"decision": "bogus"},
            {"decision": "lookup", "queries": ["x"]},
            {"decision": "unresolved"},
            {"decision": "selected"},
            {"decision": "selected", "ids": []},
            {"decision": "selected", "ids": "skill:docx"},
            {"decision": "selected", "ids": [""]},
            {"decision": "selected", "ids": [42]},
            {"decision": "selected", "ids": ["skill:not-in-c"]},
            {"decision": "selected", "ids": ["skill:docx", "skill:docx"]},
            {"decision": "selected", "ids": ["skill:docx", "skill:pdf",
                                             "mcp:ffmpeg-mcp", "skill:other"]},
            {"decision": "abstain", "ids": ["skill:docx"]},
            {"decision": "abstain", "reason": "x" * 121},
            {"decision": "abstain", "reason": 7},
            {"decision": "abstain", "extra": "field"},
            {"decision": "selected", "items": [{"id": "skill:docx"}]},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(self.module.PreflightError):
                    self.parse(payload)

    def test_id_outside_candidate_set_has_its_own_code(self):
        with self.assertRaises(self.module.PreflightError) as caught:
            self.parse({"decision": "selected", "ids": ["skill:nope"]})
        self.assertEqual(caught.exception.code,
                         "selection_invalid:id_not_in_candidates")

    def test_schema_is_flat_and_bound_to_the_candidate_ids(self):
        tool = self.module.selection_tool_definition(self.IDS)
        self.assertEqual(tool["name"], "select_capabilities")
        props = tool["parameters"]["properties"]
        self.assertEqual(set(props), {"decision", "ids", "reason"})
        self.assertEqual(props["decision"]["enum"], ["selected", "abstain"])
        self.assertEqual(props["ids"]["items"]["enum"], self.IDS)
        self.assertEqual(props["ids"]["maxItems"], self.module.MAX_SELECTED)
        self.assertTrue(props["ids"]["uniqueItems"])
        self.assertEqual(props["reason"]["maxLength"], 120)
        self.assertEqual(tool["parameters"]["required"], ["decision"])


# ---------------------------------------------------------------------------
# Exact-ID resolution + internal read surface (review 12 / 8.3)
# ---------------------------------------------------------------------------


class ExactIdResolutionTests(PreflightTestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = load_module("registry_preflight_test",
                                   SCRIPTS / "registry.py")

    def test_typed_id_never_aliases_to_same_named_entry(self):
        # The audit's alias probe: capability:task-observer used to bind
        # to skill:task-observer through the name surface.
        capability = self.module._registry().find_entry(
            "capability:task-observer")
        self.assertEqual(capability["id"], "capability:task-observer")
        self.assertEqual(capability["type"], "capability")
        skill = self.module._registry().find_entry("skill:task-observer")
        self.assertEqual(skill["id"], "skill:task-observer")
        # The CLI name surface keeps its legacy behavior.
        self.assertEqual(self.module._registry().find_entry("task-observer")["id"],
                         "skill:task-observer")

    def test_cli_show_respects_typed_ids(self):
        rc, out, _ = run([sys.executable, str(SCRIPTS / "registry.py"),
                          "show", "capability:task-observer", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["id"], "capability:task-observer")
        rc, out, _ = run([sys.executable, str(SCRIPTS / "registry.py"),
                          "show", "skill:task-observer", "--json"])
        self.assertEqual(json.loads(out)["id"], "skill:task-observer")

    def test_fictitious_id_is_not_found(self):
        self.assertIsNone(self.module._registry().find_entry(
            "skill:does-not-exist-xyz"))
        self.assertIsNone(self.module._registry().find_entry(""))

    def test_paged_search_finds_long_tail_item(self):
        page = self.module._registry().paged_search(
            "PostgreSQL EXPLAIN ANALYZE optimize query indexing slow query "
            "plan", limit=5)
        self.assertLessEqual(page["sent"], 5)
        self.assertIn("skill:postgresql-optimization",
                      [card["id"] for card in page["cards"]])
        self.assertTrue(page["has_more"])
        self.assertGreater(page["matched"], page["sent"])
        # every card carries readiness so blockers stay visible
        for card in page["cards"]:
            self.assertIn("ready", card)

    def test_paged_list_is_stable_and_counted(self):
        first = self.module._registry().paged_list(entry_type="mcp",
                                                   offset=0, limit=10)
        again = self.module._registry().paged_list(entry_type="mcp",
                                                   offset=0, limit=10)
        self.assertEqual([c["id"] for c in first["cards"]],
                         [c["id"] for c in again["cards"]])
        catalog = json.loads((SCRIPTS.parents[1] / "plugin-catalog/mcp-servers.json").read_text())
        self.assertEqual(first["matched"], len(catalog["servers"]))
        self.assertTrue(first["has_more"])
        ids = [c["id"] for c in first["cards"]]
        self.assertEqual(ids, sorted(ids))
        # prefix filtering narrows without hiding the count
        page = self.module._registry().paged_list(prefix="mcp:ffmpeg",
                                                   limit=10)
        self.assertEqual(page["matched"], 1)
        self.assertEqual(page["cards"][0]["id"], "mcp:ffmpeg-mcp")

    def test_registry_revision_tracks_source_changes(self):
        revision = self.module.registry_revision()
        index = SCRIPTS.parent / "skills" / "all-skills.json"
        stamp = index.stat()
        os.utime(index, (stamp.st_atime + 5, stamp.st_mtime + 5))
        try:
            self.assertNotEqual(self.module.registry_revision(), revision)
        finally:
            os.utime(index, (stamp.st_atime, stamp.st_mtime))


# ---------------------------------------------------------------------------
# Package resolution and rendering (review 11 / 7C)
# ---------------------------------------------------------------------------


class PackageResolutionTests(PreflightTestCase):
    def select(self, items):
        return self.module.Selection("selected", [
            self.module.SelectionItem(id=i["id"], required=i.get("required", True))
            for i in items])

    def test_host_tool_matching_does_not_import_the_gateway_transport(self):
        observed = {"name": "embeddings_embed", "namespace": "agent-enhancements"}
        with patch.dict(sys.modules, {"mcp": None}):
            self.assertEqual(self.module._server_tools("embeddings-mcp", [observed]), [observed])

    def test_skill_resolves_direct_read_with_file_proof(self):
        package, unmet = self.module.build_package(self.select(
            [{"id": "skill:postgresql-optimization"}]))
        self.assertEqual(unmet, [])
        item = package[0]
        self.assertEqual(item.delivery, "direct_read")
        self.assertTrue(Path(item.ref).is_file())

    def test_directory_link_alone_does_not_prove_a_loaded_skill(self):
        registry = self.module._registry()
        linked = next(e for e in registry.load_skill_entries()
                      if e.get("natively_linked_by_default")
                      and (REPO_DIR / e["source_path"]).is_file())
        with tempfile.TemporaryDirectory() as targets:
            (Path(targets) / linked["name"]).mkdir()
            with patch.dict(os.environ, {"AGENT_SKILLS_NATIVE_TARGETS": targets}):
                package, unmet = self.module.build_package(self.select(
                    [{"id": linked["id"]}]))
        self.assertEqual(unmet, [])
        self.assertEqual(package[0].delivery, "direct_read")

    def test_selector_ids_must_match_a_registry_id_exactly(self):
        # Final audit 2026-11-20 (P1): wrong-typed, untyped or re-cased IDs
        # resolved through the name surface (mcp:docx -> skill:docx,
        # skill:memory -> a callable capability) instead of failing.
        for wrong in ("mcp:docx", "skill:memory", "SKILL:DOCX", "capability:docx"):
            with self.subTest(id=wrong):
                package, unmet = self.module.build_package(self.select([{"id": wrong}]))
                self.assertEqual(package, [])
                self.assertEqual(len(unmet), 1)
                self.assertIn("id not found", unmet[0])
        package, unmet = self.module.build_package(self.select([{"id": "skill:docx"}]))
        self.assertEqual((unmet, package[0].id), ([], "skill:docx"))

    def test_plugin_resolves_guide(self):
        package, unmet = self.module.build_package(self.select(
            [{"id": "plugin:openmontage", "required": False}]))
        self.assertEqual(unmet, [])
        self.assertEqual(package[0].type, "plugin")
        self.assertEqual(package[0].delivery, "direct_read")
        self.assertTrue(package[0].ref.endswith("SKILL.md"))

    def test_required_plugin_runtime_without_entrypoint_falls_back(self):
        package, unmet = self.module.build_package(self.select(
            [{"id": "plugin:openmontage"}]))
        self.assertEqual(package, [])
        self.assertEqual(len(unmet), 1)
        self.assertIn("runtime", unmet[0])

    def test_mcp_visibility_gates_delivery(self):
        # Server visibility alone cannot prove delivery in a host session.
        package, unmet = self.module.build_package(self.select(
            [{"id": "mcp:ffmpeg-mcp"}]))
        self.assertEqual(package, [])
        self.assertEqual(len(unmet), 1)
        # An unconfigured external server is honestly unavailable.
        package, unmet = self.module.build_package(self.select(
            [{"id": "mcp:serper-mcp", "required": False}]))
        self.assertEqual(package, [])
        self.assertEqual(unmet, [])

    def test_visible_server_does_not_prove_real_or_fictitious_tools(self):
        package, unmet = self.module.build_package(self.select(
            [{"id": "tool:ffmpeg-mcp/ffmpeg_probe"},
             {"id": "tool:ffmpeg-mcp/ae_missing_fixture_tool"},
             {"id": "tool:vision-mcp/vision_describe"}]))
        self.assertEqual(package, [])
        self.assertEqual(len(unmet), 3)
        package, unmet = self.module.build_package(self.select(
            [{"id": "tool:unknown-server/some_tool", "required": False}]))
        self.assertEqual(package, [])

    def test_tool_server_must_be_an_exact_mcp_id(self):
        # End-to-end regression: find_entry's typed "mcp:" prefix must keep
        # tool:pdf/... and tool:memory/... from binding to the same-named
        # skill:pdf or capability:memory. The inline id guard in
        # _resolve_tool_id is exercised directly by the patched tests below.
        for selected in ("tool:pdf/pdf_extract", "tool:memory/memory_save"):
            resolved = self.module._resolve_tool_id(
                self.module.SelectionItem(id=selected, required=True), [])
            self.assertEqual(resolved.delivery, "unavailable", selected)
            self.assertEqual(resolved.note, "unknown MCP server", selected)

    def test_tool_resolution_rejects_an_mcp_entry_with_a_different_id(self):
        # The id guard must be exact: an mcp-typed entry reached through a
        # name or slug match ("pdf" -> mcp:pdf-tools) is a different server.
        registry = self.module._registry()
        with patch.object(registry, "find_entry",
                          return_value={"id": "mcp:pdf-tools", "type": "mcp",
                                        "description": "pdf tools"}):
            resolved = self.module._resolve_tool_id(
                self.module.SelectionItem(id="tool:pdf/pdf_extract",
                                          required=True),
                [{"name": "pdf_extract", "server": "pdf"}])
        self.assertEqual(resolved.delivery, "unavailable")
        self.assertEqual(resolved.note, "unknown MCP server")

    def test_tool_resolution_rejects_a_cross_type_registry_match(self):
        # Defense in depth: even if the registry name surface returns a
        # same-named skill for "mcp:pdf", the tool must not bind to it.
        registry = self.module._registry()
        with patch.object(registry, "find_entry",
                          return_value={"id": "skill:pdf", "type": "skill",
                                        "description": "pdf skill"}):
            resolved = self.module._resolve_tool_id(
                self.module.SelectionItem(id="tool:pdf/pdf_extract",
                                          required=True),
                [{"name": "pdf_extract", "server": "pdf"}])
        self.assertEqual(resolved.delivery, "unavailable")
        self.assertEqual(resolved.note, "unknown MCP server")

    def host_event(self):
        """The private bridge view, matching actual OpenCode 2 ToolInfo fields."""
        path = Path(self.env["AGENT_ENHANCEMENTS_API_FILE"])
        revision = f"{path.stat().st_size}:{path.stat().st_mtime_ns}" if path.exists() else "missing"
        return {"session_id": "fixture-session", "ae_host_inventory": {
            "host": "opencode", "session_id": "fixture-session",
            "source": "ctx.tool.list", "observed_at": time.time(),
            "api_revision": revision, "gateway": "agent-enhancements",
            "tools": [{"name": "ffmpeg_probe", "id": "agent-enhancements_ffmpeg_probe",
                       "namespace": "agent-enhancements", "codemode": True,
                       "input_schema": {"type": "object", "properties": {"path": {"type": "string"}},
                                        "required": ["path"]}}],
        }}

    def test_exact_host_tool_proof_maps_to_the_executable_reference(self):
        event = self.host_event()
        package, unmet = self.module.build_package(self.select([
            {"id": "tool:ffmpeg-mcp/ffmpeg_probe"},
            {"id": "tool:vision-mcp/vision_describe", "required": False},
            {"id": "tool:ffmpeg-mcp/ae_missing_fixture_tool", "required": False},
        ]), agent="opencode", event=event)
        self.assertEqual(unmet, [])
        self.assertEqual(len(package), 1)
        self.assertEqual(package[0].ref, 'tools["agent-enhancements"].ffmpeg_probe')
        self.assertEqual(package[0].delivery, "callable")

    def test_mcp_delivery_names_only_tools_observed_in_this_session(self):
        package, unmet = self.module.build_package(self.select([
            {"id": "mcp:ffmpeg-mcp"}]), agent="opencode", event=self.host_event())
        self.assertEqual(unmet, [])
        self.assertEqual(package[0].ref, 'tools["agent-enhancements"].ffmpeg_probe')

    def test_host_inventory_cannot_cross_sessions_or_survive_config_changes(self):
        for mutate in (lambda e: e.update(session_id="another-session"),
                       lambda e: e["ae_host_inventory"].update(observed_at=0),
                       lambda e: e["ae_host_inventory"].update(api_revision="stale")):
            event = self.host_event()
            mutate(event)
            package, unmet = self.module.build_package(self.select([
                {"id": "tool:ffmpeg-mcp/ffmpeg_probe"}]), agent="opencode", event=event)
            self.assertEqual(package, [])
            self.assertEqual(len(unmet), 1)
            self.assertIn("tool:ffmpeg-mcp/ffmpeg_probe", unmet[0])

    def test_wrong_namespace_server_prefix_or_schema_is_not_callable(self):
        for key, value in [("namespace", "other-gateway"), ("input_schema", None),
                           ("id", "other-server_ffmpeg_probe")]:
            event = self.host_event()
            event["ae_host_inventory"]["tools"][0][key] = value
            package, unmet = self.module.build_package(self.select([
                {"id": "tool:ffmpeg-mcp/ffmpeg_probe"}]), agent="opencode", event=event)
            self.assertEqual(package, [])
            self.assertEqual(len(unmet), 1)

    def test_cached_cloud_tool_is_rejected_when_its_credential_is_absent(self):
        event = self.host_event()
        event["ae_host_inventory"]["tools"].append({
            "name": "vision_describe", "id": "agent-enhancements_vision_describe",
            "namespace": "agent-enhancements", "codemode": True,
            "input_schema": {"type": "object"},
        })
        package, unmet = self.module.build_package(self.select([
            {"id": "tool:vision-mcp/vision_describe"}]), agent="opencode", event=event)
        self.assertEqual(package, [])
        self.assertEqual(len(unmet), 1)

    def test_required_unavailable_goes_to_unmet(self):
        _, unmet = self.module.build_package(self.select(
            [{"id": "mcp:serper-mcp"},
             {"id": "skill:totally-fictitious"}]))
        self.assertEqual(len(unmet), 2)

    def test_render_preserves_more_than_eight_compact_required_items(self):
        items = [self.module.ResolvedItem(
            id=f"skill:s{i}", type="skill", ref=f"/s/{i}/SKILL.md",
            delivery="direct_read", purpose="Inspect", required=True,
        ) for i in range(12)]
        text = self.module.render_package(items, "rev0123456789")
        budget = self.module._budget()
        self.assertLessEqual(budget.approx_tokens(text), budget.MAX_SKILL_CARDS)
        for item in items:
            self.assertIn(item.id + " ", text)
            self.assertIn(item.ref, text)
        self.assertNotIn("trimmed", text)

    def test_render_rejects_overflow_instead_of_losing_required_references(self):
        items = [
            self.module.ResolvedItem(
                id=f"skill:fixture-{i}", type="skill",
                ref="/long/path/to/some/checkout/skills/fixture/" * 5 + "SKILL.md",
                delivery="direct_read",
                purpose=("Purpose line that keeps going and going to "
                         "stress the token budget " * 3)[:120],
                note="note " * 20, required=True)
            for i in range(12)
        ]
        with self.assertRaisesRegex(self.module.PreflightError,
                                    "package_budget_exceeded"):
            self.module.render_package(items, "rev0123456789")

    def test_render_drops_optional_items_before_required_instructions(self):
        required = [self.module.ResolvedItem(
            id=f"skill:s{i}", type="skill", ref=f"/s/{i}/SKILL.md",
            delivery="direct_read", purpose="Inspect", required=True,
        ) for i in range(10)]
        optional = self.module.ResolvedItem(
            id="skill:optional", type="skill", ref="/" + "long/" * 400,
            delivery="direct_read", purpose="Optional", required=False,
        )
        text = self.module.render_package([optional, *required], "rev")
        self.assertNotIn(optional.id, text)
        for item in required:
            self.assertIn(item.id + " ", text)
            self.assertIn(item.ref, text)

    def test_render_marks_optional_items(self):
        item = self.module.ResolvedItem(
            id="mcp:ffmpeg-mcp", type="mcp", ref="ffmpeg-mcp",
            delivery="callable", purpose="Editing video non-linearly.",
            required=False)
        text = self.module.render_package([item], "rev")
        self.assertIn("(optional)", text)
        self.assertIn("use: ffmpeg-mcp", text.replace("  use:", "use:"))


# ---------------------------------------------------------------------------
# Mode 0 parity (review 16, stage-1 gate)
# ---------------------------------------------------------------------------


class Mode0ParityTests(PreflightTestCase):
    def setUp(self):
        super().setUp()
        self.event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "parity-session",
            "cwd": str(REPO_DIR),
            "prompt": PROMPT,
        }
        self.runtime = load_module("runtime_parity_test", RUNTIME)

    def legacy_render(self):
        return self.runtime.skill_context("codex", PROMPT)

    def test_missing_file_renders_legacy_cards(self):
        rc, out, err = self.runtime_event(self.event)
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(self.context_of(out), self.legacy_render())
        self.assertIn("skill candidates", self.context_of(out))

    def test_explicit_mode_0_renders_legacy_cards(self):
        self.write_model({"mode": 0})
        rc, out, err = self.runtime_event(self.event)
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(self.context_of(out), self.legacy_render())

    def test_invalid_config_renders_legacy_cards_with_diagnosis(self):
        self.write_preflight_text('{"mode": "2"}')
        rc, out, err = self.runtime_event(self.event)
        self.assertEqual(rc, 0)
        self.assertEqual(self.context_of(out), self.legacy_render())
        self.assertIn("preflight config rejected", err)

    def test_mode2_invalid_settings_fallback_at_runtime(self):
        # Config loads successfully (only mode validated at load time);
        # a runtime HTTP failure must still fall back with its code.
        self.write_model({"mode": 2,
                          "endpoint": "https://insecure.example",
                          "sdk": "openai", "model": "x",
                          "api_key_ref": "PREFLIGHT_API_KEY"})
        failure = self.module.PreflightError("http_403")
        with patch.object(self.module, "_post_json", side_effect=failure):
            result = self.module.preflight_context(
                "codex", PROMPT, {},
                fallback=lambda a, p: self.legacy_render())
        self.assertEqual(result.context, self.legacy_render())
        self.assertEqual(result.effective_mode, 0)
        self.assertIn("http_403", result.fallback_reason)

    def test_memory_effect_runs_exactly_once_per_mode(self):
        for mode_file in (None, {"mode": 0}):
            if mode_file:
                self.write_model(mode_file)
            else:
                self.api_file.unlink(missing_ok=True)
            rc, out, err = self.runtime_event(self.event)
            self.assertEqual(rc, 0, err)
            rows = [row for row in self.memory_rows()
                    if row[0].endswith(":task")]
            self.assertEqual(len(rows), 1, mode_file)

    def test_mode0_never_opens_a_socket(self):
        # In-process proof that the default path is egress-free.
        with patch.object(socket, "socket") as blocked:
            blocked.side_effect = AssertionError("egress on Mode 0")
            context = self.runtime.prompt_context("codex", PROMPT, {})
        self.assertEqual(context, self.legacy_render())

    def test_private_bridge_envelope_keeps_mode0_context_and_one_memory_effect(self):
        rc, out, err = run([sys.executable, str(RUNTIME), "opencode", "--bridge"],
                           env=self.env, input_text=json.dumps(self.event))
        self.assertEqual(rc, 0, err)
        envelope = json.loads(out)
        expected = self.runtime.skill_context("opencode", PROMPT)
        self.assertEqual(envelope["context"], expected)
        self.assertEqual(envelope["fallback"], expected)
        tasks = [r for r in self.memory_rows() if r[0].endswith(":task")]
        self.assertEqual(len(tasks), 1)


# ---------------------------------------------------------------------------
# Mode 2: custom model through the runtime (review 9 / 12 / 13)
# ---------------------------------------------------------------------------


class Mode2EndToEndTests(PreflightTestCase):
    def setUp(self):
        super().setUp()
        self.event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "mode2-session",
            "cwd": str(REPO_DIR),
            "prompt": PROMPT,
        }
        self.runtime = load_module("runtime_mode2_test", RUNTIME)
        self.legacy = self.runtime.skill_context("codex", PROMPT)
        self.fixture = None

    def tearDown(self):
        if self.fixture:
            self.fixture.stop()
        super().tearDown()

    def start(self, responses, delay=0.0):
        self.fixture = SelectorFixture(responses, delay=delay)
        self.write_model({"mode": 2,
                          "endpoint": self.fixture.endpoint,
                          "sdk": "openai",
                          "model": "fixture/selector",
                          "api_key_ref": "PREFLIGHT_API_KEY"})
        return self.fixture

    def run_event(self, env=None):
        # The 2 s default budget also covers interpreter start and catalog
        # reads, so a loaded runner would fall back to Mode 0. Pin the 8 s
        # cap; deadline tests pass their own value, applied after this.
        merged = {"SSL_CERT_FILE": str(self.fixture.ca),
                  "AE_PREFLIGHT_DEADLINE_MS": "8000"}
        merged.update(env or {})
        return self.runtime_event(self.event, env=merged)

    def test_selected_package_replaces_the_candidate_cards(self):
        fixture = self.start([SelectorFixture.tool_call("selected", [
            "skill:postgresql-optimization", "skill:postgresql"], "planner")])
        rc, out, err = self.run_event()
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        context = self.context_of(out)
        self.assertNotIn("skill candidates", context)
        self.assertIn("preflight: selected capability package", context)
        self.assertIn("skill:postgresql-optimization", context)
        self.assertEqual(len(fixture.requests), 1)
        request = fixture.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["headers"]["authorization"],
                         "Bearer fixture-key")
        payload = request["payload"]
        self.assertEqual(payload["model"], "fixture/selector")
        self.assertNotIn("response_format", payload)
        tool = payload["tools"][0]
        self.assertEqual(tool["type"], "function")
        self.assertEqual(tool["function"]["name"], "select_capabilities")
        self.assertEqual(payload["tool_choice"], {
            "type": "function", "function": {"name": "select_capabilities"}})
        enum = tool["function"]["parameters"]["properties"]["ids"]["items"]["enum"]
        self.assertEqual(len(enum), self.module.CANDIDATE_LIMIT)
        self.assertIn("skill:postgresql-optimization", enum)
        user = payload["messages"][1]["content"]
        for candidate in enum:
            self.assertIn(candidate, user)

    def test_content_json_is_accepted_only_when_it_validates(self):
        # An endpoint that ignores tools may answer with JSON in the content.
        fixture = self.start([SelectorFixture.selection(
            "selected", ids=["skill:postgresql-optimization"])])
        rc, out, err = self.run_event()
        self.assertEqual(rc, 0, err)
        self.assertIn("skill:postgresql-optimization", self.context_of(out))
        # The same content with an id outside C or an unknown field is refused.
        for bad in (SelectorFixture.selection("selected", ids=["skill:docx"]),
                    SelectorFixture.selection("selected", items=[
                        {"id": "skill:postgresql-optimization"}]),
                    SelectorFixture.selection("lookup", queries=["x"])):
            self.fixture.stop()
            self.start([bad])
            rc, out, err = self.run_event()
            self.assertEqual(self.context_of(out), self.legacy)
            self.assertIn("-> 0 fallback", err)

    def test_abstain_renders_no_context(self):
        fixture = self.start([SelectorFixture.tool_call("abstain")])
        rc, out, err = self.run_event()
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "")
        self.assertEqual(err, "")
        self.assertEqual(len(fixture.requests), 1)

    def test_id_outside_the_candidate_set_falls_back_with_diagnosis(self):
        self.start([SelectorFixture.tool_call("selected", ["skill:docx"])])
        rc, out, err = self.run_event()
        self.assertEqual(rc, 0)
        self.assertEqual(self.context_of(out), self.legacy)
        self.assertIn("id_not_in_candidates", err)

    def test_invalid_json_falls_back_without_retry(self):
        fixture = self.start([{"choices": [{"message": {
            "content": "definitely not json"}}]}])
        rc, out, err = self.run_event()
        self.assertEqual(self.context_of(out), self.legacy)
        self.assertIn("invalid_json", err)
        self.assertEqual(len(fixture.requests), 1)

    def test_refusal_falls_back(self):
        fixture = self.start([{"choices": [{"message": {
            "refusal": "I cannot help with that"}}]}])
        rc, out, err = self.run_event()
        self.assertEqual(self.context_of(out), self.legacy)
        self.assertIn("refusal", err)

    def test_http_error_falls_back_without_retry(self):
        for status in (429, 500, 503):
            with self.subTest(status=status):
                fixture = self.start([(status, {"error": "boom"})])
                rc, out, err = self.run_event()
                self.assertEqual(self.context_of(out), self.legacy)
                self.assertIn(f"http_{status}", err)
                self.assertEqual(len(fixture.requests), 1,
                                 "SDK-style auto-retry is forbidden")

    def test_tool_choice_compatibility_reissue(self):
        fixture = self.start([
            (400, {"error": {"message": "tool_choice not supported"}}),
            SelectorFixture.tool_call("selected", ["skill:postgresql-optimization"]),
        ])
        rc, out, err = self.run_event()
        self.assertEqual(rc, 0, err)
        self.assertIn("skill:postgresql-optimization", self.context_of(out))
        self.assertEqual(len(fixture.requests), 2)
        self.assertIn("tool_choice", fixture.requests[0]["payload"])
        self.assertNotIn("tool_choice", fixture.requests[1]["payload"])
        self.assertIn("tools", fixture.requests[1]["payload"])

    def test_deadline_enforced_and_fallback_is_fast(self):
        self.start([SelectorFixture.tool_call("selected", [
            "skill:postgresql-optimization"])], delay=5.0)
        started = time.monotonic()
        rc, out, err = self.run_event(env={"AE_PREFLIGHT_DEADLINE_MS": "400"})
        elapsed = time.monotonic() - started
        self.assertEqual(rc, 0)
        self.assertEqual(self.context_of(out), self.legacy)
        self.assertIn("timeout", err)
        self.assertLess(elapsed, 4.0,
                        "fallback must beat the host hook timeout")

    def test_post_deadline_covers_trickled_response_headers(self):
        # Socket timeouts are per-recv: a server trickling one header line
        # per second used to hold _post_json far past its budget.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def trickle():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.recv(65_536)
                    conn.sendall(b"HTTP/1.1 200 OK\r\n")
                    for index in range(8):
                        if stop.wait(1.0):
                            return
                        conn.sendall(f"X-Trickle-{index}: 1\r\n".encode())
                except OSError:
                    return

        threading.Thread(target=trickle, daemon=True).start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
        started = time.monotonic()
        with self.assertRaises(self.module.PreflightError) as caught:
            self.module._post_json(url, {}, {}, 1.0)
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.code, "timeout")
        self.assertLess(elapsed, 1.5)

    def test_missing_key_falls_back_before_any_request(self):
        fixture = self.start([SelectorFixture.tool_call("abstain")])
        self.set_keys("PREFLIGHT_API_KEY", ["", "   "])
        rc, out, err = self.run_event(
            env={"AGENT_ENHANCEMENTS_PREFLIGHT_API_KEY": "ambient-env-is-ignored"})
        self.assertEqual(self.context_of(out), self.legacy)
        self.assertIn("api_key_unavailable", err)
        self.assertEqual(fixture.requests, [])

    WEB_PROMPT = "web search the news and probe video ffmpeg"

    def test_undeliverable_ids_are_not_candidates_so_the_selector_cannot_pick_them(self):
        self.event["prompt"] = self.WEB_PROMPT
        fixture = self.start([SelectorFixture.tool_call("selected", ["mcp:search-mcp"])])
        rc, out, err = self.run_event()
        self.assertEqual(self.context_of(out),
                         self.runtime.skill_context("codex", self.WEB_PROMPT))
        self.assertIn("id_not_in_candidates", err)
        enum = fixture.requests[0]["payload"]["tools"][0]["function"][
            "parameters"]["properties"]["ids"]["items"]["enum"]
        self.assertEqual(len(enum), 8)
        self.assertFalse([i for i in enum if i.startswith(("mcp:", "plugin:"))])

    def test_memory_still_saved_exactly_once_on_mode2_fallback(self):
        self.start([(500, {"error": "boom"})])
        rc, out, err = self.run_event()
        self.assertEqual(rc, 0)
        rows = [row for row in self.memory_rows()
                if row[0].endswith(":task")]
        self.assertEqual(len(rows), 1)

    def test_opencode_text_bridge_receives_the_package(self):
        self.start([SelectorFixture.tool_call("selected", [
            "skill:postgresql-optimization"])])
        merged = dict(self.env)
        merged["SSL_CERT_FILE"] = str(self.fixture.ca)
        proc = subprocess.run(
            [sys.executable, str(RUNTIME), "opencode", "--text"],
            input=json.dumps(self.event), capture_output=True, text=True,
            env=merged, timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("preflight: selected capability package", proc.stdout)
        self.assertNotIn("fallback", proc.stderr)


class AnthropicProtocolTests(PreflightTestCase):
    def test_anthropic_messages_shape(self):
        fixture = SelectorFixture([{
            "content": [{"type": "tool_use", "id": "toolu_1",
                         "name": "select_capabilities",
                         "input": {"decision": "selected",
                                   "ids": ["skill:docx"], "reason": "docx"}}],
            "stop_reason": "tool_use",
        }])
        self.addCleanup(fixture.stop)
        self.write_model({"mode": 2,
                          "endpoint": fixture.endpoint_base,
                          "sdk": "anthropic",
                          "model": "fixture/claude",
                          "api_key_ref": "PREFLIGHT_API_KEY"})
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "anthropic-session",
            "cwd": str(REPO_DIR),
            "prompt": "convert this report to a word document",
        }
        rc, out, err = run(
            [sys.executable, str(RUNTIME), "codex"],
            env={**self.env, "SSL_CERT_FILE": str(fixture.ca)},
            input_text=json.dumps(event),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertIn("skill:docx", self.context_of(out))
        request = fixture.requests[0]
        self.assertEqual(request["path"], "/v1/messages")
        self.assertEqual(request["headers"]["x-api-key"], "fixture-key")
        self.assertEqual(request["headers"]["anthropic-version"],
                         "2023-06-01")
        payload = request["payload"]
        self.assertEqual(payload["model"], "fixture/claude")
        self.assertEqual(payload["tool_choice"],
                         {"type": "tool", "name": "select_capabilities"})
        tool = payload["tools"][0]
        self.assertEqual(tool["name"], "select_capabilities")
        self.assertIn("skill:docx", tool["input_schema"]["properties"]["ids"]["items"]["enum"])
        self.assertEqual(payload["messages"][0]["role"], "user")

    def test_redirect_is_refused(self):
        fixture = SelectorFixture([])
        self.addCleanup(fixture.stop)
        # A 302 makes urllib's no-redirect handler raise HTTPError 302.
        fixture.responses.append((302, {}))
        self.write_model({"mode": 2,
                          "endpoint": fixture.endpoint,
                          "sdk": "openai", "model": "fixture",
                          "api_key_ref": "PREFLIGHT_API_KEY"})
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "redirect-session",
            "cwd": str(REPO_DIR), "prompt": PROMPT,
        }
        rc, out, err = run(
            [sys.executable, str(RUNTIME), "codex"],
            env={**self.env, "SSL_CERT_FILE": str(fixture.ca)},
            input_text=json.dumps(event),
        )
        self.assertEqual(rc, 0)
        self.assertIn("http_302", err)
        self.assertEqual(len(fixture.requests), 1)


# ---------------------------------------------------------------------------
# Credential resolution (review 9 / 14)
# ---------------------------------------------------------------------------


class CredentialResolverTests(PreflightTestCase):
    def mode2(self, reference="PREFLIGHT_API_KEY"):
        self.write_model({"mode": 2, "endpoint": "https://openrouter.example/api/v1",
                          "sdk": "openai", "model": "provider/free",
                          "api_key_ref": reference})
        return self.module.load_model_config()

    def test_key_comes_only_from_the_ui_api_reference(self):
        config = self.mode2("CUSTOM_SELECTOR_KEY")
        self.assertEqual(config.api_key_ref, "CUSTOM_SELECTOR_KEY")
        os.environ["AGENT_ENHANCEMENTS_PREFLIGHT_API_KEY"] = "from-env"
        self.addCleanup(os.environ.pop, "AGENT_ENHANCEMENTS_PREFLIGHT_API_KEY", None)
        self.assertEqual(self.module.resolve_api_key(config), "",
                         "an environment key must never be inherited")
        self.set_keys("CUSTOM_SELECTOR_KEY", ["k-one", "k-two"])
        picked = [self.module.resolve_api_key(config) for _ in range(4)]
        self.assertEqual(sorted(set(picked)), ["k-one", "k-two"])
        self.assertNotEqual(picked[0], picked[1], "one key per prompt, round-robin")

    def test_legacy_key_file_is_not_a_runtime_source(self):
        config = self.mode2()
        self.set_keys("PREFLIGHT_API_KEY", [])
        directory = self.module.config_dir()
        directory.mkdir(parents=True, exist_ok=True)
        key_file = directory / "preflight.key"
        key_file.write_text("file-secret\n")
        key_file.chmod(0o600)
        self.assertEqual(self.module.resolve_api_key(config), "")

    def test_connection_value_cannot_supply_a_selector_key(self):
        self.mode2()
        document = json.loads(self.api_file.read_text())
        document["api_keys"].pop("PREFLIGHT_API_KEY", None)
        document["connections"] = {"PREFLIGHT_API_KEY": "fixture-connection"}
        self.api_file.write_text(json.dumps(document))

        with patch.object(self.module.OpenAICompatibleSelector, "select") as model:
            result = self.module.preflight_context("codex", PROMPT, {}, lambda *_: "legacy")
        model.assert_not_called()
        self.assertEqual(result.context, "legacy")
        self.assertEqual(result.fallback_reason, "api_key_unavailable")
        status = self.module.status_report()
        self.assertFalse(status["api_key_present"])
        self.assertEqual(status["effective_mode"], 0)
        self.assertEqual(status["diagnosis"], "api_key_unavailable")

    def test_selector_uses_endpoint_key_and_redaction_from_one_snapshot(self):
        api = self.module._api_config()
        section = {"mode": 2, "endpoint": "https://old.example/v1",
                   "sdk": "openai", "model": "fixture"}
        original = {"preflight": section, "api_keys": {
            "PREFLIGHT_API_KEY": ["first-fixture-key"], "ANOTHER_KEY": ["secret-to-mask"],
        }}
        changed = {"preflight": {**section, "endpoint": "https://new.example/v1"},
                   "api_keys": {"PREFLIGHT_API_KEY": ["second-fixture-key"]}}
        snapshots = [(original, None), (changed, None), (changed, None)]
        with patch.object(api, "read_config", side_effect=snapshots), \
             patch.object(self.module.OpenAICompatibleSelector, "select", autospec=True,
                          return_value={"decision": "abstain"}) as model:
            result = self.module.preflight_context(
                "codex", f"{PROMPT} secret-to-mask", {}, lambda *_: "legacy",
            )

        self.assertEqual(result.effective_mode, 2)
        selector, intent, _cards, _tool, _deadline = model.call_args.args
        self.assertEqual(selector.endpoint, section["endpoint"])
        self.assertEqual(selector.api_key, "first-fixture-key")
        self.assertNotIn("secret-to-mask", intent)

    def test_status_reports_mode2_custom_requires_key(self):
        # Mode 2 is custom endpoint - requires API key
        self.write_model({"mode": 2, "endpoint": "https://h.example",
                          "sdk": "openai", "model": "x"})
        # Remove the default API key to test missing key scenario
        self.set_keys("PREFLIGHT_API_KEY", [])
        report = self.module.status_report()
        self.assertEqual(report["requested_mode"], 2)
        self.assertEqual(report["effective_mode"], 0)
        self.assertIn("api_key_unavailable", report["diagnosis"])

    def test_no_secret_leaks_into_status_report(self):
        config = self.mode2()
        self.set_keys("PREFLIGHT_API_KEY", ["super-secret"])
        report = json.dumps(self.module.status_report())
        self.assertIn("api_key_present", report)
        self.assertNotIn("super-secret", report)
        self.set_keys("PREFLIGHT_API_KEY", [])
        report = self.module.status_report()
        self.assertFalse(report["api_key_present"])


# ---------------------------------------------------------------------------
# Opt-in live model check (mirrors AE_MCP_NETWORK_TESTS)
# ---------------------------------------------------------------------------


class LiveModelTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("AE_PREFLIGHT_LIVE") == "1",
        "set AE_PREFLIGHT_LIVE=1 (and configure ui.api.json preflight mode 2 + key) "
        "for live selector calls")
    def test_live_selection_or_abstain(self):
        module = load_module("adaptive_preflight_live",
                             SCRIPTS / "adaptive_preflight.py")
        config = module.load_model_config()
        self.assertEqual(config.mode, 2,
                         "live check needs ui.api.json preflight mode 2")
        selector, _secret = module._make_selector(config, module._read_model_snapshot()[1])
        intent = module.prepare_intent(PROMPT, None)
        cards = module.retrieve_candidates(intent, "codex")
        ids = [card["id"] for card in cards]
        arguments = selector.select(intent, cards,
                                    module.selection_tool_definition(ids),
                                    module.Deadline(8.0))
        selection = module.parse_selection(arguments, ids)
        self.assertIn(selection.decision, ("selected", "abstain"))
        if selection.decision == "selected":
            items, unmet = module.build_package(selection)
            self.assertEqual(unmet, [])
            self.assertTrue(items)

if __name__ == "__main__":
    unittest.main()
