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
    context = make_context(tmp_path)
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
        for result in (interaction, status):
            assert result["ok"], result["error"]
            assert result["data"]["screen"] == "\n".join(expected_rows)
            assert "styles" not in result["data"] and not result["artifacts"]
            assert expected_rows[selection - 1] in tool_result_text(json.dumps(result))

    plain = await call(
        terminal, context, {"action": "input", "terminal_id": terminal_id, "key": "escape"}
    )
    assert plain["data"]["screen"] == "Plain text" and "styles" not in plain["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("alternate", [False, True])
async def test_dense_ansi_reuses_status_line_pages_without_losing_rows(
    manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path, alternate: bool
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
    data = start["data"]
    assert not callbacks, "a preview must not mark the whole screen as delivered"
    seen = data["screen"].split("\n")
    assert 0 < len(seen) < height and seen == lines[-height:][: len(seen)]
    request = data["next_screen_request"]
    while request:
        assert request["action"] == "status" and "start_line" in request
        page = (await call(terminal, context, request))["data"]
        seen.extend(page["history"].split("\n"))
        request = page["scrollback"].get("newer_request")
    assert seen == lines[-height:]

    if not alternate:
        # A default status keeps the newest history, an addressed page reads forward.
        status = (
            await call(terminal, context, {"action": "status", "terminal_id": data["terminal_id"]})
        )["data"]
        history = status["history"].split("\n")
        assert 0 < len(history) < height and history == lines[height - len(history) : height]
        scrollback = status["scrollback"]
        assert scrollback["end_line"] == height and scrollback["start_line"] == height - len(
            history
        )
        prior = (await call(terminal, context, scrollback["older_request"]))["data"]
        assert prior["history"].split("\n") == lines[: prior["scrollback"]["end_line"]]
        assert prior["scrollback"]["newer_request"]["start_line"] == prior["scrollback"]["end_line"]


@pytest.mark.asyncio
async def test_revocation_during_a_styled_read_withholds_screen_styles_and_acknowledgement(
    manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    read = terminal.read

    async def revoke_after_read(*args: Any, **kwargs: Any) -> JsonObject:
        nonlocal boundary
        snapshot = await read(*args, **kwargs)
        assert snapshot["screen"] == "\x1b[35mPRIVATE-SCREEN\x1b[m"
        boundary = revoked
        return snapshot

    monkeypatch.setattr(terminal, "read", revoke_after_read)
    result = await call(
        terminal,
        replace(context, approval_refresh_hook=refresh),
        {"action": "status", "terminal_id": terminal_id},
    )
    assert boundary is revoked
    assert result["ok"] and result["data"]["terminal_id"] == terminal_id
    assert result["artifacts"] == [] and callbacks == []
    assert "screen" not in result["data"] and "styles" not in result["data"]
    assert "PRIVATE-SCREEN" not in str(result)
