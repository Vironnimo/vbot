"""Operator status of the data directory."""

from __future__ import annotations

import errno
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from core.database import (
    DatabaseCorruptError,
    DatabaseHealth,
    DatabaseUnavailableError,
    begin_maintenance,
    data_store_status,
    older_format_hint,
    open_database,
)
from core.database._update_checkpoint import (
    RAW_CHECKPOINT_MANIFEST_NAME,
    raw_update_checkpoint_path,
)
from core.database._update_finalization import finalize_update_snapshot
from core.database.marker import missing_marker_error
from core.database.update_rollback import capture_update_checkpoint
from tests.core.database.database_test_support import (
    notes_spec,
    snapshot_with_notes,
)


def _degraded(_connection: sqlite3.Connection) -> DatabaseHealth:
    return DatabaseHealth("degraded", "search index is rebuilding", {"indexed": 3})


def test_a_data_directory_is_healthy_once_a_verified_snapshot_exists(data_dir: Path) -> None:
    open_database(notes_spec(data_dir)).close()

    unprotected = data_store_status(data_dir)
    snapshot = snapshot_with_notes(data_dir, "saved")
    status = data_store_status(data_dir)

    assert unprotected["state"] == "snapshot_degraded"
    assert unprotected["reason"] == "no verified data snapshot is available"
    assert status["state"] == "healthy"
    assert status["reason"] is None
    assert status["maintenance"] is None
    assert status["incidents"] == []
    assert status["databases"]["notes"]["state"] == "healthy"
    assert status["databases"]["notes"]["format_generation"] == 1
    assert [item["snapshot_id"] for item in status["snapshots"]] == [snapshot.name]


@pytest.mark.parametrize("restored", [False, True])
def test_owner_health_is_reported_for_open_and_closed_databases(
    data_dir: Path, restored: bool
) -> None:
    snapshot_with_notes(data_dir, "saved")
    spec = notes_spec(data_dir, health=_degraded)
    if restored:
        spec.path.unlink()
        open_database(spec).close()

    closed = data_store_status(data_dir, specs=(spec,))
    database = open_database(spec)
    try:
        opened = data_store_status(data_dir, databases=(database,))
    finally:
        database.close()

    for status in (closed, opened):
        assert bool(status["incidents"]) == restored
        assert status["state"] == "degraded"
        assert status["reason"] == "notes: search index is rebuilding"
        assert status["databases"]["notes"]["details"] == {"indexed": 3}


@pytest.mark.parametrize("prior_snapshot", [False, True])
def test_health_reports_failed_pending_update_until_verified(
    data_dir: Path, prior_snapshot: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = notes_spec(data_dir)
    if prior_snapshot:
        snapshot_with_notes(data_dir, "saved")
    else:
        open_database(spec).close()
    captured = capture_update_checkpoint(data_dir, operation_id="upd_pending", specs=(spec,))
    assert captured is not None and captured.raw is True
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id) / "notes.db"

    # Capacity is checked before verification begins. The raw copy stays pending.
    with monkeypatch.context() as fault:
        fault.setattr("core.database.snapshots._make_room", lambda *args, **kwargs: False)
        with pytest.raises(DatabaseUnavailableError):
            finalize_update_snapshot(data_dir, captured.snapshot_id, specs=(spec,))

    def disk_full(_destination: Path) -> None:
        raise OSError(errno.ENOSPC, "staging volume is full")

    # A staging write can still fail after the raw contents have passed verification.
    with monkeypatch.context() as fault:
        fault.setattr("core.database._update_finalization.fsync_file", disk_full)
        with pytest.raises(DatabaseUnavailableError) as failure:
            finalize_update_snapshot(data_dir, captured.snapshot_id, specs=(spec,))
        assert isinstance(failure.value.__cause__, OSError)
        assert failure.value.__cause__.errno == errno.ENOSPC
    pending = data_store_status(data_dir)
    assert pending["state"] == ("healthy" if prior_snapshot else "snapshot_degraded")
    [item] = pending["snapshot_health"]["pending_update_checkpoints"]
    assert item["snapshot_id"] == captured.snapshot_id
    assert item["captured_at"]
    assert item["state"] == "pending_verification"
    assert captured.snapshot_id not in {item["snapshot_id"] for item in pending["snapshots"]}

    captured_bytes = raw.read_bytes()
    raw.write_bytes(b"damaged")
    with pytest.raises(DatabaseCorruptError):
        finalize_update_snapshot(data_dir, captured.snapshot_id, specs=(spec,))
    # A successful ordinary snapshot cannot erase a different checkpoint's failure.
    if prior_snapshot:
        snapshot_with_notes(data_dir, "newer")
        reported = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; from pathlib import Path; "
                "from core.database import data_store_status; "
                "print(json.dumps(data_store_status(Path(sys.argv[1]))))",
                str(data_dir),
            ],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        failed = json.loads(reported.stdout)
    else:
        failed = data_store_status(data_dir)
    assert failed["state"] == "snapshot_degraded"
    [item] = failed["snapshot_health"]["pending_update_checkpoints"]
    assert item["state"] == "verification_failed"
    assert item["code"] == "integrity_check_failed"
    assert item["observed_at"]
    assert item["reason"] in failed["reason"]
    assert captured.snapshot_id not in {item["snapshot_id"] for item in failed["snapshots"]}

    raw.write_bytes(captured_bytes)
    finalize_update_snapshot(data_dir, captured.snapshot_id, specs=(spec,))
    verified = data_store_status(data_dir)
    assert verified["state"] == "healthy"
    assert "pending_update_checkpoints" not in verified["snapshot_health"]
    assert captured.snapshot_id in {item["snapshot_id"] for item in verified["snapshots"]}


@pytest.mark.parametrize("metadata", ["missing", "malformed"])
def test_invalid_pending_checkpoint_is_reported_as_unavailable(
    data_dir: Path, metadata: str
) -> None:
    snapshot_with_notes(data_dir, "saved")
    captured = capture_update_checkpoint(data_dir, operation_id="upd_pending")
    assert captured is not None and captured.raw is True
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)
    manifest = raw / RAW_CHECKPOINT_MANIFEST_NAME
    if metadata == "missing":
        manifest.unlink()
    else:
        manifest.write_text("{}", encoding="utf-8")

    status = data_store_status(data_dir)
    assert status["state"] == "snapshot_degraded"
    [item] = status["snapshot_health"]["pending_update_checkpoints"]
    assert item["snapshot_id"] == captured.snapshot_id
    assert item["state"] == "unavailable"
    assert captured.snapshot_id not in {item["snapshot_id"] for item in status["snapshots"]}


def test_a_secret_store_problem_degrades_the_data_store(data_dir: Path) -> None:
    snapshot_with_notes(data_dir, "saved")

    healthy = data_store_status(
        data_dir, secret_store={"state": "available", "degraded_reason": None}
    )
    degraded = data_store_status(
        data_dir,
        secret_store={"state": "unavailable", "degraded_reason": "the key file is missing"},
    )

    assert (healthy["state"], healthy["secrets"]["state"]) == ("healthy", "available")
    assert degraded["state"] == "degraded"
    assert degraded["reason"] == "secrets: the key file is missing"
    assert "secrets" not in data_store_status(data_dir)


def test_a_missing_or_foreign_registered_database_is_unavailable(data_dir: Path) -> None:
    snapshot_with_notes(data_dir, "saved")
    path = notes_spec(data_dir).path
    original = path.read_bytes()
    path.unlink()

    missing = data_store_status(data_dir)
    path.write_bytes(original)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "UPDATE kernel_meta SET value = ? WHERE key = 'database_id'", ("c" * 32,)
        )
        connection.commit()
    finally:
        connection.close()
    foreign = data_store_status(data_dir)

    assert missing["state"] == "unavailable"
    assert missing["databases"]["notes"]["reason"].startswith(
        "the registered database notes has no file; starting vBot restores it"
    )
    assert foreign["state"] == "unavailable"
    assert foreign["databases"]["notes"]["reason"] == "the database file has another identity"


def test_a_data_directory_without_a_marker_is_unavailable(tmp_path: Path) -> None:
    unconverted = data_store_status(tmp_path)
    absent = data_store_status(tmp_path / "absent")

    for status in (unconverted, absent):
        assert status["state"] == "unavailable"
        assert status["databases"] == {}
    # An existing directory gets the startup refusal; a missing one is created on start.
    assert unconverted["reason"] == str(missing_marker_error(tmp_path))
    assert older_format_hint() not in absent["reason"]


def test_incomplete_maintenance_outranks_every_other_state(data_dir: Path) -> None:
    open_database(notes_spec(data_dir)).close()
    notes_spec(data_dir).path.unlink()
    begin_maintenance(data_dir, "convert")

    status = data_store_status(data_dir)

    assert status["state"] == "maintenance"
    assert status["reason"] == "data maintenance is incomplete (convert)"
    assert status["maintenance"]["operation"] == "convert"


def test_status_never_creates_evolves_or_restores(data_dir: Path) -> None:
    snapshot_with_notes(data_dir, "saved")
    path = notes_spec(data_dir).path
    path.write_bytes(b"damaged")

    status = data_store_status(data_dir, specs=(notes_spec(data_dir),))

    assert status["state"] == "unavailable"
    assert status["databases"]["notes"]["reason"].startswith("the database file is damaged")
    assert path.read_bytes() == b"damaged"
    assert status["incidents"] == []
