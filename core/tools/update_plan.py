"""The ``update_plan`` Tool: the Agent keeps a visible step list for its current task.

The plan lives in the Session history as the arguments of the Session's last
successful call; Chat reads it back through :func:`plan_steps` when a Run ends
with open steps (``chat/run-execution.md`` -> Open plan steps).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from core.tools.call_syntax import normalize_call_arguments, spelling
from core.tools.contracts import ToolContractError, compile_tool_contract, decode_json_argument
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolPromptBlockRegistry,
    ToolRegistry,
    display_plan,
    tool_success,
)

UPDATE_PLAN_TOOL_NAME: Final = "update_plan"
PLAN_STATUSES: Final = ("pending", "in_progress", "completed")

# Reasons for every sentence: ``.vorch/domain-maps/tools/update_plan.md``.
UPDATE_PLAN_TOOL_DESCRIPTION: Final = (
    "Keep a step-by-step plan for the current task, shown to the user. "
    "Each call replaces the whole plan."
)
UPDATE_PLAN_TOOL_SUMMARY: Final = "Show the user your plan for a task with several steps."
UPDATE_PLAN_TOOL_PARAMETERS: Final[JsonObject] = {
    "type": "object",
    "properties": {
        "plan": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "step": {
                        "type": "string",
                        "description": (
                            'A short imperative phrase of at most 7 words, such as "Run the tests".'
                        ),
                    },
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
    "When a task needs more than two tool calls, call update_plan with all its steps, in "
    "the same response as the task's first tool call. If you must look around first, make "
    "that the first step and refine the plan once you know more. The user sees this plan "
    "while you work, so mark each step completed as soon as it is done and the next one "
    "in_progress, in the same response as the first tool call of that next step. Do not "
    "repeat the plan as a list in your reply. Questions you answer at once need no plan."
)

_CONTRACT = compile_tool_contract(
    name=UPDATE_PLAN_TOOL_NAME,
    input_schema=UPDATE_PLAN_TOOL_PARAMETERS,
    require_closed_input=False,
)
_PLAN_ALIASES: Final = {"todos": "plan", "steps": "plan", "tasks": "plan", "items": "plan"}
_STEP_KEYS: Final = ("step", "content", "title", "task", "text", "description", "name")
_CANCELLED: Final = "cancelled"
_READ_AS_LINES: Final = "read_as_lines"
_UNADVERTISED_PARAMETERS: Final[JsonObject] = {
    "explanation": {"type": "string"},
    # Interpretation details supplied to the result by the normalizer.
    _CANCELLED: {"type": "array", "items": {"type": "string"}},
    _READ_AS_LINES: {"type": "boolean"},
}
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
    # Gemini CLI's write_todos marks a step that is no longer needed this way;
    # such a step is left out of the plan.
    "cancelled": _CANCELLED,
    "canceled": _CANCELLED,
    "skipped": _CANCELLED,
}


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
        unadvertised_parameters=_UNADVERTISED_PARAMETERS,
        announce_changes=("description", "parameters"),
        result_schema={"type": "object"},
        display=ToolDisplay(summary_builder=_summary, detail_builder=_details),
    )


def plan_steps(arguments: Any) -> list[PlanStep] | None:
    """The plan one persisted ``update_plan`` call set, or ``None`` when it set none."""
    try:
        fields = _normalize(
            _CONTRACT.read_name_value_pair(arguments, unadvertised=_UNADVERTISED_PARAMETERS)
        )
    except ToolContractError, ValueError:
        return None
    if not isinstance(fields, dict):
        return None
    return _steps(fields.get("plan"))


def _normalize(arguments: Any) -> Any:
    read_as_lines = False

    def read_plan(value: Any) -> list[JsonObject]:
        nonlocal read_as_lines
        if isinstance(value, str) and not value.lstrip().startswith(("[", "{")):
            read_as_lines = True
            lines = [line.strip() for line in value.splitlines() if line.strip()]
            if not lines:
                raise ToolContractError("Nothing was changed. plan is blank. Send [] to clear it.")
            return [{"step": line, "status": "pending"} for line in lines]
        return _structured_steps(value)

    fields = normalize_call_arguments(
        _CONTRACT, arguments, field_aliases=_PLAN_ALIASES, field_normalizers={"plan": read_plan}
    )
    if not isinstance(fields, dict):
        return fields
    # Cursor's todo_write merges a partial list into the plan; replacing the
    # plan with that partial list would drop the steps it left out.
    if fields.pop("merge", None) not in (False, "false", None):
        raise ToolContractError(
            "Nothing was changed. update_plan has no merge: send every step of the "
            "plan with its status, also the steps that did not change."
        )
    if "plan" not in fields:
        return fields
    items = fields["plan"]
    fields[_READ_AS_LINES] = read_as_lines
    fields["plan"] = [item for item in items if item["status"] != _CANCELLED]
    cancelled = [str(item["step"]) for item in items if item["status"] == _CANCELLED]
    if cancelled:
        fields[_CANCELLED] = cancelled
    return fields


def _structured_steps(value: Any) -> list[JsonObject]:
    if isinstance(value, str):
        schema = UPDATE_PLAN_TOOL_PARAMETERS["properties"]["plan"]
        if value.lstrip().startswith("{"):
            schema = schema["items"]
        try:
            value = decode_json_argument(value, schema)
        except ToolContractError:
            raise
        except (ValueError, RecursionError) as error:
            raise ToolContractError(
                "Nothing was changed. plan holds JSON that does not parse. Send the steps as a "
                'list of objects, such as [{"step": "Run the tests", "status": "pending"}].'
            ) from error
    if isinstance(value, dict):
        value = [value]
    plan = _CONTRACT.normalize_arguments({"plan": value})["plan"]
    if not isinstance(plan, list):
        raise ToolContractError(
            "Nothing was changed. plan must be a list of steps, such as "
            '[{"step": "Run the tests", "status": "pending"}].'
        )
    return [_item(entry, index) for index, entry in enumerate(plan)]


def _item(entry: Any, index: int) -> JsonObject:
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
    if not text:
        raise ToolContractError(
            f"Nothing was changed. Step {index + 1} has no text; put it in step."
        )
    return {"step": text, "status": status}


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
        text = "Plan updated: all steps completed."
    else:
        text = f"Plan updated: {done} of {len(steps)} steps completed."
    if arguments.get(_READ_AS_LINES):
        unit = "step" if len(steps) == 1 else "steps"
        text += f" Read as {len(steps)} {unit}, one per line."
    cancelled = arguments.get(_CANCELLED)
    if isinstance(cancelled, list) and cancelled:
        names = ", ".join(f'"{name}"' for name in cancelled)
        text += f" Left out as cancelled: {names}."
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
    return [display_plan([{"step": step.step, "status": step.status} for step in steps])]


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
