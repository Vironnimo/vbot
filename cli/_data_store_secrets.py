"""Inspect and change the local Secret Store after resolving the server target."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any

from cli._data_store_local import (
    _LOCAL_ONLY_MESSAGE,
    _dump,
    _is_local_data_target,
    _json_list,
    _RunOffline,
)
from cli.server_management import (
    CommandResult,
    HealthProbeResult,
    ServerInstance,
)
from core.utils.errors import StorageError
from core.utils.file_status import is_dir_strict
from core.utils.server_control import offline_data_change

if TYPE_CHECKING:
    from core.storage import StorageManager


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


def _local_credentials(instance: ServerInstance, health: HealthProbeResult) -> CommandResult:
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


def _convert_credentials(instance: ServerInstance, run_offline: _RunOffline) -> CommandResult:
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

    return run_offline(
        instance,
        convert,
        action="conversion",
        subject="plaintext credential",
        done="converted the plaintext credentials",
    )


def _reset_store(
    instance: ServerInstance,
    server_status: Callable[[ServerInstance], dict[str, Any] | CommandResult | None],
    run_offline: _RunOffline,
) -> CommandResult:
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
    server = server_status(instance)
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

    return run_offline(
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
