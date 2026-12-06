"""Chat's follow-up on the plan an Agent keeps with ``update_plan``.

The plan is the Session's stored plan (``SessionPlans``, ``tools/update_plan.md``).
Chat reads it when a Run ends with open steps, when the user steers a Run that
works on it, and when a Compaction summarizes its call away; Chat closes it at
the end of the Run once the Agent stopped working on it (``chat/run-execution.md``
-> Open plan steps, Steering).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

from core.chat.messages import ChatMessage
from core.runs import RunStatus
from core.sessions import SessionAddress
from core.tools.update_plan import SessionPlans, StoredPlan

# Reasons for each sentence: chat/agent-facing-text.md.
OPEN_PLAN_STEPS_NOTE = (
    "Your plan still has open steps:\n{steps}\n"
    "Mark any finished steps completed and remove any that are no longer needed. "
    "Continue with the steps you can do now. "
    "If you need the user's input to continue, ask for it unless you already asked. "
    "The user has read your previous reply, so your next reply adds only what changed since then."
)
# Appended to a steering reminder while the plan has open steps.
STEERING_PLAN_SENTENCE = "If it changes your plan, update the plan with update_plan."
COMPACTED_PLAN_NOTE = (
    "Your plan from update_plan when the conversation above was summarized:\n{steps}\n"
    "Each update_plan call replaces the whole plan, so include every step."
)


def open_plan_note(plan: StoredPlan | None, run_id: str, *, continues_work: bool) -> str | None:
    """Remind of the open steps of *plan* at the end of Run *run_id*.

    Only the Run that set the plan, or one vBot started to continue work
    (*continues_work*: background results, a goal turn), is reminded; a Run the
    user started for something else never revives an older plan.
    """
    lines = [
        f"{index}. {step.step}" + (" (in_progress)" if step.status == "in_progress" else "")
        for index, step in _open_steps(plan, run_id, continues_work=continues_work)
    ]
    return OPEN_PLAN_STEPS_NOTE.format(steps="\n".join(lines)) if lines else None


def with_plan_sentence(
    reminder: str, plan: StoredPlan | None, run_id: str, *, continues_work: bool
) -> str:
    """Add the plan sentence to a steering reminder while Run *run_id* has open plan steps."""
    if not _open_steps(plan, run_id, continues_work=continues_work):
        return reminder
    return f"{reminder} {STEERING_PLAN_SENTENCE}"


def _open_steps(plan: StoredPlan | None, run_id: str, *, continues_work: bool) -> list:
    if plan is None or (plan.run_id != run_id and not continues_work):
        return []
    return plan.open_steps


async def settle_plan(
    plans: SessionPlans,
    address: SessionAddress,
    *,
    run_id: str,
    status: RunStatus,
    continues_work: bool,
    work_pending: Callable[[], Awaitable[bool]],
) -> None:
    """Close the stored plan at the end of Run *run_id* once the Agent stopped working on it.

    A Run that ended early (cancelled, failed, interrupted) closes any plan. A
    Run that worked on the plan (it set it, or *continues_work*) closes it unless
    steps stay open while background work will wake the Session; a later Run of
    vBot then continues it. Nothing revives a closed plan until the Agent calls
    ``update_plan`` again.
    """
    plan = await plans.get(address)
    if plan is None:
        return
    if status == RunStatus.COMPLETED:
        if plan.run_id != run_id and not continues_work:
            return
        if plan.open_steps and await work_pending():
            return
    await plans.close(address, plan)


def retain_plan(checkpoint: ChatMessage, plan: StoredPlan | None) -> ChatMessage:
    """Keep the Session's open plan visible when a checkpoint summarizes its call away."""
    if not checkpoint.projection or plan is None or not plan.open_steps:
        return checkpoint
    if any(
        isinstance(call, dict) and call.get("id") == plan.tool_call_id
        for entry in checkpoint.projection
        for call in entry.get("tool_calls") or ()
    ):
        # The call survives in the retained Tail, where the Agent still sees it.
        return checkpoint
    lines = [
        f"{index}. {step.step} ({step.status})" for index, step in enumerate(plan.steps, start=1)
    ]
    note = ChatMessage.note(COMPACTED_PLAN_NOTE.format(steps="\n".join(lines)))
    return replace(
        checkpoint,
        projection=[checkpoint.projection[0], note.to_dict(), *checkpoint.projection[1:]],
    )
