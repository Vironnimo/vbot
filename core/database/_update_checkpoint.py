"""Private byte copies taken while an update's source data is offline."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from core.database._documents import (
    DocumentMember,
    _contained_file,
    capture_documents,
    documents_payload,
    parse_documents,
    sync_documents,
)
from core.database._files import fsync_dir, sha256_file
from core.database._snapshot_manifest import (
    _HEX64_PATTERN,
    _SNAPSHOT_ID_PATTERN,
    _is_count,
    member_file_name,
    parse_capture_sequence,
    read_capture_counter,
    snapshot_root,
)
from core.database._snapshot_retention import retain_snapshot_for_publication_locked
from core.database._snapshot_source import SNAPSHOT_DATABASE_SUFFIXES, read_offline_source
from core.database._staging import remove_staging_locked, snapshot_staging_path
from core.database.errors import DatabaseCorruptError, DatabaseUnavailableError
from core.database.marker import DataStoreMarker, marker_path, read_marker, valid_database_id
from core.database.snapshots import _latest_capture_locked, _make_room, _new_snapshot_id
from core.database.spec import canonical_relative_path
from core.utils.atomic import replace_path
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.ids import is_safe_id
from core.utils.timestamps import is_canonical_timestamp, utc_now_timestamp
from core.utils.tree_move import remove_tree

RAW_CHECKPOINT_MANIFEST_NAME = "checkpoint.json"
_RAW_CHECKPOINT_VERSION = 1
_COPY_CHUNK_BYTES = 1024 * 1024
_SQLITE_HEADER = b"SQLite format 3\0"


@dataclass(frozen=True)
class RawCheckpointMember:
    name: str
    file: str
    file_size: int
    sha256: str
    database_id: str
    format_generation: int
    mode: int


@dataclass(frozen=True)
class RawUpdateCheckpoint:
    snapshot_id: str
    operation_id: str
    created_at: str
    members: Mapping[str, RawCheckpointMember]
    documents: Mapping[str, DocumentMember]
    document_modes: Mapping[str, int]
    retention_owner: str | None
    marker_hash: str
    files: Mapping[str, tuple[int, int] | None]
    capture_sequence: int | None = None


def raw_update_work_root(data_dir: Path) -> Path:
    return Path(data_dir) / "update-checkpoints"


def raw_update_checkpoint_path(data_dir: Path, snapshot_id: str) -> Path:
    if _SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id) is None:
        raise ValueError("invalid update checkpoint id")
    return raw_update_work_root(data_dir) / snapshot_id


def _directory_present(path: Path) -> bool:
    status = stat_or_none(path, follow_symlinks=False)
    if status is None:
        return False
    if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        raise DatabaseCorruptError("an update checkpoint directory is unsafe")
    return True


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _HEX64_PATTERN.fullmatch(value) is not None


def _is_mode(value: object) -> bool:
    return _is_count(value) and isinstance(value, int) and value <= 0o7777


def _source_paths(members: Mapping[str, object]) -> list[str]:
    return [
        canonical_relative_path(name).as_posix() + suffix
        for name in sorted(members)
        for suffix in SNAPSHOT_DATABASE_SUFFIXES
    ]


def _parse_checkpoint(value: object, snapshot_id: str) -> RawUpdateCheckpoint:
    if (
        not isinstance(value, dict)
        or type(value.get("format_version")) is not int
        or value["format_version"] != _RAW_CHECKPOINT_VERSION
        or value.get("snapshot_id") != snapshot_id
        or not is_safe_id(value.get("operation_id"))
        or not is_canonical_timestamp(value.get("created_at"))
        or not _is_digest(value.get("marker_hash"))
    ):
        raise DatabaseCorruptError("invalid update checkpoint metadata")
    owner = value.get("retention_owner")
    if owner is not None and not is_safe_id(owner):
        raise DatabaseCorruptError("invalid update checkpoint retention owner")
    listed = value.get("members")
    if not isinstance(listed, dict) or not listed:
        raise DatabaseCorruptError("update checkpoint has no database members")
    members: dict[str, RawCheckpointMember] = {}
    for name, entry in listed.items():
        file = member_file_name(name)
        if (
            not isinstance(entry, dict)
            or entry.get("file") != file
            or not _is_count(entry.get("file_size"))
            or not _is_digest(entry.get("sha256"))
            or not valid_database_id(entry.get("database_id"))
            or not _is_count(entry.get("format_generation"))
            or not _is_mode(entry.get("mode"))
        ):
            raise DatabaseCorruptError("invalid update checkpoint database entry")
        members[name] = RawCheckpointMember(
            name,
            file,
            entry["file_size"],
            entry["sha256"],
            entry["database_id"],
            entry["format_generation"],
            entry["mode"],
        )
    documents = parse_documents(value.get("documents"), include_unknown=True)
    modes = value.get("document_modes")
    if (
        not isinstance(modes, dict)
        or modes.keys() != documents.keys()
        or not all(_is_mode(mode) for mode in modes.values())
    ):
        raise DatabaseCorruptError("invalid update checkpoint document permissions")
    stamp = value.get("files")
    if not isinstance(stamp, dict) or stamp.keys() != set(_source_paths(members)):
        raise DatabaseCorruptError("invalid update checkpoint file stamp")
    files: dict[str, tuple[int, int] | None] = {}
    for name, member in members.items():
        relative = canonical_relative_path(name).as_posix()
        status = stamp[relative]
        if (
            not isinstance(status, list)
            or len(status) != 2
            or type(status[0]) is not int
            or status[0] != member.file_size
            or type(status[1]) is not int
            or any(
                stamp[relative + suffix] is not None for suffix in SNAPSHOT_DATABASE_SUFFIXES[1:]
            )
        ):
            raise DatabaseCorruptError("invalid update checkpoint database stamp")
        files[relative] = (status[0], status[1])
        files.update({relative + suffix: None for suffix in SNAPSHOT_DATABASE_SUFFIXES[1:]})
    return RawUpdateCheckpoint(
        snapshot_id,
        value["operation_id"],
        value["created_at"],
        members,
        documents,
        modes,
        owner,
        value["marker_hash"],
        files,
        capture_sequence=parse_capture_sequence(value),
    )


def read_raw_update_checkpoint(data_dir: Path, snapshot_id: str) -> RawUpdateCheckpoint | None:
    """Read one private record, reporting missing separately from malformed or unavailable."""
    directory = raw_update_checkpoint_path(data_dir, snapshot_id)
    try:
        if not _directory_present(directory.parent) or not _directory_present(directory):
            return None
        path = directory / RAW_CHECKPOINT_MANIFEST_NAME
        try:
            status = path.lstat()
            if is_link_status(status) or not stat.S_ISREG(status.st_mode):
                raise DatabaseCorruptError(
                    "the published update checkpoint has no safe metadata file"
                )
            contents = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            # A finalizer can retire the entire directory while status polls it.
            if not _directory_present(directory):
                return None
            raise DatabaseCorruptError(
                "the published update checkpoint has no safe metadata file"
            ) from exc
        return _parse_checkpoint(json.loads(contents), snapshot_id)
    except (ValueError, RecursionError) as exc:
        raise DatabaseCorruptError("invalid update checkpoint metadata") from exc
    except OSError as exc:
        raise DatabaseUnavailableError("the update checkpoint cannot be read") from exc


def raw_update_checkpoint_ids(data_dir: Path) -> set[str]:
    """List published checkpoint directories without opening their files."""
    root = raw_update_work_root(data_dir)
    try:
        if not _directory_present(root):
            return set()
        return {
            child.name
            for child in root.iterdir()
            if _SNAPSHOT_ID_PATTERN.fullmatch(child.name) is not None and _directory_present(child)
        }
    except OSError as exc:
        raise DatabaseUnavailableError("the update checkpoint inventory cannot be read") from exc


def list_raw_update_checkpoints(
    data_dir: Path, *, skip_damaged: bool = False
) -> list[RawUpdateCheckpoint]:
    """Read the published raw records under the caller's data-store operation lock."""
    pending = []
    for snapshot_id in sorted(raw_update_checkpoint_ids(data_dir)):
        try:
            checkpoint = read_raw_update_checkpoint(data_dir, snapshot_id)
        except DatabaseCorruptError:
            if not skip_damaged:
                raise
            continue
        if checkpoint is not None:
            pending.append(checkpoint)
    return pending


def _write_raw_checkpoint_metadata(directory: Path, checkpoint: RawUpdateCheckpoint) -> None:
    payload = {
        "format_version": _RAW_CHECKPOINT_VERSION,
        "snapshot_id": checkpoint.snapshot_id,
        "operation_id": checkpoint.operation_id,
        "created_at": checkpoint.created_at,
        "capture_sequence": checkpoint.capture_sequence,
        "marker_hash": checkpoint.marker_hash,
        "files": checkpoint.files,
        "members": {
            name: {
                "file": member.file,
                "file_size": member.file_size,
                "sha256": member.sha256,
                "database_id": member.database_id,
                "format_generation": member.format_generation,
                "mode": member.mode,
            }
            for name, member in checkpoint.members.items()
        },
        "documents": documents_payload(checkpoint.documents),
        "document_modes": checkpoint.document_modes,
        "retention_owner": checkpoint.retention_owner,
    }
    with (directory / RAW_CHECKPOINT_MANIFEST_NAME).open(
        "x", encoding="utf-8", newline="\n"
    ) as file:
        json.dump(payload, file, sort_keys=True, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())


def _copy_database_bytes(source: Path, destination: Path) -> tuple[int, str, int]:
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as reader, destination.open("xb") as writer:
        mode = stat.S_IMODE(os.fstat(reader.fileno()).st_mode)
        chunk = reader.read(_COPY_CHUNK_BYTES)
        if not chunk.startswith(_SQLITE_HEADER):
            raise DatabaseCorruptError(f"the {source.name} database has an invalid SQLite header")
        while chunk:
            writer.write(chunk)
            digest.update(chunk)
            size += len(chunk)
            chunk = reader.read(_COPY_CHUNK_BYTES)
        writer.flush()
        destination.chmod(mode)
        os.fsync(writer.fileno())
    return size, digest.hexdigest(), mode


def _ensure_work_root(data_dir: Path, root: Path) -> None:
    if _directory_present(root):
        return
    staged_root = data_dir / ".update-checkpoints.initializing"
    if _directory_present(staged_root):
        remove_tree(staged_root, within=data_dir)
    staged_root.mkdir(mode=0o700)
    fsync_dir(staged_root)
    replace_path(staged_root, root, write_through=True)
    fsync_dir(data_dir)


def _raw_and_final_fit(data_dir: Path, root: Path, needed: int) -> bool:
    final = snapshot_root(data_dir)
    if not _directory_present(final):
        final = data_dir
    if root.stat().st_dev == final.stat().st_dev:
        return _make_room(data_dir, needed * 2, reclaim=False, space_at=root)
    return _make_room(data_dir, needed, reclaim=False, space_at=root) and _make_room(
        data_dir, needed, reclaim=False, space_at=final
    )


def capture_raw_update_checkpoint(
    data_dir: Path, marker: DataStoreMarker, *, operation_id: str, retain_as: str | None
) -> RawUpdateCheckpoint | None:
    """Publish the raw checkpoint under the operation lock when safe and able to fit."""
    source = read_offline_source(data_dir)
    if read_marker(data_dir) != marker:
        raise DatabaseUnavailableError("the data-store marker changed during capture")
    files: dict[str, tuple[int, int] | None] = {}
    for relative in _source_paths(marker.databases):
        status = source.state[relative]
        if relative.endswith(SNAPSHOT_DATABASE_SUFFIXES[1:]) and status is not None:
            # Raw main-file bytes cannot prove committed state with an unsettled
            # WAL or rollback journal. The synchronous path lets SQLite decide.
            return None
        files[relative] = None if status is None else (status.size, status.modified_ns)
    root = raw_update_work_root(data_dir)
    _ensure_work_root(data_dir, root)
    remove_staging_locked(data_dir, snapshot_roots=(root,))
    pending = list_raw_update_checkpoints(data_dir)
    if any(item.operation_id == operation_id for item in pending):
        raise DatabaseUnavailableError("this update already has a pending raw checkpoint")
    needed = sum(status.size for status in source.state.values() if status is not None)
    if not _raw_and_final_fit(data_dir, root, needed):
        return None
    counter = read_capture_counter(data_dir)
    capture_sequence = counter.reserve(_latest_capture_locked(data_dir, pending))
    marker_hash = sha256_file(marker_path(data_dir))
    snapshot_id = _new_snapshot_id()
    final = raw_update_checkpoint_path(data_dir, snapshot_id)
    partial = snapshot_staging_path(root, snapshot_id)
    partial.mkdir(mode=0o700)
    try:
        members: dict[str, RawCheckpointMember] = {}
        for name, entry in sorted(marker.databases.items()):
            relative_path = canonical_relative_path(name)
            source_path = _contained_file(data_dir, list(relative_path.parts))
            if source_path is None:
                raise DatabaseUnavailableError(f"the {name} database is missing or unsafe")
            file = member_file_name(name)
            size, digest, mode = _copy_database_bytes(source_path, partial / file)
            expected = source.state[relative_path.as_posix()]
            if expected is None or (size, mode) != (expected.size, expected.mode):
                raise DatabaseUnavailableError(f"the {name} database changed during capture")
            members[name] = RawCheckpointMember(
                name, file, size, digest, entry.database_id, entry.format_generation, mode
            )
        documents = capture_documents(data_dir, partial)
        modes = source.document_modes()
        if documents is None or documents.keys() != modes.keys():
            raise DatabaseUnavailableError("the JSON document set changed during capture")
        sync_documents(partial, documents)
        checkpoint = RawUpdateCheckpoint(
            snapshot_id,
            operation_id,
            utc_now_timestamp(),
            members,
            documents,
            modes,
            retain_as,
            marker_hash,
            files,
            capture_sequence=capture_sequence,
        )
        _write_raw_checkpoint_metadata(partial, checkpoint)
        fsync_dir(partial)
        source.require_unchanged(data_dir)
        owners = (operation_id,) if retain_as is None else (operation_id, retain_as)
        with retain_snapshot_for_publication_locked(data_dir, owners, snapshot_id):
            source.require_unchanged(data_dir)
            replace_path(partial, final, write_through=True)
        fsync_dir(root)
        fsync_dir(data_dir)
        return checkpoint
    finally:
        with suppress(OSError):
            remove_tree(partial, within=root)
