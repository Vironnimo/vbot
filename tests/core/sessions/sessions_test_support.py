"""Shared helpers for Session behavior tests; the ``manager`` fixture is in conftest."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager

import pytest

from core.database._runtime import READ_CONNECTION_LIMIT
from core.sessions import ChatSessionManager, SessionAddress


@contextmanager
def contended_session_read(
    manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Hold the fallback writer and free the reader pool at the worker's first retry."""
    database = manager.database
    waited = False
    with ExitStack() as readers, monkeypatch.context() as patched:
        for _ in range(READ_CONNECTION_LIMIT):
            readers.enter_context(database.read())

        def release_readers(deadline: float, patience_s: float) -> bool:
            nonlocal waited
            if waited:
                return False
            assert 0 < patience_s <= 20
            waited = True
            readers.close()
            return True

        patched.setattr(database._runtime, "_sleep_before_retry", release_readers)
        with database._runtime._lock:
            yield
        assert waited


def _address(agent_id: str, session_id: str, project_id: str | None = None) -> SessionAddress:
    return SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)
