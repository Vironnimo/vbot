"""Telegram setup for operators and Session-bound requests from the Agent CLI."""

from __future__ import annotations

from typing import Any

from core.channels import ChannelConfigError, managed_channel_token_env_var
from core.secrets import credential_name_key
from core.sessions.errors import SessionNotFoundError
from server.access import ACCESS_DENIED, current_principal
from server.events import RESOURCE_KIND_CHANNELS
from server.extension_services import is_extension_service_call
from server.rpc._mutations import JsonObject, MutationHandler, serialized_mutation
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.channel_methods import _access_review_basis, _create_channel, _set_channel_token
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.validation import (
    _optional_bool,
    _optional_string,
    _reject_unsupported,
    _required_session_address,
    _required_string,
)


def _client(*, operator_only: bool = False) -> bool:
    """Check the request task before mutation admission. Return the Agent CLI marker."""
    principal = current_principal()
    if principal is None or is_extension_service_call():
        raise RpcError(ACCESS_DENIED, "Telegram setup needs a connected client.")
    if operator_only and principal.agent_cli:
        raise RpcError(ACCESS_DENIED, "Only the user can complete Telegram setup.")
    return principal.agent_cli


async def _session(state: Any, caller: JsonObject, *, active: bool) -> str:
    """Never attach the card to a replacement Session with the same public address."""
    _reject_unsupported(caller, {"agent_id", "session_id", "project_id"}, "Telegram Session")
    if project := _optional_string(caller, "project_id"):
        agent = _required_string(caller, "agent_id")
        caller = {**caller, "agent_id": f"{agent}@{project}"}
    address = _required_session_address(caller)
    session = await state.runtime.chat_sessions.get_async(address)
    generation = session.generation_id
    if not isinstance(generation, str) or not generation:
        raise RpcError(ACCESS_DENIED, "Telegram setup needs a live Session.")
    if active:
        run = state.chat_runs.active_run(
            agent_id=address.agent_id, project_id=address.project_id, session_id=address.session_id
        )
        if run is None or run.expected_session_generation_id not in {None, generation}:
            raise RpcError(
                ACCESS_DENIED, "Telegram setup needs an active Run in the calling Session."
            )
    return generation


async def _caller(state: Any, params: JsonObject) -> str:
    if not _client():
        if "caller" in params:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Only the Agent CLI supplies a caller.")
        return ""
    caller = params.get("caller")
    if not isinstance(caller, dict):
        raise RpcError(ACCESS_DENIED, "Telegram setup needs the calling Session.")
    return await _session(state, caller, active=True)


def _public(snapshot: JsonObject) -> JsonObject:
    # Even a repeated begin can return an existing request that has reached confirmation.
    return {k: v for k, v in snapshot.items() if k not in {"link", "confirmation"}}


async def _agents(runtime: Any, *, require_complete: bool) -> list[JsonObject]:
    roster = await runtime.chat_sessions.run_async(runtime.agents.personal_roster)
    if require_complete:
        roster.require_complete()
    return [
        {
            "id": agent.id,
            "name": agent.name or agent.id,
            "kind": roster.placements[agent.id]["kind"],
            "placement": roster.placements[agent.id],
            "created_at": agent.incarnation,
        }
        for agent in roster.agents
    ]


async def _begin(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"mode", "id", "agent_id", "caller"}, "channel.telegram.setup")
    mode = _optional_string(params, "mode") or "connect"
    if mode not in {"connect", "invite", "group", "rotate"}:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose connect, invite, group or rotate.")
    if (mode == "connect" and "id" in params) or (mode != "connect" and "agent_id" in params):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "Choose an Agent for a new bot or an existing Channel."
        )
    channel_id = "" if mode == "connect" else _required_string(params, "id")
    agent_id = _optional_string(params, "agent_id") or ""
    session = await _caller(state, params)
    runtime = state.runtime
    agents = await _agents(runtime, require_complete=mode == "connect")
    snapshot = await runtime.channel_service.telegram_setup.begin(
        mode=mode, channel_id=channel_id, agent_id=agent_id, session=session, agents=agents
    )
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    return _public(snapshot)


async def _pending(state: Any, params: JsonObject) -> JsonObject:
    _client(operator_only=True)
    try:
        session = await _session(state, params, active=False)
    except SessionNotFoundError:
        return {"setup_id": None}
    setup = state.runtime.channel_service.telegram_setup
    setup_id = setup.pending(session)
    if setup_id is None:
        return {"setup_id": None}
    snapshot = setup.status(setup_id, public=True, session=session)
    return {"setup_id": setup_id, "expires_at": snapshot["expires_at"]}


async def _status(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"setup_id", "caller", "public"}, "channel.telegram.status")
    setup_id = _required_string(params, "setup_id")
    session = await _caller(state, params)
    public = _optional_bool(params, "public", default=False) or bool(session)
    setup = state.runtime.channel_service.telegram_setup
    snapshot: JsonObject = setup.status(setup_id, public=public, session=session)
    # Read the current roster for the choice, never during link polling.
    if snapshot["mode"] == "connect" and snapshot["phase"] == "confirm":
        agents = await _agents(state.runtime, require_complete=True)
        snapshot = setup.status(setup_id, public=public, session=session, agents=agents)
    return _public(snapshot) if public else snapshot


async def _commit(
    state: Any, mode: str, channel_id: str, agent_id: str, token: str, chat_id: str
) -> None:
    """Use the existing rollback and reload path, only for this bot's dedicated slot."""
    runtime = state.runtime
    service = runtime.channel_service
    managed_key = managed_channel_token_env_var(channel_id)
    if mode == "rotate":
        saved = await service.get_channel(channel_id)
        if saved.platform != "telegram":
            raise ChannelConfigError("The Channel changed. Start Telegram setup again.")
        key = credential_name_key(saved.token_env_var)
    else:
        key = managed_key
    for channel in await service.list_channels_async():
        if channel.id == channel_id and mode == "rotate":
            continue
        if key in {
            credential_name_key(channel.token_env_var),
            credential_name_key(channel.app_token_env_var),
        }:
            raise ChannelConfigError(
                "Another Channel uses this bot's credential. Assign it a separate token first."
            )
    if runtime.environment_credential_source(key) == "process_environment":
        raise ChannelConfigError(
            "The server environment overrides this bot's token. Update it there and restart vBot."
        )
    if mode == "rotate":
        if key != managed_key:
            raise ChannelConfigError(
                "This bot uses a named credential. Update it in Settings > Secrets > Credentials."
            )
        await _set_channel_token(state, {"id": channel_id, "token": token}, publish_channels=False)
    elif mode == "connect":
        await _create_channel(
            state,
            {
                "id": channel_id,
                "agent_id": agent_id,
                "token": token,
                "platform": "telegram",
                "allowed_chat_ids": [chat_id],
            },
            publish_channels=False,
        )
    else:
        raise ChannelConfigError("Unexpected Telegram setup operation.")


async def _confirm(state: Any, params: JsonObject) -> JsonObject:
    async def commit(mode: str, channel: str, agent: str, token: str, chat: str) -> None:
        await _commit(state, mode, channel, agent, token, chat)

    snapshot: JsonObject = await state.runtime.channel_service.telegram_setup.step(
        _required_string(params, "setup_id"),
        "confirm",
        confirmation=_required_string(params, "confirmation"),
        agent_id=_optional_string(params, "agent_id") or "",
        commit=commit,
    )
    # Publish only once the setup has also stopped appearing in its Session.
    publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    return snapshot


_confirm_serialized = serialized_mutation(
    _confirm, lock_attribute="_settings_mutation_lock", admission_lock=_agent_reference_lock
)


async def _step(state: Any, params: JsonObject) -> JsonObject:
    action = _required_string(params, "action")
    setup_id = _required_string(params, "setup_id")
    _client(operator_only=action != "cancel")
    fields = {
        "token": {"token"},
        "manage": {"manager_id", "name", "username", "enable_management"},
        "confirm": {"agent_id", "confirmation"},
        "cancel": {"caller"},
        "reset": set(),
        "relink": {"confirmation"},
    }
    if action not in fields:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "Choose token, manage, confirm, cancel, reset or relink."
        )
    _reject_unsupported(params, {"action", "setup_id"} | fields[action], "channel.telegram.step")
    if action == "confirm":
        return await _confirm_serialized(state, params)
    options: JsonObject = {}
    if action == "token":
        options["token"] = _required_string(params, "token").strip()
    elif action == "relink":
        options["confirmation"] = _required_string(params, "confirmation")
    elif action == "manage":
        for key in ("manager_id", "name", "username"):
            options[key] = _required_string(params, key)
        options["enable_management"] = _optional_bool(params, "enable_management", default=False)
    elif action == "cancel":
        options["session"] = await _caller(state, params)
    snapshot: JsonObject = await state.runtime.channel_service.telegram_setup.step(
        setup_id, action, **options
    )
    if snapshot["phase"] in {"done", "cancelled", "expired"}:
        publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    return _public(snapshot) if options.get("session") else snapshot


async def _directory(state: Any, params: JsonObject) -> JsonObject:
    _client()
    _reject_unsupported(params, {"id"}, "channel.telegram.directory")
    result: JsonObject = await state.runtime.channel_service.telegram_setup.directory(
        _required_string(params, "id")
    )
    return result


async def _revoke(state: Any, params: JsonObject) -> JsonObject:
    result: JsonObject = await state.runtime.channel_service.telegram_setup.revoke(
        _required_string(params, "id"),
        _required_string(params, "chat_id"),
        access_review_basis=_access_review_basis(params),
    )
    if result["removed"]:
        publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    return result


_revoke_serialized = serialized_mutation(
    _revoke, lock_attribute="_settings_mutation_lock", admission_lock=_agent_reference_lock
)


async def _revoke_access(state: Any, params: JsonObject) -> JsonObject:
    _client()
    _reject_unsupported(params, {"id", "chat_id", "access_review_basis"}, "channel.telegram.revoke")
    return await _revoke_serialized(state, params)


def _handle(handler: MutationHandler) -> RpcMethodHandler:
    async def run(state: Any, params: JsonObject) -> JsonObject:
        try:
            return await handler(state, params)
        except RpcError:
            raise
        except Exception as exc:
            raise _map_expected_error(exc) from exc

    return run


def method_handlers() -> dict[str, RpcMethodHandler]:
    return {
        "channel.telegram.setup": _handle(_begin),
        "channel.telegram.pending": _handle(_pending),
        "channel.telegram.status": _handle(_status),
        "channel.telegram.step": _handle(_step),
        "channel.telegram.directory": _handle(_directory),
        "channel.telegram.revoke": _handle(_revoke_access),
    }
