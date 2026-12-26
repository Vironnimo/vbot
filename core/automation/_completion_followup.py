"""Resolve completion origins, group compatible wakes and admit follow-up Runs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from contextlib import suppress
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

from core.automation._completion_receipts import (
    _claim,
    _completion_message,
    _completion_receipts,
    _CompletionBucket,
    _CompletionNotice,
    _join_run,
    _subagent_messages,
)
from core.automation._cron_jobs import CronJobValidationError, CronServiceError
from core.chat import ChatMessage, ChatSessionError
from core.runs import (
    ActiveRunError,
    Run,
    RunAdmissionBlockedError,
    RunContinuationSource,
    RunKind,
    RunStatus,
)
from core.sessions import SessionAddress
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.automation._completion import _CompletionDeliveryCoordinator

_LOGGER = get_logger("automation")

_COMPLETION_RETRY_INITIAL_SECONDS = 0.25


def _schedule_options(
    source: RunContinuationSource | None, *, delegated: bool = False
) -> dict[str, Any]:
    options: dict[str, Any] = {}
    if source is None:
        return options
    if delegated or source.parent_source is not None or source.schedule_id is not None:
        options["continuation_source"] = source
    if source.schedule_id is not None:
        options.update(
            schedule_id=source.schedule_id,
            notification_policy=source.notification_policy,
            completion_activity=source.completion_activity,
            contributes_to_agent_activity=False,
        )
        if source.schedule_scope is not None:
            options["schedule_scope"] = source.schedule_scope
        if source.run_overrides is not None and not source.run_overrides.is_empty:
            options["run_overrides"] = source.run_overrides
    return options


async def _wait_for_terminal_run(run: Run) -> None:
    try:
        await run.wait()
    except Exception:
        # Status and cancel_reason on the Run are the authoritative facts here;
        # completion delivery must continue after failed or cancelled work.
        return


async def _restore_command_source(
    coordinator: _CompletionDeliveryCoordinator,
    bucket: _CompletionBucket,
    first: _CompletionNotice,
    pending: list[_CompletionNotice],
) -> None:
    """Recover an evicted command origin before deciding whether or where to wake."""
    from core.automation.auto_resume import restore_continuation_source

    generation_id = first.expected_session_generation_id
    assert generation_id is not None

    def same_origin(notice: _CompletionNotice) -> bool:
        return (
            notice.origin_run_id == first.origin_run_id
            and notice.expected_session_generation_id == generation_id
        )

    # A sibling may already be bound while we looked up another origin.
    # Rebinding would give the same Schedule distinct delivery callbacks.
    options = next(
        (
            n.schedule_options
            for n in pending
            if not n.restore_command_source
            and n.execution_owner is None
            and n.id.startswith("command:")
            and same_origin(n)
        ),
        None,
    )
    if options is None and coordinator._sessions is not None:
        with suppress(ChatSessionError, CronServiceError):
            source = await restore_continuation_source(
                coordinator._sessions,
                coordinator._cron(),
                bucket.address,
                generation_id,
                first.origin_run_id,
            )
            # Older Schedules can still lack a configuration digest after
            # binding. They cannot prove this command belongs to today's job.
            _check_command_source(coordinator, source)
            options = _schedule_options(source)

    # Collect after the await: siblings may have arrived or been withdrawn.
    notices = [
        notice
        for notice in bucket.notices.values()
        if notice.restore_command_source and same_origin(notice)
    ]
    if options is None:
        # A move can invalidate the address during lookup. Retry in the
        # destination bucket before treating the origin as unverifiable.
        if error := await coordinator._follow_moved_sessions(bucket, notices):
            raise error from None
        for notice in bucket.still_pending(notices):
            notice.suppress_run = True
        coordinator._changed(bucket.address)
    else:
        for notice in notices:
            notice.schedule_options = options.copy()
            notice.restore_command_source = False


def _check_command_source(
    coordinator: _CompletionDeliveryCoordinator, source: RunContinuationSource | None
) -> None:
    """Check the original configuration again at admission, after Chat preflight."""
    while source is not None:
        if source.schedule_id is not None:
            cron = coordinator._cron()
            if cron is None or not cron.can_retry_run(
                SessionAddress(source.project_id, source.agent_id, source.session_id),
                source.schedule_id,
                source.schedule_scope,
            ):
                raise CronJobValidationError("The original Automation has changed.")
        source = source.parent_source


async def deliver_follow_ups(
    coordinator: _CompletionDeliveryCoordinator, bucket: _CompletionBucket
) -> None:
    """Wait at Run boundaries, then admit one follow-up per compatible group."""
    address = bucket.address
    admission_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
    lookup_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
    try:
        while bucket.notices:
            boundary_run = next(iter(bucket.notices.values())).boundary_run
            if boundary_run is not None:
                await _wait_for_terminal_run(boundary_run)
                await asyncio.sleep(0)
                if (
                    boundary_run.status == RunStatus.CANCELLED
                    and boundary_run.cancel_reason == "user"
                ):
                    coordinator._suppress_origin(address, boundary_run.id)
                    for notice in bucket.notices.values():
                        if notice.boundary_run is not boundary_run:
                            continue
                        notice.suppress_run = True
                    coordinator._changed(address)
                pending = bucket.drop_read(
                    [
                        notice
                        for notice in bucket.notices.values()
                        if notice.boundary_run is boundary_run
                    ],
                )
            else:
                # One event-loop turn collects sibling completions that become
                # ready together while the Session is already idle.
                await asyncio.sleep(0)
                active_run = coordinator._active_run(address)
                if active_run is not None:
                    coordinator._move_idle_notices_to_run(bucket, active_run)
                    continue
                pending = [
                    notice for notice in bucket.notices.values() if notice.boundary_run is None
                ]

            if not pending:
                continue
            suppressed = [notice for notice in pending if notice.suppress_run or not notice.wake]
            if suppressed:
                await coordinator._persist_without_run(address, bucket, suppressed)
                continue

            active_run = coordinator._active_run(address)
            if active_run is not None:
                _join_run(pending, active_run)
                continue

            hold = coordinator._held_wakes.get(address)
            if hold is not None and not hold.is_set():
                await hold.wait()
                continue

            first = pending[0]
            try:
                # Live commands and checkpoints pin the original Run and
                # generation. Keep notices withdrawable during lookup, then
                # reconsider the boundary before grouping by source.
                unresolved = next((n for n in pending if n.restore_command_source), None)
                if unresolved is not None:
                    await _restore_command_source(coordinator, bucket, unresolved, pending)
                    lookup_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
                    continue
                # A Schedule owns its destination. A Channel used elsewhere in
                # this Session cannot take delivery of its background results.
                reply_surface = (
                    await coordinator._latest_reply_surface(address)
                    if coordinator._run_relay is not None
                    and first.schedule_options.get("schedule_id") is None
                    else None
                )
            except Exception:
                if lookup_retry_delay == _COMPLETION_RETRY_INITIAL_SECONDS:
                    _LOGGER.warning(
                        "Cannot read completion source or reply surface; retrying "
                        "(agent=%s session=%s)",
                        address.agent_id,
                        address.session_id,
                        exc_info=True,
                    )
                lookup_retry_delay = await coordinator._retry_delay(lookup_retry_delay)
                continue
            lookup_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
            # Reconsider the next source if the first notice was withdrawn
            # during lookup, since it may have a different destination.
            pending = bucket.still_pending(pending)
            if not pending or pending[0] is not first:
                continue
            if any(notice.suppress_run for notice in pending):
                # Stop all can cross the reply-surface lookup above.
                continue
            owner = pending[0].execution_owner
            pending = [notice for notice in pending if notice.execution_owner == owner]
            settings = pending[0].schedule_options.get("run_overrides")
            schedule_id = pending[0].schedule_options.get("schedule_id")
            continuation_source = pending[0].schedule_options.get("continuation_source")
            expected_generation = pending[0].expected_session_generation_id
            # Neither direct settings nor a Sub-Agent's captured Parent
            # ancestry may be borrowed by a different completion source.
            pending = [
                notice
                for notice in pending
                if notice.schedule_options.get("run_overrides") == settings
                and notice.schedule_options.get("continuation_source") == continuation_source
                and notice.expected_session_generation_id == expected_generation
                and (settings is None or notice.schedule_options.get("schedule_id") == schedule_id)
            ]
            _claim(pending, True)
            try:
                await coordinator._protect_notices(address, pending)
                if coordinator._secrets is not None and (
                    error := await coordinator._follow_moved_sessions(bucket, pending)
                ):
                    raise error
                _claim(pending, False)
                if coordinator._stopping:
                    return
                pending = coordinator._reject_inadmissible_owned(
                    address, bucket, bucket.still_pending(pending)
                )
                if not pending or any(notice.suppress_run for notice in pending):
                    continue
                _claim(pending, True)
                expected_generation = pending[0].expected_session_generation_id
                message = _completion_message(pending, follow_up=owner is None)
                if owner is not None:
                    # Each origin keeps its exact lifetime owner even if a target
                    # Session is later reused by unrelated work.
                    if coordinator._owned_run_starter is None:
                        raise RuntimeError("owned completion starter is unavailable")
                    start = coordinator._owned_run_starter(
                        address,
                        owner,
                        message,
                        tuple(notice.id for notice in pending),
                        partial(bucket.acknowledge, pending),
                        **(
                            {"expected_session_generation_id": expected_generation}
                            if expected_generation is not None
                            else {}
                        ),
                    )
                else:
                    subagent_messages = _subagent_messages(pending)
                    receipts = _completion_receipts(pending)
                    schedule_options = pending[0].schedule_options
                    if any(
                        notice.schedule_options.get("schedule_id")
                        != schedule_options.get("schedule_id")
                        for notice in pending
                    ):
                        schedule_options = {}
                    if (
                        expected_generation is not None
                        and continuation_source is not None
                        and any(n.id.startswith("command:") for n in pending)
                    ):
                        schedule_options = dict(
                            schedule_options,
                            start_guard=partial(
                                _check_command_source, coordinator, continuation_source
                            ),
                        )
                    start = coordinator._chat_loop.start_run(
                        address.agent_id,
                        message,
                        session_id=address.session_id,
                        internal=True,
                        reply_surface=reply_surface,
                        project_id=address.project_id,
                        input_persisted_hook=partial(bucket.acknowledge, pending),
                        run_kind=RunKind.SYSTEM,
                        expected_session_generation_id=expected_generation,
                        **schedule_options,
                        # An empty note never reaches the Model; it carries
                        # the display record ahead of the input note.
                        context_note=(
                            replace(
                                ChatMessage.note("", subagent_messages=subagent_messages),
                                completion_receipts=receipts,
                            )
                            if subagent_messages or receipts
                            else None
                        ),
                    )
                run = await _start_follow_up(bucket, start)
                if run is None:
                    _claim(pending, False)
                    continue
            except RunAdmissionBlockedError as error:
                _claim(pending, False)
                if owner is not None:
                    # A stale owner (closed group, retired Extension) never
                    # becomes admissible again: fail its results terminally,
                    # as submission and the Session-write fallback do.
                    pending = coordinator._reject_inadmissible_owned(
                        address, bucket, bucket.still_pending(pending)
                    )
                    if not pending:
                        continue
                active_run = coordinator._active_run(address)
                if active_run is not None:
                    # A draining Run can still take the results at its next
                    # request boundary while new admission stays blocked.
                    _join_run(pending, active_run)
                    continue
                # A lifecycle guard holds admission and does not announce its
                # end, so retry with a bounded backoff.
                _LOGGER.debug(
                    "Completion Run admission blocked (agent=%s session=%s reason=%s); "
                    "retrying in %.2f seconds",
                    address.agent_id,
                    address.session_id,
                    error,
                    admission_retry_delay,
                )
                admission_retry_delay = await coordinator._retry_delay(admission_retry_delay)
                continue
            except ActiveRunError:
                _claim(pending, False)
                # Another ingress won the idle-session race. Keep the exact
                # notices pending and collect everything that finishes while
                # that Run is active.
                active_run = coordinator._active_run(address)
                if active_run is not None:
                    _join_run(pending, active_run)
                else:
                    await asyncio.sleep(0)
                continue
            except Exception as error:
                _claim(pending, False)
                if await coordinator._follow_moved_sessions(bucket, pending) is not None:
                    admission_retry_delay = await coordinator._retry_delay(admission_retry_delay)
                    continue
                pending = bucket.still_pending(pending)
                if not pending:
                    continue
                if owner is not None:
                    # An owned delivery must never bypass closed admission by
                    # falling back to an arbitrary Session write.
                    bucket.fail(pending, error)
                    continue
                # Starting a follow-up Run is only the wake-up mechanism.
                # The durable delivery boundary is the Session note, so a
                # start failure degrades to a non-waking System Reminder.
                _LOGGER.warning(
                    "Completion Run start failed (agent=%s session=%s); persisting without a Run",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )
                for notice in pending:
                    if bucket.notices.get(notice.id) is notice:
                        notice.boundary_run = None
                await coordinator._persist_without_run(address, bucket, pending)
                continue

            admission_retry_delay = _COMPLETION_RETRY_INITIAL_SECONDS
            if (
                reply_surface is not None
                and reply_surface.kind == "channel"
                and coordinator._run_relay is not None
            ):
                try:
                    await coordinator._run_relay(run, reply_surface)
                except Exception:
                    _LOGGER.error(
                        "Completion Run relay failed (agent=%s session=%s surface=%s)",
                        address.agent_id,
                        address.session_id,
                        reply_surface.kind,
                        exc_info=True,
                    )
                    await _wait_for_terminal_run(run)
            else:
                await _wait_for_terminal_run(run)
            # If execution failed before the initiating note reached disk,
            # retain the evidence without recursively starting another Run.
            # Results already in the Session need nothing more.
            bucket.acknowledge([notice for notice in pending if notice.read_after is not None])
            # The producer can cancel its waiter without withdrawing the
            # result. Only acknowledgement removes a persisted notice;
            # a finished Future alone does not prove its input committed.
            undelivered = bucket.still_pending(pending)
            # The Run ended before its message reached the Session.
            _claim(undelivered, False)
            if undelivered:
                for notice in undelivered:
                    notice.suppress_run = True
                coordinator._changed(address)
                await coordinator._persist_without_run(address, bucket, undelivered)
    except BaseException as error:
        closing = coordinator._stopping and isinstance(error, asyncio.CancelledError)
        if not closing:
            # Closing settles the remaining notices itself (see ``aclose``).
            bucket.fail(list(bucket.notices.values()), error)
        if isinstance(error, asyncio.CancelledError):
            raise
    finally:
        if not bucket.notices and coordinator._buckets.get(address) is bucket:
            coordinator._buckets.pop(address, None)


async def _start_follow_up(bucket: _CompletionBucket, start: Awaitable[Run]) -> Run | None:
    bucket.start_stop = None
    task = bucket.start_task = asyncio.ensure_future(start)
    try:
        run = await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if bucket.start_stop is not None and current is not None and not current.cancelling():
            return None
        raise
    finally:
        bucket.start_task = None
    if bucket.start_stop is not None:
        reason, initiator = bucket.start_stop
        run.request_cancel(reason=reason, initiator=initiator)
        await _wait_for_terminal_run(run)
        return None
    return run
