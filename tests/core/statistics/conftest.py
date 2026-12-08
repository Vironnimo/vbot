"""Statistics fixtures: a current-format data directory and services whose resources close."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from core.sessions import ChatSessionManager
from core.statistics import AgentDirectory, ProjectDirectory, StatisticsService
from core.statistics.index import StatisticsIndex
from core.usage import UsageRecorder
from core.utils.timestamps import format_canonical_timestamp
from tests.core.statistics.statistics_test_support import (
    BASE,
    LEDGER_CLOCKS,
    LedgerClock,
    StatisticsFactory,
    _FakeAgents,
    _FakeProjects,
)


@pytest.fixture
def manager(tmp_path: Path, current_format_data_directory: None) -> Iterator[ChatSessionManager]:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    yield sessions
    sessions.close()


@pytest.fixture
def index(tmp_path: Path) -> Iterator[StatisticsIndex]:
    """The Statistics index over the test's data directory, for ``statistics(index=...)``."""
    statistics_index = StatisticsIndex(tmp_path)
    yield statistics_index
    statistics_index.close()


@pytest.fixture
def statistics(tmp_path: Path, manager: ChatSessionManager) -> Iterator[StatisticsFactory]:
    """Build services over ``manager``; every index they use is closed afterwards.

    Each call opens its own index over the shared file unless ``index`` is given,
    like a restarted service.
    """
    indexes: list[StatisticsIndex] = []

    def build(
        agent_ids: tuple[str, ...] | list[str] = ("main",),
        *,
        projects: dict[str, list[str]] | None = None,
        index: StatisticsIndex | None = None,
        sessions: ChatSessionManager | None = None,
        **options: Any,
    ) -> StatisticsService:
        service_index = index if index is not None else StatisticsIndex(tmp_path)
        indexes.append(service_index)
        return StatisticsService(
            manager if sessions is None else sessions,
            cast(AgentDirectory, _FakeAgents(list(agent_ids))),
            None if projects is None else cast(ProjectDirectory, _FakeProjects(projects)),
            index=service_index,
            **options,
        )

    yield build
    for service_index in indexes:
        service_index.close()


@pytest.fixture
def ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manager: ChatSessionManager
) -> Iterator[UsageRecorder]:
    """A durable Usage ledger whose calls start at BASE unless a call says otherwise."""
    clock = LedgerClock()
    recorder = UsageRecorder(tmp_path / "model-usage.db", session_source=manager, clock=clock)
    LEDGER_CLOCKS[recorder] = clock
    monkeypatch.setattr(
        "core.usage.usage.utc_now_timestamp", lambda: format_canonical_timestamp(BASE)
    )
    yield recorder
    recorder.close()
