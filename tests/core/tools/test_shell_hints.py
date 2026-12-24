"""Failure hints for common programs, host shells and available Tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.tools import _shell_hint_common as shell_hint_common
from tests.core.tools.shell_hint_test_support import (
    NOT_RECOGNIZED,
    NOT_RECOGNIZED_DE,
    annotate_failure,
)

_STORE_PYTHON = (
    "Python was not found; run without arguments to install from the Microsoft Store, or "
    "disable this shortcut from Settings > Apps > Advanced app settings > App execution aliases."
)


@pytest.mark.parametrize(
    ("command", "exit_code", "output", "expected"),
    [
        pytest.param("echo hi", 0, "hi", None, id="success_is_never_annotated"),
        pytest.param("true", 7, "some arbitrary failure text", None, id="unknown_failure"),
        ("python setup.py", 127, "bash: python: command not found", ["python3"]),
        ("pip install x", 127, "sh: pip: command not found", ["pip3"]),
        ("-c", 127, "bash: line 1: -c: command not found", None),
        ("--color=always", 127, "bash: line 1: --color=always: command not found", None),
        ("'-H: Accept'", 127, "bash: line 1: -H: Accept: command not found", None),
        ("sudo cargo", 1, "sudo: cargo: command not found", ["`command -v cargo`"]),
        ("-c", 1, NOT_RECOGNIZED.format(name="-c"), None),
        ("-c\nWrite-Output ok", 0, NOT_RECOGNIZED.format(name="-c") + "\nok", None),
        ("--color=always", 1, NOT_RECOGNIZED.format(name="--color=always"), None),
        (
            "make build",
            127,
            "bash: line 1: make: command not found",
            ["`make`", "`command -v make`"],
        ),
        (
            "cargo build",
            1,
            "The term 'cargo' is not recognized as a name of a cmdlet, "
            "function, script file, or executable program.",
            ["`cargo`", "Check with `Get-Command cargo`"],
        ),
        (
            "git branch feature",
            1,
            "fatal: a branch named 'feature' already exists",
            ["'feature' already exists"],
        ),
        (
            "python -m http.server 8000",
            1,
            "OSError: [Errno 98] Address already in use",
            ["The requested port is already in use"],
        ),
        (
            "uvicorn app:app",
            1,
            "ERROR: [Errno 98] error while attempting to bind on address ('127.0.0.1', 8421)",
            ["Port 8421 is already in use"],
        ),
        ("git push", 1, "error: API rate limit exceeded for user", ["rate limit"]),
        (
            "gh pr list --json bogus",
            1,
            'gh: Unknown JSON field: "bogus"\nValid fields are: author, body',
            ["no JSON field 'bogus'"],
        ),
        pytest.param(
            "python",
            1,
            "bash: python: command not found\nfatal: a branch named 'x' already exists",
            ["python3"],
            id="first_match_wins",
        ),
        pytest.param(
            "python",
            127,
            "ok\n" * 2000 + "bash: python: command not found\n" + "ok\n" * 2000,
            None,
            id="scan_window_skips_the_middle",
        ),
        (
            "Select-String -Pattern todo -Recurse",
            1,
            "Select-String: A parameter cannot be found that matches parameter name 'Recurse'.",
            ["`rg -n 'text' .`"],
        ),
        pytest.param(
            "Select-String todo " * 40_000 + "| Select-String -Pattern todo -Recurse",
            1,
            "Select-String: A parameter cannot be found that matches parameter name 'Recurse'.",
            ["`rg -n 'text' .`"],
            id="long_command_is_scanned_once",
        ),
        pytest.param(
            'Select-String -Path *.py -Pattern "todo|fixme" -Recurse',
            1,
            "Select-String: A parameter cannot be found that matches parameter name 'Recurse'.",
            ["`rg -n 'text' .`"],
            id="pipe_inside_the_quoted_pattern",
        ),
        # Windows' app execution alias stands in for python3, not for python.
        (
            "python3 app.py",
            9009,
            _STORE_PYTHON,
            ["`python3` is the Microsoft Store placeholder on this machine: run `python` instead."],
        ),
        pytest.param("python app.py", 9009, _STORE_PYTHON, None, id="store_python_named_python"),
        pytest.param(
            "pip install -r requirements.txt",
            1,
            "Collecting package "
            + "x" * 90
            + "\n"
            + ("Downloading " + "y" * 100 + "\n") * 120
            + "ModuleNotFoundError: No module named 'setuptools'",
            ["Python cannot import 'setuptools'"],
            id="error_after_long_output",
        ),
        pytest.param(
            "python -m http.server 8000",
            1,
            "OSError: [WinError 10048] Only one usage of each socket address "
            "(protocol/network address/port) is normally permitted",
            ["The requested port is already in use"],
            id="windows_port_in_use",
        ),
        pytest.param(
            "timeout 30 make test",
            124,
            "",
            ["the `timeout` program in the command stopped it at its time limit"],
            id="timeout_program",
        ),
        pytest.param("make test", 124, "", None, id="exit_124_without_timeout_program"),
        # A command gets no input and has no terminal.
        pytest.param(
            "Read-Host 'Name'",
            1,
            "Read-Host: PowerShell is in NonInteractive mode. Read and Prompt functionality is "
            "not available.",
            ["PowerShell cannot prompt in a command: pass the value as a parameter"],
            id="powershell_prompt",
        ),
        pytest.param(
            "Get-Credential",
            1,
            "Get-Credential: PowerShell befindet sich im Nichtinteraktiv-Modus. Lese- und "
            "Promptfunktionen sind nicht verfügbar.",
            ["add -Confirm:$false or -Force to a cmdlet that asks for confirmation."],
            id="powershell_prompt_german",
        ),
        pytest.param(
            "docker run -it ubuntu bash",
            1,
            "the input device is not a TTY",
            ["run the container without -t, and without -i unless you pipe input into it."],
            id="container_tty",
        ),
        pytest.param(
            "python ask.py",
            1,
            'Traceback (most recent call last):\n  File "ask.py", line 1\nEOFError: EOF when '
            "reading a line\nbash: python: command not found",
            ["The program asked for input, and commands get none."],
            id="end_of_input_before_not_installed",
        ),
        pytest.param(
            "npm init vite",
            1,
            "Error: User force closed the prompt with 0 null",
            ["such as -y or --yes, or pipe it into the program within the command."],
            id="prompt_library_closed",
        ),
        # A Python failure is its last traceback's exception, not data printed before it.
        pytest.param(
            "python probe.py",
            1,
            "dir path -> [Errno 13] Permission denied: 'C:\\w\\d'\n"
            "Traceback (most recent call last):\n"
            '  File "probe.py", line 34, in <module>\n'
            "    print('Permission denied')\n"
            "TypeError: expected str, bytes or os.PathLike object, not State",
            None,
            id="data_before_the_traceback_is_not_the_failure",
        ),
        pytest.param(
            "python write.py",
            1,
            "Traceback (most recent call last):\n"
            '  File "write.py", line 3, in <module>\n'
            "PermissionError: [Errno 13] Permission denied: 'out.db'",
            [],
            id="python_failure_is_its_exception",
        ),
        pytest.param(
            "python prepare.py; git branch feature",
            1,
            "Traceback (most recent call last):\n"
            '  File "prepare.py", line 1, in <module>\n'
            "ValueError: no input\n"
            "fatal: a branch named 'feature' already exists",
            ["'feature' already exists"],
            id="output_after_the_traceback_counts",
        ),
        pytest.param(
            "Run the unit tests",
            127,
            "bash: line 1: Run: command not found",
            ["command holds a description"],
            id="description_sent_as_command",
        ),
    ],
)
def test_failure_output_gets_the_matching_hint(
    command: str, exit_code: int, output: str, expected: list[str] | None
) -> None:
    hint = annotate_failure(command, exit_code, output)

    if expected is None:
        assert hint is None
    else:
        assert hint is not None
        for fragment in expected:
            assert fragment in hint


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("git merge feature", "Git stopped the merge at a conflict"),
        ("git pull", "Git stopped the merge at a conflict"),
        ("git pull --rebase origin main", "run `git rebase --continue`; `git rebase --abort`"),
        ("git rebase main", "run `git rebase --continue`; `git rebase --abort` undoes"),
        ("git cherry-pick abc123", "run `git cherry-pick --continue`"),
        ("git revert HEAD", "run `git revert --continue`"),
        ("git stash pop", "the stash stays in the stash list until `git stash drop`"),
        ("git am fix.patch", "run the stopped git command with --continue, or with --abort"),
    ],
)
def test_merge_conflict_names_the_stopped_git_operation(command: str, expected: str) -> None:
    output = (
        "CONFLICT (content): Merge conflict in src/a.py\n"
        "Automatic merge failed; fix conflicts and then commit the result."
    )

    hint = annotate_failure(command, 1, output)

    assert hint is not None
    assert expected in hint
    assert "Resolve them and `git add` them" in hint


@pytest.mark.parametrize("powershell", [False, True])
@pytest.mark.parametrize(
    ("exit_code", "output", "posix_expected"),
    [
        (126, "", "`chmod +x`"),
        (137, "", "SIGKILL"),
        pytest.param(137, "bash: python: command not found", "python3", id="output_beats_code"),
        (1, "bash: ./deploy.sh: Permission denied", "Check its owner and permissions"),
        (1, "Remove-Item: Access to the path 'C:\\data\\app.log' is denied.", ""),
    ],
)
def test_platform_specific_hints_follow_the_host_shell(
    monkeypatch: pytest.MonkeyPatch,
    powershell: bool,
    exit_code: int,
    output: str,
    posix_expected: str,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", powershell)

    hint = annotate_failure("run", exit_code, output)

    if "Access to the path" in output:
        # PowerShell's wording; bash never prints it.
        assert (hint is not None) is powershell
    elif "Permission denied" in output:
        assert hint is not None
        assert "sudo" not in hint
    else:
        # PowerShell passes these codes on from bash, wsl, docker or ssh.
        assert hint is not None and posix_expected in hint


@pytest.mark.parametrize(
    ("command", "output", "offered", "expected"),
    [
        (
            "git log | grep fix",
            NOT_RECOGNIZED_DE.format(name="grep"),
            set(),
            "Filter command output with `| Select-String 'text'` (add -CaseSensitive to match "
            "grep, -NotMatch for -v), and search files with `rg -n 'text' .`.",
        ),
        (
            "sed -i 's/a/b/' f",
            NOT_RECOGNIZED_DE.format(name="sed"),
            set(),
            "`sed` does not exist in PowerShell: replace text in a file with "
            "`(Get-Content f) -replace 'old', 'new' | Set-Content f`, and print a line range "
            "with `Get-Content f | Select-Object -Skip 9 -First 10`.",
        ),
        (
            "sed -n '10,20p' f",
            NOT_RECOGNIZED_DE.format(name="sed"),
            {"apply_patch", "edit", "read"},
            "`sed` does not exist in PowerShell: change files with apply_patch, replace text in "
            "command output with `-replace 'old', 'new'`, and read a line range with read.",
        ),
        (
            "sed -i 's/a/b/' f",
            NOT_RECOGNIZED_DE.format(name="sed"),
            {"edit"},
            "change files with edit,",
        ),
        (
            "head -n 5 notes.txt",
            NOT_RECOGNIZED.format(name="head"),
            {"read"},
            "with read and limit.",
        ),
        (
            "tail -n 20 app.log",
            NOT_RECOGNIZED.format(name="tail"),
            {"read"},
            "with read and a negative offset, such as -20.",
        ),
        # find.exe's messages follow the Windows display language.
        (
            "find . -name '*.md'",
            "FIND: Parameter format not correct",
            set(),
            "`rg --files -g '*.md'`",
        ),
        (
            "find src -type f",
            "FIND: Parameterformat falsch",
            set(),
            "`rg --files -g '*.md'`",
        ),
        (
            "python ask.py",
            "EOFError: EOF when reading a line",
            {"terminal"},
            "pipe it into the program within the command. To answer it yourself, run the "
            "program with terminal.",
        ),
        ("python ask.py", "EOFError: EOF when reading a line", set(), "within the command."),
        (
            "docker run -it ubuntu bash",
            "the input device is not a TTY",
            {"terminal"},
            "To work inside the container interactively, run it with terminal.",
        ),
    ],
)
def test_hints_name_only_the_tools_the_agent_is_offered(
    command: str, output: str, offered: set[str], expected: str
) -> None:
    hint = annotate_failure(command, 1, output, offers=offered.__contains__)

    assert hint is not None
    assert expected in hint
    for tool in {"read", "apply_patch", "edit", "terminal"} - offered:
        assert f" {tool}." not in hint and f" {tool}," not in hint


@pytest.mark.parametrize(
    ("command", "named"),
    [
        ("backend/.venv/Scripts/python.exe -m pytest", True),
        # After a location change the path was resolved elsewhere.
        ("cd backend; .venv/Scripts/python.exe -m pytest", False),
    ],
)
def test_a_missing_relative_program_path_names_where_it_was_resolved(
    tmp_path: Path, command: str, named: bool
) -> None:
    missing = command.split("; ")[-1].split(" ")[0]

    hint = annotate_failure(command, 1, NOT_RECOGNIZED.format(name=missing), workdir=tmp_path)

    assert hint is not None and f"No file `{missing}` exists relative to" in hint
    assert (tmp_path.as_posix() in hint) is named
    assert "not installed" not in hint


@pytest.mark.parametrize(
    ("command", "hinted"),
    [
        (
            "Start-Sleep -Seconds 90; "
            "Get-Content C:\\vbot\\commands\\s2db0\\tmp_k3x9a0b2c4d1.log -Tail 5",
            True,
        ),
        ("sleep 60 && tail -n 5 /home/u/.vbot/commands/s2db0/tmp_k3x9a0b2c4d1.log", True),
        # Waiting for something else, or reading the log without waiting.
        ("Start-Sleep 5; Get-Content server.log -Tail 5", False),
        ("Get-Content C:\\vbot\\commands\\s2db0\\tmp_k3x9a0b2c4d1.log -Tail 5", False),
    ],
)
def test_waiting_to_read_a_background_command_log_names_the_result_message(
    command: str, hinted: bool
) -> None:
    hint = annotate_failure(command, 0, "step 3/9")

    assert (hint is not None and "new message" in hint) is hinted
