"""How shell commands are described to Agents: results, deliveries and their statuses.

The shell Tool and ``background_tasks`` describe a ``CommandReport`` the same
way: the ended result with its output, exit code and the facts the exit code
hides, a running command's newest output, why vBot stopped it, why the shell ran
nothing of it, the processes it left running and the exact call that stops them.
A command that outlives its call delivers its result as a new message
(``format_command_delivery``); ``background_command_statuses`` folds stored
results and deliveries into the status of each background command.

Texts name another Tool only when *names* (``ToolNames``) says so; a delivery
outlives its call and gets a snapshot of the Tools named at the command's start.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path, PurePath

from core.permissions import PermissionBoundary
from core.tools._background_tasks_arguments import BACKGROUND_TASKS_TOOL_NAME
from core.tools.command_manager import (
    CommandReport,
    NotRunReason,
    StopReason,
)
from core.tools.model_names import BASH_TOOL_NAME
from core.tools.process_tree import RunningProcess
from core.tools.shell_hints import (
    HINT_TOOL_NAMES,
    annotate_failure,
    ended_jobs_hint,
    reads_failed_status,
    without_closed_pipes,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
)
from core.utils.file_status import is_dir_strict
from core.utils.paths import model_path

from ._shell_hint_pipeline import reported_powershell_error_hint
from ._shell_hint_programs import rg_replace_hint
from ._shell_output import (
    COMMAND_LOG_READ,
    command_output_text,
    holding_stage,
    lost_output,
    output_location,
    programmatic_output,
    running_output_note,
    running_output_text,
)
from ._shell_status import (
    COMMAND_STATUS_NOTE_MARKER,
    COMMAND_STATUS_TOOL_NAMES,
    background_command_statuses,
)

SHELL_TOOL_NAME = BASH_TOOL_NAME
TERMINAL_TOOL_NAME = "terminal"
# Whether a text may name the Tool of a registry name.
ToolNames = Callable[[str], bool]
# Their exact calls work without loading them first, so they are named whenever
# the Agent can call them, also as On-demand Tools it has not loaded.
_CALLABLE_TOOLS = frozenset({BACKGROUND_TASKS_TOOL_NAME, TERMINAL_TOOL_NAME})
# A delivery shows the command up to this many characters.
_DELIVERY_COMMAND_CHARS = 1_000
RUN_AGAIN = "Run the command again; if it fails the same way, tell the user."
_POWERSHELL_ERROR = (
    "PowerShell emitted an error despite exit code 0. Check which steps completed before retrying."
)
# Nonzero exits that are an answer: no match, a revision that is no ancestor, and
# robocopy's bit flags below 8 (files copied, extra or mismatched).
_NORMAL_ANSWER = re.compile(
    r"(?:rg|grep)(?:\.exe)? exited with code 1"
    r"|git(?:\.exe)? exited with code 1 \(merge-base --is-ancestor\)"
    r"|robocopy(?:\.exe)? exited with code [1-7]",
    re.IGNORECASE,
)
# No match and files that differ, unless the program printed that it could not read
# a file: findstr and ``git diff --no-index`` exit with 1 for both.
_AMBIGUOUS_ANSWER = re.compile(
    r"findstr(?:\.exe)? exited with code 1|git(?:\.exe)? exited with code 1 \(diff\)",
    re.IGNORECASE,
)
_UNREADABLE_FILE = re.compile(r"FINDSTR: |error: Could not access ")
# Errors sent anywhere but the output: the result cannot show why a program failed.
_ERRORS_ELSEWHERE = re.compile(r"[2*]>(?!&1)")


# Tools a text may name


def named_tools(context: ToolContext) -> ToolNames:
    """The Tools a text of this call may name.

    ``background_tasks`` and ``terminal`` are named when the Agent can call
    them (``ToolContext.can_call``), every other Tool when it is offered.
    """

    def names(tool: str) -> bool:
        if tool in _CALLABLE_TOOLS:
            return context.can_call(tool)
        return context.offers(tool)

    return names


def delivery_names(names: ToolNames) -> ToolNames:
    """A snapshot of *names* for a delivery, which outlives the call."""
    return frozenset(
        tool for tool in (*HINT_TOOL_NAMES, BACKGROUND_TASKS_TOOL_NAME) if names(tool)
    ).__contains__


def _names_nothing(_tool: str) -> bool:
    return False


# Fragments


def duration(seconds: float) -> str:
    """A duration in words: ``45 seconds``, ``14 minutes 5 seconds``, ``1 hour 2 minutes``."""
    total = max(0, round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [
        f"{count} {unit}{'' if count == 1 else 's'}"
        for count, unit in ((hours, "hour"), (minutes, "minute"))
        if count
    ]
    if secs or not parts:
        parts.append(f"{secs} second{'' if secs == 1 else 's'}")
    return " ".join(parts)


# A running command silent this long says so: a command stuck after its last
# line read like one making progress, and Agents checked it again and again
# (Swarm run 2026-10-20). Builds and test runs print at least every few
# minutes; a server or watcher is quiet by nature, which the fact alone leaves
# to the Agent's judgment.
COMMAND_SILENCE_NOTED_SECONDS = 300.0


def silence_note(report: CommandReport) -> str:
    """How long a running command has printed nothing, as a sentence after a
    space, from ``COMMAND_SILENCE_NOTED_SECONDS`` on; empty before, after the end
    and behind a stage that holds the output, which explains the silence."""
    silent = report.silent_seconds
    if (
        report.ended
        or silent < COMMAND_SILENCE_NOTED_SECONDS
        or holding_stage(report.command) is not None
    ):
        return ""
    minutes = int(silent // 60)
    if report.transcript.total_lines:
        return f" It has printed no new output for {minutes} minutes."
    return f" It has printed nothing for {minutes} minutes."


def stop_call(command_id: str) -> str:
    """The complete ``background_tasks`` call that stops a command."""
    arguments = {"action": "stop", "id": command_id}
    return f"{BACKGROUND_TASKS_TOOL_NAME} {json.dumps(arguments)}"


def stop_action(report: CommandReport, names: ToolNames, target: str = "it") -> str:
    """An action that stops this command through vBot's tracked process tree."""
    if names(BACKGROUND_TASKS_TOOL_NAME):
        return f"stop {target} with {stop_call(report.command_id)}"
    return f"ask the user to stop {report.command_id} in the chat's activity panel"


def process_text(process: RunningProcess) -> str:
    return f"{process.name} (pid {process.pid})"


def processes_text(processes: Sequence[RunningProcess]) -> str:
    return ", ".join(process_text(process) for process in processes)


def leftovers_stop(report: CommandReport, names: ToolNames) -> str:
    action = stop_action(report, names, "them")
    return f"{action[0].upper()}{action[1:]} when they are no longer needed."


_RESTART_OUTCOME = "The command's outcome is unknown; inspect its effects before repeating it."
_STOP_TEXTS: dict[StopReason, str] = {
    # Read by the Session that ran it; _STOP_TEXTS_ABOVE speaks to Agents above it.
    "agent": "you stopped it.",
    "parent": "your Parent Agent or an Agent above it stopped it.",
    "user": "the user stopped it.",
    "run_cancelled": "the turn that started it was cancelled.",
    "shutdown": "vBot shut down.",
    "server_restart": f"vBot stopped unexpectedly. {_RESTART_OUTCOME}",
    "supervisor_error": "vBot lost track of the command. Check its effects before repeating it.",
    # Read by the Session that ran it and by Agents above it.
    "scope": "it was stopped together with all other work of the Session that ran it.",
}
# Read by an Agent above the Sub-Agent whose Session ran the command. The record
# keeps only "parent", not which of the Agents above that Sub-Agent stopped it.
_STOP_TEXTS_ABOVE: dict[StopReason, str] = {
    "agent": "Sub-Agent {subagent} stopped it.",
    "parent": "an Agent above Sub-Agent {subagent} stopped it.",
}


def stopped_because(
    report: CommandReport, *, delivery: bool = False, subagent: str | None = None
) -> str:
    """Why vBot stopped the command; a result says when the user stopped it.

    *subagent* is the Sub-Agent whose Session ran the command when an Agent above
    it reads the text; without it, the text speaks to the Session that ran it.
    """
    reason = report.stop_reason or "agent"
    if report.ssh_host:
        if reason in {"agent", "parent", "user"}:
            who = {"user": "the user", "agent": "you", "parent": "an ancestor Agent"}[reason]
            if reason == "agent" and subagent:
                who = f"Sub-Agent {subagent}"
            detail = f"{who} stopped the SSH connection."
        else:
            detail = _STOP_TEXTS[reason]
        return f"{detail} Remote processes can keep running. Check their state before retrying."
    if reason == "user" and not delivery:
        return f"the user stopped it after {duration(report.elapsed_seconds)}."
    if reason == "server_restart" and not delivery:
        ran = _restart_minimum(report)
        if ran is not None:
            # The output alone does not show how long the command ran before the stop.
            return (
                f"vBot stopped unexpectedly at least {ran} after the command started. "
                f"{_RESTART_OUTCOME}"
            )
    if subagent is not None and reason in _STOP_TEXTS_ABOVE:
        return _STOP_TEXTS_ABOVE[reason].format(subagent=subagent)
    return _STOP_TEXTS[reason]


def _restart_minimum(report: CommandReport) -> str | None:
    """How long a command that vBot's unexpected stop ended ran at least, in words;
    None below a second, when nothing showed it running longer.

    Restart recovery measures it from the command's start to the last write of
    its log file or its last saved state, whichever is later.
    """
    if report.elapsed_seconds < 1:
        return None
    return duration(report.elapsed_seconds)


def not_run_problem(report: CommandReport) -> tuple[str, bool] | None:
    """Why the shell ran nothing of an ended command and what to do, and whether a
    retry can help; None when the command ran.

    The request receipt and its refusal codes establish ``CommandReport.not_run``.
    A fixed exit code alone can be the command's.
    """
    return powershell_start_problem(
        report.not_run, report.workdir, report.consumed_once_secrets, report.ssh_host
    )


def powershell_start_problem(
    reason: NotRunReason | None, workdir: PurePath, spent: bool, ssh_host: str | None = None
) -> tuple[str, bool] | None:
    problem = _not_run_problem(reason, workdir, spent, ssh_host)
    if problem is None or not spent:
        return problem
    return f"{problem[0]} {CONSUMED_SECRETS_NOTE}", False


CONSUMED_SECRETS_NOTE = (
    "This launch used up its one-time Secrets. Ask the user to provide them again before retrying."
)


def _not_run_problem(
    reason: NotRunReason | None, workdir: PurePath, spent: bool, ssh_host: str | None
) -> tuple[str, bool] | None:
    if reason == "request_unreadable":
        problem = "vBot could not pass the command to the shell."
        if not spent:
            problem += f" {RUN_AGAIN}"
        return problem, True
    if reason == "language_mode_unavailable":
        return (
            "PowerShell's language mode prevents vBot from starting the command. Tell the user.",
            False,
        )
    if reason == "guards_unavailable":
        return "vBot could not load its PowerShell command guards. Tell the user.", False
    if reason != "workdir_unavailable":
        return None
    path = model_path(workdir)
    if ssh_host:
        return (
            f"PowerShell could not enter {path} on {ssh_host}. Check the SSH workdir.",
            False,
        )
    try:
        missing = isinstance(workdir, Path) and not is_dir_strict(workdir)
    except OSError:
        missing = False
    if missing:
        # The directory was removed after the call was checked.
        return (
            f"the workdir {path} is no longer an existing directory. Pass an existing "
            "directory as workdir.",
            False,
        )
    return (
        f"vBot could not enter the workdir {path}. If the command can run in another "
        "directory, pass that directory as workdir; otherwise tell the user.",
        False,
    )


# Results


def ended_result(
    report: CommandReport,
    names: ToolNames,
    *,
    subagent: str | None = None,
    permissions: PermissionBoundary,
) -> JsonObject:
    """The result data of an ended command, fields in order and omitted when empty.

    ``status`` (``exited``, ``stopped`` or ``not_run``), ``exit_code`` (of a
    command that exited by itself), optional ``powershell_error`` on exit 0,
    ``exit_code_hex``,
    ``stopped_because``, ``not_run_because``,
    ``output``, ``failed_programs``, ``hint``, and for processes it left running
    ``command_id``, ``still_running`` and ``next``. *subagent* is the Sub-Agent
    whose Session ran the command when an Agent above it reads the result.
    """
    not_run = not_run_problem(report)
    if not_run is not None:
        # The shell's exit code is its own and nothing of the command ran.
        return {"status": "not_run", "not_run_because": not_run[0]}
    if report.stop_reason is not None:
        # The exit code of a stopped command is vBot's kill, not the program's.
        data: JsonObject = {
            "status": "stopped",
            "stopped_because": stopped_because(report, subagent=subagent),
        }
    else:
        data = {"status": "exited"}
        if report.exit_code is not None:
            data["exit_code"] = report.exit_code
            if report.exit_code == 0 and report.powershell_error is True:
                data["powershell_error"] = True
            if hexadecimal := exit_code_hex(report.exit_code):
                data["exit_code_hex"] = hexadecimal
    can_page = names(BACKGROUND_TASKS_TOOL_NAME)
    output = command_output_text(report, can_page=can_page)
    if output:
        data["output"] = output
    if encoding := output_encoding_note(report):
        data["notes"] = [encoding]
    failed = failed_programs(report)
    if failed:
        data["failed_programs"] = list(failed)
    hint = failure_hint(report, output, names, permissions=permissions)
    if hint is not None:
        data["hint"] = hint
    if report.still_running:
        data["command_id"] = report.command_id
        data["still_running"] = [process_text(process) for process in report.still_running]
        data["next"] = (
            "The shell exited, but processes the command started still run: "
            f"{processes_text(report.still_running)}. {leftovers_stop(report, names)}"
        )
        location = output_location(report, output, can_page=can_page)
        if location is not None:
            data["next"] += f" {location}"
    elif report.output_incomplete and (
        location := output_location(report, output, can_page=can_page)
    ):
        data.setdefault("notes", []).append(location)
    return data


def exit_code_hex(code: int) -> str | None:
    """The diagnostic spelling of a high-bit Windows process exit value."""
    return f"0x{code:08X}" if 0x80000000 <= code <= 0xFFFFFFFF else None


def exit_code_text(code: int) -> str:
    hexadecimal = exit_code_hex(code)
    return f"{code} ({hexadecimal})" if hexadecimal else str(code)


def failed_programs(report: CommandReport) -> tuple[str, ...]:
    """The failed programs that tell more than the exit code.

    A single failed program whose code is the exit code of a command that
    exited by itself repeats it; a stopped command shows no exit code. Each
    entry reads ``<name> exited with code <code>``, with the hex form after
    large codes. A program whose reader stopped on purpose did not fail
    (``counted_failures``).
    """
    exits = counted_failures(report)
    if len(exits) == 1 and report.stop_reason is None:
        code = exits[0].rpartition(" exited with code ")[2].split(" ", 1)[0]
        if code == str(report.exit_code):
            return ()
    return exits


def counted_failures(report: CommandReport) -> tuple[str, ...]:
    """Keep failures apart from normal answers and intentional pipe closes."""
    failures = tuple(
        failure
        for failure in without_closed_pipes(report.command, report.failed_programs)
        if _NORMAL_ANSWER.fullmatch(failure) is None
    )
    if (
        not any(_AMBIGUOUS_ANSWER.fullmatch(failure) for failure in failures)
        or _ERRORS_ELSEWHERE.search(report.command)
        or any(
            _UNREADABLE_FILE.match(line)
            for line in (*report.transcript.head, *report.transcript.tail)
        )
    ):
        return failures
    return tuple(failure for failure in failures if not _AMBIGUOUS_ANSWER.fullmatch(failure))


def output_encoding_note(report: CommandReport) -> str | None:
    """Name inferred decoding without changing or describing the raw log's completeness."""
    encoding = report.transcript.inferred_encoding
    if encoding is None:
        return None
    return (
        f"Some output bytes were not valid UTF-8 and were read as {encoding}; "
        "this encoding is inferred."
    )


def failure_hint(
    report: CommandReport,
    output: str,
    names: ToolNames,
    *,
    permissions: PermissionBoundary,
) -> str | None:
    """A hint for a command that failed or did not run as written.

    A stop by vBot explains itself; its hint only says why output piped into
    a stage that holds it is missing. The line count is the command's own,
    since a long *output* keeps only its first and last lines. A hint names
    only paths *permissions*, the reading Session's boundary, may read. Jobs
    a trailing & started and the shell ended add their hint after any other.
    """
    if report.ssh_host:
        if report.exit_code == 255 and report.stop_reason is None:
            return "SSH returned 255. Check the remote command's effects before retrying."
        if report.stop_reason is None and report.exit_code == 0 and report.powershell_error is True:
            return _POWERSHELL_ERROR
        return None
    if report.stop_reason is not None:
        stage = holding_stage(report.command)
        if stage is None:
            return None
        return (
            f"{stage} held the output piped into it until the command before the pipe "
            "finished, so the stop lost that output; to see output as it arrives, run the "
            "command without that pipe."
        )
    failed = counted_failures(report)
    hint = annotate_failure(
        report.command,
        report.exit_code,
        output,
        workdir=report.local_workdir,
        offers=names,
        failed_programs=failed,
        output_lines=report.transcript.total_lines,
        powershell_error=report.powershell_error,
        permissions=permissions,
    )
    if report.exit_code == 0 and report.powershell_error is True:
        if hint is None:
            hint = _POWERSHELL_ERROR
        elif not reported_powershell_error_hint(hint):
            hint = f"{_POWERSHELL_ERROR} {hint}"
    elif (
        hint is None
        and report.exit_code == 0
        and failed
        and not reads_failed_status(report.command, failed)
    ):
        # The shell's success does not establish the outcome of its programs.
        hint = (
            "The shell exited with code 0, but the listed programs exited with errors. "
            "Check their output and what completed before retrying."
        )
    # A successful search can transform its matches even when an earlier
    # command failed. Preserve the explanation for both parts of the output.
    if (
        report.exit_code == 0
        and not report.powershell_error
        and (replacement := rg_replace_hint(report.command, output))
    ):
        hint = replacement if hint is None else f"{hint} {replacement}"
    jobs = ended_jobs_hint(report.command) if report.jobs_ended else None
    if jobs is not None:
        hint = jobs if hint is None else f"{hint} {jobs}"
    return hint


# Delivery


def format_command_delivery(
    report: CommandReport,
    *,
    names: ToolNames = _names_nothing,
    permissions: PermissionBoundary,
) -> str:
    """The message that delivers a background command's result when it ends.

    *names* tells which Tools the message can name and *permissions* which
    paths its hint can name. A command the shell ran
    nothing of gets one line that says why.
    """
    not_run = not_run_problem(report)
    if not_run is not None:
        return _delivery_text(
            f"{COMMAND_STATUS_NOTE_MARKER}{report.command_id} ({report.label}) did not run: "
            f"{not_run[0]}"
        )
    ran = duration(report.elapsed_seconds)
    if report.stop_reason == "server_restart":
        minimum = _restart_minimum(report)
        ran = "an unknown duration" if minimum is None else f"at least {minimum}"
        status = f"was stopped after {ran}: {stopped_because(report, delivery=True)}"
    elif report.stop_reason is not None:
        status = f"was stopped after {ran}: {stopped_because(report, delivery=True)}"
    elif report.exit_code is None:
        status = f"exited after {ran}; its exit code is unknown."
    else:
        status = f"exited with code {report.exit_code} after {ran}."
    lines = [f"{COMMAND_STATUS_NOTE_MARKER}{report.command_id} ({report.label}) {status}"]
    if (
        report.stop_reason is None
        and report.exit_code is not None
        and (hexadecimal := exit_code_hex(report.exit_code))
    ):
        # Keep the durable status line readable by earlier versions.
        lines.append(f"Exit code (hex): {hexadecimal}")
    if report.description:
        # The label names the purpose; the Agent needs the exact command too.
        lines.extend(
            ("Command:", *_fenced_delivery_text(_capped(report.command, _DELIVERY_COMMAND_CHARS)))
        )
    can_page = names(BACKGROUND_TASKS_TOOL_NAME)
    output = command_output_text(report, can_page=can_page)
    hint = failure_hint(report, output, names, permissions=permissions)
    if hint is not None:
        lines.append(_delivery_text(f"Hint: {hint}"))
    failed = failed_programs(report)
    if failed:
        lines.append(_delivery_text(f"Failed programs: {'; '.join(failed)}."))
    if encoding := output_encoding_note(report):
        lines.append(_delivery_text(f"Note: {encoding}"))
    if report.still_running:
        lines.append(
            _delivery_text(
                f"Processes it started still run: {processes_text(report.still_running)}. "
                f"{leftovers_stop(report, names)}"
            )
        )
    lines.append("Command output:" if output else "Command output: (none)")
    if output:
        lines.extend(_fenced_delivery_text(output))
    location = output_location(report, output, can_page=can_page)
    if location is not None:
        lines.append(_delivery_text(location))
    return "\n".join(lines)


def delivery_lists_processes(body: str, command_id: str) -> bool:
    """Does this saved shell delivery describe processes from before the restart?"""
    if not body.startswith(f"{COMMAND_STATUS_NOTE_MARKER}{command_id} (") or (
        "\nProcesses it started still run: " not in body
    ):
        return False
    lines = iter(body.splitlines())
    for line in lines:
        if line == "Command:":
            fence = next(lines, "")
            if not re.fullmatch(r"`{3,}", fence):
                return True  # An unframed source cannot be separated reliably.
            next((end for end in lines if end == fence), None)
        elif line.startswith("Command: "):
            return True  # Legacy unframed source. Rebuild from the report.
        elif line.startswith(("Command output:", "Output:")):
            return False
        elif line.startswith("Processes it started still run: "):
            return True
    return False


def _fenced_delivery_text(text: str) -> tuple[str, str, str]:
    # Source and output remain exact. A longer fence than any backtick run
    # means neither can introduce a section marker or a completion header.
    longest = max((len(run[0]) for run in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return fence, text, fence


def _delivery_text(text: str) -> str:
    # Other metadata keeps its prose, with continuation lines visibly nested
    # under their field instead of becoming section markers or headers.
    return "\n  ".join(text.splitlines())


def _capped(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


__all__ = [
    "COMMAND_LOG_READ",
    "BACKGROUND_TASKS_TOOL_NAME",
    "COMMAND_STATUS_NOTE_MARKER",
    "COMMAND_STATUS_TOOL_NAMES",
    "SHELL_TOOL_NAME",
    "TERMINAL_TOOL_NAME",
    "RUN_AGAIN",
    "ToolNames",
    "background_command_statuses",
    "command_output_text",
    "CONSUMED_SECRETS_NOTE",
    "delivery_names",
    "duration",
    "ended_result",
    "exit_code_hex",
    "exit_code_text",
    "failed_programs",
    "failure_hint",
    "format_command_delivery",
    "holding_stage",
    "stop_call",
    "leftovers_stop",
    "lost_output",
    "named_tools",
    "not_run_problem",
    "powershell_start_problem",
    "output_location",
    "output_encoding_note",
    "process_text",
    "processes_text",
    "programmatic_output",
    "running_output_note",
    "running_output_text",
    "silence_note",
    "stop_action",
    "stopped_because",
]
