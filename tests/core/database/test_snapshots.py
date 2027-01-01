"""Data snapshots: capture, strict manifests, per-member verification and retention."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import sqlite3
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from itertools import count
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from core.database import (
    ANCHOR_CAPTURE,
    TRAILING_CAPTURE,
    Database,
    DatabaseFormatError,
    DatabaseSchemaMismatchError,
    DatabaseUnavailableError,
    MemberFrozenError,
    Migration,
    SnapshotBarrier,
    SnapshotFacts,
    capture_update_checkpoint,
    create_data_snapshot,
    data_store_status,
    list_data_snapshots,
    open_database,
    open_offline_database,
    read_incident,
    read_marker,
    read_snapshot_health,
    remove_interrupted_staging,
    required_journal_mode,
    restore_data_snapshot,
    snapshot_root,
    snapshot_summaries,
    unregister_database,
)
from core.database import config_backups as config_backups_module
from core.database import snapshots as snapshots_module
from core.database.marker import begin_maintenance, operation_lock
from core.database.snapshot_barrier import CAPTURE_ATTEMPTS, capture_members
from core.database.snapshots import SNAPSHOT_HEALTH_FILE_NAME, SNAPSHOT_MANIFEST_NAME
from core.database.update_rollback import finalize_update_snapshot
from core.json_documents import document_change
from tests.core.database.database_test_support import (
    NOTES_FACTS,
    NOTES_SCHEMA_SQL,
    add_note,
    add_notes,
    frozen_members,
    manifest_payload,
    note_bodies,
    note_count,
    notes_spec,
    pin_journal_mode,
    raw_execute,
    rewrite_manifest,
    rewrite_marker,
    snapshot_with_notes,
    stored_bodies,
    write_document,
)
from tests.directory_links import link_directory


def _specs(data_dir: Path) -> dict[str, Any]:
    return {"notes": notes_spec(data_dir), "tasks": notes_spec(data_dir, name="tasks")}


def _status_snapshot_ids(data_dir: Path) -> list[str]:
    """The snapshots the status lists from their manifests, without rehashing."""
    return [item["snapshot_id"] for item in data_store_status(data_dir)["snapshots"]]


@pytest.mark.parametrize("kind", ["snapshot", "configuration"])
def test_a_capture_rechecks_maintenance_after_waiting_for_the_operation_lock(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    open_database(notes_spec(data_dir)).close()
    module = snapshots_module if kind == "snapshot" else config_backups_module
    acquire = module.acquire_operation_lock

    def interrupted_ahead_of_capture(*args: Any, **kwargs: Any) -> Any:
        begin_maintenance(data_dir, "config restore interrupted")
        return acquire(*args, **kwargs)

    monkeypatch.setattr(module, "acquire_operation_lock", interrupted_ahead_of_capture)
    capture = (
        create_data_snapshot if kind == "snapshot" else config_backups_module.capture_config_backup
    )
    with pytest.raises(DatabaseFormatError):
        capture(data_dir, reason="test")


@pytest.mark.parametrize("held_directory", [False, True])
def test_a_snapshot_captures_every_registered_database_as_one_standalone_member_each(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_directory: bool
) -> None:
    tasks = open_database(notes_spec(data_dir, name="tasks"))
    add_note(tasks, "closed while the snapshot runs")
    tasks.close()
    notes = open_database(notes_spec(data_dir))
    failures: list[Path] = []
    if held_directory:
        real_replace = os.replace

        def replace(source, target):
            if Path(source).is_dir() and not failures:
                failures.append(source)
                error = PermissionError("temporarily held directory")
                error.winerror = 32
                raise error
            real_replace(source, target)

        monkeypatch.setattr("core.utils.atomic.os.replace", replace)
        monkeypatch.setattr("core.utils.atomic._sleep", lambda _: None)
    try:
        add_note(notes, "open during the snapshot")
        snapshot = create_data_snapshot(
            data_dir,
            reason="test",
            databases=(notes,),
            specs=(notes_spec(data_dir, name="tasks"),),
        )
    finally:
        notes.close()

    assert snapshot is not None
    assert b"\r" not in (snapshot / "manifest.json").read_bytes()
    assert len(failures) == int(held_directory)
    assert sorted(path.name for path in snapshot.iterdir()) == [
        "manifest.json",
        "notes.db",
        "tasks.db",
    ]
    payload = manifest_payload(snapshot)
    assert set(payload) == {
        "manifest_version",
        "snapshot_id",
        "reason",
        "created_at",
        "capture_sequence",
        "vbot_version",
        "sqlite_version",
        "sqlite_source_id",
        "members",
        "documents",
        "complete",
    }
    assert payload["documents"] == {}
    assert set(payload["members"]) == {"notes", "tasks"}
    member = payload["members"]["notes"]
    assert set(member) == {
        "file",
        "database_id",
        "application_id",
        "format_generation",
        "file_size",
        "sha256",
        "integrity",
        "foreign_key_check",
        "migrations",
        "facts",
    }
    marker = read_marker(data_dir)
    assert marker is not None
    assert member["database_id"] == marker.databases["notes"].database_id
    assert member["facts"] == {"note_count": 1}
    assert payload["members"]["tasks"]["facts"] == {"note_count": 1}
    assert list_data_snapshots(data_dir, specs=_specs(data_dir)) == [snapshot]
    assert read_snapshot_health(data_dir)["state"] == "healthy"
    summary = snapshot_summaries(data_dir)[0]
    assert summary["snapshot_id"] == snapshot.name
    assert "open during the snapshot" not in json.dumps(summary)
    # Each member copy opens on its own, outside any data directory.
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    (copy_dir / "notes.db").write_bytes((snapshot / "notes.db").read_bytes())
    copy = open_offline_database(notes_spec(copy_dir))
    try:
        assert note_bodies(copy) == ["open during the snapshot"]
    finally:
        copy.close()


def _write_without_patience(database: Database) -> None:
    # A write that meets a lock held by the copy fails at once as busy.
    database.write(
        lambda connection: connection.execute("INSERT INTO notes (body) VALUES ('overlap')"),
        patience_s=0.0,
    )


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
def test_an_online_snapshot_is_one_consistent_copy_while_another_thread_keeps_writing(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, journal_mode: str
) -> None:
    pin_journal_mode(monkeypatch, journal_mode)
    # SQLite lock waits fail at once, so only a write that never meets one can succeed.
    monkeypatch.setattr("core.database._runtime.BUSY_TIMEOUT_MS", 0)
    # The anchor, like the Session database, keeps taking writes while it is copied.
    database = open_database(notes_spec(data_dir, snapshot_capture=ANCHOR_CAPTURE))
    writer = ThreadPoolExecutor(max_workers=2)
    overlapping: list[Future[None]] = []
    committed_during_copy: list[bool] = []
    try:
        add_notes(database, 5000)  # Enough rows for several progress polls of the copy.
        assert database.wal_active() is (journal_mode == "wal")
        idle_connections = database.live_connection_count()

        def write_during_the_copy() -> bool:
            # The copy reads through its own connection beside this database's.
            if database.live_connection_count() > idle_connections and not overlapping:
                # A rollback copy must not hold the runtime's writer lock and
                # make unrelated readers wait until the whole copy finishes.
                assert writer.submit(note_count, database).result(timeout=10) == 5000
                overlapping.append(writer.submit(_write_without_patience, database))
                try:
                    # WAL commits alongside the copy. Rollback commits cannot,
                    # and zero patience must refuse immediately instead of
                    # waiting behind the entire copy on a Python lock.
                    overlapping[0].result(timeout=10)
                    committed_during_copy.append(True)
                except DatabaseUnavailableError:
                    committed_during_copy.append(False)
            return False

        published = create_data_snapshot(
            data_dir, reason="test", databases=(database,), cancelled=write_during_the_copy
        )
        assert overlapping, "the copy never polled while it was reading"
        if journal_mode == "delete":
            with pytest.raises(DatabaseUnavailableError):
                overlapping[0].result(timeout=10.0)
            _write_without_patience(database)
        else:
            overlapping[0].result(timeout=10.0)
        assert note_count(database) == 5001
    finally:
        writer.shutdown(wait=True)
        database.close()

    assert committed_during_copy == [journal_mode == "wal"]
    assert isinstance(published, Path), read_snapshot_health(data_dir)
    assert list_data_snapshots(data_dir) == [published]
    # A standalone rollback-journal copy of one instant, without sidecars.
    assert {path.name for path in published.iterdir()} == {"notes.db", SNAPSHOT_MANIFEST_NAME}
    assert manifest_payload(published)["members"]["notes"]["facts"] == {"note_count": 5000}


@pytest.mark.asyncio
async def test_a_capture_waits_for_compound_mutations_in_flight_and_holds_off_new_ones() -> None:
    barrier = SnapshotBarrier()
    order: list[str] = []
    mutating, capture_waiting, finish_mutation = Event(), Event(), Event()
    captured, finish_capture = Event(), Event()

    def mutation() -> None:
        with barrier.compound_mutation():
            mutating.set()
            assert finish_mutation.wait(10.0)
            # A nested entry never waits on the capture that waits for this mutation.
            with barrier.compound_mutation():
                order.append("mutation")

    def still_waiting() -> bool:
        capture_waiting.set()  # consulted only while the capture waits
        return False

    def capture() -> None:
        with barrier.capture(cancelled=still_waiting) as held:
            assert held
            order.append("capture")
            captured.set()
            assert finish_capture.wait(10.0)

    async def new_mutation() -> None:
        async with barrier.compound_mutation_async():
            order.append("new mutation")

    with ThreadPoolExecutor(max_workers=2) as threads:
        in_flight = threads.submit(mutation)
        assert await asyncio.to_thread(mutating.wait, 10.0)
        capturing = threads.submit(capture)
        assert await asyncio.to_thread(capture_waiting.wait, 10.0)
        finish_mutation.set()
        assert await asyncio.to_thread(captured.wait, 10.0)
        arriving = asyncio.create_task(new_mutation())
        await asyncio.sleep(0)  # One loop turn: the new mutation runs up to its wait.
        assert not arriving.done()
        finish_capture.set()
        await arriving
        in_flight.result(timeout=10.0)
        capturing.result(timeout=10.0)
    assert order == ["mutation", "capture", "new mutation"]


@pytest.mark.parametrize("change", ["migration", "after_open"])
def test_reopening_a_database_holds_open_time_writes_during_a_snapshot(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    spec = notes_spec(data_dir)
    open_database(spec).close()

    def write_on_open(connection: sqlite3.Connection) -> None:
        connection.execute("INSERT INTO notes (body) VALUES ('on open')")

    spec = notes_spec(
        data_dir,
        migrations=(Migration("notes.open", apply=write_on_open),) if change == "migration" else (),
        after_open=write_on_open if change == "after_open" else None,
    )
    with ThreadPoolExecutor(max_workers=1) as threads:
        with frozen_members(data_dir, monkeypatch) as freeze:
            opening = threads.submit(open_database, spec)
            assert freeze.waiting.acquire(timeout=2)
            assert not opening.done()
            with sqlite3.connect(spec.path) as connection:
                assert connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 0
        database = opening.result(timeout=2)
        try:
            assert note_bodies(database) == ["on open"]
        finally:
            database.close()
    assert freeze.capture is not None and freeze.capture.attempts == 1


def test_a_capture_freezes_held_members_until_the_anchor_is_copied(data_dir: Path) -> None:
    notes = open_database(notes_spec(data_dir))
    journal = open_database(notes_spec(data_dir, name="journal", snapshot_capture=ANCHOR_CAPTURE))
    tally = open_database(notes_spec(data_dir, name="tally", snapshot_capture=TRAILING_CAPTURE))
    document = data_dir / "settings.json"
    inside, draining, late_ran = Event(), Event(), Event()
    order: list[str] = []
    late: list[Future[None]] = []

    def in_flight(connection: sqlite3.Connection) -> None:
        connection.execute("INSERT INTO notes (body) VALUES ('in flight')")
        inside.set()
        assert draining.wait(10.0)
        # A document change inside this held write is admitted at once, although
        # the capture already holds off new held changes and waits for this one.
        with document_change(document):
            document.write_text("{}", encoding="utf-8")

    def still_draining() -> bool:
        draining.set()  # consulted only while the capture waits for held changes
        return False

    def late_note(connection: sqlite3.Connection) -> None:
        late_ran.set()
        connection.execute("INSERT INTO notes (body) VALUES ('late')")

    def change_without_waiting() -> None:
        with document_change(document, wait=False):
            pytest.fail("a change that must not wait entered during the freeze")

    def copy_database(name: str) -> None:
        order.append(name)
        if name == "journal":
            late.append(threads.submit(notes.write, late_note))
            # The anchor keeps taking writes; the held member does not.
            threads.submit(add_note, journal, "live").result(timeout=10.0)
            assert not late_ran.is_set()
            # A change that must not wait is refused instead.
            with pytest.raises(MemberFrozenError):
                threads.submit(change_without_waiting).result(timeout=10.0)
            assert note_bodies(notes) == ["in flight"]

    try:
        with ThreadPoolExecutor(max_workers=4) as threads:
            writing = threads.submit(notes.write, in_flight)
            assert inside.wait(10.0)
            capture = threads.submit(
                capture_members,
                data_dir,
                {"tally": tally.spec, "journal": journal.spec, "notes": notes.spec},
                copy_database=copy_database,
                copy_documents=lambda: order.append("documents"),
                discard_copies=lambda: pytest.fail("no change entered during the freeze"),
                cancelled=still_draining,
            ).result(timeout=20.0)
            writing.result(timeout=10.0)
            late[0].result(timeout=10.0)
        assert capture is not None
        assert order == ["notes", "documents", "journal", "tally"]
        assert note_bodies(notes) == ["in flight", "late"]
        assert note_bodies(journal) == ["live"]
    finally:
        for database in (notes, journal, tally):
            database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("disturbed_attempts", [1, CAPTURE_ATTEMPTS])
async def test_a_capture_an_event_loop_write_disturbed_is_retried_a_bounded_number_of_times(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, disturbed_attempts: int
) -> None:
    notes = open_database(notes_spec(data_dir))
    real_backup = notes.backup
    copying: queue.Queue[Event] = queue.Queue()
    disturbed: list[Path] = []

    def backup(destination: Path, *, cancelled: Callable[[], bool] | None = None) -> bool:
        if len(disturbed) < disturbed_attempts:
            disturbed.append(destination)
            written = Event()
            copying.put(written)
            assert written.wait(10.0)
        return real_backup(destination, cancelled=cancelled)

    monkeypatch.setattr(notes, "backup", backup)
    try:
        taking = asyncio.ensure_future(
            asyncio.to_thread(create_data_snapshot, data_dir, reason="test", databases=(notes,))
        )
        for attempt in range(disturbed_attempts):
            written = await asyncio.to_thread(copying.get, timeout=10.0)
            # A held write on the Event Loop never waits, even while the members are frozen.
            add_note(notes, f"from the Event Loop {attempt}")
            written.set()
        published = await taking
        assert note_count(notes) == disturbed_attempts
    finally:
        notes.close()

    if disturbed_attempts < CAPTURE_ATTEMPTS:
        # The disturbed copies were discarded; the next attempt holds every write.
        assert isinstance(published, Path)
        assert manifest_payload(published)["members"]["notes"]["facts"] == {
            "note_count": disturbed_attempts
        }
        assert sorted(path.name for path in snapshot_root(data_dir).iterdir()) == sorted(
            [published.name, SNAPSHOT_HEALTH_FILE_NAME, "capture-sequence.json"]
        )
    else:
        assert published is None
        assert list_data_snapshots(data_dir) == []
        assert "retry the snapshot" in read_snapshot_health(data_dir)["reason"]


def test_an_online_snapshot_never_copies_inside_a_compound_mutation(data_dir: Path) -> None:
    barrier = SnapshotBarrier(capture_wait_seconds=0.0)
    database = open_database(notes_spec(data_dir))
    try:
        with barrier.compound_mutation():
            add_note(database, "renamed")
            halfway = create_data_snapshot(
                data_dir, reason="test", databases=(database,), barrier=barrier
            )
            write_document(data_dir, "agents/renamed/agent.json", '{"format_version": 1}\n')
        health = read_snapshot_health(data_dir)
        published = create_data_snapshot(
            data_dir, reason="test", databases=(database,), barrier=barrier
        )
    finally:
        database.close()

    # The attempt fails once the mutation outlasts the barrier's wait budget.
    assert halfway is None
    assert health["state"] == "degraded"
    assert health["reason"].startswith(DatabaseUnavailableError.__name__)
    assert isinstance(published, Path)
    manifest = manifest_payload(published)
    assert manifest["members"]["notes"]["facts"] == {"note_count": 1}
    assert list(manifest["documents"]) == ["agents/renamed/agent.json"]


@pytest.mark.parametrize(
    "change",
    [
        {"observed_at": "2026-09-01T10:00:00Z"},
        {"observed_at": 17},
        {"state": []},
        {"state": "degraded"},
    ],
)
def test_a_health_record_with_invalid_fields_is_malformed(
    data_dir: Path, change: dict[str, object]
) -> None:
    snapshot_with_notes(data_dir, "hello")
    health_path = snapshot_root(data_dir) / SNAPSHOT_HEALTH_FILE_NAME
    payload = json.loads(health_path.read_text(encoding="utf-8"))
    assert read_snapshot_health(data_dir) == payload
    if change == {"state": "degraded"}:
        del payload["reason"]
    health_path.write_text(json.dumps({**payload, **change}), encoding="utf-8")

    health = read_snapshot_health(data_dir)

    assert health["state"] == "degraded"
    assert health["observed_at"] is None


def test_a_snapshot_needs_a_reason_and_captures_nothing_without_a_registered_database(
    data_dir: Path,
) -> None:
    with pytest.raises(ValueError):
        create_data_snapshot(data_dir, reason=" ")
    assert create_data_snapshot(data_dir, reason="test") is None
    assert list_data_snapshots(data_dir) == []


@pytest.mark.parametrize("invalid_identity", [False, True])
def test_a_file_snapshot_copies_committed_wal_content_and_checks_the_marker(
    data_dir: Path, invalid_identity: bool
) -> None:
    if required_journal_mode(sqlite3.sqlite_version_info) != "wal":
        pytest.skip("This SQLite build cannot safely write WAL")
    database = open_database(notes_spec(data_dir))
    add_note(database, "retained")
    database.close()
    if invalid_identity:

        def foreign(payload: dict[str, Any]) -> None:
            payload["databases"]["notes"]["database_id"] = "0" * 32

        rewrite_marker(data_dir, foreign)
    with closing(sqlite3.connect(database.path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        # A committed relation unknown to the declaration remains in the WAL.
        writer.execute("CREATE TABLE snapshot_probe(value TEXT NOT NULL)")
        writer.execute("INSERT INTO snapshot_probe (value) VALUES ('committed in WAL')")
        writer.commit()
        snapshot = create_data_snapshot(data_dir, reason="update")
        if invalid_identity:
            assert snapshot is None
            assert list_data_snapshots(data_dir) == []
            assert read_snapshot_health(data_dir)["state"] == "degraded"
        else:
            assert snapshot is not None
            with closing(sqlite3.connect(snapshot / "notes.db")) as saved:
                assert saved.execute("SELECT value FROM snapshot_probe").fetchone() == (
                    "committed in WAL",
                )
        assert writer.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("name", "next_step"),
    [
        ("tasks", "starting vBot restores it from the newest verified data snapshot"),
        ("ext.demo.tasks", "`vbot data-store unregister ext.demo.tasks --yes` releases it"),
    ],
    ids=["core", "extension"],
)
def test_a_registered_database_that_is_missing_fails_the_snapshot_with_a_next_step(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, name: str, next_step: str
) -> None:
    retained = snapshot_with_notes(data_dir, "first")
    open_database(notes_spec(data_dir, name=name)).close()
    notes_spec(data_dir, name=name).path.unlink()
    # Retention would otherwise prune the retained copies of the missing database.
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 1)

    assert create_data_snapshot(data_dir, reason="test") is None
    health = read_snapshot_health(data_dir)
    assert health["state"] == "degraded"
    assert f"the registered {'Extension ' if name.startswith('ext.') else ''}database {name}" in (
        str(health["reason"])
    )
    assert next_step in str(health["reason"])
    assert list_data_snapshots(data_dir) == [retained]
    assert not [path for path in snapshot_root(data_dir).iterdir() if path.name.startswith(".")]
    status = data_store_status(data_dir)
    assert status["state"] == "unavailable"
    assert next_step in status["databases"][name]["reason"]


def test_an_older_vbot_restores_from_a_manifest_with_fields_a_newer_one_added(
    data_dir: Path,
) -> None:
    snapshot = snapshot_with_notes(data_dir, "retained")

    def newer(payload: dict[str, Any]) -> None:
        payload["compression"] = {"algorithm": "none", "levels": [0]}
        payload["members"]["notes"]["page_size"] = 4096

    rewrite_manifest(snapshot, newer)

    assert list_data_snapshots(data_dir, specs=_specs(data_dir)) == [snapshot]
    assert _status_snapshot_ids(data_dir) == [snapshot.name]
    notes_spec(data_dir).path.write_bytes(b"damaged")
    assert stored_bodies(notes_spec(data_dir)) == ["retained"]
    incident = read_incident(data_dir, "notes")
    assert incident is not None
    assert incident["restored_snapshot_id"] == snapshot.name


@pytest.mark.parametrize(
    "change",
    [
        lambda payload: payload.update(manifest_version=2),
        lambda payload: payload.update(manifest_version=1.0),
        lambda payload: payload.pop("reason"),
        lambda payload: payload["members"]["notes"].pop("facts"),
        # Valid ISO 8601, but a manifest is written canonical: anything else is damage.
        lambda payload: payload.update(created_at="2026-09-01T10:00:00Z"),
        lambda payload: payload.update(created_at="2026-09-01T12:00:00.000000+02:00"),
        lambda payload: payload.update(capture_sequence=True),
        lambda payload: payload.update(capture_sequence=0),
        lambda payload: payload.update(capture_sequence=None),
        lambda payload: payload.update(capture_sequence=2**63),
    ],
    ids=[
        "newer-version",
        "non-integer-version",
        "missing-field",
        "missing-member-field",
        "non-canonical-created-at",
        "offset-created-at",
        "boolean-sequence",
        "zero-sequence",
        "null-sequence",
        "oversized-sequence",
    ],
)
def test_a_newer_damaged_or_incomplete_manifest_is_not_a_snapshot(
    data_dir: Path, change: Callable[[dict[str, Any]], None]
) -> None:
    snapshot = snapshot_with_notes(data_dir, "retained")
    rewrite_manifest(snapshot, change)

    assert list_data_snapshots(data_dir) == []
    assert _status_snapshot_ids(data_dir) == []


def _member(field: str, value: object) -> Callable[[dict[str, Any]], None]:
    def change(payload: dict[str, Any]) -> None:
        if field == "fact":
            payload["members"]["notes"]["facts"]["note_count"] = value
        else:
            payload["members"]["notes"][field] = value

    return change


@pytest.mark.parametrize(
    "change",
    [
        _member("database_id", "0" * 32),
        _member("fact", 999),
        _member("sha256", "0" * 64),
        _member("file_size", 1),
        _member("migrations", ["notes.unknown"]),
    ],
    ids=["database-id", "fact", "sha256", "file-size", "migrations"],
)
def test_verification_rejects_manifest_database_disagreement(
    data_dir: Path, change: Callable[[dict[str, Any]], None]
) -> None:
    snapshot = snapshot_with_notes(data_dir, "retained")
    rewrite_manifest(snapshot, change)

    assert list_data_snapshots(data_dir, specs=_specs(data_dir)) == []
    assert snapshot_summaries(data_dir, specs=_specs(data_dir)) == []


def test_a_snapshot_of_another_data_directory_is_excluded(data_dir: Path) -> None:
    snapshot = snapshot_with_notes(data_dir, "retained")
    marker = read_marker(data_dir)
    assert marker is not None
    expected = {"notes": marker.databases["notes"].database_id}

    assert list_data_snapshots(data_dir, expected=expected) == [snapshot]
    assert list_data_snapshots(data_dir, expected={"notes": "f" * 32}) == []


def test_snapshot_ordering_and_retention_use_manifest_time_only_for_unnumbered_captures(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two captures by a previous version, in reverse timestamp order.
    newer = snapshot_with_notes(data_dir, "two")
    older = snapshot_with_notes(data_dir, "one")
    for snapshot, created_at in (
        (older, "2026-09-01T10:00:00.000000Z"),
        (newer, "2026-09-01T10:00:00.100000Z"),
    ):

        def stamp(payload: dict[str, Any], value: str = created_at) -> None:
            del payload["capture_sequence"]
            payload["created_at"] = value

        rewrite_manifest(snapshot, stamp)

    assert list_data_snapshots(data_dir) == [newer, older]
    assert _status_snapshot_ids(data_dir) == [newer.name, older.name]
    (snapshot_root(data_dir) / "capture-sequence.json").unlink()
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 2)
    past = "2000-01-01T00:00:00.000000Z"
    monkeypatch.setattr(snapshots_module, "utc_now_timestamp", lambda: past)
    published = snapshot_with_notes(data_dir, "three")
    assert manifest_payload(published)["capture_sequence"] == 1
    assert list_data_snapshots(data_dir) == [published, newer]
    assert _status_snapshot_ids(data_dir) == [published.name, newer.name]
    assert snapshot_summaries(data_dir)[0]["created_at"] == past
    assert older.exists() is False
    latest = snapshot_with_notes(data_dir, "four")
    assert manifest_payload(latest)["capture_sequence"] == 2
    assert list_data_snapshots(data_dir) == [latest, published]
    assert newer.exists() is False


@pytest.mark.parametrize("error_message", ["database is locked", "disk I/O error"])
def test_snapshot_verification_preserves_operational_failures(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, error_message: str
) -> None:
    snapshot = snapshot_with_notes(data_dir, "retained")

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError(error_message)

    monkeypatch.setattr(sqlite3, "connect", unavailable)
    with pytest.raises(DatabaseUnavailableError):
        list_data_snapshots(data_dir)
    assert snapshot.is_dir()


@pytest.mark.parametrize(
    ("failed_operation", "relative_path"),
    [
        ("lstat", "."),
        ("stat", SNAPSHOT_MANIFEST_NAME),
        ("read_text", SNAPSHOT_MANIFEST_NAME),
        ("open", "notes.db"),
    ],
)
def test_snapshot_verification_preserves_file_access_failures(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, failed_operation: str, relative_path: str
) -> None:
    snapshot = snapshot_with_notes(data_dir, "retained")
    target = snapshot / relative_path
    original = getattr(Path, failed_operation)

    def unavailable(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == target:
            raise PermissionError("injected inaccessible snapshot")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, failed_operation, unavailable)
    with pytest.raises(DatabaseUnavailableError):
        list_data_snapshots(data_dir)


def test_a_failed_or_cancelled_snapshot_keeps_the_previous_verified_snapshot(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    database = open_database(notes_spec(data_dir))
    try:
        add_note(database, "hello")
        first = create_data_snapshot(data_dir, reason="test", databases=(database,))
        assert first is not None
        cancelled = create_data_snapshot(
            data_dir, reason="test", databases=(database,), cancelled=lambda: True
        )
        assert cancelled is None
        assert read_snapshot_health(data_dir)["state"] == "healthy"

        def failing_backup(*_args: Any, **_kwargs: Any) -> bool:
            raise DatabaseUnavailableError("disk busy")

        with monkeypatch.context() as patched:
            patched.setattr(database, "backup", failing_backup)
            with caplog.at_level(logging.INFO, logger="vbot.database"):
                for _attempt in range(2):
                    assert (
                        create_data_snapshot(data_dir, reason="test", databases=(database,)) is None
                    )
            assert list_data_snapshots(data_dir) == [first]
            assert read_snapshot_health(data_dir)["state"] == "degraded"
            assert (
                data_store_status(data_dir, databases=(database,))["state"] == "snapshot_degraded"
            )
        # The degradation is a transition: a repeated failure does not log it again.
        assert [record.levelno for record in caplog.records] == [logging.WARNING]
        caplog.clear()

        def interrupt_cleanup(*_args: Any, **_kwargs: Any) -> None:
            raise KeyboardInterrupt

        with monkeypatch.context() as patched:
            patched.setattr(database, "backup", failing_backup)
            patched.setattr(snapshots_module, "remove_tree", interrupt_cleanup)
            with pytest.raises(KeyboardInterrupt):
                create_data_snapshot(data_dir, reason="test", databases=(database,))
        with operation_lock(data_dir, timeout=0.1):
            assert list_data_snapshots(data_dir) == [first]

        with caplog.at_level(logging.INFO, logger="vbot.database"):
            recovered = create_data_snapshot(data_dir, reason="test", databases=(database,))
        assert recovered is not None
        assert read_snapshot_health(data_dir)["state"] == "healthy"
        assert {record.levelno for record in caplog.records} == {logging.INFO}
        assert any("recovered" in record.getMessage() for record in caplog.records)
    finally:
        database.close()
    assert not [path for path in snapshot_root(data_dir).iterdir() if path.name.startswith(".")]


def test_retention_prunes_only_after_a_verified_publish(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 2)
    for index in range(4):
        snapshot_with_notes(data_dir, f"note {index}")

    assert len(list_data_snapshots(data_dir)) == 2


def test_update_retention_uses_capture_order_and_preserves_operator_policy(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_database(notes_spec(data_dir)).close()
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 2)
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_BYTES", 0)

    def publish(
        reason: str, second: int, *, update: bool = False, owner: str | None = None
    ) -> Path:
        monkeypatch.setattr(
            snapshots_module, "utc_now_timestamp", lambda: f"2026-09-01T10:00:{second:02}.000000Z"
        )
        snapshot = create_data_snapshot(
            data_dir, reason=reason, retain_as=owner, update_checkpoint=update
        )
        assert snapshot is not None
        return snapshot

    manual = publish("update upd_custom_reason", 2)
    oldest = publish("update upd_old", 5, update=True, owner="upd_old")

    # Older releases identified update-created copies through their capture evidence.
    def mark_legacy(payload: dict[str, Any]) -> None:
        del payload["update_checkpoint"]
        del payload["capture_sequence"]
        payload["source_layout"] = "a" * 64

    rewrite_manifest(oldest, mark_legacy)
    other_manual = publish("operator's backup", 4)
    reserve = publish("update upd_reserve", 3, update=True)
    newest = publish("update upd_new", 1, update=True)
    assert set(list_data_snapshots(data_dir)) == {oldest, manual, newest, other_manual, reserve}

    snapshots_module.release_snapshot_retention(data_dir, "upd_old")
    assert oldest.is_dir()
    final = publish("later operator backup", 6)
    assert set(list_data_snapshots(data_dir)) == {newest, reserve, other_manual, final}


def test_space_pressure_preserves_verified_update_reserve_and_raw_never_reclaims(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The clock moves backwards through every capture.
    seconds = count(59, -1)
    monkeypatch.setattr(
        snapshots_module,
        "utc_now_timestamp",
        lambda: f"2026-09-01T10:00:{next(seconds):02}.000000Z",
    )
    manual_old = snapshot_with_notes(data_dir, "old operator backup")
    reserve = create_data_snapshot(data_dir, reason="update upd_reserve", update_checkpoint=True)
    latest = create_data_snapshot(data_dir, reason="update upd_latest", update_checkpoint=True)
    assert reserve is not None and latest is not None
    manual_new = snapshot_with_notes(data_dir, "latest operator backup")
    usage = snapshots_module.shutil.disk_usage
    monkeypatch.setattr(
        snapshots_module.shutil, "disk_usage", lambda path: usage(path)._replace(free=0)
    )

    with operation_lock(data_dir):
        assert not snapshots_module._make_room(data_dir, 0, reclaim=False, space_at=data_dir)
    assert set(list_data_snapshots(data_dir)) == {manual_old, reserve, latest, manual_new}

    assert create_data_snapshot(data_dir, reason="disk full") is None
    assert set(list_data_snapshots(data_dir)) == {reserve, latest, manual_new}


def test_named_retention_survives_count_and_disk_pressure_until_released(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_database(notes_spec(data_dir)).close()
    retained = create_data_snapshot(data_dir, reason="update", retain_as="upd_kept")
    assert retained is not None
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 1)
    pending = capture_update_checkpoint(data_dir, operation_id="upd_pending")
    assert pending is not None and pending.raw
    newest = snapshot_with_notes(data_dir, "new data")
    assert set(list_data_snapshots(data_dir)) == {retained, newest}
    # The claim fills the operator quota. Publishing an older update must
    # still leave the newest capture available for automatic recovery.
    finalize_update_snapshot(data_dir, pending)
    update = snapshot_root(data_dir) / pending.snapshot_id
    assert list_data_snapshots(data_dir) == [newest, update, retained]
    real_usage = snapshots_module.shutil.disk_usage
    with monkeypatch.context() as patched:
        patched.setattr(
            snapshots_module.shutil,
            "disk_usage",
            lambda path: real_usage(path)._replace(free=0),
        )
        assert create_data_snapshot(data_dir, reason="disk full") is None
    assert retained.is_dir() and newest.is_dir()
    snapshots_module.release_snapshot_retention(data_dir, "upd_kept")
    final = snapshot_with_notes(data_dir, "released")
    assert list_data_snapshots(data_dir) == [final, update]


@pytest.mark.parametrize(
    "payload",
    ["{broken", "[" * 20000 + "0" + "]" * 20000, '{"format_version":true,"owners":{}}', None],
    ids=["syntax", "depth", "boolean-version", "missing-link-target"],
)
def test_unreadable_retention_refuses_snapshot_cleanup(data_dir: Path, payload: str | None) -> None:
    retained = snapshot_with_notes(data_dir, "kept")
    path = snapshot_root(data_dir) / "retention.json"
    if payload is None:
        target = data_dir / "removed"
        target.mkdir()
        link_directory(path, target)
        target.rmdir()
    else:
        path.write_text(payload, encoding="utf-8")
    assert create_data_snapshot(data_dir, reason="cannot prove retention") is None
    assert retained.is_dir()
    assert read_snapshot_health(data_dir)["state"] == "degraded"


def test_new_retention_claims_cannot_make_existing_claims_unreadable(data_dir: Path) -> None:
    retained = snapshot_with_notes(data_dir, "kept")
    path = snapshot_root(data_dir) / "retention.json"
    # A newer version's unknown field leaves room for the old claim only.
    record = {"format_version": 1, "owners": {"previous": retained.name}, "future": ""}
    capacity = 64 * 1024 - len(json.dumps(record, indent=2)) - 1
    record["future"] = "\u00e9" * (capacity // 2)
    original = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode()
    path.write_bytes(original)

    assert create_data_snapshot(data_dir, reason="update", retain_as="another") is None
    assert path.read_bytes() == original
    assert create_data_snapshot(data_dir, reason="operator") is not None
    assert retained.is_dir()


def test_publishing_never_reads_the_retained_snapshots_again(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    retained = snapshot_with_notes(data_dir, "hello")
    member = retained / "notes.db"
    real_open = Path.open
    real_connect = sqlite3.connect

    def unreadable(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == member:
            raise PermissionError("injected unreadable retained member")
        return real_open(path, *args, **kwargs)

    def unconnectable(database: Any, *args: Any, **kwargs: Any) -> Any:
        if retained.name in str(database):
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(database, *args, **kwargs)

    # Retention works from manifests and file sizes: multi-GB copies are never rehashed.
    with monkeypatch.context() as patched:
        patched.setattr(Path, "open", unreadable)
        patched.setattr(sqlite3, "connect", unconnectable)
        published = snapshot_with_notes(data_dir, "again")
        assert read_snapshot_health(data_dir)["state"] == "healthy"
        # Full verification would have read it.
        with pytest.raises(DatabaseUnavailableError):
            list_data_snapshots(data_dir)

    assert list_data_snapshots(data_dir) == [published, retained]


def test_retention_always_keeps_the_just_published_snapshot(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = snapshot_with_notes(data_dir, "hello")
    rewrite_manifest(
        first, lambda payload: payload.update(created_at="2099-01-01T00:00:00.000000Z")
    )
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 1)

    published = snapshot_with_notes(data_dir, "again")

    assert published.is_dir()
    assert first.exists() is False
    assert list_data_snapshots(data_dir) == [published]


def test_retention_enforces_the_byte_limit_around_the_published_snapshot(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = snapshot_with_notes(data_dir, "hello")
    snapshot_size = (first / "notes.db").stat().st_size
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_BYTES", snapshot_size * 2)

    snapshot_with_notes(data_dir)
    published = snapshot_with_notes(data_dir)

    retained = list_data_snapshots(data_dir)
    assert published in retained
    assert len(retained) == 2
    assert sum((path / "notes.db").stat().st_size for path in retained) <= snapshot_size * 2

    # A history that outgrows the budget still keeps the minimum number of snapshots.
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_BYTES", snapshot_size)
    newest = snapshot_with_notes(data_dir)

    assert list_data_snapshots(data_dir) == [newest, published]


def test_a_full_disk_removes_killed_copies_then_the_oldest_snapshots_but_keeps_the_newest(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    oldest = snapshot_with_notes(data_dir, "one")
    middle = snapshot_with_notes(data_dir, "two")
    real_disk_usage = snapshots_module.shutil.disk_usage
    # The copies of a killed snapshot give way first, so every verified snapshot stays.
    killed = snapshot_root(data_dir) / ".20260101T000000Z-deadbeef.4242.partial"
    killed.mkdir()
    (killed / "notes.db").write_bytes(b"copy")

    def room_once_the_killed_copies_are_gone(path: Any) -> Any:
        usage = real_disk_usage(path)
        return usage._replace(free=0 if killed.exists() else usage.free)

    with monkeypatch.context() as patched:
        patched.setattr(snapshots_module.shutil, "disk_usage", room_once_the_killed_copies_are_gone)
        newest = snapshot_with_notes(data_dir, "three")
    assert not killed.exists()
    assert list_data_snapshots(data_dir) == [newest, middle, oldest]

    def room_once_one_snapshot_is_left(path: Any) -> Any:
        usage = real_disk_usage(path)
        published = [
            child
            for child in snapshot_root(data_dir).iterdir()
            if child.is_dir() and not child.name.startswith(".")
        ]
        free = usage.free if len(published) <= 1 else 0
        return usage._replace(free=free)

    monkeypatch.setattr(snapshots_module.shutil, "disk_usage", room_once_one_snapshot_is_left)
    with caplog.at_level(logging.INFO, logger="vbot.database"):
        published = snapshot_with_notes(data_dir, "four")

    assert not oldest.exists() and not middle.exists()
    assert list_data_snapshots(data_dir) == [published, newest]
    assert f"snapshots={oldest.name},{middle.name}" in caplog.text

    # Without anything left to give way the snapshot fails instead.
    monkeypatch.setattr(
        snapshots_module.shutil,
        "disk_usage",
        lambda path: real_disk_usage(path)._replace(free=0),
    )
    assert create_data_snapshot(data_dir, reason="test") is None
    assert read_snapshot_health(data_dir)["reason"] == "insufficient snapshot reserve"
    assert list_data_snapshots(data_dir) == [published]

    # Later copies with matching sizes can be incomplete recovery points.
    # Losing the last good one would leave nothing to restore on failure.
    with monkeypatch.context() as space:
        space.setattr(snapshots_module.shutil, "disk_usage", real_disk_usage)
        write_document(data_dir, "settings.json", '{"theme":"dark"}')
        damaged_db = snapshot_with_notes(data_dir, "five")
        damaged_json = snapshot_with_notes(data_dir, "six")
    raw_execute(damaged_db / "notes.db", "UPDATE notes SET body = 'oops' WHERE body = 'five'")
    write_document(damaged_json / "documents", "settings.json", '{"theme":"lite"}')
    assert _status_snapshot_ids(data_dir) == [damaged_json.name, damaged_db.name, published.name]
    assert create_data_snapshot(data_dir, reason="full disk") is None
    assert list_data_snapshots(data_dir) == [published]


def test_space_pressure_keeps_a_copy_the_current_registration_can_restore(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "ext.demo.notes"
    original = snapshot_with_notes(data_dir, "original", name=name)
    unregister_database(data_dir, name)
    replacement = snapshot_with_notes(data_dir, "replacement", name=name)
    unregister_database(data_dir, name)
    restore_data_snapshot(data_dir, original)
    with pytest.raises(DatabaseFormatError):
        restore_data_snapshot(data_dir, replacement, check_only=True)

    usage = snapshots_module.shutil.disk_usage(data_dir)
    monkeypatch.setattr(snapshots_module.shutil, "disk_usage", lambda path: usage._replace(free=0))
    assert create_data_snapshot(data_dir, reason="full disk") is None
    assert restore_data_snapshot(data_dir, original, check_only=True).databases == (name,)


def test_only_the_staging_of_interrupted_attempts_is_removed(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    published = snapshot_with_notes(data_dir, "hello")
    hex_id = "0123456789abcdef" * 2
    # The names a killed snapshot, restore or database creation leaves, as older
    # vBot versions leave them too.
    killed_snapshot = snapshot_root(data_dir) / ".20260101T000000Z-deadbeef.4242.partial"
    staging = [
        killed_snapshot / "notes.db",
        data_dir / f".notes.db.restore.{hex_id}.tmp",
        data_dir / f".notes.db.{hex_id}.creating",
        data_dir / f".notes.db.{hex_id}.creating-journal",
        data_dir / "extension-data" / "mcp" / f".catalog.db.restore.{hex_id}.tmp",
        data_dir / "agents" / "a1" / f".agent.json.restore.{hex_id}.tmp",
    ]
    # A disposable database's creation and an Extension's own file only look alike.
    others = [
        data_dir / "statistics" / f".statistics.db.{hex_id}.creating",
        data_dir / "extension-data" / "mcp" / f".cache.json.restore.{hex_id}.tmp",
    ]
    for path in (*staging, *others):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"left behind")

    with caplog.at_level(logging.INFO, logger="vbot.database"):
        remove_interrupted_staging(data_dir)

    assert not killed_snapshot.exists()
    assert [path for path in staging if path.exists()] == []
    assert [path for path in others if not path.exists()] == []
    assert list_data_snapshots(data_dir) == [published]
    assert "Removed staging left by interrupted data-store operations" in caplog.text


@pytest.mark.parametrize("payload", ["{", "1" * 5000], ids=["syntax", "oversized-integer"])
def test_retention_leaves_malformed_directories_untouched(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    malformed = snapshot_root(data_dir) / "20260101T000000Z-deadbeef"
    malformed.mkdir(parents=True)
    (malformed / SNAPSHOT_MANIFEST_NAME).write_text(payload, encoding="utf-8")
    (malformed / "notes.db").write_bytes(b"evidence")
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 1)

    published = snapshot_with_notes(data_dir, "hello")

    assert published.is_dir()
    assert list_data_snapshots(data_dir) == [published]
    notes_spec(data_dir).path.write_bytes(b"damaged")
    assert stored_bodies(notes_spec(data_dir)) == ["hello"]
    assert (malformed / "notes.db").read_bytes() == b"evidence"


def test_a_restore_takes_the_newest_snapshot_whose_own_member_verifies(
    data_dir: Path, deny_access: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    older = snapshot_with_notes(data_dir, "one")
    open_database(notes_spec(data_dir, name="tasks")).close()
    newer = snapshot_with_notes(data_dir, "two")
    # A clock adjustment made the older copy look newer.
    rewrite_manifest(
        older, lambda payload: payload.update(created_at="2026-09-01T10:00:01.000000Z")
    )
    rewrite_manifest(
        newer, lambda payload: payload.update(created_at="2026-09-01T10:00:00.000000Z")
    )
    # Only the newer snapshot holds a tasks member.
    notes_spec(data_dir, name="tasks").path.write_bytes(b"damaged")
    assert stored_bodies(notes_spec(data_dir, name="tasks")) == []
    tasks_incident = read_incident(data_dir, "tasks")
    assert tasks_incident is not None
    assert tasks_incident["restored_snapshot_id"] == newer.name
    # Damage to one member hides the whole snapshot but leaves its other member usable.
    (newer / "tasks.db").write_bytes(b"damaged")
    assert list_data_snapshots(data_dir) == [older]

    notes_spec(data_dir).path.write_bytes(b"damaged")

    # An inaccessible newer copy does not authorize falling back to older data.
    deny_access(newer / "notes.db")
    with pytest.raises(DatabaseUnavailableError):
        open_database(notes_spec(data_dir))
    assert notes_spec(data_dir).path.read_bytes() == b"damaged"
    monkeypatch.undo()
    # Once the newest copy verifies, an inaccessible older one is irrelevant.
    deny_access(older / "notes.db")
    assert stored_bodies(notes_spec(data_dir)) == ["one", "two"]
    incident = read_incident(data_dir, "notes")
    assert incident is not None
    assert incident["restored_snapshot_id"] == newer.name


def test_an_older_member_is_verified_only_against_the_facts_it_recorded(data_dir: Path) -> None:
    snapshot = snapshot_with_notes(data_dir, "saved")
    # A later vBot adds a table and a fact over it; the older member lacks both.
    grown = notes_spec(
        data_dir,
        schema_sql=NOTES_SCHEMA_SQL + "\nCREATE TABLE labels (label TEXT PRIMARY KEY) STRICT;",
        snapshot_facts=SnapshotFacts(
            {**NOTES_FACTS.queries, "label_count": "SELECT COUNT(*) FROM labels"}
        ),
    )
    grown.path.write_bytes(b"damaged")

    assert stored_bodies(grown) == ["saved"]
    incident = read_incident(data_dir, "notes")
    assert incident is not None
    assert incident["restored_snapshot_id"] == snapshot.name


@pytest.mark.parametrize(
    "query",
    [
        "SELECT COUNT(*) FROM missing",
        "SELECT -1",
        "SELECT 'invalid'",
        "SELECT 1 UNION ALL SELECT 2",
    ],
)
def test_a_recorded_fact_this_vbot_cannot_compute_is_a_schema_mismatch(
    data_dir: Path, query: str
) -> None:
    snapshot = snapshot_with_notes(data_dir, "saved")
    changed = notes_spec(data_dir, snapshot_facts=SnapshotFacts({"note_count": query}))

    assert create_data_snapshot(data_dir, reason="test", specs=(changed,)) is None
    assert read_snapshot_health(data_dir)["state"] == "degraded"
    assert list_data_snapshots(data_dir) == [snapshot]
    with pytest.raises(DatabaseSchemaMismatchError, match="snapshot fact note_count"):
        restore_data_snapshot(data_dir, snapshot, specs=(changed,), check_only=True)
    assert list_data_snapshots(data_dir, specs={"notes": changed}) == []
    # Automatic restore treats the member as unusable and finds no other copy.
    changed.path.unlink()
    with pytest.raises(DatabaseUnavailableError, match="no verified data snapshot could restore"):
        open_database(changed)
