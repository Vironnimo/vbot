"""Verify durable deferred snapshot publication from isolated captured data."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from itertools import count
from pathlib import Path

import pytest

import core.json_documents as json_documents
from core.database import (
    DatabaseCorruptError,
    DatabaseUnavailableError,
    data_store_status,
    open_database,
    remove_retired_document_copies,
    snapshot_root,
    snapshots,
)
from core.database import _update_finalization as finalization
from core.database._staging import snapshot_staging_path
from core.database._update_checkpoint import raw_update_checkpoint_path, raw_update_work_root
from core.database.errors import DatabaseSchemaMismatchError
from core.database.marker import operation_lock
from core.database.snapshots import (
    read_verified_manifest,
    release_snapshot_retention,
    remove_interrupted_staging,
)
from core.database.spec import SnapshotFacts
from core.database.update_rollback import (
    UpdateSnapshot,
    capture_update_checkpoint,
    finalize_update_snapshot,
    pending_update_checkpoints,
    update_checkpoint_retries,
    update_checkpoint_state,
)
from tests.core.database.database_test_support import (
    add_note,
    notes_spec,
    raw_execute,
    rewrite_manifest,
    write_document,
)

_SETTINGS = '{"format_version": 1, "theme": "dark"}\n'


def _capture(data_dir: Path, *, operation_id: str = "upd_deferred") -> UpdateSnapshot:
    spec = notes_spec(data_dir)
    with closing(open_database(spec)) as database:
        add_note(database, "before update")
    raw_execute(
        spec.path,
        "INSERT INTO notes (body) VALUES (hex(zeroblob(65536)))",
        "DELETE FROM notes WHERE body <> 'before update'",
    )
    write_document(data_dir, "settings.json", _SETTINGS)
    captured = capture_update_checkpoint(data_dir, operation_id=operation_id, specs=(spec,))
    assert captured is not None and captured.raw is True
    return captured


def _interrupt_after_publication(
    data_dir: Path, captured: UpdateSnapshot, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lost(*_args) -> None:
        raise OSError("test interruption after publication")

    with monkeypatch.context() as fault:
        fault.setattr(finalization, "_finish_publication", lost)
        with pytest.raises(DatabaseUnavailableError):
            finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)


def test_finalization_compacts_captured_data_while_live_data_stays_available(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _capture(data_dir)
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)
    before_bytes = (raw / "notes.db").stat().st_size
    output = snapshot_root(data_dir) / captured.snapshot_id
    assert not output.exists()
    spec = notes_spec(data_dir)
    compact = finalization.copy_database

    def compact_during_live_change(source: sqlite3.Connection, destination: Path) -> bool:
        # A concurrent Runtime/operator can own the operation lock while the
        # slow SQLite copy reads only the captured file.
        with operation_lock(data_dir, timeout=0.1):
            raw_execute(
                spec.path,
                "ALTER TABLE notes ADD COLUMN later TEXT",
                "INSERT INTO notes (body, later) VALUES ('after update', 'new')",
            )
            write_document(data_dir, "settings.json", '{"format_version": 1, "theme": "light"}\n')
        return compact(source, destination)

    monkeypatch.setattr(finalization, "copy_database", compact_during_live_change)
    assert pending_update_checkpoints(data_dir) == [(captured.operation_id, captured.snapshot_id)]
    assert update_checkpoint_retries(data_dir) == {captured.snapshot_id: "automatic"}
    rollback = finalize_update_snapshot(data_dir, captured, specs=(spec,))
    assert not rollback.raw
    assert rollback.snapshot_id == captured.snapshot_id
    assert rollback.operation_id == captured.operation_id
    assert rollback.stamp == captured.stamp
    assert not pending_update_checkpoints(data_dir)
    assert (
        update_checkpoint_state(data_dir, rollback.operation_id, rollback.snapshot_id) == "verified"
    )
    verified = read_verified_manifest(data_dir, output, specs={"notes": spec})
    assert verified is not None
    assert rollback.member_hashes == {"notes": verified.members["notes"].sha256}
    assert verified.update_checkpoint
    assert verified.members["notes"].file_size < before_bytes
    assert verified.members["notes"].facts == {"note_count": 1}
    assert (output / "documents" / "settings.json").read_text(encoding="utf-8") == _SETTINGS
    assert not raw.exists()


def test_rollback_after_raw_retirement_requires_the_full_original_capture(data_dir: Path) -> None:
    with closing(open_database(notes_spec(data_dir, name="ext.sample.data"))) as extension:
        add_note(extension, "also captured")
    captured = _capture(data_dir)
    output = snapshot_root(data_dir) / captured.snapshot_id
    rollback = finalize_update_snapshot(data_dir, captured)
    assert finalize_update_snapshot(data_dir, captured) == rollback
    with pytest.raises(DatabaseCorruptError):
        finalize_update_snapshot(data_dir, replace(captured, member_hashes={}))
    # The saved raw digest alone cannot show that the compact inventory still
    # covers every captured database. Rollback would retire an omitted member.
    rewrite_manifest(output, lambda record: record["members"].pop("ext.sample.data"))
    with pytest.raises(DatabaseCorruptError):
        finalize_update_snapshot(data_dir, captured)


@pytest.mark.parametrize("damaged_member", ["database", "documents", "missing", "schema"])
def test_a_damaged_capture_never_becomes_a_verified_snapshot(
    data_dir: Path, damaged_member: str
) -> None:
    captured = _capture(data_dir)
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)
    spec = notes_spec(data_dir)
    if damaged_member == "missing":
        (raw / "notes.db").unlink()
    elif damaged_member == "schema":
        spec = notes_spec(
            data_dir, snapshot_facts=SnapshotFacts({"count": "SELECT count(*) FROM absent"})
        )
    else:
        file = raw / ("notes.db" if damaged_member == "database" else "documents/settings.json")
        with file.open("r+b") as output:
            output.write(b"changed")

    with pytest.raises(
        DatabaseSchemaMismatchError if damaged_member == "schema" else DatabaseCorruptError
    ):
        finalize_update_snapshot(data_dir, captured.snapshot_id, specs=(spec,))

    [pending] = data_store_status(data_dir)["snapshot_health"]["pending_update_checkpoints"]
    assert pending["code"] == "integrity_check_failed"
    assert update_checkpoint_retries(data_dir) == {captured.snapshot_id: "explicit"}
    assert raw.is_dir()
    assert not (snapshot_root(data_dir) / captured.snapshot_id).exists()


def test_finalization_reclaims_an_unprotected_snapshot_when_space_runs_low(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _capture(data_dir)
    seconds = count()
    monkeypatch.setattr(
        snapshots, "utc_now_timestamp", lambda: f"2026-09-01T10:00:{next(seconds):02}.000000Z"
    )
    claimed = snapshots.create_data_snapshot(data_dir, reason="claimed", retain_as="upd_kept")
    removable = snapshots.create_data_snapshot(data_dir, reason="removable")
    latest = snapshots.create_data_snapshot(data_dir, reason="latest")
    assert claimed is not None and removable is not None and latest is not None

    usage = snapshots.shutil.disk_usage
    monkeypatch.setattr(
        snapshots.shutil,
        "disk_usage",
        lambda path: usage(path)._replace(free=0 if removable.exists() else 1 << 30),
    )

    manifest = finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)

    assert manifest.snapshot_id == captured.snapshot_id
    assert not removable.exists()
    assert claimed.is_dir() and latest.is_dir()
    assert not raw_update_checkpoint_path(data_dir, captured.snapshot_id).exists()


@pytest.mark.parametrize("damage", ["document", "sequence"])
def test_lost_worker_rechecks_the_published_copy_before_retiring_raw_bytes(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    captured = _capture(data_dir)
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)
    destination = snapshot_root(data_dir) / captured.snapshot_id

    _interrupt_after_publication(data_dir, captured, monkeypatch)

    assert destination.is_dir() and raw.is_dir()
    path = destination / ("documents/settings.json" if damage == "document" else "manifest.json")
    original = path.read_bytes()
    if damage == "document":
        path.write_text("changed", encoding="utf-8")
    else:
        payload = json.loads(original)
        payload["capture_sequence"] += 1
        path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(DatabaseCorruptError):
        finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)
    assert raw.is_dir()

    path.write_bytes(original)
    assert finalization.finalize_update_snapshot(data_dir, captured.snapshot_id).snapshot_id == (
        captured.snapshot_id
    )
    assert not raw.exists()


def test_finalizer_cannot_reclaim_a_released_checkpoint(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _capture(data_dir)
    compact = finalization.copy_database

    def release_during_compaction(source: sqlite3.Connection, destination: Path) -> bool:
        release_snapshot_retention(data_dir, captured.operation_id)
        return compact(source, destination)

    monkeypatch.setattr(finalization, "copy_database", release_during_compaction)
    with pytest.raises(DatabaseUnavailableError):
        finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)

    assert raw_update_checkpoint_path(data_dir, captured.snapshot_id).is_dir()
    assert not (snapshot_root(data_dir) / captured.snapshot_id).exists()
    [pending] = data_store_status(data_dir)["snapshot_health"]["pending_update_checkpoints"]
    assert pending["state"] == "pending_verification"


def test_startup_reclaims_raw_bytes_from_an_interrupted_finalizer(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _capture(data_dir)
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)

    def lost(_path: Path) -> None:
        raise RuntimeError("test interruption after retiring raw checkpoint")

    actual_remove = finalization._remove_retired_raw
    with monkeypatch.context() as fault:
        fault.setattr(
            finalization,
            "_remove_retired_raw",
            lambda path: lost(path) if path.exists() else actual_remove(path),
        )
        with pytest.raises(RuntimeError):
            finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)

    orphan = raw.with_name(f".{captured.snapshot_id}.finalized")
    assert orphan.is_dir()
    with finalization.finalization_lock(data_dir):
        remove_interrupted_staging(data_dir)
        assert orphan.is_dir()

    remove_interrupted_staging(data_dir)

    assert not orphan.exists()
    assert read_verified_manifest(data_dir, snapshot_root(data_dir) / captured.snapshot_id)


def test_startup_reclaims_only_abandoned_raw_capture_staging(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _capture(data_dir)
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)
    partial = snapshot_staging_path(raw.parent, captured.snapshot_id)
    partial.mkdir()
    (partial / "notes.db").write_bytes(b"partial database")

    with operation_lock(data_dir), monkeypatch.context() as contended:
        contended.setattr(
            snapshots, "operation_lock", lambda directory: operation_lock(directory, timeout=0.01)
        )
        with pytest.raises(DatabaseUnavailableError):
            remove_interrupted_staging(data_dir)
        assert partial.is_dir()

    remove_interrupted_staging(data_dir)

    assert not partial.exists()
    assert raw.is_dir()


def test_startup_does_not_follow_a_linked_raw_workspace(data_dir: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside-checkpoints"
    staged = snapshot_staging_path(outside, "20261205T120000Z-deadbeef")
    staged.mkdir(parents=True)
    (staged / "notes.db").write_bytes(b"outside checkpoint workspace")
    workspace = raw_update_work_root(data_dir)
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(outside), str(workspace))
    else:
        workspace.symlink_to(outside, target_is_directory=True)

    remove_interrupted_staging(data_dir)

    assert (staged / "notes.db").read_bytes() == b"outside checkpoint workspace"


def test_retired_documents_stay_purged_even_when_an_older_worker_publishes(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = json_documents.SNAPSHOT_DOCUMENTS
    previous_catalog = {**original, "oauth_before_conversion": "oauth/*.json"}
    monkeypatch.setattr(json_documents, "SNAPSHOT_DOCUMENTS", previous_catalog)
    write_document(data_dir, "oauth/provider.json", '{"access_token": "fixture"}\n')
    captured = _capture(data_dir)
    (data_dir / "oauth" / "provider.json").unlink()
    assert "oauth/provider.json" in captured.stamp.documents
    abandoned = [
        snapshot_staging_path(root, "20261205T120000Z-deadbeef") / "documents"
        for root in (raw_update_work_root(data_dir), snapshot_root(data_dir))
    ]
    for documents in abandoned:
        write_document(documents, "oauth/provider.json", '{"access_token": "fixture"}\n')
        write_document(documents, "settings.json", _SETTINGS)
    compact = finalization.copy_database

    def purge_during_compaction(source: sqlite3.Connection, destination: Path) -> bool:
        with monkeypatch.context() as newer_runtime:
            newer_runtime.setattr(json_documents, "SNAPSHOT_DOCUMENTS", original)
            assert remove_retired_document_copies(data_dir, ("oauth/*.json",)) == 3
        return compact(source, destination)

    monkeypatch.setattr(finalization, "copy_database", purge_during_compaction)
    manifest = finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)
    destination = snapshot_root(data_dir) / captured.snapshot_id

    assert "oauth/provider.json" not in manifest.documents
    assert set(manifest.documents) == {"settings.json"}
    assert not (destination / "documents" / "oauth" / "provider.json").exists()
    for documents in abandoned:
        assert not (documents / "oauth" / "provider.json").exists()
        assert (documents / "settings.json").is_file()


@pytest.mark.parametrize("interrupt_redaction", [False, True])
def test_older_worker_settles_publication_after_a_newer_runtime_retires_documents(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, interrupt_redaction: bool
) -> None:
    current_catalog = json_documents.SNAPSHOT_DOCUMENTS
    older_catalog = {**current_catalog, "oauth_before_conversion": "oauth/*.json"}
    monkeypatch.setattr(json_documents, "SNAPSHOT_DOCUMENTS", older_catalog)
    retired_path = "oauth/provider.json"
    write_document(data_dir, retired_path, '{"access_token": "fixture"}\n')
    captured = _capture(data_dir)
    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)
    destination = snapshot_root(data_dir) / captured.snapshot_id
    _interrupt_after_publication(data_dir, captured, monkeypatch)
    original_manifest = (destination / "manifest.json").read_bytes()
    retired_copy = destination / "documents" / retired_path
    assert retired_copy.is_file()
    assert (raw / "documents" / retired_path).is_file()

    def lost_before_published_cleanup(_data_dir: Path) -> None:
        raise OSError("test interruption after recording raw redaction")

    with monkeypatch.context() as newer_runtime:
        newer_runtime.setattr(json_documents, "SNAPSHOT_DOCUMENTS", current_catalog)
        if interrupt_redaction:
            newer_runtime.setattr(snapshots, "_published_children", lost_before_published_cleanup)
            with pytest.raises(OSError):
                remove_retired_document_copies(data_dir, ("oauth/*.json",))
        else:
            assert remove_retired_document_copies(data_dir, ("oauth/*.json",)) == 2
    assert not (raw / "documents" / retired_path).exists()
    assert retired_copy.exists() == interrupt_redaction

    # An unrelated missing document is still corruption, even after redaction.
    settings = destination / "documents" / "settings.json"
    settings.unlink()
    with pytest.raises(DatabaseCorruptError):
        finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)
    assert raw.is_dir()
    settings.write_text(_SETTINGS, encoding="utf-8", newline="\n")

    # A redaction for a different captured document cannot authorize the omission.
    evidence_path = raw / "checkpoint-redactions.json"
    original_evidence = evidence_path.read_bytes()
    evidence = json.loads(original_evidence)
    evidence["documents"][retired_path]["sha256"] = "0" * 64
    evidence_path.write_text(json.dumps(evidence), encoding="utf-8", newline="\n")
    with pytest.raises(DatabaseCorruptError):
        finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)
    assert raw.is_dir()
    evidence_path.write_bytes(original_evidence)

    verified = finalization.finalize_update_snapshot(
        data_dir, captured.snapshot_id, expected_raw_hashes=captured.member_hashes
    )
    assert set(verified.documents) == {"settings.json"}
    assert not raw.exists()
    assert not retired_copy.exists()
    assert (destination / "manifest.json").read_bytes() == original_manifest
    with monkeypatch.context() as newer_runtime:
        newer_runtime.setattr(json_documents, "SNAPSHOT_DOCUMENTS", current_catalog)
        assert read_verified_manifest(data_dir, destination) == verified


@pytest.mark.parametrize("damaged_record", ["checkpoint.json", "checkpoint-redactions.json"])
def test_damaged_checkpoint_metadata_does_not_keep_retired_document_copies(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, damaged_record: str
) -> None:
    current_catalog = json_documents.SNAPSHOT_DOCUMENTS
    older_catalog = {**current_catalog, "oauth_before_conversion": "oauth/*.json"}
    retired_path = "oauth/provider.json"
    with monkeypatch.context() as older_runtime:
        older_runtime.setattr(json_documents, "SNAPSHOT_DOCUMENTS", older_catalog)
        write_document(data_dir, retired_path, '{"access_token": "fixture"}\n')
        captured = _capture(data_dir)
        _interrupt_after_publication(data_dir, captured, monkeypatch)

    raw = raw_update_checkpoint_path(data_dir, captured.snapshot_id)
    published = snapshot_root(data_dir) / captured.snapshot_id
    damage = raw / damaged_record
    damage.write_bytes(b"{")

    assert remove_retired_document_copies(data_dir, ("oauth/*.json",)) == 2

    for checkpoint in (raw, published):
        assert not (checkpoint / "documents" / retired_path).exists()
        assert (checkpoint / "documents/settings.json").read_text(encoding="utf-8") == _SETTINGS
    assert damage.read_bytes() == b"{"
    assert read_verified_manifest(data_dir, published)
    with pytest.raises(DatabaseCorruptError):
        finalization.finalize_update_snapshot(data_dir, captured.snapshot_id)


@pytest.mark.parametrize(
    "unreadable", ["checkpoint.json", "checkpoint-redactions.json", "workspace"]
)
def test_retired_document_purge_isolates_unreadable_checkpoint_evidence(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    older_catalog = {
        **json_documents.SNAPSHOT_DOCUMENTS,
        "oauth_before_conversion": "oauth/*.json",
    }
    retired_path = "oauth/provider.json"
    token = '{"access_token": "fixture"}\n'
    with monkeypatch.context() as older_runtime:
        older_runtime.setattr(json_documents, "SNAPSHOT_DOCUMENTS", older_catalog)
        write_document(data_dir, retired_path, token)
        blocked = _capture(data_dir)
        _interrupt_after_publication(data_dir, blocked, monkeypatch)
        other = _capture(data_dir, operation_id="upd_other")
        _interrupt_after_publication(data_dir, other, monkeypatch)

    raw_root = raw_update_work_root(data_dir)
    root = snapshot_root(data_dir)
    blocked_raw = raw_update_checkpoint_path(data_dir, blocked.snapshot_id)
    blocked_copies = [
        folder / "documents" / retired_path for folder in (blocked_raw, root / blocked.snapshot_id)
    ]
    other_copies = [
        folder / "documents" / retired_path
        for folder in (
            raw_update_checkpoint_path(data_dir, other.snapshot_id),
            root / other.snapshot_id,
        )
    ]
    staging = snapshot_staging_path(root, "20261205T120000Z-deadbeef") / "documents"
    write_document(staging, retired_path, token)
    if unreadable == "checkpoint-redactions.json":
        (blocked_raw / unreadable).write_text(
            json.dumps({"format_version": 1, "snapshot_id": blocked.snapshot_id, "documents": {}}),
            encoding="utf-8",
        )
    read_text = Path.read_text
    iterdir = Path.iterdir

    def read_record(path: Path, **kwargs) -> str:
        if path == blocked_raw / unreadable:
            raise PermissionError("test denial reading checkpoint evidence")
        return read_text(path, **kwargs)

    def list_directory(path: Path) -> Iterator[Path]:
        if unreadable == "workspace" and path == raw_root:
            raise PermissionError("test denial listing raw checkpoint inventory")
        return iterdir(path)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(Path, "read_text", read_record)
        unavailable.setattr(Path, "iterdir", list_directory)
        with pytest.raises((DatabaseUnavailableError, PermissionError)):
            remove_retired_document_copies(data_dir, ("oauth/*.json",))

    assert all(copy.is_file() for copy in blocked_copies)
    assert [copy.is_file() for copy in other_copies] == [unreadable == "workspace"] * 2
    assert not (staging / retired_path).exists()
    assert remove_retired_document_copies(data_dir, ("oauth/*.json",)) == (
        4 if unreadable == "workspace" else 2
    )
    assert all(not copy.exists() for copy in (*blocked_copies, *other_copies))
