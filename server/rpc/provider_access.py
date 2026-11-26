"""Provider and connection helper functions for RPC handlers."""

from __future__ import annotations

from typing import Any, cast

from core.providers.accounts import Account, split_connection_id
from core.providers.auth_flow import DeviceFlowEngine
from core.utils.errors import ConfigError
from server.rpc.errors import (
    RPC_ERROR_DOMAIN,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_OAUTH_NOT_SUPPORTED,
    RpcError,
)

JsonObject = dict[str, Any]


def _provider_has_credentials(runtime: Any, provider_id: str) -> bool:
    return bool(runtime.has_provider_credentials(provider_id))


def _connection_has_credentials(runtime: Any, provider_id: str, connection_id: str) -> bool:
    return bool(runtime.provider_credentials.has_credentials(provider_id, connection_id))


def _connection_is_enabled(runtime: Any, provider_id: str, connection_id: str) -> bool:
    return bool(runtime.provider_credentials.is_connection_enabled(provider_id, connection_id))


def _connection_is_added(runtime: Any, provider_id: str, connection_id: str) -> bool:
    resolver = runtime.provider_credentials
    is_connection_added = getattr(resolver, "is_connection_added", None)
    if callable(is_connection_added):
        return bool(is_connection_added(provider_id, connection_id))
    return bool(resolver.has_credentials(provider_id, connection_id))


def _connection_is_usable(runtime: Any, provider_id: str, connection_id: str) -> bool:
    return bool(runtime.provider_credentials.is_usable(provider_id, connection_id))


def _connection_reachability(runtime: Any, connection_id: str) -> bool | None:
    """Last local-catalog probe outcome, or ``None`` when never probed."""

    reachability = getattr(runtime, "connection_reachability", None)
    if not callable(reachability):
        return None
    return cast("bool | None", reachability(connection_id))


def _connection_models_endpoint(connection: Any, provider: Any) -> str | None:
    """Return the Connection's effective catalog endpoint, or ``None`` when absent."""
    return getattr(connection, "models_endpoint", None) or getattr(
        provider, "models_endpoint", None
    )


def _oauth_device_connection(runtime: Any, provider_id: str, connection_id: str) -> Any:
    connection = _oauth_connection(runtime, provider_id, connection_id)
    oauth_config = getattr(connection, "oauth", None)
    if oauth_config is None or getattr(oauth_config, "flow", "") != "device":
        raise RpcError(
            RPC_ERROR_OAUTH_NOT_SUPPORTED,
            f"provider connection '{connection_id}' does not support OAuth Device Flow",
        )
    return connection


def _oauth_connection(runtime: Any, provider_id: str, connection_id: str) -> Any:
    connection = _provider_connection(runtime, provider_id, connection_id)
    if getattr(connection, "type", "") != "oauth":
        raise RpcError(
            RPC_ERROR_OAUTH_NOT_SUPPORTED,
            f"provider connection '{connection_id}' is not an OAuth connection",
        )
    return connection


def _api_key_connection(runtime: Any, provider_id: str, connection_id: str | None) -> Any:
    if connection_id is not None:
        connection = _provider_connection(runtime, provider_id, connection_id)
        if getattr(connection, "type", "") != "api_key":
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"provider connection '{connection_id}' is not an API key connection",
            )
        return connection

    provider = _provider(runtime, provider_id)
    connections = [
        connection
        for connection in provider.connections
        if getattr(connection, "type", "") == "api_key"
    ]
    if not connections:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"provider '{provider_id}' has no API key connection",
        )
    if len(connections) > 1:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"provider '{provider_id}' has multiple API key connections; pass connection_id",
        )
    return connections[0]


def _provider_connection(runtime: Any, provider_id: str, connection_id: str) -> Any:
    """Resolve a compositional ``provider:connection[:account]`` id to its connection."""

    provider = _provider(runtime, provider_id)
    local_connection_id, _account_id = split_connection_id(provider_id, connection_id)
    get_connection = getattr(provider, "get_connection", None)
    if callable(get_connection):
        return get_connection(local_connection_id)
    for connection in provider.connections:
        if getattr(connection, "id", "") == local_connection_id:
            return connection
    raise ConfigError(f"Unknown connection id '{connection_id}' for provider '{provider_id}'")


def _provider(runtime: Any, provider_id: str) -> Any:
    """Return the Provider, refusing an unknown id as a domain error."""

    try:
        return runtime.providers.get(provider_id)
    except KeyError as exc:
        raise RpcError(RPC_ERROR_DOMAIN, f"unknown provider: {provider_id}") from exc


def _runtime_token_store(runtime: Any) -> Any:
    return runtime.token_store


def _device_flow_engine(state: Any) -> DeviceFlowEngine:
    engine = getattr(state, "device_flow_engine", None)
    if engine is not None:
        return cast(DeviceFlowEngine, engine)
    engine = DeviceFlowEngine(_runtime_token_store(state.runtime))
    state.device_flow_engine = engine
    return engine


def _device_flow_active(engine: Any, account: Account) -> bool:
    if engine is None:
        return False
    return bool(engine.is_flow_active(account))


def _connection_accounts_response(
    runtime: Any,
    provider_id: str,
    connection: Any,
) -> list[JsonObject]:
    """Return the connection's account list as public payload entries."""

    accounts = runtime.provider_credentials.list_accounts(provider_id, connection.id)
    return [
        {
            "id": account.id,
            "usable": account.usable,
            "source": account.source,
            "credential_key": account.credential_key,
        }
        for account in accounts
    ]


def _connection_response(runtime: Any, provider_id: str, connection: Any) -> JsonObject:
    connection_id = f"{provider_id}:{connection.id}"
    response = {
        "id": connection_id,
        "provider_id": provider_id,
        "type": connection.type,
        "label": connection.label,
        "enabled": _connection_is_enabled(runtime, provider_id, connection_id),
        "usable": _connection_is_usable(runtime, provider_id, connection_id),
        "accounts": _connection_accounts_response(runtime, provider_id, connection),
    }
    if getattr(connection, "auto_refresh", False):
        response["reachable"] = _connection_reachability(runtime, connection_id)
    if getattr(connection, "type", "") in {"none", "external"}:
        response["added"] = _connection_is_added(runtime, provider_id, connection_id)
    if getattr(connection, "type", "") == "external":
        response.update(_external_connection_fields(runtime, provider_id, connection))
    return response


def _provider_settings_connection(runtime: Any, provider: Any, connection: Any) -> JsonObject:
    provider_id = provider.id
    connection_id = f"{provider_id}:{connection.id}"
    response = {
        "id": connection_id,
        "type": connection.type,
        "label": connection.label,
        "configured": _connection_has_credentials(runtime, provider_id, connection_id),
        "enabled": _connection_is_enabled(runtime, provider_id, connection_id),
        "usable": _connection_is_usable(runtime, provider_id, connection_id),
        "model_probe_available": bool(_connection_models_endpoint(connection, provider)),
        "accounts": _connection_accounts_response(runtime, provider_id, connection),
    }
    if getattr(connection, "auto_refresh", False):
        response["reachable"] = _connection_reachability(runtime, connection_id)
    if getattr(connection, "type", "") in {"none", "external"}:
        response["added"] = _connection_is_added(runtime, provider_id, connection_id)
    if getattr(connection, "type", "") == "external":
        response.update(_external_connection_fields(runtime, provider_id, connection))
    if getattr(connection, "type", "") == "api_key":
        response["credential_key"] = connection.auth.credential_key
    if getattr(connection, "type", "") == "oauth":
        oauth_config = getattr(connection, "oauth", None)
        response["connectable"] = bool(
            oauth_config is not None and getattr(oauth_config, "flow", "") == "device"
        )
    return response


def _external_connection_fields(runtime: Any, provider_id: str, connection: Any) -> JsonObject:
    return {
        "setup_command": connection.setup_command,
        "setup_url": connection.setup_url,
        "external_auth": runtime.external_connection_status(provider_id, connection.id),
    }
