"""Command-owned checkpoints and restart delivery over canonical Session storage.

A checkpoint holds a background command's state with its start time. After an
unexpected stop of vBot, ``recover`` rebuilds each command that was still
running from its raw log file: the output it wrote until then, and how long it
ran at least (from its start to the last write of that file or its last saved
state). Its result is delivered as usual; nothing is run again.

A checkpoint also keeps the Permission Boundary of the command's Session as a
ceiling (``permission_ceiling``, ``None`` for full access), so a delivery that
recovery formats names only paths that Session may read.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any, Protocol, cast

from core.permissions import (
    PermissionBoundary,
    PermissionCeiling,
    normalize_permission_rules,
)
from core.runs import RunAdmissionBlockedError, RunExecutionOwner
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import SessionAddress, SessionNotFoundError
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp, parse_timestamp

from ._command_output import LogSnapshot
from ._command_types import (
    CommandReport,
    CommandTranscript,
    CompletionSink,
    LogLoss,
    NotRunReason,
    SshOutputAllowed,
    StopReason,
    ssh_output_filter,
)

_LOGGER = get_logger("tools.command_manager")
# Reads the raw log file a previous server wrote; None when it cannot be read.
LogReader = Callable[[Path], Awaitable[LogSnapshot | None]]


async def wait_for_delivery_retry(
    command_id: str, delay: float, sleep: Callable[[float], Awaitable[None]]
) -> float:
    """Back off a failed command result without delaying other deliveries."""
    log = _LOGGER.warning if delay == 1 else _LOGGER.debug
    log(
        "Command result delivery delayed (command=%s retry_in=%ss)",
        command_id,
        delay,
        exc_info=True,
    )
    await sleep(delay)
    return min(2 * delay, 60)


class CommandCheckpointStore(Protocol):
    @property
    def data_dir(self) -> Path:
        """The data directory the store keeps its checkpoints in."""
        ...

    def background_command_put(
        self,
        address: SessionAddress,
        command_id: str,
        origin_run_id: str,
        checkpoint: dict[str, Any],
        *,
        generation_id: str,
    ) -> None: ...

    def list_history_versions(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, tuple[str, int]]: ...

    def background_command_read(self) -> list[dict[str, Any]]: ...

    def background_command_delete(self, command_id: str) -> None: ...

    def background_command_delivered(self, command_id: str, body: str) -> bool: ...

    def generation_address(self, generation_id: str) -> SessionAddress | None: ...

    def generation_scope(self, generation_id: str) -> tuple[SessionAddress, bool] | None: ...

    def append_notes_once(
        self,
        address: SessionAddress,
        delivery_id: str,
        notes: Sequence[str],
        *,
        generation_id: str,
    ) -> None: ...

    async def run_async[Result](
        self, function: Callable[..., Result], *args: Any, **kwargs: Any
    ) -> Result: ...


@dataclass
class _Recovered:
    report: CommandReport
    origin_run_id: str
    body: str | None
    execution_owner: RunExecutionOwner | None
    pending: bool
    submitted_to: SessionAddress | None = None


class CommandCheckpoints:
    def __init__(
        self,
        store: CommandCheckpointStore,
        *,
        retention_seconds: float,
        secrets: AgentSecrets | None = None,
        ssh_output_allowed: SshOutputAllowed | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.store = store
        self._secrets = secrets
        self._ssh_output_allowed = ssh_output_allowed
        self._sleep = sleep
        self._retention_seconds = retention_seconds
        self._retained_until: dict[str, float] = {}
        # When each command started, in seconds since the epoch.
        self._started_at: dict[str, float] = {}
        self._tail: asyncio.Task[None] | None = None
        self._pending_writes: dict[str, asyncio.Task[None]] = {}
        self._write_errors: dict[str, Exception] = {}
        self._generations: dict[str, str] = {}
        # The stored ceiling of each command's Session boundary; None for full access.
        self._ceilings: dict[str, dict[str, object] | None] = {}
        self._loading: asyncio.Task[list[dict[str, Any]]] | None = None
        self._startup_ids: set[str] = set()
        self._recovery_loaded = False
        self.pending_ids: set[str] = set()
        self._recovered: dict[str, _Recovered] = {}
        self._sink: CompletionSink | None = None
        self._withdrawals: list[Callable[[_Recovered], bool]] = []
        self._transfers: list[Callable[[SessionAddress], SessionAddress]] = []

    async def load(self) -> list[dict[str, Any]]:
        if self._loading is None:
            self._loading = asyncio.create_task(self._read_startup(), name="command-load")
        return await asyncio.shield(self._loading)

    async def _read_startup(self) -> list[dict[str, Any]]:
        rows = await self.store.run_async(self.store.background_command_read)
        self._startup_ids.update(row["command_id"] for row in rows)
        return rows

    def reserves(self, command_id: str) -> bool:
        """Keep startup IDs reserved even before their recovered reports are published."""
        return command_id in self._startup_ids

    async def capture_generation(self, owner: SessionAddress) -> str | None:
        versions = await self.store.run_async(self.store.list_history_versions, [owner])
        version = versions.get(owner)
        return version[0] if version is not None else None

    async def _protected_body(self, command_id: str, owner: SessionAddress, body: str) -> str:
        if self._secrets is None:
            return body
        return await self.store.run_async(
            self._secrets.protect_output,
            owner,
            body,
            resolve_scope=partial(self.store.generation_scope, self._generations[command_id]),
        )

    async def already_delivered(self, command_id: str, owner: SessionAddress, body: str) -> bool:
        """Check the body as it would appear in the original Session's history."""
        protected = await self._protected_body(command_id, owner, body)
        return await self.store.run_async(
            self.store.background_command_delivered, command_id, protected
        )

    def bind(self, command_id: str, generation_id: str, *, permissions: PermissionBoundary) -> None:
        """Bind a new command to its Session generation and the boundary it runs under."""
        self._bind(command_id, generation_id, permissions.to_ceiling_dict(source="agent"))

    def _bind(self, command_id: str, generation_id: str, ceiling: dict[str, object] | None) -> None:
        self._generations[command_id] = generation_id
        self._ceilings[command_id] = ceiling

    def remaining_retention(self, command_id: str) -> float:
        return self._retained_until[command_id] - time.time()

    def put(
        self,
        report: CommandReport,
        origin_run_id: str,
        *,
        pending: bool,
        body: str | None,
        execution_owner: RunExecutionOwner | None,
    ) -> None:
        if pending:
            self.pending_ids.add(report.command_id)
        else:
            self.pending_ids.discard(report.command_id)
        if report.finished:
            self._retained_until.setdefault(
                report.command_id, time.time() + self._retention_seconds
            )
        started_at = self._started_at.setdefault(
            report.command_id, time.time() - report.elapsed_seconds
        )
        checkpoint = {
            "command": report.command,
            "description": report.description,
            "workdir": report.workdir.as_posix() if report.ssh_host else str(report.workdir),
            **({"ssh_host": report.ssh_host} if report.ssh_host else {}),
            "pid": report.pid,
            "ended": report.ended,
            "finished": report.finished,
            "exit_code": report.exit_code,
            # Older readers index their known stop reasons when showing a result.
            "stop_reason": None if report.stop_reason == "supervisor_error" else report.stop_reason,
            "supervisor_error": report.stop_reason == "supervisor_error",
            "not_run": report.not_run,
            "one_time_secrets_spent": report.consumed_once_secrets,
            "transcript": asdict(report.transcript),
            "log_path": str(report.log_path) if report.log_path is not None else None,
            "failed_programs": list(report.failed_programs),
            "jobs_ended": report.jobs_ended,
            **(
                {"powershell_error": report.powershell_error}
                if report.powershell_error is not None
                else {}
            ),
            "output_incomplete": report.output_incomplete,
            "output_from_checkpoint": report.output_from_checkpoint,
            "log_loss": (
                {"kept_bytes": report.log_loss.kept_bytes, "kept_lines": report.log_loss.kept_lines}
                if report.log_loss is not None
                else None
            ),
            "elapsed_seconds": report.elapsed_seconds,
            "pending": pending,
            "body": body,
            "execution_owner": asdict(execution_owner) if execution_owner is not None else None,
            "retained_until": self._retained_until.get(report.command_id),
            "started_at": format_canonical_timestamp(datetime.fromtimestamp(started_at, UTC)),
            "permission_ceiling": self._ceilings.get(report.command_id),
        }
        self._queue(
            report.command_id,
            self.store.background_command_put,
            report.owner,
            report.command_id,
            origin_run_id,
            checkpoint,
            generation_id=self._generations[report.command_id],
        )

    def delete(self, command_id: str) -> None:
        self._recovered.pop(command_id, None)
        self._generations.pop(command_id, None)
        self._ceilings.pop(command_id, None)
        self._retained_until.pop(command_id, None)
        self._started_at.pop(command_id, None)
        self.pending_ids.discard(command_id)
        self._queue(command_id, self.store.background_command_delete, command_id)

    def _queue(
        self, command_id: str, function: Callable[..., None], *args: Any, **kwargs: Any
    ) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            function(*args, **kwargs)
            return
        previous = self._tail

        async def write() -> None:
            if previous is not None:
                # A later full checkpoint can recover a failed earlier write.
                await asyncio.gather(previous, return_exceptions=True)
            try:
                await self.store.run_async(function, *args, **kwargs)
            except Exception as error:
                self._write_errors[command_id] = error
                raise
            else:
                self._write_errors.pop(command_id, None)

        self._tail = asyncio.create_task(write(), name="command-checkpoint")
        self._pending_writes[command_id] = self._tail
        self._tail.add_done_callback(lambda task: self._done(command_id, task))

    def _done(self, command_id: str, task: asyncio.Task[None]) -> None:
        if self._pending_writes.get(command_id) is task:
            del self._pending_writes[command_id]
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.error("Saving command recovery state failed", exc_info=error)

    async def flush(self, command_id: str | None = None) -> None:
        """Wait for this command's latest checkpoint, or all commands at shutdown."""
        while self._pending_writes:
            tail = self._tail if command_id is None else self._pending_writes.get(command_id)
            # A caller can see the settled write before its cleanup callback runs.
            # The tail already awaited every preceding write in this queue.
            if tail is None or tail.done():
                break
            await asyncio.wait((tail,))
        if command_id is not None:
            if error := self._write_errors.get(command_id):
                raise error
        elif self._write_errors:
            raise next(iter(self._write_errors.values()))

    def withdraw(self, matches: Callable[[SessionAddress], bool]) -> set[str]:
        return self._withdraw(lambda entry: matches(entry.report.owner))

    def withdraw_execution(self, extension: str, group_id: str, epoch: str) -> set[str]:
        return self._withdraw(
            lambda entry: (
                entry.execution_owner is not None
                and (
                    entry.execution_owner.extension,
                    entry.execution_owner.group_id,
                    entry.execution_owner.epoch,
                )
                == (extension, group_id, epoch)
            )
        )

    def acknowledge(self, command_id: str) -> None:
        if (entry := self._recovered.get(command_id)) is not None:
            self._withdraw_entry(entry)

    def _withdraw(self, matches: Callable[[_Recovered], bool]) -> set[str]:
        if not self._recovery_loaded:
            self._withdrawals.append(matches)
        affected: set[str] = set()
        for command_id, entry in self._recovered.items():
            if matches(entry):
                affected.add(command_id)
                self._withdraw_entry(entry)
        return affected

    def _withdraw_entry(self, entry: _Recovered) -> None:
        if entry.pending:
            entry.pending = False
            self._save(entry)
            self._cancel_submission(entry)

    def transfer(self, source: SessionAddress, target: SessionAddress) -> int:
        return self._transfer(lambda owner: target if owner == source else owner)

    def transfer_agent(self, agent_id: str, new_agent_id: str) -> int:
        return self._transfer(
            lambda owner: (
                replace(owner, agent_id=new_agent_id)
                if owner.project_id is None and owner.agent_id == agent_id
                else owner
            )
        )

    def _transfer(self, resolve: Callable[[SessionAddress], SessionAddress]) -> int:
        if not self._recovery_loaded:
            self._transfers.append(resolve)
        moved = 0
        for entry in self._recovered.values():
            target = resolve(entry.report.owner)
            if entry.report.owner == target:
                continue
            entry.report = replace(entry.report, owner=target)
            self._save(entry)
            self._cancel_submission(entry)
            moved += 1
        return moved

    def _cancel_submission(self, entry: _Recovered) -> None:
        if self._sink is not None and entry.submitted_to is not None:
            target = entry.submitted_to
            try:
                self._sink.cancel_completion(
                    target,
                    notice_id=f"command:{entry.report.command_id}",
                )
            except Exception:
                _LOGGER.warning(
                    "Could not withdraw recovered command result (command=%s)",
                    entry.report.command_id,
                    exc_info=True,
                )

    def _save(self, entry: _Recovered) -> None:
        self.put(
            entry.report,
            entry.origin_run_id,
            pending=entry.pending,
            body=entry.body,
            execution_owner=entry.execution_owner,
        )

    async def recover(
        self,
        sink: CompletionSink | None,
        publish: Callable[[CommandReport], None],
        read_log: LogReader | None = None,
    ) -> None:
        """Restore the previous server's commands; *read_log* reads their raw log files."""
        from ._shell_results import format_command_delivery

        self._sink = sink
        rows = await self.load()
        # Only commands still running then miss output in their saved state.
        logs = await asyncio.gather(*(_read_unfinished_log(row, read_log) for row in rows))
        deliveries = []
        for row, log in zip(rows, logs, strict=True):
            state = row["checkpoint"]
            report = _report(row)
            ceiling = state.get("permission_ceiling")
            self._bind(report.command_id, row["generation_id"], ceiling)
            if (started_at := _started_at(state)) is not None:
                self._started_at[report.command_id] = started_at
            if (deadline := state.get("retained_until")) is not None:
                self._retained_until[report.command_id] = float(deadline)
                if report.finished and not state["pending"] and deadline <= time.time():
                    self.delete(report.command_id)
                    continue
            for resolve in self._transfers:
                report = replace(report, owner=resolve(report.owner))
            body = state.get("body")
            execution = state.get("execution_owner")
            report = self._interrupted(report, log)
            pending = bool(state["pending"])
            legacy_retry = bool(body and report.not_run and state.get("consumed_once_secrets"))
            if legacy_retry and pending:
                # An old-format Note may already have been written before the crash.
                pending = not await self.store.run_async(
                    self.store.background_command_delivered, report.command_id, body
                )
            if legacy_retry or (body is None and pending):
                body = format_command_delivery(
                    report,
                    permissions=_delivery_boundary(report, ceiling, self.store.data_dir),
                )
            entry = _Recovered(
                report,
                row["origin_run_id"],
                body,
                RunExecutionOwner(**execution) if execution is not None else None,
                pending,
            )
            if any(matches(entry) for matches in self._withdrawals):
                entry.pending = False
            self._recovered[report.command_id] = entry
            self._save(entry)
            publish(report)
            if entry.pending and entry.body is not None and sink is not None:
                deliveries.append(entry)
        self._recovery_loaded = True
        self._withdrawals.clear()
        self._transfers.clear()
        # load() remains a completed startup barrier for new launches, without
        # retaining a second copy of every recovered output past its expiry.
        rows.clear()
        # Publish every status and persist each recovered end before awaiting
        # any Session's delivery; an occupied Session cannot hide another one.
        if deliveries and sink is not None:
            await asyncio.gather(*(self._deliver(entry, sink) for entry in deliveries))
        await self.flush()

    def _interrupted(self, report: CommandReport, log: LogSnapshot | None) -> CommandReport:
        """The end of a command as recovery finds it; unchanged when it had finished."""
        if report.finished:
            return report
        if log is not None:
            report = replace(report, transcript=log.transcript)
        else:
            report = replace(report, output_incomplete=True, output_from_checkpoint=True)
        if report.ended:
            return replace(report, finished=True)
        # Never attach to a reused PID. The old process tree belongs to the
        # previous server; its exact exit and effects are unknown. It ran at
        # least until its last output or its last saved state.
        elapsed = report.elapsed_seconds
        started_at = self._started_at.get(report.command_id)
        if log is not None and started_at is not None:
            elapsed = max(elapsed, log.modified_at - started_at)
        return replace(
            report,
            ended=True,
            finished=True,
            exit_code=None,
            stop_reason="server_restart",
            elapsed_seconds=elapsed,
        )

    async def _deliver(self, entry: _Recovered, sink: CompletionSink) -> None:
        from ._shell_results import delivery_lists_processes, format_command_delivery

        assert entry.body is not None
        command_id = entry.report.command_id
        # A saved shell delivery can still recommend stopping an old PID.
        # Check the original Note for deduplication before refreshing the body.
        refresh_body = entry.report.output_from_checkpoint or delivery_lists_processes(
            entry.body, command_id
        )
        delay = 1.0
        while entry.pending:
            try:
                await self.flush(command_id)
                if not entry.pending:
                    return
                entry.body = await self._protected_body(command_id, entry.report.owner, entry.body)
                if await self.store.run_async(
                    self.store.background_command_delivered, command_id, entry.body
                ):
                    break
                if not entry.pending:
                    return
                if refresh_body:
                    # Deduplicate the original before replacing stale output or process advice.
                    entry.body = format_command_delivery(
                        entry.report,
                        permissions=_delivery_boundary(
                            entry.report, self._ceilings[command_id], self.store.data_dir
                        ),
                    )
                    self._save(entry)
                    refresh_body = False
                    continue
                if entry.execution_owner is not None:
                    await self._persist_owned_result(entry)
                    return
                target = entry.report.owner
                entry.submitted_to = target
                await asyncio.shield(
                    sink.submit_completion(
                        target,
                        notice_id=f"command:{entry.report.command_id}",
                        origin_run_id=entry.origin_run_id,
                        body=entry.body,
                        execution_owner=entry.execution_owner,
                        wake=True,
                        expected_session_generation_id=self._generations[command_id],
                        filter_body=ssh_output_filter(
                            entry.report.ssh_host, command_id, self._ssh_output_allowed
                        ),
                    )
                )
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                # The sink withdrew an unclaimed result for Stop all or a
                # Session move. A move retries at the new canonical address.
                if entry.pending and entry.report.owner != entry.submitted_to:
                    continue
                return
            except RunAdmissionBlockedError, SessionNotFoundError:
                break
            except Exception:
                if not entry.pending:
                    return
                delay = await wait_for_delivery_retry(command_id, delay, self._sleep)
                if entry.pending:
                    # A failed flush needs a new full write, not another wait on its error.
                    self._save(entry)
                    continue
                return
            else:
                break
        entry.pending = False
        self._save(entry)

    async def _persist_owned_result(self, entry: _Recovered) -> None:
        assert entry.body is not None
        generation_id = self._generations[entry.report.command_id]
        while entry.pending:
            target = await self.store.run_async(self.store.generation_address, generation_id)
            if target is None:
                # Its Session was deleted or archived; never create a target.
                entry.pending = False
                self._save(entry)
                return
            if not entry.pending:
                return
            filter_body = ssh_output_filter(
                entry.report.ssh_host, entry.report.command_id, self._ssh_output_allowed
            )
            body = await filter_body(target, entry.body) if filter_body else entry.body
            try:
                await self.store.run_async(
                    self.store.append_notes_once,
                    target,
                    f"command:{entry.report.command_id}",
                    [body],
                    generation_id=generation_id,
                )
            except SessionNotFoundError:
                # A move between resolution and commit changed only the address.
                # Resolve the same generation again; deletion ends it above.
                continue
            entry.pending = False
            self._save(entry)
            return


async def _read_unfinished_log(
    row: dict[str, Any], read_log: LogReader | None
) -> LogSnapshot | None:
    """Read an unfinished command's raw log if it was keeping up with the transcript."""
    state = row["checkpoint"]
    path = state.get("log_path")
    if read_log is None or state["finished"] or not path or state.get("log_loss") is not None:
        # Writing a log that failed kept less than the saved transcript holds.
        return None
    return await read_log(Path(path))


def _delivery_boundary(
    report: CommandReport, ceiling: object, data_dir: Path
) -> PermissionBoundary:
    """The boundary of the command's Session, rebuilt from its stored *ceiling*.

    Only the ceiling's layers, the Agent's own still tagged ``agent``, composed
    without the Agent (``core.chat.SessionPermissions``): the Session's own
    temporary files stay readable, its Workspace, Scratch Area and Skill
    folders are no readable exceptions in the data directory. A ceiling that
    cannot be read permits reading only the Session's temporary files, so the
    hint names no other path.
    """
    if ceiling is None:
        return PermissionBoundary.UNRESTRICTED
    from core.chat import SessionPermissions

    composed = SessionPermissions(
        rules=None,
        ceilings=(),
        # SSH grants do not admit server path hints. Keep an old stored ceiling
        # anchored on server data even when its command ran on a different OS.
        workdir=report.local_workdir or data_dir,
        project_root=None,
        workspace=None,
        agent_config=None,
        rule_files=(),
        allowed_skills=None,
    )
    try:
        stored = PermissionCeiling.from_ceiling_dict(ceiling)
    except ValueError:
        _LOGGER.warning(
            "Unreadable permission rules of a recovered command (command=%s)", report.command_id
        )
        rules = normalize_permission_rules(
            {"read": "work_area", "write": "scratch", "deny": ["Read({workdir})"]}
        )
        composed = replace(composed, rules=rules)
    else:
        composed = replace(composed, ceilings=(stored,))
    return composed.boundary(data_dir, owner=report.owner)


def _started_at(state: dict[str, Any]) -> float | None:
    """When the command started, in seconds since the epoch; None for a checkpoint
    saved before it was recorded."""
    value = state.get("started_at")
    if not isinstance(value, str):
        return None
    try:
        return parse_timestamp(value).timestamp()
    except ValueError:
        return None


def _checkpoint_workdir(state: dict[str, Any]) -> PurePath:
    value = str(state["workdir"])
    if not state.get("ssh_host"):
        return Path(value)
    # Older Windows servers serialized an SFTP path through their native Path.
    if value.startswith(("\\", "~\\")):
        value = value.replace("\\", "/")
    if value.startswith("/") and state.get("not_run") == "workdir_unavailable":
        # Only the guarded Windows shell reports this reason. A legacy SFTP
        # drive prefix was persisted even when the server itself was POSIX.
        native = value[1:]
        if len(native) >= 2 and native[1] == ":":
            value = native + "/" if len(native) == 2 else native
    if not value.startswith("/") and PureWindowsPath(value).drive:
        return PureWindowsPath(value)
    return PurePosixPath(value)


def _report(row: dict[str, Any]) -> CommandReport:
    state = row["checkpoint"]
    transcript = state["transcript"]
    return CommandReport(
        command_id=row["command_id"],
        owner=row["owner"],
        pid=int(state["pid"]),
        command=state["command"],
        description=state["description"],
        workdir=_checkpoint_workdir(state),
        ssh_host=state.get("ssh_host"),
        ended=bool(state["ended"]),
        finished=bool(state["finished"]),
        exit_code=state["exit_code"],
        stop_reason="supervisor_error"
        if state.get("supervisor_error")
        else cast(StopReason | None, state["stop_reason"]),
        transcript=CommandTranscript(
            tuple(transcript["head"]),
            tuple(transcript["tail"]),
            int(transcript["total_lines"]),
            int(transcript["head_cut"]),
            int(transcript["tail_cut"]),
            inferred_encoding=transcript.get("inferred_encoding"),
            raw_bytes=transcript.get("raw_bytes", 0),
            raw_sha256=transcript.get("raw_sha256"),
            eof=transcript.get("eof", False),
        ),
        log_path=Path(state["log_path"]) if state["log_path"] else None,
        failed_programs=tuple(state["failed_programs"]),
        still_running=(),
        background=True,
        elapsed_seconds=float(state["elapsed_seconds"]),
        not_run=cast(NotRunReason | None, state.get("not_run")),
        # Older checkpoints kept a list of names. Only presence matters for retry.
        consumed_once_secrets=bool(
            state.get("one_time_secrets_spent", state.get("consumed_once_secrets"))
        ),
        log_loss=(
            LogLoss(
                RuntimeError("output logging failed before restart"),
                int(state["log_loss"]["kept_bytes"]),
                int(state["log_loss"]["kept_lines"]),
            )
            if state.get("log_loss") is not None
            else None
        ),
        jobs_ended=bool(state.get("jobs_ended", False)),
        powershell_error=state.get("powershell_error"),
        output_incomplete=bool(state.get("output_incomplete", False)),
        output_from_checkpoint=bool(state.get("output_from_checkpoint", False)),
    )
