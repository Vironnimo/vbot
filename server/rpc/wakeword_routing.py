"""Select one Desktop and validate wakeword destinations on its server."""

from __future__ import annotations

from typing import Any

from core.computers import ComputerInfo
from core.sessions import SESSION_EPHEMERAL_META_KEY
from core.utils.native_capabilities import qualified_capability_id
from server.access import ACCESS_DENIED, current_principal
from server.rpc._session_reads import resolve_session
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import (
    _reject_unsupported,
    _required_bool,
    _required_session_address,
    _required_string,
)

_CAPABILITY = qualified_capability_id("wakeword", "routing")


async def _check_caller(state: Any, params: dict[str, Any]) -> None:
    principal = current_principal()
    if principal is None:
        raise RpcError(ACCESS_DENIED, "Wakeword routing needs a connected client.")
    if not principal.agent_cli and "caller" not in params:
        return
    caller = params.get("caller")
    if not isinstance(caller, dict):
        raise RpcError(ACCESS_DENIED, "Wakeword routing needs the calling Session.")
    _reject_unsupported(caller, {"agent_id", "session_id"}, "caller")
    address = _required_session_address(caller)
    sessions = state.runtime.chat_sessions
    try:
        exists = await sessions.run_async(sessions.exists, address)
    except Exception as error:
        raise _map_expected_error(error) from error
    if not exists:
        raise RpcError("session_not_found", "The calling Session no longer exists.")


def _select(computers: list[ComputerInfo], requested: str | None) -> ComputerInfo:
    if requested is not None:
        target = next((item for item in computers if item.id == requested), None)
        if target is None:
            raise RpcError(
                "computer_not_found", f"Unknown Desktop {requested!r}. Use wakeword list."
            )
    else:
        choices = [item for item in computers if _CAPABILITY in item.capabilities]
        if not choices:
            if not any(item.online for item in computers):
                raise RpcError(
                    "computer_offline",
                    "No Desktop is connected to this server. "
                    "Open vBot Desktop and connect to this server.",
                )
            raise RpcError(
                "computer_capability_unavailable",
                "No connected Desktop supports Wakeword routing. Check the Desktop version.",
            )
        if len(choices) > 1:
            ids = ", ".join(f"{item.name!r} ({item.id})" for item in choices)
            raise RpcError("computer_ambiguous", f"Choose the Desktop with --computer: {ids}.")
        target = choices[0]
    if not target.online:
        raise RpcError("computer_offline", f"Reconnect Desktop {target.name!r} to this server.")
    if _CAPABILITY not in target.capabilities:
        raise RpcError(
            "computer_capability_unavailable",
            f"Wakeword routing is unavailable on {target.name!r}. Check the Desktop version.",
        )
    return target


def _destination(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Run on the Session worker. A saved fixed address always includes its verified owner."""
    changes: dict[str, Any] = {}
    if "phrase" in params:
        changes["phrase"] = _required_string(params, "phrase")
    if "reset" in params:
        if (
            not _required_bool(params, "reset")
            or {"agent_id", "session", "session_id"} & params.keys()
        ):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Reset cannot include an Agent or Session.")
        return {**changes, "reset": True}
    agent = _required_string(params, "agent_id") if "agent_id" in params else None
    literal = "session_id" in params
    if literal and "session" in params:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose either session or session_id.")
    session_key = "session_id" if literal else "session"
    session = _required_string(params, session_key) if session_key in params else None
    if agent is None and session is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose an Agent or Session.")
    if not literal and session in {"active", "new"}:
        changes["session_behavior"] = session
    elif session is not None:
        if not literal and session == "this":
            caller = params.get("caller")
            if not caller or (agent is not None and agent != caller["agent_id"]):
                raise RpcError(RPC_ERROR_INVALID_REQUEST, "Use this Session with its own Agent.")
            session = caller["session_id"]
            agent = caller["agent_id"]
        address = resolve_session(state, session, agent)
        if address.project_id is not None:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Wakeword needs an Identity Agent's Session.")
        if state.runtime.chat_sessions.metadata_value(address, SESSION_EPHEMERAL_META_KEY):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose a persistent Session for Wakeword.")
        agent = address.agent_id
        changes.update(session_behavior="fixed", session_id=session)
    if agent is not None:
        state.runtime.agents.get(agent)
        changes["agent_id"] = agent
    return changes


async def wakeword_routing(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    action = _required_string(params, "action")
    if action not in {"list", "show", "set"}:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose list, show or set.")
    fields = {"action", "caller"}
    if action != "list":
        fields.add("computer_id")
    if action == "set":
        fields.update({"agent_id", "session", "session_id", "phrase", "reset"})
    _reject_unsupported(params, fields, "voice.wakeword_routing")
    await _check_caller(state, params)
    registry = state.runtime.computers
    computers = [
        item for item in registry.list() if item.id != "server" and item.platform != "android"
    ]
    if action == "list":
        return {
            "computers": [
                {
                    "id": item.id,
                    "name": item.name,
                    "online": item.online,
                    "shared": _CAPABILITY in item.capabilities,
                    # Preserve the JSON schema. Session execution grants do not apply.
                    "allowed": True,
                }
                for item in computers
            ]
        }
    requested = _required_string(params, "computer_id") if "computer_id" in params else None
    target = _select(computers, requested)
    try:
        changes = (
            await state.runtime.chat_sessions.run_async(_destination, state, params)
            if action == "set"
            else {}
        )
        routing = await registry.call(
            target.id, _CAPABILITY, action, changes, timeout=7, instance_id=target.instance_id
        )
    except Exception as error:
        raise _map_expected_error(error) from error
    return {"computer_id": target.id, "computer_name": target.name, "routing": routing}
