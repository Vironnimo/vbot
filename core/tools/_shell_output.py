"""Bounded command output, full programmatic reads and lost log diagnostics."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from core.tools import _programmatic_results
from core.tools._background_tasks_arguments import BACKGROUND_TASKS_TOOL_NAME
from core.tools._command_output import complete_output
from core.tools.command_manager import (
    COMMAND_TAIL_CHARS,
    CommandReport,
)
from core.tools.file_state import os_error_reason
from core.tools.tools import (
    JsonObject,
    tool_failure,
    tool_success,
)
from core.utils.paths import model_path
from core.utils.workers import OwnerWorkerPools

from ._shell_hint_code import _pipeline_code, _top_level_split, _top_level_statements

COMMAND_LOG_READ = OwnerWorkerPools[Path](name="command_log_read", max_workers=1)

# An ended command's output is shown whole up to SHELL_OUTPUT_CHARS characters.
# Longer output shows its first lines within COMMAND_HEAD_CHARS and its last
# lines within the rest, around a marker; the transcript keeps what this needs.
SHELL_OUTPUT_CHARS = COMMAND_TAIL_CHARS
# A running command's result shows only its newest output; its log file has all of it.
SHELL_RUNNING_OUTPUT_LINES = 20
SHELL_RUNNING_OUTPUT_CHARS = 4_000


_WINDOWS = sys.platform == "win32"
# A pipeline stage that passes nothing on before its input ends: the last lines,
# a sort, a count or a group, or one string or JSON text of everything. Format-Table
# -AutoSize is absent: it holds objects, but passes a program's lines on. Output piped into it
# appears only once the command before the pipe has finished.
_HOLDING_STAGE = re.compile(
    r"(?<!\|)\|(?!\|)[ \t]*(?P<stage>"
    r"(?:Select-Object|select)(?=[ \t])"
    # -Wait keeps the input running. Only -First can pass leading rows.
    r"(?![^|;\n]*[ \t]-f(?:i(?:r(?:st?)?)?)?(?=[ \t:]|$)(?![ \t:]+0+(?=[ \t]|$)))"
    r"[^|;\n]*?[ \t]-l(?:a(?:st?)?)?(?=[ \t:]|$)[^|;\n]*"
    r"|(?:tail|sort|tac|wc|Sort-Object|Group-Object|group|Measure-Object|measure"
    r"|ConvertTo-Json)"
    r"(?=[ \t);}]|$)[^|;\n]*"
    r"|Out-String(?=[ \t);}]|$)(?![^|;\n]*-Stream)[^|;\n]*)",
    re.IGNORECASE | re.MULTILINE,
)
_PIPE = re.compile(r"(?<!\|)\|(?!\|)")
_PIPELINE_BREAK = re.compile(r"&&|\|\||(?<![&<>])&(?![&>])")


def _ssh_page_call(report: CommandReport) -> str:
    arguments = {"action": "status", "id": report.command_id, "offset": "1"}
    return f"{BACKGROUND_TASKS_TOOL_NAME} {json.dumps(arguments)}"


async def programmatic_output(report: CommandReport, data: JsonObject) -> JsonObject | None:
    """Replace the Model preview with complete output or return a Tool failure.

    Compute diagnostics against the same bounded preview as a direct call.
    The full text still goes through normal Tool result hooks and masking.
    """
    if report.not_run is not None:
        return None
    transcript = report.transcript
    whole = transcript.whole_lines()
    if not report.output_incomplete and whole is not None:
        data["output"] = "\n".join(whole)
        return None
    path = report.log_path
    if (
        not report.output_incomplete
        and path is not None
        and report.log_loss is None
        and transcript.raw_sha256 is not None
    ):

        def read_output() -> str:
            limit = _programmatic_results.MAX_RESPONSE_BYTES
            if max(transcript.head_cut, transcript.tail_cut, transcript.total_lines - 1) > limit:
                raise OverflowError
            output = complete_output(path, transcript, limit)
            if not _programmatic_results.fits_response(tool_success({**data, "output": output})):
                raise OverflowError
            return output

        try:
            data["output"] = await COMMAND_LOG_READ.for_owner(path).run(read_output)
        except OverflowError:
            return _programmatic_results.result_too_large()
        except OSError:
            pass
        else:
            return None
    code = f" (exit code {data['exit_code']})" if "exit_code" in data else ""
    return tool_failure(
        "output_unavailable",
        f"Command {report.command_id} has status {data['status']}{code}. "
        "Its complete output is unavailable. Check its effects before repeating it.",
        retryable=False,
    )


def running_output_text(report: CommandReport) -> str:
    """The newest output of a running command: its last lines within the running
    limits, after a marker for what came before.

    The marker only counts: the result's ``next`` names the log file
    (``running_output_note``), and a marker naming it too said it twice.
    """
    transcript = report.transcript
    whole = transcript.whole_lines()
    lines = whole if whole is not None else transcript.tail
    first_cut = 0 if whole is not None else transcript.tail_cut
    if len(lines) > SHELL_RUNNING_OUTPUT_LINES:
        lines, first_cut = lines[-SHELL_RUNNING_OUTPUT_LINES:], 0
    kept, cut = _last_lines(lines, first_cut, SHELL_RUNNING_OUTPUT_CHARS)
    earlier = transcript.total_lines - len(kept)
    if earlier or cut:
        kept.insert(0, f"[... {_omission(earlier, cut, earlier=True)} omitted ...]")
    return "\n".join(kept)


def _last_lines(lines: Sequence[str], first_cut: int, room: int) -> tuple[list[str], int]:
    """The last whole *lines* within *room* characters, and the characters cut.

    When the last line alone is longer, its end. The first of *lines* is
    *first_cut* characters short already.
    """
    if not lines:
        return [], 0
    start = len(lines)
    used = -1
    while start > 0 and not (start == 1 and first_cut):
        used += len(lines[start - 1]) + 1
        if used > room:
            break
        start -= 1
    if start < len(lines):
        return list(lines[start:]), 0
    last = lines[-1]
    end = last[len(last) - room :] if len(last) > room else last
    full = len(last) + (first_cut if len(lines) == 1 else 0)
    return [end], full - len(end)


def _text_chars(lines: Sequence[str]) -> int:
    """The characters *lines* take as text, joined by line breaks."""
    return sum(len(line) for line in lines) + max(0, len(lines) - 1)


def _omission(lines: int, chars: int, *, earlier: bool = False) -> str:
    """What a marker stands for: ``3 lines``, ``3 lines and 2,000 characters``."""
    parts = []
    if lines:
        parts.append(f"{lines:,} {'line' if lines == 1 else 'lines'}")
    if chars:
        parts.append(f"{chars:,} {'character' if chars == 1 else 'characters'}")
    if earlier:
        parts[0] = parts[0].replace(" ", " earlier ", 1)
    return " and ".join(parts)


def lost_output(report: CommandReport, *, name_file: bool = True) -> str | None:
    """The clause saying how much of the raw output the log file holds and why
    not all of it, naming the file unless *name_file* is False; None while it
    holds every byte.

    A file that writing stopped short of holds only the bytes written before
    the failure. Its end is not the command's, and the command's effects remain.
    """
    if report.ssh_host and name_file:
        lost = lost_output(report, name_file=False)
        if lost and report.log_path is not None:
            return f"{lost}. Read the captured output with {_ssh_page_call(report)}"
        return lost
    loss = report.log_loss
    if report.not_run is not None:
        return None
    path = report.log_path
    capture = "Output capture ended before EOF. The final output may be incomplete"
    if report.stop_reason == "supervisor_error":
        capture = "The final output may be incomplete"
    if report.output_from_checkpoint:
        capture = "Only the last saved output was recovered. Later output may be missing"
        if loss is None:
            if name_file and path is not None:
                return f"{capture}. The recorded log path is {model_path(path)}"
            return capture
    if loss is None:
        if not report.output_incomplete:
            return None
        if name_file and path is not None:
            return f"{capture}. vBot kept the captured raw output in {model_path(path)}"
        return capture
    prefix = f"{capture}. " if report.output_incomplete else ""
    if isinstance(loss.error, OSError):
        reason = os_error_reason(loss.error)
    else:
        reason = "an unexpected error occurred"
    if path is None:
        return f"{prefix}vBot could not keep this command's raw output; writing it failed: {reason}"
    # Raw output has no single line grammar or encoding: CR-only progress and
    # UTF-16 both make a count of LF bytes misleading. The written extent is exact.
    count = loss.kept_bytes
    kept = f"the first {count:,} {'byte' if count == 1 else 'bytes'}"
    where = f", in {model_path(path)}" if name_file else ""
    return (
        f"{prefix}vBot kept only {kept} of this command's raw output{where}; "
        f"writing more failed: {reason}"
    )


def running_output_note(report: CommandReport, *, can_page: bool = True) -> str:
    """Where a running command's complete output is, and when output piped into a
    stage that holds it appears, as sentences after a space."""
    note = ""
    stage = holding_stage(report.command)
    lost = lost_output(report, name_file=can_page or not report.ssh_host)
    if lost is not None:
        note = (
            f" {lost}. The command is still running. Stop and repeat it only if "
            "interrupting it and repeating its effects are safe."
        )
    elif report.log_path is not None and report.ssh_host:
        if can_page:
            note = f" Read the received output with {_ssh_page_call(report)}."
    elif report.log_path is not None:
        # A running result shows only the newest output; Agents did not know what a
        # bare log_file field held. A stage's output reaches the file only at its end.
        path = model_path(report.log_path)
        note = (
            f" The command's raw output is written to {path}."
            if stage is not None
            else f" The command's complete raw output is written live to {path}."
        )
    if stage is not None:
        note += (
            f" Output piped into {stage} appears only once the command before the pipe has "
            "finished."
        )
    return note


def output_location(report: CommandReport, output: str, *, can_page: bool = True) -> str | None:
    """The sentence naming the file with the complete output, or saying how much
    of it the file holds, unless *output*'s markers say it already; None without
    a log file."""
    kept = _kept_output(report, can_page=can_page)
    if kept is None or kept in output:
        return None
    return f"{kept}."


def command_output_text(report: CommandReport, *, can_page: bool = True) -> str:
    """The output for a result: whole up to ``SHELL_OUTPUT_CHARS`` characters.

    Longer output keeps its first lines within ``COMMAND_HEAD_CHARS`` and
    its last lines within the rest, with one marker line between them that says
    what was left out and names the file with all of it. A line longer than its
    part's room is cut inside it: the head keeps its start, the tail its end.
    """
    transcript = report.transcript
    whole = transcript.whole_lines()
    if whole is not None and _text_chars(whole) <= SHELL_OUTPUT_CHARS:
        return "\n".join(whole)
    head = list(transcript.head)
    # The marker stands between head and tail, so no line break counts there.
    room = SHELL_OUTPUT_CHARS - _text_chars(head)
    tail, tail_cut = _last_lines(transcript.tail, transcript.tail_cut, room)
    if transcript.head_cut and transcript.total_lines == 1:
        # One line: the head has its start, the tail its end.
        omitted, cut = 0, tail_cut - len(head[0])
    else:
        omitted = transcript.total_lines - len(head) - len(tail)
        cut = transcript.head_cut + tail_cut
    if not omitted and not cut:
        # Only the newline joining the two parts fell outside the budget.
        return "\n".join([*head, *tail])
    marker = f"[... {_omission(omitted, cut)} omitted{_full_output(report, can_page=can_page)} ...]"
    return "\n".join([*head, marker, *tail])


def holding_stage(command: str) -> str | None:
    """A holding stage in the final top-level pipeline of *command*.

    Agents piped test runs into ``Select-Object -Last 25``: running in the
    background or stopped, the result showed no output, and they stopped
    commands that worked. The last such stage, since commands run their long
    step last, after quick preparations.
    """
    flat = _pipeline_code(command, powershell=_WINDOWS)
    if not _WINDOWS and "<<" in flat:
        return None  # heredoc payloads cannot establish a pipeline stage
    statements = _top_level_statements(flat)
    if not statements:
        return None
    start, end = statements[-1]
    for position in _top_level_split(flat, start, end, _PIPELINE_BREAK):
        if flat[position : position + 2] in ("&&", "||"):
            start = position + 2
            continue
        before = flat[start:position].rstrip()
        if before.endswith("|") or (_WINDOWS and (not before or before.endswith("="))):
            continue  # a call operator, or POSIX's |& pipeline
        start = position + 1  # the preceding pipeline runs in the background
    stages = [
        command[match.start("stage") : match.end("stage")]
        for position in _top_level_split(flat, start, end, _PIPE)
        if (match := _HOLDING_STAGE.match(flat, position, end)) is not None
    ]
    if not stages:
        return None
    stage = stages[-1].strip()
    return stage if len(stage) <= 60 else f"{stage[:57]}..."


def _full_output(report: CommandReport, *, can_page: bool) -> str:
    """Where the omitted output is, as a clause of a marker."""
    kept = _kept_output(report, can_page=can_page)
    if kept is None:
        return ""
    if report.log_loss is not None:
        # A lost copy does not undo the command's effects.
        return (
            f"; {kept}. The command has already run. "
            "Repeat it only if repeating its effects is safe."
        )
    return f"; {kept}"


def _kept_output(report: CommandReport, *, can_page: bool) -> str | None:
    """The clause naming the log file as vBot's copy for the Agent; None without one.

    Agents whose task forbade reading outside their working directory took the
    file for someone else's and ran the whole command again instead of reading
    it. The file holds every byte the command wrote, escape sequences included.
    """
    lost = lost_output(report, name_file=can_page or not report.ssh_host)
    if lost is not None:
        return lost
    path = report.log_path
    if path is None or report.not_run is not None:
        return None
    if report.ssh_host:
        return f"read the received output with {_ssh_page_call(report)}" if can_page else None
    if report.stop_reason == "server_restart" or (
        report.stop_reason is not None and holding_stage(report.command) is not None
    ):
        # The lines a stage held never reached vBot, and a vBot that stopped
        # unexpectedly wrote nothing after it; a file of nothing is no copy.
        if not report.transcript.total_lines:
            return None
        return f"vBot kept the raw output that reached it in {model_path(path)} for you to read"
    return f"vBot kept this command's complete raw output in {model_path(path)} for you to read"
