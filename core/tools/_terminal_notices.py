"""Terminal screen and attention wording, with bounded delivery size."""

from __future__ import annotations

import json
import re

from ._terminal_state import (
    TERMINAL_NOTICE_MESSAGE_CAP_CHARS,
    TERMINAL_STATUS_MAX_LINES,
    TerminalAttention,
)
from ._terminal_updates import TerminalUpdate
from ._terminal_vt_types import ScreenObservation

MISSING_OUTPUT_NOTE = "The screen shows the last output received. Some output may be missing."
OMITTED_OUTPUT_NOTE = "Some output was omitted. Use status for the current screen."


def notice_output_limit() -> int:
    """Reserve room for the terminal identity, outcome and a recovery hint."""
    return max(1, TERMINAL_NOTICE_MESSAGE_CAP_CHARS - 256)


def _attention_body(
    terminal_id: str,
    label: str,
    attention: TerminalAttention,
    update: TerminalUpdate,
    *,
    idle_seconds: float,
    incomplete_output: bool,
) -> tuple[str, bool]:
    """The notice and whether it shows the complete unread output."""
    if attention.kind == "exited":
        code = attention.details.get("exit_code")
        state = f"exited with code {code}." if code is not None else "exited."
    elif attention.kind == "error":
        state = "ended after an output read failure."
    elif attention.details.get("reason") == "fallback":
        state = f"has printed nothing for {idle_seconds:g} seconds and can still be working."
    elif attention.details.get("reason") == "quiet":
        state = "paused its output and can still be working."
    else:
        state = "went idle."
    heading = f"Terminal {terminal_id} ({label}) {state}"
    if incomplete_output and attention.kind != "error":
        heading += " Some output may be missing."
    if update.omitted:
        heading += " " + OMITTED_OUTPUT_NOTE
    if not update.text:
        return heading, not update.omitted
    body = heading + "\n" + _fenced(update.text)
    if len(body) > TERMINAL_NOTICE_MESSAGE_CAP_CHARS:
        # Very long runs of code fences can exceed the reserved framing space.
        return (heading if update.omitted else heading + " " + OMITTED_OUTPUT_NOTE), False
    return body, not update.omitted


def revoked_computer_notice(terminal_id: str, label: str, computer: str) -> str:
    """Told once when the attached Session lost the computer a terminal runs on."""
    return (
        f"Terminal {terminal_id} ({label}) runs on {computer}, which is no longer enabled "
        "for this Session. Its screen and its end are no longer shown to you; its programs "
        "keep running there. The user can enable that computer again in the Session's "
        "computer settings, or view and stop the terminal in Terminals."
    )


def screen_behind_note(log: str | None, *, complete: bool) -> str:
    """The screen misses output: drawing it failed."""
    note = "This screen is out of date because some of the program's output could not be drawn."
    if log is None:
        return note
    if complete:
        return f"{note} The output is in the log {log}."
    return f"{note} The log {log} has the output only until writing it failed."


def unseen_lines_note(
    terminal_id: str,
    *,
    unseen_from: int,
    shown_from: int,
    first_line: int,
    log: str | None,
    seen: bool,
    log_complete: bool = True,
    log_end_line: int | None = None,
) -> str | None:
    """Say how many output lines above what a message shows are left out, and
    where to read them; None when none are.

    Lines are history line numbers: *unseen_from* is the first line the
    reader has not seen (0 for all output), *shown_from* the first line the
    message shows, *first_line* the oldest line the terminal keeps. With
    *seen*, the reader is the attached Agent, whose seen lines are known.
    Without *log_complete*, the log ends where writing it failed: it lacks
    *log_end_line* and the lines after it, when that line is known.
    """
    count = shown_from - unseen_from
    if count <= 0:
        return None
    lines = _count(count, "earlier line")
    what = f"{lines} you have not seen" if seen else lines
    kept_from = max(unseen_from, first_line)
    kept = max(0, shown_from - kept_from)
    if log and log_complete:
        # The log has every line; the page is the newest of them the terminal
        # keeps, right above what the message shows (user decision D1).
        newest = min(kept, TERMINAL_STATUS_MAX_LINES)
        page = _status_page(terminal_id, shown_from - newest, newest)
        if newest == count:
            where = f"to read them, call {page}, or read the log {log}"
        else:
            where = f"to read them, read the log {log}" + (
                f"; the newest {newest} of them can also be read with {page}" if newest else ""
            )
        return f"{what} {_are(count)} not shown; {where}."
    page = _status_page(terminal_id, kept_from, TERMINAL_STATUS_MAX_LINES)
    if log and not log_complete:
        if log_end_line is not None:
            where = _partial_log_sources(
                count, kept, max(0, min(shown_from, log_end_line) - unseen_from), page, log
            )
            return f"{what} {_are(count)} not shown; {where}."
        log = f"{log}, which ends where writing it failed"
    if kept == count:
        where = f"to read them, call {page}" + (f", or read the log {log}" if log else "")
    elif log:
        where = f"to read them, read the log {log}" + (
            f"; the newest {kept} of them can also be read with {page}" if kept else ""
        )
    elif kept:
        where = f"the newest {kept} of them can be read with {page}; the others are no longer kept"
    else:
        where = "they are no longer kept"
    return f"{what} {_are(count)} not shown; {where}."


def _status_page(terminal_id: str, start_line: int, lines: int) -> str:
    """The status call that reads *lines* history lines from *start_line*."""
    page = {
        "action": "status",
        "terminal_id": terminal_id,
        "start_line": start_line,
        "lines": lines,
    }
    return "terminal " + json.dumps(page)


def _partial_log_sources(count: int, kept: int, logged: int, page: str, log: str) -> str:
    """Where *count* unseen lines can be read when writing the log failed: the
    oldest *logged* of them are in the log, the newest *kept* in the terminal;
    the others are lost."""
    if kept == count:
        return f"to read them, call {page}" + (
            f", or read the log {log}" if logged == count else ""
        )
    unkept = count - kept
    in_log = min(logged, unkept)
    lost = unkept - in_log
    parts: list[str] = []
    if in_log == count:
        parts.append(f"to read them, read the log {log}")
    elif in_log:
        parts.append(f"the oldest {_lines(in_log)} {_are(in_log)} in the log {log}")
    if lost == count:
        parts.append(f"they are no longer kept, and writing the log {log} failed before them")
    elif lost:
        subject = f"{'the next' if in_log else 'the oldest'} {_lines(lost)}"
        named = "the log" if in_log else f"the log {log}"
        them = "it" if lost == 1 else "them"
        parts.append(
            f"{subject} {_are(lost)} no longer kept, and writing {named} failed before {them}"
        )
    if kept:
        parts.append(f"the newest {_lines(kept)} can be read with {page}")
    return "; ".join(parts)


def _lines(number: int) -> str:
    """Some of the lines a note counts: "line" or "7 lines"."""
    return "line" if number == 1 else f"{number} lines"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _are(number: int) -> str:
    return "is" if number == 1 else "are"


def _seen_through(observation: ScreenObservation, *, alternate: bool) -> int:
    """The history line below the last screen row *observation* shows.

    Showing the screen shows its rows, which scroll into history as these
    lines; a full-screen view (alternate screen) shows none of them.
    """
    if alternate or not observation.screen:
        return observation.screen_start_line
    return observation.screen_start_line + observation.screen.count("\n") + 1


def _fenced(text: str) -> str:
    """Preserve the PTY text inside a fence its contents cannot close."""
    longest = max((len(run[0]) for run in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"
