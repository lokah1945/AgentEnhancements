#!/usr/bin/env python3
"""Verify installed native configurations and call their exact MCP commands.

Run with the interpreter returned by setup-mcp.sh --prepare. No model API
is called, no production service is restarted, and no config is modified.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import tomlkit
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from native_config import read_json
from native_hermes import hermes_base, hermes_roots, host_selection_path

UI = Path(__file__).resolve().parent.parent
COMMANDS = {"claude-code": "claude", "codex": "codex",
            "opencode": "opencode", "hermes": "hermes"}


def lifecycle_hooks_missing(agent: str) -> list[str]:
    """Events whose AE runtime hook is absent from the host's hook file.

    The gateway entry alone proved installation, not that prompts reach AE
    (final audit 2026-11-20). Codex additionally requires the user to trust
    new or changed hooks in /hooks; that review state is host-private.
    """
    home = Path.home()
    if agent == "claude-code":
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        path = base / "settings.json"
    else:
        path = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "hooks.json"
    try:
        hooks = read_json(path).get("hooks", {})
    except (OSError, ValueError, AttributeError, TypeError):
        hooks = {}
    runtime = str(UI / "scripts/runtime.py")
    runtime_venv = str(UI.parent / ".agentenhancements" / "runtime" / "venv" / "bin" / "python")
    # Match either the direct runtime.py path or the venv python + runtime.py
    def is_ae_hook(command: str) -> bool:
        return runtime in command or (runtime_venv in command and "runtime.py" in command)
    missing = []
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        groups = hooks.get(event, []) if isinstance(hooks, dict) else []
        if not any(is_ae_hook(str(item.get("command", "")))
                   for group in groups if isinstance(group, dict)
                   for item in group.get("hooks", []) if isinstance(item, dict)):
            missing.append(event)
    return missing


def targets(agents: list[str]) -> list[tuple[str, Path, dict]]:
    """Read the actual configuration file used by each selected host."""
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    result = []
    for agent in agents:
        if agent == "hermes":
            try:
                roots = list(hermes_roots(require_exists=False))
            except (OSError, ValueError, TypeError) as exc:
                result.append(("hermes", host_selection_path(), {
                    "diagnosis": f"Hermes profile selection unavailable ({type(exc).__name__})"}))
                continue
            for root in roots:
                path = root / "config.yaml"
                try:
                    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                    cfg = doc.get("mcp_servers", {}).get("agent-enhancements", {})
                    plugins = doc.get("plugins") or {}
                    if ("agent-enhancements" not in (plugins.get("enabled") or [])
                            or "agent-enhancements" in (plugins.get("disabled") or [])
                            or not (root / "plugins/agent-enhancements/__init__.py").is_file()):
                        raise ValueError("Hermes lifecycle plugin is not active")
                except (OSError, ValueError, AttributeError, TypeError, yaml.YAMLError) as exc:
                    cfg = {"diagnosis": f"Hermes configuration unavailable ({type(exc).__name__})"}
                name = root.name if root.parent == hermes_base() / "profiles" else "default"
                result.append((f"hermes/{name}", path, cfg))
            continue
        if agent == "claude-code":
            custom = os.environ.get("CLAUDE_CONFIG_DIR")
            path = Path(custom) / ".claude.json" if custom else home / ".claude.json"
            key = "mcpServers"
        elif agent == "codex":
            path = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
            key = "mcp_servers"
        else:
            root = xdg / "opencode"
            path = root / "opencode.jsonc"
            if not path.exists():
                path = root / "opencode.json"
            key = "mcp"
        try:
            doc = tomlkit.parse(path.read_text()).unwrap() if agent == "codex" else read_json(path)
            servers = doc.get(key, {})
            cfg = servers.get("servers", {}).get("agent-enhancements", {}) if agent == "opencode" else servers.get("agent-enhancements", {})
            if agent in ("claude-code", "codex") and cfg:
                missing = lifecycle_hooks_missing(agent)
                if missing:
                    cfg = {"diagnosis": "AE lifecycle hooks are not installed ("
                                        + ", ".join(missing) + "); re-run setup.sh"}
            if agent == "opencode":
                plugins = doc.get("plugins", [])
                if not isinstance(plugins, list) or str(UI / "opencode-plugin") not in plugins:
                    cfg = {"diagnosis": "OpenCode lifecycle plugin is not configured; "
                                        "re-run setup.sh to wire it"}
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            cfg = {"diagnosis": f"Host configuration unavailable ({type(exc).__name__})"}
        result.append((agent, path, cfg))
    return result


async def probe(label: str, path: Path, config: dict) -> dict:
    """Count each native target once, including every failed scenario."""
    row = {"agent": label, "config": str(path), "passed": False}
    if not isinstance(config, dict):
        return {**row, "diagnosis": "Managed gateway configuration must be an object"}
    if not config or "diagnosis" in config:
        return {**row, "diagnosis": config.get("diagnosis", "Managed gateway is missing")}
    agent = label.split("/", 1)[0]
    executable = shutil.which(COMMANDS[agent])
    if not executable:
        return {**row, "diagnosis": "Agent CLI is not installed"}
    if config.get("enabled") is False or config.get("disabled") is True:
        return {**row, "diagnosis": "Managed gateway is disabled"}
    command = config.get("command")
    if isinstance(command, list):
        if not command or not all(isinstance(item, str) for item in command):
            return {**row, "diagnosis": "Invalid gateway command"}
        command, arguments = command[0], command[1:]
    else:
        arguments = config.get("args", [])
    if (not isinstance(command, str) or not isinstance(arguments, list)
            or not all(isinstance(item, str) for item in arguments)
            or str(UI / "mcp-servers/gateway.py") not in arguments):
        return {**row, "diagnosis": "Gateway command does not point to this installation"}
    host_args = [executable]
    if agent == "hermes" and path.parent.parent == hermes_base() / "profiles":
        host_args.extend(["-p", path.parent.name])
    try:
        version = await asyncio.to_thread(subprocess.run, [*host_args, "--version"],
                                         capture_output=True, text=True, timeout=15)
        if version.returncode:
            return {**row, "diagnosis": "Agent CLI cannot start"}
        row["version"] = version.stdout.splitlines()[0].strip()[:100] if version.stdout.strip() else "unknown"
        if agent == "opencode" and not row["version"].removeprefix("opencode v").startswith("2."):
            return {**row, "diagnosis": "OpenCode 2 is required"}
        async with asyncio.timeout(25):
            with tempfile.TemporaryFile(mode="w+") as errors:
                async with stdio_client(StdioServerParameters(
                    command=command, args=arguments,
                    env=config.get("env", config.get("environment", {})),
                ), errlog=errors) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        listing = await session.list_tools()
                        names = {tool.name for tool in listing.tools}
                        if "ae_health" not in names:
                            raise ValueError("gateway health tool missing")
                        result = await session.call_tool("ae_health", {})
                        state = result.structuredContent or {}
                        if result.isError or state.get("status") != "ok":
                            raise ValueError("gateway is not healthy")
                        if "embeddings_embed" in names:
                            embed = await session.call_tool("embeddings_embed", {"text": "AE doctor", "backend": "local"})
                            if embed.isError:
                                raise ValueError("local tool call failed")
                        row.update(passed=True, tools=len(names), health="ok",
                                   local_tool="called" if "embeddings_embed" in names else "disabled")
    except Exception as exc:
        row["diagnosis"] = f"Native/MCP verification failed ({type(exc).__name__})"
    return row


def preflight_report() -> dict:
    """Advisory adaptive-preflight configuration summary (CONTRACT 8.5).

    No model API is called and no secret is read: the report shows the
    requested/effective mode, the diagnosis code when the ui.api.json
    "preflight" section was rejected, and - for custom Mode 2 - whether a key resolved, never the key.
    """
    try:
        spec = importlib.util.spec_from_file_location(
            "ae_adaptive_preflight", UI / "scripts/adaptive_preflight.py")
        module = importlib.util.module_from_spec(spec)
        # Register before exec: the dataclass machinery resolves the owning
        # module through sys.modules (same fix as tests/helpers.py).
        sys.modules["ae_adaptive_preflight"] = module
        spec.loader.exec_module(module)
        return module.status_report()
    except Exception as exc:  # noqa: BLE001 - advisory by contract
        return {"diagnosis": f"preflight status unavailable ({type(exc).__name__})"}


AGENT_BROWSER_FIX = ("npm --prefix mcp-servers/agent_browser ci && "
                     "npm --prefix mcp-servers/agent_browser run install-browsers")


def agent_browser_report(root: Path, api_file: Path, state: Path) -> dict:
    """Advisory: can the enabled agent-browser backend launch Chromium?

    Two observed/latent failures: the browser revision the installed
    Playwright needs is absent ("Executable doesn't exist"), and
    node_modules lags the lockfile, so the next `npm ci` silently needs a
    browser revision that was never installed.
    """
    try:
        enabled = read_json(api_file).get("mcp", {}).get("agent-browser-mcp", {}).get("enabled")
    except (OSError, ValueError, AttributeError):
        enabled = None
    if enabled is not True:
        return {"enabled": False}
    package = root / "mcp-servers/agent_browser"
    core = package / "node_modules/playwright-core"
    try:
        locked = read_json(package / "package-lock.json")["packages"][
            "node_modules/playwright-core"]["version"]
        installed = read_json(core / "package.json")["version"]
        revisions = {item["name"]: item["revision"]
                     for item in read_json(core / "browsers.json")["browsers"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {"enabled": True, "ready": False, "fix": AGENT_BROWSER_FIX,
                "diagnosis": "agent_browser Node dependencies are not installed"}
    if installed != locked:
        return {"enabled": True, "ready": False, "fix": AGENT_BROWSER_FIX,
                "diagnosis": f"installed Playwright {installed} differs from locked {locked}"}
    browsers = state / "cache/playwright"
    missing = [name for name in (f"chromium-{revisions.get('chromium')}",
                                 f"chromium_headless_shell-{revisions.get('chromium-headless-shell')}")
               if not (browsers / name).is_dir()]
    if missing:
        return {"enabled": True, "ready": False, "fix": AGENT_BROWSER_FIX,
                "diagnosis": "missing browser build " + ", ".join(missing) + f" in {browsers}"}
    return {"enabled": True, "ready": True, "playwright": installed}


def _agent_browser() -> dict:
    root = UI.parent
    api = Path(os.environ.get("AGENT_ENHANCEMENTS_API_FILE") or root / "ui.api.json")
    state = Path(os.environ.get("AGENT_ENHANCEMENTS_STATE_DIR") or root / ".agentenhancements")
    try:
        return agent_browser_report(root, api.expanduser(), state.expanduser())
    except Exception as exc:  # noqa: BLE001 - advisory by contract
        return {"enabled": None, "diagnosis": f"agent_browser status unavailable ({type(exc).__name__})"}


def _config_problem() -> str | None:
    """Secret-free reason ui.api.json is rejected, or None (advisory)."""
    try:
        from api_config import config_problem
        return config_problem()
    except Exception as exc:  # noqa: BLE001 - advisory by contract
        return f"configuration status unavailable ({type(exc).__name__})"


def summarize(rows: list[dict]) -> dict:
    """A failed or missing target must never disappear from release evidence."""
    return {"targets": len(rows), "passed": sum(bool(row["passed"]) for row in rows),
            "failed": sum(not row["passed"] for row in rows), "results": rows,
            "model_auth": "not tested by doctor; use native CLI smoke tests",
            "adaptive_preflight": preflight_report(),
            "agent_browser": _agent_browser(),
            "configuration": _config_problem()}


async def inspect(agents: list[str]) -> dict:
    """Bound concurrent gateway processes and retain all results."""
    semaphore = asyncio.Semaphore(2)

    async def bounded(target):
        async with semaphore:
            return await probe(*target)

    rows = await asyncio.gather(*(bounded(target) for target in targets(agents)))
    return summarize(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agents", help="comma-separated native agents; saved selection by default")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    saved = None
    if not args.agents:
        try:
            saved = read_json(host_selection_path()).get("agents")
        except (OSError, ValueError, AttributeError, TypeError):
            parser.error("saved host selection is unreadable; pass --agents")
        if saved is not None and not isinstance(saved, list):
            parser.error("saved host selection is invalid; pass --agents")
    selected = (args.agents.split(",") if args.agents else
                saved or
                [agent for agent, command in COMMANDS.items() if shutil.which(command)])
    if not selected or any(agent not in COMMANDS for agent in selected):
        parser.error("select at least one installed supported native agent")
    report = asyncio.run(inspect(list(dict.fromkeys(selected))))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for row in report["results"]:
            print(f"{'PASS' if row['passed'] else 'FAIL'} {row['agent']}: {row.get('diagnosis', 'native config + MCP health + local tool')}")
        print(f"Native targets: {report['passed']}/{report['targets']} passed")
        preflight = report.get("adaptive_preflight", {})
        mode = preflight.get("effective_mode", "?")
        note = preflight.get("diagnosis", "")
        if preflight.get("api_key_present") is False:
            note = (note + "; api key missing").strip("; ")
        if "ready" in preflight:
            state = "ready" if preflight["ready"] else (
                "not ready: " + str(preflight.get("readiness", ""))[:80])
            note = (note + "; " + state).strip("; ")
        suffix = f" ({note})" if note else ""
        print(f"Adaptive preflight: mode {mode}{suffix} [advisory]")
        if report.get("configuration"):
            print(f"Config: INVALID ui.api.json ({report['configuration']}); cloud keys, "
                  "external MCP servers and preflight are off until fixed")
        browser = report.get("agent_browser", {})
        if browser.get("enabled") is not False:
            state = "ready" if browser.get("ready") else (
                f"NOT READY: {browser.get('diagnosis', '?')}; fix: {browser.get('fix', '-')}")
            print(f"Agent browser: {state} [advisory]")
    return 0 if report["targets"] and not report["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
