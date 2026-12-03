"""The ``update_plan`` Tool: the Agent keeps a visible step list for its current task.

The plan lives in the Session history as the arguments of the last successful
call; Chat reads it back through :func:`plan_steps` when the Agent ends a Run
with open steps (``chat/run-execution.md`` -> Open plan steps).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from core.tools.call_syntax import normalize_call_arguments, spelling
from core.tools.contracts import ToolContractError, compile_tool_contract, load_json_value
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolPromptBlockRegistry,
    ToolRegistry,
    display_text,
    tool_success,
)

UPDATE_PLAN_TOOL_NAME: Final = "update_plan"
PLAN_STATUSES: Final = ("pending", "in_progress", "completed")

# Reasons for every sentence: ``.vorch/domain-maps/tools/update_plan.md``.
UPDATE_PLAN_TOOL_DESCRIPTION: Final = (
    "Keep a step-by-step plan for the current task, shown to the user. "
    "Each call replaces the whole plan."
)
UPDATE_PLAN_TOOL_SUMMARY: Final = "Track a step-by-step plan for the current task."
UPDATE_PLAN_TOOL_PARAMETERS: Final[JsonObject] = {
    "type": "object",
    "properties": {
        "plan": {
            "type": "array",
            "description": "Every step of the task in order, with its current status.",
            "items": {
                "type": "object",
                "properties": {
                    "step": {"type": "string"},
                    "status": {"type": "string", "enum": list(PLAN_STATUSES)},
                },
                "required": ["step", "status"],
            },
        },
    },
    "required": ["plan"],
}
UPDATE_PLAN_PROMPT_BLOCK: Final = (
    "## Plans\n\n"
    "When a task takes several steps, call update_plan with all of them before you "
    "start the first. Keep the step you work on in_progress and mark each step completed "
    "as soon as it is done. Skip the plan for questions and one-step tasks."
)

_CONTRACT = compile_tool_contract(
    name=UPDATE_PLAN_TOOL_NAME,
    input_schema=UPDATE_PLAN_TOOL_PARAMETERS,
    require_closed_input=False,
)
_PLAN_ALIASES: Final = {"todos": "plan", "steps": "plan", "tasks": "plan", "items": "plan"}
_STEP_KEYS: Final = ("step", "content", "title", "task", "text", "description", "name")
_STATUS_ALIASES: Final = {
    "pending": "pending",
    "todo": "pending",
    "open": "pending",
    "notstarted": "pending",
    "planned": "pending",
    "inprogress": "in_progress",
    "active": "in_progress",
    "doing": "in_progress",
    "current": "in_progress",
    "started": "in_progress",
    "working": "in_progress",
    "completed": "completed",
    "complete": "completed",
    "done": "completed",
    "finished": "completed",
}
_MARKERS: Final = {"completed": "[x]", "in_progress": "[>]", "pending": "[ ]"}


@dataclass(frozen=True)
class PlanStep:
    """One step of an Agent's plan."""

    step: str
    status: str


def register_update_plan_tool(
    registry: ToolRegistry, prompt_blocks: ToolPromptBlockRegistry | None = None
) -> None:
    """Register ``update_plan`` and its ``## Plans`` guidance block."""
    if prompt_blocks is not None:
        prompt_blocks.register(UPDATE_PLAN_TOOL_NAME, default_text=UPDATE_PLAN_PROMPT_BLOCK)

    async def update_plan(context: ToolContext, arguments: JsonObject) -> JsonObject:
        del context
        return _update_plan(arguments)

    registry.register(
        UPDATE_PLAN_TOOL_NAME,
        UPDATE_PLAN_TOOL_DESCRIPTION,
        UPDATE_PLAN_TOOL_PARAMETERS,
        update_plan,
        summary=UPDATE_PLAN_TOOL_SUMMARY,
        open_input_schema=True,
        argument_normalizer=_normalize,
        unadvertised_parameters={"explanation": {"type": "string"}},
        announce_changes=("description", "parameters"),
        result_schema={"type": "object"},
        display=ToolDisplay(summary_builder=_summary, detail_builder=_details),
    )


def plan_steps(arguments: Any) -> list[PlanStep] | None:
    """The plan one persisted ``update_plan`` call set, or ``None`` when it set none."""
    try:
        fields = _normalize(arguments)
    except ToolContractError, ValueError:
        return None
    if not isinstance(fields, dict):
        return None
    return _steps(fields.get("plan"))


def _normalize(arguments: Any) -> Any:
    fields = normalize_call_arguments(_CONTRACT, arguments, field_aliases=_PLAN_ALIASES)
    if not isinstance(fields, dict) or "plan" not in fields:
        return fields
    plan = fields["plan"]
    if isinstance(plan, str):
        plan = _json_list(plan)
    if not isinstance(plan, list):
        raise ToolContractError(
            "Nothing was changed. plan must be a list of steps, such as "
            '[{"step": "Run the tests", "status": "pending"}].'
        )
    fields["plan"] = [
        item for item in (_item(entry, index) for index, entry in enumerate(plan)) if item
    ]
    return fields


def _json_list(text: str) -> Any:
    try:
        return load_json_value(text)
    except ValueError:
        # A plain text plan: one step per non-empty line.
        return [line.strip() for line in text.splitlines() if line.strip()]


def _item(entry: Any, index: int) -> JsonObject | None:
    if isinstance(entry, str):
        text, status = entry.strip(), "pending"
    elif isinstance(entry, dict):
        by_spelling = {spelling(str(key)): value for key, value in entry.items()}
        text = next(
            (
                value.strip()
                for key in _STEP_KEYS
                if isinstance(value := by_spelling.get(key), str) and value.strip()
            ),
            "",
        )
        status = by_spelling.get("status", "pending")
        if status is None or (isinstance(status, str) and not status.strip()):
            status = "pending"
        if not isinstance(status, str) or spelling(status) not in _STATUS_ALIASES:
            raise ToolContractError(
                f"Nothing was changed. Step {index + 1} has status {status!r}. "
                "Use one of: pending, in_progress, completed."
            )
        status = _STATUS_ALIASES[spelling(status)]
    else:
        raise ToolContractError(
            f"Nothing was changed. Step {index + 1} must be an object with step and status."
        )
    # An empty step names no work; it is left out of the plan.
    return {"step": text, "status": status} if text else None


def _steps(plan: Any) -> list[PlanStep] | None:
    if not isinstance(plan, list):
        return None
    return [
        PlanStep(str(item["step"]), str(item["status"]))
        for item in plan
        if isinstance(item, dict) and item.get("step") and item.get("status") in PLAN_STATUSES
    ]


def _update_plan(arguments: JsonObject) -> JsonObject:
    steps = _steps(arguments.get("plan")) or []
    done = sum(step.status == "completed" for step in steps)
    if not steps:
        text = "Plan cleared."
    elif done == len(steps):
        text = f"Plan updated: all {len(steps)} steps completed."
    else:
        text = f"Plan updated: {done} of {len(steps)} steps completed."
    if "explanation" in arguments:
        text += " explanation has no effect; tell the user in your reply."
    return tool_success({"content": text})


def _summary(arguments: JsonObject) -> str | None:
    steps = plan_steps(arguments)
    if not steps:
        return None
    done = sum(step.status == "completed" for step in steps)
    return f"{done}/{len(steps)} done"


def _details(arguments: JsonObject, result: JsonObject | None) -> Sequence[JsonObject]:
    del result
    steps = plan_steps(arguments)
    if not steps:
        return []
    lines = [f"{_MARKERS[step.status]} {step.step}" for step in steps]
    return [display_text("task", text="\n".join(lines))]


__all__ = [
    "PLAN_STATUSES",
    "UPDATE_PLAN_PROMPT_BLOCK",
    "UPDATE_PLAN_TOOL_DESCRIPTION",
    "UPDATE_PLAN_TOOL_NAME",
    "UPDATE_PLAN_TOOL_PARAMETERS",
    "PlanStep",
    "plan_steps",
    "register_update_plan_tool",
]
