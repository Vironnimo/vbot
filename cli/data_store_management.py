"""Operational controls for the data directory's canonical databases, configuration
backups and Secret Store."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cli._pagination import list_result
from cli._server_target import is_loopback_target
from cli.rpc_client import RpcPayload, public_fields, rpc_call
from cli.server_management import (
    CommandResult,
    HealthProbeResult,
    ServerInstance,
    classify_server,
    probe_health,
    probe_health_patiently,
    start_server,
    stop_server,
)
from core.access.config import is_loopback_host
from core.database import (
    ConfigRestore,
    DatabaseError,
    SnapshotRestore,
    UnregisteredDatabase,
    canonical_database_path,
    describe_config_backup,
    open_database,
    read_marker,
    read_verified_manifest,
    reserve_config_backup,
    restore_config_backup,
    restore_data_snapshot,
    scan_config_backups,
    snapshot_root,
    snapshot_summaries,
    snapshot_summary,
    unregister_database,
)
from core.utils.errors import StorageError
from core.utils.file_status import is_dir_strict
from core.utils.server_control import live_server_ports, offline_data_change

if TYPE_CHECKING:
    from core.database import DatabaseSpec
    from core.storage import StorageManager

_LOCAL_ONLY_MESSAGE = (
    "This data-store command reads the local data directory. Run it on the "
    "server machine with a loopback target and the matching --data-dir."
)
_FAILED_STATES = frozenset({"unavailable", "maintenance"})


def _is_local_data_target(instance: ServerInstance) -> bool:
    """Allow explicit loopback hosts and wildcard binds probed on loopback, never DNS aliases."""

    # A wildcard bind (--host) connects on loopback. A wildcard in a
    # server URL names that origin directly and cannot select local data.
    return is_loopback_target(instance) and (
        is_loopback_host(instance.host) or instance.host in {"0.0.0.0", "::", "[::]"}
    )


def data_store_status(instance: ServerInstance, *, verify_search: bool = False) -> CommandResult:
    """Show data-store health from the running server, or read it locally when stopped."""
    payload = rpc_call(
        instance, "data_store.status", {"verify_search": True} if verify_search else {}
    )
    if payload.ok:
        return CommandResult(
            ok=payload.data.get("state") not in _FAILED_STATES,
            message=_dump(payload.data),
            data=payload.data,
            instance=instance,
        )
    if (
        payload.failure is None
        or payload.failure.request_state != "not_sent"
        or not _is_local_data_target(instance)
    ):
        return payload.to_command_result()
    health = probe_health(instance)
    if health.reachable:
        return payload.to_command_result()
    projection = local_data_store_status(instance.data_dir, verify_search=verify_search)
    return CommandResult(
        ok=projection["state"] not in _FAILED_STATES,
        message=_dump(projection),
        data=projection,
        instance=instance,
        health=health,
    )


def data_store_compact(instance: ServerInstance, name: str, confirm: bool) -> CommandResult:
    """Enable ongoing reclamation on the local, stopped Session database."""
    if not _is_local_data_target(instance):
        return CommandResult(
            ok=False,
            message="Run compaction on the server computer with the matching --data-dir.",
            instance=instance,
            refused=True,
        )
    if name != "sessions" or not confirm:
        return CommandResult(
            ok=False,
            message=(
                "To compact the offline Session database, run "
                "vbot data-store compact sessions --yes"
            ),
            instance=instance,
            refused=True,
        )
    from core.sessions import compact_session_database
    from core.sessions._space_reclaim import clear_update_compaction

    try:
        compacted = compact_session_database(instance.data_dir)
    except (OSError, ValueError, DatabaseError, StorageError) as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance)
    clear_update_compaction(instance.data_dir)
    if compacted.compacted:
        message = (
            f"Compacted sessions.db from {compacted.bytes_before:,} to "
            f"{compacted.bytes_after:,} bytes. Ongoing space reclamation is enabled."
        )
    else:
        message = "sessions.db has ongoing space reclamation enabled and no whole pages to reclaim."
    return CommandResult(
        ok=True, message=message, data={"database": name, **asdict(compacted)}, instance=instance
    )


def data_store_snapshot_create(instance: ServerInstance, reason: str) -> CommandResult:
    """Request a verified data snapshot of every canonical database from the server."""
    payload = rpc_call(instance, "data_store.snapshot_create", {"reason": reason})
    if not payload.ok:
        return payload.to_command_result()
    return _json_result(instance, payload.data)


def data_store_incident_acknowledge(instance: ServerInstance, incident_id: str) -> CommandResult:
    """Acknowledge exactly one currently visible recovery incident."""
    payload = rpc_call(instance, "data_store.incident_acknowledge", {"incident_id": incident_id})
    if not payload.ok:
        return payload.to_command_result()
    return _json_result(instance, payload.data)


def data_store_unregister(instance: ServerInstance, name: str, confirm: bool) -> CommandResult:
    """Release registered Extension database ``name`` whose Extension was removed.

    Its files move to quarantine and its registration is dropped, so data
    snapshots no longer wait for it; earlier snapshots keep their copy. The
    running server performs it and refuses while an Extension has the database
    open. When a loopback target is stopped and no server runs on the data
    directory, the local data directory is changed directly.
    """
    if not confirm:
        return CommandResult(
            ok=False,
            message="refusing to unregister a database without confirmation; re-run with --yes",
            instance=instance,
            refused=True,
        )
    payload = rpc_call(instance, "data_store.unregister", {"name": name})
    if payload.ok:
        return _json_result(instance, payload.data)
    health = _stopped_server_health(instance, payload)
    if isinstance(health, CommandResult):
        return health
    try:
        with offline_data_change(instance.data_dir):
            released = unregister_database(instance.data_dir, name)
    except (OSError, ValueError, DatabaseError) as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance, health=health)
    result = {"unregistered": _released_projection(released), "source": "local"}
    return CommandResult(
        ok=True,
        message=_dump(result),
        data=result,
        instance=instance,
        health=health,
    )


def _stopped_server_health(
    instance: ServerInstance, payload: RpcPayload
) -> HealthProbeResult | CommandResult:
    """After ``payload`` failed: the health of a stopped loopback target, or why not local.

    A local change is allowed only when the target is a loopback address that
    does not answer and no other server runs on its data directory; otherwise
    the result is the server's error or a refusal.
    """
    if (
        payload.failure is None
        or payload.failure.request_state != "not_sent"
        or not _is_local_data_target(instance)
    ):
        return payload.to_command_result()
    health = probe_health(instance)
    if health.reachable:
        return payload.to_command_result()
    try:
        ports = live_server_ports(instance.data_dir)
    except OSError as exc:
        return CommandResult(
            ok=False,
            message=f"the servers running on the data directory could not be checked ({exc})",
            instance=instance,
            health=health,
        )
    if ports:
        return CommandResult(
            ok=False,
            message=(
                "a vBot server is running on the data directory (port "
                + ", ".join(str(port) for port in ports)
                + "); run the command against that server"
            ),
            instance=instance,
            health=health,
            refused=True,
        )
    return health


def _released_projection(released: UnregisteredDatabase) -> dict[str, Any]:
    return {
        "name": released.name,
        "database_id": released.database_id,
        "quarantine": None if released.quarantine is None else released.quarantine.as_posix(),
    }


def data_store_snapshot_list(instance: ServerInstance) -> CommandResult:
    """List verified data snapshots without opening any database."""
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    try:
        summaries = snapshot_summaries(
            instance.data_dir,
            specs=_specs_by_name(instance.data_dir),
            expected=_registered_ids(instance.data_dir),
        )
    except DatabaseError as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance)
    return _json_list(instance, "snapshots", summaries)


def data_store_snapshot_verify(instance: ServerInstance, snapshot_id: str) -> CommandResult:
    """Verify every database member and JSON document of one data snapshot."""
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    try:
        snapshot = _snapshot_path(instance, snapshot_id)
        manifest = read_verified_manifest(
            instance.data_dir,
            snapshot,
            specs=_specs_by_name(instance.data_dir),
            expected=_registered_ids(instance.data_dir),
        )
    except (ValueError, DatabaseError) as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance)
    if manifest is None:
        return CommandResult(
            ok=False,
            message=f"snapshot is missing or failed verification: {snapshot_id}",
            instance=instance,
        )
    return _json_result(instance, snapshot_summary(manifest))


def data_store_snapshot_restore(
    instance: ServerInstance,
    snapshot_id: str,
    confirm: bool,
    databases: Iterable[str] = (),
    *,
    documents: bool = False,
    complete: bool = False,
) -> CommandResult:
    """Restore parts of one verified data snapshot while the exact target is stopped.

    Every database is restored unless ``databases`` names some or only
    ``documents`` is selected. ``documents`` restores the JSON document set as
    one unit. ``complete`` restores every database and the documents and
    moves databases registered after the snapshot to quarantine. A server that
    was running, busy or answering, is stopped first and started again afterwards.
    """
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    selected_databases = sorted(set(databases))
    if complete and (selected_databases or documents):
        return CommandResult(
            ok=False,
            message="--all restores the complete snapshot; do not combine it with "
            "--database or --documents",
            instance=instance,
            refused=True,
        )
    if not confirm:
        return CommandResult(
            ok=False,
            message="refusing data-store restore without confirmation; re-run with --yes",
            instance=instance,
            refused=True,
        )
    # No selector restores every database; --documents alone restores no database.
    names = selected_databases if selected_databases or documents else None
    specs = _specs_by_name(instance.data_dir)

    def restore(snapshot: Path, *, check_only: bool) -> SnapshotRestore:
        return restore_data_snapshot(
            instance.data_dir,
            snapshot,
            specs=specs.values(),
            names=names,
            documents=documents or complete,
            retire_unlisted=complete,
            check_only=check_only,
        )

    def restore_and_verify(snapshot: Path) -> SnapshotRestore:
        restored = restore(snapshot, check_only=False)
        _verify_restored(restored.databases, specs)
        return restored

    try:
        snapshot = _snapshot_path(instance, snapshot_id)
        # Check before stopping the server: nothing changes yet.
        restore(snapshot, check_only=True)
    except (OSError, ValueError, DatabaseError) as exc:
        return CommandResult(
            ok=False,
            message=f"snapshot cannot be restored: {snapshot_id}: {exc}",
            instance=instance,
        )

    def apply() -> tuple[str, dict[str, Any]]:
        restored = restore_and_verify(snapshot)
        details = asdict(restored)
        if restored.documents and restored.documents.quarantine is not None:
            details["documents"]["quarantine"] = restored.documents.quarantine.as_posix()
        return _describe_restore(restored), details

    return _change_while_stopped(
        instance,
        apply,
        action="restore",
        subject=f"data snapshot {snapshot_id}",
        done=f"restored data snapshot {snapshot_id}",
    )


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


def data_store_config_backup_restore(
    instance: ServerInstance,
    backup_id: str,
    confirm: bool,
    files: Iterable[str] = (),
    *,
    complete: bool = False,
) -> CommandResult:
    """Restore files of one configuration backup while the exact target is stopped.

    ``files`` names the files to restore; ``complete`` restores every file of the
    backup. Files created after the backup and files whose folder no longer exists
    or is reached through a link stay as they are. The state before the restore is backed up first.
    """
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    selected = sorted(set(files))
    if complete == bool(selected):
        return CommandResult(
            ok=False,
            message="name the files to restore with --file, or restore every file with --all",
            instance=instance,
            refused=True,
        )
    if not confirm:
        return CommandResult(
            ok=False,
            message="refusing data-store restore without confirmation; re-run with --yes",
            instance=instance,
            refused=True,
        )
    paths = None if complete else selected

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

        return _change_while_stopped(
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
    elif restored.interrupted:
        parts.append(
            "restoring the previous backup keeps any files created by the interrupted restore"
        )
    return "; ".join(parts)


def data_store_secrets_status(instance: ServerInstance) -> CommandResult:
    """Show the Secret Store's state and ignored plaintext credential files; never a value."""
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    from core.secrets import SecretStore, secret_store_health

    projection = secret_store_health(SecretStore(instance.data_dir))
    projection["data_dir"] = instance.data_dir.as_posix()
    return CommandResult(
        ok=projection["state"] != "unavailable",
        message=_dump(projection),
        data=projection,
        instance=instance,
    )


def data_store_secrets_list(instance: ServerInstance) -> CommandResult:
    """List the stored credential names with their state and source; never a value.

    The running server answers with the source its Runtime resolves (its process
    environment first). When a loopback target is stopped and no server runs on
    the data directory, the store is read directly: ``source`` then names only
    the store (``data_dir`` or ``null``), since the server's environment is unknown.
    """
    payload = rpc_call(instance, "secrets.list", {})
    if payload.ok:
        credentials = payload.data.get("credentials")
        if not isinstance(credentials, list):
            return CommandResult(False, "RPC result missing credentials list", instance)
        public = [
            public_fields(row, "name", "configured", "source", "damaged")
            for row in credentials
            if isinstance(row, Mapping)
        ]
        return _json_list(
            instance, "credentials", public, public_fields(payload.data, "state", "reason")
        )
    health = _stopped_server_health(instance, payload)
    if isinstance(health, CommandResult):
        return health
    from core.secrets import CREDENTIALS, SecretStore

    store = SecretStore(instance.data_dir)
    status = store.status()
    values = store.entries(CREDENTIALS)
    damaged = {
        entry.partition("/")[2] for entry in status.damaged if entry.startswith(f"{CREDENTIALS}/")
    }
    credentials = [
        {
            "name": name,
            "configured": bool(values.get(name, "").strip()),
            "source": "data_dir" if name in values else None,
            "damaged": name in damaged,
        }
        for name in store.entry_names(CREDENTIALS)
    ]
    result = _json_list(
        instance,
        "credentials",
        credentials,
        {"state": status.state, "reason": status.reason, "local": True},
    )
    return replace(result, ok=result.ok and status.state != "unavailable", health=health)


def _json_list(
    instance: ServerInstance, key: str, items: list[Any], context: Mapping[str, Any] | None = None
) -> CommandResult:
    def project(page: list[Any]) -> dict[str, Any]:
        return {**(context or {}), key: page}

    return list_result(
        instance, items, lambda page: _dump(project(page)), project=project, json_text=True
    )


def data_store_secrets_set(instance: ServerInstance, name: str, value: str) -> CommandResult:
    """Store ``value`` as the credential ``name``; the value never appears in output.

    The running server stores it and reloads its credentials. When a loopback
    target is stopped and no server runs on the data directory, the Secret
    Store is written directly and the next start loads it.
    """
    problem = _credential_name_problem(name) or _credential_value_problem(value)
    if problem is not None:
        return CommandResult(
            ok=False, refused=True, message=f"{problem}; nothing was changed", instance=instance
        )
    payload = rpc_call(instance, "secrets.set", {"name": name, "value": value})
    if payload.ok:
        return _json_result(
            instance, public_fields(payload.data, "name", "configured", "source", "changed")
        )
    health = _stopped_server_health(instance, payload)
    if isinstance(health, CommandResult):
        return health

    def write(storage: StorageManager) -> dict[str, Any]:
        return {"name": name, "changed": storage.set_data_dir_credential(name, value)}

    return _change_credential_locally(instance, health, write)


def data_store_secrets_unset(instance: ServerInstance, name: str) -> CommandResult:
    """Remove the stored credential ``name``; a process-environment value stays.

    Like ``set``, through the running server or, while none runs, directly.
    """
    problem = _credential_name_problem(name)
    if problem is not None:
        return CommandResult(
            ok=False, refused=True, message=f"{problem}; nothing was changed", instance=instance
        )
    payload = rpc_call(instance, "secrets.unset", {"name": name})
    if payload.ok:
        return _json_result(
            instance, public_fields(payload.data, "name", "configured", "source", "removed")
        )
    health = _stopped_server_health(instance, payload)
    if isinstance(health, CommandResult):
        return health

    def remove(storage: StorageManager) -> dict[str, Any]:
        return {"name": name, "removed": storage.remove_data_dir_credential(name)}

    return _change_credential_locally(instance, health, remove)


def _change_credential_locally(
    instance: ServerInstance,
    health: HealthProbeResult,
    change: Callable[[StorageManager], dict[str, Any]],
) -> CommandResult:
    from core.storage import StorageManager

    try:
        if not is_dir_strict(instance.data_dir):
            return CommandResult(
                ok=False,
                message=f"data directory not found at {instance.data_dir.as_posix()}",
                instance=instance,
                health=health,
            )
        with offline_data_change(instance.data_dir):
            result = change(StorageManager(instance.data_dir))
    except (OSError, StorageError) as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance, health=health)
    result["local"] = True
    return CommandResult(
        ok=True, message=_dump(result), data=result, instance=instance, health=health
    )


def _credential_name_problem(name: str) -> str | None:
    """Why ``name`` is no credential name; never repeats it (it may be a pasted value)."""
    from core.storage.storage import ENV_KEY_PATTERN

    if len(name) > 200 or ENV_KEY_PATTERN.fullmatch(name) is None:
        return (
            "a credential name is an environment variable name: letters, digits and "
            "underscores, not starting with a digit, at most 200 characters"
        )
    return None


def _credential_value_problem(value: str) -> str | None:
    if not value:
        return "no value was given"
    if "\n" in value or "\r" in value:
        return "the value must be a single line"
    return None


def data_store_secrets_convert(instance: ServerInstance, confirm: bool) -> CommandResult:
    """Import the plaintext credential files into the Secret Store, then delete them.

    The import is verified by reading the store back before any file is
    deleted, and a file that does not match the store stays. The exact target
    is stopped meanwhile and started again if it ran, so it loads the result.
    """
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    if not confirm:
        return CommandResult(
            ok=False,
            message=(
                "refusing to convert the plaintext credentials without confirmation; the "
                "server is stopped meanwhile; re-run with --yes"
            ),
            instance=instance,
            refused=True,
        )
    from core.secrets import (
        SecretStore,
        import_plaintext_credentials,
        plaintext_credential_files,
        retire_plaintext_credentials,
    )

    store = SecretStore(instance.data_dir)
    try:
        # Check before stopping the server: nothing changes yet.
        files = plaintext_credential_files(instance.data_dir)
        status = store.status()
        record = store.import_record()
    except (OSError, StorageError) as exc:
        return CommandResult(
            ok=False, message=f"the credentials cannot be converted: {exc}", instance=instance
        )
    if not files and record is None:
        return CommandResult(
            ok=True,
            message="no plaintext credential files; nothing to convert",
            data={"changed": False},
            instance=instance,
        )
    if status.state == "unavailable":
        return CommandResult(
            ok=False,
            message=(
                f"the Secret Store is unavailable ({status.reason}); restore its key, or start "
                "a new store with `vbot data-store secrets reset --yes` and convert again"
            ),
            instance=instance,
        )

    def convert() -> tuple[str, dict[str, Any]]:
        # An explicit import never removes an entry; only a pending update's does.
        imported = import_plaintext_credentials(store, remove_missing=False)
        retired = retire_plaintext_credentials(store)
        parts: list[str] = []
        if imported is not None:
            parts.append(
                f"imported {len(imported.credentials)} credentials and "
                f"{len(imported.oauth_tokens)} OAuth logins"
            )
            # Line numbers only: the text of such a line may be a pasted secret.
            parts.extend(
                f"{item} left out: {reason}" for item, reason in sorted(imported.skipped.items())
            )
            if imported.conflicts:
                parts.append(
                    "kept the Secret Store's own values of "
                    + ", ".join(imported.conflicts)
                    + " (the files hold others)"
                )
        if retired is not None:
            if retired.deleted:
                parts.append("deleted " + ", ".join(retired.deleted))
            parts.extend(f"{path} kept: {reason}" for path, reason in sorted(retired.kept.items()))
            counts = (
                (
                    retired.backup_entries,
                    "configuration-backup entry",
                    "configuration-backup entries",
                ),
                (retired.snapshot_copies, "data-snapshot copy", "data-snapshot copies"),
                (retired.quarantine_copies, "quarantined copy", "quarantined copies"),
            )
            purged = [
                f"{count} {singular if count == 1 else plural}"
                for count, singular, plural in counts
                if count
            ]
            if purged:
                parts.append("purged " + ", ".join(purged))
            if retired.incomplete_purge_sources:
                sources = ", ".join(
                    source.replace("_", " ") for source in retired.incomplete_purge_sources
                )
                parts.append(
                    f"plaintext credential copy cleanup was incomplete for {sources}. "
                    "vBot retries on normal server startup"
                )
        return "; ".join(parts) or "nothing changed", {
            "imported": asdict(imported) if imported is not None else None,
            "retired": asdict(retired) if retired is not None else None,
        }

    return _change_while_stopped(
        instance,
        convert,
        action="conversion",
        subject="plaintext credential",
        done="converted the plaintext credentials",
    )


def data_store_convert(instance: ServerInstance, confirm: bool) -> CommandResult:
    """Convert the documents an older vBot wrote to the current format.

    These include Project configurations of format versions 1 through 3, live and
    archived (``core/projects/conversion.py``). The application updater converts
    them in its verification start; this serves data directories it does not
    update, such as a checkout's. The exact target is stopped meanwhile and
    started again if it ran.
    """
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    if not confirm:
        return CommandResult(
            ok=False,
            message=(
                "refusing to convert the data directory without confirmation; the server is "
                "stopped meanwhile; re-run with --yes"
            ),
            instance=instance,
            refused=True,
        )
    from core.archive import archived_projects_need_conversion, convert_archived_projects
    from core.automation.conversion import (
        convert_automation_documents,
        pending_automation_documents,
    )
    from core.database import create_data_snapshot
    from core.database.config_backups import capture_config_backup
    from core.projects.conversion import convert_project_documents, pending_project_documents
    from core.sessions import SessionArchiveLedger
    from core.sessions.store import SessionStore
    from core.utils.file_status import exists_strict

    data_dir = instance.data_dir
    try:
        # Check before stopping the server: nothing changes yet.
        pending = (
            pending_automation_documents(data_dir)
            or bool(pending_project_documents(data_dir))
            or archived_projects_need_conversion(data_dir)
        )
    except (OSError, ValueError) as exc:
        return CommandResult(
            ok=False, message=f"the data directory cannot be checked: {exc}", instance=instance
        )
    if not pending:
        return CommandResult(
            ok=True,
            message="every document has the current format; nothing to convert",
            data={"changed": False},
            instance=instance,
        )

    def convert() -> tuple[str, dict[str, Any]]:
        automation = pending_automation_documents(data_dir)
        if automation:
            marker = read_marker(data_dir)
            if marker is not None and marker.databases:
                if (
                    create_data_snapshot(
                        data_dir, reason="automation conversion", reuse_unchanged=True
                    )
                    is None
                ):
                    raise ValueError("Could not snapshot the data directory before conversion")
            else:
                capture_config_backup(data_dir, reason="automation conversion")
        live = convert_project_documents(data_dir)
        archived: tuple[str, ...] = ()
        sessions_path = canonical_database_path(data_dir, "sessions")
        if exists_strict(sessions_path):
            store = SessionStore(sessions_path)
            try:
                if automation:
                    convert_automation_documents(data_dir, sessions=store)
                archived = convert_archived_projects(data_dir, SessionArchiveLedger(store))
            finally:
                store.close()
        elif automation:
            convert_automation_documents(data_dir)
        parts: list[str] = []
        if automation:
            parts.append("converted the automation catalog")
        if live.converted:
            parts.append("converted " + ", ".join(live.converted))
        if archived:
            parts.append(f"converted {len(archived)} archived Projects")
        if live.invalid:
            parts.append(
                "left "
                + ", ".join(live.invalid)
                + " unchanged: not readable as JSON; `vbot doctor config` names the problem"
            )
        return "; ".join(parts) or "nothing changed", {
            "automation_converted": bool(automation),
            "projects_converted": live.converted,
            "archived_projects_converted": archived,
            "invalid": live.invalid,
        }

    return _change_while_stopped(
        instance,
        convert,
        action="conversion",
        subject="data directory",
        done="converted the data directory",
    )


def data_store_secrets_reset(instance: ServerInstance, confirm: bool) -> CommandResult:
    """Replace an unavailable Secret Store with a new empty one.

    The old store moves to quarantine, never deleted: restoring its key file
    (Linux) or the Windows account it belongs to makes it readable again. Only
    a store this command cannot open is replaced, and while a server runs on
    the data directory only one that server cannot open either and whose new
    key it would find: the key lookup depends on the environment and account
    of the process.
    """
    if not _is_local_data_target(instance):
        return CommandResult(ok=False, message=_LOCAL_ONLY_MESSAGE, instance=instance, refused=True)
    if not confirm:
        return CommandResult(
            ok=False,
            message=(
                "refusing to replace the Secret Store without confirmation: every stored "
                "credential and OAuth login must then be entered again; re-run with --yes"
            ),
            instance=instance,
            refused=True,
        )
    from core.secrets import SecretStore

    store = SecretStore(instance.data_dir)
    status = store.status()
    searched = _key_lookup(status.key_locations, status.new_key_location)
    if status.state != "unavailable":
        return CommandResult(
            ok=False,
            message=(
                f"the Secret Store is {status.state}; reset only replaces a store whose key "
                f"is lost or wrong (this command {searched})"
            ),
            instance=instance,
        )
    server = _server_secret_store(instance)
    if isinstance(server, CommandResult):
        return server
    if server is not None:
        server_searched = _key_lookup(
            server.get("key_locations") or (), server.get("new_key_location")
        )
        if server.get("state") != "unavailable":
            return CommandResult(
                ok=False,
                message=(
                    f"the running server reports the Secret Store {server.get('state')}, but "
                    f"this command cannot open it ({status.reason}); nothing was changed. "
                    f"The server {server_searched}; this command {searched}. Run the command "
                    "with the server's environment and account (VBOT_SECRET_KEY_FILE, HOME)"
                ),
                instance=instance,
            )
        if server.get("new_key_location") != status.new_key_location:
            return CommandResult(
                ok=False,
                message=(
                    "the running server would not find the key this command creates; nothing "
                    f"was changed. The server {server_searched}; this command {searched}. "
                    "Run the command with the server's environment and account "
                    "(VBOT_SECRET_KEY_FILE, HOME)"
                ),
                instance=instance,
            )

    def reset() -> tuple[str, dict[str, Any]]:
        replaced = store.reset()
        kept = (
            "the old store was already gone"
            if replaced.quarantine is None
            else f"the old store is kept at {replaced.quarantine.as_posix()} and opens "
            f"again with its key (searched: {', '.join(status.key_locations)})"
        )
        return (
            f"{kept}; the new key is at {replaced.status.key_location}; enter the "
            "credentials and OAuth logins again",
            {
                "quarantine": replaced.quarantine.as_posix() if replaced.quarantine else None,
                "key_location": replaced.status.key_location,
            },
        )

    return _change_while_stopped(
        instance,
        reset,
        action="reset",
        subject="Secret Store",
        done="started a new empty Secret Store",
    )


def _key_lookup(locations: Iterable[str], new_location: object) -> str:
    """Where a process searches a store's key and creates a new one, for refusals."""
    searched = ", ".join(str(location) for location in locations) or "nothing"
    return f"searches {searched} and creates a new key at {new_location}"


def _server_secret_store(instance: ServerInstance) -> dict[str, Any] | CommandResult | None:
    """The running server's Secret Store status, ``None`` when no server runs, or a refusal."""
    payload = rpc_call(instance, "data_store.status", {})
    if payload.ok:
        data = payload.data if isinstance(payload.data, Mapping) else {}
        secrets = data.get("secrets")
        if isinstance(secrets, dict):
            return secrets
        return CommandResult(
            ok=False,
            message="the running server reports no Secret Store status; nothing was changed",
            instance=instance,
        )
    health = probe_health(instance)
    if health.reachable:
        return CommandResult(
            ok=False,
            message=(
                "the running server did not report its Secret Store status "
                f"({payload.to_command_result().message}); a reset is refused while it runs"
            ),
            instance=instance,
            health=health,
            failure=payload.failure,
        )
    try:
        ports = live_server_ports(instance.data_dir)
    except OSError as exc:
        return CommandResult(
            ok=False,
            message=f"the servers running on the data directory could not be checked ({exc})",
            instance=instance,
            health=health,
        )
    if ports:
        return CommandResult(
            ok=False,
            message=(
                "a vBot server is running on the data directory (port "
                + ", ".join(str(port) for port in ports)
                + "); run the command against that server"
            ),
            instance=instance,
            health=health,
            refused=True,
        )
    return None


def _change_while_stopped(
    instance: ServerInstance,
    change: Callable[[], tuple[str, dict[str, Any]]],
    *,
    action: str,
    subject: str,
    done: str,
) -> CommandResult:
    """Run ``change`` while the exact target is stopped; start it again if it ran.

    ``change`` changes the data directory and describes what it changed. A
    server that was running, busy or answering, is stopped first and started
    again only after the change succeeded. ``action`` names the change in
    refusals, ``subject`` what it acts on, and ``done`` the success.
    """
    health = probe_health_patiently(instance)
    state = classify_server(instance, health=health)
    if state == "foreign":
        return CommandResult(
            ok=False,
            message=(
                f"refusing data-store {action} because another process or a vBot server of "
                f"another data directory holds {instance.host}:{instance.port}"
            ),
            instance=instance,
            health=health,
            refused=True,
        )
    # A busy server runs as well: it is stopped like an answering one and started
    # again afterwards, never left stopped as if it had not been running.
    was_running = state != "absent"
    stop, start = _lifecycle(instance)
    # A closed listener can still belong to a Runtime draining its databases.
    # The lifecycle owner also waits for that exact control-record process.
    stopped = stop()
    if not stopped.ok or classify_server(instance) != "absent":
        return CommandResult(
            ok=False,
            message=f"could not stop and verify the exact vBot target: {stopped.message}",
            instance=instance,
            health=stopped.health,
        )
    try:
        with offline_data_change(instance.data_dir):
            described, details = change()
    except (OSError, ValueError, DatabaseError, StorageError) as exc:
        # The server stays stopped: the data directory may be part-way changed.
        return CommandResult(
            ok=False,
            message=f"{subject} {action} failed: {exc}",
            instance=instance,
            health=health,
            data={
                "change_status": "unknown",
                "server_was_running": was_running,
                "restart_status": "not_attempted",
            },
        )
    restarted: CommandResult | None = None
    if was_running:
        restarted = start()
        if not restarted.ok:
            return CommandResult(
                ok=False,
                message=(
                    f"{done}, but restoring the prior server state failed: {restarted.message}"
                ),
                instance=instance,
                health=restarted.health,
                failure=restarted.failure,
                data={
                    **details,
                    "change_status": "completed",
                    "server_was_running": True,
                    "restart_status": "failed",
                },
            )
    return CommandResult(
        ok=True,
        message=(
            f"{done} ({described})" + (" and restarted the server" if restarted is not None else "")
        ),
        instance=instance,
        health=health,
        data={
            **details,
            "change_status": "completed",
            "server_was_running": was_running,
            "restart_status": "completed" if was_running else "not_needed",
        },
    )


def _lifecycle(
    instance: ServerInstance,
) -> tuple[Callable[[], CommandResult], Callable[[], CommandResult]]:
    """Stop and start *instance* the way its owner does.

    A packaged installation's refusal, such as another application operation
    holding its lock, is a failed result, so the caller can report what the change
    already did and how the server was left.
    """
    from cli.application import processes
    from cli.application.state import ApplicationError, exclusive

    install = processes.owning_installation(instance)
    if install is None:
        return (lambda: stop_server(instance)), (lambda: start_server(instance))

    def locked(action: Callable[[], CommandResult]) -> CommandResult:
        try:
            with exclusive(install.root):
                return action()
        except ApplicationError as exc:
            return CommandResult(ok=False, message=str(exc), instance=instance)

    def stop() -> CommandResult:
        return locked(lambda: processes.stop(install))

    def start() -> CommandResult:
        return locked(lambda: processes.start(install))

    return stop, start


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


def local_data_store_status(data_dir: Path, *, verify_search: bool = False) -> dict[str, Any]:
    """The data-store status read from *data_dir* itself, for a stopped server."""
    projection = _local_status(data_dir, verify_search=verify_search)
    projection["source"] = "local"
    projection["data_dir"] = data_dir.as_posix()
    return projection


def _local_status(data_dir: Path, *, verify_search: bool = False) -> dict[str, Any]:
    from core.database import data_store_status as read_status
    from core.secrets import SecretStore, secret_store_health

    specs = _specs_by_name(data_dir, verify_search=verify_search)
    return read_status(
        data_dir,
        specs=specs.values(),
        secret_store=secret_store_health(SecretStore(data_dir)),
    )


def _specs_by_name(data_dir: Path, *, verify_search: bool = False) -> dict[str, DatabaseSpec]:
    from core.runtime.databases import canonical_database_specs

    return {
        spec.name: spec for spec in canonical_database_specs(data_dir, verify_search=verify_search)
    }


def _registered_ids(data_dir: Path) -> dict[str, str] | None:
    marker = read_marker(data_dir)
    if marker is None:
        return None
    return {name: entry.database_id for name, entry in marker.databases.items()}


def _snapshot_path(instance: ServerInstance, snapshot_id: str) -> Path:
    if not snapshot_id or Path(snapshot_id).name != snapshot_id:
        raise ValueError("snapshot id must be a single directory name")
    return snapshot_root(instance.data_dir) / snapshot_id


def _json_result(instance: ServerInstance, data: Any) -> CommandResult:
    return CommandResult(ok=True, message=_dump(data), data=data, instance=instance)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
