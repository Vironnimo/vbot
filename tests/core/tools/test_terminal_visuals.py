"""The Agent's styled terminal screen, through registered Tool dispatch."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.permissions import PermissionBoundary
from core.providers._tool_result_text import tool_result_text
from core.tools.terminal_manager import TerminalManager
from core.tools.tools import JsonObject
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.terminal_helpers import call, make_context
from tests.core.tools.terminal_helpers import manager as manager
from tests.core.tools.terminal_manager_helpers import AdapterFactory


@pytest.mark.asyncio
async def test_terminal_reports_a_menu_selection_drawn_only_in_color(
    manager: tuple[TerminalManager, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminal, factory = manager
    context = make_context(tmp_path, result_persisted_hook=lambda acknowledge: acknowledge())
    columns, rows = 40, 10

    background = "\x1b[48;2;22;91;156m"
    factory.initial_output = f"\x1b[?25l{background}Alpha   \x1b[m\r\nBravo\r\nTab to switch"
    start = await call(
        terminal,
        context,
        {"action": "start", "command": "fake-tui", "columns": columns, "rows": rows},
    )
    terminal_id = start["data"]["terminal_id"]
    request = {"action": "status", "terminal_id": terminal_id}
    adapter = factory.adapters[0]
    original_write = adapter.write

    def menu_input(text: str) -> None:
        original_write(text)
        if text == "\t":
            # Only the two changed rows repaint. The instruction on row 3 stays put.
            adapter.emit(f"\x1b[1;1HAlpha   \x1b[2;1H{background}Bravo   \x1b[m")
        elif text == "\x1b":
            adapter.emit("\x1b[2J\x1b[HPlain text")

    monkeypatch.setattr(adapter, "write", menu_input)
    for selection in (1, 2):
        if selection == 1:
            interaction = start
        else:
            interaction = await call(
                terminal, context, {"action": "input", "terminal_id": terminal_id, "key": "tab"}
            )
            assert adapter.writes == ["\t"]
        status = await call(terminal, context, request)
        expected_rows = ["Alpha", "Bravo", "Tab to switch"]
        expected_rows[selection - 1] = background + expected_rows[selection - 1] + "   \x1b[m"
        expected_output = (
            factory.initial_output
            if selection == 1
            else f"\x1b[1;1HAlpha   \x1b[2;1H{background}Bravo   \x1b[m"
        )
        assert interaction["data"]["output"] == expected_output
        assert not {"screen", "history", "styles"} & interaction["data"].keys()
        assert tool_result_text(json.dumps(interaction)).endswith(expected_output)
        assert status["data"]["screen"] == "\n".join(expected_rows)
        assert "styles" not in status["data"] and not status["artifacts"]

    plain = await call(
        terminal, context, {"action": "input", "terminal_id": terminal_id, "key": "escape"}
    )
    assert plain["data"]["output"] == "\x1b[2J\x1b[HPlain text" and "styles" not in plain["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("alternate", [False, True])
async def test_status_keeps_the_entire_styled_viewport_and_pages_only_history(
    manager: tuple[TerminalManager, AdapterFactory],
    tmp_path: Path,
    alternate: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminal, factory = manager
    # Each whole row fits, but all the color changes together exceed one Tool result.
    colors = "\x1b[38;2;127;37;211mR\x1b[38;2;13;211;223mG" * 90 + "\x1b[m"
    lines = [f"{i:02d}: {colors}" for i in range(32)]
    height = 16
    factory.initial_output = "\x1b[?25l" + ("\x1b[?1049h" if alternate else "") + "\r\n".join(lines)
    callbacks: list[Callable[[], None]] = []
    context = make_context(tmp_path, result_persisted_hook=callbacks.append)
    start = await call(
        terminal,
        context,
        {"action": "start", "command": "fake-tui", "columns": 200, "rows": height},
    )
    assert start["ok"], start["error"]
    assert "status" in start["data"]["note"]
    terminal_id = start["data"]["terminal_id"]
    # Before either receipt is durable, Python can still read the entire update.
    python = replace(context, programmatic=True)
    wait = {"action": "wait", "terminal_id": terminal_id, "pattern": "31: RG", "timeout": 1}
    update = (await call(terminal, python, wait))["data"]
    assert update["output"] == factory.initial_output
    callbacks.pop()()
    callbacks.pop()()
    status_request = {"action": "status", "terminal_id": terminal_id}
    data = (await call(terminal, context, status_request))["data"]
    assert (data["columns"], data["rows"]) == (200, height)
    assert len(data["screen"]) > 30_000
    assert data["screen"].split("\n") == lines[-height:]
    assert "next_screen_request" not in data and "history" not in data
    assert "scrollback" not in data and len(callbacks) == 1
    callbacks.pop()()

    if not alternate:
        # A default status keeps the newest history, an addressed page reads forward.
        status = (await call(terminal, context, {**status_request, "lines": height}))["data"]
        history = status["history"].split("\n")
        assert 0 < len(history) < height and history == lines[height - len(history) : height]
        scrollback = status["scrollback"]
        assert scrollback["end_line"] == height and scrollback["start_line"] == height - len(
            history
        )
        prior = (await call(terminal, context, scrollback["older_request"]))["data"]
        assert prior["history"].split("\n") == lines[: prior["scrollback"]["end_line"]]
        assert prior["scrollback"]["newer_request"]["start_line"] == prior["scrollback"]["end_line"]
        full = (await call(terminal, python, {**status_request, "lines": height}))["data"]
        assert full["history"].split("\n") == lines[:height]
        callbacks.clear()
        monkeypatch.setattr("core.tools._programmatic_results.MAX_RESPONSE_BYTES", 512)
        refused = await call(terminal, python, {**status_request, "lines": height})
        assert refused["error"]["code"] == "code_result_too_large"
        assert not callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "wait"])
async def test_revocation_during_a_styled_read_withholds_output_and_acknowledgement(
    manager: tuple[TerminalManager, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    terminal, factory = manager
    factory.initial_output = "\x1b[35mPRIVATE-SCREEN\x1b[0m"
    start = await call(terminal, make_context(tmp_path), {"action": "start", "command": "fake-tui"})
    terminal_id = start["data"]["terminal_id"]
    callbacks: list[Callable[[], None]] = []
    context = make_context(tmp_path, result_persisted_hook=callbacks.append)
    boundary = PermissionBoundary.UNRESTRICTED
    revoked = restricted(tmp_path)

    async def refresh(_force: bool) -> tuple[PermissionBoundary, JsonObject]:
        return boundary, context.execution

    method = "read" if action == "status" else "snapshot"
    read = terminal.read if action == "status" else terminal.snapshot

    async def revoke_after_read(*args: Any, **kwargs: Any) -> JsonObject:
        nonlocal boundary
        snapshot = await read(*args, **kwargs)
        if action == "status":
            assert snapshot["screen"] == "\x1b[35mPRIVATE-SCREEN\x1b[m"
        else:
            assert "PRIVATE-SCREEN" in snapshot["update"].text
        boundary = revoked
        return snapshot

    monkeypatch.setattr(terminal, method, revoke_after_read)
    result = await call(
        terminal,
        replace(context, approval_refresh_hook=refresh),
        {
            "action": action,
            "terminal_id": terminal_id,
            **({"pattern": "PRIVATE"} if action == "wait" else {}),
        },
    )
    assert boundary is revoked
    if action == "status":
        assert result["ok"] and result["data"]["terminal_id"] == terminal_id
        assert "screen" not in result["data"] and "styles" not in result["data"]
    else:
        assert result["error"]["code"] == "permission_denied"
    assert result["artifacts"] == [] and callbacks == []
    assert "PRIVATE-SCREEN" not in str(result)
