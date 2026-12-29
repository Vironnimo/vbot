"""The JSON document set of data snapshots: capture, verification and set restore."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest

from core.database import (
    DatabaseCorruptError,
    DatabaseUnavailableError,
    _documents,
    create_data_snapshot,
    data_store_status,
    list_data_snapshots,
    open_database,
    read_incident,
    read_maintenance,
    read_verified_manifest,
    remove_retired_document_copies,
    restore_data_snapshot,
    snapshot_root,
    snapshot_summaries,
)
from core.database import snapshots as snapshots_module
from core.database.recovery import quarantine_root
from core.database.snapshots import SNAPSHOT_MANIFEST_NAME
from tests.core.database.database_test_support import (
    add_note,
    manifest_payload,
    notes_spec,
    rewrite_manifest,
    snapshot_with_notes,
    stored_bodies,
    write_document,
)
from tests.directory_links import link_directory

_DOCUMENTS = {
    "settings.json": '{"format_version": 1, "theme": "dark"}\n',
    "agents/main/agent.json": '{"format_version": 1, "id": "main"}\n',
    "secrets.json": '{"format_version": 1, "credentials": {"KEY": "secret"}}\n',
}


def _with_documents(data_dir: Path) -> Path:
    for relative, text in _DOCUMENTS.items():
        write_document(data_dir, relative, text)
    return snapshot_with_notes(data_dir, "saved")


def _status_snapshot_ids(data_dir: Path) -> list[str]:
    """The snapshots the status lists from their manifests, without rehashing."""
    return [item["snapshot_id"] for item in data_store_status(data_dir)["snapshots"]]


@pytest.mark.parametrize("conflict", ["destination-directory", "parent-file", "quarantine-link"])
def test_restore_checks_document_destinations_before_replacing_database_members(
    data_dir: Path, tmp_path: Path, conflict: str
) -> None:
    snapshot = _with_documents(data_dir)
    database = open_database(notes_spec(data_dir))
    try:
        add_note(database, "later")
    finally:
        database.close()
    if conflict == "destination-directory":
        settings = data_dir / "settings.json"
        settings.unlink()
        settings.mkdir()
        blocker = settings / "keep.txt"
    elif conflict == "parent-file":
        blocker = data_dir / "agents" / "main"
        (blocker / "agent.json").unlink()
        blocker.rmdir()
    else:
        blocker = data_dir / "settings.json"
        outside = tmp_path / "outside"
        outside.mkdir()
        quarantine_root(data_dir).mkdir()
        link_directory(quarantine_root(data_dir) / "json-documents", outside)
    blocker.write_text("unrelated", encoding="utf-8")

    for check_only in (True, False):
        with pytest.raises(DatabaseUnavailableError):
            restore_data_snapshot(data_dir, snapshot, documents=True, check_only=check_only)
        assert read_maintenance(data_dir) is None
        assert read_incident(data_dir, "notes") is None
        assert stored_bodies(notes_spec(data_dir)) == ["saved", "later"]
        assert blocker.read_text(encoding="utf-8") == "unrelated"


def test_a_snapshot_holds_every_durable_document_and_nothing_else(data_dir: Path) -> None:
    write_document(data_dir, "agents/main/notes.txt", "not a document")
    write_document(data_dir, "agents/.main.json", "{}")
    write_document(data_dir, ".settings.json.tmp", "{}")
    write_document(data_dir, "workspaces/main/project.json", "{}")
    # Blob sidecars stay out: a snapshot holds no blobs.
    write_document(data_dir, "artifacts/attachments/att_000000000001.json", "{}")

    snapshot = _with_documents(data_dir)

    documents = manifest_payload(snapshot)["documents"]
    assert sorted(documents) == sorted(_DOCUMENTS)
    for relative, text in _DOCUMENTS.items():
        copy = snapshot / "documents" / relative
        assert copy.read_text(encoding="utf-8") == text
        assert documents[relative]["file_size"] == copy.stat().st_size
        assert len(documents[relative]["sha256"]) == 64
    summary = snapshot_summaries(data_dir)[0]
    assert summary["documents"] == {
        "count": 3,
        "file_size": sum(len(text.encode()) for text in _DOCUMENTS.values()),
    }
    assert "secret" not in json.dumps(summary)


@pytest.mark.durable
def test_a_published_snapshot_syncs_new_document_directories_and_its_root(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[Path] = []
    published: list[Path] = []

    def publish(source: Path, target: Path) -> None:
        publish_snapshot(source, target)
        published.append(source)
        assert synced == [
            source / "documents" / "agents" / "main",
            source / "documents" / "agents",
            source / "documents",
            source,
        ]

    publish_snapshot = snapshots_module.replace_path
    monkeypatch.setattr(_documents, "fsync_dir", synced.append)
    monkeypatch.setattr(snapshots_module, "fsync_dir", synced.append)
    monkeypatch.setattr(snapshots_module, "replace_path", publish)

    snapshot = _with_documents(data_dir)

    assert len(published) == 1
    assert synced[-2:] == [snapshot.parent, data_dir]


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(
            0o640,
            id="group-readable",
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits"),
        ),
        # The read-only attribute on Windows, owner read only on POSIX.
        pytest.param(stat.S_IREAD, id="read-only"),
    ],
)
def test_a_document_keeps_its_permissions_through_snapshots_and_restores(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    original = '{"format_version": 1}\n'
    token = write_document(data_dir, "cron/jobs.json", original)
    token.chmod(mode)
    permissions = stat.S_IMODE(token.stat().st_mode)

    previous_umask = os.umask(0o077)
    try:
        first = snapshot_with_notes(data_dir, "saved")
    finally:
        os.umask(previous_umask)
    copy = first / "documents" / "cron" / "jobs.json"
    assert stat.S_IMODE(copy.stat().st_mode) == permissions
    # A failed attempt and retention remove copies whatever their bits.
    with monkeypatch.context() as patched:
        patched.setattr(snapshots_module, "verify_database_file", _corrupt)
        assert create_data_snapshot(data_dir, reason="test") is None
    assert not [path for path in snapshot_root(data_dir).iterdir() if path.name.startswith(".")]
    monkeypatch.setattr(snapshots_module, "SNAPSHOT_KEEP_COUNT", 1)
    second = snapshot_with_notes(data_dir)
    assert not first.exists()

    token.chmod(stat.S_IREAD | stat.S_IWRITE)
    for check_only in (True, False):
        result = restore_data_snapshot(
            data_dir, second, names=(), documents=True, check_only=check_only
        )
        assert result.documents is not None and result.documents.restored == ("cron/jobs.json",)
    assert stat.S_IMODE(token.stat().st_mode) == permissions
    same = restore_data_snapshot(data_dir, second, names=(), documents=True)
    assert same.documents is not None and not same.documents.changed

    token.chmod(stat.S_IREAD | stat.S_IWRITE)
    token.write_text('{"format_version": 1, "changed": true}\n', encoding="utf-8")
    restore_data_snapshot(data_dir, second, names=(), documents=True)

    assert token.read_text(encoding="utf-8") == original
    assert stat.S_IMODE(token.stat().st_mode) == permissions


def _corrupt(*_args: object, **_kwargs: object) -> NoReturn:
    raise DatabaseCorruptError("test sentinel")


def test_a_linked_document_is_not_a_member(data_dir: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = data_dir / "settings.json"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("creating symbolic links is not permitted")

    snapshot = snapshot_with_notes(data_dir, "saved")

    assert manifest_payload(snapshot)["documents"] == {}


def test_a_tampered_document_fails_the_snapshot_but_not_its_database_members(
    data_dir: Path,
) -> None:
    snapshot = _with_documents(data_dir)
    copy = snapshot / "documents" / "settings.json"
    copy.write_bytes(copy.read_bytes().replace(b"dark", b"pale"))

    assert read_verified_manifest(data_dir, snapshot) is None
    assert list_data_snapshots(data_dir) == []
    with pytest.raises(DatabaseCorruptError, match="settings.json hash mismatch"):
        restore_data_snapshot(data_dir, snapshot, names=(), documents=True)
    # Corruption auto-restore needs only the affected database member.
    notes_spec(data_dir).path.write_bytes(b"damaged")
    assert stored_bodies(notes_spec(data_dir)) == ["saved"]
    incident = read_incident(data_dir, "notes")
    assert incident is not None
    assert incident["restored_snapshot_id"] == snapshot.name


def test_a_missing_document_copy_hides_the_snapshot_from_status(data_dir: Path) -> None:
    snapshot = _with_documents(data_dir)
    (snapshot / "documents" / "agents" / "main" / "agent.json").unlink()

    assert _status_snapshot_ids(data_dir) == []
    assert read_verified_manifest(data_dir, snapshot) is None


def test_a_manifest_with_a_malformed_document_set_is_not_a_snapshot(data_dir: Path) -> None:
    snapshot = _with_documents(data_dir)
    original = manifest_payload(snapshot)
    documents = original["documents"]
    entry = {"file_size": 1, "sha256": "0" * 64}
    malformed: dict[str, Any] = {
        "missing-set": {key: value for key, value in original.items() if key != "documents"},
        "missing-field": {
            **original,
            "documents": {**documents, "settings.json": {"file_size": 1}},
        },
    }
    for path in (
        "../settings.json",  # A dot segment escapes or hides.
        "/settings.json",  # An empty segment.
        "C:/settings.json",  # A drive or a backslash.
        "Settings.json",  # Differs from another document only in case.
    ):
        malformed[path] = {**original, "documents": {**documents, path: entry}}

    for case, payload in malformed.items():
        (snapshot / SNAPSHOT_MANIFEST_NAME).write_text(json.dumps(payload), encoding="utf-8")
        assert list_data_snapshots(data_dir) == [], case
        assert _status_snapshot_ids(data_dir) == [], case


def test_capture_refuses_live_document_names_its_manifest_cannot_distinguish(
    data_dir: Path,
) -> None:
    # These names casefold identically, but can coexist even on ordinary NTFS.
    first = write_document(data_dir, "agents/Straße/agent.json", "{}")
    second = write_document(data_dir, "agents/Strasse/agent.json", "{}")
    if first.samefile(second):
        pytest.skip("this filesystem resolves both spellings to the same file")
    open_database(notes_spec(data_dir)).close()
    assert create_data_snapshot(data_dir, reason="operator") is None
    assert data_store_status(data_dir)["snapshot_health"]["state"] == "degraded"
    assert list_data_snapshots(data_dir) == []


def test_an_older_vbot_ignores_documents_and_fields_a_newer_one_added(data_dir: Path) -> None:
    snapshot = _with_documents(data_dir)
    future = write_document(data_dir, "future/state.json", '{"format_version": 1}\n')

    def newer(payload: dict[str, Any]) -> None:
        payload["documents"]["settings.json"]["encoding"] = "utf-8"
        # A document kind this vBot does not know; its copy is not even there.
        payload["documents"]["future/state.json"] = {"file_size": 1, "sha256": "0" * 64}

    rewrite_manifest(snapshot, newer)
    write_document(data_dir, "settings.json", '{"format_version": 1, "theme": "light"}\n')

    assert list_data_snapshots(data_dir) == [snapshot]
    assert snapshot_summaries(data_dir)[0]["documents"]["count"] == len(_DOCUMENTS)
    result = restore_data_snapshot(data_dir, snapshot, names=(), documents=True)

    assert result.documents is not None
    assert result.documents.restored == ("settings.json",)
    assert result.documents.removed == ()
    assert (data_dir / "settings.json").read_text(encoding="utf-8") == _DOCUMENTS["settings.json"]
    assert future.read_text(encoding="utf-8") == '{"format_version": 1}\n'


@pytest.mark.durable
def test_the_document_set_is_restored_as_one_unit(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, deny_access: Callable[[Path], None]
) -> None:
    snapshot = _with_documents(data_dir)
    database = open_database(notes_spec(data_dir))
    add_note(database, "later")
    database.close()
    write_document(data_dir, "settings.json", '{"format_version": 1, "theme": "light"}\n')
    (data_dir / "agents" / "main" / "agent.json").unlink()
    (data_dir / "agents" / "main").rmdir()
    extra = write_document(data_dir, "channels/new/channel.json", '{"format_version": 1}\n')
    # A credential set after the snapshot: the Secret Store is never rolled back.
    secrets = '{"format_version": 1, "credentials": {"KEY": "newer"}}\n'
    kept_secret = write_document(data_dir, "secrets.json", secrets)
    deny_access(kept_secret)

    plan = restore_data_snapshot(data_dir, snapshot, names=(), documents=True, check_only=True)
    assert plan.databases == ()
    assert plan.documents is not None
    assert plan.documents.restored == ("agents/main/agent.json", "settings.json")
    assert plan.documents.removed == ("channels/new/channel.json",)

    synced: set[Path] = set()
    real_sync = _documents.fsync_dir
    real_replace = os.replace

    def record_sync(directory: Path) -> None:
        real_sync(directory)
        synced.add(directory)

    def check_replace(source: str | Path, destination: str | Path) -> None:
        target = Path(destination)
        if target.is_relative_to(quarantine_root(data_dir)):
            required = {path for path in target.parent.parents if path.is_relative_to(data_dir)}
            assert required <= synced
        if target == data_dir / "agents" / "main" / "agent.json":
            assert {data_dir, data_dir / "agents", target.parent} <= synced
        real_replace(source, destination)

    with monkeypatch.context() as patched:
        patched.setattr(_documents, "fsync_dir", record_sync)
        patched.setattr(os, "replace", check_replace)
        result = restore_data_snapshot(data_dir, snapshot, names=(), documents=True)

    monkeypatch.undo()
    for relative, text in _DOCUMENTS.items():
        if relative != "secrets.json":
            assert data_dir.joinpath(*relative.split("/")).read_text(encoding="utf-8") == text
    assert (data_dir / "secrets.json").read_text(encoding="utf-8") == secrets
    assert not extra.exists()
    assert result.documents is not None
    assert result.documents.quarantine is not None
    assert result.documents.quarantine.parent == quarantine_root(data_dir) / "json-documents"
    kept = result.documents.quarantine
    assert "light" in (kept / "settings.json").read_text(encoding="utf-8")
    assert (kept / "channels" / "new" / "channel.json").is_file()
    assert not (kept / "secrets.json").exists()
    # Databases were not selected.
    assert stored_bodies(notes_spec(data_dir)) == ["saved", "later"]
    assert read_maintenance(data_dir) is None

    # A snapshot taken before the plaintext conversion holds no Secret Store:
    # restoring it keeps the one that now holds the credentials.
    def before_conversion(payload: dict[str, Any]) -> None:
        del payload["documents"]["secrets.json"]

    rewrite_manifest(snapshot, before_conversion)
    (snapshot / "documents" / "secrets.json").unlink()
    write_document(data_dir, "settings.json", '{"format_version": 1, "theme": "light"}\n')

    result = restore_data_snapshot(data_dir, snapshot, names=(), documents=True)

    assert result.documents is not None
    assert result.documents.restored == ("settings.json",)
    assert result.documents.removed == ()
    assert (data_dir / "secrets.json").read_text(encoding="utf-8") == secrets


def test_an_unchanged_document_set_moves_nothing(data_dir: Path) -> None:
    snapshot = _with_documents(data_dir)

    result = restore_data_snapshot(data_dir, snapshot, names=(), documents=True)

    assert result.documents is not None
    assert not result.documents.changed
    assert not quarantine_root(data_dir).exists()


@pytest.mark.parametrize(
    "folder_path,in_snapshot", [("agents/main", True), ("cron", True), ("cron", False)]
)
def test_restoring_after_a_change_of_folder_spelling_respects_the_filesystem(
    data_dir: Path, folder_path: str, in_snapshot: bool
) -> None:
    if in_snapshot:
        write_document(data_dir, "cron/jobs.json", "{}")
    snapshot = _with_documents(data_dir)
    if not in_snapshot:
        write_document(data_dir, "cron/jobs.json", "{}")
    folder = data_dir / folder_path
    filename = "jobs.json" if folder_path == "cron" else "agent.json"
    saved = (folder / filename).read_bytes()
    renamed = folder.with_name(folder.name.capitalize())
    folder.rename(renamed)
    changed = renamed / filename
    changed.write_text('{"new":true}', encoding="utf-8")

    if folder.exists():  # Case-insensitive volume: both paths reach the same folder.
        for check_only in (True, False):
            with pytest.raises(DatabaseUnavailableError):
                restore_data_snapshot(data_dir, snapshot, documents=True, check_only=check_only)
        assert changed.read_text("utf-8") == '{"new":true}'
        assert read_incident(data_dir, "notes") is None
        assert read_maintenance(data_dir) is None
        renamed.rename(folder)

    restore_data_snapshot(data_dir, snapshot, names=(), documents=True)
    if in_snapshot:
        assert (folder / filename).read_bytes() == saved
    else:
        assert not (folder / filename).exists()


def test_a_failed_document_quarantine_rolls_back_and_keeps_the_guard(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = _with_documents(data_dir)
    changed = '{"format_version": 1, "theme": "light"}\n'
    write_document(data_dir, "settings.json", changed)
    write_document(data_dir, "agents/main/agent.json", '{"format_version": 1, "id": "new"}\n')
    real_replace = os.replace
    moves: list[Path] = []

    def fail_second_quarantine(source: str | Path, destination: str | Path) -> None:
        if quarantine_root(data_dir) in Path(destination).parents:
            moves.append(Path(destination))
            if len(moves) == 2:
                raise OSError("injected quarantine failure")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_second_quarantine)
    with pytest.raises(DatabaseUnavailableError, match="could not be quarantined"):
        restore_data_snapshot(data_dir, snapshot, names=(), documents=True)

    assert (data_dir / "settings.json").read_text(encoding="utf-8") == changed
    assert "new" in (data_dir / "agents" / "main" / "agent.json").read_text(encoding="utf-8")
    assert read_maintenance(data_dir) is not None
    assert not [path for path in data_dir.rglob("*.tmp") if ".restore." in path.name], (
        "staged copies are removed"
    )

    monkeypatch.setattr(os, "replace", real_replace)
    restore_data_snapshot(data_dir, snapshot, names=(), documents=True)
    assert (data_dir / "settings.json").read_text(encoding="utf-8") == _DOCUMENTS["settings.json"]
    assert read_maintenance(data_dir) is None


def test_selecting_nothing_is_refused(data_dir: Path) -> None:
    snapshot = _with_documents(data_dir)

    with pytest.raises(ValueError, match="no snapshot member selected"):
        restore_data_snapshot(data_dir, snapshot, names=())


def test_retired_document_copies_leave_every_snapshot_usable(data_dir: Path) -> None:
    # A copy an older vBot captured: OAuth token files before the Secret Store.
    snapshot = _with_documents(data_dir)
    retired = snapshot / "documents" / "oauth" / "provider.json"
    retired.parent.mkdir(parents=True)
    retired.write_text('{"format_version": 1, "access_token": "plaintext"}\n', encoding="utf-8")
    old_document = snapshot / "documents" / "old-config.json"
    old_document.write_text('{"format_version": 1}\n', encoding="utf-8")

    def older(payload: dict[str, Any]) -> None:
        for path in (retired, old_document):
            payload["documents"][path.relative_to(snapshot / "documents").as_posix()] = {
                "file_size": path.stat().st_size,
                "sha256": "0" * 64,
            }

    rewrite_manifest(snapshot, older)

    with pytest.raises(ValueError, match="outside the snapshot document set"):
        remove_retired_document_copies(data_dir, ("secrets.json",))
    assert remove_retired_document_copies(data_dir, ("oauth/*.json", "*.json")) == 2

    assert not (snapshot / "documents" / "oauth").exists()
    assert not old_document.exists()
    # The manifest still names the purged copy; this vBot never reads it, so the
    # snapshot still verifies and restores.
    assert list_data_snapshots(data_dir) == [snapshot]
    plan = restore_data_snapshot(data_dir, snapshot, names=(), documents=True, check_only=True)
    assert plan.documents is not None and not plan.documents.changed
    assert remove_retired_document_copies(data_dir, ("oauth/*.json",)) == 0
