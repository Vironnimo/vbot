"""Shared Tool fakes and production-style dispatch for the Tools tests."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.permissions import PermissionBoundary
from core.tools import (
    Tool,
    ToolContext,
    ToolExecutionConfig,
    ToolRegistry,
    tool_failure_for_exception,
    tool_success,
)

JsonObject = dict[str, Any]

READ_FILE_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}


def make_context(
    tool_name: str = "read_file", tool_call_id: str = "call_1", **fields: Any
) -> ToolContext:
    context = ToolContext(
        agent_id="agent-1",
        session_id="session-1",
        session_generation_id="session-1",
        run_id="run-1",
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        tool_call_index=0,
        workspace=Path("workspace"),
        vbot_root=Path("app"),
        data_root=Path("data"),
        permissions=PermissionBoundary.UNRESTRICTED,
    )
    return replace(context, **fields)


def make_execution_config(
    *, allowed_tools: list[str] | None = None, **fields: Any
) -> ToolExecutionConfig:
    config = ToolExecutionConfig(
        agent_id="agent-1",
        session_id="session-1",
        session_generation_id="session-1",
        run_id="run-1",
        workspace=Path("workspace"),
        vbot_root=Path("app"),
        data_root=Path("data"),
        allowed_tools=allowed_tools,
        permissions=PermissionBoundary.UNRESTRICTED,
    )
    return replace(config, **fields)


def read_file_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
    return tool_success(
        {
            "content": f"read {arguments['path']}",
            "tool_call_id": context.tool_call_id,
        }
    )


def register_read_file(registry: ToolRegistry) -> Tool:
    return registry.register(
        name="read_file",
        description="Read a UTF-8 text file from the workspace.",
        parameters=READ_FILE_SCHEMA,
        handler=read_file_handler,
    )


@asynccontextmanager
async def changing_catalog(*, initial: bool) -> AsyncIterator[ToolRegistry]:
    """Keep a_gate's old result pending until the next catalog read starts z_gate."""
    registry = ToolRegistry()
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    ready = initial

    def predicate() -> bool:
        observed = ready
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(2):
            raise TimeoutError("old readiness check was not released")
        return observed

    def release_previous() -> bool:
        release.set()
        return True

    registry.register("a_gate", "Gated Tool", READ_FILE_SCHEMA, read_file_handler, ready=predicate)
    try:
        # A synchronous read on the Event Loop starts a probe without waiting for it.
        assert registry.list_tools(ready_only=True) == []
        await asyncio.wait_for(entered.wait(), timeout=2)
        ready = not initial
        registry.register(
            "z_gate",
            "Independent Tool",
            READ_FILE_SCHEMA,
            read_file_handler,
            ready=release_previous,
        )
        yield registry
    finally:
        release.set()


async def dispatch_as_executor(
    registry: ToolRegistry,
    context: ToolContext,
    arguments: Any,
    allowed_tools: Sequence[str] | None = None,
) -> JsonObject:
    """Dispatch ``context.tool_name`` as the Tool executor does.

    The Run allows ``allowed_tools``, by default only the called Tool. An exception
    that ends the call becomes the failure the Model reads.
    """
    try:
        return await registry.dispatch(context, arguments, allowed_tools or [context.tool_name])
    except Exception as error:
        return tool_failure_for_exception(context.tool_name, error)
