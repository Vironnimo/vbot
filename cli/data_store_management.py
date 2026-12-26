"""Operational controls for the data directory's canonical databases, configuration
backups and Secret Store."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cli._data_store_backups import (
    _describe_restore,
    _restore_config_backup,
    _snapshot_path,
    _specs_by_name,
    _verify_restored,
)
from cli._data_store_backups import data_store_config_backup_list as data_store_config_backup_list
from cli._data_store_backups import data_store_config_backup_show as data_store_config_backup_show
from cli._data_store_local import (
    _LOCAL_ONLY_MESSAGE,
    _dump,
    _is_local_data_target,
    _json_list,
    _json_result,
)
from cli._data_store_local import data_store_compact as data_store_compact
from cli._data_store_secrets import (
    _change_credential_locally,
    _convert_credentials,
    _credential_name_problem,
    _credential_value_problem,
    _local_credentials,
    _reset_store,
)
from cli._data_store_secrets import data_store_secrets_status as data_store_secrets_status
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
from core.database import (
    DatabaseError,
    SnapshotRestore,
    UnregisteredDatabase,
    canonical_database_path,
    read_marker,
    read_verified_manifest,
    restore_data_snapshot,
    snapshot_summaries,
    snapshot_summary,
    unregister_database,
)
from core.utils.errors import StorageError
from core.utils.server_control import live_server_ports, offline_data_change

if TYPE_CHECKING:
    from core.storage import StorageManager


_FAILED_STATES = frozenset({"unavailable", "maintenance"})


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
    refusal = _server_claim_refusal(instance, health)
    return refusal if refusal is not None else health


def _server_claim_refusal(
    instance: ServerInstance, health: HealthProbeResult
) -> CommandResult | None:
    """A failed probe is inconclusive while another port may serve this data directory."""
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
        restored = restore(snapshot, check_only=False)
        _verify_restored(restored.databases, specs)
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
    return _restore_config_backup(instance, backup_id, paths, _change_while_stopped)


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
    return _local_credentials(instance, health)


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
    return _convert_credentials(instance, _change_while_stopped)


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
                + " unchanged: cannot safely convert. Run `vbot doctor config` for details."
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
    return _reset_store(instance, _server_secret_store, _change_while_stopped)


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
    return _server_claim_refusal(instance, health)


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


def _registered_ids(data_dir: Path) -> dict[str, str] | None:
    marker = read_marker(data_dir)
    if marker is None:
        return None
    return {name: entry.database_id for name, entry in marker.databases.items()}
