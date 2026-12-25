"""Physical page reclamation over current and legacy Session databases."""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path

import pytest

from core.chat import ChatMessage
from core.database import (
    APPLICATION_IDS,
    CANONICAL,
    DatabaseSpec,
    DatabaseUnavailableError,
    Migration,
    open_database,
    read_marker,
)
from core.database import space as database_space
from core.database.space import compact_database, passive_checkpoint
from core.sessions import ChatSessionManager, session_database_spec
from core.sessions._space_reclaim import (
    clear_update_compaction,
    last_update_compaction,
    reclaim_session_space_batch,
    record_update_compaction,
)
from core.utils.server_control import server_control_claim
from core.utils.timestamps import utc_now_timestamp

pytestmark = pytest.mark.usefixtures("fresh_data_directory")


def test_update_compaction_status_stays_readable_and_scoped_at_the_byte_limit(
    tmp_path: Path,
) -> None:
    operation = "upd_test"
    overhead = len(json.dumps({"operation_id": operation, "message": ""}))
    exact = "x" * (4096 - overhead)
    for message in (exact, exact + "x", 'Ä"\\\n' * 2000):
        record_update_compaction(tmp_path, operation, message)
        clear_update_compaction(tmp_path, "other")
        assert last_update_compaction(tmp_path, "other") is None
        saved = last_update_compaction(tmp_path, operation)
        assert saved and last_update_compaction(tmp_path) == saved
        if message == exact:
            assert saved == message
        else:
            assert saved.endswith("…") and message.startswith(saved[:-1])
        clear_update_compaction(tmp_path, operation)
        assert last_update_compaction(tmp_path) is None


def _delete_history(
    manager: ChatSessionManager, session_id: str, *, words: int = 300 * 1024
) -> None:
    session = manager.create("coder", session_id)
    session.append(ChatMessage.user("abcd " * words))
    manager.delete(session.address)


@pytest.mark.asyncio
@pytest.mark.parametrize("words, multiple_batches", [(4096, False), (300 * 1024, True)])
async def test_incremental_vacuum_reclaims_physical_pages_after_repeated_session_deletes(
    tmp_path: Path,
    words: int,
    multiple_batches: bool,
) -> None:
    # Keep one writer for the physical-file comparison. The search worker can
    # prune canonical search change records around these passive checkpoints.
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager:
        database = manager.database
        assert database.health().details["incremental_vacuum"] is True
        retained = manager.create("coder", "retained")
        retained.append(ChatMessage.user("keep this entry"))

        for session_id in ("first", "second"):
            _delete_history(manager, session_id, words=words)
            assert passive_checkpoint(database.path)
            before = database.path.stat().st_size
            reclaimed, more = await reclaim_session_space_batch(database)
            assert reclaimed > 0
            assert more is multiple_batches
            while more:
                reclaimed, more = await reclaim_session_space_batch(database)
                assert reclaimed
            assert passive_checkpoint(database.path)
            assert database.path.stat().st_size < before
            assert database.health().details["free_bytes"] == 0
            assert len(manager.get(retained.address).load()) == 1


def test_legacy_compaction_preserves_sessions_and_identity(tmp_path: Path) -> None:
    spec = session_database_spec(tmp_path / "sessions.db")
    with closing(open_database(replace(spec, incremental_vacuum=False))):
        pass
    with closing(ChatSessionManager(tmp_path)) as manager:
        assert manager.database.health().details["incremental_vacuum"] is False
        history_id = manager.history_id
        retained = manager.create("coder", "retained")
        retained.append(ChatMessage.user("keep this entry"))
        messages = retained.load()
        _delete_history(manager, "discarded")
    original_identity = read_marker(tmp_path)
    before = spec.path.stat()

    compacted = compact_database(spec)

    assert compacted.converted and compacted.bytes_before == before.st_size
    assert compacted.bytes_after == spec.path.stat().st_size < before.st_size
    assert spec.path.stat().st_ino == before.st_ino
    assert read_marker(tmp_path) == original_identity
    assert not compact_database(spec).converted
    with closing(ChatSessionManager(tmp_path)) as reopened:
        assert reopened.history_id == history_id
        assert reopened.database.health().details["incremental_vacuum"] is True
        assert reopened.get(retained.address).load() == messages
        assert len(reopened.search_messages("keep", project_id=None, agent_id="coder").hits) == 1


@pytest.mark.parametrize("blocked_by", ["server", "connection", "free_space"])
def test_offline_compaction_refuses_without_mutating_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_by: str
) -> None:
    spec = session_database_spec(tmp_path / "sessions.db")
    with closing(open_database(replace(spec, incremental_vacuum=False))):
        pass
    before = spec.path.read_bytes()
    with ExitStack() as context:
        error: type[Exception] = DatabaseUnavailableError
        if blocked_by == "server":
            context.enter_context(server_control_claim(tmp_path, 8420))
            error = OSError
        elif blocked_by == "connection":
            connection = context.enter_context(closing(sqlite3.connect(spec.path)))
            connection.execute("BEGIN")
            connection.execute("SELECT key FROM kernel_meta").fetchall()
        else:
            usage = shutil.disk_usage(tmp_path)
            monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage._replace(free=0))
        with pytest.raises(error):
            compact_database(spec)
    assert spec.path.read_bytes() == before


def test_offline_compaction_retries_the_rebuild_after_committed_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = session_database_spec(tmp_path / "sessions.db")
    with closing(open_database(spec)) as database:
        database.write(
            lambda connection: connection.execute(
                "INSERT INTO kernel_meta VALUES ('test_redundant_state', 'small')"
            )
        )

    def remove_redundancy(connection: sqlite3.Connection) -> Iterator[int]:
        yield connection.execute(
            "DELETE FROM kernel_meta WHERE key = 'test_redundant_state'"
        ).rowcount

    def interrupted(connection: sqlite3.Connection) -> None:
        connection.set_progress_handler(lambda: 1, 1)
        connection.execute("VACUUM")

    with monkeypatch.context() as patch:
        patch.setattr(database_space, "_vacuum", interrupted)
        with pytest.raises(DatabaseUnavailableError):
            compact_database(spec, prepare=remove_redundancy)
    with closing(sqlite3.connect(spec.path)) as connection:
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] == 0
        assert connection.execute(
            "SELECT key FROM kernel_meta WHERE key IN (?, ?)",
            ("test_redundant_state", "space_compaction_pending"),
        ).fetchall() == [("space_compaction_pending",)]

    result = compact_database(spec)
    assert result.compacted and not result.converted
    assert not compact_database(spec).compacted


def test_offline_compaction_checks_capacity_before_committing_a_new_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = DatabaseSpec(
        name="sessions",
        path=tmp_path / "sessions.db",
        profile=CANONICAL,
        application_id=APPLICATION_IDS["sessions"],
        format_generation=1,
        schema_sql="CREATE TABLE payloads (body TEXT NOT NULL) STRICT;",
    )
    with closing(open_database(legacy)) as database:
        database.write(lambda con: con.execute("INSERT INTO payloads VALUES ('older history')"))
    before = legacy.path.read_bytes()
    spec = replace(
        legacy,
        schema_sql="CREATE TABLE payloads (body TEXT NOT NULL, body_zstd BLOB) STRICT;",
        migrations=(Migration("sessions.0029_zstd_payloads", breaks_older=True),),
        incremental_vacuum=True,
    )
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage._replace(free=0))

    with pytest.raises(DatabaseUnavailableError):
        compact_database(spec)

    assert legacy.path.read_bytes() == before
    with closing(open_database(legacy)) as database, database.read() as connection:
        assert connection.execute("SELECT body FROM payloads").fetchone()[0] == "older history"
        assert connection.execute("SELECT name FROM kernel_migrations").fetchall() == []


@pytest.mark.skipif(sys.platform == "win32", reason="SQLite's Unix temp-file selection")
def test_offline_compaction_checks_sqlite_temp_directory_before_python_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = session_database_spec(tmp_path / "sessions.db")
    open_database(replace(spec, incremental_vacuum=False)).close()
    before = spec.path.read_bytes()
    sqlite_temp = tmp_path / "sqlite-temp"
    python_temp = tmp_path / "python-temp"
    sqlite_temp.mkdir()
    python_temp.mkdir()
    monkeypatch.setenv("SQLITE_TMPDIR", str(sqlite_temp))
    monkeypatch.setenv("TMPDIR", str(python_temp))
    capacity = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda path: capacity._replace(free=0 if path == sqlite_temp else 1024**3),
    )

    with pytest.raises(database_space.CompactionSpaceError):
        compact_database(spec)
    assert spec.path.read_bytes() == before

    monkeypatch.setenv("SQLITE_TMPDIR", str(sqlite_temp / "missing"))
    assert compact_database(spec).converted


def test_offline_compaction_can_adopt_a_session_from_an_old_archive(tmp_path: Path) -> None:
    spec = session_database_spec(tmp_path / "sessions.db")
    with closing(open_database(replace(spec, incremental_vacuum=False))):
        pass
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager:
        manager.create("coder", "old-archive").append(ChatMessage.user("saved history"))
    with closing(sqlite3.connect(spec.path)) as connection, connection:
        connection.execute(
            "UPDATE sessions SET state = 'archived', archived_at = ? WHERE session_id = ?",
            (utc_now_timestamp(), "old-archive"),
        )
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0001_archive_entries'"
        )

    assert compact_database(spec).converted

    with closing(sqlite3.connect(spec.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM archive_entries").fetchone() == (1,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
