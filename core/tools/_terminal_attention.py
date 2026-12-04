"""Terminal attention and completion delivery."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any

from core.runs import RunAdmissionBlockedError, RunExecutionOwner
from core.sessions import SessionAddress
from core.tools._terminal_vt_types import (
    ScreenObservation,
)
from core.utils.logging import get_logger

from ._terminal_notices import (
    MISSING_OUTPUT_NOTE,
    _attention_body,
    _seen_through,
    revoked_computer_notice,
    screen_behind_note,
    unseen_lines_note,
)
from ._terminal_output import TerminalOutput
from ._terminal_state import (
    AttentionKind,
    TerminalAttention,
    TerminalInfo,
    TerminalSessionServices,
    _utc_now,
)

_NOTICE_LABEL_CHARS = 60
_LOGGER = get_logger("tools.terminal_manager")


class TerminalNotices:
    """Own attention identity, acknowledgement and cancellable completion delivery."""

    def __init__(
        self,
        terminal_id: str,
        *,
        output: TerminalOutput,
        services: TerminalSessionServices,
        info: Callable[[], TerminalInfo],
        origin: Callable[[], tuple[str | None, RunExecutionOwner | None]],
        background: Callable[[Coroutine[Any, Any, None], str], asyncio.Task[None]],
        publish: Callable[[], None],
        signal: Callable[[], None],
    ) -> None:
        self.terminal_id = terminal_id
        self._output = output
        self._services = services
        self._info = info
        self._origin = origin
        self._background = background
        self._publish_state = publish
        self._signal_change = signal
        self.current: TerminalAttention | None = None
        self.body = ""
        self.seen_line = 0
        self.clears = 0
        self.revision = 0
        self.acknowledged_revision = 0
        self.task: asyncio.Task[None] | None = None
        self.exit_acknowledged = False
        # The attached Session lost this terminal's computer and was told once.
        self.revocation_delivered = False

    def set(
        self,
        *,
        kind: AttentionKind,
        summary: str,
        details: dict[str, Any],
        deliver: bool = True,
        observation: ScreenObservation | None,
        incomplete_output: bool = False,
    ) -> None:
        """Record attention, with the message that brings it and the screen it shows."""
        self.cancel()
        self.revision += 1
        revision = self.revision
        attention = TerminalAttention(
            revision=revision,
            kind=kind,
            notice_id=f"terminal:{self.terminal_id}:attention:{revision}",
            summary=summary,
            details=details,
            created_at=_utc_now(),
        )
        self.current = attention
        log = None if self._info().computer_id.startswith("ssh_") else self._output.log_file()
        behind = None
        if self._output.failure is not None:
            behind = screen_behind_note(
                log,
                complete=not self._output.log.failed,
            )
        if incomplete_output:
            behind = f"{behind}\n{MISSING_OUTPUT_NOTE}" if behind else MISSING_OUTPUT_NOTE
        unseen = None
        if observation is not None:
            unseen = unseen_lines_note(
                self.terminal_id,
                unseen_from=self._output.seen_line or 0,
                shown_from=observation.screen_start_line,
                first_line=observation.first_line,
                log=log,
                log_complete=not self._output.log.failed,
                log_end_line=self._output.log.end_line,
                seen=True,
            )
        self.body, screen_complete = _attention_body(
            self.terminal_id,
            self._notice_label(),
            attention,
            observation=observation,
            unseen=unseen,
            behind=behind,
            idle_seconds=self._services.idle_seconds,
            masker=self._services.masker,
        )
        self.seen_line = (
            _seen_through(observation, alternate=self._info().alternate_screen)
            if observation is not None and screen_complete
            else self._output.seen_line or 0
        )
        self.clears = self._output.clear_count
        if kind in {"exited", "error"} and self.exit_acknowledged:
            # A result already showed the end.
            deliver = False
        if deliver:
            self.schedule(attention, self.body, self.seen_line, self.clears)
        self._publish_state()
        self._signal_change()

    def _notice_label(self) -> str:
        info = self._info()
        masker = self._services.masker
        program = masker.guard_layout(info.program) if masker else info.program
        label = " ".join(program.split())
        if len(label) > _NOTICE_LABEL_CHARS:
            end = _NOTICE_LABEL_CHARS - 3
            label = (masker.guard_slice(label, 0, end) if masker else label[:end]) + "..."
        return f"{info.call_name}, {label}" if info.call_name else label

    def schedule(
        self, attention: TerminalAttention, body: str, seen_line: int, clears: int
    ) -> None:
        """Deliver *body*, which shows the screen down to history line *seen_line*
        as it was after *clears* clears."""
        if self._services.trigger_service is None or self._info().attachment is None:
            return
        self.task = self._background(
            self._deliver(attention, body, seen_line, clears), f"attention:{attention.revision}"
        )

    async def _deliver(
        self, attention: TerminalAttention, body: str, seen_line: int, clears: int
    ) -> None:
        trigger_service = self._services.trigger_service
        attachment = self._info().attachment
        origin_run_id, execution_owner = self._origin()
        if trigger_service is None or attachment is None or origin_run_id is None:
            return
        info = self._info()
        granted = self._services.granted(attachment, info.computer_id)
        if not granted:
            # Its screen and end stay with the operator; the Agent learns once why.
            if self.revocation_delivered:
                return
            body = revoked_computer_notice(
                self.terminal_id, self._notice_label(), info.computer_name
            )
        else:
            self.revocation_delivered = False
        allowed = self._services.output_allowed
        screen_shown = granted

        async def filter_body(address: SessionAddress, original: str) -> str:
            nonlocal screen_shown
            assert allowed is not None
            # An attachment can change while this notice is queued or while
            # the current Permission Boundary is being resolved.
            current = self._info()
            screen_shown = (
                address == attachment.address
                and current.attachment == attachment
                and await allowed(address, current)
                and self._info().attachment == attachment
                and self._services.granted(attachment, current.computer_id)
            )
            if screen_shown:
                return original
            return (
                f"Terminal {self.terminal_id} reported {attention.kind}. "
                "Its screen is unavailable under your current permissions. "
                "The user can view or stop the terminal in Terminals."
            )

        delivery = trigger_service.submit_completion(
            attachment.address,
            notice_id=attention.notice_id,
            origin_run_id=origin_run_id,
            body=body,
            execution_owner=execution_owner,
            filter_body=filter_body if granted and allowed is not None else None,
        )
        try:
            await delivery
        except RunAdmissionBlockedError:
            # The activity's execution owner closed (for example its temporary
            # group): an expected end of its lifecycle, not a delivery fault.
            _LOGGER.debug(
                "Terminal attention dropped for a closed execution owner (terminal=%s revision=%s)",
                self.terminal_id,
                attention.revision,
            )
            return
        if not granted:
            self.revocation_delivered = True
            return
        if not screen_shown:
            return
        # The Agent received it: a wait ends only at a later attention.
        self.acknowledged_revision = max(self.acknowledged_revision, attention.revision)
        if self._info().attachment == attachment:
            self._output.saw_lines(seen_line, clears)
        if self.current is attention:
            self.current = replace(attention, delivered=True)

    def running(self) -> bool:
        task = self.task
        return task is not None and not task.done()

    def pending(self) -> bool:
        """An ``idle`` delivery is on its way and not yet received."""
        attention = self.current
        return (
            attention is not None
            and attention.kind == "idle"
            and not attention.delivered
            and self.running()
        )

    def superseded_by_output(self, signals: tuple[str, ...]) -> bool:
        """Redraws cannot withdraw a program's explicit request for attention."""
        if not self.pending() or self.current is None:
            return False
        return self.current.details.get("reason") != "declared" or any(
            signal in {"command", "progress"} for signal in signals
        )

    def cancel(self) -> None:
        task = self.task
        attention = self.current
        attachment = self._info().attachment
        if task is None or task.done() or attention is None or attachment is None:
            return
        if self._services.trigger_service is not None:
            self._services.trigger_service.cancel_completion(
                attachment.address,
                notice_id=attention.notice_id,
            )
        task.cancel()

    def acknowledge(self, revision: int) -> None:
        """Cancel the equivalent automatic delivery after a manual result is durable."""
        attention = self.current
        if (
            attention is None
            or attention.revision != revision
            or revision <= self.acknowledged_revision
        ):
            return
        self.acknowledged_revision = max(self.acknowledged_revision, revision)
        self.cancel()

    def acknowledge_exit(self) -> None:
        """A result durably showed the program's end, so its exit is not delivered."""
        self.exit_acknowledged = True
        attention = self.current
        if attention is not None and attention.kind in {"exited", "error"}:
            self.acknowledged_revision = max(self.acknowledged_revision, attention.revision)
            self.cancel()
