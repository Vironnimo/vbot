"""Ordered restart checkpoints for open Agent terminals."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import (
    Callable,
    Mapping,
)
from typing import Any, Protocol

from core.sessions import SessionAddress
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp

from ._terminal_session import TerminalSession

_LOGGER = get_logger("tools.terminal_manager")


class TerminalCheckpointStore(Protocol):
    """Durable store for live Agent-attached Terminals across restarts."""

    def open_terminal_put(
        self,
        address: SessionAddress,
        *,
        terminal_id: str,
        call_name: str,
        program: str,
        computer_id: str,
        started_at: str,
    ) -> None: ...

    def open_terminal_delete(self, terminal_id: str) -> None: ...

    async def run_async[Result](
        self, function: Callable[..., Result], *args: Any, **kwargs: Any
    ) -> Result: ...


class TerminalCheckpoints:
    """Capture changes on the Event Loop and serialize writes per Terminal."""

    def __init__(
        self, store: TerminalCheckpointStore | None, sessions: Mapping[str, TerminalSession]
    ) -> None:
        self._store = store
        self._sessions = sessions
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def freeze(self) -> None:
        """Keep open terminals for startup recovery while shutdown ends their processes."""
        self._store = None

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks.values()), return_exceptions=True)

    def sync(self, terminal_id: str) -> None:
        store = self._store
        if store is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        session = self._sessions.get(terminal_id)
        if (
            session is not None
            and not session.finished
            and session.attachment is not None
            and session.execution_owner is None
        ):
            info = session.info()
            address = session.attachment.address
            started_at = format_canonical_timestamp(info.started_at)

            async def write() -> None:
                await store.run_async(
                    store.open_terminal_put,
                    address,
                    terminal_id=info.terminal_id,
                    call_name=info.call_name,
                    program=info.program,
                    computer_id=info.computer_id,
                    started_at=started_at,
                )

        else:

            async def write() -> None:
                await store.run_async(store.open_terminal_delete, terminal_id)

        previous = self._tasks.get(terminal_id)

        async def run_serialized() -> None:
            if previous is not None:
                with contextlib.suppress(Exception):
                    await previous
            try:
                await write()
            except Exception:
                _LOGGER.warning(
                    "Open-terminal checkpoint write failed (terminal=%s)",
                    terminal_id,
                    exc_info=True,
                )

        task = asyncio.create_task(run_serialized(), name=f"terminal-checkpoint:{terminal_id}")
        self._tasks[terminal_id] = task

        def cleanup(done: asyncio.Task[None]) -> None:
            if self._tasks.get(terminal_id) is done:
                self._tasks.pop(terminal_id, None)

        task.add_done_callback(cleanup)
