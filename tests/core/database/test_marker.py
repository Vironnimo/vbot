"""The data-store marker, the maintenance guard and the operation lock."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.database import (
    MAINTENANCE_GUARD_FILE_NAME,
    MARKER_FILE_NAME,
    DatabaseConversionRequiredError,
    DatabaseCorruptError,
    DatabaseFormatError,
    DatabaseUnavailableError,
    MarkerEntry,
    active_incidents,
    begin_maintenance,
    create_data_snapshot,
    finish_maintenance,
    maintenance,
    older_format_hint,
    open_database,
    open_offline_database,
    read_maintenance,
    read_marker,
    unregister_database,
    write_bootstrap_marker,
)
from core.database import marker as marker_module
from core.database import recovery as recovery_module
from core.database.marker import (
    OperationLock,
    acquire_operation_lock,
    operation_lock_path,
    register_database,
)
from tests.core.database.database_test_support import (
    add_note,
    notes_spec,
    snapshot_with_notes,
    stored_bodies,
)
from tests.directory_links import link_directory


def _marker_payload(data_dir: Path) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads((data_dir / MARKER_FILE_NAME).read_text(encoding="utf-8"))
    return payload


def test_the_bootstrap_marker_authorizes_creating_and_registering_databases(
    tmp_path: Path,
) -> None:
    root = tmp_path / "fresh"
    root.mkdir()
    write_bootstrap_marker(root)
    assert _marker_payload(root) == {"databases": {}, "format_version": 1}
    marker = read_marker(root)
    assert marker is not None
    assert marker.databases == {}

    database = open_database(notes_spec(root))
    database.close()

    assert _marker_payload(root) == {
        "databases": {"notes": {"database_id": database.database_id, "format_generation": 1}},
        "format_version": 1,
    }
    assert database.data_dir == root.resolve()


@pytest.mark.parametrize(
    "payload",
    [
        "{",
        "1" * 5000,
        {"format_version": 1},
        {"format_version": 2, "databases": {}},
        {"format_version": 0, "databases": {}},
        {"format_version": True, "databases": {}},
        {"format_version": 1, "databases": []},
        {
            "format_version": 1,
            "databases": {"Notes": {"database_id": "a" * 32, "format_generation": 1}},
        },
        {
            "format_version": 1,
            "databases": {"notes": {"database_id": "a" * 32, "format_generation": 0}},
        },
        {"format_version": 1, "databases": {"notes": {"database_id": "a" * 32}}},
    ],
    ids=[
        "malformed-json",
        "oversized-integer",
        "missing-databases",
        "newer-format",
        "older-format",
        "boolean-format",
        "database-list",
        "invalid-name",
        "invalid-generation",
        "missing-entry-generation",
    ],
)
def test_a_marker_with_a_missing_invalid_or_newer_known_field_is_refused(
    data_dir: Path, payload: dict[str, Any] | str
) -> None:
    serialized = payload if isinstance(payload, str) else json.dumps(payload)
    (data_dir / MARKER_FILE_NAME).write_text(serialized, encoding="utf-8")

    with pytest.raises(DatabaseFormatError):
        read_marker(data_dir)
    with pytest.raises(DatabaseFormatError):
        open_database(notes_spec(data_dir))
    assert not notes_spec(data_dir).path.exists()


def test_an_older_vbot_keeps_the_fields_a_newer_one_added_to_the_marker(
    data_dir: Path,
) -> None:
    open_database(notes_spec(data_dir)).close()
    open_database(notes_spec(data_dir, name="ext.demo.state")).close()
    payload = _marker_payload(data_dir)
    payload["retention"] = {"policy": "keep", "limits": [1, 2]}
    payload["databases"]["notes"]["owner"] = {"kind": "core", "since": "2.0"}
    payload["databases"]["ext.demo.state"]["owner"] = "demo"
    (data_dir / MARKER_FILE_NAME).write_text(json.dumps(payload), encoding="utf-8")

    marker = read_marker(data_dir)
    assert marker is not None
    assert marker.databases["notes"] == MarkerEntry(payload["databases"]["notes"]["database_id"], 1)
    open_database(notes_spec(data_dir)).close()
    # Registering and releasing a database rewrite the marker.
    open_database(notes_spec(data_dir, name="tasks")).close()
    unregister_database(data_dir, "ext.demo.state")

    rewritten = _marker_payload(data_dir)
    assert rewritten["retention"] == {"policy": "keep", "limits": [1, 2]}
    assert rewritten["databases"]["notes"] == payload["databases"]["notes"]
    assert set(rewritten["databases"]) == {"notes", "tasks"}
    assert set(rewritten["databases"]["tasks"]) == {"database_id", "format_generation"}


def test_an_existing_root_without_a_marker_is_refused_untouched(tmp_path: Path) -> None:
    root = tmp_path / "uninitialized"
    root.mkdir()

    with pytest.raises(DatabaseConversionRequiredError) as refused:
        open_database(notes_spec(root))
    assert refused.value.data_dir == root.resolve()
    assert str(refused.value).endswith(older_format_hint())
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(
    "record", [MARKER_FILE_NAME, MAINTENANCE_GUARD_FILE_NAME, "incidents/notes.json", "incidents"]
)
def test_canonical_open_cannot_ignore_a_record_whose_target_is_missing(
    data_dir: Path, record: str
) -> None:
    path = data_dir / record
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    target = data_dir / "removed"
    target.mkdir()
    link_directory(path, target)
    target.rmdir()

    with pytest.raises(DatabaseUnavailableError):
        open_database(notes_spec(data_dir)).close()
    assert not notes_spec(data_dir).path.exists()
    if record.startswith("incidents"):
        with pytest.raises(DatabaseUnavailableError):
            active_incidents(data_dir)


def test_a_canonical_database_must_sit_at_its_canonical_path(data_dir: Path) -> None:
    moved = replace(notes_spec(data_dir), path=data_dir / "notes-copy.db")

    with pytest.raises(DatabaseFormatError, match="canonical path"):
        open_database(moved)


def test_a_registered_database_that_is_missing_without_a_snapshot_is_unavailable(
    data_dir: Path,
) -> None:
    open_database(notes_spec(data_dir)).close()
    notes_spec(data_dir).path.unlink()

    with pytest.raises(DatabaseUnavailableError, match="missing"):
        open_database(notes_spec(data_dir))
    assert not notes_spec(data_dir).path.exists()


def test_an_unlisted_valid_database_is_adopted_after_verification(data_dir: Path) -> None:
    database = open_offline_database(notes_spec(data_dir))
    add_note(database, "prepared offline")
    database.close()

    assert stored_bodies(notes_spec(data_dir)) == ["prepared offline"]
    marker = read_marker(data_dir)
    assert marker is not None
    assert marker.databases["notes"].database_id == database.database_id


def test_an_unlisted_foreign_file_is_never_registered_or_replaced(data_dir: Path) -> None:
    path = notes_spec(data_dir).path
    path.write_bytes(b"foreign bytes that are not a database")

    with pytest.raises(DatabaseCorruptError):
        open_database(notes_spec(data_dir))
    assert path.read_bytes() == b"foreign bytes that are not a database"
    marker = read_marker(data_dir)
    assert marker is not None
    assert marker.databases == {}


def test_registration_refuses_another_identity_for_a_listed_name(data_dir: Path) -> None:
    database = open_database(notes_spec(data_dir))
    database.close()

    register_database(data_dir, "notes", MarkerEntry(database.database_id, 1))
    with pytest.raises(DatabaseFormatError, match="different identity"):
        register_database(data_dir, "notes", MarkerEntry("b" * 32, 1))


def test_the_maintenance_guard_blocks_opening_and_snapshots_until_finished(
    data_dir: Path,
) -> None:
    open_database(notes_spec(data_dir)).close()
    record = begin_maintenance(data_dir, "convert")

    assert read_maintenance(data_dir) == record
    with pytest.raises(DatabaseFormatError, match="maintenance is incomplete"):
        open_database(notes_spec(data_dir))
    with pytest.raises(DatabaseFormatError, match="maintenance is incomplete"):
        create_data_snapshot(data_dir, reason="test")
    with pytest.raises(DatabaseFormatError, match="already incomplete"):
        begin_maintenance(data_dir, "restore")

    finish_maintenance(data_dir, record)
    assert read_maintenance(data_dir) is None
    open_database(notes_spec(data_dir)).close()


@pytest.mark.parametrize("stage", ["create", "register", "recover"])
def test_canonical_open_rechecks_maintenance_after_waiting_for_the_operation_lock(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    spec = notes_spec(data_dir)
    if stage == "recover":
        snapshot_with_notes(data_dir, "saved")
        spec.path.unlink()
    marker = read_marker(data_dir)
    module = recovery_module if stage == "recover" else marker_module

    def acquire_after_interruption(
        root: Path, timeout: float | None = None
    ) -> OperationLock | None:
        if stage == "register" and not spec.path.exists():
            return acquire_operation_lock(root, timeout)
        # A restore interrupted after this opener's first maintenance check.
        monkeypatch.setattr(module, "acquire_operation_lock", acquire_operation_lock)
        begin_maintenance(root, "restore")
        return acquire_operation_lock(root, timeout)

    monkeypatch.setattr(module, "acquire_operation_lock", acquire_after_interruption)
    with pytest.raises(DatabaseFormatError):
        open_database(spec).close()
    assert read_maintenance(data_dir) is not None
    assert read_marker(data_dir) == marker
    assert spec.path.exists() == (stage == "register")


@pytest.mark.parametrize("scope", [None, {"files": ["settings.json"]}])
def test_only_the_same_operation_resumes_an_interrupted_guard(
    data_dir: Path, scope: dict[str, Any] | None
) -> None:
    first = begin_maintenance(data_dir, "restore", scope=scope)

    with pytest.raises(DatabaseFormatError):
        begin_maintenance(data_dir, "convert", resume=True)
    with pytest.raises(DatabaseFormatError):
        begin_maintenance(data_dir, "restore", resume=True, scope={"files": ["secrets.json"]})
    assert read_maintenance(data_dir) == first
    path = data_dir / MAINTENANCE_GUARD_FILE_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["future_field"] = {"retained": True}
    path.write_text(json.dumps(payload), encoding="utf-8")
    resumed = begin_maintenance(data_dir, "restore", resume=True, scope=scope)

    assert resumed.operation_id != first.operation_id
    assert resumed.scope == scope
    assert json.loads(path.read_text(encoding="utf-8"))["future_field"] == {"retained": True}
    with pytest.raises(DatabaseFormatError, match="another operation"):
        finish_maintenance(data_dir, first)
    finish_maintenance(data_dir, resumed)
    assert read_maintenance(data_dir) is None


def test_the_maintenance_block_keeps_the_guard_when_the_operation_fails(data_dir: Path) -> None:
    with maintenance(data_dir, "convert"):
        assert read_maintenance(data_dir) is not None
    assert read_maintenance(data_dir) is None

    with pytest.raises(RuntimeError), maintenance(data_dir, "convert"):
        raise RuntimeError("interrupted conversion")
    guard = read_maintenance(data_dir)
    assert guard is not None
    assert guard.operation == "convert"


@pytest.mark.parametrize("payload", ["{}", "1" * 5000], ids=["shape", "oversized-integer"])
def test_a_malformed_guard_still_blocks_and_names_the_way_out(data_dir: Path, payload: str) -> None:
    (data_dir / MAINTENANCE_GUARD_FILE_NAME).write_text(payload, encoding="utf-8")

    guard = read_maintenance(data_dir)
    assert guard is not None
    assert (guard.operation, guard.damaged) == ("unknown", True)
    # No operation can resume a guard that names none: deleting it by hand is the way out.
    way_out = "maintenance is incomplete, but its guard is damaged.*Delete that file by hand"
    with pytest.raises(DatabaseFormatError, match=way_out):
        open_database(notes_spec(data_dir))
    with pytest.raises(DatabaseFormatError, match=way_out):
        begin_maintenance(data_dir, "restore", resume=True)


def test_the_operation_lock_is_exclusive_and_never_broken_by_age(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = acquire_operation_lock(data_dir)
    assert owner is not None
    old = operation_lock_path(data_dir).stat().st_mtime - 120
    os.utime(operation_lock_path(data_dir), (old, old))
    monkeypatch.setattr(marker_module, "OPERATION_LOCK_TIMEOUT_SECONDS", 0.05)
    try:
        assert acquire_operation_lock(data_dir, timeout=0.05) is None
        with pytest.raises(DatabaseUnavailableError, match="busy"):
            register_database(data_dir, "notes", MarkerEntry("a" * 32, 1))
    finally:
        owner.release()

    def interrupt_metadata(*_args: object) -> int:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(os, "lseek", interrupt_metadata)
        with pytest.raises(KeyboardInterrupt):
            acquire_operation_lock(data_dir, timeout=0.05)

    again = acquire_operation_lock(data_dir, timeout=0.05)
    assert again is not None
    again.release()
