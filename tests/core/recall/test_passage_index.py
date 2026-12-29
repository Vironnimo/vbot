"""The one disposable Passage index: catalog, literal FTS, vectors and indexing state."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from core.chat import ChatMessage
from core.database import (
    APPLICATION_IDS,
    DatabaseCorruptError,
    projection_failure,
)
from core.model_tasks import EmbeddingUsage
from core.recall import (
    HybridRecallBackend,
    PassageIndex,
    PassageIndexError,
    RecallSearchError,
    VectorHeader,
)
from core.recall import _passage_catalog as catalog_module
from core.recall import passage_index as passage_index_module
from core.recall._passage_catalog import (
    Candidates,
    CatalogPlan,
    PassageCatalog,
    SessionPassages,
    text_hash,
)
from core.recall.canonical import RecallScope
from core.recall.passage_index import IndexSpent, SpentMeasure
from core.recall.passages import (
    PASSAGE_OVERLAP_CHARS,
    PASSAGE_POLICY_VERSION,
    PASSAGE_TARGET_CHARS,
    Passage,
    build_session_passages,
)
from core.runs import RunKind
from core.secrets.agent_secrets import SecretMasker
from core.sessions import ChatSession, ChatSessionManager
from core.usage import MAX_REQUEST_TOKENS
from tests.core.recall.recall_test_support import (
    HybridBackendFactory,
    connect_store,
    request,
    timestamp,
)

pytestmark = pytest.mark.asyncio

HEADER = VectorHeader(provider_id="p", model_id="m", dimension=3)
VECTORS: dict[str, list[float]] = {
    "alpha": [1.0, 0.0, 0.0],
    "beta": [0.0, 1.0, 0.0],
    "gamma": [0.0, 0.0, 1.0],
    "delta": [0.7, 0.7, 0.0],
    "beta grown": [0.1, 0.9, 0.0],
}
AT = datetime(2026, 5, 1, 12, tzinfo=UTC)


def _passage(
    text: str,
    *,
    passage_id: str | None = None,
    start_message_id: str = "m1",
    end_message_id: str = "m1",
    timestamp: str = "2026-05-01T12:00:00.000000Z",
) -> Passage:
    return Passage(
        passage_id=passage_id or f"id-{text}",
        text=text,
        start_message_id=start_message_id,
        end_message_id=end_message_id,
        start_timestamp=timestamp,
        end_timestamp=timestamp,
        start_role="user",
        end_role="user",
        start_offset=0,
        end_offset=len(text),
        source_length=len(text),
    )


def _change(
    session_id: str,
    passages: Sequence[Passage],
    *,
    revision: int = 1,
    previous: tuple[str, int] | None = None,
    owned: Sequence[bool] | None = None,
) -> SessionPassages:
    return SessionPassages(
        session_id=session_id,
        previous=previous,
        version=("generation", revision),
        passages=tuple(passages),
        owned=tuple(owned if owned is not None else [True] * len(passages)),
    )


async def _apply(
    index: PassageIndex,
    *changes: SessionPassages,
    project: str = "",
    pruned: Sequence[str] = (),
    agent_id: str = "coder",
) -> None:
    versions = await index.list_indexed_sessions(agent_id, project or None) if pruned else {}
    await index.apply(
        CatalogPlan(
            agent_id,
            project,
            tuple((session_id, versions[session_id]) for session_id in pruned),
            tuple(changes),
        )
    )


async def _index(
    index: PassageIndex,
    sessions: Mapping[str, Sequence[Passage]],
    *,
    project: str = "",
    header: VectorHeader = HEADER,
) -> None:
    """Pin *header*, add new Sessions and embed every waiting Passage."""
    await index.use_space(header)
    await _apply(
        index,
        *(_change(session_id, passages) for session_id, passages in sessions.items()),
        project=project,
    )
    await _embed_waiting(index, header)


async def _embed_waiting(
    index: PassageIndex,
    header: VectorHeader = HEADER,
    *,
    usage: EmbeddingUsage | None = None,
    characters: int = 0,
) -> list[str]:
    batch = await index.pending_texts(limit=1000)
    assert await index.store_vectors(
        header, {key: VECTORS[text] for key, text in batch}, usage=usage, characters=characters
    )
    return sorted(text for _key, text in batch)


def _candidates(*session_ids: str, project: str = "") -> Candidates:
    return Candidates(
        "coder",
        project,
        {session_id: order for order, session_id in enumerate(session_ids)},
        dict.fromkeys(session_ids, ("generation", 1)),
    )


async def _nearest(
    index: PassageIndex,
    vector: Sequence[float],
    candidates: Candidates,
    *,
    limit: int = 10,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[tuple[str, str]]:
    result = await index.knn_search(
        header=HEADER,
        query_vector=vector,
        limit=limit,
        candidates=candidates,
        since=since,
        until=until,
    )
    return [(session_id, passage.text) for passage, session_id, _distance in result.matches]


def _identity(path: Path) -> dict[str, object]:
    with closing(sqlite3.connect(path)) as connection:
        identity: dict[str, object] = dict(
            connection.execute("SELECT key, value FROM kernel_meta").fetchall()
        )
        identity["application_id"] = connection.execute("PRAGMA application_id").fetchone()[0]
    return identity


def _refs(path: Path) -> dict[str, int]:
    with closing(connect_store(path)) as connection:
        return {
            str(text): int(ref)
            for ref, text in connection.execute("SELECT passage_ref, text FROM passages")
        }


# ---------------------------------------------------------------------------
# The kernel disposable projection
# ---------------------------------------------------------------------------


def _delete(path: Path) -> None:
    path.unlink()


def _outdate(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE kernel_meta SET value = '0' WHERE key = 'projection_version'")


def _overwrite(path: Path) -> None:
    path.write_bytes(b"not a sqlite database")


@pytest.mark.parametrize(
    "damage",
    [None, _delete, _outdate, _overwrite],
    ids=["current", "deleted", "old-version", "unreadable"],
)
async def test_passage_index_opens_as_the_current_disposable_projection(
    tmp_path: Path, damage: Callable[[Path], None] | None
) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"one": [_passage("alpha")]})
    old_identity = _identity(index.path)
    index.close()
    if damage is not None:
        damage(index.path)

    reopened = PassageIndex(tmp_path)
    indexed = await reopened.list_indexed_sessions("coder")
    await _index(reopened, {"two": [_passage("beta")]})

    identity = _identity(reopened.path)
    assert reopened.path == tmp_path / "recall" / "passage_index.sqlite"
    assert identity["application_id"] == APPLICATION_IDS["recall_index"]
    assert identity["database_name"] == "recall_index"
    assert identity["projection_version"] == str(PASSAGE_POLICY_VERSION)
    # A stale or unreadable index is discarded, never migrated.
    assert (identity["database_id"] == old_identity["database_id"]) is (damage is None)
    assert set(indexed) == ({"one"} if damage is None else set())
    assert await _nearest(reopened, [0.0, 1.0, 0.0], _candidates("two")) == [("two", "beta")]
    with closing(connect_store(reopened.path)) as connection:
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    # One database holds the catalog, both literal indexes, the vectors and the
    # indexing state; Messages stay in the Session store.
    assert {
        "passages",
        "passages_fts",
        "passages_fts_tokens",
        "passage_vectors",
        "pending_vectors",
        "skipped_texts",
        "indexer_state",
    } <= tables
    assert not {"messages", "messages_fts"} & tables
    reopened.close()


async def test_pinned_space_without_its_vector_table_is_damage(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"one": [_passage("alpha")]})
    with closing(connect_store(index.path)) as connection, connection:
        connection.execute("DROP TABLE passage_vectors")

    with pytest.raises(Exception) as failure:
        await index.read_header()

    assert projection_failure(failure.value) == "rebuild"
    index.close()


@pytest.mark.parametrize("damage", ["drop_vector", "queue_vector", "unqueue_vector", "queue"])
async def test_missing_vector_objects_repair_orphaned_and_reused_rows(
    tmp_path: Path, damage: str
) -> None:
    with closing(PassageIndex(tmp_path)) as index:
        await _index(index, {"keep": [_passage("alpha")]})
        await _apply(index, _change("old", [_passage("beta"), _passage("delta")]))
        if damage != "unqueue_vector":
            await _embed_waiting(index)
        before = await index.read_header()
        assert before is not None
        if damage != "queue":
            await index.write(
                lambda connection: connection.execute(f"DROP TRIGGER passages_{damage}")
            )
        await _apply(index, pruned=["old"])
        # A missing unqueue trigger leaves orphaned queue entries blocking rowid reuse.
        if damage != "unqueue_vector":
            await _apply(index, _change("new", [_passage("gamma")]))
        if damage == "queue":
            await index.write(lambda connection: connection.execute("DROP TABLE pending_vectors"))

    with closing(PassageIndex(tmp_path)) as reopened:
        after = await reopened.read_header()
        assert after is not None and after == before
        if damage == "drop_vector":
            assert after.generation != before.generation
        if damage == "unqueue_vector":
            assert (await reopened.counts()).waiting == 0
            await _apply(reopened, _change("new", [_passage("gamma")]))
        assert (await reopened.counts()).waiting == 1
        assert await _nearest(reopened, VECTORS["beta"], _candidates("keep", "new")) == [
            ("keep", "alpha")
        ]
        assert await _embed_waiting(reopened) == ["gamma"]
        # Copying an existing embedding can immediately reuse the remaining rowid.
        await _apply(reopened, _change("copy", [_passage("alpha", passage_id="other")]))
        assert await _nearest(reopened, VECTORS["alpha"], _candidates("copy")) == [
            ("copy", "alpha")
        ]
        await _apply(reopened, pruned=["copy"])
        await _apply(reopened, _change("last", [_passage("delta")]))
        assert await _embed_waiting(reopened) == ["delta"]


async def test_missing_vector_and_queue_triggers_leave_no_proof_of_vector_identity(
    tmp_path: Path,
) -> None:
    with closing(PassageIndex(tmp_path)) as index:
        await _index(index, {"keep": [_passage("alpha")], "old": [_passage("beta")]})
        before = await index.read_header()
        assert before is not None
        await index.record_skipped(HEADER, {text_hash("gamma"): "context_overflow"}, at=AT)
        await index.write(
            lambda connection: connection.execute("DROP TRIGGER passages_drop_vector")
        )
        await index.write(
            lambda connection: connection.execute("DROP TRIGGER passages_queue_vector")
        )
        await _apply(index, pruned=["old"])
        # The skipped text takes over beta's rowid without entering the queue.
        await _apply(index, _change("new", [_passage("gamma")]))

    with closing(PassageIndex(tmp_path)) as reopened:
        after = await reopened.read_header()
        assert after is not None and after.generation != before.generation
        counts = await reopened.counts()
        assert (counts.indexed, counts.waiting, counts.skipped) == (0, 1, 1)
        assert await _nearest(reopened, VECTORS["beta"], _candidates("keep", "new")) == []
        assert await _embed_waiting(reopened) == ["alpha"]


# ---------------------------------------------------------------------------
# Embedding space, the embedding queue and skipped texts
# ---------------------------------------------------------------------------


async def test_first_space_pins_header_and_queues_new_passages(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    assert await index.read_header() is None

    assert await index.use_space(HEADER) is True
    assert await index.use_space(HEADER) is False
    await _apply(index, _change("one", [_passage("alpha"), _passage("beta")]))

    assert await index.read_header() == HEADER
    assert await index.count_pending(_candidates("one")) == 2
    assert await _embed_waiting(index) == ["alpha", "beta"]
    assert await index.count_pending(_candidates("one")) == 0
    index.close()


async def test_each_text_is_embedded_once_for_every_passage_that_shows_it(
    tmp_path: Path,
) -> None:
    index = PassageIndex(tmp_path)
    await index.use_space(HEADER)
    await _apply(index, _change("one", [_passage("alpha")]))
    await _apply(index, _change("one", [_passage("alpha")]), project="proj")

    # Waiting Passages with the same text wait for one vector.
    assert await index.pending_texts(limit=10) == [(text_hash("alpha"), "alpha")]
    assert await index.store_vectors(HEADER, {text_hash("alpha"): VECTORS["alpha"]})
    assert await index.count_pending(_candidates("one")) == 0
    assert await index.count_pending(_candidates("one", project="proj")) == 0

    # A new Passage with a stored text reuses its vector without waiting.
    await _apply(
        index, _change("two", [_passage("alpha", passage_id="other", end_message_id="m2")])
    )
    assert await index.pending_texts(limit=10) == []
    assert await _nearest(index, [1.0, 0.0, 0.0], _candidates("two")) == [("two", "alpha")]
    assert await _nearest(index, [1.0, 0.0, 0.0], _candidates("one", project="proj")) == [
        ("one", "alpha")
    ]
    index.close()


async def test_waiting_embeddings_mask_secrets_crossing_passage_boundaries(tmp_path: Path) -> None:
    value = "password-across-many-windows"
    source = "🔍 search " + value + " or {{secret:OLD_PRIVATE_KEY}} in here"
    masker = SecretMasker({value: "[redacted]"}, filter_references=True)
    index = PassageIndex(tmp_path, secret_masker=lambda: masker)
    passages = build_session_passages([ChatMessage.user(source)], target_chars=24, overlap_chars=4)
    try:
        await index.use_space(HEADER)
        await _apply(index, _change("one", passages))
        pending = dict(await index.pending_texts(limit=10))
        assert [pending[text_hash(p.text)] for p in passages] == [
            "🔍 search [redacted]",
            "[redacted] or [redacted]",
            " [redacted]",
            "[redacted] in here",
        ]
    finally:
        index.close()


async def test_waiting_texts_are_newest_first_and_skipped_texts_never_wait(
    tmp_path: Path,
) -> None:
    index = PassageIndex(tmp_path)
    await index.use_space(HEADER)
    await _apply(
        index,
        _change("old", [_passage("alpha", timestamp="2026-01-01T00:00:00.000000Z")]),
        _change("new", [_passage("beta", timestamp="2026-06-01T00:00:00.000000Z")]),
        _change("newest", [_passage("gamma", timestamp="2026-07-01T00:00:00.000000Z")]),
        _change("duplicate", [_passage("alpha", timestamp="2026-07-01T00:00:00.000000Z")]),
    )

    # A repeated text uses its newest Passage; equal dates break ties by hash.
    assert [text for _key, text in await index.pending_texts(limit=2)] == ["alpha", "gamma"]
    candidates = _candidates("old", "new")
    since = datetime(2026, 3, 1, tzinfo=UTC)
    assert await index.count_pending(candidates) == 2
    assert await index.count_pending(candidates, since=since) == 1

    assert await index.record_skipped(HEADER, {text_hash("beta"): "context_overflow"}, at=AT)

    assert [text for _key, text in await index.pending_texts(limit=10)] == ["alpha", "gamma"]
    assert await index.count_pending(candidates) == 1
    counts = await index.counts()
    assert (counts.indexed, counts.waiting, counts.skipped) == (0, 3, 1)
    assert (counts.waiting_texts, counts.waiting_characters) == (2, len("gamma") + len("alpha"))
    # A space the index has left records nothing.
    other = VectorHeader(provider_id="p", model_id="m2", dimension=3)
    assert await index.record_skipped(other, {text_hash("gamma"): "provider_rejected"}, at=AT) is (
        False
    )
    assert (await index.counts()).skipped == 1
    # Finishing one text removes every queued copy without affecting priority.
    await index.store_vectors(HEADER, {text_hash("alpha"): VECTORS["alpha"]})
    assert await index.pending_texts(limit=10) == [(text_hash("gamma"), "gamma")]
    counts = await index.counts()
    assert (counts.indexed, counts.waiting, counts.skipped) == (2, 1, 1)
    assert (counts.waiting_texts, counts.waiting_characters) == (1, len("gamma"))
    index.close()


@pytest.mark.parametrize("text", ["beta", "abc\0🔍\0β"], ids=["plain", "embedded-nul"])
async def test_queue_reads_do_not_walk_already_indexed_passages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"done": [_passage("alpha")]})
    await _apply(
        index,
        _change("waiting", [_passage(text)]),
        _change("duplicate", [_passage(text, passage_id="other")]),
    )
    original_read = index.read
    statements: list[str] = []

    async def recording_read[T](operation: Callable[[sqlite3.Connection], T]) -> T:
        def record(connection: sqlite3.Connection) -> T:
            connection.set_trace_callback(statements.append)
            try:
                return operation(connection)
            finally:
                connection.set_trace_callback(None)

        return await original_read(record)

    monkeypatch.setattr(index, "read", recording_read)
    assert await index.pending_texts(limit=1) == [(text_hash(text), text)]
    counts = await index.counts()
    assert (counts.waiting_texts, counts.waiting_characters) == (1, len(text))
    await index.store_vectors(HEADER, {text_hash(text): VECTORS["beta"]})
    assert await index.pending_texts(limit=1) == []
    assert (await index.counts()).waiting_texts == 0

    def check_plans(connection: sqlite3.Connection) -> None:
        selections = [statement for statement in statements if "FROM pending_vectors" in statement]
        assert selections
        for statement in selections:
            plan = [str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + statement)]
            assert not any(re.search(r"\bSCAN (?:p|passages)\b", detail) for detail in plan), plan

    await original_read(check_plans)
    index.close()


async def test_index_refuses_invalid_spaces_and_vectors_of_a_space_it_left(
    tmp_path: Path,
) -> None:
    index = PassageIndex(tmp_path)
    for dimension in (0, 8193):
        with pytest.raises(PassageIndexError):
            await index.use_space(replace(HEADER, dimension=dimension))
    await index.use_space(HEADER)
    await _apply(index, _change("one", [_passage("alpha")]))
    other = VectorHeader(provider_id="p", model_id="m2", dimension=3)

    assert await index.store_vectors(other, {text_hash("alpha"): VECTORS["alpha"]}) is False
    assert await index.count_pending(_candidates("one")) == 1
    with pytest.raises(PassageIndexError):
        await index.store_vectors(HEADER, {text_hash("alpha"): [1.0, 0.0]})
    with pytest.raises(PassageIndexError):
        await index.store_vectors(HEADER, {text_hash("alpha"): [0.0] * 3})
    index.close()


async def test_spent_usage_accumulates_with_stored_vectors_by_what_was_reported(
    tmp_path: Path,
) -> None:
    index = PassageIndex(tmp_path)
    await index.use_space(HEADER)
    await _apply(index, _change("one", [_passage("alpha")]), _change("two", [_passage("beta")]))
    priced = EmbeddingUsage(
        requests=1, token_reports=1, input_tokens=7, total_tokens=7, cost_reports=1, cost=0.25
    )
    # A provider that names only the total tokens.
    tokens_only = EmbeddingUsage(requests=1, token_reports=1, total_tokens=3)
    unreported = EmbeddingUsage(requests=1)
    # Reports for only some of a call's requests cannot be matched to its texts.
    partial = EmbeddingUsage(requests=2, cost_reports=1, cost=0.5)
    assert await index.spent() == IndexSpent()

    for usage, characters in ((priced, 20), (tokens_only, 9), (unreported, 11), (partial, 40)):
        await _embed_waiting(index, usage=usage, characters=characters)
    await index.mark_completed(AT)

    spent = await index.spent()
    assert (spent.requests, spent.token_reports, spent.input_tokens, spent.total_tokens) == (
        5,
        2,
        7,
        10,
    )
    assert (spent.cost_reports, spent.cost) == (2, 0.75)
    assert spent.measure == SpentMeasure(
        requests=3,
        characters=29,
        tokens=10,
        priced_tokens=7,
        priced_cost=0.25,
        unpriced_tokens=3,
        unpriced_characters=11,
    )
    assert spent.last_completed_at == "2026-05-01T12:00:00.000000Z"
    counts = await index.counts()
    assert (counts.indexed, counts.waiting, counts.waiting_characters) == (2, 0, 0)

    # Each physical report stays within the remote cap. A cumulative sum can exceed it.
    await _embed_waiting(
        index,
        usage=EmbeddingUsage(requests=2, token_reports=2, total_tokens=2 * MAX_REQUEST_TOKENS),
    )
    assert (await index.spent()).total_tokens == 10 + 2 * MAX_REQUEST_TOKENS
    # A local tokenizer supplies its own counts. Its totals start with its own space.
    local = replace(HEADER, provider_id="local")
    await index.use_space(local)
    local_tokens = MAX_REQUEST_TOKENS + 1
    await index.store_vectors(
        local,
        {},
        usage=EmbeddingUsage(
            requests=1, token_reports=1, total_tokens=local_tokens, cost_reports=1
        ),
    )
    assert (await index.spent()).total_tokens == local_tokens
    index.close()


async def _change_space(index: PassageIndex) -> VectorHeader | None:
    wider = VectorHeader(provider_id="p", model_id="m", dimension=4)
    assert await index.use_space(wider) is True
    return wider


async def _reset(index: PassageIndex) -> VectorHeader | None:
    await index.reset_vectors()
    return None


@pytest.mark.parametrize("leave", [_change_space, _reset], ids=["space-change", "reset"])
async def test_leaving_a_space_queues_every_passage_and_clears_its_state(
    tmp_path: Path, leave: Callable[[PassageIndex], Any]
) -> None:
    index = PassageIndex(tmp_path)
    await index.use_space(HEADER)
    await _apply(index, _change("one", [_passage("alpha")]), _change("two", [_passage("beta")]))
    await index.record_skipped(HEADER, {text_hash("beta"): "provider_rejected"}, at=AT)
    await _embed_waiting(index, usage=EmbeddingUsage(requests=1, cost_reports=1, cost=0.5))
    await index.mark_completed(AT)

    header = await leave(index)

    assert await index.read_header() == header
    assert await index.count_pending(_candidates("one", "two")) == 2
    counts = await index.counts()
    assert (counts.indexed, counts.waiting, counts.skipped) == (0, 2, 0)
    assert await index.spent() == type(await index.spent())()
    with pytest.raises(PassageIndexError):
        await _nearest(index, [1.0, 0.0, 0.0], _candidates("one"))
    if header is not None:
        result = await index.knn_search(
            header=header,
            query_vector=[1.0, 0.0, 0.0, 0.0],
            limit=5,
            candidates=_candidates("one"),
        )
        assert result.matches == ()
    index.close()


# ---------------------------------------------------------------------------
# Catalog refresh and scope eviction
# ---------------------------------------------------------------------------


async def test_refresh_keeps_unchanged_passages_and_drops_vanished_ones(
    tmp_path: Path,
) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"one": [_passage("alpha"), _passage("beta")]})
    before = _refs(index.path)

    await _apply(
        index,
        _change(
            "one",
            [_passage("alpha"), _passage("beta grown", passage_id="id-beta")],
            revision=2,
            previous=("generation", 1),
        ),
    )

    after = _refs(index.path)
    assert after["alpha"] == before["alpha"]
    assert set(after) == {"alpha", "beta grown"}
    assert await _embed_waiting(index) == ["beta grown"]
    assert await index.list_indexed_sessions("coder") == {"one": ("generation", 2)}
    with closing(connect_store(index.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM passage_vectors").fetchone()[0] == 2
    index.close()


@pytest.mark.parametrize("mutation", ["insert", "update", "prune"])
async def test_refresh_skips_a_session_refreshed_by_another_writer(
    tmp_path: Path, mutation: str
) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"one": [_passage("alpha")]})
    stale = CatalogPlan(
        "coder",
        "",
        (("one", ("generation", 1)),) if mutation == "prune" else (),
        ()
        if mutation == "prune"
        else (
            _change(
                "one",
                [],
                revision=3,
                previous=None if mutation == "insert" else ("generation", 1),
            ),
        ),
    )
    await _apply(index, _change("one", [_passage("beta")], revision=2, previous=("generation", 1)))

    await index.apply(stale)

    assert await index.list_indexed_sessions("coder") == {"one": ("generation", 2)}
    assert set(_refs(index.path)) == {"beta"}
    await _embed_waiting(index)
    # A ranking prepared for the old version must not read the concurrent
    # writer's replacement, even when the public Session id stays the same.
    assert await _nearest(index, [0.0, 1.0, 0.0], _candidates("one")) == []
    current = replace(_candidates("one"), versions={"one": ("generation", 2)})
    assert await _nearest(index, [0.0, 1.0, 0.0], current) == [("one", "beta")]
    index.close()


async def test_refresh_stamps_a_session_without_passages(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    await index.use_space(HEADER)

    await _apply(index, _change("inert", []))

    assert await index.list_indexed_sessions("coder") == {"inert": ("generation", 1)}
    index.close()


async def test_prune_keeps_passages_another_session_shows(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    shared = _passage("alpha")
    await _index(index, {"origin": [shared, _passage("beta")], "fork": [shared]})

    await _apply(index, pruned=["origin"])

    assert await index.list_indexed_sessions("coder") == {"fork": ("generation", 1)}
    assert set(_refs(index.path)) == {"alpha"}
    assert await _nearest(index, [1.0, 0.0, 0.0], _candidates("fork")) == [("fork", "alpha")]

    await index.remove_session("coder", None, "fork")

    assert _refs(index.path) == {}
    with closing(connect_store(index.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM passage_vectors").fetchone()[0] == 0
    index.close()


async def test_prune_remove_and_scope_eviction_affect_only_the_named_scope(
    tmp_path: Path,
) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"shared": [_passage("alpha")]})
    await _index(index, {"shared": [_passage("beta")], "other": []}, project="proj")
    await _apply(index, _change("own", [_passage("gamma")]), agent_id="writer")
    await _embed_waiting(index)

    assert await index.indexed_scopes() == {(None, "coder"), ("proj", "coder"), (None, "writer")}

    await _apply(index, pruned=["shared"], project="proj")
    await index.remove_session("coder", "proj", "other")
    await index.remove_scope("writer", None)

    assert set(await index.list_indexed_sessions("coder")) == {"shared"}
    assert await index.list_indexed_sessions("coder", "proj") == {}
    assert await index.list_indexed_sessions("writer") == {}
    assert await index.indexed_scopes() == {(None, "coder")}
    assert set(_refs(index.path)) == {"alpha"}
    index.close()


# ---------------------------------------------------------------------------
# KNN and attribution
# ---------------------------------------------------------------------------


async def test_knn_returns_nearest_passages_by_cosine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cosine_blob = passage_index_module._cosine_blob

    def serialize_on_worker(vector: Sequence[float]) -> bytes:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return cosine_blob(vector)

    monkeypatch.setattr(passage_index_module, "_cosine_blob", serialize_on_worker)
    index = PassageIndex(tmp_path)
    await _index(
        index,
        {"a": [_passage("alpha")], "b": [_passage("beta")], "d": [_passage("delta")]},
    )

    assert await _nearest(index, [1.0, 0.1, 0.0], _candidates("a", "b", "d"), limit=2) == [
        ("a", "alpha"),
        ("d", "delta"),
    ]
    await _apply(index, _change("tiny", [_passage("tiny")]))
    await index.store_vectors(HEADER, {text_hash("tiny"): [1e-240, 0.0, 0.0]})
    assert await _nearest(index, [1e240, 0.0, 0.0], _candidates("b", "tiny")) == [
        ("tiny", "tiny"),
        ("b", "beta"),
    ]
    with pytest.raises(PassageIndexError):
        await index.knn_search(
            header=VectorHeader(provider_id="p", model_id="other", dimension=3),
            query_vector=[1.0, 0.0, 0.0],
            limit=1,
            candidates=_candidates("a"),
        )
    index.close()


async def test_unrankable_stored_vectors_requeue_only_the_affected_rows(tmp_path: Path) -> None:
    with closing(PassageIndex(tmp_path)) as index:
        await _index(index, {"one": [_passage("alpha"), _passage("beta")]})
        ref = _refs(index.path)["alpha"]
        # Reopen the index a previous version left with a zero vector.
        await index.write(
            lambda c: c.execute(
                "UPDATE passage_vectors SET embedding = zeroblob(12) WHERE rowid = ?", (ref,)
            )
        )
    with closing(PassageIndex(tmp_path)) as index:
        candidates = _candidates("one")
        with pytest.raises(PassageIndexError):
            await _nearest(index, VECTORS["alpha"], candidates)
        assert await index.pending_texts(limit=2) == [(text_hash("alpha"), "alpha")]
        assert await _nearest(index, VECTORS["alpha"], candidates) == [("one", "beta")]
        await _embed_waiting(index)
        assert await _nearest(index, VECTORS["alpha"], candidates, limit=1) == [("one", "alpha")]


async def test_knn_ranks_at_most_its_limit_and_reports_the_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(passage_index_module, "KNN_MAX_K", 2)
    index = PassageIndex(tmp_path)
    await _index(
        index,
        {"a": [_passage("alpha")], "b": [_passage("beta")], "d": [_passage("delta")]},
    )
    candidates = _candidates("a", "b", "d")

    capped = await index.knn_search(
        header=HEADER, query_vector=[1.0, 0.1, 0.0], limit=3, candidates=candidates
    )
    within = await index.knn_search(
        header=HEADER, query_vector=[1.0, 0.1, 0.0], limit=2, candidates=candidates
    )

    assert [passage.text for passage, _session, _distance in capped.matches] == ["alpha", "delta"]
    assert capped.truncated is True
    assert within.truncated is False
    index.close()


async def test_knn_query_the_vector_index_rejects_is_not_damage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"a": [_passage("alpha")]})
    identity = _identity(index.path)
    # Above sqlite-vec's own limit of 4096 the extension rejects the query.
    monkeypatch.setattr(passage_index_module, "KNN_MAX_K", 5000)

    with pytest.raises(PassageIndexError) as failure:
        await _nearest(index, [1.0, 0.0, 0.0], _candidates("a"), limit=5000)
    await index.discard_if_damaged(failure.value)

    assert projection_failure(failure.value) is None
    assert _identity(index.path)["database_id"] == identity["database_id"]
    assert await _nearest(index, [1.0, 0.0, 0.0], _candidates("a")) == [("a", "alpha")]
    index.close()


async def test_shared_passage_is_reported_once_by_owner_then_newest(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    shared = _passage("alpha")
    await index.use_space(HEADER)
    await _apply(
        index,
        _change("origin", [shared]),
        _change("older", [shared, _passage("beta", end_message_id="o1")], owned=[False, True]),
        _change("newer", [shared], owned=[False]),
    )
    await _embed_waiting(index)
    everyone = _candidates("origin", "older", "newer")

    assert await _nearest(index, [1.0, 0.0, 0.0], everyone) == [
        ("origin", "alpha"),
        ("older", "beta"),
    ]
    without_origin = _candidates("older", "newer")
    assert await _nearest(index, [1.0, 0.0, 0.0], without_origin) == [
        ("newer", "alpha"),
        ("older", "beta"),
    ]
    only_older = _candidates("older")
    assert await _nearest(index, [1.0, 0.0, 0.0], only_older) == [
        ("older", "alpha"),
        ("older", "beta"),
    ]
    index.close()


@pytest.mark.parametrize("hidden_count", [3, 40])
async def test_candidate_filter_runs_inside_knn_without_starving(
    tmp_path: Path, hidden_count: int
) -> None:
    index = PassageIndex(tmp_path)
    hidden = {
        f"hidden-{number}": [
            _passage("alpha", passage_id=f"h{number}", end_message_id=f"h{number}")
        ]
        for number in range(hidden_count)
    }
    await _index(index, {**hidden, "visible": [_passage("delta")], "far": [_passage("gamma")]})

    matches = await _nearest(
        index,
        [1.0, 0.0, 0.0],
        _candidates("visible", "far", "not-indexed-yet"),
        limit=2,
        since=datetime(2026, 1, 1, tzinfo=UTC),
        until=datetime(2026, 12, 31, tzinfo=UTC),
    )

    assert matches == [("visible", "delta"), ("far", "gamma")]
    index.close()


async def test_non_canonical_passage_timestamp_is_damage(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    await index.use_space(HEADER)
    await _apply(
        index, _change("offset", [_passage("alpha", timestamp="2026-05-01T12:00:00+00:00")])
    )

    with pytest.raises(DatabaseCorruptError) as caught:
        await index.store_vectors(HEADER, {text_hash("alpha"): VECTORS["alpha"]})

    assert projection_failure(caught.value) == "rebuild"
    assert await index.count_pending(_candidates("offset")) == 1
    index.close()


async def test_knn_time_filters_exclude_passages_outside_the_period(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    await _index(
        index,
        {
            "old": [_passage("alpha", timestamp="2026-01-01T00:00:00.000000Z")],
            "new": [_passage("delta", timestamp="2026-06-01T00:00:00.000000Z")],
        },
    )

    matches = await _nearest(
        index, [1.0, 0.0, 0.0], _candidates("old", "new"), since=datetime(2026, 3, 1, tzinfo=UTC)
    )

    assert matches == [("new", "delta")]
    index.close()


async def test_same_session_uuid_in_two_scopes_stays_distinct(tmp_path: Path) -> None:
    index = PassageIndex(tmp_path)
    await _index(index, {"shared": [_passage("alpha")]})
    await _index(index, {"shared": [_passage("beta")]}, project="proj")

    assert set(await index.list_indexed_sessions("coder")) == {"shared"}
    assert set(await index.list_indexed_sessions("coder", "proj")) == {"shared"}
    assert await _nearest(index, [1.0, 0.0, 0.0], _candidates("shared")) == [("shared", "alpha")]
    assert await _nearest(index, [1.0, 0.0, 0.0], _candidates("shared", project="proj")) == [
        ("shared", "beta")
    ]
    index.close()


# ---------------------------------------------------------------------------
# Literal Passage search, through Hybrid's keyword arm
# ---------------------------------------------------------------------------


@pytest.fixture
def recall(hybrid_backend: HybridBackendFactory) -> HybridRecallBackend:
    """Hybrid without an embedding model: only its literal Passage arm ranks."""
    return hybrid_backend()


@pytest.mark.parametrize("indexed", [False, True])
async def test_search_does_not_adopt_a_hidden_replacement_generation(
    sessions: ChatSessionManager,
    recall: HybridRecallBackend,
    monkeypatch: pytest.MonkeyPatch,
    indexed: bool,
) -> None:
    source = sessions.create("coder", session_id="reused")
    source.append(ChatMessage.user("public needle"))
    if indexed:
        await recall.search_page(request("needle"))
        source.append(ChatMessage.user("public needle tail"))
    prior_stamps = await recall.index.list_indexed_sessions("coder")
    refresh = recall.index.refresh

    async def replace_after_selection(
        sessions: ChatSessionManager, agent_id: str, project_id: str | None, scope: RecallScope
    ) -> None:
        await sessions.run_async(sessions.delete, source.address)
        replacement = sessions.create(
            "coder", session_id="reused", run_kind=RunKind.MEMORY_REFLECTION
        )
        replacement.append(ChatMessage.user("hidden needle"))
        await refresh(sessions, agent_id, project_id, scope)

    monkeypatch.setattr(recall.index, "refresh", replace_after_selection)
    page = await recall.search_page(request("needle"))

    assert page.hits == ()
    assert await recall.index.list_indexed_sessions("coder") == prior_stamps
    assert sessions.list_history_revisions("coder")[0].recall_visibility == "hidden"


async def test_a_search_selection_cannot_prune_a_newly_indexed_live_session(
    sessions: ChatSessionManager, recall: HybridRecallBackend
) -> None:
    await recall.index.refresh(sessions, "coder", None, RecallScope(frozenset(), {}, "", {}))
    stale = await sessions.run_async(recall._read_scope, request("needle"))
    recent = sessions.create("coder", session_id="recent")
    recent.append(ChatMessage.user("recent needle"))
    current = await sessions.run_async(recall._read_scope, request("needle"))
    await recall.index.refresh(sessions, "coder", None, current)

    await recall.index.refresh(sessions, "coder", None, stale)

    assert await recall.index.list_indexed_sessions("coder") == current.candidates


async def test_literal_search_returns_multiple_source_faithful_passages(
    sessions: ChatSessionManager, recall: HybridRecallBackend
) -> None:
    original = "needle  spacing\n" * 250
    sessions.create("coder", session_id="passages").append(
        ChatMessage.user(original, timestamp=timestamp(1))
    )

    page = await recall.search_page(request("needle", limit=20))

    assert page.result_type == "passage"
    assert len(page.hits) > 1
    assert all(hit.session_id == "passages" for hit in page.hits)
    assert all(hit.sources == ("literal",) for hit in page.hits)
    assert page.hits[0].text in original


@pytest.mark.parametrize(
    ("query", "match_mode", "expected"),
    [
        ("alpha beta", "phrase", {"phrase"}),
        ("beta alpha", "phrase", set()),
        ("missing gamma", "any_term", {"term"}),
        ("alpha\u2003beta", "all_terms", {"phrase"}),
        ("\u2003alpha\u00a0beta\t", "phrase", {"phrase"}),
        ("first word second", "phrase", {"lines"}),
        ("ab cd", "phrase", {"short-lines"}),
        ("STRASSE\u2003lang", "all_terms", {"unicode"}),
        ("AI migration", "all_terms", {"short"}),
        ("AI migration", "any_term", {"short", "substring", "unicode"}),
        ('"hello"', "all_terms", {"quoted"}),
        ("ai", "all_terms", {"short", "unicode"}),
        ("#", "all_terms", {"term"}),
        ("migration #", "any_term", {"term", "short", "substring"}),
        ("abc\0def", "all_terms", {"nul"}),
        ("abc\0def gamma AI", "any_term", {"nul", "term", "short", "unicode"}),
        ("DB", "all_terms", {"emoji", "combining"}),
        ("🤖D", "all_terms", {"punctuated"}),
        ("🤖DB", "all_terms", {"emoji"}),
    ],
    ids=[
        "phrase",
        "phrase-order",
        "any-term",
        "all-terms-whitespace",
        "phrase-whitespace",
        "phrase-through-line-break",
        "short-phrase-through-line-break",
        "unicode-terms",
        "mixed-all",
        "mixed-any",
        "quoted-term",
        "short-token",
        "symbol",
        "symbol-or-substring",
        "embedded-nul",
        "embedded-nul-and-both-indexes",
        "unicode-boundaries",
        "punctuated-short-token",
        "symbol-in-trigram",
    ],
)
async def test_literal_search_honours_the_match_mode(
    sessions: ChatSessionManager,
    recall: HybridRecallBackend,
    query: str,
    match_mode: str,
    expected: set[str],
) -> None:
    for session_id, text in (
        ("phrase", "alpha beta"),
        ("lines", "first word\n\tsecond"),
        ("short-lines", "zab\ncdx"),
        ("term", "gamma#"),
        ("unicode", "AI: Die Straße ist lang"),
        ("quoted", 'Say "hello" now'),
        ("short", "AI migrations first"),
        ("substring", "said premigrations"),
        ("nul", "abc\0def text"),
        ("emoji", "Plan🤖DB🧠"),
        ("combining", "e\u0301DB"),
        ("punctuated", "🤖D"),
    ):
        sessions.create("coder", session_id=session_id).append(
            ChatMessage.user(text, timestamp=timestamp(1))
        )

    page = await recall.search_page(request(query, match_mode=match_mode))

    assert {hit.session_id for hit in page.hits} == expected


async def test_literal_short_tokens_keep_message_boundaries_in_overlapping_passages(
    sessions: ChatSessionManager, recall: HybridRecallBackend
) -> None:
    # The first window ends with the start of "Air", the next starts
    # with the end of "Dubai". Neither fragment is a standalone AI.
    step = PASSAGE_TARGET_CHARS - PASSAGE_OVERLAP_CHARS
    split = (" " * (step - 3) + "Dubai").ljust(PASSAGE_TARGET_CHARS - 2) + "Air"
    session = sessions.create("coder")
    target = ChatMessage.user(split + " a longer sentence about AI", timestamp=timestamp(1))
    session.append_many([target, ChatMessage.user(split, timestamp=timestamp(2))])

    page = await recall.search_page(request("AI", limit=1))

    (hit,) = page.hits
    assert hit.message_id == target.id
    assert hit.source_start == step
    assert (hit.match_start, hit.match_end) == (len(hit.text) - 2, len(hit.text))
    assert not page.has_more


@pytest.mark.parametrize(
    "repair",
    [
        "upgrade",
        "missing-trigger",
        "missing-table",
        "missing-revision",
        "rank_insert",
        "rank_delete",
    ],
)
async def test_literal_index_repair_keeps_existing_vectors(tmp_path: Path, repair: str) -> None:
    index = PassageIndex(tmp_path)
    await index.use_space(HEADER)
    if repair == "missing-trigger":
        await index.write(lambda connection: connection.execute("DROP TRIGGER passages_fts_insert"))
    text = "Straße🤖AI"
    await _apply(index, _change("one", [_passage(text)]))
    await index.store_vectors(HEADER, {text_hash(text): VECTORS["alpha"]})
    query = request("STRASSE AI")
    literal = passage_index_module.literal_query(query)
    assert literal is not None
    _, before, _ = await index.literal_search(query, _candidates("one"), literal, 5)
    path = index.path
    index.close()
    with closing(connect_store(path)) as connection, connection:
        if repair == "missing-table":
            connection.execute("DROP TABLE passages_fts_tokens")
        elif repair == "missing-revision":
            connection.execute("DELETE FROM passage_rank_revision")
        elif repair in {"rank_insert", "rank_delete"}:
            connection.execute(f"DROP TRIGGER passages_{repair}")
        elif repair == "upgrade":
            connection.execute("DROP VIEW passages_fts_source")
            connection.execute("DROP VIEW passages_fts_token_source")
            connection.execute("DROP TRIGGER passages_fts_insert")
            connection.execute("DROP TRIGGER passages_fts_delete")
            connection.execute("DROP INDEX passages_needing_fts_text")
            connection.execute("DROP INDEX passages_needing_fts_tokens")
            connection.execute("ALTER TABLE passages DROP COLUMN fts_token_text")
            connection.execute("ALTER TABLE passages DROP COLUMN fts_text")
            connection.execute("ALTER TABLE passages DROP COLUMN starts_inside_word")
            connection.execute("ALTER TABLE passages DROP COLUMN ends_inside_word")
    reopened = PassageIndex(tmp_path)
    try:
        rows, after, _ = await reopened.literal_search(query, _candidates("one"), literal, 5)
        assert after not in {before, "initial"}
        assert [(item.text, session) for item, session, _ in rows] == [(text, "one")]
        assert await _nearest(reopened, VECTORS["alpha"], _candidates("one")) == [("one", text)]
        assert await reopened.pending_texts(limit=1) == []
        # Both triggers must advance the corpus revision again on future writes.
        await _apply(reopened, _change("other", [_passage("beta")]))
        _, inserted, _ = await reopened.literal_search(query, _candidates("one"), literal, 5)
        await _apply(reopened, pruned=["other"])
        _, deleted, _ = await reopened.literal_search(query, _candidates("one"), literal, 5)
        assert len({after, inserted, deleted}) == 3
    finally:
        reopened.close()


async def test_literal_time_filters_include_the_bounds_as_instants(
    sessions: ChatSessionManager, recall: HybridRecallBackend
) -> None:
    sessions.create("coder", session_id="bounds").append(
        ChatMessage.user("bounded needle", timestamp=timestamp(1))
    )
    instant = timestamp(1)
    # Another offset names the same instant; the bound compares as canonical text.
    local = instant.astimezone(timezone(timedelta(hours=2)))
    microsecond = timedelta(microseconds=1)

    exact = await recall.search_page(request("needle", since=local, until=local))
    after = await recall.search_page(request("needle", since=instant + microsecond))
    before = await recall.search_page(request("needle", until=instant - microsecond))

    assert [hit.session_id for hit in exact.hits] == ["bounds"]
    assert after.hits == ()
    assert before.hits == ()


async def test_short_literal_terms_use_the_token_index_without_loading_histories(
    sessions: ChatSessionManager, recall: HybridRecallBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(6):
        sessions.create("coder", session_id=f"noise-{number}").append(
            ChatMessage.user("c c c", timestamp=timestamp(1))
        )
    for number in range(3):
        sessions.create("coder", session_id=f"csharp-{number}").append(
            ChatMessage.user(
                f"We compared C# generics with Java, part {number}", timestamp=timestamp(2)
            )
        )
    await recall.search_page(request("generics"))

    def reject_load(*_args: object) -> None:
        raise AssertionError("an indexed short-term search must not load Session histories")

    for method in ("load", "load_active", "load_since"):
        monkeypatch.setattr(ChatSession, method, reject_load)
    # The better-ranked ``c c c`` Passages fail the literal check, so pages stay full.
    first = await recall.search_page(request("C#", limit=2))
    second = await recall.search_page(request("C#", limit=2, offset=2))

    assert (len(first.hits), first.has_more) == (2, True)
    assert (len(second.hits), second.has_more) == (1, False)
    assert {hit.session_id for hit in first.hits + second.hits} == {
        f"csharp-{number}" for number in range(3)
    }


def _stored_passages(path: Path) -> dict[str, int]:
    with closing(connect_store(path)) as connection:
        for table in ("passages_fts", "passages_fts_tokens"):
            # rank=1 compares every indexed row with its external content.
            connection.execute(f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)")
        return {
            str(passage_id): int(passage_ref)
            for passage_ref, passage_id in connection.execute(
                "SELECT passage_ref, passage_id FROM passages"
            )
        }


@pytest.mark.parametrize("concurrent_append", [False, True])
async def test_search_refresh_rewrites_only_changed_passages(
    sessions: ChatSessionManager,
    recall: HybridRecallBackend,
    monkeypatch: pytest.MonkeyPatch,
    concurrent_append: bool,
) -> None:
    session = sessions.create("coder", session_id="growing")
    session.append_many(
        [
            ChatMessage.user(f"needle part {number} " + "x" * 1000, timestamp=timestamp(number + 1))
            for number in range(4)
        ]
    )
    await recall.search_page(request("needle"))
    before = _stored_passages(recall.index.path)
    await recall.index.use_space(HEADER)
    await recall.index.store_vectors(
        HEADER,
        {digest: [1.0, 0.0, 0.0] for digest, _text in await recall.index.pending_texts(limit=20)},
    )
    projected: list[str] = []
    original = catalog_module.build_session_passages

    def build(messages):
        projected.extend(message.content for message in messages)
        return original(messages)

    monkeypatch.setattr(catalog_module, "build_session_passages", build)
    tail = "needle tail " + "y" * 1000
    session.append(ChatMessage.user(tail, timestamp=timestamp(9)))
    raced_tail = "needle concurrent tail"
    if concurrent_append:
        refresh = recall.index.refresh

        async def append_after_selection(
            sessions: ChatSessionManager, agent_id: str, project_id: str | None, scope: RecallScope
        ) -> None:
            session.append(ChatMessage.user(raced_tail, timestamp=timestamp(10)))
            await refresh(sessions, agent_id, project_id, scope)

        monkeypatch.setattr(recall.index, "refresh", append_after_selection)
        assert (await recall.search_page(request("tail"))).hits == ()
        assert _stored_passages(recall.index.path) == before
        assert await recall.index.pending_texts(limit=20) == []
        monkeypatch.setattr(recall.index, "refresh", refresh)
    page = await recall.search_page(request("tail"))
    after = _stored_passages(recall.index.path)

    expected_tails = [tail, raced_tail] if concurrent_append else [tail]
    assert projected == expected_tails
    assert {text for _digest, text in await recall.index.pending_texts(limit=20)} == set(
        expected_tails
    )
    kept = before.keys() & after.keys()
    assert kept
    assert all(before[passage_id] == after[passage_id] for passage_id in kept)
    assert after.keys() - before.keys()
    assert page.hits and {hit.session_id for hit in page.hits} == {"growing"}
    with closing(sqlite3.connect(recall.index.path)) as connection:
        stamp = connection.execute(
            "SELECT generation_id, history_revision FROM indexed_sessions"
        ).fetchall()
    version = sessions.list_history_versions([session.address])[session.address]
    assert stamp == [(version[0], version[1])]


@pytest.mark.parametrize("old_ownership_policy", [False, True])
async def test_literal_search_reports_shared_fork_history_once(
    sessions: ChatSessionManager, recall: HybridRecallBackend, old_ownership_policy: bool
) -> None:
    source = sessions.create("coder", session_id="source")
    for day in range(1, 4):
        source.append(ChatMessage.user(f"needle story {day} " * 120, timestamp=timestamp(day)))
    source.append(ChatMessage.user("shared needle tail", timestamp=timestamp(3)))
    older = await sessions.fork(source.address)
    newer = await sessions.fork(source.address)
    # Every branch grows after the shared prefix, including a short tail that
    # formerly crossed the fork point and duplicated shared retrieval text.
    source.append(ChatMessage.user("origin continuation", timestamp=timestamp(4)))
    older.append(ChatMessage.user("older continuation", timestamp=timestamp(5)))
    newer.append(ChatMessage.user("newer continuation", timestamp=timestamp(6)))

    complete = await recall.search_page(request("needle", limit=20))
    without_origin = await recall.search_page(
        request("needle", limit=20, excluded_session_ids=("source",))
    )

    assert complete.hits
    assert sum(hit.text == "shared needle tail" for hit in complete.hits) == 1
    assert {hit.session_id for hit in complete.hits} == {"source"}
    assert {hit.session_id for hit in without_origin.hits} == {newer.id}
    assert [hit.passage_id for hit in without_origin.hits] == [
        hit.passage_id for hit in complete.hits
    ]

    # Deleting the origin copies its history into both forks and bumps their
    # history revision: the forks are reindexed and report it once.
    await asyncio.to_thread(sessions.delete, source.address)
    after_delete = await recall.search_page(request("needle", limit=20))

    assert {hit.session_id for hit in after_delete.hits} == {newer.id}
    assert sorted(str(hit.passage_id) for hit in after_delete.hits) == sorted(
        str(hit.passage_id) for hit in complete.hits
    )
    with closing(sqlite3.connect(recall.index.path)) as connection:
        stamps = {
            str(row[0]): (str(row[1]), int(row[2]))
            for row in connection.execute(
                "SELECT session_id, generation_id, history_revision FROM indexed_sessions"
            )
        }
    revisions = await asyncio.to_thread(sessions.list_history_revisions, "coder")
    assert stamps == {
        revision.address.session_id: (revision.generation_id, revision.history_revision)
        for revision in revisions
    }
    assert set(stamps) == {older.id, newer.id}

    # A new fork inherits the materialized copy; that copy's storing Session
    # still wins attribution even though it precedes its audit fork point.
    await sessions.fork(newer.address)
    await recall.index.use_space(HEADER)
    waiting = await recall.index.pending_texts(limit=100)
    await recall.index.store_vectors(HEADER, {key: [1.0, 0.0, 0.0] for key, _text in waiting})
    before_reconcile = _refs(recall.index.path)
    if old_ownership_policy:
        # Older catalogs lack source metadata in their keys and use the audit
        # fork point for ownership. Refresh both without re-embedding text.
        with closing(connect_store(recall.index.path)) as connection:
            connection.execute("UPDATE passage_views SET owned = 0")
            connection.execute(
                "UPDATE passages SET start_offset = NULL, source_length = NULL, "
                "message_index = NULL, passage_key = 'legacy-' || passage_ref"
            )
            connection.execute("DELETE FROM catalog_history")
            connection.execute(
                "INSERT INTO catalog_history (history_id) VALUES (?)", (sessions.history_id,)
            )
            connection.commit()
    after_fork = await recall.search_page(request("needle", limit=20))
    assert {hit.session_id for hit in after_fork.hits} == {newer.id}
    if not old_ownership_policy:
        assert _refs(recall.index.path) == before_reconcile
    assert await recall.index.pending_texts(limit=100) == []
    assert all(hit.source_length is not None for hit in after_fork.hits)
    assert all(hit.source_start >= 0 for hit in after_fork.hits)


async def test_literal_search_attributes_own_fork_content_to_the_fork(
    sessions: ChatSessionManager, recall: HybridRecallBackend
) -> None:
    source = sessions.create("coder", session_id="source")
    source.append(ChatMessage.user("shared needle " * 150, timestamp=timestamp(1)))
    fork = await sessions.fork(source.address)
    await asyncio.to_thread(
        fork.append, ChatMessage.user("fork needle only " * 150, timestamp=timestamp(2))
    )

    page = await recall.search_page(request("needle", limit=20))

    by_session = {hit.session_id for hit in page.hits}
    assert by_session == {"source", fork.id}
    assert len({hit.passage_id for hit in page.hits}) == len(page.hits)
    assert all("fork needle only" in hit.text for hit in page.hits if hit.session_id == fork.id)
    assert all(
        "fork needle only" not in hit.text for hit in page.hits if hit.session_id == "source"
    )


@pytest.mark.parametrize("persistent", [False, True], ids=["once", "persistent"])
async def test_index_damaged_during_a_search_is_rebuilt_once(
    sessions: ChatSessionManager,
    recall: HybridRecallBackend,
    monkeypatch: pytest.MonkeyPatch,
    persistent: bool,
) -> None:
    sessions.create("coder", session_id="damaged").append(
        ChatMessage.user("needle", timestamp=timestamp(1))
    )
    await recall.search_page(request("needle"))
    old_identity = _identity(recall.index.path)
    refresh = PassageCatalog.refresh
    attempts = 0

    async def damaged(self: PassageCatalog, *args: Any) -> None:
        nonlocal attempts
        attempts += 1
        if persistent or attempts == 1:
            await self.read(lambda connection: None)
            raise sqlite3.DatabaseError("database disk image is malformed")
        await refresh(self, *args)

    monkeypatch.setattr(PassageCatalog, "refresh", damaged)

    if persistent:
        with pytest.raises(RecallSearchError, match="unavailable"):
            await recall.search_page(request("needle"))
        assert attempts == 2
        rebuilt_identity = _identity(recall.index.path)
        assert rebuilt_identity["database_id"] != old_identity["database_id"]
        with pytest.raises(RecallSearchError, match="unavailable"):
            await recall.search_page(request("needle"))
        assert attempts == 3
        assert _identity(recall.index.path) == rebuilt_identity
    else:
        page = await recall.search_page(request("needle"))
        assert [hit.session_id for hit in page.hits] == ["damaged"]
        assert _identity(recall.index.path)["database_id"] != old_identity["database_id"]
        assert attempts == 2


async def test_busy_index_fails_the_search_without_discarding_it(
    sessions: ChatSessionManager, recall: HybridRecallBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Neither the SQLite busy timeout nor the write patience is waited out in full.
    monkeypatch.setattr("core.database._runtime.BUSY_TIMEOUT_MS", 0)
    monkeypatch.setattr("core.recall._passage_catalog.WRITE_PATIENCE_S", 0.05)
    session = sessions.create("coder", session_id="busy")
    session.append(ChatMessage.user("needle one", timestamp=timestamp(1)))
    await recall.search_page(request("needle"))
    identity = _identity(recall.index.path)
    await asyncio.to_thread(session.append, ChatMessage.user("needle two", timestamp=timestamp(2)))

    with closing(sqlite3.connect(recall.index.path, isolation_level=None)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(RecallSearchError):
            await recall.search_page(request("needle"))
        blocker.execute("ROLLBACK")

    assert _identity(recall.index.path)["database_id"] == identity["database_id"]
    page = await recall.search_page(request("needle"))
    assert {hit.text for hit in page.hits} == {"needle one", "needle two"}
