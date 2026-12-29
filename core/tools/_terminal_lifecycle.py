"""Admission, publication, retention and shutdown of Terminal processes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

from core.runs import RunExecutionOwner
from core.sessions import SessionAddress
from core.tools.terminal_store import TerminalOperatorStore
from core.utils.ids import new_id
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

from ._terminal_catalog import TerminalCatalog
from ._terminal_checkpoints import TerminalCheckpoints
from ._terminal_render_host import TerminalRenderHost
from ._terminal_scopes import TerminalScopes
from ._terminal_session import (
    TerminalLaunch,
    TerminalSession,
    TerminalSessionServices,
)
from ._terminal_spawning import TerminalSessionFactory
from ._terminal_state import (
    TerminalClosedError,
    TerminalManagerError,
    TerminalOwner,
    _log_task_failure,
    _utc_now,
)
from ._terminal_workers import renderer_workers

if TYPE_CHECKING:
    from core.computers import ComputerInfo


class TerminalLifecycle:
    """Track pending launches and retained Sessions under the same lifecycle fences."""

    def __init__(
        self,
        *,
        sessions: dict[str, TerminalSession],
        services: TerminalSessionServices,
        factory: TerminalSessionFactory,
        catalog: TerminalCatalog,
        operator_store: TerminalOperatorStore,
        checkpoints: TerminalCheckpoints,
        owned_renderer: TerminalRenderHost | None,
        finished_session_ttl: timedelta,
        sweep_interval_seconds: float,
    ) -> None:
        self._services = services
        self._sessions = sessions
        self._factory = factory
        self._catalog = catalog
        self._operator_store = operator_store
        self._checkpoints = checkpoints
        self._owned_renderer = owned_renderer
        self._finished_session_ttl = finished_session_ttl
        self._sweep_interval_seconds = sweep_interval_seconds
        self._sweeper_task: asyncio.Task[None] | None = None
        self._pending_spawns: dict[asyncio.Task[TerminalSession], TerminalOwner | None] = {}
        self._pending_execution_spawns: dict[asyncio.Task[TerminalSession], RunExecutionOwner] = {}
        self.scopes = TerminalScopes(
            self._sessions, self._pending_spawns, self._pending_execution_spawns
        )
        self._closed = False

    def start(self) -> None:
        """Start bounded retention cleanup when an event loop is available."""
        if self._sweeper_task is not None and not self._sweeper_task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._sweeper_task = asyncio.create_task(self._sweep_loop(), name="terminal-manager-sweep")

    def stop(self) -> None:
        """Synchronously stop every child and close the manager's renderer."""
        try:
            self._stop_sessions()
        finally:
            if self._pending_spawns:
                # The owning loop must drain native launches before closing the renderer.
                task = next(iter(self._pending_spawns)).get_loop().create_task(self.aclose())
                task.add_done_callback(
                    lambda done: _log_task_failure(done, "Terminal shutdown failed")
                )
            elif self._owned_renderer is not None:
                self._owned_renderer.close()

    def _begin_shutdown(self) -> None:
        self._closed = True
        self._checkpoints.freeze()
        if self._sweeper_task is not None:
            self._sweeper_task.cancel()
            self._sweeper_task = None

    def _stop_sessions(self) -> None:
        self._begin_shutdown()
        failures = [
            session.terminal_id
            for session in list(self._sessions.values())
            if not session.stop_now()
        ]
        if failures:
            raise TerminalManagerError(
                "Could not terminate terminal process trees: " + ", ".join(failures)
            )

    async def aclose(self) -> None:
        """Stop all children, await their tasks, then release the renderer."""
        await settle_before_cancelling(self._aclose())

    async def _aclose(self) -> None:
        try:
            await self._shutdown_sessions()
        finally:
            await self._checkpoints.drain()
            await self._operator_store.drain_writes()
            if self._owned_renderer is not None:
                await renderer_workers.for_owner(self._owned_renderer).run(
                    self._owned_renderer.close
                )

    async def _shutdown_sessions(self) -> None:
        sweeper = self._sweeper_task
        self._begin_shutdown()
        if self._pending_spawns:
            await asyncio.gather(*self._pending_spawns, return_exceptions=True)
        sessions = tuple(self._sessions.values())
        results = await asyncio.gather(
            *(session.shutdown() for session in sessions), return_exceptions=True
        )
        failures = [
            session.terminal_id
            for session, result in zip(sessions, results, strict=True)
            if isinstance(result, BaseException)
        ]
        tasks: list[asyncio.Task[Any]] = []
        if sweeper is not None and not sweeper.done():
            tasks.append(sweeper)
        for session in self._sessions.values():
            tasks.extend(session.pending_tasks())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if failures:
            raise TerminalManagerError(
                "Could not terminate terminal process trees: " + ", ".join(failures)
            )

    async def spawn_remote(
        self,
        owner: TerminalOwner | None,
        computer: ComputerInfo,
        *,
        command: str | None,
        arguments: Sequence[str],
        workdir: str | None,
        columns: int,
        rows: int,
        origin_run_id: str | None,
        execution_owner: RunExecutionOwner | None = None,
        group_id: str | None = None,
        operator: bool = False,
    ) -> TerminalSession:
        if computer.id == "server":
            raise ValueError("A Desktop computer is required for remote terminal execution")
        if not computer.online or "terminal" not in computer.capabilities:
            raise ValueError("The selected computer is not offering Terminal right now")
        return await self.spawn(
            owner,
            [command or "default shell", *arguments],
            launch=TerminalLaunch(
                command=command or "default shell",
                arguments=tuple(arguments),
                cwd=(PureWindowsPath if computer.platform == "win32" else PurePosixPath)(
                    workdir or "~"
                ),
                launch_command=command if operator else None,
                launch_arguments=tuple(arguments) if operator else (),
                computer_id=computer.id,
                computer_name=computer.name,
                computer_instance_id=computer.instance_id,
            ),
            env=None,
            columns=columns,
            rows=rows,
            origin_run_id=origin_run_id,
            execution_owner=execution_owner,
            group_id=group_id,
            launch_workdir=workdir,
            remote={
                "command": command,
                "args": list(arguments),
                "workdir": workdir,
                "operator": operator,
            },
        )

    async def spawn(
        self,
        owner: TerminalOwner | None,
        argv: Sequence[str],
        *,
        execution_owner: RunExecutionOwner | None = None,
        **kwargs: Any,
    ) -> TerminalSession:
        """Reserve capacity before starting work and retain ownership through cancellation."""
        if self._closed or self.scopes.closing(owner):
            raise TerminalClosedError("Terminal Session is no longer running")
        if execution_owner is not None and self.scopes.execution_closed(execution_owner):
            raise TerminalClosedError("Terminal Session is no longer running")
        self.scopes.enforce_capacity(owner)
        task = asyncio.create_task(
            self._spawn_admitted(owner, argv, execution_owner=execution_owner, **kwargs)
        )
        self._pending_spawns[task] = owner
        if execution_owner is not None:
            self._pending_execution_spawns[task] = execution_owner
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A worker cannot be cancelled once process creation has started. Keep
            # its result owned until it has either failed or been stopped, even if
            # the caller receives repeated cancellation requests during cleanup.
            await finish_despite_cancel(self._discard_cancelled_spawn(task))
            raise
        finally:
            self._pending_spawns.pop(task, None)
            self._pending_execution_spawns.pop(task, None)

    async def _discard_cancelled_spawn(self, task: asyncio.Task[TerminalSession]) -> None:
        try:
            session = await task
        except Exception:
            return
        await session.terminate(suppress_attention=True)

    async def _spawn_admitted(
        self,
        owner: TerminalOwner | None,
        argv: Sequence[str],
        *,
        group_id: str | None = None,
        launch_workdir: str | None = None,
        **options: Any,
    ) -> TerminalSession:
        session = await self._factory.start(
            owner,
            argv,
            group_id=group_id,
            services=self._services,
            can_start=lambda: not self._closed and not self.scopes.closing(owner),
            allocate_id=lambda: new_id(
                "term", claim=lambda candidate: candidate not in self._sessions
            ),
            allocate_call_name=self._catalog.allocate_call_name,
            **options,
        )
        if self._closed or self.scopes.closing(owner):
            try:
                await session.terminate(suppress_attention=True)
            except Exception:
                # An unconfirmed stop must retain the process and captured
                # descendant identities under the normal retryable owner.
                self._sessions[session.terminal_id] = session
                session.start()
                raise
            session.release()
            raise TerminalClosedError("Terminal Session is no longer running")
        durable_order = self._catalog.pinned(group_id, session.terminal_id)
        self._sessions[session.terminal_id] = session
        # The published Session now owns its capacity and lifecycle scope.
        # Operator saves can still be pending when another start or stop arrives.
        launch = asyncio.current_task()
        assert launch is not None
        self._pending_spawns.pop(launch, None)
        self._pending_execution_spawns.pop(launch, None)
        session.start()
        self._checkpoints.sync(session.terminal_id)
        if owner is None:
            await self._operator_store.remember_launch(
                command=session.launch.launch_command,
                arguments=session.launch.launch_arguments,
                workdir=launch_workdir,
                computer_id=session.launch.computer_id,
            )
        if durable_order:
            await self._operator_store.persist_groups()
        return session

    def busy_addresses(self) -> set[SessionAddress]:
        """Sessions whose Agent Terminal is live or waiting for its launch."""
        owners = {owner for owner in self._pending_spawns.values() if owner is not None}
        owners.update(
            session.lifecycle_owner
            for session in self._sessions.values()
            if not session.finished and session.lifecycle_owner is not None
        )
        return {owner.address for owner in owners}

    def has_execution_work(self, owner: RunExecutionOwner) -> bool:
        return any(value == owner for value in self._pending_execution_spawns.values()) or any(
            session.execution_owner == owner and not session.finished
            for session in self._sessions.values()
        )

    async def transfer_scope(self, source: TerminalOwner, target: TerminalOwner) -> int:
        """Transfer lifecycle and attachment scopes after a successful Session move."""
        await self.scopes.settle_transfers(lambda owner: owner == source)
        moved = 0
        for session in self._sessions.values():
            if session.transfer(source, target):
                moved += 1
                self._checkpoints.sync(session.terminal_id)
        return moved

    async def transfer_agent_scope(self, agent_id: str, new_agent_id: str) -> int:
        """Move every lifecycle and attachment scope of a renamed Identity Agent to its new id.

        Each scope keeps its Session id, and a pending delivery follows the
        attachment; immutable provenance keeps the old id. Returns how many
        Terminal Sessions changed.
        """
        await self.scopes.settle_transfers(
            lambda owner: owner.project_id is None and owner.agent_id == agent_id
        )
        moved = 0
        for session in list(self._sessions.values()):
            scopes = {
                scope
                for scope in (session.lifecycle_owner, session.attachment)
                if scope is not None and scope.project_id is None and scope.agent_id == agent_id
            }
            for scope in scopes:
                session.transfer(scope, replace(scope, agent_id=new_agent_id))
            if scopes:
                moved += 1
                self._checkpoints.sync(session.terminal_id)
        return moved

    # Retention

    async def sweep_finished(self) -> None:
        """Forget terminal metadata after the bounded inspection window."""
        cutoff = _utc_now() - self._finished_session_ttl
        expired = [
            session
            for session in self._sessions.values()
            if session.finished_at is not None and session.finished_at < cutoff
        ]
        if expired:
            await self.forget(*expired)

    async def forget(self, *sessions: TerminalSession) -> None:
        for session in sessions:
            self._sessions.pop(session.terminal_id, None)
            session.release()
        await self._catalog.forgotten(*(session.terminal_id for session in sessions))

    async def _sweep_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._sweep_interval_seconds)
                await self.sweep_finished()
        except asyncio.CancelledError:
            return
