"""The ``update_goal`` Tool: the Agent ends the automatic turns of its Session goal."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from core.sessions import SessionAddress
from core.tools.availability import TOOL_ACTIVATION_SESSION_GRANT, UPDATE_GOAL_TOOL_NAME
from core.tools.call_syntax import normalize_call_arguments, spelling
from core.tools.contracts import compile_tool_contract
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
    from core.automation.goals import AgentGoalStatus, GoalService

_LOGGER = get_logger("tools.update_goal")

# Reasons for every sentence: ``.vorch/domain-maps/tools/update_goal.md``.
UPDATE_GOAL_TOOL_DESCRIPTION = (
    "Mark the Session goal complete, blocked or paused, stopping its automatic turns."
)
UPDATE_GOAL_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["complete", "blocked", "paused"],
            "description": (
                "complete: verify that the entire objective is achieved. "
                "blocked: the same condition has prevented "
                "progress for at least 3 consecutive automatic turns, and no useful step "
                "remains without user input or an external change. Difficulty or uncertainty "
                "alone is not a blocker. paused: only when the user asks you to stop or "
                "pause the goal."
            ),
        },
        "blocked_reason": {
            "type": "string",
            "description": "For blocked, give the condition preventing further progress.",
        },
    },
    "required": ["status"],
}
_CONTRACT = compile_tool_contract(
    name=UPDATE_GOAL_TOOL_NAME, input_schema=UPDATE_GOAL_TOOL_PARAMETERS, require_closed_input=False
)
_RESULTS: dict[str, str] = {
    "complete": (
        "Goal marked complete; no further automatic turns. Tell the user what was "
        "accomplished, how it was verified, and where to find the results. Say what the "
        "user needs to review or do next, if anything. Base the report on this Session's "
        "evidence; identify missing information instead of inventing it. Finish your reply "
        "without further Tool calls."
    ),
    "blocked": (
        "Goal marked blocked; automatic turns resume after the user replies. Tell the "
        "user what is done, which condition prevents progress, what you tried, and exactly "
        "what is needed to continue. Base the report on this Session's evidence; identify "
        "missing information instead of inventing it. Finish your reply without further "
        "Tool calls."
    ),
    "paused": (
        "Goal paused. The user can resume it with /goal resume or delete it with /goal clear."
    ),
}
_STATUS_ALIASES: dict[str, str] = {
    "complete": "complete",
    "done": "complete",
    "completed": "complete",
    "achieved": "complete",
    "finished": "complete",
    "blocked": "blocked",
    "block": "blocked",
    "stuck": "blocked",
    "paused": "paused",
    "pause": "paused",
    "stop": "paused",
    "stopped": "paused",
}
_DISPLAY = {"complete": "Goal complete", "blocked": "Goal blocked", "paused": "Goal paused"}
NO_GOAL_MESSAGE = "Nothing was changed. This Session has no goal. The user can set one with /goal."


def register_update_goal_tool(registry: ToolRegistry, goals: GoalService) -> None:
    """Register ``update_goal``, which a Session with an open goal grants."""

    async def update_goal(context: ToolContext, arguments: JsonObject) -> JsonObject:
        return await _update_goal(goals, context, arguments)

    registry.register(
        UPDATE_GOAL_TOOL_NAME,
        UPDATE_GOAL_TOOL_DESCRIPTION,
        UPDATE_GOAL_TOOL_PARAMETERS,
        update_goal,
        open_input_schema=True,
        argument_normalizer=_normalize,
        unadvertised_parameters={"summary": {"type": "string"}},
        catalog_visible=False,
        session_scoped=True,
        activation=TOOL_ACTIVATION_SESSION_GRANT,
        announce_changes=("description", "parameters"),
        result_schema={"type": "object"},
        display=ToolDisplay(summary_builder=_summary),
        family="planning",
    )


def _canonical_status(value: Any) -> Any:
    return _STATUS_ALIASES.get(value.strip().casefold(), value) if isinstance(value, str) else value


def _normalize(arguments: Any) -> Any:
    object_required = "Nothing was changed. Send the goal update in one JSON argument object."
    try:
        fields = normalize_call_arguments(
            _CONTRACT, arguments, field_normalizers={"status": _canonical_status}
        )
    except json.JSONDecodeError as error:
        raise ValueError(object_required) from error
    if isinstance(fields, dict):
        for key in fields:
            name = spelling(key)
            if name in {"request", "arguments"}:
                raise ValueError(object_required)
            if name in {"goal", "objective", "goalobjective", "maxturns"}:
                raise ValueError(
                    f"Nothing was changed. update_goal cannot apply {key!r}. "
                    "It changes only the status of the current Session goal."
                )
        if fields.get("status") != "blocked":
            fields.pop("blocked_reason", None)
    return fields


def _summary(arguments: JsonObject) -> str | None:
    value = arguments.get("status")
    return _DISPLAY.get(_canonical_status(value)) if isinstance(value, str) else None


async def _update_goal(
    goals: GoalService, context: ToolContext, arguments: JsonObject
) -> JsonObject:
    from core.automation.goals import GoalOperationError, NoGoalError

    status = cast("AgentGoalStatus", arguments["status"])
    address = SessionAddress(context.project_id, context.agent_id, context.session_id)
    try:
        update = await goals.update_from_agent(
            address,
            status,
            run_id=context.run_id,
            blocked_reason=arguments.get("blocked_reason"),
        )
    except GoalOperationError as error:
        return tool_failure(error.code, str(error))
    except NoGoalError:
        return tool_failure("no_goal", NO_GOAL_MESSAGE)
    except Exception:
        _LOGGER.error(
            "update_goal failed (agent=%s session=%s)",
            context.agent_id,
            context.session_id,
            exc_info=True,
        )
        return tool_failure(
            "goal_update_failed",
            "Could not confirm whether the goal status changed. Tell the user they can "
            "check its current status with /goal.",
        )
    text = _RESULTS[status] if update.changed else f"The goal is already {status}; nothing changed."
    if "summary" in arguments:
        text += " summary has no effect; tell the user in your reply."
    return tool_success({"content": text})


__all__ = [
    "UPDATE_GOAL_TOOL_DESCRIPTION",
    "UPDATE_GOAL_TOOL_PARAMETERS",
    "register_update_goal_tool",
]
