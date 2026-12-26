"""Live connection Tools and followers, with callback identity stable across refreshes."""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from core.tools.contracts import declared_parameters
from core.tools.tools import ToolContext, tool_failure

from ._arguments import browse_normalizer, connection_display
from ._definitions import MCP_MESSAGES, SUMMARY_CHARACTERS
from ._discovery import arguments_schema, catalog_entries, lookup, remote_tool_name, target_for
from ._standard import standard_tools

if TYPE_CHECKING:
    from .client import ConnectionRunner
    from .extension import MCPService


@dataclass
class PublishedCallbacks:
    runner: ConnectionRunner
    handler: Any
    normalizer: Callable[[Any], Any]
    ready: Callable[[], bool]
    refresh: Callable[[ToolContext], Awaitable[None]]
    background_tasks: Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any] | None]]
    remote_handlers: dict[str, Any] = field(default_factory=dict)
    standard_handlers: dict[str, Any] = field(default_factory=dict)


def publish_tools(
    service: MCPService, runner: ConnectionRunner, catalog: dict[str, Any] | None, *, removed: bool
) -> None:
    parent = f"mcp_{runner.id}"
    about = service.connections.get(runner.id, runner.config).get("description")
    unavailable = MCP_MESSAGES["removed" if removed else "disabled"].format(connection=runner.id)

    def target_fields(target: str) -> tuple[str, ...]:
        entries, _fingerprint = lookup(catalog_entries(runner.id, runner.catalog, None), target)
        return (
            tuple(declared_parameters(arguments_schema(entries[0]))[0]) if len(entries) == 1 else ()
        )

    callbacks = service._published_callbacks.get(runner.id)
    if callbacks is None or callbacks.runner is not runner:

        def ready() -> bool:
            return bool(service.connections.get(runner.id, {}).get("enabled"))

        async def refresh(context: ToolContext) -> None:
            admitted = await service._admit(runner.id, context, catalog_only=True)
            if isinstance(admitted, dict):
                raise ValueError(admitted["error"]["message"])

        async def background_tasks(
            context: ToolContext, arguments: dict[str, Any]
        ) -> dict[str, Any] | None:
            return await service._background_tasks(runner.id, context, arguments)

        callbacks = PublishedCallbacks(
            runner,
            _handler(service, runner),
            browse_normalizer(parent, target_fields, lambda: float(runner.config["timeout"])),
            ready,
            refresh,
            background_tasks,
        )
        service._published_callbacks[runner.id] = callbacks
    declarations = [
        {
            "name": parent,
            "description": service.catalogs.description(runner.id, about),
            "summary": service.catalogs.summary(runner.id, about),
            "parameters": service.catalogs.parameters(runner.id),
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
            handler = _handler(service, runner, name, copy.deepcopy(parameters))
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
                "secret_sinks": dict.fromkeys(declared_parameters(parameters)[0], "external_tools"),
            }
        )
    declarations.extend(
        standard_tools(
            service,
            runner,
            catalog,
            callbacks.ready,
            unavailable,
            callbacks.ready(),
            callbacks.standard_handlers,
        )
    )
    service.api.operations.replace_tools(runner.id, declarations)
    callbacks.remote_handlers = remote_handlers


def _handler(
    service: MCPService,
    owner: ConnectionRunner,
    remote: str | None = None,
    schema: dict[str, Any] | None = None,
) -> Any:
    async def invoke(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        # A management search can follow a settings change. A prepared
        # invocation must keep its endpoint and input contract.
        runner = await service._admit(
            owner.id,
            context,
            management_action=arguments["action"] if remote is None else None,
        )
        if isinstance(runner, dict):
            return runner
        if remote is None:
            try:
                return await service._browse(runner, context, arguments)
            except ValueError as error:
                return tool_failure("mcp_request_failed", str(error))
        current = next(
            (tool for tool in runner.catalog.get("tools", []) if tool["name"] == remote),
            None,
        )
        registered = service._registered(context.tool_name)
        if (
            runner is not owner
            or registered is None
            or registered.handler is not invoke
            or current is None
            or current["inputSchema"] != schema
            or (
                context.input_contract is not None and context.input_contract.input_schema != schema
            )
        ):
            return tool_failure(
                "mcp_tool_changed",
                MCP_MESSAGES["tool_changed"].format(tool=remote),
            )
        return await service._call(
            runner,
            context,
            "tools/call",
            {"name": remote, "arguments": arguments},
            source=remote,
        )

    return invoke
