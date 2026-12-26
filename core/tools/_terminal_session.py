"""One interactive Terminal Session: process I/O, screen, activity and delivery."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncGenerator, Callable, Coroutine, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from core.runs import RunExecutionOwner
from core.secrets._references import EMPTY_MASKER
from core.secrets.agent_secrets import SecretMasker
from core.storage.temp_files import TemporaryFileLease
from core.tools import terminal_backend
from core.tools._terminal_remote import RemoteStopError, RemoteTerminalAdapter
from core.tools._terminal_vt_types import (
    EmulatorUpdate,
    ScreenObservation,
)
from core.tools.terminal_backend import TerminalAdapter
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

from ._process_wait import wait_or_sleep
from ._terminal_activity import (
    PROCESS_SAMPLE_SECONDS,
    ProcessSample,
    QuietRestart,
    TerminalActivity,
)
from ._terminal_attention import TerminalNotices
from ._terminal_log import TerminalLog
from ._terminal_notices import notice_output_limit
from ._terminal_output import TerminalOutput
from ._terminal_render_host import TerminalScreen
from ._terminal_shell_state import ShellState
from ._terminal_state import (
    _CONDITIONS,
    TERMINAL_REPAINT_WINDOW_SECONDS,
    TerminalAlreadyAttachedError,
    TerminalInfo,
    TerminalLaunch,
    TerminalManagerError,
    TerminalNotOwnedError,
    TerminalObservation,
    TerminalOwner,
    TerminalSessionServices,
    TerminalStreamEvent,
    WaitEnded,
    _log_task_failure,
    _new_terminal_stream,
    _utc_now,
    _validate_dimensions,
)
from ._terminal_updates import TerminalUpdate
from ._terminal_waits import TerminalWaits
from ._terminal_workers import TerminalWorkers, lifecycle_workers
from ._terminal_writing import TerminalWriting
from .process_tree import TREE_POLL_SECONDS, ProcessTree, sample_process_tree

_LOGGER = get_logger("tools.terminal_manager")
_OPERATOR_READ_HISTORY_LINES = 30


class TerminalSession:
    """Own one terminal process: its output, rendered screen, activity and attention.

    The screen revision names the content an observation saw: program output
    that may change the screen and real input advance it; a resize and the
    program's redraw for the new size do not, so input guarded with the
    revision of a delivered screen still applies after an operator resize.
    """

    def __init__(
        self,
        terminal_id: str,
        *,
        owner: TerminalOwner | None,
        adapter: TerminalAdapter,
        screen: TerminalScreen,
        launch: TerminalLaunch,
        call_name: str,
        group_id: str | None,
        origin_run_id: str | None,
        execution_owner: RunExecutionOwner | None,
        log_path: Path | None,
        log_handle: BinaryIO | None,
        log_lease: TemporaryFileLease | None,
        cleanup: Callable[[], None] | None,
        services: TerminalSessionServices,
        observer: ProcessTree | None = None,
        shell_environment: Mapping[str, str] | None = None,
    ) -> None:
        """*observer* watches the program's process tree, whose CPU time and new
        processes show work its output does not."""
        self.terminal_id = terminal_id
        self.owner = owner
        self.lifecycle_owner = owner
        self.attachment = owner
        self.call_name = call_name
        self.group_id = group_id
        self.origin_run_id = origin_run_id
        self.execution_owner = execution_owner
        self.started_at = _utc_now()
        self.finished_at: datetime | None = None
        self.exit_code: int | None = None
        self._launch = launch
        # The prompt and folder an integrated shell reports (Permission Rules).
        self.shell_state = (
            ShellState(str(launch.cwd), shell_environment) if launch.shell is not None else None
        )
        self._workers = TerminalWorkers()
        self._adapter = adapter
        self._services = services
        self._lock = asyncio.Lock()
        self._termination_lock = asyncio.Lock()
        self._remote_stop: asyncio.Event | None = None
        self._observer = observer
        self._activity = TerminalActivity(
            repaint_window=TERMINAL_REPAINT_WINDOW_SECONDS,
            quiet_seconds=services.activity_quiet_seconds,
            idle_seconds=services.idle_seconds,
        )
        self._title = ""
        self._alternate_screen = False
        self._output_count = 0
        self._settles = 0
        self._quiet_pending = False
        self._shown_outputs = 0
        self._snapshot_on_settle = False
        self._suppress_exit_attention = False
        self._stopped = False
        self._termination_pending = False
        self._termination_targets: list[Any] = []
        self._output_event = asyncio.Event()
        self._reader_task: asyncio.Task[None] | None = None
        self._settle_task: asyncio.Task[None] | None = None
        self._sample_task: asyncio.Task[None] | None = None
        self._stream_sequence = 0
        self._stream = _new_terminal_stream()
        self._cleanup = cleanup
        self._tree_killed = asyncio.Event()
        self._output = TerminalOutput(
            terminal_id,
            screen,
            TerminalLog(terminal_id, log_path, log_handle, log_lease),
            lock=self._lock,
            services=services,
            finished=lambda: self.finished,
            background=self._background,
            replaced=self._screen_replaced,
        )
        self._notices = TerminalNotices(
            terminal_id,
            output=self._output,
            services=services,
            info=self.info,
            origin=lambda: (
                self._writing.origin_run_id or self.origin_run_id,
                self._writing.execution_owner,
            ),
            background=self._background,
            publish=self._publish_state,
            signal=lambda: self._waits.signal_change(),
        )
        self._waits = TerminalWaits(
            self._output, self._notices, self._activity, services, self._lock
        )
        self._writing = TerminalWriting(
            terminal_id,
            adapter=adapter,
            workers=self._workers,
            output=self._output,
            notices=self._notices,
            waits=self._waits,
            activity=self._activity,
            services=services,
            lock=self._lock,
            info=self.info,
            before_input=self._running_before_input,
            restart=self._restart_quiet,
            publish=self._publish_state,
            output_event=self._output_event,
            execution_owner=execution_owner,
        )

    # Facts

    @property
    def state(self) -> str:
        return self._activity.state

    @property
    def finished(self) -> bool:
        return self._activity.finished

    @property
    def pid(self) -> int:
        return self._adapter.pid

    @property
    def launch(self) -> TerminalLaunch:
        return self._launch

    def info(self) -> TerminalInfo:
        remote = self._adapter if isinstance(self._adapter, RemoteTerminalAdapter) else None
        metadata = remote.metadata if remote is not None else {}
        return TerminalInfo(
            terminal_id=self.terminal_id,
            owner=self.owner,
            lifecycle_owner=self.lifecycle_owner,
            attachment=self.attachment,
            state=self._activity.state,
            command=str(metadata.get("command", self._launch.command)),
            arguments=tuple(metadata.get("args", self._launch.arguments)),
            launch_command=self._launch.launch_command,
            launch_arguments=self._launch.launch_arguments,
            call_name=self.call_name,
            group_id=self.group_id,
            cwd=self._launch.cwd.with_segments(str(metadata.get("workdir", self._launch.cwd))),
            pid=self._adapter.pid,
            started_at=self.started_at,
            finished_at=self.finished_at,
            exit_code=self.exit_code,
            title=self._title,
            columns=self._output.screen.columns,
            rows=self._output.screen.rows,
            alternate_screen=self._alternate_screen,
            screen_revision=self._output.revision,
            attention=self._notices.current,
            attention_revision=self._notices.revision,
            acknowledged_attention_revision=self._notices.acknowledged_revision,
            log_path=self._output.log.path,
            stopped=self._stopped,
            permission_scope=self._launch.permission_scope,
            shell=self._launch.shell,
            computer_id=self._launch.computer_id,
            computer_name=self._launch.computer_name,
            computer_online=(
                self._adapter.online if isinstance(self._adapter, RemoteTerminalAdapter) else True
            ),
            launch_pending=remote.launch_pending if remote is not None else False,
            launch_note=str(metadata.get("note", "")),
        )

    # Lifecycle

    def start(self) -> None:
        """Start reading output."""
        self._reader_task = self._background(self._read(), "reader")
        self._publish_state()

    async def terminate(self, *, suppress_attention: bool) -> None:
        """Stop the process tree; a failure leaves the Session unfinished for a retry."""
        async with self._termination_lock:
            if self._termination_pending or not self.finished:
                await settle_before_cancelling(self._terminate(suppress_attention))
            elif suppress_attention:
                self._notices.cancel()

    def _record_stop(self, suppress_attention: bool) -> None:
        if suppress_attention:
            self._suppress_exit_attention = True
            self._notices.cancel()
        if not self.finished:
            self._stopped = True
        self._cancel_task(self._settle_task)
        self._cancel_task(self._sample_task)

    async def _terminate(self, suppress_attention: bool) -> None:
        if self._termination_pending or not self.finished:
            remote = isinstance(self._adapter, RemoteTerminalAdapter)
            if remote:
                # The Desktop can refuse a stop before it reaches the process.
                # Preserve natural exit delivery until it confirms the stop.
                self._remote_stop = asyncio.Event()
            else:
                self._record_stop(suppress_attention)
                self._termination_pending = True
            try:
                await lifecycle_workers.for_owner(self).run(self._kill_tree)
            except RemoteStopError as error:
                raise TerminalManagerError(
                    f"Could not stop terminal {self.terminal_id}: {error}."
                ) from error
            except OSError as error:
                raise TerminalManagerError(
                    f"Could not stop terminal {self.terminal_id}: the operating system did not "
                    "end its processes, so they can still be running"
                ) from error
            else:
                if remote:
                    self._record_stop(suppress_attention)
            finally:
                if self._remote_stop is not None:
                    self._remote_stop.set()
                    self._remote_stop = None
            self._termination_pending = False
            self._tree_killed.set()
        await lifecycle_workers.for_owner(self).run(self._adapter.close)
        self._workers.close()
        reader = self._reader_task
        if reader is not None and reader is not asyncio.current_task() and not reader.done():
            _, pending = await asyncio.wait({reader}, timeout=5)
            if pending:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
        if not self.finished:
            await self._mark_finished()

    async def shutdown(self) -> None:
        """Leave remote PTYs to their Desktop and stop local trees off the Event Loop."""
        if isinstance(self._adapter, RemoteTerminalAdapter):
            self.stop_now()
        else:
            self._notices.cancel(abandon=True)
            await self.terminate(suppress_attention=True)

    def stop_now(self) -> bool:
        """Synchronously stop the process for Runtime shutdown; False if the tree survived."""
        self._suppress_exit_attention = True
        self._notices.cancel(abandon=True)
        if isinstance(self._adapter, RemoteTerminalAdapter):
            # Runtime shutdown runs synchronously on its own Event Loop. The
            # Desktop owns these processes and detects a new server instance.
            self._adapter.detach()
            self._workers.close()
            for pending in self.pending_tasks():
                self._cancel_task(pending)
            self._finish_files()
            return True
        if self._termination_pending or not self.finished:
            self._termination_pending = True
            try:
                self._kill_tree()
            except OSError:
                return False
            self._termination_pending = False
        self._adapter.close()
        self._workers.close()
        for task in (
            self._reader_task,
            self._settle_task,
            self._sample_task,
            self._output.redraw_task,
        ):
            self._cancel_task(task)
        self._finish_files()
        return True

    def _kill_tree(self) -> None:
        """Kill the process tree (blocking); OSError when that is not confirmed."""
        if isinstance(self._adapter, RemoteTerminalAdapter):
            self._adapter.terminate()
            return
        terminal_backend.terminate_process_tree(self._adapter, targets=self._termination_targets)

    async def program_runs(self, program: str) -> bool:
        """Probe the program on the computer that owns this Terminal's PTY."""
        try:
            return await self._workers.query(self._services.program_probe, self.pid, program)
        except EOFError:
            return False

    def pending_tasks(self) -> list[asyncio.Task[Any]]:
        """Background tasks to await after ``stop_now``."""
        if self._termination_pending:
            return []
        return self._output.log.pending_tasks() + [
            task
            for task in (
                self._reader_task,
                self._settle_task,
                self._sample_task,
                self._notices.task,
                self._output.redraw_task,
                self._writing.writer_task,
            )
            if task is not None and not task.done()
        ]

    def release(self) -> None:
        """Drop a finished Session's retained resources when it leaves the catalog."""
        self._workers.close()
        self._notices.cancel(abandon=True)
        self._cancel_task(self._output.redraw_task)
        self._finish_files()
        self._output.screen.close()
        for kind in ("render", "skipped", "end_check", "process_sample"):
            _CONDITIONS.ended((self.terminal_id, kind))

    # Waiting

    async def _await_end(self) -> None:
        """Wait until the Session's process has ended, or vBot killed it.

        Output has ended or can no longer be read, so the process is polled
        until it exits.
        """
        while not self._tree_killed.is_set():
            if await self._processes_ended():
                return
            await wait_or_sleep(self._tree_killed, TREE_POLL_SECONDS, self._services.sleep)

    async def _processes_ended(self) -> bool:
        """Whether the Session's process has ended; False while that is unknown."""
        key = (self.terminal_id, "end_check")
        try:
            ended = not await self._workers.query(self._adapter.is_alive)
        except Exception:
            if _CONDITIONS.started(key):
                _LOGGER.warning(
                    "Terminal process check failed; the Session stays live until its "
                    "processes are confirmed ended (terminal=%s)",
                    self.terminal_id,
                    exc_info=True,
                )
            return False
        if _CONDITIONS.ended(key):
            _LOGGER.info("Terminal process check recovered (terminal=%s)", self.terminal_id)
        return ended

    async def wait_for_program(
        self,
        *,
        deadline: float,
        pattern: re.Pattern[str] | None,
        after_revision: int,
        on_match: Callable[[str], None] | None = None,
    ) -> WaitEnded:
        return await self._waits.wait_for_program(
            deadline=deadline, pattern=pattern, after_revision=after_revision, on_match=on_match
        )

    async def wait_for_reply(self, *, deadline: float, after_quiet: int | None) -> WaitEnded:
        return await self._waits.wait_for_reply(deadline=deadline, after_quiet=after_quiet)

    async def wait_started(self, *, deadline: float) -> None:
        await self._waits.wait_started(deadline=deadline)

    def acknowledge_exit(self) -> None:
        self._notices.acknowledge_exit()

    def acknowledge_attention(self, revision: int) -> None:
        self._notices.acknowledge(revision)

    # Attachment

    def attach(
        self,
        attachment: TerminalOwner,
        *,
        origin_run_id: str,
        execution_owner: RunExecutionOwner | None,
    ) -> bool:
        """Bind this Session to one Agent Session; True when the binding is new."""
        self._writing.require_live()
        if self.attachment is not None and self.attachment != attachment:
            raise TerminalAlreadyAttachedError(
                "Terminal Session is already attached to another vBot Session."
            )
        changed = self.attachment is None
        if changed:
            self._output.new_attachment()
        self.attachment = attachment
        self.follow_from(origin_run_id, execution_owner)
        self._notices.acknowledged_revision = self._notices.revision
        restart = self._activity.attach(delivery_pending=self._notices.pending())
        if restart is not None:
            self._restart_quiet(restart)
        if changed:
            self._publish_state()
        return changed

    def follow_from(self, run_id: str, execution_owner: RunExecutionOwner | None) -> None:
        self._writing.origin_run_id = run_id
        self._writing.execution_owner = execution_owner

    def detach(self) -> None:
        """Clear the attachment and its delivery state without touching the process."""
        self._notices.cancel()
        self.attachment = None
        self._output.new_attachment()
        self._writing.origin_run_id = None
        self._writing.execution_owner = None
        self._activity.detach()
        self._publish_state()

    def transfer(self, source: TerminalOwner, target: TerminalOwner) -> bool:
        """Move matching lifecycle and attachment scopes; reroute a pending delivery."""
        lifecycle_matches = self.lifecycle_owner == source
        attachment_matches = self.attachment == source
        if not lifecycle_matches and not attachment_matches:
            return False
        attention = self._notices.current
        pending = attachment_matches and attention is not None and self._notices.running()
        if pending:
            self._notices.cancel()
        if lifecycle_matches:
            self.lifecycle_owner = target
        if attachment_matches:
            self.attachment = target
            self._output.attachment_generation += 1
        self._publish_state()
        if pending and attention is not None:
            self._notices.schedule(attention)
        return True

    # Input and size

    async def send_input(
        self,
        *,
        text: str | None,
        key: str | None,
        expected_screen_revision: int | None,
        origin_run_id: str,
        data: str | None = None,
        execution_owner: RunExecutionOwner | None = None,
    ) -> dict[str, Any]:
        return await self._writing.send_input(
            text=text,
            key=key,
            expected_screen_revision=expected_screen_revision,
            origin_run_id=origin_run_id,
            data=data,
            execution_owner=execution_owner,
        )

    async def send_operator_input(
        self,
        data: str,
        *,
        expected_screen_revision: int | None = None,
        expected_program: str | None = None,
    ) -> None:
        await self._writing.send_operator_input(
            data,
            expected_screen_revision=expected_screen_revision,
            expected_program=expected_program,
        )

    async def release_focus(self) -> None:
        await self._writing.release_focus()

    async def resize(self, columns: int, rows: int) -> dict[str, Any]:
        """Resize the PTY and the rendered screen together."""
        _validate_dimensions(columns, rows)
        async with self._output.geometry_lock:
            self._writing.require_live()
            if (columns, rows) != (self._output.screen.columns, self._output.screen.rows):
                # A resize to the current dimensions would only make the
                # program repaint, so it is skipped.
                await settle_before_cancelling(self._resize_screen(columns, rows))
            return {
                "terminal_id": self.terminal_id,
                "state": self.state,
                "columns": columns,
                "rows": rows,
                "screen_revision": self._output.revision,
            }

    async def resize_for_agent(self, columns: int, rows: int, *, deadline: float) -> bool:
        """Resize for the attached Agent, then wait until the program redrew.

        The wait ends at the first quiet boundary after the resize, once the
        repaint window passed without output that showed something new (the
        program does not redraw), when the program ends, or at *deadline*.
        False when the terminal already had this size.
        """
        _validate_dimensions(columns, rows)
        async with self._output.geometry_lock:
            self._writing.require_live()
            if (columns, rows) == (self._output.screen.columns, self._output.screen.rows):
                return False
            settles, shown = self._settles, self._shown_outputs
            await settle_before_cancelling(self._resize_screen(columns, rows, restart_quiet=True))
        services = self._services
        silent_until = services.monotonic() + TERMINAL_REPAINT_WINDOW_SECONDS
        while not self.finished and self._settles == settles:
            change = self._waits.change
            now = services.monotonic()
            silent = self._shown_outputs == shown
            if now >= deadline or (silent and now >= silent_until):
                break
            await wait_or_sleep(
                change, (silent_until if silent else deadline) - now, self._services.sleep
            )
        return True

    async def _resize_screen(self, columns: int, rows: int, *, restart_quiet: bool = False) -> None:
        """Resize with incoming frames queued until the renderer has the new geometry."""
        await self._workers.query(self._adapter.resize, rows, columns)
        async with self._lock:
            self._writing.require_live()
            self._output.resizes.append((self._output.log.size, columns, rows))
            contents = None
            try:
                contents = await self._output.screen.resize(columns, rows)
            except Exception as error:
                self._output.render_failed(error, self._output.log.size)
            self._output.last_view = None
            self._output.resize_count += 1
            self._activity.expect_redraw(self._services.monotonic(), resize=contents)
            self._publish_state()
            if restart_quiet and self._activity.state == "working":
                # Work in progress settles after its redraw.
                self._restart_quiet(QuietRestart(self._activity.generation, False))

    # Observation

    async def snapshot(
        self,
        *,
        lines: int,
        start_line: int | None,
        incremental: bool = False,
        update_limit: int | None = None,
        owner: TerminalOwner | None = None,
    ) -> dict[str, Any]:
        generation = self._output.attachment_generation

        def check_attachment() -> None:
            if owner is not None and (
                self.attachment != owner or self._output.attachment_generation != generation
            ):
                raise TerminalNotOwnedError(
                    "The terminal attachment changed while reading its output."
                )

        async with self._lock:
            for _ in range(3):
                check_attachment()
                masker = self._services.masker or EMPTY_MASKER
                result = await self._output.snapshot(
                    self.info(),
                    self._activity.idle_reason,
                    lines=lines,
                    start_line=start_line,
                    incomplete_output=self._incomplete_output(),
                    generation=generation,
                    masker=masker,
                    incremental=incremental,
                    update_limit=update_limit,
                )
                check_attachment()
                if masker.same_terminal_protection(self._services.masker or EMPTY_MASKER):
                    return result
        raise TerminalManagerError("Terminal output protection changed while reading. Try again.")

    def _incomplete_output(self) -> bool:
        return self._output.read_failure is not None or (
            self.finished
            and isinstance(self._adapter, RemoteTerminalAdapter)
            and not self._adapter.output_complete
        )

    def acknowledge_screen(self, observation: TerminalObservation) -> bool:
        """Remember a durably delivered screen without consuming a later resize.

        The Agent has seen it: an idle boundary showing the same screen wakes
        nobody, and an idle delivery of that screen on its way is cancelled
        (its boundary can come before the result is durable).
        """
        if observation.attachment_generation != self._output.attachment_generation:
            return False
        if self._output.acknowledge(observation) and observation.signature is not None:
            self._activity.acknowledge(observation.signature)
        attention = self._notices.current
        if (
            attention is not None
            and attention.kind == "idle"
            and attention.details.get("screen_revision") == observation.screen_revision
        ):
            self._notices.acknowledge(attention.revision)
        return True

    async def read_for_operator(self, *, live_masker: SecretMasker | None = None) -> dict[str, Any]:
        """Read the screen without changing any Agent's observation or binding."""
        async with self._lock:
            screen = await self._output.screen.screen_text()
            page = await self._output.screen.page(
                start_line=None, limit=_OPERATOR_READ_HISTORY_LINES
            )
            info = self.info()
            live_view = (
                {
                    "live_screen": await self._output.screen.guard_rows(
                        screen, page["screen_start_line"], live_masker, running=not info.finished
                    )
                }
                if live_masker and screen
                else {}
            )
        return {
            "terminal": self._services.operator_summary(info),
            "screen": screen,
            **live_view,
            "scrollback": page,
            "bracketed_paste": self._writing.bracketed_paste,
        }

    async def watch(self) -> AsyncGenerator[TerminalStreamEvent]:
        """Yield an authoritative VT snapshot followed by sequenced live events."""
        async with self._lock:
            after_sequence = self._stream_sequence
            ready: TerminalStreamEvent = {
                "type": "terminal_ready",
                "sequence": after_sequence,
                "terminal": self._services.operator_summary(self.info()),
                "ansi": await self._output.screen.ansi_snapshot(),
            }
            already_finished = self.finished
        yield ready
        if already_finished:
            return
        async with contextlib.aclosing(
            self._stream.subscribe(after_sequence=after_sequence)
        ) as events:
            async for event in events:
                yield event

    # Output and activity

    async def _read(self) -> None:
        """Read output, then keep the Session live until its processes have ended.

        The end of output - EOF, a closed PTY, or a failure to read or handle
        it - is no end of the program: the Session finishes only once its
        process has ended, or once vBot killed it, which ends the wait or
        cancels this task.
        """
        ended = False
        try:
            await self._output.read(self._adapter, self._workers, self._render_output)
            await self._await_end()
            ended = True
        except asyncio.CancelledError:
            # Only a kill or a shutdown cancels the reader, after it stopped the processes.
            ended = True
            raise
        finally:
            if ended:
                await settle_before_cancelling(self._mark_finished())

    async def _render_output(self, received: str) -> None:
        """Log, stream and render one chunk of output; the lock is held.

        A failing log or renderer degrades the Session instead of ending it:
        its output keeps being read, so the program neither stalls nor ends.
        """
        shell_changed = False
        if self.shell_state is not None:
            previous_cwd = self.shell_state.cwd
            self.shell_state.feed(received)
            shell_changed = self.shell_state.cwd != previous_cwd
        update = await self._output.append(
            received, alternate=self._alternate_screen, publish=self._publish_output
        )
        modes_changed = update is not None and (
            update.application_cursor != self._writing.application_cursor
            or update.focus_reporting != self._writing.focus_reporting
            or update.bracketed_paste != self._writing.bracketed_paste
        )
        facts_changed = False
        if update is not None:
            if update.cleared_line is not None:
                self._output.cleared(update.cleared_line)
            facts_changed = await self._apply_update(update)
        signals = () if update is None else update.signals
        effect = self._activity.output(
            self._services.monotonic(),
            attached=self.attachment is not None,
            delivery_pending=self._notices.superseded_by_output(signals),
            signals=signals,
            # A screen that missed the output cannot tell what changed.
            view="new" if update is None else update.view_change,
        )
        if effect.changes_screen or shell_changed or modes_changed:
            self._output.revision += 1
        if effect.restart is not None:
            self._writing.last_output_at = self._services.monotonic()
            self._shown_outputs += 1
            self._restart_quiet(effect.restart)
        if effect.state_changed or facts_changed:
            self._publish_state()
        self._output_count += 1
        self._output_event.set()
        self._waits.signal_change()

    async def _screen_replaced(
        self, update: EmulatorUpdate | None, cleared_line: int | None
    ) -> None:
        if update is not None:
            if cleared_line is not None:
                self._output.cleared(cleared_line)
            # Replies to queries the program sent long ago would arrive as input now.
            await self._apply_update(update._replace(responses="", alternate_exited=False))
        # Its content can differ from what any result showed.
        self._output.revision += 1
        if _CONDITIONS.ended((self.terminal_id, "render")):
            _LOGGER.info("Terminal screen drawn anew from its log (terminal=%s)", self.terminal_id)
        settle = self._settle_task
        if self.finished_at is None and (settle is None or settle.done()):
            # The quiet boundary the screen missed while it was behind.
            generation = self._activity.generation
            self._settle_task = self._background(
                self._settle_after_quiet(generation), f"settle:{generation}"
            )
        self._publish_state()
        self._waits.signal_change()

    async def _apply_update(self, update: EmulatorUpdate) -> bool:
        """Apply what rendering found; True when the title or the alternate screen changed."""
        if update.responses:
            # Terminal protocol replies, not input: they start no activity. Whether
            # a program that can no longer read them still runs is checked apart.
            self._writing.queue_protocol(update.responses)
        paste_disabled = self._writing.observe_modes(update)
        facts_changed = (update.title, update.alternate_screen) != (
            self._title,
            self._alternate_screen,
        )
        self._title = update.title
        self._alternate_screen = update.alternate_screen
        if update.alternate_exited:
            try:
                await self._publish_snapshot()
            except Exception:
                # Viewers resynchronize at the next snapshot instead.
                _LOGGER.warning(
                    "Could not render the snapshot of terminal=%s", self.terminal_id, exc_info=True
                )
        if update.alternate_exited or paste_disabled:
            self._snapshot_on_settle = True
        return facts_changed

    def _restart_quiet(self, restart: QuietRestart) -> None:
        if self.finished_at is not None:
            return
        if restart.supersede_delivery:
            self._notices.cancel()
        self._cancel_task(self._settle_task)
        generation = restart.generation
        self._quiet_pending = True
        self._settle_task = self._background(
            self._settle_after_quiet(generation), f"settle:{generation}"
        )
        sampler = self._sample_task
        if (
            self._observer is not None
            and self._activity.cycle_open
            and (sampler is None or sampler.done())
        ):
            self._sample_task = self._background(self._sample_cycle(), "sample")

    async def _settle_after_quiet(self, generation: int) -> None:
        """Run the quiet boundary of one activity generation, then its idle boundary
        when the program declared or showed the end of its work, or else at the
        latest at the fallback (``TerminalActivity``)."""
        services = self._services
        try:
            await services.sleep(self._activity.settle_delay(services.monotonic()))
            async with self._lock:
                observation = await self._observe_unchanged(generation)
                if observation is None:
                    return
                previous = self.state
                settled = self._activity.settle(
                    generation,
                    observation,
                    attached=self.attachment is not None,
                    seen=self._screen_seen(),
                )
                if settled is None:
                    return
                if self.state != previous:
                    self._publish_state()
                self._quiet_pending = False
                self._settles += 1
                self._waits.signal_change()
                if (observation.screen or observation.ansi_prefix) and not self._waits.screen_shown:
                    # The first visible output can arrive during a resize.
                    self._waits.screen_shown = True
                    self._waits.signal_change()
                if settled == "activity":
                    self._waits.quiet_boundaries += 1
                    self._waits.signal_change()
                if settled == "repaint" or await self._settle_idle(generation, observation):
                    return
            # Process samples can end the cycle earlier; without them, nothing
            # but the fallback can.
            fallback_at = self._activity.fallback_at(generation)
            if fallback_at is None:
                return
            await services.sleep(max(0.0, fallback_at - services.monotonic()))
            async with self._lock:
                observation = await self._observe_unchanged(generation)
                if observation is not None:
                    await self._settle_idle(generation, observation)
        except asyncio.CancelledError:
            return

    async def _sample_cycle(self) -> None:
        """Sample the program's processes while a cycle of work runs; once its output
        is quiet, each sample can end the cycle."""
        services = self._services
        try:
            while True:
                await services.sleep(PROCESS_SAMPLE_SECONDS)
                sample = await self._process_sample()
                async with self._lock:
                    activity = self._activity
                    if self.finished or not activity.cycle_open:
                        return
                    now = services.monotonic()
                    if sample is not None:
                        activity.sample(now, sample)
                    # Only the quiet timer records the first visible screen
                    # and wakes reply/resize waiters. A sample at the same
                    # deadline must not retire that cycle before the timer.
                    if self._quiet_pending or not activity.quiet(now):
                        continue
                    generation = activity.generation
                    observation = await self._observe_unchanged(generation)
                    if observation is not None and await self._settle_idle(generation, observation):
                        return
        except asyncio.CancelledError:
            return

    def _screen_seen(self) -> bool:
        observed = self._output.observed
        return observed is not None and observed.screen_revision == self._output.revision

    async def _settle_idle(self, generation: int, observation: ScreenObservation) -> bool:
        """End the cycle of *generation* if its program is idle; the lock is held.

        Records and delivers the idle screen when the Agent has not seen it.
        """
        reason = self._activity.idle_reason_at(generation, self._services.monotonic())
        if reason is None:
            return False
        update = await self._notice_update(running=True)
        effect = self._activity.idle(
            generation,
            reason,
            observation.signature,
            seen=self._screen_seen(),
            blank=not (observation.screen or observation.ansi_prefix),
        )
        if effect is None:
            return False
        if effect.record:
            self._notices.set(
                kind="idle",
                summary="The program is idle.",
                details={"screen_revision": self._output.revision, "reason": effect.reason},
                deliver=effect.deliver,
                observation=observation,
                update=update,
            )
        else:
            self._publish_state()
            self._waits.signal_change()
        return True

    async def _process_sample(self) -> ProcessSample | None:
        """The program's processes now; None without a process tree or when it failed."""
        tree = self._observer
        if tree is None:
            return None
        key = (self.terminal_id, "process_sample")
        try:
            sample = await self._workers.query(sample_process_tree, tree)
        except Exception:
            if _CONDITIONS.started(key):
                _LOGGER.warning(
                    "Terminal process sampling failed; its activity relies on output and "
                    "declared signals (terminal=%s)",
                    self.terminal_id,
                    exc_info=True,
                )
            return None
        if _CONDITIONS.ended(key):
            _LOGGER.info("Terminal process sampling recovered (terminal=%s)", self.terminal_id)
        return ProcessSample(*sample)

    async def _running_before_input(self) -> frozenset[int] | None:
        """The processes that run before input starts a cycle: a process started
        later is the cycle's work. The sample also starts the CPU measurement,
        so CPU work shows from the cycle's first periodic sample on."""
        sample = await self._process_sample()
        if sample is None:
            return None
        async with self._lock:
            self._writing.require_live()
            self._activity.sample(self._services.monotonic(), sample)
        return sample.running

    async def _observe_unchanged(self, generation: int) -> ScreenObservation | None:
        """The screen while *generation* is still the latest activity; the lock is held.

        None once newer activity, the program's end or a rendering failure
        (a screen behind its output cannot show that the output paused)
        made the boundary moot.
        """
        if generation != self._activity.generation or self.finished:
            return None
        if not self._output.current or self._writing.writes:
            return None
        try:
            if self._snapshot_on_settle:
                self._snapshot_on_settle = False
                await self._publish_snapshot()
            observation = await self._output.screen.observe()
            self._output.remember_view(observation, alternate=self._alternate_screen)
            return observation
        except Exception as error:
            self._output.render_failed(error, self._output.log.size)
            return None

    async def _notice_update(self, *, running: bool) -> TerminalUpdate:
        # Attachment changes do not wait on the render lock. If the recipient
        # changed during projection, take the new attachment's own interval.
        while True:
            generation = self._output.attachment_generation
            end = self._output.updates.end
            if self.attachment is None or self._services.trigger_service is None:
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

    async def _mark_finished(self) -> None:
        """Record the end once no process of the Session runs any longer.

        A failure to read its output, if any, becomes its outcome. A screen
        that missed output is drawn anew from the log first; one that still
        misses output says so.
        """
        # A remote EOF can race the kill reply. Wait just for that reply,
        # never for the rest of termination, which itself awaits this reader.
        if self._remote_stop is not None:
            await self._remote_stop.wait()
        # A root process EOF cannot confirm that captured descendants exited.
        if self._termination_pending:
            return
        if self.finished_at is not None:
            return
        self.finished_at = _utc_now()
        self._workers.close()
        self._cancel_task(self._settle_task)
        self._cancel_task(self._sample_task)
        if self._output.failure is not None and self._output.redrawable() and not self.finished:
            await self._output.final_redraw()
        lifecycle = lifecycle_workers.for_owner(self)
        try:
            self.exit_code = await lifecycle.run(self._adapter.exit_code)
        except Exception:
            _LOGGER.warning(
                "Could not read exit status of terminal=%s", self.terminal_id, exc_info=True
            )
        try:
            await lifecycle.run(self._adapter.close)
        except Exception:
            _LOGGER.warning(
                "Could not close the ended terminal=%s", self.terminal_id, exc_info=True
            )
        async with self._lock:
            error = self._output.read_failure
            final_ansi = None
            try:
                final_ansi = await self._output.screen.ansi_snapshot()
            except Exception:
                # A failed renderer must not keep the Session from finishing.
                _LOGGER.warning(
                    "Could not render the final screen of terminal=%s",
                    self.terminal_id,
                    exc_info=True,
                )
            update = None
            observation = None
            if not self._suppress_exit_attention:
                with contextlib.suppress(Exception):
                    observation = await self._output.screen.observe()
                update = await self._notice_update(running=False)
            # All potentially asynchronous final reads complete before a caller can see
            # the terminal as finished without its corresponding attention.
            self._activity.finish(error=error is not None)
            if final_ansi is not None:
                self._emit_snapshot(final_ansi)
            if update is None or self._suppress_exit_attention:
                self._publish_state()
            else:
                summary = "The program exited."
                if error is not None:
                    summary = "The terminal failed."
                elif self.exit_code is not None:
                    summary = f"The program exited with code {self.exit_code}."
                self._notices.set(
                    kind="exited" if error is None else "error",
                    summary=summary,
                    details={"exit_code": self.exit_code}
                    if error is None
                    else {"error": str(error)},
                    observation=observation,
                    update=update,
                    incomplete_output=self._incomplete_output(),
                )
            self._output_event.set()
            self._waits.signal_change()
            self._finish_files()
            await self._output.log.wait_closed()

    # Attention and delivery

    # Stream

    def _publish_output(self, text: str) -> None:
        self._stream_sequence += 1
        self._stream.publish(
            {"type": "terminal_output", "sequence": self._stream_sequence, "data": text}
        )

    async def _publish_snapshot(self) -> None:
        self._emit_snapshot(await self._output.screen.ansi_snapshot())

    def _emit_snapshot(self, ansi: str) -> None:
        self._stream_sequence += 1
        self._stream.publish(
            {
                "type": "terminal_snapshot",
                "sequence": self._stream_sequence,
                "terminal": self._services.operator_summary(self.info()),
                "ansi": ansi,
            }
        )

    def _publish_state(self) -> None:
        self._stream_sequence += 1
        self._stream.publish(
            {
                "type": "terminal_state",
                "sequence": self._stream_sequence,
                "terminal": self._services.operator_summary(self.info()),
            }
        )
        self._services.changed(self.terminal_id)

    # Helpers

    def _finish_files(self) -> None:
        observer, self._observer = self._observer, None
        if observer is not None:
            with contextlib.suppress(Exception):
                observer.close()
        self._output.log.close()
        cleanup, self._cleanup = self._cleanup, None
        if cleanup is not None:
            try:
                cleanup()
            except OSError:
                _LOGGER.warning(
                    "Could not remove the launch files of terminal=%s", self.terminal_id
                )

    def _background(self, coroutine: Coroutine[Any, Any, None], label: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine, name=f"terminal:{self.terminal_id}:{label}")
        task.add_done_callback(
            lambda done: _log_task_failure(
                done, f"Terminal {label} failed for terminal={self.terminal_id}"
            )
        )
        return task

    @staticmethod
    def _cancel_task(task: asyncio.Task[Any] | None) -> None:
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()


# A UTF-16 surrogate: a byte that was no UTF-8 (POSIX decodes such bytes as
# lone surrogates, surrogateescape), or half of a character that never came.
