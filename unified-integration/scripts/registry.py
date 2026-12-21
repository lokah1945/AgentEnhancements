#!/usr/bin/env python3
"""Unified capability registry for AgentEnhancements.

Builds and queries ONE mapping across everything the project ships:

  - skills       (the aggregated unified index, all sources)
  - plugins      (the curated external plugin catalog)
  - mcp          (the MCP server roadmap)
  - capability   (built-ins: memory, compression, dispatch, launcher, linking)

After a single install, any agent can map a natural-language task to the
exact skills, plugins and MCP servers it needs through this tool - no
per-component installation or discovery required.

Usage:
  python3 registry.py build [--out PATH] [--quiet]
  python3 registry.py search "<query>" [--type skill|plugin|mcp|capability]
                                         [--limit N] [--catalog] [--json]
  python3 registry.py map "<task description>" [--limit N] [--json]
  python3 registry.py show <name-or-id> [--json]
  python3 registry.py stats [--json]
  python3 registry.py list [--type T] [--source S] [--json]

The generated registry is committed at
unified-integration/skills/agent-registry.json and rebuilt by setup.sh.
"""

import json
import os
import re
import shlex
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
UNIFIED_DIR = SCRIPT_DIR.parent
REPO_ROOT = UNIFIED_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from context_budget import (  # noqa: E402
    MAX_DETAIL_PAGE,
    MAX_SEARCH_CARDS,
    MAX_SEARCH_PAGE,
    approx_tokens,
    clamp_to_budget,
)

SKILLS_INDEX = UNIFIED_DIR / "skills" / "all-skills.json"
REGISTRY_OUT = UNIFIED_DIR / "skills" / "agent-registry.json"
CATALOG_JSON = REPO_ROOT / "plugin-catalog" / "catalog.json"
MCP_JSON = REPO_ROOT / "plugin-catalog" / "mcp-servers.json"

# Common English/Indonesian function words that pollute keyword scoring.
STOP_WORDS = frozenset("""
a an the and or but if then for with without from this that these those of
to in on at by as is are was were be been being it its i me my we you your
he she they them do does did have has had will would can could should shall
may might must not no yes into over under about after before when where
which who whom what how why all any some more most other such only own same
so than too very just also please want wants need needs
yang dan atau dari untuk ini itu dengan agar saat ketika
tolong buatkan saya kamu kita
""".split())

# Format-family aliases: queries name the format colloquially ("make a word
# document"), while skills are named after the extension (docx). Mapping the
# colloquial token onto the canonical one makes the official document skills
# rank where they should. Keep this list small and unambiguous.
FORMAT_ALIASES = {
    "word": "docx",
    "excel": "xlsx",
    "spreadsheet": "xlsx",
    "workbook": "xlsx",
    "powerpoint": "pptx",
    "slides": "pptx",
    "deck": "pptx",
    "slide": "pptx",
    "letter": "docx",
    "surat": "docx",
    "mcp server": "mcp-builder",
    "mcp": "mcp-builder",
}

# Intent synonyms (EN<->EN, ID->EN, EN->ID-neutral): users describe goals,
# skill descriptions use domain vocabulary. Each group expands a query
# token to the others so intent-language finds domain-language. Groups are
# small and manually curated - determinism beats an embedding here.
INTENT_SYNONYM_GROUPS = [
    {"threat", "ancaman", "menace", "risk", "risiko"},
    {"paper", "papers", "literature", "literatur", "makalah", "jurnal",
     "publikasi", "publication"},
    {"launch", "launching", "luncurkan", "peluncuran", "rilis", "release",
     "people", "saying", "buzz", "sentiment", "orang", "bicarakan"},
    {"injection", "sqli", "xss", "exploit", "eksploitasi", "vulnerability",
     "celah"},
    {"clip", "highlight", "montage", "video", "rekaman", "footage"},
    {"deck", "presentation", "presentasi", "slide", "slides"},
    {"letter", "surat", "offer", "penawaran", "formal"},
    {"dashboard", "visual", "spacing", "spasi", "polish", "rapikan"},
    {"fail", "fails", "failing", "broken", "crash", "crashes", "error",
     "errors", "bug", "bugs", "debug", "debugging", "gagal", "rusak",
     "macet", "akarnya", "kerusakan"},
    {"review", "reviewing", "audit", "inspect", "examine", "periksa",
     "telaah", "review"},
    {"test", "testing", "tests", "uji", "pengujian", "tes"},
    {"refactor", "restructure", "rewrite", "rapikan", "susun"},
    {"transcribe", "transcription", "subtitle", "transkrip", "transkripsi"},
    {"summarize", "summary", "summarise", "rangkum", "ringkas"},
    {"translate", "translation", "terjemah"},
    {"design", "visual", "ui", "ux", "desain", "tampilan"},
    {"deploy", "deployment", "release", "ship", "publish", "rilis",
     "deploy"},
    {"optimize", "performance", "perf", "cepat", "optimasi"},
    {"secure", "security", "harden", "hardening", "keamanan", "aman"},
    {"document", "documentation", "docs", "dokumentasi", "dokumen"},
    {"learn", "study", "understand", "explain", "pelajari", "paham",
     "jelaskan"},
    {"plan", "planning", "roadmap", "rencana", "perencanaan"},
    {"note", "remember", "recall", "catat", "ingat", "catatan"},
    {"decide", "decided", "decision", "decisions", "keputusan", "putuskan"},
    {"model", "modeling", "modelling", "pemodelan", "modeling"},
    {"compress", "shrink", "reduce", "kecilkan", "kompres"},
    {"cut", "trim", "clip", "potong", "segment", "segmen", "rekaman",
     "recording", "video"},
    {"product", "produk", "spec", "spesifikasi", "greenfield", "scratch",
     "dari nol"},
    {"backlog", "issue", "issues", "tiket", "tickets", "github"},
    {"compare", "diff", "comparison", "bandingkan", "perbandingan"},
    {"build", "create", "make", "generate", "buat", "buatkan", "bangun"},
    {"fix", "repair", "patch", "perbaiki", "perbaikan"},
]

_INTENT_SYNONYMS: Dict[str, frozenset] = {}
for _group in INTENT_SYNONYM_GROUPS:
    for _word in _group:
        _INTENT_SYNONYMS[_word] = frozenset(_group)

# Minimum score for a card to be worth showing. Below this, the search
# abstains (honest no-match) instead of surfacing noise - the difference
# between discovery and keyword spam (mandate §12: at least 90% of
# negative intents must not load detail).
CARD_MIN_SCORE = 5

# Verbs that appear in thousands of skill descriptions. Alone, they name
# generic actions, not capabilities ("write a haiku", "translate good
# morning"); a query whose original tokens are all in this set abstains
# rather than emitting a noise card. With any domain noun present, the
# query searches normally.
GENERIC_ACTION_WORDS = frozenset("""
write writing writes summarize summarise summary translate translation
create creating make making build building generate generating learn
learning explain explaining recommend recommending suggest name naming
say saying tell telling ask asking know knowing find finding get getting
buat buatkan bangun tulis rangkum terjemah jelaskan sarankan cari tahu
sebut mengapa kenapa apa siapa kapan dimana berapa banyak sedikit
""".split())

# Formatting/layout nouns name document anatomy, not domains: alone they
# cannot trigger the hyphenated-name phrase bonus ("paragraph"-optimizer
# for "summarize the plot of Hamlet in one paragraph").
LAYOUT_NOUNS = frozenset("""
paragraph paragraphs page pages line lines word words sentence sentences
chapter chapters plot story text file folder list item table row column
halaman paragraf baris kata kalimat bab teks berkas folder daftar tabel
""".split())

# Direct translations keep the evidence strength of the original term.
# These are vocabulary normalizations, not intent-to-capability rules.
LEXICAL_ALIASES = {
    "arsitektur": "architecture",
    "graf": "graph",
    "pengetahuan": "knowledge",
    "entitas": "entities",
    "hubungan": "relationships",
}

# Sources that link-skills.sh activates natively by default. Keep in sync
# with DEFAULT_SOURCES in link-skills.sh.
DEFAULT_NATIVE_SOURCES = ("Superpowers", "task-observer")

# Host eligibility constants - host identifiers from native-integration.py
SUPPORTED_HOSTS = ("claude-code", "codex", "opencode", "hermes")

# Current host detection (set by runtime or CLI)
_CURRENT_HOST: Optional[str] = None


def set_current_host(host: Optional[str]) -> None:
    """Set the current host for host-scoped filtering."""
    global _CURRENT_HOST
    if host is not None and host not in SUPPORTED_HOSTS:
        raise ValueError(f"Unsupported host: {host}. Supported: {SUPPORTED_HOSTS}")
    _CURRENT_HOST = host


def get_current_host() -> Optional[str]:
    """Get the current host for host-scoped filtering."""
    return _CURRENT_HOST

BUILT_IN_CAPABILITIES = [
    {
        "id": "capability:memory",
        "type": "capability",
        "name": "memory",
        "description": "Persistent cross-session memory backed by SQLite "
                       "(parameterized queries). Save, load and list memories "
                       "for any agent.",
        "keywords": ["memory", "remember", "preference", "recall", "persist",
                     "session", "context", "decided", "decision", "keputusan",
                     "catat", "note"],
        "usage": 'python3 {unified}/scripts/memory.py <agent> save|load|list ["key" ["value"]]',
        "automatic": "Claude Code and Codex lifecycle hooks; OpenCode 2 server plugin",
    },
    {
        "id": "capability:compression",
        "type": "capability",
        "name": "compression",
        "description": "Context compression for long transcripts (headroom "
                       "binary or pure-Python fallback).",
        "keywords": ["compress", "token", "budget", "context", "long",
                     "transcript", "summarize", "log", "logs", "dump",
                     "huge", "shrink", "kecilkan", "terlalu", "besar"],
        "usage": "{unified}/compression/compress.sh <file> <auto|code|logs|json|markdown|generic>",
        "automatic": "none (invoke explicitly)",
    },
    {
        "id": "capability:skills-loader",
        "type": "capability",
        "name": "skills-loader",
        "description": "Keyword search over the full skills index and on-demand "
                       "loading of any SKILL.md.",
        "keywords": ["find", "search", "skill", "load", "catalog", "match"],
        "usage": 'python3 {unified}/scripts/load-skills.py <agent> "<task description>"',
        "automatic": "referenced from every agent instruction file",
    },
    {
        "id": "capability:dispatcher",
        "type": "capability",
        "name": "dispatch",
        "description": "Natural-language routing to a catalog plugin or "
                       "orchestrator tier (docs/ROUTER_POLICY.md).",
        "keywords": ["route", "dispatch", "orchestrate", "choose", "plan"],
        "usage": 'bash {unified}/scripts/dispatch.sh --dry-run "<task>"',
        "automatic": "none (invoke explicitly)",
    },
    {
        "id": "capability:native-linking",
        "type": "capability",
        "name": "link-skills",
        "description": "Symlink registry skills into ~/.claude/skills/ and "
                       "~/.agents/skills/ so Agent Skills compatible harnesses "
                       "discover them automatically at runtime.",
        "keywords": ["link", "activate", "native", "symlink", "discover",
                     "auto", "install"],
        "usage": "bash {unified}/scripts/link-skills.sh [--set <source>|all|<name>] [--status] [--unlink]",
        "automatic": "default curated set linked by setup.sh",
    },
    {
        "id": "capability:launcher",
        "type": "capability",
        "name": "launch-agent",
        "description": "Launch any detected agent with the enhancement "
                       "environment (memory init, standard env vars).",
        "keywords": ["launch", "start", "run", "agent", "cli"],
        "usage": "{unified}/launch-agent.sh <agent> [args...]",
        "automatic": "agent-enhanced <agent> when /usr/local/bin is writable",
    },
    {
        "id": "capability:registry",
        "type": "capability",
        "name": "registry",
        "description": "This tool: map a task to skills, plugins, MCP servers "
                       "and built-in capabilities in one query.",
        "keywords": ["map", "mapping", "registry", "index", "capability",
                     "what", "which"],
        "usage": 'python3 {unified}/scripts/registry.py map "<task description>"',
        "automatic": "referenced from every agent instruction file",
    },
    {
        "id": "capability:task-observer",
        "type": "capability",
        "name": "task-observer",
        "description": "Ambient skill-usage observation (vendored "
                       "rebelytics/one-skill-to-rule-them-all, CC-BY-4.0): "
                       "logs user corrections and methodology evidence to a "
                       "persistent workspace, reviews them, and stages skill "
                       "updates for explicit approval. Observations are "
                       "semantic and agent-authored; raw tool payloads are "
                       "never recorded.",
        "keywords": ["observe", "observation", "improve", "skill", "correction",
                     "feedback", "review", "learn", "note", "noted", "catat",
                     "koreksi", "perbaiki"],
        "usage": 'python3 {unified}/scripts/task-observer.py '
                 "status|log|lookup|review|stage|promote|rollback|disable|enable",
        "automatic": "SessionStart bootstrap via the shared lifecycle runtime; "
                     "bundle natively linked by default",
    },
]


_DIRECTORY_PREFIX = re.compile(r"(?<![\w:/])(?:[A-Za-z]:[\\/]|(?:~|\.\.?)?/)(?:[\w.+@%-]+[\\/])+")


# Scoring cost is O(skills x distinct tokens); an unbounded paste (stack trace,
# log) would stall the 10 s UserPromptSubmit hook. Match adaptive_preflight.
MAX_QUERY_CHARS = 2000
MAX_QUERY_TOKENS = 64


def _bounded_query(query: str) -> Tuple[str, List[str]]:
    """Return (query text, distinct ordered tokens) with bounded size."""
    text = _DIRECTORY_PREFIX.sub("", (query or "")[:MAX_QUERY_CHARS])
    tokens = list(dict.fromkeys(_tokenize(text)))[:MAX_QUERY_TOKENS]
    return text, tokens


def _tokenize(text: str) -> List[str]:
    """Lowercase word tokens for scoring, minus stop words."""
    normalized = re.sub(r"\bperangkat\s+lunak\b", "software", (text or "").casefold())
    return [LEXICAL_ALIASES.get(t, t) for t in re.findall(r"[a-z0-9]+", normalized)
            if t not in STOP_WORDS]


def _atomic_write_text(path: Path, text: str) -> None:
    """Write via a same-directory temp file and os.replace so concurrent
    readers never observe a truncated or partial file."""
    if path.is_symlink():
        path = path.resolve()
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_name, path.stat().st_mode & 0o777)
        except OSError:
            os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: Any) -> Any:
    """Read a JSON file, returning default when missing or invalid."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return default
    # Every caller expects a JSON object; a damaged file that parses to a
    # list/scalar must not crash discovery.
    return data if isinstance(data, dict) else default


def _dict_items(value: Any) -> List[Dict[str, Any]]:
    """Only the dict members of a list value; anything else yields nothing."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _list_field(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def load_skill_entries() -> List[Dict[str, Any]]:
    """Skill entries derived from the unified skills index."""
    index = _read_json(SKILLS_INDEX, {})
    entries: List[Dict[str, Any]] = []
    for skill in _dict_items(index.get("skills")):
        name = skill.get("name") or ""
        if not name:
            continue
        source = skill.get("source") or ""
        entries.append({
            "id": f"skill:{name}",
            "type": "skill",
            "name": name,
            "source": source,
            "category": skill.get("category", "general"),
            "description": skill.get("description", ""),
            "when_to_use": skill.get("when_to_use", ""),
            "tags": _list_field(skill.get("tags")),
            "path": skill.get("path", ""),
            "source_path": skill.get("source_path", ""),
            "natively_linked_by_default": source in DEFAULT_NATIVE_SOURCES,
            # Only the label a card must show; absent means not offensive.
            **({"risk": "offensive"} if skill.get("risk") == "offensive" else {}),
            "activation": (
                "natively linked into ~/.claude/skills and ~/.agents/skills "
                "by setup.sh / link-skills.sh"
                if source in DEFAULT_NATIVE_SOURCES
                else "on-demand via the skills loader"
            ),
        })
    return entries


def load_plugin_entries(host: Optional[str] = None) -> List[Dict[str, Any]]:
    """Plugin entries derived from the curated plugin catalog.

    If host is provided, filters plugins by host_eligibility.
    """
    catalog = _read_json(CATALOG_JSON, {})
    entries: List[Dict[str, Any]] = []
    current_host = host or get_current_host()

    for plugin in _dict_items(catalog.get("skills")):
        name = plugin.get("name") or plugin.get("slug") or ""
        if not name:
            continue

        # Host eligibility filtering
        host_eligibility = plugin.get("host_eligibility", SUPPORTED_HOSTS)
        if not isinstance(host_eligibility, list):
            host_eligibility = SUPPORTED_HOSTS
        if current_host and current_host not in host_eligibility:
            continue

        # Provenance object
        source_url = plugin.get("source_url")
        source_url = source_url if isinstance(source_url, str) else ""
        url_parts = source_url.rstrip("/").split("/")
        provenance = plugin.get("provenance", {
            "type": "external-plugin",
            "vendor": url_parts[-2] if len(url_parts) >= 2 else "unknown",
            "license": plugin.get("source_license", ""),
            "upstream_url": plugin.get("source_url", ""),
            "vendored": plugin.get("vendored", False)
        })

        entries.append({
            "id": f"plugin:{plugin.get('slug', name)}",
            "type": "plugin",
            "name": name,
            "slug": plugin.get("slug", ""),
            "source": "plugin-catalog",
            "category": plugin.get("category", ""),
            "status": plugin.get("status", ""),
            "description": ", ".join(str(k) for k in _list_field(plugin.get("trigger_keywords"))),
            "trigger_keywords": _list_field(plugin.get("trigger_keywords")),
            "best_for": _list_field(plugin.get("best_for")),
            "path": plugin.get("guide_path", ""),
            "source_url": plugin.get("source_url", ""),
            "vendored": plugin.get("vendored", False),
            "mcp_servers": _list_field(plugin.get("mcp_servers")),
            "activation": "load the SKILL.md integration guide on demand",
            "is_guide_only": plugin.get("is_guide_only", True),
            "host_eligibility": host_eligibility,
            "provenance": provenance,
        })
    return entries


def load_mcp_entries() -> List[Dict[str, Any]]:
    """MCP server entries derived from the roadmap file."""
    from api_config import BUILTINS
    roadmap = _read_json(MCP_JSON, {})
    entries: List[Dict[str, Any]] = []
    for server in _dict_items(roadmap.get("servers")):
        sid = server.get("id") or ""
        if not sid:
            continue
        entries.append({
            "id": f"mcp:{sid}",
            "type": "mcp",
            "name": sid,
            "source": "plugin-catalog/mcp-servers.json",
            "priority": server.get("priority", ""),
            "category": server.get("category", ""),
            "description": server.get("purpose", ""),
            "command": " ".join([server.get("command", "")] + server.get("args", [])),
            "env_required": server.get("env_required", []),
            "env_optional": server.get("env_optional", []),
            # Any one of these references suffices (search-mcp providers).
            **({"env_any_of": server["env_any_of"]} if server.get("env_any_of") else {}),
            "for_plugins": server.get("for_plugins", []),
            "status": server.get("status", "roadmap"),
            "path": "plugin-catalog/mcp-servers.json",
            "activation": ("loaded automatically by the native agent-enhancements gateway; ui.api.json controls cloud availability"
                           if server.get("status") == "built" and sid in BUILTINS else
                           "hidden until an installed command and required references are configured in ui.api.json"),
        })
    return entries


def usable_entries(entries: List[Dict[str, Any]], host: Optional[str] = None) -> List[Dict[str, Any]]:
    """Hide unconfigured MCPs from agent-facing search/map/list results."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ae_registry_api", UNIFIED_DIR / "scripts/api_config.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    config, _ = api.read_config()
    return [entry for entry in entries if entry["type"] != "mcp"
            or api.server_state(_mcp_config_id(entry), config)["visible"]]


def load_capability_entries() -> List[Dict[str, Any]]:
    """Built-in capability entries (static descriptors)."""
    entries = []
    for cap in BUILT_IN_CAPABILITIES:
        entry = dict(cap)
        entry["usage"] = entry["usage"].format(unified=shlex.quote(str(UNIFIED_DIR)))
        # Add provenance to built-in capabilities
        entry["provenance"] = {
            "type": "ae-builtin",
            "vendor": "AgentEnhancements",
            "license": "Apache-2.0",
            "upstream_url": "https://github.com/lokah1945/AgentEnhancements",
            "vendored": False
        }
        entries.append(entry)
    return entries


def _deduplicate_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate entries by semantic equivalence WITHIN the same type only.

    Cross-type deduplication (e.g., skill vs capability with same name) is NOT done
    because they serve different purposes (e.g., capability:dispatcher is a built-in
    AE capability, skill:dispatch is a methodology skill).
    """
    # Priority within each type: keep the first occurrence (stable)
    seen: Dict[str, Dict[str, Any]] = {}

    for entry in entries:
        name = entry.get("name", "").lower().strip()
        entry_type = entry.get("type", "")
        if not name:
            continue

        # Deduplicate within type only
        semantic_key = f"{entry_type}:{name}"

        if semantic_key not in seen:
            seen[semantic_key] = entry

    # Return deduplicated entries, preserving original order within type
    result = list(seen.values())
    return result


def load_all_entries(host: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every registry entry, skills first (primary surface).

    If host is provided, filters plugins by host_eligibility.
    Deduplicates semantically equivalent entries across types.
    """
    all_entries = (
        load_skill_entries()
        + load_plugin_entries(host)
        + load_mcp_entries()
        + load_capability_entries()
    )
    return _deduplicate_entries(all_entries)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def score_skill(entry: Dict[str, Any], weights: Dict[str, float]) -> float:
    score = 0.0
    name = (entry.get("name") or "").lower()
    desc_tokens = set(_tokenize(entry.get("description", "")))
    desc_tokens |= set(_tokenize(entry.get("when_to_use", "")))
    tags = {t.lower() for t in entry.get("tags", [])}
    name_matched = False
    name_hits = 0
    generic_confirmed = False
    for token, weight in weights.items():
        # Generic action verbs never graze a name: "write" must not rank
        # write-design-md, "translate" must not rank visa-doc-translate.
        # They confirm a domain match at most ONCE total (desc and
        # when_to_use are one field set), never accumulate synonyms.
        if token in GENERIC_ACTION_WORDS:
            if not generic_confirmed and token in desc_tokens:
                score += 0.5 * weight
                generic_confirmed = True
            continue
        alias_target = FORMAT_ALIASES.get(token)
        if not name_matched and (token == name or
                                 (alias_target and alias_target == name)):
            # Full-name/alias match: the entry IS this capability family;
            # never let multi-token grazers outrank it.
            score = max(score, 20) if weight >= 1.0 else score + 8 * weight
            name_matched = True
        elif not name_matched and name.startswith(token):
            score += 4 * weight
        elif not name_matched and token in name:
            # Word-boundary only: "rain" must not graze "constraint".
            parts = name.split("-")
            if any(token == part or token in part.split() for part in parts):
                score += 3 * weight
                name_hits += 1
        if token in tags:
            score += 2 * weight
        if token in desc_tokens:
            score += 1.5 * weight
        if alias_target and alias_target in desc_tokens:
            score += weight
    # A name carrying several query tokens (offer+letter, threat+model)
    # is a stronger signal than one grazing token in the description.
    if name_hits >= 2:
        score += 3 * name_hits
    # Domain-technical hyphenated names (protocol-reverse): one domain
    # word in the name plus the SAME domain confirmed in the entry's
    # description is a phrase match, not a graze. The confirming token
    # must differ from the name-grazing token (agency-customer-service
    # grazing "service" must not qualify via an unrelated desc word).
    elif name_hits == 1 and "-" in name:
        grazing = next(
            (t for t, w in weights.items()
             if w >= 1.0 and t in name and t not in LAYOUT_NOUNS), None
        )
        if grazing and any(
            token in desc_tokens
            for token, weight in weights.items()
            if weight >= 1.0 and token != grazing
        ):
            score += 4
    # A single grazing token in the name (write->write-design-md,
    # api->claude-api) is noise unless a description/tag field confirms
    # the domain or the match is the full name.
    if name_hits == 1 and not name_matched and score < 8:
        # Domain-technical names (protocol-reverse, firmware-analyst)
        # carry two domain words: a graze counts only when a description
        # field confirms the domain too.
        if not (re.search(r"[a-z]+-[a-z]+", name) and desc_tokens):
            score = 0
    # Curated tags and a fully matched multi-term description are evidence
    # even when a skill's short name is unrelated (e.g. a security tag).
    # Synonym expansions and generic/layout words cannot clear this floor.
    originals = {token for token, weight in weights.items() if weight >= 1.0
                 and token not in GENERIC_ACTION_WORDS and token not in LAYOUT_NOUNS}
    if originals & tags or (len(originals) >= 2 and originals <= desc_tokens):
        score = max(score, CARD_MIN_SCORE)
    # Natively linked skills are already active in every harness: prefer
    # the zero-friction capability when relevance is otherwise equal.
    if score > 0 and entry.get("natively_linked_by_default"):
        score += 3
    return score


def score_plugin(entry: Dict[str, Any], weights: Dict[str, float],
                 query_lower: str) -> float:
    score = 0.0
    name = (entry.get("name") or "").lower()
    # Expanded vocabulary: synonym tokens joined as words let a keyword
    # like "binary analysis" match a query that only said "firmware",
    # and Indonesian intents reach English keywords.
    expanded_text = query_lower + " " + " ".join(weights)
    for kw in entry.get("trigger_keywords", []):
        kw_lower = kw.lower()
        if kw_lower and re.search(r"\b" + re.escape(kw_lower) + r"\b", expanded_text):
            score += 6 if kw_lower in query_lower.split() or kw_lower in query_lower else 4
    fields = set(_tokenize(entry.get("description", "")))
    for phrase in entry.get("best_for", []):
        if isinstance(phrase, str):
            fields.update(_tokenize(phrase))
    for token, weight in weights.items():
        if token in name:
            score += 3 * weight
        if token in fields:
            score += weight
    return score


def score_mcp(entry: Dict[str, Any], weights: Dict[str, float]) -> float:
    score = 0.0
    name = (entry.get("name") or "").lower()
    fields = set(_tokenize(entry.get("description", "")))
    fields |= set(_tokenize(entry.get("category", "")))
    fields |= set(_tokenize(" ".join(entry.get("for_plugins", []))))
    for token, weight in weights.items():
        if token in name:
            score += 4 * weight
        if token in fields:
            # MCP entries have short keyword fields; a synonym hit is a
            # strong enough signal to clear the card threshold.
            score += 4 * weight
    if score > 0 and entry.get("priority") == "P0":
        score += 1
    return score


def score_capability(entry: Dict[str, Any], weights: Dict[str, float]) -> float:
    score = 0.0
    name = (entry.get("name") or "").lower()
    fields = set(_tokenize(entry.get("description", "")))
    fields |= {k.lower() for k in entry.get("keywords", [])}
    for token, weight in weights.items():
        if token in name:
            score += 5 * weight
        if token in fields:
            score += 4 * weight
    return score


def token_weights(tokens: List[str]) -> Dict[str, float]:
    """Original query tokens weigh 1.0; intent-synonym expansions 0.5.

    Expansions exist to bridge user vocabulary and domain vocabulary
    ("fails" -> "debugging"), not to outrank the words the user actually
    said. A skill matching only expansion terms is a candidate; a skill
    matching the user's own words ranks above it.
    """
    weights: Dict[str, float] = {token: 1.0 for token in tokens}
    for token in tokens:
        for synonym in _INTENT_SYNONYMS.get(token, ()):  # noqa: SIM118
            if synonym not in weights:
                weights[synonym] = 0.5
    return weights


def expand_intent(tokens: List[str]) -> List[str]:
    """Expand query tokens with their intent-synonym group.

    "fails" carries the debug/debugging family, so a skill described as
    "debugging any bug" matches a user who said "the build fails".
    Originals keep their weight; expansions act as weaker matches via
    the existing field scoring (they are appended, not substituted).
    """
    expanded = list(tokens)
    seen = set(tokens)
    for token in tokens:
        for syn in _INTENT_SYNONYMS.get(token, ()):  # noqa: SIM118
            if syn not in seen:
                expanded.append(syn)
                seen.add(syn)
    return expanded


def rank_entries(entries: List[Dict[str, Any]], query: str,
                 limit: int = 8) -> List[Tuple[int, Dict[str, Any]]]:
    """Score and rank entries against a natural-language query.

    Query tokens are expanded with intent synonyms before scoring; weak
    keyword matches stay below CARD_MIN_SCORE and are dropped, so a
    no-relevance query returns nothing instead of noise.
    """
    # Directory names describe the checkout, not the task. Keep the filename
    # and extension, which can still be useful signals for format skills.
    query, tokens = _bounded_query(query)
    query_lower = query.lower()
    if not tokens:
        return []
    weights = token_weights(tokens)
    # Generic-only queries abstain: chit-chat and small talk must not
    # produce capability cards (negative suppression target >= 90%).
    originals = [t for t, w in weights.items() if w >= 1.0]
    if originals and all(t in GENERIC_ACTION_WORDS for t in originals):
        return []
    scored = []
    for entry in entries:
        if entry["type"] == "skill":
            score = score_skill(entry, weights)
        elif entry["type"] == "plugin":
            score = score_plugin(entry, weights, query_lower)
        elif entry["type"] == "mcp":
            score = score_mcp(entry, weights)
        else:
            score = score_capability(entry, weights)
        if score >= CARD_MIN_SCORE:
            scored.append((score, entry))
    scored.sort(key=lambda pair: (-pair[0], pair[1].get("name", "")))
    return scored[:limit]


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_build(out_path: Optional[str] = None, quiet: bool = False) -> int:
    """Build agent-registry.json from the index, catalog and MCP roadmap."""
    entries = load_all_entries()
    by_type: Dict[str, int] = {}
    by_source: Dict[str, int] = {}
    for entry in entries:
        by_type[entry["type"]] = by_type.get(entry["type"], 0) + 1
        src = entry.get("source") or "built-in"
        by_source[src] = by_source.get(src, 0) + 1
    # Committed snapshots must not contain the builder's home/checkout path.
    # Live CLI queries still resolve their own absolute installation path.
    for entry in entries:
        if "usage" in entry:
            entry["usage"] = entry["usage"].replace(
                shlex.quote(str(UNIFIED_DIR)), "unified-integration"
            ).replace(str(UNIFIED_DIR), "unified-integration")
    registry = {
        "version": "1.0",
        "description": "Unified capability registry: skills, plugins, MCP "
                       "servers and built-in capabilities in one index.",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "stats": {
            "total": len(entries),
            "by_type": by_type,
            "by_source": by_source,
        },
        "default_native_sources": list(DEFAULT_NATIVE_SOURCES),
        "entries": entries,
    }
    target = Path(out_path) if out_path else REGISTRY_OUT
    target.parent.mkdir(parents=True, exist_ok=True)
    # Audit AE-14: do not rewrite the committed registry when only the
    # generated_at timestamp would change - that dirties the working tree
    # on every setup run without altering any capability data.
    try:
        previous = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if isinstance(previous, dict):
        previous_core = {k: v for k, v in previous.items() if k != "generated_at"}
        registry_core = {k: v for k, v in registry.items() if k != "generated_at"}
        if previous_core == registry_core:
            if not quiet:
                print(f"Registry unchanged ({len(entries)} entries); timestamp preserved")
                print(f"  skills={by_type.get('skill', 0)} plugins={by_type.get('plugin', 0)} "
                      f"mcp={by_type.get('mcp', 0)} capabilities={by_type.get('capability', 0)}")
            return 0
    _atomic_write_text(target, json.dumps(registry, indent=2))
    if not quiet:
        print(f"Registry built: {len(entries)} entries -> {target}")
        print(f"  skills={by_type.get('skill', 0)} plugins={by_type.get('plugin', 0)} "
              f"mcp={by_type.get('mcp', 0)} capabilities={by_type.get('capability', 0)}")
    return 0


def _skill_readiness(entry: Dict[str, Any]) -> Dict[str, str]:
    """Require a real instruction file under the same roots as preflight.

    Vendored source files remain readable before aggregation. A native
    name only means loaded when it resolves to this entry's real file.
    """
    roots = [REPO_ROOT.resolve()]
    override = os.environ.get("AGENT_SKILLS_DIR")
    if override:
        roots.append(Path(override).expanduser().resolve())
    files = set()
    for field in ("path", "source_path"):
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = REPO_ROOT / candidate
            resolved = candidate.resolve()
            if candidate.is_file() and any(resolved.is_relative_to(root) for root in roots):
                files.add(resolved)
        except (OSError, RuntimeError):
            continue
    if not files:
        return {"ready": "no", "blocker": "skill_file_unavailable"}
    if entry.get("natively_linked_by_default"):
        targets_env = os.environ.get("AGENT_SKILLS_NATIVE_TARGETS")
        if targets_env is None:
            try:
                home = Path.home()
                targets_env = f"{home / '.claude' / 'skills'}:{home / '.agents' / 'skills'}"
            except (RuntimeError, KeyError, OSError):
                targets_env = ""  # no resolvable home: skip the native-target check
        targets = targets_env.split(":")
        for base in targets:
            if not base:
                continue
            try:
                native = Path(base) / str(entry.get("name", "")) / "SKILL.md"
                if native.is_file() and native.resolve() in files:
                    return {"ready": "yes", "how": "natively linked"}
            except (OSError, RuntimeError):
                continue
    return {"ready": "yes", "how": "on-demand read of SKILL.md"}


def _mcp_config_id(entry: Dict[str, Any]) -> str:
    name = entry.get("name", "")
    return "agent-browser-mcp" if name == "agent_browser" else name


def _mcp_readiness(entry: Dict[str, Any]) -> Dict[str, str]:
    """Live readiness for an MCP entry via api_config.server_state."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "ae_registry_api", UNIFIED_DIR / "scripts/api_config.py")
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        config, _ = api.read_config()
        state = api.server_state(_mcp_config_id(entry), config)
        if state.get("verification") == "host_handshake_required":
            return {"ready": "unknown", "blocker": "host_handshake_required"}
        if state.get("visible"):
            return {"ready": "yes", "how": state.get("reason", "visible")}
        return {"ready": "no", "blocker": state.get("reason", "not visible")}
    except Exception:  # noqa: BLE001 - readiness is advisory, never fatal
        return {"ready": "unknown", "blocker": "state unavailable"}


def entry_readiness(entry: Dict[str, Any]) -> Dict[str, str]:
    if entry.get("type") == "mcp":
        return _mcp_readiness(entry)
    if entry.get("type") == "skill":
        return _skill_readiness(entry)
    if entry.get("type") == "plugin":
        guide = entry.get("path")
        if not guide:
            return {"ready": "no", "blocker": "guide_file_unavailable"}
        try:
            path = (REPO_ROOT / guide).resolve()
            if not path.is_relative_to(REPO_ROOT) or not path.is_file():
                return {"ready": "no", "blocker": "guide_file_unavailable"}
        except (OSError, RuntimeError):
            return {"ready": "no", "blocker": "guide_file_unavailable"}
        upstream = ("upstream vendored" if str(entry.get("vendored")) == "True"
                    else "upstream not installed by AE")
        return {"ready": "yes", "how": f"guide only; {upstream}; not a tool"}
    return {"ready": "yes", "how": "built-in"}


def _card(entry: Dict[str, Any], score: Optional[int] = None) -> Dict[str, Any]:
    """A level-1 catalog card: id, type, one-line summary, why-relevant,
    readiness with a short blocker, and a detail pointer. Long fields
    (full descriptions, triggers, schemas, dependency lists, audit
    history) stay on disk and are fetched via `show`."""
    ready = entry_readiness(entry)
    card: Dict[str, Any] = {
        "id": entry.get("id", ""),
        "type": entry.get("type", ""),
        "name": entry.get("name", ""),
        "summary": (entry.get("description") or "").strip()[:140],
        "ready": ready.get("ready", "unknown"),
        "detail": f"registry.py show {entry.get('id') or entry.get('name')}",
    }
    if entry.get("risk") == "offensive":
        card["risk"] = "offensive - needs explicit authorization"
    if ready.get("ready") == "yes" and ready.get("how"):
        card["how"] = ready["how"][:80]
    if ready.get("ready") != "yes" and ready.get("blocker"):
        card["blocker"] = ready["blocker"][:80]
    if score is not None:
        card["why"] = f"relevance score {score}"
    # Include guide-only flag for plugins
    if entry.get("is_guide_only") is not None:
        card["is_guide_only"] = entry["is_guide_only"]
    # Include provenance for audit trail
    if entry.get("provenance"):
        card["provenance"] = entry["provenance"]
    return card


def _format_card(card: Dict[str, Any]) -> str:
    lines = [f"- {card['name']} [{card['type']}] {card['id']}"]
    if card.get("summary"):
        lines.append(f"  {card['summary']}")
    if card.get("risk"):
        lines.append(f"  risk: {card['risk']}")
    why = card.get("why")
    if why:
        lines.append(f"  why: {why}")
    if card.get("ready") == "yes":
        lines.append(f"  ready: yes ({card.get('how', '')})".rstrip())
    else:
        lines.append(f"  ready: {card.get('ready', '?')}"
                     + (f" - {card['blocker']}" if card.get("blocker") else ""))
    lines.append(f"  detail: {card['detail']}")
    return "\n".join(lines)


def _page_meta(total_matched: int, shown: int, limit: int) -> Dict[str, Any]:
    return {
        "matched": total_matched,
        "shown": shown,
        "page_limit": min(limit, MAX_SEARCH_CARDS),
        "continuation": (
            "narrow the query or raise --limit to see more; every card "
            "above links to its full detail"
            if total_matched > shown
            else ""
        ),
    }


def _format_entry(entry: Dict[str, Any], score: Optional[int] = None) -> str:
    lines = []
    header = entry.get("name", "?")
    meta = entry.get("type", "?")
    if entry.get("source"):
        meta += f", {entry['source']}"
    if entry.get("priority"):
        meta += f", {entry['priority']}"
    if score is not None:
        lines.append(f"  {header} [{meta}] (score {score})")
    else:
        lines.append(f"  {header} [{meta}]")
    desc = entry.get("description") or ""
    if desc:
        lines.append(f"    {desc[:160]}{'...' if len(desc) > 160 else ''}")
    # Absolute paths: the agent reads them from the user's project, where
    # checkout-relative paths do not resolve (final audit 2026-11-20).
    # A skill's aggregated copy exists only after setup; its vendored
    # source is always present, so never point at a missing file.
    if entry.get("path") and (REPO_ROOT / entry["path"]).exists():
        lines.append(f"    path: {REPO_ROOT / entry['path']}")
    if entry.get("source_path"):
        lines.append(f"    source: {REPO_ROOT / entry['source_path']}")
    if entry.get("usage"):
        lines.append(f"    usage: {entry['usage']}")
    if entry.get("type") == "mcp" and entry.get("command"):
        # Roadmap npm names are unpinned and partly unregistered (anyone can
        # publish them); built servers run inside the gateway. Neither is a
        # command an agent should launch (final audit 2026-11-20).
        if entry.get("name") == "agent_browser":
            lines.append("    optional external browser companion; setup prepares the bundled Python runtime")
        elif entry.get("status") == "built":
            lines.append("    runs inside the agent-enhancements gateway: call its tools; "
                         "do not launch it separately")
        else:
            lines.append("    install: roadmap entry, not installed by AE; the package name is "
                         "unverified - use only the vendor's official, pinned instructions")
    elif entry.get("command"):
        lines.append(f"    run: {entry['command']}")
    if entry.get("env_required"):
        lines.append(f"    env: {', '.join(entry['env_required'])}")
    if entry.get("env_any_of"):
        lines.append(f"    env (any one of): {', '.join(entry['env_any_of'])}")
    if entry.get("natively_linked_by_default"):
        lines.append("    natively linked by default: yes")
    return "\n".join(lines)


def cmd_search(query: str, entry_type: str = "", limit: int = 8,
               as_json: bool = False, catalog: bool = False) -> int:
    """Search every capability type; returns a bounded card page (L1).

    Output is capped at MAX_SEARCH_CARDS cards and MAX_SEARCH_PAGE tokens
    (context contract §8.4): a search result is a pointer surface, not a
    catalog dump. Detail for any card is one `show` away.
    """
    entries = load_all_entries()
    if not catalog:
        entries = usable_entries(entries)
    if entry_type:
        entries = [e for e in entries if e["type"] == entry_type]
    # Rank the full match set once so `matched` (the page's continuation
    # signal) is the true count, not just the page slice.
    ranked_all = rank_entries(entries, query, limit=len(entries) or 1)
    page_size = max(0, min(limit, MAX_SEARCH_CARDS))
    ranked = ranked_all[:page_size]
    cards = [_card(entry, score) for score, entry in ranked]
    display_query = clamp_to_budget(query, 100, label="query")
    while True:
        meta = _page_meta(len(ranked_all), len(cards), page_size)
        if as_json:
            rendered = json.dumps({"query": display_query, **meta, "cards": cards},
                                  ensure_ascii=False, separators=(",", ":"))
        else:
            lines = [f"=== Registry search: {display_query!r} ({meta['matched']} match(es), "
                     f"showing {meta['shown']}) ==="]
            lines.extend(_format_card(card) for card in cards)
            if not meta["matched"]:
                lines.append("  (no matches - try broader terms, or: registry.py list)")
            elif meta["continuation"]:
                lines.append(f"  ({meta['continuation']})")
            rendered = "\n".join(lines)
        if approx_tokens(rendered + "\n") <= MAX_SEARCH_PAGE or not cards:
            print(rendered)
            break
        cards.pop()
    return 0


def cmd_map(task: str, limit: int = 8, as_json: bool = False) -> int:
    """Map a task to bounded groups of complete capability cards."""
    entries = usable_entries(load_all_entries())
    skills = [e for e in entries if e["type"] == "skill"]
    plugins = [e for e in entries if e["type"] == "plugin"]
    mcps = [e for e in entries if e["type"] == "mcp"]
    capabilities = [e for e in entries if e["type"] == "capability"]

    ranked_skills = rank_entries(skills, task, max(0, min(limit, MAX_SEARCH_CARDS)))
    ranked_plugins = rank_entries(plugins, task, 5)
    ranked_caps = rank_entries(capabilities, task, 4)

    matched_plugin_slugs = {e.get("slug") or e.get("name", "") for _, e in ranked_plugins}
    mcp_scored = []
    weights_map = token_weights(_bounded_query(task)[1])
    for entry in mcps:
        score = score_mcp(entry, weights_map)
        if any(slug in entry.get("for_plugins", []) for slug in matched_plugin_slugs):
            score += 6
        if score > 0:
            mcp_scored.append((score, entry))
    mcp_scored.sort(key=lambda pair: (-pair[0], pair[1].get("name", "")))
    ranked_mcp = mcp_scored[:5]

    plan = {
        "task": clamp_to_budget(task, 100, label="task"),
        "skills": [_card(e, s) for s, e in ranked_skills],
        "plugins": [_card(e, s) for s, e in ranked_plugins],
        "mcp_servers": [_card(e, s) for s, e in ranked_mcp],
        "always_available": [
            _card(e, s) for s, e in ranked_caps
        ] or [_card(c) for c in capabilities[:2]],
        "hints": [
            "Cards are pointers: run 'registry.py show <name>' for a "
            "candidate's usage contract before loading its SKILL.md.",
            "Only configured MCP servers are shown; edit ui.api.json for "
            "credentials and external runtimes.",
        ],
    }

    sections = {"skills": "Skills", "plugins": "Catalog plugins",
                "mcp_servers": "MCP servers"}

    def render() -> str:
        if as_json:
            return json.dumps(plan, ensure_ascii=False, separators=(",", ":"))
        lines = ["=== Capability Map ===", f"Task: {plan['task']}", ""]
        for section, label in sections.items():
            cards = plan[section]
            lines.append(f"{label} ({len(cards)}):")
            lines.extend([_format_card(card) for card in cards] or ["  (none matched)"])
            lines.append("")
        lines.append("Built-in capabilities (always available):")
        lines.extend(_format_card(card) for card in plan["always_available"])
        lines.extend(["", "Hints:", *(f"  - {hint}" for hint in plan["hints"])])
        return "\n".join(lines)

    while True:
        output = render()
        largest = max((*sections, "always_available"), key=lambda group: len(plan[group]))
        if approx_tokens(output + "\n") <= MAX_SEARCH_PAGE * 2 or not plan[largest]:
            print(output)
            return 0
        plan[largest].pop()


def find_entry(identifier: str) -> Optional[Dict[str, Any]]:
    """Resolve one entry: exact typed ID first, then the name/slug surface.

    Typed IDs are unambiguous and MUST resolve to their own entry: the
    audit's alias probe showed ``show capability:task-observer`` binding
    to ``skill:task-observer`` because the old single pass stripped the
    prefix and stopped at the first same-named entry. Preflight
    selection relies on this exactness, so ID resolution and the CLI
    name surface are now two deliberate passes.
    """
    needle = (identifier or "").strip()
    if not needle:
        return None
    entries = load_all_entries()
    for entry in entries:
        if entry["id"].lower() == needle.lower():
            return entry
    # A typed prefix constrains the name/slug pass to that type, and a
    # bare prefix ("skill:") names nothing: skills carry no slug, so an
    # empty needle would otherwise match the first skill.
    stripped, want_type = needle, None
    for prefix in ("skill:", "plugin:", "mcp:", "capability:"):
        if stripped.lower().startswith(prefix):
            stripped, want_type = stripped[len(prefix):].strip(), prefix[:-1]
            break
    if not stripped:
        return None
    low = stripped.lower()
    for entry in entries:
        if want_type and entry.get("type") != want_type:
            continue
        slug = (entry.get("slug") or "").lower()
        if (entry.get("name") or "").lower() == low or (slug and slug == low):
            return entry
    return None


def _lookup_card(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Compact card for the internal preflight read surface (no pointers
    to CLI commands the selector cannot run; readiness travels with the
    card so blockers stay visible - audit §8.3 exploration path)."""
    ready = entry_readiness(entry)
    card = {
        "id": entry.get("id", ""),
        "type": entry.get("type", ""),
        "name": entry.get("name", ""),
        "summary": (entry.get("description") or "").strip()[:100],
        "ready": ready.get("ready", "unknown"),
    }
    if ready.get("ready") != "yes" and ready.get("blocker"):
        card["blocker"] = ready["blocker"][:80]
    # Include guide-only flag for plugins
    if entry.get("is_guide_only") is not None:
        card["is_guide_only"] = entry["is_guide_only"]
    # Include provenance for audit trail
    if entry.get("provenance"):
        card["provenance"] = entry["provenance"]
    return card


def paged_search(query: str, entry_type: str = "", offset: int = 0,
                 limit: int = 5) -> Dict[str, Any]:
    """Internal paginated search over the live sources (audit §8.3).

    Unlike the public ``cmd_search`` (which hides unconfigured MCP
    servers), this read surface is for the preflight selector: every
    page states how many matched, how many were sent and whether more
    remain, so a selector can page without a relevance threshold.
    """
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), MAX_SEARCH_CARDS * 2))
    entries = load_all_entries()
    if entry_type:
        entries = [e for e in entries if e["type"] == entry_type]
    ranked_all = rank_entries(entries, query, limit=len(entries) or 1)
    page = ranked_all[offset:offset + limit]
    return {
        "query": query,
        "matched": len(ranked_all),
        "sent": len(page),
        "offset": offset,
        "has_more": offset + limit < len(ranked_all),
        "cards": [_lookup_card(entry) for _, entry in page],
    }


def paged_list(entry_type: str = "", source: str = "", prefix: str = "",
               offset: int = 0, limit: int = 50) -> Dict[str, Any]:
    """Internal paginated list by type, source or ID prefix (audit §8.3).

    Stable ordering (sorted by ID) makes a page position a valid
    reference inside one registry revision; counts and has_more keep
    the enumeration honest without loading a threshold.
    """
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 200))
    entries = load_all_entries()
    if entry_type:
        entries = [e for e in entries if e["type"] == entry_type]
    if source:
        entries = [e for e in entries if (e.get("source") or "built-in") == source]
    if prefix:
        low = prefix.lower()
        entries = [e for e in entries if e["id"].lower().startswith(low)]
    entries = sorted(entries, key=lambda e: e["id"])
    page = entries[offset:offset + limit]
    return {
        "matched": len(entries),
        "sent": len(page),
        "offset": offset,
        "has_more": offset + limit < len(entries),
        "cards": [_lookup_card(entry) for entry in page],
    }


_DETAIL_TEXT_FIELDS = ("description", "when_to_use")
_DETAIL_LIST_KEEP = 10


def _bounded_detail_json(detail: Dict[str, Any]) -> str:
    """Serialize a detail page within MAX_DETAIL_PAGE as valid JSON.

    Trimming the serialized text would cut mid-object and append a
    plain-text note, breaking every ``--json`` consumer. Over budget, the
    long free-text fields are shortened first, then long lists, and the
    page is marked ``truncated`` so nothing is silently cut.
    """
    payload = json.dumps(detail, indent=2)
    if approx_tokens(payload) <= MAX_DETAIL_PAGE:
        return payload
    detail = dict(detail)
    for key in _DETAIL_TEXT_FIELDS:
        if isinstance(detail.get(key), str):
            detail[key] = clamp_to_budget(
                detail[key], MAX_DETAIL_PAGE // 4, label=key)
    detail["truncated"] = True
    detail["truncated_note"] = "see source for full text"
    payload = json.dumps(detail, indent=2)
    if approx_tokens(payload) <= MAX_DETAIL_PAGE:
        return payload
    for key, value in list(detail.items()):
        if isinstance(value, list) and len(value) > _DETAIL_LIST_KEEP:
            detail[key] = value[:_DETAIL_LIST_KEEP]
    payload = json.dumps(detail, indent=2)
    if approx_tokens(payload) <= MAX_DETAIL_PAGE:
        return payload
    # Last resort: keep only the identity, pointers and readiness.
    keep = ("id", "type", "name", "source", "path", "source_path",
            "readiness", "truncated", "truncated_note")
    slim = {k: detail[k] for k in keep if k in detail}
    for key in _DETAIL_TEXT_FIELDS:
        if isinstance(detail.get(key), str):
            slim[key] = clamp_to_budget(
                detail[key], MAX_DETAIL_PAGE // 8, label=key)
    return json.dumps(slim, indent=2)


def cmd_show(identifier: str, as_json: bool = False) -> int:
    """Show one entry by id or name (L2 detail, bounded).

    The detail page carries the usage contract, dependencies, pointers and
    live readiness. Output is clamped to MAX_DETAIL_PAGE tokens with an
    explicit truncation note pointing at the on-disk source; nothing is
    silently cut. Typed IDs resolve to their own entry (find_entry).
    """
    entry = find_entry(identifier)
    if entry is not None:
        detail = dict(entry)
        detail["readiness"] = entry_readiness(entry)
        if as_json:
            print(_bounded_detail_json(detail))
            return 0
        text = _format_entry(entry)
        if entry.get("activation"):
            text += f"\n    activation: {entry['activation']}"
        ready = detail["readiness"]
        text += (f"\n    readiness: {ready.get('ready', '?')}"
                 + (f" ({ready.get('how')})" if ready.get("how") else "")
                 + (f" - {ready['blocker']}" if ready.get("blocker") else ""))
        print(clamp_to_budget(text, MAX_DETAIL_PAGE,
                              label="registry detail"))
        return 0
    print(f"not found: {identifier}", file=sys.stderr)
    return 1


def cmd_stats(as_json: bool = False) -> int:
    """Entry counts by type and source."""
    entries = load_all_entries()
    by_type: Dict[str, int] = {}
    by_source: Dict[str, int] = {}
    for entry in entries:
        by_type[entry["type"]] = by_type.get(entry["type"], 0) + 1
        src = entry.get("source") or "built-in"
        by_source[src] = by_source.get(src, 0) + 1
    if as_json:
        print(json.dumps({"total": len(entries), "by_type": by_type,
                          "by_source": by_source}, indent=2))
        return 0
    print(f"Registry: {len(entries)} entries")
    for key in sorted(by_type):
        print(f"  {key:12s} {by_type[key]}")
    print("By source:")
    for key in sorted(by_source):
        print(f"  {key:40s} {by_source[key]}")
    return 0


def cmd_list(entry_type: str = "", source: str = "",
             as_json: bool = False) -> int:
    """List entries, optionally filtered by type and source."""
    entries = usable_entries(load_all_entries())
    if entry_type:
        entries = [e for e in entries if e["type"] == entry_type]
    if source:
        entries = [e for e in entries if (e.get("source") or "built-in") == source]
    if as_json:
        print(json.dumps({"count": len(entries), "entries": entries}, indent=2))
        return 0
    for entry in entries:
        print(f"{entry['id']:40s} {entry.get('description', '')[:90]}")
    print(f"({len(entries)} entries)")
    return 0


def main(argv: List[str]) -> int:
    args = list(argv[1:])
    if not args:
        print(__doc__)
        return 2

    command, rest = args[0], args[1:]

    value_flags = ("--type", "--limit", "--out", "--source")
    bool_flags = ("--json", "--catalog", "--quiet")
    flag_values: Dict[str, str] = {}
    present_flags = set()
    positional: List[str] = []
    i = 0
    while i < len(rest):
        item = rest[i]
        i += 1
        if item == "--":
            # End of options: everything after is query text.
            positional.extend(rest[i:])
            break
        name, eq, inline = item.partition("=")
        if name in value_flags:
            if eq:
                flag_values.setdefault(name, inline)
            elif i < len(rest):
                flag_values.setdefault(name, rest[i])
                i += 1
        elif item in bool_flags:
            present_flags.add(item)
        else:
            # Unknown "--word" is query text, not a dropped flag.
            positional.append(item)

    def has_flag(flag: str) -> bool:
        return flag in present_flags

    def flag_value(flag: str, default: str) -> str:
        return flag_values.get(flag, default)

    def int_flag(flag: str, default: int) -> int:
        """Parse a positive integer flag; raise ValueError with a clear message."""
        raw = flag_value(flag, str(default))
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{flag} must be a positive integer, got {raw!r}") from None
        if value <= 0:
            raise ValueError(f"{flag} must be a positive integer, got {raw!r}")
        return value

    def positional_text() -> str:
        """Keep filter/limit values out of the natural-language relevance query."""
        # Undecodable argv bytes arrive as lone surrogates that no output
        # encoding can write; degrade them to U+FFFD once, here.
        return " ".join(positional).encode("utf-8", "replace").decode("utf-8")

    if command == "build":
        return cmd_build(
            out_path=flag_value("--out", "") or None,
            quiet=has_flag("--quiet"),
        )
    if command == "search":
        query = positional_text()
        if not query:
            print("usage: registry.py search \"<query>\"", file=sys.stderr)
            return 2
        try:
            limit = int_flag("--limit", 8)
        except ValueError as exc:
            print(f"registry.py search: {exc}", file=sys.stderr)
            return 2
        return cmd_search(
            query,
            entry_type=flag_value("--type", ""),
            limit=limit,
            as_json=has_flag("--json"),
            catalog=has_flag("--catalog"),
        )
    if command == "map":
        task = positional_text()
        if not task:
            print("usage: registry.py map \"<task description>\"", file=sys.stderr)
            return 2
        try:
            limit = int_flag("--limit", 8)
        except ValueError as exc:
            print(f"registry.py map: {exc}", file=sys.stderr)
            return 2
        return cmd_map(task, limit=limit, as_json=has_flag("--json"))
    if command == "show":
        ident = positional_text()
        if not ident:
            print("usage: registry.py show <name-or-id>", file=sys.stderr)
            return 2
        return cmd_show(ident, as_json=has_flag("--json"))
    if command == "stats":
        return cmd_stats(as_json=has_flag("--json"))
    if command == "list":
        return cmd_list(
            entry_type=flag_value("--type", ""),
            source=flag_value("--source", ""),
            as_json=has_flag("--json"),
        )
    print(f"unknown command: {command}", file=sys.stderr)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
