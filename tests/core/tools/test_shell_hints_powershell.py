"""PowerShell syntax, quoting, expansion, and common bash idioms."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.tools import _shell_hint_common as shell_hint_common
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.shell_hint_test_support import (
    NOT_RECOGNIZED,
    NOT_RECOGNIZED_DE,
    PYTHON_FAILED,
    annotate_failure,
)

_BASH_SYNTAX = (
    "This is bash syntax: in PowerShell write `if (cond) { ... }`, "
    "`foreach ($f in Get-ChildItem *.md) { ... }`, and `Test-Path` for file tests."
)


def test_projected_directory_listings_can_share_one_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    listing = "Get-ChildItem -Force | Select-Object Mode,Name"
    nested = "Get-ChildItem -Force src -ErrorAction SilentlyContinue | Select-Object Mode,Name"
    command = f"{listing}; {nested}"
    output = "\nMode  Name\n----  ----\nd---- src\n-a--- main.py\n"
    assert "Select-Object -ExpandProperty FullName" in (annotate_failure(command, 0, output) or "")
    assert annotate_failure(listing, 0, output) is None
    assert annotate_failure(f"{listing}; '---'; {nested}", 0, output) is None
    assert annotate_failure(command, 0, output + output) is None
    assert annotate_failure(command.replace("Name", "FullName"), 0, output) is None
    assert annotate_failure(command, 0, "") is None
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, 0, output) is None


@pytest.mark.parametrize(
    ("command", "output", "hinted"),
    [
        (
            "Get-ChildItem a | Select-Object Name; Get-Content b | Select-String 'x|y'",
            "\nName\n----\none\ntwo\n    \n    \n    \n",
            True,
        ),
        # A selection without properties prints its input, not a table of its own;
        # -ExpandProperty and Out-String leave no table open.
        (
            "Get-ChildItem a | Select-Object -First 2; Get-Content b | Select-String x",
            "\nMode Name\n---- ----\n-a-- one\n\n\nb:1:x\n",
            False,
        ),
        (
            "Get-ChildItem a | Select-Object Name | Out-String; Get-Content b | Select-String x",
            "\nName\n----\none\n\n\n\nx\n",
            False,
        ),
        # The matches came first, or nothing followed the table.
        (
            "Get-Content b | Select-String x; Get-ChildItem a | Select-Object Name",
            "\nx\n\nName\n----\none\n\n\n",
            False,
        ),
        (
            "Get-ChildItem a | Select-Object Name; Get-Content b | Select-String x",
            "\nName\n----\none\ntwo\n\n",
            False,
        ),
    ],
)
def test_matches_printed_as_blank_rows_of_an_earlier_table_are_named(
    monkeypatch: pytest.MonkeyPatch, command: str, output: str, hinted: bool
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    hint = annotate_failure(command, 0, output)
    assert (hint is not None and "blank rows" in hint) is hinted


@pytest.mark.parametrize(
    ("command", "hinted"),
    [
        ("$t='a'\nfunction R($a,$b){ $a }\nR 'x' 'y'", True),
        ("function Sort-Name($a){ $a | sort }; Sort-Name x", False),
        # The body uses the alias itself, or the function is never called.
        ("function sort($a){ $a | sort }; Get-Date", False),
        ("Remove-Item alias:r; function R($a){ $a }; R x", False),
        ("Write-Output 'function R($a){}; R x'", False),
    ],
)
def test_a_function_hidden_by_a_built_in_alias_is_named(
    monkeypatch: pytest.MonkeyPatch, command: str, hinted: bool
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    hint = annotate_failure(command, 0, "")
    assert (hint is not None and "Invoke-History" in hint) is hinted


@pytest.mark.parametrize(
    ("command", "hinted"),
    [("(gc a -Raw).Trim() | sc a", True), ("sc query nosuch", False)],
)
def test_output_piped_into_sc_names_set_content(
    monkeypatch: pytest.MonkeyPatch, command: str, hinted: bool
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    hint = annotate_failure(command, 0, "", failed_programs=("sc.exe exited with code 1639",))
    assert (hint is not None and "Set-Content" in hint) is hinted


_UNASSIGNED = (
    "ParserError: \nLine |\n   1 |  {command}\n     | The variable '${name}' cannot be "
    "retrieved because it has not been set."
)


@pytest.mark.parametrize(
    ("command", "output", "expected"),
    [
        # Before the run: a variable the command never assigned.
        (
            'BUILD=out; Remove-Item -Recurse "$BUILD/*"',
            _UNASSIGNED.format(command='BUILD=out; Remove-Item "$BUILD/*"', name="BUILD"),
            "Nothing ran. `BUILD=value` assigns nothing in PowerShell: write `$BUILD = 'value'`.",
        ),
        (
            'Get-ChildItem "$VBOT_HINT_ENV/logs"',
            _UNASSIGNED.format(command='Get-ChildItem "$VBOT_HINT_ENV/logs"', name="VBOT_HINT_ENV"),
            "Nothing ran. $VBOT_HINT_ENV is not a PowerShell variable: the environment "
            "variable is `$env:VBOT_HINT_ENV`.",
        ),
        (
            "Remove-Item $target",
            _UNASSIGNED.format(command="Remove-Item $target", name="target"),
            "Nothing ran. The command reads $target but never assigns it, and variables of "
            "earlier commands are gone. Assign it in this command. To test whether a variable "
            "exists, use `Test-Path Variable:target`.",
        ),
        # While it ran: a folder Remove-Item and Move-Item leave in place.
        (
            "Remove-Item -Recurse -Force C:\\repo\\*",
            "Remove-Item: Cannot remove everything in 'C:\\repo' at once: vBot protects "
            "this folder.",
            "The command ended at this statement. Remove-Item and Move-Item do not take a "
            "drive root, the user's profile folders, vBot's data directory or the root of a "
            "Project or Workspace, neither whole nor all of its content at once. Name the "
            "files and subfolders to remove. If the folder itself has to go, tell the user.",
        ),
        # A directory change that failed ended the command, unless it handled the error.
        (
            "cd build; Remove-Item -Recurse *",
            "Set-Location: Cannot find path 'C:\\repo\\build' because it does not exist.",
            "The command ended at this failed Set-Location: nothing after it ran.",
        ),
        (
            "cd build -ErrorAction Continue; python missing.py",
            "Set-Location: Cannot find path 'C:\\repo\\build' because it does not exist.",
            None,
        ),
    ],
)
def test_what_the_powershell_guards_refused_names_the_next_step(
    monkeypatch: pytest.MonkeyPatch, command: str, output: str, expected: str | None
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    monkeypatch.setenv("VBOT_HINT_ENV", "set")

    assert annotate_failure(command, 1, output) == expected


@pytest.mark.parametrize(
    ("command", "literal"),
    [
        (r'rg -n "import \$VBOT_HINT_ENV/src" src', True),
        (r'cd src; rg.exe -il "one|\\\$VBOT_HINT_ENV|two" .', True),
        (r'rg "$VBOT_HINT_ENV" src', False),
        (r'rg needle "src\$VBOT_HINT_ENV"', False),
        (r'rg --file "src\$VBOT_HINT_ENV" .', False),
        (r"""rg '\$VBOT_HINT_ENV' src; Get-Content "src\$VBOT_HINT_ENV" """, False),
    ],
)
def test_rg_regex_escape_preserves_a_literal_dollar_instead_of_reading_the_environment(
    monkeypatch: pytest.MonkeyPatch, command: str, literal: bool
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    monkeypatch.setenv("VBOT_HINT_ENV", "set")
    output = _UNASSIGNED.format(command=command, name="VBOT_HINT_ENV")
    hint = annotate_failure(command, 1, output)
    assert hint is not None
    assert (r"'\$VBOT_HINT_ENV'" in hint) is literal
    assert ("$env:VBOT_HINT_ENV" in hint) is not literal


@pytest.mark.parametrize(
    ("command", "output", "expected"),
    [
        # PowerShell and programs read /dev/null as a path on the current drive.
        (
            "git log 2>/dev/null",
            "Out-File: Could not find a part of the path 'C:\\dev\\null'.",
            "Windows has no /dev/null",
        ),
        (
            "git diff --no-index \\dev\\null new.txt",
            "error: Could not access '\\dev\\null'",
            "Windows has no /dev/null",
        ),
        (
            "python export.py --out /dev/null",
            "FileNotFoundError: [Errno 2] No such file or directory: '/dev/null'",
            "Windows has no /dev/null",
        ),
        # Output that names it, from a command that does not.
        ("python export.py", "error: cannot write /dev/null", None),
        # A diff header names /dev/null for an added file; diff exits 1 for a difference.
        (
            "git diff --no-index /dev/null new.txt",
            "diff --git a/new.txt b/new.txt\nnew file mode 100644\nindex 0000000..3e75765\n"
            "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+new",
            None,
        ),
        (
            "diff -u /dev/null f",
            "--- /dev/null\t1970-01-01 00:00:00.000000000 +0000\n"
            "+++ f\t2026-10-13 09:00:00.000000000 +0200\n@@ -0,0 +1 @@\n+new",
            None,
        ),
        (
            "ls -la src",
            "Get-ChildItem: A parameter cannot be found that matches parameter name 'la'.",
            "`ls -la` uses bash flags, but in PowerShell `ls` is Get-ChildItem: use "
            "`Get-ChildItem -Force` to include hidden files and `-Recurse` for subdirectories.",
        ),
        # A failure past the command's first line: the terminal drops the
        # space after the cmdlet in PowerShell's multi-line error header.
        (
            "echo start\nrm -rf build",
            "start\nRemove-Item:\nLine |\n   2 |  rm -rf build\n     |     ~~~\n"
            "     | A parameter cannot be found that matches parameter name 'rf'.",
            "`rm -rf` uses bash flags, but in PowerShell `rm` is Remove-Item",
        ),
        (
            "ls -la src",
            "Get-ChildItem: Es wurde kein Parameter gefunden, der dem Parameternamen "
            "\u201ela\u201c entspricht.",
            "`ls -la` uses bash flags",
        ),
        # The flag that failed binding is not the one written after ls.
        (
            "ls -la src",
            "Get-ChildItem: A parameter cannot be found that matches parameter name 'x'.",
            None,
        ),
        (
            "ls -la src",
            "Get-ChildItem: Cannot find path 'C:\\nope' because it does not exist.",
            None,
        ),
        # A program reports the wildcard it got unexpanded.
        (
            "python -m py_compile minidb/*.py minidb/storage/*.py",
            "[Errno 22] Invalid argument: 'minidb/*.py'",
            "PowerShell passes `minidb/*.py` to programs as written",
        ),
        # A cmdlet expands it and reports the resolved path; git and a quoted
        # pattern match it themselves.
        (
            "Get-Content logs/*.log -Tail 5",
            "Get-Content: Cannot find path 'C:\\work\\logs\\*.log' because it does not exist.",
            None,
        ),
        ("Get-Content src/*.py; rg x a", "src/*.py: No files matched", None),
        ("git add src/*.py", "fatal: pathspec 'src/*.py' did not match any files", None),
        # Without a path mark, only the program's own error line shows a wildcard,
        # also between long results.
        (
            "rg -n todo docs test*",
            f"{'docs/a.md:1:todo' * 400}\nrg: test*: Invalid name (os error 123)\n"
            f"{'docs/b.md:1:todo' * 400}",
            "PowerShell passes `test*` to programs as written",
        ),
        ("python calc.py 2 * test*", "usage: calc.py 2 * test*", None),
        # bash's brace expansion; a script block with a list is no path.
        (
            "rg -n x src/{a,b}.py",
            "ParserError:\nLine |\n   1 |  rg -n x src/{a,b}.py\n     |  ~\n"
            "     | Missing argument in parameter list.",
            "PowerShell has no brace expansion like bash. Write out each path of `src/{a,b}.py`",
        ),
        (
            "Get-Item a,; Invoke-Command {a,b}",
            "ParserError:\nLine |\n   1 |  Get-Item a,\n     |  ~\n"
            "     | Missing argument in parameter list.",
            None,
        ),
        ("rg -g '*.py' todo", "rg: *.py: No such file or directory (os error 2)", None),
        # A regular expression in a string is the program's own pattern.
        (
            'python find.py "Melting point.*" data.txt',
            'No line matched "Melting point.*" in data.txt',
            None,
        ),
        # \" ended the string early and a { } block of the code became an argument.
        (
            'python -c "\nfor (sql,) in cases:\n    print(f\'{run(f\\"SELECT {sql}\\")}\')\n"',
            "python.exe: ScriptBlock should only be specified as a value of the Command parameter.",
            'In PowerShell, \\" does not escape a quote.',
        ),
        (
            "node -e { console.log(1) }",
            "node.exe: ScriptBlock should only be specified as a value of the Command parameter.",
            None,
        ),
        # Python code sent as the command, whatever PowerShell reports about it.
        (
            "import sqlite3\ncon = sqlite3.connect(':memory:')\nprint([(1, 'x')])",
            "ParserError:\nLine |\n   3 |  print([(1, 'x')])\n     |         ~\n"
            "     | Missing type name after '['.",
            "The command is Python code, which PowerShell cannot run.",
        ),
        (
            "# probe\n\nfrom pathlib import Path\nprint(Path.cwd())",
            "ParserError:\nLine |\n   3 |  from pathlib import Path\n     |  ~~~~\n"
            "     | The 'from' keyword is not supported in this version of the language.",
            "The command is Python code, which PowerShell cannot run.",
        ),
        (
            "def f(x):\n    return x\nprint(f(1))",
            NOT_RECOGNIZED.format(name="x"),
            "The command is Python code, which PowerShell cannot run.",
        ),
        # PowerShell's own class, also with a base class, and Import-Module.
        ("class Child : Base {\n}", "ParserError: Unable to find type [Base].", None),
        # Text PowerShell ran as a command is no program to install.
        ('& "my tool" --check', NOT_RECOGNIZED.format(name="my tool"), None),
        ("& $(Get-Tool)x", NOT_RECOGNIZED.format(name="$(Get-Tool)x"), None),
        (
            "Import-Module Pester",
            "Import-Module: The specified module 'Pester' was not loaded.",
            None,
        ),
    ],
)
def test_bash_habits_in_powershell_name_the_powershell_form(
    monkeypatch: pytest.MonkeyPatch, command: str, output: str, expected: str | None
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, 1, output)

    if expected is None:
        assert hint is None
    else:
        assert hint is not None and hint.startswith(expected)
    if "*" in command:
        # Bash expands wildcards before a program starts.
        monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
        assert annotate_failure(command, 1, output) is None


@pytest.mark.parametrize(
    ("word", "target"),
    [(r"docs\*.md", ("docs", "*.md")), ("*.rs", (".", "*.rs")), ("src/*/*.js", None)],
)
def test_rg_hint_limits_filename_filters_to_a_literal_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, word: str, target: tuple[str, str] | None
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    hint = annotate_failure(
        f"rg needle {word}",
        2,
        f"rg: {word}: invalid path (os error 123)",
        permissions=restricted(tmp_path),
    )
    assert hint is not None and "Get-ChildItem" in hint and ".FullName" not in hint
    if target is None:
        assert "-g " not in hint
    else:
        folder, pattern = target
        assert f"--max-depth 1 -g '{pattern}'" in hint and f"'{folder}'" in hint


@pytest.mark.parametrize(
    ("command", "name", "expected", "template"),
    [
        ("which node", "which", "(Get-Command name).Source", NOT_RECOGNIZED),
        ("Read-Content a.txt", "Read-Content", "Get-Content -LiteralPath", NOT_RECOGNIZED),
        ("export A=1", "export", "$env:NAME = 'value'", NOT_RECOGNIZED),
        ("make || true", "true", "drop `|| true`", NOT_RECOGNIZED),
        ("python3 app.py", "python3", "`python` (or `py`)", NOT_RECOGNIZED),
        ("DEBUG=1 npm test", "DEBUG=1", "`$env:DEBUG = '1'` on its own line", NOT_RECOGNIZED),
        ("done", "done", _BASH_SYNTAX, NOT_RECOGNIZED),
        # Bash commands are not missing installs.
        (
            "test -f x && echo yes",
            "test",
            "`test` and `[ ]` are bash: in PowerShell use `Test-Path path` (add `-PathType Leaf` "
            "or `-PathType Container` for -f or -d) inside `if (...) { ... }`.",
            NOT_RECOGNIZED,
        ),
        (
            "env | grep PATH",
            "env",
            "`env` is bash: list environment variables with `Get-ChildItem env:` and read one "
            "with `$env:NAME`.",
            NOT_RECOGNIZED,
        ),
        (
            "chmod +x run.sh",
            "chmod",
            "`chmod` has no PowerShell equivalent and Windows needs none: run the script "
            "directly, such as `./run.ps1` or `python script.py`.",
            NOT_RECOGNIZED,
        ),
        ("cargo build", "cargo", "Check with `Get-Command cargo`", NOT_RECOGNIZED_DE),
        # A path names a missing file, not a program to install.
        (
            "& 'C:\\Tools\\Python312\\python.exe' -V",
            "C:\\Tools\\Python312\\python.exe",
            "No file exists at `C:\\Tools\\Python312\\python.exe`",
            NOT_RECOGNIZED,
        ),
        (
            ".\\backend\\.venv\\Scripts\\python.exe -m pytest",
            ".\\backend\\.venv\\Scripts\\python.exe",
            "No file `.\\backend\\.venv\\Scripts\\python.exe` exists relative to the current "
            "location",
            NOT_RECOGNIZED,
        ),
        # head and tail point to the untrimmed output, not to a trim stage.
        ("git log | head -n 5", "head", "Run the command without it", NOT_RECOGNIZED),
        ("tail -n 20 app.log", "tail", "`Get-Content path -Tail 20`", NOT_RECOGNIZED),
        # A missing later stage skipped the stages before it.
        (
            "node -e 1 && node t.js 2>&1 | Sort-Object | tail -5; npm test | tail -1",
            "tail",
            "so `node t.js 2>&1 | Sort-Object` and `npm test` did not run.",
            NOT_RECOGNIZED,
        ),
        ("wc -l notes.txt", "wc", "`(Get-Content path).Count`", NOT_RECOGNIZED),
        # A description sent as the command; a missing program keeps its own hint.
        (
            "Check shell files compile and behave",
            "Check",
            "command holds a description, not a command",
            NOT_RECOGNIZED,
        ),
        (
            "Quell- und Testdateien auflisten",
            "Quell-",
            "command holds a description, not a command",
            NOT_RECOGNIZED,
        ),
        ("Cargo build --release", "Cargo", "Check with `Get-Command Cargo`", NOT_RECOGNIZED),
        ("check shell files compile", "check", "Check with `Get-Command check`", NOT_RECOGNIZED),
    ],
)
def test_missing_powershell_command_names_the_equivalent(
    command: str, name: str, expected: str, template: str
) -> None:
    hint = annotate_failure(command, 1, template.format(name=name))

    assert hint is not None
    assert expected in hint
    assert "Select-Object" not in hint


@pytest.mark.parametrize(
    ("command", "output", "expected"),
    [
        (
            "python - <<'EOF'\nprint(1)\nEOF",
            "Missing file specification after redirection operator.",
            "PowerShell has no heredoc (<<).",
        ),
        (
            'python -c \\"print(1)\\"',
            "Missing file specification after redirection operator.",
            'In PowerShell, \\" does not escape a quote.',
        ),
        ("Write-Output (", "Missing file specification after redirection operator.", None),
        (
            'python -m minidb "$work\\data.db" < "$work\\s1.sql"',
            "The '<' operator is reserved for future use.",
            "PowerShell has no < input redirection.",
        ),
        # Bash control flow and tests, wherever a statement starts.
        (
            "for f in *.md; do echo $f; done",
            "Missing opening '(' after keyword 'for'.",
            _BASH_SYNTAX,
        ),
        ("[ -f README.md ] && echo yes", "Missing type name after '['.", _BASH_SYNTAX),
        ("if [ -f x ]; then echo y; fi", "Missing '(' after 'if' in if statement.", _BASH_SYNTAX),
        # PowerShell's own do loop and type literals are not bash.
        ("do { $i++ } while ($i -lt 3", "Missing closing ')' after expression.", None),
        ("[int]$n = (", "You must provide a value expression.", None),
        pytest.param(
            "\n" * 40_000 + "[ -f x ] && echo yes",
            "Missing type name after '['.",
            _BASH_SYNTAX,
            id="blank_lines_are_scanned_once",
        ),
        # PowerShell ends the string at \", so Python reads a cut-off line.
        (
            'python -c "import json; print(json.dumps({\\"a\\": 1}))"',
            "SyntaxError: '{' was never closed",
            'In PowerShell, \\" does not escape a quote.',
        ),
        (
            'python -c @"\nimport json\nprint(json.dumps({\\"a\\": 1}))\n"@',
            "SyntaxError: unexpected character after line continuation character",
            'Inside a @"..."@ here-string, \\" stays a backslash and a quote.',
        ),
        (
            "python -c @'\nprint(''hello'')\n'@",
            "SyntaxError: invalid syntax. Is this intended to be part of the string?",
            "Inside a @'...'@ here-string, '' stays two quotes.",
        ),
        pytest.param(
            '@"\n' * 40_000 + "python -c @'\nprint(''hello'')\n'@",
            "SyntaxError: invalid syntax. Is this intended to be part of the string?",
            "Inside a @'...'@ here-string, '' stays two quotes.",
            id="unclosed_here_strings_are_scanned_once",
        ),
        # Quotes a here-string keeps literal and empty strings explain nothing.
        ("@'\nprint(''.join(parts))\nprint(\"a\\\"b\"\n'@ | python -", "SyntaxError: x", None),
        # Bash's quote inside single quotes, in PowerShell's own code and in a here-string.
        (
            "Get-Content x | Where-Object { $_ -match 'it'\\''s' }",
            "Unexpected token '\\''' in expression or statement.",
            "PowerShell has no '\\'' or '\"'\"' escape.",
        ),
        (
            "python -c @'\nprint('\"'\"'hi'\"'\"')\n'@",
            "SyntaxError: invalid syntax",
            "Inside a @'...'@ here-string, '\\'' and '\"'\"' stay as written.",
        ),
        ("python -c @'\nprint(\"it's\")\n'@", "SyntaxError: invalid syntax", None),
        # A here-string written on one line, or with its '@ indented.
        (
            "python -c @'import re; print(re.sub('a', 'b', 'abc'))'@",
            "No characters are allowed after a here-string header but before the end of the line.",
            "A here-string's @' must end its line",
        ),
        (
            "@'\nprint(1)\n  '@ | python -",
            "White space is not allowed before the string terminator.",
            "A here-string's @' must end its line",
        ),
    ],
)
def test_bash_syntax_and_quoting_that_break_powershell_are_named(
    monkeypatch: pytest.MonkeyPatch, command: str, output: str, expected: str | None
) -> None:
    if output.startswith("SyntaxError"):
        output = f'  File "<string>", line 1\n    code\n    ^\n{output}'
    else:
        output = f"ParserError:\nLine |\n   1 |  x\n     |  ~\n     | {output}"
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, 1, output)

    if expected is None:
        assert hint is None
    else:
        assert hint is not None and hint.startswith(expected)
    if output.lstrip().startswith("File"):
        # In bash, \" is an escape, so a SyntaxError there is the code's own.
        monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
        assert annotate_failure(command, 1, output) is None


_ESCAPED_QUOTE = 'In PowerShell, \\" does not escape a quote'


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("import json", NOT_RECOGNIZED.format(name="import")),
        ("python - <<'PY'\n1\nPY", "ParserError: Missing file specification."),
        ('git grep "key=\\"value\\""', "fatal: unable to resolve revision: value\\"),
    ],
)
def test_powershell_hints_offer_inline_python_only_with_full_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, output: str
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)
    failed = ("git.exe exited with code 128",) if command.startswith("git ") else ()
    full = annotate_failure(command, 1, output, failed_programs=failed)
    limited = annotate_failure(
        command, 1, output, failed_programs=failed, permissions=restricted(tmp_path)
    )
    assert full and "| python -" in full
    assert limited and "| python -" not in limited


@pytest.mark.parametrize(
    ("command", "exit_code", "output", "failed", "named"),
    [
        # A statement written as \"...\" ran as a command named after its text.
        (
            'if ($ok) { \\"ok: $($x -gt 0)\\" }',
            1,
            NOT_RECOGNIZED.format(name="\\ok: $($x -gt 0)\\"),
            (),
            "`\\ok: $($x -gt 0)\\`",
        ),
        # A quoted title's (English) ran as a command; it is not a missing install.
        (
            'python -c "add = {\\"publisher\\": \\"Wikipedia (English)\\"}"',
            1,
            NOT_RECOGNIZED.format(name="English"),
            PYTHON_FAILED,
            "`English`",
        ),
        # A later statement exited with 0 after the early end broke the code.
        (
            'python -c "print(f\\"{x}\\")"; python check.py',
            0,
            "python.exe: ScriptBlock should only be specified as a value of the Command "
            "parameter.\nchecked",
            (),
            "",
        ),
        (
            'python -c "t.replace(\\"a\\", \\"b\\")"; python check.py',
            0,
            '  File "<string>", line 1\n    t.replace(\\\n'
            "SyntaxError: unterminated string literal (detected at line 1)\nchecked",
            PYTHON_FAILED,
            "",
        ),
        # The rest of a pattern became an argument Select-String has no parameter for.
        (
            'Select-String -Path *.py -Pattern "a|\\"b\\"|c"',
            1,
            "Select-String: A positional parameter cannot be found that accepts argument 'b\\|c'.",
            (),
            "`b\\|c`",
        ),
        (
            'Select-String -Path *.py -Pattern "a|\\"b\\":"; echo done',
            0,
            "Select-String: Es wurde kein Positionsparameter gefunden, der das Argument "
            "„b\\:“ akzeptiert.\ndone",
            (),
            "`b\\:`",
        ),
        # The cut-off pattern itself fails as a regex, rather than an extra argument.
        (
            'Select-String -Pattern "a|\\"b\\""',
            1,
            "Select-String: Invalid pattern 'a|\\' at offset 3. Illegal \\ at end of pattern.",
            (),
            "",
        ),
        (
            'Select-String -Pattern "a|\\"b\\""; echo done',
            0,
            "Select-String: Die Zeichenfolge ist kein gültiger regulärer Ausdruck: "
            "Invalid pattern 'a|\\' at offset 3. Illegal \\ at end of pattern.\ndone",
            (),
            "",
        ),
        # A failed program reported a piece of the split argument: the word after
        # the quote, or the cut text before it.
        (
            'git grep -n "name = \\"value\\"" -- src',
            128,
            "fatal: unable to resolve revision: value\\",
            ("git.exe exited with code 128",),
            "`value\\`",
        ),
        (
            'rg -n "x|\\"y\\"" src; Write-Output done',
            0,
            "rg: regex parse error:\n    (?:x|\\)\n    ^\nerror: unclosed group\ndone",
            ("rg.exe exited with code 2",),
            '`"x|\\"`',
        ),
        # rg's error follows what earlier statements printed.
        (
            'rg -n todo docs; rg -n "\\"services\\"|x=" src',
            2,
            "docs/a.md:1:todo\nrg: regex parse error:\n    (?:\\)\n    ^\nerror: unclosed group",
            (),
            "rg received only a backslash",
        ),
        # A literal regex error, one from another stage, a valid escaped backslash,
        # or an expandable argument is not evidence that this quote cut the pattern.
        (
            r"""rg 'bad(' 'file'; rg -n '"field"' .""",
            2,
            "rg: regex parse error:\n    (?:bad()\n    ^\nerror: unclosed group",
            (),
            None,
        ),
        (
            r'''rg '\' "\"folder\""''',
            2,
            "rg: regex parse error:\n    (?:\\)\n    ^\nerror: unclosed group",
            (),
            None,
        ),
        (
            "Select-String -Pattern 'a|\\'",
            1,
            "Select-String: Invalid pattern 'a|\\' at offset 3. Illegal \\ at end of pattern.",
            (),
            None,
        ),
        (
            'Select-String -Pattern "a|\\"b\\""; Select-String -Pattern "other\\"',
            1,
            "Select-String: Invalid pattern 'other\\' at offset 6. Illegal \\ at end of pattern.",
            (),
            None,
        ),
        (
            'Write-Output "a|\\"b\\""; Select-String -Pattern "a|\\"',
            1,
            "Select-String: Invalid pattern 'a|\\' at offset 3. Illegal \\ at end of pattern.",
            (),
            None,
        ),
        (
            'Select-String -Pattern "a|\\\\"b\\""',
            1,
            "Select-String: Invalid pattern 'a|\\' at offset 3. Illegal \\ at end of pattern.",
            (),
            None,
        ),
        (
            'Select-String -Pattern "$prefix|\\"b\\""',
            1,
            "Select-String: Invalid pattern '$prefix|\\' at offset 9. "
            "Illegal \\ at end of pattern.",
            (),
            None,
        ),
        # A SyntaxError printed as data, a \" that ends a path's string, and a
        # missing command from outside the string are not the early end's.
        (
            'python -c "t.replace(\\"a\\", \\"b\\")"; python report.py',
            0,
            "SyntaxError: counted 3 times",
            (),
            None,
        ),
        (
            'python check.py "C:\\data\\" --fast; python lint.py',
            0,
            "SyntaxError: invalid syntax",
            PYTHON_FAILED,
            None,
        ),
        (
            'cargo build; python -c "print(\\"x\\")"',
            1,
            NOT_RECOGNIZED.format(name="cargo"),
            (),
            None,
        ),
        (
            'Get-ChildItem a b c; python -c "print(\\"x\\")"',
            1,
            "Get-ChildItem: A positional parameter cannot be found that accepts argument 'c'.",
            (),
            None,
        ),
        # A failure that names no piece, a piece echoed by a cmdlet while another
        # program failed, and \" inside single quotes, which reaches git whole.
        (
            'git grep -n "name = \\"value\\"" -- src',
            128,
            "fatal: not a git repository (or any of the parent directories): .git",
            ("git.exe exited with code 128",),
            None,
        ),
        (
            'Write-Output "Running \\"tests\\" now"; python check.py',
            1,
            "Running \\\ntests\\ now\nFAILED (failures=1)",
            PYTHON_FAILED,
            None,
        ),
        (
            "git grep -n 'name = \\\"value\\\"' -- src",
            128,
            "fatal: unable to resolve revision: value\\",
            ("git.exe exited with code 128",),
            None,
        ),
    ],
)
def test_an_escaped_quote_that_ended_a_powershell_string_is_named(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    exit_code: int,
    output: str,
    failed: tuple[str, ...],
    named: str | None,
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, exit_code, output, failed_programs=failed)

    if named is None:
        assert hint is None or not hint.startswith(_ESCAPED_QUOTE)
    else:
        assert hint is not None and hint.startswith(_ESCAPED_QUOTE) and named in hint
    # In bash, \" is an escape.
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    hint = annotate_failure(command, exit_code, output, failed_programs=failed)
    assert hint is None or not hint.startswith(_ESCAPED_QUOTE)


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ("python -c \"print('$field')\"", ("$field",)),
        ("py -3.14 -I -c \"print('${field} $other $field')\"", ("${field}", "$other")),
        ('& "C:/tools/python.exe" -c "\nprint(\'$field\')\n"', ("$field",)),
        ("python -c \"print('``$field')\"", ("$field",)),
        ("python -c \"print('`$literal $expanded')\"", ("$expanded",)),
        ("python -c \"print('$one $two $three $four $five')\"", ("$one", "$two", "$three")),
        ("$p = 'check.py'; python -c \"print(open(r'$p').read())\"", ()),
        ("$P = 'check.py'; python -c \"print('${p}', '$key')\"", ("$key",)),
        ("""python -c "print('$field')"; $field = 1""", ("$field",)),
        ("function unused { $field = 1 }; python -c \"print('$field')\"", ("$field",)),
        pytest.param(
            "python -c \"print('$" + "x" * 40_000 + "')\"",
            ("$" + "x" * 36 + "...",),
            id="long-variable-name-is-bounded",
        ),
        ("python -c \"print('`$field')\"", ()),
        ("python -c 'print(\"$field\")'", ()),
        ("python -c \"print('$env:VALUE ${env:OTHER} $script:value')\"", ()),
        ('python -c "$code"', ()),
        ('python -c "  ${code}  "', ()),
        ("python -c @'\nprint(\"$field\")\n'@", ()),
        ("python -c @\"\nprint('$field')\n\"@", ()),
        ("python --% -c \"print('$field')\"", ()),
        ("node -c \"print('$field')\"", ()),
        ("python -m check \"print('$field')\"", ()),
        ("# python -c \"print('$field')\"", ()),
        ("<# outer <# inner #> python -c \"print('$field')\" #>", ()),
        ("python -c \"print('$($field)')\"", ()),
        ("python -c \"print('$field')\"suffix", ()),
        ("python -c \"print('$field')", ()),
    ],
)
def test_python_source_expansion_names_only_unescaped_literal_variables(
    monkeypatch: pytest.MonkeyPatch, command: str, names: tuple[str, ...]
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, 0, "")

    if names:
        assert hint is not None
        for name in names:
            assert f"`{name}`" in hint
        assert "single-quoted here-string" in hint
        assert "$literal" not in hint and "$four" not in hint and "$five" not in hint
    else:
        assert hint is None
    # Failure-specific hints win, and running commands have no outcome yet.
    assert annotate_failure(command, 1, "") is None
    assert annotate_failure(command, None, "") is None
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, 0, "") is None


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    ("command", "names"),
    [
        ('pwsh -NoProfile -Command "$r = Get-Item .; $r.Name"', ("$r",)),
        ('powershell -c "Get-ChildItem | ForEach-Object { $_.Name }"', ("$_",)),
        ('& pwsh.exe -Command "try { $n += 1 } catch { $PSItem }"', ("$n", "$PSItem")),
        # This shell's own variables, escaped ones, single quotes and other programs.
        ('pwsh -Command "cargo test $filter"', ()),
        ('pwsh -Command "`$r = Get-Item .; `$r.Name"', ()),
        ("pwsh -Command '$r = Get-Item .; $r.Name'", ()),
        ('pwsh -Command "$_"', ()),
        ('pwsh -File run.ps1 "$r = 1"', ()),
        ('node -e "$r = 1"', ()),
    ],
)
def test_nested_powershell_code_names_the_variables_this_shell_expanded(
    monkeypatch: pytest.MonkeyPatch, command: str, names: tuple[str, ...], exit_code: int
) -> None:
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, exit_code, "")

    if names:
        assert hint is not None
        for name in names:
            assert f"`{name}`" in hint
    else:
        assert hint is None
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, exit_code, "") is None


@pytest.mark.parametrize(
    ("command", "piped"),
    [
        ("for ($z in 12,31) { python harvest.py $z }", False),
        ("for ($z in 12,31) { python harvest.py $z } 2>&1 | Select-Object -First 30", True),
    ],
)
def test_a_for_loop_over_values_names_foreach(
    monkeypatch: pytest.MonkeyPatch, command: str, piped: bool
) -> None:
    output = (
        "ParserError:\nLine |\n   1 |  for ($z in 12,31) { python harvest.py $z }\n"
        "     |          ~~\n     | Unexpected token 'in' in expression or statement."
    )
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, 1, output)

    assert hint is not None and "foreach ($z in 12,31) {" in hint
    # A foreach statement cannot be piped; $( ) around it can.
    assert ("$(foreach ($z in 12,31) { ... }) 2>&1 | Select-Object -First 30" in hint) is piped


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    ("command", "doubled"),
    [
        # Text copied from a web page: PowerShell ends the string at \u201a, so the
        # program gets two arguments, or the rest is a ParserError.
        (
            "python cite.py --quote 'K\u00f6ln (lateinisch \u201aColonia\u2018) liegt am Rhein'",
            "\u201a\u201a",
        ),
        ("$q = 'it\u2019s'; python cite.py --quote $q", "\u2019\u2019"),
        ('python cite.py --quote "er sagte \u201eja\u201c"', "\u201e\u201e"),
        # Doubled, of the other kind, in a here-string or in a comment: literal text.
        ("python cite.py --quote 'lateinisch \u201a\u201aColonia\u2018\u2018'", None),
        ('python cite.py --quote "it\u2019s \u201aja\u2018"', None),
        ("python cite.py --quote '\u201eja\u201c'", None),
        ("python cite.py --quote @'\nit\u2019s \u201aColonia\u2018\n'@", None),
        ("python cite.py  # it\u2019s", None),
    ],
)
def test_typographic_quotes_that_end_a_powershell_string_are_named(
    monkeypatch: pytest.MonkeyPatch, command: str, doubled: str | None, exit_code: int
) -> None:
    output = "ParserError: Unexpected token in expression or statement." if exit_code else ""
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", True)

    hint = annotate_failure(command, exit_code, output)

    if doubled is None:
        assert hint is None
    else:
        # The hint names the fix: the quote written twice.
        assert hint is not None and doubled in hint
    # Bash takes typographic quotes as text.
    monkeypatch.setattr(shell_hint_common, "_POWERSHELL", False)
    assert annotate_failure(command, 0, output) is None


@pytest.mark.parametrize(
    ("command", "exit_code", "output", "failed", "expected"),
    [
        (
            "rg -n 'pattern' Source/Overvolt/*.cpp 2>$null; Write-Output done",
            0,
            "done",
            ("rg.exe exited with code 2",),
            "PowerShell passes `Source/Overvolt/*.cpp` to programs as written",
        ),
        (
            "rg -n 'pattern' Source/Overvolt/Birch*.cpp --no-messages",
            2,
            "",
            (),
            "PowerShell passes `Source/Overvolt/Birch*.cpp` to programs as written",
        ),
        # First positional argument is the regex pattern, even after value options.
        ("rg foo/*.bar src 2>$null", 2, "", (), None),
        ("rg -C 3 foo/*.bar src 2>$null", 2, "", (), None),
        ("rg -g '*.cpp' foo/*.bar src 2>$null", 2, "", (), None),
        ("rg -g src/*.cpp 'pattern' src 2>$null", 2, "", (), None),
        (
            "rg -e 'pattern' -C 3 Source/Overvolt/*.cpp 2>$null",
            2,
            "",
            (),
            "PowerShell passes `Source/Overvolt/*.cpp` to programs as written",
        ),
        # Quoted -g filter or exit 1 (no match) is not an unexpanded positional path.
        ("rg -n 'pattern' -g '*.cpp' src 2>$null", 2, "", (), None),
        (
            "rg -n 'pattern' Source/Overvolt/*.cpp 2>$null; Write-Output done",
            0,
            "done",
            ("rg.exe exited with code 1",),
            None,
        ),
    ],
)
def test_suppressed_rg_exit_two_still_names_unexpanded_path_wildcard(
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
        assert hint is None or "without expanding the wildcard" not in hint
    else:
        assert hint is not None and expected in hint
        assert "--max-depth 1 -g" in hint
