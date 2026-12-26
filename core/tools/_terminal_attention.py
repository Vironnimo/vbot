"""Terminal attention and completion delivery."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from typing import Any
from weakref import ReferenceType, ref

from core.runs import RunAdmissionBlockedError, RunExecutionOwner
from core.secrets._references import EMPTY_MASKER, SecretMasker
from core.sessions import SessionAddress
from core.utils.logging import get_logger

from ._terminal_notices import (
    _attention_body,
    _seen_through,
    notice_output_limit,
    revoked_computer_notice,
)
from ._terminal_output import TerminalOutput
from ._terminal_state import (
    AttentionKind,
    TerminalAttention,
    TerminalInfo,
    TerminalOwner,
    TerminalSessionServices,
    _utc_now,
)
from ._terminal_updates import TerminalUpdate
from ._terminal_vt_types import ScreenObservation

_NOTICE_LABEL_CHARS = 60
_LOGGER = get_logger("tools.terminal_manager")


@dataclass(frozen=True, slots=True)
class _NoticeOutput:
    update: TerminalUpdate
    generation: int
    incomplete: bool
    masker: ReferenceType[SecretMasker]
    # A partial stream cannot confirm that every history line was delivered.
    seen_line: int | None
    clears: int


class TerminalNotices:
    """Own attention identity, acknowledgement and cancellable completion delivery."""

    def __init__(
        self,
        terminal_id: str,
        *,
        output: TerminalOutput,
        services: TerminalSessionServices,
        info: Callable[[], TerminalInfo],
        attached: Callable[[], bool],
        origin: Callable[[], tuple[str | None, RunExecutionOwner | None]],
        background: Callable[[Coroutine[Any, Any, None], str], asyncio.Task[None]],
        publish: Callable[[], None],
        signal: Callable[[], None],
    ) -> None:
        self.terminal_id = terminal_id
        self._output = output
        self._services = services
        self._info = info
        self._attached = attached
        self._origin = origin
        self._background = background
        self._publish_state = publish
        self._signal_change = signal
        self.current: TerminalAttention | None = None
        self._pending_output: _NoticeOutput | None = None
        self.revision = 0
        self.acknowledged_revision = 0
        self.task: asyncio.Task[None] | None = None
        self._submitted: asyncio.Task[None] | None = None
        self.exit_acknowledged = False
        # The attached Session lost this terminal's computer and was told once.
        self.revocation_delivered = False

    async def prepare_update(self, *, running: bool) -> TerminalUpdate:
        # Attachment changes do not wait on the render lock. If the recipient
        # changed during projection, take the new attachment's own interval.
        while True:
            generation = self._output.attachment_generation
            end = self._output.updates.end
            if not self._attached() or self._services.trigger_service is None:
                return TerminalUpdate(text="", start=end, end=end, omitted=False)
            try:
                update = await self._output.read_update(
                    running=running, limit=notice_output_limit()
                )
            except Exception:
                _LOGGER.warning(
                    "Could not prepare terminal output for delivery (terminal=%s)",
                    self.terminal_id,
                    exc_info=True,
                )
                update = TerminalUpdate(
                    text="", start=self._output.delivered_offset, end=end, omitted=True
                )
            if generation == self._output.attachment_generation:
                return update

    def set(
        self,
        *,
        kind: AttentionKind,
        summary: str,
        details: dict[str, Any],
        deliver: bool = True,
        observation: ScreenObservation | None,
        update: TerminalUpdate,
        incomplete_output: bool = False,
    ) -> None:
        """Capture the output up to this idle or exit boundary for possible delivery."""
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
        self._pending_output = _NoticeOutput(
            update=update,
            generation=self._output.attachment_generation,
            incomplete=incomplete_output,
            masker=ref(self._services.masker or EMPTY_MASKER),
            seen_line=(
                _seen_through(observation, alternate=self._info().alternate_screen)
                if observation is not None
                and not update.omitted
                and update.end == self._output.updates.end
                else None
            ),
            clears=self._output.clear_count,
        )
        if kind in {"exited", "error"} and self.exit_acknowledged:
            # A result already showed the end.
            deliver = False
        if deliver:
            self.schedule(attention)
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

    def schedule(self, attention: TerminalAttention) -> None:
        """Deliver the recorded boundary to the current attachment, including a transfer."""
        pending = self._pending_output
        attachment = self._info().attachment
        if self._services.trigger_service is None or attachment is None or pending is None:
            return
        self.task = self._background(
            self._deliver(attention, pending, attachment, self._output.attachment_generation),
            f"attention:{attention.revision}",
        )

    async def _deliver(
        self,
        attention: TerminalAttention,
        pending: _NoticeOutput,
        attachment: TerminalOwner,
        generation: int,
    ) -> None:
        # A completion already claimed by the queue can no longer be withdrawn.
        # Its receipt establishes the cursor for its successor, even on a retry.
        preceding = self._submitted
        if preceding is not None and not preceding.done():
            await asyncio.shield(asyncio.gather(preceding, return_exceptions=True))
        trigger_service = self._services.trigger_service
        origin_run_id, execution_owner = self._origin()
        if trigger_service is None or origin_run_id is None:
            return

        def attached() -> bool:
            return (
                self._output.attachment_generation == generation
                and self._info().attachment == attachment
            )

        if not attached():
            return
        info = self._info()
        label = self._notice_label()
        granted = self._services.granted(attachment, info.computer_id)
        update = pending.update
        guarded_by = pending.masker()
        complete = False
        shown = granted

        async def render() -> str:
            nonlocal update, complete, guarded_by
            # A Tool result can confirm a prefix while the notice is awaiting
            # submission or queuing. Retain the original boundary on retries.
            # A guarded read can withhold the whole interval without moving the
            # cursor. Keep its omission when there is no interval to re-project.
            withheld = pending.update.omitted and pending.update.start == pending.update.end
            if not withheld and (
                pending.generation != generation
                or self._output.delivered_offset != update.start
                or guarded_by is not (self._services.masker or EMPTY_MASKER)
            ):
                update = await self._output.read_update(
                    running=attention.kind == "idle",
                    limit=notice_output_limit(),
                    end=pending.update.end,
                )
                guarded_by = self._services.masker or EMPTY_MASKER
            body, complete = _attention_body(
                self.terminal_id,
                label,
                attention,
                update,
                idle_seconds=self._services.idle_seconds,
                incomplete_output=pending.incomplete,
            )
            return body

        async def filter_body(address: SessionAddress, _original: str) -> str:
            nonlocal shown
            allowed = self._services.output_allowed
            shown = (
                address == attachment.address
                and attached()
                and (allowed is None or await allowed(address, self._info()))
            )
            if shown:
                body = await render()
                shown = attached() and self._services.granted(attachment, info.computer_id)
                if shown:
                    return body
            return (
                f"Terminal {self.terminal_id} reported {attention.kind}. "
                "Its output is unavailable under your current permissions. "
                "The user can view or stop the terminal in Terminals."
            )

        if granted:
            self.revocation_delivered = False
            body = await render()
            if not attached():
                return
            granted = self._services.granted(attachment, info.computer_id)
        if not granted:
            if self.revocation_delivered:
                return
            body = revoked_computer_notice(self.terminal_id, label, info.computer_name)

        self._submitted = asyncio.current_task()
        delivery = trigger_service.submit_completion(
            attachment.address,
            notice_id=attention.notice_id,
            origin_run_id=origin_run_id,
            body=body,
            execution_owner=execution_owner,
            filter_body=filter_body if granted else None,
        )
        try:
            await delivery
        except RunAdmissionBlockedError:
            _LOGGER.debug(
                "Terminal attention dropped for a closed execution owner (terminal=%s revision=%s)",
                self.terminal_id,
                attention.revision,
            )
            return
        if not attached():
            return
        if not granted:
            self.revocation_delivered = True
            return
        if not shown:
            return
        self.acknowledged_revision = max(self.acknowledged_revision, attention.revision)
        self._output.acknowledge_update(update.end, generation)
        if complete and pending.seen_line is not None:
            self._output.saw_lines(pending.seen_line, pending.clears)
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

    def cancel(self, *, abandon: bool = False) -> None:
        if abandon and self._submitted is not None and not self._submitted.done():
            self._submitted.cancel()
        task = self.task
        attention = self.current
        attachment = self._info().attachment
        if task is None or task.done() or attention is None or attachment is None:
            return
        if self._services.trigger_service is not None and task is self._submitted:
            withdrawn = self._services.trigger_service.cancel_completion(
                attachment.address, notice_id=attention.notice_id
            )
            if not withdrawn and not abandon:
                return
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
