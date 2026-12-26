"""Completion activity, read acknowledgements and notification policy."""

from __future__ import annotations

from typing import Any

from core.projects import format_agent_address
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_INVALID_REQUEST,
    RpcError,
)
from server.rpc.event_bridge import publish_session_changed
from server.rpc.validation import (
    _reject_unsupported,
    _required_agent_address,
    _required_session_address,
    _required_string,
    _validate_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]


async def _list_session_activity(state: Any, params: JsonObject) -> JsonObject:
    """Return completion-only Session activity for a batch of Agent addresses.

    One Session-store read covers every address. An address without live
    completed Sessions, including an unknown Agent, returns an empty list.
    """
    _reject_unsupported(
        params, rpc_request_fields("session.activity_list"), "session.activity_list"
    )
    requested_addresses = _validate_string_list("agent_ids", params.get("agent_ids"))
    scopes: list[tuple[str | None, str]] = []
    for requested_address in requested_addresses:
        agent_id, project_id = _required_agent_address({"agent_id": requested_address}, "agent_id")
        scopes.append((project_id, agent_id))
    scopes = list(dict.fromkeys(scopes))
    if not scopes:
        return {"agents": []}

    try:
        chat_sessions = state.runtime.chat_sessions
        activity = await chat_sessions.run_async(chat_sessions.list_completion_activity, scopes)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {
        "agents": [
            {
                "agent_id": agent_id,
                "project_id": project_id,
                "sessions": activity[(project_id, agent_id)],
            }
            for project_id, agent_id in scopes
        ]
    }


async def _mark_session_read(state: Any, params: JsonObject) -> JsonObject:
    """Acknowledge displayed Runs, optionally including all earlier results."""
    _reject_unsupported(params, rpc_request_fields("session.mark_read"), "session.mark_read")
    address = _required_session_address(params)
    if sum(field in params for field in ("run_id", "run_ids", "through")) != 1:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Send run_id, 1-200 run_ids, or through")
    try:
        sessions = state.runtime.chat_sessions
        if "through" in params:
            through = _required_string(params, "through")
            activity = await sessions.run_async(
                sessions.notifications.mark_read, address, through=through
            )
        elif "run_ids" in params:
            run_ids = _validate_string_list("run_ids", params["run_ids"])
            if not 1 <= len(run_ids) <= 200:
                raise RpcError(RPC_ERROR_INVALID_REQUEST, "Send 1-200 run_ids")
            activity = await sessions.run_async(sessions.notifications.mark_read, address, run_ids)
        else:
            activity = await sessions.mark_terminal_run_read_async(
                address, _required_string(params, "run_id")
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    return {
        "agent_id": format_agent_address(address.agent_id, address.project_id),
        "session_id": address.session_id,
        **activity,
    }


async def _notification_status(state: Any, params: JsonObject) -> JsonObject:
    from core.automation.cron import CronJobNotFoundError
    from core.sessions.notifications import notification_allowed

    _reject_unsupported(
        params, rpc_request_fields("session.notification_status"), "session.notification_status"
    )
    address = _required_session_address(params)
    run_id = _required_string(params, "run_id")
    sessions = state.runtime.chat_sessions
    try:
        result = await sessions.run_async(sessions.notifications.run_status, address, run_id)
        policy = result.get("policy", "muted")
        if schedule_id := result.get("schedule_id"):
            try:
                policy = state.runtime.cron_service.get_job(schedule_id).notification_policy
            except CronJobNotFoundError:
                policy = "muted"
        return {
            "allowed": bool(
                result["eligible"]
                and not result["is_read"]
                and notification_allowed(policy, result.get("status", ""))
            )
        }
    except Exception as error:
        raise _map_expected_error(error) from error


async def _set_notification_policy(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("session.notification_policy"), "session.notification_policy"
    )
    address = _required_session_address(params)
    policy = _required_string(params, "policy")
    if policy not in {"all", "errors", "muted"}:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "policy must be all, errors or muted")
    try:
        sessions = state.runtime.chat_sessions
        await sessions.run_async(sessions.notifications.set_policy, address, policy)
        result = await sessions.run_async(sessions.summary, address)
    except Exception as error:
        raise _map_expected_error(error) from error
    publish_session_changed(state, address)
    return {"session": result}
