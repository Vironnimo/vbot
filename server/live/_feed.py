"""Feed Session outcomes and blockers from the server event bus into one Live call."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from core.model_tasks.live import LiveRunNotice
from core.projects import format_agent_address
from core.runs import RUN_AGENT_ACTIVITY_FIELD
from core.utils.workers import cancel_and_wait
from server.events import (
    PERMISSIONS_APPROVALS_EVENT,
    RUN_CANCELLED_SERVER_EVENT,
    RUN_COMPLETED_SERVER_EVENT,
    RUN_FAILED_SERVER_EVENT,
    RUN_INTERRUPTED_SERVER_EVENT,
    SESSION_ACTIVITY_CHANGED_EVENT,
    ServerEventBus,
)
from server.live._context import RpcInvoker
from server.rpc.errors import RpcError

JsonObject = dict[str, Any]
_Target = tuple[str, str]  # Formatted Agent address and Session id.

_LOGGER = logging.getLogger("vbot.server.live")

_RUN_OUTCOMES = {
    RUN_COMPLETED_SERVER_EVENT: "completed",
    RUN_FAILED_SERVER_EVENT: "failed",
    RUN_INTERRUPTED_SERVER_EVENT: "interrupted",
    RUN_CANCELLED_SERVER_EVENT: "cancelled",
}
_SEEN_RUN_LIMIT = 2_000
_PENDING_LIMIT = 100


@dataclass(frozen=True)
class _PendingNotice:
    kind: str
    run_id: str
    target: _Target
    generation: str | None
    approval_id: str = ""
    work_span: str | None = None
    terminal_sequence: int | None = None


def _target(payload: JsonObject) -> _Target | None:
    agent_id = payload.get("agent_id")
    project_id = payload.get("project_id")
    session_id = payload.get("session_id")
    if not isinstance(agent_id, str) or not agent_id:
        return None
    if project_id is not None and not isinstance(project_id, str):
        return None
    if not isinstance(session_id, str) or not session_id:
        return None
    return format_agent_address(agent_id, project_id or None), session_id


def pending_approvals(snapshot: JsonObject, target: _Target) -> dict[str, str]:
    """Approval ids and Run ids for this Session and its Sub-Agents.

    Both the initial work context and later notices need the same scope.
    Keep Tool arguments, grant details and child Session ids out of both.
    """
    pending = {}
    for request in snapshot.get("requests") or ():
        if not isinstance(request, dict):
            continue
        if _target(request) != target and not any(
            _target(ancestor) == target
            for ancestor in request.get("ancestors") or ()
            if isinstance(ancestor, dict)
        ):
            continue
        approval_id = request.get("id")
        run_id = request.get("run_id")
        if not isinstance(approval_id, str) or not approval_id:
            continue
        if isinstance(run_id, str) and run_id:
            pending[approval_id] = run_id
    return pending


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class LiveRunFeed:
    """Announce failures immediately and success once Session activity confirms idle.

    An operator follows all Sessions. A bound call supplies a live focus and
    follows only that Session, or none while it has no work target. Never
    load a result outside the focus or forward one after the focus moves.
    """

    def __init__(
        self,
        *,
        events: ServerEventBus,
        rpc: RpcInvoker,
        announce: Callable[[LiveRunNotice], None],
        describe_session: Callable[[str, str], str],
        report_failure: Callable[[], None],
        started_at: datetime,
        after_sequence: int,
        focus: Callable[[], _Target | None] | None = None,
        focus_generation: Callable[[], str] | None = None,
        validate_focus: Callable[[], Awaitable[bool]] | None = None,
        approvals_snapshot: Callable[[], JsonObject] | None = None,
    ) -> None:
        self._events = events
        self._rpc = rpc
        self._announce = announce
        self._describe_session = describe_session
        self._report_failure = report_failure
        self._started_at = started_at
        self._after_sequence = after_sequence
        self._focus = focus
        self._focus_generation = focus_generation
        self._validate_focus = validate_focus
        self._approvals_snapshot = approvals_snapshot
        self._approval_focus: tuple[_Target | None, str | None] | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._outcomes: OrderedDict[_Target, _PendingNotice] = OrderedDict()
        self._approvals: set[str] = set()
        self._approval_revision = -1
        self._pending: asyncio.Queue[_PendingNotice] = asyncio.Queue(maxsize=_PENDING_LIMIT)
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        """Start following the bus; call once from the Event Loop."""
        self.refresh_approvals()
        self._tasks = [
            asyncio.create_task(self._follow(), name="live-run-feed:follow"),
            asyncio.create_task(self._deliver(), name="live-run-feed:deliver"),
        ]

    async def aclose(self) -> None:
        """Stop following and discard notices not yet announced."""
        tasks, self._tasks = self._tasks, []
        await cancel_and_wait(*tasks)

    async def _follow(self) -> None:
        after_sequence = self._after_sequence
        while True:
            async with aclosing(self._events.subscribe(after_sequence=after_sequence)) as events:
                async for event in events:
                    sequence = event.get("sequence")
                    if isinstance(sequence, int):
                        if sequence > after_sequence + 1:
                            # A newer Run or cancellation may have left retention.
                            self._outcomes.clear()
                            if self._approvals_snapshot is not None:
                                self._approvals_changed(self._approvals_snapshot())
                            else:
                                self._approvals.clear()
                        after_sequence = sequence
                    self._consider(event)
            # The bus evicted this subscriber after it lagged; resume after the
            # last event seen. Runs that left retention meanwhile stay silent.

    def _in_scope(self, target: _Target) -> bool:
        return self._focus is None or self._focus() == target

    def _generation(self) -> str | None:
        return self._focus_generation() if self._focus_generation is not None else None

    def _matches(self, pending: _PendingNotice) -> bool:
        return self._in_scope(pending.target) and self._generation() == pending.generation

    async def _current(self, pending: _PendingNotice) -> bool:
        # Validation covers the current pin. An explicit switch can replace
        # it with another valid generation at exactly the same address.
        if not self._matches(pending):
            return False
        if self._validate_focus is None:
            return True
        try:
            return await self._validate_focus() and self._matches(pending)
        except Exception:
            _LOGGER.exception("Could not validate the Live call's work target")
            return False

    def _consider(self, event: JsonObject) -> None:
        event_type = str(event.get("type"))
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        if event_type == PERMISSIONS_APPROVALS_EVENT:
            self._approvals_changed(payload)
            return
        if event_type == SESSION_ACTIVITY_CHANGED_EVENT:
            if payload.get("state") == "idle":
                self._idle(payload)
            return
        kind = _RUN_OUTCOMES.get(event_type)
        if kind is None or (kind != "cancelled" and payload.get(RUN_AGENT_ACTIVITY_FIELD) is False):
            return
        target = _target(payload)
        if target is None:
            return
        if not self._in_scope(target):
            # Returning to this Session before it settles must not revive a
            # result superseded while a different Session had the focus.
            self._outcomes.pop(target, None)
            return
        run_id = payload.get("run_id")
        if not isinstance(run_id, str) or not run_id or run_id in self._seen:
            return
        finished_at = _parse_timestamp(payload.get("run_event_timestamp") or event.get("timestamp"))
        if finished_at is not None and finished_at < self._started_at:
            self._remember(run_id)
            return
        self._remember(run_id)
        timing = payload.get("timing")
        sequence = payload.get("terminal_sequence")
        outcome = _PendingNotice(
            kind,
            run_id,
            target,
            self._generation(),
            work_span=(timing.get("work_span_id") or timing.get("work_started_at"))
            if isinstance(timing, dict)
            else None,
            terminal_sequence=sequence if isinstance(sequence, int) else None,
        )
        if kind in ("failed", "interrupted"):
            self._enqueue(outcome)
        # Independent Run bridges can arrive out of order. The Session's
        # sequence decides which outcome ends the span, even for cancellation.
        previous = self._outcomes.get(target)
        if (
            previous is not None
            and previous.generation == outcome.generation
            and previous.terminal_sequence is not None
            and outcome.terminal_sequence is not None
            and previous.terminal_sequence >= outcome.terminal_sequence
        ):
            return
        self._outcomes[target] = outcome
        self._outcomes.move_to_end(target)
        while len(self._outcomes) > _SEEN_RUN_LIMIT:
            self._outcomes.popitem(last=False)

    def _idle(self, payload: JsonObject) -> None:
        # The bridge publishes a span's terminal Runs before its finished_work.
        # A Session move also clears the old address, without ending any work.
        target = _target(payload)
        if target is None or (pending := self._outcomes.get(target)) is None:
            return
        finished = payload.get("finished_work")
        if not isinstance(finished, dict):
            del self._outcomes[target]
            return
        span = finished.get("work_span_id") or finished.get("started_at")
        if pending.work_span and pending.work_span != span:
            return
        del self._outcomes[target]
        if pending.kind == "completed" and self._matches(pending):
            self._enqueue(pending)

    def refresh_approvals(self) -> None:
        """Include requests already open when the wire confirms a selection."""
        self._approvals.clear()
        if self._approvals_snapshot is not None and self._focus is not None:
            self._approval_focus = self._focus(), self._generation()
            self._approvals_changed(self._approvals_snapshot())

    def _approvals_changed(self, payload: JsonObject) -> None:
        revision = payload.get("revision")
        if isinstance(revision, int):
            if revision < self._approval_revision:
                return
            self._approval_revision = revision
        if self._focus is None or (focus := self._focus()) is None:
            self._approvals.clear()
            return
        # A spoken switch can resolve while its result is still in flight.
        # The next confirmed focus will pick up any requests opened meanwhile.
        if self._approval_focus is not None and (focus, self._generation()) != self._approval_focus:
            return
        pending = pending_approvals(payload, focus)
        for approval_id, run_id in pending.items():
            if approval_id not in self._approvals:
                self._enqueue(
                    _PendingNotice(
                        "approval_required", run_id, focus, self._generation(), approval_id
                    )
                )
        self._approvals = set(pending)

    def _enqueue(self, pending: _PendingNotice) -> None:
        try:
            self._pending.put_nowait(pending)
        except asyncio.QueueFull:
            _LOGGER.warning(
                "Live Run announcement dropped; backlog full (run_id=%s)", pending.run_id
            )

    def _remember(self, run_id: str) -> None:
        self._seen[run_id] = None
        while len(self._seen) > _SEEN_RUN_LIMIT:
            self._seen.popitem(last=False)

    async def _deliver(self) -> None:
        while True:
            pending = await self._pending.get()
            if not await self._current(pending):
                continue
            if pending.approval_id:
                if pending.approval_id in self._approvals:
                    self._publish(pending)
                continue
            agent_id, session_id = pending.target
            try:
                result = await self._rpc(
                    "chat.run_result",
                    {
                        "agent_id": agent_id,
                        "session_id": session_id,
                        "run_id": pending.run_id,
                    },
                )
            except RpcError as exc:
                _LOGGER.warning(
                    "Live Run announcement unavailable (run_id=%s code=%s)",
                    pending.run_id,
                    exc.code,
                )
            except Exception:
                _LOGGER.exception(
                    "Live Run announcement failed unexpectedly (run_id=%s)", pending.run_id
                )
            else:
                if result.get("found") is False:
                    # A reset or deletion can retire the exact Run mid-read.
                    continue
                if await self._current(pending):
                    self._publish(
                        pending, str(result.get("content") or ""), bool(result.get("truncated"))
                    )
                continue
            if await self._current(pending):
                self._report_failure()

    def _publish(self, pending: _PendingNotice, excerpt: str = "", truncated: bool = False) -> None:
        agent_id, session_id = pending.target
        try:
            notice = LiveRunNotice(
                kind=pending.kind,
                run_id=pending.run_id,
                agent_id=agent_id,
                session_id=session_id,
                session_ref=self._describe_session(agent_id, session_id),
                excerpt=excerpt,
                truncated=truncated,
                approval_id=pending.approval_id,
            )
            self._announce(notice)
        except Exception:
            _LOGGER.exception("Live Run announcement rejected (run_id=%s)", pending.run_id)
