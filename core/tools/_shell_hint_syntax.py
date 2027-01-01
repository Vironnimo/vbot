"""Shell syntax, quoting and interpolation failure diagnostics."""

from __future__ import annotations

import bisect
import ntpath
import re
from collections.abc import Sequence
from itertools import islice

from . import _shell_hint_common as _common
from ._shell_hint_code import (
    _ARGUMENT_END,
    _COMMAND_WORD,
    _DOUBLE_QUOTES,
    _POWERSHELL_NOT_RECOGNIZED,
    _QUOTES,
    _RUN_START,
    _SINGLE_QUOTES,
    _element_program,
    _powershell_code,
    _PowerShellCode,
    _program_name,
    _program_strings,
    _run_starts,
    _top_level_statements,
)
from ._shell_hint_common import (
    _BASH_SYNTAX_HINT,
    _DEV_NULL,
    _DEV_NULL_HINT,
    _DEV_NULL_MISSING,
    _DEV_NULL_RESOLVED,
    _exit_codes,
    _Failure,
    _scan_window,
)

_ESCAPED_QUOTE_CAUSE = 'In PowerShell, \\" does not escape a quote.'
# Bash's ways to put a single quote into a single-quoted string; PowerShell
# doubles it instead.
_BASH_QUOTE_IDIOMS = ("'\\''", "'\"'\"'")
_BASH_QUOTE_HINT = (
    "PowerShell has no '\\'' or '\"'\"' escape. Inside single quotes, write a single quote "
    "twice, as in 'it''s'."
)
# A PowerShell here-string: @" or @' ends its line, and "@ or '@ starts a line.
_HERE_STRING_OPENER = re.compile(r"@(['\"])[ \t]*\r?\n")
# '' before a word is a quote doubled as in a single-quoted string; an empty
# string literal such as ''.join is followed by a sign instead.
_DOUBLED_QUOTE = re.compile(r"''\w")
# Bash control flow at the start of a statement: then, fi, done, a do that does not
# open PowerShell's do { } loop, or a [ or [[ test.
_BASH_SYNTAX = re.compile(
    r"(?:^|[;&|])[ \t]*+(?:(?:then|fi|done)\b|do\b(?![ \t]*+\{)|\[\[?[ \t])", re.M
)
# bash's src/{a,b}.py. PowerShell reads the braces as a script block and then
# misses an argument after the first word in them.
_BRACE_EXPANSION = re.compile(
    r"(?<![\w./\\:$*-])[\w./\\:$*-]{1,200}+\{[\w./*-]{1,80}+(?:,[\w./*-]{1,80}+)+\}[\w./*-]{0,80}"
)
_MISSING_LIST_ARGUMENT = re.compile(
    r"Missing argument in parameter list|Fehlendes Argument in Parameterliste"
)
# PowerShell's parser refuses a here-string written on one line, such as
# @'import re ... '@, or one whose closing '@ does not start its line.
_HERE_STRING_LAYOUT = re.compile(
    r"No characters are allowed after a here-string header"
    r"|White space is not allowed before the string terminator"
    r"|The string is missing the terminator: [\"']@"
)
# PowerShell's parser refuses bash's `program < file`.
_INPUT_REDIRECTION = re.compile(rf"[{_QUOTES}]<[{_QUOTES}] operator is reserved for future use")
# A { } block passed to a native program, as when \" ended a python -c "..." string
# early: "python.exe: ScriptBlock should only be specified as a value of the Command parameter."
_SCRIPT_BLOCK_ARGUMENT = "ScriptBlock should only be specified as a value of the Command parameter"
# An argument a cmdlet has no parameter for, as when \" ended a -Pattern "..." early,
# on English and German hosts: "Select-String: A positional parameter cannot be found
# that accepts argument 'b\|c'."
_EXTRA_ARGUMENT = re.compile(
    rf"A positional parameter cannot be found that accepts argument [{_QUOTES}](.+)[{_QUOTES}]\."
    rf"|Es wurde kein Positionsparameter gefunden, der das Argument [{_QUOTES}](.+)[{_QUOTES}] "
    r"akzeptiert"
)
# A cut-off Select-String pattern can end in the backslash meant to escape its
# quote. The .NET regex diagnostic is also English in PowerShell's German error.
_REGEX_TRAILING_BACKSLASH = re.compile(
    r"Invalid pattern '([^\r\n]+)' at offset \d+\. Illegal \\ at end of pattern\."
)
_SELECT_STRING_PATTERN = re.compile(r"\s*(?:Select-String|sls)\s+[^|;\n]*-Pattern\s*", re.I)
# rg wraps the user's pattern before parsing it. A lone backslash escapes the
# wrapper's closing parenthesis, so the diagnostic blames an unclosed group.
_RG_BACKSLASH_ERROR = "rg: regex parse error:\n    (?:\\)\n    ^\nerror: unclosed group"
_RG_PATTERN_START = re.compile(r"\s*rg(?:\.exe)?\s+(?:(?:-n|--line-number)\s+)?(?:-e\s+)?", re.I)
# A bare word, as PowerShell reads one in an argument: up to a blank, a quote or
# a separator.
_BARE_WORD = re.compile(rf"[^\s{_QUOTES};|&(){{}},]+")

# Python source sent as the command: after blank and comment lines, its first line
# imports, or defines a function or a class. A PowerShell class opens a { block,
# also after `class Child : Parent`, so a Python class line ends in its colon.
_PYTHON_SOURCE = re.compile(
    r"(?:[ \t]*+(?:#[^\n]*+)?\r?\n)*+[ \t]*+"
    r"(?:import[ \t]++[\w.]++(?:[ \t]++as[ \t]++\w++)?(?:[ \t]*+,[ \t]*+[\w.]++"
    r"(?:[ \t]++as[ \t]++\w++)?)*+[ \t]*+(?:[;#][^\n]*+)?\r?$"
    r"|from[ \t]++[\w.]++[ \t]++import[ \t]"
    r"|def[ \t]++\w++[ \t]*+\("
    r"|class[ \t]++\w++[ \t]*+(?:\([^)\n]*+\))?[ \t]*+:[ \t]*+(?:#[^\n]*+)?\r?$)",
    re.M,
)


def _hint_python_source(failure: _Failure) -> str | None:
    """Name Python code sent as a PowerShell command.

    PowerShell reads it as its own code and fails on whatever line breaks its
    grammar, with a ParserError or a "not recognized" error that names no cause.
    """
    if not _common._POWERSHELL or not _PYTHON_SOURCE.match(failure.command):
        return None
    cause = "The command is Python code, which PowerShell cannot run."
    if failure.permissions.restricted:
        return (
            f"{cause} Your permission rules refuse inline Python. "
            "Use a Tool or a PowerShell command for the operation."
        )
    return (
        f"{cause} Pipe it into Python as a "
        "here-string: @' on its own line, the code, then '@ at the start of a line, followed "
        "by `| python -`."
    )


def _here_strings(command: str) -> tuple[list[tuple[str, str]], str]:
    """Return each here-string's quote and text, and the command outside them.

    A here-string ends at the first line that starts with its quote and @. When
    one never ends, no later one with the same quote can end either, so each
    quote is searched to the end of the command at most once.
    """
    found: list[tuple[str, str]] = []
    outside: list[str] = []
    unclosed: set[str] = set()
    copied = position = 0
    while opener := _HERE_STRING_OPENER.search(command, position):
        quote, start = opener[1], opener.end()
        close = -1 if quote in unclosed else command.find(f"\n{quote}@", start)
        if close < 0:
            unclosed.add(quote)
            position = opener.start() + 1
            continue
        end = close - 1 if close > start and command[close - 1] == "\r" else close
        found.append((quote, command[start:end]))
        outside.append(command[copied : opener.start()])
        copied = position = close + 3
    outside.append(command[copied:])
    return found, "".join(outside)


def _escaped_quote_fix(restricted: bool) -> str:
    fix = "Put the argument in single quotes (double quotes inside stay literal)."
    if restricted:
        return fix
    return (
        f"{fix} For longer Python code, put `@'` on its own line, the code on the following "
        "lines, then `'@ | python -` at the start of the final line."
    )


def _hint_powershell_syntax(failure: _Failure) -> str | None:
    """Explain bash syntax and quote escapes that break PowerShell or the code it passes on.

    PowerShell itself reports a ParserError for heredocs and bash control flow.
    Escapes that PowerShell passes on unchanged break the code the called
    program reads, so a Python or Node SyntaxError follows; only the Windows
    shell is PowerShell.
    """
    command, output = failure.command, failure.output
    here_strings, outside = _here_strings(command)
    quote_hint = None
    if '\\"' in outside:
        quote_hint = f"{_ESCAPED_QUOTE_CAUSE} {_escaped_quote_fix(failure.permissions.restricted)}"
    if "ParserError" in output:
        if re.search(r"<<-?\s*['\"]?[A-Za-z_]\w*['\"]?", command):
            if failure.permissions.restricted:
                return (
                    "PowerShell has no heredoc (<<). For data, use a here-string with @' on "
                    "its own line, then the text, then '@ at the start of a line."
                )
            return (
                "PowerShell has no heredoc (<<). Pipe a here-string instead: @' on its own "
                "line, the text, then '@ at the start of a line, followed by `| python -` or "
                "`| Set-Content file`."
            )
        if _HERE_STRING_LAYOUT.search(output):
            return (
                "A here-string's @' must end its line, and its '@ must start a line, with "
                "nothing before it: @' on its own line, the text, then '@ at the start of a line."
            )
        if _INPUT_REDIRECTION.search(output):
            return (
                "PowerShell has no < input redirection. Pipe the file into the program "
                "instead, as in `Get-Content input.txt | python script.py`."
            )
        if re.search(rf"[{_QUOTES}]in[{_QUOTES}]", output):
            loop = _for_in_hint(command)
            if loop is not None:
                return loop
        if _BASH_SYNTAX.search(outside):
            return _BASH_SYNTAX_HINT
        braces = _BRACE_EXPANSION.search(_powershell_code(command).text)
        if braces is not None and _MISSING_LIST_ARGUMENT.search(output):
            return (
                f"PowerShell has no brace expansion like bash. Write out each path of "
                f"`{braces[0]}`: separated by spaces for a program, by commas for a cmdlet."
            )
        if _has_bash_quote_idiom(outside):
            return _BASH_QUOTE_HINT
        return quote_hint
    if _SCRIPT_BLOCK_ARGUMENT in output:
        # \" ended the string early, and a { } block of the code became an argument.
        return quote_hint
    if not _common._POWERSHELL or "SyntaxError" not in output:
        return None
    if any(quote == '"' and '\\"' in text for quote, text in here_strings):
        return (
            'Inside a @"..."@ here-string, \\" stays a backslash and a quote. Write the '
            "quotes there without backslashes, or use @'...'@, which also keeps $ literal."
        )
    if any(quote == "'" and _has_bash_quote_idiom(text) for quote, text in here_strings):
        return (
            "Inside a @'...'@ here-string, '\\'' and '\"'\"' stay as written. Write each quote "
            "once there."
        )
    if any(quote == "'" and _DOUBLED_QUOTE.search(text) for quote, text in here_strings):
        return "Inside a @'...'@ here-string, '' stays two quotes. Write each quote once there."
    if _has_bash_quote_idiom(outside):
        return _BASH_QUOTE_HINT
    return quote_hint


def _has_bash_quote_idiom(text: str) -> bool:
    return any(idiom in text for idiom in _BASH_QUOTE_IDIOMS)


# A for loop over values, as other languages write it: `for ($z in 12,31) { ... }`.
_FOR_IN = re.compile(r"(?:^|[;{}])[ \t]*+for[ \t]*+(\([ \t]*+\$\w++[ \t]++in[ \t])", re.I | re.M)
_LOOP_SHOWN_CHARS = 60


def _for_in_hint(command: str) -> str | None:
    """Name foreach for a for loop over values, and how to pipe the loop.

    PowerShell's for takes (init; condition; step) and reports only "Unexpected
    token 'in'". A foreach statement cannot be piped, so a loop followed by
    ``2>&1 | Select-Object`` needs $( ) around it.
    """
    code = _powershell_code(command).text
    loop = _FOR_IN.search(code)
    if loop is None:
        return None
    header_end = _closing_bracket(code, loop.start(1))
    if header_end is None:
        return None
    header = " ".join(command[loop.start(1) : header_end + 1].split())
    if len(header) > _LOOP_SHOWN_CHARS:
        header = "($item in $list)"
    hint = (
        "PowerShell's `for` takes `(init; condition; step)`: loop over values with "
        f"`foreach {header} {{ ... }}`."
    )
    block = re.compile(r"[ \t]*+\{").match(code, header_end + 1)
    block_end = None if block is None else _closing_bracket(code, block.end() - 1)
    if block_end is None:
        return hint
    after = code[block_end + 1 :].split("\n", 1)[0]
    rest = command[block_end + 1 : block_end + 1 + len(after)].split(";", 1)[0].strip()
    if not re.match(r"(?:\d|\*)?>|\|", rest):
        return hint
    if len(rest) > _LOOP_SHOWN_CHARS:
        rest = "| ..."
    return (
        f"{hint} A foreach statement cannot be piped or redirected: wrap it in $( ), as in "
        f"`$(foreach {header} {{ ... }}) {rest}`."
    )


def _closing_bracket(code: str, opening: int) -> int | None:
    """Where the bracket at *opening* closes in blanked *code*, or None."""
    pairs = {"(": ")", "{": "}", "[": "]"}
    depth = 0
    open_char, close_char = code[opening], pairs[code[opening]]
    for index in range(opening, len(code)):
        if code[index] == open_char:
            depth += 1
        elif code[index] == close_char:
            depth -= 1
            if not depth:
                return index
    return None


# PowerShell's one- and two-letter aliases and the plain words among the others:
# the names an Agent gives a helper function by chance.
_BUILT_IN_ALIASES = {
    "ac": "Add-Content",
    "cat": "Get-Content",
    "compare": "Compare-Object",
    "copy": "Copy-Item",
    "cp": "Copy-Item",
    "del": "Remove-Item",
    "diff": "Compare-Object",
    "dir": "Get-ChildItem",
    "echo": "Write-Output",
    "erase": "Remove-Item",
    "fc": "Format-Custom",
    "fl": "Format-List",
    "ft": "Format-Table",
    "fw": "Format-Wide",
    "gc": "Get-Content",
    "gi": "Get-Item",
    "gl": "Get-Location",
    "gm": "Get-Member",
    "gp": "Get-ItemProperty",
    "group": "Group-Object",
    "gu": "Get-Unique",
    "gv": "Get-Variable",
    "h": "Get-History",
    "history": "Get-History",
    "ii": "Invoke-Item",
    "kill": "Stop-Process",
    "ls": "Get-ChildItem",
    "measure": "Measure-Object",
    "mi": "Move-Item",
    "mount": "New-PSDrive",
    "move": "Move-Item",
    "mp": "Move-ItemProperty",
    "mv": "Move-Item",
    "ni": "New-Item",
    "nv": "New-Variable",
    "oh": "Out-Host",
    "ps": "Get-Process",
    "r": "Invoke-History",
    "rd": "Remove-Item",
    "ren": "Rename-Item",
    "ri": "Remove-Item",
    "rm": "Remove-Item",
    "rp": "Remove-ItemProperty",
    "rv": "Remove-Variable",
    "select": "Select-Object",
    "set": "Set-Variable",
    "si": "Set-Item",
    "sl": "Set-Location",
    "sleep": "Start-Sleep",
    "sort": "Sort-Object",
    "sp": "Set-ItemProperty",
    "start": "Start-Process",
    "sv": "Set-Variable",
    "tee": "Tee-Object",
    "type": "Get-Content",
    "where": "Where-Object",
    "write": "Write-Output",
}
_FUNCTION = re.compile(r"(?:^|[;{}\n])[ \t]*+function[ \t]++(?:\w++:)?(\w++)[ \t]*+(?=[({])", re.I)


def _hint_function_behind_alias(command: str) -> str | None:
    """Name a helper function that a built-in alias of the same name hides.

    PowerShell looks for an alias before a function. ``function R($a,$b) {...}``
    followed by ``R "old" "new"`` ran Invoke-History, so no replacement was made
    and later statements still wrote their part, with exit code 0.
    """
    if not _common._POWERSHELL or "function" not in command.lower():
        return None
    if "alias:" in command.lower() or "remove-alias" in command.lower():
        return None
    flat = _powershell_code(command).flat
    for function in _FUNCTION.finditer(flat):
        name = function[1]
        cmdlet = _BUILT_IN_ALIASES.get(name.lower())
        body = None if cmdlet is None else flat.find("{", function.end(1))
        end = None if body is None or body < 0 else _closing_bracket(flat, body)
        if end is None:
            continue
        # The body can use the alias on purpose; a call after it means the function.
        rest = flat[end + 1 :]
        if any(
            _program_name(rest, rest, start, len(rest)) == name.lower()
            for start in _run_starts(rest)
        ):
            return (
                f"`{name}` is PowerShell's built-in alias for {cmdlet}, and an alias wins over a "
                f"function of the same name, so the function {name} never ran. Give it another "
                "name, and check what the rest of the command already changed before running it "
                "again."
            )
    return None


_STRING_SHOWN_CHARS = 40
# A statement that starts with \", as bash quotes a whole string it prints.
_LEADING_ESCAPED_QUOTE = re.compile(r'(?:^|[;{(\n|]|&&)[ \t]*+\\"')


def _hint_typographic_quote(command: str) -> str | None:
    """Name a typographic quote that ended a string early.

    Agents quote text copied from web pages: ``--quote 'Köln (lateinisch ‚Colonia‘) ...'``
    was cut at ‚, so the program got two arguments, or PowerShell reported a
    ParserError, and nothing said why. Read from the command alone, whatever the
    exit code: the command did not run as written either way.
    """
    if not _common._POWERSHELL:
        return None
    early_end = _powershell_code(command).early_end
    if early_end is None:
        return None
    start, stop = early_end
    single = command[start] == "'"
    kind, name = (_SINGLE_QUOTES, "single") if single else (_DOUBLE_QUOTES, "double")
    typographic = "".join(dict.fromkeys(char for char in command if char in kind[1:]))
    listed = " and ".join(typographic) if len(typographic) <= 2 else ", ".join(typographic)
    plural = len(typographic) > 1
    text = command[start + 1 : stop]
    if len(text) > _STRING_SHOWN_CHARS:
        text = text[: _STRING_SHOWN_CHARS - 3] + "..."
    doubled = " and ".join(char * 2 for char in typographic)
    return (
        f"PowerShell reads {listed} as {name} quote{'s' if plural else ''}, so {command[stop]} "
        f"ended the string {command[start]}{text}{command[stop]} early and the command did not "
        f"run as written. Inside {name} quotes, write {'each of them' if plural else 'it'} "
        f"twice ({doubled}), or pass the text in a here-string: @' on its own line, the text, "
        "then '@ at the start of a line."
    )


def _hint_escaped_quote(
    command: str,
    exit_code: int | None,
    output: str,
    failed_programs: Sequence[str],
    *,
    restricted: bool,
) -> str | None:
    """Name a \\" that ended a double-quoted argument early, whatever the exit code.

    Agents escape quotes in ``python -c "..."`` as bash does. PowerShell ends the
    string at the \\", and the rest of the code becomes more arguments, script
    blocks or commands of their own: a quoted title's ``(English)`` ran as a
    command, and the not-installed hint answered it; a SyntaxError and a
    ScriptBlock error went unexplained when a later statement exited with 0;
    the rest of a Select-String -Pattern became an argument the cmdlet refused;
    and a program such as git failed on a piece of the split argument.
    Only an error the early end explains counts.
    """
    if not _common._POWERSHELL or '\\"' not in command:
        return None
    code = _powershell_code(command)
    window = _scan_window(output)
    missing = _POWERSHELL_NOT_RECOGNIZED.search(window)
    if missing is not None and missing[1].startswith("\\"):
        # A statement written as \"...\" is no string: PowerShell ran the
        # backslash with the string after it as a command.
        for leading in _LEADING_ESCAPED_QUOTE.finditer(code.flat):
            if command.startswith(missing[1][1:21], leading.end()):
                term = missing[1]
                if len(term) > _STRING_SHOWN_CHARS:
                    term = term[: _STRING_SHOWN_CHARS - 3] + "..."
                return (
                    'In PowerShell, \\" does not escape a quote: the statement that starts with '
                    f'\\" ran as a command named `{term}`. To print the string, write it in plain '
                    "double quotes, without the backslashes."
                )
    if code.escaped_end is None:
        return None
    fix = _escaped_quote_fix(restricted)
    quote_hint = f"{_ESCAPED_QUOTE_CAUSE} {fix}"
    if exit_code == 2 and _RG_BACKSLASH_ERROR in window.replace("\r\n", "\n"):
        opening = code.escaped_end - 2
        start = max(code.flat.rfind(mark, 0, opening) for mark in "|;\n") + 1
        if command[opening : code.escaped_end] == '"\\' and _RG_PATTERN_START.fullmatch(
            command[start:opening]
        ):
            return (
                'In PowerShell, \\" does not escape a quote. rg received only a backslash as its '
                "pattern. Put the pattern in single quotes and write the double quotes literally."
            )
    if "ParserError" in window and _INPUT_REDIRECTION.search(window):
        # The leaked Python/regex text, rather than a separate input
        # redirection, contains < before the next quote or statement boundary.
        exposed = re.split(r'[";\r\n]', code.text[code.escaped_end + 1 :], maxsplit=1)[0]
        if "<" in exposed:
            return quote_hint
    if _SCRIPT_BLOCK_ARGUMENT in window:
        return quote_hint
    missing = _POWERSHELL_NOT_RECOGNIZED.search(window)
    if missing is not None and re.search(
        rf"(?<![\w$.-]){re.escape(missing[1])}(?![\w-])", code.text[code.escaped_end :]
    ):
        return (
            f'In PowerShell, \\" does not escape a quote: it ended the string, so `{missing[1]}` '
            f"from inside it ran as a command. {fix}"
        )
    extra = _EXTRA_ARGUMENT.search(window)
    if extra is not None:
        # The argument the cmdlet refused starts with the word after the \".
        argument = extra[1] or extra[2]
        word = _BARE_WORD.match(command, code.escaped_end + 1)
        if word is not None and argument.startswith(word[0]):
            if len(argument) > _STRING_SHOWN_CHARS:
                argument = argument[: _STRING_SHOWN_CHARS - 3] + "..."
            return (
                'In PowerShell, \\" does not escape a quote: it ended the string, so the rest '
                f"became the extra argument `{argument}`. {fix}"
            )
    regex = _REGEX_TRAILING_BACKSLASH.search(window)
    if regex is not None:
        opening = next(start for start, stop in code.double_strings if stop == code.escaped_end)
        # Match the actual failed pattern to the literal prefix before the quote;
        # an unrelated regex error or expanded value proves no quote mistake.
        pattern = command[opening + 1 : code.escaped_end]
        boundary = max(code.flat.rfind(mark, 0, opening) for mark in "|;\n{")
        if (
            pattern == regex[1]
            and (len(pattern) - len(pattern.rstrip("\\"))) % 2 == 1
            and _EXPANDED_VARIABLE.search(pattern) is None
            and "$(" not in pattern
            and _SELECT_STRING_PATTERN.fullmatch(code.flat[boundary + 1 : opening])
        ):
            return quote_hint
    if "SyntaxError" in window and (exit_code or failed_programs):
        return quote_hint
    return _hint_split_argument(command, code, window, failed_programs, fix)


# A \" can split the argument of each double-quoted string; at most this many are
# checked, and a piece longer than this is not looked for in the output.
_SPLIT_STRINGS_CHECKED = 20
_SPLIT_PIECE_CHARS = 1000


def _hint_split_argument(
    command: str, code: _PowerShellCode, window: str, failed_programs: Sequence[str], fix: str
) -> str | None:
    """Name a \\" that split a failed program's argument, as the program reported it.

    ``git grep -n "name = \\"value\\"" -- src`` passes git ``name = \\`` and
    ``value\\`` as separate arguments, and git failed with ``unable to resolve
    revision: value\\``, which names no quote, so an Agent took git grep for
    unreliable; rg reports the cut pattern ``name = \\`` instead. Both pieces
    end in the backslash that was meant as an escape. The program the string
    belongs to must be among the failed programs, and the output must name a
    piece as written, so an echo of the string by a cmdlet, another program's
    failure, or a failure that names no piece does not count.
    """
    if not failed_programs:
        return None
    starts = [0, *(match.end() for match in _RUN_START.finditer(code.flat))]
    closings = dict(code.double_strings)
    openings = {closing: opening for opening, closing in code.double_strings}
    for closing in code.escaped_ends[:_SPLIT_STRINGS_CHECKED]:
        opening = openings[closing]
        start = starts[bisect.bisect_right(starts, opening) - 1]
        program = _program_name(command, code.flat, start, opening)
        if program is None or not _exit_codes(failed_programs, program):
            continue
        cut = command[opening + 1 : closing]
        rest = _argument_at(command, closings, closing + 1)
        if not (_names(window, cut) or _names(window, rest)):
            continue
        shown = re.sub(r"\s+", " ", cut)
        if len(shown) > _STRING_SHOWN_CHARS:
            shown = "..." + shown[3 - _STRING_SHOWN_CHARS :]
        first = re.sub(r"\s+", " ", rest)
        if len(first) > _STRING_SHOWN_CHARS:
            first = first[: _STRING_SHOWN_CHARS - 3] + "..."
        starting = f", starting with `{first}`" if first else ""
        return (
            f'In PowerShell, \\" does not escape a quote: it ended the string `"{shown}"`, so '
            f"the rest reached {program} as separate arguments{starting}. {fix}"
        )
    return None


def _argument_at(command: str, closings: dict[int, int], index: int) -> str:
    """The argument PowerShell builds from the text at *index*, its strings as written.

    A word goes on through the double-quoted strings written directly after it,
    *closings* maps their openings to their closings: ``value\\""`` is
    ``value\\``, and ``q\\"r s"`` is ``q\\r s``.
    """
    parts: list[str] = []
    while index < len(command) and command[index] not in _ARGUMENT_END:
        closing = closings.get(index)
        if closing is not None:
            parts.append(command[index + 1 : closing])
            index = closing + 1
            continue
        word = _BARE_WORD.match(command, index)
        if word is None:
            break
        parts.append(word[0])
        index = word.end()
    return "".join(parts)


def _names(window: str, piece: str) -> bool:
    """Whether *window* holds *piece* as written, not as part of a longer word."""
    if len(piece) > _SPLIT_PIECE_CHARS or re.search(r"\w", piece) is None:
        return False
    return re.search(rf"(?<![\w\\]){re.escape(piece)}(?!\w)", window) is not None


_PYTHON_SOURCE_FLAGS = re.compile(r"[ \t]+(?:(?:-[BEOIPqsuUv]+|-3(?:\.\d+)?)[ \t]+)*-c[ \t]+")
_EXPANDED_VARIABLE = re.compile(r"`[\s\S]|\$(?:\{[\w:]+\}|[\w]+(?::[\w]+)?)")
_SHELL_ASSIGNMENT = re.compile(r"[ \t]*\$(?:\{(\w+)\}|(\w+))[ \t]*=(?!=)")


def _shown_variables(names: Sequence[str]) -> str:
    """The first three of *names* in backticks, each bounded to 40 characters."""
    shown = ", ".join(f"`{name}`" if len(name) <= 40 else f"`{name[:37]}...`" for name in names[:3])
    return f"{shown} and other variables" if len(names) > 3 else shown


def _hint_python_interpolation(command: str, exit_code: int | None) -> str | None:
    """Name variable expansion in a direct double-quoted Python source argument.

    This is a syntax observation, not proof that a branch ran, a variable was
    empty, or interpolation was unintended. Never inspect or rewrite Python
    code; even its single-quoted strings are inside PowerShell's outer quotes.
    """
    if not _common._POWERSHELL or exit_code != 0 or "$" not in command:
        return None
    assignments: dict[str, int] | None = None
    for program, flags, start, stop in _program_strings(command):
        if re.fullmatch(r"(?:pythonw?|py)(?:[\d.]+)?", program) is None:
            continue
        if not _PYTHON_SOURCE_FLAGS.fullmatch(flags):
            continue
        # Passing a value the shell command itself set is intentional evidence
        # of interpolation. A later assignment or an uncalled block is not.
        if assignments is None:
            assignments = {}
            flat = _powershell_code(command).flat
            for left, right in _top_level_statements(flat):
                if assignment := _SHELL_ASSIGNMENT.match(flat, left, right):
                    name = assignment[1] or assignment[2]
                    assignments.setdefault(name.casefold(), right)
        # Scoped variables explicitly name PowerShell state; a whole $code
        # argument deliberately passes that variable's Python source.
        names = list(
            islice(
                dict.fromkeys(
                    match[0]
                    for match in _EXPANDED_VARIABLE.finditer(command, start + 1, stop)
                    if match[0].startswith("$")
                    and ":" not in match[0]
                    and assignments.get(match[0][1:].strip("{}").casefold(), stop) >= start
                ),
                4,
            )
        )
        if not names:
            continue
        if command[start + 1 : stop].strip() in names:
            continue
        return (
            f"PowerShell expands {_shown_variables(names)} inside the double-quoted Python "
            "source before Python runs. If this was meant as literal text, use a single-quoted "
            "here-string. Check any files this command changed before repeating it."
        )
    return None


# The flag before a nested PowerShell's code: -Command or a prefix of it, such as -c.
_COMMAND_FLAG = re.compile(r"(?:^|[ \t])-c(?:o(?:m(?:m(?:a(?:n(?:d)?)?)?)?)?)?[ \t]+\Z", re.I)
# An assignment to the variable before it: = or an operator such as +=.
_ASSIGNMENT = re.compile(r"[ \t]*+[-+*/%]?=(?!=)")
# The variables a pipeline sets for the script block that handles each object.
_PIPELINE_VARIABLES = frozenset({"$_", "$psitem"})
_NESTED_SHELL = re.compile(r"pwsh|powershell", re.I)


def _hint_nested_powershell(command: str) -> str | None:
    """Name the variables this shell expanded in a nested PowerShell's own code.

    ``pwsh -Command "$r = ...; $_.Name"`` passes the code in double quotes, so
    this PowerShell replaces $r and $_ before the inner one starts, which then
    fails on ``= ...`` or ``.Name`` with an error that names no cause, or prints
    nothing. Read from the command alone, whatever the exit code: the code did
    not run as written either way. Only variables the inner code needs for
    itself count, the ones it assigns and $_ or $PSItem after one of its { };
    any other may be this shell's on purpose.
    """
    if not _common._POWERSHELL or "$" not in command or not _NESTED_SHELL.search(command):
        return None
    for program, flags, start, stop in _program_strings(command):
        if program not in ("pwsh", "powershell") or "|" in flags:
            continue
        if not _COMMAND_FLAG.search(flags):
            continue
        block = command.find("{", start + 1, stop)
        names = list(
            islice(
                dict.fromkeys(
                    match[0]
                    for match in _EXPANDED_VARIABLE.finditer(command, start + 1, stop)
                    if match[0].startswith("$")
                    and (
                        _ASSIGNMENT.match(command, match.end(), stop) is not None
                        or (match[0].lower() in _PIPELINE_VARIABLES and 0 <= block < match.start())
                    )
                ),
                4,
            )
        )
        if names:
            return (
                f"PowerShell expands {_shown_variables(names)} inside the double-quoted -Command "
                "code before the inner PowerShell runs, so that code did not run as written. Run "
                "the code directly in this shell, or escape each $ meant for the inner PowerShell "
                "with a backtick."
            )
    return None


# A program reports a wildcard word it was given; at most this many such words are checked.
_NATIVE_GLOB_WORDS = 20
_PROGRAM_PATH_ERROR = re.compile(
    r"^([\w.-]{1,80}): ([^\r\n]{1,400}?): [^\r\n]{0,400}\(os error \d+\)\r?$", re.M
)
# PowerShell's own file commands, which expand a wildcard themselves.
_EXPANDING_COMMAND = re.compile(
    r"(?:get|set|add|clear|copy|move|remove|rename|test|resolve|select|import|export|join|split)-[a-z]+"
    r"|cat|cd|copy|cp|del|dir|erase|gc|gci|gi|ls|move|mv|ren|ri|rm|rmdir|rvpa|sls|type"
)


def _rg_glob_hint(word: str) -> str:
    # Suggest a filter only for a simple filename glob under a literal directory.
    # More complex paths can change meaning in rg or when quoted in PowerShell.
    folder, pattern = ntpath.split(word)
    folder = folder or "."
    # A name without a dot, such as test*, can match folders, which -g would not search.
    if not re.fullmatch(r"[\w./:\\-]+", folder) or not re.fullmatch(
        r"(?=[^.]*\.)[\w.*?][\w.*?-]*", pattern
    ):
        return ""
    return (
        f"For files directly in `{folder}`, use `--max-depth 1 -g '{pattern}'` "
        f"with `'{folder}'` as the search path. "
    )


def program_path_errors(output: str) -> frozenset[tuple[str, str]]:
    """Each (program, path) of the ``<program>: <path>: ... (os error N)`` lines in *output*."""
    if "(os error " not in output:
        return frozenset()
    return frozenset(
        (error[1].casefold().removesuffix(".exe"), error[2])
        for error in _PROGRAM_PATH_ERROR.finditer(output)
    )


_SUPPRESSED_RG = re.compile(r"(?<![\w>&])[2*]>[ \t]*+\$null\b|--no-messages\b", re.IGNORECASE)
_PS_TOKEN = re.compile(r"'(?:''|[^'])*'|\"(?:`\"|[^\"])*\"|\S+")
_RG_PATTERN_OPTS = frozenset({"-e", "--regexp", "-f", "--file"})
_RG_VALUE_OPTS = frozenset(
    {
        "-A",
        "-B",
        "-C",
        "-E",
        "-g",
        "-j",
        "-m",
        "-M",
        "-r",
        "-t",
        "-T",
        "--after-context",
        "--before-context",
        "--color",
        "--colors",
        "--context",
        "--context-separator",
        "--encoding",
        "--engine",
        "--field-context-separator",
        "--field-match-separator",
        "--glob",
        "--iglob",
        "--ignore-file",
        "--max-columns",
        "--max-count",
        "--max-depth",
        "--max-filesize",
        "--path-separator",
        "--pre",
        "--pre-glob",
        "--replace",
        "--sort",
        "--sortr",
        "--threads",
        "--type",
        "--type-add",
        "--type-clear",
        "--type-not",
    }
)


def _rg_has_pattern_before(command: str, starts: Sequence[int], pos: int) -> bool:
    idx = bisect.bisect_right(starts, pos) - 1
    if idx < 0:
        return False
    tokens = _PS_TOKEN.findall(command[starts[idx] : pos])
    if tokens and tokens[0] == "&":
        tokens = tokens[1:]
    if not tokens:
        return False
    has_pattern = False
    end_of_opts = False
    skip_next = False
    for token in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if not end_of_opts:
            if token == "--":
                end_of_opts = True
                continue
            if token in _RG_PATTERN_OPTS:
                has_pattern = True
                skip_next = True
                continue
            if token.startswith(("--regexp=", "--file=")) or (
                len(token) > 2 and token[:2] in ("-e", "-f")
            ):
                has_pattern = True
                continue
            if token in _RG_VALUE_OPTS:
                skip_next = True
                continue
            if token.startswith("-"):
                continue
        has_pattern = True
    return has_pattern and not skip_next


def _hint_native_glob(
    failure: _Failure,
    *,
    exit_code: int | None = None,
    failed_programs: Sequence[str] = (),
) -> str | None:
    """Name the wildcard PowerShell passed to a program unexpanded.

    Bash expands ``minidb/*.py`` before the program starts; PowerShell expands
    wildcards only for its own cmdlets, so ``python -m py_compile minidb/*.py``
    failed with ``[Errno 22] Invalid argument: 'minidb/*.py'``. A program that
    reports the word as written was given it; a cmdlet reports the resolved path.
    Quoted text was meant for the program as written, such as the regular
    expression ``"Melting point : .*"``, and git matches pathspecs itself. A word
    without a path mark, such as ``test*``, counts only when the program's own
    ``(os error N)`` line names it. When ``2>$null`` or ``--no-messages`` hid
    ``rg``'s error line after exit code 2, an unquoted ``dir/*.ext`` path
    argument still identifies the unexpanded wildcard.
    """
    command, output = failure.command, failure.output
    if not _common._POWERSHELL or "ParserError" in output or "did not match any file" in output:
        return None
    # Behind a successful exit, the path must occur in the failing child's
    # own path diagnostic and be an argument to that program. Another stage
    # can print arbitrary paths, including lines read from a log or source file.
    path_errors = failure.path_errors
    suppressed_rg = bool(
        _SUPPRESSED_RG.search(command)
        and ("2" in _exit_codes(failed_programs, "rg") if failed_programs else exit_code == 2)
    )
    if failed_programs:
        path_errors = frozenset(
            error for error in path_errors if _exit_codes(failed_programs, error[0])
        )
        if not path_errors and not suppressed_rg:
            return None
    code = _powershell_code(command)
    starts = _run_starts(code.flat)
    words: dict[str, tuple[str | None, bool]] = {}
    # Strings, here-strings and comments are blanked: no word comes from inside them.
    for match in _COMMAND_WORD.finditer(code.text):
        word = match[0]
        if "*" in word and not word.startswith("-"):
            program = _element_program(command, code.flat, starts, match.start())
            if program is not None and _EXPANDING_COMMAND.fullmatch(program):
                continue
            own_error = (program, word) in path_errors
            rg_suppressed_path = bool(
                suppressed_rg
                and program == "rg"
                and ("/" in word or "\\" in word)
                and _rg_glob_hint(word)
                and _rg_has_pattern_before(command, starts, match.start())
            )
            if (
                not own_error
                and not rg_suppressed_path
                and (failed_programs or not any(mark in word for mark in "/\\."))
            ):
                continue
            words[word] = (program, rg_suppressed_path)
            if len(words) == _NATIVE_GLOB_WORDS:
                break
    for word, (program, rg_suppressed_path) in words.items():
        if (
            rg_suppressed_path
            or (program, word) in path_errors
            or re.search(rf"(?:^|[\s'\"`]){re.escape(word)}(?=[\s'\"`:,]|$)", output, re.M)
        ):
            # A nested (Get-ChildItem ...).FullName can be refused as a computed path.
            example = _rg_glob_hint(word) if program == "rg" else ""
            return (
                f"PowerShell passes `{word}` to programs as written, without expanding the "
                f"wildcard. {example}For an exact list, run `Get-ChildItem` separately and pass "
                "the matching paths explicitly."
            )
    return None


def _hint_dev_null(failure: _Failure) -> str | None:
    if not _common._POWERSHELL or not _DEV_NULL.search(failure.command):
        return None
    output = failure.output
    if _DEV_NULL_RESOLVED.search(output) or _DEV_NULL_MISSING.search(output):
        return _DEV_NULL_HINT
    return None
