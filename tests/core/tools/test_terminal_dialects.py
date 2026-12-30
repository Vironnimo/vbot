"""Terminal Tool: input, calls in other harnesses' shapes, and what results show."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import sys
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from core.computers import ComputerError
from core.providers._tool_result_text import render_tool_result_envelope
from core.runs.run import ToolBackgroundCallback
from core.secrets.agent_secrets import SecretMasker
from core.tools import _terminal_results as terminal_results
from core.tools import _terminal_waits as terminal_waits
from core.tools._terminal_arguments import normalize_terminal_arguments, terminal_key_name
from core.tools.terminal_manager import TerminalManager, TerminalOwner
from core.tools.tools import JsonObject, ToolContext, tool_failure
from tests.core.tools.terminal_helpers import call, details, make_context
from tests.core.tools.terminal_helpers import manager as manager
from tests.core.tools.terminal_manager_helpers import (
    AdapterFactory,
    FakeClock,
    PendingTriggerService,
    eventually,
    spawn,
)
from tests.core.tools.terminal_manager_helpers import clocked_manager as clocked_manager

OWNER = TerminalOwner("project-a", "agent-a", "session-a")


class Terminal:
    """Make the Agent's terminal calls as the Tool executor runs them."""

    def __init__(self, terminal_manager: TerminalManager, tmp_path: Path) -> None:
        self.manager = terminal_manager
        self.context = make_context(
            tmp_path, result_persisted_hook=lambda acknowledge: acknowledge()
        )
        self.tmp_path = tmp_path

    def details(self, arguments: JsonObject, result: dict[str, Any]) -> list[JsonObject]:
        """Return the detail blocks the user sees for one call."""
        return details(self.manager, self.tmp_path, arguments, result)

    async def __call__(
        self, arguments: JsonObject, context: ToolContext | None = None
    ) -> dict[str, Any]:
        return cast(dict[str, Any], await call(self.manager, context or self.context, arguments))

    async def start(self, **fields: Any) -> str:
        result = await self({"action": "start", "command": "fake-tui", **fields})
        assert result["ok"] is True, result
        return str(result["data"]["terminal_id"])


@pytest.fixture
def terminal(manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path) -> Terminal:
    return Terminal(manager[0], tmp_path)


def _error(result: dict[str, Any]) -> dict[str, Any]:
    assert result["ok"] is False, result
    return cast(dict[str, Any], result["error"])


@pytest.mark.asyncio
async def test_start_ignores_placeholders_that_request_nothing(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    result = await terminal(
        {
            "action": "start",
            "command": "fake-tui",
            "terminal_id": " N/A ",
            "after_revision": 0,
            "expected_screen_revision": 0,
            "start_line": 0,
            "lines": 0,
            "columns": "",
            "rows": "  omitted ",
            "timeout_ms": 1000,
            "data": "",
            "text": "",
            "key": "enter",
            "args": "",
        }
    )

    assert result["ok"] is True
    assert "note" not in result["data"]
    assert manager[1].calls[0][0] == ["fake-tui"]
    assert manager[1].calls[0][3:] == (24, 80)
    # No start input is queued, so nothing is typed.
    assert result["data"]["state"] == "running"
    assert manager[1].adapters[0].writes == []
    invalid_target = await terminal(
        {"action": "start", "command": "fake-tui", "computer_id": "none"}
    )
    assert _error(invalid_target)["code"] == "computer_not_found"
    # Malformed targets must not select the default program, workdir or Computer.
    invalid_targets: list[JsonObject] = [
        {"computer_id": []},
        {"workdir": []},
        {"command": []},
        {"command": [""]},
    ]
    for fields in invalid_targets:
        invalid = await terminal({"action": "start", "command": "fake-tui", **fields})
        assert _error(invalid)["code"] == "invalid_arguments"
    assert len(manager[1].calls) == 1


@pytest.mark.asyncio
async def test_start_applies_a_requested_size(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    result = await terminal({"action": "start", "command": "fake-tui", "cols": 120, "rows": 32})

    assert result["ok"] is True
    assert manager[1].calls[0][3:] == (32, 120)
    too_narrow = await terminal({"action": "start", "command": "fake-tui", "columns": 30})
    assert "columns" in _error(too_narrow)["message"]
    assert len(manager[1].calls) == 1


@pytest.mark.asyncio
async def test_start_splits_a_command_line_whose_first_word_is_a_program(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    executable = Path(sys.executable).as_posix()
    result = await terminal({"action": "start", "command": f'"{executable}" -q'})

    assert result["ok"] is True
    assert manager[1].calls[-1][0] == [executable, "-q"]
    assert result["data"]["note"] == (
        f'command "\\"{executable}\\" -q" is a whole command line, so it started as command '
        f'"{executable}" with args ["-q"].'.replace('\\"', '"')
    )

    combined = await terminal(
        {"action": "start", "command": f'"{executable}" -q', "args": ["-c", "pass"]}
    )
    assert combined["ok"] is True
    assert manager[1].calls[-1][0] == [executable, "-q", "-c", "pass"]

    unknown = await terminal({"action": "start", "command": "no-such-program-xyz --flag"})
    assert unknown["ok"] is True
    assert manager[1].calls[-1][0] == ["no-such-program-xyz --flag"]
    assert "note" not in unknown["data"]

    # The complete relative program is resolved against workdir, even when its
    # first word could name an installed executable.
    spaced = tmp_path / (Path(sys.executable).name + " tool")
    spaced.write_text("", encoding="utf-8")
    path_result = await terminal(
        {"action": "start", "command": str(spaced.relative_to(tmp_path)), "workdir": str(tmp_path)}
    )
    assert path_result["ok"] is True
    assert manager[1].calls[-1][0] == [str(spaced.relative_to(tmp_path))]


@pytest.mark.asyncio
async def test_start_takes_an_argument_list_as_command(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    result = await terminal(
        {"action": "start", "command": ["fake-tui", "--flag", "a b"], "args": []}
    )

    assert result["ok"] is True
    assert manager[1].calls[0][0] == ["fake-tui", "--flag", "a b"]
    both = await terminal({"action": "start", "command": ["fake-tui", "-x"], "args": ["-y"]})
    assert "every argument in args" in _error(both)["message"]
    assert len(manager[1].calls) == 1

    # Only start takes a command, so a call that names a program without an action starts it.
    implicit = await terminal({"arguments": {"command": "fake-tui", "arguments": {"item": "-i"}}})
    assert implicit["ok"] is True
    assert manager[1].calls[-1][0] == ["fake-tui", "-i"]
    # An empty argument is an argument: the program receives it.
    empty = await terminal(
        {"action": "start", "command": "fake-tui", "args": [""], "arguments": {}}
    )
    assert empty["ok"] is True
    assert manager[1].calls[-1][0] == ["fake-tui", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "note"),
    [
        (
            "group",
            "group has no effect: the user sees each terminal under the conversation that "
            "started it.",
        ),
        ("name", "name has no effect: the user calls each terminal by its call_name."),
    ],
)
async def test_start_with_a_retired_field_starts_and_says_it_had_no_effect(
    terminal: Terminal, field: str, note: str
) -> None:
    started = await terminal({"action": "start", "command": "fake-tui", field: "Codex"})

    assert started["data"]["note"] == note
    # An empty placeholder requests nothing.
    plain = await terminal({"action": "start", "command": "fake-tui", field: ""})
    assert "note" not in plain["data"]


@pytest.mark.asyncio
async def test_start_with_a_terminal_id_opens_a_new_terminal_or_refuses_an_existing_one(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    fresh = await terminal({"action": "start", "command": "fake-tui", "terminal_id": "my-tui"})
    fresh_id = fresh["data"]["terminal_id"]
    assert fresh["data"]["note"] == f"start assigns the terminal_id: use {fresh_id}, not my-tui."

    existing = await terminal({"action": "start", "command": "fake-tui", "terminal_id": fresh_id})
    assert fresh_id in _error(existing)["message"]
    assert "input" in _error(existing)["message"]
    assert len(manager[1].calls) == 1

    await terminal({"action": "kill", "terminal_id": fresh_id})
    restarted = await terminal({"action": "start", "command": "fake-tui", "terminal_id": fresh_id})
    restarted_id = restarted["data"]["terminal_id"]
    assert restarted_id != fresh_id
    assert restarted["data"]["note"] == (
        f"start assigns the terminal_id: use {restarted_id}, not {fresh_id}."
    )
    assert len(manager[1].calls) == 2


@pytest.mark.parametrize(
    ("fields", "note"),
    [
        (
            {"text": "  \n"},
            "text was not typed: start only launches the program. Answer what its screen asks "
            "first, if anything; once it is ready for your text, send it with terminal action "
            '"input", terminal_id "<id>", your text as text and key "enter".',
        ),
        (
            {"data": "\x03"},
            "data was not sent: start only launches the program. Answer what its screen asks "
            "first, if anything; once it is ready for your data, send it with terminal action "
            '"input", terminal_id "<id>", your data as data.',
        ),
        (
            {"key": "Esc"},
            'key "escape" was not pressed: start only launches the program. Once the program is '
            'ready for it, call terminal {"action": "input", "terminal_id": "<id>", "key": '
            '"escape"}.',
        ),
    ],
    ids=["blank-text", "data", "key"],
)
@pytest.mark.asyncio
async def test_start_launches_and_says_how_to_send_the_input_it_got(
    terminal: Terminal,
    manager: tuple[TerminalManager, AdapterFactory],
    fields: JsonObject,
    note: str,
) -> None:
    """start sends no input: text, data and keys alike launch the program with
    a note on how to send them (code review R11: data and keys were refused)."""
    result = await terminal({"action": "start", "command": "fake-tui", **fields})

    terminal_id = result["data"]["terminal_id"]
    assert result["data"]["note"] == note.replace("<id>", terminal_id)
    assert manager[1].adapters[0].writes == []


@pytest.mark.asyncio
async def test_input_has_the_focus_until_its_reply_was_shown(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    """A program that reports focus sees typing like a user's: focused while
    the Agent types and its reply is drawn, then away again."""
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]
    adapter.emit("\x1b[?1004h")
    await eventually(lambda: adapter.writes == ["\x1b[O"])

    await terminal({"action": "input", "terminal_id": terminal_id, "text": "hi"})

    await eventually(lambda: len(adapter.writes) == 4)
    assert adapter.writes == ["\x1b[O", "\x1b[I", "hi", "\x1b[O"]


@pytest.mark.asyncio
async def test_input_types_text_keys_and_exact_data_against_the_current_screen(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]

    def revision() -> int:
        return terminal.manager.terminal(terminal_id, OWNER).screen_revision

    async def render(output: str) -> None:
        shown = revision()
        adapter.emit(output)
        await eventually(lambda: revision() > shown)

    async def send(**fields: Any) -> dict[str, Any]:
        return await terminal({"action": "input", "terminal_id": terminal_id, **fields})

    await render("QUESTION> ")
    invalid = await send(text="answer", expected_screen_revision=[])
    assert _error(invalid)["code"] == "invalid_arguments"
    stale = await send(text="answer", expected_screen_revision=0)
    assert stale == tool_failure(
        "stale_screen",
        f"The screen of {terminal_id} changed after the revision you passed, so the input was "
        "not sent. Read the current screen with terminal "
        + json.dumps({"action": "status", "terminal_id": terminal_id})
        + ", then send the input again if it still fits.",
        retryable=True,
    )
    typed = await send(text="answer", expected_screen_revision=revision())
    assert set(typed["data"]) == {"terminal_id", "state", "output", "note", "next"}
    assert typed["data"]["output"] == "QUESTION> "
    assert typed["data"]["note"] == "Sent without Enter."
    submitted = await send(text="submit", key="enter")
    assert "note" not in submitted["data"]
    await send(key="f12")
    raw = "\x1b[200~more\r\n\x1b[201~"
    exact = await send(data=raw)
    # The user sees what was typed, with named keys and control characters spelled out,
    # and the screen the result shows.
    shown = [
        terminal.details({"action": "input", "terminal_id": terminal_id, **fields}, result)
        for fields, result in (
            ({"text": "submit", "key": "enter"}, submitted),
            ({"data": raw}, exact),
        )
    ]
    assert shown == [
        [{"type": "text", "label": "input", "text": "submit <enter>"}],
        [{"type": "text", "label": "input", "text": "\\x1b[200~more\\r\n\\x1b[201~"}],
    ]
    assert adapter.writes == ["answer", "submit", "\r", "\x1b[24~", raw]
    # When the reply wait ends while the program still works, next says how the
    # reply arrives and how to wait for it now.
    unsettled = await send(key="enter", timeout=0.01)
    assert "automatically" in unsettled["data"]["next"] and "output" not in unsettled["data"]

    # Line breaks go as a terminal sends them, CR: pasted as one block when the
    # program accepts bracketed paste, otherwise each one is Enter.
    multiline = "first\n  second\r\nthird"
    await render("\x1b[?2004h")
    pasted = await send(text=multiline)
    assert adapter.writes[-1] == "\x1b[200~first\r  second\rthird\x1b[201~"
    assert pasted["data"]["pasted"] is True
    guarded = await send(text="first\x1b[201~\nsecond")
    assert adapter.writes[-1] == "\x1b[200~first\rsecond\x1b[201~"
    assert guarded["data"]["pasted"] is True and guarded["data"].get("note")
    # Removing one marker must not reveal another from its surrounding text.
    await send(text="first\x1b[20\x1b[201~1~\nsecond")
    assert adapter.writes[-1] == "\x1b[200~first\rsecond\x1b[201~"
    await send(data="first\x1b[201~\nsecond")
    assert adapter.writes[-1] == "first\x1b[201~\nsecond"
    await render("\x1b[?2004l")
    typed_lines = await send(text=multiline)
    assert adapter.writes[-1] == "first\r  second\rthird"
    assert typed_lines["data"]["pasted"] is False

    # Cursor keys send what a terminal sends in the cursor-key mode the program set.
    await render("\x1b[?1h")
    for key in ("up", "home", "page_up"):
        await send(key=key)
    await render("\x1b[?1l")
    await send(key="up")
    assert adapter.writes[-4:] == ["\x1bOA", "\x1bOH", "\x1b[5~", "\x1b[A"]


@pytest.mark.parametrize("cause", ["ended", "closed_before_key", "refused", "remote_offline"])
@pytest.mark.asyncio
async def test_text_typed_before_a_key_that_was_not_sent_is_reported_as_typed(
    terminal: Terminal,
    manager: tuple[TerminalManager, AdapterFactory],
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    """A program can act on the text alone, as on "q" for quit: the result says
    the text was typed, so the Agent does not repeat it."""
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]
    write = adapter.write
    input_closed = threading.Event()

    def typing(text: str) -> None:
        if text == "\r":
            if cause in {"closed_before_key", "ended"}:
                from core.tools.terminal_backend import TerminalWriteClosedError

                if cause == "closed_before_key":
                    adapter.emit("closing\r\n")
                    input_closed.set()
                raise TerminalWriteClosedError
            if cause == "refused":
                raise OSError(5, "Input/output error")
            assert cause == "remote_offline"
            raise ComputerError("computer_offline", "Nothing was sent: computer is offline.")
        write(text)

    monkeypatch.setattr(adapter, "write", typing)
    if cause == "ended":
        # The program exits after the native write returns but before the
        # Event Loop hands its confirmation to the input caller.
        lane = terminal.manager._sessions[terminal_id]._workers._input
        submit = lane.submit_guarded

        async def exit_after_write(*args: Any, **kwargs: Any) -> asyncio.Future[Any]:
            done = await submit(*args, **kwargs)
            await asyncio.shield(done)
            adapter.finish(0)
            await eventually(lambda: adapter.closed)
            return done

        monkeypatch.setattr(lane, "submit_guarded", exit_after_write)

    sending = terminal({"action": "input", "terminal_id": terminal_id, "text": "q", "key": "enter"})
    if cause == "closed_before_key":

        async def drain_final_output() -> None:
            try:
                await eventually(input_closed.is_set)
                # The reader can still have a final chunk pending when the screen goes idle.
                assert await terminal.manager.wait(terminal_id, OWNER, seconds=2) == "idle"
                adapter.emit("goodbye\r\n")
            finally:
                adapter.finish(0)

        result, _ = await asyncio.gather(sending, drain_final_output())
        assert "goodbye" in result["data"]["output"]
    else:
        result = await sending

    assert adapter.writes == ["q"]
    if cause in {"ended", "closed_before_key"}:
        assert result["ok"] is True, result
        assert result["data"]["state"] == "exited"
        assert result["data"]["note"] == (
            'Text was typed, but key "enter" was not sent: terminal input had closed.'
        )
    else:
        assert result["error"]["code"] == (
            "computer_offline" if cause == "remote_offline" else "terminal_input_unconfirmed"
        )


@pytest.mark.parametrize(
    ("fields", "writes"),
    [
        ({"text": "", "key": "enter"}, ["\r"]),
        ({"text": "none", "key": "none"}, ["none"]),
        ({"text": ""}, []),
    ],
    ids=["key-remains", "literal-text-remains", "nothing-remains"],
)
@pytest.mark.asyncio
async def test_empty_optional_input_fields_are_ignored(
    terminal: Terminal,
    manager: tuple[TerminalManager, AdapterFactory],
    fields: JsonObject,
    writes: list[str],
) -> None:
    terminal_id = await terminal.start()

    result = await terminal({"action": "input", "terminal_id": terminal_id, **fields})

    assert result["ok"] is True
    if writes:
        assert result["data"]["state"] == "running"
    else:
        # Input that sends nothing waits for no reply and says so.
        assert result["data"] == {
            "terminal_id": terminal_id,
            "note": "Nothing was typed, because text, key and data were empty. To see what the "
            "terminal shows, call terminal "
            + json.dumps({"action": "status", "terminal_id": terminal_id})
            + ".",
        }
    assert manager[1].adapters[0].writes == writes


@pytest.mark.parametrize(
    ("spelling", "key"),
    [
        ("Ctrl+C", "ctrl_c"),
        ("ctrl-c", "ctrl_c"),
        ("CTRL_C", "ctrl_c"),
        ("^C", "ctrl_c"),
        ("C-c", "ctrl_c"),
        ("Control+D", "ctrl_d"),
        ("\x03", "ctrl_c"),
        ("Enter", "enter"),
        ("Return", "enter"),
        ("\r", "enter"),
        ("esc", "escape"),
        ("ArrowUp", "up"),
        ("Page Down", "page_down"),
        ("PgUp", "page_up"),
        ("Shift+Tab", "shift_tab"),
        ("s-tab", "shift_tab"),
        ("Spacebar", "space"),
        ("F5", "f5"),
        ("del", "delete"),
    ],
)
def test_key_spellings_name_the_key(spelling: str, key: str) -> None:
    assert terminal_key_name(spelling) == key


@pytest.mark.parametrize("spelling", ["ctrl+shift+c", "a", "Ctrl+1"])
def test_other_key_spellings_stay_as_sent(spelling: str) -> None:
    assert terminal_key_name(spelling) == spelling


@pytest.mark.asyncio
async def test_input_accepts_key_spellings_and_explains_unknown_keys(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]

    sent = await terminal({"action": "input", "terminal_id": terminal_id, "key": "Ctrl+C"})
    assert sent["ok"] is True
    await eventually(lambda: adapter.writes == ["\x03"])

    space = await terminal({"action": "input", "terminal_id": terminal_id, "keys": "spacebar"})
    assert space["ok"] is True
    unknown = await terminal({"action": "input", "terminal_id": terminal_id, "key": "ctrl+shift+c"})
    assert "ctrl+shift+c" in _error(unknown)["message"]
    several = await terminal(
        {"action": "input", "terminal_id": terminal_id, "keys": ["enter", "escape"]}
    )
    assert _error(several)["code"] == "invalid_arguments"
    assert adapter.writes == ["\x03", " "]


@pytest.mark.parametrize(
    ("fields", "writes"),
    [
        ({"text": "print(1)", "enter": True}, ["print(1)", "\r"]),
        ({"text": "print(1)", "submit": True, "key": "enter"}, ["print(1)", "\r"]),
        ({"data": "print(1)", "enter": True}, ["print(1)\r"]),
        ({"text": "print(1)", "enter": False}, ["print(1)"]),
        ({"text": "42", "key": "escape", "enter": False}, ["42", "\x1b"]),
        ({"text": "a\nb", "key": "escape", "enter": False}, ["a\rb", "\x1b"]),
        ({"data": "42\r", "enter": False}, ["42\r"]),
        ({"text": "print(1)", "pressEnter": "false"}, ["print(1)"]),
        ({"text": "print(1)", "enter": "true", "submit": 1}, ["print(1)", "\r"]),
        # The line break that ends text is the Enter that submits it, with or
        # without key "enter"; every other line break is an Enter too.
        ({"text": "print(1)\n"}, ["print(1)", "\r"]),
        ({"text": "print(1)\r\n\r\n", "key": "enter"}, ["print(1)\r", "\r"]),
        ({"text": "alpha\n\n"}, ["alpha\r", "\r"]),
        ({"text": "a\nb\n"}, ["a\rb", "\r"]),
    ],
)
@pytest.mark.asyncio
async def test_enter_flags_and_ending_line_breaks_press_enter_after_the_input(
    terminal: Terminal,
    manager: tuple[TerminalManager, AdapterFactory],
    fields: JsonObject,
    writes: list[str],
) -> None:
    terminal_id = await terminal.start()

    result = await terminal({"action": "input", "terminal_id": terminal_id, **fields})

    assert result["ok"] is True
    assert manager[1].adapters[0].writes == writes
    # Only text typed without Enter carries the not-submitted note.
    assert ("note" in result["data"]) is (writes == ["print(1)"])


@pytest.mark.asyncio
async def test_enter_flag_and_another_key_conflict(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()

    conflict = await terminal(
        {"action": "input", "terminal_id": terminal_id, "key": "escape", "enter": True}
    )
    assert 'enter asks for Enter and key asks for "escape"' in _error(conflict)["message"]
    unclear = await terminal(
        {"action": "input", "terminal_id": terminal_id, "text": "x", "enter": "y"}
    )
    assert "enter must be true or false" in _error(unclear)["message"]
    for fields in (
        {"text": "42", "enter": True, "submit": False},
        {"action": "submit", "text": "42", "enter": "false"},
        {"text": "42", "key": "Return", "enter": "false"},
        {"text": "42", "key": "Ctrl+M", "submit": False},
        {"text": "42\n", "enter": False},
        {"text": "42\r\n", "key": "escape", "enter": False},
        {"text": "\r\n", "submit": "false"},
        {"text": "42", "key": [], "enter": True},
        {"data": {"answer": 42}, "enter": True},
        {"data": [], "enter": True},
        {"text": [], "enter": True},
    ):
        refused = await terminal({"action": "input", "terminal_id": terminal_id, **fields})
        assert _error(refused)["code"] == "invalid_arguments"
    assert manager[1].adapters[0].writes == []


@pytest.mark.asyncio
async def test_codex_and_hermes_input_shapes_type_into_the_terminal(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]

    written = await terminal({"action": "write_stdin", "session_id": terminal_id, "chars": "ls\r"})
    assert written["ok"] is True
    await eventually(lambda: adapter.writes == ["ls\r"])

    submitted = await terminal({"action": "submit", "id": terminal_id, "input": "pwd"})
    assert submitted["ok"] is True
    await eventually(lambda: adapter.writes == ["ls\r", "pwd", "\r"])

    # Input for a named terminal without an action types it (eval 2026-10-12).
    implicit = await terminal({"terminal_id": terminal_id, "input": "x = 7", "key": "enter"})
    assert implicit["ok"] is True
    await eventually(lambda: adapter.writes[-2:] == ["x = 7", "\r"])


@pytest.mark.parametrize(
    ("action", "canonical"),
    [
        ("close", "kill"),
        ("stop", "kill"),
        ("Terminate", "kill"),
        ("read", "status"),
        ("read_screen", "status"),
        ("type", "input"),
        ("send_keys", "input"),
        ("await", "wait"),
        ("launch", "start"),
        ("disconnect", "detach"),
        ("join", "wait"),
    ],
)
def test_action_spellings_name_the_action(action: str, canonical: str) -> None:
    normalized = normalize_terminal_arguments({"action": action, "terminal_id": "term_a"})
    assert normalized["action"] == canonical


@pytest.mark.parametrize("action", ["cancel", "Abort", "interrupt"])
def test_cancelling_names_both_calls_it_can_mean(action: str) -> None:
    """Cancelling can mean interrupting the program's work or stopping the
    program: no spelling of it does either (user decision D3)."""
    with pytest.raises(ValueError) as refused:
        normalize_terminal_arguments({"action": action, "terminal_id": "term_a"})
    interrupt = json.dumps({"action": "input", "terminal_id": "term_a", "key": "ctrl_c"})
    kill = json.dumps({"action": "kill", "terminal_id": "term_a"})
    assert str(refused.value) == (
        f'terminal was not run: "{action}" can mean two things; nothing was done. To interrupt '
        f"what the program is doing, as Ctrl+C does, call terminal {interrupt}, or press the "
        "key its screen names, such as escape. To stop the program and everything it started, "
        f"call terminal {kill}."
    )
    with pytest.raises(ValueError, match="with the terminal's terminal_id"):
        normalize_terminal_arguments({"action": action})


@pytest.mark.asyncio
async def test_close_stops_the_terminal(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()

    arguments: JsonObject = {"action": "close", "terminal_id": terminal_id}
    result = await terminal(arguments)

    assert result["ok"] is True
    assert result["data"]["state"] == "stopped"
    assert manager[1].adapters[0].alive is False
    assert terminal.details(arguments, result)[-1] == {
        "type": "notice",
        "level": "info",
        "text": "The program was stopped.",
    }
    # Killing again stops nothing and says so.
    again = await terminal(arguments)
    assert (again["data"]["state"], again["data"]["note"]) == (
        "stopped",
        "The program had already ended; nothing was stopped.",
    )


@pytest.mark.asyncio
async def test_fields_another_action_owns_fail_with_the_call_that_uses_them(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()

    waited = await terminal({"action": "wait", "terminal_id": terminal_id, "text": "y"})
    assert _error(waited)["message"] == (
        "terminal was not run: wait sends no input; type with "
        + json.dumps({"action": "input", "terminal_id": terminal_id, "text": "y"})
        + "."
    )
    sized = await terminal({"action": "status", "terminal_id": terminal_id, "columns": 120})
    assert _error(sized)["message"] == (
        "terminal was not run: status does not change the size; nothing was done. To change "
        "it, call terminal "
        + json.dumps({"action": "resize", "terminal_id": terminal_id, "columns": 120})
        + ", then repeat the call without columns and rows."
    )
    commanded = await terminal(
        {
            "action": "input",
            "terminal_id": terminal_id,
            "command": "python",
            "args": ["-c", 'print("a b"); print("next")'],
        }
    )
    assert _error(commanded)["code"] == "invalid_arguments"
    assert manager[1].adapters[0].writes == []
    assert manager[1].adapters[0].resizes == []


@pytest.mark.asyncio
async def test_fields_that_only_shape_a_result_are_dropped_where_unused(
    terminal: Terminal,
) -> None:
    terminal_id = await terminal.start()

    listed = await terminal(
        {
            "action": "list",
            "terminal_id": terminal_id,
            "command": "unused",
            "args": ["--unused"],
            "computer_id": "another",
        }
    )
    assert [item["terminal_id"] for item in listed["data"]["terminals"]] == [terminal_id]
    assert "computer_id" in listed["data"]["note"]
    killed = await terminal(
        {
            "action": "kill",
            "terminal_id": terminal_id,
            "timeout_ms": 5000,
            "lines": 40,
            "workdir": "elsewhere",
            "name": "build",
        }
    )
    assert killed["ok"] is True


@pytest.mark.asyncio
async def test_wait_caps_a_long_timeout_and_says_so(
    terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminal_results, "TERMINAL_WAIT_MAX_SECONDS", 0.2)
    terminal_id = await terminal.start()

    waited = await terminal({"action": "wait", "terminal_id": terminal_id, "timeout": 90})
    assert (waited["data"]["wait_ended"], waited["data"]["note"]) == (
        "timeout",
        "A wait lasts at most 0.2 seconds, so this one ended after 0.2; wait again to keep "
        "following the program.",
    )
    # An unadvertised wait after input is capped the same way, and a reply that settles
    # before the cap needs no note.
    typed = await terminal(
        {"action": "input", "terminal_id": terminal_id, "key": "enter", "yield_time_ms": 60000}
    )
    assert "note" not in typed["data"]


@pytest.mark.asyncio
async def test_wait_reads_seconds_and_refuses_disagreeing_timeouts(terminal: Terminal) -> None:
    terminal_id = await terminal.start()

    for timeout in ({"timeout": 0.05}, {"timeout_ms": 50}):
        waited = await terminal({"action": "wait", "terminal_id": terminal_id, **timeout})
        assert waited["data"]["wait_ended"] == "timeout"
        assert "note" not in waited["data"]

    conflict = await terminal(
        {"action": "wait", "terminal_id": terminal_id, "timeout": 2, "timeout_ms": 50}
    )
    assert _error(conflict)["message"] == (
        "terminal was not run: timeout (2 s) and timeout_ms (50 ms) disagree; send one of them."
    )


@pytest.mark.parametrize(
    "ending",
    [
        "matched",
        "matched-ascii",
        "idle",
        "stopped",
        "user",
        "input-user",
        "steering",
        "input-steering",
        "script",
    ],
)
@pytest.mark.asyncio
async def test_wait_ends_at_a_matching_line_or_an_idle_program(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory], ending: str
) -> None:
    """A wait also ends when released, without stopping the program or repeating input."""
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]
    arguments: JsonObject = {"action": "wait", "terminal_id": terminal_id}
    context = terminal.context
    releases: list[ToolBackgroundCallback] = []
    if ending in {"matched", "matched-ascii"}:
        # Output printed before the call counts, matched case-insensitively and line by line.
        adapter.emit("booting\r\nServer LISTENING on :8080\r\n")
        await eventually(lambda: terminal.manager.terminal(terminal_id, OWNER).screen_revision > 0)
        arguments["pattern"] = r"^server listening on :\d+$"
        if ending == "matched-ascii":
            arguments["pattern"] = r"(?a)^server listening on :\d+$"
    elif ending == "idle":
        await terminal(
            {"action": "input", "terminal_id": terminal_id, "text": "go", "key": "enter"}
        )
        adapter.emit("done\r\n> ")
    elif ending == "stopped":
        # A program that was stopped did not exit on its own.
        await terminal({"action": "kill", "terminal_id": terminal_id})
    else:
        arguments["timeout"] = 300
        context = dataclasses.replace(
            context, _background_wait_hook=releases.append, programmatic=ending == "script"
        )

    if ending.startswith("input-"):
        arguments.update(action="input", key="enter", pattern="not printed")
    waiting = asyncio.ensure_future(terminal(arguments, context))
    if context._background_wait_hook is not None:
        await eventually(lambda: bool(releases))
        if ending == "script":
            assert not releases[-1]("steering")
        assert releases[-1]("steering" if ending.endswith("steering") else "user")
    result = await asyncio.wait_for(waiting, 5)

    data = result["data"]
    expected_end = {"script": "user", "matched-ascii": "matched"}.get(
        ending, ending.removeprefix("input-")
    )
    assert data["wait_ended"] == expected_end
    if ending == "stopped":
        assert data["state"] == "stopped"
    elif expected_end in {"user", "steering"}:
        if ending.startswith("input-"):
            assert adapter.writes == ["\r"]
        assert data["state"] == "running"
        assert data["note"]
    else:
        assert data["state"] == "running"


@pytest.mark.asyncio
async def test_wait_ends_at_natural_exit_with_final_output(
    clocked_manager: tuple[TerminalManager, AdapterFactory, PendingTriggerService, FakeClock],
    tmp_path: Path,
) -> None:
    manager, factory, _trigger, clock = clocked_manager
    terminal = Terminal(manager, tmp_path)
    started = await spawn(manager, tmp_path)
    arguments: JsonObject = {"action": "wait", "terminal_id": started.terminal_id}
    waiting = asyncio.create_task(terminal(arguments))
    try:
        await eventually(lambda: clock.sleeping)
        # Keep idle time frozen while the reader drains the final output and observes EOF.
        adapter = factory.adapters[0]
        adapter.emit("bye\r\n")
        adapter.finish(4)
        result = await asyncio.wait_for(waiting, 2)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)

    data = result["data"]
    assert (data["wait_ended"], data["state"], data["exit_code"], data["output"]) == (
        "exited",
        "exited",
        4,
        "bye\r\n",
    )
    assert terminal.details(arguments, result)[-1] == {
        "type": "notice",
        "level": "warning",
        "text": "The program exited with code 4.",
    }


@pytest.mark.asyncio
async def test_pattern_waits_through_quiet_output_and_reads_invalid_syntax_as_text(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]
    await terminal({"action": "input", "terminal_id": terminal_id, "text": "make", "key": "enter"})
    # The program echoes the input line, then prints.
    overflow = "x{9999999999999999999}"
    braces = r"aa{e} a{d=1} \{e}"
    adapter.emit(f"make\r\n[error] disk full\r\n{overflow}\r\n{braces}\r\n")

    # The program goes idle during the wait, which waits on for its pattern; the echo of
    # the input does not match it.
    arguments: JsonObject = {
        "action": "wait",
        "terminal_id": terminal_id,
        "pattern": "^make|build finished",
        "timeout": 0.3,
    }
    waited = await terminal(arguments)
    assert waited["data"]["wait_ended"] == "timeout"
    assert terminal.details(arguments, waited)[-1] == {
        "type": "notice",
        "level": "info",
        "text": "The program was still running when the wait ended.",
    }

    for pattern in ("[ERROR", overflow):
        literal = await terminal({**arguments, "pattern": pattern})
        assert literal["data"]["wait_ended"] == "matched"
        assert literal["data"]["matched"].casefold().startswith(pattern.casefold())
        assert literal["data"]["note"]
    # Python treats these braces literally. A fuzzy search would match the
    # first unrelated line or reject the expression entirely.
    for pattern in (r"\N{LATIN SMALL LETTER A}{2}{e}", r"a{d=1}", r"(?#test)[{]e[}]", r"\\{e}"):
        result = await terminal({**arguments, "pattern": pattern})
        assert result["data"]["matched"] == braces
        assert "note" not in result["data"]
    wrapped = " " * 2 + "long" * 150 + " done"
    adapter.emit(wrapped + "\r\n")
    wait = {**arguments, "pattern": "long done"}
    assert (await terminal(wait))["data"]["matched"].endswith("...")
    python = dataclasses.replace(terminal.context, programmatic=True)
    assert (await terminal(wait, python))["data"]["matched"] == wrapped


@pytest.mark.asyncio
async def test_input_returns_the_reply_once_its_output_pauses(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]

    async def answer() -> None:
        await eventually(lambda: adapter.writes == ["print(6*7)", "\r"])
        adapter.emit(">>> print(6*7)\r\n42\r\n>>> ")

    responder = asyncio.create_task(answer())
    result = await terminal({"action": "input", "terminal_id": terminal_id, "text": "print(6*7)\n"})
    await responder

    data = result["data"]
    assert data["output"] == ">>> print(6*7)\r\n42\r\n>>> "
    assert set(data) == {"terminal_id", "state", "output", "next"}


@pytest.mark.asyncio
async def test_unknown_terminal_id_lists_attached_terminals(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    listing = json.dumps({"action": "list"})
    missing = await terminal({"action": "status", "terminal_id": "term_missing"})
    assert "term_missing" in _error(missing)["message"]
    assert listing in _error(missing)["message"]

    first = await terminal.start()
    second = await terminal.start()
    await terminal({"action": "kill", "terminal_id": first})
    listed = await terminal({"action": "wait", "terminal_id": "term_missing", "timeout": 0.01})
    assert (
        f"{second} (running: Ben, fake-tui); {first} (stopped: Anna, fake-tui)"
        in _error(listed)["message"]
    )

    # Another Session's terminals are not attached to it.
    other = make_context(tmp_path, session_id="session-b")
    unattached = await terminal({"action": "status", "terminal_id": "term_missing"}, other)
    assert _error(unattached)["message"] == _error(missing)["message"]


@pytest.mark.asyncio
async def test_missing_terminal_id_names_the_attached_terminals(terminal: Terminal) -> None:
    terminal_id = await terminal.start()

    result = await terminal({"action": "status", "name": "build"})

    assert _error(result)["message"] == (
        f"terminal was not run: status needs terminal_id. The terminal attached to this Session "
        f"is {terminal_id} (running: Anna, fake-tui); repeat the call with terminal_id "
        f'"{terminal_id}".'
    )


@pytest.mark.asyncio
async def test_follow_up_results_show_new_output_without_repeating_launch_facts(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    started = await terminal({"action": "start", "command": "fake-tui", "args": ["-q"]})
    assert set(started["data"]) == {"terminal_id", "call_name", "state", "log", "next"}
    assert "No output yet" in started["data"]["next"]
    terminal_id = started["data"]["terminal_id"]
    manager[1].adapters[0].emit("".join(f"line-{index}\r\n" for index in range(30)) + "ready> ")
    await eventually(lambda: terminal.manager.terminal(terminal_id, OWNER).screen_revision > 0)

    wait: JsonObject = {"action": "wait", "terminal_id": terminal_id, "pattern": "ready>"}
    waited = await terminal(wait)
    assert set(waited["data"]) == {"terminal_id", "state", "output", "wait_ended", "matched"}
    assert waited["data"]["matched"] == "ready>"
    assert terminal.details(wait, waited) == [
        {
            "type": "text",
            "label": "output",
            "source": {"from": "result", "path": ["data", "output"]},
        }
    ]
    assert waited["data"]["output"] == "".join(f"line-{i}\r\n" for i in range(30)) + "ready> "
    assert render_tool_result_envelope(waited).endswith(waited["data"]["output"])

    status = await terminal({"action": "status", "terminal_id": terminal_id})
    assert {"program", "workdir"} <= set(status["data"])
    assert status["data"]["program"] == "fake-tui -q"
    # The log sentence names the file; the file has the raw output.
    log = re.search(r" (\S+\.log)$", status["data"]["log"])
    assert log is not None, status["data"]["log"]
    assert "line-29\r\nready> " in Path(log[1]).read_bytes().decode("utf-8")
    assert "log_file" not in status["data"]
    hidden = {"attention", "attention_revision", "screen_revision", "started_at"}
    assert not hidden & set(status["data"])


@pytest.mark.asyncio
async def test_omitted_action_reads_or_waits_only_when_unambiguous(
    terminal: Terminal, manager: tuple[TerminalManager, AdapterFactory]
) -> None:
    terminal_id = await terminal.start()
    observed = await terminal({"terminal_id": terminal_id})
    assert observed["ok"] and observed["data"]["screen"] == ""
    assert (observed["data"]["columns"], observed["data"]["rows"]) == (80, 24)
    assert observed["data"]["cursor"] == "row 1, column 1"
    waited = await terminal({"terminal_id": terminal_id, "timeout": 0.001})
    assert waited["data"]["wait_ended"] == "timeout"
    waited = await terminal({"terminal_id": terminal_id, "pattern": "missing", "timeout": 0.001})
    assert waited["data"]["wait_ended"] == "timeout"
    for fields in ({"command": "other"}, {"args": ["--flag"]}, {"action": "unknown"}):
        refused = await terminal({"terminal_id": terminal_id, **fields})
        assert _error(refused)["code"] == "invalid_arguments"
    invalid_actions: tuple[object, ...] = (None, [])
    for invalid in invalid_actions:
        assert (
            _error(await terminal({"action": invalid, "command": "fake-tui"}))["code"]
            == "invalid_arguments"
        )
        assert (
            _error(await terminal({"action": invalid, "terminal_id": terminal_id, "text": "42"}))[
                "code"
            ]
            == "invalid_arguments"
        )
    assert len(manager[1].calls) == 1
    assert manager[1].adapters[0].writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["wait", "input"])
async def test_expensive_pattern_ends_the_wait_and_leaves_the_terminal_usable(
    terminal: Terminal,
    manager: tuple[TerminalManager, AdapterFactory],
    action: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_match = terminal_waits._matching_line
    threads: list[int] = []

    def matching(
        pattern: re.Pattern[str], text: str, masker: SecretMasker | None, open_end: bool
    ) -> tuple[str | None, bool]:
        threads.append(threading.get_ident())
        return original_match(pattern, text, masker, open_end)

    monkeypatch.setattr(terminal_waits, "_matching_line", matching)
    terminal_id = await terminal.start()
    adapter = manager[1].adapters[0]
    output = "a" * 2000 + "!\r\n"
    fields: JsonObject = {
        "action": action,
        "terminal_id": terminal_id,
        "pattern": r"^(a|aa)+$",
        "timeout": 60,
    }
    if action == "input":
        fields["key"] = "enter"

        async def answer() -> None:
            await eventually(lambda: bool(adapter.writes))
            adapter.emit("\r\n" + output)

        answer_task = asyncio.create_task(answer())
    else:
        adapter.emit(output)
        await eventually(lambda: terminal.manager.terminal(terminal_id, OWNER).screen_revision > 0)
    result = await terminal(fields)
    if action == "input":
        await answer_task
        assert adapter.writes == ["\r"]
    assert threads and threading.get_ident() not in threads
    assert result["ok"], result
    assert result["data"]["wait_ended"] == "pattern_timeout"
    assert result["data"]["state"] == "running" and result["data"].get("note")
    if action == "input":
        # A pattern accepted by Python can exceed the matcher's nesting limit.
        def too_deep(_pattern: re.Pattern[str]) -> None:
            raise RecursionError

        monkeypatch.setattr(terminal_waits, "_matcher", too_deep)
        refused = await terminal(fields)
        assert _error(refused)["code"] == "invalid_arguments"
        assert adapter.writes == ["\r"]
    status = await terminal({"action": "status", "terminal_id": terminal_id})
    assert status["ok"] and "!" in status["data"]["screen"]
    assert (await terminal({"action": "kill", "terminal_id": terminal_id}))["data"][
        "state"
    ] == "stopped"
