"""Contracts every Recall backend shares: scope isolation and continuation binding."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.chat import ChatMessage
from core.recall import (
    CanonicalSessionRecallBackend,
    HybridRecallBackend,
    RecallBackend,
    RecallBackendContext,
    RecallBackendRegistry,
    RecallSearchError,
    SqliteFtsRecallBackend,
    VectorRecallBackend,
)
from core.sessions import (
    ChatSession,
    ChatSessionManager,
    SessionReadBatch,
    SessionReadCursor,
    SessionSearchResult,
    SessionStoreCorruptError,
)
from tests.core.recall.recall_test_support import (
    StubEmbeddings,
    catch_up_keyword_index,
    embed_documents,
    request,
    timestamp,
)

pytestmark = pytest.mark.asyncio

BACKENDS = ["canonical_scan", "sqlite_fts", "vector", "hybrid"]


OpenBackend = Callable[[str], Awaitable[RecallBackend]]


@pytest.fixture
def sessions(indexed_sessions: ChatSessionManager) -> ChatSessionManager:
    return indexed_sessions


@pytest.fixture
def open_backend(tmp_path: Path, sessions: ChatSessionManager) -> Iterator[OpenBackend]:
    """Create a backend by name over the existing Sessions, their documents already embedded.

    A backend that owns a Passage index is closed when the test ends.
    """

    with ExitStack() as opened:

        async def create(name: str) -> RecallBackend:
            if name == "canonical_scan":
                return CanonicalSessionRecallBackend(sessions)
            embeddings = StubEmbeddings()
            context = RecallBackendContext(tmp_path, sessions, embeddings=embeddings)
            backend = RecallBackendRegistry.with_builtins().create(name, context)
            if isinstance(backend, VectorRecallBackend | HybridRecallBackend):
                opened.callback(backend.close)
                await embed_documents(backend.index, sessions, embeddings)
            elif isinstance(backend, SqliteFtsRecallBackend):
                await catch_up_keyword_index(sessions)
            return backend

        yield create


# Every backend binds its continuation through the shared scope read, so the
# internal scan proves each selection field and every other backend one of them.
_SELECTION_CHANGES: dict[str, dict[str, Any]] = {
    "query": {"query": "different"},
    "roles": {"roles": ("user",)},
    "since": {"since": datetime(2026, 1, 1, tzinfo=UTC)},
    "until": {"until": datetime(2026, 12, 31, tzinfo=UTC)},
    "match-mode": {"match_mode": "phrase"},
    "order": {"order": "oldest"},
    "session": {"session_id": "one"},
    "exclusions": {"excluded_session_ids": ("nonexistent",)},
    "subagents": {"include_subagents": True},
}


@pytest.mark.parametrize(
    ("backend_name", "fields"),
    [
        ("canonical_scan", tuple(_SELECTION_CHANGES)),
        ("sqlite_fts", ("roles",)),
        ("vector", ("session",)),
        ("hybrid", ("subagents",)),
    ],
)
async def test_changed_selection_rejects_continuation(
    sessions: ChatSessionManager,
    open_backend: OpenBackend,
    backend_name: str,
    fields: tuple[str, ...],
) -> None:
    session = sessions.create("coder", session_id="one")
    for day in (1, 2):
        session.append(ChatMessage.user("needle", timestamp=datetime(2026, 5, day, tzinfo=UTC)))
    recall = await open_backend(backend_name)
    original = request("needle", limit=1)
    first = await recall.search_page(original)
    continuation = replace(original, offset=1, limit=2, snapshot_id=first.snapshot_id)

    # Offset and page size may change within one selection.
    continued = await recall.search_page(continuation)
    assert continued.snapshot_id == first.snapshot_id
    for field in fields:
        changed = replace(continuation, **_SELECTION_CHANGES[field])
        with pytest.raises(RecallSearchError) as error:
            await recall.search_page(changed)
        assert error.value.code == "stale_cursor", field


@pytest.mark.parametrize("backend_name", ["canonical_scan", "sqlite_fts"])
async def test_time_ordered_message_pages_bind_the_history_they_actually_search(
    sessions: ChatSessionManager,
    open_backend: OpenBackend,
    backend_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = sessions.create("coder")
    session.append_many([ChatMessage.user("entry", timestamp=timestamp(day)) for day in (1, 2)])
    recall = await open_backend(backend_name)
    query = request("entry", order="newest", limit=1)
    first = await recall.search_page(query)
    search = sessions.search_messages

    def concurrent_append(*args: Any, **kwargs: Any) -> SessionSearchResult:
        session.append(ChatMessage.user("entry", timestamp=timestamp(3)))
        if backend_name == "sqlite_fts":
            # Keep the query method stable so only the changed history invalidates the cursor.
            sessions._store.reconcile_search()
        return search(*args, **kwargs)

    monkeypatch.setattr(sessions, "search_messages", concurrent_append)
    with pytest.raises(RecallSearchError) as stale:
        await recall.search_page(replace(query, offset=1, snapshot_id=first.snapshot_id))
    assert stale.value.code == "stale_cursor"


@pytest.mark.parametrize(
    "backend_type", [SqliteFtsRecallBackend, VectorRecallBackend, HybridRecallBackend]
)
async def test_keyword_continuations_follow_the_whole_bm25_corpus(
    tmp_path: Path,
    sessions: ChatSessionManager,
    backend_type: type[SqliteFtsRecallBackend | VectorRecallBackend | HybridRecallBackend],
) -> None:
    recall = backend_type(RecallBackendContext(tmp_path, sessions))
    try:
        session = sessions.create("coder")
        session.append_many(
            [
                ChatMessage.user("apple", timestamp=timestamp(2)),
                ChatMessage.user("grape", timestamp=timestamp(1)),
            ]
        )
        foreign = sessions.create("other")
        foreign.append_many([ChatMessage.user("unrelated") for _ in range(10)])
        if isinstance(recall, SqliteFtsRecallBackend):
            await catch_up_keyword_index(sessions)
        query = request("apple grape", match_mode="any_term", roles=("user",), limit=1)
        await recall.search_page(replace(query, agent_id="other"))
        first = await recall.search_page(query)
        assert first.has_more
        assert first.hits[0].generation_id == session.generation_id

        foreign.append_many([ChatMessage.user(first.hits[0].text) for _ in range(20)])
        if isinstance(recall, SqliteFtsRecallBackend):
            await catch_up_keyword_index(sessions)
        await recall.search_page(replace(query, agent_id="other"))
        reranked = await recall.search_page(query)
        assert reranked.hits[0].message_id != first.hits[0].message_id
        with pytest.raises(RecallSearchError) as stale:
            await recall.search_page(replace(query, offset=1, snapshot_id=first.snapshot_id))
        assert stale.value.code == "stale_cursor"

        sessions.delete(foreign.address)
        if isinstance(recall, HybridRecallBackend | VectorRecallBackend):
            await recall.index.remove_scope("other", None)
        else:
            await catch_up_keyword_index(sessions)
        with pytest.raises(RecallSearchError) as stale:
            await recall.search_page(replace(query, offset=1, snapshot_id=reranked.snapshot_id))
        assert stale.value.code == "stale_cursor"
    finally:
        if isinstance(recall, HybridRecallBackend | VectorRecallBackend):
            recall.close()


@pytest.mark.parametrize(
    ("backend_type", "semantic"),
    [(VectorRecallBackend, True), (VectorRecallBackend, False), (HybridRecallBackend, True)],
)
async def test_passage_continuation_rejects_repaired_session_coverage(
    tmp_path: Path,
    sessions: ChatSessionManager,
    backend_type: type[VectorRecallBackend | HybridRecallBackend],
    semantic: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = sessions.create("coder", session_id="source")
    source.append_many([ChatMessage.user("car"), ChatMessage.user("car repair")])
    fork = await sessions.fork(source.address)
    load = ChatSession.load_since

    def partial(
        session: ChatSession, cursor: SessionReadCursor | None = None
    ) -> SessionReadBatch | None:
        if session.address == source.address:
            raise SessionStoreCorruptError("unreadable Session")
        return load(session, cursor)

    embeddings = StubEmbeddings()
    query = request("car", limit=1)
    context = RecallBackendContext(tmp_path, sessions, embeddings=embeddings if semantic else None)
    recall = backend_type(context)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(ChatSession, "load_since", partial)
            if semantic:
                await embed_documents(recall.index, sessions, embeddings)
                assert (await recall.index.spent()).last_completed_at is None
            first = await recall.search_page(query)
            assert first.degraded and first.has_more
            assert first.hits[0].session_id == fork.id
        # Repair changes attribution only. Both Passages were already in the
        # corpus and no vector was waiting, so neither revision can detect it.
        with pytest.raises(RecallSearchError) as stale:
            await recall.search_page(replace(query, offset=1, snapshot_id=first.snapshot_id))
        assert stale.value.code == "stale_cursor"
        repaired = await recall.search_page(query)
        assert repaired.hits[0].session_id == source.id
        assert repaired.degraded is not semantic
    finally:
        recall.close()


@pytest.mark.parametrize("backend_name", BACKENDS)
async def test_project_scope_isolates_sessions_that_share_an_id(
    sessions: ChatSessionManager, open_backend: OpenBackend, backend_name: str
) -> None:
    shared_id = "11111111-1111-1111-1111-111111111111"
    personal = sessions.create("coder", session_id=shared_id)
    personal.append(ChatMessage.user("global carrots", timestamp=timestamp(1)))
    project = sessions.create("coder", session_id=shared_id, project_id="alpha")
    project.append(ChatMessage.user("project bananas", timestamp=timestamp(2)))
    recall = await open_backend(backend_name)

    for session, text in ((personal, "global carrots"), (project, "project bananas")):
        page = await recall.search_page(
            request("carrots bananas", project_id=session.address.project_id, match_mode="any_term")
        )
        assert [(hit.session_id, hit.generation_id, hit.text) for hit in page.hits] == [
            (shared_id, session.generation_id, text)
        ]
