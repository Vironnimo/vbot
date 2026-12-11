"""Preparation and rollback of Terminal process resources."""

from __future__ import annotations

import contextlib
from collections.abc import (
    Callable,
    Container,
    Mapping,
    Sequence,
)
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from core.computers import ComputerError
from core.runs import RunExecutionOwner
from core.storage.temp_files import TemporaryFileLease, TemporaryFileManager, artifact_owner
from core.tools import terminal_backend
from core.tools.shell_environment import CliLaunchers, terminal_environment
from core.tools.terminal_backend import (
    TerminalAdapter,
    TerminalAdapterFactory,
)
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.workers import BoundedWorkerPool

from ._terminal_launch import ShellLaunch, integrated_shell_kind, interactive_shell, shell_launch
from ._terminal_remote import RemoteTerminalAdapter, RemoteTerminalTree
from ._terminal_render_host import TerminalRenderHost, TerminalScreen
from ._terminal_session import (
    TerminalLaunch,
    TerminalSession,
    TerminalSessionServices,
)
from ._terminal_state import (
    TerminalClosedError,
    TerminalLaunchError,
    TerminalOwner,
    _validate_dimensions,
)
from ._terminal_workers import launch_workers, renderer_workers
from .process_tree import ProcessTree, ProcessTreeTracker

_LOGGER = get_logger("tools.terminal_manager")

if TYPE_CHECKING:
    from core.computers import ComputerRegistry
    from core.permissions.commands.commands import ShellKind


class TerminalSessionFactory:
    """Own process preparation and unwind every partially prepared Terminal launch."""

    def __init__(
        self,
        *,
        temporary_files: TemporaryFileManager | None,
        adapter_factory: TerminalAdapterFactory,
        render_host: TerminalRenderHost,
        scrollback_lines: int,
        process_observer: ProcessTreeTracker | None,
        validate_pin: Callable[[str | None], None],
        cli_launchers: CliLaunchers,
        credential_names: Callable[[], Container[str]] = frozenset,
        computers: ComputerRegistry | None = None,
    ) -> None:
        """*credential_names*: what a confined Terminal's environment withholds."""
        self._temporary_files = temporary_files
        self._adapter_factory = adapter_factory
        self._render_host = render_host
        self._scrollback_lines = scrollback_lines
        self._process_observer = process_observer
        self._validate_pin = validate_pin
        self._cli_launchers = cli_launchers
        self._credential_names = credential_names
        self._computers = computers

    async def start(
        self,
        owner: TerminalOwner | None,
        argv: Sequence[str],
        *,
        launch: TerminalLaunch,
        services: TerminalSessionServices,
        can_start: Callable[[], bool],
        allocate_id: Callable[[], str],
        allocate_call_name: Callable[[], str],
        env: Mapping[str, str] | None,
        columns: int,
        rows: int,
        origin_run_id: str | None,
        group_id: str | None = None,
        execution_owner: RunExecutionOwner | None = None,
        integrate_shell: bool = False,
        remote: dict[str, Any] | None = None,
        ssh: bool = False,
        launch_pool: BoundedWorkerPool | None = None,
    ) -> TerminalSession:
        """Start one process behind PTY/ConPTY and its Terminal Session.

        With *integrate_shell*, an interactive shell starts with shell integration.
        """
        workers = launch_pool if launch_pool is not None else launch_workers.for_owner(object())
        _validate_dimensions(columns, rows)
        cwd = Path(launch.cwd) if remote is None and not ssh else Path(".")
        if remote is None and not ssh and not await workers.run(cwd.is_dir):
            raise ValueError(f"Terminal workdir is not a directory: {model_path(cwd)}")
        self._validate_pin(group_id)

        log_path: Path | None = None
        log_handle: BinaryIO | None = None
        log_lease: TemporaryFileLease | None = None
        screen = None
        adapter: TerminalAdapter | None = None
        observer: ProcessTree | None = None
        integration: ShellLaunch | None = None
        command_line: str | None = None
        cleanup: Callable[[], None] | None = None
        process_env: dict[str, str] = {}
        try:
            screen = await self.open_screen(columns, rows)
            log_path, log_handle, log_lease = await workers.run(
                self._open_raw_log, owner, launch.permission_scope if remote is None else None
            )
            if not can_start():
                raise TerminalClosedError("Terminal Session is no longer running")
            if remote is not None:
                adapter, launch = await self._start_remote(launch, remote, rows, columns)
                observer = RemoteTerminalTree(adapter)
                services = replace(services, program_probe=adapter.program_runs)
            elif ssh:
                from core.computers.ssh import ssh_client_cwd, ssh_client_env

                cwd = ssh_client_cwd()
                if not await workers.run(cwd.is_dir):
                    raise OSError("The server cannot open the SSH client's home directory.")
                if not can_start():
                    raise TerminalClosedError("Terminal Session is no longer running")
                # The adapter PID belongs to OpenSSH on the server. The remote
                # process tree cannot confirm an expected program for guarded input.
                services = replace(services, program_probe=lambda _pid, _name: False)
                adapter = await self._start_process(
                    argv, cwd, ssh_client_env(), rows, columns, None, workers
                )
            else:
                confined = launch.permission_scope is not None
                process_env = await workers.run(
                    partial(
                        terminal_environment,
                        env,
                        cli_launchers=self._cli_launchers,
                        confined=confined,
                        credential_names=self._credential_names() if confined else frozenset(),
                    )
                )
                if integrate_shell:
                    kind = integrated_shell_kind(argv)
                    if launch.launch_command is None:
                        integration = await workers.run(
                            interactive_shell, argv, environment=process_env
                        )
                    else:
                        integration = await workers.run(
                            shell_launch,
                            argv,
                            launch.launch_command,
                            launch.launch_arguments,
                            environment=process_env,
                            cwd=cwd,
                        )
                    if integration is not None:
                        launch = replace(launch, shell=kind)
                        argv = integration.argv
                        command_line = integration.command_line
                        process_env.update(integration.environment)
                        if integration.scratch is not None:
                            cleanup = integration.remove_scratch
                if not can_start():
                    raise TerminalClosedError("Terminal Session is no longer running")
                adapter = await self._start_process(
                    argv, cwd, process_env, rows, columns, command_line, workers
                )
                observer = await self._observe(adapter.pid, workers)
            terminal_id = allocate_id()
            return TerminalSession(
                terminal_id,
                owner=owner,
                adapter=adapter,
                screen=screen,
                launch=launch,
                call_name=allocate_call_name(),
                group_id=group_id,
                origin_run_id=origin_run_id,
                execution_owner=execution_owner,
                log_path=log_path,
                log_handle=log_handle,
                log_lease=log_lease,
                cleanup=cleanup,
                services=services,
                observer=observer,
                shell_environment=process_env,
            )
        except BaseException as error:
            if adapter is not None:
                with contextlib.suppress(Exception):
                    if isinstance(adapter, RemoteTerminalAdapter):
                        await workers.run(adapter.terminate)
                    else:
                        await workers.run(terminal_backend.terminate_process_tree, adapter)
                with contextlib.suppress(Exception):
                    await workers.run(adapter.close)
            if observer is not None:
                with contextlib.suppress(Exception):
                    observer.close()
            if integration is not None:
                integration.remove_scratch()
            if screen is not None:
                screen.close()
            if log_handle is not None:
                log_handle.close()
            if log_lease is not None:
                log_lease.finish()
            if not isinstance(error, Exception) or isinstance(
                error, (TerminalClosedError, ComputerError)
            ):
                raise
            raise TerminalLaunchError(f"Terminal process could not be started: {error}") from error

    async def _start_remote(
        self, launch: TerminalLaunch, request: dict[str, Any], rows: int, columns: int
    ) -> tuple[RemoteTerminalAdapter, TerminalLaunch]:
        from core.utils.ids import new_id

        computers = self._computers
        if computers is None or launch.computer_instance_id is None:
            raise ValueError("No Desktop connection is available for this terminal")
        process_id = new_id("pty")
        params = {**request, "rows": rows, "columns": columns, "process_id": process_id}
        try:
            result = await computers.call(
                launch.computer_id,
                "terminal",
                "start",
                params,
                instance_id=launch.computer_instance_id,
            )
        except ComputerError as error:
            if error.code not in {
                "computer_connection_lost",
                "computer_timeout",
                "computer_execution_error",
            }:
                raise
            # The start could have happened. Retain its known process id and
            # recover by reads after reconnect; never repeat the start.
            result = {"process_id": process_id, "pid": 0, "launch_pending": True}
        adapter = RemoteTerminalAdapter(
            computers, launch.computer_id, launch.computer_instance_id, result
        )
        shell = result.get("shell")
        launch = replace(
            launch,
            command=str(result.get("command", launch.command)),
            arguments=tuple(result.get("args", launch.arguments)),
            cwd=launch.cwd.with_segments(str(result.get("workdir", launch.cwd))),
            shell=cast("ShellKind", shell) if shell in {"powershell", "bash", "cmd"} else None,
        )
        return adapter, launch

    async def _observe(self, pid: int, workers: BoundedWorkerPool) -> ProcessTree | None:
        """Observe a program's process tree; None when that failed."""
        if self._process_observer is None:
            return None
        try:
            return await workers.run(self._process_observer, pid)
        except Exception:
            _LOGGER.warning(
                "Could not observe the processes of terminal program pid=%s; its activity "
                "relies on output and declared signals",
                pid,
                exc_info=True,
            )
            return None

    async def _start_process(
        self,
        argv: Sequence[str],
        cwd: Path,
        process_env: Mapping[str, str],
        rows: int,
        columns: int,
        command_line: str | None,
        workers: BoundedWorkerPool,
    ) -> TerminalAdapter:
        """Start the process in exactly *process_env*."""
        return await workers.run(
            self._adapter_factory,
            list(argv),
            cwd,
            process_env,
            rows,
            columns,
            command_line=command_line,
        )

    async def open_screen(self, columns: int, rows: int) -> TerminalScreen:
        """Open a rendered screen; raises RuntimeError once the render host is closed."""
        await renderer_workers.for_owner(self._render_host).run(self._render_host.prepare)
        return self._render_host.open_screen(columns, rows, scrollback_lines=self._scrollback_lines)

    def _open_raw_log(
        self, owner: TerminalOwner | None, scope: frozenset[str] | None
    ) -> tuple[Path | None, BinaryIO | None, TemporaryFileLease | None]:
        """Open the log that receives the output as the terminal receives it.

        A restricted terminal records its launch scope within its Session's folder.
        An operator terminal's log has no owner.
        """
        if self._temporary_files is None:
            return None, None, None
        lease = self._temporary_files.create_terminal_log(
            owner=(
                artifact_owner(owner.project_id, owner.agent_id, owner.session_id)
                if owner is not None
                else None
            ),
            scope=scope,
        )
        try:
            handle = lease.path.open("ab")
        except BaseException:
            lease.finish()
            raise
        return lease.path, handle, lease
