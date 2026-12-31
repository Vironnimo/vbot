"""The semantic indexer: background document embedding, failure isolation and status."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, override

import pytest

from core.chat import ChatMessage
from core.database import DatabaseCorruptError, DatabaseUnavailableError
from core.model_tasks import (
    EmbeddingConfigurationError,
    EmbeddingExecutionError,
    EmbeddingInputTooLongError,
    EmbeddingResult,
    EmbeddingUsage,
)
from core.models.pricing import TokenPricing, TokenRates
from core.providers.errors import ProviderAuthError, ProviderContextOverflowError
from core.recall import IndexStatus, PassageIndex, SemanticIndexer
from core.recall.passage_index import VectorHeader
from core.recall.semantic_indexer import _index_scopes
from core.runs import RunKind
from core.sessions import (
    ChatSession,
    ChatSessionManager,
    SessionAddress,
    SessionReadCursor,
)
from core.usage import MAX_REQUEST_TOKENS
from core.utils.errors import ProviderError
from core.utils.timestamps import format_canonical_timestamp
from tests.core.recall.recall_test_support import (
    StubEmbeddings,
    connect_store,
    forbid_database_calls_on_loop,
    timestamp,
)
from tests.core.sessions.history_fixtures import admit_run

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 5, 10, 12, tzinfo=UTC)
PRICE_PER_MILLION = 2.0


def _at(seconds: float) -> str:
    return format_canonical_timestamp(NOW + timedelta(seconds=seconds))


class _Monotonic:
    """Monotonic time that only moves when a test advances it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Embeddings(StubEmbeddings):
    """Stub embeddings that report usage, reject chosen calls and track overlap.

    Each call lasts ``call_seconds`` on *monotonic* when one is given. Without
    *report* a call reports one token per character and no cost.
    """

    def __init__(
        self,
        reject: Callable[[list[str]], BaseException | None] | None = None,
        *,
        monotonic: _Monotonic | None = None,
        call_seconds: float = 0.0,
        report: Callable[[list[str]], EmbeddingUsage] | None = None,
    ) -> None:
        super().__init__()
        self.reject = reject
        self.monotonic = monotonic
        self.call_seconds = call_seconds
        self.report = report
        self.in_flight = 0
        self.max_in_flight = 0

    @override
    async def embed(self, texts: list[str], *, purpose: str | None = None) -> EmbeddingResult:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        if self.monotonic is not None:
            self.monotonic.now += self.call_seconds
        try:
            await asyncio.sleep(0)
            failure = self.reject(texts) if self.reject is not None else None
            if failure is not None:
                self.embed_calls.append(list(texts))
                self.embed_purposes.append(purpose)
                if isinstance(failure, EmbeddingExecutionError):
                    failure.request_route = self.document_batch_route()
                raise failure
            result = await super().embed(texts, purpose=purpose)
        finally:
            self.in_flight -= 1
        if self.report is not None:
            return dataclasses.replace(result, usage=self.report(texts))
        characters = sum(len(text) for text in texts)
        return dataclasses.replace(
            result,
            usage=EmbeddingUsage(
                requests=1, token_reports=1, input_tokens=characters, total_tokens=characters
            ),
        )


def _provider_failure(
    status: int, *, retryable: bool = False, retry_after: float | None = None, detail: str = ""
) -> EmbeddingExecutionError:
    cause = ProviderError(f"HTTP {status}", retryable=retryable)
    cause.status_code = status
    cause.retry_after = retry_after
    error = EmbeddingExecutionError(f"embedding request failed: HTTP {status} {detail}".rstrip())
    error.__cause__ = cause
    return error


def _overflow() -> EmbeddingExecutionError:
    return EmbeddingExecutionError(
        "HTTP 400: This model's maximum context length is 8192 tokens. (parameter=input_tokens)"
    )


def _pricing(reference: str) -> TokenPricing | None:
    if reference != "openrouter/stub-embed":
        return None
    return TokenPricing(source="test", rates=TokenRates(input=PRICE_PER_MILLION))


@pytest.fixture
def index(tmp_path: Path) -> Iterator[PassageIndex]:
    passage_index = PassageIndex(tmp_path)
    yield passage_index
    passage_index.close()


def _indexer(
    index: PassageIndex,
    sessions: ChatSessionManager,
    embeddings: Any,
    *,
    enabled: bool = True,
    configured: bool = True,
    **options: Any,
) -> SemanticIndexer:
    options.setdefault("monotonic", lambda: 1000.0)
    indexer = SemanticIndexer(
        index=index,
        sessions=sessions,
        embeddings=embeddings,
        binding_configured=lambda: configured,
        pricing=_pricing,
        clock=lambda: NOW,
        **options,
    )
    indexer.set_enabled(enabled)
    return indexer


def _conversation(sessions: ChatSessionManager, session_id: str, text: str, day: int) -> None:
    sessions.create("coder", session_id=session_id).append(
        ChatMessage.user(text, timestamp=timestamp(day))
    )


# ---------------------------------------------------------------------------
# Passes
# ---------------------------------------------------------------------------


async def test_canonical_read_failure_preserves_the_embedding_projection(
    index: PassageIndex,
    sessions: ChatSessionManager,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _conversation(sessions, "stored", "banana fruit", 1)
    embeddings = _Embeddings()
    logger = logging.getLogger("test.recall")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    indexer = _indexer(index, sessions, embeddings, batch_size=2, logger=logger)
    await indexer.run_pass()
    assert (await index.counts()).indexed == 1

    def fail():
        raise DatabaseCorruptError("Could not read the canonical Session database")

    with monkeypatch.context() as patch:
        patch.setattr(sessions, "list_all_history_revisions", fail)
        await indexer.run_pass()
        assert (await indexer.status()).state == "retrying"
        assert (await index.counts()).indexed == 1

    await indexer.run_pass()
    assert (await indexer.status()).state == "idle"
    assert embeddings.embed_calls == [["banana fruit"]]

    # Failure to decode one changed Session is local to it. Its old stamp
    # stays available for repair, while siblings and other Agents catch up.
    stored = sessions.get(SessionAddress(None, "coder", "stored"))
    # A search queued a Passage before this address was reused. The old
    # generation's waiting text cannot be sent on the new generation's behalf.
    stored.append(ChatMessage.user("withdrawn fruit", timestamp=timestamp(3)))
    scope = (await sessions.run_async(_index_scopes, sessions))[(None, "coder")]
    await index.refresh(sessions, "coder", None, scope)
    stored_version = (await index.list_indexed_sessions("coder"))["stored"]
    sessions.delete(stored.address)
    stored = sessions.create("coder", session_id="stored")
    stored.append(ChatMessage.user("banana fruit", timestamp=timestamp(1)))
    stored.append(ChatMessage.user("apple fruit", timestamp=timestamp(2)))
    reasoning = ChatMessage.assistant(
        model="fixture",
        content=None,
        reasoning="repeatable reasoning " * 400,
    )
    stored.append(reasoning)
    _conversation(sessions, "sibling", "healthy fruit", 2)
    sessions.create("writer", session_id="draft").append(ChatMessage.user("draft fruit"))
    with closing(sqlite3.connect(sessions._store.path)) as connection:
        key, frame = connection.execute(
            "SELECT e.entry_key, a.reasoning_zstd FROM entries AS e "
            "JOIN assistant_reasoning AS a ON a.entry_key = e.entry_key WHERE e.entry_id = ?",
            (reasoning.id,),
        ).fetchone()
        connection.execute(
            "UPDATE assistant_reasoning SET reasoning_zstd = ? WHERE entry_key = ?",
            (frame[:-1], key),
        )
        connection.commit()
    try:
        caplog.clear()
        await indexer.run_pass()
        # The deferred text remains in the global backlog but the visible queue
        # fits in one batch, so the start stays at DEBUG.
        assert [
            (r.levelno, r.getMessage().split("waiting_texts=")[1].split()[0])
            for r in caplog.records
            if r.name == logger.name and "waiting_texts=" in r.getMessage()
        ] == [(logging.DEBUG, "2")]
        assert (await index.counts()).indexed == 3
        assert (await index.counts()).waiting == 1
        assert "withdrawn fruit" not in embeddings.document_inputs
        assert (await index.list_indexed_sessions("coder"))["stored"] == stored_version
        assert set(await index.list_indexed_sessions("writer")) == {"draft"}
    finally:
        with closing(sqlite3.connect(sessions._store.path)) as connection:
            connection.execute(
                "UPDATE assistant_reasoning SET reasoning_zstd = ? WHERE entry_key = ?",
                (frame, key),
            )
            connection.commit()
    await indexer.run_pass()
    assert (await index.counts()).indexed == 4
    assert "withdrawn fruit" not in embeddings.document_inputs
    assert (await index.counts()).waiting == 0


@pytest.mark.parametrize(
    ("batch_size", "target_batch_size"),
    [
        pytest.param(2, None, id="indexer-batch"),
        # A local engine asks for smaller batches than the indexer's own.
        pytest.param(64, 2, id="target-batch"),
    ],
)
async def test_pass_embeds_waiting_texts_newest_first_one_call_at_a_time(
    index: PassageIndex,
    sessions: ChatSessionManager,
    batch_size: int,
    target_batch_size: int | None,
) -> None:
    for day in (1, 2, 3):
        _conversation(sessions, f"day-{day}", f"banana fruit {day}", day)
    monotonic = _Monotonic()
    embeddings = _Embeddings(monotonic=monotonic, call_seconds=5.0)
    embeddings.batch_size_hint = target_batch_size
    indexer = _indexer(index, sessions, embeddings, batch_size=batch_size, monotonic=monotonic)
    published: list[tuple[str, float | None, int | None]] = []
    indexer.add_listener(
        lambda status: published.append((status.state, status.rate, status.eta_seconds))
    )

    await indexer.run_pass()
    after = await indexer.status()

    assert embeddings.embed_calls == [["banana fruit 3", "banana fruit 2"], ["banana fruit 1"]]
    assert set(embeddings.embed_purposes) == {"document"}
    assert embeddings.max_in_flight == 1
    # While indexing, the rate is the texts per second this pass measured and
    # the time left is the waiting texts at that rate.
    assert published == [
        ("indexing", None, None),
        ("indexing", 2 / 5, 3),
        ("indexing", 3 / 10, 0),
        ("idle", None, None),
    ]
    assert after.spent_cost == pytest.approx(42 * PRICE_PER_MILLION / 1_000_000)
    assert dataclasses.replace(after, spent_cost=None) == IndexStatus(
        semantic_enabled=True,
        state="idle",
        provider="openrouter",
        model="stub-embed",
        indexed=3,
        waiting=0,
        skipped=0,
        last_error=None,
        # The next pass is the periodic sweep.
        next_attempt_at=_at(600),
        last_completed_at=_at(0),
        spent_requests=2,
        spent_input_tokens=42,
        spent_total_tokens=42,
        spent_cost=None,
        estimate_characters=0,
        estimate_tokens=0,
        estimate_cost=0.0,
    )


async def test_status_estimates_waiting_texts_and_keeps_spent_usage_per_space(
    index: PassageIndex, sessions: ChatSessionManager, tmp_path: Path
) -> None:
    _conversation(sessions, "one", "banana fruit 1", 1)
    embeddings = _Embeddings()
    indexer = _indexer(index, sessions, embeddings)
    await indexer.run_pass()
    _conversation(sessions, "two", "banana fruit 22", 2)
    # A pass that fails at the provider still brings the new Session into the catalog.
    embeddings.reject = lambda _texts: _provider_failure(503, retryable=True)
    await indexer.run_pass()
    embeddings.reject = None

    waiting = await indexer.status()

    # The space's requests reported one token per character.
    assert (waiting.waiting, waiting.estimate_characters, waiting.estimate_tokens) == (1, 15, 15)
    assert waiting.estimate_cost == pytest.approx(15 * PRICE_PER_MILLION / 1_000_000)
    # Spent usage is persisted with the index.
    reopened = PassageIndex(tmp_path)
    try:
        assert (await _indexer(reopened, sessions, embeddings).status()).spent_input_tokens == 14
    finally:
        reopened.close()

    # Another embedding model starts a new space even when nothing waits: every
    # text is embedded again and spent restarts.
    await indexer.run_pass()
    embedded = len(embeddings.embed_calls)
    embeddings.model_id = "other-embed"
    await indexer.run_pass()
    moved = await indexer.status()

    header = await index.read_header()
    assert header is not None and header.model_id == "other-embed"
    assert sorted(text for call in embeddings.embed_calls[embedded:] for text in call) == [
        "banana fruit 1",
        "banana fruit 22",
    ]
    assert (moved.model, moved.indexed, moved.waiting) == ("other-embed", 2, 0)
    assert moved.spent_input_tokens == 29
    assert moved.spent_cost is None


@pytest.mark.parametrize(
    (
        "input_tokens",
        "total_tokens",
        "reported_cost",
        "expected_input",
        "expected_total",
        "expected_cost",
    ),
    [
        # Older total-only report; after one good request the raw sum would pass the looser bound.
        (0, MAX_REQUEST_TOKENS + 1, None, None, None, None),
        # Invalid calibration input, but the independent total still prices this request.
        (MAX_REQUEST_TOKENS + 1, 9, None, None, 9, 9 * PRICE_PER_MILLION / 1_000_000),
        # Direct charges survive even at SQLite's integer limit.
        (2**63 - 1, 2**63 - 1, 0.125, None, None, 0.125),
    ],
)
async def test_historical_impossible_token_sums_preserve_independent_spend_and_vectors(
    tmp_path: Path,
    sessions: ChatSessionManager,
    input_tokens: int,
    total_tokens: int,
    reported_cost: float | None,
    expected_input: int | None,
    expected_total: int | None,
    expected_cost: float | None,
) -> None:
    _conversation(sessions, "one", "banana fruit", 1)
    embeddings = _Embeddings()
    original = PassageIndex(tmp_path)
    try:
        await _indexer(original, sessions, embeddings).run_pass()
    finally:
        original.close()
    with closing(connect_store(original.path)) as connection, connection:
        # An index written before aggregate validation, with one faulty remote report.
        connection.execute("ALTER TABLE indexer_state DROP COLUMN invalid_token_sums")
        measured = input_tokens or total_tokens
        connection.execute(
            "UPDATE indexer_state SET input_tokens=?, total_tokens=?, measured_tokens=?, "
            "priced_tokens=?, unpriced_tokens=?, cost_reports=?, cost=?, priced_cost=?",
            (
                input_tokens,
                total_tokens,
                measured,
                measured if reported_cost is not None else 0,
                measured if reported_cost is None else 0,
                int(reported_cost is not None),
                reported_cost or 0.0,
                reported_cost or 0.0,
            ),
        )
    index = PassageIndex(tmp_path)
    try:
        indexer = _indexer(index, sessions, embeddings)
        _conversation(sessions, "two", "new text", 2)
        embeddings.reject = lambda _texts: _provider_failure(503, retryable=True)
        await indexer.run_pass()
        status = await indexer.status()
        assert (status.indexed, status.waiting) == (1, 1)
        assert status.to_dict()["spent"] == {
            "requests": 1,
            "input_tokens": expected_input,
            "total_tokens": expected_total,
            "cost": expected_cost,
        }
        # The estimate for new work uses the ordinary 4 characters/token and catalog price.
        assert status.estimate_tokens == 2
        assert status.estimate_cost == pytest.approx(2 * PRICE_PER_MILLION / 1_000_000)
        embeddings.reject = None
        # A healthy independent total can grow past one report's cap after discovery.
        good_tokens = MAX_REQUEST_TOKENS if expected_total is not None else 8
        embeddings.report = lambda _: EmbeddingUsage(
            requests=1, token_reports=1, input_tokens=good_tokens, total_tokens=good_tokens
        )
        await indexer.run_pass()
        assert embeddings.embed_calls == [["banana fruit"], ["new text"], ["new text"]]
        after = await indexer.status()
        assert after.indexed == 2
        assert after.spent_input_tokens == (
            None if expected_input is None else expected_input + good_tokens
        )
        assert after.spent_total_tokens == (
            None if expected_total is None else expected_total + good_tokens
        )
        if expected_cost is None:
            assert after.spent_cost is None
    finally:
        index.close()


@pytest.mark.parametrize("bad_priced", [True, False], ids=["priced", "unpriced"])
async def test_bad_cost_bucket_invalidates_combined_token_rate(
    index: PassageIndex, sessions: ChatSessionManager, bad_priced: bool
) -> None:
    _conversation(sessions, "one", "banana", 1)
    embeddings = _Embeddings()
    indexer = _indexer(index, sessions, embeddings)
    await indexer.run_pass()
    # Two reports together satisfy the bound, but one cost bucket proves one bad.
    oversized = MAX_REQUEST_TOKENS + 1
    with closing(connect_store(index.path)) as connection, connection:
        connection.execute(
            "UPDATE indexer_state SET requests=2, token_reports=2, classified_requests=2, "
            "input_tokens=0, total_tokens=?, measured_tokens=?, measured_characters=8, "
            "priced_tokens=?, unpriced_tokens=?, cost_reports=1, cost=0.125, priced_cost=0.125",
            (
                oversized + 4,
                oversized + 4,
                oversized if bad_priced else 4,
                4 if bad_priced else oversized,
            ),
        )
    _conversation(sessions, "two", "new text", 2)
    embeddings.reject = lambda _texts: _provider_failure(503, retryable=True)
    await indexer.run_pass()
    status = await indexer.status()
    price = PRICE_PER_MILLION / 1_000_000 if bad_priced else 0.125 / 4
    assert status.spent_total_tokens is None
    assert (status.estimate_tokens, status.estimate_cost) == (2, 2 * price)
    assert status.spent_cost == (0.125 + 4 * price if bad_priced else None)

    # With an older unclassified request the two plausible raw sums need not
    # reveal whether the bad unpriced request reported inputs or totals.
    with closing(connect_store(index.path)) as connection, connection:
        connection.execute(
            "UPDATE indexer_state SET input_tokens=total_tokens, classified_requests=1, "
            "measured_tokens=?, priced_tokens=0, unpriced_tokens=?, "
            "cost_reports=0, cost=0, priced_cost=0",
            (oversized, oversized),
        )
    ambiguous = await indexer.status()
    assert ambiguous.spent_input_tokens is None
    assert ambiguous.spent_total_tokens is None
    assert ambiguous.spent_cost is None


async def test_status_takes_rates_from_what_the_provider_reported_and_estimates_the_rest(
    index: PassageIndex, sessions: ChatSessionManager
) -> None:
    reports = {
        # 10 characters, 5 tokens, priced at 0.00002 USD per token (the Model
        # DB says 0.000002).
        "apple pie!": EmbeddingUsage(
            requests=1, token_reports=1, input_tokens=5, total_tokens=5, cost_reports=1, cost=1e-4
        ),
        # 20 characters, 10 tokens, no cost.
        "banana split sundae!": EmbeddingUsage(
            requests=1, token_reports=1, input_tokens=10, total_tokens=10
        ),
        # 20 characters, nothing reported.
        "cherry crumble cake!": EmbeddingUsage(requests=1),
    }
    for day, text in enumerate(reports, start=1):
        _conversation(sessions, f"day-{day}", text, day)
    embeddings = _Embeddings(report=lambda texts: reports[texts[0]])
    indexer = _indexer(index, sessions, embeddings, batch_size=1)
    await indexer.run_pass()
    _conversation(sessions, "waiting", "damson jam toast!!!!", 4)
    embeddings.reject = lambda _texts: _provider_failure(503, retryable=True)
    await indexer.run_pass()

    status = await indexer.status()

    # 30 measured characters took 15 tokens. The requests without a cost add
    # 10 reported and 10 estimated tokens at the reported price.
    assert status.spent_cost == pytest.approx(1e-4 + 20 * 2e-5)
    assert (status.estimate_characters, status.estimate_tokens) == (20, 10)
    assert status.estimate_cost == pytest.approx(10 * 2e-5)

    # Usage spent before requests were classified is exact only when uniform.
    with closing(connect_store(index.path)) as connection, connection:
        connection.execute("UPDATE indexer_state SET classified_requests = 0")
    assert (await indexer.status()).spent_cost is None


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        pytest.param(
            lambda: EmbeddingConfigurationError("model not installed"),
            "local_model_missing",
            id="model-missing",
        ),
        pytest.param(
            lambda: EmbeddingExecutionError("engine crashed"),
            "local_engine_failed",
            id="engine-failed",
        ),
    ],
)
async def test_local_embedding_space_costs_nothing_and_names_local_failures(
    index: PassageIndex,
    sessions: ChatSessionManager,
    failure: Callable[[], BaseException],
    code: str,
) -> None:
    _conversation(sessions, "one", "banana fruit 1", 1)
    embeddings = _Embeddings(reject=lambda _texts: failure())
    embeddings.provider_id, embeddings.model_id, embeddings.local = "local", "granite", True
    indexer = _indexer(index, sessions, embeddings)
    await indexer.run_pass()

    status = await indexer.status()

    # No Model DB price exists for a local Model; it is free, not unknown. No
    # request reported tokens yet, so 14 characters estimate at four per token.
    assert (status.provider, status.waiting, status.estimate_tokens, status.estimate_cost) == (
        "local",
        1,
        4,
        0.0,
    )
    assert status.state == "error"
    assert status.last_error is not None and status.last_error.code == code


async def test_pass_indexes_recall_visible_sessions_rereads_changed_ones_and_evicts_scopes(
    index: PassageIndex,
    sessions: ChatSessionManager,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _conversation(sessions, "conversation", "banana fruit", 1)
    for session_id, kinds in (
        ("delegated", [RunKind.SUBAGENT]),
        ("reflection", [RunKind.USER, RunKind.SKILL_REFLECTION]),
    ):
        session = sessions.create("coder", session_id=session_id)
        session.append(ChatMessage.user(f"{session_id} fruit", timestamp=timestamp(2)))
        for kind in kinds:
            await admit_run(sessions, session.address, kind)
    writer = sessions.create("writer", session_id="draft")
    writer.append(ChatMessage.user("draft fruit", timestamp=timestamp(3)))
    logger = logging.getLogger("test.recall")
    caplog.set_level(logging.INFO, logger=logger.name)
    indexer = _indexer(index, sessions, _Embeddings(), batch_size=2, logger=logger)

    await indexer.run_pass()

    assert any("waiting_texts=3" in message for message in caplog.messages)
    assert await index.indexed_scopes() == {(None, "coder"), (None, "writer")}
    assert set(await index.list_indexed_sessions("coder")) == {"conversation", "delegated"}

    # A pass over unchanged Sessions reads the Session store once, whatever the
    # number of scopes, and writes nothing; later passes reread the history of
    # only the Sessions that changed.
    reread: list[str] = []
    load_since = ChatSession.load_since

    def recording(session: ChatSession, cursor: SessionReadCursor | None = None) -> Any:
        reread.append(session.address.session_id)
        return load_since(session, cursor)

    monkeypatch.setattr(ChatSession, "load_since", recording)
    database_calls = forbid_database_calls_on_loop(monkeypatch)
    caplog.clear()
    await indexer.run_pass()
    assert reread == []
    assert database_calls.count("sessions.read") == 1
    assert not [call for call in database_calls if call.endswith(".write")]
    await sessions.run_async(
        writer.append, ChatMessage.user("draft fruit grown", timestamp=timestamp(4))
    )
    await indexer.run_pass()
    assert reread == ["draft"]
    (outcome,) = [record.getMessage() for record in caplog.records if record.name == logger.name]
    assert "requests=1" in outcome and "model=stub-embed" in outcome

    await sessions.run_async(
        sessions.delete, SessionAddress(project_id=None, agent_id="writer", session_id="draft")
    )
    await indexer.run_pass()

    assert reread == ["draft"]
    assert await index.indexed_scopes() == {(None, "coder")}
    assert (await indexer.status()).indexed == 2


@pytest.mark.parametrize("withdrawn", [False, True])
async def test_pass_checks_scopes_indexed_while_it_reads_catalog_stamps(
    index: PassageIndex,
    sessions: ChatSessionManager,
    monkeypatch: pytest.MonkeyPatch,
    withdrawn: bool,
) -> None:
    embeddings = _Embeddings()
    indexer = _indexer(index, sessions, embeddings)
    read_stamps = index._stamps

    async def concurrent_search(*args: Any) -> Any:
        monkeypatch.setattr(index, "_stamps", read_stamps)
        if withdrawn:
            before = await read_stamps(*args)
        recent = sessions.create("writer", session_id="recent")
        recent.append(ChatMessage.user("recent document"))
        scope = (await sessions.run_async(_index_scopes, sessions))[(None, "writer")]
        await index.refresh(sessions, "writer", None, scope)
        if withdrawn:
            # The search inserted a stamp the pass never saw. Its Session is
            # gone before the pass selects which documents it may embed.
            sessions.delete(recent.address)
            return before
        return await read_stamps(*args)

    monkeypatch.setattr(index, "_stamps", concurrent_search)

    await indexer.run_pass()

    if withdrawn:
        assert not embeddings.document_inputs
        assert (await indexer.status()).last_completed_at is None
        await indexer.run_pass()
        assert not embeddings.document_inputs
        assert await index.indexed_scopes() == set()
        return
    assert await index.indexed_scopes() == {(None, "writer")}
    assert (await indexer.status()).indexed == 1


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rejection", "local"),
    [
        pytest.param(_overflow, False, id="provider-context-overflow"),
        pytest.param(
            lambda: EmbeddingInputTooLongError(
                "Text 0 has 3000 tokens; the local embedding model accepts at most 2048 tokens "
                "per text."
            ),
            True,
            id="local-input-too-long",
        ),
    ],
)
async def test_rejected_text_is_isolated_by_bisection_and_skipped_until_rebuild(
    index: PassageIndex,
    sessions: ChatSessionManager,
    rejection: Callable[[], EmbeddingExecutionError],
    local: bool,
) -> None:
    for day, text in enumerate(("fruit a", "poison text", "fruit c", "fruit d"), start=1):
        _conversation(sessions, f"day-{day}", text, day)
    embeddings = _Embeddings(
        reject=lambda texts: rejection() if any("poison" in text for text in texts) else None
    )
    embeddings.local = local
    indexer = _indexer(index, sessions, embeddings, batch_size=4)

    await indexer.run_pass()
    await indexer.run_pass()
    status = await indexer.status()

    # Accepted halves are stored; the one text the provider rejects is skipped
    # and never sent again in this embedding space.
    assert embeddings.embed_calls == [
        ["fruit d", "fruit c", "poison text", "fruit a"],
        ["fruit d", "fruit c"],
        ["poison text", "fruit a"],
        ["poison text"],
        ["fruit a"],
    ]
    assert (status.state, status.indexed, status.waiting, status.skipped) == ("idle", 3, 0, 1)
    assert status.last_error is None

    await indexer.rebuild()
    rebuilt = await indexer.status()

    assert (rebuilt.indexed, rebuilt.waiting, rebuilt.skipped) == (0, 4, 0)
    assert rebuilt.next_attempt_at == _at(0)
    calls = len(embeddings.embed_calls)
    await indexer.run_pass()
    assert len(embeddings.embed_calls[calls]) == 4
    assert ["poison text"] in embeddings.embed_calls[calls:]


async def test_accepted_halves_set_size_for_later_batches_and_passes(
    index: PassageIndex, sessions: ChatSessionManager
) -> None:
    for day in range(1, 13):
        _conversation(sessions, f"day-{day}", f"fruit {day}", day)
    embeddings = _Embeddings(
        reject=lambda texts: _provider_failure(413) if len(texts) > 2 else None
    )
    indexer = _indexer(index, sessions, embeddings, batch_size=8)
    await indexer.run_pass()
    assert [len(call) for call in embeddings.embed_calls] == [8, 4, 2, 2, 4, 2, 2, 2, 2]
    for day in range(13, 17):
        _conversation(sessions, f"day-{day}", f"fruit {day}", day)
    embeddings.embed_calls.clear()
    await indexer.run_pass()
    assert [len(call) for call in embeddings.embed_calls] == [2, 2]
    embeddings.endpoint = "https://new.invalid"
    embeddings.reject = None
    for day in range(17, 21):
        _conversation(sessions, f"day-{day}", f"fruit {day}", day)
    await indexer.run_pass()
    assert len(embeddings.embed_calls[-1]) == 4


async def test_a_skip_before_the_first_pin_survives_only_its_binding(
    tmp_path: Path, index: PassageIndex, sessions: ChatSessionManager
) -> None:
    _conversation(sessions, "one", "fruit", 1)
    original = _Embeddings(reject=lambda _texts: _provider_failure(400))
    await _indexer(index, sessions, original).run_pass()
    assert (await index.counts()).skipped == 1
    assert await index.read_header() is None

    with closing(PassageIndex(tmp_path)) as reopened:
        same_binding = _Embeddings()
        await _indexer(reopened, sessions, same_binding).run_pass()
        assert same_binding.embed_calls == []

        replacement = _Embeddings()
        replacement.space_fingerprint = "replacement"
        await _indexer(reopened, sessions, replacement).run_pass()
        assert replacement.embed_calls == [["fruit"]]
        counts = await reopened.counts()
        assert (counts.indexed, counts.waiting, counts.skipped) == (1, 0, 0)


@pytest.mark.parametrize(
    "rejection", ["unknown-field", "remote-length-check", "local-length-check"]
)
async def test_batch_whose_every_text_fails_alone(
    index: PassageIndex, sessions: ChatSessionManager, rejection: str
) -> None:
    for day, text in enumerate(("short", "longer one", "longer two"), start=1):
        _conversation(sessions, f"day-{day}", text, day)

    def reject(texts: list[str]) -> BaseException | None:
        if rejection == "unknown-field":
            return _provider_failure(
                400, detail="unknown request option context_length_exceeded (field: input_tokens)"
            )
        if all(len(text) <= 5 for text in texts):
            return None
        if rejection == "local-length-check":
            return EmbeddingInputTooLongError("too long")
        error = EmbeddingExecutionError("overflow")
        error.__cause__ = ProviderContextOverflowError("overflow")
        return error

    embeddings = _Embeddings(reject=reject)
    embeddings.local = rejection == "local-length-check"
    indexer = _indexer(index, sessions, embeddings, batch_size=2)

    await indexer.run_pass()
    status = await indexer.status()

    if rejection != "unknown-field":
        assert (status.state, status.waiting, status.skipped, status.indexed) == ("idle", 0, 2, 1)
        assert ["short"] in embeddings.embed_calls
    else:
        assert len(embeddings.embed_calls) == 3
        assert (status.state, status.waiting, status.skipped) == ("error", 3, 0)
        assert status.last_error is not None
        assert status.last_error.code == "provider_rejected"
        assert status.next_attempt_at == _at(30)


@pytest.mark.parametrize("failure", ["one-zero", "all-zero", "unsupported-dimension"])
async def test_unusable_document_vectors_leave_valid_passages_searchable(
    index: PassageIndex, sessions: ChatSessionManager, failure: str
) -> None:
    class InvalidEmbeddings(_Embeddings):
        @override
        def vector_for(self, text: str) -> list[float]:
            if failure == "all-zero" or (failure == "one-zero" and text == "empty"):
                return [0.0] * self.dimension
            return super().vector_for(text)

    _conversation(sessions, "one", "fruit", 1)
    _conversation(sessions, "two", "empty", 2)
    embeddings = InvalidEmbeddings()
    if failure == "unsupported-dimension":
        embeddings.dimension = 8193
    indexer = _indexer(index, sessions, embeddings)
    await indexer.run_pass()
    status = await indexer.status()
    if failure != "one-zero":
        assert (status.state, status.waiting, status.skipped) == ("error", 2, 0)
        assert status.last_error is not None and status.last_error.code == "embedding_failed"
        assert len(embeddings.embed_calls) == 1
        indexer.waiting_found()
        assert (await indexer.status()).next_attempt_at == _at(30)
    else:
        assert (status.state, status.indexed, status.waiting, status.skipped) == ("idle", 1, 0, 1)


@pytest.mark.parametrize("change", ["binding", "rebuild", "repin"])
async def test_an_inflight_failure_cannot_change_a_new_pass(
    index: PassageIndex, sessions: ChatSessionManager, change: str
) -> None:
    _conversation(sessions, "one", "fruit a", 1)
    sent, release = asyncio.Event(), asyncio.Event()
    failure = (
        _provider_failure(503, retryable=True) if change == "binding" else _provider_failure(400)
    )
    attempts = 0

    class BlockedAttempt(_Embeddings):
        @override
        async def embed(self, texts: list[str], *, purpose: str | None = None) -> EmbeddingResult:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                sent.set()
                await release.wait()
            if attempts == 1 or (change == "repin" and attempts == 2):
                if isinstance(failure, EmbeddingExecutionError):
                    failure.request_route = self.document_batch_route()
                raise failure
            return await super().embed(texts, purpose=purpose)

    embeddings = BlockedAttempt()
    indexer = _indexer(index, sessions, embeddings)
    header = dataclasses.replace(VectorHeader.for_space(embeddings.resolve_space()), dimension=4)
    if change == "repin":
        await index.use_space(header)
    first = asyncio.create_task(indexer.run_pass())
    try:
        await asyncio.wait_for(sent.wait(), timeout=2)
        if change == "binding":
            embeddings.space_fingerprint = "replacement"
            indexer.settings_changed()
        elif change == "rebuild":
            await indexer.rebuild()
        else:
            await index.use_space(dataclasses.replace(header, dimension=5))
    finally:
        release.set()
        await first
    queued = await indexer.status()
    if change == "repin":
        assert attempts == 2
        assert (queued.state, queued.waiting, queued.skipped) == ("idle", 0, 1)
        return
    assert queued.next_attempt_at == _at(0)
    assert queued.last_error is None
    assert (queued.waiting, queued.skipped) == (1, 0)
    await indexer.run_pass()
    assert (await indexer.status()).indexed == 1


@pytest.mark.parametrize("during", ["binding-reset", "document-embedding"])
async def test_indexer_preserves_a_newer_query_pin(
    index: PassageIndex,
    sessions: ChatSessionManager,
    monkeypatch: pytest.MonkeyPatch,
    during: str,
) -> None:
    _conversation(sessions, "one", "fruit", 1)
    embeddings = _Embeddings()
    indexer = _indexer(index, sessions, embeddings)
    header = dataclasses.replace(VectorHeader.for_space(embeddings.resolve_space()), dimension=5)
    read_header = index.read_header
    embed = embeddings.embed
    pinned: VectorHeader | None = None

    async def pin_for_query() -> None:
        nonlocal pinned
        if pinned is None:
            embeddings.dimension = header.dimension
            await index.use_space(header)
            pinned = await read_header()

    async def pin_after_read() -> VectorHeader | None:
        previous = await read_header()
        await pin_for_query()
        return previous

    async def pin_during_request(
        texts: list[str], *, purpose: str | None = None
    ) -> EmbeddingResult:
        result = await embed(texts, purpose=purpose)
        await pin_for_query()
        return result

    if during == "binding-reset":
        await index.use_space(dataclasses.replace(header, space_fingerprint="obsolete"))
        monkeypatch.setattr(index, "read_header", pin_after_read)
    else:
        monkeypatch.setattr(embeddings, "embed", pin_during_request)

    await indexer.run_pass()
    current = await read_header()
    assert current == header and current is not None and pinned is not None
    assert current.generation == pinned.generation
    assert (await index.counts()).indexed == 1


async def test_rebuild_records_completion_for_an_empty_index(
    index: PassageIndex,
    sessions: ChatSessionManager,
    deny_access: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    indexer = _indexer(index, sessions, _Embeddings())
    await indexer.run_pass()
    assert (await indexer.status()).last_completed_at == _at(0)
    deny_access(index.path)
    with pytest.raises(DatabaseUnavailableError):
        await indexer.rebuild()
    with pytest.raises(DatabaseUnavailableError):
        await indexer.status()
    monkeypatch.undo()
    assert (await indexer.status()).last_completed_at == _at(0)
    await indexer.rebuild()
    assert (await indexer.status()).last_completed_at is None
    await indexer.run_pass()
    assert (await indexer.status()).last_completed_at == _at(0)


@pytest.mark.parametrize("prior_failures", [0, 1024])
async def test_transient_failures_back_off_and_honor_retry_after(
    index: PassageIndex, sessions: ChatSessionManager, prior_failures: int
) -> None:
    _conversation(sessions, "one", "fruit a", 1)
    failures = [
        _provider_failure(503, retryable=True),
        _provider_failure(503, retryable=True),
        _provider_failure(429, retryable=True, retry_after=300.0),
        # A hint beyond the backoff ceiling ("Retry-After: inf") waits that ceiling.
        _provider_failure(429, retryable=True, retry_after=float("inf")),
    ]
    embeddings = _Embeddings(reject=lambda _texts: failures.pop(0) if failures else None)
    indexer = _indexer(index, sessions, embeddings)
    indexer._failures = prior_failures
    observed: list[tuple[str, str | None, str | None]] = []

    for _attempt in range(5):
        await indexer.run_pass()
        status = await indexer.status()
        code = status.last_error.code if status.last_error is not None else None
        observed.append((status.state, code, status.next_attempt_at))
        if status.state == "retrying":
            # A Run that ends during the backoff does not bring the attempt forward.
            indexer.run_finished()
            assert (await indexer.status()).next_attempt_at == status.next_attempt_at

    assert observed == [
        ("retrying", "provider_unavailable", _at(1800 if prior_failures else 30)),
        ("retrying", "provider_unavailable", _at(1800 if prior_failures else 60)),
        ("retrying", "provider_rate_limited", _at(1800 if prior_failures else 300)),
        ("retrying", "provider_rate_limited", _at(1800)),
        ("idle", None, _at(600)),
    ]
    assert (await indexer.status()).indexed == 1


async def test_rejected_credentials_stop_indexing_until_the_settings_change(
    index: PassageIndex, sessions: ChatSessionManager
) -> None:
    _conversation(sessions, "one", "fruit a", 1)

    def reject(_texts: list[str]) -> BaseException:
        error = EmbeddingExecutionError("embedding request failed: HTTP 401")
        error.__cause__ = ProviderAuthError("invalid API key")
        return error

    indexer = _indexer(index, sessions, _Embeddings(reject=reject))

    await indexer.run_pass()
    failed = await indexer.status()
    indexer.settings_changed()
    retrying = await indexer.status()

    assert failed.state == "error"
    assert failed.last_error is not None
    assert (failed.last_error.code, failed.last_error.message) == (
        "provider_auth",
        "The embedding provider rejected the credentials.",
    )
    assert failed.next_attempt_at == _at(30)
    assert retrying.next_attempt_at == _at(0)


async def test_embedding_space_that_keeps_changing_stops_the_pass(
    index: PassageIndex, sessions: ChatSessionManager
) -> None:
    for day in range(1, 7):
        _conversation(sessions, f"day-{day}", f"fruit {day}", day)

    class _Drifting(_Embeddings):
        @override
        async def embed(self, texts: list[str], *, purpose: str | None = None) -> EmbeddingResult:
            self.dimension = 4 + len(self.embed_calls)
            return await super().embed(texts, purpose=purpose)

    embeddings = _Drifting()
    indexer = _indexer(index, sessions, embeddings, batch_size=1)

    await indexer.run_pass()
    status = await indexer.status()

    # The first call pins the space; each later one moves it and requeues everything.
    assert len(embeddings.embed_calls) == 5
    assert status.state == "error"
    assert status.last_error is not None and status.last_error.code == "space_unstable"


# ---------------------------------------------------------------------------
# Enablement and lifecycle
# ---------------------------------------------------------------------------


async def test_indexer_without_a_binding_or_a_semantic_backend_embeds_nothing(
    index: PassageIndex, sessions: ChatSessionManager
) -> None:
    _conversation(sessions, "one", "fruit a", 1)
    embeddings = _Embeddings()
    unconfigured = _indexer(index, sessions, embeddings, configured=False)
    disabled = _indexer(index, sessions, embeddings, enabled=False)

    await unconfigured.run_pass()
    await disabled.run_pass()
    first = await unconfigured.status()
    second = await disabled.status()

    assert embeddings.embed_calls == []
    assert (first.semantic_enabled, first.state, first.provider) == (True, "unconfigured", None)
    assert (second.semantic_enabled, second.state, second.next_attempt_at) == (
        False,
        "disabled",
        None,
    )
    # Neither touched the index, which the first semantic search or pass creates.
    assert not index.path.exists()


async def test_started_indexer_runs_on_its_triggers_and_stops_cleanly(
    index: PassageIndex, sessions: ChatSessionManager
) -> None:
    _conversation(sessions, "one", "fruit a", 1)
    first_read = True

    def configured() -> bool:
        nonlocal first_read
        if first_read:
            first_read = False
            raise OSError("Settings read unavailable during the initial status publication")
        return True

    indexer = SemanticIndexer(
        index=index,
        sessions=sessions,
        embeddings=_Embeddings(),
        binding_configured=configured,
        start_delay_s=0.0,
        run_debounce_s=0.0,
    )
    states: list[str] = []
    indexed = asyncio.Event()
    target = 1

    def listener(status: IndexStatus) -> None:
        states.append(status.state)
        if status.state == "idle" and status.indexed == target:
            indexed.set()

    indexer.add_listener(listener)
    indexer.set_enabled(True)
    indexer.start()
    await asyncio.wait_for(indexed.wait(), timeout=5)

    # A Run that ended added a conversation; its trigger indexes it.
    indexed.clear()
    target = 2
    await asyncio.to_thread(_conversation, sessions, "two", "fruit b", 2)
    indexer.run_finished()
    await asyncio.wait_for(indexed.wait(), timeout=5)
    await indexer.aclose()

    assert "indexing" in states
    assert not [
        task for task in asyncio.all_tasks() if task.get_name() == "recall-semantic-indexer"
    ]
