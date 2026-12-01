"""The configurable Tool that starts a Session goal from a direct user request."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from core.runs import RunKind
from core.sessions import SessionAddress
from core.tools.call_syntax import spelling
from core.tools.contracts import decode_json_argument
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
CREATE_GOAL_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "objective": {
            "type": "string",
            "description": "The end result the user asked for.",
        }
    },
    "required": ["objective"],
}


_TURN_LIMIT_FIELDS = {"max", "turns", "maxturns", "maximumturns", "turnlimit", "maxautomaticturns"}
_OTHER_LIMIT_FIELDS = {
    "budget",
    "tokenbudget",
    "tokens",
    "maxtokens",
    "tokenlimit",
    "costbudget",
    "maxcost",
    "costlimit",
    "deadline",
    "until",
    "timeout",
    "timeoutseconds",
    "duration",
    "maxduration",
    "maxtime",
    "maxruntime",
    "timebudget",
    "timelimit",
}


def _check_goal_limits(arguments: Any) -> Any:
    """An explicit limit cannot be discarded as an incidental call label."""
    from core.automation.goals import DEFAULT_GOAL_TURN_LIMIT

    if isinstance(arguments, str):
        try:
            arguments = decode_json_argument(arguments, CREATE_GOAL_TOOL_PARAMETERS)
        except json.JSONDecodeError:
            # Leave malformed calls to the shared contract's validation message.
            return arguments
    if isinstance(arguments, dict):
        for field, value in arguments.items():
            if not isinstance(field, str) or value in (None, "", [], {}):
                continue
            name = spelling(field)
            if name in _TURN_LIMIT_FIELDS:
                recovery = "The user can set a turn limit with /goal <objective> --max N."
            elif name in _OTHER_LIMIT_FIELDS:
                recovery = "Continue the task within the requested limit without creating a goal."
            else:
                continue
            raise ValueError(
                f"Nothing was changed. create_goal cannot apply {field!r}. "
                f"It allows up to {DEFAULT_GOAL_TURN_LIMIT} automatic turns. {recovery}"
            )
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
        CREATE_GOAL_TOOL_PARAMETERS,
        create_goal,
        summary="Start a goal for a long-running user request.",
        open_input_schema=True,
        argument_normalizer=_check_goal_limits,
        result_schema={"type": "object"},
        display=ToolDisplay(summary_builder=lambda _arguments: "Start goal"),
    )
