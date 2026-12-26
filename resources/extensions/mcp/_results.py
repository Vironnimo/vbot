"""Access to saved MCP results and presentation of live or stored replies."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.tools._programmatic_results import result_too_large
from core.tools.tools import ToolContext, run_tool_worker, tool_failure, tool_success

from ._definitions import MCP_MESSAGES
from ._discovery import permitted_catalog, remote_tool_name, standard_tool_name

if TYPE_CHECKING:
    from .client import ConnectionRunner, InvalidToolResultError
    from .extension import MCPService


async def result_action(
    service: MCPService,
    runner: ConnectionRunner,
    context: ToolContext,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """The shared Tool tries several groups. Only management reports a local miss."""
    assert service.content is not None
    shared = "id" in arguments
    identifier = arguments["id" if shared else "result_id"]
    cancel = arguments["action"] == "cancel"
    try:
        document = (
            await service.background.load_result(identifier, context, runner.id)
            if service.background is not None and not identifier.startswith("res_")
            else None
        )
        if cancel and document is None:
            if shared:
                return None
            return tool_failure(
                "invalid_arguments",
                "No background call with this result_id is available in this Session.",
            )
        if document is None and service.recovery is not None and not identifier.startswith("res_"):
            document = await service.recovery.load_result(identifier, context, runner.id)
        if document is None:
            document = await service.content.load_result(identifier, context, runner.id)
    except ValueError as error:
        return None if shared else tool_failure("invalid_arguments", str(error))
    source = document.get("source_tool")
    if document.get("source"):
        source = remote_tool_name(runner.id, document["source"])
    group = f"mcp_{runner.id}"
    required_tools = document.get("required_tools", ())
    saved_payload = document["payload"]

    async def permitted() -> bool:
        # Management dispatches the connection itservice. A shared read also
        # needs its source in the current Run's actual dispatch allowlist.
        await context.revalidate_permissions()
        allowed = (
            await service._catalog_access(context) if shared else await service._allowed(context)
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
            service.runners.get(runner.id) is runner
            and service.connections.get(runner.id, {}).get("enabled", False)
            and group in allowed
            and (not source or source in allowed)
        )

    if not await permitted():
        return None if shared else tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
    if cancel:
        assert service.background is not None
        return await service.background.cancel(identifier)
    try:
        document = {
            **document,
            "payload": await service.content.protect(document["payload"], context),
        }
        page = await run_tool_worker(
            service.content.read_result, document, arguments, programmatic=context.programmatic
        )
        result = tool_success(page)
    except OverflowError:
        result = result_too_large()
    except ValueError as error:
        result = tool_failure("invalid_arguments", str(error))
    # Masking and selecting a page run asynchronously. A revocation during
    # either must apply even to error messages describing the saved fields.
    if not await permitted():
        return None if shared else tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
    return result


def result_unavailable(
    service: MCPService, connection: ConnectionRunner | str, error: Exception
) -> dict[str, Any]:
    """The failure for an answer vBot received but could not save or prepare."""
    runner = service.runners.get(connection) if isinstance(connection, str) else connection
    # A removed connection leaves nothing to redact its credentials with.
    detail = runner.safe_error(error) if runner is not None else type(error).__name__
    service.api.logger.warning(
        "MCP result preparation failed (connection=%s): %s",
        connection if isinstance(connection, str) else connection.id,
        detail,
    )
    return tool_failure(
        "mcp_result_unavailable", MCP_MESSAGES["result_unavailable"].format(detail=detail)
    )


async def invalid_result(
    service: MCPService,
    runner: ConnectionRunner,
    context: ToolContext,
    error: InvalidToolResultError,
    *,
    source: str | None,
) -> dict[str, Any]:
    """The failure for a Tool whose result fails the output schema it declares."""
    assert service.content is not None
    try:
        text, artifacts = await service.content.error_report(
            error.payload, context, runner.id, source=source
        )
    except (ValueError, OSError) as failure:
        return result_unavailable(service, runner, failure)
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


async def present(
    service: MCPService,
    runner: ConnectionRunner | str,
    context: ToolContext,
    payload: dict[str, Any],
    *,
    source: str | None = None,
) -> dict[str, Any]:
    connection = runner if isinstance(runner, str) else runner.id
    if service.content is None:
        raise RuntimeError("MCP content store was not initialized")
    if payload.get("isError"):
        text, artifacts = await service.content.error_report(
            payload, context, connection, source=source
        )
        return tool_failure(
            "mcp_tool_error",
            MCP_MESSAGES["tool_error"].format(
                item=f"tool {source}" if source else "operation", text=text
            ),
            artifacts=artifacts,
        )
    result, artifacts = await service.content.present(payload, context, connection, source=source)
    return tool_success(result, artifacts=artifacts)
