"""Local operator RPC handlers for interactive Terminal Sessions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.tools.terminal_manager import (
    TERMINAL_DEFAULT_COLUMNS,
    TERMINAL_DEFAULT_ROWS,
    TERMINAL_GROUP_NAME_MAX_CHARS,
    TERMINAL_INPUT_MAX_CHARS,
    TERMINAL_MAX_COLUMNS,
    TERMINAL_MAX_ROWS,
    TERMINAL_MIN_COLUMNS,
    TERMINAL_MIN_ROWS,
    TerminalManagerError,
)
from server.live._context import LIVE_OUTPUT_MASKER
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import (
    _optional_string,
    _reject_unsupported,
    _required_string,
    _required_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]


def _terminal_list(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("terminal.list"), "terminal.list")
    manager = _terminal_manager(state)
    return {
        "groups": manager.list_groups_for_operator(),
        "terminals": manager.list_for_operator(),
        "launch_history": manager.list_operator_launch_history(),
    }


async def _terminal_programs(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("terminal.programs"), "terminal.programs")
    return {"running": await _terminal_manager(state).running_programs_for_operator()}


async def _terminal_read(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("terminal.read"), "terminal.read")
    try:
        terminal_id = _required_string(params, "terminal_id")
        manager = _terminal_manager(state)
        live_masker = LIVE_OUTPUT_MASKER.get()
        if live_masker:
            return dict(await manager.read_for_operator(terminal_id, live_masker=live_masker()))
        return dict(await manager.read_for_operator(terminal_id))
    except TerminalManagerError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


async def _terminal_group_create(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("terminal.group.create"), "terminal.group.create"
    )
    name = _group_name_param(params)
    try:
        group = await _terminal_manager(state).create_group_for_operator(name)
    except (ValueError, TerminalManagerError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    return {"group": group}


async def _terminal_group_rename(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("terminal.group.rename"), "terminal.group.rename"
    )
    group_id = _required_string(params, "group_id")
    name = _group_name_param(params)
    try:
        group = await _terminal_manager(state).rename_group_for_operator(group_id, name)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except TerminalManagerError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    return {"group": group}


async def _terminal_group_delete(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("terminal.group.delete"), "terminal.group.delete"
    )
    group_id = _required_string(params, "group_id")
    try:
        result = await _terminal_manager(state).delete_group_for_operator(group_id)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except TerminalManagerError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    return {
        "group_id": str(result.get("group_id")),
        "terminals_moved": result.get("terminals_moved"),
    }


async def _terminal_move(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("terminal.move"), "terminal.move")
    terminal_id = _required_string(params, "terminal_id")
    if "group_id" not in params:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.group_id is required (null to unpin the terminal)"
        )
    group_id = params["group_id"]
    if group_id is not None and (not isinstance(group_id, str) or not group_id):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.group_id must be a string or null")
    try:
        terminal = await _terminal_manager(state).move_for_operator(terminal_id, group_id)
    except (ValueError, TerminalManagerError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    return {"terminal": terminal}


async def _terminal_group_order(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("terminal.group.order"), "terminal.group.order")
    group_id = _required_string(params, "group_id")
    order = _required_string_list(params, "order")
    try:
        result = await _terminal_manager(state).set_group_order_for_operator(group_id, order)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except TerminalManagerError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    return {"group_id": str(result.get("group_id")), "order": list(result.get("order", []))}


async def _terminal_start(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        {"command", "args", "workdir", "group_id", "columns", "rows", "computer_id"},
        "terminal.start",
    )
    command = _optional_string(params, "command")
    workdir = _optional_string(params, "workdir")
    computer_id = _optional_string(params, "computer_id")
    group_id = _optional_string(params, "group_id")
    arguments = _optional_arguments(params)
    columns = (
        _required_integer(params, "columns") if "columns" in params else TERMINAL_DEFAULT_COLUMNS
    )
    rows = _required_integer(params, "rows") if "rows" in params else TERMINAL_DEFAULT_ROWS
    if not TERMINAL_MIN_COLUMNS <= columns <= TERMINAL_MAX_COLUMNS:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.columns must be between {TERMINAL_MIN_COLUMNS} and {TERMINAL_MAX_COLUMNS}",
        )
    if not TERMINAL_MIN_ROWS <= rows <= TERMINAL_MAX_ROWS:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.rows must be between {TERMINAL_MIN_ROWS} and {TERMINAL_MAX_ROWS}",
        )
    if command is not None and not command.strip():
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.command must not be empty when provided",
        )
    if any(not argument.strip() for argument in arguments):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.args must not contain empty arguments",
        )
    try:
        terminal = await _terminal_manager(state).spawn_for_operator(
            command=command,
            arguments=arguments,
            cwd=(
                Path(workdir).expanduser()
                if workdir is not None and computer_id in (None, "server")
                else None
            ),
            launch_workdir=workdir,
            group_id=group_id.strip() if group_id else None,
            columns=columns,
            rows=rows,
            computer_id=computer_id,
        )
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {
        "terminal": terminal,
        "launch_history": _terminal_manager(state).list_operator_launch_history(),
    }


async def _terminal_input(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        {"terminal_id", "data", "expected_screen_revision", "expected_program"},
        "terminal.input",
    )
    terminal_id = _required_string(params, "terminal_id")
    data = _required_string(params, "data")
    if len(data) > TERMINAL_INPUT_MAX_CHARS:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.data must not exceed {TERMINAL_INPUT_MAX_CHARS} characters",
        )
    try:
        kwargs: JsonObject = {}
        if "expected_screen_revision" in params:
            revision = _required_integer(params, "expected_screen_revision")
            if revision < 0:
                raise ValueError("expected_screen_revision must be non-negative")
            kwargs["expected_screen_revision"] = revision
        # Written only while this program runs in the Terminal.
        if (program := _optional_string(params, "expected_program")) is not None:
            kwargs["expected_program"] = program
        terminal = await _terminal_manager(state).send_operator_input(terminal_id, data, **kwargs)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"terminal": terminal}


async def _terminal_kill(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("terminal.kill"), "terminal.kill")
    terminal_id = _required_string(params, "terminal_id")
    try:
        terminal = await _terminal_manager(state).kill_for_operator(terminal_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"terminal": terminal}


async def _terminal_forget(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("terminal.forget"), "terminal.forget")
    terminal_id = _required_string(params, "terminal_id")
    try:
        terminal = await _terminal_manager(state).forget_for_operator(terminal_id)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"terminal": terminal}


def _required_integer(params: JsonObject, key: str) -> int:
    value = params.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{key} must be an integer")
    return value


def _group_name_param(params: JsonObject) -> str:
    name = _required_string(params, "name")
    if not name.strip():
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.name must not be empty when provided",
        )
    if len(name.strip()) > TERMINAL_GROUP_NAME_MAX_CHARS:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.name must be at most {TERMINAL_GROUP_NAME_MAX_CHARS} characters",
        )
    return name.strip()


def _optional_arguments(params: JsonObject) -> list[str]:
    value = params.get("args", [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.args must be a list of strings",
        )
    return value


def _terminal_manager(state: Any) -> Any:
    return state.runtime.terminal_manager


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return interactive Terminal operator handlers."""

    return {
        "terminal.list": _terminal_list,
        "terminal.read": _terminal_read,
        "terminal.programs": _terminal_programs,
        "terminal.start": _terminal_start,
        "terminal.input": _terminal_input,
        "terminal.kill": _terminal_kill,
        "terminal.forget": _terminal_forget,
        "terminal.move": _terminal_move,
        "terminal.group.create": _terminal_group_create,
        "terminal.group.rename": _terminal_group_rename,
        "terminal.group.delete": _terminal_group_delete,
        "terminal.group.order": _terminal_group_order,
    }
