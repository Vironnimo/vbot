"""The Agent's styled terminal screen, through registered Tool dispatch."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.permissions import PermissionBoundary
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

    def menu(selected_row: int) -> str:
        # Include styled spaces after the label; both labels and cursor stay put.
        labels = [
            f"\x1b[48;2;22;91;156m{label}   \x1b[0m" if i == selected_row else label + "   "
            for i, label in enumerate(("Alpha", "Bravo"), start=1)
        ]
        return "\x1b[?25l\x1b[H" + "\r\n".join(labels)

    factory.initial_output = menu(1)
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
            adapter.emit(menu(2))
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
        for result in (interaction, status):
            assert result["ok"], result["error"]
            assert result["data"]["screen"] == "Alpha\nBravo"
            assert result["data"]["styles"]["cells"] == {"bg=#165b9c": [f"r{selection} c1-8"]}
        assert not interaction["artifacts"] and not status["artifacts"]

    plain = await call(
        terminal, context, {"action": "input", "terminal_id": terminal_id, "key": "escape"}
    )
    assert plain["data"]["screen"] == "Plain text" and "styles" not in plain["data"]


@pytest.mark.asyncio
async def test_style_pages_cover_dense_viewport_rows_and_reject_out_of_range_requests(
    manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    terminal, factory = manager
    context = make_context(tmp_path)
    # A color chart with 2,000 separate spans across 10 rows.
    pairs = "\x1b[31mx\x1b[32mx" * 100
    factory.initial_output = "\r\n".join([pairs] * 10)
    start = await call(
        terminal, context, {"action": "start", "command": "fake-tui", "columns": 210, "rows": 10}
    )
    request = {"action": "status", "terminal_id": start["data"]["terminal_id"]}
    odd = ",".join(str(column) for column in range(1, 201, 2))
    even = ",".join(str(column) for column in range(2, 201, 2))
    first_row = 1
    result = start
    while True:
        assert result["ok"], result["error"]
        page = result["data"]["styles"]
        next_request = page.get("next_request")
        last_row = next_request["row"] - 1 if next_request else 10
        assert first_row <= last_row <= 10
        [red] = [cells for style, cells in page["cells"].items() if style.startswith("fg=red[")]
        [green] = [cells for style, cells in page["cells"].items() if style.startswith("fg=green[")]
        assert red == [f"r{row} c{odd}" for row in range(first_row, last_row + 1)]
        assert green == [f"r{row} c{even}" for row in range(first_row, last_row + 1)]
        if next_request is None:
            assert first_row > 1
            break
        first_row = last_row + 1
        assert next_request == {**request, "row": first_row}
        result = await call(terminal, context, next_request)

    invalid = await call(terminal, context, {**request, "row": 11})
    assert invalid["error"]["code"] == "invalid_arguments" and not invalid["artifacts"]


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
        assert snapshot["screen"] == "PRIVATE-SCREEN" and snapshot["styles"]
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
