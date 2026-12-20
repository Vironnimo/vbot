"""Tool catalog RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from cli._pagination import list_result
from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance


def tool_list(instance: ServerInstance) -> CommandResult:
    """Return formatted tool catalog output from `tool.list` RPC."""
    tools = _catalog(instance)
    if isinstance(tools, CommandResult):
        return tools
    return list_result(instance, tools, _format_tool_rows, key="tools")


def tool_show(instance: ServerInstance, name: str) -> CommandResult:
    tools = _catalog(instance)
    if isinstance(tools, CommandResult):
        return tools
    for tool in tools:
        if isinstance(tool, dict) and tool.get("name") == name:
            return CommandResult(
                data={"tool": tool},
                ok=True,
                message=json.dumps(tool, indent=2, sort_keys=True),
                instance=instance,
            )
    return CommandResult(
        ok=False,
        message=f"No public Tool named {inline_text(name)}. Use tool list to see available names.",
        instance=instance,
    )


def _catalog(instance: ServerInstance) -> list[Any] | CommandResult:
    payload = _rpc_call(instance, "tool.list", {})
    if not payload.ok:
        return payload.to_command_result()
    tools = payload.data.get("tools")
    if not isinstance(tools, list):
        return CommandResult(ok=False, message="RPC result missing tools list", instance=instance)
    return tools


def _format_tool_rows(tools: Sequence[object]) -> str:
    if not tools:
        return "no tools configured"

    lines = ["tools:"]
    for tool in tools:
        lines.append(_format_tool_row(tool))
    return "\n".join(lines)


def _format_tool_row(tool: object) -> str:
    if not isinstance(tool, dict):
        return "- invalid tool entry"
    name = _string_or_default(tool.get("name"), "?")
    description = _string_or_default(tool.get("description"), "?")
    fields = [f"- {name}", description]
    if tool.get("ready") is False:
        fields[0] += " (waiting)"
        fields.append(f"See tool show {inline_text(name)}")
    return record_fields(fields, separator="  ")
