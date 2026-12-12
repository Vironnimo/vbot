"""Channel RPC handlers."""

from __future__ import annotations

import asyncio
import copy
import re
from typing import Any, cast

from core.channels import (
    ALLOWED_CHANNEL_DM_SCOPES,
    ALLOWED_CHANNEL_RESPONSE_MODES,
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    managed_channel_token_env_var,
)
from core.channels._choices import ALLOWED_CHANNEL_PLATFORMS
from core.channels.himalaya import mailbox_channels
from core.database import DatabaseError
from core.secrets import credential_name_key
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool
from server.access import ACCESS_DENIED, current_principal
from server.events import RESOURCE_KIND_CHANNELS, RESOURCE_KIND_DATA_STORE, RESOURCE_KIND_SKILLS
from server.rpc._mutations import MutationHandler, serialized_mutation
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.validation import (
    _optional_bool,
    _optional_string_list,
    _reject_unsupported,
    _required_bool,
    _required_string,
    _required_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.channels")
_CHANNEL_WORKERS = BoundedWorkerPool(name="channel-rpc", max_workers=2)


def _channel_payload(config: ChannelConfig) -> JsonObject:
    payload = config.to_dict()
    if (basis := config.mailbox_grant_basis) is not None:
        payload["mailbox_grant_basis"] = basis
    if (telegram_basis := config.telegram_grants_basis) is not None:
        payload["telegram_grants_basis"] = telegram_basis
    return payload


async def _list_channels(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.list"), "channel.list")

    try:
        channel_service = state.runtime.channel_service
        configs = await channel_service.list_channels_async()
        status = await asyncio.gather(
            *(_channel_status_facts(channel_service, config) for config in configs)
        )
        channels = [
            {**_channel_payload(config), **facts}
            for config, facts in zip(configs, status, strict=True)
        ]
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"channels": channels, "platforms": channel_service.platform_catalog()}


async def _create_channel(
    state: Any, params: JsonObject, *, publish_channels: bool = True
) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.create"), "channel.create")

    channel_id = _required_string(params, "id")
    token_env_var, managed_token = _channel_token_input(params, channel_id)
    config = ChannelConfig(
        id=channel_id,
        platform=_required_channel_platform(params, "platform"),
        agent_id=_required_string(params, "agent_id"),
        dm_scope=_optional_channel_dm_scope(params, "dm_scope", default="per_conversation"),
        allowed_chat_ids=_optional_platform_id_list(params, "allowed_chat_ids", default=[]),
        token_env_var=token_env_var,
        enabled=_optional_bool(params, "enabled", default=params.get("platform") != "whatsapp"),
        response_mode=_optional_channel_response_mode(params, "response_mode"),
        mention_patterns=_optional_string_list(params, "mention_patterns", default=[]),
        observe_unaddressed=_optional_bool(params, "observe_unaddressed", default=False),
        app_token_env_var=_channel_app_token_key(params, channel_id),
        server_url=_channel_optional_text(params, "server_url"),
        email=_channel_email(params),
        settings=_channel_settings(params),
        telegram_grants=_channel_telegram_grants(params),
    )

    credential_result: JsonObject | None = None
    app_key = config.app_token_env_var
    requested = {}
    if "app_token" in params:
        requested[app_key] = _required_string(params, "app_token")
    if managed_token is not None:
        requested[token_env_var] = managed_token
    previous: dict[str, tuple[str, str] | None] = {}
    try:
        channel_service = state.runtime.channel_service
        await _CHANNEL_WORKERS.run(_validate_channel_agent_exists, state, config.agent_id)
        config.validate()
        if requested:
            await _CHANNEL_WORKERS.run(
                _save_channel_tokens, state.runtime.storage, requested, previous
            )
            await state.runtime.reload_environment_credentials_async()
            if managed_token is not None:
                credential_result = _credential_result(
                    state.runtime, token_env_var, managed_token, previous[token_env_var]
                )
        await channel_service.create_channel(config)
    except Exception as exc:
        if previous:
            await _restore_channel_tokens(state.runtime, previous)
        raise _map_expected_error(exc) from exc
    if publish_channels:
        publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    _publish_mailbox_skill_change(state, None, config)
    if requested:
        # The Secret Store's status is part of the data store status.
        publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)
    _LOGGER.info(
        "Channel created (channel=%s platform=%s enabled=%s)",
        config.id,
        config.platform,
        config.enabled,
    )
    result = _channel_payload(config)
    if credential_result is not None:
        result["credential"] = credential_result
        result.update(_channel_health(state.runtime.channel_service, config))
    return result


async def _update_channel(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.update"), "channel.update")

    channel_id = _required_string(params, "id")
    updates: JsonObject = {}
    for key in ("app_token_env_var", "server_url"):
        if key in params:
            updates[key] = _channel_optional_text(params, key)
    if "platform" in params:
        updates["platform"] = _required_channel_platform(params, "platform")
    if "agent_id" in params:
        updates["agent_id"] = _required_string(params, "agent_id")
    if "dm_scope" in params:
        updates["dm_scope"] = _optional_channel_dm_scope(params, "dm_scope", default="")
    if "allowed_chat_ids" in params:
        updates["allowed_chat_ids"] = _required_platform_id_list(params, "allowed_chat_ids")
    if "token_env_var" in params:
        updates["token_env_var"] = _channel_optional_text(params, "token_env_var")
    if "enabled" in params:
        updates["enabled"] = _required_bool(params, "enabled")
    if "response_mode" in params:
        updates["response_mode"] = _optional_channel_response_mode(params, "response_mode")
    if "mention_patterns" in params:
        updates["mention_patterns"] = _required_string_list(params, "mention_patterns")
    if "observe_unaddressed" in params:
        updates["observe_unaddressed"] = _required_bool(params, "observe_unaddressed")
    if "email" in params:
        updates["email"] = _channel_email(params)
    if "settings" in params:
        updates["settings"] = _channel_settings(params)
    options: dict[str, str | bool] = {}
    if review := _access_review_basis(params):
        options["access_review_basis"] = review
    if "telegram_grants" in params:
        updates["telegram_grants"] = _channel_telegram_grants(params)
        # A missing basis matches only a Channel whose saved platform is not Telegram.
        options["telegram_grants_basis"] = ""
    if "telegram_grants_basis" in params:
        basis = params["telegram_grants_basis"]
        if not isinstance(basis, str) or re.fullmatch(r"[0-9a-f]{64}", basis) is None:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.telegram_grants_basis is invalid")
        if "telegram_grants" not in updates:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "params.telegram_grants_basis requires telegram_grants"
            )
        options["telegram_grants_basis"] = basis
    if _optional_bool(params, "require_no_mailbox_access", default=False):
        if (
            updates.get("enabled") is not True
            and not {"agent_id", "token_env_var", "allowed_chat_ids"} & updates.keys()
        ):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.require_no_mailbox_access requires enabling or changing "
                "the Channel binding",
            )
        options["require_no_mailbox_access"] = True
    if "mailbox_grant_basis" in params:
        basis = params["mailbox_grant_basis"]
        if not isinstance(basis, str) or re.fullmatch(r"[0-9a-f]{64}", basis) is None:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.mailbox_grant_basis is invalid")
        email = updates.get("email")
        if not isinstance(email, dict) or email.get("mailbox_access") is not True:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.mailbox_grant_basis requires email.mailbox_access set to true",
            )
        options["mailbox_grant_basis"] = basis

    try:
        channel_service = state.runtime.channel_service
    except DatabaseError as exc:
        raise _map_expected_error(exc) from exc
    previous_config = await _channel_config_if_available(channel_service, channel_id)

    try:
        if {"agent_id", "email", "telegram_grants"} & updates.keys():
            async with _agent_reference_lock(state):
                # Cron email admissions use this lock to read the Channel's
                # owner and current receiving-server trust in one operation.
                if "agent_id" in updates:
                    await _CHANNEL_WORKERS.run(
                        _validate_channel_agent_exists, state, updates["agent_id"]
                    )
                await channel_service.update_channel(channel_id, **options, **updates)
        else:
            await channel_service.update_channel(channel_id, **options, **updates)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    saved_config = await _saved_channel_config(state, channel_id)
    _publish_mailbox_skill_change(state, previous_config, saved_config)
    _log_channel_update(channel_id, previous_config, saved_config, updates)
    return _channel_payload(saved_config)


async def _delete_channel(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.delete"), "channel.delete")

    channel_id = _required_string(params, "id")
    try:
        channel_service = state.runtime.channel_service
        previous_config = await _channel_config_if_available(channel_service, channel_id)
        await channel_service.delete_channel(channel_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    _publish_mailbox_skill_change(state, previous_config, None)
    _LOGGER.info("Channel deleted (channel=%s)", channel_id)
    return {"ok": True}


def _access_review_basis(params: JsonObject) -> str | None:
    if "access_review_basis" not in params:
        return None
    basis = params["access_review_basis"]
    if not isinstance(basis, str) or re.fullmatch(r"[0-9a-f]{64}", basis) is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.access_review_basis is invalid")
    return basis


async def _enable_channel(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.enable"), "channel.enable")

    channel_id = _required_string(params, "id")
    require_no_mailbox_access = _optional_bool(params, "require_no_mailbox_access", default=False)
    try:
        channel_service = state.runtime.channel_service
        previous_config = await channel_service.get_channel(channel_id)
        was_running = bool(channel_service.is_running(channel_id))
        if basis := _access_review_basis(params):
            await channel_service.enable_channel(
                channel_id,
                require_no_mailbox_access=require_no_mailbox_access,
                access_review_basis=basis,
            )
        elif require_no_mailbox_access:
            await channel_service.enable_channel(channel_id, require_no_mailbox_access=True)
        else:
            await channel_service.enable_channel(channel_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    saved_config = await _saved_channel_config(state, channel_id)
    _publish_mailbox_skill_change(state, previous_config, saved_config)
    if not previous_config.enabled or not was_running:
        _LOGGER.info("Channel enabled (channel=%s)", channel_id)
    return _channel_payload(saved_config)


async def _disable_channel(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.disable"), "channel.disable")

    channel_id = _required_string(params, "id")
    try:
        channel_service = state.runtime.channel_service
        previous_config = await channel_service.get_channel(channel_id)
        was_running = bool(channel_service.is_running(channel_id))
        await channel_service.disable_channel(channel_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    saved_config = await _saved_channel_config(state, channel_id)
    _publish_mailbox_skill_change(state, previous_config, saved_config)
    if previous_config.enabled or was_running:
        _LOGGER.info("Channel disabled (channel=%s)", channel_id)
    return _channel_payload(saved_config)


async def _set_channel_token(
    state: Any, params: JsonObject, *, publish_channels: bool = True
) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.set_token"), "channel.set_token")

    channel_id = _required_string(params, "id")
    token = _required_string(params, "token")
    try:
        channel_service = state.runtime.channel_service
        config = await channel_service.get_channel(channel_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    slot = params.get("slot", "bot")
    if (
        not isinstance(slot, str)
        or slot not in {"bot", "app"}
        or config.platform == "whatsapp"
        or (slot == "app" and config.platform != "slack")
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "This Channel does not support the requested token slot"
        )
    credential_key = config.app_token_env_var if slot == "app" else config.token_env_var
    previous: dict[str, tuple[str, str] | None] = {}
    previous_effective_value = state.runtime.resolve_environment_credential(credential_key)
    credential_result: JsonObject
    adapter_restart_requested = False
    adapter_restart_attempted = False

    try:
        await _CHANNEL_WORKERS.run(
            _save_channel_tokens, state.runtime.storage, {credential_key: token}, previous
        )
        await state.runtime.reload_environment_credentials_async()
        credential_result = _credential_result(
            state.runtime, credential_key, token, previous[credential_key]
        )
        effective_value = state.runtime.resolve_environment_credential(credential_key)
        if previous_effective_value != effective_value:
            adapter_restart_attempted = True
            adapter_restart_requested = bool(await channel_service.restart_channel(channel_id))
        else:
            await channel_service.refresh_tool_registration()
    except Exception as exc:
        if previous:
            await _restore_channel_tokens(state.runtime, previous)
        if adapter_restart_attempted:
            try:
                await channel_service.restart_channel(channel_id)
            except Exception as rollback_error:
                _LOGGER.error(
                    "Channel token rollback could not restore the adapter "
                    "(channel=%s credential_key=%s): %s",
                    channel_id,
                    credential_key,
                    rollback_error,
                    exc_info=(
                        type(rollback_error),
                        rollback_error,
                        rollback_error.__traceback__,
                    ),
                )
        raise _map_expected_error(exc) from exc

    if credential_result["changed"] or adapter_restart_requested:
        _LOGGER.info(
            "Channel token saved (channel=%s credential_key=%s effective_source=%s)",
            channel_id,
            credential_key,
            credential_result["effective_source"],
        )
        if publish_channels:
            publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    # The Secret Store's status is part of the data store status.
    publish_resource_changed(state, RESOURCE_KIND_DATA_STORE)

    return {
        "id": config.id,
        "token_env_var": credential_key,
        "credential": credential_result,
        "adapter_restart_requested": adapter_restart_requested,
        **_channel_health(channel_service, config),
    }


def _log_channel_update(
    channel_id: str,
    previous_config: ChannelConfig | None,
    saved_config: ChannelConfig,
    updates: JsonObject,
) -> None:
    if previous_config is None:
        return
    changed_fields = sorted(
        field
        for field in updates
        if getattr(previous_config, field, None) != getattr(saved_config, field, None)
    )
    if changed_fields:
        _LOGGER.info(
            "Channel updated (channel=%s fields=%s)",
            channel_id,
            ",".join(changed_fields),
        )


async def _channel_config_if_available(
    channel_service: Any, channel_id: str
) -> ChannelConfig | None:
    """Best-effort snapshot for audit logs and mailbox Skill invalidation.

    The mutation itself reports a missing or unreadable config.
    """
    try:
        return cast(ChannelConfig, await channel_service.get_channel(channel_id))
    except ChannelError, DatabaseError:
        return None


def _publish_mailbox_skill_change(
    state: Any, previous: ChannelConfig | None, current: ChannelConfig | None
) -> None:
    def mailbox_owner(config: ChannelConfig | None) -> str | None:
        if config is not None and mailbox_channels((config,), config.agent_id):
            return config.agent_id
        return None

    if mailbox_owner(previous) != mailbox_owner(current):
        publish_resource_changed(state, RESOURCE_KIND_SKILLS)


async def _saved_channel_config(state: Any, channel_id: str) -> ChannelConfig:
    """Read the config a successful mutation saved, for its response."""
    try:
        return cast(ChannelConfig, await state.runtime.channel_service.get_channel(channel_id))
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _channel_status(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.status"), "channel.status")

    channel_id = _required_string(params, "id")
    try:
        channel_service = state.runtime.channel_service
        config = await channel_service.get_channel(channel_id)
        facts = {
            **await _channel_status_facts(channel_service, config),
            "platform": config.platform,
        }
        if config.email is not None:
            facts["mailbox_access"] = config.email.mailbox_access
        facts["access_review_basis"] = config.access_review_basis
        if config.platform == "telegram" and config.telegram_grants:
            facts["has_telegram_grants"] = True
        return facts
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _channel_status_facts(channel_service: Any, config: ChannelConfig) -> JsonObject:
    """In-memory row facts shared by list and the detailed status read."""
    username = (
        channel_service.telegram_setup.username(config.id) if config.platform == "telegram" else ""
    )
    return {
        "id": config.id,
        **({"telegram_username": username} if isinstance(username, str) and username else {}),
        **_channel_health(channel_service, config),
        "denied_chats": [
            entry.to_dict() for entry in await channel_service.denied_chats_async(config.id)
        ],
        **(
            channel_service.connection_status(config.id)
            if config.platform in {"slack", "mattermost", "whatsapp", "email"}
            else {}
        ),
    }


async def _channel_access_get(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("channel.access.get"), "channel.access.get")
    channel_id = _required_string(params, "id")
    try:
        return cast(JsonObject, await state.runtime.channel_service.channel_access(channel_id))
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _channel_member_tools_set(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"id", "access_scope_id", "policy"}, "channel.member_tools.set")
    channel_id = _required_string(params, "id")
    scope_id = _required_string(params, "access_scope_id") if "access_scope_id" in params else None
    if "policy" not in params:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "policy is required; null restores inheritance")
    try:
        result = await state.runtime.channel_service.set_channel_member_tools(
            channel_id, params["policy"], scope_id
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    return cast(JsonObject, result)


async def _channel_identity_set(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"id", "user_id"}, "channel.identity.set")
    channel_id = _required_string(params, "id")
    user_id = _required_string(params, "user_id")
    try:
        result = await state.runtime.channel_service.set_channel_self_user_id(channel_id, user_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    _LOGGER.info("Channel own identity set (channel=%s)", channel_id)
    return cast(JsonObject, result)


async def _channel_admin_grant(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        {"id", "access_scope_id", "user_id"},
        "channel.admin.grant",
    )
    channel_id = _required_string(params, "id")
    access_scope_id = _required_string(params, "access_scope_id")
    user_id = _required_string(params, "user_id")
    try:
        result = await state.runtime.channel_service.grant_channel_group_admin(
            channel_id,
            access_scope_id,
            user_id,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    _LOGGER.info("Channel group admin granted (channel=%s)", channel_id)
    return cast(JsonObject, result)


async def _channel_admin_revoke(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        {"id", "access_scope_id", "user_id"},
        "channel.admin.revoke",
    )
    channel_id = _required_string(params, "id")
    access_scope_id = _required_string(params, "access_scope_id")
    user_id = _required_string(params, "user_id")
    try:
        result = await state.runtime.channel_service.revoke_channel_group_admin(
            channel_id,
            access_scope_id,
            user_id,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    _LOGGER.info("Channel group admin revoked (channel=%s)", channel_id)
    return cast(JsonObject, result)


def _channel_token_input(params: JsonObject, channel_id: str) -> tuple[str, str | None]:
    if params.get("platform") == "whatsapp":
        if params.get("token_env_var") or "token" in params or "app_token" in params:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "WhatsApp uses QR pairing instead of tokens")
        return "", None
    has_env_var = "token_env_var" in params
    has_managed_token = "token" in params
    if not has_managed_token and params.get("platform") not in ALLOWED_CHANNEL_PLATFORMS:
        return _channel_optional_text(params, "token_env_var"), None
    if has_env_var == has_managed_token:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "channel.create requires exactly one of 'token_env_var' or 'token'",
        )
    if has_managed_token:
        return managed_channel_token_env_var(channel_id), _required_string(params, "token")
    return _required_string(params, "token_env_var"), None


def _channel_optional_text(params: JsonObject, key: str) -> str:
    value = params.get(key, "")
    if not isinstance(value, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{key} must be a string")
    return value.strip()


def _channel_email(params: JsonObject) -> Any:
    """The email account object as sent; Channel validation reports its fields."""
    value = params.get("email")
    if value is not None and not isinstance(value, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.email must be an object")
    return value


def _channel_telegram_grants(params: JsonObject) -> dict[str, list[str]]:
    grants = params.get("telegram_grants", {})
    if not isinstance(grants, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.telegram_grants must be an object")
    return cast(dict[str, list[str]], grants)


def _require_telegram_grant_operator(handler: MutationHandler) -> MutationHandler:
    """Check the caller while still in its request task, before mutation admission."""

    async def run(state: Any, params: JsonObject) -> JsonObject:
        if {"telegram_grants", "telegram_grants_basis"} & params.keys():
            principal = current_principal()
            if principal is None or principal.agent_cli:
                raise RpcError(ACCESS_DENIED, "Only the user can change Telegram chat grants.")
        return await handler(state, params)

    return run


def _channel_app_token_key(params: JsonObject, channel_id: str) -> str:
    if "app_token" in params:
        if params.get("platform") != "slack" or "app_token_env_var" in params:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Use one app token source for Slack")
        return managed_channel_token_env_var(channel_id) + "__APP"
    return _channel_optional_text(params, "app_token_env_var")


async def _whatsapp_status(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"id"}, "channel.whatsapp.status")
    try:
        return cast(
            JsonObject,
            await state.runtime.channel_service.whatsapp_status(_required_string(params, "id")),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _whatsapp_setup(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"id"}, "channel.whatsapp.setup")
    try:
        return cast(
            JsonObject,
            await state.runtime.channel_service.setup_whatsapp(_required_string(params, "id")),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _whatsapp_pair(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"id", "reset"}, "channel.whatsapp.pair")
    try:
        result = await state.runtime.channel_service.pair_whatsapp(
            _required_string(params, "id"), reset=_optional_bool(params, "reset", default=False)
        )
        publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
        return cast(JsonObject, result)
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _whatsapp_account(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"id", "choice", "confirmation"}, "channel.whatsapp.account")
    channel_id = _required_string(params, "id")
    choice = _required_string(params, "choice")
    confirmation = _required_string(params, "confirmation")
    if choice not in {"separate", "transfer"}:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "choice must be separate or transfer")
    try:
        result = await state.runtime.channel_service.select_whatsapp_account(
            channel_id, choice=choice, confirmation=confirmation
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    return cast(JsonObject, result)


def _save_channel_tokens(
    storage: Any, requested: dict[str, str], previous: dict[str, tuple[str, str] | None]
) -> None:
    """Capture the original spellings and record each completed atomic write for rollback."""
    environment = {credential_name_key(k): (k, v) for k, v in storage.load_environment().items()}
    for key, value in requested.items():
        original = environment.get(credential_name_key(key))
        storage.set_data_dir_credential(key, value)
        previous[key] = original


def _credential_result(
    runtime: Any, credential_key: str, token: str, previous: tuple[str, str] | None
) -> JsonObject:
    effective_source = runtime.environment_credential_source(credential_key)
    return {
        "key": credential_key,
        "saved": True,
        "changed": previous is None or previous[1] != token,
        "effective_source": effective_source,
        "applied": effective_source == "data_dir",
    }


async def _restore_channel_tokens(
    runtime: Any, previous: dict[str, tuple[str, str] | None]
) -> None:
    def restore() -> None:
        for key, original in reversed(previous.items()):
            try:
                if original is None:
                    runtime.storage.remove_data_dir_credential(key)
                else:
                    runtime.storage.set_data_dir_credential(*original)
            except Exception:
                _LOGGER.exception("Channel token rollback failed (credential_key=%s)", key)

    await _CHANNEL_WORKERS.run(restore)
    try:
        await runtime.reload_environment_credentials_async()
    except Exception:
        _LOGGER.exception("Channel token rollback could not reload credentials")


def _channel_health(channel_service: Any, config: ChannelConfig) -> JsonObject:
    failure_reason = channel_service.failure_reason(config.id)
    return {
        "enabled": config.enabled,
        "running": bool(channel_service.is_running(config.id)),
        "failed": bool(channel_service.is_failed(config.id)),
        "failure_reason": (
            failure_reason if isinstance(failure_reason, str) and failure_reason else None
        ),
    }


def _validate_channel_agent_exists(state: Any, agent_id: str) -> None:
    try:
        state.runtime.agents.get(agent_id)
    except Exception as error:
        raise ChannelConfigError(f"Unknown agent_id: {agent_id}") from error


def _channel_settings(params: JsonObject) -> JsonObject:
    value = params.get("settings", {})
    if not isinstance(value, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.settings must be an object")
    return copy.deepcopy(value)


def _required_channel_platform(params: JsonObject, key: str) -> str:
    platform = _required_string(params, key)
    if re.fullmatch(r"[a-z][a-z0-9_-]*", platform) is None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be a lowercase platform id",
        )
    return platform


def _optional_channel_dm_scope(params: JsonObject, key: str, *, default: str) -> str:
    if key not in params:
        return default

    dm_scope = _required_string(params, key)
    if dm_scope not in ALLOWED_CHANNEL_DM_SCOPES:
        options = ", ".join(sorted(ALLOWED_CHANNEL_DM_SCOPES))
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be one of: {options}",
        )
    return dm_scope


def _optional_channel_response_mode(params: JsonObject, key: str) -> str:
    if key not in params:
        return "mention"

    response_mode = _required_string(params, key)
    if response_mode not in ALLOWED_CHANNEL_RESPONSE_MODES:
        options = ", ".join(sorted(ALLOWED_CHANNEL_RESPONSE_MODES))
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be one of: {options}",
        )
    return response_mode


def _required_platform_id_list(params: JsonObject, key: str) -> list[str]:
    value = params.get(key)
    if not isinstance(value, list):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be a list of platform ids",
        )

    parsed: list[str] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"params.{key} must contain strings or integers only",
            )
        normalized = str(item).strip()
        if not normalized:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"params.{key} must not contain empty values",
            )
        parsed.append(normalized)
    return parsed


def _optional_platform_id_list(
    params: JsonObject,
    key: str,
    *,
    default: list[str],
) -> list[str]:
    if key not in params:
        return list(default)
    return _required_platform_id_list(params, key)


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return channel RPC handlers."""

    return {
        "channel.list": _list_channels,
        "channel.whatsapp.status": _whatsapp_status,
        "channel.whatsapp.setup": _whatsapp_setup,
        "channel.whatsapp.pair": _whatsapp_pair,
        "channel.whatsapp.account": _whatsapp_account,
        "channel.create": _require_telegram_grant_operator(
            serialized_mutation(
                _create_channel,
                lock_attribute="_settings_mutation_lock",
                admission_lock=_agent_reference_lock,
            )
        ),
        # A token rotation must keep its original Channel and credential slot
        # until rollback or adapter restart finishes.
        "channel.update": _require_telegram_grant_operator(
            serialized_mutation(_update_channel, lock_attribute="_settings_mutation_lock")
        ),
        "channel.delete": serialized_mutation(
            _delete_channel, lock_attribute="_settings_mutation_lock"
        ),
        "channel.enable": _enable_channel,
        "channel.disable": _disable_channel,
        "channel.set_token": serialized_mutation(
            _set_channel_token, lock_attribute="_settings_mutation_lock"
        ),
        "channel.status": _channel_status,
        "channel.access.get": _channel_access_get,
        "channel.member_tools.set": _channel_member_tools_set,
        "channel.identity.set": _channel_identity_set,
        "channel.admin.grant": _channel_admin_grant,
        "channel.admin.revoke": _channel_admin_revoke,
    }
