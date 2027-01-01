"""Verify and compact a private pre-update checkpoint after startup."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

import core.json_documents as json_documents
from core.database._connections import copy_database, readonly_sqlite_uri, sqlite_source_id
from core.database._documents import (
    DOCUMENTS_DIRECTORY_NAME,
    DocumentMember,
    _contained_file,
    documents_payload,
    parse_documents,
    sync_documents,
    verify_documents,
)
from core.database._files import fsync_dir, fsync_file, sha256_file
from core.database._snapshot_manifest import (
    _SNAPSHOT_ID_PATTERN,
    SNAPSHOT_MANIFEST_NAME,
    SnapshotManifest,
    SnapshotMember,
    _write_manifest,
    read_manifest,
    snapshot_root,
)
from core.database._snapshot_retention import retained_snapshot_ids
from core.database._snapshot_verification import verify_database_file, verify_member
from core.database._staging import is_snapshot_staging
from core.database._update_checkpoint import (
    RawUpdateCheckpoint,
    raw_update_checkpoint_path,
    raw_update_work_root,
    read_raw_update_checkpoint,
)
from core.database._update_checkpoint_health import record_checkpoint_verification_failure
from core.database.errors import DatabaseCorruptError, DatabaseError, DatabaseUnavailableError
from core.database.marker import operation_lock, require_no_maintenance
from core.database.spec import DatabaseSpec
from core.utils.atomic import atomic_write_text, replace_path
from core.utils.file_lock import acquire_file_lock, release_file_lock
from core.utils.file_status import exists_strict, is_link_status, stat_or_none
from core.utils.tree_move import remove_tree
from core.utils.version import detect_vbot_version

_LOGGER = logging.getLogger("vbot.database")
_REDACTIONS = "checkpoint-redactions.json"
_FINALIZING = re.compile(r"^\.[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.finalizing$")
_FINALIZED = re.compile(r"^\.[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.finalized$")
_FINALIZATION_TIMEOUT = 3600.0
_BLOCK = 1024 * 1024


class _FinalizationLockBusyError(DatabaseUnavailableError):
    """A finalizer still owns its private workspace."""


@contextmanager
def finalization_lock(data_dir: Path, *, wait: bool = True) -> Iterator[None]:
    """Own raw checkpoint compaction or GC before taking the data-store lock."""
    root = raw_update_work_root(data_dir)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root_status = root.lstat()
    if is_link_status(root_status) or not stat.S_ISDIR(root_status.st_mode):
        raise DatabaseUnavailableError("the update checkpoint workspace is unsafe")
    lock_path = root / ".finalization.lock"
    lock_status = stat_or_none(lock_path, follow_symlinks=False)
    if lock_status is not None and (
        is_link_status(lock_status) or not stat.S_ISREG(lock_status.st_mode)
    ):
        raise DatabaseUnavailableError("the update checkpoint finalization lock is unsafe")
    deadline = time.monotonic() + (_FINALIZATION_TIMEOUT if wait else 0)
    with lock_path.open("a+b") as lock:
        while True:
            try:
                acquire_file_lock(lock.fileno())
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise _FinalizationLockBusyError(
                        "update checkpoint finalization is busy"
                    ) from exc
                time.sleep(0.1)
        try:
            yield
        finally:
            release_file_lock(lock.fileno())


def _raw_hash_identity(hashes: Mapping[str, str]) -> str:
    record = json.dumps(sorted(hashes.items()), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(record.encode("ascii")).hexdigest()


def _read_redactions(checkpoint_dir: Path, checkpoint: RawUpdateCheckpoint) -> frozenset[str]:
    path = checkpoint_dir / _REDACTIONS
    status = stat_or_none(path, follow_symlinks=False)
    if status is None:
        return frozenset()
    if is_link_status(status) or not stat.S_ISREG(status.st_mode) or status.st_size > 16 * _BLOCK:
        raise DatabaseCorruptError("invalid update checkpoint redactions")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise DatabaseCorruptError("invalid update checkpoint redactions") from exc
    if (
        not isinstance(value, dict)
        or type(value.get("format_version")) is not int
        or value["format_version"] != 1
        or value.get("snapshot_id") != checkpoint.snapshot_id
    ):
        raise DatabaseCorruptError("invalid update checkpoint redactions")
    redacted = parse_documents(value.get("documents"), include_unknown=True)
    if any(checkpoint.documents.get(path) != member for path, member in redacted.items()):
        raise DatabaseCorruptError("update checkpoint redactions do not match the capture")
    return frozenset(redacted)


type _Verification = Callable[[], AbstractContextManager[None]]


def _verified_document_blocks(
    root: Path, path: str, member: DocumentMember, permissions: int, verifying: _Verification
) -> Generator[bytes]:
    """Read and verify the captured bytes while the caller writes them to staging."""
    with verifying():
        source = _contained_file(root, path.split("/"))
        if source is None:
            raise DatabaseCorruptError(f"update checkpoint document {path} is missing")
        digest = hashlib.sha256()
        size = 0
        with source.open("rb") as reader:
            if stat.S_IMODE(os.fstat(reader.fileno()).st_mode) != permissions:
                raise DatabaseCorruptError(f"update checkpoint document {path} mode mismatch")
            for block in iter(lambda: reader.read(_BLOCK), b""):
                digest.update(block)
                size += len(block)
                yield block
        if size != member.file_size or digest.hexdigest() != member.sha256:
            raise DatabaseCorruptError(f"update checkpoint document {path} hash mismatch")


def _copy_verified_documents(
    checkpoint_dir: Path, staging: Path, checkpoint: RawUpdateCheckpoint, verifying: _Verification
) -> dict[str, DocumentMember]:
    """Verify captured document bytes as they are copied under the operation lock."""
    with verifying():
        redacted = _read_redactions(checkpoint_dir, checkpoint)
    source_root = checkpoint_dir / DOCUMENTS_DIRECTORY_NAME
    destination_root = staging / DOCUMENTS_DIRECTORY_NAME
    documents = {}
    for path, member in checkpoint.documents.items():
        if path in redacted:
            continue
        destination = destination_root.joinpath(*path.split("/"))
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        permissions = checkpoint.document_modes[path]
        blocks = _verified_document_blocks(source_root, path, member, permissions, verifying)
        with destination.open("xb") as writer, closing(blocks):
            for block in blocks:
                writer.write(block)
        destination.chmod(permissions)
        documents[path] = member
    sync_documents(staging, documents)
    return documents


def _compact_members(
    checkpoint_dir: Path,
    staging: Path,
    checkpoint: RawUpdateCheckpoint,
    specs: Mapping[str, DatabaseSpec],
    verifying: _Verification,
) -> dict[str, SnapshotMember]:
    members = {}
    for name, raw in sorted(checkpoint.members.items()):
        source = checkpoint_dir / raw.file
        with verifying():
            initial = stat_or_none(source, follow_symlinks=False)
            if initial is None:
                raise DatabaseCorruptError(f"update checkpoint database {name} is missing")
            if (
                is_link_status(initial)
                or not stat.S_ISREG(initial.st_mode)
                or initial.st_size != raw.file_size
                or stat.S_IMODE(initial.st_mode) != raw.mode
                or sha256_file(source) != raw.sha256
            ):
                raise DatabaseCorruptError(
                    f"update checkpoint database {name} hash or metadata mismatch"
                )
            spec = specs.get(name)
            evidence = verify_database_file(
                source, name=name, spec=spec, expected_database_id=raw.database_id, immutable=True
            )
            if evidence.format_generation != raw.format_generation:
                raise DatabaseCorruptError(f"update checkpoint database {name} generation mismatch")
        destination = staging / raw.file
        with closing(
            sqlite3.connect(
                readonly_sqlite_uri(source) + "&immutable=1", uri=True, isolation_level=None
            )
        ) as connection:
            copy_database(connection, destination)
        with verifying():
            compacted = verify_database_file(
                destination, name=name, spec=spec, expected_database_id=raw.database_id
            )
            final = stat_or_none(source, follow_symlinks=False)
            if compacted != evidence or final is None or _identity(final) != _identity(initial):
                raise DatabaseCorruptError(f"compact update snapshot database {name} changed")
        destination.chmod(raw.mode)
        fsync_file(destination)
        members[name] = SnapshotMember(
            name=name,
            file=raw.file,
            database_id=compacted.database_id,
            application_id=compacted.application_id,
            format_generation=compacted.format_generation,
            file_size=destination.stat().st_size,
            sha256=sha256_file(destination),
            migrations=compacted.migrations,
            facts=compacted.facts,
        )
    return members


def _identity(status: os.stat_result) -> tuple[int, ...]:
    return (
        status.st_dev,
        status.st_ino,
        status.st_mode,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    )


def _verify_published_checkpoint_members(
    data_dir: Path,
    destination: Path,
    checkpoint: RawUpdateCheckpoint,
    identity: str,
    specs: Mapping[str, DatabaseSpec],
) -> SnapshotManifest:
    from core.database.update_rollback import update_snapshot_reason

    manifest = read_manifest(data_dir, destination, include_unknown_documents=True)
    if (
        manifest is None
        or manifest.update_checkpoint_sha256 != identity
        or not manifest.update_checkpoint
        or manifest.reason != update_snapshot_reason(checkpoint.operation_id)
        or manifest.created_at != checkpoint.created_at
        or manifest.capture_sequence != checkpoint.capture_sequence
        or manifest.members.keys() != checkpoint.members.keys()
    ):
        raise DatabaseCorruptError("the published update snapshot does not match the capture")
    for name, member in manifest.members.items():
        raw = checkpoint.members[name]
        if (member.database_id, member.format_generation) != (
            raw.database_id,
            raw.format_generation,
        ):
            raise DatabaseCorruptError(
                f"published update snapshot database {name} has changed identity"
            )
        verify_member(destination, member, spec=specs.get(name))
    return manifest


def _settle_published_checkpoint_documents(
    destination: Path,
    checkpoint_dir: Path,
    checkpoint: RawUpdateCheckpoint,
    manifest: SnapshotManifest,
    verifying: _Verification,
) -> SnapshotManifest:
    """Recheck the captured document set and finish any redaction under the operation lock."""
    with verifying():
        redacted = _read_redactions(checkpoint_dir, checkpoint)
        remaining = {
            path: member for path, member in checkpoint.documents.items() if path not in redacted
        }
        if not remaining.keys() <= manifest.documents.keys() or any(
            checkpoint.documents.get(path) != member for path, member in manifest.documents.items()
        ):
            raise DatabaseCorruptError(
                "the published update snapshot documents do not match the capture"
            )
        verified = verify_documents(destination, remaining, include_unknown=True)
        if any(
            mode != checkpoint.document_modes[path] for path, (_digest, mode) in verified.items()
        ):
            raise DatabaseCorruptError("the published update snapshot document permissions changed")
    # Retirement may have stopped after durably recording its intent. Finish
    # removing those bytes before discarding the only copy of that record.
    _remove_documents(destination, redacted)
    return replace(
        manifest,
        documents={
            path: member
            for path, member in remaining.items()
            if json_documents.is_snapshot_document_path(path)
        },
    )


def finalize_update_snapshot(
    data_dir: Path,
    snapshot_id: str,
    *,
    specs: Iterable[DatabaseSpec] = (),
    expected_raw_hashes: Mapping[str, str] | None = None,
) -> SnapshotManifest:
    """Publish a verified snapshot for the same ID using only the captured bytes.

    The operation lock admits and publishes the checkpoint. SQLite compaction
    runs under its private lease, independently of live database operations.
    Rollback can additionally require the original in-memory raw hash map.
    """
    from core.database.snapshots import _make_room, _prune_snapshots, read_verified_manifest
    from core.database.update_rollback import update_snapshot_reason

    data_dir = Path(data_dir).resolve()
    checkpoint_dir = raw_update_checkpoint_path(data_dir, snapshot_id)
    root = snapshot_root(data_dir)
    destination = root / snapshot_id
    retired_raw = checkpoint_dir.with_name(f".{snapshot_id}.finalized")
    known_specs = {spec.name: spec for spec in specs}
    expected = None if expected_raw_hashes is None else _raw_hash_identity(expected_raw_hashes)

    @contextmanager
    def verifying() -> Iterator[None]:
        """Only a failed check of captured or published data belongs in checkpoint health."""
        try:
            yield
        except (DatabaseError, OSError, sqlite3.Error) as exc:
            record_checkpoint_verification_failure(data_dir, snapshot_id, exc)
            raise

    with finalization_lock(data_dir):
        try:
            _remove_interrupted_finalization_locked(data_dir)
            with operation_lock(data_dir):
                require_no_maintenance(data_dir)
                with verifying():
                    checkpoint = read_raw_update_checkpoint(data_dir, snapshot_id)
                published = exists_strict(destination, follow_symlinks=False)
                if checkpoint is not None and snapshot_id not in retained_snapshot_ids(data_dir):
                    raise DatabaseUnavailableError("the update checkpoint has no retention claim")
            if checkpoint is None:
                if not published:
                    raise DatabaseUnavailableError("the pre-update checkpoint is unavailable")
                manifest = read_verified_manifest(data_dir, destination, specs=known_specs)
                if manifest is None or (
                    expected_raw_hashes is not None
                    and (
                        manifest.update_checkpoint_sha256 != expected
                        or manifest.members.keys() != expected_raw_hashes.keys()
                    )
                ):
                    raise DatabaseCorruptError("the published update snapshot does not match")
                return manifest
            identity = _raw_hash_identity(
                {name: member.sha256 for name, member in checkpoint.members.items()}
            )
            with verifying():
                if expected is not None and expected != identity:
                    raise DatabaseCorruptError("the captured update checkpoint databases changed")
            if published:
                with verifying():
                    manifest = _verify_published_checkpoint_members(
                        data_dir, destination, checkpoint, identity, known_specs
                    )
                with operation_lock(data_dir):
                    require_no_maintenance(data_dir)
                    with verifying():
                        if (
                            read_manifest(data_dir, destination, include_unknown_documents=True)
                            != manifest
                        ):
                            raise DatabaseCorruptError(
                                "the published update snapshot changed during verification"
                            )
                    manifest = _settle_published_checkpoint_documents(
                        destination, checkpoint_dir, checkpoint, manifest, verifying
                    )
                    _finish_publication(data_dir, destination, checkpoint_dir, retired_raw)
                _remove_retired_raw(retired_raw)
                return manifest
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            staging = root / f".{snapshot_id}.finalizing"
            if exists_strict(staging, follow_symlinks=False):
                remove_tree(staging, within=root)
            needed = sum(member.file_size for member in checkpoint.members.values()) + sum(
                member.file_size for member in checkpoint.documents.values()
            )
            with operation_lock(data_dir):
                require_no_maintenance(data_dir)
                if snapshot_id not in retained_snapshot_ids(data_dir):
                    raise DatabaseUnavailableError("the update checkpoint was released")
                if not _make_room(data_dir, needed, specs=known_specs):
                    raise DatabaseUnavailableError("insufficient compact update snapshot reserve")
            staging.mkdir(mode=0o700)
            try:
                members = _compact_members(
                    checkpoint_dir, staging, checkpoint, known_specs, verifying
                )
                with operation_lock(data_dir):
                    require_no_maintenance(data_dir)
                    if snapshot_id not in retained_snapshot_ids(data_dir):
                        raise DatabaseUnavailableError("the update checkpoint was released")
                    if exists_strict(destination, follow_symlinks=False):
                        raise DatabaseUnavailableError(
                            "the update snapshot destination was occupied"
                        )
                    documents = _copy_verified_documents(
                        checkpoint_dir, staging, checkpoint, verifying
                    )
                    manifest = SnapshotManifest(
                        snapshot_id=snapshot_id,
                        reason=update_snapshot_reason(checkpoint.operation_id),
                        created_at=checkpoint.created_at,
                        capture_sequence=checkpoint.capture_sequence,
                        vbot_version=detect_vbot_version(),
                        sqlite_version=sqlite3.sqlite_version,
                        sqlite_source_id=sqlite_source_id() or "unknown",
                        members=members,
                        documents=documents,
                        update_checkpoint_sha256=identity,
                        update_checkpoint=True,
                    )
                    _write_manifest(staging / SNAPSHOT_MANIFEST_NAME, manifest)
                    fsync_dir(staging)
                    replace_path(staging, destination, write_through=True)
                    _finish_publication(data_dir, destination, checkpoint_dir, retired_raw)
                    _prune_snapshots(data_dir, protected_snapshot=destination)
            finally:
                if exists_strict(staging, follow_symlinks=False):
                    with suppress(OSError):
                        remove_tree(staging, within=root)
            _remove_retired_raw(retired_raw)
            _LOGGER.info("Finalized pre-update data snapshot (snapshot=%s)", snapshot_id)
            return manifest
        except (OSError, sqlite3.Error) as exc:
            raise DatabaseUnavailableError(
                "the pre-update checkpoint could not be finalized"
            ) from exc


def _finish_publication(
    data_dir: Path, destination: Path, checkpoint_dir: Path, retired_raw: Path
) -> None:
    from core.database.snapshots import _record_snapshot_health

    require_no_maintenance(data_dir)
    if destination.name not in retained_snapshot_ids(data_dir):
        raise DatabaseUnavailableError("the update checkpoint was released")
    fsync_dir(destination.parent)
    fsync_dir(data_dir)
    if exists_strict(retired_raw, follow_symlinks=False):
        raise DatabaseCorruptError("the retired update checkpoint name is occupied")
    replace_path(checkpoint_dir, retired_raw, write_through=True)
    fsync_dir(checkpoint_dir.parent)
    _record_snapshot_health(data_dir, "healthy", snapshot_id=destination.name)


def _remove_retired_raw(retired_raw: Path) -> None:
    try:
        if exists_strict(retired_raw, follow_symlinks=False):
            remove_tree(retired_raw, within=retired_raw.parent)
            fsync_dir(retired_raw.parent)
    except OSError:
        _LOGGER.warning("Deferred removal of finalized update checkpoint files", exc_info=True)


def remove_interrupted_finalization(data_dir: Path) -> None:
    """Reclaim private work from a lost worker when no finalizer is running."""
    if not exists_strict(raw_update_work_root(data_dir), follow_symlinks=False):
        return
    try:
        with finalization_lock(data_dir, wait=False):
            _remove_interrupted_finalization_locked(data_dir)
    except DatabaseUnavailableError:
        # A running worker owns its workspace; neither startup nor GC waits.
        return


def _remove_interrupted_finalization_locked(data_dir: Path) -> None:
    raw_root = raw_update_work_root(data_dir)
    for path in _real_children(raw_root):
        if _FINALIZED.fullmatch(path.name):
            _remove_retired_raw(path)
    root = snapshot_root(data_dir)
    for path in _real_children(root):
        if _FINALIZING.fullmatch(path.name):
            try:
                remove_tree(path, within=root)
                fsync_dir(root)
            except OSError:
                _LOGGER.warning("Deferred removal of interrupted update compaction", exc_info=True)


def _workspace_children(root: Path) -> list[Path]:
    status = stat_or_none(root, follow_symlinks=False)
    if status is None:
        return []
    if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        raise DatabaseUnavailableError("the update checkpoint workspace is unsafe")
    return list(root.iterdir())


def _is_real_directory(path: Path) -> bool:
    status = stat_or_none(path, follow_symlinks=False)
    return status is not None and not is_link_status(status) and stat.S_ISDIR(status.st_mode)


def _real_children(
    root: Path, *, name_matches: Callable[[str], object] | None = None
) -> Iterator[Path]:
    for path in _workspace_children(root):
        if (name_matches is None or name_matches(path.name)) and _is_real_directory(path):
            yield path


@dataclass(frozen=True)
class _CheckpointDocumentPurge:
    removed: int
    # None means the raw or snapshot inventory could not be safely enumerated.
    blocked_snapshot_ids: set[str] | None
    failures: list[DatabaseUnavailableError | OSError]


def remove_retired_checkpoint_document_copies_locked(
    data_dir: Path, patterns: tuple[str, ...]
) -> _CheckpointDocumentPurge:
    """Purge retired documents from raw checkpoints and operation-locked staging."""
    removed = 0
    failures: list[DatabaseUnavailableError | OSError] = []
    blocked: set[str] | None = set()
    try:
        raw_children = _workspace_children(raw_update_work_root(data_dir))
    except (DatabaseUnavailableError, OSError) as exc:
        failures.append(exc)
        raw_children = []
        blocked = None
    for child in raw_children:
        is_checkpoint = _SNAPSHOT_ID_PATTERN.fullmatch(child.name) is not None
        if not is_checkpoint and not is_snapshot_staging(child.name):
            continue
        damaged = False
        try:
            if not _is_real_directory(child):
                continue
            paths = _retired_documents(child, patterns)
            if not paths:
                continue
            if is_checkpoint:
                damaged = _record_checkpoint_redactions(data_dir, child, paths)
        except (DatabaseUnavailableError, OSError) as exc:
            failures.append(exc)
            if is_checkpoint and blocked is not None:
                blocked.add(child.name)
            continue
        try:
            removed += _remove_documents(child, paths)
        except OSError as exc:
            failures.append(exc)
            continue
        if damaged:
            _LOGGER.warning(
                "Purged retired documents despite damaged update checkpoint metadata (snapshot=%s)",
                child.name,
            )

    try:
        snapshot_children = _workspace_children(snapshot_root(data_dir))
    except (DatabaseUnavailableError, OSError) as exc:
        failures.append(exc)
        snapshot_children = []
        blocked = None
    for child in snapshot_children:
        try:
            if is_snapshot_staging(child.name) and _is_real_directory(child):
                removed += _remove_documents(child, _retired_documents(child, patterns))
        except OSError as exc:
            failures.append(exc)
    return _CheckpointDocumentPurge(removed, blocked, failures)


def _record_checkpoint_redactions(data_dir: Path, directory: Path, paths: set[str]) -> bool:
    """Persist deletions against the capture, or return True if the evidence is corrupt."""
    try:
        checkpoint = read_raw_update_checkpoint(data_dir, directory.name)
        if checkpoint is None:
            return False
        redacted = _read_redactions(directory, checkpoint)
    except DatabaseCorruptError:
        # A finalizer already refuses this evidence. Leave it untouched.
        return True
    updated = redacted | (paths & checkpoint.documents.keys())
    if updated != redacted:
        atomic_write_text(
            directory / _REDACTIONS,
            json.dumps(
                {
                    "format_version": 1,
                    "snapshot_id": checkpoint.snapshot_id,
                    "documents": documents_payload(
                        {path: checkpoint.documents[path] for path in updated}
                    ),
                }
            )
            + "\n",
            mode=0o600,
            write_through=True,
        )
    return False


def remove_retired_finalization_document_copies(data_dir: Path, patterns: tuple[str, ...]) -> int:
    """Purge private finalizer work under its lease, or report a pending purge."""
    raw_root = raw_update_work_root(data_dir)
    root = snapshot_root(data_dir)

    def workspaces() -> Iterator[Path]:
        yield from _real_children(raw_root, name_matches=_FINALIZED.fullmatch)
        yield from _real_children(root, name_matches=_FINALIZING.fullmatch)

    if not exists_strict(raw_root, follow_symlinks=False) and not any(workspaces()):
        return 0
    with ExitStack() as lease:
        try:
            lease.enter_context(finalization_lock(data_dir, wait=False))
        except _FinalizationLockBusyError:
            # Raw redactions are committed already. The worker may still be
            # discarding old copies from its staging or retired checkpoint.
            if any(_retired_documents(child, patterns) for child in workspaces()):
                raise
            return 0
        return sum(
            _remove_documents(child, _retired_documents(child, patterns)) for child in workspaces()
        )


def _retired_documents(root: Path, patterns: tuple[str, ...]) -> set[str]:
    documents = root / DOCUMENTS_DIRECTORY_NAME
    status = stat_or_none(documents, follow_symlinks=False)
    if status is None or is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        return set()
    return {
        path
        for path in json_documents.matching_data_paths(documents, patterns)
        if not json_documents.is_snapshot_document_path(path)
    }


def _remove_documents(root: Path, paths: Iterable[str]) -> int:
    removed = 0
    documents = root / DOCUMENTS_DIRECTORY_NAME
    for path in paths:
        copy = _contained_file(documents, path.split("/"))
        if copy is not None:
            remove_tree(copy, within=documents)
            fsync_dir(copy.parent)
            removed += 1
    return removed
