"""Start one admitted command with its process, output, log lease and independent workers."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePath
from typing import Any

from core.runs import RunExecutionOwner
from core.storage.temp_files import TemporaryFileLease, TemporaryFileManager
from core.utils.file_status import is_dir_strict
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.workers import OwnerWorkerPools, finish_despite_cancel

from ._command_detached import DetachedStart, launch_detached
from ._command_output import CommandOutput, open_log
from ._command_record import BlockingRunner, CommandRecord, CommandServices
from ._command_types import (
    CommandLauncher,
    CommandLaunchError,
    CommandNotStartedError,
    CommandOwner,
    CommandReportFormatter,
    CommandStopError,
    NotRunReason,
    OutputCallback,
)
from ._interpreter_host import InterpreterHost
from ._powershell import PowerShellRequest
from ._shell_launch import HostShellStart
from .process_tree import ProcessTreeTracker

_LOGGER = get_logger("tools.command_manager")

_COMMAND_IO = OwnerWorkerPools[object](name="command_io", max_workers=1)
_COMMAND_STOP = OwnerWorkerPools[object](name="command_stop", max_workers=1)


def _command_worker(pools: OwnerWorkerPools[object], owner: object) -> BlockingRunner:
    async def run(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await pools.for_owner(owner).run(function, *args, **kwargs)

    return run


def command_io_worker(owner: object) -> BlockingRunner:
    return _command_worker(_COMMAND_IO, owner)


def command_stop_worker(owner: object) -> BlockingRunner:
    return _command_worker(_COMMAND_STOP, owner)


async def start_detached(start: HostShellStart, cwd: Path) -> DetachedStart | None:
    """Give this launch its own I/O capacity until the OS handoff settles."""
    return await _COMMAND_IO.for_owner(object()).run(launch_detached, start, cwd)


@dataclass(frozen=True, slots=True)
class CommandStart:
    """A snapshot of one admitted call, owned until its process and output are ready."""

    owner: CommandOwner
    argv: list[str]
    command: str
    description: str | None
    cwd: PurePath
    env: dict[str, str]
    origin_run_id: str
    formatter: CommandReportFormatter
    execution_owner: RunExecutionOwner | None
    on_output: OutputCallback | None
    request: bytes | PowerShellRequest | None
    warm: bool
    not_run_codes: dict[int, NotRunReason]
    consumed_once_secrets: bool
    ssh_client_cwd: Path | None
    ssh_host: str | None

    async def start_record(
        self,
        *,
        generation_id: str | None,
        allocate_id: Callable[[], str],
        launcher: CommandLauncher,
        tracker: ProcessTreeTracker,
        temporary_files: TemporaryFileManager | None,
        output_host: InterpreterHost,
        blocking_override: BlockingRunner | None,
        services: CommandServices,
    ) -> CommandRecord:
        lease: TemporaryFileLease | None = None
        # Each admitted command keeps its pipe/log work and its kill independent.
        # In particular a full log filesystem cannot reserve the worker for stop.
        worker_key = object()
        run_blocking = blocking_override or command_io_worker(worker_key)
        stop_blocking = blocking_override or command_stop_worker(worker_key)
        # Retain this command's I/O pool from the first check through opening
        # the log. Otherwise the gaps between awaits can retire its worker.
        launch_io = blocking_override or _COMMAND_IO.for_owner(worker_key).run
        log_fd: int | None = None
        output: CommandOutput | None = None
        try:
            try:
                process_cwd = self.ssh_client_cwd if self.ssh_client_cwd is not None else self.cwd
                if not isinstance(process_cwd, Path):
                    raise CommandLaunchError("The SSH client needs a directory on the server.")
                directory = await launch_io(is_dir_strict, process_cwd)
            except OSError as error:
                raise CommandLaunchError("The workdir could not be checked") from error
            if not directory:
                raise CommandLaunchError(f"The workdir is not a directory: {model_path(self.cwd)}")
            if temporary_files is not None:
                lease, log_fd = await launch_io(open_log, temporary_files, self.owner)
            # Starts an output worker for this command when one more may run.
            await launch_io(output_host.prepare)
            try:
                # Keep the command's I/O worker between chunks until the log closes.
                output = CommandOutput.open(output_host, log_fd, launch_io)
            except RuntimeError as error:
                raise CommandNotStartedError("vBot is shutting down") from error
            log_fd = None
            try:
                process = await launcher.launch(
                    self.argv, process_cwd, self.env, tracker, self.request, warm=self.warm
                )
            except Exception as error:
                raise CommandLaunchError(f"The command could not be started: {error}") from error
        except BaseException:
            if output is not None:
                output.close()
            if log_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(log_fd)
            if lease is not None:
                lease.finish()
            raise
        return CommandRecord(
            allocate_id(),
            owner=self.owner,
            generation_id=generation_id,
            process=process,
            command=self.command,
            description=self.description,
            workdir=self.cwd,
            ssh_host=self.ssh_host,
            origin_run_id=self.origin_run_id,
            execution_owner=self.execution_owner,
            formatter=self.formatter,
            on_output=self.on_output,
            output=output,
            log_path=lease.path if lease is not None else None,
            log_lease=lease,
            services=replace(services, run_blocking=run_blocking, stop_blocking=stop_blocking),
            not_run_codes=self.not_run_codes,
            consumed_once_secrets=self.consumed_once_secrets,
        )


async def await_started(task: asyncio.Task[CommandRecord]) -> CommandRecord:
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Process creation cannot be cancelled once it started; keep its
        # result owned until it failed or was stopped.
        await finish_despite_cancel(_discard_cancelled_launch(task))
        raise


async def _discard_cancelled_launch(task: asyncio.Task[CommandRecord]) -> None:
    try:
        record = await task
    except Exception:
        return
    try:
        await record.stop("run_cancelled")
    except CommandStopError:
        _LOGGER.warning(
            "Could not stop command %s whose caller was cancelled",
            record.command_id,
            exc_info=True,
        )
