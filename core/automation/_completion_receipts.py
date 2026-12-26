"""Pending notices, delivery claims, message projections and durable acknowledgements."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from core.chat.messages import SubAgentMessage
from core.runs import (
    SILENT_ANSWER,
    Run,
    RunExecutionOwner,
)
from core.sessions import SessionAddress

AUTOMATIC_COMPLETION_GUIDANCE = (
    "Background work reported results; this is not a new request from the user. Use them "
    "for the task the work was started for, as the user's later messages define it now; do "
    "not restart or repeat work only because results arrived."
)


# A follow-up Run refers to results already carried by an unanswered request.
UNREAD_COMPLETION_TEXT = "Your previous turn ended before you read the results reported above."

# Only a Run vBot starts to deliver results may end silently; a note joined to
# a running turn or an owned Run's input would end someone else's turn.
SILENT_COMPLETION_TEXT = (
    "If these results give you nothing to do and nothing new to report, answer exactly "
    f"{SILENT_ANSWER} instead of a status: no one sees that answer."
)


# Called with a Session address whose held notices changed: one was added,
# consumed, withdrawn or failed, or stopped waking it.
CompletionChangedCallback = Callable[[SessionAddress], None]


@dataclass
class _CompletionNotice:
    id: str
    origin_run_id: str
    body: str
    delivered: asyncio.Future[None]
    boundary_run: Run | None
    submitted_address: SessionAddress
    suppress_run: bool = False
    execution_owner: RunExecutionOwner | None = None
    # False: reach an active Run at its next boundary, but never start one.
    wake: bool = True
    # Set when a request of ``boundary_run`` carried the notice: that Run's
    # ``iteration_count`` then. The Model has read it once the count grew;
    # until then a waking notice stays pending, so a Run that ends first
    # still wakes the Session.
    read_after: int | None = None
    # Set while a delivery builds and hands over a message carrying the
    # notice: it is being delivered and can no longer be withdrawn.
    claimed: bool = False
    # Display record of a ``message_parent`` message; the delivering note carries it.
    subagent_message: SubAgentMessage | None = None
    schedule_options: dict[str, Any] = field(default_factory=dict)
    expected_session_generation_id: str | None = None
    restore_command_source: bool = False
    # Retain producer input until durable delivery. A relocated retry must
    # protect against its current scope, rather than reuse an earlier mask.
    original_body: str | None = None
    original_subagent_message: SubAgentMessage | None = None
    filter_body: Callable[[SessionAddress, str], Awaitable[str]] | None = None

    @property
    def read(self) -> bool:
        """Whether the Model answered a request that carried this notice."""
        run, count = self.boundary_run, self.read_after
        return run is not None and count is not None and run.iteration_count > count

    @property
    def wakes(self) -> bool:
        """Whether the notice will still wake its Session: waking, not
        suppressed and not yet answered by the Model."""
        return self.wake and not self.suppress_run and not self.read

    def confirm(self) -> None:
        """Tell the producer, once, that the notice is persisted."""
        if not self.delivered.done():
            self.delivered.set_result(None)


@dataclass
class _CompletionBucket:
    address: SessionAddress
    changed: CompletionChangedCallback
    notices: dict[str, _CompletionNotice] = field(default_factory=dict)
    delivery_task: asyncio.Task[None] | None = None
    start_task: asyncio.Future[Run] | None = None
    start_stop: tuple[str, str] | None = None

    def still_pending(
        self,
        notices: list[_CompletionNotice],
    ) -> list[_CompletionNotice]:
        """Return only notices that still belong to this delivery attempt."""
        return [notice for notice in notices if self.notices.get(notice.id) is notice]

    def acknowledge(
        self,
        notices: list[_CompletionNotice],
    ) -> None:
        """Resolve exact notices only after their combined note is persisted."""
        removed = False
        for notice in notices:
            if self.notices.get(notice.id) is not notice:
                continue
            self.notices.pop(notice.id, None)
            removed = True
            notice.confirm()
        if removed:
            self.changed(self.address)

    def drop_read(self, notices: list[_CompletionNotice]) -> list[_CompletionNotice]:
        """Drop the notices the Model read; return the others."""
        unread: list[_CompletionNotice] = []
        removed = False
        for notice in notices:
            if not notice.read:
                unread.append(notice)
            elif self.notices.get(notice.id) is notice:
                self.notices.pop(notice.id, None)
                removed = True
        if removed:
            self.changed(self.address)
        return unread

    def fail(
        self,
        notices: list[_CompletionNotice],
        error: BaseException,
    ) -> None:
        removed = False
        for notice in notices:
            if self.notices.get(notice.id) is not notice:
                continue
            self.notices.pop(notice.id, None)
            removed = True
            if not notice.delivered.done():
                if isinstance(error, asyncio.CancelledError):
                    notice.delivered.cancel()
                else:
                    notice.delivered.set_exception(error)
        if removed:
            self.changed(self.address)


def _claim(notices: list[_CompletionNotice], claimed: bool) -> None:
    """Claim *notices* for the message about to carry them, or release the
    claim when that message did not reach the Session."""
    for notice in notices:
        notice.claimed = claimed


def _join_run(notices: list[_CompletionNotice], run: Run) -> None:
    """Hand *notices* to the active *run*'s next request boundary.

    A notice already in the Session is in every request of a later Run, so
    any answer of *run* counts as reading it.
    """
    for notice in notices:
        notice.boundary_run = run
        if notice.read_after is not None:
            notice.read_after = 0


def _completion_receipts(notices: Sequence[_CompletionNotice]) -> tuple[str, ...]:
    return tuple(
        notice.id
        for notice in notices
        if notice.read_after is None
        and (
            notice.id.startswith("video:")
            or (notice.execution_owner is None and notice.id == f"subagent:{notice.origin_run_id}")
        )
    )


def _subagent_messages(notices: list[_CompletionNotice]) -> tuple[SubAgentMessage, ...]:
    """The display records of the messages *notices* deliver for the first time."""
    return tuple(
        notice.subagent_message
        for notice in notices
        if notice.subagent_message is not None and notice.read_after is None
    )


def _completion_message(notices: list[_CompletionNotice], *, follow_up: bool = False) -> str:
    """The message delivering *notices*; those already in the Session are referred to.

    ``follow_up`` marks the input of a Run started only for this delivery,
    which may end with the silent answer.
    """
    sections = [AUTOMATIC_COMPLETION_GUIDANCE]
    if follow_up:
        sections.append(SILENT_COMPLETION_TEXT)
    if any(notice.read_after is not None for notice in notices):
        sections.extend(("", UNREAD_COMPLETION_TEXT))
    unsent = [notice for notice in notices if notice.read_after is None]
    if unsent:
        sections.extend(("", "Results:"))
        for notice in unsent:
            sections.extend(("", notice.body))
    return "\n".join(sections)
