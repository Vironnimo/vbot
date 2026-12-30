"""When an update may move from its offline checkpoint to candidate startup."""

from __future__ import annotations

import hashlib
import sqlite3
import stat
import sys
from collections.abc import Callable
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest

from core.database import (
    DatabaseCorruptError,
    DatabaseUnavailableError,
    capture_update_checkpoint,
    create_data_snapshot,
    create_update_snapshot,
    data_store_status,
    find_update_snapshot,
    list_data_snapshots,
    open_database,
    read_marker,
    snapshot_root,
)
from core.database import _snapshot_source as snapshot_source
from core.database import _update_checkpoint as checkpoint_module
from core.database._snapshot_retention import retained_snapshot_id
from core.database._update_checkpoint_health import record_checkpoint_verification_failure
from core.database.update_rollback import (
    data_changed_since,
    finalize_update_snapshot,
    has_raw_update_checkpoint,
    pending_update_checkpoints,
    update_checkpoint_member_identity,
    update_checkpoint_retries,
    update_checkpoint_state,
)
from core.utils import atomic
from tests.core.database.database_test_support import (
    add_note,
    manifest_payload,
    notes_spec,
    rewrite_manifest,
    write_document,
)


def _closed_database(data_dir: Path, name: str = "notes") -> Path:
    spec = notes_spec(data_dir, name=name)
    with closing(open_database(spec)) as database:
        add_note(database, f"before update in {name}")
    return spec.path


def test_pending_checkpoints_keep_capture_order_through_reverse_publication(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _closed_database(data_dir)
    # Sorting by ascending id or descending wall time would put the first capture first.
    early = "2000-01-01T00:00:00.000000Z"
    late = "2099-01-01T00:00:00.000000Z"
    ids = iter(["20000101T000000Z-00000001", "20990101T000000Z-00000002"])
    times = iter([late, early])
    monkeypatch.setattr(checkpoint_module, "_new_snapshot_id", lambda: next(ids))
    monkeypatch.setattr(checkpoint_module, "utc_now_timestamp", lambda: next(times))
    first = capture_update_checkpoint(data_dir, operation_id="upd_first")
    second = capture_update_checkpoint(data_dir, operation_id="upd_second")
    assert first and first.raw and second and second.raw
    assert pending_update_checkpoints(data_dir) == [
        ("upd_second", second.snapshot_id),
        ("upd_first", first.snapshot_id),
    ]
    pending = data_store_status(data_dir)["snapshot_health"]["pending_update_checkpoints"]
    assert [(item["snapshot_id"], item["captured_at"]) for item in pending] == [
        (second.snapshot_id, early),
        (first.snapshot_id, late),
    ]

    finalize_update_snapshot(data_dir, second)
    finalize_update_snapshot(data_dir, first)
    assert [path.name for path in list_data_snapshots(data_dir)] == [
        second.snapshot_id,
        first.snapshot_id,
    ]


@pytest.mark.parametrize("raw", [False, True], ids=["published", "pending"])
def test_repaired_capture_cannot_displace_a_newer_manual_snapshot(
    data_dir: Path, raw: bool
) -> None:
    _closed_database(data_dir)
    pending = None
    if raw:
        pending = capture_update_checkpoint(data_dir, operation_id="upd_pending")
        assert pending is not None and pending.raw
        directory = checkpoint_module.raw_update_checkpoint_path(data_dir, pending.snapshot_id)
        metadata = directory / checkpoint_module.RAW_CHECKPOINT_MANIFEST_NAME
    else:
        previous = create_data_snapshot(data_dir, reason="previous")
        assert previous is not None
        metadata = previous / "manifest.json"
    original = metadata.read_bytes()
    metadata.write_bytes(b"{")
    manual = create_data_snapshot(data_dir, reason="manual")
    assert manual is not None and manifest_payload(manual)["capture_sequence"] == 2
    metadata.write_bytes(original)
    if pending is not None:
        finalize_update_snapshot(data_dir, pending)
    assert list_data_snapshots(data_dir)[0] == manual


@pytest.mark.parametrize("obstacle", ["manifest", "raw", "counter", "exhausted"])
def test_a_capture_cannot_guess_or_wrap_its_sequence(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    obstacle: str,
) -> None:
    _closed_database(data_dir)
    previous = create_data_snapshot(data_dir, reason="before")
    assert previous is not None
    if obstacle == "manifest":
        deny_access(previous / "manifest.json")
    elif obstacle == "raw":
        pending = capture_update_checkpoint(data_dir, operation_id="upd_pending")
        assert pending is not None and pending.raw
        deny_access(
            checkpoint_module.raw_update_checkpoint_path(data_dir, pending.snapshot_id)
            / "checkpoint.json"
        )
    elif obstacle == "counter":
        (snapshot_root(data_dir) / "capture-sequence.json").write_bytes(b"{")
    else:
        rewrite_manifest(previous, lambda payload: payload.update(capture_sequence=2**63 - 1))

    assert create_data_snapshot(data_dir, reason="cannot allocate") is None
    with pytest.raises(DatabaseUnavailableError):
        capture_update_checkpoint(data_dir, operation_id="upd_blocked")
    monkeypatch.undo()
    assert list_data_snapshots(data_dir) == [previous]
    if obstacle != "exhausted":
        if obstacle == "counter":
            (snapshot_root(data_dir) / "capture-sequence.json").unlink()
        retry = create_data_snapshot(data_dir, reason="retry")
        assert retry is not None
        assert manifest_payload(retry)["capture_sequence"] == (3 if obstacle == "raw" else 2)


@pytest.mark.parametrize("raw", [False, True], ids=["verified", "raw"])
def test_activation_requires_an_intact_checkpoint_member(data_dir: Path, raw: bool) -> None:
    _closed_database(data_dir)
    capture = capture_update_checkpoint if raw else create_update_snapshot
    snapshot = capture(data_dir, operation_id="upd_candidate")
    assert snapshot is not None and snapshot.raw is raw
    marker = read_marker(data_dir)
    assert marker is not None
    assert (
        update_checkpoint_member_identity(
            data_dir, snapshot.operation_id, snapshot.snapshot_id, "notes"
        )
        == marker.databases["notes"].database_id
    )

    directory = (
        checkpoint_module.raw_update_checkpoint_path(data_dir, snapshot.snapshot_id)
        if raw
        else snapshot_root(data_dir) / snapshot.snapshot_id
    )
    member = directory / "notes.db"
    with member.open("r+b") as stream:
        stream.truncate(member.stat().st_size - 1)
    assert (
        update_checkpoint_member_identity(
            data_dir, snapshot.operation_id, snapshot.snapshot_id, "notes"
        )
        is None
    )


@pytest.mark.durable
def test_offline_capture_publishes_only_durable_private_bytes(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _closed_database(data_dir)
    extension = _closed_database(data_dir, "ext.sample.data")
    (data_dir / "settings.json").write_text('{"format_version": 1}\n', encoding="utf-8")
    notes.chmod(0o400)
    (data_dir / "settings.json").chmod(0o400)
    Path(f"{extension}-wal").touch()
    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", lambda *_a, **_kw: pytest.fail("must not open SQLite"))
        patched.setattr(
            snapshot_source, "_sha256", lambda *_a, **_kw: pytest.fail("must not rehash the source")
        )
        snapshot = capture_update_checkpoint(data_dir, operation_id="upd_raw")
    assert snapshot is not None and snapshot.raw
    raw = checkpoint_module.read_raw_update_checkpoint(data_dir, snapshot.snapshot_id)
    assert raw is not None and raw.operation_id == snapshot.operation_id
    directory = checkpoint_module.raw_update_checkpoint_path(data_dir, snapshot.snapshot_id)
    for name, live in {"notes": notes, "ext.sample.data": extension}.items():
        member = raw.members[name]
        copy = directory / member.file
        assert copy.read_bytes() == live.read_bytes()
        assert snapshot.member_hashes[name] == hashlib.sha256(copy.read_bytes()).hexdigest()
        assert stat.S_IMODE(copy.stat().st_mode) == stat.S_IMODE(live.stat().st_mode) == member.mode
    settings = directory / "documents" / "settings.json"
    assert stat.S_IMODE(settings.stat().st_mode) == raw.document_modes["settings.json"]
    assert not list_data_snapshots(data_dir)
    assert data_changed_since(data_dir, snapshot) is None
    assert find_update_snapshot(data_dir, "upd_raw") == snapshot.snapshot_id
    assert has_raw_update_checkpoint(data_dir, "upd_raw", snapshot.snapshot_id)
    with pytest.raises(DatabaseCorruptError):
        has_raw_update_checkpoint(data_dir, "upd_other", snapshot.snapshot_id)
    assert checkpoint_module.raw_update_checkpoint_ids(data_dir) == {snapshot.snapshot_id}
    assert (
        update_checkpoint_state(data_dir, "upd_raw", snapshot.snapshot_id) == "pending_verification"
    )
    assert update_checkpoint_state(data_dir, "upd_other", snapshot.snapshot_id) == "unavailable"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows can refuse a read during replace")
def test_retry_evidence_outlasts_a_windows_replace_before_classifying_checkpoint_damage(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _closed_database(data_dir)
    snapshot = capture_update_checkpoint(data_dir, operation_id="upd_candidate")
    assert snapshot is not None and snapshot.raw
    record_checkpoint_verification_failure(
        data_dir, snapshot.snapshot_id, DatabaseCorruptError("bad hash")
    )
    directory = checkpoint_module.raw_update_checkpoint_path(data_dir, snapshot.snapshot_id)
    failure_path = directory / "verification.json"
    open_file = Path.open
    retries: list[float] = []

    def read(path, *args, **kwargs):
        if path == failure_path and not retries:
            raise PermissionError("temporary sharing violation")
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(atomic, "_sleep", retries.append)
    monkeypatch.setattr(Path, "open", read)
    assert update_checkpoint_retries(data_dir) == {snapshot.snapshot_id: "explicit"}
    assert len(retries) == 1


def test_snapshot_status_rejects_an_oversized_replacement_of_the_verification_record(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _closed_database(data_dir)
    snapshot = capture_update_checkpoint(data_dir, operation_id="upd_candidate")
    assert snapshot is not None and snapshot.raw
    record_checkpoint_verification_failure(
        data_dir, snapshot.snapshot_id, DatabaseCorruptError("bad hash")
    )
    directory = checkpoint_module.raw_update_checkpoint_path(data_dir, snapshot.snapshot_id)
    failure_path = directory / "verification.json"
    oversized_status = failure_path.read_bytes().ljust(1025, b" ")
    open_file = Path.open

    def read(path, *args, **kwargs):
        if path == failure_path:
            return BytesIO(oversized_status)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read)
    assert (
        update_checkpoint_state(data_dir, snapshot.operation_id, snapshot.snapshot_id)
        == "unavailable"
    )


@pytest.mark.parametrize("during", ["before stat", "before read"])
def test_a_checkpoint_retired_during_polling_is_absent(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    _closed_database(data_dir)
    snapshot = capture_update_checkpoint(data_dir, operation_id="upd_candidate")
    assert snapshot is not None and snapshot.raw
    directory = checkpoint_module.raw_update_checkpoint_path(data_dir, snapshot.snapshot_id)
    metadata = directory / checkpoint_module.RAW_CHECKPOINT_MANIFEST_NAME
    retired = directory.with_name(f".{directory.name}.finalized")

    if during == "before stat":
        present = checkpoint_module._directory_present

        def retire_after_directory_check(path: Path) -> bool:
            found = present(path)
            if found and path == directory:
                path.rename(retired)
            return found

        monkeypatch.setattr(checkpoint_module, "_directory_present", retire_after_directory_check)
    else:
        read = Path.read_text

        def retire_before_read(
            path: Path,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> str:
            if path == metadata:
                directory.rename(retired)
            return read(path, encoding=encoding, errors=errors, newline=newline)

        monkeypatch.setattr(Path, "read_text", retire_before_read)

    assert not has_raw_update_checkpoint(data_dir, snapshot.operation_id, snapshot.snapshot_id)
    assert not pending_update_checkpoints(data_dir, {snapshot.snapshot_id})
    assert retired.is_dir()


@pytest.mark.parametrize("reason", ["wal", "journal", "capacity"])
def test_ineligible_raw_capture_uses_the_verified_path(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    notes = _closed_database(data_dir)
    if reason in {"wal", "journal"}:
        with closing(sqlite3.connect(notes, isolation_level=None)) as connection:
            if reason == "wal":
                connection.execute("PRAGMA journal_mode=WAL")
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            else:
                connection.execute("PRAGMA journal_mode=PERSIST")
            connection.execute("UPDATE notes SET body = 'committed before update'")
        assert Path(f"{notes}-{reason}").stat().st_size > 0
    else:

        def reserve(_data_dir: Path, needed: int, *, reclaim: bool, space_at: Path) -> bool:
            assert space_at == checkpoint_module.raw_update_work_root(data_dir)
            assert needed >= notes.stat().st_size * 2
            assert not reclaim
            return False

        monkeypatch.setattr(checkpoint_module, "_make_room", reserve)
    snapshot = capture_update_checkpoint(data_dir, operation_id="upd_eager")
    assert snapshot is not None and not snapshot.raw
    (verified,) = list_data_snapshots(data_dir)
    assert verified.name == snapshot.snapshot_id
    if reason != "capacity":
        with closing(sqlite3.connect(verified / "notes.db")) as copy:
            assert copy.execute("SELECT body FROM notes").fetchone() == ("committed before update",)
    assert not checkpoint_module.raw_update_checkpoint_ids(data_dir)
    assert update_checkpoint_state(data_dir, "upd_eager", snapshot.snapshot_id) is None


@pytest.mark.parametrize(
    "failure",
    ["source changed during copy", "source changed after claim", "interrupted publication"],
)
def test_failed_raw_capture_cannot_be_used_and_discards_partial_data(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _closed_database(data_dir)
    write_document(data_dir, "settings.json", '{"format_version": 1}\n')
    retain_as = "known_checkpoint"
    previous = create_data_snapshot(data_dir, reason="a retained checkpoint", retain_as=retain_as)
    assert previous is not None
    root = checkpoint_module.raw_update_work_root(data_dir)
    root.mkdir()
    abandoned = root / ".20261205T123400Z-a0b1c2d3.99.partial"
    abandoned.mkdir()
    (abandoned / "unfinished").write_bytes(b"unfinished checkpoint")
    if failure == "source changed during copy":
        copy_database = checkpoint_module._copy_database_bytes

        def change_during_copy(source: Path, requested: Path) -> tuple[int, str, int]:
            copied = copy_database(source, requested)
            write_document(data_dir, "settings.json", '{"format_version": 1, "theme": "light"}\n')
            return copied

        monkeypatch.setattr(checkpoint_module, "_copy_database_bytes", change_during_copy)
    elif failure == "source changed after claim":
        require_unchanged = snapshot_source.OfflineSnapshotSource.require_unchanged

        def change_after_claim(
            source: snapshot_source.OfflineSnapshotSource, directory: Path
        ) -> None:
            claim = retained_snapshot_id(directory, "upd_interrupted")
            if claim is not None:
                assert retained_snapshot_id(directory, retain_as) == claim
                write_document(
                    directory, "settings.json", '{"format_version": 1, "theme": "light"}\n'
                )
            require_unchanged(source, directory)

        monkeypatch.setattr(
            snapshot_source.OfflineSnapshotSource, "require_unchanged", change_after_claim
        )
    else:

        def interrupted_publish(_partial: Path, final: Path, *, write_through: bool) -> None:
            assert write_through
            assert final.parent == root
            assert retained_snapshot_id(data_dir, "upd_interrupted") == final.name
            assert retained_snapshot_id(data_dir, retain_as) == final.name
            raise OSError("the directory could not be published")

        monkeypatch.setattr(checkpoint_module, "replace_path", interrupted_publish)
    with pytest.raises(DatabaseUnavailableError):
        capture_update_checkpoint(data_dir, operation_id="upd_interrupted", retain_as=retain_as)
    assert not list(root.iterdir())
    assert find_update_snapshot(data_dir, "upd_interrupted") is None
    assert retained_snapshot_id(data_dir, "upd_interrupted") is None
    assert retained_snapshot_id(data_dir, retain_as) == previous.name
