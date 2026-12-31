"""Live, non-canonical activity transcripts for Sub-Agent Sessions.

Each Sub-Agent Session has one Markdown file that receives the visible activity
of all its followed Runs in start order. The file is protected from cleanup
while a Run is followed or a Parent delivery is pending; retention counts from
the last Run or delivery to finish.

The Event Loop only builds each file's Markdown text. One process-wide ordered
writer thread creates, appends to and completes every activity file, so a slow
or stalled disk never blocks the loop and each file receives its text in the
order it was produced. Buffered text is handed to the writer at most every
``_FLUSH_INTERVAL_SECONDS`` and at once when the file ends; the writer appends
each chunk with its own open, write and close, so the file stays readable while
the Run works.

When too many chunks wait for the writer, new Assistant output text is dropped
and a note marks the gap; headings, Tool lines and status lines are always
written. A watcher that falls behind its Run's event stream still writes the
Run's outcome once the Run has ended.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections import OrderedDict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    ASSISTANT_OUTPUT_EVENT,
    RUN_CANCELLED_EVENT,
    RUN_COMPLETED_EVENT,
    RUN_FAILED_EVENT,
    RUN_INTERRUPTED_EVENT,
    TOOL_CALL_RESULT_EVENT,
    TOOL_CALL_STARTED_EVENT,
    Run,
    RunEvent,
    RunStatus,
)
from core.sessions import SessionAddress
from core.storage.temp_files import TemporaryFileLease, TemporaryFileManager
from core.utils.logging import get_logger
from core.utils.workers import OrderedWorker

_LOGGER = get_logger("subagents.activity")

_WRITER = OrderedWorker(name="subagent-activity")
# Handed-off chunks (of every activity file) beyond which a chunk holding only
# Assistant output text is dropped. Chunks with headings, Tool lines or status
# lines are always handed off.
_PENDING_WRITE_LIMIT = 256
_PENDING_GAP_LIMIT = 512
_NO_LIMIT = sys.maxsize
# Readers poll the file for progress, not tokens; batching bounds hand-offs.
_FLUSH_INTERVAL_SECONDS = 0.25
_SECTION_END = "\n\n"
# Read by the Parent Agent in place of text that never reached the file.
_MISSING_ACTIVITY_NOTE = (
    "_[Part of the activity is missing here; the Sub-Agent's result is not affected.]_\n\n"
)
_DROPPED_TEXT_NOTE = _SECTION_END + _MISSING_ACTIVITY_NOTE


class SubAgentActivity:
    """Own one Sub-Agent Session's temporary Markdown activity file.

    Only the writer thread touches the file and its lease; every other method
    runs on the Event Loop and never waits for the disk.
    """

    def __init__(
        self,
        temporary_files: TemporaryFileManager,
        lease: TemporaryFileLease,
        path: Path,
        header: str,
        pending_gaps: OrderedDict[Path, None],
    ) -> None:
        self._temporary_files = temporary_files
        # Writer thread only: the lease protecting the file, while one is held.
        self._lease: TemporaryFileLease | None = lease
        self._lease_path = lease.path
        self._lease_users: set[str] = set()
        self._path = path
        self._header = header
        # Followed Runs whose watch has not finished, in start order.
        self._watches: list[tuple[Run, asyncio.Task[None]]] = []
        # Strong reference: the event loop keeps only weak references to tasks,
        # so an unsaved watch task may be garbage-collected mid-execution. Each
        # watch waits for the one before it, so Runs appear in start order.
        self._watch_task: asyncio.Task[None] | None = None
        # Whether text is accepted: from a watch's start until its outcome.
        self._open = False
        self._buffer: list[str] = []
        # Whether the buffer holds text that must never be dropped.
        self._buffer_kept = False
        self._flush_timer: asyncio.TimerHandle | None = None
        # Assistant text was dropped; the next handed-off chunk marks the gap.
        self._text_dropped = False
        self._drop_logged = False
        # Writer thread only: a failed append lost text the next one marks.
        self._pending_gaps = pending_gaps
        self._write_failed = path in pending_gaps
        self._write_failure_logged = False

    @property
    def path(self) -> Path:
        """Return the activity file's resolved path."""
        return self._path

    @classmethod
    async def create(
        cls,
        temporary_files: TemporaryFileManager,
        *,
        agent_id: str,
        session_id: str,
        path: Path,
        pending_gaps: OrderedDict[Path, None] | None = None,
    ) -> SubAgentActivity | None:
        """Allocate the file and write non-sensitive identity metadata.

        The file is created on the writer thread and stays protected until its
        first followed Run ends; ``None`` means it is unavailable, which affects
        observability only. A supplied path resumes the same generation's transcript.
        """
        header = (
            "# Sub-Agent activity\n\n"
            f"- Agent: `{agent_id}`\n"
            f"- Session: `{session_id}`\n"
            f"- Created: {_utc_timestamp()}\n\n"
        )
        created: list[SubAgentActivity] = []

        def allocate() -> None:
            activity = cls._allocate(
                temporary_files,
                header,
                agent_id,
                session_id,
                path,
                pending_gaps if pending_gaps is not None else OrderedDict(),
            )
            if activity is not None:
                created.append(activity)

        try:
            await _WRITER.call_async(allocate)
        except asyncio.CancelledError:
            # The file exists but nobody will follow it: start its retention.
            for activity in created:
                activity.release()
            raise
        return created[0] if created else None

    @classmethod
    def _allocate(
        cls,
        temporary_files: TemporaryFileManager,
        header: str,
        agent_id: str,
        session_id: str,
        path: Path,
        pending_gaps: OrderedDict[Path, None],
    ) -> SubAgentActivity | None:
        lease: TemporaryFileLease | None = None
        try:
            lease = temporary_files.reopen(path)
            path = lease.path.resolve()
            activity = cls(temporary_files, lease, path, header, pending_gaps)
            activity._initialize_if_empty()
        except OSError as error:
            if lease is not None:
                lease.finish()
            _LOGGER.warning(
                "Sub-agent activity file unavailable agent=%s session=%s: %s",
                agent_id,
                session_id,
                error,
            )
            return None
        return activity

    def follow(self, run: Run) -> asyncio.Task[None]:
        """Append one Run's visible activity once the Runs followed before it are written."""
        previous = self._watch_task
        task = asyncio.create_task(self._watch(run, previous), name=f"subagent-activity:{run.id}")
        self._watch_task = task
        entry = (run, task)
        self._watches.append(entry)
        task.add_done_callback(lambda _done: self._watches.remove(entry))
        return task

    def release(self) -> None:
        """Start the retention of a file whose first Run never started."""
        if self._watch_task is None:
            _WRITER.hand_off(self._finish_lease, limit=_NO_LIMIT)

    def track_delivery(
        self,
        delivery: asyncio.Future[None],
        *,
        delivery_id: str,
        run_id: str,
        parent: SessionAddress,
        answer_ids: tuple[str, ...] = (),
    ) -> None:
        """Record acceptance and the coordinator's persistence acknowledgement.

        The Future resolves only once the Parent has stored the message. This
        is a delivery receipt, not evidence the Parent Model has read it.
        Status writes survive a closed watcher and keep the file's lease alive.
        """
        identity = (
            f"Delivery `{delivery_id}`; Run `{run_id}`; "
            f"Parent `{parent.project_id or ''}/{parent.agent_id}/{parent.session_id}`."
        )
        if answer_ids:
            identity += " Answers: " + ", ".join(f"`{value}`" for value in answer_ids) + "."

        def record(status: str, *, pending: bool) -> None:
            self._flush()
            text = _heading(_utc_timestamp(), "Parent delivery") + identity + f"\n{status}\n\n"
            _WRITER.hand_off(
                partial(self._write_delivery, delivery_id, text, pending=pending), limit=_NO_LIMIT
            )

        def finished(done: asyncio.Future[None]) -> None:
            if done.cancelled():
                status = "Cancelled before delivery was confirmed."
            elif error := done.exception():
                status = f"Delivery failed: {error}"
            else:
                status = "Delivered: stored in the Parent Session."
            record(status, pending=False)

        record("Pending: submitted for delivery to the Parent Session.", pending=True)
        delivery.add_done_callback(finished)

    def _write_delivery(self, delivery_id: str, text: str, *, pending: bool) -> None:
        """Write a status and update its protection, on the writer thread."""
        key = f"delivery:{delivery_id}"
        if pending:
            self._hold_lease(key)
        self._append(text)
        if not pending:
            self._release_lease(key)

    async def drain(self) -> None:
        """Wait until the text produced so far is on disk.

        Once a followed Run has ended this includes its outcome: its watcher
        finishes first. A Run still working is not waited for.
        """
        ended = [task for run, task in self._watches if run.status is not RunStatus.RUNNING]
        if ended:
            await asyncio.wait(ended)
        if self._open:
            self._flush()
        await _WRITER.drain()

    @staticmethod
    async def drain_writer() -> None:
        """Include final chunks handed off by already released watchers."""
        await _WRITER.drain()

    async def _watch(self, run: Run, previous: asyncio.Task[None] | None) -> None:
        if previous is not None:
            await asyncio.wait({previous})
        self._open = True
        _WRITER.hand_off(partial(self._hold_lease, run.id), limit=_NO_LIMIT)
        assistant_open = False
        first_event = True
        replay_tail: list[str] | None = None
        outcome: tuple[str, str] | None = None

        def close_assistant(final: str | None = None) -> None:
            nonlocal assistant_open, replay_tail
            if assistant_open:
                if replay_tail is not None:
                    self._write(final or "".join(replay_tail), kept=True)
                self._write(_SECTION_END, kept=True)
            assistant_open = False
            replay_tail = None

        try:
            self._write(_status_text(_utc_timestamp(), "running", run_id=run.id), kept=True)
            async for event in run.subscribe():
                if first_event:
                    first_event = False
                    if event.sequence > 1:
                        # A complete answer cannot recover earlier Tool activity.
                        self._write(_MISSING_ACTIVITY_NOTE, kept=True)
                        # The replay window may start inside an Assistant message.
                        # Keep its suffix only as a fallback until finalization.
                        replay_tail = []
                if event.type == ASSISTANT_OUTPUT_DELTA_EVENT:
                    delta = event.payload.get("content_delta")
                    if not isinstance(delta, str) or not delta:
                        continue
                    if not assistant_open:
                        self._write(_heading(event.timestamp, "Assistant"), kept=True)
                        assistant_open = True
                    if replay_tail is not None:
                        replay_tail.append(delta)
                    else:
                        self._write(delta, kept=False)
                    continue

                if event.type == ASSISTANT_OUTPUT_EVENT:
                    message = event.payload.get("message")
                    content = message.get("content") if isinstance(message, dict) else None
                    if not assistant_open and isinstance(content, str) and content:
                        self._write(
                            _heading(event.timestamp, "Assistant") + content + _SECTION_END,
                            kept=True,
                        )
                    close_assistant(content if isinstance(content, str) else None)
                    continue

                if event.type in (TOOL_CALL_STARTED_EVENT, TOOL_CALL_RESULT_EVENT):
                    close_assistant()
                    self._write(_tool_text(event), kept=True)
                    continue

                terminal_status = _terminal_status(event)
                if terminal_status is not None:
                    close_assistant()
                    outcome = (event.timestamp, terminal_status)

            if outcome is None:
                # The stream ended before the Run did: the Run evicted this
                # watcher for falling behind. Mark the gap and take the outcome
                # from the Run once it has ended.
                _LOGGER.warning(
                    "Sub-agent activity missed Run events (run=%s path=%s)", run.id, self.path
                )
                close_assistant()
                self._write(_MISSING_ACTIVITY_NOTE, kept=True)
                await _run_ended(run)
                outcome = (run.updated_at, run.status.value)
            self._write(_status_text(*outcome, run_id=run.id), kept=True)
        except Exception as error:
            _LOGGER.warning(
                "Sub-agent activity watcher stopped path=%s run=%s: %s",
                self.path,
                run.id,
                error,
            )
        finally:
            self._close(run.id)

    def _write(self, text: str, *, kept: bool) -> None:
        """Buffer text for the writer; it is handed off within the flush interval."""
        if not self._open:
            return
        self._buffer.append(text)
        self._buffer_kept = self._buffer_kept or kept
        if self._flush_timer is None:
            self._flush_timer = asyncio.get_running_loop().call_later(
                _FLUSH_INTERVAL_SECONDS, self._flush
            )

    def _flush(self) -> None:
        """Hand the buffered text to the writer without waiting for it."""
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None
        if not self._buffer:
            return
        text = "".join(self._buffer)
        kept = self._buffer_kept
        self._buffer.clear()
        self._buffer_kept = False
        if self._text_dropped:
            text = _DROPPED_TEXT_NOTE + text
        limit = _NO_LIMIT if kept else _PENDING_WRITE_LIMIT
        if _WRITER.hand_off(partial(self._append, text), limit=limit):
            self._text_dropped = False
            return
        self._text_dropped = True
        if not self._drop_logged:
            self._drop_logged = True
            _LOGGER.warning(
                "Sub-agent activity output dropped: its writer is behind (path=%s)", self.path
            )

    def _close(self, run_id: str) -> None:
        """Hand off the remaining text and the lease completion; ignore later text."""
        if not self._open:
            return
        self._flush()
        self._open = False
        _WRITER.hand_off(partial(self._release_lease, run_id), limit=_NO_LIMIT)

    def _hold_lease(self, key: str) -> None:
        self._lease_users.add(key)
        self._reopen_lease()

    def _release_lease(self, key: str) -> None:
        self._lease_users.discard(key)
        self._finish_lease()

    def _reopen_lease(self) -> None:
        """Protect the file again for the next followed Run, on the writer thread."""
        if self._lease is not None:
            return
        try:
            self._lease = self._temporary_files.reopen(self._lease_path)
            self._initialize_if_empty()
        except (OSError, ValueError) as error:
            _LOGGER.warning("Sub-agent activity file unavailable (path=%s): %s", self._path, error)

    def _initialize_if_empty(self) -> None:
        if not self._path.stat().st_size:
            self._path.write_text(self._header, encoding="utf-8", newline="")
            self._write_failed = False
            self._pending_gaps.pop(self._path, None)

    def _finish_lease(self) -> None:
        """Start the file's retention, on the writer thread."""
        if self._lease is not None and not self._lease_users:
            self._lease.finish()
            self._lease = None

    def _record_gap(self) -> None:
        self._write_failed = True
        self._pending_gaps[self._path] = None
        self._pending_gaps.move_to_end(self._path)
        if len(self._pending_gaps) > _PENDING_GAP_LIMIT:
            self._pending_gaps.popitem(last=False)

    def _append(self, text: str) -> None:
        """Append one chunk on the writer thread; the close flushes it."""
        if self._lease is None:
            # Opening in append mode could recreate a file that Storage refused.
            self._record_gap()
            return
        try:
            with self._path.open("a", encoding="utf-8", errors="replace", newline="") as handle:
                if self._write_failed:
                    handle.write(_DROPPED_TEXT_NOTE)
                handle.write(text)
        except OSError as error:
            self._record_gap()
            if not self._write_failure_logged:
                self._write_failure_logged = True
                _LOGGER.warning("Sub-agent activity write failed (path=%s): %s", self._path, error)
            return
        if self._write_failed:
            self._write_failed = False
            self._pending_gaps.pop(self._path, None)


async def _run_ended(run: Run) -> None:
    """Wait until *run* has ended, whatever its outcome."""
    # ``Run.wait`` reports a failed, cancelled or interrupted outcome by raising
    # it; the caller reads the outcome from ``run.status`` instead.
    with contextlib.suppress(Exception):
        await run.wait()


def _heading(timestamp: str, label: str) -> str:
    return f"## {timestamp} — {label}\n\n"


def _tool_text(event: RunEvent) -> str:
    tool_call = event.payload.get("tool_call")
    name = tool_call.get("name") if isinstance(tool_call, dict) else None
    if not isinstance(name, str) or not name:
        name = "unknown"
    if event.type == TOOL_CALL_STARTED_EVENT:
        display = event.payload.get("display")
        summary = display.get("summary") if isinstance(display, dict) else None
        detail = f" — {summary}" if isinstance(summary, str) and summary.strip() else ""
        state = f"started{detail}"
    else:
        result = event.payload.get("result")
        completed = isinstance(result, dict) and result.get("ok") is True
        state = "completed" if completed else "failed"
    return f"{_heading(event.timestamp, 'Tool')}`{name}` {state}\n\n"


def _status_text(timestamp: str, status: str, *, run_id: str | None = None) -> str:
    run_detail = f" (`{run_id}`)" if run_id else ""
    return f"{_heading(timestamp, 'Run status')}{status}{run_detail}\n\n"


def _terminal_status(event: RunEvent) -> str | None:
    return {
        RUN_COMPLETED_EVENT: "completed",
        RUN_FAILED_EVENT: "failed",
        RUN_CANCELLED_EVENT: "cancelled",
        RUN_INTERRUPTED_EVENT: "interrupted",
    }.get(event.type)


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat()


__all__ = ["SubAgentActivity"]
