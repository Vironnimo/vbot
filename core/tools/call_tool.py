"""A fixed Model-facing entry point into the Run's ordinary Tool dispatch."""

from __future__ import annotations

from core.tools._argument_repair import load_json_value, same_json_value
from core.tools.arguments import required_string
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments, spelling
from core.tools.contracts import JsonObject, ToolContractError, compile_tool_contract
from core.tools.on_demand import CALL_TOOL_NAME
from core.tools.tools import ToolContext, ToolDisplay, ToolRegistry, tool_failure

CALL_TOOL_DESCRIPTION = (
    "Call a Tool your Tool list does not show, such as one whose definition you loaded or "
    "one enabled during this Session. Call Tools in your Tool list directly."
)
CALL_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "The Tool name from its definition."},
        "arguments": {
            "type": "object",
            "description": (
                "The target Tool's parameter values, as its definition describes them. "
                "Omit when it needs none."
            ),
        },
    },
    "required": ["name"],
}
_CONTRACT = compile_tool_contract(
    name=CALL_TOOL_NAME, input_schema=CALL_TOOL_PARAMETERS, require_closed_input=False
)
_ALIASES = SpellingAliases(
    {
        "name": ("name", "tool", "tool_name"),
        "arguments": ("arguments", "args", "parameters", "input"),
    }
)


def _normalized(arguments: object, *, depth: int = 0) -> object:
    """Repair the call, moving target parameters sent beside ``arguments`` into it."""
    if depth > 8:
        raise ToolContractError("Nothing was run. Provide one call with name and arguments.")
    if isinstance(arguments, str):
        try:
            arguments = load_json_value(arguments)
        except ToolContractError:
            raise
        except ValueError as error:
            raise ToolContractError("Nothing was run. Provide one JSON argument object.") from error
    if not isinstance(arguments, dict):
        return arguments
    # Only wrapper fields belong to the proxy's schema. The target owns the
    # interpretation of flat fields, including empty content and empty lists.
    wrapper = {key: item for key, item in arguments.items() if key in _ALIASES}
    flat = {key: item for key, item in arguments.items() if key not in _ALIASES}
    # A request can wrap the target name. Beside an explicit name it belongs to
    # the target, even when its value looks like another call.
    if not any(_ALIASES[key] == "name" for key in wrapper):
        for key in tuple(flat):
            if spelling(key) == "request":
                wrapper[key] = _normalized(flat.pop(key), depth=depth + 1)
    value = normalize_call_arguments(
        _CONTRACT, wrapper, field_aliases=_ALIASES, empty_as_omitted=("arguments",)
    )
    nested = value.get("arguments", {})
    if not flat:
        return value
    if not isinstance(nested, dict):
        return {**value, **flat}
    for key, item in flat.items():
        if key in nested and not same_json_value(nested[key], item):
            raise ToolContractError(
                f"Nothing was run. {key} has different values inside and beside arguments. "
                "Send the intended value once, inside arguments."
            )
    return {**value, "arguments": {**nested, **flat}}


def _target_name(arguments: object) -> str | None:
    """Return the target whose scheduling policy this call follows, when it names one."""
    try:
        value = _normalized(arguments)
    except ToolContractError:
        return None
    name = value.get("name") if isinstance(value, dict) else None
    return name if isinstance(name, str) else None


async def _call_tool(context: ToolContext, arguments: JsonObject) -> JsonObject:
    if context.programmatic or context.parent_tool_name == CALL_TOOL_NAME:
        return tool_failure(
            "proxy_recursion",
            "Nothing was run. Set name to the target Tool, not call_tool. "
            "Inside Python, call the target with tools.<name>(...).",
        )
    if not context.tool_calls_available:
        return tool_failure(
            "tool_call_unavailable",
            "Nothing was run. call_tool needs an active conversation Run.",
        )
    return await context.call_tool(
        required_string(arguments.get("name"), field_name="name"), arguments.get("arguments", {})
    )


def register_call_tool(registry: ToolRegistry) -> None:
    registry.register(
        CALL_TOOL_NAME,
        CALL_TOOL_DESCRIPTION,
        CALL_TOOL_PARAMETERS,
        _call_tool,
        internal=True,
        parallel_safe=False,
        scheduling_target=_target_name,
        display=ToolDisplay(summary_builder=lambda arguments: str(arguments.get("name", ""))),
        open_input_schema=True,
        argument_normalizer=_normalized,
        result_schema={"type": "object"},
    )
