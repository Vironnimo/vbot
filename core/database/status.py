"""Operator-safe data-store status: databases, snapshots, incidents and maintenance.

The Secret Store's own projection (``core.secrets.secret_store_health``) joins
it as ``secrets`` when the caller passes it; this kernel module never opens it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.database._connections import classified_error, connect_tracked
from core.database._incidents import read_incidents, unacknowledged
from core.database._update_checkpoint_health import pending_update_checkpoint_status
from core.database.config_backups import config_backup_summary
from core.database.errors import DatabaseError, DatabaseUnavailableError
from core.database.marker import (
    MarkerEntry,
    missing_database_reason,
    missing_marker_error,
    read_maintenance,
    read_marker,
)
from core.database.snapshots import read_snapshot_health, snapshot_inventory
from core.database.spec import DatabaseHealth, DatabaseSpec, canonical_database_path
from core.utils.file_status import is_file_strict

if TYPE_CHECKING:
    from core.database.database import Database


def data_store_status(
    data_dir: Path,
    *,
    databases: Iterable[Database] = (),
    specs: Iterable[DatabaseSpec] = (),
    secret_store: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize the data directory's canonical databases for operators.

    ``databases`` are handles open in this process; their owner health is read
    through them. Every other registered database is checked read-only from its
    file, with owner health when ``specs`` describes it. ``secret_store`` is the
    Secret Store's health projection; its ``degraded_reason`` degrades the data
    store. Nothing is created, evolved or restored.
    """
    data_dir = Path(data_dir)
    problems: list[str] = []
    try:
        guard = read_maintenance(data_dir)
    except DatabaseError as exc:
        guard = None
        problems.append(str(exc))
    try:
        marker = read_marker(data_dir)
    except DatabaseError as exc:
        marker = None
        problems.append(str(exc))
    if marker is None and not problems:
        problems.append(
            str(missing_marker_error(data_dir))
            if data_dir.exists()
            else f"the data directory {data_dir} does not exist yet; starting vBot creates it"
        )
    entries = {} if marker is None else dict(marker.databases)
    open_databases = {database.name: database for database in databases}
    known_specs = {spec.name: spec for spec in specs}
    members: dict[str, dict[str, Any]] = {}
    for name, entry in sorted(entries.items()):
        handle = open_databases.get(name)
        member_state: str
        if handle is not None and not handle.is_closed():
            health = handle.health()
            member_state, member_reason = health.state, health.reason
            details = dict(health.details)
        else:
            member_state, member_reason, details = _file_state(
                data_dir, name, entry, known_specs.get(name)
            )
        members[name] = {
            "database_id": entry.database_id,
            "format_generation": entry.format_generation,
            "state": member_state,
            "reason": member_reason,
            "details": details,
        }
    expected = {name: entry.database_id for name, entry in entries.items()}
    snapshots = snapshot_inventory(data_dir, expected=expected)
    snapshot_health = read_snapshot_health(data_dir)
    pending_checkpoints, checkpoint_problem = pending_update_checkpoint_status(data_dir)
    if pending_checkpoints:
        snapshot_health["pending_update_checkpoints"] = pending_checkpoints
    if checkpoint_problem:
        snapshot_health["update_checkpoint_error"] = checkpoint_problem
    incident_errors: list[DatabaseError] = []
    try:
        inventory = read_incidents(data_dir, errors=incident_errors)
    except DatabaseError as exc:
        inventory = {}
        incident_errors.append(exc)
    problems.extend(str(error) for error in incident_errors)
    incidents = unacknowledged(inventory)
    # Acknowledgement dismisses a notice. Only recovery verifies the installed copy.
    pending = [name for name, item in inventory.items() if item["verification"] == "pending"]
    unavailable = [
        f"{name}: {member['reason']}"
        for name, member in members.items()
        if member["state"] == "unavailable"
    ]
    degraded = [
        f"{name}: {member['reason']}"
        for name, member in members.items()
        if member["state"] == "degraded"
    ]
    if secret_store is not None and secret_store.get("degraded_reason"):
        degraded.append(f"secrets: {secret_store['degraded_reason']}")
    degraded.extend(f"{name}: restore verification pending" for name in pending)
    state: str
    reason: str | None
    if guard is not None:
        state, reason = "maintenance", f"data maintenance is incomplete ({guard.operation})"
    elif problems or unavailable:
        state, reason = "unavailable", "; ".join(problems + unavailable)
    elif incidents and not pending:
        state, reason = "recovered_with_incident", None
    elif degraded:
        state, reason = "degraded", "; ".join(degraded)
    elif checkpoint_problem or not snapshots or snapshot_health.get("state") != "healthy":
        state = "snapshot_degraded"
        reason = checkpoint_problem or str(
            snapshot_health.get("reason") or "no verified data snapshot is available"
        )
    else:
        state, reason = "healthy", None
    return {
        "state": state,
        "reason": reason,
        "maintenance": None
        if guard is None
        else {
            "operation": guard.operation,
            "started_at": guard.started_at or None,
            "pid": guard.pid or None,
        },
        "databases": members,
        "snapshots": snapshots,
        "snapshot_health": snapshot_health,
        "incidents": incidents,
        **({"pending_restores": pending} if pending else {}),
        "config_backups": config_backup_summary(data_dir),
        **({} if secret_store is None else {"secrets": dict(secret_store)}),
    }


def _file_state(
    data_dir: Path, name: str, entry: MarkerEntry, spec: DatabaseSpec | None
) -> tuple[str, str | None, dict[str, Any]]:
    """Check a registered database that is not open here, without changing it."""
    path = canonical_database_path(data_dir, name)
    try:
        present = is_file_strict(path)
    except OSError as exc:
        return "unavailable", f"the database file cannot be read: {exc}", {}
    if not present:
        return "unavailable", missing_database_reason(name), {}
    try:
        with inspect_registered_database(
            data_dir,
            name,
            entry,
            application_id=spec.application_id if spec else None,
            connection_setup=spec.connection_setup if spec else None,
        ) as connection:
            if spec is None or spec.health is None:
                return "healthy", None, {}
            health: DatabaseHealth = spec.health(connection)
            return health.state, health.reason, dict(health.details)
    except DatabaseError as exc:
        return "unavailable", str(exc), {}
    except (sqlite3.Error, OSError) as exc:
        translated = classified_error(exc, "") if isinstance(exc, sqlite3.Error) else None
        if isinstance(translated, DatabaseUnavailableError) or isinstance(exc, OSError):
            return "unavailable", f"the database file cannot be read: {exc}", {}
        return "unavailable", f"the database file is damaged: {exc}", {}


@contextmanager
def inspect_registered_database(
    data_dir: Path,
    name: str,
    entry: MarkerEntry,
    *,
    application_id: int | None,
    connection_setup: Callable[[sqlite3.Connection], None] | None = None,
) -> Iterator[sqlite3.Connection]:
    """Read the marker member in one transaction without creating, evolving or restoring it."""
    path = canonical_database_path(data_dir, name)
    with closing(connect_tracked(path, readonly=True)) as db:
        if connection_setup is not None:
            connection_setup(db)
        db.execute("BEGIN")
        application = int(db.execute("PRAGMA application_id").fetchone()[0])
        generation = int(db.execute("PRAGMA user_version").fetchone()[0])
        identity = dict(db.execute("SELECT key, value FROM kernel_meta"))
        if (
            (application_id is not None and application != application_id)
            or identity.get("database_name") != name
            or identity.get("database_id") != entry.database_id
        ):
            raise DatabaseUnavailableError("the database file has another identity")
        if generation != entry.format_generation or identity.get("format_generation") != str(
            generation
        ):
            raise DatabaseUnavailableError(f"the database file is format generation {generation}")
        yield db
