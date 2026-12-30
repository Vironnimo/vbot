"""Pre-update data snapshots that an application updater may restore automatically.

An automatic restore after a failed update is safe only when it discards
nothing but the failed candidate's own writes. This module proves the data side
of that; the caller proves that no server process ran on the data directory:

- ``create_update_snapshot`` runs offline, after the previous server stopped.
  It records a stamp of the data (the marker, every registered database file
  with its journal files, every JSON document) that must be identical before
  and after the capture, and binds the snapshot to the update by reason or a
  retained claim and by the recorded member and document hashes. An unchanged
  offline data directory may reuse a fully verified snapshot.
- ``data_changed_since`` compares the current data with that stamp, before the
  candidate starts and again after it failed.
- ``restore_update_snapshot`` refuses with ``UpdateRollbackRefusedError``, and
  changes nothing, unless the snapshot is exactly the one this update took,
  still verifies completely, and the data directory shows no foreign activity
  (an incomplete maintenance operation, a changed database identity). It then
  restores every database member and the JSON document set and retires
  databases registered after the snapshot.

A snapshot is never restored automatically outside that window: after a
successful activation the snapshot is stale.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import overload

from core.database._documents import DocumentMember, document_modes_match, live_document_files
from core.database._files import sha256_file
from core.database._snapshot_manifest import SnapshotManifest, capture_order
from core.database._snapshot_retention import (
    release_snapshot_retentions_locked,
    retain_snapshot_locked,
    retained_snapshot_id,
    retention_path,
)
from core.database._snapshot_source import SNAPSHOT_DATABASE_SUFFIXES
from core.database._update_checkpoint import (
    RawUpdateCheckpoint,
    capture_raw_update_checkpoint,
    list_raw_update_checkpoints,
    raw_update_checkpoint_ids,
    read_raw_update_checkpoint,
)
from core.database._update_checkpoint_health import read_checkpoint_verification_failure
from core.database.errors import (
    DatabaseCorruptError,
    DatabaseError,
    DatabaseFormatError,
    DatabaseUnavailableError,
    UpdateRollbackRefusedError,
)
from core.database.marker import (
    DataStoreMarker,
    describe_missing_databases,
    marker_path,
    operation_lock,
    read_maintenance,
    read_marker,
    require_no_maintenance,
)
from core.database.recovery import SnapshotRestore, _restore_data_snapshot_locked
from core.database.snapshots import (
    _inventory_entries,
    create_data_snapshot,
    read_manifest,
    read_snapshot_health,
    snapshot_root,
)
from core.database.spec import DatabaseSpec, canonical_database_path, canonical_relative_path
from core.utils.file_status import exists_strict
from core.utils.ids import is_safe_id

UPDATE_ROLLBACK_CAUSE = "automatic update rollback: the new version failed its startup check"


@dataclass(frozen=True)
class DataStamp:
    """What the data directory looked like at one instant, cheap to compare.

    ``files`` maps each registered database file and journal to its size and
    modification time (``None`` when absent or an empty journal); ``documents``
    maps each JSON document to its SHA-256 and ``document_modes`` to its permission bits.
    """

    marker: str | None
    files: Mapping[str, tuple[int, int] | None]
    documents: Mapping[str, str]
    document_modes: Mapping[str, int] = field(default_factory=dict)

    def matches_documents(self, snapshot_dir: Path, members: Mapping[str, DocumentMember]) -> bool:
        return self.documents == {path: member.sha256 for path, member in members.items()} and (
            self.document_modes.keys() == self.documents.keys()
            and document_modes_match(snapshot_dir, self.document_modes)
        )


@dataclass(frozen=True)
class UpdateSnapshot:
    """The data snapshot one update took, bound to what it captured."""

    operation_id: str
    snapshot_id: str
    stamp: DataStamp
    member_hashes: Mapping[str, str]
    raw: bool = False


def update_snapshot_reason(operation_id: str) -> str:
    """The manifest reason that binds a data snapshot to one update operation."""
    if not operation_id or not operation_id.strip():
        raise ValueError("update operation id must be non-empty")
    return f"update {operation_id}"


def data_stamp(data_dir: Path) -> DataStamp:
    """Stamp the marker, the registered database files and the JSON documents."""
    data_dir = Path(data_dir)
    try:
        try:
            marker_hash: str | None = sha256_file(marker_path(data_dir))
        except FileNotFoundError:
            marker_hash = None
        marker = read_marker(data_dir)
        files: dict[str, tuple[int, int] | None] = {}
        for name in sorted(marker.databases if marker is not None else ()):
            relative = canonical_relative_path(name).as_posix()
            base = canonical_database_path(data_dir, name)
            for suffix in SNAPSHOT_DATABASE_SUFFIXES:
                path = Path(f"{base}{suffix}")
                try:
                    status = path.stat()
                except FileNotFoundError:
                    files[relative + suffix] = None
                    continue
                # A read-only open of a WAL database leaves an empty WAL behind.
                # An empty journal holds nothing; every write that empties one
                # again has changed the database file itself.
                empty_journal = bool(suffix) and status.st_size == 0
                files[relative + suffix] = (
                    None if empty_journal else (status.st_size, status.st_mtime_ns)
                )
    except OSError as exc:
        raise DatabaseUnavailableError("the data directory could not be stamped") from exc
    documents = live_document_files(data_dir)
    return DataStamp(
        marker=marker_hash,
        files=files,
        documents={path: digest for path, (digest, _mode) in documents.items()},
        document_modes={path: mode for path, (_digest, mode) in documents.items()},
    )


def describe_change(before: DataStamp, after: DataStamp) -> str | None:
    """The first difference between two stamps in words, or ``None``."""
    if before.marker != after.marker:
        return "the data-store marker changed"
    for path in sorted(set(before.files) | set(after.files)):
        if before.files.get(path) != after.files.get(path):
            return f"{path} changed"
    for path in sorted(set(before.documents) | set(after.documents)):
        if (before.documents.get(path), before.document_modes.get(path)) != (
            after.documents.get(path),
            after.document_modes.get(path),
        ):
            return f"the JSON document {path} changed"
    return None


def data_changed_since(data_dir: Path, snapshot: UpdateSnapshot) -> str | None:
    """How the data differs from the moment ``snapshot`` was taken, or ``None``."""
    return describe_change(snapshot.stamp, data_stamp(data_dir))


def _update_snapshot_marker(data_dir: Path) -> DataStoreMarker | None:
    marker = read_marker(data_dir)
    if marker is None:
        if any(data_dir.glob("*.db")):
            raise DatabaseFormatError(
                "SQLite databases exist without a current-format data-store marker; "
                "refusing to update without a verified data snapshot"
            )
        return None
    if not marker.databases:
        return None
    missing = describe_missing_databases(data_dir, marker)
    if missing is not None:
        raise DatabaseUnavailableError(missing)
    return marker


def capture_update_checkpoint(
    data_dir: Path,
    *,
    operation_id: str,
    specs: Iterable[DatabaseSpec] = (),
    retain_as: str | None = None,
) -> UpdateSnapshot | None:
    """Capture a durable offline checkpoint for later full SQLite verification.

    The application holds its server admission fence. A nonempty SQLite journal,
    or insufficient room for raw and final copies, uses the synchronous verified
    snapshot path. A raw result must be finalized before a rollback restores it.
    """
    data_dir = Path(data_dir).resolve()
    if not is_safe_id(operation_id) or (retain_as is not None and not is_safe_id(retain_as)):
        raise ValueError("invalid update checkpoint retention owner")
    if _update_snapshot_marker(data_dir) is None:
        return None
    try:
        with operation_lock(data_dir):
            require_no_maintenance(data_dir)
            marker = _update_snapshot_marker(data_dir)
            if marker is None:
                return None
            raw = capture_raw_update_checkpoint(
                data_dir, marker, operation_id=operation_id, retain_as=retain_as
            )
    except OSError as exc:
        raise DatabaseUnavailableError("the raw update checkpoint could not be captured") from exc
    if raw is None:
        return create_update_snapshot(
            data_dir, operation_id=operation_id, specs=specs, retain_as=retain_as
        )
    return UpdateSnapshot(
        operation_id=operation_id,
        snapshot_id=raw.snapshot_id,
        stamp=DataStamp(
            marker=raw.marker_hash,
            files=raw.files,
            documents={path: member.sha256 for path, member in raw.documents.items()},
            document_modes=raw.document_modes,
        ),
        member_hashes={name: member.sha256 for name, member in raw.members.items()},
        raw=True,
    )


def has_raw_update_checkpoint(data_dir: Path, operation_id: str, snapshot_id: str) -> bool:
    """Whether an operation still has its exact raw checkpoint."""
    raw = read_raw_update_checkpoint(data_dir, snapshot_id)
    if raw is None:
        return False
    if raw.operation_id != operation_id:
        raise DatabaseCorruptError("the raw checkpoint belongs to another operation")
    return True


def pending_update_checkpoints(
    data_dir: Path, snapshot_ids: Collection[str] | None = None, *, skip_damaged: bool = False
) -> list[tuple[str, str]]:
    """Read operation and capture ids together, without exposing checkpoint records."""
    if snapshot_ids is None:
        snapshot_ids = raw_update_checkpoint_ids(data_dir)
    if not snapshot_ids:
        return []
    pending = []
    with operation_lock(data_dir):
        for snapshot_id in sorted(snapshot_ids):
            try:
                record = read_raw_update_checkpoint(data_dir, snapshot_id)
            except DatabaseCorruptError:
                if not skip_damaged:
                    raise
                continue
            if record is not None:
                pending.append(record)
    pending.sort(key=capture_order, reverse=True)
    return [(record.operation_id, record.snapshot_id) for record in pending]


def update_checkpoint_retries(data_dir: Path) -> dict[str, str]:
    """Read retry evidence before opening possibly damaged capture metadata."""
    retries = {}
    for snapshot_id in raw_update_checkpoint_ids(data_dir):
        try:
            failure = read_checkpoint_verification_failure(data_dir, snapshot_id)
        except DatabaseCorruptError:
            # An unreadable record needs an explicit attempt. Other captures
            # can still be considered independently.
            retries[snapshot_id] = "explicit"
        else:
            retries[snapshot_id] = failure["retry"] if failure else "automatic"
    return retries


def update_checkpoint_state(data_dir: Path, operation_id: str, snapshot_id: str) -> str | None:
    """Read publication status without starting verification or reading member bytes."""
    try:
        if has_raw_update_checkpoint(data_dir, operation_id, snapshot_id):
            if read_checkpoint_verification_failure(data_dir, snapshot_id) is not None:
                return "verification_failed"
            return "pending_verification"
        manifest = read_manifest(data_dir, snapshot_root(data_dir) / snapshot_id)
        if manifest is not None and manifest.update_checkpoint_sha256 is not None:
            return "verified"
    except DatabaseError, OSError:
        return "unavailable"
    except ValueError:
        # Older operation records predate the deferred checkpoint id format.
        return None
    return None


@overload
def finalize_update_snapshot(
    data_dir: Path, snapshot: UpdateSnapshot, *, specs: Iterable[DatabaseSpec] = ()
) -> UpdateSnapshot: ...


@overload
def finalize_update_snapshot(
    data_dir: Path, snapshot: str, *, specs: Iterable[DatabaseSpec] = ()
) -> None: ...


def finalize_update_snapshot(
    data_dir: Path, snapshot: UpdateSnapshot | str, *, specs: Iterable[DatabaseSpec] = ()
) -> UpdateSnapshot | None:
    """Publish a deferred checkpoint by id or verify an in-memory capture for rollback.

    Only the original capture carries rollback authority. Bind it to the compact
    copies after checking the original hashes, retaining the live-data stamp.
    """
    from core.database._update_finalization import finalize_update_snapshot as publish

    if isinstance(snapshot, str):
        publish(data_dir, snapshot, specs=specs)
        return None
    if not snapshot.raw:
        return snapshot
    manifest = publish(
        data_dir, snapshot.snapshot_id, specs=specs, expected_raw_hashes=snapshot.member_hashes
    )
    return replace(
        snapshot,
        raw=False,
        member_hashes={name: member.sha256 for name, member in manifest.members.items()},
    )


def create_update_snapshot(
    data_dir: Path,
    *,
    operation_id: str,
    specs: Iterable[DatabaseSpec] = (),
    retain_as: str | None = None,
) -> UpdateSnapshot | None:
    """Secure a new or unchanged checkpoint while no server runs on ``data_dir``.

    Returns ``None`` when no database is registered, so there is nothing an
    update could need to restore. Raises ``DatabaseError`` when the snapshot
    cannot be taken or the data changed while it was taken.
    The operation always retains its checkpoint; ``retain_as`` adds another
    owner's claim when supplied.
    """
    data_dir = Path(data_dir)
    reason = update_snapshot_reason(operation_id)
    if _update_snapshot_marker(data_dir) is None:
        return None
    before = data_stamp(data_dir)
    created = create_data_snapshot(
        data_dir,
        reason=reason,
        specs=specs,
        retain_as=operation_id,
        reuse_unchanged=True,
        update_checkpoint=True,
    )
    if created is None:
        health = read_snapshot_health(data_dir)
        raise DatabaseUnavailableError(
            "the pre-update data snapshot was not verified: "
            + str(health.get("reason") or "no snapshot was published")
        )
    after = data_stamp(data_dir)
    change = describe_change(before, after)
    if change is not None:
        raise DatabaseUnavailableError(
            f"the data changed while the pre-update snapshot was taken ({change}); "
            "another process is writing to the data directory"
        )
    manifest = read_manifest(data_dir, created)
    if manifest is None:
        raise DatabaseCorruptError("the pre-update data snapshot could not be read back")
    if retain_as is not None and retain_as != operation_id:
        with operation_lock(data_dir):
            retain_snapshot_locked(data_dir, retain_as, manifest.snapshot_id)
    if not after.matches_documents(created, manifest.documents):
        raise DatabaseUnavailableError(
            "the JSON documents changed while the pre-update snapshot was taken"
        )
    return UpdateSnapshot(
        operation_id=operation_id,
        snapshot_id=manifest.snapshot_id,
        stamp=after,
        member_hashes={name: member.sha256 for name, member in manifest.members.items()},
    )


def restore_update_snapshot(
    data_dir: Path,
    snapshot: UpdateSnapshot,
    *,
    specs: Iterable[DatabaseSpec] = (),
    cause: str = UPDATE_ROLLBACK_CAUSE,
    before_restore: Callable[[], None] | None = None,
) -> SnapshotRestore:
    """Restore the complete pre-update snapshot after the candidate failed.

    Raises ``UpdateRollbackRefusedError`` without changing anything when the
    snapshot or the data directory fails a precondition. Any other
    ``DatabaseError`` or ``OSError`` comes from the restore itself: the
    maintenance guard then stays until the restore is repeated. The optional
    callback runs under the operation lock after preflight and before any change.
    """
    data_dir = Path(data_dir)
    specs = tuple(specs)
    snapshot_dir = snapshot_root(data_dir) / snapshot.snapshot_id
    with ExitStack() as operation:
        try:
            operation.enter_context(operation_lock(data_dir))
            _require_restorable(data_dir, snapshot_dir, snapshot)
            _restore_data_snapshot_locked(
                data_dir,
                snapshot_dir,
                specs=specs,
                names=None,
                documents=True,
                retire_unlisted=True,
                cause=cause,
                check_only=True,
            )
        except UpdateRollbackRefusedError:
            raise
        except (DatabaseError, OSError, ValueError) as exc:
            raise UpdateRollbackRefusedError(
                f"the pre-update snapshot {snapshot.snapshot_id} cannot be restored: {exc}"
            ) from exc
        if before_restore is not None:
            before_restore()
        return _restore_data_snapshot_locked(
            data_dir,
            snapshot_dir,
            specs=specs,
            names=None,
            documents=True,
            retire_unlisted=True,
            cause=cause,
            check_only=False,
        )


def _require_restorable(data_dir: Path, snapshot_dir: Path, snapshot: UpdateSnapshot) -> None:
    def refuse(reason: str) -> UpdateRollbackRefusedError:
        return UpdateRollbackRefusedError(
            f"the pre-update snapshot {snapshot.snapshot_id} is not restored automatically: "
            f"{reason}"
        )

    guard = read_maintenance(data_dir)
    if guard is not None:
        raise refuse(f"data maintenance ({guard.operation}) is incomplete")
    manifest = read_manifest(data_dir, snapshot_dir)
    if manifest is None:
        raise refuse("it is missing or malformed")
    if not _belongs_to_update(data_dir, manifest, snapshot.operation_id):
        raise refuse("it belongs to another operation")
    if not snapshot.stamp.matches_documents(snapshot_dir, manifest.documents):
        raise refuse("its JSON documents differ from the ones captured for this update")
    if {name: member.sha256 for name, member in manifest.members.items()} != dict(
        snapshot.member_hashes
    ):
        raise refuse("its databases differ from the ones captured for this update")
    marker = read_marker(data_dir)
    if marker is None:
        raise refuse("the data-store marker is missing")
    for name, member in manifest.members.items():
        entry = marker.databases.get(name)
        if entry is None or entry.database_id != member.database_id:
            raise refuse(f"the {name} database registration changed after the snapshot")


def _belongs_to_update(data_dir: Path, manifest: SnapshotManifest, operation_id: str) -> bool:
    """The caller holds the operation lock while checking an adopted snapshot."""
    return manifest.reason == update_snapshot_reason(operation_id) or (
        manifest.source_fingerprint is not None
        and retained_snapshot_id(data_dir, operation_id) == manifest.snapshot_id
    )


def find_update_snapshot(data_dir: Path, operation_id: str) -> str | None:
    """The checkpoint captured or retained for ``operation_id``, if any."""
    with operation_lock(data_dir):
        return _find_update_snapshot_locked(data_dir, operation_id)


def _find_update_snapshot_locked(data_dir: Path, operation_id: str) -> str | None:
    retained = retained_snapshot_id(data_dir, operation_id)
    if retained is not None:
        manifest = read_manifest(data_dir, snapshot_root(data_dir) / retained)
        if manifest is not None and _belongs_to_update(data_dir, manifest, operation_id):
            return retained
        retained_raw = read_raw_update_checkpoint(data_dir, retained)
        if retained_raw is not None and retained_raw.operation_id == operation_id:
            return retained
    candidates: list[RawUpdateCheckpoint | SnapshotManifest] = [
        item for item in list_raw_update_checkpoints(data_dir) if item.operation_id == operation_id
    ]
    reason = update_snapshot_reason(operation_id)
    candidates.extend(
        manifest for _, manifest in _inventory_entries(data_dir) if manifest.reason == reason
    )
    latest = max(candidates, key=capture_order, default=None)
    return latest.snapshot_id if latest is not None else None


def update_checkpoint_member_identity(
    data_dir: Path,
    operation_id: str,
    snapshot_id: str,
    name: str,
    *,
    operation_locked: bool = False,
) -> str | None:
    """Check which database the admitted update can recover from its saved checkpoint."""
    from contextlib import nullcontext
    from stat import S_ISREG

    from core.database._snapshot_manifest import member_path
    from core.database._update_checkpoint import raw_update_checkpoint_path
    from core.utils.file_status import is_link_status, stat_or_none

    with nullcontext() if operation_locked else operation_lock(data_dir):
        if _find_update_snapshot_locked(data_dir, operation_id) != snapshot_id:
            return None
        raw = read_raw_update_checkpoint(data_dir, snapshot_id)
        if raw is not None:
            raw_member = raw.members.get(name)
            if raw.operation_id != operation_id or raw_member is None:
                return None
            path = raw_update_checkpoint_path(data_dir, snapshot_id) / raw_member.file
            database_id, size = raw_member.database_id, raw_member.file_size
        else:
            directory = snapshot_root(data_dir) / snapshot_id
            manifest = read_manifest(data_dir, directory)
            member = None if manifest is None else manifest.members.get(name)
            if member is None or (safe_path := member_path(directory, member)) is None:
                return None
            path = safe_path
            database_id, size = member.database_id, member.file_size
        status = stat_or_none(path, follow_symlinks=False)
        if (
            status is None
            or is_link_status(status)
            or not S_ISREG(status.st_mode)
            or status.st_size != size
        ):
            return None
        return database_id


def release_obsolete_update_claims(data_dir: Path, owners: Collection[str]) -> None:
    """Release finished owners only once their raw checkpoints are settled."""
    if not owners or not exists_strict(retention_path(data_dir), follow_symlinks=False):
        return
    with operation_lock(data_dir):
        release_snapshot_retentions_locked(
            data_dir, owners, protected_snapshot_ids=raw_update_checkpoint_ids(data_dir)
        )


__all__ = [
    "UPDATE_ROLLBACK_CAUSE",
    "DataStamp",
    "UpdateSnapshot",
    "capture_update_checkpoint",
    "create_update_snapshot",
    "data_changed_since",
    "data_stamp",
    "describe_change",
    "finalize_update_snapshot",
    "find_update_snapshot",
    "has_raw_update_checkpoint",
    "pending_update_checkpoints",
    "raw_update_checkpoint_ids",
    "release_obsolete_update_claims",
    "restore_update_snapshot",
    "update_checkpoint_retries",
    "update_checkpoint_state",
    "update_snapshot_reason",
]
