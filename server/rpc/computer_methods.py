"""Operator computer discovery, phone grants, SSH setup checks and registration removal."""

from __future__ import annotations

from typing import Any

from server.access import ACCESS_DENIED, current_principal
from server.extension_services import is_extension_service_call
from server.rpc._session_execution import checked_ssh_directory, optional_ssh_directory
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import _reject_unsupported, rpc_request_fields


def _list(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    _reject_unsupported(params, rpc_request_fields("computers.list"), "computers.list")
    return {"computers": [item.describe() for item in state.runtime.computers.list()]}


async def _check_ssh_directory(_state: Any, params: dict[str, Any]) -> dict[str, Any]:
    _reject_unsupported(params, {"ssh_directory"}, "computers.check_ssh_directory")
    directory = optional_ssh_directory(params, None)
    if directory is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.ssh_directory is required.")
    checked = await checked_ssh_directory(directory)
    return {"ssh_directory": checked.to_dict()}


async def _remove(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    computer_id = params.get("id")
    if set(params) != {"id"} or not isinstance(computer_id, str) or not computer_id:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "computers.remove needs only the computer id")
    # Like Device management, only an operator request may remove a computer;
    # in-process Agent or Live dispatch has no principal.
    if current_principal() is None:
        raise RpcError(ACCESS_DENIED, "Removing a computer needs a request from a signed-in client")
    try:
        await state.runtime.computers.forget(computer_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"removed": computer_id}


def _phone_id(params: dict[str, Any]) -> str:
    principal = current_principal()
    if (
        principal is None
        or principal.kind == "open"
        or principal.agent_cli
        or is_extension_service_call()
    ):
        raise RpcError(ACCESS_DENIED, "Phone access settings require a signed-in operator.")
    computer_id = params.get("id")
    if not isinstance(computer_id, str) or not computer_id:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "The phone's computer id is required.")
    return computer_id


async def _phone_agents(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    _reject_unsupported(params, {"id"}, "computers.phone_agents")
    computer_id = _phone_id(params)
    try:
        return {"agents": await state.runtime.computers.phone_agents(computer_id)}
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _set_phone_agent(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    _reject_unsupported(
        params, {"id", "agent_id", "created_at", "allowed"}, "computers.set_phone_agent"
    )
    computer_id = _phone_id(params)
    agent_id, created_at, allowed = (
        params.get("agent_id"),
        params.get("created_at"),
        params.get("allowed"),
    )
    if (
        not isinstance(agent_id, str)
        or not agent_id
        or not isinstance(created_at, str)
        or not created_at
        or not isinstance(allowed, bool)
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "The Agent id, creation timestamp and allowed flag are required.",
        )
    computers = state.runtime.computers
    try:
        await computers.set_phone_agent(computer_id, agent_id, created_at, allowed)
        return {"agents": await computers.phone_agents(computer_id)}
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def method_handlers() -> dict[str, RpcMethodHandler]:
    return {
        "computers.list": _list,
        "computers.check_ssh_directory": _check_ssh_directory,
        "computers.remove": _remove,
        "computers.phone_agents": _phone_agents,
        "computers.set_phone_agent": _set_phone_agent,
    }
