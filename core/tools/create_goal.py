"""The configurable Tool that starts a Session goal from a direct user request."""

from __future__ import annotations

import json
import re
from functools import cache
from typing import TYPE_CHECKING, Any

from core.runs import RunKind
from core.sessions import SessionAddress
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments, spelling
from core.tools.contracts import ToolContract, compile_tool_contract, decode_json_argument
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.automation.goals import GoalService

_LOGGER = get_logger("tools.create_goal")

# Reasons for the Agent-facing text: tools/update_goal.md.
CREATE_GOAL_TOOL_DESCRIPTION = (
    "Start automatic follow-up turns in this Session when the user's direct request "
    'takes more than one turn, even if the user did not say "goal".'
)
_TURN_LIMIT_ALIASES = SpellingAliases(
    {
        "max_turns": (
            "turn_limit",
            "turn_budget",
            "turn_cap",
            "max_automatic_turns",
            "automatic_turn_limit",
            "max_followup_turns",
            "max_automatic_runs",
        )
    }
)
_TURN_LIMIT = re.compile(
    r"max|(?:max(?:imum)?)?(?:auto(?:matic)?|followup)?(?:turns?|runs?)(?:limit|budget|cap|count)?"
)
_OTHER_LIMIT = re.compile(
    r"(?:limit|budget|cap|deadline(?:at)?|until|timeout|duration|tokens"
    r"|max(?:imum)?(?:iterations?|steps?|tokens?|cost|time|runtime|duration)"
    r"|(?:tokens?|cost|time|runtime|duration)(?:limit|budget|cap))"
    r"(?:milliseconds?|seconds?|minutes?|hours?|days?|ms|usd)?"
)
_ARGUMENT_OBJECT_REQUIRED = "Nothing was changed. Send the goal in one JSON argument object."


@cache
def _contract() -> ToolContract:
    from core.automation.goals import DEFAULT_GOAL_TURN_LIMIT, MAX_GOAL_TURN_LIMIT

    return compile_tool_contract(
        name="create_goal",
        input_schema={
            "type": "object",
            "properties": {
                "objective": {
                    "type": "string",
                    "description": "The end result the user asked for.",
                },
                "max_turns": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_GOAL_TURN_LIMIT,
                    "default": DEFAULT_GOAL_TURN_LIMIT,
                    "description": (
                        "Use only when the user limits automatic follow-up turns. "
                        f"Omit for {DEFAULT_GOAL_TURN_LIMIT} on a new goal."
                    ),
                },
            },
            "required": ["objective"],
        },
        require_closed_input=False,
    )


def _decode_goal_arguments(arguments: Any, *, depth: int = 0) -> JsonObject:
    """Decode the call and its reserved wrappers. Nothing else carries nested arguments."""
    if depth > 8:
        raise ValueError(_ARGUMENT_OBJECT_REQUIRED)
    while isinstance(arguments, str):
        try:
            arguments = decode_json_argument(arguments, _contract().input_schema)
        except json.JSONDecodeError as error:
            raise ValueError(_ARGUMENT_OBJECT_REQUIRED) from error
    if not isinstance(arguments, dict):
        raise ValueError(_ARGUMENT_OBJECT_REQUIRED)
    for field, value in arguments.items():
        if spelling(field) in {"request", "arguments"} and value not in (None, "", [], {}):
            arguments[field] = _decode_goal_arguments(value, depth=depth + 1)
    return arguments


def _check_goal_limits(arguments: Any) -> Any:
    """An explicit limit cannot be discarded as an incidental call label."""
    arguments = normalize_call_arguments(
        _contract(),
        _decode_goal_arguments(arguments),
        field_aliases=_TURN_LIMIT_ALIASES,
        empty_as_omitted=("max_turns",),
    )
    for field, value in arguments.items():
        if field == "max_turns" or value in (None, "", [], {}):
            continue
        name = spelling(field)
        if _TURN_LIMIT.fullmatch(name):
            recovery = "If the user specified a limit on automatic follow-up turns, pass max_turns."
        elif _OTHER_LIMIT.fullmatch(name):
            recovery = "Continue the task within the requested limit without creating a goal."
        else:
            continue
        raise ValueError(f"Nothing was changed. create_goal cannot apply {field!r}. {recovery}")
    return arguments


def register_create_goal_tool(registry: ToolRegistry, goals: GoalService) -> None:
    async def create_goal(context: ToolContext, arguments: JsonObject) -> JsonObject:
        from core.automation.goals import GoalOperationError

        if (
            context.subagent_session
            or not (
                context.direct_user_input or context.run_kind in (RunKind.USER, RunKind.CHANNEL)
            )
            or (
                context.reply_surface is not None
                and context.reply_surface.conversation_kind == "group"
            )
        ):
            return tool_failure(
                "goal_creation_not_allowed",
                "Nothing was changed. Create a goal only for a direct user request in "
                "an individual conversation; continue the current task without creating one.",
            )
        try:
            created = await goals.create_from_agent(
                SessionAddress(context.project_id, context.agent_id, context.session_id),
                arguments["objective"],
                run_id=context.run_id,
                direct_user_input=context.direct_user_input,
                max_turns=arguments.get("max_turns"),
            )
        except GoalOperationError as error:
            return tool_failure(error.code, str(error))
        except Exception:
            _LOGGER.error(
                "create_goal failed (agent=%s session=%s)",
                context.agent_id,
                context.session_id,
                exc_info=True,
            )
            return tool_failure(
                "goal_creation_failed",
                "Could not confirm whether the goal started. Continue the current task. "
                "The user can check the goal with /goal before retrying.",
            )
        return tool_success(
            {"content": "Goal started." if created else "This goal is already active."}
        )

    registry.register(
        "create_goal",
        CREATE_GOAL_TOOL_DESCRIPTION,
        _contract().input_schema,
        create_goal,
        summary="Start a goal for a long-running user request.",
        open_input_schema=True,
        argument_normalizer=_check_goal_limits,
        announce_changes=("parameters.max_turns",),
        result_schema={"type": "object"},
        display=ToolDisplay(summary_builder=lambda _arguments: "Start goal"),
    )
