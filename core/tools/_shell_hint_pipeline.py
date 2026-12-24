"""Pipeline failures, early termination and hidden outcomes."""

from __future__ import annotations

import bisect
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from itertools import pairwise

from core.permissions import PermissionBoundary

from . import _shell_hint_common as _common
from ._shell_hint_code import (
    _COMMAND_WORD,
    _FIRST_STAGE,
    _PIPELINE_PROGRAM,
    _POWERSHELL_NOT_RECOGNIZED,
    _RUN_START,
    _element_program,
    _exit_status_reads,
    _powershell_code,
    _program_at,
    _program_name,
    _run_starts,
    _top_level_split,
    _top_level_statements,
    _working_program,
)
from ._shell_hint_common import (
    _DEV_NULL,
    _DEV_NULL_HINT,
    _DEV_NULL_RESOLVED,
    _exit_codes,
    _Failure,
    _scan_window,
)
from ._shell_hint_programs import (
    _SELECT_STRING_RECURSE_HINT,
    _SKIPPED_AT_ZERO,
    _hint_powershell_command_not_found,
    _hint_powershell_prompt,
)

_FIRST_COUNT = re.compile(
    r"(?:^|[ \t])-f(?:i(?:r(?:st?)?)?)?(?:[ \t]*+:[ \t]*+|[ \t]++)(\d+)", re.I
)
_WAIT = re.compile(r"(?:^|[ \t])-w(?:a(?:it?)?)?(?=[ \t:]|$)", re.I)
# A redirection that merges a program's errors into its output.
_MERGED_ERRORS = re.compile(r"(?<![\w>&])[2*]>&1")
# What a program prints when it fails writing to an output that was closed:
# Python on Windows (EINVAL) and elsewhere (EPIPE), Node, and .NET.
_CLOSED_OUTPUT = re.compile(
    r"^(?:OSError: \[Errno 22\] Invalid argument|BrokenPipeError: \[Errno 32\] Broken pipe)\r?$"
    r"|write EPIPE|The pipe is being closed|The pipe has been ended",
    re.M,
)
_STAGE_SHOWN_CHARS = 60
_LAST_EXIT_CODE = re.compile(r"\$LASTEXITCODE\b", re.I)
# A line that says why a program failed: an exception (Python, Node, .NET), an
# error or fatal message in English, German, French, Italian, Spanish or
# Portuguese, possibly after the program's name (argparse's "prog: error: ..."),
# unittest's FAIL/ERROR lines, TAP's "not ok", or a failure mark; also as a
# Select-String context line ("> ").
_ERROR_LINE = re.compile(
    r"^[ \t]*+(?:>[ \t]*+)?(?:[\w.]*(?:Error|Exception)(?:[ \t]\[\w+\])?(?::|$)"
    r"|(?:[\w.-]++:[ \t]*+)?(?i:error|erreur|errore|erro|fehler|fatal)\b[:!]?[ \t]"
    r"|FAIL(?:ED)?\b|npm ERR!|not ok\b|[\u2717\u2718\u2716\u274c])",
    re.M,
)
_CMDLET_ERROR = re.compile(r"^([A-Za-z]+-[A-Za-z]+):[ \t]*(?:\r?$|\S[^\n]*)", re.M)
_PYTHON_TRACEBACK = re.compile(r"^Traceback \(most recent call last\):\r?$", re.M)
_PYTHON_EXCEPTION = re.compile(r"^\w*(?:Error|Exception):[^\n]+", re.M)
_BLENDER_PYTHON = re.compile(r"(?<!\S)--python(?:-expr)?(?=\s|$)")
_BLENDER_EXIT_CODE = re.compile(r"(?<!\S)--python-exit-code\s+0*[1-9]")
_LITERAL_ASSIGNMENT = re.compile(r"\$(\w+)[ \t]*=[ \t]*(['\"])([^'\"`$\r\n]+)\2[ \t]*$")
_VARIABLE_WRITE = re.compile(r"\$(\w+)\b[ \t]*(?:[-+*/]?=|(?:\+\+|--)(?!\w))")
_ERROR_SOURCE = re.compile(r"\s*\nLine \|\r?\n[ \t]*(\d+) \|[ \t]*(.+)\r?\n[ \t]*\|[ \t]*~+")
_MISSING_PATH = re.compile(r"Cannot find path ['\"]([^'\"]+)['\"] because it does not exist\.")
_RECURSE_ERROR = re.compile(
    r"^Select-String:[ \t]*(?:\r?\nLine \|\r?\n[ \t]*\d+ \|[^\n]*\n"
    r"[ \t]*\|[ \t]*~+[ \t]*\r?\n[ \t]*\|[ \t]*)?"
    r"A parameter cannot be found that matches parameter name 'Recurse'\.\r?$",
    re.M | re.I,
)
_RECURSE_OR_END = re.compile(r"(?<!\S)-Recurse(?=\s|:|$)|&&|\|\||(?<!\S)--%(?=\s|$)", re.I)
_RECURSIVE_SEARCH_FAILED = (
    "The recursive search did not run, although the command exited with code 0. "
    f"{_SELECT_STRING_RECURSE_HINT}"
)
_REPORTED_CMDLET = "PowerShell reported an error from "
_REPORTED_RUNTIME = "PowerShell reported a runtime error ("
_DEV_NULL_REDIRECT = re.compile(
    r"(?<![`>])>>?[ \t]*(['\"]?)[/\\]dev[/\\]null\1(?=[ \t\r\n;|)&]|$)", re.I
)
_RUNTIME_ERROR = re.compile(
    r"^(SetValueInvocationException|MethodInvocationException|RuntimeException|InvalidOperation):"
    r"[ \t]*([^\r\n]*)",
    re.M,
)
_ERROR_MEMBER = re.compile(r'Exception (setting|calling) "(\w+)"')
_RUNTIME_EXPRESSION = re.compile(r"(?:[$(\[\d]|throw\b)", re.I)
_MEMBER_OPERATION = re.compile(
    r"(?:(?:\$[\w:]+\s*=\s*)|\[void\]\s*)?(?:\$[\w:]+(?:\.\w+)*\.|\[[\w.]+\]::)"
    r"(\w+)\s*(\(|[-+*/%]?=(?!=))"
)
_CAPTURED_METHOD = re.compile(r"(?:\$[\w:]+\s*=|\[void\]|\[(?:int|long)\]::Parse\()", re.I)
_KNOWN_RUNTIME_EXPRESSIONS = {
    ("InvalidOperation", "You cannot call a method on a null-valued expression."): re.compile(
        r"\$null\.\w+\s*\([^()]*\)", re.I
    ),
    ("RuntimeException", "Attempted to divide by zero."): re.compile(r"[+-]?\d+\s*/\s*0"),
}
# The compact error has no source line. Apart from the matching member access,
# admit only literal initializers and literal output, which cannot relay a log.
_LITERAL_INITIALIZER = re.compile(
    r"\$\w+\s*=\s*(?:(?:\[\w+\])?@\{[^{}()$`&|]*\}|\d+|\$null|\" *\"|' *')", re.I
)
_LITERAL_OUTPUT = re.compile(r"(?:Write-(?:Output|Host)\s+|echo\s+)?(?:'[^']*'|\"[^\"$`]*\")", re.I)
# In the statement immediately after a native command its status is commonly
# saved, tested, printed, or expanded into an ordinary string or here-string.
# A read in a later command, script block or conditional branch is not evidence.
_DIRECT_STATUS_READ = re.compile(
    r"[;\n]\s*(?:\$[\w:]+\s*=\s*)?(?:if\s*\(\s*(?:-not\s+|!\s*)?"
    r'|(?:Write-(?:Host|Output)|echo)\s+)?(?:@?")?\s*',
    re.I,
)


def _status_elements(flat: str) -> Iterator[tuple[int, int]]:
    """Potential native calls, including those inside a loop or expression.

    Stop before a nested expression or pipeline. Its status is uncertain, so
    it cannot suppress a failure hint for the program before it.
    """
    start = 0
    for boundary in re.finditer(r"[;\n{}()|]|&&", flat):
        yield start, boundary.start()
        start = boundary.end()
    yield start, len(flat)


def _invocations(
    command: str, *, nested: bool = False, exact_names: bool = False
) -> list[tuple[str, str, int]]:
    """Read command names and unquoted arguments, excluding printed source.

    Resolve only an earlier, single literal assignment used with PowerShell's
    call operator, as in `$b = '.../blender.exe'; & $b --python scene.py`.
    Uncertain names and blocks are left out rather than executed or guessed.
    """
    flat = _powershell_code(command).flat
    writes = Counter(match[1].casefold() for match in _VARIABLE_WRITE.finditer(flat))
    variables: dict[str, str] = {}
    found: list[tuple[str, str, int]] = []
    for left, right in _status_elements(flat) if nested else _top_level_statements(flat):
        assignment = _LITERAL_ASSIGNMENT.fullmatch(command[left:right].strip())
        if assignment and flat[left:right].lstrip().startswith("$"):
            name = assignment[1].casefold()
            if writes[name] == 1:
                variables[name] = assignment[3]
            continue
        pipes = _top_level_split(flat, left, right, _PIPE)
        for start, end in zip([left, *(at + 1 for at in pipes)], [*pipes, right], strict=True):
            if not flat[start:end].strip():
                continue
            assigned = _ASSIGNMENT.match(flat, start, end)
            if assigned is not None:
                start = assigned.end()
            first = _PIPELINE_PROGRAM.match(command, start, end)
            if first is None:
                continue
            word = first[1]
            if word.startswith("$"):
                if not _common._POWERSHELL or not flat[start:right].lstrip().startswith("&"):
                    continue
                word = variables.get(word[1:].casefold(), "")
            elif word.startswith(("'", '"')):
                if _common._POWERSHELL and not flat[start:right].lstrip().startswith("&"):
                    continue
                word = word[1:-1]
            name = word.casefold()
            if not exact_names:
                name = re.sub(r"\.(exe|com|cmd|bat)$", "", re.split(r"[/\\]", name)[-1])
            if name:
                found.append((name, flat[first.end() : end], end))
    return found


def reads_failed_status(command: str, failed_programs: Sequence[str]) -> bool:
    """Whether the command explicitly reads status after each named failed program.

    This suppresses only the generic retry hint. Recorded failures and more
    specific diagnostics still describe exactly what happened.
    """
    if not _common._POWERSHELL:
        return False
    reads = _exit_status_reads(command)
    if not reads:
        return False
    failed: set[str] = set()
    for entry in failed_programs:
        name = entry.partition(" exited with code ")[0].casefold().removesuffix(".exe")
        # npm/npx are Node scripts; the recorded selector identifies the
        # command the Agent actually invoked, without examining program output.
        selector = re.search(r"\((npm|npx)(?: |\))", entry) if name == "node" else None
        failed.add(selector[1] if selector is not None else name)
    invocations = _invocations(command, nested=True)
    flat = _powershell_code(command).flat
    for name in failed:
        ends = [end for called, _, end in invocations if called == name]
        if not ends:
            return False
        for end in ends:
            index = bisect.bisect_left(reads, end)
            if index == len(reads):
                return False
            read = reads[index]
            if not _DIRECT_STATUS_READ.fullmatch(flat, end, read) or "$(" in command[end:read]:
                return False
    return True


def _own_error_source(command: str, source: re.Match[str]) -> bool:
    lines = command.splitlines()
    line = int(source[1])
    text = source[2].rstrip("\r").removesuffix("…").rstrip()
    return 0 < line <= len(lines) and bool(text) and lines[line - 1].strip().startswith(text)


def _reads_unmarked_text(command: str, invocations: list[tuple[str, str, int]]) -> bool:
    """A content search or file read can replay another shell's compact diagnostic."""
    for name, args, end in invocations:
        program = re.split(r"[/\\]", name)[-1].removesuffix(".exe")
        if program in {"get-content", "gc", "cat", "type", "select-string", "sls", "findstr"}:
            return True
        if program == "rg":
            # With -n as its only option every text match has a line-number
            # prefix. An unprefixed PowerShell diagnostic cannot be such a match.
            raw = command[end - len(args) : end]
            if not re.fullmatch(r"\s*-n\s+[^$`-]+", raw):
                return True
    return False


def _own_missing_program(command: str, window: str, missing: re.Match[str]) -> bool:
    """A missing command can hide behind a later successful statement.

    A diagnostic quoted in the script, printed by a successful final lookup,
    or bearing another line's prefix can be search output.
    """
    name = missing[1].casefold()
    if _POWERSHELL_NOT_RECOGNIZED.search(command):
        return False
    prefix = window[window.rfind("\n", 0, missing.start()) + 1 : missing.start()].strip()
    compact = prefix.casefold() == f"{name}:"
    if not compact:
        if prefix != "|":
            return False
        headers = re.finditer(
            rf"^{re.escape(name)}:[ \t]*\r?$", window[: missing.start()], re.I | re.M
        )
        if not any(
            (source := _ERROR_SOURCE.match(window, header.end()))
            and window[source.end() : missing.start()].strip() == "|"
            and _own_error_source(command, source)
            for header in headers
        ):
            return False
    invocations = _invocations(command, nested=True, exact_names=True)
    if compact and _reads_unmarked_text(command, invocations):
        return False
    return any(called == name and command[end:].strip(" \t\r\n;") for called, _, end in invocations)


def _own_cmdlet_error(command: str, output: str, error: re.Match[str]) -> bool:
    """Require the error's source line or missing path to belong to this command.

    Reading a log can print the same cmdlet's error. A header alone does not
    establish that the cmdlet failed during this invocation.
    """
    source = _ERROR_SOURCE.match(output, error.end())
    if source:
        return _own_error_source(command, source)
    missing = _MISSING_PATH.search(error[0])
    if missing:
        path = missing[1].replace("\\", "/").casefold()
        # Both a literal full path and a relative suffix can name the missing
        # input. Other strings in a log-reader's command name different files.
        for literal in re.finditer(r"(['\"])([^'\"`$\r\n]+)\1", command):
            value = literal[2].replace("\\", "/").removeprefix("./").casefold()
            if value and (path == value or path.endswith("/" + value)):
                return True
    return False


def _own_compact_runtime_error(command: str, kind: str, message: str) -> bool:
    if kind in command:
        return False
    member = _ERROR_MEMBER.match(message)
    expected = {"SetValueInvocationException": "setting", "MethodInvocationException": "calling"}
    expression = _KNOWN_RUNTIME_EXPRESSIONS.get((kind, message))
    if expression is None and (member is None or expected.get(kind) != member[1]):
        return False
    flat = _powershell_code(command).flat
    matched = False
    for left, right in _top_level_statements(flat):
        statement = flat[left:right].strip()
        operation = _MEMBER_OPERATION.match(statement)
        if expression is not None and expression.fullmatch(statement):
            matched = True
        elif member and operation and operation[1].casefold() == member[2].casefold():
            if (operation[2] == "(") != (member[1] == "calling") or "|" in statement:
                return False
            # A method can return arbitrary text such as a log. Capture or
            # discard its return value, or recognize a numeric conversion.
            if member[1] == "calling" and not _CAPTURED_METHOD.match(statement):
                return False
            matched = True
        elif not _LITERAL_INITIALIZER.fullmatch(statement) and not _LITERAL_OUTPUT.fullmatch(
            command[left:right].strip()
        ):
            return False
    return matched


def _runtime_error_hint(command: str, window: str) -> str | None:
    for error in _RUNTIME_ERROR.finditer(window):
        kind = error[1]
        source = _ERROR_SOURCE.match(window, error.end())
        if source is not None:
            if not _RUNTIME_EXPRESSION.match(source[2]) or not _own_error_source(command, source):
                continue
        elif not _own_compact_runtime_error(command, kind, error[2]):
            continue
        return (
            f"{_REPORTED_RUNTIME}{kind}), although the command exited with code 0. "
            "Check the failed expression and what ran after it before retrying."
        )
    return None


def _hint_reported_error(
    command: str, exit_code: int | None, output: str, *, powershell_error: bool | None = None
) -> str | None:
    """Explain a reported execution error that did not set a failing exit code."""
    if exit_code != 0:
        return None
    window = _scan_window(output)
    inspect_powershell = _common._POWERSHELL and powershell_error is not False
    if inspect_powershell and (runtime := _runtime_error_hint(command, window)):
        return runtime
    cmdlets = list(_CMDLET_ERROR.finditer(window)) if inspect_powershell else []
    traceback = _PYTHON_TRACEBACK.search(window)
    if not cmdlets and traceback is None:
        return None
    invocations = _invocations(command)
    # The bad switch on a real invocation identifies this binding error even when
    # PowerShell omits the source line or prints only its middle. Reading or
    # searching a log containing the same diagnostic does not supply the switch.
    if cmdlets and _RECURSE_ERROR.search(window):
        for name, args, _ in invocations:
            if name in ("select-string", "sls"):
                positions = _top_level_split(args, 0, len(args), _RECURSE_OR_END)
                if positions and args[positions[0] : positions[0] + 8].casefold() == "-recurse":
                    return _RECURSIVE_SEARCH_FAILED
    for error in cmdlets:
        name = error[1]
        if any(called == name.casefold() for called, _, _ in invocations) and _own_cmdlet_error(
            command, window, error
        ):
            return (
                f"{_REPORTED_CMDLET}{name}, although the command exited with "
                "code 0. Later statements can still run after a cmdlet error. Check what "
                "completed before retrying; use -ErrorAction Stop on a cmdlet when later "
                "statements depend on it."
            )
    if (
        traceback is not None
        and _PYTHON_EXCEPTION.search(window, traceback.end())
        and any(name == "blender" and _blender_exits_zero(args) for name, args, _ in invocations)
    ):
        return (
            "The output contains a Python traceback despite exit code 0. Blender defaults to "
            "zero even when a command-line Python script raises an exception. Check what "
            "completed before retrying; put --python-exit-code 1 before --python or "
            "--python-expr to report Python exceptions through the exit code."
        )
    return None


def reported_powershell_error_hint(hint: str) -> bool:
    """Whether an issued hint records a verified PowerShell error. Never inspect shell output."""
    return hint.startswith(
        (_RECURSIVE_SEARCH_FAILED, _REPORTED_CMDLET, _REPORTED_RUNTIME)
    ) or hint.removesuffix(f" {_ENDED_JOBS_HINT}").endswith(_SKIPPED_AT_ZERO)


def _blender_exits_zero(args: str) -> bool:
    """Whether Blender runs Python with exit code 0 for its exceptions.

    ``--python-exit-code`` applies only to the scripts after it.
    """
    script = _BLENDER_PYTHON.search(args)
    return script is not None and _BLENDER_EXIT_CODE.search(args, 0, script.start()) is None


def _stage_text(command: str, code: str, start: int, end: int) -> str:
    """The stage as written, up to a bracket that closes a block around it."""
    depth = 0
    for index in range(start, end):
        if code[index] in "([{":
            depth += 1
        elif code[index] in ")]}":
            if not depth:
                end = index
                break
            depth -= 1
    text = " ".join(command[start:end].split())
    if len(text) > _STAGE_SHOWN_CHARS:
        text = text[: _STAGE_SHOWN_CHARS - 3] + "..."
    return text


def _hint_first_stage(
    command: str,
    exit_code: int | None,
    output: str,
    output_lines: int,
    failed_programs: Sequence[str],
) -> str | None:
    """Explain a program that failed in a pipeline with a Select-Object -First stage.

    Once N lines have passed Select-Object -First N, PowerShell closes the
    output of the commands before it and moves on without waiting for them. A
    native program that writes no more finishes its work; one that writes again
    fails at that write: ``python build.py | Select-Object -First 8`` died at its
    ninth line and never wrote the file it writes at the end, exit code 0. The
    stage also drops an error the program merged into the output after line N:
    a script's own usage error and an HTTP error read as a stop it was not.

    So the stage must directly follow the program, as the first stage of a
    top-level statement without && or ||, and that program must have a failed
    run. A stop is named only with the closed output's error in the output and
    the program run once. Otherwise the stage must provably have passed N lines:
    the program's errors went into it (2>&1), it is the statement's last stage,
    and every other statement prints nothing or a literal string, so the
    statement's own lines are known. A stage behind another one, such as
    Select-String, or inside a block passed fewer lines than the command printed
    (Swarm run 2026-10-20: 4 of 6 such hints).
    """
    if not _common._POWERSHELL or "|" not in command or not failed_programs:
        return None
    flat = _powershell_code(command).flat
    statements = _top_level_statements(flat)
    window = _scan_window(output)
    for left, right in statements:
        if _top_level_split(flat, left, right, _CHAIN):
            continue
        pipes = _top_level_split(flat, left, right, _PIPE)
        if not pipes:
            continue
        stage = _FIRST_STAGE.match(flat, pipes[0], pipes[1] if len(pipes) > 1 else right)
        if stage is None:
            continue
        count = _FIRST_COUNT.search(stage["arguments"])
        if count is None or _WAIT.search(stage["arguments"]) or int(count[1]) <= 0:
            continue
        lines = int(count[1])
        program = _program_at(command, flat, left, pipes[0])
        codes = [] if program is None else _exit_codes(failed_programs, program)
        if program is None or not codes:
            continue
        written = _stage_text(command, flat, stage.start() + 1, stage.end())
        counted = f"{lines} line{'' if lines == 1 else 's'}"
        zero = ", although the command exited with code 0" if exit_code == 0 else ""
        runs = sum(
            _program_at(command, flat, run.end()) == program for run in _RUN_START.finditer(flat)
        ) + (_program_at(command, flat, 0) == program)
        closed = _CLOSED_OUTPUT.search(window)
        if closed is not None and runs == 1 and lines <= output_lines:
            return (
                f"`{written}` closed {program}'s output after {counted}, and {program} failed "
                f"at its next write ({closed[0].strip()}){zero}: what {program} does after "
                "that, such as writing files, did not happen. To let it finish, run it "
                "without that stage (long output keeps its first and last lines), or add "
                "-Wait to Select-Object."
            )
        # Errors that bypassed the stage count among the statement's lines.
        if len(pipes) > 1 or not _MERGED_ERRORS.search(flat, left, stage.start()):
            continue
        own = _own_lines(command, flat, statements, left, output_lines)
        if own is None or own < lines:
            continue
        parts: list[str] = []
        if not _ERROR_LINE.search(window):
            parts.append(
                f"Its output, errors included (2>&1), went through `{written}`, which passes on "
                f"only the first {counted} and then closes that output: the lines that say why "
                f"{program} failed can be missing, or {program} failed writing after the close. "
                "To see why it failed, run it again without that stage (long output keeps its "
                "first and last lines)."
            )
        if _LAST_EXIT_CODE.search(command, stage.end()):
            # PowerShell moved on without waiting for the program's exit; the
            # variable is read in the command itself or in an expandable string.
            parts.append(
                f"`{written}` stopped waiting for {program} once {counted} had passed it, so "
                f"$LASTEXITCODE after it does not hold {program}'s exit code."
            )
        if not parts:
            continue
        listed = codes[0] if len(codes) == 1 else f"{', '.join(codes[:-1])} and {codes[-1]}"
        return (
            f"{program} exited with code{'s' if len(codes) > 1 else ''} {listed}{zero}. "
            + " ".join(parts)
        )
    return None


# Statements that print nothing: a change of location, or an assignment.
_LOCATION_CHANGE = re.compile(
    r"(?:cd|chdir|sl|Set-Location|Push-Location|pushd|Pop-Location|popd)(?:[ \t]+[^|&(){}]*+)?",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(r"[ \t]*+\$[\w:]+[ \t]*+[-+*/]?=(?!=)")
# A statement that prints one literal string.
_LITERAL_PRINT = re.compile(
    r"(?:(?:Write-Output|Write-Host|echo|write)[ \t]+)?(?:'[^']*+'|\"[^\"`]*+\")", re.IGNORECASE
)


def _own_lines(
    command: str, flat: str, statements: list[tuple[int, int]], own: int, output_lines: int
) -> int | None:
    """The lines the statement starting at *own* printed: the command's lines
    less the other statements', when each of those prints nothing or a literal
    string; None when another statement can print more."""
    other = 0
    for left, right in statements:
        if left == own:
            continue
        code = flat[left:right].strip()
        text = command[left:right].strip()
        if _LOCATION_CHANGE.fullmatch(code) and not re.search(r"-pa", code, re.IGNORECASE):
            continue
        assignment = _ASSIGNMENT.match(code)
        if assignment is not None:
            value = code[assignment.end() :]
            if "&" in value or re.search(r"write-host", value, re.IGNORECASE):
                return None
            if any(_working_program(word[0]) for word in _COMMAND_WORD.finditer(value)):
                return None
            continue
        if _LITERAL_PRINT.fullmatch(text) and "$(" not in text:
            other += text.count("\n") + 1
            continue
        return None
    return output_lines - other


_CHAIN = re.compile(r"&&|\|\|")
_PIPE = re.compile(r"\|(?!\|)")


# Git for Windows' programs exit with 141 (128 + SIGPIPE) when the reader of
# their output stops reading, as Select-Object -First does once it has its lines.
_READER_CLOSED_CODE = "141"


def without_closed_pipes(command: str, failed_programs: Sequence[str]) -> tuple[str, ...]:
    """*failed_programs* without the exits of programs whose reader stopped on purpose.

    ``git log --reverse | Select-Object -First 1`` gets its line, and git exits
    with 141 at its next write: an early stop the command asked for, not a
    failure (Sessions 2026-10-26: 4 such exits read as failed programs, with
    the exit-code-0 hint). Only code 141 of a program directly before a
    Select-Object -First stage without -Wait counts, also inside a block.
    """
    if not _common._POWERSHELL or not any(
        entry.partition(" exited with code ")[2].split(" ", 1)[0] == _READER_CLOSED_CODE
        for entry in failed_programs
    ):
        return tuple(failed_programs)
    flat = _powershell_code(command).flat
    starts = _run_starts(flat)
    feeding: set[str] = set()
    for stage in _FIRST_STAGE.finditer(flat):
        if _FIRST_COUNT.search(stage["arguments"]) is None or _WAIT.search(stage["arguments"]):
            continue
        if program := _element_program(command, flat, starts, stage.start()):
            feeding.add(program)
    kept: list[str] = []
    for entry in failed_programs:
        name, _, code = entry.partition(" exited with code ")
        closed = code.split(" ", 1)[0] == _READER_CLOSED_CODE
        if not (closed and name.lower().removesuffix(".exe") in feeding):
            kept.append(entry)
    return tuple(kept)


# A redirection that discards a program's error stream.
_DISCARDED_ERRORS = re.compile(r"(?<![\w>&])[2*]>[ \t]*+\$null\b", re.IGNORECASE)


_NAME_LISTING = re.compile(
    r"(?:get-childitem|gci|ls|dir)\b[^|;&(){}]*\|\s*(?:select-object|select)\s+"
    r"(?:-property\s+)?(?P<columns>\w+(?:\s*,\s*\w+)*)",
    re.I,
)


def _hint_combined_listings(command: str, output: str) -> str | None:
    """PowerShell can format successive projected directory listings as one table."""
    if not _common._POWERSHELL or command.count("|") < 2 or "name" not in command.lower():
        return None
    lines = output.strip().splitlines()
    if len(lines) < 4:
        return None
    header, rule, *rows = lines
    columns = header.lower().split()
    if (
        "name" not in columns
        or {"fullname", "directory", "directoryname", "psparentpath", "pspath", "path"}
        & set(columns)
        or rule.split() != ["-" * len(c) for c in columns]
        or any(line.split() == rule.split() for line in rows)
    ):
        return None
    flat = _powershell_code(command).flat
    statements = _top_level_statements(flat)
    if len(statements) < 2 or any(
        command[end:start].strip(" \r\n\t;") for (_, end), (start, _) in pairwise(statements)
    ):
        return None
    for start, end in statements:
        match = _NAME_LISTING.fullmatch(flat[start:end].strip())
        if not match or [c.strip().lower() for c in match["columns"].split(",")] != columns:
            return None
    return (
        "PowerShell can combine these listings under one Name header. To see which folder "
        "each entry belongs to, use `Select-Object -ExpandProperty FullName` on each listing."
    )


# The dashes under a table's column names.
_TABLE_RULE = re.compile(r"^-+(?:[ \t]+-+)*[ \t]*\r?$", re.M)
_BLANK_ROWS = re.compile(r"^[ \t]*\r?\n[ \t]*\r?\n", re.M)
_SELECT_STAGE = re.compile(r"[ \t]*(?:select-object|select)(?=[ \t])", re.I)
# What a Select-Object without a property list consists of: such a stage hands
# its input on and prints no table of its own.
_SELECT_OPTIONS = re.compile(
    r"[ \t\r\n]+(?:-(?:first|last|skip|skiplast)[ \t]+[^\s|;]++|-(?:unique|wait)\b)", re.I
)
_MATCH_STAGE = re.compile(r"[ \t]*(?:select-string|sls)(?=[ \t])(?!.*[ \t]-(?:raw|q))", re.I | re.S)


def _prints_table(stage: str) -> bool:
    """Whether the pipeline stage selects properties, which PowerShell prints as a table."""
    if not _SELECT_STAGE.match(stage) or re.search(r"[ \t]-(?:exp|ind)", stage, re.I):
        return False
    return bool(_SELECT_OPTIONS.sub("", _SELECT_STAGE.sub("", stage, count=1)).strip())


def _hint_blank_matches(command: str, output: str) -> str | None:
    """Say where Select-String matches went that follow a projected table.

    PowerShell formats every later object with the columns of the first
    ``Select-Object Name`` table. A match has no such property, so its row is
    blank, and Agents read the result as no match.
    """
    if not _common._POWERSHELL:
        return None
    rule = _TABLE_RULE.search(output)
    if rule is None or not _BLANK_ROWS.search(output, rule.end() + 1):
        return None
    flat = _powershell_code(command).flat
    table = False
    for start, end in _top_level_statements(flat):
        pipes = _top_level_split(flat, start, end, _PIPE)
        if not pipes and not table:
            continue
        last = flat[pipes[-1] + 1 if pipes else start : end]
        if table and _MATCH_STAGE.match(last):
            return (
                "PowerShell prints Select-String matches that follow a Select-Object table as "
                "blank rows of that table. To see them, run the Select-String in its own command, "
                "or end the Select-Object statement with `| Out-String`."
            )
        table = table or _prints_table(last)
    return None


def _hint_discarded_errors(
    command: str, exit_code: int | None, output: str, failed_programs: Sequence[str]
) -> str | None:
    """Say that a failed program's error message went to $null.

    ``rg ... 2>$null`` exited with 2 and printed nothing, and a ``git log ...
    2>$null`` that exited with 128 left one commit's message silently missing
    (Sessions 2026-10-26 and 2026-10-27). Output with an error line already
    says why, so it gets none.
    """
    if not _common._POWERSHELL or not failed_programs or "$null" not in command.lower():
        return None
    if _ERROR_LINE.search(_scan_window(output)):
        return None
    flat = _powershell_code(command).flat
    starts = _run_starts(flat)
    for redirection in _DISCARDED_ERRORS.finditer(flat):
        program = _element_program(command, flat, starts, redirection.start())
        codes = [] if program is None else _exit_codes(failed_programs, program)
        if not codes:
            continue
        written = re.sub(r"[ \t]+", "", redirection[0])
        listed = codes[0] if len(codes) == 1 else f"{', '.join(codes[:-1])} and {codes[-1]}"
        zero = " (the command still exited with code 0)" if exit_code == 0 else ""
        return (
            f"`{program}` exited with code{'s' if len(codes) > 1 else ''} {listed}{zero}, but "
            f"`{written}` discarded its error messages, so the output does not say why. If the "
            f"reason matters, run it again without `{written}`."
        )
    return None


def _hint_skipped_after_pipeline(
    command: str, exit_code: int | None, failed_programs: Sequence[str]
) -> str | None:
    """Name what `&&` skipped after a pipeline whose program failed.

    In bash, ``checker | head -n 6 && next`` runs ``next`` after head's
    success. In PowerShell a pipeline fails when a program in it fails, so
    ``&&`` skipped ``next``, and the result showed only the checker's lines.
    Read for the command's last statement, whose outcome is the exit code; a
    Select-Object -First stage that stops the pipeline early lets it succeed.
    """
    if not _common._POWERSHELL or not exit_code or "&&" not in command or not failed_programs:
        return None
    parsed = _powershell_code(command)
    code, flat = parsed.text, parsed.flat
    statements = _top_level_statements(flat)
    if not statements:
        return None
    start, end = statements[-1]
    operators = _top_level_split(flat, start, end, _CHAIN)
    if not operators or any(flat.startswith("||", at) for at in operators):
        return None
    bounds = [start, *(at + 2 for at in operators)]
    ends = [*operators, end]
    for number, (left, right) in enumerate(zip(bounds[:-1], ends[:-1], strict=True)):
        pipes = _top_level_split(flat, left, right, _PIPE)
        if not pipes:
            continue
        stops_early = any(
            _FIRST_COUNT.search(stage["arguments"]) and not _WAIT.search(stage["arguments"])
            for stage in _FIRST_STAGE.finditer(code, left, right)
        )
        program = _program_name(command, code, left, pipes[0])
        if stops_early or program is None:
            continue
        codes = _exit_codes(failed_programs, program)
        if str(exit_code) not in codes:
            continue
        runs = sum(
            entry.partition(" exited with code ")[0].lower().removesuffix(".exe") == program
            for entry in failed_programs
        )
        if runs > 1:
            # Another run of the program failed too, maybe the part after &&.
            return None
        pipeline = _stage_text(command, code, left, right)
        skipped = _stage_text(command, code, bounds[number + 1], ends[number + 1])
        more = " and what follows it" if number + 2 < len(bounds) else ""
        return (
            f"In PowerShell, a pipeline fails when a program in it fails: {program} exited with "
            f"code {exit_code} in `{pipeline}`, so && did not run `{skipped}`{more}. To run it "
            "whatever that exit code, put it after ; instead of &&."
        )
    return None


# PowerShell's background operator: an & that is not doubled (&&), escaped (`&) or
# part of a redirection (2>&1). After a pipeline's opening it is the call operator.
_AMPERSAND = re.compile(r"(?<![&`>])&(?!&)")
_PIPELINE_OPENINGS = frozenset("\n;{(|=,")
_ENDED_JOBS_HINT = (
    "Jobs started with & ended when the command ended. To keep a program running "
    "after the command, run it without & and with run_in_background."
)


def ended_jobs_hint(command: str) -> str | None:
    """Say that jobs the PowerShell *command* started with & ended with it.

    PowerShell runs a pipeline that ends with & as a job, whose host process it
    ends as it exits; Agents wrote a trailing & to keep a server running, as in
    bash. ``None`` when the command has no such &, such as one that started
    its jobs with Start-Job and waited for them.
    """
    flat = _powershell_code(command).flat
    for found in _AMPERSAND.finditer(flat):
        before = flat[: found.start()].rstrip(" \t\r")
        if before and before[-1] not in _PIPELINE_OPENINGS:
            return _ENDED_JOBS_HINT
    return None


# A shell command that waits, then reads the log file of a vBot background command.
_SLEEP = re.compile(r"(?<![\w-])(?:Start-Sleep|sleep)(?![\w-])", re.I)
# Logs lie in a folder per owner: commands/s<hex>/tmp_<id>.log.
_COMMAND_LOG = re.compile(r"[/\\]commands[/\\](?:[\w-]++[/\\])?tmp_[0-9a-z]{12}\.log", re.I)


def sleeps(command: str) -> bool:
    """Whether *command* sleeps, with Start-Sleep or sleep."""
    return _SLEEP.search(command) is not None


def _hint_waiting_for_background(command: str) -> str | None:
    """Answer a command that sleeps to read a background command's log.

    Agents waited in loops of ``Start-Sleep 90; Get-Content <log> -Tail 3``
    for a background command whose result arrives as a message anyway.
    """
    if not sleeps(command) or not _COMMAND_LOG.search(command):
        return None
    return (
        "This command waited, then read a background command's log file. That command's "
        "result arrives as a new message when it exits. Instead of sleeping in a command, "
        "continue with other work your task still needs. When no such work is left, end your "
        "turn: reply with a short status and no tool call. Your next turn starts when the "
        "result arrives."
    )


def _hint_hidden_failure(
    command: str,
    exit_code: int | None,
    output: str,
    offers: Callable[[str], bool],
    permissions: PermissionBoundary,
) -> str | None:
    """Name a statement PowerShell could not run behind exit code 0.

    ``checker 2>&1 | grep ...; python -c ...`` exited with 0 from its last
    statement: grep is not recognized, so no element of that pipeline ran, and
    the Agent read the checker's missing output as a pass. A redirection to
    /dev/null fails the same way: PowerShell cannot open ``C:\\dev\\null``, so
    the statement does not run. Only a name the command itself calls counts,
    not one an error message in the output merely mentions.
    """
    if not _common._POWERSHELL or exit_code != 0:
        return None
    window = _scan_window(output)
    prompt = _hint_powershell_prompt(
        _Failure(command, window, None, offers, permissions=permissions)
    )
    if prompt is not None and (
        any(name in ("read-host", "get-credential") for name, _, _ in _invocations(command))
        or any(
            _own_cmdlet_error(command, window, error) for error in _CMDLET_ERROR.finditer(window)
        )
    ):
        return prompt
    missing = _POWERSHELL_NOT_RECOGNIZED.search(window)
    if missing is not None and _own_missing_program(command, window, missing):
        # The hint names the statement or the pipeline part that did not run.
        hint = _hint_powershell_command_not_found(
            _Failure(command, window, None, offers, permissions=permissions), exit_zero=True
        )
        if hint is not None:
            return hint
    if (
        _DEV_NULL.search(command)
        and _DEV_NULL_RESOLVED.search(window)
        and not _DEV_NULL_RESOLVED.search(command)
    ):
        flat = _powershell_code(command).flat
        if any(
            flat[match.start()] == ">" for match in _DEV_NULL_REDIRECT.finditer(command)
        ) and not _reads_unmarked_text(
            command, _invocations(command, nested=True, exact_names=True)
        ):
            return f"{_DEV_NULL_HINT} The statement with /dev/null {_SKIPPED_AT_ZERO}"
    return None
