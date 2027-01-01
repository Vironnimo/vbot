"""Submit a live command's result durably and follow it through transfer or withdrawal."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from core.runs import RunAdmissionBlockedError
from core.sessions import SessionNotFoundError
from core.utils.logging import get_logger

from ._command_checkpoint import wait_for_delivery_retry
from ._command_types import CommandOwner, CommandReportFormatter, CompletionSink, ssh_output_filter

if TYPE_CHECKING:
    from ._command_record import CommandRecord, CommandServices

_LOGGER = get_logger("tools.command_manager")


class CommandDelivery:
    """One background completion, from arming to the sink claiming its notice."""

    def __init__(
        self,
        command_id: str,
        owner: CommandOwner,
        *,
        generation_id: str | None,
        ssh_host: str | None,
        formatter: CommandReportFormatter,
        services: CommandServices,
    ) -> None:
        self.command_id = command_id
        self._notice_id = f"command:{command_id}"
        self._generation_id = generation_id
        self._ssh_host = ssh_host
        self._formatter: CommandReportFormatter | None = formatter
        self._services = services
        self.armed = False
        self.body: str | None = None
        self.task: asyncio.Task[None] | None = None
        self._delivered_to = owner
        # Identity distinguishes an old submission's completion from a new handoff.
        self._handoff: object | None = None

    @property
    def handing_over(self) -> bool:
        return self._handoff is not None

    def withdraw(self) -> None:
        self.armed = False
        self._withdraw_submitted()

    def transfer(self, record: CommandRecord) -> None:
        sink = self._services.trigger_service
        body = self.body
        if (
            sink is not None
            and body is not None
            and self._handoff is None
            and self._delivered_to != record.owner
            and self._withdraw_submitted()
        ):
            self._submit(record, sink, body)

    def release_formatter(self) -> None:
        # Retries and Session moves use the body, not the Run's Permission Boundary.
        self._formatter = None

    def submit_result(self, record: CommandRecord) -> None:
        sink = self._services.trigger_service
        if sink is None or self._formatter is None:
            return
        try:
            body = self._formatter(record.report())
        except Exception:
            _LOGGER.error(
                "Could not deliver the result of command %s", self.command_id, exc_info=True
            )
            return
        self._submit(record, sink, body)

    def _submit(self, record: CommandRecord, sink: CompletionSink, body: str) -> None:
        """Submit the result *body* to the command's Session."""
        self.body = body
        self._services.checkpoint(self.command_id)
        handoff = self._handoff = object()

        self.task = record.start_task(self._deliver_result(record, sink, body, handoff), "delivery")
        # A submission cancelled before it began ends its handoff as well.
        self.task.add_done_callback(lambda _task: self._end_handoff(handoff))

    async def _deliver_result(
        self, record: CommandRecord, sink: CompletionSink, body: str, handoff: object
    ) -> None:
        delay = 1.0
        retry = False
        while record.delivery_pending:
            try:
                if retry:
                    # A failed write needs a fresh full checkpoint before resubmission.
                    self._services.checkpoint(self.command_id)
                await self._services.flush(self.command_id)
                if (
                    retry
                    and self._services.already_delivered is not None
                    and await self._services.already_delivered(self.command_id, record.owner, body)
                ):
                    break
                if not record.delivery_pending:
                    return
                # A Session move can finish while the checkpoint is being saved.
                # Withdrawal must name the exact address that receives the notice.
                target = record.owner
                self._delivered_to = target
                delivery = sink.submit_completion(
                    target,
                    notice_id=self._notice_id,
                    origin_run_id=record.origin_run_id,
                    body=body,
                    execution_owner=record.execution_owner,
                    wake=True,
                    expected_session_generation_id=self._generation_id,
                    filter_body=ssh_output_filter(
                        self._ssh_host, self.command_id, self._services.ssh_output_allowed
                    ),
                )
                self._end_handoff(handoff)
                # Only the sink withdraws a claimed result.
                await asyncio.shield(delivery)
            except RunAdmissionBlockedError, SessionNotFoundError:
                _LOGGER.debug(
                    "Command result dropped for a closed target (command=%s)", self.command_id
                )
                break
            except Exception:
                if not record.delivery_pending:
                    return
                if self._handoff is None:
                    self._handoff = handoff
                    self._services.announce(self.command_id)
                delay = await wait_for_delivery_retry(self.command_id, delay, self._services.sleep)
                retry = True
            else:
                break
        self.armed = False
        self._services.checkpoint(self.command_id)

    def _end_handoff(self, handoff: object) -> None:
        if self._handoff is handoff:
            self._handoff = None
            self._services.announce(self.command_id)

    def _withdraw_submitted(self) -> bool:
        """Withdraw a submitted result not yet delivered; whether one was withdrawn.

        A result whose delivery the sink already claimed stays: it is delivered
        once, as submitted.
        """
        task = self.task
        if task is None or task.done():
            return False
        if self._handoff is None and not self._withdraw_submission():
            return False
        # Without a running Event Loop (Runtime stop), nothing is left to cancel.
        with contextlib.suppress(RuntimeError):
            task.cancel()
        return True

    def _withdraw_submission(self) -> bool:
        """Withdraw the submitted result from the sink; whether it was withdrawn."""
        sink = self._services.trigger_service
        if sink is None:
            return True
        target = self._delivered_to
        try:
            return sink.cancel_completion(
                target,
                notice_id=self._notice_id,
            )
        except Exception:
            _LOGGER.warning(
                "Could not withdraw the result of command %s", self.command_id, exc_info=True
            )
            return False
