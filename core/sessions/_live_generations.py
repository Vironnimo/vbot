"""Committed live generation identities for consumers that cannot read SQLite."""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING

from core.sessions._types import SessionAddress

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence


class LiveSessionGenerations:
    """Publish the writer's identity deltas without making readers wait for I/O."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._lock = Lock()
        self._revision = 0
        self._pending: dict[SessionAddress, str | None] = {}
        self._fenced: frozenset[SessionAddress] = frozenset()
        self._values = {
            SessionAddress(project_id or None, agent_id, session_id): generation_id
            for project_id, agent_id, session_id, generation_id in connection.execute(
                "SELECT project_id, agent_id, session_id, generation_id "
                "FROM main.sessions WHERE state = 'live'"
            )
        }
        connection.create_function("vbot_live_generation", 4, self._observe)
        connection.execute(
            "CREATE TEMP TRIGGER vbot_live_session_insert AFTER INSERT ON main.sessions "
            "WHEN NEW.state = 'live' BEGIN "
            "SELECT vbot_live_generation(NEW.project_id, NEW.agent_id, NEW.session_id, "
            "NEW.generation_id); END"
        )
        connection.execute(
            "CREATE TEMP TRIGGER vbot_live_session_change "
            "AFTER UPDATE OF state, project_id, agent_id, session_id ON main.sessions BEGIN "
            "SELECT vbot_live_generation(OLD.project_id, OLD.agent_id, OLD.session_id, NULL) "
            "WHERE OLD.state = 'live'; "
            "SELECT vbot_live_generation(NEW.project_id, NEW.agent_id, NEW.session_id, "
            "NEW.generation_id) WHERE NEW.state = 'live'; END"
        )
        connection.execute(
            "CREATE TEMP TRIGGER vbot_live_session_delete AFTER DELETE ON main.sessions "
            "WHEN OLD.state = 'live' BEGIN "
            "SELECT vbot_live_generation(OLD.project_id, OLD.agent_id, OLD.session_id, NULL); END"
        )

    @property
    def revision(self) -> int:
        return self._revision

    def lookup(self, addresses: Sequence[SessionAddress]) -> tuple[str | None, ...]:
        """The requested live ids from one process-local view; None is no authority."""
        with self._lock:
            return tuple(
                None if address in self._fenced else self._values.get(address)
                for address in addresses
            )

    def _observe(
        self, project_id: str, agent_id: str, session_id: str, generation_id: str | None
    ) -> None:
        self._pending[SessionAddress(project_id or None, agent_id, session_id)] = generation_id

    def fence(self) -> None:
        if self._pending:
            with self._lock:
                self._fenced = frozenset(self._pending)
                self._revision += 1

    def publish(self, committed: bool) -> None:
        if not self._pending:
            return
        with self._lock:
            if committed:
                for address, generation_id in self._pending.items():
                    if generation_id is None:
                        self._values.pop(address, None)
                    else:
                        self._values[address] = generation_id
            self._pending.clear()
            if self._fenced:
                self._fenced = frozenset()
                self._revision += 1

    def clear(self) -> None:
        with self._lock:
            self._values.clear()
            self._revision += 1
