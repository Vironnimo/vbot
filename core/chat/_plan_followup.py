"""Chat's follow-up on the plan an Agent keeps with ``update_plan``.

The plan is the arguments of the Session's last successful ``update_plan`` call
in canonical Session history (``tools/update_plan.md``); it holds across Runs
until the Agent replaces it or stops working on it (``_current_plan``). Chat
reads it when a Run ends with open steps, when the user steers a Run that works
on it, and when a Compaction summarizes the call away (``chat/run-execution.md``
-> Open plan steps, Steering).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace

from core.chat.messages import ChatMessage
from core.tools.update_plan import UPDATE_PLAN_TOOL_NAME, PlanStep, plan_steps

# Reasons for each sentence: chat/agent-facing-text.md.
OPEN_PLAN_STEPS_NOTE = (
    "Your plan still has open steps:\n{steps}\nIf they are done, mark them completed. "
    "Otherwise continue with them now; if a step needs the user's input or is no longer "
    "needed, update the plan. The user has read your previous reply, so your next reply "
    "adds only what changed since then."
)
_PLAN_REMINDER_START = OPEN_PLAN_STEPS_NOTE.split("{steps}", 1)[0]
# Appended to a steering reminder while the plan has open steps.
STEERING_PLAN_SENTENCE = "If it changes your plan, update the plan with update_plan."
COMPACTED_PLAN_NOTE = (
    "Your plan from update_plan when the conversation above was summarized:\n{steps}\n"
    "Each update_plan call replaces the whole plan, so include every step."
)


def open_plan_note(
    messages: Sequence[ChatMessage], run_id: str, *, continues_work: bool
) -> str | None:
    """Remind of the open steps of the Session's plan at the end of Run *run_id*.

    Only a Run that set the plan, or one vBot started to continue work
    (*continues_work*: background results, a goal turn), is reminded; a Run the
    user started for something else never revives an older plan.
    """
    lines = [
        f"{index}. {step.step}" + (" (in_progress)" if step.status == "in_progress" else "")
        for index, step in _open_steps(messages, run_id, continues_work=continues_work)
    ]
    return OPEN_PLAN_STEPS_NOTE.format(steps="\n".join(lines)) if lines else None


def with_plan_sentence(
    reminder: str, messages: Sequence[ChatMessage], run_id: str, *, continues_work: bool
) -> str:
    """Add the plan sentence to a steering reminder while Run *run_id* has open plan steps."""
    if not _open_steps(messages, run_id, continues_work=continues_work):
        return reminder
    return f"{reminder} {STEERING_PLAN_SENTENCE}"


def _open_steps(
    messages: Sequence[ChatMessage], run_id: str, *, continues_work: bool
) -> list[tuple[int, PlanStep]]:
    """The open steps, numbered as in the plan, of the plan Run *run_id* works on."""
    plan = _current_plan(messages)
    if plan is None:
        return []
    plan_run_id, _message_id, steps = plan
    if plan_run_id != run_id and not continues_work:
        return []
    return [
        (index, step) for index, step in enumerate(steps, start=1) if step.status != "completed"
    ]


def retain_plan(checkpoint: ChatMessage, session_messages: Sequence[ChatMessage]) -> ChatMessage:
    """Keep the Session's open plan visible when a checkpoint summarizes its call away."""
    if not checkpoint.projection:
        return checkpoint
    plan = _current_plan(session_messages)
    if plan is None:
        return checkpoint
    _run_id, message_id, steps = plan
    if all(step.status == "completed" for step in steps):
        return checkpoint
    if any(entry.get("id") == message_id for entry in checkpoint.projection):
        # The call survives in the retained Tail, where the Agent still sees it.
        return checkpoint
    lines = [f"{index}. {step.step} ({step.status})" for index, step in enumerate(steps, start=1)]
    note = ChatMessage.note(COMPACTED_PLAN_NOTE.format(steps="\n".join(lines)))
    return replace(
        checkpoint,
        projection=[checkpoint.projection[0], note.to_dict(), *checkpoint.projection[1:]],
    )


def _current_plan(
    messages: Sequence[ChatMessage],
) -> tuple[str | None, str, list[PlanStep]] | None:
    """The Run id and message id of the Session's plan, and its steps; None once it closed.

    The plan is the last successful plan call. It closes once Chat reminded of
    its open steps (in the Run that made the call or later) or a Run after the
    call ended early (cancelled, failed, interrupted): the Agent stopped working
    on it, so nothing revives it until the Agent calls ``update_plan`` again.
    """
    succeeded: set[str] = set()
    closed = False
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if _closes_plan(message):
            closed = True
            continue
        if message.role == "tool" and message.tool_call_id is not None:
            if _succeeded(message):
                succeeded.add(message.tool_call_id)
            continue
        for call in reversed(message.tool_calls or []):
            if call.name == UPDATE_PLAN_TOOL_NAME and call.id in succeeded:
                if closed or any(
                    earlier.run_id == message.run_id and _is_plan_reminder(earlier)
                    for earlier in messages[:index]
                ):
                    return None
                return message.run_id, message.id, plan_steps(call.arguments) or []
    return None


def _closes_plan(message: ChatMessage) -> bool:
    if message.role == "run_summary":
        return message.status != "completed"
    return _is_plan_reminder(message)


def _is_plan_reminder(message: ChatMessage) -> bool:
    return (
        message.role == "note"
        and isinstance(message.content, str)
        and message.content.startswith(_PLAN_REMINDER_START)
    )


def _succeeded(message: ChatMessage) -> bool:
    if not isinstance(message.content, str):
        return False
    try:
        result = json.loads(message.content)
    except TypeError, ValueError:
        return False
    return isinstance(result, dict) and result.get("ok") is True
