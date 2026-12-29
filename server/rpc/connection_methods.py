"""Connection methods."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from core.providers.account_catalogs import WORKSPACE_CATALOG_PROVIDERS
from core.providers.accounts import (
    DEFAULT_ACCOUNT_ID,
    Account,
    account_id_from_credential_key,
    compose_connection_id,
    derive_credential_key,
    split_connection_id,
    validate_account_id,
)
from core.providers.key_check import check_api_key
from core.providers.providers import custom_provider_credential_key
from core.providers.wire_profiles import custom_provider_wire_file
from core.secrets import (
    CREDENTIALS,
    SecretStoreError,
    SecretStoreUnavailableError,
    SecretTransaction,
    credential_name_key,
)
from core.settings.normalizers import (
    custom_provider_revision,
    normalize_custom_provider_id,
    normalize_custom_provider_settings,
)
from core.storage.errors import CustomProviderDeleteSyncError
from core.utils.atomic import AtomicWriteSyncError
from core.utils.errors import ConfigError
from core.utils.ids import is_reserved_name, reserved_name_message
from core.utils.workers import BoundedWorkerPool
from server.events import (
    RESOURCE_KIND_DATA_STORE,
    RESOURCE_KIND_MODELS,
    RESOURCE_KIND_PROVIDERS,
)
from server.rpc._claude_code_login import METHOD as CLAUDE_CODE_LOGIN_METHOD
from server.rpc._claude_code_login import start_claude_code_login
from server.rpc._mutations import (
    MutationHandler,
    require_mutation_available,
    serialized_mutation,
    serialized_read,
    state_lock,
    state_read_lock,
)
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import (
    _publish_provider_auth_completed_event,
    publish_resource_changed,
)
from server.rpc.provider_access import (
    _api_key_connection,
    _connection_reachability,
    _connection_response,
    _device_flow_active,
    _device_flow_engine,
    _device_flow_succeeded,
    _oauth_connection,
    _oauth_device_connection,
    _provider,
    _provider_connection,
    _runtime_token_store,
)
from server.rpc.validation import _reject_unsupported, _required_string, rpc_request_fields

JsonObject = dict[str, Any]

_LOGGER = logging.getLogger("vbot.server.rpc.connection_methods")
_CONNECTION_WORKERS = BoundedWorkerPool(name="connection-rpc", max_workers=2)


async def _set_connection_enabled(
    state: Any, params: JsonObject, *, recheck_rejected: bool = False
) -> JsonObject:
    """Enable or disable one provider connection (persisted settings override).

    Enabling a local auto-refresh connection also forces an immediate catalog
    probe so the caller gets live reachability feedback ("enabled, but the
    service is not running" is a valid, reported outcome — the enable sticks).
    """

    _reject_unsupported(
        params, rpc_request_fields("connection.set_enabled"), "connection set-enabled"
    )

    provider_id = _required_string(params, "provider_id")
    connection_id = _required_string(params, "connection_id")
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.enabled must be a boolean")

    enrollment_saved = False
    try:
        runtime = state.runtime
        local_connection_id, account_id = split_connection_id(provider_id, connection_id)
        if account_id is not None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "connection set-enabled targets a connection, not an account",
            )
        # The enclosing Connection mutation settles cancellation. Hold Settings
        # publication only while installing the new enrollment.
        async with state_lock(state, "_settings_mutation_lock"):
            connection = _provider_connection(runtime, provider_id, connection_id)
            public_connection_id = compose_connection_id(provider_id, connection.id)
            was_enabled = await _CONNECTION_WORKERS.run(
                runtime.provider_credentials.is_connection_enabled,
                provider_id,
                public_connection_id,
            )
            await _CONNECTION_WORKERS.run(
                runtime.storage.set_provider_connection_enabled, public_connection_id, enabled
            )
            enrollment_saved = True

        reachable: bool | None = None
        external_auth: JsonObject | None = None
        if connection.type == "external":
            if enabled:
                external_auth = await runtime.refresh_external_connection(
                    provider_id, connection.id, recheck_rejected=recheck_rejected and was_enabled
                )
            else:
                runtime.account_credentials_changed(provider_id, connection.id, DEFAULT_ACCOUNT_ID)
                await runtime.close_connection_transports(provider_id, connection.id)
                external_auth = runtime.external_connection_status(provider_id, connection.id)
        elif enabled and getattr(connection, "auto_refresh", False):
            await runtime.maybe_refresh_local_catalogs(force=True)
            reachable = _connection_reachability(runtime, public_connection_id)
        elif enabled and not was_enabled and provider_id in WORKSPACE_CATALOG_PROVIDERS:
            runtime.start_account_catalog_refresh(provider_id)
        configured = await _CONNECTION_WORKERS.run(
            runtime.provider_credentials.has_credentials, provider_id, public_connection_id
        )
        usable = await _CONNECTION_WORKERS.run(
            runtime.provider_credentials.is_usable, provider_id, public_connection_id
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    finally:
        if enrollment_saved:
            # Subscribers see the probe outcome, including when it failed after the write.
            publish_resource_changed(state, RESOURCE_KIND_PROVIDERS)

    response: JsonObject = {
        "provider_id": provider_id,
        "connection_id": public_connection_id,
        "enabled": enabled,
        "configured": configured,
    }
    if getattr(connection, "auto_refresh", False):
        response["reachable"] = reachable
    if external_auth is not None:
        response["external_auth"] = external_auth
        response["setup_command"] = connection.setup_command
        response["setup_url"] = connection.setup_url
    if was_enabled != enabled:
        _LOGGER.info(
            "Provider connection %s (provider=%s connection=%s configured=%s usable=%s%s)",
            "enabled" if enabled else "disabled",
            provider_id,
            connection.id,
            configured,
            usable,
            f" reachable={reachable}" if reachable is not None else "",
        )
    return response


async def _list_connections(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("connection.list"), "connection.list")
    runtime = state.runtime

    def project() -> list[JsonObject]:
        credentials = runtime.provider_credentials.snapshot_connection_settings()
        return [
            _connection_response(runtime, credentials, provider_id, connection)
            for provider_id in runtime.providers.list_ids()
            for connection in runtime.providers.get(provider_id).connections
        ]

    try:
        connections = await _CONNECTION_WORKERS.run(project)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"connections": connections}


def custom_provider_items(
    runtime: Any, *, providers: JsonObject | None = None, credentials: Any = None
) -> list[JsonObject]:
    """Return secret-free Custom Provider records with live runtime state."""

    if providers is None:
        providers = runtime.storage.load_custom_providers_settings()
    if credentials is None:
        credentials = runtime.provider_credentials
    items: list[JsonObject] = []
    for provider_id, provider in sorted(providers.items()):
        connection_id = f"{provider_id}:default"
        items.append(
            {
                "id": provider_id,
                **provider,
                "revision": custom_provider_revision(provider),
                "connection_id": connection_id,
                "credentials_configured": credentials.has_credentials(
                    provider_id,
                    connection_id,
                ),
                "usable": credentials.is_usable(
                    provider_id,
                    connection_id,
                ),
                "model_count": len(runtime.models.list_for_provider(provider_id)),
            }
        )
    return items


async def _list_custom_providers(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("provider.custom_list"), "provider.custom_list")
    return {"providers": await _CONNECTION_WORKERS.run(custom_provider_items, state.runtime)}


def _expected_custom_provider_revision(params: JsonObject) -> str | None:
    expected_revision = params.get("expected_revision")
    if expected_revision is not None and (
        not isinstance(expected_revision, str) or not expected_revision
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.expected_revision must be a non-empty string"
        )
    return expected_revision


async def _save_custom_provider(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("provider.custom_save"), "provider custom-save")
    expected_revision = _expected_custom_provider_revision(params)
    raw_provider = params.get("provider")
    if not isinstance(raw_provider, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.provider must be an object")

    raw_provider_id = raw_provider.get("id")
    try:
        provider_id = normalize_custom_provider_id(raw_provider_id)
        provider = normalize_custom_provider_settings(
            provider_id,
            {key: value for key, value in raw_provider.items() if key != "id"},
        )
    except Exception as exc:
        if isinstance(exc, RpcError):
            raise
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    _reject_ignored_wire_entries(provider_id, provider)

    api_key = params.get("api_key")
    if api_key is not None and (not isinstance(api_key, str) or not api_key.strip()):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.api_key must be a non-empty string")
    if api_key is not None and provider["auth"] != "api_key":
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.api_key is only supported when provider.auth is 'api_key'",
        )

    runtime = state.runtime
    existing_custom = await _CONNECTION_WORKERS.run(runtime.storage.load_custom_providers_settings)
    if provider_id not in existing_custom:
        try:
            existing_provider = runtime.providers.get(provider_id)
        except KeyError:
            existing_provider = None
        if existing_provider is not None and not existing_provider.custom:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"Custom Provider id '{provider_id}' conflicts with a bundled Provider",
            )
        # Model discovery stores its results in files named after the id.
        if is_reserved_name(provider_id):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                reserved_name_message("Custom Provider id", provider_id),
            )

    previous = existing_custom.get(provider_id)
    credentials_changed = False
    try:
        await _CONNECTION_WORKERS.run(
            runtime.storage.save_custom_provider_settings,
            provider_id,
            provider,
            expected_revision=expected_revision,
        )
        pending = getattr(state, "_pending_custom_provider_deletes", None)
        if pending is not None:
            pending.pop(provider_id, None)
        await runtime.reload_custom_providers_async()
        if api_key is not None:
            await _CONNECTION_WORKERS.run(
                runtime.storage.set_data_dir_credential,
                custom_provider_credential_key(provider_id),
                api_key.strip(),
            )
            credentials_changed = True
        elif previous is not None and previous["auth"] == "api_key" and provider["auth"] == "none":
            credentials_changed = bool(
                await _CONNECTION_WORKERS.run(
                    _remove_custom_provider_credentials, runtime, provider_id
                )
            )
        await runtime.reload_environment_credentials_async()
        item = next(
            item
            for item in await _CONNECTION_WORKERS.run(custom_provider_items, runtime)
            if item["id"] == provider_id
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    publish_resource_changed(state, RESOURCE_KIND_PROVIDERS)
    publish_resource_changed(state, RESOURCE_KIND_MODELS)
    if credentials_changed:
        publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)
    _LOGGER.info(
        "Custom Provider saved (provider=%s auth=%s models=%s)",
        provider_id,
        provider["auth"],
        len(provider["models"]),
    )
    return {"provider": item}


def _reject_ignored_wire_entries(provider_id: str, provider: JsonObject) -> None:
    """Refuse a ``wire`` block with entries the Runtime would ignore.

    A hand-edited ``settings.json`` degrades gracefully (the Runtime logs and
    ignores invalid entries); a save names every problem instead, and
    ``data.wire_issues`` lists them for inline display.
    """

    issues: list[str] = []
    custom_provider_wire_file(provider_id, provider, report=issues.append, source="wire")
    if issues:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"Custom Provider '{provider_id}' was not saved: its wire block has entries "
            f"vBot would ignore: {'; '.join(issues)}",
            data={"wire_issues": issues},
        )


@dataclass
class _PendingCustomDelete:
    revision: str
    credential_revisions: dict[str, str] | None = None
    credentials_removed: int | None = None


async def _delete_custom_provider(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("provider.custom_delete"), "provider custom-delete"
    )
    expected_revision = _expected_custom_provider_revision(params)
    try:
        provider_id = normalize_custom_provider_id(_required_string(params, "provider_id"))
    except Exception as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc

    runtime = state.runtime
    # Only a delete that actually removed the persisted definition may resume
    # its cleanup. Record a completed credential change before live publication:
    # a retry must not delete a credential written after the first removal.
    pending: dict[str, _PendingCustomDelete] | None = getattr(
        state, "_pending_custom_provider_deletes", None
    )
    if pending is None:
        pending = state._pending_custom_provider_deletes = {}
    # The original revision is already gone on retry. Resume its cleanup only
    # while the id remains vacant, checked under the same Settings lock.
    if provider_id in pending and expected_revision == pending[provider_id].revision:
        expected_revision = "absent"
    sync_error: Exception | None = None
    try:
        try:
            removed = await _CONNECTION_WORKERS.run(
                runtime.storage.delete_custom_provider_settings,
                provider_id,
                expected_revision=expected_revision,
            )
        except CustomProviderDeleteSyncError as error:
            # The definition is already gone. Complete the visible change but
            # keep its retry and report that durability is unconfirmed.
            removed = error.removed
            sync_error = error
        if removed is not None:
            pending[provider_id] = _PendingCustomDelete(custom_provider_revision(removed))
        elif provider_id not in pending:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"Custom Provider '{provider_id}' does not exist",
            )
        deletion = pending[provider_id]
        if deletion.credentials_removed is None:
            try:
                deletion.credentials_removed = await _CONNECTION_WORKERS.run(
                    _remove_custom_provider_credentials, runtime, provider_id, deletion
                )
            except SecretStoreError as error:
                if not isinstance(error.__cause__, AtomicWriteSyncError):
                    raise
                sync_error = error
        await runtime.reload_custom_providers_async()
        await runtime.reload_environment_credentials_async()
        if sync_error is not None:
            raise sync_error
    except RpcError:
        raise
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    publish_resource_changed(state, RESOURCE_KIND_PROVIDERS)
    publish_resource_changed(state, RESOURCE_KIND_MODELS)
    if deletion.credentials_removed:
        publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)
    del pending[provider_id]
    _LOGGER.info("Custom Provider deleted (provider=%s)", provider_id)
    return {
        "provider_id": provider_id,
        "deleted": True,
        "credentials_removed": deletion.credentials_removed,
    }


def _remove_custom_provider_credentials(
    runtime: Any, provider_id: str, deletion: _PendingCustomDelete | None = None
) -> int:
    """Remove every stored credential of the Provider, damaged ones included.

    Returns how many were removed. An unavailable Secret Store cannot be
    written: its entries stay, unusable until its key returns, and a warning
    names the Provider.
    """
    base_key = credential_name_key(custom_provider_credential_key(provider_id))
    removed = 0

    def belongs(name: str) -> bool:
        return account_id_from_credential_key(base_key, credential_name_key(name)) is not None

    def remove(transaction: SecretTransaction) -> int:
        nonlocal removed
        original = deletion.credential_revisions if deletion is not None else None
        removed = sum(
            transaction.remove(CREDENTIALS, name)
            for name in transaction.names(CREDENTIALS)
            if belongs(name)
            and (
                original is None
                or original.get(name) == transaction.entry_revision(CREDENTIALS, name)
            )
        )
        return removed

    try:
        # Capture before write admission: even a denied lock can leave this
        # step pending while another writer adds or replaces an Account.
        if deletion is not None and deletion.credential_revisions is None:
            versions = runtime.storage.secrets.entry_revisions(CREDENTIALS)
            deletion.credential_revisions = {
                name: v for name, v in versions.items() if belongs(name)
            }
        return int(runtime.storage.secrets.update(remove))
    except SecretStoreUnavailableError:
        _LOGGER.warning(
            "Custom Provider credentials stay in the unavailable Secret Store (provider=%s)",
            provider_id,
        )
        return 0
    except SecretStoreError as error:
        if deletion is not None and isinstance(error.__cause__, AtomicWriteSyncError):
            deletion.credentials_removed = removed
        raise


def _account_param(params: JsonObject) -> str | None:
    """Return the validated optional ``account`` param, or ``None`` when absent."""

    if params.get("account") is None:
        return None
    account = _required_string(params, "account")
    try:
        return validate_account_id(account)
    except ConfigError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


def _effective_account_id(
    provider_id: str,
    connection_id: str | None,
    account: str | None,
) -> str:
    """Combine the ``account`` param with an account-carrying connection id.

    An account embedded in the compositional connection id and an explicit
    ``account`` param must agree; either alone wins over the default.
    """

    embedded_account_id = None
    if connection_id is not None:
        _local_connection_id, embedded_account_id = split_connection_id(provider_id, connection_id)
    if account is not None and embedded_account_id is not None and account != embedded_account_id:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.account '{account}' conflicts with account "
            f"'{embedded_account_id}' in params.connection_id",
        )
    if account is not None:
        return account
    if embedded_account_id is not None:
        return embedded_account_id
    return DEFAULT_ACCOUNT_ID


async def _set_provider_key(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, {"provider_id", "connection_id", "value", "account", "verify"}, "provider set-key"
    )
    verify = params.get("verify", False)
    if not isinstance(verify, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.verify must be a boolean")
    params = {k: v for k, v in params.items() if k != "verify"}
    if not verify:
        return await serialized_mutation(
            _store_provider_key, lock_attribute="_settings_mutation_lock"
        )(state, params)
    provider_id = _required_string(params, "provider_id")
    connection_id = _required_string(params, "connection_id")
    value = _required_string(params, "value")
    try:
        account_id = _effective_account_id(provider_id, connection_id, _account_param(params))
        async with state_read_lock(state, "_settings_mutation_lock"):
            checked_provider = _provider(state.runtime, provider_id)
            connection = _api_key_connection(state.runtime, provider_id, connection_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    outcome = await check_api_key(checked_provider, connection, value)
    if outcome != "verified":
        return {"verification": outcome}

    async def save(state: Any, params: JsonObject) -> JsonObject:
        try:
            current = state.runtime.providers.get(provider_id)
        except KeyError:
            # The Provider was deleted while its endpoint checked the candidate.
            return {"verification": "unavailable"}
        if current != checked_provider:
            return {"verification": "unavailable"}
        accounts = await _CONNECTION_WORKERS.run(
            state.runtime.provider_credentials.list_accounts, provider_id, connection.id
        )
        if any(slot.id == account_id and slot.source == "process_env" for slot in accounts):
            # A data-directory key cannot replace the process credential.
            return {"verification": "overridden"}
        result = await _store_provider_key(state, params)
        result["verification"] = "verified"
        return result

    return await serialized_mutation(save, lock_attribute="_settings_mutation_lock")(state, params)


async def _store_provider_key(state: Any, params: JsonObject) -> JsonObject:
    provider_id = _required_string(params, "provider_id")
    value = _required_string(params, "value")
    raw_connection_id = params.get("connection_id")
    connection_id = (
        _required_string(params, "connection_id") if raw_connection_id is not None else None
    )
    account = _account_param(params)

    try:
        runtime = state.runtime
        connection = _api_key_connection(runtime, provider_id, connection_id)
        account_id = _effective_account_id(provider_id, connection_id, account)
        public_connection_id = compose_connection_id(provider_id, connection.id)
        credential_key = derive_credential_key(connection.auth.credential_key, account_id)
        environment = await _CONNECTION_WORKERS.run(runtime.storage.load_environment)
        previous_value = environment.get(credential_key)
        await _CONNECTION_WORKERS.run(
            runtime.storage.set_data_dir_credential, credential_key, value
        )
        for key in environment:
            # On Windows another spelling of the name is the same credential, which
            # the write has just replaced; removing it would remove the new value.
            if credential_name_key(key) != credential_name_key(credential_key) and (
                account_id_from_credential_key(connection.auth.credential_key, key) == account_id
            ):
                await _CONNECTION_WORKERS.run(runtime.storage.remove_data_dir_credential, key)
        await runtime.reload_environment_credentials_async()
        account_connection_id = compose_connection_id(provider_id, connection.id, account_id)
        usable = await _CONNECTION_WORKERS.run(
            runtime.provider_credentials.is_usable, provider_id, account_connection_id
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    # A credential change immediately alters which models are selectable, and the
    # Secret Store's counts are part of the data-store status.
    publish_resource_changed(state, RESOURCE_KIND_PROVIDERS)
    publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)
    if previous_value != value:
        _LOGGER.info(
            "Provider credential saved (provider=%s connection=%s configured=true usable=%s)",
            provider_id,
            connection.id,
            usable,
        )
    return {
        "provider_id": provider_id,
        "connection_id": public_connection_id,
        "account": account_id,
        "credential_key": credential_key,
        "configured": True,
    }


async def _unset_provider_key(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"provider_id", "connection_id", "account"}, "provider unset-key")

    provider_id = _required_string(params, "provider_id")
    raw_connection_id = params.get("connection_id")
    connection_id = (
        _required_string(params, "connection_id") if raw_connection_id is not None else None
    )
    account = _account_param(params)

    try:
        runtime = state.runtime
        connection = _api_key_connection(runtime, provider_id, connection_id)
        account_id = _effective_account_id(provider_id, connection_id, account)
        public_connection_id = compose_connection_id(provider_id, connection.id)
        credential_key = derive_credential_key(connection.auth.credential_key, account_id)
        credential_keys = {credential_key} | {
            key
            for key in await _CONNECTION_WORKERS.run(runtime.storage.load_environment)
            if account_id_from_credential_key(connection.auth.credential_key, key) == account_id
        }
        removed = (
            sum(
                [
                    bool(
                        await _CONNECTION_WORKERS.run(
                            runtime.storage.remove_data_dir_credential, key
                        )
                    )
                    for key in sorted(credential_keys)
                ]
            )
            > 0
        )
        await runtime.reload_environment_credentials_async()
        configured = await _CONNECTION_WORKERS.run(
            runtime.provider_credentials.has_credentials,
            provider_id,
            compose_connection_id(provider_id, connection.id, account_id),
        )
        usable = await _CONNECTION_WORKERS.run(
            runtime.provider_credentials.is_usable,
            provider_id,
            compose_connection_id(provider_id, connection.id, account_id),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    # A credential change immediately alters which models are selectable, and the
    # Secret Store's counts are part of the data-store status.
    publish_resource_changed(state, RESOURCE_KIND_PROVIDERS)
    if removed:
        publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)
        _LOGGER.info(
            "Provider credential removed (provider=%s connection=%s configured=%s usable=%s)",
            provider_id,
            connection.id,
            configured,
            usable,
        )
    return {
        "provider_id": provider_id,
        "connection_id": public_connection_id,
        "account": account_id,
        "credential_key": credential_key,
        "removed": removed,
        "configured": configured,
    }


async def _connect_provider(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"provider_id", "connection_id", "account"}, "provider connect")

    provider_id = _required_string(params, "provider_id")
    connection_id = _required_string(params, "connection_id")
    account = _account_param(params)

    connection = _login_connection(state.runtime, provider_id, connection_id)
    if connection.type == "external":
        _require_external_default_account(provider_id, connection_id, account)
        result = await _set_connection_enabled(
            state,
            {
                "provider_id": provider_id,
                "connection_id": compose_connection_id(provider_id, connection.id),
                "enabled": True,
            },
            recheck_rejected=True,
        )
        if result["external_auth"].get("status") == "ready":
            state.runtime.account_credentials_changed(
                provider_id, connection.id, DEFAULT_ACCOUNT_ID
            )
        return {
            **result,
            **result["external_auth"],
            "account": DEFAULT_ACCOUNT_ID,
            "setup_command": connection.setup_command,
            "setup_url": connection.setup_url,
        }

    try:
        connection = _oauth_device_connection(state.runtime, provider_id, connection_id)
        account_id = _effective_account_id(provider_id, connection_id, account)
        public_connection_id = compose_connection_id(provider_id, connection.id)
        engine = _device_flow_engine(state)
        oauth_config = connection.oauth

        async def on_complete(*, success: bool) -> None:
            if success:
                state.runtime.account_credentials_changed(provider_id, connection.id, account_id)
                # Sockets opened with the account's previous token end here.
                await state.runtime.close_connection_transports(provider_id, connection.id)
                if provider_id in WORKSPACE_CATALOG_PROVIDERS:
                    state.runtime.start_account_catalog_refresh(provider_id)
            _publish_provider_auth_completed_event(
                state,
                provider_id=provider_id,
                connection_id=public_connection_id,
                account=account_id,
                success=success,
            )
            # The targeted auth event drives the OAuth modal; a successful login
            # also newly enables this provider's models, so signal the generic
            # reload alongside it (only on success — connect-start does not).
            if success:
                publish_resource_changed(state, RESOURCE_KIND_PROVIDERS)

        session = await engine.connect(
            Account(provider_id, connection.id, account_id), oauth_config, on_complete
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    return {
        "user_code": session.user_code,
        "verification_uri": session.verification_uri,
        "expires_in": session.expires_in,
        "account": account_id,
    }


async def _disconnect_provider(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("provider.disconnect"), "provider disconnect")

    provider_id = _required_string(params, "provider_id")
    connection_id = _required_string(params, "connection_id")
    account = _account_param(params)

    connection = _login_connection(state.runtime, provider_id, connection_id)
    if connection.type == "external":
        _require_external_default_account(provider_id, connection_id, account)
        result = await _set_connection_enabled(
            state,
            {
                "provider_id": provider_id,
                "connection_id": compose_connection_id(provider_id, connection.id),
                "enabled": False,
            },
        )
        return {
            **result,
            "account": DEFAULT_ACCOUNT_ID,
            "status": "disconnected",
            "type": "external",
        }

    try:
        connection = _oauth_connection(state.runtime, provider_id, connection_id)
        account_id = _effective_account_id(provider_id, connection_id, account)
        token_store = _runtime_token_store(state.runtime)
        # Existence, not a load: disconnect must also remove a token file that fails to load.
        had_token = await _CONNECTION_WORKERS.run(
            token_store.exists, Account(provider_id, connection.id, account_id)
        )
        engine = getattr(state, "device_flow_engine", None)
        flow_active = _device_flow_active(engine, Account(provider_id, connection.id, account_id))
        if engine is not None:
            await engine.cancel_flow_and_wait(Account(provider_id, connection.id, account_id))
        async with state_lock(state, "_settings_mutation_lock"):
            await _CONNECTION_WORKERS.run(
                token_store.delete, Account(provider_id, connection.id, account_id)
            )
            state.runtime.account_credentials_changed(provider_id, connection.id, account_id)
        await state.runtime.close_connection_transports(provider_id, connection.id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    # Dropping a connection immediately alters which models are selectable.
    publish_resource_changed(state, RESOURCE_KIND_PROVIDERS)
    if had_token or flow_active:
        _LOGGER.info(
            "OAuth provider disconnected (provider=%s connection=%s)",
            provider_id,
            connection.id,
        )
    return {
        "provider_id": provider_id,
        "connection_id": compose_connection_id(provider_id, connection.id),
        "account": account_id,
        "status": "disconnected",
    }


async def _provider_connection_status(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("provider.connection_status"), "provider connection status"
    )

    provider_id = _required_string(params, "provider_id")
    connection_id = _required_string(params, "connection_id")
    account = _account_param(params)
    recheck_rejected = params.get("recheck_rejected", False)
    if not isinstance(recheck_rejected, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.recheck_rejected must be a boolean")

    async with state_read_lock(state, "_settings_mutation_lock"):
        connection = _login_connection(state.runtime, provider_id, connection_id)
        if connection.type != "external":
            if recheck_rejected:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST, "Explicit sign-in checks require an external login"
                )
            return await _oauth_status(state, provider_id, connection_id, account)
        _require_external_default_account(provider_id, connection_id, account)
        enabled = await _CONNECTION_WORKERS.run(
            state.runtime.provider_credentials.is_connection_enabled, provider_id, connection_id
        )

    status = {"connected": False, "status": "disabled"}
    probe_error = None
    if enabled:
        try:
            status = await state.runtime.refresh_external_connection(
                provider_id, connection.id, status_only=True, recheck_rejected=recheck_rejected
            )
        except ConfigError as error:
            # Disabling enrollment retires an in-flight native probe.
            probe_error = error
    async with state_read_lock(state, "_settings_mutation_lock"):
        if _login_connection(state.runtime, provider_id, connection_id) is not connection:
            raise _map_expected_error(
                ConfigError("Connection changed during login check; retry the check")
            )
        if enabled and not await _CONNECTION_WORKERS.run(
            state.runtime.provider_credentials.is_connection_enabled, provider_id, connection_id
        ):
            status = {"connected": False, "status": "disabled"}
        elif probe_error is not None:
            raise _map_expected_error(probe_error) from probe_error
        if status["status"] == "disabled":
            cached = state.runtime.external_connection_status(provider_id, connection.id)
            if command := cached.get("login_command"):
                status["login_command"] = command
        return {
            "provider_id": provider_id,
            "connection_id": compose_connection_id(provider_id, connection.id),
            "account": DEFAULT_ACCOUNT_ID,
            "flow_active": False,
            "type": "external",
            "setup_command": connection.setup_command,
            "setup_url": connection.setup_url,
            **status,
        }


async def _oauth_status(
    state: Any, provider_id: str, connection_id: str, account: str | None
) -> JsonObject:
    try:
        connection = _oauth_connection(state.runtime, provider_id, connection_id)
        account_id = _effective_account_id(provider_id, connection_id, account)
        token_store = _runtime_token_store(state.runtime)
        engine = getattr(state, "device_flow_engine", None)
        connected = await _CONNECTION_WORKERS.run(
            token_store.has_valid_token, Account(provider_id, connection.id, account_id)
        )
        account_key = Account(provider_id, connection.id, account_id)
        flow_active = _device_flow_active(engine, account_key)
        flow_succeeded = _device_flow_succeeded(engine, account_key)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    return {
        "provider_id": provider_id,
        "connection_id": compose_connection_id(provider_id, connection.id),
        "account": account_id,
        "connected": connected,
        "flow_active": flow_active,
        "flow_succeeded": flow_succeeded,
    }


def _require_external_default_account(
    provider_id: str, connection_id: str, account: str | None
) -> None:
    if _effective_account_id(provider_id, connection_id, account) != DEFAULT_ACCOUNT_ID:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "External connections use the program's own login and do not support named accounts",
        )


def _login_connection(runtime: Any, provider_id: str, connection_id: str) -> Any:
    try:
        return _provider_connection(runtime, provider_id, connection_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _connection_mutation(handler: MutationHandler) -> MutationHandler:
    """Settle a Connection's enrollment and auth operations together across network waits."""

    async def run(state: Any, params: JsonObject) -> JsonObject:
        require_mutation_available(state, "_settings_mutation_lock")
        provider_id = _required_string(params, "provider_id")
        connection_id = _required_string(params, "connection_id")
        async with state_read_lock(state, "_settings_mutation_lock"):
            connection = _login_connection(state.runtime, provider_id, connection_id)
        # Only registered Connections name an admission lock. An Account suffix
        # addresses the same Connection, whose transports and enrollment are shared.
        lock_attribute = f"_connection_mutation:{provider_id}:{connection.id}"
        return await serialized_mutation(handler, lock_attribute=lock_attribute)(state, params)

    return run


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the registered connection RPC handlers."""
    return {
        "connection.list": serialized_read(
            _list_connections, lock_attribute="_settings_mutation_lock"
        ),
        "connection.set_enabled": _connection_mutation(_set_connection_enabled),
        "provider.custom_list": serialized_read(
            _list_custom_providers, lock_attribute="_settings_mutation_lock"
        ),
        "provider.custom_save": serialized_mutation(
            _save_custom_provider, lock_attribute="_settings_mutation_lock"
        ),
        "provider.custom_delete": serialized_mutation(
            _delete_custom_provider, lock_attribute="_settings_mutation_lock"
        ),
        "provider.set_key": _set_provider_key,
        "provider.unset_key": serialized_mutation(
            _unset_provider_key, lock_attribute="_settings_mutation_lock"
        ),
        "provider.connect": _connection_mutation(_connect_provider),
        "provider.disconnect": _connection_mutation(_disconnect_provider),
        "provider.connection_status": _provider_connection_status,
        CLAUDE_CODE_LOGIN_METHOD: start_claude_code_login,
    }
