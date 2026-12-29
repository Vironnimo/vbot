"""The disposable incremental Statistics index: reuse, reconciliation, recovery and lifetime."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
from contextlib import closing, nullcontext
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from core.chat.messages import ChatMessage, ToolCall
from core.database import (
    APPLICATION_IDS,
    DatabaseUnavailableError,
    create_data_snapshot,
    open_database,
    restore_data_snapshot,
)
from core.sessions import ChatSession, ChatSessionManager, SessionAddress
from core.statistics import index as index_module
from core.statistics.index import (
    SESSION_FACT_TABLES,
    IndexView,
    StatisticsIndex,
    StatisticsScope,
    StatisticsUnavailableError,
)
from core.statistics.report import JsonObject, RunActivityReport
from core.tools import tool_success
from core.usage import UsageRecorder
from tests.core.sessions.history_fixtures import complete_run, seed_history
from tests.core.statistics.statistics_test_support import (
    BASE,
    StatisticsFactory,
    _assistant,
    _index_path,
    _record_canonical_reads,
    _run_summary,
)


def _append_run(
    session: ChatSession,
    run_id: str,
    *,
    minutes: int,
    input_tokens: int,
    status: str = "completed",
    prompt: ChatMessage | None = None,
) -> ChatSession:
    """Append one Run with a single Model call of *input_tokens* and return its writer."""
    at = BASE + timedelta(minutes=minutes)
    session = session.start_run(run_id)
    if prompt is not None:
        session.append(prompt)
    session.append(
        _assistant(
            model="openai/gpt-5", at=at, usage={"input_tokens": input_tokens, "output_tokens": 1}
        )
    )
    complete_run(
        session,
        _run_summary(status=status, at=at + timedelta(seconds=1), duration_ms=500, run_id=run_id),
    )
    return session


@pytest.fixture
def session(manager: ChatSessionManager) -> ChatSession:
    """One Session holding one completed Run with 10 measured input tokens."""
    return _append_run(
        manager.create("main", session_id="session-one"), "run-one", minutes=0, input_tokens=10
    )


def _index_identity(data_dir: Path) -> dict[str, object]:
    with closing(sqlite3.connect(_index_path(data_dir))) as connection:
        identity: dict[str, object] = dict(
            connection.execute("SELECT key, value FROM kernel_meta").fetchall()
        )
        identity["application_id"] = connection.execute("PRAGMA application_id").fetchone()[0]
    return identity


def _index_dump(data_dir: Path) -> str:
    """Return every stored value of every index table as text."""
    with closing(sqlite3.connect(_index_path(data_dir))) as connection:
        tables = [
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        return "\n".join(
            repr(row) for table in tables for row in connection.execute(f"SELECT * FROM {table}")
        )


def _count(data_dir: Path, table: str) -> int:
    with closing(sqlite3.connect(_index_path(data_dir))) as connection:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _make_index_file_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(self, *_args, **_kwargs):
        raise DatabaseUnavailableError("statistics: the index directory is not writable")

    monkeypatch.setattr(StatisticsIndex, "_read_file", unavailable)


def _without_generated_at(result: Any) -> dict[str, Any]:
    values = dict(result) if isinstance(result, dict) else asdict(result)
    values.pop("generated_at")
    return values


def _runs(report: JsonObject) -> int:
    total: int = report["runs"]["totals"]["total"]
    return total


def _run_states(report: JsonObject) -> tuple[int, int]:
    """Completed and still-running Runs."""
    totals = report["runs"]["totals"]
    return totals["completed"], totals["running"]


def _run_input_tokens(report: JsonObject) -> int:
    """The saved input tokens the index attributes to the reported Runs."""
    return sum(row["input_tokens"] for row in report["runs"]["longest"])


def _assistant_messages(report: JsonObject) -> int:
    count: int = report["diagnostics"]["roles"]["chat_messages_by_role"]["assistant"]
    return count


# -- Identity and reuse -------------------------------------------------------


def test_a_corrupt_kernel_projection_is_discarded_and_rebuilt_once(
    tmp_path: Path, session: ChatSession, statistics: StatisticsFactory, index: StatisticsIndex
) -> None:
    statistics(index=index).report()
    expected_identity = {
        "application_id": APPLICATION_IDS["statistics"],
        "database_name": "statistics",
        "projection_version": "26",
    }
    assert _index_identity(tmp_path).items() >= expected_identity.items()
    # Corrupt at rest: under WAL an open connection keeps reading its own pages.
    index.close()
    _index_path(tmp_path).write_bytes(b"not a sqlite database")

    report = statistics().report()

    assert _runs(report) == 1
    assert _index_identity(tmp_path).items() >= expected_identity.items()
    assert _count(tmp_path, "stat_sessions") == 1


def test_discard_removes_rollback_journal(index: StatisticsIndex) -> None:
    rollback_journal = Path(f"{index.index_path}-journal")
    rollback_journal.parent.mkdir(parents=True, exist_ok=True)
    rollback_journal.write_bytes(b"stale")

    index.discard()

    assert rollback_journal.exists() is False


def test_persisted_index_serves_every_service_and_reads_only_appended_messages(
    session: ChatSession, statistics: StatisticsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = statistics()
    first.report()
    reads = _record_canonical_reads(monkeypatch)

    # A restarted service and a repeated report reuse the persisted projection.
    second = statistics()
    assert _runs(second.report()) == 1
    assert _run_input_tokens(first.report()) == 10
    assert reads == []

    _append_run(session, "run-two", minutes=1, input_tokens=5)
    assert _runs(second.report()) == 2
    # Only the appended part is read, continuing from the stored cursor.
    assert [(session_id, cursor is not None) for session_id, cursor in reads] == [
        ("session-one", True)
    ]

    reads.clear()
    report = first.report()
    # The other service's update is already in the shared index.
    assert reads == []
    assert _runs(report) == 2
    assert _run_input_tokens(report) == 15


@pytest.mark.parametrize("moved", [False, True])
def test_scoped_reads_hydrate_only_selected_sessions_and_their_previous_addresses(
    manager: ChatSessionManager,
    statistics: StatisticsFactory,
    index: StatisticsIndex,
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
) -> None:
    selected = manager.create("main", session_id="selected")
    for number in range(8):
        manager.create("main", session_id=f"unrelated-{number}")
    statistics(index=index).report()
    address = selected.address
    if moved:
        address = SessionAddress(None, "other", selected.id)
        asyncio.run(manager.move(selected.address, address))
    hydrated = []
    original = index_module._StoredSession

    def record(**fields):
        hydrated.append(fields["generation_id"])
        return original(**fields)

    monkeypatch.setattr(index_module, "_StoredSession", record)
    scope = StatisticsScope(None, address.agent_id, address.agent_id, ({"id": selected.id},))

    def inspect(view: IndexView) -> None:
        assert len(view.sessions) == 1
        rows = view.connection.execute(
            "SELECT agent_id FROM stat_sessions WHERE session_id = ?", (selected.id,)
        ).fetchall()
        assert [tuple(row) for row in rows] == [(address.agent_id,)]
        assert view.connection.execute("SELECT COUNT(*) FROM stat_sessions").fetchone()[0] == 9

    index.read(manager, (scope,), inspect, prune=False)

    assert hydrated == [selected.generation_id]


def test_metadata_change_updates_index_without_loading_transcript(
    manager: ChatSessionManager,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = statistics()
    service.report()
    manager.set_title(session.address, "Renamed")
    reads = _record_canonical_reads(monkeypatch)

    activity = service.run_activity(
        since=BASE - timedelta(seconds=1), until=BASE + timedelta(minutes=1)
    )

    assert activity.runs[0].session_title == "Renamed"
    assert reads == []


def test_every_report_reads_the_index_instead_of_a_retained_projection(
    tmp_path: Path, session: ChatSession, statistics: StatisticsFactory
) -> None:
    service = statistics()
    assert _run_input_tokens(service.report()) == 10
    with closing(sqlite3.connect(_index_path(tmp_path))) as connection, connection:
        connection.execute("UPDATE agg_runs SET input_tokens = 42")

    assert _run_input_tokens(service.report()) == 42


def test_unchanged_index_read_performs_no_write(
    tmp_path: Path, session: ChatSession, statistics: StatisticsFactory
) -> None:
    service = statistics()
    session.start_run("active")
    assert _run_states(service.report()) == (1, 1)
    with closing(sqlite3.connect(_index_path(tmp_path))) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()[0]
        service.report()
        service.run_activity(since=BASE, until=BASE + timedelta(minutes=1))
        service.warm_index()
        after = observer.execute("PRAGMA data_version").fetchone()[0]

    assert after == before


def test_index_projection_does_not_store_large_or_sensitive_message_content(
    tmp_path: Path, manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    secret_text = "DO-NOT-PERSIST-RAW-CONTENT"
    session = manager.create("main", session_id="session-one")
    session.append(
        ChatMessage.assistant(
            model="openai/gpt-5",
            content=secret_text,
            tool_calls=[ToolCall(id="call-one", name="read", arguments={"path": secret_text})],
            reasoning=f"reasoning-{secret_text}",
            timestamp=BASE,
        )
    )
    session.append(
        ChatMessage.tool(
            tool_call_id="call-one",
            name="read",
            content=json.dumps(tool_success({"text": secret_text})),
            timestamp=BASE + timedelta(seconds=1),
        )
    )

    report = statistics().report()

    assert _assistant_messages(report) == 1
    assert report["tools"]["tools"][0]["accepted"] == 1
    stored = _index_dump(tmp_path)
    assert secret_text not in stored
    assert "reasoning" not in stored


# -- Reconciliation -----------------------------------------------------------


def test_replaced_canonical_session_rebuilds_only_that_projection(
    manager: ChatSessionManager,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _append_run(
        manager.create("main", session_id="session-two"), "untouched", minutes=5, input_tokens=7
    )
    service = statistics()
    service.report()
    manager.delete(session.address)
    _append_run(
        manager.create("main", session_id=session.id),
        "replacement",
        minutes=60,
        input_tokens=99,
        status="failed",
    )
    reads = _record_canonical_reads(monkeypatch)

    report = service.report()

    # The replaced Session is rebuilt from its start; the other one is not read.
    assert reads == [(session.id, None)]
    assert report["runs"]["totals"] == {
        "total": 2,
        "completed": 1,
        "failed": 1,
        "cancelled": 0,
        "interrupted": 0,
        "running": 0,
    }
    assert _run_input_tokens(report) == 99 + 7


def test_restored_session_history_rebuilds_the_projection(
    tmp_path: Path,
    manager: ChatSessionManager,
    statistics: StatisticsFactory,
    index: StatisticsIndex,
    ledger: UsageRecorder,
) -> None:
    session = _append_run(manager.create("main"), "kept", minutes=0, input_tokens=7)
    other = manager.create("main", session_id="other")
    manager.create("main", session_id="third")
    manager.set_metadata(other.address, {"is_subagent_session": True})

    async def record_requests() -> None:
        for target in (None, other.address):
            identifier = await ledger.start(
                model="task/m",
                kind="decision",
                agent_id=target.agent_id if target else None,
                session_id=target.session_id if target else None,
            )
            await ledger.finish(identifier, {"input_tokens": 3})

    asyncio.run(record_requests())
    snapshot = create_data_snapshot(tmp_path, reason="test", databases=(manager.database,))
    assert snapshot is not None
    _append_run(manager.get(session.address), "discarded", minutes=1, input_tokens=99)
    assert _run_input_tokens(statistics(index=index, usage_recorder=ledger).report()) == 7 + 99
    projected = manager.list_history_versions([session.address])[session.address]
    manager.close()

    # The restored history keeps its identity, and new work catches up with the
    # projected revision before the restarted service reports: only the restore
    # tells the new Run apart from the discarded one.
    restore_data_snapshot(tmp_path, snapshot, names=("sessions",))
    restored = ChatSessionManager(tmp_path)
    try:
        _append_run(restored.get(session.address), "new", minutes=2, input_tokens=5)
        assert restored.list_history_versions([session.address])[session.address] == projected
        # A group-style scoped read after restore cannot retain stale unrelated
        # Session generations or join an unknown request to every one of them.
        scope = StatisticsScope(None, "main", "main", ({"id": session.id},))

        def inspect(view):
            connection = view.connection
            assert connection.execute("SELECT COUNT(*) FROM stat_sessions").fetchone()[0] == 1
            assert connection.execute("SELECT SUM(calls) FROM agg_usage").fetchone()[0] == 4
            assert (
                connection.execute(
                    "SELECT SUM(calls) FROM agg_usage WHERE origin='subagent'"
                ).fetchone()[0]
                is None
            )

        index.read(restored, (scope,), inspect, prune=False, usage_recorder=ledger)
        report = statistics(sessions=restored, index=index, usage_recorder=ledger).report()
    finally:
        restored.close()

    assert _run_input_tokens(report) == 7 + 5


def test_history_edit_rebuilds_the_projection_and_keeps_superseded_spend(
    manager: ChatSessionManager, statistics: StatisticsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = ChatMessage.user("first question", timestamp=BASE)
    session = _append_run(
        manager.create("main", session_id="session-one"),
        "run-one",
        minutes=0,
        input_tokens=10,
        prompt=question,
    )
    service = statistics()
    service.report()

    manager.get(session.address).apply_edit(
        question.id, [ChatMessage.user("edited question", timestamp=BASE + timedelta(minutes=1))]
    )
    _append_run(manager.get(session.address), "run-two", minutes=1, input_tokens=7)
    reads = _record_canonical_reads(monkeypatch)

    report = service.report()

    # The edit ends the stored cursor, so the Session is rebuilt from its start.
    assert reads[-1] == (session.id, None)
    # The edited-away Run and its Usage were really spent and stay counted.
    assert _runs(report) == 2
    assert _run_input_tokens(report) == 17


def test_deleted_session_is_pruned_from_index(
    tmp_path: Path,
    manager: ChatSessionManager,
    session: ChatSession,
    statistics: StatisticsFactory,
) -> None:
    service = statistics()
    service.report()

    manager.delete(session.address)

    report = service.report()
    assert (_runs(report), report["overview"]["active_sessions"]) == (0, 0)
    for table in ("stat_sessions", *SESSION_FACT_TABLES):
        assert _count(tmp_path, table) == 0


@pytest.mark.parametrize(
    ("storage", "projection"), [("file", "report"), ("transient", "run_activity")]
)
@pytest.mark.parametrize("change", ["deleted", "replaced"])
def test_all_statistics_reads_skip_session_generations_changed_after_listing(
    manager: ChatSessionManager,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    projection: str,
    change: str,
) -> None:
    service = statistics()
    if storage == "transient":
        _make_index_file_unavailable(monkeypatch)
    manager.set_title(session.address, "Old title")
    list_statistics_sessions = manager.list_statistics_sessions

    def change_after_listing(*, include_skills: bool):
        listed = list_statistics_sessions(include_skills=include_skills)
        manager.delete(session.address)
        if change == "replaced":
            replacement = manager.create(session.address.agent_id, session_id=session.id)
            seed_history(
                replacement,
                [_run_summary(status="completed", at=BASE, duration_ms=1, run_id="replacement")],
            )
            manager.set_title(replacement.address, "Replacement title")
        return listed

    with monkeypatch.context() as changing:
        changing.setattr(manager, "list_statistics_sessions", change_after_listing)
        if projection == "report":
            result = service.report()
            assert (_runs(result), result["overview"]["active_sessions"]) == (0, 0)
        else:
            activity = service.run_activity(since=BASE, until=BASE + timedelta(minutes=1))
            assert activity.total_runs == 0
            assert activity.runs == []
    if change != "deleted":
        [row] = service.run_activity(since=BASE, until=BASE + timedelta(minutes=1)).runs
        assert (row.run_id, row.session_title) == ("replacement", "Replacement title")


def test_fork_history_counts_once_and_leaves_with_its_deleted_origin(
    tmp_path: Path,
    manager: ChatSessionManager,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = statistics()
    fork = asyncio.run(manager.fork(session.address))
    seed_history(
        fork,
        [
            _assistant(
                model="openai/gpt-5",
                at=BASE + timedelta(seconds=5),
                usage={"input_tokens": 7, "output_tokens": 1},
            )
        ],
    )
    forked = service.report()
    # The inherited Run counts once, beside the fork's own still-open Run.
    assert _run_states(forked) == (1, 1)
    # The origin's step and the fork's own step; the copied history is not the fork's.
    assert _assistant_messages(forked) == 2
    reads = _record_canonical_reads(monkeypatch)

    # Deleting the origin copies the history the fork shows into the fork and
    # raises its cursor floor because stored ownership changed. The index
    # rereads the unchanged own audit without counting the materialized prefix.
    manager.delete(session.address)
    after_delete = service.report()

    revision = manager.list_history_versions([fork.address])[fork.address][1]
    [(read_id, cursor), rebuilt] = reads
    assert read_id == fork.id
    assert rebuilt == (fork.id, None)
    assert cursor is not None
    assert cursor.history_revision < revision
    with closing(sqlite3.connect(_index_path(tmp_path))) as connection:
        stored = connection.execute(
            "SELECT history_revision FROM stat_sessions WHERE session_id = ?", (fork.id,)
        ).fetchone()
    assert stored[0] == revision
    # The copied prefix is not the fork's own work; the origin's Run and step
    # left with the deleted origin.
    assert _run_states(after_delete) == (0, 1)
    assert _assistant_messages(after_delete) == 1


def test_index_file_and_transient_projection_agree_on_forks_windows_and_run_activity(
    manager: ChatSessionManager,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = statistics()
    fork = asyncio.run(manager.fork(session.address))
    # Index the fork before it writes anything: it inherits the source's Run
    # without contributing it, and its own later work extends that projection.
    just_forked = service.report()
    assert _runs(just_forked) == 1
    assert _run_input_tokens(just_forked) == 10
    assert _assistant_messages(just_forked) == 1
    seed_history(
        fork,
        [
            _assistant(
                model="other/model",
                at=BASE + timedelta(seconds=2),
                usage={
                    "input_tokens": 7,
                    "output_tokens": 3,
                    "input_tokens_estimated": True,
                    "output_tokens_estimated": True,
                    "estimated": True,
                },
            ),
            _run_summary(
                status="failed",
                at=BASE + timedelta(seconds=3),
                duration_ms=1000,
                run_id="fork-run",
            ),
        ],
    )
    since, until = BASE, BASE + timedelta(seconds=4)
    indexed_report = _without_generated_at(service.report(since=since, until=until))
    indexed_activity = _without_generated_at(service.run_activity(since=since, until=until))
    assert _runs(indexed_report) == 2
    assert indexed_activity["total_runs"] == 2

    _make_index_file_unavailable(monkeypatch)

    assert _without_generated_at(service.report(since=since, until=until)) == indexed_report
    assert _without_generated_at(service.run_activity(since=since, until=until)) == indexed_activity


# -- Failure policy -----------------------------------------------------------


@pytest.mark.parametrize("recovery", ["rebuild", "transient"])
def test_report_recovery_discards_partial_aggregation(
    tmp_path: Path,
    index: StatisticsIndex,
    session: ChatSession,
    statistics: StatisticsFactory,
    recovery: str,
) -> None:
    service = statistics(index=index)
    expected = _without_generated_at(service.report())
    database = index._database.get()
    original_id = database.database_id
    # Keep the live handle open so the missing fact table fails during report
    # aggregation, after earlier sections have already accumulated totals.
    # A second handle prevents the kernel from deleting the projection.
    with closing(open_database(database.spec)) if recovery == "transient" else nullcontext():
        database.write(lambda connection: connection.execute("DROP TABLE stat_skills"))
        assert _without_generated_at(service.report()) == expected
        assert (_index_identity(tmp_path)["database_id"] != original_id) == (recovery == "rebuild")
    assert _without_generated_at(service.report()) == expected


@pytest.mark.parametrize(
    "stale_shape",
    [
        # A version mismatch alone invalidates an otherwise identical schema.
        ["UPDATE kernel_meta SET value = '24' WHERE key = 'projection_version'"],
        [
            "UPDATE kernel_meta SET value = '25' WHERE key = 'projection_version'",
            "DROP INDEX stat_usage_records_title",
            "ALTER TABLE stat_usage_records DROP COLUMN title_revision",
            "ALTER TABLE stat_usage_records DROP COLUMN session_title",
            "ALTER TABLE stat_usage_units ADD COLUMN session_title TEXT",
        ],
        # The shape before stored timestamps became strictly canonical, at the
        # same version: nullable instants and an untimed-record counter.
        [
            "DROP TABLE stat_errors",
            "CREATE TABLE stat_errors (session_key INTEGER NOT NULL, seq INTEGER NOT NULL, "
            "instant INTEGER, day INTEGER, kind TEXT NOT NULL, PRIMARY KEY (session_key, seq)) "
            "WITHOUT ROWID",
            "ALTER TABLE stat_sessions ADD COLUMN untimed_records INTEGER NOT NULL DEFAULT 0",
        ],
    ],
    ids=["older-version", "unit-titles", "nullable-instants"],
)
def test_an_index_of_another_shape_is_discarded_and_rebuilt(
    tmp_path: Path,
    index: StatisticsIndex,
    session: ChatSession,
    statistics: StatisticsFactory,
    stale_shape: list[str],
) -> None:
    statistics(index=index).report()
    index.close()
    with closing(sqlite3.connect(_index_path(tmp_path))) as connection, connection:
        for statement in stale_shape:
            connection.execute(statement)
        connection.execute("UPDATE agg_runs SET input_tokens = 42")

    report = statistics().report()

    assert _run_input_tokens(report) == 10
    assert _index_identity(tmp_path)["projection_version"] == "26"
    with closing(sqlite3.connect(_index_path(tmp_path))) as connection:
        error_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(stat_errors)")
        }
        session_columns = {row[1] for row in connection.execute("PRAGMA table_info(stat_sessions)")}
    assert error_columns["instant"] == 1
    assert "untimed_records" not in session_columns


@pytest.mark.parametrize("holder", ["another-connection", "another-read"])
def test_busy_index_raises_retryable_error_without_discarding(
    tmp_path: Path,
    manager: ChatSessionManager,
    index: StatisticsIndex,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
    holder: str,
) -> None:
    # The busy index is detected after the SQLite busy timeout and the write
    # patience; both shrink so the test does not wait out the real ones.
    monkeypatch.setattr("core.database._runtime.BUSY_TIMEOUT_MS", 0)
    monkeypatch.setattr("core.statistics.index._WRITE_PATIENCE_S", 0.05)
    service = statistics(index=index)
    service.report()
    _append_run(session, "run-two", minutes=1, input_tokens=5)
    if holder == "another-connection":
        blocker = sqlite3.connect(_index_path(tmp_path), isolation_level=None, timeout=0)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            with pytest.raises(StatisticsUnavailableError):
                service.report()
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
    else:
        # A long read of this index, such as a rebuild, holds it for minutes.
        entered, release = threading.Event(), threading.Event()

        def hold(_view: IndexView) -> None:
            entered.set()
            release.wait(5)

        reader = threading.Thread(
            target=index.read, args=(manager, (), hold), kwargs={"prune": False}
        )
        reader.start()
        try:
            assert entered.wait(5)
            with pytest.raises(StatisticsUnavailableError):
                service.report()
        finally:
            release.set()
            reader.join()
    reads = _record_canonical_reads(monkeypatch)

    report = service.report()

    assert _run_input_tokens(report) == 15
    # The retained index is extended from its cursor, not rebuilt.
    assert [cursor is not None for _session_id, cursor in reads] == [True]


def test_a_failure_its_rebuild_cannot_cure_fails_reads_without_another_rebuild(
    tmp_path: Path,
    manager: ChatSessionManager,
    index: StatisticsIndex,
    session: ChatSession,
    statistics: StatisticsFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = statistics(index=index)
    expected = _without_generated_at(service.report())
    original_id = _index_identity(tmp_path)["database_id"]

    def defective(view: IndexView) -> None:
        view.connection.execute("SELECT * FROM stat_missing")

    rebuilt_ids = []
    with caplog.at_level(logging.WARNING, logger="vbot.statistics"):
        for _read in range(2):
            with pytest.raises(sqlite3.OperationalError, match="stat_missing"):
                index.read(manager, (), defective, prune=False)
            rebuilt_ids.append(_index_identity(tmp_path)["database_id"])

    # One rebuild for the failure; once it survives that rebuild, reads fail with it.
    assert rebuilt_ids[0] != original_id
    assert rebuilt_ids[1] == rebuilt_ids[0]
    assert [record.levelname for record in caplog.records] == ["WARNING", "ERROR", "ERROR"]
    assert _without_generated_at(service.report()) == expected


def test_canonical_read_failure_propagates_and_keeps_the_index(
    tmp_path: Path,
    manager: ChatSessionManager,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = statistics()
    service.report()

    def fail(*, include_skills):
        raise RuntimeError("canonical store unavailable")

    monkeypatch.setattr(manager, "list_statistics_sessions", fail)
    with pytest.raises(RuntimeError, match="canonical store unavailable"):
        service.report()

    assert _count(tmp_path, "stat_sessions") == 1


# -- Lifetime -----------------------------------------------------------------


def test_async_reads_run_on_the_index_worker_pool_and_are_unavailable_after_close(
    index: StatisticsIndex,
    session: ChatSession,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = statistics(index=index)
    threads: list[str] = []
    original = StatisticsIndex.read

    def read(self: StatisticsIndex, *args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread().name)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(StatisticsIndex, "read", read)

    async def scenario() -> tuple[JsonObject, RunActivityReport]:
        report = await service.report_async()
        activity = await service.run_activity_async(since=BASE, until=BASE + timedelta(minutes=1))
        await service.warm_index_async()
        await index.aclose()
        await index.aclose()
        with pytest.raises(DatabaseUnavailableError):
            await service.report_async()
        with pytest.raises(DatabaseUnavailableError):
            await service.group_usage(owner_name="swarm", group_id="group")
        return report, activity

    report, activity = asyncio.run(scenario())

    assert _run_input_tokens(report) == 10
    assert activity.total_runs == 1
    assert len(threads) == 3
    assert all(name.startswith("vbot-db-statistics_") for name in threads)
    # A closed index never falls back to a transient projection.
    with pytest.raises(DatabaseUnavailableError):
        service.report()
