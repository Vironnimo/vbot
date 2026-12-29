"""The data-store marker, the maintenance guard and the data-store operation lock.

``data-store.json`` authorizes the canonical databases of one data directory.
Data-directory initialization writes it, with no databases listed, only when it
creates a genuinely new root. A canonical database is listed once it exists and
has been verified; a listed database that is missing or corrupt is restored from
a data snapshot, or startup fails. A data directory without a marker is not a
current-format store, and Runtime refuses it without inspecting anything else.

The marker is open for additive evolution: a reader tolerates fields it does
not know at every object level and refuses only a ``format_version`` other than
this one (a newer marker names the newer vBot), and a rewrite keeps every
unknown field unchanged. A newer vBot that adds a field
therefore never makes an older one refuse the data directory.

``data-maintenance.json`` exists while an offline operation (a converter, a
generation conversion, a restore) is incomplete. Runtime refuses to open any
canonical database while it exists.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.database._connections import readonly_sqlite_uri
from core.database._files import read_optional_record
from core.database.errors import (
    DatabaseConversionRequiredError,
    DatabaseCorruptError,
    DatabaseFormatError,
    DatabaseUnavailableError,
)
from core.database.spec import (
    canonical_database_path,
    is_extension_database_name,
    validate_database_name,
)
from core.utils.atomic import atomic_write_text
from core.utils.file_lock import acquire_file_lock, release_file_lock
from core.utils.file_status import is_file_strict
from core.utils.timestamps import utc_now_timestamp

_LOGGER = logging.getLogger("vbot.database")

MARKER_FILE_NAME = "data-store.json"
MAINTENANCE_GUARD_FILE_NAME = "data-maintenance.json"
OPERATION_LOCK_FILE_NAME = "data-store.lock"
MARKER_FORMAT_VERSION = 1
OPERATION_LOCK_TIMEOUT_SECONDS = 10.0
_MARKER_KEYS = frozenset({"format_version", "databases"})
_ENTRY_KEYS = frozenset({"database_id", "format_generation"})
_DATABASE_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_MAINTENANCE_KEYS = frozenset({"operation_id", "operation", "started_at", "pid"})


@dataclass(frozen=True)
class MarkerEntry:
    """One registered canonical database.

    ``unknown_fields`` holds entry fields a newer vBot added. They never take
    part in comparisons and are written back unchanged while the entry stays
    registered.
    """

    database_id: str
    format_generation: int
    unknown_fields: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class DataStoreMarker:
    """The validated ``data-store.json`` content.

    ``unknown_fields`` holds top-level fields a newer vBot added; every rewrite
    keeps them.
    """

    databases: Mapping[str, MarkerEntry]
    unknown_fields: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class MaintenanceOperation:
    """One incomplete offline operation recorded in ``data-maintenance.json``."""

    operation_id: str
    operation: str
    started_at: str
    pid: int
    #: The guard file cannot be parsed; ``operation`` is then ``"unknown"``.
    damaged: bool = False
    #: The exact request an interrupted restore can safely resume.
    scope: Mapping[str, Any] | None = None
    unknown_fields: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)
    #: The backup holding the original files of a configuration restore.
    before_restore: str | None = None


def marker_path(data_dir: Path) -> Path:
    return Path(data_dir) / MARKER_FILE_NAME


def maintenance_guard_path(data_dir: Path) -> Path:
    return Path(data_dir) / MAINTENANCE_GUARD_FILE_NAME


def new_database_id() -> str:
    """A fresh database identity shared by the marker and ``kernel_meta``."""
    return uuid.uuid4().hex


def valid_database_id(value: object) -> bool:
    return isinstance(value, str) and _DATABASE_ID_PATTERN.fullmatch(value) is not None


# ---------------------------------------------------------------------------
# Marker
# ---------------------------------------------------------------------------


def read_marker(data_dir: Path) -> DataStoreMarker | None:
    """Load and validate the marker; ``None`` when it does not exist.

    Every known field must be present and valid; unknown fields are kept.
    """
    path = marker_path(data_dir)
    try:
        raw = read_optional_record(path)
        if raw is None:
            return None
    except UnicodeError as exc:
        raise DatabaseFormatError(f"data-store marker is not valid UTF-8: {path}") from exc
    except OSError as exc:
        raise DatabaseUnavailableError(f"data-store marker cannot be read: {path}") from exc
    return _parse_marker(raw, path)


def missing_marker_error(data_dir: Path) -> DatabaseConversionRequiredError:
    """The refusal of an existing data directory without a data-store marker.

    Every data directory from before persistence Generation 1 looks like this,
    and so does an existing directory vBot did not create, because only the
    initializer that creates a data directory writes its bootstrap marker.
    """
    return DatabaseConversionRequiredError(
        f"the data directory {data_dir} has no data-store marker ({MARKER_FILE_NAME}), so it "
        "holds no current-format data store; vBot writes the marker into every data "
        "directory it creates and never adopts an existing directory without one",
        data_dir=data_dir,
    )


def _parse_marker(raw: str, path: Path) -> DataStoreMarker:
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise DatabaseFormatError(f"data-store marker is malformed: {path}") from exc
    if not isinstance(payload, dict) or not set(payload) >= _MARKER_KEYS:
        raise DatabaseFormatError(f"data-store marker has an unexpected shape: {path}")
    format_version = payload["format_version"]
    if not isinstance(format_version, int) or isinstance(format_version, bool):
        raise DatabaseFormatError(f"data-store marker has an invalid format version: {path}")
    if format_version > MARKER_FORMAT_VERSION:
        raise DatabaseFormatError(
            f"data-store marker is from a newer vBot: format version {format_version} at "
            f"{path} exceeds supported {MARKER_FORMAT_VERSION}"
        )
    if format_version != MARKER_FORMAT_VERSION:
        raise DatabaseFormatError(
            f"data-store marker has an unsupported format version {format_version}: {path}"
        )
    databases = payload["databases"]
    if not isinstance(databases, dict):
        raise DatabaseFormatError(f"data-store marker has an invalid database list: {path}")
    entries: dict[str, MarkerEntry] = {}
    for name, entry in databases.items():
        try:
            validate_database_name(name)
        except ValueError as exc:
            raise DatabaseFormatError(
                f"data-store marker lists an invalid database name {name!r}: {path}"
            ) from exc
        if not isinstance(entry, dict) or not set(entry) >= _ENTRY_KEYS:
            raise DatabaseFormatError(f"data-store marker entry {name} has an invalid shape")
        generation = entry["format_generation"]
        if (
            not valid_database_id(entry["database_id"])
            or not isinstance(generation, int)
            or isinstance(generation, bool)
            or generation < 1
        ):
            raise DatabaseFormatError(f"data-store marker entry {name} is invalid: {path}")
        entries[name] = MarkerEntry(
            str(entry["database_id"]), generation, _unknown_fields(entry, _ENTRY_KEYS)
        )
    return DataStoreMarker(entries, _unknown_fields(payload, _MARKER_KEYS))


def _unknown_fields(payload: Mapping[str, Any], known: frozenset[str]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in known}


def _write_marker(
    data_dir: Path,
    databases: Mapping[str, MarkerEntry],
    *,
    unknown_fields: Mapping[str, Any] | None = None,
) -> DataStoreMarker:
    """Write the marker, keeping the unknown fields of the marker and of each entry."""
    path = marker_path(data_dir)
    kept = dict(unknown_fields or {})
    payload = {
        **kept,
        "format_version": MARKER_FORMAT_VERSION,
        "databases": {
            name: {
                **entry.unknown_fields,
                "database_id": entry.database_id,
                "format_generation": entry.format_generation,
            }
            for name, entry in sorted(databases.items())
        },
    }
    try:
        atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        raise DatabaseUnavailableError(f"data-store marker cannot be written: {path}") from exc
    return DataStoreMarker(dict(databases), kept)


def write_bootstrap_marker(data_dir: Path) -> DataStoreMarker:
    """Authorize a new data directory: every canonical database may be created.

    Replaces any existing marker, so callers use it only for a directory they
    just created.
    """
    return _write_marker(Path(data_dir), {})


def register_database(data_dir: Path, name: str, entry: MarkerEntry) -> DataStoreMarker:
    """List one verified canonical database, preserving every other entry."""
    with operation_lock(data_dir):
        require_no_maintenance(data_dir)
        return register_database_locked(data_dir, name, entry)


def register_database_locked(data_dir: Path, name: str, entry: MarkerEntry) -> DataStoreMarker:
    """``register_database`` for a caller that already holds the operation lock."""
    marker = read_marker(data_dir)
    if marker is None:
        raise DatabaseFormatError(
            f"the data directory does not authorize a current-format data store: {data_dir}"
        )
    existing = marker.databases.get(name)
    if existing == entry:
        return marker
    if existing is not None:
        raise DatabaseFormatError(
            f"{name} is already registered with a different identity in {data_dir}"
        )
    return _write_marker(
        data_dir, {**marker.databases, name: entry}, unknown_fields=marker.unknown_fields
    )


def unregister_databases_locked(data_dir: Path, names: Iterable[str]) -> DataStoreMarker:
    """Remove registrations whose files were already moved to quarantine.

    The caller holds the operation lock; a repeated call after an interruption
    is harmless.
    """
    marker = read_marker(data_dir)
    if marker is None:
        raise DatabaseFormatError(
            f"the data directory does not authorize a current-format data store: {data_dir}"
        )
    retired = set(names)
    if not retired & set(marker.databases):
        return marker
    return _write_marker(
        data_dir,
        {name: entry for name, entry in marker.databases.items() if name not in retired},
        unknown_fields=marker.unknown_fields,
    )


def write_marker_for_databases(data_dir: Path, paths: Iterable[Path]) -> DataStoreMarker:
    """Write ``data-store.json`` listing exactly the given canonical database files.

    Each file must sit at the canonical path for the name recorded in its own
    ``kernel_meta``; its identity and format generation come from there. This is
    the offline API for converters and staging directories; the caller owns the
    maintenance guard around it.
    """
    data_dir = Path(data_dir)
    entries: dict[str, MarkerEntry] = {}
    for path in paths:
        identity = read_kernel_identity(Path(path))
        name = identity["database_name"]
        expected = canonical_database_path(data_dir, name).resolve()
        if Path(path).resolve() != expected:
            raise DatabaseFormatError(
                f"{path} records database {name}, whose canonical path is {expected}"
            )
        if name in entries:
            raise DatabaseFormatError(f"database {name} is listed twice")
        entries[name] = MarkerEntry(identity["database_id"], int(identity["format_generation"]))
    with operation_lock(data_dir):
        return _write_marker(data_dir, entries)


def read_kernel_identity(path: Path) -> dict[str, str]:
    """Read ``kernel_meta`` from a closed database file without changing it."""
    try:
        with contextlib.closing(sqlite3.connect(readonly_sqlite_uri(path), uri=True)) as connection:
            generation = int(connection.execute("PRAGMA user_version").fetchone()[0])
            rows = connection.execute("SELECT key, value FROM kernel_meta").fetchall()
    except sqlite3.Error as exc:
        raise DatabaseCorruptError(f"{path} has no readable kernel identity") from exc
    identity = {str(key): str(value) for key, value in rows}
    if (
        not valid_database_id(identity.get("database_id"))
        or identity.get("format_generation") != str(generation)
        or "database_name" not in identity
    ):
        raise DatabaseCorruptError(f"{path} has an invalid kernel identity")
    try:
        validate_database_name(identity["database_name"])
    except ValueError as exc:
        raise DatabaseCorruptError(f"{path} records an invalid database name") from exc
    return identity


# ---------------------------------------------------------------------------
# Maintenance guard
# ---------------------------------------------------------------------------


def read_maintenance(data_dir: Path) -> MaintenanceOperation | None:
    """Return the incomplete offline operation, or ``None``.

    A guard that cannot be parsed still blocks: it is reported as ``damaged``,
    with operation ``"unknown"``.
    """
    path = maintenance_guard_path(data_dir)
    try:
        raw = read_optional_record(path)
        if raw is None:
            return None
    except OSError as exc:
        raise DatabaseUnavailableError(f"data maintenance guard cannot be read: {path}") from exc
    except UnicodeError:
        raw = ""
    try:
        payload = json.loads(raw)
    except ValueError, RecursionError:
        payload = None
    if (
        not isinstance(payload, dict)
        or not _MAINTENANCE_KEYS.issubset(payload)
        or not isinstance(payload.get("operation_id"), str)
        or not isinstance(payload.get("operation"), str)
        or not isinstance(payload.get("started_at"), str)
        or not isinstance(payload.get("pid"), int)
        or ("scope" in payload and not isinstance(payload["scope"], dict))
        or ("before_restore" in payload and not isinstance(payload["before_restore"], str))
    ):
        return MaintenanceOperation("", "unknown", "", 0, damaged=True)
    return MaintenanceOperation(
        str(payload["operation_id"]),
        str(payload["operation"]),
        str(payload["started_at"]),
        int(payload["pid"]),
        scope=payload.get("scope"),
        before_restore=payload.get("before_restore"),
        unknown_fields={
            key: value
            for key, value in payload.items()
            if key not in _MAINTENANCE_KEYS | {"scope", "before_restore"}
        },
    )


def require_no_maintenance(data_dir: Path) -> None:
    """Refuse while an offline operation is incomplete."""
    operation = read_maintenance(data_dir)
    if operation is None:
        return
    if operation.damaged:
        raise _damaged_guard_error(data_dir)
    raise DatabaseFormatError(
        f"data maintenance is incomplete ({operation.operation}"
        + (f", started {operation.started_at}" if operation.started_at else "")
        + f"); resume or finish the offline operation first: "
        f"{maintenance_guard_path(data_dir)}"
    )


def _damaged_guard_error(data_dir: Path) -> DatabaseFormatError:
    """Refuse a guard nothing can resume; deleting it by hand is the way out."""
    return DatabaseFormatError(
        "data maintenance is incomplete, but its guard is damaged and does not say which "
        "offline operation it guards, so nothing can resume or finish it: "
        f"{maintenance_guard_path(data_dir)}. Delete that file by hand to continue. The "
        "operation it guarded, a data snapshot or configuration backup restore, may have "
        "stopped halfway; if in doubt, restore a data snapshot (`vbot data-store snapshot "
        "restore`) or a configuration backup (`vbot data-store config-backup restore`) "
        "afterwards"
    )


def begin_maintenance(
    data_dir: Path,
    operation: str,
    *,
    resume: bool = False,
    scope: Mapping[str, Any] | None = None,
) -> MaintenanceOperation:
    """Publish the guard before an offline operation changes any database file.

    Refuses while any operation is incomplete. With ``resume``, an operation
    may replace a guard left by an interrupted run of the same operation, such
    as a restore repeated after a crash.
    """
    if not operation or not operation.strip():
        raise ValueError("maintenance operation must be named")
    with operation_lock(data_dir):
        return _begin_maintenance_locked(data_dir, operation, resume=resume, scope=scope)


def require_maintenance_scope(data_dir: Path, operation: str, scope: Mapping[str, Any]) -> bool:
    """Validate the retry scope and report whether the restore is resuming.

    Restore planning calls this too, so a check-only request cannot approve a
    selection that the later mutation must refuse. The caller holds the
    operation lock continuously across validation and mutation.
    """
    current = read_maintenance(data_dir)
    if current is None:
        return False
    if current.operation != operation:
        require_no_maintenance(data_dir)
    _require_same_scope(data_dir, current, scope)
    return True


def _require_same_scope(
    data_dir: Path, current: MaintenanceOperation, scope: Mapping[str, Any] | None
) -> None:
    if current.scope == scope:
        return
    if current.scope is None:
        raise DatabaseFormatError(
            f"data maintenance is incomplete ({current.operation}), but its guard does not "
            f"record the restore selection: {maintenance_guard_path(data_dir)}. "
            "Nothing was changed. Keep the server stopped and inspect the interrupted "
            "restore before removing that guard by hand, then perform a complete restore "
            "from a verified backup or snapshot"
        )
    raise DatabaseFormatError(
        f"data maintenance is incomplete ({current.operation}) with another restore "
        "selection. Nothing was changed. Repeat the recorded restore selection: "
        f"{json.dumps(current.scope, sort_keys=True)}; guard: {maintenance_guard_path(data_dir)}"
    )


def _begin_maintenance_locked(
    data_dir: Path,
    operation: str,
    *,
    resume: bool,
    replaces: str | None = None,
    scope: Mapping[str, Any] | None = None,
    before_restore: str | None = None,
) -> MaintenanceOperation:
    current = read_maintenance(data_dir)
    if current is not None and not (
        (resume and current.operation == operation)
        or (replaces is not None and current.operation == replaces)
    ):
        if current.damaged:
            raise _damaged_guard_error(data_dir)
        raise DatabaseFormatError(
            f"data maintenance is already incomplete ({current.operation}): "
            f"{maintenance_guard_path(data_dir)}"
        )
    if current is not None and current.operation == operation and resume:
        _require_same_scope(data_dir, current, scope)
        before_restore = current.before_restore or before_restore
    record = MaintenanceOperation(
        uuid.uuid4().hex,
        operation,
        utc_now_timestamp(),
        os.getpid(),
        scope=scope,
        before_restore=before_restore,
        unknown_fields={} if current is None else current.unknown_fields,
    )
    payload = {
        **record.unknown_fields,
        "operation_id": record.operation_id,
        "operation": record.operation,
        "started_at": record.started_at,
        "pid": record.pid,
    }
    if scope is not None:
        payload["scope"] = dict(scope)
    if before_restore is not None:
        payload["before_restore"] = before_restore
    path = maintenance_guard_path(data_dir)
    try:
        atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        raise DatabaseUnavailableError(f"data maintenance guard cannot be written: {path}") from exc
    return record


def finish_maintenance(data_dir: Path, record: MaintenanceOperation) -> None:
    """Remove the guard once the operation completed; only the owner's guard."""
    with operation_lock(data_dir):
        _finish_maintenance_locked(data_dir, record)


def _finish_maintenance_locked(data_dir: Path, record: MaintenanceOperation) -> None:
    current = read_maintenance(data_dir)
    if current is None:
        return
    if current.operation_id != record.operation_id:
        raise DatabaseFormatError(
            f"data maintenance guard belongs to another operation ({current.operation})"
        )
    path = maintenance_guard_path(data_dir)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise DatabaseUnavailableError(f"data maintenance guard cannot be removed: {path}") from exc


@contextlib.contextmanager
def maintenance(
    data_dir: Path, operation: str, *, resume: bool = False
) -> Iterator[MaintenanceOperation]:
    """Hold the guard for one offline operation.

    The guard is removed only when the block completes. A failure leaves it in
    place, so Runtime keeps refusing the half-finished data directory.
    """
    record = begin_maintenance(data_dir, operation, resume=resume)
    yield record
    finish_maintenance(data_dir, record)


@contextlib.contextmanager
def maintenance_locked(
    data_dir: Path,
    operation: str,
    *,
    resume: bool = False,
    replaces: str | None = None,
    scope: Mapping[str, Any] | None = None,
    before_restore: str | None = None,
) -> Iterator[MaintenanceOperation]:
    """Hold the durable guard while the caller continuously holds the operation lock.

    ``replaces`` names an incomplete operation whose guard this one takes over in
    one atomic write, so no moment passes without a guard.
    """
    if not operation or not operation.strip():
        raise ValueError("maintenance operation must be named")
    record = _begin_maintenance_locked(
        data_dir,
        operation,
        resume=resume,
        replaces=replaces,
        scope=scope,
        before_restore=before_restore,
    )
    yield record
    _finish_maintenance_locked(data_dir, record)


# ---------------------------------------------------------------------------
# Operation lock
# ---------------------------------------------------------------------------


@dataclass
class OperationLock:
    """An OS-owned descriptor lock; the lock file itself is only diagnostic state."""

    path: Path
    fd: int
    released: bool = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        try:
            release_file_lock(self.fd)
        except ImportError, OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(self.fd)


def operation_lock_path(data_dir: Path) -> Path:
    return Path(data_dir) / OPERATION_LOCK_FILE_NAME


def acquire_operation_lock(
    data_dir: Path,
    timeout: float | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> OperationLock | None:
    """Acquire the crash-releasing data-store lock, or ``None`` on timeout.

    It serializes marker writes, snapshots, restores and incident writes across
    processes. The file is never removed based on wall-clock age: a process that
    died leaves only a diagnostic file, and the operating system releases the
    descriptor lock.
    """
    lock_path = operation_lock_path(data_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + (OPERATION_LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
    while time.monotonic() < deadline and not (cancelled is not None and cancelled()):
        descriptor: int | None = None
        try:
            descriptor = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
            acquire_file_lock(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            with contextlib.suppress(OSError):
                os.ftruncate(descriptor, 0)
                os.write(descriptor, f"pid={os.getpid()}".encode())
            lock = OperationLock(lock_path, descriptor)
            descriptor = None  # The returned lock owns the descriptor.
            return lock
        except ImportError, OSError:
            pass
        finally:
            if descriptor is not None:
                with contextlib.suppress(OSError):
                    os.close(descriptor)
        time.sleep(0.05)
    return None


@contextlib.contextmanager
def operation_lock(data_dir: Path, timeout: float | None = None) -> Iterator[OperationLock]:
    """Hold the data-store lock; a contended lock is ``DatabaseUnavailableError``."""
    try:
        lock = acquire_operation_lock(data_dir, timeout)
    except OSError as exc:
        raise DatabaseUnavailableError("the data-store operation lock is unavailable") from exc
    if lock is None:
        raise DatabaseUnavailableError("the data-store operation lock is busy")
    try:
        yield lock
    finally:
        lock.release()


def missing_database_reason(name: str) -> str:
    """Why a registered database without its file blocks snapshots, and what resolves it.

    A snapshot never skips a registered database: retention would eventually
    prune the last copies of the missing one.
    """
    if is_extension_database_name(name):
        return (
            f"the registered Extension database {name} has no file; the next open by its "
            "Extension (enabling or reloading it) restores it from the newest verified data "
            "snapshot that holds it; if the Extension was removed, "
            f"`vbot data-store unregister {name} --yes` releases it"
        )
    return (
        f"the registered database {name} has no file; starting vBot restores it from the "
        "newest verified data snapshot that holds it, or `vbot data-store snapshot restore "
        f"<snapshot-id> --database {name} --yes` restores it explicitly"
    )


def describe_missing_databases(data_dir: Path, marker: DataStoreMarker) -> str | None:
    """Explain every registered database whose file is missing or unreadable, or ``None``."""
    reasons: list[str] = []
    for name in sorted(marker.databases):
        try:
            if is_file_strict(canonical_database_path(data_dir, name)):
                continue
        except OSError as exc:
            reasons.append(f"the registered database {name} cannot be checked: {exc}")
            continue
        reasons.append(missing_database_reason(name))
    if not reasons:
        return None
    return "data snapshots need every registered database: " + "; ".join(reasons)
