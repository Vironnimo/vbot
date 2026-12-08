"""Shared current-format data-directory setup for Session tests."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from core.database import write_bootstrap_marker
from core.sessions import ChatSessionManager


@pytest.fixture(autouse=True)
def current_format_data_directory(tmp_path: Path) -> None:
    """Authorize the pytest data root instead of relying on Runtime heuristics."""
    write_bootstrap_marker(tmp_path)


@pytest.fixture
def session_store_directory(tmp_path: Path, current_session_store_template: Path) -> Path:
    """Give each manager a copy of the worker's empty current-format store."""
    for name in ("data-store.json", "sessions.db"):
        shutil.copy2(current_session_store_template / name, tmp_path)
    return tmp_path


@pytest.fixture
def manager(session_store_directory: Path) -> Iterator[ChatSessionManager]:
    """Canonical Session operations without projection upkeep."""
    with closing(ChatSessionManager(session_store_directory, maintain_search=False)) as sessions:
        yield sessions


@pytest.fixture
def indexed_manager(session_store_directory: Path) -> Iterator[ChatSessionManager]:
    """Session operations that also exercise the keyword search projection."""
    with closing(ChatSessionManager(session_store_directory)) as sessions:
        yield sessions
