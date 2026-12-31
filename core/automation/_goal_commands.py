"""Parse /goal operations, update the Session and admit user turns."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from core.automation._goal_state import DEFAULT_GOAL_TURN_LIMIT, _goal, _now, _stage_pause
from core.chat.commands import CommandExecutionContext, CommandFeedback, CommandOutcome, CommandRun
from core.chat.events import record_display_note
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
        recorded = await service._record(
            address, event, note, generation_id=context.expected_generation_id
        )
        service._notify(address, history=recorded)
        return notice("Goal set. It starts after the current turn.")
    service._notify(address)
    return CommandOutcome(command="goal", runs=(CommandRun(role="primary", run=run),))


async def change_goal(
    service: GoalService, address: SessionAddress, context: CommandExecutionContext, action: str
) -> CommandOutcome:
    """Commit a manual change and its row together unless it starts a Run."""
    sessions = service._sessions
    generation_id = context.expected_generation_id
    assert generation_id is not None
    unchanged = status_text(None)

    def mutate(metadata: dict[str, Any]) -> ChatMessage | None:
        nonlocal unchanged
        if action == "clear":
            if metadata.pop(SESSION_GOAL_META_KEY, None) is None:
                return None
            return ChatMessage.note("", goal_event=GoalEvent("cleared"))
        goal = _goal(metadata.get(SESSION_GOAL_META_KEY))
        if action == "resume":
            if goal is None:
                return None
            if goal["status"] == "active":
                unchanged = "The goal is already active."
                return None
            metadata[SESSION_GOAL_META_KEY] = _resumed_goal(goal)
            return ChatMessage.note("", goal_event=GoalEvent("resumed"))
        if goal is not None and goal["status"] not in ("active", "blocked"):
            unchanged = f"The goal is already {goal['status']}."
            return None
        return _stage_pause(metadata, "user")

    # Chat can hold the Session lock through a Tool requesting the goal lock.
    async with sessions.write_lock(address), service._lock(address):
        if action != "resume" or service._busy(address):
            recorded = await record_display_note(
                sessions,
                service._run_manager,
                address,
                mutate,
                expected_generation_id=generation_id,
            )
            if not recorded:
                return notice(unchanged)
            service._cancel_deferred(address)
            service._notify(address, history=True)
            if action == "resume":
                return notice("Goal resumed. It continues after the current turn.")
            return notice(
                "Goal cleared."
                if action == "clear"
                else "Goal paused. Resume it with /goal resume."
            )

    # Do not hold the Session lock through Run preflight. If a Run wins
    # admission meanwhile, record the change alongside that Run.
    return await _resume_idle_goal(service, address, context)


def _resumed_goal(goal: dict[str, Any]) -> dict[str, Any]:
    resumed = {**goal, "status": "active", "turns": 0, "updated_at": _now()}
    resumed.pop("pause_reason", None)
    resumed.pop("status_run_id", None)
    resumed.pop("blocked_reason", None)
    return resumed


async def _resume_idle_goal(
    service: GoalService, address: SessionAddress, context: CommandExecutionContext
) -> CommandOutcome:
    async with service._lock(address):
        goal = await service.goal(address)
        if goal is None:
            return notice(status_text(None))
        if goal["status"] == "active":
            return notice("The goal is already active.")

        event = GoalEvent("resumed")
        run = await _activate_command_goal(
            service,
            address,
            context,
            _resumed_goal(goal),
            ChatMessage.note(GOAL_RESUMED_TEXT, goal_event=event),
        )
        service._cancel_deferred(address)
    if run is None:
        # The current Run continues the goal when it ends.
        recorded = await service._record(
            address, event, generation_id=context.expected_generation_id
        )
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

    await service._sessions.run_async(
        service._sessions.mutate_metadata,
        address,
        activate,
        expected_generation_id=context.expected_generation_id,
    )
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
            await service._sessions.run_async(
                service._sessions.mutate_metadata,
                address,
                restore,
                expected_generation_id=context.expected_generation_id,
            )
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
        generation_id=context.expected_generation_id,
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
