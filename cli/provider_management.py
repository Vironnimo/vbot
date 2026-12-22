"""Provider management RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from difflib import get_close_matches
from typing import Any

from cli._pagination import list_result
from cli._progress import Status, status_line
from cli.formatting import bool_text, inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.formatting import value_text as _value_text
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


def _public_custom_provider(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    return public_fields(
        row,
        "id",
        "name",
        "auth",
        "adapter",
        "base_url",
        "models_endpoint",
        "models",
        "defaults",
        "wire",
        "revision",
        "connection_id",
        "credentials_configured",
        "usable",
        "model_count",
    )


def _public_usage(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    result = public_fields(row, "connection", "account", "display_name", "plan", "error")
    if isinstance(windows := row.get("windows"), list):
        result["windows"] = [
            public_fields(
                window,
                "label",
                "used_percent",
                "reset_at",
                "window_seconds",
                "used_units",
                "remaining_units",
                "total_units",
                "unit",
                "unlimited",
            )
            for window in windows
            if isinstance(window, Mapping)
        ]
    if isinstance(credits := row.get("credits"), Mapping):
        result["credits"] = public_fields(credits, "enabled", "balance", "unit")
    return result


def _public_sample(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    result = public_fields(row, "sampled_at")
    if isinstance(providers := row.get("providers"), list):
        result["providers"] = [_public_usage(provider) for provider in providers]
    return result


def provider_list(instance: ServerInstance, *, details: bool = False) -> CommandResult:
    """Return formatted provider connection output from `connection.list` RPC."""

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
    return list_result(
        instance,
        connections,
        lambda page: _format_connection_rows(page, details=details),
        project=lambda page: {"connections": [_public_connection(row) for row in page]},
    )


def provider_custom_list(instance: ServerInstance) -> CommandResult:
    """List Settings-owned Custom Providers."""

    payload = _rpc_call(instance, "provider.custom_list", {})
    if not payload.ok:
        return payload.to_command_result()
    providers = payload.data.get("providers")
    if not isinstance(providers, list):
        return CommandResult(
            ok=False,
            message="RPC result missing providers list",
            instance=instance,
        )
    return list_result(
        instance,
        providers,
        _format_custom_providers,
        project=lambda page: {"providers": [_public_custom_provider(row) for row in page]},
    )


def _format_custom_providers(providers: list[Any]) -> str:
    if not providers:
        return "no Custom Providers configured"
    lines = ["Custom Providers:"]
    for provider in providers:
        if not isinstance(provider, Mapping):
            continue
        provider_id = _string_or_default(provider.get("id"), "?")
        name = _string_or_default(provider.get("name"), provider_id)
        auth = _string_or_default(provider.get("auth"), "?")
        base_url = _string_or_default(provider.get("base_url"), "?")
        model_count = provider.get("model_count")
        count = model_count if isinstance(model_count, int) else "?"
        configured = "yes" if provider.get("credentials_configured") else "no"
        lines.append(
            f"- id: {provider_id}  name: {name}  auth: {auth}  "
            f"configured: {configured}  models: {count}  endpoint: {base_url}"
        )
    return "\n".join(lines)


def _custom_definitions(instance: ServerInstance) -> dict[str, Mapping[str, Any]] | CommandResult:
    listing = _rpc_call(instance, "provider.custom_list", {})
    if not listing.ok:
        return listing.to_command_result()
    providers = listing.data.get("providers")
    if not isinstance(providers, list) or any(
        not isinstance(item, Mapping) or not isinstance(item.get("id"), str) for item in providers
    ):
        return CommandResult(
            ok=False,
            message="The Custom Provider definitions are unavailable. Nothing was changed.",
            instance=instance,
        )
    return {item["id"]: item for item in providers}


def provider_custom_show(instance: ServerInstance, provider_id: str) -> CommandResult:
    definitions = _custom_definitions(instance)
    if isinstance(definitions, CommandResult):
        return definitions
    if provider_id not in definitions:
        available = ", ".join(inline_text(key) for key in definitions) or "none"
        return CommandResult(
            ok=False,
            message=f"Unknown Custom Provider {inline_text(provider_id)}. Known ids: {available}",
            instance=instance,
        )
    return CommandResult(
        data={"provider": _public_custom_provider(definitions[provider_id])},
        ok=True,
        message=json.dumps(definitions[provider_id], sort_keys=True, indent=2),
        instance=instance,
    )


def provider_custom_save(
    instance: ServerInstance,
    provider_id: str,
    *,
    name: str,
    adapter: str,
    base_url: str,
    auth: str,
    api_key: str | None = None,
    models_endpoint: str | None = None,
    model_ids: Sequence[str] = (),
    models: Mapping[str, Any] | None = None,
    defaults: Mapping[str, Any] | None = None,
    revision: str | None = None,
    wire: Mapping[str, Any] | None = None,
    clear_wire: bool = False,
) -> CommandResult:
    """Create or replace one Custom Provider through RPC.

    The command-line options replace the record's endpoint, authentication,
    discovery path and Model list. Omitted defaults and wire settings survive
    an edit, as do the saved facts of retained Models named with --model.
    """

    definitions = _custom_definitions(instance)
    if isinstance(definitions, CommandResult):
        return definitions
    stored = definitions.get(provider_id, {})
    stored_models = stored.get("models")
    if not isinstance(stored_models, Mapping):
        stored_models = {}

    provider: dict[str, Any] = {
        "id": provider_id,
        "name": name,
        "adapter": adapter,
        "base_url": base_url,
        "auth": auth,
        "models": dict(models)
        if models is not None
        else {
            model_id: dict(stored_models[model_id])
            if isinstance(stored_models.get(model_id), Mapping)
            else {"name": model_id, "capabilities": {}}
            for model_id in model_ids
        },
    }
    if models_endpoint is not None:
        provider["models_endpoint"] = models_endpoint
    if defaults is not None:
        provider["defaults"] = dict(defaults)
    elif isinstance(stored.get("defaults"), Mapping) and stored["defaults"]:
        provider["defaults"] = dict(stored["defaults"])
    if wire is not None:
        provider["wire"] = dict(wire)
    elif not clear_wire and isinstance(stored.get("wire"), Mapping):
        provider["wire"] = dict(stored["wire"])
    params: dict[str, Any] = {"provider": provider}
    if revision is not None:
        params["expected_revision"] = revision
    elif provider_id not in definitions:
        params["expected_revision"] = "absent"
    elif isinstance(stored.get("revision"), str):
        # Refuse the save if another writer changed the record after the listing.
        params["expected_revision"] = stored["revision"]
    else:
        return CommandResult(
            ok=False,
            message="Missing saved Custom Provider revision. Nothing was changed.",
            instance=instance,
        )
    if api_key is not None:
        params["api_key"] = api_key

    payload = _rpc_call(instance, "provider.custom_save", params)
    if not payload.ok:
        return payload.to_command_result()
    result = payload.data.get("provider")
    if not isinstance(result, Mapping):
        return CommandResult(
            ok=False,
            message="RPC result missing provider",
            instance=instance,
        )
    saved_id = _string_or_default(result.get("id"), provider_id)
    count = result.get("model_count")
    model_count = count if isinstance(count, int) else len(provider["models"])
    usable = "usable" if result.get("usable") else "not usable"
    return CommandResult(
        data={"provider": _public_custom_provider(result)},
        ok=True,
        message=f"saved Custom Provider {saved_id} ({model_count} models, {usable})",
        instance=instance,
    )


def provider_custom_delete(
    instance: ServerInstance,
    provider_id: str,
) -> CommandResult:
    """Delete one Custom Provider through RPC."""

    payload = _rpc_call(
        instance,
        "provider.custom_delete",
        {"provider_id": provider_id},
    )
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"provider_id": provider_id, "deleted": True},
        ok=True,
        message=f"deleted Custom Provider {provider_id}",
        instance=instance,
    )


def provider_status(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str | None = None,
) -> CommandResult:
    """Return filtered provider connection status from `connection.list` RPC."""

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


def provider_usage(
    instance: ServerInstance,
    connections: Sequence[str] | None = None,
) -> CommandResult:
    """Return live Provider subscription usage from `provider.usage` RPC."""

    params: dict[str, Any] = {}
    if connections is not None:
        params["connections"] = list(connections)
    payload = _rpc_call(instance, "provider.usage", params)
    if not payload.ok:
        return payload.to_command_result()

    providers = payload.data.get("providers")
    if not isinstance(providers, list):
        return CommandResult(
            ok=False,
            message="RPC result missing providers list",
            instance=instance,
        )
    failed = sum(1 for item in providers if isinstance(item, Mapping) and item.get("error"))
    missing_ids = set(connections or ())
    for item in providers:
        if isinstance(item, Mapping) and isinstance(item.get("connection"), str):
            connection = item["connection"]
            missing_ids.discard(connection)
            missing_ids.discard(f"{connection}:{item.get('account', 'default')}")
    missing = sorted(missing_ids)
    generated_at = payload.data.get("generated_at")

    def render(page: list[Any]) -> str:
        message = _format_usage_report(generated_at, page)
        if missing:
            message += "\nNo usage report for: " + ", ".join(
                inline_text(connection) for connection in missing
            )
        return message

    result = list_result(
        instance,
        providers,
        render,
        project=lambda page: {
            "generated_at": generated_at,
            "providers": [_public_usage(row) for row in page],
            "missing": missing,
        },
    )
    if not result.ok:
        return result
    return replace(
        result,
        ok=failed < len(providers) or (not providers and not connections),
        attention=(
            f"Usage unavailable for {failed + len(missing)} "
            f"of {len(providers) + len(missing)} Connections",
        )
        if failed or missing
        else (),
    )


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

    payload = _rpc_call(instance, "connection.list", {})
    if not payload.ok:
        return None, payload.to_command_result()
    connections = payload.data.get("connections")
    if not isinstance(connections, list):
        return None, CommandResult(
            ok=False,
            message="RPC result missing connections list",
            instance=instance,
        )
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


def provider_connect(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str | None = None,
    account: str | None = None,
) -> CommandResult:
    """Connect a login through `provider.connect` RPC."""

    if connection_id is None:
        connection_id, error = _resolve_single_connection_id(instance, provider_id, login_only=True)
        if error is not None:
            return error

    params: dict[str, Any] = {"provider_id": provider_id, "connection_id": connection_id}
    if account is not None:
        params["account"] = account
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

    if connection_id is None:
        connection_id, error = _resolve_single_connection_id(instance, provider_id, login_only=True)
        if error is not None:
            return error

    params: dict[str, Any] = {"provider_id": provider_id, "connection_id": connection_id}
    if account is not None:
        params["account"] = account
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

    if connection_id is None:
        connection_id, error = _resolve_single_connection_id(instance, provider_id, login_only=True)
        if error is not None:
            return error

    params: dict[str, Any] = {"provider_id": provider_id, "connection_id": connection_id}
    if account is not None:
        params["account"] = account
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


def provider_usage_history(
    instance: ServerInstance,
    since: str | None = None,
    until: str | None = None,
) -> CommandResult:
    """Return recorded usage-limit observations from `provider.usage_history`."""

    params: dict[str, Any] = {}
    if since is not None:
        params["since"] = since
    if until is not None:
        params["until"] = until
    payload = _rpc_call(instance, "provider.usage_history", params)
    if not payload.ok:
        return payload.to_command_result()
    samples = payload.data.get("samples")
    if not isinstance(samples, list):
        return CommandResult(False, "RPC result missing usage samples list", instance)
    generated_at = payload.data.get("generated_at")
    return list_result(
        instance,
        samples,
        lambda page: _format_usage_history({"generated_at": generated_at, "samples": page}),
        project=lambda page: {
            "generated_at": generated_at,
            "samples": [_public_sample(row) for row in page],
        },
    )


def provider_usage_history_clear(instance: ServerInstance, confirm: bool) -> CommandResult:
    """Delete all recorded usage observations after explicit confirmation."""

    if not confirm:
        return CommandResult(
            ok=False,
            message=(
                "refusing to delete the provider usage history without confirmation; "
                "re-run with --yes"
            ),
            instance=instance,
            refused=True,
        )
    payload = _rpc_call(instance, "provider.usage_history.clear", {})
    if not payload.ok:
        return payload.to_command_result()
    deleted_samples = _value_text(payload.data.get("deleted_samples"))
    return CommandResult(
        data=public_fields(payload.data, "deleted_samples"),
        ok=True,
        message=f"deleted provider usage history: {deleted_samples} samples",
        instance=instance,
    )


def _format_usage_history(data: Mapping[str, Any]) -> str:
    samples = data.get("samples")
    if not isinstance(samples, list):
        samples = []
    lines = [
        "provider usage history:",
        f"generated_at: {_string_or_default(data.get('generated_at'), '?')}",
    ]
    if not samples:
        lines.append("no recorded usage samples in the selected window")
        return "\n".join(lines)
    for sample in samples:
        if not isinstance(sample, dict):
            lines.append("- invalid sample entry")
            continue
        sampled_at = _string_or_default(sample.get("sampled_at"), "?")
        providers = sample.get("providers")
        if not isinstance(providers, list) or not providers:
            lines.append(f"- {sampled_at}  (no usable connections)")
            continue
        lines.append(f"- {sampled_at}")
        for provider in providers:
            if not isinstance(provider, dict):
                lines.append("  - invalid provider entry")
                continue
            connection = _usage_target(provider)
            credits = _format_usage_credits(provider.get("credits"))
            if credits is not None:
                lines.append(f"  {connection}: {credits.strip()}")
            error = provider.get("error")
            if isinstance(error, str) and error:
                lines.append(f"  {connection}: error: {error}")
                continue
            windows = provider.get("windows")
            if not isinstance(windows, list) or not windows:
                if credits is None:
                    lines.append(f"  - {connection}: windows: none")
                continue
            for window in windows:
                lines.append(f"  {connection}: {_format_usage_window(window).strip()}")
    return "\n".join(lines)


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


def _usage_target(provider: Mapping[str, Any]) -> str:
    connection = _string_or_default(provider.get("connection"), "?")
    account = _string_or_default(provider.get("account"), "default")
    return inline_text(connection if account == "default" else f"{connection}:{account}")


def _format_usage_report(generated_at: object, providers: Sequence[object]) -> str:
    lines = [
        "provider usage:",
        f"generated_at: {_string_or_default(generated_at, '?')}",
    ]
    if not providers:
        lines.append("no supported usable connections")
        return "\n".join(lines)

    for provider in providers:
        if not isinstance(provider, dict):
            lines.append("- invalid provider usage entry")
            continue
        connection = _usage_target(provider)
        display_name = _string_or_default(provider.get("display_name"), connection)
        plan = _string_or_default(provider.get("plan"), "-")
        lines.append(f"- {display_name} ({connection})  plan: {plan}")
        credits_line = _format_usage_credits(provider.get("credits"))
        if credits_line is not None:
            lines.append(credits_line)
        error = provider.get("error")
        if isinstance(error, str) and error:
            lines.append(f"  error: {error}")
        windows = provider.get("windows")
        if not isinstance(windows, list) or not windows:
            if not error:
                lines.append("  windows: none")
            continue
        for window in windows:
            lines.append(_format_usage_window(window))
    return "\n".join(lines)


def _format_usage_window(window: object) -> str:
    if not isinstance(window, dict):
        return "  - invalid usage window"
    label = _string_or_default(window.get("label"), "?")
    reset_at = _string_or_default(window.get("reset_at"), "-")
    if window.get("unlimited") is True:
        return f"  - {label}: unlimited reset_at={reset_at}"
    used = _usage_number(window.get("used_percent"))
    if used is not None:
        usage = f"used={used:g}% remaining={max(0.0, 100.0 - used):g}%"
    else:
        usage = "used=? remaining=?"
    line = f"  - {label}: {usage} reset_at={reset_at}"
    unit = _string_or_default(window.get("unit"), "units")
    used_units = _usage_number(window.get("used_units"))
    total_units = _usage_number(window.get("total_units"))
    if used_units is not None and total_units is not None:
        line += f" units={used_units:g}/{total_units:g} {unit}"
    elif used_units is not None:
        line += f" units={used_units:g} {unit}"
    return line


def _format_usage_credits(credits: object) -> str | None:
    if not isinstance(credits, dict) or credits.get("enabled") is not True:
        return None
    balance = _usage_number(credits.get("balance"))
    if balance is None:
        return "  credits: available"
    unit = _string_or_default(credits.get("unit"), "credits")
    amount = f"{balance:.2f}" if unit == "USD" else f"{balance:g}"
    return f"  credits: {amount} {unit}"


def _usage_number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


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
