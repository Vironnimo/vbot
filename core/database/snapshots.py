"""Data snapshots: verified copies of the durable data in a data directory.

A data snapshot is ``<data-dir>/snapshots/<snapshot-id>/`` holding one
``<name>.db`` copy per canonical database registered in the marker, the JSON
document set under ``documents/`` (see ``core.database._documents``), and a
``manifest.json``. Each database member records its identity, format
generation, applied migrations, size, hash, integrity checks and owner facts;
each document records its relative path, size and hash. A reader checks required
fields, ignores fields and documents it does not know (a newer vBot may
add them), and refuses another ``manifest_version``, so snapshots taken by a
newer vBot of the same manifest version stay usable for automatic restore and
update rollback of an older one. Verification works per database member: a
restore candidate for one database needs only that member to verify. A snapshot
as a whole verifies only when every database member and every document does.
Snapshots are published atomically. Reclamation before publication protects
the newest fully verified snapshot. Normal retention runs after publication.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import stat
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

# A module import: ``core.json_documents`` imports the kernel's snapshot freeze in turn.
import core.json_documents as json_documents
from core.database._connections import (
    copy_database_file,
    readonly_sqlite_uri,
    sqlite_source_id,
)
from core.database._documents import (
    DOCUMENTS_DIRECTORY_NAME,
    DocumentMember,
    capture_documents,
    document_modes_match,
    documents_present,
    documents_size,
    sync_documents,
    verify_documents,
)
from core.database._files import directories_present, fsync_dir, fsync_file
from core.database._snapshot_manifest import (
    _SNAPSHOT_ID_PATTERN,
    _write_manifest,
    capture_order,
    read_capture_counter,
)
from core.database._snapshot_manifest import (
    MANIFEST_VERSION as MANIFEST_VERSION,
)
from core.database._snapshot_manifest import (
    SNAPSHOT_MANIFEST_NAME as SNAPSHOT_MANIFEST_NAME,
)
from core.database._snapshot_manifest import (
    SNAPSHOT_ROOT_NAME as SNAPSHOT_ROOT_NAME,
)
from core.database._snapshot_manifest import (
    SnapshotManifest as SnapshotManifest,
)
from core.database._snapshot_manifest import (
    SnapshotMember as SnapshotMember,
)
from core.database._snapshot_manifest import (
    member_file_name as member_file_name,
)
from core.database._snapshot_manifest import (
    member_path as member_path,
)
from core.database._snapshot_manifest import (
    read_manifest as read_manifest,
)
from core.database._snapshot_manifest import (
    snapshot_root as snapshot_root,
)
from core.database._snapshot_retention import (
    release_snapshot_retention as release_snapshot_retention,
)
from core.database._snapshot_retention import (
    retain_snapshot_locked,
    retained_snapshot_ids,
)
from core.database._snapshot_source import OfflineSnapshotSource, read_offline_source
from core.database._snapshot_verification import (
    UNUSABLE_COPY_ERRORS as UNUSABLE_COPY_ERRORS,
)
from core.database._snapshot_verification import (
    _sha256,
    _SnapshotCancelledError,
)
from core.database._snapshot_verification import (
    verify_database_file as verify_database_file,
)
from core.database._snapshot_verification import (
    verify_member as verify_member,
)
from core.database._staging import remove_staging_locked, snapshot_staging_path
from core.database.errors import (
    DatabaseCorruptError,
    DatabaseFormatError,
    DatabaseUnavailableError,
)
from core.database.marker import (
    DataStoreMarker,
    MarkerEntry,
    acquire_operation_lock,
    describe_missing_databases,
    missing_database_reason,
    operation_lock,
    read_marker,
    require_no_maintenance,
)
from core.database.snapshot_barrier import capture_members
from core.database.spec import (
    DatabaseSpec,
    canonical_database_path,
    validate_database_name,
)
from core.utils.atomic import atomic_write_text, replace_path
from core.utils.file_status import exists_strict, is_file_strict, is_link_status, stat_or_none
from core.utils.ids import is_safe_id
from core.utils.timestamps import (
    is_canonical_timestamp,
    utc_now_timestamp,
)
from core.utils.tree_move import remove_tree
from core.utils.version import detect_vbot_version

if TYPE_CHECKING:
    from core.database._update_checkpoint import RawUpdateCheckpoint
    from core.database.database import Database
    from core.database.snapshot_barrier import SnapshotBarrier

_LOGGER = logging.getLogger("vbot.database")

SNAPSHOT_HEALTH_FILE_NAME = "health.json"
#: Operator snapshots have their own count and byte limits.
SNAPSHOT_KEEP_COUNT = 5
SNAPSHOT_KEEP_BYTES = 10 * 1024 * 1024 * 1024
SNAPSHOT_KEEP_MINIMUM = 2
SNAPSHOT_UPDATE_KEEP_COUNT = 2
SNAPSHOT_RESERVE_BYTES = 64 * 1024 * 1024


def _new_snapshot_id() -> str:
    return f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}Z-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def _health_path(data_dir: Path) -> Path:
    return snapshot_root(data_dir) / SNAPSHOT_HEALTH_FILE_NAME


def _record_snapshot_health(
    data_dir: Path, state: str, *, reason: str | None = None, snapshot_id: str | None = None
) -> None:
    """Record the latest attempt's outcome and log only a change of health.

    A degradation logs once per reason, not on every failed attempt; the first
    healthy attempt after it logs the recovery.
    """
    previous = read_snapshot_health(data_dir)
    payload = {
        "state": state,
        "reason": reason,
        "snapshot_id": snapshot_id,
        "observed_at": utc_now_timestamp(),
    }
    with suppress(OSError):
        directories_present(snapshot_root(data_dir))
        atomic_write_text(
            _health_path(data_dir), json.dumps(payload, indent=2, sort_keys=True) + "\n"
        )
    if state == "degraded":
        repeated = previous["state"] == "degraded" and previous["reason"] == reason
        _LOGGER.log(
            logging.DEBUG if repeated else logging.WARNING,
            "Data snapshot health degraded: %s",
            reason,
        )
    elif previous["state"] == "degraded":
        _LOGGER.info("Data snapshot health recovered (snapshot=%s)", snapshot_id)


def read_snapshot_health(data_dir: Path) -> dict[str, Any]:
    """Return the durable outcome of the latest snapshot attempt."""
    try:
        directories_present(snapshot_root(data_dir))
        payload = json.loads(_health_path(data_dir).read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return {"state": "unknown", "reason": None, "snapshot_id": None, "observed_at": None}
    if (
        not isinstance(payload, dict)
        or payload.get("state") not in ("healthy", "degraded")
        or "reason" not in payload
        or (payload["reason"] is not None and not isinstance(payload["reason"], str))
        # The record is written with a canonical time; any other is damage.
        or not is_canonical_timestamp(payload.get("observed_at"))
    ):
        return {
            "state": "degraded",
            "reason": "snapshot health record is malformed",
            "snapshot_id": None,
            "observed_at": None,
        }
    return payload


def _foreign(manifest: SnapshotManifest, expected: Mapping[str, str] | None) -> bool:
    if expected is None:
        return False
    return any(
        name in expected and member.database_id != expected[name]
        for name, member in manifest.members.items()
    )


def _published_children(data_dir: Path) -> list[Path]:
    root = snapshot_root(data_dir)
    published: list[Path] = []
    try:
        if not directories_present(root):
            return []
        for child in root.iterdir():
            if child.name.startswith("."):
                continue
            try:
                status = child.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(status.st_mode) and not is_link_status(status):
                published.append(child)
    except OSError as exc:
        raise DatabaseUnavailableError("snapshot inventory is unavailable") from exc
    return published


def read_retained_snapshot_members[Result](
    data_dir: Path,
    name: str,
    read: Callable[[sqlite3.Connection], Result],
) -> list[Result]:
    """Read one owner's member from every retained snapshot without changing it.

    A resource collector uses these copies as additional roots. Hold the
    operation lock so publication/pruning cannot race the inventory. Defer
    collection while a private update checkpoint can still hold references, or
    a published snapshot is unreadable or malformed. The read checks identity
    and schema of immutable verified copies without rehashing every database.
    """
    from core.database._update_checkpoint import list_raw_update_checkpoints

    validate_database_name(name)
    results: list[Result] = []
    with operation_lock(data_dir):
        if list_raw_update_checkpoints(data_dir):
            raise DatabaseUnavailableError("an update checkpoint is waiting for finalization")
        root = snapshot_root(data_dir)
        try:
            if not directories_present(root):
                return results
            children = list(root.iterdir())
        except OSError as exc:
            raise DatabaseUnavailableError("snapshot inventory is unavailable") from exc
        for child in children:
            if child.name.startswith("."):
                continue
            try:
                status = child.lstat()
                if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
                    if _SNAPSHOT_ID_PATTERN.fullmatch(child.name):
                        raise DatabaseCorruptError("retained snapshot directory is invalid")
                    continue
                manifest = read_manifest(data_dir, child)
                if manifest is None:
                    raise DatabaseCorruptError("retained snapshot manifest is invalid")
                member = manifest.members.get(name)
                if member is None:
                    continue
                path = member_path(child, member)
                if path is None:
                    raise DatabaseCorruptError(f"retained snapshot member {name} is missing")
                if path.stat().st_size != member.file_size:
                    raise DatabaseCorruptError(f"retained snapshot member {name} has changed")
                with closing(sqlite3.connect(readonly_sqlite_uri(path), uri=True)) as connection:
                    connection.row_factory = sqlite3.Row
                    identity = dict(connection.execute("SELECT key, value FROM kernel_meta"))
                    migrations = tuple(
                        sorted(
                            str(row[0])
                            for row in connection.execute("SELECT name FROM kernel_migrations")
                        )
                    )
                    if (
                        identity.get("database_name") != name
                        or identity.get("database_id") != member.database_id
                        or identity.get("format_generation") != str(member.format_generation)
                        or int(connection.execute("PRAGMA application_id").fetchone()[0])
                        != member.application_id
                        or int(connection.execute("PRAGMA user_version").fetchone()[0])
                        != member.format_generation
                        or migrations != member.migrations
                    ):
                        raise DatabaseCorruptError(f"retained snapshot member {name} has changed")
                    results.append(read(connection))
            except (OSError, sqlite3.Error) as exc:
                raise DatabaseUnavailableError(
                    f"retained snapshot member {name} is unavailable"
                ) from exc
    return results


def verified_snapshots(
    data_dir: Path,
    *,
    specs: Mapping[str, DatabaseSpec] | None = None,
    expected: Mapping[str, str] | None = None,
) -> list[tuple[Path, SnapshotManifest]]:
    """Every published snapshot whose members all verify, newest first."""
    verified: list[tuple[Path, SnapshotManifest]] = []
    for child in _published_children(data_dir):
        manifest = read_verified_manifest(data_dir, child, specs=specs, expected=expected)
        if manifest is not None:
            verified.append((child, manifest))
    verified.sort(key=lambda item: capture_order(item[1]), reverse=True)
    return verified


def read_verified_manifest(
    data_dir: Path,
    snapshot_dir: Path,
    *,
    specs: Mapping[str, DatabaseSpec] | None = None,
    expected: Mapping[str, str] | None = None,
) -> SnapshotManifest | None:
    """Verify every member and document of one snapshot; operational failures still raise."""
    manifest = read_manifest(data_dir, snapshot_dir)
    if manifest is None or _foreign(manifest, expected):
        return None
    try:
        for name, member in manifest.members.items():
            verify_member(snapshot_dir, member, spec=(specs or {}).get(name))
        verify_documents(snapshot_dir, manifest.documents)
    except UNUSABLE_COPY_ERRORS:
        return None
    return manifest


def member_restore_candidates(
    data_dir: Path,
    name: str,
    *,
    database_id: str,
    spec: DatabaseSpec | None = None,
) -> Iterator[tuple[Path, SnapshotManifest, SnapshotMember]]:
    """Verify matching members newest first, stopping when recovery takes one."""
    candidates: list[tuple[Path, SnapshotManifest, SnapshotMember]] = []
    for child in _published_children(data_dir):
        manifest = read_manifest(data_dir, child)
        member = None if manifest is None else manifest.members.get(name)
        if manifest is None or member is None or member.database_id != database_id:
            continue
        candidates.append((child, manifest, member))
    candidates.sort(key=lambda item: capture_order(item[1]), reverse=True)
    # An unavailable newer copy must stop recovery. An older copy need not
    # be readable at all when a newer one can be restored.
    for path, manifest, member in candidates:
        try:
            verify_member(path, member, spec=spec)
        except UNUSABLE_COPY_ERRORS:
            continue
        yield path, manifest, member


def snapshot_summary(manifest: SnapshotManifest) -> dict[str, Any]:
    """Operator-safe snapshot metadata; never database content."""
    return {
        "snapshot_id": manifest.snapshot_id,
        "created_at": manifest.created_at,
        "reason": manifest.reason,
        "vbot_version": manifest.vbot_version,
        "file_size": manifest.total_size,
        "members": {
            name: {
                "database_id": member.database_id,
                "format_generation": member.format_generation,
                "file_size": member.file_size,
                "sha256": member.sha256,
                "migrations": len(member.migrations),
                "facts": dict(sorted(member.facts.items())),
            }
            for name, member in sorted(manifest.members.items())
        },
        "documents": {
            "count": len(manifest.documents),
            "file_size": sum(document.file_size for document in manifest.documents.values()),
        },
    }


def list_data_snapshots(
    data_dir: Path,
    *,
    specs: Mapping[str, DatabaseSpec] | None = None,
    expected: Mapping[str, str] | None = None,
) -> list[Path]:
    """Fixed-root snapshots with a strict manifest and fully verified members."""
    return [
        path for path, _manifest in verified_snapshots(data_dir, specs=specs, expected=expected)
    ]


def snapshot_summaries(
    data_dir: Path,
    *,
    specs: Mapping[str, DatabaseSpec] | None = None,
    expected: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Verified snapshot metadata, newest first."""
    return [
        snapshot_summary(manifest)
        for _path, manifest in verified_snapshots(data_dir, specs=specs, expected=expected)
    ]


def snapshot_inventory(
    data_dir: Path, *, expected: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Strict manifests whose member files have the recorded size, without rehashing.

    For status views: cheap enough to call often on multi-GB snapshots.
    """
    try:
        entries = _inventory_entries(data_dir)
    except DatabaseUnavailableError:
        return []
    return [
        snapshot_summary(manifest) for _, manifest in entries if not _foreign(manifest, expected)
    ]


def _inventory_entries(
    data_dir: Path, *, strict: bool = False
) -> list[tuple[Path, SnapshotManifest]]:
    return sorted(
        (
            (child, manifest)
            for child in _published_children(data_dir)
            if (manifest := _shallow_manifest(data_dir, child, strict=strict)) is not None
        ),
        key=lambda item: capture_order(item[1]),
        reverse=True,
    )


def read_snapshot_summary(data_dir: Path, snapshot_dir: Path) -> dict[str, Any] | None:
    """One strict manifest with matching member sizes, without deep verification."""
    manifest = _shallow_manifest(data_dir, snapshot_dir)
    return None if manifest is None else snapshot_summary(manifest)


def _shallow_manifest(
    data_dir: Path, snapshot_dir: Path, *, strict: bool = False
) -> SnapshotManifest | None:
    try:
        manifest = read_manifest(data_dir, snapshot_dir)
        if manifest is not None and _snapshot_files_present(snapshot_dir, manifest):
            return manifest
    except OSError, DatabaseUnavailableError:
        if strict:
            raise
    return None


def _snapshot_files_present(snapshot_dir: Path, manifest: SnapshotManifest) -> bool:
    try:
        for member in manifest.members.values():
            path = member_path(snapshot_dir, member)
            if path is None or path.stat().st_size != member.file_size:
                return False
        return documents_present(snapshot_dir, manifest.documents)
    except FileNotFoundError:
        return False


# ---------------------------------------------------------------------------
# Creation and retention
# ---------------------------------------------------------------------------


def _latest_capture_locked(
    data_dir: Path, pending: Iterable[RawUpdateCheckpoint]
) -> SnapshotManifest | RawUpdateCheckpoint | None:
    """Include every capture that can become a recovery candidate, even after a crash.

    Read manifests directly. A missing member does not free the sequence, and
    an operational read failure must stop allocation instead of hiding a capture.
    """
    latest: SnapshotManifest | RawUpdateCheckpoint | None = max(
        pending, key=capture_order, default=None
    )
    for child in _published_children(data_dir):
        manifest = read_manifest(data_dir, child)
        if manifest is not None and (
            latest is None or capture_order(manifest) >= capture_order(latest)
        ):
            latest = manifest
    return latest


def create_data_snapshot(
    data_dir: Path,
    *,
    reason: str,
    databases: Iterable[Database] = (),
    specs: Iterable[DatabaseSpec] = (),
    cancelled: Callable[[], bool] | None = None,
    barrier: SnapshotBarrier | None = None,
    retain_as: str | None = None,
    reuse_unchanged: bool = False,
    update_checkpoint: bool = False,
) -> Path | None:
    """Capture, verify and atomically publish one snapshot of the durable data.

    Every registered database and the JSON document set are captured by
    ``capture_members`` (``core.database.snapshot_barrier``), so the copies show
    the data a crash at one instant would leave; they are made durable after
    it. ``databases`` are this process's open handles, copied online; any other
    registered database is copied from its file, which no other process may
    write meanwhile. A mutating process passes its ``barrier``; ``specs`` add
    owner facts and capture roles for members not open here. Returns ``None``
    when there is nothing to capture, or the attempt was cancelled or failed
    (recorded in the snapshot health, a missing database file with the
    operator's next step). Refuses with ``DatabaseFormatError`` during maintenance.

    ``reuse_unchanged`` is offline only: when the newest snapshot can match,
    confirm the source fingerprint and verify its copies before reusing it.
    Any reused snapshot is claimed for ``retain_as``.
    ``update_checkpoint`` gives a fresh update copy its own retention policy.
    """
    from core.database._update_checkpoint import list_raw_update_checkpoints, raw_update_work_root

    data_dir = Path(data_dir)
    if not reason or not reason.strip():
        raise ValueError("snapshot reason must be non-empty")
    if retain_as is not None and not is_safe_id(retain_as):
        raise ValueError("invalid snapshot retention owner")
    require_no_maintenance(data_dir)
    marker = read_marker(data_dir)
    if marker is None or not marker.databases:
        return None
    open_databases = {database.name: database for database in databases}
    if reuse_unchanged and (open_databases or barrier is not None):
        raise ValueError("snapshot reuse requires offline data")
    known_specs = {spec.name: spec for spec in specs}
    known_specs.update({name: database.spec for name, database in open_databases.items()})
    lock = acquire_operation_lock(data_dir, cancelled=cancelled)
    if lock is None:
        return None
    root = snapshot_root(data_dir)
    partial: Path | None = None
    try:
        require_no_maintenance(data_dir)
        if cancelled is not None and cancelled():
            raise _SnapshotCancelledError
        # Registrations may have changed while this attempt waited for the lock.
        marker = read_marker(data_dir)
        if marker is None or not marker.databases:
            return None
        # Under the lock every staging is a killed attempt's: its space comes
        # back before a verified snapshot has to make room.
        remove_staging_locked(data_dir, snapshot_roots=(root, raw_update_work_root(data_dir)))
        missing = describe_missing_databases(data_dir, marker)
        if missing is not None:
            _record_snapshot_health(data_dir, "degraded", reason=missing)
            return None
        counter = read_capture_counter(data_dir)
        # A fresh operator capture can outnumber a damaged pending checkpoint.
        # Reuse and update settlement still require the complete inventory.
        pending = list_raw_update_checkpoints(
            data_dir, skip_damaged=not (update_checkpoint or reuse_unchanged)
        )
        latest = _latest_capture_locked(data_dir, pending)
        source = read_offline_source(data_dir) if reuse_unchanged else None
        source_fingerprint = None
        if source is not None:
            # A gap can be an interrupted attempt or a damaged newer record.
            # Never adopt an older capture behind one that could reappear.
            candidate = latest
            if latest is not None and (latest.capture_sequence or 0) < counter.last:
                candidate = None
            reused, source_fingerprint = _compare_offline_snapshot(
                data_dir, candidate, marker, source, known_specs, retain_as, cancelled
            )
            if reused is not None:
                return reused
        capture_sequence = counter.reserve(latest)
        try:
            root.mkdir(parents=True, exist_ok=True)
            needed = sum(
                canonical_database_path(data_dir, name).stat().st_size
                for name in marker.databases
                if exists_strict(canonical_database_path(data_dir, name))
            ) + documents_size(data_dir)
            if not _make_room(data_dir, needed, specs=known_specs, cancelled=cancelled):
                _record_snapshot_health(
                    data_dir, "degraded", reason="insufficient snapshot reserve"
                )
                return None
        except OSError:
            _record_snapshot_health(data_dir, "degraded", reason="snapshot capacity probe failed")
            return None
        snapshot_id = _new_snapshot_id()
        partial = staging = snapshot_staging_path(root, snapshot_id)
        partial.mkdir(parents=False, exist_ok=False)
        documents: dict[str, DocumentMember] | None = None

        def copy_member(name: str) -> None:
            source_path = canonical_database_path(data_dir, name)
            if not is_file_strict(source_path):
                raise DatabaseUnavailableError(missing_database_reason(name))
            destination = staging / member_file_name(name)
            handle = open_databases.get(name)
            if handle is not None:
                copied = handle.backup(destination, cancelled=cancelled)
            else:
                copied = copy_database_file(source_path, destination, cancelled=cancelled)
            if not copied or (cancelled is not None and cancelled()):
                raise _SnapshotCancelledError

        def copy_documents() -> None:
            nonlocal documents
            if (documents := capture_documents(data_dir, staging, cancelled=cancelled)) is None:
                raise _SnapshotCancelledError

        def discard_copies() -> None:
            # Copies keep their source's bits; read-only ones are removed too.
            remove_tree(staging, within=root)
            staging.mkdir()

        capture = capture_members(
            data_dir,
            {name: known_specs.get(name) for name in marker.databases},
            copy_database=copy_member,
            copy_documents=copy_documents,
            discard_copies=discard_copies,
            barrier=barrier,
            cancelled=cancelled,
        )
        if capture is None or documents is None:
            raise _SnapshotCancelledError
        sync_documents(staging, documents)
        members: dict[str, SnapshotMember] = {}
        for name, entry in sorted(marker.databases.items()):
            destination = partial / member_file_name(name)
            file_size = destination.stat().st_size
            digest = _sha256(destination, cancelled=cancelled)
            verification = verify_database_file(
                destination,
                name=name,
                spec=known_specs.get(name),
                expected_database_id=entry.database_id,
                cancelled=cancelled,
            )
            if verification.format_generation != entry.format_generation:
                raise DatabaseCorruptError(f"{name} generation disagrees with the marker")
            fsync_file(destination)
            members[name] = SnapshotMember(
                name=name,
                file=destination.name,
                database_id=verification.database_id,
                application_id=verification.application_id,
                format_generation=verification.format_generation,
                file_size=file_size,
                sha256=digest,
                migrations=verification.migrations,
                facts=verification.facts,
            )
        manifest = SnapshotManifest(
            snapshot_id=snapshot_id,
            reason=reason,
            created_at=utc_now_timestamp(),
            capture_sequence=capture_sequence,
            vbot_version=detect_vbot_version(),
            sqlite_version=sqlite3.sqlite_version,
            sqlite_source_id=sqlite_source_id() or "unknown",
            members=members,
            documents=documents,
            source_fingerprint=source_fingerprint,
            source_layout=source.layout if source is not None else None,
            update_checkpoint=update_checkpoint,
        )
        _write_manifest(partial / SNAPSHOT_MANIFEST_NAME, manifest)
        fsync_dir(partial)
        if cancelled is not None and cancelled():
            raise _SnapshotCancelledError
        if source is not None:
            source.require_unchanged(data_dir)
        final = root / snapshot_id
        replace_path(partial, final)
        partial = None
        fsync_dir(root)
        # The snapshot root itself may have been created by this capture.
        fsync_dir(data_dir)
        if retain_as is not None:
            retain_snapshot_locked(data_dir, retain_as, snapshot_id)
        _prune_snapshots(data_dir, protected_snapshot=final)
        _LOGGER.info(
            "Created data snapshot (snapshot=%s databases=%d documents=%d reason=%s "
            "held_ms=%.0f waited_changes=%d attempts=%d)",
            snapshot_id,
            len(members),
            len(documents),
            reason,
            capture.held_seconds * 1000,
            capture.waited_changes,
            capture.attempts,
        )
        _record_snapshot_health(data_dir, "healthy", snapshot_id=snapshot_id)
        return final
    except _SnapshotCancelledError:
        return None
    except (OSError, sqlite3.Error, DatabaseUnavailableError, *UNUSABLE_COPY_ERRORS) as exc:
        _record_snapshot_health(data_dir, "degraded", reason=f"{type(exc).__name__}: {exc}")
        return None
    finally:
        try:
            if partial is not None:
                with suppress(OSError):
                    remove_tree(partial, within=root)
        finally:
            lock.release()


def _compare_offline_snapshot(
    data_dir: Path,
    manifest: SnapshotManifest | RawUpdateCheckpoint | None,
    marker: DataStoreMarker,
    source: OfflineSnapshotSource,
    specs: Mapping[str, DatabaseSpec],
    retain_as: str | None,
    cancelled: Callable[[], bool] | None,
) -> tuple[Path | None, str | None]:
    """Return a claimed checkpoint or the source fingerprint for a fresh capture."""
    if manifest is None:
        # The first capture can supply evidence for an immediate unchanged retry.
        return None, source.content_fingerprint(data_dir, cancelled=cancelled)
    # Reusing an older matching image would leave recovery on stale data
    # when a more recent raw checkpoint finishes verification.
    if not isinstance(manifest, SnapshotManifest):
        return None, None
    child = snapshot_root(data_dir) / manifest.snapshot_id
    if manifest.source_layout is not None and manifest.source_layout != source.layout:
        return None, None
    if manifest.source_fingerprint is None:
        # A capture that saved only its layout needs one fingerprinted capture
        # before a subsequent unchanged check can prove equality and adopt it.
        if manifest.source_layout is None:
            return None, None
        return None, source.content_fingerprint(data_dir, cancelled=cancelled)

    # The source fingerprint covers the live marker, not the manifest. An
    # omitted member would retire a registered database on complete rollback.
    if marker.databases != {
        name: MarkerEntry(member.database_id, member.format_generation)
        for name, member in manifest.members.items()
    }:
        return None, None
    modes = source.document_modes()
    if manifest.documents.keys() != modes.keys():
        return None, None
    # If old copies are temporarily unavailable, still compare the source. A
    # different source can capture independently. A matching one still verifies.
    with suppress(OSError, DatabaseUnavailableError):
        if not _snapshot_files_present(child, manifest) or (
            manifest.source_layout is not None and not document_modes_match(child, modes)
        ):
            _LOGGER.warning("Snapshot reuse rejected a damaged copy (snapshot=%s)", child.name)
            return None, None
    fingerprint = source.content_fingerprint(data_dir, cancelled=cancelled)
    if manifest.source_fingerprint != fingerprint:
        return None, fingerprint
    if read_verified_manifest(data_dir, child, specs=specs) != manifest or not document_modes_match(
        child, modes
    ):
        _LOGGER.warning("Snapshot reuse rejected a damaged copy (snapshot=%s)", child.name)
        return None, fingerprint
    source.require_unchanged(data_dir)
    if retain_as is not None:
        retain_snapshot_locked(data_dir, retain_as, manifest.snapshot_id)
    _record_snapshot_health(data_dir, "healthy", snapshot_id=manifest.snapshot_id)
    _LOGGER.info("Reused unchanged data snapshot (snapshot=%s owner=%s)", child.name, retain_as)
    return child, None


def remove_interrupted_staging(data_dir: Path) -> None:
    """Remove staging left by interrupted snapshots, checkpoints, restores and creations.

    Every Runtime start calls it, so such copies never outlast the next start;
    every snapshot does the same before it makes room. Raises
    ``DatabaseUnavailableError`` while the operation lock is busy or unavailable.
    """
    from core.database._update_checkpoint import raw_update_work_root
    from core.database._update_finalization import remove_interrupted_finalization

    data_dir = Path(data_dir)
    with operation_lock(data_dir):
        remove_staging_locked(
            data_dir, snapshot_roots=(snapshot_root(data_dir), raw_update_work_root(data_dir))
        )
    remove_interrupted_finalization(data_dir)


def remove_retired_document_copies(data_dir: Path, patterns: Iterable[str]) -> int:
    """Delete the copies of documents this vBot no longer keeps from every data snapshot.

    For plaintext credentials an older vBot captured (``oauth/*.json`` before the
    Secret Store). A reader leaves out documents it does not know, so such a
    copy is neither verified nor restored any more and every snapshot stays
    usable; a pattern of the current document set is refused. Returns how many
    copies were deleted. A failure is reported after trying independent copies.
    A published snapshot must wait when its raw redaction evidence cannot be
    read or recorded, or the inventory cannot establish whether a raw copy exists.
    """
    from core.database._update_finalization import (
        remove_retired_checkpoint_document_copies_locked,
        remove_retired_finalization_document_copies,
    )

    selected = tuple(patterns)
    if not selected or any(
        pattern in json_documents.SNAPSHOT_DOCUMENTS.values() for pattern in selected
    ):
        raise ValueError("only documents outside the snapshot document set can be removed")
    data_dir = Path(data_dir)
    removed = 0
    with operation_lock(data_dir):
        # A published snapshot can still have a private raw half. Persist its
        # redactions before deleting any corresponding published document.
        raw = remove_retired_checkpoint_document_copies_locked(data_dir, selected)
        removed += raw.removed
        failures = list(raw.failures)
        if raw.blocked_snapshot_ids is not None:
            try:
                children = _published_children(data_dir)
            except (DatabaseUnavailableError, OSError) as exc:
                failures.append(exc)
                children = []
            for child in children:
                if child.name in raw.blocked_snapshot_ids:
                    continue
                try:
                    removed += _remove_retired_published_documents(child, selected)
                except (DatabaseUnavailableError, OSError) as exc:
                    failures.append(exc)
    # A finalizer can delete its private trees without the operation lock.
    # Clean them under its separate lease after the published snapshots.
    try:
        removed += remove_retired_finalization_document_copies(data_dir, selected)
    except (DatabaseUnavailableError, OSError) as exc:
        failures.append(exc)
    if removed:
        _LOGGER.info("Deleted retired document copies from data snapshots (copies=%d)", removed)
    if failures:
        raise failures[0]
    return removed


def _remove_retired_published_documents(snapshot: Path, patterns: tuple[str, ...]) -> int:
    documents = snapshot / DOCUMENTS_DIRECTORY_NAME
    try:
        status = stat_or_none(documents, follow_symlinks=False)
        if status is None or is_link_status(status) or not stat.S_ISDIR(status.st_mode):
            return 0
        paths = json_documents.matching_data_paths(documents, patterns)
    except OSError as exc:
        raise DatabaseUnavailableError(f"snapshot {snapshot.name} cannot be listed") from exc
    removed = 0
    directories: set[Path] = set()
    for path in paths:
        if json_documents.is_snapshot_document_path(path):
            continue
        copy = documents.joinpath(*path.split("/"))
        remove_tree(copy, within=documents)
        fsync_dir(copy.parent)
        directories.add(copy.parent)
        removed += 1
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        with suppress(OSError):
            directory.rmdir()
    return removed


def _latest_update_snapshot_ids(entries: list[tuple[Path, SnapshotManifest]]) -> set[str]:
    updates = [manifest.snapshot_id for _, manifest in entries if manifest.update_checkpoint]
    return set(updates[:SNAPSHOT_UPDATE_KEEP_COUNT])


def _make_room(
    data_dir: Path,
    needed: int,
    *,
    specs: Mapping[str, DatabaseSpec] | None = None,
    cancelled: Callable[[], bool] | None = None,
    reclaim: bool = True,
    space_at: Path | None = None,
) -> bool:
    """Keep enough space beside the reserve, optionally reclaiming older snapshots.

    The latest verified snapshot, last two update checkpoints and every claim
    stay protected. Deferred raw capture checks its own volume without reclaiming
    published copies.
    Raises ``OSError`` when capacity cannot be checked or reclaimed.
    """
    root = snapshot_root(data_dir)
    capacity_path = space_at if space_at is not None else root
    retained = retained_snapshot_ids(data_dir)
    required = needed + SNAPSHOT_RESERVE_BYTES
    if shutil.disk_usage(capacity_path).free >= required:
        return True
    if not reclaim:
        return False
    from core.database.recovery import _restore_data_snapshot_locked

    entries = _inventory_entries(data_dir, strict=True)
    retained |= _latest_update_snapshot_ids(entries)
    # A byte-for-byte intact copy can still belong to a previous registration.
    # Keep everything back to the first full restore plan that succeeds here.
    for child, manifest in entries:
        if cancelled is not None and cancelled():
            raise _SnapshotCancelledError
        retained.add(manifest.snapshot_id)
        try:
            _restore_data_snapshot_locked(
                data_dir,
                child,
                specs=(specs or {}).values(),
                names=None,
                documents=True,
                retire_unlisted=False,
                cause="snapshot capacity check",
                check_only=True,
            )
        except DatabaseCorruptError, DatabaseFormatError:
            continue
        break
    else:
        return False
    removed: list[str] = []
    try:
        for child, manifest in reversed(entries):
            if cancelled is not None and cancelled():
                raise _SnapshotCancelledError
            if manifest.snapshot_id in retained:
                continue
            remove_tree(child, within=root)
            removed.append(manifest.snapshot_id)
            if shutil.disk_usage(capacity_path).free >= required:
                return True
    finally:
        if removed:
            _LOGGER.info(
                "Removed the oldest data snapshots to make room for a new one (snapshots=%s)",
                ",".join(removed),
            )
    return False


def _prune_snapshots(data_dir: Path, *, protected_snapshot: Path) -> None:
    """Apply update and operator retention after a verified publication."""
    retained_ids = retained_snapshot_ids(data_dir)
    try:
        entries = _inventory_entries(data_dir)
    except DatabaseUnavailableError:
        return
    protected = next((manifest for child, manifest in entries if child == protected_snapshot), None)
    if protected is None:
        return
    retained_ids |= _latest_update_snapshot_ids(entries)
    retained_ids.add(protected.snapshot_id)
    # Finalizing a deferred update can publish an older capture after a
    # newer operator snapshot. A full quota of claims must not evict it.
    retained_ids.add(entries[0][1].snapshot_id)
    kept_operator = [
        manifest
        for _, manifest in entries
        if not manifest.update_checkpoint and manifest.snapshot_id in retained_ids
    ]
    total = sum(manifest.total_size for manifest in kept_operator)
    retained = len(kept_operator)
    root = snapshot_root(data_dir)
    for child, manifest in entries:
        if manifest.snapshot_id in retained_ids:
            continue
        over_budget = total + manifest.total_size > SNAPSHOT_KEEP_BYTES
        if (
            manifest.update_checkpoint
            or retained >= SNAPSHOT_KEEP_COUNT
            or (over_budget and retained >= SNAPSHOT_KEEP_MINIMUM)
        ):
            with suppress(OSError):
                remove_tree(child, within=root)
        else:
            retained += 1
            total += manifest.total_size
