"""Quarantine, recovery incidents and per-member restore of canonical databases.

Recovery replaces one canonical database at a time from a verified data
snapshot member. The damaged bundle (database file plus sidecars) is moved to
``<data-dir>/quarantine/<name>/<timestamp>-<id>/`` and never deleted. Every
restore publishes a durable incident at ``<data-dir>/incidents/<name>.json``:
first as ``pending`` before anything is replaced, then as ``ok`` once the
restored file verified. A crash between the two resumes on the next open. The
incident id doubles as the database's restore id (``Database.restore_id``).

Automatic restore runs only when opening a registered database finds it
missing, damaged or with another identity; never for a busy or locked file,
never over a database a newer vBot changed, and never over an intact database
whose schema differs from this vBot's declaration. An operator restore of a data
snapshot (selected databases, the JSON document set, or the complete snapshot)
holds the maintenance guard, so Runtime refuses a half-restored data
directory. A complete restore also retires databases registered after the
snapshot: their bundles move to quarantine and their registrations are
removed, so the data directory matches the snapshot again. A restored member
whose database is no longer registered (retired or unregistered since the
snapshot) is registered again with the snapshot's identity.

``unregister_database`` is the operator's release of one Extension database
whose Extension was removed: its bundle moves to quarantine and its
registration is dropped, so data snapshots no longer wait for it.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import stat
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from core.database._connections import (
    classified_error,
    database_files,
    has_live_connection,
    readonly_sqlite_uri,
)
from core.database._documents import (
    DOCUMENT_QUARANTINE_NAME,
    DocumentRestore,
    plan_document_restore,
    restore_documents,
    verify_documents,
)
from core.database._files import directories_present, directory_sync_order, fsync_dir, fsync_file
from core.database._incidents import (
    INCIDENT_ROOT_NAME as INCIDENT_ROOT_NAME,
)
from core.database._incidents import (
    acknowledge_incident as acknowledge_incident,
)
from core.database._incidents import (
    active_incidents as active_incidents,
)
from core.database._incidents import (
    incident_path as incident_path,
)
from core.database._incidents import (
    latest_restore_id as latest_restore_id,
)
from core.database._incidents import (
    pending_restore as pending_restore,
)
from core.database._incidents import (
    read_incident as read_incident,
)
from core.database._incidents import (
    read_incidents as read_incidents,
)
from core.database._incidents import (
    write_incident as write_incident,
)
from core.database._schema import KERNEL_SCHEMA_SQL, declared_schema, schema_changes
from core.database._staging import restore_staging_path
from core.database.errors import (
    DatabaseCorruptError,
    DatabaseFormatError,
    DatabaseSchemaMismatchError,
    DatabaseUnavailableError,
)
from core.database.marker import (
    MarkerEntry,
    _finish_maintenance_locked,
    acquire_operation_lock,
    maintenance_locked,
    operation_lock,
    read_marker,
    register_database_locked,
    require_maintenance_scope,
    require_no_maintenance,
    unregister_databases_locked,
    valid_database_id,
)
from core.database.snapshots import (
    UNUSABLE_COPY_ERRORS,
    SnapshotManifest,
    SnapshotMember,
    member_path,
    member_restore_candidates,
    read_manifest,
    snapshot_root,
    verify_database_file,
    verify_member,
)
from core.database.spec import (
    DatabaseSpec,
    canonical_database_path,
    is_extension_database_name,
    validate_database_name,
)
from core.utils.file_status import exists_strict, is_link_status, stat_or_none
from core.utils.timestamps import utc_now_timestamp
from core.utils.tree_move import remove_tree

_LOGGER = logging.getLogger("vbot.database")

QUARANTINE_ROOT_NAME = "quarantine"
RESTORE_OPERATION = "restore"


@dataclass(frozen=True)
class QuarantineResult:
    """Outcome of moving one database bundle to quarantine."""

    status: Literal["no_bundle", "success", "failed"]
    path: Path | None = None
    reason: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == "success"

    @property
    def had_bundle(self) -> bool:
        return self.status != "no_bundle"


@dataclass(frozen=True)
class SnapshotRestore:
    """What one data-snapshot restore changed, or would change with ``check_only``.

    ``documents`` is ``None`` when the JSON document set was not selected.
    ``retired`` names databases registered after the snapshot that a complete
    restore moved to quarantine and unregistered. ``registered`` names restored
    databases that were no longer registered and are registered again.
    """

    snapshot_id: str
    databases: tuple[str, ...] = ()
    documents: DocumentRestore | None = None
    retired: tuple[str, ...] = ()
    registered: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnregisteredDatabase:
    """One database released by ``unregister_database`` or ``retire_core_databases``.

    ``quarantine`` holds its moved files, or is ``None`` when it had none.
    """

    name: str
    database_id: str
    quarantine: Path | None


@dataclass(frozen=True)
class _Probe:
    usable: bool
    recoverable: bool
    cause: str
    detected_at: str


# ---------------------------------------------------------------------------
# Quarantine
# ---------------------------------------------------------------------------


def quarantine_root(data_dir: Path) -> Path:
    return Path(data_dir) / QUARANTINE_ROOT_NAME


def quarantine_batches(data_dir: Path, name: str) -> tuple[Path, ...]:
    """Every batch of the quarantine child ``name``, by batch name (oldest first).

    ``DOCUMENT_QUARANTINE_NAME`` holds the JSON documents set restores replaced.
    Only real directories count, never a link. Raises ``OSError`` when the
    quarantine cannot be listed; a missing one holds no batch.
    """
    root = quarantine_root(data_dir) / name
    if not directories_present(root.parent, root):
        return ()
    try:
        with os.scandir(root) as entries:
            found = [
                Path(entry.path)
                for entry in entries
                if not is_link_status(status := entry.stat(follow_symlinks=False))
                and stat.S_ISDIR(status.st_mode)
            ]
    except FileNotFoundError, NotADirectoryError:
        return ()
    return tuple(sorted(found, key=lambda path: path.name))


def _new_quarantine_path(data_dir: Path, name: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return quarantine_root(data_dir) / name / f"{stamp}-{uuid.uuid4().hex[:8]}"


def _check_quarantine_destination(data_dir: Path, name: str) -> None:
    root = quarantine_root(data_dir)
    try:
        directories_present(root, root / name)
    except OSError as exc:
        raise DatabaseUnavailableError(f"the {name} quarantine is unavailable") from exc


def _bundle(path: Path) -> list[Path]:
    """The files of a database bundle; raises ``OSError`` when one cannot be checked."""
    members: list[Path] = []
    for member in database_files(path):
        status = stat_or_none(member, follow_symlinks=False)
        if status is None:
            continue
        if is_link_status(status) or not stat.S_ISREG(status.st_mode):
            raise OSError(f"database bundle entry is not a regular file: {member}")
        members.append(member)
    return members


def _checked_bundle(data_dir: Path, name: str) -> list[Path]:
    """Validate both ends of a move before staging a restore or releasing a database."""
    path = canonical_database_path(data_dir, name)
    try:
        if is_extension_database_name(name):
            directories_present(path.parent.parent, path.parent)
        members = _bundle(path)
    except OSError as exc:
        raise DatabaseUnavailableError(f"the {name} database bundle is unavailable") from exc
    if members:
        _check_quarantine_destination(data_dir, name)
    return members


def _holds_bundle(path: Path) -> bool:
    """Whether any bundle file is at ``path``; one that cannot be checked may be."""
    try:
        return bool(_bundle(path))
    except OSError:
        return True


def _quarantine_bundle(
    data_dir: Path, name: str, *, destination: Path | None = None
) -> QuarantineResult:
    """Move a complete bundle, or roll back every member on the first failure."""
    members = _checked_bundle(data_dir, name)
    if not members:
        return QuarantineResult("no_bundle")
    batch = destination or _new_quarantine_path(data_dir, name)
    try:
        batch.parent.mkdir(parents=True, exist_ok=True)
        batch.mkdir()
    except OSError as exc:
        return QuarantineResult("failed", reason=str(exc))
    moved: list[tuple[Path, Path]] = []
    try:
        for directory in directory_sync_order(data_dir, (batch.parent,)):
            fsync_dir(directory)
        for member in members:
            target = batch / member.name
            os.replace(member, target)
            moved.append((member, target))
        fsync_dir(batch)
        fsync_dir(members[0].parent)
    except OSError as exc:
        rollback_errors: list[str] = []
        for original, target in reversed(moved):
            try:
                os.replace(target, original)
            except OSError as rollback_error:
                rollback_errors.append(str(rollback_error))
        # Never recursively delete evidence: a failed rollback can leave the
        # only copy of a bundle member here. Only remove an empty directory.
        with suppress(OSError):
            batch.rmdir()
        reason = str(exc)
        if rollback_errors:
            reason += f"; rollback failed; retained bundle at {batch}: " + "; ".join(
                rollback_errors
            )
        return QuarantineResult("failed", path=batch if rollback_errors else None, reason=reason)
    return QuarantineResult("success", path=batch)


# ---------------------------------------------------------------------------
# Probing and compatibility
# ---------------------------------------------------------------------------


def _ledger_breaks(connection: sqlite3.Connection, spec: DatabaseSpec) -> list[str]:
    declared = {migration.name for migration in spec.migrations}
    return sorted(
        str(name)
        for name, breaks_older in connection.execute(
            "SELECT name, breaks_older FROM kernel_migrations"
        )
        if str(name) not in declared and breaks_older
    )


def _schema_compatible(connection: sqlite3.Connection, spec: DatabaseSpec) -> bool:
    """Whether opening would reconcile this file additively instead of refusing it."""
    try:
        schema_changes(
            connection,
            declared_schema(KERNEL_SCHEMA_SQL + spec.schema_sql),
            database=spec.name,
            retired_indexes=spec.retired_indexes,
        )
    except DatabaseSchemaMismatchError:
        return False
    return True


def _member_compatible(path: Path, spec: DatabaseSpec | None) -> bool:
    """Reject a snapshot member this vBot could not open before anything changes."""
    if spec is None:
        return True
    try:
        with closing(sqlite3.connect(readonly_sqlite_uri(path), uri=True)) as connection:
            generation = int(connection.execute("PRAGMA user_version").fetchone()[0])
            return (
                generation == spec.format_generation
                and not _ledger_breaks(connection, spec)
                and _schema_compatible(connection, spec)
            )
    except sqlite3.Error as exc:
        translated = classified_error(exc, f"the {spec.name} snapshot member could not be read")
        if isinstance(translated, DatabaseUnavailableError):
            raise translated from exc
        return False
    except OSError as exc:
        raise DatabaseUnavailableError(
            f"the {spec.name} snapshot member could not be read"
        ) from exc


def _probe(spec: DatabaseSpec, expected_database_id: str) -> _Probe:
    """Decide whether the canonical file is usable, restorable, or must be left alone."""
    detected_at = utc_now_timestamp()
    name = spec.name

    def damaged(cause: str) -> _Probe:
        return _Probe(False, True, cause, detected_at)

    def untouchable(cause: str) -> _Probe:
        return _Probe(False, False, cause, detected_at)

    try:
        present = exists_strict(spec.path)
    except OSError:
        # A file that cannot be checked may hold newer data than any snapshot.
        return untouchable(f"operational {name} database failure")
    if not present:
        return damaged(f"missing canonical {name} database")
    try:
        with closing(sqlite3.connect(readonly_sqlite_uri(spec.path), uri=True)) as connection:
            application_id = int(connection.execute("PRAGMA application_id").fetchone()[0])
            generation = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if application_id != spec.application_id:
                return damaged(f"{name} database identity is invalid")
            if generation != spec.format_generation:
                # The ordinary open requires conversion for an older generation.
                # A pending incident must not turn it into a corruption restore.
                return untouchable(f"{name} database format generation differs")
            # A damaged identity must not override evidence of an incompatible
            # format. Check the ledger even if kernel_meta itself is missing.
            if _ledger_breaks(connection, spec):
                return untouchable(f"{name} database was changed by a newer vBot")
            identity = dict(connection.execute("SELECT key, value FROM kernel_meta").fetchall())
            recorded_generation = identity.get("format_generation")
            if recorded_generation is not None and recorded_generation != str(generation):
                return untouchable(f"{name} database format generation differs")
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                return damaged(f"{name} database integrity failure")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                return damaged(f"{name} database foreign-key failure")
            if not _schema_compatible(connection, spec):
                # An intact file this vBot cannot reconcile is a compatibility
                # problem; an older snapshot would silently lose its newer data.
                return untouchable(f"{name} database schema differs from the declaration")
            database_id = identity.get("database_id")
            if (
                recorded_generation is None
                or identity.get("database_name") != name
                or not valid_database_id(database_id)
                or database_id != expected_database_id
            ):
                return damaged(f"{name} database identity mismatch")
        return _Probe(True, False, "", detected_at)
    except sqlite3.Error as exc:
        translated = classified_error(exc, "")
        if isinstance(translated, DatabaseUnavailableError):
            return untouchable(f"operational {name} database failure")
        return damaged(f"malformed canonical {name} database")
    except OSError:
        return untouchable(f"operational {name} database failure")


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def _install_member(
    data_dir: Path,
    name: str,
    target: Path,
    snapshot_dir: Path,
    member: SnapshotMember,
    spec: DatabaseSpec | None,
    *,
    before_replace: Any,
) -> Path | None:
    """Stage verified bytes, quarantine the old bundle, publish, verify again.

    Operational failures never select older data: after publication the
    restored database or the quarantined original can be the only good copy,
    so both are kept and the next open verifies them again.
    """
    source = member_path(snapshot_dir, member)
    if source is None:
        raise DatabaseCorruptError(f"snapshot member {name} is missing")
    temporary = restore_staging_path(target)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, temporary)
        # The snapshot may be read-only. The restored database must support
        # the owner's writer connection, without changing the snapshot itself.
        mode = stat.S_IMODE(temporary.stat().st_mode)
        writable = mode | stat.S_IRUSR | stat.S_IWUSR
        if writable != mode:
            temporary.chmod(writable)
        verify_member(snapshot_dir, member, spec=spec, path=temporary)
        fsync_file(temporary)
        for directory in directory_sync_order(data_dir, (temporary.parent,)):
            fsync_dir(directory)
        quarantine_path = _new_quarantine_path(data_dir, name) if _bundle(target) else None
        before_replace(quarantine_path)
        quarantine = _quarantine_bundle(data_dir, name, destination=quarantine_path)
        if quarantine.had_bundle and not quarantine.succeeded:
            raise DatabaseUnavailableError(quarantine.reason or f"{name} quarantine failed")
        os.replace(temporary, target)
        fsync_dir(target.parent)
        verify_database_file(
            target,
            name=name,
            spec=spec,
            expected_database_id=member.database_id,
            fact_names=member.facts,
        )
        return quarantine.path
    except (OSError, sqlite3.Error, *UNUSABLE_COPY_ERRORS) as exc:
        raise DatabaseUnavailableError(
            f"the {name} snapshot member could not be installed"
        ) from exc
    finally:
        with suppress(OSError):
            remove_tree(temporary, within=data_dir)


def _restore_member_locked(
    data_dir: Path,
    name: str,
    snapshot_dir: Path,
    manifest: SnapshotManifest,
    member: SnapshotMember,
    spec: DatabaseSpec | None,
    *,
    cause: str,
    failure_detected_at: str,
    resuming: bool = False,
) -> dict[str, Any] | None:
    """Restore one verified member under the operation lock, with its incident.

    Returns the completed incident, or ``None`` when this member was not restored.
    """
    target = canonical_database_path(data_dir, name)
    _checked_bundle(data_dir, name)
    if has_live_connection(target):
        return None
    source = member_path(snapshot_dir, member)
    if source is None or not _member_compatible(source, spec):
        return None
    try:
        verify_member(snapshot_dir, member, spec=spec)
    except UNUSABLE_COPY_ERRORS:
        return None
    pending = read_incident(data_dir, name)
    if (
        resuming
        and pending is not None
        and pending["verification"] == "ok"
        and pending["restored_snapshot_id"] == manifest.snapshot_id
    ):
        try:
            # The main file can match while a sidecar holds additional changes.
            if _bundle(target) == [target]:
                verify_member(snapshot_dir, member, spec=spec, path=target)
                return pending
        except UNUSABLE_COPY_ERRORS:
            pass
        except OSError as exc:
            raise DatabaseUnavailableError(f"the {name} database is unavailable") from exc
    if pending is not None and (
        pending["verification"] != "pending"
        or pending["restored_snapshot_id"] != manifest.snapshot_id
    ):
        pending = None
    incident_id = str(pending["incident_id"]) if pending else uuid.uuid4().hex
    retained_quarantine = pending["quarantine"] if pending else None
    if retained_quarantine and not _holds_bundle(Path(retained_quarantine) / target.name):
        # A fully rolled-back attempt only reserved this path; it holds no evidence.
        retained_quarantine = None
    if pending is not None:
        # Reinstalling the snapshot can discard writes made since the pending
        # attempt. Only confirmation of an already installed copy preserves
        # that attempt's exact interval (_confirm_pending).
        failure_detected_at = max(failure_detected_at, pending["possible_loss_interval"]["end"])
        cause = pending["cause"]

    def publish_pending(quarantine_path: Path | None) -> None:
        write_incident(
            data_dir,
            name,
            cause=cause,
            quarantine_path=retained_quarantine or quarantine_path,
            restored_snapshot_id=manifest.snapshot_id,
            restored_snapshot_time=manifest.created_at,
            failure_detected_at=failure_detected_at,
            verification="pending",
            incident_id=incident_id,
            previous=pending,
        )

    quarantine_path = _install_member(
        data_dir, name, target, snapshot_dir, member, spec, before_replace=publish_pending
    )
    # A publication failure is operational, not evidence that this snapshot is
    # unusable: it propagates so auto-restore stops instead of restoring an
    # older candidate over the already verified database.
    return write_incident(
        data_dir,
        name,
        cause=cause,
        quarantine_path=retained_quarantine or quarantine_path,
        restored_snapshot_id=manifest.snapshot_id,
        restored_snapshot_time=manifest.created_at,
        failure_detected_at=failure_detected_at,
        verification="ok",
        incident_id=incident_id,
        previous=pending,
    )


def _log_automatic_restore(event: str, incident: Mapping[str, Any]) -> None:
    """Report an automatic restore at ERROR: data written after the snapshot may be lost."""
    _LOGGER.error(
        "%s (database=%s snapshot=%s quarantine=%s cause=%s)",
        event,
        incident["database"],
        incident["restored_snapshot_id"],
        incident["quarantine"] or "none",
        incident["cause"],
    )


def _confirm_pending(data_dir: Path, spec: DatabaseSpec) -> None:
    """Complete an interrupted restore whose member was already installed."""
    pending = read_incident(data_dir, spec.name)
    if pending is None or pending["verification"] != "pending":
        return
    snapshot_dir = snapshot_root(data_dir) / pending["restored_snapshot_id"]
    manifest = read_manifest(data_dir, snapshot_dir)
    member = None if manifest is None else manifest.members.get(spec.name)
    if member is None:
        return
    try:
        verify_member(snapshot_dir, member, spec=spec, path=spec.path)
    except UNUSABLE_COPY_ERRORS:
        # An interruption before quarantine left the original usable. It is
        # not evidence that the requested snapshot was restored.
        return
    incident = write_incident(
        data_dir,
        spec.name,
        cause=pending["cause"],
        quarantine_path=pending["quarantine"],
        restored_snapshot_id=pending["restored_snapshot_id"],
        restored_snapshot_time=pending["restored_snapshot_time"],
        failure_detected_at=pending["possible_loss_interval"]["end"],
        verification="ok",
        incident_id=pending["incident_id"],
        previous=pending,
    )
    _log_automatic_restore("Completed interrupted restore from data snapshot", incident)


def auto_restore_if_needed(data_dir: Path, spec: DatabaseSpec, expected_database_id: str) -> bool:
    """Restore ``spec`` from the newest verified member after a locked re-probe.

    Returns ``True`` only when a member was installed. A usable database is left
    alone (an interrupted restore that already installed its member is
    confirmed). Busy, locked or newer-vBot databases are never replaced.
    """
    data_dir = Path(data_dir)
    lock = acquire_operation_lock(data_dir)
    if lock is None:
        return False
    try:
        require_no_maintenance(data_dir)
        marker = read_marker(data_dir)
        entry = None if marker is None else marker.databases.get(spec.name)
        if (
            entry is None
            or entry.database_id != expected_database_id
            or entry.format_generation != spec.format_generation
        ):
            # Unregistered or replaced meanwhile: nothing here may be restored.
            return False
        probe = _probe(spec, expected_database_id)
        if probe.usable:
            _confirm_pending(data_dir, spec)
            return False
        if not probe.recoverable:
            return False
        for snapshot_dir, manifest, member in member_restore_candidates(
            data_dir, spec.name, database_id=expected_database_id, spec=spec
        ):
            try:
                incident = _restore_member_locked(
                    data_dir,
                    spec.name,
                    snapshot_dir,
                    manifest,
                    member,
                    spec,
                    cause=probe.cause,
                    failure_detected_at=probe.detected_at,
                )
            except DatabaseUnavailableError:
                # The opener only learns that nothing was restored, while the
                # original may already sit in quarantine: report the reason here.
                _LOGGER.error(
                    "Automatic restore from data snapshot failed "
                    "(database=%s snapshot=%s cause=%s)",
                    spec.name,
                    manifest.snapshot_id,
                    probe.cause,
                    exc_info=True,
                )
                return False
            if incident is not None:
                _log_automatic_restore(
                    "Automatically restored database from data snapshot", incident
                )
                return True
        return False
    finally:
        lock.release()


def restore_data_snapshot(
    data_dir: Path,
    snapshot_dir: Path,
    *,
    specs: Iterable[DatabaseSpec] = (),
    names: Iterable[str] | None = None,
    documents: bool = False,
    retire_unlisted: bool = False,
    cause: str = "manual operator restore",
    check_only: bool = False,
    before_restore: Callable[[], None] | None = None,
) -> SnapshotRestore:
    """Restore parts of one verified data snapshot while Runtime is stopped.

    ``names`` selects database members; ``None`` selects every member.
    ``documents`` also restores the JSON document set as one unit (see
    ``core.database._documents``). ``retire_unlisted`` (only with every
    member selected) moves databases the marker registers but the snapshot
    does not hold to quarantine and unregisters them. Everything selected
    must verify, and every database member must match the database registered
    under its name, before anything changes; a member whose name is not
    registered is restored and registered with the snapshot's identity.
    ``check_only`` stops after that and returns the plan. The maintenance
    guard covers the whole restore, so an interrupted restore keeps Runtime
    from starting until it is repeated.
    ``specs`` add compatibility and owner-fact checks for the members they
    describe.
    ``before_restore`` admits a fresh restore after validation, under the
    maintenance guard and operation lock, before the first replacement. A
    callback failure removes that fresh guard and leaves data unchanged. This
    admission cannot resume existing maintenance and is skipped by ``check_only``.
    """
    data_dir = Path(data_dir)
    with operation_lock(data_dir):
        return _restore_data_snapshot_locked(
            data_dir,
            snapshot_dir,
            specs=specs,
            names=names,
            documents=documents,
            retire_unlisted=retire_unlisted,
            cause=cause,
            check_only=check_only,
            before_restore=before_restore,
        )


def _restore_data_snapshot_locked(
    data_dir: Path,
    snapshot_dir: Path,
    *,
    specs: Iterable[DatabaseSpec],
    names: Iterable[str] | None,
    documents: bool,
    retire_unlisted: bool,
    cause: str,
    check_only: bool,
    before_restore: Callable[[], None] | None = None,
) -> SnapshotRestore:
    """Plan and restore while the caller continuously holds the operation lock."""
    if before_restore is not None:
        require_no_maintenance(data_dir)
    marker = read_marker(data_dir)
    if marker is None:
        raise DatabaseFormatError(
            f"the data directory does not authorize a current-format data store: {data_dir}"
        )
    manifest = read_manifest(data_dir, snapshot_dir)
    if manifest is None:
        raise DatabaseCorruptError(f"snapshot is missing or malformed: {Path(snapshot_dir).name}")
    if retire_unlisted and names is not None:
        raise ValueError("retiring unlisted databases requires restoring every member")
    selected = tuple(sorted(manifest.members) if names is None else sorted(set(names)))
    if not selected and not documents:
        raise ValueError("no snapshot member selected")
    scope = {
        "snapshot_id": manifest.snapshot_id,
        "databases": list(selected),
        "documents": documents,
        "retire_unlisted": retire_unlisted,
    }
    resuming = require_maintenance_scope(data_dir, RESTORE_OPERATION, scope)
    known_specs = {spec.name: spec for spec in specs}
    registered: list[str] = []
    for name in selected:
        member = manifest.members.get(name)
        if member is None:
            raise DatabaseFormatError(f"snapshot {manifest.snapshot_id} has no {name} member")
        entry = marker.databases.get(name)
        if entry is None:
            registered.append(name)
        elif entry != MarkerEntry(member.database_id, member.format_generation):
            # Restoring a registered member keeps its marker. A different
            # generation would leave the installed file impossible to open.
            raise DatabaseFormatError(
                f"snapshot member {name} does not belong to this data directory's {name} database"
            )
        verify_member(snapshot_dir, member, spec=known_specs.get(name))
        source = member_path(snapshot_dir, member)
        if source is None or not _member_compatible(source, known_specs.get(name)):
            raise DatabaseFormatError(f"snapshot member {name} cannot be opened by this vBot")
        read_incident(data_dir, name)
        _checked_bundle(data_dir, name)
    document_members = manifest.documents if documents else None
    document_plan: DocumentRestore | None = None
    verified_documents: dict[str, tuple[str, int]] = {}
    if document_members is not None:
        verified_documents = verify_documents(snapshot_dir, document_members)
        document_plan = plan_document_restore(data_dir, verified_documents)
        if document_plan.changed:
            _check_quarantine_destination(data_dir, DOCUMENT_QUARANTINE_NAME)
    retired = (
        tuple(sorted(name for name in marker.databases if name not in manifest.members))
        if retire_unlisted
        else ()
    )
    for name in retired:
        _checked_bundle(data_dir, name)
        if has_live_connection(canonical_database_path(data_dir, name)):
            raise DatabaseUnavailableError(f"the {name} database is open; it cannot be retired")
    if check_only:
        return SnapshotRestore(
            manifest.snapshot_id, selected, document_plan, retired, tuple(registered)
        )
    # A restore plan can be checked before the server stops. Once executing,
    # reject any still-open member before replacing an earlier one.
    for name in selected:
        if has_live_connection(canonical_database_path(data_dir, name)):
            raise DatabaseUnavailableError(f"the {name} database is open; it cannot be restored")
    document_result: DocumentRestore | None = None
    with maintenance_locked(data_dir, RESTORE_OPERATION, resume=True, scope=scope) as guard:
        if before_restore is not None:
            try:
                before_restore()
            except BaseException:
                # No database, registration or document has changed yet. Never
                # clear an earlier incomplete restore: admission excluded it.
                _finish_maintenance_locked(data_dir, guard)
                raise
        detected_at = utc_now_timestamp()
        for name in selected:
            if not _restore_member_locked(
                data_dir,
                name,
                snapshot_dir,
                manifest,
                manifest.members[name],
                known_specs.get(name),
                cause=cause,
                failure_detected_at=detected_at,
                resuming=resuming,
            ):
                raise DatabaseUnavailableError(
                    f"the {name} member could not be restored; it is open or changed"
                )
            if name in registered:
                member = manifest.members[name]
                register_database_locked(
                    data_dir, name, MarkerEntry(member.database_id, member.format_generation)
                )
        _retire_databases_locked(data_dir, retired)
        if document_members is not None:
            document_result = restore_documents(
                data_dir,
                snapshot_dir,
                document_members,
                verified=verified_documents,
                quarantine_batch=_new_quarantine_path(data_dir, DOCUMENT_QUARANTINE_NAME),
            )
    _LOGGER.info(
        "Restored data snapshot (snapshot=%s databases=%s%s retired=%s registered=%s cause=%s)",
        manifest.snapshot_id,
        ",".join(selected) or "none",
        ""
        if document_result is None
        else f" documents_restored={len(document_result.restored)}"
        f" documents_removed={len(document_result.removed)}",
        ",".join(retired) or "none",
        ",".join(registered) or "none",
        cause,
    )
    return SnapshotRestore(
        manifest.snapshot_id, selected, document_result, retired, tuple(registered)
    )


def unregister_database(data_dir: Path, name: str) -> UnregisteredDatabase:
    """Release a registered Extension database: quarantine its files, drop its registration.

    For the database of an Extension that was removed: data snapshots and
    updates require every registered database to have its file, and no uninstall
    flow releases it otherwise. The bundle moves to quarantine first and is never
    deleted, so a crash leaves at most a registration without a file, which a
    repeated call releases. Earlier data snapshots keep their copy, and a
    snapshot restore registers it again.

    Raises ``ValueError`` for a core database (vBot recreates or restores those
    itself) or a name that is not registered, ``DatabaseFormatError`` while data
    maintenance is incomplete, and ``DatabaseUnavailableError`` while this
    process has the database open or its files cannot be moved.
    """
    data_dir = Path(data_dir)
    validate_database_name(name)
    if not is_extension_database_name(name):
        raise ValueError(
            f"{name} is a core vBot database and cannot be unregistered; only Extension "
            "databases (ext.<extension>.<name>) can"
        )
    require_no_maintenance(data_dir)
    lock = acquire_operation_lock(data_dir)
    if lock is None:
        raise DatabaseUnavailableError("the data-store operation lock is busy")
    try:
        require_no_maintenance(data_dir)
        marker = read_marker(data_dir)
        if marker is None:
            raise DatabaseFormatError(
                f"the data directory does not authorize a current-format data store: {data_dir}"
            )
        entry = marker.databases.get(name)
        if entry is None:
            known = sorted(item for item in marker.databases if is_extension_database_name(item))
            raise ValueError(
                f"{name} is not a registered database; registered Extension databases: "
                + (", ".join(known) or "none")
            )
        if has_live_connection(canonical_database_path(data_dir, name)):
            raise DatabaseUnavailableError(
                f"the {name} database is open; disable its Extension before unregistering it"
            )
        quarantine = _retire_databases_locked(data_dir, (name,))[name]
    finally:
        lock.release()
    _LOGGER.info(
        "Unregistered database (database=%s database_id=%s quarantine=%s)",
        name,
        entry.database_id,
        quarantine or "none",
    )
    return UnregisteredDatabase(name, entry.database_id, quarantine)


def retire_core_databases(data_dir: Path, names: Iterable[str]) -> tuple[UnregisteredDatabase, ...]:
    """Release registered core databases whose owner this vBot no longer has.

    Normal Runtime startup calls it with the retired names, so a database whose
    owner was removed leaves the marker and stops entering data snapshots. Each
    registered bundle moves to quarantine and is never deleted; names that are
    not registered are skipped, so repeating the call is harmless. Earlier
    snapshots keep their copy, and a snapshot restore registers it again.

    Raises ``ValueError`` for an Extension name, ``DatabaseFormatError`` while data
    maintenance is incomplete or without a marker, and
    ``DatabaseUnavailableError`` while the operation lock is busy, this process
    has one of the databases open, or its files cannot be moved.
    """
    data_dir = Path(data_dir)
    names = tuple(names)
    for name in names:
        validate_database_name(name)
        if is_extension_database_name(name):
            raise ValueError(f"{name} is an Extension database; use unregister_database")
    require_no_maintenance(data_dir)
    lock = acquire_operation_lock(data_dir)
    if lock is None:
        raise DatabaseUnavailableError("the data-store operation lock is busy")
    try:
        require_no_maintenance(data_dir)
        marker = read_marker(data_dir)
        if marker is None:
            raise DatabaseFormatError(
                f"the data directory does not authorize a current-format data store: {data_dir}"
            )
        entries = {name: marker.databases[name] for name in names if name in marker.databases}
        for name in entries:
            if has_live_connection(canonical_database_path(data_dir, name)):
                raise DatabaseUnavailableError(f"the {name} database is open")
        quarantined = _retire_databases_locked(data_dir, entries)
    finally:
        lock.release()
    retired = tuple(
        UnregisteredDatabase(name, entry.database_id, quarantined[name])
        for name, entry in entries.items()
    )
    for item in retired:
        _LOGGER.info(
            "Retired database (database=%s database_id=%s quarantine=%s)",
            item.name,
            item.database_id,
            item.quarantine or "none",
        )
    return retired


def _retire_databases_locked(data_dir: Path, names: Iterable[str]) -> dict[str, Path | None]:
    """Quarantine each bundle, then drop the registrations; repeatable after a crash.

    Returns each name's quarantine directory, ``None`` when it had no files.
    """
    names = tuple(names)
    quarantined: dict[str, Path | None] = {}
    for name in names:
        result = _quarantine_bundle(data_dir, name)
        if result.had_bundle and not result.succeeded:
            raise DatabaseUnavailableError(
                result.reason or f"the {name} database could not be moved to quarantine"
            )
        quarantined[name] = result.path
    if names:
        unregister_databases_locked(data_dir, names)
    return quarantined


__all__ = [
    "QuarantineResult",
    "SnapshotRestore",
    "UnregisteredDatabase",
    "acknowledge_incident",
    "active_incidents",
    "auto_restore_if_needed",
    "incident_path",
    "latest_restore_id",
    "pending_restore",
    "quarantine_root",
    "read_incident",
    "read_incidents",
    "restore_data_snapshot",
    "retire_core_databases",
    "unregister_database",
    "write_incident",
]
