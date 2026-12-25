"""Shared current-format data-directory setup for Session tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from core.database import write_bootstrap_marker
from core.sessions import ChatSessionManager, _store_fts


@pytest.fixture
def fresh_data_directory(tmp_path: Path) -> None:
    """Authorize bootstrap tests to create their own schema instead of copying one."""
    write_bootstrap_marker(tmp_path)


@pytest.fixture
def manager(tmp_path: Path, current_format_data_directory: None) -> Iterator[ChatSessionManager]:
    """Canonical Session operations without projection upkeep."""
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as sessions:
        yield sessions


@pytest.fixture
def controlled_index(monkeypatch: pytest.MonkeyPatch, current_format_data_directory: None) -> None:
    """Let tests choose when the keyword index catches up with canonical writes."""
    monkeypatch.setattr(_store_fts.SearchIndex, "kick", lambda _index: None)


@pytest.fixture
def indexed_manager(
    tmp_path: Path, current_format_data_directory: None
) -> Iterator[ChatSessionManager]:
    """Session operations that also exercise the keyword search projection."""
    with closing(ChatSessionManager(tmp_path)) as sessions:
        yield sessions
