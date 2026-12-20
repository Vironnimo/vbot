"""PowerShell's bootstrap for one command: the command as written, in a plain-text console.

The shell Tool runs every Windows command in its own ``pwsh -NoProfile
-NonInteractive -Command <bootstrap>`` on pipes, without a terminal:
``Read-Host``, ``Get-Credential`` and confirmation prompts fail at once instead
of waiting. ``powershell_bootstrap`` sets up the console and the cached host
assembly. The shared ``_powershell_runner.ps1`` reads one request until stdin ends
(``powershell_request``): the command, its workdir and the call's layer of the
environment. It applies the request and runs the command as written; the
command itself finds its input at its end. Because the request comes last, a
shell can be started before its command is known and serve it at once
(``_command_launch``); a shell serves one command and exits with it. The
bootstrap prints nothing of its own: the output is the command's.

Request. ASCII lines: the request's not-run code (below) in nine decimal
digits, then each field as Base64 of its UTF-8 text: the workdir, the command,
the call's protected folders (one per line; Guards below),
one line per environment change (the name, then a space and the value; the name
alone removes the variable), and a final terminator. The command launcher sends
the name of a per-request Windows event as that terminator. After applying the
complete request and before parsing the command, the bootstrap signals the event.
Standalone input uses ``.`` without a receipt. PowerShell hands stdin to
the command as ``$input`` lines, and its own reader holds the input: a direct
read of the console input stream races with it, ``$input`` does not. A trailing
empty line does not reach ``$input``, which the terminator makes harmless.

Workdir. The bootstrap sets PowerShell's location and the process's current
directory, which native programs and .NET methods use. A shell started in its
workdir skips both. A shell started ahead of its command first undoes its move
to where it waited, so the command finds the location history and drive
locations of a shell started in its workdir: ``cd -`` returns to the location
PowerShell opened at, and the drive where the shell waited is at its root.

Nothing ran. vBot draws a random code for each request (``PowerShellRequest``).
A request the bootstrap cannot read ends the shell with that code, a workdir it
cannot enter with the next code, an initially restricted language mode with
the second offset, and a failed guard import with the third. The bootstrap
exits before the command runs and without output in each case.
The shell Tool reports these as a failure of the call, not as the
command's result (``CommandReport.not_run``). The command cannot know the code:
it travels only in the request, which the bootstrap has read from stdin before
the command runs, and in bootstrap variables removed by then. A coincidental
match is possible: the base is drawn from almost 900 million values. A fixed
code was no proof: a command that
ran, printed nothing and exited with it read as one that never ran (shell
review 2026-10-13). A request too short to carry its code ends the shell with
``REQUEST_UNREADABLE_EXIT_CODE``. Without a receipt, only the request-specific
codes can identify a refusal. With a receipt, an unsignalled event proves
the bootstrap never reached the command, even if PowerShell exited with zero.
A signalled event makes every code the command's own, including a coincidental match.
SSH uses a request-specific stdout frame for acceptance or refusal because the
server and target cannot share a Windows event and POSIX returns only eight exit bits.

Console encodings. Native programs write and read bytes in the console's code
pages, which default to a legacy OEM page that cannot represent most non-ASCII
text, and PowerShell decodes the output it captures from native programs with
the same page. Both pages are set to UTF-8 before the command runs; vBot decodes
the output as UTF-8.

Plain output. PowerShell colors its formatting and errors with ANSI escape
sequences even on a pipe; the setup renders them as plain text. On a pipe it
also formats tables and lists for a 120-column host and cuts longer rows with
an ellipsis; the setup widens the host buffer to 200 columns, so a formatted row
keeps up to 199 characters.

The final Out-Default and named invocations of the built-in Out-Host and
Out-Default observe the engine's error-stream marker on ErrorRecord objects
while preserving PowerShell's own formatter and native byte paths.
An observed record signals a separate local event or request-specific SSH frame
immediately. A complete observation without such a record signals clean at the
end. An interrupted observation or another formatter that could already have
rendered a diagnostic leaves the absence of a record unconfirmed. Native stderr,
text, and records that remain in a catch or redirection supply no error evidence.

English messages. PowerShell's own messages follow the Windows display language.
The setup switches them to en-US, so Agents and the failure hints read one
wording. Numbers and dates keep the user's regional format, as in the user's
own shell; native programs keep the user's settings. ``powershell_culture``
says which format that is, for the shell Tool's description.

Parsing after the setup. The command arrives as data and is parsed after the
setup by PowerShell's own parser: ``using`` statements, ``#requires``, a
``param`` block and named blocks keep their meaning, a syntax error is reported
as PowerShell's own ParserError in English, and nothing runs. Incomplete input,
such as a trailing backtick or an unclosed string, is reported the same way,
where ``pwsh -Command`` exits with 1 without a word. So is an assignment to a
read-only or constant variable such as ``$home``, which PowerShell reports only
where it runs, going on with the variable's old value (user decision 2026-10-29).

Guards (user decisions 2026-11-16). PowerShell turns an empty value into
another target without a word: ``"$unset/*"`` is ``C:\\*``, ``Set-Location ''``
goes to the user's profile, ``Get-ChildItem $null`` lists the current directory,
and a command goes on in its old directory after a ``cd`` that failed. Agents
reach these through habits from bash, such as ``NAME=value`` or ``$TMPDIR``.
Two guards stand against them, compiled with the host (``_powershell_host.py``).
Before the run, a command that reads a variable it never assigns and the
runspace does not have is refused like a syntax error, with the message of
PowerShell's strict mode (``VBotUnassignedVariables``). A variable counts as
assigned when the command writes it anywhere: an assignment, ``++``, a loop or
parameter name, ``[ref]``, or a ``-...Variable`` parameter with a literal name.
A command that can create variables the text does not show is not checked: dot
sourcing, ``Invoke-Expression``, ``Import-Module``, ``Set-Variable``,
``New-Variable``, ``using``, the ``Variable:`` drive and ``PSVariable``.
An external script called by name or through a computed target can assign
globals. Reads after its pipeline in the same statement sequence are exempt.
While it runs, the guarded cmdlets are subclasses of PowerShell's own, imported
after Management and Utility so that they and their aliases resolve first.
``Remove-Item`` and ``Move-Item`` refuse a protected folder, a folder that
contains one, and everything directly in either at once (``folder\\*`` without
``-Include`` or ``-Filter``); files and subfolders named singly pass, and so
does ``-WhatIf``. Protected are every drive root, the user's profile, Documents,
Desktop, Downloads, both AppData folders, ProgramData, Program Files and
Windows, and the request's folders: vBot's data directory and the roots of
Projects and Workspaces. ``Set-Location``, ``Push-Location`` and
``Get-ChildItem`` refuse an explicitly passed empty path with PowerShell's own
binding message, and the first two end the command with PowerShell's own error
when the location change fails, unless the command passed ``-ErrorAction``
or changed ``$ErrorActionPreference``. A refusal ends the command as ``throw``
does: ``try``/``catch`` catches it. A direct binding error in either guarded location
cmdlet keeps its original exception and stops the script under the default
error preference. Pipeline binding uses the cmdlet's error action.

Failed ``Set-Content``, ``Copy-Item``, ``Out-File`` and file redirections
stop the script by default (user decision 2026-12-20). A failed write must
not leave the next statement running an old file. The host preserves explicit
error handling and immediate pipeline status checks. Redirection covers
PowerShell opening a native program's output file too. The guard does not
undo earlier effects or cover a native program's own file operations, .NET
calls or module-qualified cmdlets.

Running. The command's text runs unchanged as its own script in a fresh
runspace, in its global scope, as in ``pwsh -Command``:
``$MyInvocation``, error positions and ``Set-PSDebug`` traces show the command's
own lines and no line of the bootstrap. Its host delegates the console's UI
and native console state to the original ConsoleHost. A nested prompt evaluates
the command's prompt once and returns at the input's known EOF. The
runner's separate runspace stays able to report the result when the command
changes its own language mode; an initially restricted mode runs no command.

Exit status. ``pwsh -Command`` exits with 1 whenever the last statement failed,
so a native program's own exit code is lost. The success the command's last
statement left (``$?``) gives 0 or 1, and a native program's or a script's exit
code takes its place when that
program decided it: it ran as the command's last statement, or as the last
statement of the function, script block or script the last statement called,
as bash reports a function's status. vBot judges what ran, not the text: a
program that never ran changes nothing, and an error recorded after the program
leaves the status to ``$?``. A program's own NativeCommandExitException is part
of that exit, not an unrelated failure. Where the runtime cannot show the
relationship, vBot keeps plain pwsh's status: for example a ``switch`` clause,
``ForEach-Object``'s script block, ``Invoke-Expression``, a loop the program does
not end, or an already resolved ExternalScriptInfo invoked without command
lookup. An ``exit`` in the command and ``$Host.SetShouldExit`` retain their
codes. PowerShell ignores ``exit`` inside ``clean``; a clean block with no
executed status-changing statement keeps the preceding status.

Output. The command's output and its errors go to PowerShell's Out-Default as
one pipeline (``2>&1``), as ``pwsh -Command`` merges them, so an error shows
between the rows the formatter printed before it and those after it. Native
programs' stderr is not captured by that merge and passes as bytes. A clean
block runs after Out-Default ended, so its output and errors are dropped, as in
plain pwsh. As in ``pwsh -Command``, an ``exit`` in the command discards
objects the table formatter still holds.

Like a new shell. The command sees none of the bootstrap's variables or
functions, and ``$Error`` is empty when it starts. Its call stack contains only
its own frames. What still shows the runner: ``Get-Runspace`` lists the outer
runner's runspace, the host delegates to that runspace, transcript headers name
the process's bootstrap, ``$MyInvocation.PipelineLength`` counts the reader
after Out-Default (and an empty input stage for scripts that reference $input),
``$ExecutionContext.InvokeCommand.PostCommandLookupAction`` holds its hook, and
``$input.Reset()`` succeeds where plain pwsh's console input refuses it.
"""

from __future__ import annotations

import base64
import functools
import re
import secrets
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from core.tools import _powershell_host
from core.tools._command_types import NotRunReason

# Without a byte order mark: a console encoding with one would write it first.
UTF8_CONSOLE_STATEMENT = (
    "[Console]::OutputEncoding = [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)"
)
# Messages in English; numbers, dates and parsing keep the user's culture. New
# threads, such as ForEach-Object -Parallel runspaces, take the default.
UI_CULTURE_STATEMENT = (
    "[cultureinfo]::CurrentUICulture = [cultureinfo]::DefaultThreadCurrentUICulture = 'en-US'"
)
# PowerShell's formatting and errors without ANSI escape sequences (PowerShell 7.2+).
PLAIN_TEXT_STATEMENT = "if ($PSStyle) { $PSStyle.OutputRendering = 'PlainText' }"
# Formatted rows keep up to this many characters less one. A host whose buffer
# cannot be resized keeps its width; $Error is cleared before the command runs.
OUTPUT_COLUMNS = 200
OUTPUT_WIDTH_STATEMENT = (
    f"& {{ try {{ $ui = $Host.UI.RawUI; if ($ui.BufferSize.Width -lt {OUTPUT_COLUMNS}) {{ "
    "$ui.BufferSize = [System.Management.Automation.Host.Size]::new("
    f"{OUTPUT_COLUMNS}, $ui.BufferSize.Height) }} }} catch {{}} }}"
)
SETUP_STATEMENT = "; ".join(
    (UTF8_CONSOLE_STATEMENT, UI_CULTURE_STATEMENT, PLAIN_TEXT_STATEMENT, OUTPUT_WIDTH_STATEMENT)
)
# The bootstrap's exit code for a request too short to carry its not-run code:
# "VB" in the high bytes. A command can exit with it too, so it proves nothing.
REQUEST_UNREADABLE_EXIT_CODE = 0x56420001
# A request's not-run code and its three offsets have nine decimal digits.
_NOT_RUN_CODE_FIRST = 100_000_000
_NOT_RUN_CODES = 899_999_997
LANGUAGE_MODE_STATEMENT = r"""if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') {
    $__vbotRequest = @($input)
    if ($__vbotRequest.Count -and $__vbotRequest[0] -match '^[0-9]{9}$') {
        if ($__vbotSshFrame) { Write-Output ($__vbotSshFrame + '2') }
        exit ([int]$__vbotRequest[0] + 2)
    }
    if ($__vbotSshFrame) { Write-Output ($__vbotSshFrame + '0') }
    exit {unreadable}
}
"""
_RUNNER_PATH = Path(__file__).with_name("_powershell_runner.ps1")
_QUOTE = re.compile("(['‘’‚‛])")


def powershell_literal(text: str) -> str:
    """Return *text* as a single-quoted PowerShell string that keeps it as data."""
    return f"'{_escaped(text)}'"


def _escaped(text: str) -> str:
    """Return *text* escaped for a single-quoted PowerShell string."""
    # PowerShell also treats typographic single quotes as quotes; a doubled one is literal.
    return _QUOTE.sub(r"\1\1", text)


def powershell_bootstrap(cache_dir: Path | None = None) -> str:
    """Prepare one shell, reusing a host compiled for its exact PowerShell runtime.

    The cache belongs to the server's user, resolved before command environment
    changes. The bootstrap stays identical across calls so warm shells can serve
    them. An explicit directory isolates probes and tests.
    """
    if cache_dir is None:
        cache_dir = _powershell_host.cache_directory(Path.home())
    return (
        LANGUAGE_MODE_STATEMENT.replace("{unreadable}", str(REQUEST_UNREADABLE_EXIT_CODE))
        + f"{SETUP_STATEMENT}\n"
        + _powershell_host.host_statement(
            powershell_literal(str(cache_dir.absolute())),
            powershell_literal(str(_powershell_host.HOST_SOURCE_PATH)),
        )
        # Use the same -Command invocation under script execution policies.
        # Keep the source out of the size-limited Windows command line, and
        # pass its stdin enumerator through so a warm shell can prepare before EOF.
        + ". ([scriptblock]::Create([IO.File]::ReadAllText("
        f"{powershell_literal(str(_RUNNER_PATH))}))) $input {REQUEST_UNREADABLE_EXIT_CODE}"
    )


@functools.cache
def _remote_bootstrap_line() -> bytes:
    bootstrap = (
        LANGUAGE_MODE_STATEMENT.replace("{unreadable}", str(REQUEST_UNREADABLE_EXIT_CODE))
        + f"{SETUP_STATEMENT}\n"
        + _powershell_host.in_memory_host_statement()
        + ". {\n"
        + _RUNNER_PATH.read_text(encoding="utf-8")
        + f"}} $input {REQUEST_UNREADABLE_EXIT_CODE}"
    )
    return base64.b64encode(bootstrap.encode("utf-8")) + b"\n"


def remote_powershell_command(
    command: str, workdir: str, protected: str
) -> tuple[str, PowerShellRequest]:
    """Select installed PowerShell 7 or Windows PowerShell before a single guarded launch.

    Only stdin carries the vBot bootstrap, compiled into its PowerShell
    process. The transport has no local Windows event on the execution target.
    EOF ends the request before the command starts, with no replay on disconnect.
    """
    # The local SSH process can report only eight exit bits on POSIX. The
    # first frame distinguishes confirmed bootstrap refusals from program exits.
    prefix = "VBOT-SSH-" + secrets.token_hex(16) + "-"
    language_check = (
        "$ProgressPreference = 'SilentlyContinue'; "
        "if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') { "
        f"Write-Output '{prefix}2'; exit 1 }}; "
    )
    invoke = (
        language_check
        + f"$__vbotSshFrame = '{prefix}'; "
        + "$__vbotLines = @($input); "
        + f"if ($__vbotLines.Count -lt 2) {{ Write-Output '{prefix}0'; exit 1 }}; "
        "$__vbotScript = [Text.Encoding]::UTF8.GetString("
        "[Convert]::FromBase64String($__vbotLines[0])); "
        "$__vbotLines[1..($__vbotLines.Length-1)] | "
        "& ([scriptblock]::Create($__vbotScript))"
    )
    encoded = base64.b64encode(invoke.encode("utf-16-le")).decode("ascii")
    # Starting the executable directly also keeps stdin and the raw output
    # streams out of Windows PowerShell's native pipeline transcoding.
    select = (
        language_check
        # A miss otherwise scans every installed module even with CommandType
        # Application. Only the selector gets this setting, never the command.
        + "$PSModuleAutoLoadingPreference = 'None'; "
        "$__vbotPwsh = Get-Command pwsh.exe -CommandType Application -TotalCount 1 "
        "-ErrorAction SilentlyContinue\n"
        "$__vbotExe = if ($__vbotPwsh) { $__vbotPwsh.Source } else { "
        "[Diagnostics.Process]::GetCurrentProcess().MainModule.FileName }\n"
        "$__vbotStart = [Diagnostics.ProcessStartInfo]::new()\n"
        "$__vbotStart.UseShellExecute = $false\n"
        "$__vbotStart.FileName = $__vbotExe\n"
        "$__vbotStart.WorkingDirectory = $PWD.ProviderPath\n"
        "$__vbotStart.Arguments = '-NoProfile -NonInteractive -OutputFormat Text "
        f"-EncodedCommand {encoded}'\n"
        "$__vbotProcess = [Diagnostics.Process]::Start($__vbotStart)\n"
        "try { $__vbotProcess.WaitForExit(); exit $__vbotProcess.ExitCode } "
        "finally { $__vbotProcess.Dispose() }"
    )
    request = powershell_request(command, workdir, {}, (protected,))
    data = _remote_bootstrap_line() + request.data
    return select, PowerShellRequest(data, request.not_run_codes, ssh_prefix=prefix.encode("ascii"))


@dataclass(frozen=True, slots=True)
class PowerShellRequest:
    """What ``powershell_bootstrap`` reads from stdin, and how it says it ran nothing."""

    data: bytes
    # The exit codes the bootstrap ends with, without output, when it runs nothing
    # of the command, and why (``CommandManager.launch``). Drawn for this request.
    not_run_codes: Mapping[int, NotRunReason]
    # SSH has no access to the server's kernel receipt event.
    ssh_prefix: bytes | None = None

    def with_receipt(self, name: str) -> bytes:
        """Require the bootstrap to signal *name* before processing the command."""
        if not self.data.endswith(b"\n.\n"):
            raise ValueError("PowerShell request lacks its terminator")
        return self.data[:-2] + b"@" + name.encode("ascii") + b"\n"


def powershell_request(
    command: str,
    workdir: str,
    changes: Mapping[str, str | None],
    protected: Iterable[str] = (),
) -> PowerShellRequest:
    """Return the request ``powershell_bootstrap`` reads: run *command* in *workdir*.

    *changes* is the call's layer of the environment over the shell's start
    environment: a value sets the variable, None removes it. *protected* are
    folders the command's ``Remove-Item`` and ``Move-Item`` leave in place, in
    addition to those the bootstrap knows itself (Guards).
    """
    code = _NOT_RUN_CODE_FIRST + secrets.randbelow(_NOT_RUN_CODES)
    folders = "".join(f"{folder}\n" for folder in protected)
    lines = [str(code), _base64(workdir), _base64(command), _base64(folders or "\n")]
    for name, value in changes.items():
        lines.append(_base64(name) if value is None else f"{_base64(name)} {_base64(value)}")
    lines.append(".")
    return PowerShellRequest(
        "\n".join(lines).encode("ascii") + b"\n",
        {
            code: "request_unreadable",
            code + 1: "workdir_unavailable",
            code + 2: "language_mode_unavailable",
            code + 3: "guards_unavailable",
        },
    )


def _base64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@dataclass(frozen=True, slots=True)
class PowerShellCulture:
    """The format PowerShell prints and parses numbers and dates in for this user."""

    # Such as de-DE; empty for the invariant culture.
    name: str
    # 3.14 as PowerShell prints it, such as 3,14.
    number: str
    # 13 October 2026 as PowerShell's short date, such as 13.10.2026.
    date: str


@functools.cache
def powershell_culture() -> PowerShellCulture | None:
    """Return the culture of every PowerShell the shell Tool starts; None when unknown.

    pwsh takes it from the user's Windows regional format, with the changes the
    user made to it (``CultureInfo.UseUserOverride``), and the bootstrap leaves
    it alone. Windows reports the same for the user's default locale, so it is
    read here without starting a shell, once per process.
    """
    if sys.platform != "win32":
        return None
    try:
        return _windows_culture()
    except OSError:
        return None


# Windows NLS: LOCALE_SDECIMAL, DATE_SHORTDATE and LOCALE_NAME_MAX_LENGTH.
_DECIMAL_SEPARATOR = 0x0E
_SHORT_DATE = 0x01
_LOCALE_NAME_LENGTH = 85


def _windows_culture() -> PowerShellCulture | None:
    import ctypes
    from ctypes import wintypes

    class SystemTime(ctypes.Structure):
        _fields_ = [
            (field, wintypes.WORD)
            for field in ("year", "month", "weekday", "day", "hour", "minute", "second", "ms")
        ]

    # Windows-only ctypes members, typed loosely so other platforms type-check.
    kernel32 = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
    kernel32.GetUserDefaultLocaleName.argtypes = (wintypes.LPWSTR, ctypes.c_int)
    kernel32.GetLocaleInfoEx.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.c_int,
    )
    kernel32.GetDateFormatEx.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(SystemTime),
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.LPCWSTR,
    )
    text = ctypes.create_unicode_buffer(_LOCALE_NAME_LENGTH)
    if not kernel32.GetUserDefaultLocaleName(text, len(text)):
        return None
    name = text.value
    # None names the user's default locale, with the user's changes to it.
    if not kernel32.GetLocaleInfoEx(None, _DECIMAL_SEPARATOR, text, len(text)):
        return None
    number = f"3{text.value}14"
    day = SystemTime(2026, 10, 2, 13, 0, 0, 0, 0)
    if not kernel32.GetDateFormatEx(
        None, _SHORT_DATE, ctypes.byref(day), None, text, len(text), None
    ):
        return None
    return PowerShellCulture(name, number, text.value)


__all__ = [
    "OUTPUT_COLUMNS",
    "OUTPUT_WIDTH_STATEMENT",
    "PLAIN_TEXT_STATEMENT",
    "REQUEST_UNREADABLE_EXIT_CODE",
    "SETUP_STATEMENT",
    "UI_CULTURE_STATEMENT",
    "UTF8_CONSOLE_STATEMENT",
    "PowerShellCulture",
    "PowerShellRequest",
    "powershell_bootstrap",
    "powershell_culture",
    "powershell_literal",
    "powershell_request",
]
