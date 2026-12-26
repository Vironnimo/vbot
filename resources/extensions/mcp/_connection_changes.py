"""Connection edits, credential ownership and rollback under the service's locks."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from types import EllipsisType
from typing import TYPE_CHECKING, Any

from core.secrets import credential_name_key
from core.storage import SettingsConflictError
from core.tools.tools import run_tool_worker

from .config import validate_connection

if TYPE_CHECKING:
    from .extension import MCPService


def _credential_names(config: dict[str, Any]) -> set[str]:
    """The credentials *config* references: variables, headers and an OAuth client secret."""
    names = {
        *config.get("credential_environment", {}).values(),
        *config.get("credential_headers", {}).values(),
    }
    if config.get("oauth_client_secret"):
        names.add(config["oauth_client_secret"])
    return names


async def save_connection(
    service: MCPService,
    value: dict[str, Any],
    *,
    replace: bool = True,
    credentials: dict[str, str | None] | None = None,
    base: dict[str, Any] | None | EllipsisType = ...,
) -> dict[str, Any]:
    config = validate_connection(value)
    if base is not ... and base is not None:
        base = validate_connection(base)
    identifier = config["id"]
    return await service._change_connection(
        identifier,
        lambda: _save_connection(
            service, config, replace=replace, credentials=credentials, base=base
        ),
    )


async def _save_connection(
    service: MCPService,
    config: dict[str, Any],
    *,
    replace: bool,
    credentials: dict[str, str | None] | None,
    base: dict[str, Any] | None | EllipsisType,
) -> dict[str, Any]:
    identifier = config["id"]
    async with service._lock:
        previous = service.connections.get(identifier)
        if base is not ... and previous != base:
            raise SettingsConflictError((f"MCP connection {identifier}",))
        if not replace and identifier in occupied_ids(service):
            raise ValueError(f"MCP connection {identifier} already exists")
        if previous is None and service.recovery is not None:
            # Removal persists first. A crash or failed purge can leave
            # old task records under an otherwise vacant connection id.
            await service.recovery.stop_connection(identifier, remove=True)
        # Import credentials belong to the admitted connection save.
        # A competing import that loses this id must leave them alone.
        if credentials:
            check_import_credentials(service, credentials)
        written: dict[str, str] = {}
        saving = False
        try:
            for name, secret in (credentials or {}).items():
                if secret:
                    # The write can commit before live publication fails.
                    written[name] = secret
                    if not await service._host().set_credential_async(name, secret, expected=""):
                        del written[name]
                        raise _import_credential_conflict(name)
            saving = True
            await service._store_connections({**service.connections, identifier: config})
        except BaseException:
            if written:
                await _rollback_import_credentials(service, written, check_saved=saving)
            raise
    runner = service.runners.get(identifier)
    if (
        runner is not None
        and previous is not None
        and _without_description(previous) == _without_description(config)
    ):
        # Only the description changed: republish it and keep the connection.
        runner.config = config
        service._publish(runner, runner.catalog or None, remembered=True)
    else:
        await service._stop(identifier)
        if previous is not None and _signs_in_elsewhere(previous, config):
            await service.management._forget_sign_in(identifier)
        # A disabled connection keeps its connection Tool, not ready.
        runner = service._runner(config)
        if config["enabled"]:
            runner.start()
    if service.recovery is not None:
        await service.recovery.resume(service.runners)
    service.api.logger.info("MCP connection configured (connection=%s)", identifier)
    return service.management._status(identifier)


def occupied_ids(service: MCPService) -> set[str]:
    rejected = service.store.rejected_ids if service.store is not None else set()
    return service.connections.keys() | rejected


def check_import_credentials(
    service: MCPService, generated: Iterable[str], *, references: Iterable[str] = ()
) -> None:
    """Only explicit references may share a credential."""
    used = _connection_credential_keys(service.connections.values())
    used.update(credential_name_key(name) for name in references)
    host = service._host()
    for name in generated:
        key = credential_name_key(name)
        if key in used or host.resolve_credential(name):
            raise _import_credential_conflict(name)
        used.add(key)


async def _rollback_import_credentials(
    service: MCPService, written: dict[str, str], *, check_saved: bool
) -> None:
    """Clear only newly written, unreferenced values after a failed import save."""
    records = service.connections
    if check_saved:
        # A worker may have committed before raising or propagating cancellation.
        # The durable references decide which credentials must be retained.
        assert service.store is not None
        try:
            records = await run_tool_worker(service.store.load)
        except Exception as error:
            service.api.logger.warning(
                "MCP import credentials kept: saved connections could not be checked "
                "(error_type=%s)",
                type(error).__name__,
            )
            return
    used = _connection_credential_keys(records.values())
    for name, secret in written.items():
        try:
            if credential_name_key(name) not in used:
                await service._host().set_credential_async(name, "", expected=secret)
        except Exception as error:
            service.api.logger.warning(
                "MCP unused import credential could not be cleared (error_type=%s)",
                type(error).__name__,
            )


async def mutate_connection(
    service: MCPService, operation: str, original: dict[str, Any]
) -> dict[str, Any]:
    identifier = original["id"]
    return await service._change_connection(
        identifier, lambda: _mutate_connection(service, operation, identifier)
    )


async def _mutate_connection(
    service: MCPService, operation: str, identifier: str
) -> dict[str, Any]:
    async with service._lock:
        config = copy.deepcopy(service._connection(identifier))
        records = dict(service.connections)
        if operation == "remove":
            records.pop(identifier)
        elif operation in {"enable", "disable"}:
            config["enabled"] = operation == "enable"
            records[identifier] = config
        await service._store_connections(records)
    if operation == "remove":
        # Closing can yield while the old Tools are still registered.
        # Publish the actual refusal before any concurrent call sees them.
        runner = service.runners.get(identifier)
        if runner is not None:
            service._publish(runner, runner.catalog or None, remembered=True)
        service.catalogs.forget(identifier)
        await service._stop(identifier)
        await service.management._forget_sign_in(identifier)
    elif operation == "disable":
        # Its Tools stay registered but not ready, so the Agent no longer
        # sees them and naming one says the connection is disabled.
        await service._replace_runner(identifier, config)
    else:
        runner = service._runner(config)
        # Disabling created this runner with the disabled configuration.
        runner.config = config
        # Republished, its Tools no longer say the connection is disabled.
        service._publish(runner, runner.catalog or None, remembered=True)
        runner.start()
    if service.recovery is not None:
        await service.recovery.resume(service.runners)
    service.api.logger.info(
        "MCP connection updated (connection=%s operation=%s)", identifier, operation
    )
    return (
        {"id": identifier, "removed": True}
        if operation == "remove"
        else service.management._status(identifier)
    )


def _connection_credential_keys(configs: Iterable[dict[str, Any]]) -> set[str]:
    return {credential_name_key(name) for config in configs for name in _credential_names(config)}


def _import_credential_conflict(name: str) -> ValueError:
    return ValueError(
        f"MCP import credential {name} is already in use; choose a different connection id"
    )


def _without_description(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if key != "description"}


def _signs_in_elsewhere(previous: dict[str, Any], config: dict[str, Any]) -> bool:
    """Whether a sign-in stored for *previous* no longer belongs to *config*."""
    return (
        not config.get("oauth")
        or any(previous.get(key) != config.get(key) for key in ("url", "oauth_client_id"))
        or (
            not config.get("oauth_client_id")
            and previous.get("oauth_client_metadata_url") != config.get("oauth_client_metadata_url")
        )
    )
