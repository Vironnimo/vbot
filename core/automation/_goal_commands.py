"""Parse /goal operations, update the Session and admit user turns."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from core.automation._goal_state import DEFAULT_GOAL_TURN_LIMIT, _goal, _now, _stage_pause
from core.chat.commands import CommandExecutionContext, CommandFeedback, CommandOutcome, CommandRun
from core.chat.events import emit_display_records
from core.chat.messages import ChatMessage, GoalEvent
from core.chat.wire_shaping import quote_external_value
from core.runs import (
    ActiveRunError,
    Run,
    RunAdmissionBlockedError,
    RunKind,
)
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SessionAddress,
)
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.automation.goals import GoalService

_LOGGER = get_logger("automation.goals")

MAX_GOAL_TURN_LIMIT = 200
# Agent-facing reminders (reasons: ``.vorch/domain-maps/automation/goals.md``).
GOAL_SET_TEXT = (
    "Session goal: {objective}\n\n"
    "When your turn ends while this goal is active, vBot starts your next turn "
    "automatically. Use update_goal to mark the goal complete or blocked."
)
GOAL_RESUMED_TEXT = "The user resumed the goal. Continue with the next step toward it."
# What ``/goal`` shows the user for each pause reason.
_PAUSE_STATUS_REASONS: dict[str, str] = {
    "user": "paused with /goal pause",
    "stop": "the turn was stopped",
    "limit": "it reached its limit of automatic turns",
    "run_failed": "a turn failed",
    "restart": "vBot restarted",
    "takeover": "the session moved to another agent",
    "agent": "the agent paused it",
}
_MAX_ARGUMENT = re.compile(r"(?:^|\s)--max(?:\s+|=|$)(\S*)$")
_USAGE = "Use /goal <objective> [--max N], or /goal pause, /goal resume, /goal clear."


def _new_goal(objective: str, max_turns: int) -> dict[str, Any]:
    now = _now()
    return {
        "objective": objective,
        "status": "active",
        "turns": 0,
        "max_turns": max_turns,
        "created_at": now,
        "updated_at": now,
    }


async def set_goal(
    service: GoalService, address: SessionAddress, context: CommandExecutionContext, text: str
) -> CommandOutcome:
    objective = text
    max_turns = DEFAULT_GOAL_TURN_LIMIT
    match = _MAX_ARGUMENT.search(text)
    if match is not None:
        try:
            max_turns = int(match.group(1))
        except ValueError:
            max_turns = 0
        if not 1 <= max_turns <= MAX_GOAL_TURN_LIMIT:
            return notice(f"Use --max with a number from 1 to {MAX_GOAL_TURN_LIMIT}.")
        objective = text[: match.start()].strip()
    if not objective:
        return notice(_USAGE)
    async with service._lock(address):
        if service._busy(address):
            return notice("Stop the current turn first, then set the goal.")
        goal = _new_goal(objective, max_turns)
        note = GOAL_SET_TEXT.format(objective=quote_external_value(objective))
        event = GoalEvent("set", objective=objective, max_turns=max_turns)
        run = await _activate_command_goal(
            service, address, context, goal, ChatMessage.note(note, goal_event=event)
        )
        service._cancel_deferred(address)
        _LOGGER.info(
            "Goal set (agent=%s session=%s max_turns=%d actor=command)",
            address.agent_id,
            address.session_id,
            max_turns,
        )
    if run is None:
        # The Run that won the Session continues the goal when it ends.
        recorded = await service._record(address, event, note)
        service._notify(address, history=recorded)
        return notice("Goal set. It starts after the current turn.")
    service._notify(address)
    return CommandOutcome(command="goal", runs=(CommandRun(role="primary", run=run),))


async def pause_or_clear_goal(
    service: GoalService, address: SessionAddress, generation_id: str | None, *, clear: bool
) -> CommandOutcome:
    sessions = service._sessions
    if generation_id is None:
        generation_id = (await sessions.get_async(address)).generation_id
        assert generation_id is not None
    unchanged = status_text(None)

    def mutate(metadata: dict[str, Any]) -> ChatMessage | None:
        nonlocal unchanged
        if clear:
            if metadata.pop(SESSION_GOAL_META_KEY, None) is None:
                return None
            return ChatMessage.note("", goal_event=GoalEvent("cleared"))
        goal = _goal(metadata.get(SESSION_GOAL_META_KEY))
        if goal is not None and goal["status"] not in ("active", "blocked"):
            unchanged = f"The goal is already {goal['status']}."
            return None
        return _stage_pause(metadata, "user")

    # Chat can hold the Session lock through a Tool requesting the goal lock.
    async with sessions.write_lock(address), service._lock(address):
        run = (
            service._run_manager.active_run(
                agent_id=address.agent_id,
                session_id=address.session_id,
                project_id=address.project_id,
            )
            if clear
            else None
        )
        recorded = await sessions.run_async(
            sessions.mutate_metadata_with_note,
            address,
            mutate,
            expected_generation_id=generation_id,
            active_run_id=run.id if run else None,
        )
        if not recorded:
            return notice(unchanged)
        note, recorded_run_id = recorded
        if run is not None and recorded_run_id == run.id:
            emit_display_records(run, [note])
        service._cancel_deferred(address)
        service._notify(address, history=True)
    return notice("Goal cleared." if clear else "Goal paused. Resume it with /goal resume.")


async def resume_goal(
    service: GoalService, address: SessionAddress, context: CommandExecutionContext
) -> CommandOutcome:
    async with service._lock(address):
        goal = await service.goal(address)
        if goal is None:
            return notice(status_text(None))
        if goal["status"] == "active":
            return notice("The goal is already active.")

        resumed = {**goal, "status": "active", "turns": 0, "updated_at": _now()}
        resumed.pop("pause_reason", None)
        resumed.pop("status_run_id", None)
        resumed.pop("blocked_reason", None)
        event = GoalEvent("resumed")
        run = await _activate_command_goal(
            service,
            address,
            context,
            resumed,
            ChatMessage.note(GOAL_RESUMED_TEXT, goal_event=event),
        )
        service._cancel_deferred(address)
    if run is None:
        # The current Run continues the goal when it ends.
        recorded = await service._record(address, event)
        service._notify(address, history=recorded)
        return notice("Goal resumed. It continues after the current turn.")
    service._notify(address)
    return CommandOutcome(command="goal", runs=(CommandRun(role="primary", run=run),))


async def _activate_command_goal(
    service: GoalService,
    address: SessionAddress,
    context: CommandExecutionContext,
    goal: dict[str, Any],
    note: ChatMessage,
) -> Run | None:
    """Activate under the Goal lock, and restore the previous Goal if admission fails."""
    previous: dict[str, Any] = {}

    def activate(metadata: dict[str, Any]) -> None:
        if SESSION_GOAL_META_KEY in metadata:
            previous[SESSION_GOAL_META_KEY] = metadata[SESSION_GOAL_META_KEY]
        metadata[SESSION_GOAL_META_KEY] = goal

    def restore(metadata: dict[str, Any]) -> None:
        if metadata.get(SESSION_GOAL_META_KEY) == goal:
            metadata.pop(SESSION_GOAL_META_KEY)
            metadata.update(previous)

    await service._sessions.run_async(service._sessions.mutate_metadata, address, activate)
    if service._busy(address):
        return None
    try:
        return await _start_user_run(service, address, context, note)
    except Exception as error:
        # Ordinary contention leaves an active or queued Run to continue the
        # Goal; an admission guard or a failed preflight has no such successor.
        if isinstance(error, ActiveRunError) and not isinstance(error, RunAdmissionBlockedError):
            return None
        try:
            await service._sessions.run_async(service._sessions.mutate_metadata, address, restore)
        except Exception:
            _LOGGER.error(
                "Could not restore Goal after rejected Run admission (agent=%s session=%s)",
                address.agent_id,
                address.session_id,
                exc_info=True,
            )
        raise


async def _start_user_run(
    service: GoalService,
    address: SessionAddress,
    context: CommandExecutionContext,
    note: ChatMessage,
) -> Run:
    """A Run the user started with /goal; it does not count as an automatic turn.

    Its input is the command as the user wrote it, which the conversation
    shows as theirs; *note* tells the Model what the command did.
    """
    return await service._start_run(
        address,
        context.command_text,
        context.reply_surface,
        run_kind=RunKind.USER,
        internal=False,
        context_note=note,
        sender=context.sender,
    )


def status_text(goal: dict[str, Any] | None) -> str:
    if goal is None:
        return "This session has no goal. Set one with /goal <objective>."
    status = goal["status"]
    blocker = ""
    if status == "paused":
        reason = _PAUSE_STATUS_REASONS.get(str(goal.get("pause_reason")), "")
        label = f"paused ({reason})" if reason else "paused"
    elif status == "blocked":
        label = "blocked, waiting for your reply"
        blocked_reason = goal.get("blocked_reason")
        if isinstance(blocked_reason, str) and blocked_reason.strip():
            blocker = f"Blocked by: {blocked_reason.strip()}\n"
    else:
        label = status
    return (
        f"Goal ({label}): {goal['objective']}\n"
        f"{blocker}"
        f"Automatic turns: {goal.get('turns', 0)} of "
        f"{goal.get('max_turns', DEFAULT_GOAL_TURN_LIMIT)}."
    )


def notice(text: str) -> CommandOutcome:
    return CommandOutcome(command="goal", feedback=CommandFeedback(kind="notice", text=text))
