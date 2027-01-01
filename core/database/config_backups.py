"""Configuration backups: frequent, deduplicated copies of the configuration files.

A data snapshot copies every canonical database and is therefore taken rarely.
The configuration of a data directory is small and changes often, so it is
backed up on its own: the JSON document set of data snapshots
(``core.json_documents.SNAPSHOT_DOCUMENTS``) plus
:data:`CONFIGURATION_FILE_PATTERNS` (the identity files of Workspaces in their
default location and prompt overrides). Credentials are backed up only as
ciphertext, with the Secret Store document (``secrets.json``).

Layout under ``<data-dir>/config-backups/``:

- ``objects/<aa>/<sha256>``: each distinct file content once, so a backup of
  unchanged files costs only its manifest;
- ``backups/<backup-id>.json``: one manifest per backup naming every file with
  its hash, size and permission bits, and marking JSON documents that did not
  parse as ``damaged``;
- ``capture-order.json``: the last ordering time reserved before publication;
- ``reservations/<token>.json``: a backup a restore is about to restore, kept
  from retention until the restore released it or the reservation expired.

A backup is taken only when the files differ from the newest backup, inside the
data snapshot freeze, so the documents of one backup agree like those of a data
snapshot. Retention keeps the newest :data:`CONFIG_BACKUP_KEEP_LATEST` backups
and the newest backup of every hour, day and ISO week within the tier horizons,
so a run of bad states never pushes the good ones out; it also keeps every
backup an unexpired reservation names. Restoring a backup, and reserving it for
that, is ``core.database._config_restore``.

Manifests are written once, with one exception: :func:`purge_config_backup_files`
rewrites them without files a vBot no longer keeps, such as the plaintext
credential files the Secret Store replaced, and deletes the contents no backup
references any more.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

# A module import: ``core.json_documents`` imports the kernel's snapshot freeze in turn.
import core.json_documents as json_documents
from core.database._files import (
    directories_present,
    directory_sync_order,
    file_digest_and_mode,
    fsync_dir,
)
from core.database.errors import (
    DatabaseCorruptError,
    DatabaseUnavailableError,
    OperationLockBusyError,
)
from core.database.marker import (
    acquire_operation_lock,
    require_no_maintenance,
)
from core.database.snapshot_barrier import capture_members
from core.utils.atomic import atomic_write_text
from core.utils.file_status import is_link_status
from core.utils.log_conditions import LoggedConditions
from core.utils.timestamps import (
    format_canonical_timestamp,
    is_canonical_timestamp,
    parse_canonical_timestamp,
)
from core.utils.version import detect_vbot_version

if TYPE_CHECKING:
    from core.database.snapshot_barrier import SnapshotBarrier

_LOGGER = logging.getLogger("vbot.database")

CONFIG_BACKUP_ROOT_NAME = "config-backups"
CONFIG_BACKUP_MANIFEST_VERSION = 1
#: Configuration files beside the JSON document set, relative to the data directory.
CONFIGURATION_FILE_PATTERNS: tuple[str, ...] = (
    "agents/*/workspace/SOUL.md",
    "agents/*/workspace/USER.md",
    "agents/*/workspace/MEMORY.md",
    "projects/*/MEMORY.md",
    "prompts/*.md",
    "prompts/blocks/*/*.md",
    "agents/*/prompts/*.md",
    "agents/*/prompts/blocks/*/*.md",
)
CONFIG_BACKUP_KEEP_LATEST = 10
CONFIG_BACKUP_KEEP_HOURLY = timedelta(hours=48)
CONFIG_BACKUP_KEEP_DAILY = timedelta(days=30)
CONFIG_BACKUP_KEEP_WEEKLY = timedelta(weeks=52)
#: How long a backup waits for another data-store operation, such as a data snapshot.
CONFIG_BACKUP_LOCK_SECONDS = 5.0
#: How long a restore reservation keeps its backup when its holder never releases it.
CONFIG_BACKUP_RESERVATION_TIME = timedelta(hours=1)

_BACKUPS_DIRECTORY = "backups"
_OBJECTS_DIRECTORY = "objects"
_RESERVATIONS_DIRECTORY = "reservations"
_CAPTURE_ORDER = "capture-order.json"
_BACKUP_ID_PATTERN = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
_HEX64_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_RESERVATION_NAME_PATTERN = re.compile(r"^[0-9a-f]{32}\.json$")
_MANIFEST_KEYS = frozenset(
    {"manifest_version", "backup_id", "created_at", "reason", "vbot_version", "files"}
)
_FILE_KEYS = frozenset({"sha256", "file_size", "mode"})
_UNREADABLE_MANIFESTS = LoggedConditions()
_UNREADABLE_RESERVATIONS = LoggedConditions()


@dataclass(frozen=True)
class ConfigFile:
    """One configuration file inside a configuration backup."""

    path: str
    sha256: str
    file_size: int
    mode: int
    #: A JSON document that did not parse as a JSON object; never restored.
    damaged: bool = False

    def matches(self, current: tuple[str, int] | None) -> bool:
        if current is None or current[0] != self.sha256:
            return False
        if os.name == "nt":
            # Windows file modes represent only the read-only attribute.
            return (current[1] & stat.S_IWRITE) == (self.mode & stat.S_IWRITE)
        mode = 0o600 if self.path == json_documents.SNAPSHOT_DOCUMENTS["secrets"] else self.mode
        return current[1] == mode


@dataclass(frozen=True)
class ConfigBackup:
    """One configuration backup, read from its manifest.

    ``files`` holds only the files this vBot backs up; ``other_objects`` are the
    contents of further files a newer vBot recorded in the manifest, which this
    vBot neither shows nor restores but must keep.
    """

    backup_id: str
    created_at: str
    reason: str
    vbot_version: str
    files: Mapping[str, ConfigFile]
    other_objects: frozenset[str] = frozenset()
    #: A sort key only when the clock did not advance since the previous capture.
    ordered_at: str | None = None

    def objects(self) -> frozenset[str]:
        """Every stored content the manifest references."""
        return frozenset(item.sha256 for item in self.files.values()) | self.other_objects

    def created_instant(self) -> datetime:
        return parse_canonical_timestamp(self.created_at)

    def _order_time(self) -> str:
        return self.ordered_at or self.created_at

    def damaged(self) -> tuple[str, ...]:
        return tuple(sorted(path for path, item in self.files.items() if item.damaged))

    def summary(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "created_at": self.created_at,
            "reason": self.reason,
            "vbot_version": self.vbot_version,
            "files": len(self.files),
            "damaged": list(self.damaged()),
        }


@dataclass(frozen=True)
class ConfigBackupPurge:
    """What :func:`purge_config_backup_files` removed.

    ``complete`` is false when a manifest could not be read or a link hides
    objects. An unreadable manifest can own any object, so all objects stay.
    """

    removed_entries: int = 0
    rewritten_backups: int = 0
    complete: bool = True


@dataclass(frozen=True)
class ConfigBackupReservation:
    """Keeps one backup from retention until :meth:`release` or ``expires_at``.

    Usable as a context manager that releases it. A holder that dies leaves the
    reservation behind; it expires after :data:`CONFIG_BACKUP_RESERVATION_TIME`.
    """

    backup_id: str
    expires_at: str
    path: Path

    def release(self) -> None:
        """End the reservation; one that cannot be removed expires instead."""
        try:
            if directories_present(self.path.parent.parent, self.path.parent):
                self.path.unlink(missing_ok=True)
        except OSError as exc:
            _LOGGER.warning(
                "Configuration backup reservation cannot be removed; it expires at %s: %s",
                self.expires_at,
                exc,
            )

    def __enter__(self) -> ConfigBackupReservation:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def config_backup_root(data_dir: Path) -> Path:
    return Path(data_dir) / CONFIG_BACKUP_ROOT_NAME


def _patterns() -> tuple[str, ...]:
    return (*json_documents.SNAPSHOT_DOCUMENTS.values(), *CONFIGURATION_FILE_PATTERNS)


def configuration_paths(data_dir: Path) -> tuple[str, ...]:
    """Every existing configuration file as a relative POSIX path; ``OSError`` when unlistable."""
    return json_documents.matching_data_paths(data_dir, _patterns())


def is_configuration_path(path: str) -> bool:
    return json_documents.path_matches_patterns(path, _patterns())


def _data_path(data_dir: Path, path: str) -> Path:
    return Path(data_dir).joinpath(*path.split("/"))


def _object_path(root: Path, digest: str) -> Path:
    objects = root / _OBJECTS_DIRECTORY
    bucket = objects / digest[:2]
    directories_present(root, objects, bucket)
    return bucket / digest


def _manifest_path(root: Path, backup_id: str) -> Path:
    return root / _BACKUPS_DIRECTORY / f"{backup_id}.json"


def _reservations_path(root: Path) -> Path:
    return root / _RESERVATIONS_DIRECTORY


# ---------------------------------------------------------------------------
# Manifests
# ---------------------------------------------------------------------------


def _manifest_payload(backup: ConfigBackup) -> dict[str, Any]:
    return {
        "manifest_version": CONFIG_BACKUP_MANIFEST_VERSION,
        "backup_id": backup.backup_id,
        "created_at": backup.created_at,
        **({"ordered_at": backup.ordered_at} if backup.ordered_at is not None else {}),
        "reason": backup.reason,
        "vbot_version": backup.vbot_version,
        "files": {
            path: {
                "sha256": item.sha256,
                "file_size": item.file_size,
                "mode": item.mode,
                "damaged": item.damaged,
            }
            for path, item in sorted(backup.files.items())
        },
    }


def _parse_manifest(
    raw: bytes, backup_id: str, *, accepts_path: Callable[[str], bool] = is_configuration_path
) -> tuple[ConfigBackup, dict[str, Any]]:
    """Parse one manifest; malformed is corrupt.

    Unknown fields are ignored, and so is a well-formed path that this vBot does
    not back up (a newer vBot added it): this vBot neither shows nor restores it,
    but keeps its content (``other_objects``).
    """
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise DatabaseCorruptError(f"configuration backup {backup_id} is not valid JSON") from exc
    if not isinstance(payload, dict) or not set(payload) >= _MANIFEST_KEYS:
        raise DatabaseCorruptError(f"configuration backup {backup_id} has an unexpected shape")
    manifest_version = payload["manifest_version"]
    if not _is_count(manifest_version) or manifest_version != CONFIG_BACKUP_MANIFEST_VERSION:
        raise DatabaseCorruptError(
            f"configuration backup {backup_id} has manifest version {payload['manifest_version']!r}"
        )
    if payload["backup_id"] != backup_id:
        raise DatabaseCorruptError(f"configuration backup {backup_id} names another backup")
    created_at, reason, version = payload["created_at"], payload["reason"], payload["vbot_version"]
    if not isinstance(created_at, str) or not is_canonical_timestamp(created_at):
        raise DatabaseCorruptError(f"configuration backup {backup_id} has an invalid created_at")
    ordered_at = payload.get("ordered_at")
    if "ordered_at" in payload and (
        not isinstance(ordered_at, str)
        or not is_canonical_timestamp(ordered_at)
        or ordered_at < created_at
    ):
        raise DatabaseCorruptError(f"configuration backup {backup_id} has an invalid ordered_at")
    if not isinstance(reason, str) or not isinstance(version, str):
        raise DatabaseCorruptError(f"configuration backup {backup_id} has an unexpected shape")
    entries = payload["files"]
    if not isinstance(entries, dict):
        raise DatabaseCorruptError(f"configuration backup {backup_id} has an invalid file list")
    files: dict[str, ConfigFile] = {}
    other_objects: set[str] = set()
    for path, entry in entries.items():
        if not isinstance(entry, dict) or not set(entry) >= _FILE_KEYS:
            raise DatabaseCorruptError(f"configuration backup {backup_id}: {path} is malformed")
        digest, size, mode = entry["sha256"], entry["file_size"], entry["mode"]
        damaged = entry.get("damaged", False)
        if (
            not isinstance(digest, str)
            or _HEX64_PATTERN.fullmatch(digest) is None
            or not _is_count(size)
            or not _is_count(mode)
            or mode > 0o7777
            or not isinstance(damaged, bool)
        ):
            raise DatabaseCorruptError(f"configuration backup {backup_id}: {path} is malformed")
        if accepts_path(path):
            files[path] = ConfigFile(path, digest, size, mode, damaged)
        else:
            other_objects.add(digest)
    backup = ConfigBackup(
        backup_id, created_at, reason, version, files, frozenset(other_objects), ordered_at
    )
    return backup, payload


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _read_backup_file(path: Path) -> bytes:
    # A dangling record still counts as unreadable. Silently omitting it
    # would let retention discard objects or backups it may protect.
    status = path.lstat()
    if is_link_status(status) or not stat.S_ISREG(status.st_mode):
        raise DatabaseCorruptError(f"configuration backup entry {path.name} is not a regular file")
    return path.read_bytes()


def scan_config_backups(data_dir: Path) -> tuple[list[ConfigBackup], list[str]]:
    """Every readable backup, newest first, and the ids of unreadable manifests."""
    directory = config_backup_root(data_dir) / _BACKUPS_DIRECTORY
    backups: list[ConfigBackup] = []
    unreadable: list[str] = []
    try:
        if not directories_present(directory.parent, directory):
            return [], []
        names = sorted(entry.name for entry in os.scandir(directory))
    except OSError as exc:
        raise DatabaseUnavailableError("the configuration backups cannot be listed") from exc
    # Most manifests repeat the same paths. Share only the pattern decision
    # for this scan, never the validation or file metadata of another backup.
    accepts_path = lru_cache(maxsize=4096)(is_configuration_path)
    for name in names:
        backup_id = name.removesuffix(".json")
        if name == backup_id or _BACKUP_ID_PATTERN.fullmatch(backup_id) is None:
            continue
        try:
            backup, _payload = _parse_manifest(
                _read_backup_file(directory / name), backup_id, accepts_path=accepts_path
            )
            backups.append(backup)
        except FileNotFoundError:
            # An unlocked listing can race retention. A capture under the
            # operation lock must still protect every listed manifest's objects.
            unreadable.append(backup_id)
            continue
        except (OSError, DatabaseCorruptError) as exc:
            unreadable.append(backup_id)
            if _UNREADABLE_MANIFESTS.started((directory / name).as_posix(), str(exc)):
                _LOGGER.warning("Configuration backup cannot be read; it is left alone: %s", exc)
            continue
        _UNREADABLE_MANIFESTS.ended((directory / name).as_posix())
    backups.sort(key=lambda backup: (backup._order_time(), backup.backup_id), reverse=True)
    return backups, unreadable


def list_config_backups(data_dir: Path) -> list[ConfigBackup]:
    """Every readable configuration backup, newest first."""
    return scan_config_backups(data_dir)[0]


def read_config_backup(data_dir: Path, backup_id: str) -> ConfigBackup:
    """One configuration backup; ``ValueError`` when there is none with ``backup_id``."""
    if not isinstance(backup_id, str) or _BACKUP_ID_PATTERN.fullmatch(backup_id) is None:
        raise ValueError(f"not a configuration backup id: {backup_id!r}")
    path = _manifest_path(config_backup_root(data_dir), backup_id)
    try:
        directories_present(path.parent.parent, path.parent)
        raw = _read_backup_file(path)
    except FileNotFoundError:
        raise ValueError(f"there is no configuration backup {backup_id}") from None
    except OSError as exc:
        raise DatabaseUnavailableError(f"configuration backup {backup_id} cannot be read") from exc
    backup, _payload = _parse_manifest(raw, backup_id)
    return backup


def config_backup_summary(data_dir: Path) -> dict[str, Any]:
    """Count and newest configuration backup, for the data-store status."""
    try:
        backups, unreadable = scan_config_backups(data_dir)
    except DatabaseUnavailableError as exc:
        return {"count": 0, "latest": None, "unreadable": 0, "reason": str(exc)}
    return {
        "count": len(backups),
        "latest": backups[0].summary() if backups else None,
        "unreadable": len(unreadable),
        "reason": None,
    }


def describe_config_backup(data_dir: Path, backup_id: str) -> dict[str, Any]:
    """One backup with the state of each of its files against the current one.

    A file is ``same``, ``differs`` or ``missing`` (absent now); ``created_after``
    lists current configuration files the backup does not hold.
    """
    backup = read_config_backup(data_dir, backup_id)
    current = _current_files(data_dir)
    files: dict[str, dict[str, Any]] = {}
    for path, item in sorted(backup.files.items()):
        live = current.get(path)
        state = "missing" if live is None else "same" if item.matches(live) else "differs"
        files[path] = {"state": state, "damaged": item.damaged}
    return {
        "backup": backup.summary(),
        "files": files,
        "created_after": sorted(path for path in current if path not in backup.files),
    }


def _current_files(data_dir: Path) -> dict[str, tuple[str, int]]:
    files: dict[str, tuple[str, int]] = {}
    try:
        for path in configuration_paths(data_dir):
            try:
                files[path] = file_digest_and_mode(_data_path(data_dir, path))
            except FileNotFoundError:
                continue
    except OSError as exc:
        raise DatabaseUnavailableError("the configuration files cannot be read") from exc
    return files


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def capture_config_backup(
    data_dir: Path,
    *,
    reason: str,
    barrier: SnapshotBarrier | None = None,
    now: datetime | None = None,
) -> ConfigBackup | None:
    """Back up the configuration files unless they equal the newest backup.

    Returns the new backup, or ``None`` when nothing changed. ``barrier`` is the
    running Runtime's snapshot barrier, which keeps compound mutations whole.
    Raises ``DatabaseFormatError`` while data maintenance is incomplete,
    :class:`OperationLockBusyError` while another data-store operation runs,
    ``DatabaseUnavailableError`` when the files could not be held still, and
    ``OSError`` when they cannot be read or the backup cannot be written.
    """
    if not reason or not reason.strip():
        raise ValueError("configuration backup reason must be non-empty")
    data_dir = Path(data_dir)
    require_no_maintenance(data_dir)
    lock = acquire_operation_lock(data_dir, CONFIG_BACKUP_LOCK_SECONDS)
    if lock is None:
        raise OperationLockBusyError("another data-store operation holds the operation lock")
    try:
        require_no_maintenance(data_dir)
        backup, created = _capture_config_backup_locked(
            data_dir, reason=reason, barrier=barrier, now=now
        )
        return backup if created else None
    finally:
        lock.release()


def _read_capture_order(root: Path) -> dict[str, Any]:
    """An unreadable reservation can hide a capture later than every readable manifest."""
    try:
        record = json.loads(_read_backup_file(root / _CAPTURE_ORDER).decode("utf-8"))
        if (
            not isinstance(record, dict)
            or type(record.get("format_version")) is not int
            or record["format_version"] != 1
            or not is_canonical_timestamp(record.get("ordered_at"))
            or not isinstance(unreadable := record.get("unreadable", []), list)
            or not all(
                isinstance(name, str) and _BACKUP_ID_PATTERN.fullmatch(name) for name in unreadable
            )
        ):
            raise ValueError("invalid configuration backup order")
        return record
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError, DatabaseCorruptError) as exc:
        raise DatabaseUnavailableError(
            f"cannot establish configuration backup order because {_CAPTURE_ORDER} "
            "is invalid or unreadable"
        ) from exc


def _reserve_capture_order(
    root: Path,
    record: dict[str, Any],
    latest: ConfigBackup | None,
    unreadable: list[str],
    created_at: str,
) -> str | None:
    # Older writers only advanced the manifest time. They can still run
    # after a rollback, so consider both sources on every capture.
    last = max(record.get("ordered_at", ""), latest._order_time() if latest else "")
    for backup_id in unreadable:
        # Before the first reservation an unreadable manifest may be the
        # only evidence of a later clock. Its ID has whole-second precision.
        try:
            second = datetime.strptime(backup_id[:16], "%Y%m%dT%H%M%SZ")
        except ValueError:
            continue  # A malformed date cannot supply an ordering time.
        last = max(last, format_canonical_timestamp(second.replace(tzinfo=UTC, microsecond=999999)))
    order = created_at
    if last:
        try:
            # Each unreadable manifest may have advanced the last known
            # ordering time one tick even if its creation time was earlier.
            following = (
                parse_canonical_timestamp(last) + (len(unreadable) + 1) * datetime.resolution
            )
            order = max(order, format_canonical_timestamp(following))
        except OverflowError as exc:
            raise DatabaseUnavailableError("configuration backup time is out of range") from exc
    payload = {**record, "format_version": 1, "ordered_at": order, "unreadable": unreadable}
    atomic_write_text(
        root / _CAPTURE_ORDER,
        json.dumps(payload, indent=2) + "\n",
        mode=0o600,
        write_through=True,
    )
    return order if order != created_at else None


def _capture_config_backup_locked(
    data_dir: Path,
    *,
    reason: str,
    barrier: SnapshotBarrier | None = None,
    now: datetime | None = None,
    keep: frozenset[str] = frozenset(),
) -> tuple[ConfigBackup, bool]:
    """Return the matching backup and whether this capture created it under the operation lock.

    ``keep`` names backups retention must not remove, such as the one a restore restores.
    """
    contents = _read_configuration(data_dir, barrier)
    files = {
        path: ConfigFile(
            path=path,
            sha256=hashlib.sha256(content).hexdigest(),
            file_size=len(content),
            mode=mode,
            damaged=_is_damaged(path, content),
        )
        for path, (content, mode) in contents.items()
    }
    root = config_backup_root(data_dir)
    backups, unreadable = scan_config_backups(data_dir)
    record = _read_capture_order(root)
    known_unreadable = set(record.get("unreadable", ()))
    if not known_unreadable.issuperset(unreadable):
        # A newer capture by an older version may not have advanced the
        # reservation. Retry a partial scan before deciding to reuse a copy.
        backups, unreadable = scan_config_backups(data_dir)
    latest = backups[0] if backups else None
    unchanged = (
        latest is not None
        and latest.files == files
        and known_unreadable.issuperset(unreadable)
        and latest._order_time() >= record.get("ordered_at", "")
    )
    directories: set[Path] = set()
    # Repair altered objects even when nothing changed since the newest backup.
    for path, (content, _mode) in sorted(contents.items()):
        target = _object_path(root, files[path].sha256)
        written = _store_object(target, content)
        if written or not unchanged or keep:
            directories.add(target.parent)
    if not unchanged or keep or directories:
        # A retry can find intact objects from an interrupted capture. Persist
        # the entire path before publishing or relying on a restore undo point.
        manifests = root / _BACKUPS_DIRECTORY
        manifests.mkdir(parents=True, exist_ok=True)
        directories.add(manifests)
        for directory in directory_sync_order(data_dir, directories):
            fsync_dir(directory)
    moment = datetime.now(UTC) if now is None else now
    if unchanged:
        # A previous capture may have published its manifest before retention failed.
        _prune(root, backups, unreadable=len(unreadable), now=moment, keep=keep)
        return backups[0], False
    created_at = format_canonical_timestamp(moment)
    backup = ConfigBackup(
        backup_id=f"{moment.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}",
        created_at=created_at,
        ordered_at=_reserve_capture_order(root, record, latest, unreadable, created_at),
        reason=reason,
        vbot_version=detect_vbot_version(),
        files=files,
    )
    manifest = _manifest_path(root, backup.backup_id)
    atomic_write_text(manifest, json.dumps(_manifest_payload(backup), indent=2) + "\n")
    fsync_dir(manifest.parent)
    _prune(root, [backup, *backups], unreadable=len(unreadable), now=moment, keep=keep)
    _LOGGER.info(
        "Created configuration backup (backup=%s files=%d changed=%d reason=%s)",
        backup.backup_id,
        len(files),
        _changed_count(backups[0].files if backups else {}, files),
        reason,
    )
    if damaged := backup.damaged():
        _LOGGER.warning(
            "Configuration backup holds JSON documents that do not parse; they are "
            "never restored from it (backup=%s documents=%s)",
            backup.backup_id,
            ",".join(damaged),
        )
    return backup, True


def _read_configuration(
    data_dir: Path, barrier: SnapshotBarrier | None
) -> dict[str, tuple[bytes, int]]:
    """Read every configuration file inside the data snapshot freeze."""
    contents: dict[str, tuple[bytes, int]] = {}

    def read_files() -> None:
        contents.clear()
        for path in configuration_paths(data_dir):
            try:
                with _data_path(data_dir, path).open("rb") as source:
                    mode = stat.S_IMODE(os.fstat(source.fileno()).st_mode)
                    contents[path] = (source.read(), mode)
            except FileNotFoundError:
                continue

    def no_database(name: str) -> None:
        raise AssertionError(f"a configuration backup copies no database: {name}")

    capture = capture_members(
        data_dir,
        {},
        copy_database=no_database,
        copy_documents=read_files,
        discard_copies=contents.clear,
        barrier=barrier,
    )
    if capture is None:
        raise DatabaseUnavailableError("the configuration backup was cancelled")
    return contents


def _is_damaged(path: str, content: bytes) -> bool:
    """A JSON document that does not parse as a JSON object, such as a torn or zeroed file."""
    if not json_documents.is_snapshot_document_path(path):
        return False
    try:
        return not isinstance(json.loads(content.decode("utf-8")), dict)
    except ValueError, RecursionError:
        return True


def _changed_count(previous: Mapping[str, ConfigFile], current: Mapping[str, ConfigFile]) -> int:
    return sum(
        1 for path in previous.keys() | current.keys() if previous.get(path) != current.get(path)
    )


def _store_object(target: Path, content: bytes) -> bool:
    """Return whether the caller needs to sync the object's directory.

    An existing object whose content no longer matches its hash (torn, zeroed or
    altered on disk) is replaced, so a backup never references a broken copy.
    """
    try:
        if hashlib.sha256(_read_backup_file(target)).hexdigest() == target.name:
            return False
    except FileNotFoundError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    # Objects held plaintext credentials before the Secret Store: owner-only from creation.
    descriptor = os.open(
        temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return True


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def _retained(backups: list[ConfigBackup], now: datetime) -> set[str]:
    """The backups retention keeps: the newest ones, then the newest of each tier bucket."""
    keep = {backup.backup_id for backup in backups[:CONFIG_BACKUP_KEEP_LATEST]}
    tiers: tuple[tuple[timedelta, Any], ...] = (
        (CONFIG_BACKUP_KEEP_HOURLY, lambda moment: (moment.date(), moment.hour)),
        (CONFIG_BACKUP_KEEP_DAILY, lambda moment: moment.date()),
        (CONFIG_BACKUP_KEEP_WEEKLY, lambda moment: moment.isocalendar()[:2]),
    )
    for horizon, bucket in tiers:
        seen: set[Any] = set()
        for backup in backups:
            created = backup.created_instant()
            if now - created > horizon:
                continue
            key = bucket(created)
            if key not in seen:
                seen.add(key)
                keep.add(backup.backup_id)
    return keep


def _prune(
    root: Path,
    backups: list[ConfigBackup],
    *,
    unreadable: int,
    now: datetime,
    keep: frozenset[str] = frozenset(),
) -> None:
    """Remove the backups retention drops, then the objects no backup references.

    ``keep`` and every reserved backup stay. Nothing is removed while a
    reservation cannot be read, and objects are kept while any manifest cannot
    be read, since either may name them.
    """
    # Both callers supply the inventory in descending capture order.
    reserved = _reserved(root, now)
    if reserved is None:
        return
    kept = _retained(backups, now) | keep | reserved
    for backup in backups:
        if backup.backup_id not in kept:
            _manifest_path(root, backup.backup_id).unlink(missing_ok=True)
    if unreadable:
        return
    # Include retries after a failed sync. No manifest can reappear after
    # a crash once its objects have been deleted.
    fsync_dir(root / _BACKUPS_DIRECTORY)
    _delete_unreferenced_objects(
        root,
        {digest for backup in backups if backup.backup_id in kept for digest in backup.objects()},
    )


def _write_reservation(root: Path, backup_id: str, now: datetime) -> ConfigBackupReservation:
    """Write a reservation of ``backup_id``; the caller holds the operation lock."""
    directory = _reservations_path(root)
    try:
        directories_present(root, directory)
    except OSError as exc:
        raise DatabaseUnavailableError("backup reservation directory is unavailable") from exc
    directory.mkdir(parents=True, exist_ok=True)
    reservation = ConfigBackupReservation(
        backup_id=backup_id,
        expires_at=format_canonical_timestamp(now + CONFIG_BACKUP_RESERVATION_TIME),
        path=directory / f"{uuid.uuid4().hex}.json",
    )
    payload = {"backup_id": backup_id, "expires_at": reservation.expires_at}
    atomic_write_text(reservation.path, json.dumps(payload, indent=2) + "\n")
    return reservation


def _reserved(root: Path, now: datetime) -> frozenset[str] | None:
    """The backups an unexpired reservation names; ``None`` while one cannot be read.

    Expired reservations are removed; a malformed one protects nothing and is
    left alone with one WARNING, like an unreadable manifest.
    """
    directory = _reservations_path(root)
    try:
        # A missing directory is normal before the first reservation. A
        # disconnected directory link can hide reservations that still apply.
        if not directories_present(root, directory):
            return frozenset()
        names = sorted(
            entry.name
            for entry in os.scandir(directory)
            if _RESERVATION_NAME_PATTERN.fullmatch(entry.name) is not None
        )
    except OSError as exc:
        _unreadable_reservation(directory, exc)
        return None
    reserved: set[str] = set()
    for name in names:
        path = directory / name
        try:
            raw = _read_backup_file(path)
        except FileNotFoundError:
            continue
        except (OSError, DatabaseCorruptError) as exc:
            _unreadable_reservation(path, exc)
            return None
        parsed = _parse_reservation(raw)
        if parsed is None:
            if _UNREADABLE_RESERVATIONS.started(path.as_posix(), "malformed"):
                _LOGGER.warning(
                    "Configuration backup reservation is malformed; it is ignored: %s", path
                )
            continue
        _UNREADABLE_RESERVATIONS.ended(path.as_posix())
        backup_id, expires_at = parsed
        if expires_at <= now:
            path.unlink(missing_ok=True)
        else:
            reserved.add(backup_id)
    _UNREADABLE_RESERVATIONS.ended(directory.as_posix())
    return frozenset(reserved)


def _parse_reservation(raw: bytes) -> tuple[str, datetime] | None:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError, RecursionError:
        return None
    if not isinstance(payload, dict):
        return None
    backup_id, expires_at = payload.get("backup_id"), payload.get("expires_at")
    if (
        not isinstance(backup_id, str)
        or _BACKUP_ID_PATTERN.fullmatch(backup_id) is None
        or not isinstance(expires_at, str)
        or not is_canonical_timestamp(expires_at)
    ):
        return None
    return backup_id, parse_canonical_timestamp(expires_at)


def _unreadable_reservation(path: Path, error: OSError | DatabaseCorruptError) -> None:
    """Report a reservation that cannot be checked: it may protect any backup."""
    if _UNREADABLE_RESERVATIONS.started(path.as_posix(), str(error)):
        _LOGGER.warning(
            "Configuration backup reservation cannot be read; retention removes no backup "
            "until it can: %s",
            error,
        )


def _delete_unreferenced_objects(root: Path, referenced: set[str]) -> bool:
    """Report incomplete cleanup if a link can conceal retired objects."""
    objects = root / _OBJECTS_DIRECTORY
    try:
        if not directories_present(root, objects):
            return True
    except NotADirectoryError:
        return False
    complete = True
    with os.scandir(objects) as listing:
        for directory in listing:
            status = directory.stat(follow_symlinks=False)
            if is_link_status(status):
                complete = False
                continue
            if not stat.S_ISDIR(status.st_mode):
                continue
            removed = False
            with os.scandir(directory.path) as entries:
                for entry in entries:
                    status = entry.stat(follow_symlinks=False)
                    if is_link_status(status):
                        complete = False
                    elif entry.name not in referenced and stat.S_ISREG(status.st_mode):
                        Path(entry.path).unlink(missing_ok=True)
                        removed = True
            if removed:
                fsync_dir(Path(directory.path))
    return complete


def purge_config_backup_files(data_dir: Path, patterns: Iterable[str]) -> ConfigBackupPurge:
    """Remove every file matching ``patterns`` from every configuration backup.

    For files this vBot no longer backs up, such as the plaintext credential
    files the Secret Store replaced: each readable manifest that names one is
    rewritten without it, and every stored content no manifest references any
    more is deleted. A pattern of the current configuration set is refused;
    active configuration paths stay protected even if a broader pattern matches.
    Raises ``DatabaseFormatError`` while data maintenance is incomplete,
    :class:`OperationLockBusyError` while another data-store operation runs,
    and ``DatabaseUnavailableError`` when the backups cannot be listed.
    """
    selected = tuple(patterns)
    current = set(_patterns())
    if not selected or any(pattern in current for pattern in selected):
        raise ValueError("only files outside the configuration set can be purged")
    data_dir = Path(data_dir)
    require_no_maintenance(data_dir)
    lock = acquire_operation_lock(data_dir, CONFIG_BACKUP_LOCK_SECONDS)
    if lock is None:
        raise OperationLockBusyError("another data-store operation holds the operation lock")
    try:
        require_no_maintenance(data_dir)
        return _purge_locked(data_dir, selected)
    finally:
        lock.release()


def _purge_locked(data_dir: Path, patterns: tuple[str, ...]) -> ConfigBackupPurge:
    root = config_backup_root(data_dir)
    directory = root / _BACKUPS_DIRECTORY
    current = _patterns()
    try:
        # The first backup can leave plaintext objects behind before it even
        # creates the manifest directory. An absent directory has no references.
        names = (
            sorted(entry.name for entry in os.scandir(directory))
            if directories_present(root, directory)
            else []
        )
    except NotADirectoryError:
        return ConfigBackupPurge(complete=False)
    except OSError as exc:
        raise DatabaseUnavailableError("the configuration backups cannot be listed") from exc
    removed = rewritten = unreadable = 0
    for name in names:
        backup_id = name.removesuffix(".json")
        if name == backup_id or _BACKUP_ID_PATTERN.fullmatch(backup_id) is None:
            continue
        manifest = directory / name
        try:
            _backup, payload = _parse_manifest(_read_backup_file(manifest), backup_id)
        except FileNotFoundError:
            continue
        except OSError, DatabaseCorruptError:
            unreadable += 1
            continue
        files = payload["files"]
        doomed = [
            path
            for path in files
            if isinstance(path, str)
            and json_documents.path_matches_patterns(path, patterns)
            and not json_documents.path_matches_patterns(path, current)
        ]
        if not doomed:
            continue
        for path in doomed:
            del files[path]
        atomic_write_text(manifest, json.dumps(payload, indent=2) + "\n")
        removed += len(doomed)
        rewritten += 1
    if rewritten:
        fsync_dir(directory)
    backups, still_unreadable = scan_config_backups(data_dir)
    complete = unreadable == 0 and not still_unreadable
    if complete:
        complete = _delete_unreferenced_objects(
            root, {digest for backup in backups for digest in backup.objects()}
        )
    if removed or not complete:
        _LOGGER.info(
            "Purged files from configuration backups (entries=%d backups=%d complete=%s)",
            removed,
            rewritten,
            complete,
        )
    return ConfigBackupPurge(removed, rewritten, complete)
