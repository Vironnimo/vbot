"""One running or retained command: output, end detection, stop and delivery.

The record owns its process from launch to release. Two tasks drive it: the
reader feeds the output pipe into ``CommandOutput``; the supervisor waits for
the shell's exit and then for the processes it left running. A command has no
time limit of its own: it runs until it ends or something stops it. Every
decision runs on the Event Loop; process queries and kills run through the
blocking runner, log file writes through the blocking runner as well, and
output cleaning on the output host's worker.

End of a command: the shell exited, and either its processes and output ended, or the
processes still running were quiet for ``COMMAND_LEFTOVER_QUIET_SECONDS`` (no
output, no new process, at most ``IDLE_CPU_SECONDS`` of CPU time). An end that
something outside vBot caused, such as ``taskkill /T`` on the shell, is an
ordinary end. Processes still running at the end keep the record live until
they end or are stopped, by vBot or from outside; the record is finished once
none runs. Once only recognized incidental toolchain helpers remain after
the shell exits, they are terminated without changing the command's outcome.

A wait with idle detection follows the processes over its last
``COMMAND_IDLE_WINDOW_SECONDS`` and says whether they were quiet in the same
sense (``idle``); nothing else follows them while the shell runs.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePath
from typing import Any

from core.runs import RunExecutionOwner
from core.utils.logging import get_logger
from core.utils.workers import cancel_and_wait

from ._command_delivery import CommandDelivery
from ._command_output import CommandOutput
from ._command_types import (
    COMMAND_DRAIN_SECONDS,
    COMMAND_IDLE_WINDOW_SECONDS,
    COMMAND_LEFTOVER_QUIET_SECONDS,
    COMMAND_PROGRESS_LINES,
    COMMAND_PROGRESS_SECONDS,
    COMMAND_STOP_GRACE_SECONDS,
    CommandOwner,
    CommandProcess,
    CommandReport,
    CommandReportFormatter,
    CommandStatus,
    CommandStopError,
    CommandWaitOutcome,
    CompletionSink,
    NotRunReason,
    OutputCallback,
    SshOutputAllowed,
    StopReason,
    command_status,
)
from ._process_wait import wait_or_sleep
from .process_tree import (
    IDLE_CPU_SECONDS,
    TREE_POLL_SECONDS,
    KillNotConfirmedError,
    ProcessTreeFacts,
    RunningProcess,
)

_LOGGER = get_logger("tools.command_manager")
# The console host of a windowless console is a member of the command's Job; it
# exits with the last process attached to that console and is no command work.
_CONSOLE_HOST = "conhost.exe"

BlockingRunner = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class CommandServices:
    """What every command record of one manager shares."""

    trigger_service: CompletionSink | None
    monotonic: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    # Command-owned work and an independent lane for terminating its process tree.
    run_blocking: BlockingRunner
    stop_blocking: BlockingRunner
    # A background command's status may have changed.
    changed: Callable[[str], None]
    # Only whether it will still wake its Session may have changed: nothing to save.
    announce: Callable[[str], None]
    checkpoint: Callable[[str], None]
    flush: Callable[[str], Awaitable[None]]
    already_delivered: Callable[[str, CommandOwner, str], Awaitable[bool]] | None
    ssh_output_allowed: SshOutputAllowed | None = None


@dataclass(slots=True)
class _QuietWatch:
    """The baseline of the current quiet period of a command's processes."""

    activity: int = -1
    since: float = 0.0
    cpu_seconds: float = 0.0
    started: int = 0


class CommandRecord:
    """One command from its launch until the manager forgets it."""

    def __init__(
        self,
        command_id: str,
        *,
        owner: CommandOwner,
        generation_id: str | None,
        process: CommandProcess,
        command: str,
        description: str | None,
        workdir: PurePath,
        origin_run_id: str,
        execution_owner: RunExecutionOwner | None,
        formatter: CommandReportFormatter,
        output: CommandOutput,
        log_path: Path | None,
        services: CommandServices,
        not_run_codes: Mapping[int, NotRunReason] | None = None,
        consumed_once_secrets: bool = False,
        ssh_host: str | None = None,
    ) -> None:
        self.command_id = command_id
        self.owner = owner
        self.origin_run_id = origin_run_id
        self.execution_owner = execution_owner
        self._live_process: CommandProcess | None = process
        self._pid = process.pid
        self._powershell_error: bool | None = None
        self._command = command
        self._description = description
        self._workdir = workdir
        self._ssh_host = ssh_host
        self._output = output
        self._log_path = log_path
        self._services = services
        self._not_run_codes = dict(not_run_codes or {})
        self._not_run: NotRunReason | None = None
        self._consumed_once_secrets = consumed_once_secrets
        self.started_at = services.monotonic()
        # When the last output arrived; None before the first.
        self._output_at: float | None = None
        self._background = False
        self._exit_code: int | None = None
        self._stop_reason: StopReason | None = None
        # Suppress the result while an Agent stop can still show it, or once
        # one succeeded. Multiple callers may race or retry the same stop.
        self._active_agent_stops = 0
        self._agent_stop_reported = False
        # Failed children recorded before vBot stopped the command; later ones
        # ended because of the stop and are no failures of the command.
        self._exits_before_stop: int | None = None
        self._facts: ProcessTreeFacts | None = None
        self._facts_failing = False
        self._ended_at: float | None = None
        self._finished_at: float | None = None
        self._activity = 0
        self._reading_pipe = False
        self._output_incomplete = False
        self._draining = False  # All tracked processes have ended.
        self._eof = asyncio.Event()
        self._ended = asyncio.Event()
        self._finished = asyncio.Event()
        # vBot confirmed the kill of every process of the command.
        self._killed = asyncio.Event()
        self._kills: set[asyncio.Future[Any]] = set()
        self._interrupted = False
        self._stop_lock = asyncio.Lock()
        self._progress = asyncio.Event()
        self._reader_task: asyncio.Task[None] | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._progress_task: asyncio.Task[None] | None = None
        self._delivery = CommandDelivery(
            command_id,
            owner,
            generation_id=generation_id,
            ssh_host=ssh_host,
            formatter=formatter,
            services=services,
        )

    # Facts

    @property
    def ended(self) -> bool:
        return self._ended.is_set()

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    @property
    def finished_at(self) -> float | None:
        """When the last process of the command ended; None while one runs."""
        return self._finished_at

    @property
    def background(self) -> bool:
        return self._background

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def status(self) -> CommandStatus:
        return command_status(
            ended=self.ended,
            stop_reason=self._stop_reason,
            exit_code=self._exit_code,
            not_run=self._not_run,
        )

    @property
    def delivery_pending(self) -> bool:
        """Whether the end delivers the result: armed, and the Agent did not
        stop the command, since its stop call shows the outcome - unless that
        call failed or was cancelled after sending the kill or seeing the end."""
        return self._delivery.armed and (
            self._stop_reason != "agent"
            or (not self._active_agent_stops and not self._agent_stop_reported)
        )

    @property
    def awaits_wake(self) -> bool:
        """Whether the command's end will wake its Session and the sink does not
        hold that result yet: a background command with an armed delivery that
        still runs, or whose result is on its way to the sink."""
        if not self._background or not self.delivery_pending:
            return False
        return not self.ended or self._delivery.handing_over

    @property
    def delivery_body(self) -> str | None:
        return self._delivery.body

    @property
    def _process(self) -> CommandProcess:
        """Only live operations need the process, its pipes and its tree."""
        assert self._live_process is not None
        return self._live_process

    def report(self) -> CommandReport:
        now = self._services.monotonic()
        facts = self._facts
        exits = facts.nonzero_exits if facts is not None else ()
        if self._exits_before_stop is not None:
            exits = exits[: self._exits_before_stop]
        ended_at = self._ended_at if self._ended_at is not None else now
        log_loss = self._output.log_loss
        return CommandReport(
            command_id=self.command_id,
            owner=self.owner,
            pid=self._pid,
            command=self._command,
            description=self._description,
            workdir=self._workdir,
            ssh_host=self._ssh_host,
            powershell_error=(
                self._live_process.powershell_error
                if self._live_process is not None
                else self._powershell_error
            ),
            ended=self.ended,
            finished=self.finished,
            exit_code=self._exit_code,
            stop_reason=self._stop_reason,
            transcript=self._output.transcript(),
            # A file that holds nothing of the output is no copy of it.
            log_path=None if log_loss is not None and not log_loss.kept_bytes else self._log_path,
            failed_programs=tuple(program.describe() for program in exits),
            still_running=(
                facts.running if facts is not None and self.ended and not self.finished else ()
            ),
            background=self._background,
            elapsed_seconds=max(0.0, ended_at - self.started_at),
            silent_seconds=max(
                0.0,
                ended_at - (self.started_at if self._output_at is None else self._output_at),
            ),
            not_run=self._not_run if self.ended and self._stop_reason is None else None,
            log_loss=log_loss,
            output_incomplete=self._output_incomplete,
            jobs_ended=facts is not None and facts.jobs_ended > 0,
            consumed_once_secrets=self._consumed_once_secrets,
        )

    def latest(self, lines: int) -> str:
        return self._output.latest(lines)

    # Lifecycle

    def start(self, *, on_output: OutputCallback | None) -> None:
        self._reader_task = self.start_task(self._read(), "reader")
        self._supervisor_task = self.start_task(self._supervise(), "supervisor")
        if on_output is not None:
            self._progress_task = self.start_task(self._publish_progress(on_output), "progress")

    async def wait(self, seconds: float | None, *, check_idle: bool = False) -> CommandWaitOutcome:
        if seconds is None:
            await self._ended.wait()
            return "ended"
        if seconds <= 0:
            return "ended" if self.ended else "deadline"
        if not check_idle:
            await wait_or_sleep(self._ended, seconds, self._services.sleep)
            return "ended" if self.ended else "deadline"
        deadline = self._services.monotonic() + seconds
        # Only the end of the wait follows the processes.
        lead = seconds - COMMAND_IDLE_WINDOW_SECONDS
        if lead > 0:
            await wait_or_sleep(self._ended, lead, self._services.sleep)
        idle = False if self.ended else await self._quiet_until(deadline)
        if self.ended:
            return "ended"
        return "idle" if idle else "deadline"

    async def _quiet_until(self, deadline: float) -> bool:
        """Follow the processes until *deadline* or the end; whether they stayed
        quiet all along (``_quiet_for``)."""
        quiet = _QuietWatch()
        facts = await self._tree_facts()
        if facts is not None:
            self._quiet_for(quiet, facts)
            baseline = quiet.since
            # Activity sets a new baseline.
            while not self.ended and quiet.since == baseline:
                remaining = deadline - self._services.monotonic()
                if remaining <= 0:
                    return True
                await wait_or_sleep(
                    self._ended, min(TREE_POLL_SECONDS, remaining), self._services.sleep
                )
                facts = None if self.ended else await self._tree_facts()
                if facts is None:
                    break
                self._quiet_for(quiet, facts)
        remaining = deadline - self._services.monotonic()
        if remaining > 0:
            await wait_or_sleep(self._ended, remaining, self._services.sleep)
        return False

    async def wait_finished(self) -> None:
        await self._finished.wait()

    def to_background(self, *, deliver: bool) -> None:
        if not self._background:
            self._background = True
            self._cancel(self._progress_task)
        if deliver and not self.ended:
            self._delivery.armed = True
        self._changed()

    def transfer(self, source: CommandOwner, target: CommandOwner) -> bool:
        if self.owner != source:
            return False
        self.owner = target
        self._changed()
        self._delivery.transfer(self)
        return True

    async def stop(self, reason: StopReason) -> bool:
        """Stop the process tree; return whether this request claimed the command's stop reason.

        The first reason wins. ``scope`` withdraws the result delivery; ``agent``
        delivers nothing more, since the kill's own result shows the outcome.
        Raises ``CommandStopError`` when the kill is not confirmed.

        A stop that sent no kill - the operating system refused it, or the
        stop was cancelled or failed before its kill began - gives its reason
        back. Unless the command ended meanwhile (an interrupt sent before the
        kill can end it), it runs on as if this stop had not happened: an end
        it reaches by itself reports its exit code, and its result is
        delivered unless a ``scope`` stop withdrew the delivery. A stop whose
        kill was sent keeps its reason, also when the kill is not confirmed or
        the stop is cancelled once its kill began (the kill goes on): the end
        the kill causes reads ``stopped``. Such an ``agent`` stop showed no
        end, so that end is delivered.
        """
        claimed = self._request_stop(reason)
        if reason == "scope":
            self.withdraw_delivery()
        froze = False
        # Once the kill began it counts as sent, until it turns out refused.
        kill_sent = False
        # A result already submitted belongs to its delivery until acknowledged.
        can_report = reason == "agent" and self._delivery.body is None
        if can_report:
            self._active_agent_stops += 1
        try:
            async with self._stop_lock:
                # A stop before this one that sent no kill gave its reason back.
                claimed = self._request_stop(reason) or claimed
                if not self.finished and not self._draining and not self._killed.is_set():
                    froze = self._freeze_exits()
                    if not self._interrupted:
                        self._interrupted = True
                        if self._process.interrupt():
                            await wait_or_sleep(
                                self._finished, COMMAND_STOP_GRACE_SECONDS, self._services.sleep
                            )
                    if not self.finished and not self._draining and not self._killed.is_set():
                        kill_sent = True
                        failure = await self._kill()
                        if failure is not None:
                            kill_sent = isinstance(failure, KillNotConfirmedError)
                            raise await self._stop_error(failure) from failure
                        # This kill ended the command: when every stop before
                        # it gave its reason back, the reason is this one's.
                        claimed = self._request_stop(reason) or claimed
            # Cancellation can still prevent the Agent seeing the result while
            # the supervisor drains the output of a confirmed kill.
            await self._finished.wait()
            if can_report:
                self._agent_stop_reported = True
        except BaseException:
            if not kill_sent and not self.ended:
                # The command runs on; what it does from now on is its own.
                if claimed:
                    self._stop_reason = None
                if froze:
                    self._exits_before_stop = None
            raise
        finally:
            if can_report:
                self._active_agent_stops -= 1
                # The end may have been suppressed while these calls waited.
                if self.ended and self._stop_reason == "agent" and self.delivery_pending:
                    self._delivery.submit_result(self)
                self._release_finished_formatter()
            if not self.finished:
                # A failed stop can outlive the foreground caller, especially
                # when a cancelled launch never returned its command id.
                self.to_background(deliver=False)
        return claimed

    def acknowledge(self) -> None:
        """A durable result showed the command's end: deliver nothing more.

        A delivery ``TriggerService`` has not handed over yet is withdrawn; one
        it handed over stays. Before the end, nothing changes.
        """
        if self.ended:
            self.withdraw_delivery()

    def withdraw_delivery(self) -> None:
        """Deliver no result: disarm it, and withdraw one already submitted.

        A submitted result whose delivery already claimed it stays: it is
        delivered once, as submitted.
        """
        self._delivery.withdraw()
        self._services.checkpoint(self.command_id)
        self._announce()

    async def kill_and_release(self) -> bool:
        """Kill every process off the Event Loop, withdraw the delivery and release
        the record (Runtime stop).

        Returns whether the kill was confirmed. The record is released either
        way, so Runtime stop never waits for processes that may still run; an
        unconfirmed kill logs them.
        """
        self._request_stop("shutdown")
        self.withdraw_delivery()
        try:
            if self.finished or self._draining:
                return True
            self._freeze_exits()
            if await self._kill() is not None:
                self._log_abandoned(await self._services.run_blocking(self._running_now))
                return False
            return True
        finally:
            self._abandon()
            await self._output.aclose()

    def kill_now(self) -> bool:
        """``kill_and_release`` with the kill on the calling thread, also without an
        Event Loop."""
        self._request_stop("shutdown")
        self.withdraw_delivery()
        try:
            if self.finished or self._draining:
                return True
            self._freeze_exits()
            try:
                self._process.tree.terminate()
            except OSError:
                self._log_abandoned(self._running_now())
                return False
            self._killed.set()
            return True
        finally:
            self._abandon()
            self._output.close()

    def _log_abandoned(self, survivors: tuple[RunningProcess, ...] | None) -> None:
        _LOGGER.warning(
            "The kill of command %s at shutdown was not confirmed; vBot no longer follows "
            "its processes, which may still run: %s",
            self.command_id,
            "unknown"
            if survivors is None
            else ", ".join(f"{process.name} (pid {process.pid})" for process in survivors),
        )

    def _abandon(self) -> None:
        """Stop following the command and release it: no process runs any
        longer, or vBot gives up on them (Runtime stop)."""
        self._delivery.release_formatter()
        for task in (
            self._reader_task,
            self._supervisor_task,
            self._progress_task,
            self._delivery.task,
        ):
            if task is not None and not task.done():
                # Without a running Event Loop, nothing is left to cancel.
                with contextlib.suppress(RuntimeError):
                    task.cancel()
        self._release()
        # No process runs any longer: a call waiting for the end, or a handoff
        # waiting for the finish, returns.
        if self._ended_at is None:
            self._ended_at = self._services.monotonic()
        if self._finished_at is None:
            self._finished_at = self._services.monotonic()
        for event in (self._ended, self._finished):
            # The flag is set first; waking a waiter fails only on a closed Event Loop.
            with contextlib.suppress(RuntimeError):
                event.set()

    def pending_tasks(self) -> list[asyncio.Task[Any]]:
        return [
            task
            for task in (
                self._reader_task,
                self._supervisor_task,
                self._progress_task,
                self._delivery.task,
            )
            if task is not None and not task.done()
        ]

    # Output

    async def _read(self) -> None:
        try:
            try:
                # The next chunk is read once the previous one is written and
                # cleaned: a command that prints faster waits for its pipe.
                while True:
                    self._reading_pipe = True
                    try:
                        data = await self._process.read()
                    finally:
                        self._reading_pipe = False
                    if not data:
                        break
                    self._activity += 1
                    self._output_at = self._services.monotonic()
                    await self._feed(data)
            except Exception:
                self._output_incomplete = True
                _LOGGER.error(
                    "Reading the output of command %s failed; it keeps running until it "
                    "ends or is stopped",
                    self.command_id,
                    exc_info=True,
                )
                # A failed StreamReader keeps raising. Release its end of the
                # pipe so a writer cannot hang waiting for us to read again.
                self._process.close_output()
            await self._output.end()
        except Exception:
            _LOGGER.error(
                "Completing the output of command %s failed", self.command_id, exc_info=True
            )
        finally:
            self._eof.set()
            self._output_changed()

    async def _feed(self, data: bytes) -> None:
        log_failed = self._output.log_loss is not None
        try:
            await self._output.feed(data)
        except Exception:
            _LOGGER.error(
                "Cleaning the output of command %s failed; its later output is kept uncleaned",
                self.command_id,
                exc_info=True,
            )
        loss = self._output.log_loss
        if not log_failed and loss is not None:
            _LOGGER.warning(
                "Writing the log file of command %s failed; its later output is not written there",
                self.command_id,
                exc_info=loss.error,
            )
        self._output_changed()

    def _output_changed(self) -> None:
        if not self._background:
            self._progress.set()

    async def _publish_progress(self, callback: OutputCallback) -> None:
        try:
            # A callback that moves its own command to the background isn't
            # cancelled by _cancel. It must not wait for another update.
            while not self.ended and not self._background:
                await self._progress.wait()
                self._progress.clear()
                if self.ended or self._background:
                    return
                await callback(self._output.latest(COMMAND_PROGRESS_LINES))
                await self._services.sleep(COMMAND_PROGRESS_SECONDS)
        except Exception:
            _LOGGER.warning(
                "Publishing the output of command %s failed; its later output is not published",
                self.command_id,
                exc_info=True,
            )

    # End detection

    async def _supervise(self) -> None:
        try:
            exit_code = await self._process.wait()
            await self._drain()
            facts = await self._tree_facts()
            self._record_exit(exit_code, facts)
            quiet = _QuietWatch()
            helper_cleanup_failed = False
            while not self._killed.is_set():
                if facts is not None:
                    if not facts.running:
                        break
                    if not helper_cleanup_failed and all(p.helper for p in facts.running):
                        # The shell's outcome is already known. End disposable
                        # helpers without turning that outcome into a stop or
                        # counting the cleanup's exits as failed programs.
                        async with self._stop_lock:
                            self._freeze_exits()
                            failure = await self._kill()
                        if failure is None:
                            facts = replace(facts, running=())
                            break
                        helper_cleanup_failed = True
                        _LOGGER.warning(
                            "Cleaning up helpers of command %s failed; they stay listed",
                            self.command_id,
                            exc_info=failure,
                        )
                    if self.ended:
                        self._follow_leftovers(facts)
                    elif (self._reading_pipe or self._eof.is_set()) and (
                        helper_cleanup_failed
                        or self._quiet_for(quiet, facts) >= COMMAND_LEFTOVER_QUIET_SECONDS
                    ):
                        self._record_end(facts)
                await wait_or_sleep(self._killed, TREE_POLL_SECONDS, self._services.sleep)
                if self._killed.is_set():
                    break
                facts = await self._tree_facts()
            self._draining = True
            await self._finish_output()
            if facts is not None:
                facts = replace(facts, running=())
            await self._finish(facts)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.error(
                "Following command %s failed; attempting to stop its processes",
                self.command_id,
                exc_info=True,
            )
            await self._finish_after_supervisor_error()

    async def _finish_after_supervisor_error(self) -> None:
        self._output_incomplete = True
        self._draining = False
        async with self._stop_lock:
            if not self.ended:
                self._stop_reason = self._stop_reason or "supervisor_error"
                self._exit_code = None
            self._freeze_exits()
            if not self._killed.is_set():
                failure: Exception | None
                try:
                    failure = await self._kill()
                except Exception as error:
                    failure = error
                if failure is not None:
                    _LOGGER.warning(
                        "Stopping command %s after supervision failed was not confirmed",
                        self.command_id,
                        exc_info=failure,
                    )
        # A failed kill can leave a live tree. Keep it owned and stoppable.
        while not self._killed.is_set():
            if await self._services.run_blocking(self._running_now) == ():
                break
            await wait_or_sleep(self._killed, TREE_POLL_SECONDS, self._services.sleep)
        self._draining = True
        try:
            await self._finish_output()
        except Exception:
            _LOGGER.error(
                "Draining output after supervision failed (command=%s)",
                self.command_id,
                exc_info=True,
            )
            if self._reader_task is not None:
                await cancel_and_wait(self._reader_task)
        await self._finish(replace(self._facts, running=()) if self._facts is not None else None)

    def _record_exit(self, exit_code: int, facts: ProcessTreeFacts | None) -> None:
        """The shell exited: keep its exit code while the tree and output settle.

        Processes that cannot be inspected (*facts* None) may still run: the
        command keeps running, so its call moves it to the background as any
        running command and it stays listed and stoppable, until a later poll
        shows what runs.
        """
        received = self._process.request_received
        if received is not True:
            self._not_run = self._not_run_codes.get(exit_code)
            if received is False and self._not_run is None:
                self._not_run = "request_unreadable"
        self._exit_code = exit_code
        if self._not_run is not None and self._stop_reason is None:
            _LOGGER.warning(
                "Command %s did not run: its shell reported %s",
                self.command_id,
                self._not_run.replace("_", " "),
            )
        if facts is not None:
            self._facts = facts

    def _quiet_for(self, quiet: _QuietWatch, facts: ProcessTreeFacts) -> float:
        """How long the command's processes have been quiet as of *facts*.

        Output, a new process or CPU time beyond a trace (``IDLE_CPU_SECONDS``
        since the baseline) restarts the quiet period and returns 0; so does
        an exit that took its CPU time out of the sum (POSIX counts running
        processes only), and the first look with a new *quiet*.
        """
        now = self._services.monotonic()
        if (
            quiet.activity != self._activity
            or abs(facts.cpu_seconds - quiet.cpu_seconds) > IDLE_CPU_SECONDS
            or facts.started != quiet.started
        ):
            quiet.activity = self._activity
            quiet.since = now
            quiet.cpu_seconds = facts.cpu_seconds
            quiet.started = facts.started
            return 0.0
        return now - quiet.since

    def _follow_leftovers(self, facts: ProcessTreeFacts) -> None:
        """After the end: keep the processes still running current.

        Listeners hear when one ended or started a child, so a view of what still runs
        follows; the command's status stays as it ended.
        """
        before = {process.pid for process in self._facts.running} if self._facts else set()
        self._facts = facts
        if before != {process.pid for process in facts.running}:
            self._changed()

    def _record_end(self, facts: ProcessTreeFacts | None) -> None:
        if self.ended:
            return
        if facts is not None:
            self._facts = facts
        self._ended_at = self._services.monotonic()
        self._ended.set()
        self._cancel(self._progress_task)
        if self._background and self.delivery_pending:
            self._delivery.submit_result(self)
        self._changed()

    async def _finish(self, facts: ProcessTreeFacts | None) -> None:
        """No process of the command runs any longer: fix the outcome and release."""
        # EOF and exit already decided the result. A slow close is not more
        # command runtime and must not publish another live output update.
        self._record_end(facts)
        if self._facts is not None and self._facts.running:
            self._facts = replace(self._facts, running=())
        await self._output.aclose()
        if self.finished:
            return
        self._release()
        self._finished_at = self._services.monotonic()
        self._finished.set()
        self._release_finished_formatter()
        self._changed()

    def _release_finished_formatter(self) -> None:
        # A failed or cancelled Agent stop can still need to submit the
        # suppressed result, even after the supervisor signals the finish.
        if self.finished and not self._active_agent_stops:
            self._delivery.release_formatter()

    def _release(self) -> None:
        # The supervisor can observe exit before a worker confirms its kill.
        # Keep both handles alive until every admitted kill finishes.
        process = self._live_process
        if process is None or any(not task.done() for task in self._kills):
            return
        with contextlib.suppress(Exception):
            process.tree.close()
        with contextlib.suppress(Exception):
            process.close()
        # The report outlives the process. close() freezes any final host signal.
        with contextlib.suppress(Exception):
            self._powershell_error = process.powershell_error
        self._live_process = None

    async def _tree_facts(self) -> ProcessTreeFacts | None:
        """The command's processes now, without the console host; None when unknown."""
        if self.finished:
            return self._facts
        try:
            facts: ProcessTreeFacts = await self._services.run_blocking(self._process.tree.facts)
        except Exception:
            if not self._facts_failing:
                self._facts_failing = True
                _LOGGER.warning(
                    "Could not inspect the processes of command %s; process activity is unknown",
                    self.command_id,
                    exc_info=True,
                )
            return None
        if self._facts_failing:
            self._facts_failing = False
            _LOGGER.info("Inspecting the processes of command %s recovered", self.command_id)
        running = tuple(
            process for process in facts.running if process.name.lower() != _CONSOLE_HOST
        )
        return replace(facts, running=running)

    async def _drain(self) -> None:
        await wait_or_sleep(self._eof, COMMAND_DRAIN_SECONDS, self._services.sleep)

    async def _finish_output(self) -> None:
        # A writer outside the tracked tree can keep writing indefinitely.
        # Bound new input, then finish logging and cleaning every buffered byte.
        await self._drain()
        if not self._eof.is_set() and self._process.close_output():
            self._output_incomplete = True
        await self._eof.wait()

    # Stopping

    def _request_stop(self, reason: StopReason) -> bool:
        """Claim *reason* for a command that runs and has none yet; whether it did."""
        if self._stop_reason is not None or self.ended or self._draining:
            return False
        self._stop_reason = reason
        return True

    def _freeze_exits(self) -> bool:
        """Before vBot interrupts or kills: count the failed child exits so far.

        Exits recorded later were caused by the stop and are no failures of
        the command, also for processes left running after its end. Returns
        whether this call fixed the count.
        """
        if self._exits_before_stop is not None:
            return False
        try:
            self._exits_before_stop = self._process.tree.exit_count()
        except Exception:
            return False
        return True

    def _running_now(self) -> tuple[RunningProcess, ...] | None:
        """The command's processes still running, without the console host; None
        when unknown. Blocks."""
        try:
            running = self._process.tree.facts().running
        except Exception:
            return None
        return tuple(process for process in running if process.name.lower() != _CONSOLE_HOST)

    async def _kill(self) -> OSError | None:
        """Kill every process of the command; the error when that is not confirmed.

        Once begun, the kill runs to its end even when the caller is cancelled.
        """
        kill = asyncio.ensure_future(self._services.stop_blocking(self._process.tree.terminate))
        self._kills.add(kill)
        kill.add_done_callback(self._release_after_kill)
        try:
            await asyncio.shield(kill)
        except asyncio.CancelledError:
            kill.add_done_callback(self._cancelled_kill_ended)
            raise
        except OSError as error:
            return error
        self._killed.set()
        return None

    def _release_after_kill(self, kill: asyncio.Future[Any]) -> None:
        self._kills.discard(kill)
        if self.finished:
            self._release()

    async def _stop_error(self, failure: OSError) -> CommandStopError:
        """The error of a kill that was not confirmed, naming the processes still running."""
        facts = await self._tree_facts()
        return CommandStopError(
            f"Could not stop command {self.command_id}: the operating system did not "
            "confirm that its processes ended",
            survivors=facts.running if facts is not None else (),
            kill_sent=isinstance(failure, KillNotConfirmedError),
        )

    def _cancelled_kill_ended(self, kill: asyncio.Future[Any]) -> None:
        """The kill of a stop that was cancelled meanwhile ended."""
        if kill.cancelled():
            return
        error = kill.exception()
        if error is None:
            self._killed.set()
        else:
            _LOGGER.warning(
                "The kill of command %s, whose stop was cancelled, was not confirmed; "
                "it stays listed",
                self.command_id,
                exc_info=error,
            )

    # Helpers

    def _changed(self) -> None:
        if self._background:
            self._services.changed(self.command_id)

    def _announce(self) -> None:
        if self._background:
            self._services.announce(self.command_id)

    def start_task(self, coroutine: Coroutine[Any, Any, None], label: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine, name=f"command-{label}:{self.command_id}")
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[None]) -> None:
        # Retained reports outlive the Run. Even a cancelled progress Task can
        # hold its callback (and the Run's history) through its traceback.
        if task is self._progress_task:
            self._progress_task = None
        elif task is self._reader_task:
            self._reader_task = None
        elif task is self._supervisor_task:
            self._supervisor_task = None
        elif task is self._delivery.task:
            self._delivery.task = None
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.error("Command task %s failed", task.get_name(), exc_info=task.exception())

    @staticmethod
    def _cancel(task: asyncio.Task[Any] | None) -> None:
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()


__all__ = ["BlockingRunner", "CommandRecord", "CommandServices"]
