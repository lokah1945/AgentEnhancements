#!/usr/bin/env python3
"""Native MCP gateway: live credentials, tool visibility and optional subprocesses.

All three CLIs connect to this stable server. Configuration edits update tools
without an agent command. Calls are gated again against a fresh snapshot so a
client's cached tool list cannot bypass credential removal.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
from typing import Any

import anyio
import httpx
import jsonschema
from mcp import ClientSession, StdioServerParameters, types
from mcp.shared.exceptions import McpError
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.lowlevel import NotificationOptions
from mcp.server.stdio import stdio_server

UI = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI / "scripts"))
from gateway_cleanup import parent_alive
from api_config import (
    BUILTINS,
    ROOT,
    BUILTIN_ANY_OF,
    cloud_available,
    config_path,
    config_problem,
    external_command,
    has_usable_key,
    public_name,
    read_config,
    redact,
    server_state,
    tool_available,
    value,
)


# search-mcp provider names, aligned with api_config.BUILTIN_ANY_OF order.
SEARCH_PROVIDERS = ("you", "tavily", "exa", "firecrawl", "newsapi", "serper")

# Deadline for every ae_health probe (they run concurrently), so one slow or
# busy backend reports "timeout" instead of blocking the whole health call.
HEALTH_PROBE_TIMEOUT = 10.0

# Hard deadline for the Mode 1 native selection tool (runs in a worker thread).
SELECTION_TIMEOUT = 8.0
# Built-in gateway tool names. Reserved so no backend can answer under them.
HEALTH_TOOL = "ae_health"
SELECTION_TOOL = "ae_select_capabilities"
# Concurrent in-flight calls per external backend.
EXTERNAL_CONCURRENCY = 4
# Read timeout for one external call: a backstop for a backend that stops
# answering. A backend may set `timeout_seconds` (1-3600) in ui.api.json.
EXTERNAL_READ_TIMEOUT_SECONDS = 90.0
# Backends that answer every call through their own watchdog must outlast
# it, or the gateway reports a timeout while the work is still running:
# agent_browser's ladder is 120 s by default and at most 30 min.
SELF_TIMED_BACKENDS = {"agent-browser-mcp": 31 * 60.0}


def external_read_timeout(name: str, settings: dict) -> float:
    """Seconds the gateway waits for one call to the named backend."""
    configured = settings.get("timeout_seconds")
    if type(configured) in (int, float) and 1 <= configured <= 3600:
        return float(configured)
    return SELF_TIMED_BACKENDS.get(name, EXTERNAL_READ_TIMEOUT_SECONDS)


_PREFLIGHT_RETRY = 30.0
_preflight_cache: dict[str, Any] = {"module": None, "failed_at": None}


def preflight_module() -> Any | None:
    """Lazily import adaptive_preflight; None (retried later) when unusable.

    The Mode 1 selection tool is optional: a missing or broken module must
    never take the gateway down, it only hides ae_select_capabilities.
    """
    module = _preflight_cache["module"]
    if module is not None:
        return module
    failed_at = _preflight_cache["failed_at"]
    if failed_at is not None and time.monotonic() - failed_at < _PREFLIGHT_RETRY:
        return None
    try:
        import adaptive_preflight as module  # type: ignore[import-not-found]
        if (getattr(module, "HOST_SELECTION_TOOL", None) != SELECTION_TOOL
                or not callable(getattr(module, "host_selection", None))
                or not callable(getattr(module, "host_selection_tool_definition", None))):
            raise ImportError("adaptive_preflight lacks the host selection interface")
    except Exception:  # noqa: BLE001 - optional capability
        _preflight_cache["failed_at"] = time.monotonic()
        return None
    _preflight_cache["module"] = module
    return module


def external_fingerprint(settings: dict, config: dict) -> str:
    """Bind an external tool view to its launch command and mapped credentials."""
    env = {key: value(ref, config) for key, ref in settings.get("env", {}).items()}
    return hashlib.sha256(json.dumps([settings, env], sort_keys=True).encode()).hexdigest()


def _state_visible(name: str, config: dict) -> bool:
    """server_state()["visible"], where a broken entry is simply not visible.

    One unreadable launch path (ENAMETOOLONG, EACCES) in an optional external
    entry must not take down the whole gateway.
    """
    try:
        return bool(server_state(name, config)["visible"])
    except Exception:  # noqa: BLE001 - treat any failure as "not ready"
        return False


def external_launch_current(name: str, fingerprint: str, config: dict) -> bool:
    """Require both current readiness and a matching launch configuration."""
    try:
        settings = config.get("mcp", {}).get(name)
        return bool(settings and _state_visible(name, config)
                    and external_fingerprint(settings, config) == fingerprint)
    except Exception:  # noqa: BLE001
        return False


def slim_schema(definition: types.Tool) -> types.Tool:
    """Remove redundant schema annotations without changing validation data."""
    doc = definition.model_dump(mode="json", by_alias=True, exclude_none=True)
    schema = doc.get("inputSchema")
    if isinstance(schema, dict):
        # FastMCP repeats each parameter name as a title. Nested objects can
        # contain literal values or named definitions that must stay intact.
        schema.pop("title", None)
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for parameter in properties.values():
                if isinstance(parameter, dict):
                    parameter.pop("title", None)
    description = doc.get("description")
    if isinstance(description, str):
        cut = re.search(r"\n\s*Args:\s*\n", description)
        if cut:
            doc["description"] = description[: cut.start()].strip()
    return types.Tool.model_validate(doc)


def failed(message: str) -> types.CallToolResult:
    """An explicit tool error rather than a successful-looking error envelope."""
    return types.CallToolResult(
        isError=True, content=[types.TextContent(type="text", text=message)]
    )


def _redact_payload(item: Any, config: dict) -> Any:
    """Clean complete values before any display truncation or serialization."""
    if isinstance(item, str):
        return redact(item, config)
    if isinstance(item, list):
        return [_redact_payload(value, config) for value in item]
    if isinstance(item, dict):
        return {redact(key, config): _redact_payload(value, config)
                for key, value in item.items()}
    return item


class External:
    """Own stdio/client contexts in one task; never leak credentials to stderr."""

    def __init__(self, name: str, settings: dict, config: dict):
        self.name = name
        self.settings = settings
        self.config = config
        self.fingerprint = external_fingerprint(settings, config)
        self.tools: list[types.Tool] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.ready = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.pending: set[asyncio.Future] = set()
        self.finished_at = 0.0

    async def run(self) -> None:
        """Initialize only an explicitly configured installed backend."""
        command = external_command(self.settings["command"])
        # MCP SDK supplies a minimal platform environment. Only references from
        # this backend are added; unrelated API keys are never forwarded. A
        # stdio subprocess receives one secret at start (the stable first
        # key of a multi-key reference): per-request rotation is only
        # claimed for first-party adapters such as search-mcp.
        from project_paths import environment
        env = environment()
        for name, ref in self.settings.get("env", {}).items():
            env[name] = value(ref, self.config)
        params = StdioServerParameters(
            command=command[0], args=command[1:], env=env, cwd=str(ROOT)
        )
        try:
            if not external_launch_current(self.name, self.fingerprint, read_config()[0]):
                return
            with open(os.devnull, "w") as errors:
                async with stdio_client(params, errlog=errors) as (reader, writer):
                    inflight: set[asyncio.Task] = set()
                    holder: dict[str, Any] = {}

                    async def list_all(active) -> list[types.Tool]:
                        found: list[types.Tool] = []
                        cursor = None
                        for _ in range(100):
                            page = await active.list_tools(cursor=cursor)
                            found.extend(page.tools)
                            cursor = page.nextCursor
                            if not cursor:
                                return found
                        raise ValueError("too many tools pages")

                    async def relist() -> None:
                        try:
                            self.tools = await list_all(holder["session"])
                        except Exception:  # noqa: BLE001 - keep the previous list
                            pass

                    async def on_message(message) -> None:
                        # Must not await a request here: this runs in the
                        # session's receive loop. Re-list from a separate task.
                        root = getattr(message, "root", None)
                        if (isinstance(root, types.ToolListChangedNotification)
                                and "session" in holder):
                            task = asyncio.create_task(relist())
                            inflight.add(task)
                            task.add_done_callback(inflight.discard)

                    async with ClientSession(
                        reader, writer,
                        read_timeout_seconds=timedelta(
                            seconds=external_read_timeout(self.name, self.settings)),
                        message_handler=on_message,
                    ) as session:
                        holder["session"] = session
                        await session.initialize()
                        self.tools.extend(await list_all(session))
                        self.ready.set()
                        broken = False

                        async def dispatch(tool: str, arguments: dict, result) -> None:
                            """One call; a failure of the connection ends the worker."""
                            nonlocal broken
                            try:
                                response = await session.call_tool(tool, arguments)
                            except asyncio.CancelledError:
                                raise
                            except McpError as exc:
                                code = getattr(exc.error, "code", None)
                                if code == types.CONNECTION_CLOSED:
                                    # The backend died mid-call; the session is
                                    # dead, so let refresh() restart the worker.
                                    broken = True
                                    message = ("External MCP request failed; verify its "
                                               "installation and authorization.")
                                elif code == httpx.codes.REQUEST_TIMEOUT:
                                    # The SDK reports its own read timeout as an
                                    # McpError; a slow valid call is not a bad
                                    # request, so do not tell the agent it is one.
                                    message = (
                                        "External MCP request timed out; the backend "
                                        "may still be processing it."
                                    )
                                else:
                                    # A JSON-RPC error response (unknown tool,
                                    # invalid params) leaves the connection usable.
                                    message = (
                                        "External MCP rejected the request "
                                        "(unknown tool or invalid arguments)."
                                    )
                                if not result.done():
                                    result.set_result(failed(message))
                            except Exception:  # noqa: BLE001
                                broken = True
                                if not result.done():
                                    result.set_result(failed(
                                        "External MCP request failed; verify its installation and authorization."
                                    ))
                            else:
                                if not result.done():
                                    result.set_result(response)
                            finally:
                                if broken:
                                    self.queue.put_nowait(None)  # wake the loop

                        slots = asyncio.Semaphore(EXTERNAL_CONCURRENCY)

                        try:
                            while not broken:
                                await slots.acquire()
                                released = False
                                try:
                                    item = await self.queue.get()
                                    if item is None:
                                        break
                                    tool, arguments, result = item
                                    if result.done():
                                        continue
                                    if not external_launch_current(
                                        self.name, self.fingerprint, read_config()[0],
                                    ):
                                        result.set_result(failed(
                                            "External MCP configuration or credentials changed."
                                        ))
                                        continue
                                    # Calls run concurrently, bounded per backend by
                                    # the semaphore (MCP sessions multiplex
                                    # requests). Cancelling the caller's future
                                    # cancels the call so a hung request frees
                                    # its slot. A call that was queued behind a
                                    # full pool is re-checked against the
                                    # current key here, so revocation fails it.
                                    task = asyncio.create_task(dispatch(tool, arguments, result))
                                    task.add_done_callback(lambda _t: slots.release())
                                    released = True
                                    inflight.add(task)
                                    task.add_done_callback(inflight.discard)
                                    result.add_done_callback(
                                        lambda fut, task=task: task.cancel() if fut.cancelled() else None
                                    )
                                finally:
                                    if not released:
                                        slots.release()
                        finally:
                            for task in list(inflight):
                                task.cancel()
                            await asyncio.gather(*inflight, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.tools = []
        finally:
            self.finished_at = time.monotonic()
            self.ready.set()
            self.tools = []
            for result in self.pending:
                if not result.done():
                    result.set_result(
                        failed("External MCP disconnected or its credentials changed.")
                    )
            while not self.queue.empty():
                item = self.queue.get_nowait()
                if item and not item[2].done():
                    item[2].set_result(failed("External MCP is unavailable."))

    async def call(self, name: str, arguments: dict) -> types.CallToolResult:
        """Forward one tool call on the established connection."""
        if not self.task or self.task.done():
            return failed("External MCP is unavailable.")
        result = asyncio.get_running_loop().create_future()
        self.pending.add(result)
        try:
            await self.queue.put((name, arguments, result))
            return await result
        finally:
            self.pending.discard(result)

    async def stop(self) -> None:
        """Cancel on credential rotation/removal; close contexts in their owner task."""
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class Gateway:
    """Compose built-in tools and ready external tools from a live API snapshot."""

    def __init__(self):
        self.modules: dict[str, Any] = {}
        self.definitions: dict[str, list[types.Tool]] = {}
        self.externals: dict[str, External] = {}
        self.fingerprints: dict[str, str] = {}
        self.sessions: set = set()
        self.module_locks = {name: asyncio.Lock() for name in BUILTINS}
        # Bundled modules are not thread-safe. The asyncio lock above keeps
        # the event loop from queueing parallel calls; this one serializes
        # the worker threads themselves, whatever happens on the asyncio side.
        self.thread_locks = {name: threading.Lock() for name in BUILTINS}
        self.health_timeout = HEALTH_PROBE_TIMEOUT
        self.selection_timeout = SELECTION_TIMEOUT
        self.background: set[asyncio.Future] = set()
        self.signature = ""
        self.lock = asyncio.Lock()
        self.server = Server(
            "agent-enhancements", version="2.2.0", lifespan=self.lifespan
        )
        self.server.list_tools()(self.list_tools)
        # Validate the *current* schema ourselves, not an SDK cache from before
        # a key was removed. Return a CallToolResult for correct error semantics.
        self.server.call_tool(validate_input=False)(self.call_tool)

    async def load(self) -> None:
        """Import trusted bundled implementations, preserving their MCP schemas."""
        for name in BUILTINS:
            spec = importlib.util.spec_from_file_location(
                "ae_gateway_" + name.replace("-", "_"),
                UI / "mcp-servers" / name / "server.py",
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            self.modules[name] = module
            self.definitions[name] = await module.mcp.list_tools()

    async def refresh(self, config: dict) -> None:
        """Start/stop only changed external servers; a blank key prevents launch."""
        async with self.lock:
            desired = {}
            for name, settings in config.get("mcp", {}).items():
                if name in BUILTINS or not _state_visible(name, config):
                    continue
                try:
                    desired[name] = external_fingerprint(settings, config)
                except Exception:  # noqa: BLE001 - skip an unreadable entry
                    continue
            for name in list(self.externals):
                worker = self.externals[name]
                retry = (
                    worker.task.done() and time.monotonic() - worker.finished_at >= 30
                )
                if desired.get(name) != self.fingerprints.get(name) or retry:
                    await self.externals.pop(name).stop()
                    self.fingerprints.pop(name, None)
            for name, fingerprint in desired.items():
                if name in self.externals:
                    continue
                worker = External(name, config["mcp"][name], config)
                self.externals[name] = worker
                self.fingerprints[name] = fingerprint
                worker.task = asyncio.create_task(worker.run())

    def current_external(self, name: str, config: dict) -> External | None:
        """Find a live, authorized worker for this configuration snapshot."""
        worker = self.externals.get(name)
        if (worker and worker.ready.is_set() and worker.task and not worker.task.done()
                and external_launch_current(name, self.fingerprints.get(name, ""), config)):
            return worker
        return None

    def tools(self, config: dict, *, include_external: bool = True) -> dict[str, tuple[str, str, types.Tool]]:
        """Build a fresh tool catalog; local subsets require no cloud credential.

        Per-server ``health`` tools are consolidated into ONE gateway-level
        ``ae_health`` tool: eight near-identical health schemas were ~800
        tokens of every cold start while carrying no decision the model
        needs before calling anything. The per-server health entry points
        remain callable through ae_health (it fans out and reports each
        server in one result).
        """
        result = {}
        reserved = {HEALTH_TOOL, SELECTION_TOOL} | {
            public_name(server, tool.name)
            for server, definitions in self.definitions.items()
            for tool in definitions
        }
        sources = dict(self.definitions)
        if include_external:
            sources.update({name: worker.tools for name in self.externals
                            if (worker := self.current_external(name, config)) is not None})
        builtin_prefixes = {server.removesuffix("-mcp") for server in BUILTINS}
        for name, definitions in sources.items():
            if name in BUILTINS and not server_state(name, config)["visible"]:
                continue
            if name not in BUILTINS and name.removesuffix("-mcp") in builtin_prefixes:
                continue  # would answer under a built-in's tool names
            for original in definitions:
                if not tool_available(name, original.name, config):
                    continue
                if name not in BUILTINS:
                    metadata = original.model_dump(mode="json", by_alias=True, exclude_none=True)
                    if _redact_payload(metadata, config) != metadata:
                        # Do not rewrite a tool's name or validation rules
                        # when its definition contains credential material.
                        continue
                tool = slim_schema(original)
                tool.name = public_name(name, original.name)
                if name not in BUILTINS and (
                        tool.name in reserved or tool.name in result):
                    # Built-in names stay reserved even while that backend is
                    # disabled: an external server must never answer under a
                    # trusted tool's name (final audit 2026-11-20).
                    continue
                if name == "embeddings-mcp" and original.name in (
                    "embed",
                    "embed_batch",
                ):
                    choices = (
                        ["local", "openai"]
                        if cloud_available(name, config=config)
                        else ["local"]
                    )
                    tool.inputSchema["properties"]["backend"] = {
                        "type": "string",
                        "enum": choices,
                        "default": "local",
                    }
                    tool.description = "Embed text. Local vectors are deterministic."
                    if original.name == "embed_batch":
                        tool.description = "Embed batch. Local vectors are deterministic."
                if name == "vision-mcp" and original.name == "describe":
                    tool.description = "Describe an image via OpenAI vision."
                if name == "search-mcp" and original.name == "web":
                    # Offer only providers with a usable key right now; the
                    # call path re-validates against this fresh enum.
                    providers = [
                        provider
                        for provider, ref in zip(
                            SEARCH_PROVIDERS, BUILTIN_ANY_OF["search-mcp"]
                        )
                        if has_usable_key(ref, config)
                    ]
                    if not providers:
                        continue
                    tool.inputSchema["properties"]["provider"] = {
                        "enum": providers,
                        "default": providers[0],
                    }
                    tool.inputSchema["properties"]["freshness"] = {
                        "enum": ["", "day", "week", "month", "year"],
                        "default": "",
                    }
                result[tool.name] = (name, original.name, tool)
        result[HEALTH_TOOL] = ("__gateway__", HEALTH_TOOL, self._health_tool())
        selection = self._selection_tool(config)
        if selection is not None:
            result[SELECTION_TOOL] = ("__gateway__", SELECTION_TOOL, selection)
        return result

    def _selection_tool(self, config: dict) -> types.Tool | None:
        """The Mode 1 native selection tool, defined by adaptive_preflight.

        Listed only while the effective preflight mode is 1: Modes 0, 2 and 3
        never call it, and its schema would cost every cold start. A mode
        change re-lists through tools/list_changed. Unlisted (not an error)
        when the module or its definition is unusable.
        """
        module = preflight_module()
        if module is None:
            return None
        try:
            if module.load_model_config(config).mode != module.MODE_NATIVE:
                return None
            doc = dict(module.host_selection_tool_definition())
            doc["name"] = SELECTION_TOOL
            schema = doc.get("inputSchema")
            if not isinstance(schema, dict):
                return None
            tool = slim_schema(types.Tool.model_validate(doc))
            jsonschema.Draft202012Validator.check_schema(tool.inputSchema)
            return tool
        except Exception:  # noqa: BLE001 - optional capability
            return None

    def _host_agent(self) -> str:
        """The connected host's self-reported client name, or ""."""
        try:
            params = self.server.request_context.session.client_params
            name = params.clientInfo.name
            return name[:64] if isinstance(name, str) else ""
        except Exception:  # noqa: BLE001 - no request context / client info
            return ""

    async def _run_selection(self, arguments: dict) -> types.CallToolResult:
        """Run host_selection off the event loop under a hard deadline."""
        config, _ = read_config()
        tool = self.tools(config).get(SELECTION_TOOL)
        module = preflight_module()
        if tool is None or module is None:
            return failed("Tool is unavailable in the current ui.api.json configuration.")
        try:
            jsonschema.validate(arguments, tool[2].inputSchema)
        except jsonschema.ValidationError:
            return failed("Arguments do not match this tool's currently available schema.")
        agent = self._host_agent()
        try:
            outcome = await asyncio.wait_for(
                asyncio.to_thread(module.host_selection, dict(arguments), agent=agent),
                timeout=self.selection_timeout,
            )
        except asyncio.TimeoutError:
            return failed("Capability selection timed out.")
        except Exception:  # noqa: BLE001 - host_selection must not break the gateway
            return failed("Capability selection failed.")
        if not isinstance(outcome, dict):
            return failed("Capability selection failed.")
        if outcome.get("ok"):
            text = outcome.get("context")
            return types.CallToolResult(content=[types.TextContent(
                type="text", text=redact(text if isinstance(text, str) else "", config))])
        error = outcome.get("error")
        return failed(redact(error, config) if isinstance(error, str) and error
                      else "Capability selection failed.")

    def _health_tool(self) -> types.Tool:
        """One consolidated health tool replacing the per-server copies."""
        return types.Tool(
            name="ae_health",
            description="Health, version and degraded reasons for active backends.",
            inputSchema={"type": "object", "properties": {}},
            annotations=types.ToolAnnotations(
                readOnlyHint=True, destructiveHint=False,
                idempotentHint=True, openWorldHint=False,
            ),
        )

    def _call_bundled(self, server: str, original: str, arguments: dict) -> tuple[Any, dict] | None:
        """Recheck readiness inside the executor, immediately before invocation."""
        with self.thread_locks[server]:
            config, _ = read_config()
            if original == "health":
                if not server_state(server, config)["visible"]:
                    return None
            else:
                name = public_name(server, original)
                live = self.tools(config, include_external=False).get(name)
                if live is None:
                    return None
                jsonschema.validate(arguments, live[2].inputSchema)
            result = asyncio.run(self.modules[server].mcp.call_tool(original, arguments))
            return result, config

    async def _run_bundled_locked(
        self, server: str, original: str, arguments: dict,
    ) -> tuple[Any, dict] | None:
        """Run a bundled call in a worker thread, holding the module lock until it ends.

        A worker thread cannot be interrupted. If the request is cancelled
        (notifications/cancelled, an ae_health deadline), the lock stays held
        until the thread has really finished, so the next call to the same
        module never runs beside it. The drain is shielded from anyio cancel
        scopes, which would otherwise cancel it again at once.
        """
        async with self.module_locks[server]:
            work = asyncio.ensure_future(
                asyncio.to_thread(self._call_bundled, server, original, arguments)
            )
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(work, return_exceptions=True)
                raise

    async def _probe_health(self, server: str) -> dict | None:
        """One backend's health entry; None when a bundled backend went hidden.

        Bundled backends keep the proven call_tool execution path (module
        lock + worker thread with its own loop) so blocking IO stays off
        the gateway loop; the FastMCP result (a list of content parts, or
        (parts, structured)) is parsed into the per-backend report.
        """
        try:
            if server in self.modules:
                outcome = await self._run_bundled_locked(server, "health", {})
                if outcome is None:
                    return None
                result, _ = outcome
                if isinstance(result, tuple):
                    parts, data = list(result[0]), result[1]
                elif isinstance(result, dict):
                    parts = [types.TextContent(
                        type="text", text=json.dumps(result))]
                    data = result
                else:
                    parts, data = list(result), None
                if not isinstance(data, dict):
                    data = {}
                    if len(parts) == 1 and parts[0].type == "text":
                        try:
                            parsed = json.loads(parts[0].text)
                            if isinstance(parsed, dict):
                                data = parsed
                        except ValueError:
                            pass
                extras = {
                    k: v
                    for k, v in data.items()
                    if k in ("server", "version", "degraded", "reason")
                }
                # Backends that report a provider-availability map
                # (embeddings: {"openai": bool, "local": bool}) keep it
                # in the consolidated report: smoke tests assert
                # credential rotation through it. Booleans only.
                inner = data.get("backends")
                if isinstance(inner, dict) and all(
                    isinstance(v, bool) for v in inner.values()
                ):
                    extras["backends"] = inner
                return {"status": data.get("status", "unknown"), **extras}
            config, _ = read_config()
            worker = self.current_external(server, config)
            if worker is None:
                return {"status": "unavailable"}
            if not any(tool.name == "health" for tool in worker.tools):
                # Most third-party servers have no health tool: do not call
                # one. A live, initialized, current session is reachable.
                return {"status": "ok"}
            response = await worker.call("health", {})
            text = "\n".join(
                c.text for c in response.content if c.type == "text"
            )
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload = _redact_payload(payload, config)
            # Same redaction the call_tool path applies: external
            # MCPs may echo environment values in error text. Only
            # provenance fields survive, string-clamped.
            return {
                "status": payload.get("status", "unknown"),
                **{
                    k: (v[:200] if isinstance(v, str) else v)
                    for k, v in payload.items()
                    if k in ("server", "version", "degraded", "reason")
                },
            }
        except Exception:  # noqa: BLE001 - one backend must not kill the rest
            return {"status": "error"}

    async def _run_health(self) -> types.CallToolResult:
        """Probe every visible backend concurrently under one deadline.

        A backend still running when the deadline passes is reported as
        "timeout" and its probe is cancelled in the background (a bundled
        probe keeps its module lock until its worker thread ends).
        """
        config, _ = read_config()
        visible = dict.fromkeys(server for server, _, _ in self.tools(config).values()
                                if server != "__gateway__")
        probes = {server: asyncio.ensure_future(self._probe_health(server))
                  for server in visible}
        try:
            if probes:
                await asyncio.wait(probes.values(), timeout=self.health_timeout)
        finally:
            for probe in probes.values():
                if not probe.done():
                    probe.cancel()
                    # Keep a reference while a cancelled probe drains.
                    self.background.add(probe)
                    probe.add_done_callback(self.background.discard)
        report: dict[str, Any] = {}
        for server, probe in probes.items():
            if not probe.done() or probe.cancelled():
                report[server] = {"status": "timeout"}
            elif probe.exception() is not None:
                report[server] = {"status": "error"}
            elif (entry := probe.result()) is not None:
                report[server] = entry
        problem = config_problem()
        if problem:
            report["ae_config"] = {
                "status": "invalid", "reason": problem, "file": str(config_path()),
                "effect": "cloud keys, external MCP servers and preflight are off until fixed",
            }
        overall = (
            "ok"
            if all(v.get("status") == "ok" for v in report.values()) or not report
            else "degraded"
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(report))],
            structuredContent={"status": overall, "backends": report},
        )

    def remember_session(self) -> None:
        """Remember connected clients for tools/list_changed notifications."""
        try:
            self.sessions.add(self.server.request_context.session)
        except LookupError:
            pass  # Direct unit invocation outside a protocol request.

    async def list_tools(self) -> list[types.Tool]:
        """Return currently usable tools; never include missing-key cloud tools."""
        self.remember_session()
        config, _ = read_config()
        return [entry[2] for entry in self.tools(config).values()]

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        """Gate stale names, validate current schemas, then execute the backend."""
        self.remember_session()
        if name == HEALTH_TOOL:
            return await self._run_health()
        if name == SELECTION_TOOL:
            return await self._run_selection(arguments or {})
        try:
            config, _ = read_config()
            entry = self.tools(config).get(name)
            if not entry:
                return failed(
                    "Tool is unavailable in the current ui.api.json configuration."
                )
            server, original, tool = entry
            if server in self.modules:
                # Bundled sync tools include blocking IO. Keep the MCP event
                # loop available for cancellation, list changes and other calls.
                outcome = await self._run_bundled_locked(server, original, arguments)
                if outcome is None:
                    return failed("Tool is unavailable in the current ui.api.json configuration.")
                result, config = outcome
                if isinstance(result, tuple):
                    response = types.CallToolResult(
                        content=list(result[0]), structuredContent=result[1]
                    )
                elif isinstance(result, dict):
                    response = types.CallToolResult(
                        content=[
                            types.TextContent(type="text", text=json.dumps(result))
                        ],
                        structuredContent=result,
                    )
                else:
                    response = types.CallToolResult(content=list(result))
                if (
                    response.structuredContent is None
                    and len(response.content) == 1
                    and response.content[0].type == "text"
                ):
                    try:
                        data = json.loads(response.content[0].text)
                        if isinstance(data, dict):
                            response.structuredContent = data
                    except ValueError:
                        pass
                if (
                    isinstance(response.structuredContent, dict)
                    and "error" in response.structuredContent
                ):
                    response.isError = True
            else:
                jsonschema.validate(arguments, tool.inputSchema)
                # External.run rechecks credentials and command when dispatching.
                response = await self.externals[server].call(original, arguments)

            return types.CallToolResult.model_validate(
                _redact_payload(response.model_dump(mode="json", by_alias=True), config)
            )
        except jsonschema.ValidationError:
            return failed("Arguments do not match this tool's currently available schema.")
        except Exception:
            return failed(
                "MCP execution failed. Verify input files and backend availability."
            )

    def parent_gone(self, proc_root: Path | None = None) -> bool:
        """True when procfs proves the spawning host has exited."""
        root = proc_root or Path("/proc")
        if not root.is_dir():
            return False
        return not parent_alive(root, os.getpid())

    async def teardown(self, timeout: float = 5.0) -> None:
        """Stop external workers and bundled modules' children (bounded, idempotent).

        Bundled modules that start their own subprocesses (task-router) expose
        an optional ``_shutdown``; it only ran when the module was executed
        standalone, never when hosted by this gateway.
        """
        async def modules() -> None:
            for module in list(self.modules.values()):
                hook = getattr(module, "_shutdown", None)
                if callable(hook):
                    try:
                        await asyncio.to_thread(hook)
                    except Exception:  # noqa: BLE001 - best effort during teardown
                        pass

        async def stop_all() -> None:
            await asyncio.gather(
                modules(), *(worker.stop() for worker in list(self.externals.values())),
                return_exceptions=True,
            )

        try:
            await asyncio.wait_for(stop_all(), timeout)
        except Exception:  # noqa: BLE001 - includes the timeout
            pass

    async def watch(self) -> None:
        """Refresh automatically; notifications carry no credential material."""
        tick = 0
        last_error = ""
        while True:
            # Every ~15s, leave when the owning host is gone. A live host is
            # never reaped, however long it has been running (otherwise a
            # healthy Claude Code / Hermes session would be killed).
            tick += 1
            if tick % 30 == 0 and self.parent_gone():
                print("[AgentEnhancements] gateway host exited; shutting down",
                      file=sys.stderr)
                await self.teardown()
                os._exit(0)
            try:
                config, _ = read_config()
                await self.refresh(config)
                current = json.dumps(
                    [
                        entry[2].model_dump(mode="json")
                        for entry in self.tools(config).values()
                    ],
                    sort_keys=True,
                )
                if current != self.signature:
                    self.signature = current
                    for session in list(self.sessions):
                        try:
                            await session.send_tool_list_changed()
                        except Exception:
                            self.sessions.discard(session)
                last_error = ""
            except Exception as exc:  # noqa: BLE001 - the watcher must survive
                # One bad configuration entry must not stop refreshes or the
                # orphan check. Log each distinct failure once, by type only.
                kind = type(exc).__name__
                if kind != last_error:
                    last_error = kind
                    print(f"[AgentEnhancements] gateway refresh failed: {kind}",
                          file=sys.stderr)
            await asyncio.sleep(0.5)

    @asynccontextmanager
    async def lifespan(self, _server: Server):
        """Own watcher and child lifetimes within the native stdio connection."""
        await self.load()
        watcher = asyncio.create_task(self.watch())
        try:
            yield {}
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            await self.teardown()


async def main() -> None:
    """Run one native gateway; no launcher or explicit agent call is required."""
    from project_paths import environment
    os.environ.update(environment())
    gateway = Gateway()
    loop = asyncio.get_running_loop()
    exiting: list[asyncio.Task] = []

    async def leave() -> None:
        await gateway.teardown()
        os._exit(0)

    def on_signal() -> None:
        # Default SIGTERM would orphan task-router tasks and external children.
        if not exiting:
            exiting.append(asyncio.ensure_future(leave()))

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, on_signal)
        except (NotImplementedError, ValueError, RuntimeError):
            pass
    async with stdio_server() as (reader, writer):
        await gateway.server.run(
            reader,
            writer,
            gateway.server.create_initialization_options(
                notification_options=NotificationOptions(tools_changed=True)
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
