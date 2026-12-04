"""Provider-neutral Tool schemas that never enable strict Tool calling."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any, Literal

JsonObject = dict[str, Any]
ToolSchemaProfile = Literal["explicit_non_strict", "omit_strict"]
_JSON_SCALARS = frozenset({str, bool, int, float, type(None)})


def render_tool_definitions(
    tools: Sequence[Mapping[str, Any]],
    *,
    profile: ToolSchemaProfile,
    copy_parameters: bool = True,
) -> list[JsonObject]:
    """Render Tool definitions without ever enabling Provider strict mode.

    Responses-style APIs may normalize an omitted ``strict`` flag into strict
    mode. Their profile therefore emits ``strict: false`` explicitly. Provider
    contracts without that field receive the canonical schema without it.
    """
    return [
        _normalized_tool(tool, profile=profile, copy_parameters=copy_parameters) for tool in tools
    ]


def _normalized_tool(
    tool: Mapping[str, Any], *, profile: ToolSchemaProfile, copy_parameters: bool
) -> JsonObject:
    """Normalize one Tool. Only read-only consumers can borrow its parameter tree."""
    name = tool.get("name")
    description = tool.get("description")
    parameters = tool.get("parameters")
    function = tool.get("function")
    if isinstance(function, Mapping):
        if not isinstance(name, str) or not name:
            name = function.get("name")
        if not isinstance(description, str) or not description:
            description = function.get("description")
        if not isinstance(parameters, Mapping):
            parameters = function.get("parameters")
    if not isinstance(name, str) or not name:
        raise ValueError("Tool definition name must be a non-empty string")
    if not isinstance(description, str) or not description:
        raise ValueError(f"Tool definition description is required: {name}")
    if not isinstance(parameters, Mapping) or parameters.get("type") != "object":
        raise ValueError(f"Tool definition parameters must have an object root: {name}")
    schema = parameters if type(parameters) is dict else dict(parameters)
    rendered = {
        "name": name,
        "description": description,
        "parameters": _copy_schema(schema, {}) if copy_parameters else schema,
    }
    if profile == "explicit_non_strict":
        rendered["strict"] = False
    return rendered


def _copy_schema(value: Any, memo: dict[int, Any]) -> Any:
    """Copy JSON containers while retaining shared subtrees and supporting legacy values."""
    kind = type(value)
    if kind in _JSON_SCALARS:
        return value
    key = id(value)
    if key in memo:
        return memo[key]
    if kind is dict:
        target: JsonObject = {}
        memo[key] = target
        for field, item in value.items():
            name = field if type(field) is str else copy.deepcopy(field, memo)
            target[name] = item if type(item) in _JSON_SCALARS else _copy_schema(item, memo)
        return target
    if kind is list:
        items: list[Any] = []
        memo[key] = items
        items.extend(
            item if type(item) in _JSON_SCALARS else _copy_schema(item, memo) for item in value
        )
        return items
    return copy.deepcopy(value, memo)


__all__ = [
    "ToolSchemaProfile",
    "render_tool_definitions",
]
