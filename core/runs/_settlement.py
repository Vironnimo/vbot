"""Managed Run admission, executor outcome, durable completion and publication."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from core.runs._errors import error_message
from core.runs._timeline import is_silent_answer
from core.runs.run import (
    RUN_STARTED_EVENT,
    JsonObject,
    Run,
    RunExecutor,
    RunInterruptedError,
    RunStatus,
)
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.runs.runs import ChatRunManager
    from core.sessions import SessionAddress


_LOGGER = logging.getLogger("vbot.runs")


def _decide_completion_activity(run: Run, status: RunStatus, result: object) -> None:
    """Let the admission's decision set whether the finished Run counts as activity.

    It runs before the completion is recorded and its terminal event is emitted,
    so the Session completion, the event and its observers agree. A failing
    decision keeps the flag the Run was admitted with. A Run that completed
    with the silent answer never counts: no one is shown that answer.
    """
    try:
        if status is RunStatus.COMPLETED and is_silent_answer(_answer_text(result)):
            run.contributes_to_agent_activity = False
        elif run.completion_activity is not None:
            run.contributes_to_agent_activity = bool(run.completion_activity(status, result))
    except Exception, asyncio.CancelledError:
        _LOGGER.warning("Completion activity decision failed for Run %s", run.id, exc_info=True)


def _answer_text(result: object) -> str | None:
    """The text of a Run result's final Assistant message, or None."""
    content = getattr(result, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        return "".join(block.text for block in content if getattr(block, "type", None) == "text")
    return None


class RunPersistence(Protocol):
    async def start_run(self, run: Run) -> None: ...

    async def finish_run(
        self, run: Run, status: str, payload: JsonObject, *, completion_reason: str | None
    ) -> JsonObject:
        """Persist the Run's completion; *completion_reason* says why it stopped early.

        It is the cancel reason of a cancelled Run and the cause of an
        interrupted one, otherwise ``None``.
        """
        ...

    async def record_approval_wait(
        self, run: Run, request_id: str, wait: JsonObject | None
    ) -> None:
        """Note that *run* waits for approval request *request_id* (*wait* summarizes it).

        ``None`` ends that wait. A restart reports the wait as unanswered.
        """
        ...

    async def record_refused_approval(self, run: Run, refused: JsonObject) -> None:
        """Add a request *run* refused without asking to its Run summary's list."""
        ...


async def execute_run(
    manager: ChatRunManager,
    run: Run,
    address: SessionAddress,
    executor: RunExecutor,
    settlement: Callable[[Run | None], Awaitable[None]] | None,
) -> BaseException | None:
    # This synchronous first step closes the create-task/immediate-cancel
    # race. A cancellation requested before entry deliberately did not cancel
    # the task; the check inside the try below then performs normal terminal
    # bookkeeping without ever entering the caller's executor.
    run._execution_started = True  # noqa: SLF001 - manager owns run lifecycle internals.
    timing_started_at = datetime.now(UTC)
    timing_started_perf = time.perf_counter()

    abort: BaseException | None = None
    notification_errors: list[str] = []

    def defer_abort(exc: BaseException) -> None:
        # A process-level abort from an optional completion step must
        # propagate only after terminal publication and Queue release.
        nonlocal abort
        if abort is None:
            abort = exc
        notification_errors.append(error_message(exc) or type(exc).__name__)

    def terminal_timing() -> JsonObject:
        completed_at = datetime.now(UTC)
        duration_ms = max(0, round((time.perf_counter() - timing_started_perf) * 1000))
        timing: JsonObject = {
            "started_at": format_canonical_timestamp(timing_started_at),
            "completed_at": format_canonical_timestamp(completed_at),
            "duration_ms": duration_ms,
        }
        reader = manager._work_span_reader
        if reader is not None:
            try:
                span = reader(address)
                if span is not None:
                    work_started_at, work_span_id = span
                    timing["work_started_at"] = format_canonical_timestamp(work_started_at)
                    timing["work_span_id"] = work_span_id
            except Exception, asyncio.CancelledError:
                _LOGGER.warning("Work span unavailable for Run %s", run.id, exc_info=True)
            except BaseException as exc:
                defer_abort(exc)
        return timing

    def terminal_extras() -> JsonObject:
        extras: JsonObject = dict(run.terminal_payload_extras)
        extras["iteration_count"] = run.iteration_count
        extras["timing"] = terminal_timing()
        return extras

    result = None
    error: BaseException | None = None
    status = RunStatus.COMPLETED

    async def admit() -> None:
        try:
            if manager._persistence is not None:
                await manager._persistence.start_run(run)
            run._mark_admitted()  # noqa: SLF001 - manager owns run lifecycle internals.
        finally:
            run.owner_carrier = None
            if settlement is not None:
                await settlement(run if run._admitted.is_set() else None)  # noqa: SLF001

    try:
        if manager._persistence is not None or settlement is not None:
            # Commit and publish the exact Run before any executor work.
            await settle_before_cancelling(admit())
        else:
            await admit()
        run.raise_if_cancelled()
        started_payload: JsonObject = {"status": RunStatus.RUNNING.value}
        if run._started_from_queue_item_id is not None:  # noqa: SLF001
            started_payload["queue_item_id"] = run._started_from_queue_item_id  # noqa: SLF001
        run.emit(RUN_STARTED_EVENT, started_payload)
        result = await executor(run)
    except RunInterruptedError as exc:
        status, error = RunStatus.INTERRUPTED, exc
    except asyncio.CancelledError as exc:
        status, error = RunStatus.CANCELLED, exc
    except Exception as exc:
        status, error = RunStatus.FAILED, exc
    except BaseException as exc:
        status, abort = RunStatus.CANCELLED, exc
    finally:
        try:
            if (
                run.cancel_requested or status == RunStatus.CANCELLED or run._cleanup.pending  # noqa: SLF001
            ):
                # The executor can request its own cancellation and return
                # without yielding. Consume that pending cancellation here,
                # before it can interrupt cleanup or the terminal commit.
                await finish_despite_cancel(run._cleanup.drain())  # noqa: SLF001
            # Cancelling one Tool leaves the outcome intact. A Run-wide
            # Stop can still arrive while that Tool is cleaning up.
            if run.cancel_requested:
                status = RunStatus.CANCELLED
        except BaseException as exc:
            status, abort = RunStatus.CANCELLED, exc
        run._completion_started = True  # noqa: SLF001 - freeze outcome before the commit.
        try:
            _decide_completion_activity(run, status, result)
        except BaseException as exc:
            defer_abort(exc)
        try:
            notification_errors.extend(await run.finalize_completion(status))
        except BaseException as exc:
            defer_abort(exc)
        payload = terminal_extras()
        try:
            usage = getattr(result, "usage", None)
            if usage:
                payload["usage"] = usage
        except Exception, asyncio.CancelledError:
            _LOGGER.warning("Result usage unavailable for Run %s", run.id, exc_info=True)
        except BaseException as exc:
            defer_abort(exc)
        try:
            if manager._persistence is not None and run._admitted.is_set():  # noqa: SLF001
                if status == RunStatus.CANCELLED:
                    reason = run.cancel_reason
                elif isinstance(error, RunInterruptedError):
                    reason = error.cause
                else:
                    reason = None
                payload.update(
                    await manager._persistence.finish_run(
                        run, status.value, payload, completion_reason=reason
                    )
                )
            elif manager._persistence is not None:
                payload["history_persisted"] = False
                withdraw = manager._unadmitted_input_withdrawer
                if run.accessor_input_id is not None and withdraw is not None:
                    await withdraw(address, run.accessor_input_id)
        except Exception as exc:
            # No terminal acknowledgement may claim a durable completion
            # when its transaction failed. The running row is recoverable.
            # The terminal line logs this failure with its traceback.
            status, error = RunStatus.FAILED, exc
            payload["history_persisted"] = False
        except BaseException as exc:
            status, abort = RunStatus.CANCELLED, exc
            payload["history_persisted"] = False
        try:
            notification_errors.extend(await run.notify_completion(status))
        except BaseException as exc:
            defer_abort(exc)
        if notification_errors:
            payload["completion_notification_errors"] = notification_errors
        if run._cleanup.pending:  # noqa: SLF001
            # Finalizers, persistence and observers can yield to late
            # registrations. Drain them under the original deadline, with
            # no scheduling gap between the last check and publication.
            try:
                await run._cleanup.drain()  # noqa: SLF001
            except BaseException as exc:
                abort = exc
        if status == RunStatus.CANCELLED:
            run.mark_cancelled(payload_extras=payload)
        elif status == RunStatus.INTERRUPTED:
            assert isinstance(error, RunInterruptedError)
            run.mark_interrupted(error, payload_extras=payload)
        elif status == RunStatus.FAILED:
            assert isinstance(error, Exception)
            run.mark_failed(error, payload_extras=payload)
        else:
            run.mark_completed(result, payload_extras=payload)
    return abort
