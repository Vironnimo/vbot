"""Inspect and restore configuration backups and verify restored snapshot databases."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cli._data_store_local import (
    _LOCAL_ONLY_MESSAGE,
    _is_local_data_target,
    _json_list,
    _json_result,
    _RunOffline,
)
from cli.server_management import (
    CommandResult,
    ServerInstance,
)
from core.database import (
    ConfigRestore,
    DatabaseError,
    SnapshotRestore,
    describe_config_backup,
    open_database,
    reserve_config_backup,
    restore_config_backup,
    scan_config_backups,
    snapshot_root,
)

if TYPE_CHECKING:
    from core.database import DatabaseSpec


def data_store_config_backup_list(instance: ServerInstance) -> CommandResult:
    """List the configuration backups, newest first, from the local data directory."""
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    try:
        backups, unreadable = scan_config_backups(instance.data_dir)
    except DatabaseError as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance)
    items = []
    for index, backup in enumerate(backups):
        older = backups[index + 1] if index + 1 < len(backups) else None
        item = backup.summary()
        item["compared_to"] = older.backup_id if older else None
        item["changed"] = (
            sorted(
                path
                for path in backup.files.keys() | older.files.keys()
                if backup.files.get(path) != older.files.get(path)
            )
            if older
            else []
        )
        items.append(item)
    return _json_list(instance, "config_backups", items, {"unreadable_backup_ids": unreadable})


def data_store_config_backup_show(instance: ServerInstance, backup_id: str) -> CommandResult:
    """Show one configuration backup's files against the current ones."""
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    try:
        described = describe_config_backup(instance.data_dir, backup_id)
    except (ValueError, DatabaseError) as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance)
    return _json_result(instance, described)


def _restore_config_backup(
    instance: ServerInstance, backup_id: str, paths: list[str] | None, run_offline: _RunOffline
) -> CommandResult:
    def restore(*, check_only: bool) -> ConfigRestore:
        return restore_config_backup(
            instance.data_dir, backup_id, paths=paths, check_only=check_only
        )

    def refused(exc: Exception) -> CommandResult:
        return CommandResult(
            ok=False,
            message=f"configuration backup cannot be restored: {backup_id}: {exc}",
            instance=instance,
        )

    try:
        # The server backs up once more when it stops, and the retention after that
        # backup must not remove this one before it is restored.
        reservation = reserve_config_backup(instance.data_dir, backup_id)
    except (OSError, ValueError, DatabaseError) as exc:
        return refused(exc)
    with reservation:
        try:
            # Check before stopping the server: nothing changes yet.
            plan = restore(check_only=True)
        except (OSError, ValueError, DatabaseError) as exc:
            return refused(exc)
        # An unfinished restore, of this backup or of the one a restore of every file
        # replaces, still has to end, even with every file equal.
        if not (plan.restored or plan.interrupted or plan.replaced):
            return CommandResult(
                ok=True,
                message=f"nothing to restore from configuration backup {backup_id} ("
                + _describe_config_restore(plan)
                + ")",
                instance=instance,
                data=asdict(plan),
            )

        def apply() -> tuple[str, dict[str, Any]]:
            restored = restore(check_only=False)
            return _describe_config_restore(restored), asdict(restored)

        return run_offline(
            instance,
            apply,
            action="restore",
            subject=f"configuration backup {backup_id}",
            done=f"restored configuration backup {backup_id}",
        )


def _describe_config_restore(restored: ConfigRestore) -> str:
    parts = [
        f"{len(restored.restored)} restored"
        + (": " + ", ".join(restored.restored) if restored.restored else "")
    ]
    if restored.unchanged:
        parts.append(f"{len(restored.unchanged)} already equal")
    parts.extend(f"{path} left alone: {reason}" for path, reason in restored.skipped.items())
    if restored.created_after:
        parts.append("created after the backup and kept: " + ", ".join(restored.created_after))
    if restored.interrupted:
        parts.append("the interrupted restore of this backup is finished")
    if restored.replaced is not None:
        parts.append(
            f"it replaces the unfinished restore of configuration backup {restored.replaced}"
        )
    if restored.before_restore is not None:
        parts.append(f"configuration backup before this restore: {restored.before_restore}")
    if restored.created:
        parts.append(
            "new files that restoring the previous backup will keep: " + ", ".join(restored.created)
        )
    if restored.interrupted:
        parts.append(
            "restoring the previous backup keeps any files created by the interrupted restore"
        )
    return "; ".join(parts)


def _describe_restore(restored: SnapshotRestore) -> str:
    parts = list(restored.databases)
    if restored.documents is not None:
        documents = restored.documents
        described = (
            f"JSON documents: {len(documents.restored)} restored, {len(documents.removed)} removed"
            if documents.changed
            else "JSON documents: unchanged"
        )
        if documents.quarantine is not None:
            described += f"; replaced documents kept at {documents.quarantine}"
        parts.append(described)
    if restored.registered:
        parts.append("registered again: " + ", ".join(restored.registered))
    if restored.retired:
        parts.append("moved to quarantine: " + ", ".join(restored.retired))
    return "; ".join(parts)


def _verify_restored(restored: Iterable[str], specs: dict[str, DatabaseSpec]) -> None:
    """Open each restored database this vBot declares and exercise its read/write path."""
    for name in restored:
        spec = specs.get(name)
        if spec is None:
            continue
        database = open_database(spec)
        try:
            database.verify_read_write()
        finally:
            database.close()


def _specs_by_name(data_dir: Path, *, verify_search: bool = False) -> dict[str, DatabaseSpec]:
    from core.runtime.databases import canonical_database_specs

    return {
        spec.name: spec for spec in canonical_database_specs(data_dir, verify_search=verify_search)
    }


def _snapshot_path(instance: ServerInstance, snapshot_id: str) -> Path:
    if not snapshot_id or Path(snapshot_id).name != snapshot_id:
        raise ValueError("snapshot id must be a single directory name")
    return snapshot_root(instance.data_dir) / snapshot_id
