"""Recall tests start from the current empty store and share one Session manager."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

import pytest

from core.recall import HybridRecallBackend, RecallBackendContext, VectorRecallBackend
from core.sessions import ChatSessionManager, _store_fts
from tests.core.recall.recall_test_support import HybridBackendFactory, VectorBackendFactory


@pytest.fixture
def sessions(tmp_path: Path, current_format_data_directory: None) -> Iterator[ChatSessionManager]:
    """Canonical history for tests of the scan, Passage index or semantic indexer."""
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager:
        yield manager


@pytest.fixture
def indexed_sessions(
    tmp_path: Path, current_format_data_directory: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ChatSessionManager]:
    """Only catch_up_keyword_index advances the index, so the ranking cannot race."""
    monkeypatch.setattr(_store_fts.SearchIndex, "kick", lambda _index: None)
    with closing(ChatSessionManager(tmp_path)) as manager:
        yield manager


@pytest.fixture
def vector_backend(tmp_path: Path, sessions: ChatSessionManager) -> Iterator[VectorBackendFactory]:
    """Open ``vector`` backends over the test's Sessions, closed when the test ends.

    Each backend opens and owns its own Passage index under ``tmp_path``.
    """

    with ExitStack() as opened:

        def open_backend(
            *,
            embeddings: Any | None = None,
            logger: Any | None = None,
            on_waiting: Callable[[], None] | None = None,
        ) -> VectorRecallBackend:
            context = RecallBackendContext(
                data_dir=tmp_path, sessions=sessions, embeddings=embeddings, logger=logger
            )
            backend = VectorRecallBackend(context, on_waiting=on_waiting)
            opened.callback(backend.close)
            return backend

        yield open_backend


@pytest.fixture
def hybrid_backend(tmp_path: Path, sessions: ChatSessionManager) -> Iterator[HybridBackendFactory]:
    """Open ``hybrid`` backends over the test's Sessions, closed when the test ends.

    Each backend opens and owns its own Passage index under ``tmp_path``.
    """

    with ExitStack() as opened:

        def open_backend(*, embeddings: Any | None = None) -> HybridRecallBackend:
            context = RecallBackendContext(
                data_dir=tmp_path, sessions=sessions, embeddings=embeddings
            )
            backend = HybridRecallBackend(context)
            opened.callback(backend.close)
            return backend

        yield open_backend
