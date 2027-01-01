"""Failure hints from process exits, piped output and partial execution."""

from __future__ import annotations

import pytest

from core.tools import _shell_hint_common as shell_hint_common
from core.tools import shell_hints
from tests.core.tools.shell_hint_test_support import (
    NOT_RECOGNIZED,
    PYTHON_FAILED,
    annotate_failure,
)

_GIT_128 = ("git.exe exited with code 128",)


_GIT_141 = ("git.exe exited with code 141",)
_NODE_FAILED = ("node.exe exited with code 1",)
# What Python on Windows prints when it writes to an output that was closed.
_CLOSED_OUTPUT = (
    "Traceback (most recent call last):\n"
    '  File "build.py", line 9, in <module>\n'
    "OSError: [Errno 22] Invalid argument"
)


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    ("command", "output", "failed", "printed", "names"),
    [
        # The closed output's error proves the stop.
        (
            "python build.py | Select-Object -First 8",
            _CLOSED_OUTPUT,
            PYTHON_FAILED,
            8,
            ("`Select-Object -First 8`", "python", "Errno 22", "-Wait"),
        ),
        # Otherwise the program's own failure, whose error lines the stage received.
        (
            "python check.py --url x 2>&1 | Select-Object -First 3",
            "usage: check.py [-h]",
            ("python.exe exited with code 2",),
            3,
            ("`Select-Object -First 3`", "python", "code 2"),
        ),
        (
            "& 'C:/venv/Scripts/python.exe' build.py *>&1 | select -f:4; 'done'",
            "step",
            PYTHON_FAILED,
            5,
            ("`select -f:4`", "python"),
        ),
        (
            "cd app; node tests/check.js 2>&1 | Select-Object -Skip 2 -First 20",
            "checked",
            ("node.exe exited with code 1 (tests/check.js)",),
            20,
            ("`Select-Object -Skip 2 -First 20`", "node", "code 1"),
        ),
        # $LASTEXITCODE read after a stage that passed its lines does not hold the
        # program's code; a stage that did not fill waited for the program.
        (
            'python check.py 2>&1 | Select-Object -First 3; "exit=$LASTEXITCODE"',
            "error: bad url",
            PYTHON_FAILED,
            4,
            ("`Select-Object -First 3`", "$LASTEXITCODE"),
        ),
        (
            'python check.py 2>&1 | Select-Object -First 3; "exit=$LASTEXITCODE"',
            "error: bad url",
            PYTHON_FAILED,
            3,
            None,
        ),
        # No failed program: it finished its work; its errors bypassed the stage;
        # a run outside such a pipeline may have failed.
        ("python build.py 2>&1 | Select-Object -First 8", "step", (), 8, None),
        # The output already shows why it failed, in any language or as a mark.
        (
            "python check.py --url x 2>&1 | Select-Object -First 3",
            "Traceback (most recent call last):\nValueError: bad url",
            ("python.exe exited with code 2",),
            3,
            None,
        ),
        ("node t.js 2>&1 | Select-Object -First 2", "FEHLER  page.html", _NODE_FAILED, 2, None),
        ("node t.js 2>&1 | Select-Object -First 2", "   \u2717 page.html", _NODE_FAILED, 2, None),
        (
            "node t.js 2>&1 | Select-Object -First 2",
            "AssertionError [ERR_ASSERTION]: 1 == 2",
            _NODE_FAILED,
            2,
            None,
        ),
        ("python build.py | Select-Object -First 8", "ValueError: bad", PYTHON_FAILED, 8, None),
        (
            "python build.py 2>&1 | Select-Object -First 2; python build.py --check",
            "step",
            PYTHON_FAILED,
            8,
            None,
        ),
        # Another statement's output makes the stage's lines unknown, and shared
        # output cannot establish which of two calls hit the closed pipe.
        (
            "python check.py 2>&1 | Select-Object -First 2; python report.py",
            "checked",
            ("python.exe exited with code 2 (check.py)",),
            8,
            None,
        ),
        (
            "python check.py 2>&1 | Select-Object -First 2; python report.py",
            _CLOSED_OUTPUT,
            ("python.exe exited with code 2 (check.py)",),
            8,
            None,
        ),
        ("Write-Output 'a'; node t.js 2>&1 | Select-Object -First 3", "a", _NODE_FAILED, 3, None),
        # A stage behind another stage, or inside a block, passed fewer lines than
        # the command printed.
        (
            "node t.js 2>&1 | Select-String Fehler | Select-Object -First 12",
            "page.html",
            _NODE_FAILED,
            12,
            None,
        ),
        (
            "foreach ($u in 'a', 'b') { python check.py $u 2>&1 | Select-Object -First 1 }",
            "hits=0",
            PYTHON_FAILED * 2,
            2,
            None,
        ),
        # The output never reached 8 lines, -Wait lets it finish, a query loses
        # nothing, and -Last reads to the end.
        ("python build.py 2>&1 | Select-Object -First 20", "step", PYTHON_FAILED, 8, None),
        ("python build.py 2>&1 | Select-Object -First 8 -Wait", "step", PYTHON_FAILED, 8, None),
        (
            "git log 2>&1 | Select-Object -First 8",
            "commit",
            ("git.exe exited with code 128",),
            8,
            None,
        ),
        ("python build.py 2>&1 | Select-Object -Last 8", "step", PYTHON_FAILED, 8, None),
        (
            "Write-Output '| Select-Object -First 1'; python build.py 2>&1",
            "step",
            PYTHON_FAILED,
            8,
            None,
        ),
    ],
)
def test_a_program_that_failed_behind_a_select_first_stage_is_explained(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    output: str,
    failed: tuple[str, ...],
    printed: int,
    names: tuple[str, ...] | None,
    exit_code: int,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(
        command, exit_code, output, failed_programs=failed, output_lines=printed
    )

    if names is None:
        assert hint is None
    else:
        assert hint is not None
        for name in names:
            assert name in hint
        assert "1 lines" not in hint
        # Exit code 0 does not show the failure; the hint says so.
        assert ("code 0" in hint) is (exit_code == 0)
    # Select-Object is PowerShell's.
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, 0, output, failed_programs=failed) is None


@pytest.mark.parametrize(
    ("command", "output", "names"),
    [
        # grep was not found, so the checker before it never ran.
        (
            "python check.py 2>&1 | grep FAIL; Write-Output done",
            f"{NOT_RECOGNIZED.format(name='grep')}\ndone",
            ("Select-String", "`python check.py 2>&1` did not run", "code 0"),
        ),
        # A program called by its quoted path.
        (
            "& 'C:\\tools\\lint.exe' src; 'done'",
            f"{NOT_RECOGNIZED.format(name='C:\\tools\\lint.exe')}\ndone",
            ("No file exists at", "did not run", "code 0"),
        ),
        # A redirection to /dev/null kept its statement from running.
        (
            "python check.py 2>/dev/null; 'done'",
            "Out-File: Could not find a part of the path 'C:\\dev\\null'.\ndone",
            ("`2>$null`", "/dev/null did not run", "code 0"),
        ),
        # The error text is a program's output: the command calls no such name.
        ("python check.py", NOT_RECOGNIZED.format(name="grep"), None),
        ("python check.py --skip 'grep'", NOT_RECOGNIZED.format(name="grep"), None),
        ("rg grep errors.log", NOT_RECOGNIZED.format(name="grep"), None),
        ("rg 'not recognized' archive.txt", NOT_RECOGNIZED.format(name="rg"), None),
        ("rg 'not recognized' archive.txt; 'done'", NOT_RECOGNIZED.format(name="rg"), None),
        (
            "if ($false) { Missing-Stage }; Get-Content archive.txt; 'done'",
            NOT_RECOGNIZED.format(name="Missing-Stage"),
            None,
        ),
        (
            "Write-Output \"The term 'Write-Output' is not recognized as a name of a cmdlet.\"",
            "The term 'Write-Output' is not recognized as a name of a cmdlet.",
            None,
        ),
        (
            "Write-Output prepared && Missing-Stage; 'done'",
            NOT_RECOGNIZED.format(name="Missing-Stage"),
            ("did not run",),
        ),
        (
            "& { Missing-Stage }; 'done'",
            NOT_RECOGNIZED.format(name="Missing-Stage"),
            ("did not run",),
        ),
        (
            "if ($true) {\n  Get-Content input | Missing-Stage\n}\n'done'",
            "Missing-Stage: \nLine |\n  2 |    Get-Content input | Missing-Stage\n"
            "    |                        ~~~~~~~~~~~~~\n"
            "    | The term 'Missing-Stage' is not recognized as a name of a cmdlet.",
            ("did not run",),
        ),
        ("Write-Output 'C:\\dev\\null'", "C:\\dev\\null", None),
        (
            "rg '2>/dev/null' errors.log",
            "Out-File: Could not find a part of the path 'C:\\dev\\null'.",
            None,
        ),
        (
            "if ($false) { echo ignored 2>/dev/null }; "
            '''Write-Output "Out-File: Could not find a part of the path 'C:\\dev\\null'."''',
            "Out-File: Could not find a part of the path 'C:\\dev\\null'.",
            None,
        ),
        (
            "Get-Content './missing.txt'; 'after'",
            "Get-Content: Cannot find path 'C:\\work\\missing.txt' because it does not exist.\n"
            "after",
            (),
        ),
        (
            "'before'\nSelect-String -Path missing.txt -Pattern needle\n'after'",
            "Select-String: \nLine |\n   2 | Select-String -Path missing.txt -Pattern needle\n"
            "     | ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~\n"
            "     | Cannot find path 'C:\\work\\missing.txt' because it does not exist.\nafter",
            (),
        ),
        (
            "Select-String -Path src -Pattern needle -Recurse; 'after'",
            "Select-String: A parameter cannot be found that matches parameter name 'Recurse'."
            "\nafter",
            ("recursive search did not run", "code 0", "rg -n"),
        ),
        (
            "'before'\nSelect-String -Path src -Pattern 'needle|hay' -Recurse | "
            "Select-Object -First 1",
            "before\nSelect-String: \nLine |\n   2 |  … 'needle|hay' -Recurse | Selec …\n"
            "     |                 ~~~~~~~~\n"
            "     | A parameter cannot be found that matches parameter name 'Recurse'.",
            ("recursive search did not run", "code 0", "rg -n"),
        ),
        (
            "Get-ChildItem -Recurse | Select-String -Pattern 'Select-String -Recurse'",
            "Select-String: A parameter cannot be found that matches parameter name 'Recurse'.",
            None,
        ),
        (
            "Select-String -Pattern (Get-ChildItem -Recurse) && Get-ChildItem -Recurse",
            "Select-String: A parameter cannot be found that matches parameter name 'Recurse'.",
            None,
        ),
        (
            '[int]::Parse("value"); "done"',
            'MethodInvocationException: Exception calling "Parse" with "1" argument(s): failed'
            "\ndone",
            ("MethodInvocationException", "code 0"),
        ),
        (
            "'before'\n$null.Value()\n'after'",
            "InvalidOperation: \nLine |\n   2 |  $null.Value()\n     |  ~~~~~~~~~~~~~\n"
            "     | You cannot call a method on a null-valued expression.\nafter",
            ("InvalidOperation", "code 0"),
        ),
        (
            "Get-Content runtime.log",
            'MethodInvocationException: Exception calling "Sqrt" with "1" argument(s): failed',
            None,
        ),
        (
            "$null.Value(); 'done'",
            "InvalidOperation: You cannot call a method on a null-valued expression.\ndone",
            ("InvalidOperation", "code 0"),
        ),
        (
            "1 / 0; 'done'",
            "RuntimeException: Attempted to divide by zero.\ndone",
            ("RuntimeException", "code 0"),
        ),
        (
            "[IO.File]::ReadAllText('runtime.log')",
            'MethodInvocationException: Exception calling "ReadAllText" with "1" argument(s): '
            "failed",
            None,
        ),
        (
            "$o = [pscustomobject]@{b=1}; $o.b += 1; Get-Content runtime.log",
            'SetValueInvocationException: Exception setting "b": failed',
            None,
        ),
        (
            "if ($false) { $o.b = 1 }; Get-Content runtime.log",
            'SetValueInvocationException: Exception setting "b": failed',
            None,
        ),
        (
            "$null.Other(); 'done'",
            "RuntimeException: \nLine |\n  1 |  $missing.Value()\n    |  ~~~~~~~~~~~~~\n"
            "    | No matching property.",
            None,
        ),
        # An error read from a log is data, even when it names the reading cmdlet.
        (
            "$answer = read-host 'Name'; 'continued'",
            "Read-Host: PowerShell is in NonInteractive mode. Read and Prompt functionality "
            "is not available.\ncontinued",
            (),
        ),
        (
            "Get-Content 'errors.log'",
            "Read-Host: PowerShell is in NonInteractive mode. Read and Prompt functionality "
            "is not available.",
            None,
        ),
        (
            "Get-Content 'errors.log'",
            "Get-Content: Cannot find path 'C:\\work\\missing.txt' because it does not exist.",
            None,
        ),
        (
            "Get-Content 'errors.log'",
            "Get-Content: \nLine |\n   1 | Get-Content missing.txt\n"
            "     | ~~~~~~~~~~~~~~~~~~~~~~~\n     | Cannot find path 'missing.txt'.",
            None,
        ),
    ],
)
def test_a_statement_powershell_could_not_run_behind_exit_code_0_is_named(
    monkeypatch: pytest.MonkeyPatch, command: str, output: str, names: tuple[str, ...] | None
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, 0, output)

    if names is None:
        assert hint is None
    else:
        assert hint is not None
        for name in names:
            assert name in hint
    # Only PowerShell runs commands this way.
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, 0, output) is None


@pytest.mark.parametrize(
    ("command", "failed", "output", "expected"),
    [
        (
            "rg needle src/*.js; rg other src",
            ["rg.exe exited with code 2"],
            "rg: src/*.js: IO error for operation on src/*.js: Invalid name (os error 123)",
            "src/*.js",
        ),
        (
            "rg needle src/*.js; rg other src",
            ["git.exe exited with code 2"],
            "rg: src/*.js: Invalid name (os error 123)",
            None,
        ),
        (
            "rg needle absent; Get-Content src/*.js",
            ["rg.exe exited with code 2"],
            "rg: src/*.js: Invalid name (os error 123)",
            None,
        ),
        (
            "rg needle src/*.js; Get-Content error.log",
            ["rg.exe exited with code 2"],
            "src/*.js: example text",
            None,
        ),
    ],
)
def test_failed_child_must_report_the_wildcard_it_received_behind_a_successful_exit(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    failed: list[str],
    output: str,
    expected: str | None,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    hint = annotate_failure(command, 0, output, failed_programs=failed)
    if expected is None:
        assert hint is None
    else:
        assert hint is not None and expected in hint and "Get-ChildItem" in hint
        assert "--max-depth 1 -g '*.js'" in hint and "'src'" in hint
        assert ".FullName" not in hint


@pytest.mark.parametrize("powershell", [True, False])
@pytest.mark.parametrize(
    ("command", "exit_code", "output", "hinted"),
    [
        (
            "blender --background --python scene.py",
            0,
            "Traceback (most recent call last):\nTypeError: invalid mesh\n",
            True,
        ),
        (
            "blender --background --python-expr 'raise ValueError()'",
            0,
            "Traceback (most recent call last):\nValueError: invalid mesh\n",
            True,
        ),
        (
            "blender --background --python scene.py",
            1,
            "Traceback (most recent call last):\nTypeError: invalid mesh\n",
            False,
        ),
        (
            "blender --background --python-exit-code 1 --python scene.py",
            0,
            "Traceback (most recent call last):\nValueError: add-on failed\n",
            False,
        ),
        (
            "blender --background --python scene.py --python-exit-code 1",
            0,
            "Traceback (most recent call last):\nTypeError: invalid mesh\n",
            True,
        ),
        ("blender --background --python scene.py", 0, "Rendered scene\n", False),
        (
            "Get-Content 'blender.log'",
            0,
            "Traceback (most recent call last):\nTypeError: invalid mesh\n",
            False,
        ),
        (
            "Write-Output 'blender --python scene.py'",
            0,
            "Traceback (most recent call last):\nTypeError: invalid mesh\n",
            False,
        ),
    ],
)
def test_blender_python_errors_explain_zero_exits(
    monkeypatch: pytest.MonkeyPatch,
    powershell: bool,
    command: str,
    exit_code: int,
    output: str,
    hinted: bool,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", powershell)
    assert (annotate_failure(command, exit_code, output) is not None) is hinted


@pytest.mark.parametrize(
    ("command", "hinted"),
    [
        ('$b = "C:/Program Files/Blender/blender.exe"\n& $b --python scene.py', True),
        ('& "C:/Program Files/Blender/blender.exe" --python scene.py', True),
        ('$b = "C:/Blender/blender.exe"; $b = "reader.exe"; & $b --python scene.py', False),
        ('$b = "C:/Blender/blender.exe"; Write-Output "$b --python scene.py"', False),
        ("blender --help | another --python scene.py", False),
    ],
)
def test_blender_hint_resolves_only_a_called_literal_program(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    hinted: bool,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    output = "Traceback (most recent call last):\nTypeError: invalid mesh\n"
    assert (annotate_failure(command, 0, output) is not None) is hinted


@pytest.mark.parametrize(
    ("command", "exit_code", "failed", "names"),
    [
        (
            "python check.py | Select-Object -Last 6 && python report.py",
            1,
            PYTHON_FAILED,
            ("python", "`python report.py`", ";"),
        ),
        (
            "python check.py 2>&1 | findstr FAIL && git add . && git commit -m x",
            1,
            PYTHON_FAILED,
            ("`git add .` and what follows it",),
        ),
        # -First stops the pipeline early and lets it succeed.
        ("python check.py | Select-Object -First 6 && python report.py", 1, PYTHON_FAILED, None),
        # || runs its right side after the failure.
        ("python check.py | Select-Object -Last 6 || Write-Output failed", 1, PYTHON_FAILED, None),
        # Another run of the program may be the part after && that failed.
        ("python check.py | Select-Object -Last 6 && python report.py", 1, PYTHON_FAILED * 2, None),
        # The exit code is another program's; a pipe in a string is text.
        ("python check.py | Select-Object -Last 6 && git push", 128, PYTHON_FAILED, None),
        ("Write-Output 'a | b' && python report.py", 1, PYTHON_FAILED, None),
    ],
)
def test_a_failed_program_in_a_pipeline_names_what_and_and_skipped(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    exit_code: int,
    failed: tuple[str, ...],
    names: tuple[str, ...] | None,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, exit_code, "checked 4 files", failed_programs=failed)

    if names is None:
        assert hint is None
    else:
        assert hint is not None and "&&" in hint
        for name in names:
            assert name in hint
    # In bash, && follows the pipeline's last command.
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, exit_code, "checked", failed_programs=failed) is None


@pytest.mark.parametrize(
    ("command", "exit_code", "output", "failed", "expected"),
    [
        (
            "rg -n baseURL missing_dir 2>$null | Select-Object -First 20",
            2,
            "",
            ("rg.exe exited with code 2",),
            "`rg` exited with code 2, but `2>$null` discarded",
        ),
        (
            "git show --stat abc; git log -1 --format=%B def *> $null; 'done'",
            0,
            "commit abc\ndone",
            ("git.exe exited with code 128",),
            "with code 128 (the command still exited with code 0), but `*>$null` discarded",
        ),
        # Inside a block, after an assignment.
        (
            "foreach ($p in $ps) { $first = git -C $p log --format=%cs 2>$null }",
            1,
            "",
            ("git.exe exited with code 128", "git.exe exited with code 1"),
            "`git` exited with codes 128 and 1",
        ),
        # The output already says why, or the discarded errors are another program's.
        ("git log -1 abc 2>$null; git show def", 128, "fatal: bad object def", _GIT_128, None),
        ("git status 2>$null; rg todo", 2, "", ("rg.exe exited with code 2",), None),
        ("Write-Output 'git log 2>$null'; git push", 1, "", ("git.exe exited with code 1",), None),
    ],
)
def test_a_failed_program_whose_errors_went_to_null_is_named(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    exit_code: int,
    output: str,
    failed: tuple[str, ...],
    expected: str | None,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, exit_code, output, failed_programs=failed)

    if expected is None:
        assert hint is None
    else:
        assert hint is not None and expected in hint
    # Failed programs are known on Windows only.
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, exit_code, output, failed_programs=failed) is None


@pytest.mark.parametrize(
    ("command", "failed", "kept"),
    [
        # The stage got its lines; git's next write found the pipe closed.
        ("git log --reverse --format=%cs | Select-Object -First 1", _GIT_141, ()),
        ('"first: " + (git log --reverse | select -f 2)', _GIT_141, ()),
        ("foreach ($r in $rs) { $f = git log 2>$null | Select-Object -First 1 }", _GIT_141, ()),
        ("git log | Select-Object -First 1; git fetch", _GIT_141, ()),
        # Another code, another program, -Wait, or no such stage is a failure.
        ("git log | Select-Object -First 1", _GIT_128, _GIT_128),
        ("rg x | Select-Object -First 1; git fetch", _GIT_141, _GIT_141),
        ("git log | Select-Object -First 1 -Wait", _GIT_141, _GIT_141),
        ("git log | Select-Object -Last 1", _GIT_141, _GIT_141),
    ],
)
def test_programs_a_select_first_stage_stopped_reading_did_not_fail(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    failed: tuple[str, ...],
    kept: tuple[str, ...],
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    assert shell_hints.without_closed_pipes(command, failed) == kept
