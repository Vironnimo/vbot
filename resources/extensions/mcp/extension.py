"""Bundled MCP integration: connection management and ordinary vBot Tools.

``MCPService`` owns the saved connections, one ``ConnectionRunner`` per
connection, and the Tools each connection publishes: the connection Tool
``mcp_<id>`` and one deferred follower per remote Tool. Finding and describing
catalog items lives in ``_discovery``, the management surface in
``_management``, and the protocol client in ``client``.

The protocol client imports the MCP SDK and its HTTP stack, about half a second
of imports, so it loads in a worker once a connection exists: at start when
connections are saved, else when the first one is saved. Loading the Extension
and running it without connections never imports the SDK.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from types import EllipsisType
from typing import TYPE_CHECKING, Any

from core.extensions import ExtensionAPI
from core.extensions.operations import PENDING_INPUTS_RESOURCE, ExtensionHost
from core.secrets import credential_name_key
from core.secrets.agent_secrets import EMPTY_MASKER
from core.storage import SettingsConflictError
from core.tools._programmatic_results import result_too_large
from core.tools.availability import resolve_tool_access
from core.tools.contracts import declared_parameters
from core.tools.tools import (
    ToolContext,
    ToolNotFoundError,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.workers import settle_before_cancelling

from ._arguments import browse_normalizer, connection_display
from ._background import BackgroundCalls
from ._catalog import CatalogSummaries, catalog_summary
from ._definitions import (
    GUIDANCE_PREVIEW_CHARACTERS,
    MAX_FINISHED_JOBS,
    MCP_MESSAGES,
    MCP_OPERATION_DESCRIPTIONS,
    MCP_OPERATIONS,
    MCP_PARAMETERS,
    SEARCH_PAGE_SIZE,
    SEARCH_SUMMARY_CHARACTERS,
    SUMMARY_CHARACTERS,
    TARGET_FINGERPRINT_LENGTH,
    TOOL_NAME_HASH_LENGTH,
    TOOL_NAME_LABEL_LENGTH,
)
from ._discovery import (
    DescribeOutcome,
    arguments_schema,
    catalog_entries,
    describe_page,
    describe_payload,
    entry_operation,
    invalid_target_arguments,
    lookup,
    names_denied_tool,
    noted,
    permitted_catalog,
    remote_tool_name,
    resolve,
    search_page,
    standard_tool_name,
    target_arguments,
    target_for,
    unsupported_operation,
)
from ._invocation import CANONICAL_CONTEXT
from ._management import (
    CONNECTIONS_RESOURCE,
    JOBS_RESOURCE,
    ConnectionManagement,
    ManagementJobs,
    _credential_names,
    register_management,
)
from ._recovery import TaskRecovery
from ._standard import referenced_tool, standard_tools, unknown_prompt
from .config import ConnectionStore, validate_connection
from .content import ContentStore
from .interactions import InputRequests

if TYPE_CHECKING:
    from .client import ConnectionRunner, InvalidToolResultError

__all__ = [
    "GUIDANCE_PREVIEW_CHARACTERS",
    "MAX_FINISHED_JOBS",
    "MCPService",
    "MCP_MESSAGES",
    "MCP_OPERATIONS",
    "MCP_OPERATION_DESCRIPTIONS",
    "MCP_PARAMETERS",
    "SEARCH_PAGE_SIZE",
    "SEARCH_SUMMARY_CHARACTERS",
    "TARGET_FINGERPRINT_LENGTH",
    "TOOL_NAME_HASH_LENGTH",
    "TOOL_NAME_LABEL_LENGTH",
    "register",
    "remote_tool_name",
]

_DETAIL_CHARACTERS = 300


async def _load_protocol_client() -> None:
    """Import ``client`` and with it the MCP SDK in a worker, off the Event Loop.

    The service's own imports of ``client`` and its protocol modules then find
    them loaded.
    """
    await run_tool_worker(importlib.import_module, ".client", __package__)


@dataclass
class _ConnectionLock:
    lock: asyncio.Lock
    users: int = 0


@dataclass
class _PublishedCallbacks:
    runner: ConnectionRunner
    handler: Any
    normalizer: Callable[[Any], Any]
    ready: Callable[[], bool]
    refresh: Callable[[ToolContext], Awaitable[None]]
    background_tasks: Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any] | None]]
    remote_handlers: dict[str, Any] = field(default_factory=dict)
    standard_handlers: dict[str, Any] = field(default_factory=dict)


class MCPService:
    def __init__(self, api: ExtensionAPI) -> None:
        self.api = api
        self.management = ConnectionManagement(self)
        self.host: ExtensionHost | None = None
        self.store: ConnectionStore | None = None
        self.content: ContentStore | None = None
        self.connections: dict[str, dict[str, Any]] = {}
        self.runners: dict[str, ConnectionRunner] = {}
        self._published_callbacks: dict[str, _PublishedCallbacks] = {}
        self.inputs = InputRequests(on_change=self._inputs_changed)
        # One revision for every change this service publishes to accessors.
        self._revision = 0
        self.jobs = ManagementJobs(self.inputs, on_finish=self._job_finished)
        # Serializes changes to the saved connections; held only while they change.
        self._lock = asyncio.Lock()
        # Per connection while in use: runner changes and the calls that select a runner.
        self._runner_locks: dict[str, _ConnectionLock] = {}
        # Per connection, the last catalog and what its description shows of it.
        self.catalogs = CatalogSummaries(api.logger)
        self._closed = False
        self._closing = False
        self._changes: set[asyncio.Task[dict[str, Any]]] = set()
        self._close_task: asyncio.Task[None] | None = None
        self._startup_error: str | None = None
        self.recovery: TaskRecovery | None = None
        self.background: BackgroundCalls | None = None

    async def start(self, host: ExtensionHost) -> None:
        if host.state_dir is None:
            raise RuntimeError("MCP requires an owner-bound Extension host")
        self.host = host
        self.store = ConnectionStore(host.state_dir)
        self.content = ContentStore(host, self.api.operations.tool_registry)
        try:
            self.connections = await run_tool_worker(self.store.load)
        except (ValueError, OSError) as error:
            self._startup_error = str(error)
            self.api.logger.warning("MCP configuration could not be loaded: %s", error)
            return
        for issue in self.store.issues:
            self.api.logger.warning(
                "MCP configuration issue: %s", json.dumps(issue, ensure_ascii=True)
            )
        # Saved summaries first, so each connection Tool starts with its known names.
        self.recovery = TaskRecovery(
            host, self.api.logger, content=self.content, finish=self._finish_background
        )
        async with asyncio.TaskGroup() as opening:
            opening.create_task(self.catalogs.open(host))
            opening.create_task(self.recovery.open())
        self.background = BackgroundCalls(self.recovery, self._finish_background)
        if self.connections:
            await _load_protocol_client()
        for config in self.connections.values():
            self._runner(config)
            if config["enabled"]:
                self._runner(config).start()
        await self.background.resume(self.runners)
        await self.recovery.resume(self.runners)

    async def close(self) -> None:
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(self._close(), name="mcp-close")
        await settle_before_cancelling(self._close_task)

    async def _close(self) -> None:
        if self._changes:
            await asyncio.gather(*self._changes, return_exceptions=True)
        self._closed = True
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.catalogs.close)
            cleanup.push_async_callback(self._close_runners)
            cleanup.push_async_callback(self.jobs.close)
            if self.recovery is not None:
                cleanup.push_async_callback(self.recovery.close)
            if self.background is not None:
                await self.background.close()

    async def _close_runners(self) -> None:
        results = await asyncio.gather(
            *(runner.close() for runner in self.runners.values()), return_exceptions=True
        )
        self.runners.clear()
        self._published_callbacks.clear()
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def _inputs_changed(self, request_id: str) -> None:
        """Tell accessors that the pending inputs gained or lost *request_id*."""
        self._changed(PENDING_INPUTS_RESOURCE, [request_id])

    def _connection_changed(self, *identifiers: str) -> None:
        """Tell accessors that what ``status`` reports for *identifiers* changed."""
        self._changed(CONNECTIONS_RESOURCE, list(identifiers))

    def _state_changed(self, identifier: str) -> None:
        runner = self.runners.get(identifier)
        if self.recovery is not None and runner is not None and runner.state == "connected":
            self.recovery.wake(identifier)
        self._connection_changed(identifier)

    def _job_finished(self, job_id: str) -> None:
        self._changed(JOBS_RESOURCE, [job_id])

    def _changed(self, resource: str, ids: list[str]) -> None:
        host = self.host
        if self._closed or host is None or host.publish_change is None:
            return
        self._revision += 1
        try:
            host.publish_change(resource, ids, self._revision)
        except ValueError:
            # The registration retired for a reload or disable, which
            # invalidates every Extension surface itself.
            self.api.logger.debug("MCP %s change not published: registration retired", resource)

    @asynccontextmanager
    async def _connection_lock(self, identifier: str) -> AsyncIterator[None]:
        """Hold *identifier*'s runner lock; it is dropped once nobody holds or awaits it."""
        entry = self._runner_locks.setdefault(identifier, _ConnectionLock(asyncio.Lock()))
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if not entry.users:
                del self._runner_locks[identifier]

    async def _change_connection(
        self,
        identifier: str,
        change: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
    ) -> dict[str, Any]:
        """Keep admitted persistence, runner replacement and publication together."""
        async with self._connection_lock(identifier):
            if self._closing:
                raise ValueError("MCP Extension is not running")
            self._host()
            task = asyncio.create_task(change(), name=f"mcp-change:{identifier}")
            self._changes.add(task)
            task.add_done_callback(self._changes.discard)
            return await settle_before_cancelling(task)

    def _host(self) -> ExtensionHost:
        if self.host is None or self._closed:
            raise ValueError("MCP Extension is not running")
        return self.host

    def _runner(self, config: dict[str, Any]) -> ConnectionRunner:
        from .client import ConnectionRunner

        identifier = config["id"]
        if identifier not in self.runners:
            self.runners[identifier] = ConnectionRunner(
                config,
                self._host(),
                self.inputs,
                self._publish,
                authorize=lambda context: self._authorize(context, identifier),
                masker=lambda: (
                    registry.secret_masker
                    if (registry := self.api.operations.tool_registry) is not None
                    else EMPTY_MASKER
                ),
                recovery=self.recovery,
                preferred_transport=self.catalogs.prepare(config),
                on_change=lambda: self._state_changed(identifier),
            )
            self._publish_known(self.runners[identifier])
        return self.runners[identifier]

    def _publish_known(self, runner: ConnectionRunner) -> None:
        """Publish a new runner with the last catalog of its server.

        An Agent can keep using the actions and saved results it knows. A call
        connects first and must pass the live schema check before it is sent.
        """
        catalog = self.catalogs.catalog(runner.id)
        if catalog is not None:
            try:
                runner.catalog = catalog
                self._publish(runner, catalog, remembered=True)
                return
            except (ValueError, TypeError, KeyError) as error:
                # Saved by a version with other Tool rules; the server reports it again.
                self.api.logger.warning(
                    "MCP saved catalog ignored (connection=%s): %s", runner.id, error
                )
                runner.catalog = {}
        self._publish(runner, None)

    def _connection(self, identifier: str) -> dict[str, Any]:
        config = self.connections.get(identifier)
        if config is None:
            raise ValueError(f"Unknown MCP connection: {identifier}")
        return config

    def _publish(
        self, runner: ConnectionRunner, catalog: dict[str, Any] | None, *, remembered: bool = False
    ) -> None:
        """Publish the connection Tool and the remote Tools of *catalog*.

        ``None`` means no catalog is known: ``target`` keeps listing the last known
        Tool names and no remote Tool is registered.
        """
        if self._closing or self._closed or self.runners.get(runner.id) is not runner:
            return
        removed = runner.id not in self.connections
        if catalog is not None and not removed and not remembered:
            instructions = catalog.get("instructions")
            self.catalogs.record(
                runner.id,
                catalog_summary(
                    catalog,
                    runner.config,
                    runner.active_transport,
                    runner.redact(instructions) if isinstance(instructions, str) else "",
                ),
                catalog,
            )
            self._connection_changed(runner.id)
        parent = f"mcp_{runner.id}"
        about = self.connections.get(runner.id, runner.config).get("description")
        unavailable = MCP_MESSAGES["removed" if removed else "disabled"].format(
            connection=runner.id
        )

        def target_fields(target: str) -> tuple[str, ...]:
            entries, _fingerprint = lookup(catalog_entries(runner.id, runner.catalog, None), target)
            return (
                tuple(declared_parameters(arguments_schema(entries[0]))[0])
                if len(entries) == 1
                else ()
            )

        callbacks = self._published_callbacks.get(runner.id)
        if callbacks is None or callbacks.runner is not runner:

            def ready() -> bool:
                return bool(self.connections.get(runner.id, {}).get("enabled"))

            async def refresh(context: ToolContext) -> None:
                admitted = await self._admit(runner.id, context, catalog_only=True)
                if isinstance(admitted, dict):
                    raise ValueError(admitted["error"]["message"])

            async def background_tasks(
                context: ToolContext, arguments: dict[str, Any]
            ) -> dict[str, Any] | None:
                return await self._background_tasks(runner.id, context, arguments)

            callbacks = _PublishedCallbacks(
                runner,
                self._handler(runner),
                browse_normalizer(parent, target_fields, lambda: float(runner.config["timeout"])),
                ready,
                refresh,
                background_tasks,
            )
            self._published_callbacks[runner.id] = callbacks
        declarations = [
            {
                "name": parent,
                "description": self.catalogs.description(runner.id, about),
                "summary": self.catalogs.summary(runner.id, about),
                "parameters": self.catalogs.parameters(runner.id),
                "handler": callbacks.handler,
                "catalog_refresh": callbacks.refresh,
                "background_tasks": callbacks.background_tasks,
                "ready": callbacks.ready,
                "readiness_hint": unavailable,
                "parallel_safe": False,
                "open_input_schema": True,
                "requires_opt_in": True,
                "argument_normalizer": callbacks.normalizer,
                "display": connection_display(callbacks.normalizer),
                "announce_changes": ["parameters.target"],
                # Secret values leave the machine to this server only where allowed.
                "secret_sinks": {"arguments": "external_tools"},
            }
        ]
        remote_handlers: dict[str, Any] = {}
        for tool in (catalog or {}).get("tools", []):
            # Registry names contain only a short label and a hash. Keep the
            # full remote name searchable even when it exceeds the summary limit.
            name = tool["name"]
            description = tool.get("description") or tool.get("title") or name
            if len(name) > SUMMARY_CHARACTERS and name not in description:
                description = f"{name}\n{description}"
            parameters = tool["inputSchema"]
            target = target_for("tool", name, tool)
            handler = callbacks.remote_handlers.get(target)
            if handler is None:
                handler = self._handler(runner, name, copy.deepcopy(parameters))
            remote_handlers[target] = handler
            declarations.append(
                {
                    "name": remote_tool_name(runner.id, name),
                    "summary": name[:SUMMARY_CHARACTERS].strip() or None,
                    "description": description,
                    "parameters": parameters,
                    "handler": handler,
                    "ready": callbacks.ready,
                    "readiness_hint": unavailable,
                    "parallel_safe": False,
                    "open_input_schema": True,
                    "deferred": True,
                    "catalog_visible": False,
                    "activation": "follows",
                    "activation_source": parent,
                    "secret_sinks": dict.fromkeys(
                        declared_parameters(parameters)[0], "external_tools"
                    ),
                }
            )
        declarations.extend(
            standard_tools(
                self,
                runner,
                catalog,
                callbacks.ready,
                unavailable,
                callbacks.ready(),
                callbacks.standard_handlers,
            )
        )
        self.api.operations.replace_tools(runner.id, declarations)
        callbacks.remote_handlers = remote_handlers

    def _gone(self, connection: str) -> dict[str, Any] | None:
        """The failure for a call that finds the Extension stopped or *connection* removed.

        Both leave nothing to run; checked before any effect so neither reads as
        an access denial or an unknown outcome.
        """
        if self.host is None or self._closing or self._closed:
            return tool_failure("mcp_request_failed", MCP_MESSAGES["not_running"], retryable=True)
        if connection not in self.connections:
            return tool_failure(
                "mcp_request_failed",
                MCP_MESSAGES["removed"].format(connection=connection),
                retryable=False,
            )
        return None

    async def _authorize(
        self, context: ToolContext, connection: str | None = None
    ) -> tuple[str, ...]:
        """Recheck the ordinary Tool policy when a queued invocation begins."""
        from .client import ToolChangedError

        reference = (
            referenced_tool(connection, context.tool_name, context.public_arguments)
            if connection is not None
            else None
        )
        allowed = (
            await self._allowed(context)
            if reference is None
            else await self._catalog_access(context)
        )
        for name in filter(None, (context.tool_name, reference)):
            if name not in allowed:
                if self._registered(name) is None:
                    raise ToolChangedError(name)
                raise ValueError(MCP_MESSAGES["access_denied"])
        if reference == "":
            raise ValueError(MCP_MESSAGES["access_denied"])
        return allowed

    def _registered(self, name: str) -> Any:
        """The Tool registered as *name*, or ``None`` once a refresh removed it."""
        registry = self.api.operations.tool_registry
        assert registry is not None
        try:
            return registry.get(name)
        except ToolNotFoundError:
            return None

    def _refused(self, name: str) -> dict[str, Any]:
        """Why *name* is not among the allowed Tools: the server dropped it, or no access."""
        if self._registered(name) is None:
            return tool_failure("mcp_tool_changed", MCP_MESSAGES["tool_changed"].format(tool=name))
        return tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])

    async def _admit(
        self,
        connection: str,
        context: ToolContext,
        *,
        management_action: str | None = None,
        catalog_only: bool = False,
    ) -> ConnectionRunner | dict[str, Any]:
        """Authorize against the current runner and wait for a catalog only when needed."""
        # The loader retains its own dispatch and Run guards while it checks
        # access to this connection. Replacing its ToolContext would drop them.
        name = f"mcp_{connection}" if catalog_only else context.tool_name
        async with self._connection_lock(connection):
            if gone := self._gone(connection):
                return gone
            config = self._connection(connection)
            if not config["enabled"]:
                return tool_failure(
                    "mcp_access_denied",
                    MCP_MESSAGES["disabled"].format(connection=connection),
                    retryable=False,
                )
            if name not in await self._allowed(context):
                return self._refused(name)
            if management_action != "search":
                await context.revalidate_permissions()
            runner = self._runner(config)
        if management_action is None and (runner.state != "connected" or not runner.catalog):
            # A handshake can wait for sign-in. Do not block management while it runs.
            prepared = self._registered(name)
            try:
                await runner.ensure_catalog()
            except ValueError as error:
                return self._not_sent(runner, error)
            if gone := self._gone(connection):
                return gone
            if self.runners.get(connection) is not runner:
                return tool_failure("mcp_request_failed", MCP_MESSAGES["reconfigured"])
            if not self.connections[connection]["enabled"]:
                return tool_failure(
                    "mcp_access_denied", MCP_MESSAGES["disabled"].format(connection=connection)
                )
            if name not in await self._allowed(context):
                return self._refused(name)
            registered = self._registered(name)
            if prepared is None or registered is None or registered.handler is not prepared.handler:
                return tool_failure(
                    "mcp_tool_changed", MCP_MESSAGES["tool_changed"].format(tool=name)
                )
            await context.revalidate_permissions()
        return runner

    def _handler(
        self,
        owner: ConnectionRunner,
        remote: str | None = None,
        schema: dict[str, Any] | None = None,
    ) -> Any:
        async def invoke(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
            # A management search can follow a settings change. A prepared
            # invocation must keep its endpoint and input contract.
            runner = await self._admit(
                owner.id,
                context,
                management_action=arguments["action"] if remote is None else None,
            )
            if isinstance(runner, dict):
                return runner
            if remote is None:
                try:
                    return await self._browse(runner, context, arguments)
                except ValueError as error:
                    return tool_failure("mcp_request_failed", str(error))
            current = next(
                (tool for tool in runner.catalog.get("tools", []) if tool["name"] == remote),
                None,
            )
            registered = self._registered(context.tool_name)
            if (
                runner is not owner
                or registered is None
                or registered.handler is not invoke
                or current is None
                or current["inputSchema"] != schema
                or (
                    context.input_contract is not None
                    and context.input_contract.input_schema != schema
                )
            ):
                return tool_failure(
                    "mcp_tool_changed",
                    MCP_MESSAGES["tool_changed"].format(tool=remote),
                )
            return await self._call(
                runner,
                context,
                "tools/call",
                {"name": remote, "arguments": arguments},
                source=remote,
            )

        return invoke

    async def _allowed(self, context: ToolContext) -> tuple[str, ...]:
        host = self._host()
        agent = (
            await host.resolve_tool_agent_async(context)
            if host.resolve_tool_agent_async is not None
            else await run_tool_worker(host.resolve_tool_agent, context)
        )
        registry = self.api.operations.tool_registry
        if registry is None:
            raise RuntimeError("MCP Tools are not bound")
        # A restricted or denied connection cannot activate its followers, even
        # when a caller names a remote Tool directly or it waited in the queue.
        tools = [
            tool
            for tool in registry.list_tools()
            if (context.tool_restriction is None or tool.name in context.tool_restriction)
            and context.tool_denial(tool.name) is None
        ]
        return resolve_tool_access(
            agent.tool_access,
            tools,
            agent.memory_prompt_mode,
            workspace=agent.workspace,
        ).allowed_tools

    async def _catalog_access(self, context: ToolContext) -> tuple[str, ...]:
        """Intersect current Agent policy and the Run's authority after publication."""
        allowed = await self._allowed(context)
        if context.catalog_allowed_tools is not None:
            live = set(context.catalog_allowed_tools())
            return tuple(name for name in allowed if name in live)
        return tuple(name for name in allowed if context.can_call(name))

    async def _browse(
        self, runner: ConnectionRunner, context: ToolContext, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Run one normalized search, describe, call, or read of the connection Tool."""
        if self.content is None:
            raise RuntimeError("MCP content store was not initialized")
        allowed = await self._allowed(context)
        if f"mcp_{runner.id}" not in allowed:
            return tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
        action = arguments["action"]
        if action in {"read", "cancel"}:
            result = await self._result_action(runner, context, arguments)
            assert result is not None
            return result
        if not runner.catalog or runner.state != "connected":
            try:
                await runner.invoke("catalog", {})
            except ValueError as error:
                return self._not_sent(runner, error)
            # Reconnecting can publish new Tools; resolve followers against that catalog.
            gone = self._gone(runner.id)
            if gone is not None:
                return gone
            allowed = await self._allowed(context)
            if not self._connection(runner.id)["enabled"]:
                return tool_failure(
                    "mcp_access_denied",
                    MCP_MESSAGES["disabled"].format(connection=runner.id),
                    retryable=False,
                )
            if f"mcp_{runner.id}" not in allowed:
                return tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
        entries = catalog_entries(runner.id, runner.catalog, allowed)
        if action == "search":
            return self._search(runner, context, arguments, entries)
        if action == "describe":
            return await self._describe(runner, context, arguments["targets"], entries, allowed)
        entry, note, failure = self._resolve(runner, entries, arguments, allowed)
        if failure is not None:
            return failure
        assert entry is not None
        result = await self._call_target(runner, context, entry, arguments, allowed)
        return result if note is None else noted(result, note)

    def _resolve(
        self,
        runner: ConnectionRunner,
        entries: list[dict[str, Any]],
        arguments: dict[str, Any],
        allowed: tuple[str, ...],
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]:
        entry, note, failure = resolve(entries, arguments)
        if (
            failure is not None
            and failure["error"]["code"] == "mcp_unknown_target"
            and names_denied_tool(runner.id, runner.catalog, arguments["target"], allowed)
        ):
            failure = tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
        return entry, note, failure

    async def _describe(
        self,
        runner: ConnectionRunner,
        context: ToolContext,
        targets: list[str],
        entries: list[dict[str, Any]],
        allowed: tuple[str, ...],
    ) -> dict[str, Any]:
        outcomes: list[DescribeOutcome] = []
        shown: set[str] = set()
        for target in targets:
            arguments = {"action": "describe", "target": target}
            entry, note, failure = self._resolve(runner, entries, arguments, allowed)
            if entry is not None:
                # Two spellings of one item show it once.
                if entry["target"] in shown:
                    continue
                shown.add(entry["target"])
            outcomes.append((target, entry, note, failure))
        if len(outcomes) == 1:
            _, entry, note, failure = outcomes[0]
            if failure is not None:
                return failure
            assert entry is not None
            source = entry["name"] if entry["kind"] == "tool" else None
            return await self._present(
                runner, context, describe_payload(entry, note), source=source
            )
        failures = [outcome[3] for outcome in outcomes if outcome[3] is not None]
        if len(failures) == len(outcomes):
            codes = {failure["error"]["code"] for failure in failures}
            problems = "\n".join(
                f"- {target}: {failure['error']['message']}"
                for target, _, _, failure in outcomes
                if failure is not None
            )
            return tool_failure(
                codes.pop() if len(codes) == 1 else "mcp_unknown_target",
                MCP_MESSAGES["describe_failed"].format(problems=problems),
            )
        return tool_success(
            describe_page(
                outcomes, complete=context.programmatic or not context.result_payloads_available
            )
        )

    async def _background_tasks(
        self, connection: str, context: ToolContext, arguments: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Resolve only this group's work. No server call is needed for stored results."""
        runner = self.runners.get(connection)
        if runner is None or self._gone(connection) or not self.connections[connection]["enabled"]:
            return None
        allowed = await self._allowed(context)
        group = f"mcp_{connection}"
        if (
            group not in allowed
            or not context.can_call(group)
            or not context.can_call("background_tasks")
        ):
            return None
        if arguments["action"] == "list":
            if self.background is None:
                return None
            tasks = await self.background.list_tasks(context, connection, allowed)
            if not context.can_call(group) or not context.can_call("background_tasks"):
                return None
            return tool_success({"tasks": tasks})
        if arguments["action"] not in {"read", "status", "stop"} or not arguments.get("id"):
            return None
        action = "cancel" if arguments["action"] == "stop" else "read"
        return await self._result_action(runner, context, {**arguments, "action": action})

    async def _result_action(
        self,
        runner: ConnectionRunner,
        context: ToolContext,
        arguments: dict[str, Any],
    ) -> dict[str, Any] | None:
        """The shared Tool tries several groups. Only management reports a local miss."""
        assert self.content is not None
        shared = "id" in arguments
        identifier = arguments["id" if shared else "result_id"]
        cancel = arguments["action"] == "cancel"
        try:
            document = (
                await self.background.load_result(identifier, context, runner.id)
                if self.background is not None and not identifier.startswith("res_")
                else None
            )
            if cancel and document is None:
                if shared:
                    return None
                return tool_failure(
                    "invalid_arguments",
                    "No background call with this result_id is available in this Session.",
                )
            if document is None and self.recovery is not None and not identifier.startswith("res_"):
                document = await self.recovery.load_result(identifier, context, runner.id)
            if document is None:
                document = await self.content.load_result(identifier, context, runner.id)
        except ValueError as error:
            return None if shared else tool_failure("invalid_arguments", str(error))
        source = document.get("source_tool")
        if document.get("source"):
            source = remote_tool_name(runner.id, document["source"])
        group = f"mcp_{runner.id}"
        required_tools = document.get("required_tools", ())
        saved_payload = document["payload"]

        async def permitted() -> bool:
            # Management dispatches the connection itself. A shared read also
            # needs its source in the current Run's actual dispatch allowlist.
            await context.revalidate_permissions()
            allowed = (
                await self._catalog_access(context) if shared else await self._allowed(context)
            )
            if any(name not in allowed for name in required_tools):
                return False
            if source == standard_tool_name(runner.id, "catalog", {}) and (
                permitted_catalog(runner.id, saved_payload, allowed) is not saved_payload
            ):
                return False
            if shared and (
                not source
                or not context.can_call("background_tasks")
                or not context.can_call(group)
                or not context.can_call(source)
            ):
                return False
            return (
                self.runners.get(runner.id) is runner
                and self.connections.get(runner.id, {}).get("enabled", False)
                and group in allowed
                and (not source or source in allowed)
            )

        if not await permitted():
            return (
                None if shared else tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
            )
        if cancel:
            assert self.background is not None
            return await self.background.cancel(identifier)
        try:
            document = {
                **document,
                "payload": await self.content.protect(document["payload"], context),
            }
            page = await run_tool_worker(
                self.content.read_result, document, arguments, programmatic=context.programmatic
            )
            result = tool_success(page)
        except OverflowError:
            result = result_too_large()
        except ValueError as error:
            result = tool_failure("invalid_arguments", str(error))
        # Masking and selecting a page run asynchronously. A revocation during
        # either must apply even to error messages describing the saved fields.
        if not await permitted():
            return (
                None if shared else tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
            )
        return result

    def _not_sent(self, runner: ConnectionRunner, error: Exception) -> dict[str, Any]:
        """The failure for a request that never ran: refused by the server, or not sent."""
        from .client import InvocationNotSentError

        detail = runner.redact(str(error))[:_DETAIL_CHARACTERS]
        if isinstance(error, InvocationNotSentError) and error.cancelled:
            return tool_failure(
                "mcp_request_failed", MCP_MESSAGES["cancelled_before_send"], retryable=True
            )
        refused = error.refused if isinstance(error, InvocationNotSentError) else None
        if refused is not None:
            message = "rate_limited" if refused == HTTPStatus.TOO_MANY_REQUESTS else "refused"
            return tool_failure(
                "mcp_request_refused",
                MCP_MESSAGES[message].format(connection=runner.id, detail=detail),
                retryable=message == "rate_limited",
            )
        return tool_failure(
            "mcp_request_failed",
            MCP_MESSAGES["unreachable"].format(connection=runner.id, detail=detail),
            retryable=True,
        )

    def _search(
        self,
        runner: ConnectionRunner,
        context: ToolContext,
        arguments: dict[str, Any],
        entries: list[dict[str, Any]],
    ) -> dict[str, Any]:
        content = self.content
        assert content is not None

        def attach(payload: dict[str, Any]) -> str:
            return content.attach(payload, context, runner.id)

        instructions = next(
            (
                entry["definition"].get("instructions") or ""
                for entry in entries
                if entry["kind"] == "connection"
            ),
            "",
        )
        return tool_success(
            search_page(
                runner.id,
                instructions,
                entries,
                arguments,
                # Outside a Session nothing reads a saved result later: return everything.
                attach if context.result_payloads_available else None,
                programmatic=context.programmatic,
            )
        )

    async def _call_target(
        self,
        runner: ConnectionRunner,
        context: ToolContext,
        entry: dict[str, Any],
        arguments: dict[str, Any],
        allowed: tuple[str, ...],
    ) -> dict[str, Any]:
        if entry["kind"] == "connection":
            return tool_failure("invalid_arguments", MCP_MESSAGES["call_invalid"])
        inputs, problem = target_arguments(entry, arguments.get("arguments", {}))
        if problem is not None:
            return invalid_target_arguments(entry, runner.redact(problem))
        # CLI aliases and exact protocol operations reach the same follower.
        # Neither spelling may bypass its policy or queued authorization.
        operation = entry_operation(entry)
        name = standard_tool_name(
            runner.id, operation, inputs if entry["kind"] == "operation" else entry["definition"]
        )
        if name not in allowed:
            if (
                entry["kind"] == "operation"
                and operation == "prompts/get"
                and self._registered(name) is None
            ):
                return unknown_prompt(runner, inputs["name"])
            return tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
        if entry["kind"] == "resource":
            inputs = {"uri": entry["definition"]["uri"]}
        elif entry["kind"] == "operation" and operation == "prompts/get":
            inputs = inputs.get("arguments") or {}
        registry = self.api.operations.tool_registry
        if registry is None:
            raise RuntimeError("MCP Tools are not bound")
        token = CANONICAL_CONTEXT.set(context)
        try:
            return await registry.dispatch(
                replace(context, tool_name=name, input_contract=None), inputs, allowed
            )
        finally:
            CANONICAL_CONTEXT.reset(token)

    async def _call(
        self,
        runner: ConnectionRunner,
        context: ToolContext,
        operation: str,
        arguments: dict[str, Any],
        *,
        source: str | None = None,
    ) -> dict[str, Any]:
        if operation == "tools/call" and self.background is not None:
            return await self.background.invoke(runner, context, arguments)
        return await self._complete_call(
            runner,
            context,
            operation,
            runner.invoke(operation, arguments, context),
            source=source,
        )

    async def _finish_background(
        self,
        runner: ConnectionRunner | str,
        context: ToolContext,
        arguments: dict[str, Any],
        invocation: Awaitable[dict[str, Any]],
    ) -> dict[str, Any]:
        if isinstance(runner, str):
            # A saved reply needs no connection. Its caller retries an ``OSError``.
            payload = await invocation
            try:
                return await self._present(runner, context, payload, source=arguments.get("name"))
            except ValueError as error:
                return self._result_unavailable(runner, error)
        return await self._complete_call(
            runner, context, "tools/call", invocation, source=arguments.get("name")
        )

    async def _complete_call(
        self,
        runner: ConnectionRunner,
        context: ToolContext,
        operation: str,
        invocation: Awaitable[dict[str, Any]],
        *,
        source: str | None = None,
    ) -> dict[str, Any]:
        from ._tasks import TaskEndedError
        from .client import (
            READ_OPERATIONS,
            InvalidToolResultError,
            InvocationNotSentError,
            SubscriptionEndedError,
            TaskAccessChangedError,
            ToolChangedError,
            UnsupportedOperationError,
        )

        try:
            payload = await invocation
        except UnsupportedOperationError:
            if context.tool_name != f"mcp_{runner.id}":
                return tool_failure(
                    "mcp_operation_unsupported",
                    MCP_MESSAGES["unsupported"].format(operation=operation),
                    retryable=False,
                )
            return unsupported_operation(operation)
        except TaskAccessChangedError:
            return tool_failure(
                "mcp_access_denied",
                "The task request was sent, but access changed while waiting for the reply.",
                retryable=False,
            )
        except ToolChangedError as error:
            return tool_failure(
                "mcp_tool_changed",
                MCP_MESSAGES["tool_changed"].format(tool=error),
            )
        except InvocationNotSentError as error:
            if error.denied:
                return tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
            return self._not_sent(runner, error)
        except InvalidToolResultError as error:
            return await self._invalid_result(runner, context, error, source=source)
        except SubscriptionEndedError as error:
            return tool_failure("mcp_subscription_ended", str(error), retryable=False)
        except TaskEndedError as error:
            detail = runner.redact(str(error))[:_DETAIL_CHARACTERS]
            return tool_failure("mcp_task_ended", MCP_MESSAGES["task_ended"].format(detail=detail))
        except ValueError as error:
            detail = runner.redact(str(error))[:_DETAIL_CHARACTERS]
            if operation in READ_OPERATIONS:
                return tool_failure(
                    "mcp_call_unconfirmed",
                    MCP_MESSAGES["read_unconfirmed"].format(detail=detail),
                    retryable=True,
                )
            return tool_failure(
                "mcp_call_unconfirmed", MCP_MESSAGES["unconfirmed"].format(detail=detail)
            )
        try:
            if operation == "catalog":
                allowed = await self._catalog_access(context)
                if context.tool_name not in allowed:
                    return tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
                payload = permitted_catalog(runner.id, payload, allowed)
            return await self._present(runner, context, payload, source=source)
        except (ValueError, OSError) as error:
            return self._result_unavailable(runner, error)

    def _result_unavailable(
        self, connection: ConnectionRunner | str, error: Exception
    ) -> dict[str, Any]:
        """The failure for an answer vBot received but could not save or prepare."""
        runner = self.runners.get(connection) if isinstance(connection, str) else connection
        # A removed connection leaves nothing to redact its credentials with.
        detail = runner.safe_error(error) if runner is not None else type(error).__name__
        self.api.logger.warning(
            "MCP result preparation failed (connection=%s): %s",
            connection if isinstance(connection, str) else connection.id,
            detail,
        )
        return tool_failure(
            "mcp_result_unavailable", MCP_MESSAGES["result_unavailable"].format(detail=detail)
        )

    async def _invalid_result(
        self,
        runner: ConnectionRunner,
        context: ToolContext,
        error: InvalidToolResultError,
        *,
        source: str | None,
    ) -> dict[str, Any]:
        """The failure for a Tool whose result fails the output schema it declares."""
        assert self.content is not None
        try:
            text, artifacts = await self.content.error_report(
                error.payload, context, runner.id, source=source
            )
        except (ValueError, OSError) as failure:
            return self._result_unavailable(runner, failure)
        return tool_failure(
            "mcp_invalid_result",
            MCP_MESSAGES["invalid_result"].format(
                tool=source or "operation",
                problem=error.problem,
                text=text,
                connection=runner.id,
            ),
            artifacts=artifacts,
        )

    async def _present(
        self,
        runner: ConnectionRunner | str,
        context: ToolContext,
        payload: dict[str, Any],
        *,
        source: str | None = None,
    ) -> dict[str, Any]:
        connection = runner if isinstance(runner, str) else runner.id
        if self.content is None:
            raise RuntimeError("MCP content store was not initialized")
        if payload.get("isError"):
            text, artifacts = await self.content.error_report(
                payload, context, connection, source=source
            )
            return tool_failure(
                "mcp_tool_error",
                MCP_MESSAGES["tool_error"].format(
                    item=f"tool {source}" if source else "operation", text=text
                ),
                artifacts=artifacts,
            )
        result, artifacts = await self.content.present(payload, context, connection, source=source)
        return tool_success(result, artifacts=artifacts)

    async def _save(
        self,
        value: dict[str, Any],
        *,
        replace: bool = True,
        credentials: dict[str, str | None] | None = None,
        base: dict[str, Any] | None | EllipsisType = ...,
    ) -> dict[str, Any]:
        config = validate_connection(value)
        if base is not ... and base is not None:
            base = validate_connection(base)
        identifier = config["id"]
        return await self._change_connection(
            identifier,
            lambda: self._save_connection(
                config, replace=replace, credentials=credentials, base=base
            ),
        )

    async def _save_connection(
        self,
        config: dict[str, Any],
        *,
        replace: bool,
        credentials: dict[str, str | None] | None,
        base: dict[str, Any] | None | EllipsisType,
    ) -> dict[str, Any]:
        identifier = config["id"]
        async with self._lock:
            previous = self.connections.get(identifier)
            if base is not ... and previous != base:
                raise SettingsConflictError((f"MCP connection {identifier}",))
            if not replace and identifier in self._occupied_ids():
                raise ValueError(f"MCP connection {identifier} already exists")
            if previous is None and self.recovery is not None:
                # Removal persists first. A crash or failed purge can leave
                # old task records under an otherwise vacant connection id.
                await self.recovery.stop_connection(identifier, remove=True)
            # Import credentials belong to the admitted connection save.
            # A competing import that loses this id must leave them alone.
            if credentials:
                self._check_import_credentials(credentials)
            written: dict[str, str] = {}
            saving = False
            try:
                for name, secret in (credentials or {}).items():
                    if secret:
                        # The write can commit before live publication fails.
                        written[name] = secret
                        if not await self._host().set_credential_async(name, secret, expected=""):
                            del written[name]
                            raise _import_credential_conflict(name)
                saving = True
                await self._store_connections({**self.connections, identifier: config})
            except BaseException:
                if written:
                    await self._rollback_import_credentials(written, check_saved=saving)
                raise
        runner = self.runners.get(identifier)
        if (
            runner is not None
            and previous is not None
            and _without_description(previous) == _without_description(config)
        ):
            # Only the description changed: republish it and keep the connection.
            runner.config = config
            self._publish(runner, runner.catalog or None, remembered=True)
        else:
            await self._stop(identifier)
            if previous is not None and _signs_in_elsewhere(previous, config):
                await self.management._forget_sign_in(identifier)
            # A disabled connection keeps its connection Tool, not ready.
            runner = self._runner(config)
            if config["enabled"]:
                runner.start()
        if self.recovery is not None:
            await self.recovery.resume(self.runners)
        self.api.logger.info("MCP connection configured (connection=%s)", identifier)
        return self.management._status(identifier)

    def _occupied_ids(self) -> set[str]:
        rejected = self.store.rejected_ids if self.store is not None else set()
        return self.connections.keys() | rejected

    def _check_import_credentials(
        self, generated: Iterable[str], *, references: Iterable[str] = ()
    ) -> None:
        """Only explicit references may share a credential."""
        used = _connection_credential_keys(self.connections.values())
        used.update(credential_name_key(name) for name in references)
        host = self._host()
        for name in generated:
            key = credential_name_key(name)
            if key in used or host.resolve_credential(name):
                raise _import_credential_conflict(name)
            used.add(key)

    async def _rollback_import_credentials(
        self, written: dict[str, str], *, check_saved: bool
    ) -> None:
        """Clear only newly written, unreferenced values after a failed import save."""
        records = self.connections
        if check_saved:
            # A worker may have committed before raising or propagating cancellation.
            # The durable references decide which credentials must be retained.
            assert self.store is not None
            try:
                records = await run_tool_worker(self.store.load)
            except Exception as error:
                self.api.logger.warning(
                    "MCP import credentials kept: saved connections could not be checked "
                    "(error_type=%s)",
                    type(error).__name__,
                )
                return
        used = _connection_credential_keys(records.values())
        for name, secret in written.items():
            try:
                if credential_name_key(name) not in used:
                    await self._host().set_credential_async(name, "", expected=secret)
            except Exception as error:
                self.api.logger.warning(
                    "MCP unused import credential could not be cleared (error_type=%s)",
                    type(error).__name__,
                )

    async def _mutate(self, operation: str, original: dict[str, Any]) -> dict[str, Any]:
        identifier = original["id"]
        return await self._change_connection(
            identifier, lambda: self._mutate_connection(operation, identifier)
        )

    async def _mutate_connection(self, operation: str, identifier: str) -> dict[str, Any]:
        async with self._lock:
            config = copy.deepcopy(self._connection(identifier))
            records = dict(self.connections)
            if operation == "remove":
                records.pop(identifier)
            elif operation in {"enable", "disable"}:
                config["enabled"] = operation == "enable"
                records[identifier] = config
            await self._store_connections(records)
        if operation == "remove":
            # Closing can yield while the old Tools are still registered.
            # Publish the actual refusal before any concurrent call sees them.
            runner = self.runners.get(identifier)
            if runner is not None:
                self._publish(runner, runner.catalog or None, remembered=True)
            self.catalogs.forget(identifier)
            await self._stop(identifier)
            await self.management._forget_sign_in(identifier)
        elif operation == "disable":
            # Its Tools stay registered but not ready, so the Agent no longer
            # sees them and naming one says the connection is disabled.
            await self._replace_runner(identifier, config)
        else:
            runner = self._runner(config)
            # Disabling created this runner with the disabled configuration.
            runner.config = config
            # Republished, its Tools no longer say the connection is disabled.
            self._publish(runner, runner.catalog or None, remembered=True)
            runner.start()
        if self.recovery is not None:
            await self.recovery.resume(self.runners)
        self.api.logger.info(
            "MCP connection updated (connection=%s operation=%s)", identifier, operation
        )
        return (
            {"id": identifier, "removed": True}
            if operation == "remove"
            else self.management._status(identifier)
        )

    async def _store_connections(self, records: dict[str, dict[str, Any]]) -> None:
        """Save *records* and make them the current connections; the caller holds ``_lock``."""
        if self.store is None:
            raise RuntimeError("MCP store was not initialized")
        if records:
            await _load_protocol_client()
        await run_tool_worker(self.store.save, records)
        changed = [
            identifier
            for identifier in {**self.connections, **records}
            if self.connections.get(identifier) != records.get(identifier)
        ]
        self.connections = records
        if changed:
            self._connection_changed(*changed)

    async def _replace_runner(self, identifier: str, config: dict[str, Any]) -> ConnectionRunner:
        """Close *identifier*'s client and give the connection a new, unstarted runner.

        A call can use the last catalog while the new runner connects. It must
        pass the new server's schema check before the call is sent.
        """
        previous = self.runners.get(identifier)
        await self._stop(identifier)
        runner = self._runner(config)
        if previous is not None and previous.catalog:
            runner.catalog = previous.catalog
            self._publish(runner, runner.catalog, remembered=True)
        return runner

    async def _stop(self, identifier: str) -> None:
        runner = self.runners.pop(identifier, None)
        self._published_callbacks.pop(identifier, None)
        removed = identifier not in self.connections
        try:
            async with AsyncExitStack() as cleanup:
                if self.recovery is not None and removed:
                    cleanup.push_async_callback(
                        self.recovery.stop_connection, identifier, remove=True
                    )
                if runner is not None:
                    cleanup.push_async_callback(runner.close)
                if self.recovery is not None:
                    cleanup.push_async_callback(
                        self.recovery.stop_connection,
                        identifier,
                        runner=runner,
                        remove=removed,
                    )
                if self.background is not None:
                    await self.background.stop_connection(
                        identifier, self.connections.get(identifier)
                    )
        finally:
            if not self._closing:
                self.api.operations.replace_tools(identifier, [])


def _connection_credential_keys(configs: Iterable[dict[str, Any]]) -> set[str]:
    return {credential_name_key(name) for config in configs for name in _credential_names(config)}


def _import_credential_conflict(name: str) -> ValueError:
    return ValueError(
        f"MCP import credential {name} is already in use; choose a different connection id"
    )


def _without_description(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if key != "description"}


def _signs_in_elsewhere(previous: dict[str, Any], config: dict[str, Any]) -> bool:
    """Whether a sign-in stored for *previous* no longer belongs to *config*."""
    return (
        not config.get("oauth")
        or any(previous.get(key) != config.get(key) for key in ("url", "oauth_client_id"))
        or (
            not config.get("oauth_client_id")
            and previous.get("oauth_client_metadata_url") != config.get("oauth_client_metadata_url")
        )
    )


def register(api: ExtensionAPI) -> None:
    api.register_page(
        "settings",
        "MCP connections",
        "web/page.html",
        navigation=False,
        services=("agent.list", "project.list"),
    )
    api.register_contribution(
        "settings",
        surface="settings.sections",
        title="MCP connections",
        kind="view",
        page="settings",
        when={"settings_section": "extensions"},
    )
    service = MCPService(api)
    api.operations.startup.append(service.start)
    api.operations.pending_inputs = service.inputs.list
    api.operations.input_response_operation = "respond"
    api.on_shutdown(service.close)
    # Existing user overrides keep their place. A group adds no block by default.
    api.register_prompt_block("mcp_guidance", default_text="", requires_tool="mcp_*")
    register_management(api, service.management.manage)
