"""Terminal observations, next actions and access-error results."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.tools._background_tasks_arguments import (
    BACKGROUND_TASKS_TOOL_NAME,
    COMMAND_ID_PREFIX,
    SUBAGENT_ID_PREFIX,
)
from core.tools._shell_arguments import resolve_timeout
from core.tools.arguments import (
    optional_number,
    optional_string,
)
from core.tools.contracts import ToolContractError
from core.tools.terminal_manager import (
    TerminalCapacityError,
    TerminalInfo,
    TerminalManager,
    TerminalNotFoundError,
    TerminalOwner,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
)

from ._terminal_arguments import TERMINAL_KEY_SUMMARY
from ._terminal_notices import OMITTED_OUTPUT_NOTE, screen_behind_note, unseen_lines_note
from ._terminal_waits import prepare_pattern

if TYPE_CHECKING:
    from core.secrets.agent_secrets import SecretMasker

from core.utils.logging import get_logger

from ._terminal_definition import (
    _ARGUMENT_CHARS,
    _FINISHED_MINUTES,
    _LISTED_TERMINALS,
    _LOG_RETENTION_HOURS,
    _PATTERN_FLAGS,
    _PROGRAM_CHARS,
    _TERMINAL_LABEL_CHARS,
    TERMINAL_KEYS,
    TERMINAL_TOOL_NAME,
    TERMINAL_WAIT_MAX_SECONDS,
)

_LOGGER = get_logger("tools.terminal")

_RESULT_MASKER: ContextVar[Callable[[], SecretMasker | None] | None] = ContextVar(
    "terminal_result_masker", default=None
)


def _layout_text(text: str) -> str:
    get = _RESULT_MASKER.get()
    masker = get() if get else None
    return masker.guard_layout(text) if masker else text


def _prefix(text: str, end: int) -> str:
    get = _RESULT_MASKER.get()
    masker = get() if get else None
    return masker.guard_slice(text, 0, end) if masker else text[:end]


@dataclass(frozen=True, slots=True)
class _UnsentStartInput:
    """Input given to start, which launches the program and sends nothing."""

    text: str | None
    data: str | None
    key: str | None

    @classmethod
    def of(cls, arguments: JsonObject) -> _UnsentStartInput:
        text, data = arguments.get("text"), arguments.get("data")
        key = optional_string(arguments.get("key"), field_name="key") or None
        if key is not None and key not in TERMINAL_KEYS:
            raise ToolContractError(_unknown_key_message(key))
        text = text if isinstance(text, str) and text else None
        if key == "enter" and text is None:
            # Enter is the habitual companion of text, and requests nothing alone.
            key = None
        return cls(text, data if isinstance(data, str) and data else None, key)

    def note(self, terminal_id: str, *, running: bool) -> str | None:
        """What was not sent, and how to send it once the program is ready."""
        if self.text is not None or self.data is not None:
            what = "text was not typed" if self.text is not None else "data was not sent"
            if not running:
                return f"{what}: start only launches the program."
            if self.text is not None:
                yours, fields = "your text", f'your text as text and key "{self.key or "enter"}"'
            else:
                yours, fields = "your data", "your data as data"
            return (
                f"{what}: start only launches the program. Answer what its screen asks first, "
                f"if anything; once it is ready for {yours}, send it with terminal action "
                f'"input", terminal_id "{terminal_id}", {fields}.'
            )
        if self.key is None:
            return None
        unsent = f'key "{self.key}" was not pressed: start only launches the program.'
        if not running:
            return unsent
        press = json.dumps({"action": "input", "terminal_id": terminal_id, "key": self.key})
        return f"{unsent} Once the program is ready for it, call terminal {press}."


def _unread_output_result(
    terminal_manager: TerminalManager, terminal_id: str, error: Exception, *, done: str
) -> JsonObject:
    """Preserve a confirmed start or input when reading its output failed."""
    _LOGGER.warning(
        "Terminal screen could not be read after %s (terminal=%s)",
        done.lower(),
        terminal_id,
        exc_info=error,
    )
    info = _find(terminal_manager, terminal_id)
    data: JsonObject = {
        "terminal_id": terminal_id,
        "state": _agent_state(info) if info is not None else "running",
    }
    if info is not None:
        data.update(
            computer_id=info.computer_id,
            computer_name=info.computer_name,
            computer_online=info.computer_online,
        )
        if info.launch_pending:
            data["launch_pending"] = True
            done = "The launch remains unconfirmed"
    if info is not None and info.finished and info.exit_code is not None:
        data["exit_code"] = info.exit_code
    data["note"] = f"{done}, but its output could not be read. Use status for the current screen."
    return data


# What an attached interactive program sends on its own; Agents polled for it.
_DELIVERIES_TEXT = (
    "New output arrives when the program goes idle, and its exit arrives automatically. "
    "End your turn if no other work remains."
)


# The output after input paused and the program declared no end of its work:
# a coding agent waiting for its model shows neither output nor CPU time
# (user decision D5).
_PAUSED_TEXT = "The program may still be working unless it is prompting for input."
_REPLY_PENDING_TEXT = "Still working. Further output arrives automatically."


def _first_screen_pending_text(terminal_id: str) -> str:
    """What comes next for a running program that has shown nothing (user decision D4)."""
    wait = _call("wait", terminal_id)
    return f"No output yet. It will arrive automatically, or wait now with terminal {wait}."


# Results


# A normal 100-line history page and even the largest plain viewport fit.
# Limit dense ANSI on whole rows so a style or grapheme never gets split.
_TERMINAL_PREVIEW_CHARS = 30_000
_ALTERNATE_SCREEN_NOTE = (
    "The program shows a full-screen view (alternate screen), which keeps no terminal "
    "history; to see earlier content, use the program's own scrolling or paging."
)
# Launch facts: status shows them; other results do not repeat them, except
# that start names the log and the computer it started on.
_COMPUTER_FIELDS = ("computer_id", "computer_name", "computer_online")


def _computer_result(result: JsonObject, *, allowed: set[str]) -> JsonObject:
    """Name the computer only when it distinguishes an execution target."""
    if not result.get("ok") or len(allowed) > 1:
        return result
    data = result["data"]
    for item in (data, *data.get("terminals", [])):
        if item.get("computer_id") == "server":
            for key in _COMPUTER_FIELDS:
                item.pop(key, None)
    if allowed <= {"server"}:
        data.pop("computers", None)
    return result


def _wait_ended_notes(ended: str, *, pattern: bool, seconds: float) -> list[str]:
    if ended == "pattern_timeout":
        return [
            "The wait ended because pattern exceeded the matcher's limits. Simplify pattern "
            "and wait again. The program keeps running."
        ]
    if ended == "user":
        return ["The user ended this wait; the program keeps running."]
    if ended == "steering":
        return ["An incoming message ended the wait without stopping the program."]
    if ended == "timeout" and pattern:
        return [f"No output matched pattern within {seconds:g} seconds."]
    return []


def _log_text(path: str, *, complete: bool, end_line: int | None = None) -> str:
    """What an interactive terminal's log file holds; a bare path did not say."""
    if complete:
        return f"Live raw output, including control sequences: {path}"
    if end_line is None:
        return f"Writing the raw output log failed. Later output is missing from {path}."
    return f"Raw output log {path} is missing output from line {end_line}."


def _bounded_rows(text: str, *, newest: bool = False, prefix: str = "") -> tuple[str, int]:
    """Keep contiguous rows under the display budget, admitting at least one whole row."""
    if len(text) + len(prefix) <= _TERMINAL_PREVIEW_CHARS:
        return prefix + text, 0
    rows = text.split("\n")
    used = len(prefix)
    kept = 0
    for row in reversed(rows) if newest else rows:
        size = len(row) + int(kept > 0)
        if kept and used + size > _TERMINAL_PREVIEW_CHARS:
            break
        used += size
        kept += 1
    return prefix + "\n".join(rows[-kept:] if newest else rows[:kept]), len(rows) - kept


def _observation_facts(snapshot: Mapping[str, Any], *, launch: bool = False) -> JsonObject:
    """Fields common to stream updates and rendered status results."""
    data: JsonObject = {"terminal_id": snapshot["terminal_id"], "state": _agent_state_of(snapshot)}
    if data["state"] != "running" and snapshot.get("exit_code") is not None:
        data["exit_code"] = snapshot["exit_code"]
    for key in ("launch_pending", "note"):
        if snapshot.get(key):
            data[key] = snapshot[key]
    if change := snapshot.get("size_change"):
        data["size_change"] = change["notice"]
    if launch:
        for key in ("call_name", *_COMPUTER_FIELDS):
            value = snapshot.get(key)
            if value is not None and value != "":
                data[key] = value
    return data


def _log_source(snapshot: Mapping[str, Any]) -> tuple[str | None, bool, int | None]:
    log = snapshot.get("log_file")
    if not isinstance(log, str) or str(snapshot.get("computer_id", "")).startswith("ssh_"):
        log = None
    complete = snapshot.get("log_complete") is not False
    end = snapshot.get("log_end_line")
    return log, complete, end if not complete and isinstance(end, int) else None


def _update_result(snapshot: Mapping[str, Any], *, starting: bool = False) -> JsonObject:
    data = _observation_facts(snapshot, launch=starting)
    update = snapshot["update"]
    if update.text:
        data["output"] = update.text
    if update.omitted:
        _with_notes(data, [OMITTED_OUTPUT_NOTE])
    if starting:
        log, complete, end = _log_source(snapshot)
        if log:
            data["log"] = _log_text(log, complete=complete, end_line=end)
    return data


def _status_result(
    snapshot: Mapping[str, Any],
    *,
    page_lines: int,
    unseen_from: int | None,
    unseen_by_you: bool,
    requested_start: int | None,
    programmatic: bool,
) -> JsonObject:
    """Render the viewport or one addressed page of retained history."""
    include_screen = requested_start is None
    projected = _observation_facts(snapshot, launch=include_screen)
    log, log_complete, log_end = _log_source(snapshot)
    if include_screen:
        for key in ("title", "workdir"):
            if value := snapshot.get(key):
                projected[key] = value
        if program := snapshot.get("program"):
            projected["program"] = _shown_program(program, full=programmatic)
    else:
        projected.pop("size_change", None)
    page = dict(snapshot.get("scrollback") or {})
    prefix = page.pop("ansi_prefix", "")
    history = page.pop("text", "")
    shown_from = page.get("start_line")
    if not programmatic and history and isinstance(shown_from, int):
        history, omitted = _bounded_rows(
            history.removeprefix(prefix), newest=requested_start is None, prefix=prefix
        )
        if omitted and requested_start is None:
            page["previous_start_line"] = shown_from
            shown_from += omitted
            page["start_line"] = shown_from
        elif omitted:
            page["end_line"] -= omitted
            page["next_start_line"] = page["end_line"]
    scrollback: JsonObject = {
        key: page[key]
        for key in ("first_line", "start_line", "end_line", "total_lines", "screen_start_line")
        if key in page
    }
    adjacent = (("older_request", "previous_start_line"), ("newer_request", "next_start_line"))
    for name, key in adjacent:
        start = page.get(key)
        if isinstance(start, int):
            scrollback[name] = {
                "action": "status",
                "terminal_id": str(snapshot["terminal_id"]),
                "start_line": start,
                "lines": page_lines,
            }
    if history:
        projected["history"] = history
    if include_screen:
        projected["screen"] = snapshot["screen"]
        projected["columns"], projected["rows"] = snapshot["columns"], snapshot["rows"]
        cursor = snapshot.get("cursor")
        if projected["state"] == "running" and cursor:
            projected["cursor"] = f"row {cursor[0]}, column {cursor[1]}"
    if page_lines and (not include_screen or history or "older_request" in scrollback):
        projected["scrollback"] = scrollback
    notes: list[str] = []
    behind = snapshot.get("screen_behind")
    if include_screen and snapshot.get("alternate_screen"):
        notes.append(_ALTERNATE_SCREEN_NOTE)
    if requested_start is not None and isinstance(page.get("start_line"), int):
        moved = _moved_page_note(requested_start, page, log, complete=log_complete, log_end=log_end)
        if moved is not None:
            notes.append(moved)
    if unseen_from is not None and isinstance(shown_from, int):
        unseen = unseen_lines_note(
            str(snapshot["terminal_id"]),
            unseen_from=unseen_from,
            shown_from=shown_from,
            first_line=int(page.get("first_line") or 0),
            log=log,
            seen=unseen_by_you,
            log_complete=log_complete,
            log_end_line=log_end,
        )
        if unseen is not None:
            notes.append(unseen)
    if include_screen and behind:
        named = log if log and not any(log in note for note in notes) else None
        notes.insert(0, screen_behind_note(named, complete=log_complete))
    if include_screen and log:
        # Recovery notes already name the raw log and which lines it contains.
        if not any(log in note for note in notes):
            projected["log"] = _log_text(log, complete=log_complete, end_line=log_end)
        elif not log_complete and log_end is not None:
            notes.append(f"The log ends before line {log_end}.")
    return _with_notes(projected, notes)


def _moved_page_note(
    requested: int,
    page: Mapping[str, Any],
    log: str | None,
    *,
    complete: bool,
    log_end: int | None = None,
) -> str | None:
    """A status page asked for lines the terminal does not have; *log_end* is
    the first line a log that failed lacks, when known."""
    start = int(page["start_line"])
    if requested < start:
        note = (
            f"Lines {requested} to {start - 1} are no longer kept, so this page starts at line "
            f"{start}"
        )
        if log is None:
            return f"{note}."
        if complete:
            return f"{note}; every line the program printed is in the log {log}."
        if log_end is not None and log_end >= start:
            return f"{note}; they are in the log {log}."
        if log_end is None:
            return f"{note}; the log {log} has the program's output until writing it failed."
        if log_end <= requested:
            return f"{note}, and writing the log {log} failed before them."
        return (
            f"{note}; the log {log} has lines {requested} to {log_end - 1}, and writing it "
            "failed before the later ones."
        )
    total = page.get("total_lines")
    if isinstance(total, int) and requested >= total:
        has = f"has lines up to {total - 1}" if total else "has no lines yet"
        return f"Line {requested} does not exist yet: the terminal {has}."
    return None


def _unseen_from(snapshot: Mapping[str, Any], attached: bool = True) -> int:
    """The first history line the reader of *snapshot* has not seen: the attached
    Session has seen what its results and messages showed; another reader is
    known to have seen nothing."""
    seen = snapshot.get("seen_line")
    return seen if attached and isinstance(seen, int) else 0


def _agent_state(info: TerminalInfo) -> str:
    """The state an Agent sees: running, exited, stopped or failed."""
    return _state_text(info.state, stopped=info.stopped)


def _agent_state_of(snapshot: Mapping[str, Any]) -> str:
    return _state_text(str(snapshot.get("state")), stopped=bool(snapshot.get("stopped")))


def _state_text(state: str, *, stopped: bool) -> str:
    if state == "error":
        return "failed"
    if state == "exited":
        return "stopped" if stopped else "exited"
    return "running"


def _attachment(info: TerminalInfo, owner: TerminalOwner) -> str:
    """Who holds the terminal: ``here`` (this Session), ``other`` or ``no`` (nobody)."""
    if info.attachment == owner:
        return "here"
    return "no" if info.attachment is None else "other"


def _terminal_facts(
    info: TerminalInfo, owner: TerminalOwner, *, full_program: bool = False
) -> JsonObject:
    facts: JsonObject = {
        "terminal_id": info.terminal_id,
        "computer_id": info.computer_id,
        "computer_name": info.computer_name,
        "computer_online": info.computer_online,
        "call_name": info.call_name,
        "program": _shown_program(info.program, full=full_program),
        "state": _agent_state(info),
        "exit_code": info.exit_code if info.finished else None,
        "attached": _attachment(info, owner),
    }
    return {key: value for key, value in facts.items() if value not in (None, "")}


def _shown_program(program: str, *, full: bool) -> str:
    protected = _layout_text(program)
    if full:
        return protected
    lines = protected.strip().splitlines()
    first = lines[0] if lines else program
    if len(lines) > 1 or len(first) > _PROGRAM_CHARS:
        return _prefix(first, _PROGRAM_CHARS - 3) + "..."
    return first


def _with_notes(data: JsonObject, notes: list[str]) -> JsonObject:
    if notes:
        existing = data.get("note")
        data["note"] = " ".join([*([existing] if isinstance(existing, str) else []), *notes])
    return data


def _capped_wait_note() -> str:
    """A capped wait timed out."""
    return (
        f"A wait lasts at most {TERMINAL_WAIT_MAX_SECONDS} seconds, so this one ended after "
        f"{TERMINAL_WAIT_MAX_SECONDS}; wait again to keep following the program."
    )


def _wait_seconds(
    arguments: JsonObject, *, default: float, zero: float | None = None
) -> tuple[float, list[str], bool]:
    """Return how long to wait in seconds, notes about reading the value, and whether
    the value was capped; *zero* is the wait a timeout of 0 means."""
    timeout = optional_number(arguments.get("timeout"), field_name="timeout", minimum=0)
    timeout_ms = optional_number(arguments.get("timeout_ms"), field_name="timeout_ms", minimum=0)
    seconds, note = resolve_timeout(timeout, timeout_ms, tool_name=TERMINAL_TOOL_NAME)
    notes = [note] if note else []
    if seconds is None:
        return default, notes, False
    if seconds == 0 and zero is not None:
        return zero, notes, False
    if seconds > TERMINAL_WAIT_MAX_SECONDS:
        return TERMINAL_WAIT_MAX_SECONDS, notes, True
    return seconds, notes, False


async def _wait_pattern(arguments: JsonObject) -> tuple[re.Pattern[str] | None, list[str]]:
    """The pattern a wait looks for, case-insensitive and with ``^``/``$`` at every line;
    invalid syntax is literal text."""
    raw = arguments.get("pattern")
    if raw is None or raw == "":
        return None, []
    if not isinstance(raw, str):
        raise ToolContractError("terminal was not run: pattern must be text, a regular expression.")
    try:
        pattern, problem = await prepare_pattern(raw, _PATTERN_FLAGS)
    except ValueError as error:
        raise ToolContractError(
            "terminal was not run: the terminal could not process pattern. Simplify the "
            "regular expression or escape special characters to match them literally."
        ) from error
    if problem is not None:
        return pattern, [
            f"pattern is not a valid regular expression ({problem}), so it was matched as "
            "literal text."
        ]
    return pattern, []


# Errors


def _call(action: str, terminal_id: str) -> str:
    return json.dumps({"action": action, "terminal_id": terminal_id})


def _terminal_label(info: TerminalInfo) -> str:
    label = " ".join(_layout_text(info.program).split())
    if len(label) > _TERMINAL_LABEL_CHARS:
        label = _prefix(label, _TERMINAL_LABEL_CHARS - 3) + "..."
    return f"{info.call_name}, {label}" if info.call_name else label


def _attached_terminals(
    terminal_manager: TerminalManager, owner: TerminalOwner
) -> list[TerminalInfo]:
    """The terminals attached to this Session, running ones first, newest first."""
    return sorted(
        (info for info in reversed(terminal_manager.list_terminals()) if info.attachment == owner),
        key=lambda info: info.finished,
    )


def _terminals_text(
    terminal_manager: TerminalManager, owner: TerminalOwner, *, allowed: set[str] | None = None
) -> str:
    """Name the terminals attached to this Session, running ones first, newest first."""
    attached = _attached_terminals(terminal_manager, owner)
    if allowed is not None:
        attached = [info for info in attached if info.computer_id in allowed]
    if not attached:
        if terminal_manager.list_terminals():
            return (
                "No terminal is attached to this Session; to see every terminal, call terminal "
                '{"action": "list"}.'
            )
        return "No terminal is open."
    if len(attached) == 1:
        only = attached[0]
        return (
            f"The terminal attached to this Session is {only.terminal_id} "
            f"({_agent_state(only)}: {_terminal_label(only)}); repeat the call with "
            f'terminal_id "{only.terminal_id}".'
        )
    shown = "; ".join(
        f"{info.terminal_id} ({_agent_state(info)}: {_terminal_label(info)})"
        for info in attached[:_LISTED_TERMINALS]
    )
    more = (
        ' To see all of them, call terminal {"action": "list"}.'
        if len(attached) > _LISTED_TERMINALS
        else ""
    )
    return (
        f"Terminals attached to this Session: {shown}. Repeat the call with one of them as "
        f"terminal_id.{more}"
    )


def _not_found_message(
    terminal_manager: TerminalManager,
    owner: TerminalOwner,
    terminal_id: str,
    *,
    allowed: set[str] | None = None,
) -> str:
    attached = _attached_terminals(terminal_manager, owner)
    if allowed is not None:
        attached = [info for info in attached if info.computer_id in allowed]
    named = (
        " Terminals attached to this Session: "
        + "; ".join(
            f"{info.terminal_id} ({_agent_state(info)}: {_terminal_label(info)})"
            for info in attached[:_LISTED_TERMINALS]
        )
        + "."
        if attached
        else ""
    )
    return (
        f"No terminal with the id {terminal_id} is open: the id is wrong, or its program "
        f"ended more than {_FINISHED_MINUTES} minutes ago and the terminal was removed. Its "
        f"output log, if a result named one, is kept for {_LOG_RETENTION_HOURS} hours after "
        f'the program ended.{named} To see all terminals, call terminal {{"action": "list"}}.'
    )


def _not_owned_message(terminal_manager: TerminalManager, terminal_id: str, action: str) -> str:
    info = _find(terminal_manager, terminal_id)
    status = f"terminal {_call('status', terminal_id)}"
    if info is not None and info.attachment is not None:
        return (
            f"{terminal_id} is attached to another Session; only that Session can wait for it, "
            f"type into it, resize it or kill it. Nothing was done. To read its screen, call "
            f"{status}."
        )
    return (
        f"{terminal_id} is not attached to this Session, so {action} was not done. Attach it "
        f"with terminal {_call('attach', terminal_id)}, then repeat the call."
    )


def _not_attached_text(info: TerminalInfo, terminal_id: str) -> str:
    if info.attachment is None:
        return (
            f"To type into it or wait for it, attach it first with terminal "
            f"{_call('attach', terminal_id)}."
        )
    return "It is attached to another Session; only that Session can type into it or wait for it."


def _closed_message(terminal_manager: TerminalManager, terminal_id: str, action: str) -> str:
    info = _find(terminal_manager, terminal_id)
    ended = "has ended"
    if info is not None and info.exit_code is not None:
        state = _state_text("error" if info.state == "error" else "exited", stopped=info.stopped)
        ended = f"has ended ({state}, exit code {info.exit_code})"
    done = "the input was not sent" if action == "input" else f"{action} was not done"
    message = (
        f"The program in {terminal_id} {ended}, so {done}. To read its last screen, call "
        f"terminal {_call('status', terminal_id)}."
    )
    if info is not None:
        message += ' To run the program again, call terminal with action "start".'
    return message


def _background_task_refusal(context: ToolContext, task_id: str, action: str) -> str | None:
    """Refuse the id of a background command or Sub-Agent, which ``background_tasks`` serves.

    A ``kill`` gets the call that stops the task; every other action the one that shows it.
    """
    if task_id.startswith(COMMAND_ID_PREFIX):
        task = "a background command"
    elif task_id.startswith(SUBAGENT_ID_PREFIX):
        task = "a Sub-Agent"
    else:
        return None
    refusal = f"{task_id} is {task}, not a terminal. Nothing was changed."
    # Its exact call works without loading it first, so it is named whenever the
    # Agent can call it, as the shell results name it (``named_tools``).
    if not context.can_call(BACKGROUND_TASKS_TOOL_NAME):
        return refusal
    call = json.dumps({"action": "stop" if action == "kill" else "status", "id": task_id})
    return (
        f"{refusal} Use {BACKGROUND_TASKS_TOOL_NAME} for it, such as "
        f"{BACKGROUND_TASKS_TOOL_NAME} {call}."
    )


def _capacity_message(error: TerminalCapacityError, terminals: list[TerminalInfo]) -> str:
    named = "; ".join(f"{info.terminal_id} ({_terminal_label(info)})" for info in terminals)
    stop = (
        f" Your running terminals: {named}. Stop one you no longer need with terminal action "
        '"kill" and its terminal_id from this list, then start again.'
        if terminals
        else " Ask the user to close terminals they no longer need, then start again."
    )
    if error.scope == "session":
        return (
            f"This Session already runs {error.limit} terminals, the most it can run at once, "
            f"so no terminal was started.{stop}"
        )
    if error.scope == "global":
        return (
            f"{error.limit} terminals already run, the most vBot runs at once, so no terminal "
            f"was started.{stop}"
        )
    return str(error)


def _unpassable_argument_message(program: str, value: str) -> str:
    """start's batch program cannot receive the argument *value* through cmd.exe.

    The argument is named by its text: the command can have been split into
    words before args, so a position would point at the wrong one.
    """
    breaks = "\n" in value or "\r" in value
    nul = "\0" in value
    if len(value) > _ARGUMENT_CHARS:
        value = _prefix(value, _ARGUMENT_CHARS - 3) + "..."
    what = " and ".join(
        part for part, present in (("a line break", breaks), ("a NUL character", nul)) if present
    )
    plural = " and ".join(
        part for part, present in (("line breaks", breaks), ("NUL characters", nul)) if present
    )
    return (
        f"No terminal was started: {program} is a batch program (.cmd or .bat), which runs "
        f"through cmd.exe, and cmd.exe cannot pass the argument "
        f"{json.dumps(value, ensure_ascii=False)} to it because it contains {what}. Pass that "
        f"text without {plural}, or leave it out and send it with the input action once the "
        "program is ready."
    )


def _not_found_program_message(error: FileNotFoundError, arguments: JsonObject) -> str:
    program = error.filename or arguments.get("command") or "the requested program"
    return (
        f"Program {program} was not found, so no terminal was started. Pass the program's full "
        "path as command, or omit command to start the user's default shell and run it there."
    )


# Access


def _find(terminal_manager: TerminalManager, terminal_id: str) -> TerminalInfo | None:
    return next(
        (info for info in terminal_manager.list_terminals() if info.terminal_id == terminal_id),
        None,
    )


def _terminal_info(terminal_manager: TerminalManager, terminal_id: str) -> TerminalInfo:
    info = _find(terminal_manager, terminal_id)
    if info is None:
        raise TerminalNotFoundError(f"Terminal Session not found: {terminal_id}")
    return info


def _unknown_key_message(key: str) -> str:
    return (
        f'terminal was not run: key "{key}" is not a named key. Named keys: '
        f"{TERMINAL_KEY_SUMMARY}. Type other characters as text, or send exact sequences as data."
    )
