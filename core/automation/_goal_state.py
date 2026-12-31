"""Session Goal metadata, atomic pause rows and restart recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from core.chat.events import record_display_note
from core.chat.messages import ChatMessage, GoalEvent
from core.database import DatabaseUnavailableError
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SessionAddress,
    SessionNotFoundError,
)
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.automation.goals import GoalService

_LOGGER = get_logger("automation.goals")

PauseReason = Literal["user", "stop", "limit", "run_failed", "restart", "takeover", "agent"]

DEFAULT_GOAL_TURN_LIMIT = 30
GOAL_PAUSED_TEXT = "The goal was paused because {reason}. The user can resume it with /goal resume."
_PAUSE_NOTE_REASONS: dict[str, str] = {
    "stop": "the user stopped your turn",
    "run_failed": "your turn failed",
    "limit": "it reached its limit of {limit} automatic turns",
    "restart": "vBot restarted",
    "takeover": "the session moved to another Agent",
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _goal(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not isinstance(value.get("objective"), str):
        return None
    if value.get("status") not in ("active", "paused", "blocked", "complete"):
        return None
    return value


def _pause_goal_metadata(metadata: dict[str, Any], reason: PauseReason) -> dict[str, Any] | None:
    # Blocked waits for the user anyway; only work in progress fails or runs out.
    pausable = (
        ("active",) if reason in ("run_failed", "limit", "restart") else ("active", "blocked")
    )
    goal = _goal(metadata.get(SESSION_GOAL_META_KEY))
    if goal is None or goal["status"] not in pausable:
        return None
    metadata[SESSION_GOAL_META_KEY] = {
        **goal,
        "status": "paused",
        "pause_reason": reason,
        "updated_at": _now(),
    }
    return goal


def _stage_pause(metadata: dict[str, Any], reason: PauseReason) -> ChatMessage | None:
    previous = _pause_goal_metadata(metadata, reason)
    if previous is None:
        return None
    return ChatMessage.note(
        _pause_note(reason, previous) or "", goal_event=_pause_event(reason, previous)
    )


def _pause_event(reason: PauseReason, goal: dict[str, Any]) -> GoalEvent:
    """The conversation row of a pause; a limit names the number of turns."""
    limit = goal.get("max_turns") if reason == "limit" else None
    return GoalEvent(
        "paused", reason=reason, max_turns=limit if isinstance(limit, int) and limit > 0 else None
    )


def _pause_note(reason: PauseReason, goal: dict[str, Any]) -> str | None:
    """The reminder for a pause the Agent did not cause; the user's own pause has none."""
    note = _PAUSE_NOTE_REASONS.get(reason)
    if note is None:
        return None
    limit = goal.get("max_turns", DEFAULT_GOAL_TURN_LIMIT)
    return GOAL_PAUSED_TEXT.format(reason=note.format(limit=limit))


class GoalRestarts:
    """Remember deferred startup pauses by Session generation until they commit."""

    def __init__(self, service: GoalService) -> None:
        self._service = service
        self._restart_pauses: set[str] | None = set()
        self._restart_skip: frozenset[str] = frozenset()
        self._restart_scan_lock = asyncio.Lock()

    def pause_all(self, *, skip_addresses: Collection[SessionAddress] = ()) -> int:
        """Pause every goal a previous Runtime left active, except *skip_addresses*. Blocking."""
        try:
            addresses = self._active_goal_addresses()
        except DatabaseUnavailableError as error:
            # Runtime initializes this live identity view before recovery. A
            # moved Session must keep its exemption even if the scan runs late.
            skipped = self._service._sessions.live_generations().lookup(tuple(skip_addresses))
            self._restart_skip = frozenset(g for g in skipped if g is not None)
            self._restart_pauses = None
            _LOGGER.warning("Restart goal scan deferred until goal processing resumes: %s", error)
            return 0
        skip = frozenset(skip_addresses)
        self._restart_pauses = set()
        paused = 0
        for address, generation_id in addresses.items():
            if address in skip:
                continue
            try:
                if self._pause_restart_goal(address, generation_id):
                    self._restart_paused(address)
                    paused += 1
            except Exception:
                self._restart_pauses.add(generation_id)
                _LOGGER.warning(
                    "Could not pause a goal after restart (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )
        return paused

    def _active_goal_addresses(self) -> dict[SessionAddress, str]:
        return self._service._sessions.live_addresses_with_metadata_field(
            SESSION_GOAL_META_KEY, "status", "active"
        )

    async def finish(self, address: SessionAddress) -> None:
        """Finish a deferred startup pause before this Session can change or continue a goal."""
        if self._restart_pauses is None:
            async with self._restart_scan_lock:
                if self._restart_pauses is None:
                    active = await self._service._sessions.run_async(self._active_goal_addresses)
                    self._restart_pauses = set(active.values()).difference(self._restart_skip)
                    self._restart_skip = frozenset()
                    _LOGGER.info(
                        "Restart goal scan recovered (goals=%d)", len(self._restart_pauses)
                    )
        if not self._restart_pauses:
            return
        try:
            generation_id = (await self._service._sessions.get_async(address)).generation_id
        except SessionNotFoundError:
            return
        if generation_id is None or generation_id not in self._restart_pauses:
            return
        # A Tool can already hold the Session lock while requesting a goal
        # change. Always acquire that lock before the goal admission lock.
        async with self._service._sessions.write_lock(address), self._service._lock(address):
            if generation_id not in self._restart_pauses:
                return
            try:
                paused = await record_display_note(
                    self._service._sessions,
                    self._service._run_manager,
                    address,
                    lambda metadata: _stage_pause(metadata, "restart"),
                    expected_generation_id=generation_id,
                )
            except SessionNotFoundError:
                # The target moved again. It can still retry at its new address.
                return
            self._restart_pauses.remove(generation_id)
            if paused:
                self._restart_paused(address)

    def _pause_restart_goal(self, address: SessionAddress, generation_id: str) -> bool:
        """Commit the pause and its History row in the same generation. Blocking."""
        recorded = self._service._sessions.mutate_metadata_with_note(
            address,
            lambda metadata: _stage_pause(metadata, "restart"),
            expected_generation_id=generation_id,
        )
        return recorded is not None

    def _restart_paused(self, address: SessionAddress) -> None:
        self._service._cancel_deferred(address)
        self._service._paused(address, "restart", recorded=True)
