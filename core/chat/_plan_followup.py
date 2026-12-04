"""Chat's follow-up on the plan an Agent keeps with ``update_plan``.

The plan is the arguments of the last successful ``update_plan`` call of the
current Run in canonical Session history (``tools/update_plan.md``). Chat reads
it twice: when the Agent ends the Run with open steps, and when a Compaction
inside the Run summarizes the call away (``chat/run-execution.md`` -> Open plan
steps).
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
COMPACTED_PLAN_NOTE = (
    "Your plan from update_plan when the conversation above was summarized:\n{steps}\n"
    "Each update_plan call replaces the whole plan, so include every step."
)


def open_plan_note(messages: Sequence[ChatMessage], run_id: str) -> str | None:
    """Remind of the open steps of the plan this Run set last, if any remain."""
    plan = _current_plan(messages, run_id)
    if plan is None:
        return None
    lines = [
        f"{index}. {step.step}" + (" (in_progress)" if step.status == "in_progress" else "")
        for index, step in enumerate(plan[1], start=1)
        if step.status != "completed"
    ]
    return OPEN_PLAN_STEPS_NOTE.format(steps="\n".join(lines)) if lines else None


def retain_plan(
    checkpoint: ChatMessage, session_messages: Sequence[ChatMessage], run_id: str | None
) -> ChatMessage:
    """Keep the Run's open plan visible when a checkpoint summarizes its call away."""
    if run_id is None or not checkpoint.projection:
        return checkpoint
    plan = _current_plan(session_messages, run_id)
    if plan is None:
        return checkpoint
    message_id, steps = plan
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
    messages: Sequence[ChatMessage], run_id: str
) -> tuple[str, list[PlanStep]] | None:
    """The id of the message with this Run's last successful plan call, and its steps."""
    succeeded: set[str] = set()
    for message in reversed(messages):
        if message.run_id is None:
            continue
        if message.run_id != run_id:
            break
        if message.role == "tool" and message.tool_call_id is not None:
            if _succeeded(message):
                succeeded.add(message.tool_call_id)
            continue
        for call in reversed(message.tool_calls or []):
            if call.name == UPDATE_PLAN_TOOL_NAME and call.id in succeeded:
                return message.id, plan_steps(call.arguments) or []
    return None


def _succeeded(message: ChatMessage) -> bool:
    if not isinstance(message.content, str):
        return False
    try:
        result = json.loads(message.content)
    except TypeError, ValueError:
        return False
    return isinstance(result, dict) and result.get("ok") is True
