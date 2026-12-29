"""Tests for local operator RPC control of interactive Terminal Sessions."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.computers import ComputerError
from core.tools.terminal_manager import TerminalNotFoundError
from server.rpc.errors import RpcError
from server.rpc.methods import build_method_handlers
from server.rpc.terminal_methods import (
    _terminal_forget,
    _terminal_group_create,
    _terminal_group_delete,
    _terminal_group_order,
    _terminal_group_rename,
    _terminal_input,
    _terminal_kill,
    _terminal_list,
    _terminal_move,
    _terminal_read,
    _terminal_start,
)


@pytest.mark.asyncio
async def test_guarded_operator_input_forwards_revision_and_read_is_nonbinding():
    from unittest.mock import AsyncMock

    manager = SimpleNamespace(
        read_for_operator=AsyncMock(
            return_value={"screen": "prompt", "terminal": {"terminal_id": "t"}}
        ),
        send_operator_input=AsyncMock(return_value={"terminal_id": "t"}),
    )
    state = SimpleNamespace(runtime=SimpleNamespace(terminal_manager=manager))
    assert (await _terminal_read(state, {"terminal_id": "t"}))["screen"] == "prompt"
    await _terminal_input(
        state, {"terminal_id": "t", "data": "yes\r", "expected_screen_revision": 4}
    )
    manager.send_operator_input.assert_awaited_once_with("t", "yes\r", expected_screen_revision=4)
    for revision in (True, -1, "4"):
        with pytest.raises(RpcError):
            await _terminal_input(
                state, {"terminal_id": "t", "data": "yes", "expected_screen_revision": revision}
            )
    await _terminal_input(state, {"terminal_id": "t", "data": "go", "expected_program": "codex"})
    manager.send_operator_input.assert_awaited_with("t", "go", expected_program="codex")
    for program in ("", 7):
        with pytest.raises(RpcError, match="expected_program"):
            await _terminal_input(
                state, {"terminal_id": "t", "data": "go", "expected_program": program}
            )


@pytest.mark.asyncio
async def test_input_for_a_program_that_is_not_running_has_its_own_error_code():
    from unittest.mock import AsyncMock

    from core.tools.terminal_manager import TerminalProgramNotRunningError

    error = TerminalProgramNotRunningError("codex is not running in this Terminal")
    manager = SimpleNamespace(send_operator_input=AsyncMock(side_effect=error))
    state = SimpleNamespace(runtime=SimpleNamespace(terminal_manager=manager))
    with pytest.raises(RpcError) as raised:
        await _terminal_input(
            state, {"terminal_id": "t", "data": "go", "expected_program": "codex"}
        )
    assert raised.value.code == "terminal_program_not_running"
    assert "codex is not running" in raised.value.message
    manager.send_operator_input.side_effect = ComputerError(
        "computer_connection_lost", "The input outcome is unknown; inspect the screen first."
    )
    with pytest.raises(RpcError) as disconnected:
        await _terminal_input(state, {"terminal_id": "t", "data": "go"})
    assert disconnected.value.code == "computer_connection_lost"
    assert "unknown" in disconnected.value.message


class FakeTerminalManager:
    def __init__(self) -> None:
        self.inputs: list[tuple[str, str]] = []
        self.kills: list[str] = []
        self.forgotten: list[str] = []
        self.starts: list[dict[str, Any]] = []
        self.groups: list[dict[str, Any]] = []
        self.group_creates: list[str] = []
        self.group_renames: list[tuple[str, str]] = []
        self.group_deletes: list[str] = []
        self.group_orders: list[tuple[str, list[str]]] = []
        self.moves: list[tuple[str, str | None]] = []

    def list_groups_for_operator(self) -> list[dict[str, Any]]:
        return list(self.groups)

    async def create_group_for_operator(self, name: str) -> dict[str, Any]:
        self.group_creates.append(name)
        group = {"group_id": "group-1", "name": name, "kind": "user"}
        self.groups.append(group)
        return group

    async def rename_group_for_operator(self, group_id: str, name: str) -> dict[str, Any]:
        self.group_renames.append((group_id, name))
        return {"group_id": group_id, "name": name, "kind": "user"}

    async def delete_group_for_operator(self, group_id: str) -> dict[str, Any]:
        self.group_deletes.append(group_id)
        return {"group_id": group_id, "terminals_moved": 1}

    async def move_for_operator(self, terminal_id: str, group_id: str | None) -> dict[str, Any]:
        if group_id == "missing":
            raise TerminalNotFoundError("Terminal group not found: missing")
        self.moves.append((terminal_id, group_id))
        return {"terminal_id": terminal_id, "group_id": group_id or "auto:manual"}

    async def set_group_order_for_operator(self, group_id: str, order: list[str]) -> dict[str, Any]:
        self.group_orders.append((group_id, order))
        return {"group_id": group_id, "order": list(order)}

    def list_for_operator(self) -> list[dict[str, Any]]:
        return [{"terminal_id": "term-1", "state": "working"}]

    def list_operator_launch_history(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "launch-1",
                "command": "codex",
                "args": ["--profile", "work"],
                "workdir": "~/repo",
                "used_at": "2026-08-08T10:00:00+00:00",
            }
        ]

    async def send_operator_input(self, terminal_id: str, data: str) -> dict[str, Any]:
        self.inputs.append((terminal_id, data))
        return {"terminal_id": terminal_id, "state": "working"}

    async def spawn_for_operator(self, **kwargs: Any) -> dict[str, Any]:
        self.starts.append(kwargs)
        return {"terminal_id": "manual-1", "state": "ready", "owner": None}

    async def kill_for_operator(self, terminal_id: str) -> dict[str, Any]:
        self.kills.append(terminal_id)
        return {"terminal_id": terminal_id, "state": "exited"}

    async def forget_for_operator(self, terminal_id: str) -> dict[str, Any]:
        self.forgotten.append(terminal_id)
        return {"terminal_id": terminal_id, "state": "exited"}


def _state(manager: FakeTerminalManager) -> SimpleNamespace:
    return SimpleNamespace(runtime=SimpleNamespace(terminal_manager=manager))


@pytest.mark.asyncio
async def test_terminal_operator_handlers_project_list_input_and_kill() -> None:
    manager = FakeTerminalManager()
    state = _state(manager)

    assert _terminal_list(state, {}) == {
        "groups": manager.list_groups_for_operator(),
        "terminals": [{"terminal_id": "term-1", "state": "working"}],
        "launch_history": manager.list_operator_launch_history(),
    }
    assert await _terminal_start(
        state,
        {
            "command": "codex",
            "args": ["--profile", "work space"],
            "workdir": "~/repo",
            "columns": 100,
            "rows": 30,
        },
    ) == {
        "terminal": {"terminal_id": "manual-1", "state": "ready", "owner": None},
        "launch_history": manager.list_operator_launch_history(),
    }
    assert await _terminal_input(state, {"terminal_id": "term-1", "data": "status\r"}) == {
        "terminal": {"terminal_id": "term-1", "state": "working"}
    }
    assert await _terminal_kill(state, {"terminal_id": "term-1"}) == {
        "terminal": {"terminal_id": "term-1", "state": "exited"}
    }
    assert await _terminal_forget(state, {"terminal_id": "term-1"}) == {
        "terminal": {"terminal_id": "term-1", "state": "exited"}
    }
    assert manager.inputs == [("term-1", "status\r")]
    assert manager.kills == ["term-1"]
    assert manager.forgotten == ["term-1"]
    assert manager.starts == [
        {
            "command": "codex",
            "arguments": ["--profile", "work space"],
            "cwd": Path("~/repo").expanduser(),
            "launch_workdir": "~/repo",
            "computer_id": None,
            "group_id": None,
            "columns": 100,
            "rows": 30,
        }
    ]
    await _terminal_start(state, {"computer_id": "pc_laptop", "workdir": "~/repo"})
    assert manager.starts[-1]["computer_id"] == "pc_laptop"
    assert manager.starts[-1]["cwd"] is None
    assert manager.starts[-1]["launch_workdir"] == "~/repo"


@pytest.mark.asyncio
async def test_terminal_operator_handlers_validate_and_register_contract() -> None:
    manager = FakeTerminalManager()
    state = _state(manager)

    with pytest.raises(RpcError) as list_error:
        _terminal_list(state, {"extra": True})
    assert list_error.value.code == "invalid_request"
    with pytest.raises(RpcError) as start_error:
        await _terminal_start(state, {"args": ["valid", 1]})
    assert start_error.value.code == "invalid_request"
    with pytest.raises(RpcError) as blank_command_error:
        await _terminal_start(state, {"command": "   "})
    assert blank_command_error.value.code == "invalid_request"
    with pytest.raises(RpcError) as name_error:
        await _terminal_start(state, {"name": "joe"})
    assert name_error.value.code == "invalid_request"
    with pytest.raises(RpcError) as blank_argument_error:
        await _terminal_start(state, {"args": ["  "]})
    assert blank_argument_error.value.code == "invalid_request"

    handlers = build_method_handlers()
    assert {
        "terminal.list",
        "terminal.programs",
        "terminal.start",
        "terminal.input",
        "terminal.kill",
        "terminal.forget",
        "terminal.group.create",
        "terminal.group.rename",
        "terminal.group.delete",
        "terminal.group.order",
        "terminal.move",
    } <= set(handlers)


@pytest.mark.asyncio
async def test_terminal_group_handlers_create_rename_delete_order_and_move() -> None:
    manager = FakeTerminalManager()
    state = _state(manager)

    assert await _terminal_group_create(state, {"name": "Work"}) == {
        "group": {"group_id": "group-1", "name": "Work", "kind": "user"}
    }
    assert manager.group_creates == ["Work"]

    assert await _terminal_group_rename(state, {"group_id": "group-1", "name": "Dev"}) == {
        "group": {"group_id": "group-1", "name": "Dev", "kind": "user"}
    }
    assert manager.group_renames == [("group-1", "Dev")]

    assert await _terminal_group_delete(state, {"group_id": "group-1"}) == {
        "group_id": "group-1",
        "terminals_moved": 1,
    }
    assert manager.group_deletes == ["group-1"]

    assert await _terminal_group_order(
        state, {"group_id": "group-1", "order": ["term-2", "term-1"]}
    ) == {
        "group_id": "group-1",
        "order": ["term-2", "term-1"],
    }
    assert manager.group_orders == [("group-1", ["term-2", "term-1"])]

    assert await _terminal_move(state, {"terminal_id": "term-1", "group_id": "group-1"}) == {
        "terminal": {"terminal_id": "term-1", "group_id": "group-1"}
    }
    # null lifts the pin; the group_id must still be sent.
    await _terminal_move(state, {"terminal_id": "term-1", "group_id": None})
    assert manager.moves == [("term-1", "group-1"), ("term-1", None)]
    for params in ({"terminal_id": "term-1"}, {"terminal_id": "term-1", "group_id": "missing"}):
        with pytest.raises(RpcError) as move_error:
            await _terminal_move(state, params)
        assert move_error.value.code == "invalid_request"

    with pytest.raises(RpcError) as blank_name_error:
        await _terminal_group_create(state, {"name": "   "})
    assert blank_name_error.value.code == "invalid_request"
    with pytest.raises(RpcError) as bad_order_error:
        await _terminal_group_order(state, {"group_id": "group-1", "order": [1, 2]})
    assert bad_order_error.value.code == "invalid_request"
