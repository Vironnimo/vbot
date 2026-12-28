"""Provider management RPC commands for the vBot CLI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from difflib import get_close_matches
from typing import Any

from cli._pagination import list_result
from cli._progress import Status, status_line
from cli._provider_custom import provider_custom_delete as provider_custom_delete
from cli._provider_custom import provider_custom_list as provider_custom_list
from cli._provider_custom import provider_custom_save as provider_custom_save
from cli._provider_custom import provider_custom_show as provider_custom_show
from cli._provider_usage import provider_usage as provider_usage
from cli._provider_usage import provider_usage_history as provider_usage_history
from cli._provider_usage import provider_usage_history_clear as provider_usage_history_clear
from cli.formatting import bool_text, inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.model_management import model_refresh
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_LOGIN_REQUIRED = {"logged_out", "expired", "auth_rejected"}
_EXTERNAL_LOGIN_FIELDS = ("status", "connected", "message", "login_expires_at", "login_command")


def _public_connection(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    result = public_fields(
        row,
        "id",
        "connection_id",
        "provider_id",
        "type",
        "label",
        "added",
        "enabled",
        "configured",
        "usable",
        "reachable",
        "flow_active",
        "flow_succeeded",
        "account",
        "setup_command",
        "setup_url",
        *_EXTERNAL_LOGIN_FIELDS,
    )
    if isinstance(auth := row.get("external_auth"), Mapping):
        result["external_auth"] = public_fields(auth, *_EXTERNAL_LOGIN_FIELDS)
    if isinstance(accounts := row.get("accounts"), list):
        result["accounts"] = [
            public_fields(account, "id", "usable", "source")
            for account in accounts
            if isinstance(account, Mapping)
        ]
    return result


def _connections(instance: ServerInstance) -> list[Any] | CommandResult:
    payload = _rpc_call(instance, "connection.list", {})
    if not payload.ok:
        return payload.to_command_result()
    connections = payload.data.get("connections")
    if not isinstance(connections, list):
        return CommandResult(
            ok=False,
            message="RPC result missing connections list",
            instance=instance,
        )
    return connections


def provider_list(instance: ServerInstance, *, details: bool = False) -> CommandResult:
    """Return formatted provider connection output from `connection.list` RPC."""

    connections = _connections(instance)
    if isinstance(connections, CommandResult):
        return connections
    return list_result(
        instance,
        connections,
        lambda page: _format_connection_rows(page, details=details),
        project=lambda page: {"connections": [_public_connection(row) for row in page]},
    )


def provider_status(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str | None = None,
) -> CommandResult:
    """Return filtered provider connection status from `connection.list` RPC."""

    connections = _connections(instance)
    if isinstance(connections, CommandResult):
        return connections

    filtered_connections = _filter_connections(connections, provider_id, connection_id)
    if not filtered_connections:
        target = connection_id if connection_id is not None else provider_id
        return CommandResult(
            ok=False,
            message=_format_status_not_found(target, connection_id, connections),
            instance=instance,
        )
    return list_result(
        instance,
        filtered_connections,
        _format_connection_rows,
        project=lambda page: {"connections": [_public_connection(item) for item in page]},
    )


def provider_routes(instance: ServerInstance, provider: str, model: str | None) -> CommandResult:
    params = {"provider_id": provider}
    if model is not None:
        native = model.partition("::")[0]
        # OpenRouter itself is also the author of native slugs such as openrouter/auto.
        prefix, _, remainder = native.partition("/")
        params["model_id"] = remainder if prefix == provider and "/" in remainder else native
    payload = _rpc_call(instance, "provider.routing_options", params)
    if not payload.ok:
        return payload.to_command_result()
    options = payload.data.get("providers")
    if not isinstance(options, list):
        return CommandResult(
            ok=False, message="The server did not return a routing catalog.", instance=instance
        )
    scope = f"{provider}/{params['model_id']}" if model is not None else provider
    rows = [
        {key: item[key] for key in ("slug", "name") if key in item}
        for item in options
        if isinstance(item, Mapping)
    ]
    return list_result(instance, rows, lambda page: _format_routes(scope, page), key="providers")


def _format_routes(scope: str, options: list[Any]) -> str:
    lines = [f"{len(options)} routing options for {inline_text(scope)}."]
    for option in options:
        if isinstance(option, Mapping):
            lines.append(f"- {inline_text(option.get('slug'))}  {inline_text(option.get('name'))}")
    return "\n".join(lines)


def provider_set_key(
    instance: ServerInstance,
    provider_id: str,
    value: str,
    connection_id: str | None = None,
    refresh_models: bool = False,
    account: str | None = None,
) -> CommandResult:
    """Set an API-key provider credential via `provider.set_key` RPC."""

    params: dict[str, Any] = {"provider_id": provider_id, "value": value}
    if connection_id is not None:
        params["connection_id"] = connection_id
    if account is not None:
        params["account"] = account

    payload = _rpc_call(instance, "provider.set_key", params)
    if not payload.ok:
        return payload.to_command_result()

    resolved_connection_id = _string_or_default(payload.data.get("connection_id"), "?")
    credential_key = _string_or_default(payload.data.get("credential_key"), "?")
    resolved_account = _string_or_default(payload.data.get("account"), "default")
    message = (
        f"set {resolved_connection_id} credential {credential_key} (account: {resolved_account})"
    )
    saved = {
        "saved": True,
        "provider_id": provider_id,
        **public_fields(payload.data, "connection_id", "account", "credential_key", "configured"),
    }
    if refresh_models:
        refresh = model_refresh(instance, provider_id)
        return CommandResult(
            data={**saved, "refresh": refresh.data},
            ok=refresh.ok,
            message=f"{message}\n{refresh.message}",
            instance=instance,
            failure=refresh.failure,
            attention=refresh.attention,
        )

    return CommandResult(
        data=saved,
        ok=True,
        message=message,
        instance=instance,
    )


def provider_unset_key(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str | None = None,
    account: str | None = None,
) -> CommandResult:
    """Remove an API-key provider credential via `provider.unset_key` RPC."""

    params: dict[str, Any] = {"provider_id": provider_id}
    if connection_id is not None:
        params["connection_id"] = connection_id
    if account is not None:
        params["account"] = account

    payload = _rpc_call(instance, "provider.unset_key", params)
    if not payload.ok:
        return payload.to_command_result()

    resolved_connection_id = _string_or_default(payload.data.get("connection_id"), "?")
    credential_key = _string_or_default(payload.data.get("credential_key"), "?")
    resolved_account = _string_or_default(payload.data.get("account"), "default")
    if not payload.data.get("removed"):
        message = (
            f"no stored credential {credential_key} for {resolved_connection_id} "
            f"(account: {resolved_account})"
        )
    else:
        message = (
            f"removed {resolved_connection_id} credential {credential_key} "
            f"(account: {resolved_account})"
        )
    if payload.data.get("configured"):
        message = (
            f"{message}\nstill configured from the process environment; "
            "unset the variable there to fully disable the connection"
        )
    return CommandResult(
        data=public_fields(
            payload.data,
            "provider_id",
            "connection_id",
            "account",
            "credential_key",
            "removed",
            "configured",
        ),
        ok=True,
        message=message,
        instance=instance,
    )


def provider_set_enabled(
    instance: ServerInstance,
    provider_id: str,
    enabled: bool,
    connection_id: str | None = None,
) -> CommandResult:
    """Enable or disable one provider connection via `connection.set_enabled` RPC.

    Without an explicit connection id, the provider's single connection is
    resolved automatically; a multi-connection provider requires --connection.
    """

    if connection_id is None:
        resolved, error = _resolve_single_connection_id(instance, provider_id)
        if error is not None:
            return error
        connection_id = resolved

    payload = _rpc_call(
        instance,
        "connection.set_enabled",
        {"provider_id": provider_id, "connection_id": connection_id, "enabled": enabled},
    )
    if not payload.ok:
        return payload.to_command_result()

    resolved_connection_id = _string_or_default(payload.data.get("connection_id"), "?")
    state = "enabled" if payload.data.get("enabled") else "disabled"
    lines = [f"{state} {resolved_connection_id}"]
    if isinstance(payload.data.get("external_auth"), Mapping):
        lines.extend(external_login_lines(payload.data))
    if "reachable" in payload.data:
        reachable = payload.data.get("reachable")
        if reachable is True:
            lines.append("endpoint reachable; model catalog refreshed")
        elif reachable is False:
            lines.append(
                "endpoint not reachable — the connection stays enabled; "
                "start the local service (e.g. Ollama) and its models appear automatically"
            )
    if payload.data.get("enabled") and not payload.data.get("configured"):
        lines.append(
            "no credential configured; inspect authentication with: vbot provider "
            f"status {provider_id} --connection {resolved_connection_id} (keep the "
            "same target options)"
        )
    return CommandResult(
        data=_public_connection(payload.data), ok=True, message="\n".join(lines), instance=instance
    )


def _resolve_single_connection_id(
    instance: ServerInstance,
    provider_id: str,
    *,
    login_only: bool = False,
) -> tuple[str | None, CommandResult | None]:
    """Resolve a provider's single connection id, or explain which to pass."""

    connections = _connections(instance)
    if isinstance(connections, CommandResult):
        return None, connections
    provider_connections = _filter_connections(connections, provider_id, None)
    if not provider_connections:
        return None, CommandResult(
            ok=False,
            message=_format_status_not_found(provider_id, None, connections),
            instance=instance,
            refused=True,
        )
    if login_only:
        provider_connections = [
            connection
            for connection in provider_connections
            if isinstance(connection, dict) and connection.get("type") in {"oauth", "external"}
        ]
        if not provider_connections:
            return None, CommandResult(
                ok=False,
                message=(
                    f"Provider '{provider_id}' has no login Connection. "
                    f"Inspect authentication with: vbot provider status {provider_id}; "
                    "API-key Connections use vbot provider key set <provider-id> --stdin. "
                    "Keep the same target options."
                ),
                instance=instance,
                refused=True,
            )
    if len(provider_connections) > 1:
        candidate_ids = _connection_ids(provider_connections)
        return None, CommandResult(
            ok=False,
            message=(
                f"provider '{provider_id}' has multiple connections; pass --connection "
                f"with one of: {', '.join(candidate_ids)}"
            ),
            instance=instance,
            refused=True,
        )
    connection = provider_connections[0]
    connection_id = connection.get("id") if isinstance(connection, dict) else None
    if not isinstance(connection_id, str):
        return None, CommandResult(
            ok=False,
            message="RPC result missing connection id",
            instance=instance,
        )
    return connection_id, None


def _login_params(
    instance: ServerInstance, provider_id: str, connection_id: str | None, account: str | None
) -> dict[str, Any] | CommandResult:
    """Resolve a login Connection once and send only explicitly selected Accounts."""
    if connection_id is None:
        connection_id, error = _resolve_single_connection_id(instance, provider_id, login_only=True)
        if error is not None:
            return error

    params: dict[str, Any] = {"provider_id": provider_id, "connection_id": connection_id}
    if account is not None:
        params["account"] = account
    return params


def provider_connect(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str | None = None,
    account: str | None = None,
) -> CommandResult:
    """Connect a login through `provider.connect` RPC."""

    params = _login_params(instance, provider_id, connection_id, account)
    if isinstance(params, CommandResult):
        return params
    connection_id = params["connection_id"]
    payload = _rpc_call(instance, "provider.connect", params)
    if not payload.ok:
        return payload.to_command_result()

    if isinstance(auth := payload.data.get("external_auth"), Mapping):
        connected = payload.data.get("connected") is True
        return CommandResult(
            data={"connection_id": connection_id, **_public_connection(payload.data)},
            ok=connected,
            message="\n".join([f"enabled {connection_id}", *external_login_lines(payload.data)]),
            instance=instance,
            attention=_external_login_attention(auth, provider_id),
        )

    user_code = _string_or_default(payload.data.get("user_code"), "?")
    verification_uri = _string_or_default(payload.data.get("verification_uri"), "?")
    expires_in = payload.data.get("expires_in")
    expires_text = str(expires_in) if isinstance(expires_in, int) else "?"
    resolved_account = _string_or_default(payload.data.get("account"), "default")
    follow_up_command = (
        f"vbot provider connection status {provider_id} --connection {connection_id}"
    )
    if resolved_account != "default":
        follow_up_command = f"{follow_up_command} --account {resolved_account}"
    return CommandResult(
        data={
            "provider_id": provider_id,
            "connection_id": connection_id,
            **public_fields(payload.data, "account", "user_code", "verification_uri", "expires_in"),
        },
        ok=True,
        message="\n".join(
            [
                f"device flow started for {connection_id} (account: {resolved_account})",
                f"user_code: {user_code}",
                f"verification_uri: {verification_uri}",
                f"expires_in_seconds: {expires_text}",
                "enter the user code at the verification URI in a browser; then check "
                f"progress with: {follow_up_command} (keep the same target options)",
            ]
        ),
        instance=instance,
        attention=("Login started; browser authorization is still required",),
    )


def provider_disconnect(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str | None = None,
    account: str | None = None,
) -> CommandResult:
    """Disconnect vBot-managed or external login enrollment through RPC."""

    params = _login_params(instance, provider_id, connection_id, account)
    if isinstance(params, CommandResult):
        return params
    connection_id = params["connection_id"]
    payload = _rpc_call(instance, "provider.disconnect", params)
    if not payload.ok:
        return payload.to_command_result()
    resolved_account = _string_or_default(payload.data.get("account"), "default")
    if payload.data.get("type") == "external":
        return CommandResult(
            data={"connection_id": connection_id, **_public_connection(payload.data)},
            ok=True,
            message=f"disabled {connection_id} in vBot; the external login is unchanged",
            instance=instance,
        )
    return CommandResult(
        data={"connection_id": connection_id, **_public_connection(payload.data)},
        ok=True,
        message=f"disconnected {connection_id} (account: {resolved_account})",
        instance=instance,
    )


def provider_connect_status(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str | None = None,
    account: str | None = None,
) -> CommandResult:
    """Check login state through `provider.connection_status` RPC."""

    params = _login_params(instance, provider_id, connection_id, account)
    if isinstance(params, CommandResult):
        return params
    connection_id = params["connection_id"]
    payload = _rpc_call(instance, "provider.connection_status", params)
    if payload.ok and payload.data.get("status") == "auth_rejected":
        # Older servers support only the ordinary check. A rejection from a
        # current server lets this explicit request verify the native sign-in.
        payload = _rpc_call(
            instance, "provider.connection_status", {**params, "recheck_rejected": True}
        )
    if not payload.ok:
        return payload.to_command_result()
    connected = "yes" if payload.data.get("connected") else "no"
    flow_active = "yes" if payload.data.get("flow_active") else "no"
    resolved_account = _string_or_default(payload.data.get("account"), "default")
    if payload.data.get("type") == "external":
        return CommandResult(
            data={"connection_id": connection_id, **_public_connection(payload.data)},
            ok=True,
            message="\n".join(
                [f"{connection_id}: connected={connected}", *external_login_lines(payload.data)]
            ),
            instance=instance,
            attention=_external_login_attention(payload.data, provider_id),
        )
    return CommandResult(
        data={"connection_id": connection_id, **_public_connection(payload.data)},
        ok=True,
        message=(
            f"{connection_id}: account={resolved_account} "
            f"connected={connected} flow_active={flow_active}"
        ),
        instance=instance,
        attention=()
        if payload.data.get("connected")
        else ("Account is not connected; inspect the device-flow state",),
    )


def _external_login_attention(status: Mapping[str, Any], provider_id: str) -> tuple[str, ...]:
    if status.get("status") in _LOGIN_REQUIRED:
        return (f"Complete the {provider_id} login on the server computer",)
    if status.get("status") == "missing":
        return ("Check the external program's installation and path on the server computer",)
    return ()


def external_login_lines(data: Mapping[str, Any]) -> list[str]:
    status = data.get("external_auth")
    status = status if isinstance(status, Mapping) else data
    lines = [f"external login: {_string_or_default(status.get('status'), 'unknown')}"]
    if isinstance(status.get("message"), str) and status["message"]:
        lines.append(f"  {status['message']}")
    expires_at = status.get("login_expires_at")
    if isinstance(expires_at, str) and expires_at:
        lines.append(f"Latest expected login expiry: {expires_at}")
    command = status.get("login_command") or data.get("setup_command")
    if isinstance(command, str) and command and status.get("status") in _LOGIN_REQUIRED:
        lines.append(f"Server setup (same operating-system account as vBot): {command}")
    setup_url = data.get("setup_url")
    if (
        status.get("status") in {"missing", "incompatible"}
        and isinstance(setup_url, str)
        and setup_url
    ):
        lines.append(f"Installation guide: {setup_url}")
    return lines


def _format_connection_rows(connections: Sequence[object], *, details: bool = True) -> str:
    if not connections:
        return "no connections configured"

    providers = {
        str(connection.get("provider_id", "?"))
        for connection in connections
        if isinstance(connection, dict)
    }
    lines = [f"Providers: {len(providers)} | Connections: {len(connections)}"]
    lines.append("Configured means enabled with credentials; upstream access is not tested here.")
    grouped: dict[str, list[object]] = {}
    for connection in connections:
        provider_id = (
            str(connection.get("provider_id", "?")) if isinstance(connection, dict) else "?"
        )
        grouped.setdefault(provider_id, []).append(connection)
    for provider_id, rows in grouped.items():
        lines.extend(["", provider_id])
        lines.extend(_format_connection_row(row, details=details) for row in rows)
    lines.extend(
        [
            "",
            "Details: vbot provider status <provider-id>",
            "All details: vbot provider list --details",
            "Subscription login: vbot provider connect <provider-id>",
            "API key: vbot provider key set <provider-id> --stdin",
            "Keep the same --host/--port options on follow-up commands.",
        ]
    )
    return "\n".join(lines)


def _filter_connections(
    connections: Sequence[object],
    provider_id: str,
    connection_id: str | None,
) -> list[object]:
    filtered_connections: list[object] = []
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        if connection.get("provider_id") != provider_id:
            continue
        if connection_id is not None and connection.get("id") != connection_id:
            continue
        filtered_connections.append(connection)
    return filtered_connections


def _format_status_not_found(
    target: str,
    connection_id: str | None,
    connections: Sequence[object],
) -> str:
    candidates = (
        _connection_ids(connections) if connection_id is not None else _provider_ids(connections)
    )
    lines = [f"provider status not found: {target}"]
    if candidates:
        label = "connections" if connection_id is not None else "providers"
        lines.append(f"available {label}: {', '.join(candidates)}")
        suggestions = get_close_matches(target, candidates, n=1)
        if suggestions:
            lines.append(f"did you mean: {suggestions[0]}")
    return "\n".join(lines)


def _provider_ids(connections: Sequence[object]) -> list[str]:
    provider_ids: set[str] = set()
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        provider_id = connection.get("provider_id")
        if isinstance(provider_id, str):
            provider_ids.add(provider_id)
    return sorted(provider_ids)


def _connection_ids(connections: Sequence[object]) -> list[str]:
    connection_ids: set[str] = set()
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        connection_id = connection.get("id")
        if isinstance(connection_id, str):
            connection_ids.add(connection_id)
    return sorted(connection_ids)


def _format_connection_row(connection: object, *, details: bool = True) -> str:
    if not isinstance(connection, dict):
        return "- invalid connection entry"

    connection_id = _string_or_default(connection.get("id"), "?")
    provider_id = _string_or_default(connection.get("provider_id"), "?")
    connection_type = _string_or_default(connection.get("type"), "?")
    label = _string_or_default(connection.get("label"), "?")
    enabled = "yes" if connection.get("enabled") else "no"
    usable = "yes" if connection.get("usable") else "no"
    state: Status
    if connection.get("enabled") is False:
        state, description = "info", "Disabled"
    elif connection.get("usable") is True:
        state, description = "success", "Configured"
    else:
        state, description = (
            "info",
            "Login required" if connection_type == "oauth" else "API key required",
        )
        if connection_type == "none":
            description = "Not enabled"
    if connection.get("reachable") is False:
        state, description = "warning", f"{description} · local service unreachable"
    elif "reachable" in connection and connection["reachable"] is None:
        description += " · reachability not checked"
    if connection_type == "external" and connection.get("enabled"):
        auth = connection.get("external_auth")
        if isinstance(auth, Mapping) and auth.get("status") == "login_unverified":
            state, description = "info", "Signed in locally. The next Run can confirm access."
        elif isinstance(auth, Mapping) and auth.get("status") == "check_failed":
            state, description = "warning", "External login check failed"
        elif isinstance(auth, Mapping) and auth.get("connected") is True:
            state, description = "success", "External login connected"
        else:
            state, description = "warning", "External login not ready"
    heading = status_line(state, f"{label} ({connection_id}) — {description}")
    if not details:
        accounts = connection.get("accounts")
        account_ids = (
            [str(account.get("id", "?")) for account in accounts if isinstance(account, dict)]
            if isinstance(accounts, list)
            else []
        )
        return heading + (f" | accounts: {', '.join(account_ids)}" if account_ids else "")
    header = (
        f"  id: {connection_id}"
        f"  type: {connection_type}"
        f"\n  provider_id: {provider_id}"
        f"  enabled: {enabled}"
        f"  usable: {usable}"
    )
    if "added" in connection:
        header += f"  added: {bool_text(connection['added'])}"
    if "reachable" in connection:
        header += f"  reachable: {bool_text(connection['reachable'])}"
    rows = [heading, header, _format_account_rows(connection.get("accounts"))]
    if connection_type == "external":
        rows.extend(external_login_lines(connection))
    return "\n".join(rows)


def _format_account_rows(accounts: object) -> str:
    if not isinstance(accounts, list) or not accounts:
        return "  accounts: none"

    lines = ["  accounts:"]
    for account in accounts:
        if not isinstance(account, dict):
            lines.append("  - invalid account entry")
            continue
        account_id = _string_or_default(account.get("id"), "?")
        usable = "yes" if account.get("usable") else "no"
        source = _string_or_default(account.get("source"), "?")
        lines.append(f"  - id: {account_id}  usable: {usable}  source: {source}")
    return "\n".join(lines)
