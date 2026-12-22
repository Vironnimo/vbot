"""The ``update_plan`` Tool: the Agent keeps a visible step list for its current task.

Each successful call stores the plan in Session metadata (:class:`SessionPlans`).
Chat reads that stored plan for its follow-up and closes it once the Agent stops
working on it (``chat/run-execution.md`` -> Open plan steps); the WebUI reads it
from the Session summary. The calls in the history are only the record.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from core.sessions import SessionAddress
from core.tools._argument_repair import coerce_boolean
from core.tools.call_syntax import (
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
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

if TYPE_CHECKING:
    from core.sessions import ChatSessionManager

_LOGGER = logging.getLogger(__name__)

UPDATE_PLAN_TOOL_NAME: Final = "update_plan"
# Open Session metadata key holding the stored plan; forks strip it.
PLAN_META_KEY: Final = "plan"
PLAN_STATUSES: Final = ("pending", "in_progress", "completed")

# Reasons for every sentence: ``.vorch/domain-maps/tools/update_plan.md``.
UPDATE_PLAN_TOOL_DESCRIPTION: Final = (
    "Keep a step-by-step plan for the current task, shown to the user. "
    "Each call replaces the whole plan."
)
UPDATE_PLAN_TOOL_SUMMARY: Final = (
    "Show the user your plan when a task or question needs more than two tool calls."
)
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
                            "One concrete work step in plain words (3-8 words, imperative), "
                            'such as "Add tests for retry handling". List work steps only, '
                            "not reporting or replying to the user."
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
    "When a task or question needs more than two tool calls, call update_plan alongside "
    "the first tool call, or as soon as you realize it will. If you need to look around "
    "first, make that the first step and refine the plan once you know more. The user "
    "sees this plan while you work: when moving to the next step, call update_plan "
    "alongside that step's first tool call to mark the finished step completed and the "
    "next one in_progress, and revise the remaining steps if the scope changes. When the "
    "work is done, answer directly instead of making a closing update_plan call. "
    "Do not repeat the plan as a list in your reply."
)

_CONTRACT = compile_tool_contract(
    name=UPDATE_PLAN_TOOL_NAME,
    input_schema=UPDATE_PLAN_TOOL_PARAMETERS,
    require_closed_input=False,
)
_PLAN_ALIASES: Final = SpellingAliases(
    {
        "plan": ("plan", "todos", "steps", "tasks", "items"),
        "merge": ("merge",),
        "explanation": ("explanation",),
    }
)
_STEP_KEYS: Final = ("step", "content", "title", "task", "text", "description", "name")
_CANCELLED: Final = "cancelled"
_READ_AS_LINES: Final = "read_as_lines"
_UNADVERTISED_PARAMETERS: Final[JsonObject] = {
    "explanation": {"type": "boolean"},  # Presence marker supplied by the normalizer.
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


@dataclass(frozen=True)
class StoredPlan:
    """The plan a Session's Agent works on: its steps and the call that set them."""

    run_id: str
    tool_call_id: str
    steps: tuple[PlanStep, ...]
    assistant_message_id: str | None = None

    @property
    def open_steps(self) -> list[tuple[int, PlanStep]]:
        """The steps not completed yet, numbered from 1 as in the plan."""
        return [
            (index, step)
            for index, step in enumerate(self.steps, start=1)
            if step.status != "completed"
        ]


class SessionPlans:
    """The plan each Session's Agent keeps with ``update_plan``, stored in Session metadata.

    ``update_plan`` sets it; Chat closes it once the Agent stops working on it.
    A closed or cleared plan is absent. Every change notifies the callbacks.
    """

    def __init__(self, sessions: ChatSessionManager) -> None:
        self._sessions = sessions
        self._changed_callbacks: list[Callable[[SessionAddress], None]] = []

    def add_changed_callback(
        self, callback: Callable[[SessionAddress], None]
    ) -> Callable[[], None]:
        """Call *callback* with the Session whenever its stored plan changes."""
        self._changed_callbacks.append(callback)

        def remove() -> None:
            if callback in self._changed_callbacks:
                self._changed_callbacks.remove(callback)

        return remove

    async def get(self, address: SessionAddress) -> StoredPlan | None:
        """The Session's open plan, or ``None``."""
        return _stored_plan(await self._sessions.metadata_value_async(address, PLAN_META_KEY))

    async def set(
        self,
        address: SessionAddress,
        *,
        run_id: str,
        tool_call_id: str,
        steps: Sequence[PlanStep],
        assistant_message_id: str | None = None,
    ) -> None:
        """Store *steps* as the Session's plan; no steps clears it."""
        value: JsonObject | None = (
            {
                "run_id": run_id,
                "tool_call_id": tool_call_id,
                "steps": [{"step": step.step, "status": step.status} for step in steps],
            }
            if steps
            else None
        )
        if value is not None and assistant_message_id is not None:
            value["assistant_message_id"] = assistant_message_id

        def mutate(metadata: JsonObject) -> None:
            if value is None:
                metadata.pop(PLAN_META_KEY, None)
            else:
                metadata[PLAN_META_KEY] = value

        await self._sessions.run_async(self._sessions.mutate_metadata, address, mutate)
        self._notify(address)

    async def close(self, address: SessionAddress, plan: StoredPlan) -> None:
        """Close *plan* unless a later ``update_plan`` call replaced it meanwhile."""
        closed = False

        def mutate(metadata: JsonObject) -> None:
            nonlocal closed
            closed = _stored_plan(metadata.get(PLAN_META_KEY)) == plan
            if closed:
                metadata.pop(PLAN_META_KEY)

        await self._sessions.run_async(self._sessions.mutate_metadata, address, mutate)
        if closed:
            self._notify(address)

    def _notify(self, address: SessionAddress) -> None:
        for callback in list(self._changed_callbacks):
            try:
                callback(address)
            except Exception:
                _LOGGER.warning("Plan change callback failed", exc_info=True)


def _stored_plan(value: Any) -> StoredPlan | None:
    if not isinstance(value, dict):
        return None
    run_id, tool_call_id = value.get("run_id"), value.get("tool_call_id")
    steps = _steps(value.get("steps"))
    if not isinstance(run_id, str) or not isinstance(tool_call_id, str) or not steps:
        return None
    message_id = value.get("assistant_message_id")
    return StoredPlan(
        run_id, tool_call_id, tuple(steps), message_id if isinstance(message_id, str) else None
    )


def register_update_plan_tool(
    registry: ToolRegistry,
    prompt_blocks: ToolPromptBlockRegistry | None = None,
    plans: SessionPlans | None = None,
) -> None:
    """Register ``update_plan`` and its ``## Plans`` guidance block.

    With *plans*, each successful call stores the plan of the calling Session.
    """
    if prompt_blocks is not None:
        prompt_blocks.register(UPDATE_PLAN_TOOL_NAME, default_text=UPDATE_PLAN_PROMPT_BLOCK)

    async def update_plan(context: ToolContext, arguments: JsonObject) -> JsonObject:
        result = _update_plan(arguments)
        if plans is not None and context.session_id:
            await plans.set(
                SessionAddress(context.project_id, context.agent_id, context.session_id),
                run_id=context.run_id,
                tool_call_id=context.tool_call_id,
                assistant_message_id=context.assistant_message_id,
                steps=_steps(arguments.get("plan")) or [],
            )
        return result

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
        display=ToolDisplay(
            summary_builder=_summary, detail_builder=_details, hide_arguments_on_error=True
        ),
        parallel_safe=False,
        family="planning",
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
            if value.strip().casefold() in {"null", "none"}:
                raise ToolContractError(
                    f"Nothing was changed. Received {json.dumps(value.strip())} for plan. "
                    "Send the steps as a list, or [] to clear it."
                )
            read_as_lines = True
            lines = [line.strip() for line in value.splitlines() if line.strip()]
            if not lines:
                raise ToolContractError("Nothing was changed. plan is blank. Send [] to clear it.")
            return [{"step": line, "status": "pending"} for line in lines]
        return _structured_steps(value)

    # Cursor's todo_write merges a partial list into the plan; replacing the
    # plan with that partial list would drop the steps it left out.
    def read_merge(value: Any) -> None:
        if value is not None and coerce_boolean(value) is not False:
            raise ToolContractError(
                "Nothing was changed. update_plan has no merge: send every step of the "
                "plan with its status, also the steps that did not change."
            )

    fields = normalize_call_arguments(
        _CONTRACT,
        arguments,
        field_aliases=_PLAN_ALIASES,
        field_normalizers={
            "plan": read_plan,
            "merge": read_merge,
            # Only the presence of an explanation affects the result.
            "explanation": lambda value: (
                None if is_placeholder(value) or value is False or value in ({}, []) else True
            ),
        },
        wrapping_fields=("plan",),
    )
    if not isinstance(fields, dict):
        return fields
    for key in (_CANCELLED, _READ_AS_LINES):
        if key in fields:
            raise ToolContractError(
                f"Nothing was changed. {key} is not a plan parameter. "
                "Send every step to keep with its status."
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
    if not isinstance(value, list):
        raise ToolContractError(
            f"Nothing was changed. Received {json.dumps(value)} for plan. "
            "Send a list of steps, such as "
            '[{"step": "Run the tests", "status": "pending"}].'
        )
    plan = _CONTRACT.normalize_arguments({"plan": value})["plan"]
    return [_item(entry, index) for index, entry in enumerate(plan)]


def _item(entry: Any, index: int) -> JsonObject:
    if isinstance(entry, str):
        text, status = entry.strip(), "pending"
    elif isinstance(entry, dict):
        if any(_PLAN_ALIASES.get(key) == "plan" for key in entry):
            raise ToolContractError(
                f"Nothing was changed. Step {index + 1} contains another plan. "
                "Send every step in a single list."
            )
        texts = {
            value.strip()
            for key, value in entry.items()
            if spelling(str(key)) in _STEP_KEYS and isinstance(value, str) and value.strip()
        }
        if len(texts) > 1:
            raise ToolContractError(
                f"Nothing was changed. Step {index + 1} has conflicting text fields. "
                "Send one description in step."
            )
        text = next(iter(texts), "")
        status = _item_status(entry, index)
    else:
        raise ToolContractError(
            f"Nothing was changed. Step {index + 1} must be an object with step and status."
        )
    if not text:
        raise ToolContractError(
            f"Nothing was changed. Step {index + 1} has no text; send a string in step."
        )
    return {"step": text, "status": status}


def _item_status(entry: JsonObject, index: int) -> str:
    # A false completion flag alone defaults to pending, but also agrees with
    # an explicit in_progress (or cancelled) state.
    possible = {*PLAN_STATUSES, _CANCELLED}
    for key, value in entry.items():
        field = spelling(key)
        if field in ("status", "state"):
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            status = _STATUS_ALIASES.get(spelling(value)) if isinstance(value, str) else None
            if status is None:
                raise ToolContractError(
                    f"Nothing was changed. Step {index + 1} has {key} {value!r}. "
                    "Use one of: pending, in_progress, completed."
                )
            possible.intersection_update((status,))
        elif field in ("completed", "done"):
            flag = coerce_boolean(value)
            if flag is None:
                raise ToolContractError(
                    f"Nothing was changed. Step {index + 1} has {key} {value!r}. Use true or false."
                )
            if flag:
                possible.intersection_update(("completed",))
            else:
                possible.discard("completed")
    if not possible:
        raise ToolContractError(
            f"Nothing was changed. Step {index + 1} has conflicting status fields. "
            "Send one status: pending, in_progress, or completed."
        )
    return "pending" if "pending" in possible else possible.pop()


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
    "PLAN_META_KEY",
    "PLAN_STATUSES",
    "UPDATE_PLAN_PROMPT_BLOCK",
    "UPDATE_PLAN_TOOL_DESCRIPTION",
    "UPDATE_PLAN_TOOL_NAME",
    "UPDATE_PLAN_TOOL_PARAMETERS",
    "PlanStep",
    "SessionPlans",
    "StoredPlan",
    "plan_steps",
    "register_update_plan_tool",
]
