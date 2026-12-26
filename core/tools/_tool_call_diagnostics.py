"""Read arguments for registered Tools and explain unrecognized calls."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Sequence
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any

from core.tools._tool_catalog import _needs_its_name
from core.tools._tool_context import ToolContext
from core.tools._tool_definitions import Tool
from core.tools._tool_results import (
    _cause_text,
    _error_text,
)
from core.tools.contracts import (
    ToolContract,
    ToolContractError,
    declared_parameters,
)
from core.tools.model_names import model_tool_name
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.tools.tools import ToolRegistry


_LOGGER = get_logger("tools")


def _arguments_fit(contract: ToolContract, arguments: Any) -> bool:
    """Return whether ``arguments`` read as a call of the Tool with ``contract``.

    Every field is one of its parameters, every required one is present, and a
    value of a parameter with fixed values, such as ``action``, is one of them.
    """
    if not isinstance(arguments, dict) or not arguments:
        return False
    properties = contract.input_schema.get("properties")
    if not isinstance(properties, dict) or not arguments.keys() <= properties.keys():
        return False
    required = contract.input_schema.get("required", ())
    if not set(required) <= arguments.keys():
        return False
    return all(
        not isinstance(properties[field], dict)
        or "enum" not in properties[field]
        or value in properties[field]["enum"]
        for field, value in arguments.items()
    )


# Characters of tool-call markup (``<function=x>``, ``parameter="y"``) that no
# Tool or parameter name contains; a Provider's parser leaves them in a call it
# split wrongly.
_CALL_MARKUP = re.compile(r'[<>="]')
_DAMAGED_NAME = re.compile(r'[<>="\s]')
_NAME_SEPARATORS = re.compile(r"[\W_]+")


def _call_damage(name: str, arguments: Any) -> str:
    """Say what a call to an unknown Tool shows of damage in transit, or return "".

    A Provider's parser that splits the Model's tool-call markup wrongly leaves a
    garbled name, often with no arguments at all, or markup in the names. A call
    without arguments can also be meant that way, so only the Agent can tell.
    """
    if not isinstance(arguments, dict) or not arguments:
        return (
            "the call arrived with no arguments at all. If you sent some, the call was "
            "garbled on the way: send the complete call again."
        )
    if _DAMAGED_NAME.search(name):
        where = "its Tool name"
    else:
        key = next((key for key in arguments if _CALL_MARKUP.search(key)), None)
        if key is None:
            return ""
        where = f'the argument name "{key}"'
    return (
        f"the call arrived with tool-call markup in {where}, so it was garbled on the way. "
        "Send the complete call again."
    )


def _spelling(name: str) -> str:
    return _NAME_SEPARATORS.sub("", name).casefold()


def _closest_tool_name(name: str, candidates: Sequence[str]) -> str | None:
    """Return the candidate that ``name`` clearly resembles most, else None.

    Clearly: at least half alike and well ahead of the next candidate, so a
    garbled ``powerhellsparameter`` names ``powershell`` while ``swarm`` names
    none of the ``swarm_*`` Tools.
    """
    damaged = _DAMAGED_NAME.search(name)
    key = _spelling(name[: damaged.start()] if damaged else name)
    if not key:
        return None
    scores = sorted(
        (
            (SequenceMatcher(None, key, _spelling(candidate)).ratio(), candidate)
            for candidate in candidates
        ),
        reverse=True,
    )
    if not scores or scores[0][0] < 0.5:
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < 0.1:
        return None
    return scores[0][1]


def _checked_arguments(
    tool: Tool, contract: ToolContract, arguments: Any, context: ToolContext | None = None
) -> tuple[Any, tuple[str, ...]]:
    """Return the arguments the handler receives, or refuse the call before it runs.

    Also returns the unknown fields the call runs without, which its result
    names as without effect (``ToolContract.drop_inert_fields``); a refused call
    names them as unknown, since it ran without anything. Whatever argument
    repair and validation raise refuses the call as a ``ToolContractError``,
    because nothing has run yet. A call refused that arrived as ``{}`` lost its
    arguments on the way and is told so. A repair that crashes for another
    reason than a ``ValueError`` is a defect and is logged.
    """
    received = arguments
    display_name = context.model_tool_name(tool.name) if context else model_tool_name(tool.name)
    ignored: tuple[str, ...] = ()
    try:
        if tool.coerce_arguments:
            # A call sent as one name/value pair reaches the owner as that field.
            arguments = contract.read_name_value_pair(
                arguments, unadvertised=tool.unadvertised_parameters or {}
            )
        if context is not None and tool.contextual_argument_normalizer is not None:
            arguments = tool.contextual_argument_normalizer(context, copy.deepcopy(arguments))
        elif tool.argument_normalizer is not None:
            arguments = tool.argument_normalizer(copy.deepcopy(arguments))
        if (
            tool.coerce_arguments
            and not tool.handler_validates_arguments
            and not tool.unadvertised_parameters
            and contract.accepts_without_repair(arguments)
        ):
            return copy.deepcopy(arguments), ()
        normalized = contract.normalize_arguments(arguments) if tool.coerce_arguments else arguments
        if not tool.handler_validates_arguments:
            unadvertised = tool.unadvertised_parameters
            # Parameters a Model request's definition left out are never ignored.
            withheld = (
                ()
                if contract is tool.contract
                else declared_parameters(tool.contract.input_schema)[0]
            )
            normalized, ignored = contract.validate_with_inert_fields(
                normalized, unadvertised=unadvertised, withheld=withheld, display_name=display_name
            )
    except ValueError as error:  # ToolContractError included
        if isinstance(received, dict) and not received:
            raise ToolContractError(
                contract.no_arguments_message(display_name=display_name)
            ) from error
        if isinstance(error, ToolContractError):
            raise
        raise ToolContractError(_error_text(error)) from error
    except (Exception, SystemExit, asyncio.CancelledError) as error:
        if isinstance(error, asyncio.CancelledError) and tool.extension is None:
            raise
        _LOGGER.error("Tool %s argument repair crashed unexpectedly", tool.name, exc_info=error)
        cause = _cause_text(error)
        raise ToolContractError(f"{display_name} was not run: {cause}") from error
    return normalized, ignored


def unknown_tool_message(
    registry: ToolRegistry,
    context: ToolContext,
    allowed_tools: Sequence[str] | None,
    arguments: Any,
) -> str:
    """Name the Tools this caller can use instead of an unknown one.

    These are the Tools the Model was shown and the On-demand Tools it can
    load; an internal Tool counts only when the Model request listed it. When
    the arguments fit exactly one of them, the message names that Tool alone;
    the call never runs it, because the name alone did not say which Tool was
    meant. A name that belongs to an app the caller can search is an action
    the app does not offer now, so the message leads to that app instead.
    """
    app = next(
        (
            tool.name
            for tool in sorted(
                registry.list_tools(allowed_tools), key=lambda tool: len(tool.name), reverse=True
            )
            if tool.catalog_refresh is not None
            and context.tool_name.startswith(f"{tool.name}_")
            and tool.name in context.loadable_tools
            and context.can_call(tool.name)
        ),
        None,
    )
    if app is not None:
        search = json.dumps({"query": app})
        call = (
            f'tools.call("load_tools", {search})'
            if context.programmatic
            else f"load_tools: {search}"
        )
        return (
            f"Unknown Tool: {context.tool_name}. Nothing was run: {app} does not offer this "
            f"action now. Find its current actions with {call}."
        )
    available = [
        tool
        for tool in registry.list_tools(allowed_tools, include_internal=True, ready_only=True)
        if not tool.deferred
        and tool.catalog_refresh is None
        and (context.ssh_directory is None or tool.supports_ssh_working_directory)
        and (not tool.session_scoped or tool.name in context.session_tool_grants)
        and not _needs_its_name(tool, allowed_tools)
        and (
            context.offers(tool.name)
            or (tool.name in context.loadable_tools and context.can_call(tool.name))
        )
        and (not tool.internal or tool.name in (context.offered_tools or ()))
    ]
    if not available:
        return f"Unknown Tool: {context.tool_name}. No Tools are available in this Run."
    fitting = [tool for tool in available if _arguments_fit(tool.contract, arguments)]
    if len(fitting) == 1:
        name = context.model_tool_name(fitting[0].name)
        return (
            f"Unknown Tool: {context.tool_name}. These arguments fit {name}; call {name} with them."
        )
    names = [context.model_tool_name(tool.name) for tool in available]
    damage = _call_damage(context.tool_name, arguments)
    if damage:
        closest = _closest_tool_name(context.tool_name, names)
        choice = (
            f"The closest available Tool is {closest}."
            if closest is not None
            else f"Available Tools: {', '.join(names)}."
        )
        return f"Unknown Tool: {context.tool_name}. Nothing was run: {damage} {choice}"
    return (
        f"Unknown Tool: {context.tool_name}. Call one of the available Tools instead: "
        f"{', '.join(names)}."
    )
