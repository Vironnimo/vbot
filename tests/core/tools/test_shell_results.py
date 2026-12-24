"""Shell results, output and failure hints through the Tool registry."""

from __future__ import annotations

import dataclasses
import errno
import json
import os
import re
import sys
from pathlib import Path

import pytest

from core.computers.ssh import SshDirectory
from core.sessions import SessionAddress
from core.subagents import SubAgentState
from core.tools import _command_decoding as command_decoding_module
from core.tools import _command_output as command_output_module
from core.tools import _programmatic_results
from core.tools import _shell_hint_common as shell_hint_common
from core.tools._powershell import (
    REQUEST_UNREADABLE_EXIT_CODE,
)
from core.tools.background_tasks import BACKGROUND_TASKS_TOOL_NAME, register_background_tasks_tool
from core.tools.process_tree import ProgramExit
from core.tools.shell import (
    SHELL_TOOL_NAME,
    background_command_statuses,
    shell_detail_blocks,
)
from core.tools.tools import JsonObject, tool_success
from tests.core.tools.command_manager_helpers import (
    OWNER,
)
from tests.core.tools.shell_test_support import (
    COMPANIONS,
    Shell,
    data,
    launched,
    not_run_code,
    note,
    started_shell,
)
from tests.core.tools.shell_test_support import (
    shell_fixture as shell_fixture,
)
from tests.core.tools.tools_test_support import dispatch_as_executor

# Command log files: tmp_<id>.log in Storage.
_LOG_PATH = re.compile(r"(\S+\.log)(?=[\s.]|$)")


def named_log(text: str) -> str:
    """The existing log file *text* names, as it names it."""
    match = _LOG_PATH.search(text)
    assert match is not None, text
    assert Path(match[1]).is_file()
    return match[1]


_BUILD = "build --all"


@pytest.mark.parametrize(
    ("exited", "line"),
    [
        (ProgramExit("findstr.exe", 1), "FINDSTR: Cannot open missing.txt"),
        (ProgramExit("git.exe", 1, "diff"), "error: Could not access 'missing.txt'"),
    ],
)
@pytest.mark.asyncio
async def test_unreadable_file_is_a_failure_despite_the_exit_code_of_a_normal_answer(
    shell: Shell, exited: ProgramExit, line: str
) -> None:
    call = shell.call({"command": "compare missing.txt; build"})
    process = await shell.started()
    process.write(f"{line}\r\ndone\r\n")
    process.tree.exits = [exited]
    process.exit(0)

    result = data(await shell.returned(call))
    assert len(result["failed_programs"]) == 1
    assert "hint" in result


@pytest.mark.parametrize(
    ("command", "exits", "exit_code", "failed_programs", "hinted"),
    [
        (_BUILD, (ProgramExit("python.exe", 5),), 1, ["python.exe exited with code 5"], False),
        # One failed program whose code is the exit code repeats it.
        (_BUILD, (ProgramExit("git.exe", 128),), 128, None, False),
        (_BUILD, (ProgramExit("app.exe", 0xC0000005),), 0xC0000005, None, False),
        (_BUILD, (), 0xC0000005, None, False),
        (
            _BUILD,
            (ProgramExit("git.exe", 128), ProgramExit("python.exe", 128)),
            128,
            ["git.exe exited with code 128", "python.exe exited with code 128"],
            False,
        ),
        # An earlier rg with no matches is a normal search result, even beside another command.
        ("rg absent .; build", (ProgramExit("rg.exe", 1),), 0, None, False),
        (
            "git merge-base --is-ancestor a b; build",
            (ProgramExit("git.exe", 1, "merge-base --is-ancestor"),),
            0,
            None,
            False,
        ),
        (
            "git merge-base --is-ancestor a b; git status; build",
            (ProgramExit("git.exe", 128, "merge-base --is-ancestor"), ProgramExit("git.exe", 1)),
            0,
            [
                "git.exe exited with code 128 (merge-base --is-ancestor)",
                "git.exe exited with code 1",
            ],
            True,
        ),
        # Robocopy's codes below 8 are successes, and findstr and git diff answer with 1.
        (
            "robocopy a b; findstr x f; git diff --no-index a b; build",
            (
                ProgramExit("Robocopy.exe", 3),
                ProgramExit("findstr.exe", 1),
                ProgramExit("git.exe", 1, "diff"),
            ),
            0,
            None,
            False,
        ),
        (
            "robocopy a b; findstr x f; build",
            (ProgramExit("Robocopy.exe", 8), ProgramExit("findstr.exe", 2)),
            0,
            ["Robocopy.exe exited with code 8", "findstr.exe exited with code 2"],
            True,
        ),
        # Without the program's errors in the output, 1 can also be an unreadable file.
        (
            "findstr x f 2>$null; build",
            (ProgramExit("findstr.exe", 1),),
            0,
            ["findstr.exe exited with code 1"],
            True,
        ),
        (
            "rg invalid .; build",
            (ProgramExit("rg.exe", 2),),
            0,
            ["rg.exe exited with code 2"],
            True,
        ),
        # A program that failed before the last statement: the exit code is not its.
        (
            _BUILD,
            (ProgramExit("node.exe", 1, "tests/check.js"),),
            0,
            ["node.exe exited with code 1 (tests/check.js)"],
            True,
        ),
        # A single GUI program can fail after PowerShell reported a successful launch.
        (
            "viewer.exe --headless --script check.gd",
            (ProgramExit("viewer.exe", 1),),
            0,
            ["viewer.exe exited with code 1"],
            True,
        ),
        # A Select-Object -First stage stopped reading on purpose: git did not fail.
        (
            "git log --reverse | Select-Object -First 1; build --all",
            (ProgramExit("git.exe", 141),),
            0,
            None,
            False,
        ),
        *[
            pytest.param(
                command,
                (ProgramExit("cmd.exe", 5),),
                0,
                ["cmd.exe exited with code 5"],
                hinted,
                id=case,
            )
            for command, hinted, case in (
                ('cmd /c exit 5; "code=$LASTEXITCODE"', False, "status-interpolation"),
                ('cmd /c exit 5; if ($?) { "ok" }', False, "status-condition"),
                ('cmd /c exit 5; @"\ncode=${LASTEXITCODE}\n"@', False, "status-here-string"),
                ("cmd /c exit 5; '$LASTEXITCODE'", True, "literal-status-name"),
                ('cmd /c exit 5; "`$LASTEXITCODE"', True, "escaped-status-name"),
                ('cmd /c exit 5; "done" # $LASTEXITCODE', True, "status-comment"),
                ('"code=$LASTEXITCODE"; cmd /c exit 5', True, "status-before-failure"),
                ('cmd /c exit 5; $LASTEXITCODE = 0; "done"', True, "status-overwrite"),
                ('cmd /c exit 5; "$LASTEXITCODE"; cmd /c exit 5', True, "later-unhandled-failure"),
                (
                    'cmd /c exit 5; "$(cmd /c exit 0; $LASTEXITCODE)"',
                    True,
                    "interpolation-reads-nested-command-status",
                ),
                ("cmd /c exit 5; if ($false) { $LASTEXITCODE }", True, "conditional-read"),
                (
                    "cmd /c exit 5; foreach ($x in @()) { cmd /c exit 0; $LASTEXITCODE }",
                    True,
                    "read-belongs-to-loop-command",
                ),
                (
                    "cmd /c exit 5; $a = $LASTEXITCODE; foreach ($x in 1) { cmd /c exit 5 }",
                    True,
                    "unchecked-nested-command",
                ),
                (
                    "foreach ($x in 1) { cmd /c exit 5; $a = $LASTEXITCODE }",
                    False,
                    "loop-checks-its-own-command",
                ),
            )
        ],
    ],
)
@pytest.mark.asyncio
async def test_ended_command_reports_output_exit_code_failed_programs_and_environment(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    exits: tuple[ProgramExit, ...],
    exit_code: int,
    failed_programs: list[str] | None,
    hinted: bool,
) -> None:
    # Failed programs are Windows' and read as PowerShell on every host.
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    call = shell.call({"command": command, "env_keys": ["API_TOKEN"], "env": {"MODE": "ci"}})
    process = await shell.started()
    process.write("compiling\r\ndone\r\n")
    process.tree.exits = list(exits)
    process.exit(exit_code)

    result = data(await shell.returned(call))
    expected: JsonObject = {"status": "exited", "exit_code": exit_code, "output": "compiling\ndone"}
    if exit_code == 0xC0000005:
        expected["exit_code_hex"] = "0xC0000005"
    if failed_programs is not None:
        expected["failed_programs"] = failed_programs
    if hinted:
        assert isinstance(result.pop("hint"), str)
    assert result == expected
    if exit_code == 0xC0000005:
        shown = shell_detail_blocks({"command": command}, tool_success(result))
        assert any("0xC0000005" in block.get("text", "") for block in shown)
    launched_command, env = launched(shell.launcher)
    assert launched_command == command
    # No input, no terminal: PowerShell cannot prompt.
    assert shell.launcher.argv[0][1:-1] == (
        ["-NoProfile", "-NonInteractive", "-Command"] if sys.platform == "win32" else ["-c"]
    )
    assert shell.launcher.cwds[0] == shell.commands.cwd
    if sys.platform == "win32":
        # The call's own layer travels in the request: PowerShell starts with the same
        # environment for every call, so a shell started before the call can serve it.
        assert not {"API_TOKEN", "MODE", "VBOT_RUN_AGENT_ID"} & set(shell.launcher.envs[0])
    assert (env["VBOT_RUN_AGENT_ID"], env["VBOT_RUN_PROJECT_ID"]) == ("agent-a", "project-a")
    assert (env["API_TOKEN"], env["MODE"]) == ("value-of-API_TOKEN", "ci")
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    # A command that ended in its call is never listed as a background command.
    assert shell.manager.commands([OWNER]) == []
    assert shell.sink.submissions == []


def _numbered(count: int) -> list[str]:
    return [f"line {number:04d}" for number in range(count)]


def _letters(count: int) -> str:
    return "".join(chr(ord("a") + number % 26) for number in range(count))


@pytest.mark.parametrize(
    ("lines", "head", "tail", "omission"),
    [
        # 29,999 characters stay whole.
        (["x" * 99] * 300, 300, 0, None),
        # All content fits when the only extra character is the newline at the split.
        (["x" * 2_000, "y" * 28_000], 2, 0, None),
        (["x" * 2_000, "y" * 28_001], 1, 1, "1 character"),
        # Whole lines: the first within 2,000 characters, the last within the rest.
        (_numbered(5_000), 200, 2_800, "2,000 lines"),
        # A last line longer than the tail's room keeps its end.
        (["start", "y" * 25_000 + "z" * 25_000], 1, 1, "20,005 characters"),
        # A line longer than both parts keeps its start and its end.
        ([_letters(100_000)], 1, 1, "70,000 characters"),
        (["s" * 5_000, *_numbered(4_000)], 1, 2_800, "1,200 lines and 3,000 characters"),
    ],
    ids=[
        "whole",
        "join-newline",
        "one-cut",
        "lines",
        "long-last-line",
        "one-line",
        "long-first-line",
    ],
)
@pytest.mark.asyncio
async def test_long_output_keeps_its_first_and_last_characters_and_names_the_log_file(
    shell: Shell, lines: list[str], head: int, tail: int, omission: str | None
) -> None:
    text = "".join(f"{line}\n" for line in lines)
    call = shell.call({"command": "test"})
    process = await shell.started()
    process.write(text)
    process.exit(0)

    result = data(await shell.returned(call))
    assert "truncated" not in result and "log_file" not in result
    output = result["output"].split("\n")
    if omission is None:
        assert output == lines
        return
    shown_head, marker, shown_tail = output[:head], output[head], output[head + 1 :]
    # One marker says what was left out and names the file with all of it.
    assert re.fullmatch(rf"\[\.\.\. {omission} omitted; .*\]", marker), marker
    assert Path(named_log(marker)).read_bytes() == text.encode()
    assert len("\n".join(shown_head)) + len("\n".join(shown_tail)) <= 30_000
    assert len(shown_tail) == tail
    if head == 1 and len(lines[0]) > 2_000:
        assert shown_head == [lines[0][:2_000]]
    else:
        assert shown_head == lines[:head]
    if len(shown_tail) == 1 and len(lines[-1]) > len(shown_tail[0]):
        # The output's end, where errors and summaries are, stays in view.
        assert lines[-1].endswith(shown_tail[0])
    else:
        assert shown_tail == lines[-tail:]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["whole", "large", "partial-log", "running", "ssh", "oversize"])
async def test_code_mode_receives_complete_shell_output_or_a_failure(
    shell: Shell, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    context = dataclasses.replace(
        shell.context(),
        programmatic=True,
        parent_tool_name="code_mode",
        ssh_directory=SshDirectory("devbox", "C:/remote", "windows") if case == "ssh" else None,
    )
    monkeypatch.setattr(shell, "context", lambda: context)
    if case == "partial-log":

        def partial_write(fd: int, content: bytes) -> tuple[int, OSError]:
            return os.write(fd, content[:8]), OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(command_output_module, "_write_all", partial_write)

    # A marker printed by the command is data. Shell colors do not belong in the JSON.
    payload = {"text": "[... 8 lines omitted ...]" if case == "whole" else "x" * 80_000}
    if case == "oversize":
        # Fits as plain text, but not with the JSON escaping on the wire.
        monkeypatch.setattr(_programmatic_results, "MAX_RESPONSE_BYTES", 45_000)
        payload["text"] = "\\" * 20_000
    call = shell.call({"command": "report --json"})
    process = await shell.started()
    process.write("\x1b[32m" + json.dumps(payload) + "\x1b[0m\r\n")
    if case != "running":
        process.exit(3)
    returned = await shell.returned(call)
    if case == "partial-log":
        assert returned["error"]["code"] == "output_unavailable"
        return
    if case == "oversize":
        assert returned["error"]["code"] == "code_result_too_large"
        return
    result = data(returned)
    assert json.loads(result["output"]) == payload
    assert "truncated" not in result and "log_file" not in result
    if case != "running":
        assert (result["status"], result["exit_code"]) == ("exited", 3)
        return
    assert result["status"] == "running"
    command_id = result["command_id"]
    register_background_tasks_tool(shell.registry, shell.manager)

    async def status() -> JsonObject:
        return await dispatch_as_executor(
            shell.registry,
            dataclasses.replace(context, tool_name=BACKGROUND_TASKS_TOOL_NAME),
            {"action": "status", "id": command_id},
            [SHELL_TOOL_NAME, *COMPANIONS],
        )

    assert data(await status())["output"] == result["output"]
    process.write("done\n")
    process.exit(0)
    report = await shell.commands.finish(command_id)
    assert data(await status())["output"] == result["output"] + "\ndone"
    # A change in the middle keeps the length, first lines and last lines intact.
    assert report.log_path is not None
    with report.log_path.open("r+b") as log:
        log.seek(40_000)
        log.write(b"y")
    assert (await status())["error"]["code"] == "output_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [True, False])
async def test_inferred_output_encoding_is_named_beside_other_result_notes(
    shell: Shell, monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    monkeypatch.setattr(command_decoding_module, "windows_ansi_encoding", lambda: "cp1252")
    call = shell.call({"command": "program", "timeout": 0})
    process = await shell.started()
    raw = b"pg_ctl: kein Server l\xe4uft\n"
    process.write(raw)
    if ended:
        process.exit(0)
    result = data(await shell.returned(call))
    assert result["output"] == "pg_ctl: kein Server läuft"
    assert len(result["notes"]) == 2  # timeout interpretation and inferred encoding
    encoding_note = next(note for note in result["notes"] if "cp1252" in note)
    display = shell.registry.display_for_call(
        SHELL_TOOL_NAME,
        {"command": "program", "description": "Check output"},
        result=tool_success(result),
    )
    assert "description" in display["hidden_argument_keys"]
    assert all(
        note in [block["text"] for block in display["details"] if block["type"] == "notice"]
        for note in result["notes"]
    )
    if ended:
        return
    command_id = result["command_id"]
    register_background_tasks_tool(shell.registry, shell.manager)
    status = data(
        await dispatch_as_executor(
            shell.registry,
            dataclasses.replace(shell.context(), tool_name=BACKGROUND_TASKS_TOOL_NAME),
            {"action": "status", "id": command_id},
            [SHELL_TOOL_NAME, *COMPANIONS],
        )
    )
    assert status["notes"] == [encoding_note]
    process.exit(0)
    report = await shell.commands.finish(command_id)
    assert report.log_path is not None and report.log_path.read_bytes() == raw
    assert f"Note: {encoding_note}" in shell.sink.bodies[0]


def test_unknown_exit_code_warns_without_an_empty_hint() -> None:
    blocks = shell_detail_blocks(
        {"command": "build"}, tool_success({"status": "exited", "hint": " "})
    )
    assert [block for block in blocks if block["type"] == "notice"] == [
        {
            "type": "notice",
            "level": "warning",
            "text": "The command exited with an unknown exit code.",
        }
    ]


_MISSING_MAKE = "bash: make: command not found\n"


_MISSING_CMDLET = (
    "Get-Childltem: The term 'Get-Childltem' is not recognized as a name of a cmdlet.\n"
)


_INPUT_REDIRECTION_ERROR = "ParserError: The '<' operator is reserved for future use.\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "output", "exit_code", "expected", "notice_level"),
    [
        ("make", _MISSING_MAKE, 127, "`make`", "info"),
        ("cd src; rg -rn 'needle' . | Select-Object -First 1", "f.py:def n()", 0, "rg -n", "info"),
        ("python -c \"print('$field')\"", "\n", 0, "`$field`", "info"),
        (
            "$object = [pscustomobject]@{id=1}; $object.total += 2; 'done'",
            'SetValueInvocationException: Exception setting "total": '
            '"The property could not be set."\ndone',
            0,
            "SetValueInvocationException",
            "error",
        ),
        (
            "Select-String -Recurse -Pattern needle; 'done'",
            "Select-String: A parameter cannot be found that matches parameter name 'Recurse'.",
            0,
            "recursive search did not run",
            "error",
        ),
        (
            "Get-Content 'missing.txt'; 'done'",
            "Get-Content: Cannot find path 'C:\\work\\missing.txt' because it does not exist.",
            0,
            "PowerShell reported an error",
            "error",
        ),
        (
            "Get-Childltem; Get-ChildItem -File",
            _MISSING_CMDLET,
            0,
            "`Get-ChildItem`",
            "error",
        ),
        (
            "rg -n needle notes.txt | head; 'done'",
            "head: The term 'head' is not recognized as a name of a cmdlet.\ndone",
            0,
            "`rg -n needle notes.txt` did not run",
            "error",
        ),
        # Quoted text, comments and a different operation are not spelling evidence.
        (
            "Get-Childltem; Write-Output 'Get-ChildItem'; # Get-ChildItem",
            _MISSING_CMDLET,
            0,
            "`Get-Command Get-Childltem`",
            "error",
        ),
        (
            "Get-Childltem; Set-Childltem",
            _MISSING_CMDLET,
            1,
            "`Get-Command Get-Childltem`",
            "info",
        ),
        (
            "Get-Childltem; Get-ChildItem; Get-Childltems",
            _MISSING_CMDLET,
            1,
            "`Get-Command Get-Childltem`",
            "info",
        ),
        # rg wraps a lone backslash into an invalid regex.
        (
            r"""rg -n "\"field\"" src | Select-Object -First 20""",
            "rg: regex parse error:\n    (?:\\)\n    ^\nerror: unclosed group",
            2,
            "rg",
            "info",
        ),
        # < leaked from the regex after an escaped quote ended its outer string.
        (
            'python -c "pattern = r\\"(?s)<[^>]*>\\""',
            _INPUT_REDIRECTION_ERROR,
            1,
            "`@'` on its own line, the code on the following lines, then `'@ | python -` "
            "at the start of the final line",
            "info",
        ),
        # A real redirection in another statement keeps its own diagnosis.
        (
            'python -c "print(\\"x\\")"; python check.py < input.txt',
            _INPUT_REDIRECTION_ERROR,
            1,
            "`Get-Content input.txt | python script.py`",
            "info",
        ),
    ],
)
async def test_failed_command_gets_a_hint_in_its_result_and_its_delivery(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    output: str,
    exit_code: int,
    expected: str,
    notice_level: str,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    call = shell.call({"command": command})
    process = await shell.started()
    process.write(output)
    process.exit(exit_code)

    result = await shell.returned(call)
    hint = data(result)["hint"]
    assert expected in hint
    assert data(result)["exit_code"] == exit_code
    assert launched(shell.launcher)[0] == command
    assert data(result).get("output", "") == output.rstrip("\n")
    # The user sees the hint as well.
    notice = {"type": "notice", "level": notice_level, "text": f"Hint: {hint}"}
    assert notice in shell_detail_blocks({"command": command}, result)

    command_id = data(await shell.call({"command": command, "run_in_background": True}))[
        "command_id"
    ]
    process = await shell.started(2)
    process.write(output)
    process.tree.exits = [ProgramExit("make.exe", exit_code)] if exit_code else []
    process.exit(exit_code)
    await shell.commands.finish(command_id)
    # The hint follows the status line, which the status fold reads.
    body = shell.sink.bodies[0]
    assert background_command_statuses([note(body)]) == {
        command_id: "failed" if exit_code else "completed"
    }
    assert body.splitlines()[1] == f"Hint: {hint}"
    # A single failed program with the exit code the status line names is not repeated.
    assert "Failed programs" not in body
    if notice_level == "error":
        register_background_tasks_tool(shell.registry, shell.manager)
        arguments: JsonObject = {"action": "status", "id": command_id}
        context = dataclasses.replace(shell.context(), tool_name=BACKGROUND_TASKS_TOOL_NAME)
        status = await dispatch_as_executor(
            shell.registry, context, arguments, [SHELL_TOOL_NAME, *COMPANIONS]
        )
        display = shell.registry.display_for_call(
            BACKGROUND_TASKS_TOOL_NAME, arguments, context=context, result=status
        )
        assert notice in display["details"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "output", "emitted", "ssh"),
    [
        ("[int]'-'; 'last row'", "InvalidArgument: Cannot convert value.\nlast row", True, False),
        ("[int]'-'; 'last row'", "InvalidArgument: Cannot convert value.\nlast row", True, True),
        ("[int]'-'; 'last row'", "InvalidArgument: Cannot convert value.\nlast row", False, False),
        (
            "Get-Content 'missing.txt'; 'done'",
            "Get-Content: Cannot find path 'missing.txt' because it does not exist.",
            False,
            False,
        ),
    ],
)
async def test_powershell_error_signal_survives_exit_zero(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    output: str,
    emitted: bool,
    ssh: bool,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    if ssh:
        remote = dataclasses.replace(
            shell.context(), ssh_directory=SshDirectory("devbox", "C:/remote", "windows")
        )
        monkeypatch.setattr(shell, "context", lambda: remote)
    invocation = shell.call({"command": command, "run_in_background": True})
    process = await shell.started()
    command_id = data(await shell.returned(invocation))["command_id"]
    process.powershell_error = emitted
    process.write(output)
    process.exit(0)
    await shell.commands.finish(command_id)

    register_background_tasks_tool(shell.registry, shell.manager)
    arguments = {"action": "status", "id": command_id}
    context = dataclasses.replace(shell.context(), tool_name=BACKGROUND_TASKS_TOOL_NAME)
    result = await dispatch_as_executor(
        shell.registry, context, arguments, [SHELL_TOOL_NAME, *COMPANIONS]
    )
    payload = data(result)
    assert (payload["exit_code"], payload["output"]) == (0, output)
    assert payload.get("powershell_error") is (True if emitted else None)
    notices = shell.registry.display_for_call(
        BACKGROUND_TASKS_TOOL_NAME, arguments, context=context, result=result
    )["details"]
    assert any(block.get("level") == "error" for block in notices) is emitted
    assert ("hint" in payload) is emitted
    if emitted:
        assert payload["hint"] in shell.sink.bodies[0]


@pytest.mark.parametrize(
    ("command", "output", "earlier_failure"),
    [
        ("rg missing file 2>$null; rg -rn needle src", "f.py:def n()", True),
        ("rg -rn --files src", "src/n.py", False),
        ("rg -rn needle --replace name src", "f.py:n = name", False),
        ("rg -rn needle -rnew src", "f.py:n = new", False),
        ("rg -r n needle src", "f.py:def n()", False),
        ("echo 'n; rg -rn needle src'; # rg -rn needle src", "n; rg -rn needle src", False),
        ("rg -rn absent .; echo done", "done", False),
    ],
)
@pytest.mark.asyncio
async def test_rg_replacement_hint_respects_output_mode_and_prior_errors(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    output: str,
    earlier_failure: bool,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    call = shell.call({"command": command})
    process = await shell.started()
    if earlier_failure:
        process.tree.exits = [ProgramExit("rg.exe", 2)]
    process.write(output)
    process.exit(0)
    result = data(await shell.returned(call))
    assert result["output"] == output
    if earlier_failure:
        assert result["failed_programs"] == ["rg.exe exited with code 2"]
        assert "2>$null" in result["hint"] and "rg -n" in result["hint"]
    else:
        assert "hint" not in result


@pytest.mark.asyncio
async def test_powershell_error_preserves_independent_native_failure_advice(
    shell: Shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    command = "rg needle src/*.js; [int]'-'; 'last row'"
    call = shell.call({"command": command})
    process = await shell.started()
    process.tree.exits = [ProgramExit("rg.exe", 2)]
    process.powershell_error = True
    process.write(
        "rg: src/*.js: Invalid name (os error 123)\nInvalidArgument: Cannot convert value."
    )
    process.exit(0)

    result = await shell.returned(call)
    payload = data(result)
    assert payload["failed_programs"] == ["rg.exe exited with code 2"]
    assert "PowerShell emitted an error" in payload["hint"]
    assert "PowerShell passes `src/*.js`" in payload["hint"]
    assert [
        block
        for block in shell_detail_blocks({"command": command}, result)
        if block.get("text") == f"Hint: {payload['hint']}"
    ] == [{"type": "notice", "level": "error", "text": f"Hint: {payload['hint']}"}]


@pytest.mark.parametrize(
    ("command", "hinted"),
    [
        # Agents wrote a trailing & to keep a server running, as in bash.
        ("npm run dev &; Start-Sleep 5", True),
        # The call operator starts no job, and a job the command waited for needs no hint.
        ("& npm test; Start-Job { 1 } | Receive-Job -Wait", False),
    ],
)
@pytest.mark.asyncio
async def test_powershell_jobs_that_ended_with_the_command_are_named(
    shell: Shell, command: str, hinted: bool
) -> None:
    call = shell.call({"command": command})
    process = await shell.started()
    process.tree.jobs_ended = 1
    process.exit(0)

    result = data(await shell.returned(call))
    assert ("run_in_background" in result.get("hint", "")) is hinted
    assert "failed_programs" not in result


class _Tree:
    """The caller's Sub-Agents, as ``SubAgentTree.subagents`` returns them."""

    def __init__(self, *subagents: SubAgentState) -> None:
        self.items = list(subagents)

    async def subagents(
        self, caller: SessionAddress, *, strict: bool = False
    ) -> list[SubAgentState]:
        return self.items

    async def running_work(self, subagent: SubAgentState) -> list[str]:
        return []


def _subagent(reply_target: str = "parent") -> SubAgentState:
    return SubAgentState(
        id="sub_chat",
        title="Chat bug hunt",
        agent_id="agent-a",
        session=SessionAddress("project-a", "agent-a", "session-sub"),
        parent_id=None,
        status="working",
        last_tool="bash",
        activity_file=None,
        reply_target=reply_target,
    )


@pytest.mark.parametrize(
    ("command", "seconds", "running", "named"),
    [
        # An Agent slept 45-270 seconds per call for 17 minutes while its Sub-Agents worked.
        ("Start-Sleep -Seconds 90; Get-ChildItem report.md", 90, "subagent", "sub_chat"),
        ("sleep 60 && ls", 60, "command", "command cmd_"),
        # A short pause for a page to settle waits for nothing of the caller's.
        ("Start-Sleep 2; playwright-cli snapshot", 2, "subagent", None),
        ("npm test", 90, "subagent", None),
        ("Start-Sleep 90", 90, None, None),
        # Its answers go to the user, not to the caller.
        ("Start-Sleep 90", 90, "user_subagent", None),
    ],
)
@pytest.mark.asyncio
async def test_a_command_that_sleeps_while_own_work_runs_is_told_how_to_wait(
    tmp_path: Path, command: str, seconds: float, running: str | None, named: str | None
) -> None:
    tree = _Tree()
    if running == "subagent":
        tree.items.append(_subagent())
    elif running == "user_subagent":
        tree.items.append(_subagent("user"))
    async with started_shell(tmp_path, subagents=tree) as shell:
        if running == "command":
            data(await shell.call({"command": "build", "run_in_background": True}))
            await shell.started()
        call = shell.call({"command": command, "timeout": 300})
        process = await shell.started(2 if running == "command" else 1)
        await shell.commands.advance(seconds, step=1)
        process.exit(0)

        hint = data(await shell.returned(call)).get("hint")
        if named is None:
            assert hint is None
        else:
            assert hint is not None and named in hint and "no tool call" in hint


@pytest.mark.asyncio
async def test_a_command_owns_every_exit_code_after_acknowledging_its_request(shell: Shell) -> None:
    first = shell.call({"command": "tool"})
    (await shell.started()).exit(REQUEST_UNREADABLE_EXIT_CODE)
    assert data(await shell.returned(first))["exit_code"] == REQUEST_UNREADABLE_EXIT_CODE
    if sys.platform != "win32":
        return
    second = shell.call({"command": "tool"})
    process = await shell.started(2)
    own_code = not_run_code(shell.launcher, "request_unreadable", index=1)
    process.request_received = True
    process.write("command output\n")
    process.exit(own_code)
    result = data(await shell.returned(second))
    assert (result["exit_code"], result["output"]) == (own_code, "command output")
