"""Disposable search coverage across independent Session and FTS commits."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from core.chat import ChatMessage
from core.database import (
    create_data_snapshot,
    data_store_status,
    open_database,
    restore_data_snapshot,
)
from core.sessions import ChatSessionManager, _search_postings, _store_fts
from core.sessions._store_schema import session_database_spec
from core.sessions.errors import SessionStoreCorruptError


@pytest.fixture(autouse=True)
def deterministic_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each test chooses the exact point a background commit would settle.
    monkeypatch.setattr(_store_fts.SearchIndex, "kick", lambda self: None)


def _search(manager: ChatSessionManager, text: str):
    return manager.search_messages(
        text, project_id=None, agent_id="agent", roles=("user", "assistant")
    )


def test_search_checks_both_wal_commits_and_falls_back_to_the_current_view(
    tmp_path: Path,
) -> None:
    sessions = ChatSessionManager(tmp_path)
    try:
        message = ChatMessage.user("old corpus")
        sessions.create("agent", session_id="search").append(message)
        # The entry and its text share one pending key.
        with sessions.database.read() as connection:
            assert connection.execute("SELECT pending FROM search_source_state").fetchone()[0] == 1
        cold = _search(sessions, "old")
        assert cold.method == "scan" and [hit.message_id for hit in cold.hits] == [message.id]
        sessions._store.reconcile_search()
        assert _search(sessions, "old").method == "fts"

        # A separate write path would not wake this manager's worker. Its trigger
        # still commits the changed text and coverage event as one canonical step.
        sessions.database.write(
            lambda connection: connection.execute(
                "UPDATE entry_text SET content = ? WHERE entry_key = "
                "(SELECT entry_key FROM entries WHERE entry_id = ?)",
                ("replacement corpus", message.id),
            )
        )
        assert not sessions.is_fts_available()
        assert _search(sessions, "old").hits == ()
        current = _search(sessions, "replacement")
        assert current.method == "scan" and [hit.message_id for hit in current.hits] == [message.id]

        sessions._store.reconcile_search()
        current = _search(sessions, "replacement")
        assert current.method == "fts" and [hit.message_id for hit in current.hits] == [message.id]
        assert _search(sessions, "old").hits == ()
    finally:
        sessions.close()


def test_upgrading_the_search_ledger_repairs_overcounts_once(tmp_path: Path) -> None:
    with closing(ChatSessionManager(tmp_path)) as sessions:
        path = sessions.database.path
        with closing(sqlite3.connect(path)) as legacy:
            legacy.execute("DROP TRIGGER search_change_replacement")
            legacy.execute(
                "DELETE FROM kernel_migrations WHERE name = 'sessions.0031_search_pending_keys'"
            )
            legacy.commit()
        sessions.create("agent", session_id="search").append(ChatMessage.user("old corpus"))
        with sessions.database.read() as connection:
            assert connection.execute("SELECT pending FROM search_source_state").fetchone()[0] > 1

    spec = session_database_spec(path)
    with closing(open_database(spec)) as upgraded, upgraded.read() as connection:
        assert connection.execute("SELECT pending FROM search_source_state").fetchone()[0] == 1
    # An ordinary open can read the reconciled ledger while another writer is active.
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with closing(open_database(spec)) as reopened, reopened.read() as connection:
            assert connection.execute("SELECT pending FROM search_source_state").fetchone()[0] == 1


def test_resume_catches_up_a_scanned_row_and_preserves_a_byte_bounded_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_store_fts, "_BATCH_TEXT_BYTES", 64)
    messages = [ChatMessage.user("needle " + str(number) * 90) for number in range(5)]
    sessions = ChatSessionManager(tmp_path)
    saved = _store_fts._write_batch
    processed: list[list[int]] = []
    try:
        sessions.create("agent", session_id="search").append_many(messages)

        def interrupted(connection, keys, rows, state):
            if processed:
                raise RuntimeError("test interruption after a committed chunk")
            processed.append(keys)
            return saved(connection, keys, rows, state)

        with monkeypatch.context() as fault:
            fault.setattr(_store_fts, "_write_batch", interrupted)
            with pytest.raises(RuntimeError):
                sessions._store.reconcile_search()

        assert len(processed[0]) == 1
        assert len(_search(sessions, "needle").hits) == len(messages)
        assert _search(sessions, "needle").method == "scan"
        sessions.database.write(
            lambda connection: connection.execute(
                "UPDATE entry_text SET content = 'edited before publication' WHERE entry_key = ?",
                (processed[0][0],),
            )
        )

        def starting_over(*_args, **_kwargs):
            pytest.fail("the committed backfill chunk should resume")

        monkeypatch.setattr(_store_fts, "_reset", starting_over)
        sessions._store.reconcile_search()
        assert sessions.fts_health().available
        assert _search(sessions, "needle").method == "fts"
        assert len(_search(sessions, "needle").hits) == len(messages) - 1
        assert [hit.message_id for hit in _search(sessions, "edited").hits] == [messages[0].id]
    finally:
        sessions.close()


def test_canonical_snapshot_excludes_postings_and_restore_rejects_the_future_index(
    tmp_path: Path,
) -> None:
    sessions = ChatSessionManager(tmp_path)
    original = ChatMessage.user("original checkpoint")
    path = _store_fts.search_index_path(sessions.database.path)
    try:
        session = sessions.create("agent", session_id="search")
        session.append(original)
        sessions._store.reconcile_search()
        assert path.is_file()
        snapshot = create_data_snapshot(
            tmp_path, reason="test snapshot", databases=(sessions.database,)
        )
        assert snapshot is not None
        with closing(sqlite3.connect(snapshot / "sessions.db")) as copied:
            assert (
                copied.execute(
                    "SELECT name FROM sqlite_schema WHERE name IN "
                    "('entries_fts', 'entries_fts_trigram', 'entries_fts_folded')"
                ).fetchall()
                == []
            )
        assert not (snapshot / path.name).exists()

        session.append(ChatMessage.user("future checkpoint"))
        sessions._store.reconcile_search()
        assert _search(sessions, "future").method == "fts"
    finally:
        sessions.close()

    restore_data_snapshot(
        tmp_path, snapshot, specs=(session_database_spec(tmp_path / "sessions.db"),)
    )
    restored = ChatSessionManager(tmp_path)
    try:
        assert _search(restored, "future").hits == ()
        current = _search(restored, "original")
        assert current.method == "scan" and [hit.message_id for hit in current.hits] == [
            original.id
        ]
        restored._store.reconcile_search()
        assert _search(restored, "original").method == "fts"
    finally:
        restored.close()


def test_corrupt_canonical_frame_preserves_the_committed_projection_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_store_fts, "_BATCH_SIZE", 1)
    sessions = ChatSessionManager(tmp_path)
    first = ChatMessage.user("needle first")
    second = ChatMessage.user("needle second")
    try:
        sessions.create("agent", session_id="search").append_many([first, second])
        sessions.database.write(
            lambda connection: connection.execute(
                "UPDATE entry_text SET content = NULL, content_zstd = ? WHERE entry_key = "
                "(SELECT entry_key FROM entries WHERE entry_id = ?)",
                (b"bad frame", second.id),
            )
        )
        with pytest.raises(SessionStoreCorruptError):
            sessions._store.reconcile_search()

        def unexpected_reset(*_args, **_kwargs):
            pytest.fail("a corrupt canonical frame is not disposable index corruption")

        monkeypatch.setattr(_store_fts, "_reset", unexpected_reset)
        with pytest.raises(SessionStoreCorruptError):
            sessions._store.reconcile_search()
        sessions.database.write(
            lambda connection: connection.execute(
                "UPDATE entry_text SET content = 'needle restored', content_zstd = NULL "
                "WHERE entry_key = (SELECT entry_key FROM entries WHERE entry_id = ?)",
                (second.id,),
            )
        )
        sessions._store.reconcile_search()
        assert sessions.fts_health().available
        assert {hit.message_id for hit in _search(sessions, "needle").hits} == {first.id, second.id}
    finally:
        sessions.close()


@pytest.mark.parametrize(
    ("table", "query", "replacement", "false_miss"),
    [
        ("entries_fts", "DB", "changed provenance words", True),
        ("entries_fts_trigram", "STRASS", "changed provenance words", True),
        ("entries_fts", "DB", "proof strasse DB", False),
    ],
    ids=("standard-terms", "trigram-terms", "positions"),
)
def test_explicit_verification_detects_postings_changed_without_changing_their_row_ids(
    tmp_path: Path, table: str, query: str, replacement: str, false_miss: bool
) -> None:
    with closing(ChatSessionManager(tmp_path)) as sessions:
        source = ChatMessage.user("DB Stra\u00dfe proof")
        sessions.create("agent", session_id="search").append(source)
        sessions._store.reconcile_search()
        original = _search(sessions, query)
        assert original.method == "fts" and [hit.message_id for hit in original.hits] == [source.id]

        sidecar = _store_fts.search_index_path(sessions.database.path)
        with closing(sqlite3.connect(sidecar)) as connection, connection:
            [fingerprint] = connection.execute(
                "SELECT entry_key, sha256, trigram FROM search_document_fingerprints"
            ).fetchall()
            key = fingerprint[0]
            connection.execute(f"DELETE FROM {table} WHERE rowid = ?", (key,))
            connection.execute(
                f"INSERT INTO {table} (rowid, content) VALUES (?, ?)", (key, replacement)
            )
            assert connection.execute(f"SELECT id FROM {table}_docsize").fetchall() == [(key,)]
            assert connection.execute(
                "SELECT entry_key, sha256, trigram FROM search_document_fingerprints"
            ).fetchall() == [fingerprint]

        assert sessions.database.health().state == "healthy"
        if false_miss:
            corrupted = _search(sessions, query)
            assert corrupted.method == "fts" and not corrupted.hits and corrupted.complete

        db_bytes = sessions.database.path.read_bytes()
        index_bytes = sidecar.read_bytes()
        offline = data_store_status(
            tmp_path, specs=(session_database_spec(sessions.database.path, verify_search=True),)
        )
        assert offline["databases"]["sessions"]["details"]["fts"]["state"] == "degraded"
        assert sessions.database.path.read_bytes() == db_bytes
        assert sidecar.read_bytes() == index_bytes

        assert sessions.fts_health().state == "degraded"
        assert not sessions.is_fts_available()
        result = _search(sessions, query)
        assert result.method == "scan" and [hit.message_id for hit in result.hits] == [source.id]

        sessions._store.reconcile_search()
        assert sessions.fts_health().available
        assert _search(sessions, query).method == "fts"


@pytest.mark.parametrize("record", ["document-size", "corpus-totals"])
def test_explicit_verification_rejects_bad_rank_metadata_with_unchanged_postings(
    tmp_path: Path, record: str
) -> None:
    with closing(ChatSessionManager(tmp_path)) as sessions:
        before = ChatMessage.user("DB older report")
        after = ChatMessage.user("DB newer report")
        sessions.create("agent", session_id="search").append_many([before, after])
        sessions._store.reconcile_search()
        assert sessions.fts_health().available
        original = _search(sessions, "DB")
        assert original.method == "fts" and original.rank_revision
        assert [hit.message_id for hit in original.hits] == [after.id, before.id]

        sidecar = _store_fts.search_index_path(sessions.database.path)
        with closing(sqlite3.connect(sidecar)) as connection, connection:
            if record == "document-size":
                connection.execute(
                    "UPDATE entries_fts_docsize SET sz = X'0100' "
                    "WHERE id = (SELECT min(id) FROM entries_fts_docsize)"
                )
            else:
                connection.execute("UPDATE entries_fts_data SET block = X'022000' WHERE id = 1")

        corrupted = _search(sessions, "DB")
        assert corrupted.rank_revision == original.rank_revision
        assert {hit.message_id for hit in corrupted.hits} == {before.id, after.id}
        assert [hit.rank for hit in corrupted.hits] != [hit.rank for hit in original.hits]
        assert sessions.database.health().state == "healthy"

        assert sessions.fts_health().state == "degraded"
        fallback = _search(sessions, "DB")
        assert fallback.method == "scan" and fallback.rank_revision is None
        assert {hit.message_id for hit in fallback.hits} == {before.id, after.id}

        sessions._store.reconcile_search()
        assert sessions.fts_health().available
        repaired = _search(sessions, "DB")
        assert repaired.method == "fts" and repaired.rank_revision != original.rank_revision
        assert repaired.hits == original.hits


def test_verification_accepts_native_rank_totals_after_a_contentless_deletion(
    tmp_path: Path,
) -> None:
    with closing(ChatSessionManager(tmp_path)) as sessions:
        retained = sessions.create("agent", session_id="kept")
        retained.append_many([ChatMessage.user("DB short"), ChatMessage.user("DB also short")])
        removed = sessions.create("agent", session_id="removed")
        removed.append(ChatMessage.user("unrelated fixture content " * 64))
        sessions._store.reconcile_search()
        before = sessions.fts_health()
        original = _search(sessions, "DB")
        assert before.available and original.rank_revision

        sessions.delete(removed.address)
        sessions._store.reconcile_search()

        after = sessions.fts_health()
        updated = _search(sessions, "DB")
        assert after.available and after.generation == before.generation
        assert updated.method == "fts" and updated.rank_revision != original.rank_revision
        assert [hit.message_id for hit in updated.hits] == [hit.message_id for hit in original.hits]


def test_incremental_write_cannot_certify_corrupted_existing_rank_totals(tmp_path: Path) -> None:
    with closing(ChatSessionManager(tmp_path)) as sessions:
        session = sessions.create("agent", session_id="search")
        session.append(ChatMessage.user("needle"))
        sessions._store.reconcile_search()
        initial = sessions.fts_health()
        assert initial.available

        sidecar = _store_fts.search_index_path(sessions.database.path)
        with closing(sqlite3.connect(sidecar)) as connection, connection:
            connection.execute("UPDATE entries_fts_trigram_data SET block = X'015000' WHERE id = 1")

        session.append(ChatMessage.user("needle"))
        sessions._store.reconcile_search()
        recovered = sessions.fts_health()
        hits = _search(sessions, "needle")
        assert recovered.available and recovered.generation != initial.generation
        assert hits.method == "fts" and len(hits.hits) == 2


@pytest.mark.parametrize(
    ("damage", "concurrent_repair"),
    [("header", False), ("version", False), ("state", False), ("state", True)],
)
def test_explicit_verification_schedules_repair_of_unreadable_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, concurrent_repair: bool
) -> None:
    with closing(ChatSessionManager(tmp_path)) as sessions:
        source = ChatMessage.user("needle canonical posting")
        sessions.create("agent", session_id="search").append(source)
        sessions._store.reconcile_search()
        original = sessions.fts_health()
        path = _store_fts.search_index_path(sessions.database.path)
        if damage == "header":
            path.write_bytes(b"not a database")
        else:
            with closing(sqlite3.connect(path)) as connection, connection:
                if damage == "version":
                    connection.execute(
                        "UPDATE kernel_meta SET value = '0' WHERE key = 'projection_version'"
                    )
                else:
                    connection.execute("UPDATE search_projection SET state_json = '['")

        scheduled = []
        monkeypatch.setattr(_store_fts.SearchIndex, "kick", lambda index: scheduled.append(index))
        damaged = sessions.fts_health()
        assert damaged.state == "degraded" and damaged.generation is None
        [worker] = scheduled
        replacement = None
        if concurrent_repair:
            with closing(ChatSessionManager(tmp_path)) as other:
                other._store.reconcile_search()
                replacement = other.fts_health().generation
                assert replacement is not None
        worker.reconcile()

        repaired = sessions.fts_health()
        assert repaired.available and repaired.generation != original.generation
        if replacement is not None:
            assert repaired.generation == replacement
        search = _search(sessions, "needle")
        assert search.method == "fts" and [hit.message_id for hit in search.hits] == [source.id]


@pytest.mark.parametrize("error_code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_FULL])
def test_unavailable_posting_verification_does_not_invalidate_the_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_code: int
) -> None:
    with closing(ChatSessionManager(tmp_path)) as sessions:
        source = ChatMessage.user("needle original posting")
        sessions.create("agent", session_id="search").append(source)
        sessions._store.reconcile_search()
        original = _search_postings._postings

        def unavailable(connection: sqlite3.Connection, vocabulary: str):
            if vocabulary.startswith("temp.actual_"):
                error = sqlite3.OperationalError("temporary verifier could not read postings")
                error.sqlite_errorcode = error_code
                raise error
            return original(connection, vocabulary)

        monkeypatch.setattr(_search_postings, "_postings", unavailable)
        scheduled = []
        monkeypatch.setattr(_store_fts.SearchIndex, "kick", lambda index: scheduled.append(index))
        assert sessions.fts_health().state == "unavailable"
        assert not scheduled
        search = _search(sessions, "needle")
        assert search.method == "fts" and [hit.message_id for hit in search.hits] == [source.id]


def test_cache_work_can_be_disabled_during_a_verification_start(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        message = ChatMessage.user("verified safely")
        sessions.create("agent", session_id="search").append(message)
        sessions._store.reconcile_search()
        assert not _store_fts.search_index_path(sessions.database.path).exists()
        result = _search(sessions, "safely")
        assert result.method == "scan" and [hit.message_id for hit in result.hits] == [message.id]
    finally:
        sessions.close()


def test_transient_coverage_check_does_not_clear_a_proved_bad_generation(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    message = ChatMessage.user("needle still present")
    try:
        sessions.create("agent", session_id="search").append(message)
        sessions._store.reconcile_search()
        path = _store_fts.search_index_path(sessions.database.path)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(
                "INSERT INTO entries_fts_trigram (entries_fts_trigram) VALUES ('delete-all')"
            )
            connection.commit()
        bad = sessions.fts_health()
        assert bad.state == "degraded" and bad.generation is not None
        offline = path.with_suffix(".offline")
        path.rename(offline)
        try:
            assert sessions.fts_health().state == "rebuilding"
        finally:
            offline.rename(path)

        assert not sessions.is_fts_available()
        result = _search(sessions, "needle")
        assert result.method == "scan" and [hit.message_id for hit in result.hits] == [message.id]
        sessions._store.reconcile_search()
        repaired = sessions.fts_health()
        assert repaired.available and repaired.generation != bad.generation
        assert _search(sessions, "needle").method == "fts"
    finally:
        sessions.close()
