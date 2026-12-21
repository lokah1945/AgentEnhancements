#!/usr/bin/env python3
"""Regression tests for the media-area audit (ffmpeg, video, vision, arxiv,
google-news and style MCP servers).

Hermetic: temp HOME/state, fake ffmpeg/ffprobe shell scripts on PATH, stubbed
network, no real media binaries needed.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from helpers import REPO_DIR

SERVERS_DIR = REPO_DIR / "unified-integration" / "mcp-servers"

FAKE_FFMPEG = r"""#!/bin/sh
# Records argv, then behaves like ffmpeg: writes the last argument.
echo "$*" >> "$FAKE_LOG"
case "$FAKE_MODE" in
  fail) echo boom >&2; exit 1;;
  latin1) printf 'title : caf\351\n' >&2;;
  copyfail)
    case "$*" in *"-c:a copy"*) echo "Could not write header" >&2; exit 1;; esac;;
esac
for last; do :; done
echo data > "$last"
"""

FAKE_FFPROBE = r"""#!/bin/sh
echo "${FAKE_DURATION:-10.0}"
"""


def setUpModule():
    global _directory, _environment
    _directory = tempfile.TemporaryDirectory(prefix="ae-test-audit-media-")
    root = Path(_directory.name)
    _environment = patch.dict(os.environ, {
        "AGENT_ENHANCEMENTS_API_FILE": str(root / "no-credentials.json"),
        "AGENT_MEMORY_ROOT": str(root / "memory"),
        "AE_FFMPEG_ALLOWED_ROOTS": "",
    })
    _environment.start()


def tearDownModule():
    _environment.stop()
    _directory.cleanup()


def load_server(slug: str):
    spec = importlib.util.spec_from_file_location(
        f"audit_media_{slug.replace('-', '_')}", SERVERS_DIR / slug / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeBinaries(unittest.TestCase):
    """Base: temp dir with fake ffmpeg/ffprobe first on PATH."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ae-audit-media-")).resolve()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for name, body in (("ffmpeg", FAKE_FFMPEG), ("ffprobe", FAKE_FFPROBE)):
            script = bindir / name
            script.write_text(body)
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "calls.log"
        env = patch.dict(os.environ, {
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(self.log), "FAKE_MODE": "", "FAKE_DURATION": "10.0",
            "AE_FFMPEG_ALLOWED_ROOTS": str(self.tmp)})
        env.start()
        self.addCleanup(env.stop)
        self.src = self.tmp / "src.mp4"
        self.src.write_bytes(b"x")

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


class TestFfmpegMcp(FakeBinaries):
    def setUp(self):
        super().setUp()
        self.mod = load_server("ffmpeg-mcp")

    def test_ffmpeg_never_reads_the_gateway_stdin(self):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"], seen["kwargs"] = cmd, kwargs
            return MagicMock(returncode=0, stderr="")

        with patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            self.mod._run(["ffmpeg", "-y", "-i", "a", "b"])
        self.assertIn("-nostdin", seen["cmd"])
        self.assertEqual(seen["cmd"][-3:], ["-i", "a", "b"])
        self.assertIs(seen["kwargs"]["stdin"], subprocess.DEVNULL)

    def test_ffprobe_calls_do_not_inherit_stdin(self):
        stdins = []

        def fake_run(cmd, **kwargs):
            stdins.append(kwargs.get("stdin"))
            return MagicMock(returncode=0, stdout="{}", stderr="")

        with patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            self.mod._media_duration(self.src)
            self.mod.TOOLS["probe"](str(self.src))
        self.assertEqual(stdins, [subprocess.DEVNULL, subprocess.DEVNULL])

    def test_non_utf8_stderr_does_not_raise(self):
        os.environ["FAKE_MODE"] = "latin1"
        out = self.tmp / "cut.mp4"
        result = self.mod.TOOLS["cut"](str(self.src), 0.0, 1.0, str(out))
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(out.is_file())

    def test_non_finite_seconds_rejected(self):
        self.assertIsNone(self.mod._duration_seconds(float("nan")))
        self.assertIsNone(self.mod._duration_seconds("inf"))
        out = self.tmp / "o.mp4"
        for bad in (float("nan"), float("inf")):
            self.assertIn("error", self.mod.TOOLS["cut"](str(self.src), bad, 5.0, str(out)))
            self.assertIn("error", self.mod.TOOLS["thumbnail"](str(self.src), bad, str(out)))
        self.assertEqual(self.calls(), [])

    def test_bad_paths_are_tool_errors(self):
        for bad in ("a\0b", "~nosuchuser_audit_media/x"):
            with self.subTest(path=bad):
                self.assertIn("error", self.mod.TOOLS["probe"](bad))
                self.assertIn("error", self.mod.TOOLS["cut"](str(self.src), 0, 1, bad))

    def test_transcode_retries_audio_when_copy_does_not_fit(self):
        os.environ["FAKE_MODE"] = "copyfail"
        out = self.tmp / "t.mp4"
        result = self.mod.TOOLS["transcode"](str(self.src), "libx264", str(out))
        self.assertTrue(result.get("ok"), result)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("-c:a copy", calls[0])
        self.assertIn("-c:a aac", calls[1])

    def test_transcode_failure_reports_first_error_and_keeps_output(self):
        os.environ["FAKE_MODE"] = "fail"
        out = self.tmp / "keep.mp4"
        out.write_bytes(b"good")
        result = self.mod.TOOLS["transcode"](str(self.src), "libx264", str(out))
        self.assertIn("error", result)
        self.assertEqual(out.read_bytes(), b"good")

    def test_transcode_timeout_is_not_retried(self):
        def timed_out(cmd, **_kwargs):
            raise subprocess.TimeoutExpired(cmd, 300)

        with patch.object(self.mod.subprocess, "run", side_effect=timed_out) as run:
            result = self.mod.TOOLS["transcode"](
                str(self.src), "libx264", str(self.tmp / "t.mp4"))
        self.assertIn("timed out", result["error"])
        self.assertEqual(run.call_count, 1)


class TestVideoMcp(FakeBinaries):
    def setUp(self):
        super().setUp()
        self.mod = load_server("video-mcp")
        made = self.mod.TOOLS["timeline"]("tl", [
            {"path": str(self.src), "start": 0, "end": 2, "text": "hi"},
            {"path": str(self.src), "start": 1, "end": 3}])
        self.assertTrue(made.get("ok"), made)

    def test_render_does_not_read_stdin_and_tolerates_non_utf8(self):
        os.environ["FAKE_MODE"] = "latin1"
        out = self.tmp / "out.mp4"
        result = self.mod.TOOLS["render"]("tl", str(out))
        self.assertTrue(result.get("ok"), result)
        ffmpeg_calls = [c for c in self.calls() if "-filter_complex" in c]
        self.assertEqual(len(ffmpeg_calls), 1)
        self.assertIn("-nostdin", ffmpeg_calls[0])
        seen = {}

        def fake_run(cmd, **kwargs):
            seen.update(kwargs)
            return MagicMock(returncode=0, stderr="")

        with patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            self.mod.TOOLS["render"]("tl", str(out))
        self.assertIs(seen["stdin"], subprocess.DEVNULL)

    def test_failed_render_keeps_previous_file_and_leaves_no_staging(self):
        out = self.tmp / "out.mp4"
        out.write_bytes(b"earlier good render")
        os.environ["FAKE_MODE"] = "fail"
        result = self.mod.TOOLS["render"]("tl", str(out))
        self.assertIn("error", result)
        self.assertEqual(out.read_bytes(), b"earlier good render")
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".video-")], [])

    def test_timeout_keeps_previous_file(self):
        out = self.tmp / "out.mp4"
        out.write_bytes(b"earlier good render")

        def timed_out(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"partial")
            raise subprocess.TimeoutExpired(cmd, 600)

        with patch.object(self.mod.subprocess, "run", side_effect=timed_out):
            result = self.mod.TOOLS["render"]("tl", str(out))
        self.assertIn("timed out", result["error"])
        self.assertEqual(out.read_bytes(), b"earlier good render")
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".video-")], [])

    def test_clip_beyond_source_duration_is_rejected(self):
        os.environ["FAKE_DURATION"] = "1.5"
        out = self.tmp / "late.mp4"
        self.mod.TOOLS["timeline"]("late", [
            {"path": str(self.src), "start": 100, "end": 104}])
        result = self.mod.TOOLS["render"]("late", str(out))
        self.assertIn("beyond", result.get("error", ""))
        self.assertFalse(out.exists())

    def test_clip_end_is_clamped_and_real_total_reported(self):
        os.environ["FAKE_DURATION"] = "1.5"
        result = self.mod.TOOLS["render"]("tl", str(self.tmp / "clamp.mp4"))
        self.assertTrue(result.get("ok"), result)
        # clip 1: 0..min(2,1.5); clip 2: 1..min(3,1.5)
        self.assertEqual(result["total_s"], 2.0)

    def test_output_may_not_overwrite_a_source_clip(self):
        result = self.mod.TOOLS["render"]("tl", str(self.src))
        self.assertIn("error", result)
        self.assertEqual(self.src.read_bytes(), b"x")


class TestStyleMcp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_server("style-mcp")

    def test_rule_of_three_is_linear_on_long_words(self):
        for text in ("a" * 200_000, "a-" * 100_000, "\n" * 199_999 + "x",
                     "— " * 100_000):
            started = time.monotonic()
            self.mod.TOOLS["score"](text)
            self.assertLess(time.monotonic() - started, 5.0)

    def test_rule_of_three_still_detected(self):
        findings = self.mod.TOOLS["score"]("We use apples, pears, and plums here.")["findings"]
        self.assertEqual([f["pattern"] for f in findings], ["rule-of-three"])

    def test_fillers_with_comma_leave_no_stray_comma(self):
        result = self.mod.TOOLS["rewrite"](
            "Needless to say, it works. In conclusion, yes. Fine, in conclusion, ok.")
        self.assertEqual(result["text"], "It works. Yes. Fine, ok.")

    def test_sentence_start_stays_capitalised(self):
        result = self.mod.TOOLS["rewrite"](
            "It is important to note that the sky is blue. In the realm of AI, hi. "
            "Delve into X.")
        self.assertEqual(result["text"], "The sky is blue. In AI, hi. Examine X.")

    def test_em_dash_pattern_matches_the_real_character(self):
        def names(text):
            return [f["pattern"] for f in self.mod.TOOLS["score"](text)["findings"]]
        self.assertIn("em-dash-overflow", names("a — b — c"))
        self.assertNotIn("em-dash-overflow", names("a — b"))
        self.assertNotIn("em-dash-overflow", names("a---b"))


class TestVisionMcp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_server("vision-mcp")
        cls.tmp = Path(tempfile.mkdtemp(prefix="ae-audit-vision-")).resolve()
        from PIL import Image
        cls.Image = Image
        cls.png = cls.tmp / "x.dat"
        Image.new("RGB", (40, 30), (10, 20, 30)).save(cls.png, format="PNG")
        cls.big = cls.tmp / "big.png"
        Image.new("L", (200, 100), 7).save(cls.big)

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["rm", "-rf", str(cls.tmp)])

    def setUp(self):
        env = patch.dict(os.environ, {"AE_FFMPEG_ALLOWED_ROOTS": str(self.tmp)})
        env.start()
        self.addCleanup(env.stop)

    def test_tmp_root_is_resolved(self):
        real_path = Path

        with tempfile.TemporaryDirectory(prefix="ae-audit-vision-root-") as raw:
            base = real_path(raw).resolve()
            (base / "real").mkdir()
            (base / "link").symlink_to(base / "real", target_is_directory=True)
            (base / "link" / "i.png").write_bytes(self.png.read_bytes())

            def fake_path(*parts):
                return real_path(base / "link") if parts == ("/tmp",) else real_path(*parts)

            fake_path.cwd = real_path.cwd
            with patch.object(self.mod, "Path", fake_path):
                _p, _d, err = self.mod._load_image(str(base / "link" / "i.png"))
        self.assertIsNone(err, err)

    def test_pixel_bomb_is_refused_before_decoding(self):
        with patch.object(self.mod, "MAX_PIXELS", 1000):
            result = self.mod.TOOLS["compare"](str(self.big), str(self.big))
            self.assertIn("downscale", result.get("error", ""))
            result = self.mod.TOOLS["describe"](str(self.big))
            self.assertIn("downscale", result.get("error", ""))
        self.assertIn("similarity", self.mod.TOOLS["compare"](str(self.big), str(self.big)))

    def test_describe_reports_real_format_not_extension(self):
        with patch.object(self.mod, "cloud_available", return_value=False):
            result = self.mod.TOOLS["describe"](str(self.png))
        self.assertEqual(result["mode"], "basic_metadata")
        self.assertEqual(result["format"], "PNG")

    def test_describe_sends_detail_and_validates_it(self):
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return b'{"choices": [{"message": {"content": "ok"}}]}'

        class FakeOpener:
            def open(self, request, timeout=None):
                captured["body"] = request.data
                return FakeResponse()

        with patch.object(self.mod, "cloud_available", return_value=True), \
                patch.object(self.mod, "read_config", return_value=({}, None)), \
                patch.object(self.mod, "value", side_effect=lambda k, c=None: "k" if k == "OPENAI_API_KEY" else ""), \
                patch.object(self.mod.urllib.request, "build_opener", return_value=FakeOpener()):
            result = self.mod.TOOLS["describe"](str(self.png), detail="high")
            self.assertEqual(result.get("description"), "ok", result)
            self.assertIn(b'"detail": "high"', captured["body"])
            self.assertIn("error", self.mod.TOOLS["describe"](str(self.png), detail="bogus"))

    def test_ocr_accepts_combined_languages_only(self):
        captured = []

        def fake_run(cmd, **kwargs):
            captured.append((cmd, kwargs))
            return MagicMock(returncode=0, stdout="hi\n", stderr="")

        with patch.object(self.mod.shutil, "which", return_value="/usr/bin/tesseract"), \
                patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            self.assertEqual(self.mod.TOOLS["ocr"](str(self.png), "eng+fra")["text"], "hi")
            for bad in ("eng+", "+eng", "eng;rm", "", "eng+fr a"):
                self.assertIn("error", self.mod.TOOLS["ocr"](str(self.png), bad), bad)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0][-1], "eng+fra")

    def test_bad_paths_are_tool_errors(self):
        for bad in ("a\0b", "~nosuchuser_audit_media/x.png"):
            self.assertIn("error", self.mod.TOOLS["ocr"](bad))


FEED = ("<feed xmlns='http://www.w3.org/2005/Atom'><entry><id>http://arxiv.org/abs/2401.00001v1</id>"
        "<title>T</title></entry></feed>")
RSS = "<rss><channel><item><title>t</title><link>l</link></item></channel></rss>"


class _Resp:
    def __init__(self, body: bytes | Exception):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


class _NetworkBase:
    slug = ""

    def setUp(self):
        self.mod = load_server(self.slug)
        self.cache = tempfile.TemporaryDirectory(prefix="ae-audit-cache-")
        self.addCleanup(self.cache.cleanup)
        patcher = patch.object(self.mod, "CACHE_DIR", Path(self.cache.name) / "c")
        patcher.start()
        self.addCleanup(patcher.stop)

    def urlopen(self, *bodies):
        return patch.object(self.mod.urllib.request, "urlopen",
                            side_effect=[_Resp(b) for b in bodies])


class TestArxivMcp(_NetworkBase, unittest.TestCase):
    slug = "arxiv-mcp"

    def test_bad_response_is_not_cached(self):
        with self.urlopen(b"<html>rate limited</html>", FEED.encode()) as opener:
            first = self.mod.TOOLS["search"]("x")
            second = self.mod.TOOLS["search"]("x")
        self.assertIn("error", first)
        self.assertEqual(second["count"], 1)
        self.assertEqual(opener.call_count, 2)

    def test_good_response_is_cached(self):
        with self.urlopen(FEED.encode()) as opener:
            self.mod.TOOLS["search"]("y")
            self.mod.TOOLS["search"]("y")
        self.assertEqual(opener.call_count, 1)

    def test_empty_feed_is_not_cached(self):
        empty = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        with self.urlopen(empty, FEED.encode()) as opener:
            self.assertEqual(self.mod.TOOLS["search"]("z")["count"], 0)
            self.assertEqual(self.mod.TOOLS["search"]("z")["count"], 1)
        self.assertEqual(opener.call_count, 2)

    def test_transport_and_decode_errors_keep_tool_shape(self):
        import http.client
        for exc in (ConnectionResetError("reset"), http.client.IncompleteRead(b"p"),
                    http.client.RemoteDisconnected("closed")):
            with self.subTest(error=type(exc).__name__), self.urlopen(exc):
                result = self.mod.TOOLS["search"](f"q-{type(exc).__name__}")
                self.assertIn(type(exc).__name__, result["error"])
        with self.urlopen(b"\xff\xfe bad"):
            result = self.mod.TOOLS["search"]("badbytes")
        self.assertIn("error", result)

    def test_fetch_rejects_trailing_newline(self):
        with patch.object(self.mod, "_fetch", side_effect=AssertionError("network")):
            self.assertIn("error", self.mod.TOOLS["fetch"]("2401.00001\n"))
            self.assertIn("error", self.mod.TOOLS["fetch"](None))

    def test_cache_failures_do_not_fail_the_tool(self):
        with patch.object(self.mod, "_cache_put", side_effect=PermissionError("ro")), \
                self.urlopen(FEED.encode()):
            self.assertEqual(self.mod.TOOLS["search"]("ro")["count"], 1)
        key = "k" * 24
        self.mod.CACHE_DIR.mkdir(parents=True)
        (self.mod.CACHE_DIR / f"{key}.xml").write_bytes(b"\xff\xfe")
        self.assertIsNone(self.mod._cache_get(key))

    def test_expired_entries_are_pruned_on_write(self):
        self.mod.CACHE_DIR.mkdir(parents=True)
        old = self.mod.CACHE_DIR / "old.xml"
        old.write_text("x")
        past = time.time() - self.mod.CACHE_TTL - 10
        os.utime(old, (past, past))
        self.mod._cache_put("new", FEED)
        self.assertFalse(old.exists())
        self.assertTrue((self.mod.CACHE_DIR / "new.xml").exists())


class TestGoogleNewsMcp(_NetworkBase, unittest.TestCase):
    slug = "google-news-mcp"

    def test_bad_response_is_not_cached(self):
        with self.urlopen(b"<html>consent</html>", RSS.encode()) as opener:
            first = self.mod.TOOLS["top"]("ai")
            second = self.mod.TOOLS["top"]("ai")
        self.assertIn("error", first)
        self.assertEqual(second["count"], 1)
        self.assertEqual(opener.call_count, 2)

    def test_good_response_is_cached_and_cache_failure_is_ignored(self):
        with self.urlopen(RSS.encode()) as opener:
            self.mod.TOOLS["top"]("ok")
            self.mod.TOOLS["top"]("ok")
        self.assertEqual(opener.call_count, 1)
        with patch.object(self.mod, "_cache_put", side_effect=OSError("full")), \
                self.urlopen(RSS.encode()):
            self.assertEqual(self.mod.TOOLS["top"]("nocache")["count"], 1)

    def test_non_utf8_cache_entry_is_a_miss(self):
        self.mod.CACHE_DIR.mkdir(parents=True)
        (self.mod.CACHE_DIR / ("k" * 24 + ".xml")).write_bytes(b"\xff\xfe")
        self.assertIsNone(self.mod._cache_get("k" * 24))


if __name__ == "__main__":
    unittest.main()
