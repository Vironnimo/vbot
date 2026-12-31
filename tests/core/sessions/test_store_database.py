"""The Session database on the shared database kernel."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from core.chat import ChatMessage
from core.chat.errors import ChatSessionError
from core.chat.messages import ToolCall
from core.database import (
    APPLICATION_IDS,
    CANONICAL,
    DatabaseCorruptError,
    DatabaseError,
    DatabaseFormatError,
    DatabaseUnavailableError,
    create_data_snapshot,
    data_store_status,
    open_database,
    read_marker,
)
from core.database.snapshots import SNAPSHOT_MANIFEST_NAME
from core.runs import RunKind
from core.sessions import (
    ArchiveEntryFilter,
    ChatSessionManager,
    SessionAddress,
    _store_command_status,
    _store_fts,
    _store_schema,
)
from core.sessions._store_schema import session_database_spec
from core.sessions._types import SessionRunAdmission, SessionRunCompletion
from core.sessions.errors import SessionStoreCorruptError
from core.sessions.schema import (
    APPLICATION_ID,
    FORMAT_GENERATION,
    SCHEMA_SQL,
)
from core.sessions.store import SessionStore


def _address(session_id: str, project_id: str | None = None) -> SessionAddress:
    return SessionAddress(project_id=project_id, agent_id="coder", session_id=session_id)


@pytest.mark.usefixtures("current_format_data_directory")
def test_background_checkpoints_keep_exact_data_encrypted_across_restarts(tmp_path: Path) -> None:
    key = "ghp_" + "aB3dE5fG7hJ9kL2mN4pQ6rS8tU0vW1xY3zA5"
    checkpoint = {"transcript": {"head": [key], "tail": []}, "body": key, "pending": True}
    with closing(SessionStore(tmp_path / "sessions.db", maintain_search=False)) as store:
        manager = ChatSessionManager(tmp_path, store)
        session = manager.create("coder", "checkpoint")
        generation = session.generation_id
        assert generation is not None
        manager.background_command_put(
            session.address, "cmd-secret", "run-one", checkpoint, generation_id=generation
        )
        manager.background_command_put(
            session.address, "cmd-secret", "run-one", {"pending": False}, generation_id=generation
        )
        expected = checkpoint | {"pending": False}
        assert manager.background_command_read()[0]["checkpoint"] == expected
        snapshot = create_data_snapshot(tmp_path, reason="test", databases=(store.database,))
        assert snapshot is not None
        assert key.encode() not in (snapshot / "sessions.db").read_bytes()
        for path in tmp_path.glob("sessions.db*"):
            assert key.encode() not in path.read_bytes()
        manager.close()
    with closing(SessionStore(tmp_path / "sessions.db", maintain_search=False)) as reopened:
        assert reopened.execution.background_command_read()[0]["checkpoint"] == expected


def test_the_session_database_is_a_canonical_generation_one_database(tmp_path: Path) -> None:
    spec = session_database_spec(tmp_path / "sessions.db")

    assert spec.name == "sessions"
    assert spec.profile == CANONICAL
    assert spec.application_id == APPLICATION_ID == APPLICATION_IDS["sessions"]
    assert spec.format_generation == FORMAT_GENERATION == 1
    assert spec.snapshot_facts is not None
    assert set(spec.snapshot_facts.queries) == {
        "session_count",
        "entry_count",
        "latest_history_revision",
        "latest_state_revision",
    }


@pytest.mark.usefixtures("fresh_data_directory")
def test_opening_registers_the_database_and_keeps_its_identity_in_kernel_meta(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions.db", maintain_search=False)
    store.close()

    marker = read_marker(tmp_path)
    assert marker is not None
    entry = marker.databases["sessions"]
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        identity = dict(connection.execute("SELECT key, value FROM kernel_meta").fetchall())
        store_meta = {str(row[0]) for row in connection.execute("SELECT key FROM store_meta")}
    assert identity["database_id"] == entry.database_id
    assert identity["database_name"] == "sessions"
    assert "database_id" not in store_meta
    assert "projection_version" not in store_meta


@pytest.mark.usefixtures("current_format_data_directory")
def test_session_operations_keep_owner_errors_and_classify_storage_failures(tmp_path: Path) -> None:
    # Corrupt Session rows are a database corruption, never an owner error.
    assert issubclass(SessionStoreCorruptError, DatabaseCorruptError)
    assert not issubclass(SessionStoreCorruptError, ChatSessionError)
    store = SessionStore(tmp_path / "sessions.db", maintain_search=False)
    address = _address("duplicate")
    try:
        store.create(address)
        with pytest.raises(ChatSessionError) as duplicate:
            store.create(address)
        assert not isinstance(duplicate.value, DatabaseError)

        session = ChatSessionManager(tmp_path, store).create("coder", "corrupt-entry")
        entry = ChatMessage.user("Read this entry.")
        session.append(entry)
        store._execute_write(
            lambda connection: connection.execute(
                "UPDATE entries SET created_at = 'missing-offset' WHERE entry_id = ?", (entry.id,)
            )
        )
        with pytest.raises(SessionStoreCorruptError, match="invalid stored Session entry"):
            session.load()

        for message, expected in (
            ("database disk image is malformed", DatabaseCorruptError),
            ("attempt to write a readonly database", DatabaseUnavailableError),
        ):
            key = f"rollback-{expected.__name__}"

            def fail(
                connection: sqlite3.Connection, key: str = key, message: str = message
            ) -> None:
                connection.execute("INSERT INTO store_meta(key, value) VALUES (?, 'value')", (key,))
                raise sqlite3.DatabaseError(message)

            with pytest.raises(expected):
                store._execute_write(fail)
            assert store._writer.in_transaction is False
            assert (
                store._writer.execute(
                    "SELECT value FROM store_meta WHERE key = ?", (key,)
                ).fetchone()
                is None
            )
    finally:
        store.close()


@pytest.mark.usefixtures("fresh_data_directory")
def test_the_store_opens_after_an_additive_schema_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_schema = SCHEMA_SQL.replace("  thinking_effort TEXT,\n", "").replace(
        "  history_edit INTEGER NOT NULL DEFAULT 0,\n", ""
    )
    with monkeypatch.context() as older:
        older.setattr(_store_schema, "SCHEMA_SQL", old_schema)
        with closing(SessionStore(tmp_path / "sessions.db", maintain_search=False)) as store:
            store.ensure_live(_address("session"))
            # A prior writer named every column it knew.
            store._execute_write(
                lambda connection: connection.execute(
                    "INSERT INTO runs (session_key, run_id, run_kind, contributes_to_activity, "
                    "status, started_at, start_seq) SELECT session_key, 'older-run', 'user', 1, "
                    "'running', created_at, 0 FROM sessions WHERE session_id = 'session'"
                )
            )
    monkeypatch.setattr(
        _store_schema,
        "SCHEMA_SQL",
        SCHEMA_SQL
        + "\nALTER TABLE sessions ADD COLUMN reconcile_probe INTEGER NOT NULL DEFAULT 0;",
    )

    store = SessionStore(tmp_path / "sessions.db", maintain_search=False)
    try:
        probe = store._read(
            lambda connection: connection.execute(
                "SELECT reconcile_probe FROM sessions WHERE session_id = 'session'"
            ).fetchone()
        )
        assert tuple(probe) == (0,)
        assert "thinking_effort" in store._read(
            lambda connection: {
                row["name"] for row in connection.execute("PRAGMA table_info(assistant_entries)")
            }
        )
        assert (
            store._read(
                lambda connection: connection.execute(
                    "SELECT history_edit FROM runs WHERE run_id = 'older-run'"
                ).fetchone()[0]
            )
            == 0
        )
    finally:
        store.close()


@pytest.mark.usefixtures("current_format_data_directory")
def test_the_store_refuses_a_database_of_a_newer_generation(tmp_path: Path) -> None:
    database = tmp_path / "sessions.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(f"PRAGMA user_version = {FORMAT_GENERATION + 1}")
        connection.commit()
    original = database.read_bytes()

    with pytest.raises(DatabaseFormatError, match="newer than this vBot supports"):
        SessionStore(database, maintain_search=False)
    assert database.read_bytes() == original


def test_session_ownership_migrations_refuse_older_writers_without_changing_data(
    manager: ChatSessionManager,
    tmp_path: Path,
) -> None:
    migrations = (
        "sessions.0004_restore_provenance",
        "sessions.0016_archive_secret_cleanup",
        "sessions.0017_bootstrap_run_receipts",
        "sessions.0018_session_secret_generations",
        "sessions.0019_ssh_working_directory",
        "sessions.0020_takeover_ssh_authority",
        "sessions.0032_temporary_session_origins",
    )
    database = tmp_path / "sessions.db"
    manager.create("coder", session_id="retained").append(ChatMessage.user("Keep this history"))
    manager.close()
    # Apply the pending migrations together, then try each incompatible writer independently.
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executemany(
            "DELETE FROM kernel_migrations WHERE name = ?", [(name,) for name in migrations]
        )
    spec = session_database_spec(database)
    open_database(spec).close()

    def files() -> dict[Path, bytes]:
        return {
            path.relative_to(tmp_path): path.read_bytes()
            for path in tmp_path.rglob("*")
            if path.is_file()
        }

    before = files()
    for name in migrations:
        older_spec = replace(
            spec,
            migrations=tuple(migration for migration in spec.migrations if migration.name != name),
        )
        with pytest.raises(DatabaseFormatError, match=re.escape(name)):
            open_database(older_spec).close()
        # A format refusal must not mutate history, the marker, or recovery state.
        assert files() == before, name
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as reopened:
        assert [message.content for message in reopened.get(_address("retained")).load()] == [
            "Keep this history"
        ]


@pytest.mark.usefixtures("current_format_data_directory")
def test_a_populated_database_keeps_every_row_when_tables_are_added(tmp_path: Path) -> None:
    """Opening a copied populated database adds missing tables and preserves every row."""
    database = tmp_path / "sessions.db"
    store = SessionStore(database, maintain_search=False)
    address = SessionAddress("project", "agent", "retained")
    try:
        store.ensure_live(address)
        store.replace_metadata(
            address, {"title": "Retained title", "custom": {"unicode": "Gruesse"}}
        )
        store.execution.admit_run(
            address,
            SessionRunAdmission(
                run_id="retained-run", run_kind="user", started_at="2026-05-01T11:59:00Z"
            ),
        )
        store.execution.finish_run(
            address,
            SessionRunCompletion(
                run_id="retained-run",
                status="interrupted",
                timing={
                    "started_at": "2026-05-01T11:59:00Z",
                    "completed_at": "2026-05-01T12:00:00Z",
                    "duration_ms": 60_000,
                },
                iteration_count=1,
            ),
        )
        store.append_messages(
            address,
            [
                ChatMessage.user("Retained task"),
                ChatMessage.assistant(
                    model="provider/model",
                    content="Retained response",
                    reasoning="Retained reasoning",
                    usage={"input_tokens": 17, "output_tokens": 5, "cache_read_tokens": 3},
                    tool_calls=[
                        ToolCall(id="retained-call", name="read", arguments={"path": "notes.md"})
                    ],
                ),
                ChatMessage.tool(
                    tool_call_id="retained-call",
                    name="read",
                    content='{"ok":true,"data":{"text":"retained result"}}',
                ),
            ],
        )
        archived = SessionAddress(None, "agent", "archived")
        store.ensure_live(archived)
        store.append_messages(archived, [ChatMessage.user("Retained archived task")])
        store.archive(archived)
    finally:
        store.close()

    dropped = ("session_delivery_receipts", "run_execution_owners", "temporary_session_bindings")
    with closing(sqlite3.connect(database)) as baseline:
        for table in dropped:
            baseline.execute(f"DROP TABLE {table}")
        baseline.commit()
        tables = [
            str(row[0])
            for row in baseline.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        columns = {
            table: [str(row[1]) for row in baseline.execute(f'PRAGMA table_info("{table}")')]
            for table in tables
        }
        previous_rows = {
            table: sorted(
                baseline.execute(f'SELECT {", ".join(columns[table])} FROM "{table}"').fetchall(),
                key=repr,
            )
            for table in tables
            if columns[table]
        }
    copy_directory = tmp_path / "copied"
    copy_directory.mkdir()
    copied_database = copy_directory / "sessions.db"
    with (
        closing(sqlite3.connect(database)) as source,
        closing(sqlite3.connect(copied_database)) as destination,
    ):
        source.backup(destination)
    shutil.copy2(tmp_path / "data-store.json", copy_directory / "data-store.json")

    SessionStore(copied_database, maintain_search=False).close()

    with closing(sqlite3.connect(copied_database)) as verification:
        assert verification.execute("PRAGMA user_version").fetchone() == (FORMAT_GENERATION,)
        assert verification.execute("PRAGMA application_id").fetchone() == (APPLICATION_ID,)
        for table, rows in previous_rows.items():
            selected = verification.execute(
                f'SELECT {", ".join(columns[table])} FROM "{table}"'
            ).fetchall()
            assert sorted(selected, key=repr) == rows, table
        for table in dropped:
            assert verification.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


@pytest.mark.usefixtures("current_format_data_directory")
def test_a_damaged_database_without_a_snapshot_raises_and_is_preserved(tmp_path: Path) -> None:
    database = tmp_path / "sessions.db"
    database.write_bytes(b"X" * 8192)

    with pytest.raises(DatabaseCorruptError):
        SessionStore(database, maintain_search=False)
    assert database.read_bytes() == b"X" * 8192
    assert not (tmp_path / "quarantine").exists()


def test_a_damaged_database_is_restored_from_the_data_snapshot(
    tmp_path: Path, manager: ChatSessionManager
) -> None:
    manager.create("coder", session_id="kept").append(ChatMessage.user("kept history"))
    snapshot = create_data_snapshot(tmp_path, reason="test", databases=(manager.database,))
    manager.close()
    assert snapshot is not None
    manifest = json.loads((snapshot / SNAPSHOT_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["members"]["sessions"]["facts"]["session_count"] == 1
    assert manifest["members"]["sessions"]["facts"]["entry_count"] == 1
    (tmp_path / "sessions.db").write_bytes(b"X" * 8192)

    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as reopened:
        messages = reopened.get(_address("kept")).load()
    assert [message.content for message in messages] == ["kept history"]
    (quarantine,) = (tmp_path / "quarantine" / "sessions").iterdir()
    assert re.fullmatch(r"\d{8}T\d{6}-[0-9a-f]{8}", quarantine.name)


@pytest.mark.usefixtures("controlled_index")
def test_search_index_health_is_reported_as_owner_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ChatSessionManager(tmp_path)
    try:
        manager.create("coder", session_id="indexed").append(ChatMessage.user("searchable"))
        manager._store.reconcile_search()

        def unexpected_coverage(*_args):
            pytest.fail("ordinary status and availability must not scan index coverage")

        monkeypatch.setattr(_store_fts, "_coverage", unexpected_coverage)
        with manager.database.read() as connection:
            # Normal status must not read history or enumerate the index.
            connection.set_authorizer(
                lambda action, table, *_args: (
                    sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_READ
                    and table in {"entries", "entries_fts_docsize", "entries_fts_trigram_docsize"}
                    else sqlite3.SQLITE_OK
                )
            )
        try:
            assert manager.is_fts_available()
            healthy = manager.database.health()
        finally:
            with manager.database.read() as connection:
                connection.set_authorizer(None)
    finally:
        manager.close()
    assert healthy.state == "healthy"
    assert healthy.details["fts"]["state"] == "healthy"
    assert healthy.details["fts"]["last_coverage_check"] is None

    with closing(sqlite3.connect(tmp_path / "session-search.db")) as connection, connection:
        connection.execute(
            "UPDATE kernel_meta SET value = 'incompatible' WHERE key = 'projection_version'"
        )
    status = data_store_status(tmp_path, specs=(session_database_spec(tmp_path / "sessions.db"),))

    member = status["databases"]["sessions"]
    assert member["state"] == "degraded"
    assert member["reason"].startswith("Session search: ")
    assert member["details"]["fts"]["state"] == "degraded"


@pytest.mark.usefixtures("controlled_index")
def test_explicit_search_coverage_checks_retain_evidence_and_prevent_false_misses(
    tmp_path: Path,
) -> None:
    sidecar = tmp_path / "session-search.db"
    manager = ChatSessionManager(tmp_path)
    try:
        message = ChatMessage.user("searchable")
        manager.create("coder", session_id="indexed").append(message)
        manager._store.reconcile_search()
        with closing(sqlite3.connect(sidecar)) as connection, connection:
            connection.execute("INSERT INTO entries_fts(entries_fts) VALUES('delete-all')")
        # An out-of-band damaged index is invisible to lifecycle markers until
        # explicitly checked; ordinary status must not pretend it verified it.
        assert manager.database.health().state == "healthy"
        assert manager.fts_health().state == "degraded"
        unhealthy = manager.database.health()
        evidence = unhealthy.details["fts"]["last_coverage_check"]
        assert unhealthy.state == "degraded"
        assert evidence["state"] == "degraded"
        assert evidence["checked_at"]
        assert evidence["generation"] == unhealthy.details["fts"]["generation"]
        assert manager.database.health().details["fts"]["last_coverage_check"] == evidence
        assert not manager.is_fts_available()
        result = manager.search_messages("searchable", project_id=None, agent_id="coder")
        assert result.method == "scan"
        assert [hit.message_id for hit in result.hits] == [message.id]

        manager._store.reconcile_search()
        repaired = manager.database.health()
        assert repaired.state == "healthy"
        assert repaired.details["fts"]["generation"] != evidence["generation"]
        assert repaired.details["fts"]["last_coverage_check"] == evidence
        assert manager.fts_health().state == "healthy"
        recovered = manager.database.health()
        assert recovered.state == "healthy"
        assert recovered.details["fts"]["last_coverage_check"]["state"] == "healthy"
    finally:
        manager.close()
    # Offline status has no evidence from a previous process. The explicit
    # offline check is read-only, including its observation timestamp.
    path = tmp_path / "sessions.db"
    original = path.read_bytes()
    original_index = sidecar.read_bytes()
    fast = data_store_status(tmp_path, specs=(session_database_spec(path),))
    checked = data_store_status(tmp_path, specs=(session_database_spec(path, verify_search=True),))
    assert fast["databases"]["sessions"]["details"]["fts"]["last_coverage_check"] is None
    assert (
        checked["databases"]["sessions"]["details"]["fts"]["last_coverage_check"]["state"]
        == "healthy"
    )
    assert path.read_bytes() == original
    assert sidecar.read_bytes() == original_index


def test_command_outcomes_upgrade_compressed_results_and_include_old_writers(
    tmp_path: Path, manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = manager.create("coder", "old")
    session.append_many(
        [
            ChatMessage.assistant(
                content=None,
                model="test",
                tool_calls=[ToolCall(id="call", name="bash", arguments={})],
            ),
            ChatMessage.tool(
                tool_call_id="call",
                name="bash",
                content=json.dumps(
                    {
                        "ok": True,
                        "data": {
                            "command_id": "cmd_one",
                            "status": "stopped",
                            "output": "x" * 5000,
                        },
                    }
                ),
            ),
            ChatMessage.note("The background command cmd_two (two) exited with code 0 after 1s."),
            ChatMessage.user("later"),
        ]
    )
    manager.close()
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        connection.execute("DROP TRIGGER command_status_pending")
        connection.execute("DROP TRIGGER command_status_superseded")
        connection.execute("DROP TABLE entry_command_statuses")
        connection.execute("DROP TABLE pending_command_statuses")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0034_command_statuses'"
        )
        connection.commit()

    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as reopened:
        session = reopened.get(session.address)
        baseline = session.read_chat_history_snapshot(limit=1, include_command_statuses=True)
        assert baseline.command_statuses == {"cmd_one": "stopped", "cmd_two": "completed"}

        # A pre-upgrade writer appends without knowing how to maintain the new table.
        with monkeypatch.context() as legacy:
            legacy.setattr(_store_command_status, "record", lambda *args: None)
            session.add_note(
                "The background command cmd_one (one) exited with code 2 after 1s.\n"
                "Output: (none)\n"
                "The background command cmd_legacy (legacy) exited with code 0 after 1s."
            )
        delta = session.read_chat_history_snapshot(
            limit=1, after=baseline.after_cursor, include_command_statuses=True
        )
        assert delta.command_statuses == {"cmd_one": "failed", "cmd_legacy": "completed"}
        session.add_note("The background command cmd_one (one) exited with code 0 after 1s.")
        latest = session.read_chat_history_snapshot(limit=1, include_command_statuses=True)
        assert latest.command_statuses == {
            "cmd_one": "completed",
            "cmd_two": "completed",
            "cmd_legacy": "completed",
        }

    # Reopening makes old writers' outcomes as cheap to read as native ones.
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as recovered:
        with recovered.database.read() as connection:
            assert connection.execute("SELECT 1 FROM pending_command_statuses").fetchone() is None
        page = recovered.get(session.address).read_chat_history_snapshot(
            limit=1, include_command_statuses=True
        )
        assert page.command_statuses == latest.command_statuses


def test_subagent_reply_routing_upgrades_existing_sessions_once(
    tmp_path: Path, manager: ChatSessionManager
) -> None:
    old = manager.create("worker", session_id="old").address
    resumed = manager.create("worker", session_id="resumed").address
    plain = manager.create("worker", session_id="plain").address
    for address in (old, resumed, plain):
        metadata = {"subagent_taken_over_at": "2026-10-12T09:00:00+00:00", "future": {"keep": True}}
        if address != plain:
            metadata["subagent_parent"] = {
                "id": address.session_id,
                "agent_id": "lead",
                "session_id": "parent",
            }
        if address == resumed:
            metadata["subagent_reply_target"] = "parent"
        manager.set_metadata(address, metadata)
    manager.close()
    # Simulate the previous schema and unapplied migration, then use normal open.
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        connection.execute("ALTER TABLE entries DROP COLUMN subagent_reply_target")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0003_subagent_reply_targets'"
        )
        connection.commit()
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        assert manager.get_metadata(old)["subagent_reply_target"] == "user"
        assert manager.get_metadata(old)["future"] == {"keep": True}
        assert manager.get_metadata(resumed)["subagent_reply_target"] == "parent"
        assert "subagent_reply_target" not in manager.get_metadata(plain)
        session = manager.get(old)
        session.append_many([ChatMessage.user("Resume")], subagent_reply_target="parent")
        session.append(ChatMessage.assistant(model="fixture", content="Report"))
        assert session.load()[-1].subagent_reply_target == "parent"
    finally:
        manager.close()
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        assert manager.get_metadata(old)["subagent_reply_target"] == "parent"
        assert manager.get(old).load()[-1].subagent_reply_target == "parent"
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_restore_provenance_adopts_only_unambiguous_legacy_parent_generations(
    tmp_path: Path,
    manager: ChatSessionManager,
) -> None:
    unique = manager.create("coder", session_id="unique").address
    reused = manager.create("coder", session_id="reused").address
    children = []
    for parent in (unique, reused):
        child = manager.create("worker", session_id=parent.session_id).address
        manager.set_metadata(
            child, {"subagent_parent": {"agent_id": "coder", "session_id": parent.session_id}}
        )
        children.append(child)
    unique_entry = await manager.archive(unique)
    reused_entry = await manager.archive(reused)
    manager.create("coder", session_id="reused")
    manager.close()
    # Simulate the previous additive schema; normal open must reconcile it.
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        connection.execute("DROP INDEX sessions_by_parent_generation")
        connection.execute("DROP INDEX sessions_by_unproven_parent")
        connection.execute("ALTER TABLE sessions DROP COLUMN subagent_parent_generation_id")
        connection.execute("DROP TABLE session_working_project_archives")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0004_restore_provenance'"
        )
        connection.commit()
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        ledger = manager.archive_ledger
        ledger.begin_restore(unique_entry.entry_id, {"target_id": "unique-restored"})
        ledger.commit_restore(unique_entry.entry_key, session_id="unique-restored")
        ledger.begin_restore(reused_entry.entry_id, {"target_id": "reused-restored"})
        ledger.commit_restore(reused_entry.entry_key, session_id="reused-restored")
        assert manager.subagent_children(_address("unique-restored")) == [children[0]]
        assert manager.subagent_children(_address("reused-restored")) == []
        assert manager.subagent_children(reused) == [children[1]]
        # Editing another field cannot silently identify an ambiguous legacy link.
        manager.mutate_metadata(
            children[1], lambda metadata: metadata.update(title="Still ambiguous")
        )
    finally:
        manager.close()
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        assert manager.subagent_children(_address("unique-restored")) == [children[0]]
        assert manager.subagent_children(reused) == [children[1]]
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_temporary_origins_upgrade_retains_only_proven_self_delegations(
    tmp_path: Path,
    manager: ChatSessionManager,
) -> None:
    scope = {"owner_name": "fixture", "group_id": "group"}
    with closing(manager):
        for agent, config in (("tmp", {}), ("real", {"identity_agent": "real"})):
            manager.create_bound_temporary_session(
                SessionAddress(None, agent, "root"), **scope, participant_id=agent, config=config
            )
            for parent, child in (("root", "child"), ("child", "grandchild")):
                manager.create(
                    agent,
                    child,
                    metadata={"subagent_parent": {"agent_id": agent, "session_id": parent}},
                )
        await manager.archive_temporary_group(**scope, reason="extension")
        manager.create("tmp", "root")
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        connection.execute("DROP TABLE temporary_session_origins")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0032_temporary_session_origins'"
        )
        connection.commit()
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager:
        ledger = manager.archive_ledger
        (entry,) = ledger.page(ArchiveEntryFilter()).entries
        ledger.begin_purge(entry.entry_id)
        while ledger.purge_next_session(entry.entry_key):
            pass
        ledger.finish_purge(entry.entry_key)
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager:
        assert manager.exists(SessionAddress(None, "tmp", "grandchild"))
        assert set(manager.list_addresses(exclude_owner_managed=True)) == {
            SessionAddress(None, "tmp", "root"),
            SessionAddress(None, "real", "child"),
            SessionAddress(None, "real", "grandchild"),
        }


@pytest.mark.asyncio
async def test_review_lineage_upgrade_captures_proven_sources_and_survives_moves(
    tmp_path: Path,
    manager: ChatSessionManager,
) -> None:
    source = manager.create("coder", session_id="source").address
    review = (await manager.fork(source, run_kind=RunKind.MEMORY_REFLECTION)).address
    elsewhere = (
        await manager.fork(source, target_agent_id="other", run_kind=RunKind.MEMORY_REFLECTION)
    ).address
    manager.close()
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        connection.execute("DROP TABLE session_review_forks")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0006_review_lineage'"
        )
        connection.commit()
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    moved = SessionAddress("project", "new-agent", source.session_id)
    try:
        assert manager.review_forks(source) == (review,)
        await manager.move(source, moved)
        manager.create(source.agent_id, session_id=source.session_id)
        assert manager.review_forks(source) == ()
    finally:
        manager.close()
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        assert manager.review_forks(moved) == (review,)
        manager.delete(moved)
        assert not manager.exists(review)
        assert manager.exists(elsewhere)
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_attachment_delivery_survives_fork_migration_and_source_deletion(
    tmp_path: Path, manager: ChatSessionManager
):
    source = manager.create("coder", "source")
    child = await manager.fork(source.address)
    grandchild = await manager.fork(child.address)
    other = await manager.fork(source.address, target_agent_id="other")
    manager.close()
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        connection.execute("ALTER TABLE sessions DROP COLUMN full_access_attachment_scope")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0021_attachment_delivery_scopes'"
        )
        connection.commit()
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:

        async def delivery(address: SessionAddress) -> str | None:
            return await manager.get(address).attachment_delivery_id(full_access=True)

        initial = await delivery(source.address)
        assert initial is not None
        assert await delivery(child.address) == await delivery(grandchild.address) == initial
        assert await delivery(other.address) != initial
        manager.delete(source.address)
        assert await delivery(child.address) == initial
        replacement = manager.create("coder", "source")
        assert await delivery(replacement.address) != initial
        moved = await manager.move(child.address, SessionAddress(None, "other", "moved"))
        assert await delivery(moved.address) != initial
        assert await delivery(grandchild.address) == initial
        assert await delivery((await manager.fork(grandchild.address)).address) == initial
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_usage_upgrade_keeps_own_spend_separate_from_frozen_run_usage(
    tmp_path: Path, manager: ChatSessionManager
) -> None:
    source = manager.create("coder", "source").start_run("running")
    source.append(
        ChatMessage.assistant(
            model="test",
            content="measured",
            usage={
                "input_tokens": 1_000_000_010,
                "request_token_parts": {"input_tokens": [1_000_000_000, 10]},
                "speed": {"first_token_ms": 35},
            },
        )
    )
    side = await manager.fork(source.address, side_chat_note="Frozen")
    source.append(ChatMessage.assistant(model="test", content="later", usage={"input_tokens": 3}))
    manager.close()

    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        connection.execute("DROP TRIGGER usage_step_added")
        connection.execute("DROP TRIGGER usage_step_superseded")
        connection.execute("DROP TABLE session_usage_totals")
        connection.execute("DROP TABLE run_usage_totals")
        connection.execute("DROP TABLE assistant_output_samples")
        # Summing two such unproven legacy values would overflow SQLite.
        connection.execute("UPDATE assistant_entries SET cache_read_tokens = 9223372036854775807")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name = 'sessions.0033_usage_totals'"
        )
        connection.commit()

    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as reopened:
        current = reopened.get(source.address).read_chat_history_snapshot(limit=1)
        frozen = reopened.get(side.address).read_chat_history_snapshot(limit=1)
        assert current.session_usage["input_tokens"] == 1_000_000_013
        assert current.session_usage["cache_read_tokens"] == 0
        assert current.run_usage == current.session_usage
        assert frozen.session_usage["input_tokens"] == 0
        assert frozen.run_usage and frozen.run_usage["input_tokens"] == 1_000_000_010
        assert frozen.output_latency and frozen.output_latency["first_token_ms"] == 35
        child = reopened.get(side.address)
        child.append(ChatMessage.assistant(model="test", content="new", usage={"input_tokens": 7}))
        assert child.read_chat_history_snapshot(limit=1).session_usage["input_tokens"] == 7


@pytest.mark.asyncio
async def test_notification_migration_preserves_only_the_known_latest_read_state(
    tmp_path: Path, manager: ChatSessionManager
):
    from core.runs import Run

    session = manager.create("coder")
    for run_id in ("older", "latest"):
        run = Run(run_id=run_id, agent_id="coder", session_id=session.id)
        await manager.start_run(run)
        await manager.finish_run(
            run,
            "completed",
            {
                "timing": {
                    "started_at": "2026-10-24T10:00:00Z",
                    "completed_at": "2026-10-24T10:00:01Z",
                    "duration_ms": 1000,
                }
            },
            completion_reason=None,
        )
    address = session.address
    manager.close()
    with sqlite3.connect(tmp_path / "sessions.db") as db:
        db.execute("DELETE FROM run_notifications")
        db.execute("DELETE FROM kernel_migrations WHERE name = 'sessions.0008_run_notifications'")
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        summary = manager.summary(address)
        assert summary is not None
        assert summary["local_unread_count"] == 1
        assert summary["unread_run_id"] == "latest"
        manager.notifications.mark_read(address, ["latest"])
        summary = manager.summary(address)
        assert summary is not None
        assert summary["local_unread_count"] == 0
    finally:
        manager.close()
