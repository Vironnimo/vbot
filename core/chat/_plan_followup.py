"""Chat's follow-up on the plan an Agent keeps with ``update_plan``.

The plan is the Session's stored plan (``SessionPlans``, ``tools/update_plan.md``).
Chat reads it when the user steers a Run that works on it and when a Compaction
summarizes its call away; Chat closes it at the end of the Run once the Agent
stopped working on it (``chat/run-execution.md`` -> Open plan steps, Steering).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

from core.chat.messages import ChatMessage
from core.runs import RunStatus
from core.sessions import SessionAddress
from core.tools.update_plan import SessionPlans, StoredPlan

# Reasons for each sentence: chat/agent-facing-text.md and chat/run-execution.md.
# Appended to a steering reminder while the plan has open steps.
STEERING_PLAN_SENTENCE = "If it changes your plan, update the plan with update_plan."
COMPACTED_PLAN_NOTE = (
    "Your plan from update_plan when the conversation above was summarized:\n{steps}\n"
    "Each update_plan call replaces the whole plan, so include every step."
)


def with_plan_sentence(
    reminder: str, plan: StoredPlan | None, run_id: str, *, continues_work: bool
) -> str:
    """Add the plan sentence to a steering reminder while Run *run_id* has open plan steps."""
    if plan is None or (plan.run_id != run_id and not continues_work) or not plan.open_steps:
        return reminder
    return f"{reminder} {STEERING_PLAN_SENTENCE}"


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

    Only a Run that worked on the plan (it set it, or *continues_work*) settles
    it; an unrelated Run leaves a waiting plan alone even when cancelled or
    failed. A working Run closes the plan unless it completed with open steps
    while background work will wake the Session; a later Run of vBot then
    continues it. Nothing revives a closed plan until the Agent calls
    ``update_plan`` again.
    """
    plan = await plans.get(address)
    if plan is None:
        return
    if plan.run_id != run_id and not continues_work:
        return
    if status == RunStatus.COMPLETED and plan.open_steps and await work_pending():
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
