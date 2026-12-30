"""The updater's pre-update data snapshot and its guarded automatic rollback."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from core.database import (
    DatabaseFormatError,
    DatabaseUnavailableError,
    UpdateRollbackRefusedError,
    UpdateSnapshot,
    begin_maintenance,
    capture_update_checkpoint,
    create_data_snapshot,
    create_update_snapshot,
    data_changed_since,
    find_update_snapshot,
    open_database,
    read_incident,
    read_maintenance,
    read_marker,
    restore_data_snapshot,
    restore_update_snapshot,
    snapshot_root,
    unregister_database,
)
from core.database import _snapshot_source as snapshot_source
from core.database import snapshots as snapshots_module
from core.database.recovery import quarantine_root
from core.database.update_rollback import UPDATE_ROLLBACK_CAUSE, finalize_update_snapshot
from tests.core.database.database_test_support import (
    add_note,
    manifest_payload,
    notes_spec,
    raw_execute,
    rewrite_marker,
    stored_bodies,
    write_document,
)

_SETTINGS = '{"format_version": 1, "theme": "dark"}\n'
_AGENT = '{"format_version": 1, "id": "main"}\n'


def _prepared(data_dir: Path) -> None:
    """Two registered databases and two documents, as a stopped server leaves them."""
    for name in ("notes", "tasks"):
        database = open_database(notes_spec(data_dir, name=name))
        add_note(database, f"saved {name}")
        database.close()
    write_document(data_dir, "settings.json", _SETTINGS)
    write_document(data_dir, "agents/main/agent.json", _AGENT)


def _snapshot(data_dir: Path, operation_id: str = "upd_1") -> UpdateSnapshot:
    _prepared(data_dir)
    snapshot = create_update_snapshot(data_dir, operation_id=operation_id)
    assert snapshot is not None
    return snapshot


def _candidate_writes(data_dir: Path) -> None:
    """What a failed candidate may leave behind: rows, documents, a new database."""
    database = open_database(notes_spec(data_dir))
    add_note(database, "written by the candidate")
    database.close()
    write_document(data_dir, "settings.json", '{"format_version": 2}\n')
    (data_dir / "agents" / "main" / "agent.json").unlink()
    write_document(
        data_dir,
        "extension-data/mcp/connections.json",
        '{"format_version": 1, "connections": []}\n',
    )
    open_database(notes_spec(data_dir, name="journal")).close()


def test_the_update_snapshot_is_bound_to_its_operation_and_captures_everything(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = _snapshot(data_dir)

    manifest = manifest_payload(snapshot_root(data_dir) / snapshot.snapshot_id)
    assert manifest["reason"] == "update upd_1"
    assert sorted(manifest["members"]) == ["notes", "tasks"]
    assert sorted(manifest["documents"]) == ["agents/main/agent.json", "settings.json"]
    assert set(snapshot.member_hashes) == {"notes", "tasks"}
    assert data_changed_since(data_dir, snapshot) is None
    assert find_update_snapshot(data_dir, "upd_1") == snapshot.snapshot_id
    assert find_update_snapshot(data_dir, "upd_other") is None

    # A named claim wins even if another snapshot also names the operation.
    monkeypatch.setattr(
        snapshots_module, "utc_now_timestamp", lambda: "2000-01-01T00:00:00.000000Z"
    )
    latest = create_data_snapshot(data_dir, reason="update upd_1", update_checkpoint=True)
    assert latest is not None
    assert find_update_snapshot(data_dir, "upd_1") == snapshot.snapshot_id
    snapshots_module.release_snapshot_retention(data_dir, "upd_1")
    assert find_update_snapshot(data_dir, "upd_1") == latest.name


def test_an_update_snapshot_is_needed_exactly_when_databases_exist(
    data_dir: Path, tmp_path: Path
) -> None:
    write_document(data_dir, "settings.json", _SETTINGS)
    assert create_update_snapshot(data_dir, operation_id="upd_1") is None

    unmarked = tmp_path / "unmarked"
    unmarked.mkdir()
    (unmarked / "sessions.db").write_bytes(b"")
    with pytest.raises(DatabaseFormatError, match="without a current-format"):
        create_update_snapshot(unmarked, operation_id="upd_1")


def test_unchanged_updates_share_a_verified_checkpoint_and_keep_their_own_rollback(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepared(data_dir)
    path = notes_spec(data_dir).path
    raw_execute(
        path,
        "INSERT INTO notes (body) VALUES (hex(zeroblob(65536)))",
        "DELETE FROM notes WHERE body <> 'saved notes'",
    )
    first = create_update_snapshot(data_dir, operation_id="upd_1")
    assert first is not None
    directory = snapshot_root(data_dir) / first.snapshot_id
    assert (directory / "notes.db").stat().st_size < path.stat().st_size
    with monkeypatch.context() as patched:
        patched.setattr(
            snapshots_module, "copy_database_file", lambda *_a, **_kw: pytest.fail("must reuse")
        )
        # Different timestamps, or empty SQLite journals, do not change content.
        os.utime(path, ns=(1, 1))
        Path(f"{path}-wal").write_bytes(b"")
        for operation in ("upd_2", "upd_3"):
            shared = create_update_snapshot(data_dir, operation_id=operation)
            assert shared is not None and shared.snapshot_id == first.snapshot_id
            assert shared.operation_id == operation
            assert find_update_snapshot(data_dir, operation) == first.snapshot_id
            # A fingerprint-only manifest from the older writer can still be reused.
            if operation == "upd_2":
                manifest = manifest_payload(directory)
                del manifest["source_layout"]
                (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    # Every update keeps its claim even when a previous update releases its own.
    snapshots_module.release_snapshot_retention(data_dir, "upd_1")
    for _ in range(6):
        assert create_data_snapshot(data_dir, reason="operator") is not None
    assert find_update_snapshot(data_dir, "upd_3") == first.snapshot_id
    _candidate_writes(data_dir)
    assert shared is not None
    restore_update_snapshot(data_dir, shared)
    assert stored_bodies(notes_spec(data_dir)) == ["saved notes"]
    assert (data_dir / "settings.json").read_text(encoding="utf-8") == _SETTINGS


@pytest.mark.parametrize(
    "change",
    [
        "document",
        "document-with-unreadable-copy",
        "document-set",
        "permissions",
        "database",
        "schema",
        "registration",
        "wal",
        "journal",
    ],
)
def test_changed_data_never_reuses_an_older_update_checkpoint(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    change: str,
) -> None:
    first = _snapshot(data_dir)
    path = notes_spec(data_dir).path
    before = path.stat()
    if change in {"document", "document-with-unreadable-copy"}:
        path = data_dir / "settings.json"
        before = path.stat()
        write_document(data_dir, "settings.json", _SETTINGS.replace("dark", "lite"))
        if change == "document-with-unreadable-copy":
            deny_access(snapshot_root(data_dir) / first.snapshot_id / "notes.db")
    elif change == "document-set":
        (data_dir / "agents/main/agent.json").unlink()
    elif change == "permissions":
        (data_dir / "settings.json").chmod(0o400)
        assert data_changed_since(data_dir, first) == "the JSON document settings.json changed"
    elif change == "database":
        # Same-length row, same file size and restored mtime must still differ.
        raw_execute(path, "UPDATE notes SET body = 'other notes'")
    elif change == "schema":
        raw_execute(path, "ALTER TABLE notes ADD COLUMN extra TEXT")
    elif change in {"wal", "journal"}:
        with closing(sqlite3.connect(path, isolation_level=None)) as connection:
            if change == "wal":
                connection.execute("PRAGMA journal_mode=WAL")
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            else:
                connection.execute("PRAGMA journal_mode=PERSIST")
            connection.execute("UPDATE notes SET body = 'other notes'")
        assert Path(f"{path}-{change}").stat().st_size > 0
    else:
        open_database(notes_spec(data_dir, name="journal")).close()
    if change in {"document", "document-with-unreadable-copy", "database"}:
        assert path.stat().st_size == before.st_size
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    if change in {"document-set", "permissions", "registration", "wal", "journal"}:
        monkeypatch.setattr(
            snapshot_source, "_sha256", lambda *_a, **_kw: pytest.fail("must skip source hashing")
        )
    second = create_update_snapshot(data_dir, operation_id="upd_2")
    assert second is not None and second.snapshot_id != first.snapshot_id
    assert data_changed_since(data_dir, second) is None
    if change in {"wal", "journal"}:
        with closing(
            sqlite3.connect(snapshot_root(data_dir) / second.snapshot_id / "notes.db")
        ) as copy:
            assert copy.execute("SELECT body FROM notes").fetchone() == ("other notes",)


def test_a_changed_layout_can_be_captured_without_hashing_and_later_reused(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _snapshot(data_dir)
    notes = notes_spec(data_dir).path
    body = "x" * 32768
    with closing(sqlite3.connect(notes, isolation_level=None)) as connection:
        connection.execute("INSERT INTO notes (body) VALUES (?)", (body,))
    with monkeypatch.context() as patched:
        patched.setattr(
            snapshot_source, "_sha256", lambda *_a, **_kw: pytest.fail("must skip source hashing")
        )
        changed = create_update_snapshot(data_dir, operation_id="upd_2")
    assert changed is not None and changed.snapshot_id != first.snapshot_id
    assert find_update_snapshot(data_dir, "upd_2") == changed.snapshot_id
    manifest = manifest_payload(snapshot_root(data_dir) / changed.snapshot_id)
    assert "source_layout" in manifest and "source_fingerprint" not in manifest

    primed = create_update_snapshot(data_dir, operation_id="upd_3")
    assert primed is not None and primed.snapshot_id != changed.snapshot_id
    monkeypatch.setattr(
        snapshots_module, "copy_database_file", lambda *_a, **_kw: pytest.fail("must reuse")
    )
    retry = create_update_snapshot(data_dir, operation_id="upd_4")
    assert retry is not None and retry.snapshot_id == primed.snapshot_id

    _candidate_writes(data_dir)
    restore_update_snapshot(data_dir, changed)
    assert stored_bodies(notes_spec(data_dir)) == ["saved notes", body]


@pytest.mark.parametrize(
    "unusable", ["old-manifest", "omitted-member", "database", "document", "permissions", "missing"]
)
def test_an_unusable_reuse_candidate_is_replaced(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, unusable: str
) -> None:
    first = _snapshot(data_dir)
    directory = snapshot_root(data_dir) / first.snapshot_id
    if unusable in {"old-manifest", "omitted-member"}:
        manifest = manifest_payload(directory)
        if unusable == "omitted-member":
            del manifest["members"]["tasks"]
        else:
            del manifest["source_fingerprint"]
            del manifest["source_layout"]
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    elif unusable == "permissions":
        (directory / "documents" / "settings.json").chmod(0o400)
        with pytest.raises(UpdateRollbackRefusedError):
            restore_update_snapshot(data_dir, first)
        assert read_maintenance(data_dir) is None
    else:
        path = directory / ("documents/settings.json" if unusable == "document" else "notes.db")
        if unusable == "missing":
            path.unlink()
        else:
            contents = bytearray(path.read_bytes())
            contents[-2] ^= 0xFF
            path.write_bytes(contents)
    if unusable in {"old-manifest", "omitted-member", "permissions", "missing"}:
        monkeypatch.setattr(
            snapshot_source, "_sha256", lambda *_a, **_kw: pytest.fail("must skip source hashing")
        )
    second = create_update_snapshot(data_dir, operation_id="upd_2")
    assert second is not None and second.snapshot_id != first.snapshot_id
    assert set(second.member_hashes) == {"notes", "tasks"}


@pytest.mark.parametrize("deferred", [False, True])
def test_reuse_never_leaves_a_newer_different_snapshot_as_the_recovery_candidate(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    monkeypatch.setattr(
        snapshots_module, "utc_now_timestamp", lambda: "2099-01-01T00:00:00.000000Z"
    )
    first = _snapshot(data_dir)
    write_document(data_dir, "settings.json", _SETTINGS.replace("dark", "lite"))
    monkeypatch.setattr(
        snapshots_module, "utc_now_timestamp", lambda: "2000-01-01T00:00:00.000000Z"
    )
    capture = capture_update_checkpoint if deferred else create_update_snapshot
    second = capture(data_dir, operation_id="upd_2")
    assert second is not None and second.snapshot_id != first.snapshot_id and second.raw is deferred
    write_document(data_dir, "settings.json", _SETTINGS)
    current = create_update_snapshot(data_dir, operation_id="upd_3")
    assert current is not None
    assert current.snapshot_id not in {first.snapshot_id, second.snapshot_id}
    if deferred:
        finalize_update_snapshot(data_dir, second)
    assert [item["snapshot_id"] for item in snapshots_module.snapshot_inventory(data_dir)] == [
        current.snapshot_id,
        second.snapshot_id,
        first.snapshot_id,
    ]


@pytest.mark.parametrize("stage", ["reuse", "capture"])
def test_a_change_during_snapshot_preparation_cannot_publish_or_adopt_the_checkpoint(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    _snapshot(data_dir)
    if stage == "capture":
        write_document(data_dir, "settings.json", _SETTINGS.replace("dark", "light"))
    name = "read_verified_manifest" if stage == "reuse" else "copy_database_file"
    real_prepare = getattr(snapshots_module, name)

    def prepare(*args, **kwargs):
        result = real_prepare(*args, **kwargs)
        write_document(data_dir, "settings.json", _SETTINGS.replace("dark", "snow"))
        return result

    monkeypatch.setattr(snapshots_module, name, prepare)
    with pytest.raises(DatabaseUnavailableError):
        create_update_snapshot(data_dir, operation_id="upd_2")
    assert find_update_snapshot(data_dir, "upd_2") is None


def test_an_update_snapshot_that_cannot_be_captured_refuses_the_update(data_dir: Path) -> None:
    _prepared(data_dir)
    open_database(notes_spec(data_dir, name="ext.gone.state")).close()
    notes_spec(data_dir, name="ext.gone.state").path.unlink()

    with pytest.raises(
        DatabaseUnavailableError, match="`vbot data-store unregister ext.gone.state --yes`"
    ):
        create_update_snapshot(data_dir, operation_id="upd_1")
    unregister_database(data_dir, "ext.gone.state")
    begin_maintenance(data_dir, "convert")
    with pytest.raises(DatabaseFormatError, match="maintenance is incomplete"):
        create_update_snapshot(data_dir, operation_id="upd_1")
    assert find_update_snapshot(data_dir, "upd_1") is None


def test_every_write_after_the_snapshot_is_detected(data_dir: Path) -> None:
    snapshot = _snapshot(data_dir)
    notes_wal = Path(f"{notes_spec(data_dir).path}-wal")

    # A read-only open of a WAL database leaves an empty WAL behind; it holds nothing.
    notes_wal.write_bytes(b"")
    assert data_changed_since(data_dir, snapshot) is None
    # Each check reports the first difference: marker, then files, then documents.
    write_document(data_dir, "agents/main/agent.json", '{"format_version": 1, "id": "other"}\n')
    assert data_changed_since(data_dir, snapshot) == (
        "the JSON document agents/main/agent.json changed"
    )
    tasks = open_database(notes_spec(data_dir, name="tasks"))
    add_note(tasks, "later")
    tasks.close()
    assert str(data_changed_since(data_dir, snapshot)).startswith("tasks.db")
    notes_wal.write_bytes(b"frames")
    assert data_changed_since(data_dir, snapshot) == "notes.db-wal changed"
    notes_wal.unlink()
    open_database(notes_spec(data_dir, name="journal")).close()
    assert data_changed_since(data_dir, snapshot) == "the data-store marker changed"


def test_the_rollback_restores_every_member_and_the_document_set(data_dir: Path) -> None:
    snapshot = _snapshot(data_dir)
    _candidate_writes(data_dir)

    result = restore_update_snapshot(data_dir, snapshot)

    assert result.snapshot_id == snapshot.snapshot_id
    assert result.databases == ("notes", "tasks")
    assert stored_bodies(notes_spec(data_dir)) == ["saved notes"]
    assert stored_bodies(notes_spec(data_dir, name="tasks")) == ["saved tasks"]
    assert (data_dir / "settings.json").read_text(encoding="utf-8") == _SETTINGS
    assert (data_dir / "agents" / "main" / "agent.json").read_text(encoding="utf-8") == _AGENT
    assert not (data_dir / "extension-data" / "mcp" / "connections.json").exists()
    assert result.documents is not None
    assert result.documents.removed == ("extension-data/mcp/connections.json",)
    # The database the candidate registered is retired, not deleted.
    assert result.retired == ("journal",)
    marker = read_marker(data_dir)
    assert marker is not None
    assert sorted(marker.databases) == ["notes", "tasks"]
    assert not notes_spec(data_dir, name="journal").path.exists()
    assert list((quarantine_root(data_dir) / "journal").iterdir())
    incident = read_incident(data_dir, "notes")
    assert incident is not None
    assert incident["cause"] == UPDATE_ROLLBACK_CAUSE
    assert incident["restored_snapshot_id"] == snapshot.snapshot_id
    assert read_maintenance(data_dir) is None


def test_a_missing_snapshot_is_refused_without_changes(data_dir: Path) -> None:
    snapshot = _snapshot(data_dir)
    _candidate_writes(data_dir)
    shutil.rmtree(snapshot_root(data_dir) / snapshot.snapshot_id)

    with pytest.raises(UpdateRollbackRefusedError, match="missing or malformed"):
        restore_update_snapshot(data_dir, snapshot)

    assert stored_bodies(notes_spec(data_dir)) == ["saved notes", "written by the candidate"]
    assert read_maintenance(data_dir) is None
    assert not quarantine_root(data_dir).exists()


def test_a_snapshot_or_data_directory_this_update_did_not_leave_is_refused(
    data_dir: Path,
) -> None:
    snapshot = _snapshot(data_dir)
    manual = create_data_snapshot(data_dir, reason="manual")
    assert manual is not None

    with pytest.raises(UpdateRollbackRefusedError, match="another operation"):
        restore_update_snapshot(data_dir, replace(snapshot, snapshot_id=manual.name))
    with pytest.raises(UpdateRollbackRefusedError, match="another operation"):
        restore_update_snapshot(data_dir, replace(snapshot, operation_id="upd_2"))
    with pytest.raises(UpdateRollbackRefusedError, match="databases differ"):
        restore_update_snapshot(
            data_dir, replace(snapshot, member_hashes={**snapshot.member_hashes, "notes": "0" * 64})
        )
    stamp = replace(snapshot.stamp, documents={"settings.json": "0" * 64})
    with pytest.raises(UpdateRollbackRefusedError, match="JSON documents differ"):
        restore_update_snapshot(data_dir, replace(snapshot, stamp=stamp))

    def replaced(payload: dict[str, Any]) -> None:
        payload["databases"]["notes"]["database_id"] = "f" * 32

    rewrite_marker(data_dir, replaced)
    with pytest.raises(UpdateRollbackRefusedError, match="notes database registration changed"):
        restore_update_snapshot(data_dir, snapshot)
    begin_maintenance(data_dir, "restore")
    with pytest.raises(UpdateRollbackRefusedError, match="maintenance"):
        restore_update_snapshot(data_dir, snapshot)
    assert read_maintenance(data_dir) is not None
    assert not quarantine_root(data_dir).exists()


@pytest.mark.parametrize("member", ["notes.db", "documents/settings.json"])
def test_a_tampered_member_is_refused_without_changes(data_dir: Path, member: str) -> None:
    snapshot = _snapshot(data_dir)
    _candidate_writes(data_dir)
    copy = snapshot_root(data_dir) / snapshot.snapshot_id / member
    data = bytearray(copy.read_bytes())
    data[-2] ^= 0xFF
    copy.write_bytes(bytes(data))

    with pytest.raises(UpdateRollbackRefusedError, match="cannot be restored"):
        restore_update_snapshot(data_dir, snapshot)

    assert stored_bodies(notes_spec(data_dir)) == ["saved notes", "written by the candidate"]
    assert '"format_version": 2' in (data_dir / "settings.json").read_text(encoding="utf-8")
    assert read_maintenance(data_dir) is None
    assert not quarantine_root(data_dir).exists()


def test_an_interrupted_rollback_keeps_the_guard_and_completes_when_repeated(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = _snapshot(data_dir)
    _candidate_writes(data_dir)
    retired_batches = quarantine_root(data_dir) / "journal"
    real_replace = os.replace

    def interrupt_retiring(source: str | Path, destination: str | Path) -> None:
        if Path(destination).parent.parent == retired_batches:
            raise OSError("injected interruption")
        real_replace(source, destination)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", interrupt_retiring)
        with pytest.raises(DatabaseUnavailableError, match="injected interruption"):
            restore_update_snapshot(data_dir, snapshot)
    guard = read_maintenance(data_dir)
    assert guard is not None and guard.operation == "restore"
    assert notes_spec(data_dir, name="journal").path.exists()
    # The automatic path never resumes; an operator repeats the complete restore.
    with pytest.raises(UpdateRollbackRefusedError):
        restore_update_snapshot(data_dir, snapshot)

    result = restore_data_snapshot(
        data_dir,
        snapshot_root(data_dir) / snapshot.snapshot_id,
        documents=True,
        retire_unlisted=True,
    )
    assert result.retired == ("journal",)
    assert read_maintenance(data_dir) is None
    assert (data_dir / "settings.json").read_text(encoding="utf-8") == _SETTINGS


def test_automatic_rollback_keeps_admission_and_restore_under_one_lock(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = _snapshot(data_dir)
    checked, proceed = Event(), Event()

    def fence() -> None:
        checked.set()
        assert proceed.wait(2)

    monkeypatch.setattr("core.database.marker.OPERATION_LOCK_TIMEOUT_SECONDS", 0.01)
    with ThreadPoolExecutor(max_workers=1) as workers:
        rolling_back = workers.submit(
            restore_update_snapshot, data_dir, snapshot, before_restore=fence
        )
        try:
            assert checked.wait(2)
            with pytest.raises(DatabaseUnavailableError):
                begin_maintenance(data_dir, "restore")
            assert read_maintenance(data_dir) is None
        finally:
            proceed.set()
        assert rolling_back.result().snapshot_id == snapshot.snapshot_id
    assert read_maintenance(data_dir) is None
