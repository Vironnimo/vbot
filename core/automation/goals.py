"""Session goals: the user's ``/goal`` and the automatic Runs that pursue it.

A goal lives in Session metadata (``SESSION_GOAL_META_KEY``). While it is
active, the end of every completed Run of its Session starts the next
automatic Run, until the Agent marks the goal complete, blocked or paused with
``update_goal``, or the kernel pauses it (a stop, a failed Run, the turn limit,
a Runtime restart or an Agent Takeover).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, cast
from weakref import WeakKeyDictionary, WeakValueDictionary

from core.automation import _goal_commands as _commands
from core.automation._goal_commands import (
    GOAL_RESUMED_TEXT as GOAL_RESUMED_TEXT,
)
from core.automation._goal_commands import (
    GOAL_SET_TEXT as GOAL_SET_TEXT,
)
from core.automation._goal_commands import (
    MAX_GOAL_TURN_LIMIT as MAX_GOAL_TURN_LIMIT,
)
from core.automation._goal_state import (
    DEFAULT_GOAL_TURN_LIMIT,
    GoalRestarts,
    PauseReason,
    _goal,
    _now,
    _pause_event,
    _pause_goal_metadata,
    _pause_note,
    _stage_pause,
)
from core.automation._goal_state import (
    GOAL_PAUSED_TEXT as GOAL_PAUSED_TEXT,
)
from core.chat import ReplySurface, reply_surface_from_note
from core.chat.commands import CommandExecutionContext, CommandOutcome
from core.chat.events import record_display_note
from core.chat.messages import REPLY_SURFACE_NOTE_PREFIX, ChatMessage, GoalEvent, MessageSender
from core.chat.wire_shaping import quote_external_value
from core.database import DatabaseUnavailableError
from core.runs import (
    ActiveRunError,
    ChatRunManager,
    Run,
    RunAdmissionBlockedError,
    RunKind,
    RunStatus,
)
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SessionAddress,
    SessionNotFoundError,
)
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.chat import ChatLoop
    from core.sessions import ChatSessionManager

_LOGGER = get_logger("automation.goals")

# What a goal row in the conversation reports (``GoalEvent.event``).
GoalEventKind = Literal[
    "set", "resumed", "reactivated", "turn", "blocked", "complete", "paused", "cleared"
]
AgentGoalStatus = Literal["complete", "blocked", "paused"]
MIN_BLOCKED_GOAL_TURNS = 3
# An automatic Run waits for running Sub-Agents and background commands whose
# result wakes the Session. A command that never ends, such as a dev server,
# would hold the goal forever, so the goal continues after this long anyway.
GOAL_WAIT_FALLBACK_SECONDS = 10 * 60
_GOAL_READ_RETRY_SECONDS = 30

# Agent-facing reminders (reasons: ``.vorch/domain-maps/automation/goals.md``).
GOAL_CONTINUE_TEXT = (
    "Goal: {objective}\nAutomatic turn: {turn}/{max_turns}\n\n"
    "Continue work on this goal in the same Session. Ground your next step in the "
    "current state of the work and relevant Tool results; earlier narration can be "
    "outdated. Make concrete progress and verify the result. Before claiming completion, "
    "gather evidence that the whole objective is achieved. Then mark the goal complete "
    "with update_goal. Otherwise, leave it active so the remaining work can continue in "
    "the next turn. Apply the status rules in update_goal when deciding whether to report "
    "a blocker."
)
GOAL_LAST_TURN_TEXT = (
    "This is the last automatic turn; after it, the goal pauses until the user resumes "
    "it. Take the next useful step, then tell the user what is done and what remains. "
    "Reaching the turn limit does not make the goal complete."
)


@dataclass(frozen=True)
class GoalUpdate:
    """What ``update_goal`` did: ``changed`` is False when the goal already had the status."""

    status: AgentGoalStatus
    changed: bool


class NoGoalError(LookupError):
    """The Session has no goal."""


class GoalOperationError(ValueError):
    """A refused goal operation, before any state changes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def goal_continuation_text(goal: dict[str, Any]) -> str:
    """Render one admitted automatic turn, quoting its objective as user data."""
    turns = int(goal.get("turns", 0))
    limit = int(goal.get("max_turns", DEFAULT_GOAL_TURN_LIMIT))
    text = GOAL_CONTINUE_TEXT.format(
        objective=quote_external_value(goal["objective"]), turn=turns, max_turns=limit
    )
    return f"{text}\n\n{GOAL_LAST_TURN_TEXT}" if turns >= limit else text


def _address(run: Run) -> SessionAddress:
    return SessionAddress(run.project_id, run.agent_id, run.session_id)


class GoalService:
    """Own Session goals: their state, the ``/goal`` command and automatic Runs."""

    def __init__(
        self,
        *,
        sessions: ChatSessionManager,
        run_manager: ChatRunManager,
        chat_loop: ChatLoop,
        work_pending: Callable[[SessionAddress], Awaitable[bool]] | None = None,
    ) -> None:
        self._sessions = sessions
        self._run_manager = run_manager
        self._chat_loop = chat_loop
        self._work_pending = work_pending
        self._work_failures = LoggedConditions()
        self._run_relay: Callable[[Run, ReplySurface], Awaitable[None]] | None = None
        self._changed_callbacks: list[Callable[[SessionAddress, bool], None]] = []
        # Automatic Runs: only they count against the limit and must make progress.
        self._deferred: dict[SessionAddress, asyncio.Task[None]] = {}
        self._pending_decisions: dict[SessionAddress, Run] = {}
        self._latest_runs: WeakValueDictionary[SessionAddress, Run] = WeakValueDictionary()
        # An internal Queue successor can own continuation before a completed
        # user reply had a chance to reactivate a blocked goal.
        self._pending_replies: WeakKeyDictionary[Run, tuple[str, str | None]] = WeakKeyDictionary()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._unobserve: Callable[[], None] | None = None
        self._closed = False
        self._restarts = GoalRestarts(self)
        # State transitions and automatic admission share one Session boundary.
        self._locks: WeakValueDictionary[SessionAddress, asyncio.Lock] = WeakValueDictionary()
        self._automatic_runs: WeakValueDictionary[SessionAddress, Run] = WeakValueDictionary()

    # -- Wiring ------------------------------------------------------------------

    def install(self) -> None:
        """Observe every Run, so the end of one in a Session with a goal is decided."""
        self._unobserve = self._run_manager.add_run_started_callback(self._run_started)

    def set_run_relay(self, relay: Callable[[Run, ReplySurface], Awaitable[None]] | None) -> None:
        """Route automatic Runs of a Channel conversation back to that conversation."""
        self._run_relay = relay

    def add_changed_callback(
        self, callback: Callable[[SessionAddress, bool], None]
    ) -> Callable[[], None]:
        """Call *callback* with the Session whenever its goal changes.

        The flag is True when the change separately appended a goal row to
        History, including one delivered to the active Run.
        """
        self._changed_callbacks.append(callback)

        def remove() -> None:
            if callback in self._changed_callbacks:
                self._changed_callbacks.remove(callback)

        return remove

    def pause_after_restart(self, *, skip_addresses: Collection[SessionAddress] = ()) -> int:
        """Pause every goal a previous Runtime left active, except *skip_addresses*. Blocking."""
        return self._restarts.pause_all(skip_addresses=skip_addresses)

    async def continue_after_restart(self, address: SessionAddress, *, generation_id: str) -> None:
        """Start the next automatic turn for an active goal kept alive across restart."""
        if self._closed:
            return
        _, metadata = await self._sessions.get_with_metadata_async(
            address, expected_generation_id=generation_id
        )
        goal = _goal(metadata.get(SESSION_GOAL_META_KEY))
        if goal is None or goal["status"] != "active":
            return
        if int(goal.get("turns", 0)) >= int(goal.get("max_turns", DEFAULT_GOAL_TURN_LIMIT)):
            await self._pause(address, "limit", expected=goal, generation_id=generation_id)
            return
        await self._continue(address, ended=None, generation_id=generation_id)

    async def pause_after_failed_resume(
        self, address: SessionAddress, *, generation_id: str
    ) -> None:
        """Pause an active goal whose Auto-Resume Run failed to start."""
        if self._closed:
            return
        await self._pause(address, "run_failed", generation_id=generation_id)

    async def aclose(self) -> None:
        self._closed = True
        if self._unobserve is not None:
            self._unobserve()
            self._unobserve = None
        tasks = [*self._tasks, *self._deferred.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._deferred.clear()
        self._pending_decisions.clear()

    # -- Queries -----------------------------------------------------------------

    async def goal(self, address: SessionAddress) -> dict[str, Any] | None:
        """The Session's goal as stored, or ``None``."""
        return _goal(await self._sessions.metadata_value_async(address, SESSION_GOAL_META_KEY))

    # -- Transitions ---------------------------------------------------------------

    async def update_from_agent(
        self,
        address: SessionAddress,
        status: AgentGoalStatus,
        *,
        run_id: str,
        blocked_reason: str | None = None,
    ) -> GoalUpdate:
        """Apply the Agent's ``update_goal`` call. Raises ``NoGoalError`` without a goal."""
        await self._restarts.finish(address)
        outcome: dict[str, bool] = {}

        def mutate(metadata: dict[str, Any]) -> None:
            goal = _goal(metadata.get(SESSION_GOAL_META_KEY))
            if goal is None:
                outcome["missing"] = True
                return
            if goal["status"] == status:
                outcome["changed"] = False
                return
            if goal["status"] == "complete":
                raise GoalOperationError(
                    "goal_complete",
                    "Nothing was changed. This goal is already complete. "
                    "The user can reopen it with /goal resume.",
                )
            if status == "blocked":
                if goal["status"] == "paused":
                    raise GoalOperationError(
                        "goal_paused",
                        "Nothing was changed. This goal is paused. It stays paused until "
                        "the user resumes it with /goal resume.",
                    )
                if int(goal.get("turns", 0)) < MIN_BLOCKED_GOAL_TURNS:
                    raise GoalOperationError(
                        "goal_blocked_too_early",
                        "Nothing was changed. blocked requires at least "
                        f"{MIN_BLOCKED_GOAL_TURNS} automatic turns; this goal has reached "
                        f"{int(goal.get('turns', 0))}. Leave it active and continue with the "
                        "next useful step.",
                    )
                if not isinstance(blocked_reason, str) or not blocked_reason.strip():
                    raise GoalOperationError(
                        "invalid_arguments",
                        "Nothing was changed. Set blocked_reason to the condition preventing "
                        "further progress when marking a goal blocked.",
                    )
            goal = {**goal, "status": status, "status_run_id": run_id, "updated_at": _now()}
            if status == "blocked":
                goal["blocked_reason"] = cast(str, blocked_reason).strip()
            else:
                goal.pop("blocked_reason", None)
            if status == "paused":
                goal["pause_reason"] = "agent"
            else:
                goal.pop("pause_reason", None)
            metadata[SESSION_GOAL_META_KEY] = goal
            outcome["changed"] = True

        async with self._lock(address):
            await self._sessions.run_async(self._sessions.mutate_metadata, address, mutate)
        if outcome.get("missing"):
            raise NoGoalError(address.session_id)
        changed = outcome.get("changed", False)
        if changed:
            if current := self._latest_runs.get(address):
                self._pending_replies.pop(current, None)
            self._notify(address)
        return GoalUpdate(status=status, changed=changed)

    async def pause_for_stop(self, address: SessionAddress) -> bool:
        """Pause an active or blocked goal because the user stopped work; True if it changed."""
        async with self._lock(address):
            previous = await self._sessions.run_async(self._pause_metadata, address, "stop")
            # Stop's initial Run lookup can precede an automatic admission that
            # already holds this lock. Include only that Goal Run, never queued input.
            active = self._run_manager.active_run(
                agent_id=address.agent_id,
                session_id=address.session_id,
                project_id=address.project_id,
            )
            if active is not None and active is self._automatic_runs.get(address):
                active.request_cancel(reason="user", initiator="goal_stop")
        return await self._record_pause(address, "stop", previous)

    @staticmethod
    def stage_takeover_pause(metadata: dict[str, Any]) -> ChatMessage | None:
        """Stage a Goal pause and its history alongside the Session move."""
        return _stage_pause(metadata, "takeover")

    def takeover_committed(
        self, source: SessionAddress, target: SessionAddress, *, paused: bool
    ) -> None:
        self._cancel_deferred(source)
        if paused:
            self._cancel_deferred(target)
            self._paused(target, "takeover", recorded=True)

    async def _pause(
        self,
        address: SessionAddress,
        reason: PauseReason,
        *,
        expected: dict[str, Any] | None = None,
        generation_id: str | None = None,
    ) -> bool:
        """Pause an open goal, write its note and announce the change."""
        async with self._lock(address):
            previous = await self._sessions.run_async(
                self._pause_metadata, address, reason, expected, generation_id=generation_id
            )
        return await self._record_pause(address, reason, previous, generation_id=generation_id)

    async def _record_pause(
        self,
        address: SessionAddress,
        reason: PauseReason,
        previous: dict[str, Any] | None,
        *,
        generation_id: str | None = None,
    ) -> bool:
        # A Tool may hold the Session append lock while changing goal metadata.
        # Never wait for that append lock while holding the goal admission lock.
        if previous is None:
            return False
        # A resume can install a new fallback while this pause waits for History.
        self._cancel_deferred(address)
        recorded = await self._record(
            address,
            _pause_event(reason, previous),
            _pause_note(reason, previous) or "",
            generation_id=generation_id,
        )
        self._paused(address, reason, recorded=recorded)
        return True

    async def _record(
        self,
        address: SessionAddress,
        event: GoalEvent,
        text: str = "",
        *,
        generation_id: str | None = None,
    ) -> bool:
        """Append a goal row to the History; *text*, if any, is what the Model reads.

        Returns whether the row was written; a failure is logged, since the goal
        change itself already happened.
        """
        try:
            async with self._sessions.write_lock(address):
                session = await self._sessions.get_async(address)
                if generation_id is not None and session.generation_id != generation_id:
                    return False
                assert session.generation_id is not None
                return await record_display_note(
                    self._sessions,
                    self._run_manager,
                    address,
                    lambda _: ChatMessage.note(text, goal_event=event),
                    expected_generation_id=session.generation_id,
                )
        except Exception:
            _LOGGER.warning(
                "Could not record a goal change (agent=%s session=%s event=%s)",
                address.agent_id,
                address.session_id,
                event.event,
                exc_info=True,
            )
            return False

    def _pause_metadata(
        self,
        address: SessionAddress,
        reason: PauseReason,
        expected: dict[str, Any] | None = None,
        *,
        generation_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Pause an open goal in metadata; returns the goal before, or ``None``. Blocking."""
        previous: dict[str, Any] | None = None

        def mutate(metadata: dict[str, Any]) -> None:
            nonlocal previous
            if expected is not None and metadata.get(SESSION_GOAL_META_KEY) != expected:
                return
            previous = _pause_goal_metadata(metadata, reason)

        self._sessions.mutate_metadata(address, mutate, expected_generation_id=generation_id)
        return previous

    def _paused(self, address: SessionAddress, reason: PauseReason, *, recorded: bool) -> None:
        _LOGGER.info(
            "Goal paused (agent=%s session=%s reason=%s)",
            address.agent_id,
            address.session_id,
            reason,
        )
        self._notify(address, history=recorded)

    # -- /goal -------------------------------------------------------------------

    async def execute_command(
        self, context: CommandExecutionContext, argument: str | None
    ) -> CommandOutcome:
        """Run one ``/goal`` command for the context's Session."""
        address = SessionAddress(context.project_id, context.agent_id, context.session_id)
        await self._restarts.finish(address)
        text = (argument or "").strip()
        word = text.casefold()
        if not text:
            return _commands.notice(_commands.status_text(await self.goal(address)))
        if context.expected_generation_id is None:
            session = await self._sessions.get_async(address)
            context = replace(context, expected_generation_id=session.generation_id)
        if word in ("pause", "clear", "resume"):
            return await settle_before_cancelling(
                _commands.change_goal(self, address, context, word)
            )
        return await settle_before_cancelling(_commands.set_goal(self, address, context, text))

    # -- Run observation -----------------------------------------------------------

    def _take_reply(self, run: Run) -> str | None:
        """Resolve inherited replies only once this Run's generation is final."""
        reply = self._pending_replies.pop(run, None)
        if reply is None:
            return None
        reply_id, generation = reply
        if reply_id != run.id and generation != run.session_generation_id:
            return None
        return reply_id

    def _run_started(self, run: Run) -> None:
        address = _address(run)
        previous = self._latest_runs.get(address)
        if previous is not None and (reply_id := self._take_reply(previous)):
            self._pending_replies[run] = (reply_id, previous.session_generation_id)
        self._latest_runs[address] = run
        # A later message supersedes a continuation, never an outstanding failure pause.
        pending = self._pending_decisions.get(address)
        if pending is None or pending.status == RunStatus.COMPLETED:
            self._cancel_deferred(address)

        async def finished(status: RunStatus) -> None:
            if self._closed:
                return
            # Reserve a failure before the Session is released. A new goal can
            # supersede it even before the first metadata read; queued work cannot.
            failure = status != RunStatus.COMPLETED
            if failure:
                self._pending_replies.pop(run, None)
                self._pending_decisions.setdefault(address, run)
            elif run.run_kind in (RunKind.USER, RunKind.CHANNEL) and not run.internal:
                # Terminal History may supply the generation after this observer.
                self._pending_replies[run] = (run.id, None)
            self._spawn(lambda: self._after_run(run, pending_required=failure))

        run.add_completion_observer(finished)

    async def _after_run(self, run: Run, *, pending_required: bool = False) -> None:
        address = _address(run)
        # Status and cancel_reason on the Run are the facts decided here.
        with contextlib.suppress(Exception):
            await run.wait()
        status = run.status
        generation_id = run.session_generation_id
        expected_pending = run if pending_required else None
        # An old failure can reserve this address through a storage outage.
        # Once the latest Run's generation is known it owns its own decision.
        pending = self._pending_decisions.get(address)
        if (
            pending is not None
            and generation_id is not None
            and pending.session_generation_id not in (None, generation_id)
            and self._latest_runs.get(address) is run
        ):
            self._cancel_deferred(address)
            if pending_required:
                self._pending_decisions[address] = run
        try:
            await self._restarts.finish(address)
            async with self._lock(address):
                if self._pending_decisions.get(address) is not expected_pending:
                    # Superseded decision or an earlier failure still owns the pause.
                    return
                if pending_required and generation_id is not None:
                    session = await self._sessions.get_async(address)
                    if session.generation_id != generation_id:
                        if self._pending_decisions.get(address) is run:
                            self._cancel_deferred(address)
                        return
                goal = await self.goal(address)
                if self._pending_decisions.get(address) is not expected_pending:
                    return
        except SessionNotFoundError:
            if self._pending_decisions.get(address) is run:
                self._cancel_deferred(address)
            return
        except DatabaseUnavailableError, OSError:
            if self._pending_decisions.get(address) is not expected_pending:
                return
            # The Queue may have started a successor before our first read even
            # began. Its outcome now owns continuation, including a failure pause.
            if status == RunStatus.COMPLETED and self._latest_runs.get(address) is not run:
                return
            if self._work_failures.started(("goal", address), "read"):
                _LOGGER.warning(
                    "Goal decision deferred after a Session read failure (run=%s)", run.id
                )
            self._pending_decisions[address] = run
            self._defer(address, generation_id=generation_id, retry_read=True)
            return
        except BaseException:
            # A failed check has no retry task to release this reservation.
            if self._pending_decisions.get(address) is run:
                self._pending_decisions.pop(address)
            raise
        if self._work_failures.ended(("goal", address)):
            _LOGGER.info("Goal metadata recovered (run=%s)", run.id)
        if pending_required:
            self._pending_decisions.pop(address, None)
        if goal is None or self._closed:
            self._pending_replies.pop(run, None)
            return
        if _set_by_agent(run, goal):
            # The Agent's update_goal in this Run; its row follows the Run.
            reason = "agent" if goal["status"] == "paused" else None
            event = GoalEvent(cast(GoalEventKind, goal["status"]), reason=reason)
            self._notify(
                address, history=await self._record(address, event, generation_id=generation_id)
            )
        if status == RunStatus.CANCELLED:
            if run.cancel_reason != "shutdown":
                await self._pause(address, "stop", expected=goal, generation_id=generation_id)
            return
        if status != RunStatus.COMPLETED:
            if goal["status"] != "blocked":
                await self._pause(address, "run_failed", expected=goal, generation_id=generation_id)
                return
            # A failure cannot pause an already blocked goal. A reply can
            # have finished while this failure reserved the decision.
            successor = self._latest_runs.get(address)
            if (
                successor is None
                or successor.status != RunStatus.COMPLETED
                or successor.session_generation_id != generation_id
            ):
                return
            run = successor
        elif self._latest_runs.get(address) is not run:
            return
        reply_id = self._take_reply(run)
        if goal["status"] == "blocked":
            if reply_id is None or goal.get("status_run_id") == reply_id:
                return
            if not await self._reactivate(address, expected=goal, generation_id=generation_id):
                return
            goal = {**goal, "status": "active", "turns": 0}
        if goal["status"] != "active":
            return
        if int(goal.get("turns", 0)) >= int(goal.get("max_turns", DEFAULT_GOAL_TURN_LIMIT)):
            await self._pause(address, "limit", expected=goal, generation_id=generation_id)
            return
        await self._continue(address, ended=run, generation_id=generation_id)

    async def _reactivate(
        self, address: SessionAddress, *, expected: dict[str, Any], generation_id: str | None
    ) -> bool:
        """The user answered a blocked goal: it is active again with a new count."""
        changed: dict[str, bool] = {}

        def mutate(metadata: dict[str, Any]) -> None:
            current = _goal(metadata.get(SESSION_GOAL_META_KEY))
            if current is None or current != expected:
                return
            active = {**current, "status": "active", "turns": 0, "updated_at": _now()}
            active.pop("status_run_id", None)
            active.pop("blocked_reason", None)
            metadata[SESSION_GOAL_META_KEY] = active
            changed["goal"] = True

        async with self._lock(address):
            await self._sessions.run_async(
                self._sessions.mutate_metadata,
                address,
                mutate,
                expected_generation_id=generation_id,
            )
        if changed:
            recorded = await self._record(
                address, GoalEvent("reactivated"), generation_id=generation_id
            )
            self._notify(address, history=recorded)
        return bool(changed)

    async def _continue(
        self,
        address: SessionAddress,
        *,
        ended: Run | None,
        generation_id: str | None,
        wait_for_work: bool = True,
    ) -> None:
        """Start the next automatic Run when nothing else is waiting for the Session."""
        if self._closed or self._queued(address):
            # Queued input goes first; its Run's end decides again.
            return
        if wait_for_work and self._work_pending is not None:
            try:
                pending = await self._work_pending(address)
            except Exception as error:
                if self._work_failures.started(address, type(error).__name__):
                    _LOGGER.warning(
                        "Goal pending work unavailable; continuation deferred "
                        "(agent=%s session=%s cause=%s)",
                        address.agent_id,
                        address.session_id,
                        type(error).__name__,
                        exc_info=True,
                    )
                self._defer(address, generation_id=generation_id)
                return
            if self._work_failures.ended(address):
                _LOGGER.info(
                    "Goal pending work recovered (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                )
            if pending:
                self._defer(address, generation_id=generation_id)
                return
        try:
            reply_surface = await self._latest_reply_surface(address)
        except SessionNotFoundError:
            return
        except Exception as error:
            if self._work_failures.started(("surface", address), type(error).__name__):
                _LOGGER.warning(
                    "Cannot read goal reply surface; retrying (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )
            self._defer(address, generation_id=generation_id, retry_read=True)
            return
        self._work_failures.ended(("surface", address))
        async with self._lock(address):
            run, paused = await self._admit_continuation(
                address, ended, reply_surface, generation_id
            )
        if paused is not None:
            await self._record_pause(address, "run_failed", paused, generation_id=generation_id)
        if run is None:
            return
        self._notify(address)
        relay = self._run_relay
        if reply_surface is not None and reply_surface.kind == "channel" and relay is not None:
            # A Channel relay can wait for the whole Run and a reconnect. Other
            # Sessions must finish restart admission independently of delivery.
            async def deliver() -> None:
                try:
                    await relay(run, reply_surface)
                except Exception:
                    _LOGGER.error(
                        "Goal Run relay failed (agent=%s session=%s)",
                        address.agent_id,
                        address.session_id,
                        exc_info=True,
                    )

            self._spawn(deliver)

    async def _admit_continuation(
        self,
        address: SessionAddress,
        ended: Run | None,
        reply_surface: ReplySurface | None,
        generation_id: str | None,
    ) -> tuple[Run | None, dict[str, Any] | None]:
        """Count and admit under the same lock as every live goal state transition."""
        if (
            self._closed
            or self._queued(address)
            or (ended is not None and self._latest_runs.get(address) is not ended)
        ):
            return None, None
        turn: dict[str, Any] = {}

        def count(metadata: dict[str, Any]) -> None:
            current = _goal(metadata.get(SESSION_GOAL_META_KEY))
            if current is None or current["status"] != "active":
                return
            turns = int(current.get("turns", 0)) + 1
            turn.update(current, turns=turns, updated_at=_now())
            metadata[SESSION_GOAL_META_KEY] = turn

        try:
            await self._sessions.run_async(
                self._sessions.mutate_metadata, address, count, expected_generation_id=generation_id
            )
        except asyncio.CancelledError:
            if turn:
                await settle_before_cancelling(self._uncount(address, turn, generation_id))
            raise
        if not turn:
            return None, None
        message = goal_continuation_text(turn)
        row = ChatMessage.note(
            "",
            goal_event=GoalEvent(
                "turn",
                turn=turn["turns"],
                max_turns=int(turn.get("max_turns", DEFAULT_GOAL_TURN_LIMIT)),
            ),
        )
        run = None
        while run is None:
            try:
                run = await self._start_run(
                    address,
                    message,
                    reply_surface,
                    run_kind=RunKind.SYSTEM,
                    internal=True,
                    context_note=row,
                    generation_id=generation_id,
                )
            except asyncio.CancelledError:
                await settle_before_cancelling(self._uncount(address, turn, generation_id))
                raise
            except Exception as error:
                if isinstance(error, ActiveRunError) and not isinstance(
                    error, RunAdmissionBlockedError
                ):
                    active = self._run_manager.active_run(
                        agent_id=address.agent_id,
                        session_id=address.session_id,
                        project_id=address.project_id,
                    )
                    if active is not None and active is ended:
                        # The ended Run has not released the Session yet.
                        await asyncio.sleep(0)
                        continue
                    # Another Run won the Session; its end decides again.
                    await self._uncount(address, turn, generation_id)
                    return None, None
                # A lifecycle guard refuses admission without installing a successor.
                _LOGGER.warning(
                    "Goal Run start failed (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )
                await self._uncount(address, turn, generation_id)
                previous = await self._sessions.run_async(
                    self._pause_metadata, address, "run_failed", generation_id=generation_id
                )
                return None, previous
        self._automatic_runs[address] = run
        return run, None

    async def _uncount(
        self, address: SessionAddress, counted: dict[str, Any], generation_id: str | None
    ) -> None:
        def mutate(metadata: dict[str, Any]) -> None:
            if metadata.get(SESSION_GOAL_META_KEY) == counted:
                metadata[SESSION_GOAL_META_KEY] = {
                    **counted,
                    "turns": int(counted["turns"]) - 1,
                }

        await self._sessions.run_async(
            self._sessions.mutate_metadata, address, mutate, expected_generation_id=generation_id
        )

    def _defer(
        self, address: SessionAddress, *, generation_id: str | None, retry_read: bool = False
    ) -> None:
        """Recheck an unreadable Session, or let pending work wake it before the fallback."""
        if address in self._deferred:
            return

        async def fallback() -> None:
            try:
                await _sleep(_GOAL_READ_RETRY_SECONDS if retry_read else GOAL_WAIT_FALLBACK_SECONDS)
                task = asyncio.current_task()
                if task is None or self._deferred.get(address) is not task:
                    return
                del self._deferred[address]
                # It is now deciding and may be preparing a Run. Shutdown
                # still owns it after it leaves the waiting-work index.
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                if ended := self._pending_decisions.get(address):
                    await self._after_run(ended, pending_required=True)
                    return
                try:
                    goal = await self.goal(address)
                except DatabaseUnavailableError, OSError:
                    self._defer(address, generation_id=generation_id, retry_read=True)
                    return
                if goal is None or goal["status"] != "active" or self._busy(address):
                    return
                await self._continue(
                    address, ended=None, generation_id=generation_id, wait_for_work=retry_read
                )
            except asyncio.CancelledError:
                raise
            except SessionNotFoundError:
                return
            except Exception:
                _LOGGER.error(
                    "Goal wait failed (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )

        self._deferred[address] = asyncio.get_running_loop().create_task(fallback())

    def _cancel_deferred(self, address: SessionAddress) -> None:
        self._pending_decisions.pop(address, None)
        task = self._deferred.pop(address, None)
        if task is not None and task is not _current_task():
            task.cancel()

    # -- Run starts ----------------------------------------------------------------

    async def _start_run(
        self,
        address: SessionAddress,
        content: str,
        reply_surface: ReplySurface | None,
        *,
        run_kind: RunKind,
        internal: bool,
        context_note: ChatMessage,
        sender: MessageSender | None = None,
        generation_id: str | None = None,
    ) -> Run:
        return await self._chat_loop.start_run(
            address.agent_id,
            content,
            session_id=address.session_id,
            internal=internal,
            sender=sender,
            reply_surface=reply_surface,
            project_id=address.project_id,
            run_kind=run_kind,
            context_note=context_note,
            expected_session_generation_id=generation_id,
        )

    async def _latest_reply_surface(self, address: SessionAddress) -> ReplySurface | None:
        session = await self._sessions.get_async(address)
        message = await session.latest_note_async(REPLY_SURFACE_NOTE_PREFIX)
        return None if message is None else reply_surface_from_note(message)

    # -- Helpers -------------------------------------------------------------------

    def _lock(self, address: SessionAddress) -> asyncio.Lock:
        lock = self._locks.get(address)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[address] = lock
        return lock

    def _busy(self, address: SessionAddress) -> bool:
        return self._run_manager.has_activity_for_session(
            address.agent_id, address.session_id, project_id=address.project_id
        )

    def _queued(self, address: SessionAddress) -> bool:
        return bool(
            self._run_manager.list_queued(
                address.agent_id, address.session_id, project_id=address.project_id
            )
        )

    def _notify(self, address: SessionAddress, *, history: bool = False) -> None:
        for callback in list(self._changed_callbacks):
            try:
                callback(address, history)
            except Exception:
                _LOGGER.warning("Goal change callback failed", exc_info=True)

    def _spawn(self, operation: Callable[[], Awaitable[None]]) -> None:
        if self._closed:
            return

        async def guarded() -> None:
            try:
                await operation()
            except asyncio.CancelledError:
                raise
            except SessionNotFoundError:
                return
            except Exception:
                _LOGGER.error("Goal decision after a Run failed", exc_info=True)

        task = asyncio.get_running_loop().create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


def _set_by_agent(run: Run, goal: dict[str, Any]) -> bool:
    """The goal still has the status the Agent's update_goal in *run* gave it."""
    if goal.get("status_run_id") != run.id:
        return False
    return goal["status"] in ("complete", "blocked") or (
        goal["status"] == "paused" and goal.get("pause_reason") == "agent"
    )


def _current_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


# Tests patch this seam instead of the process-wide ``asyncio.sleep``.
_sleep = asyncio.sleep
