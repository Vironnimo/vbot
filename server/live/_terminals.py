"""Coding Terminals of a Live call: starting programs, typing, keys, and reading.

Live starts Codex and Claude Code through ``terminal.start`` with the program's
command alone. A task never becomes part of a command line: on Windows the
programs often resolve to ``.cmd`` shims, where quotes, ``&`` or ``%`` in free
text can escape into the shell. Live waits until the program shows its own
input line, types the task through guarded Terminal input (bracketed paste when
the program enabled it, control characters rejected, the screen revision
checked), and sends Enter separately once the input line shows the text. Every
write, a key included, names the program, so the Terminal manager refuses it
once the program no longer runs and the shell would receive it. Live never
types while the screen shows the shell, a menu or a startup question, and
confirms a startup question with Enter only while the answer its guidance
names is selected.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from core.model_tasks.live import live_failure, live_success
from core.tools.call_syntax import spelling
from core.tools.live import (
    MAX_LIVE_TEXT_CHARS,
    TOOL_MANAGE_TERMINALS,
    TOOL_READ_OUTPUT,
)
from core.utils.file_status import is_dir_strict
from core.utils.paths import model_path
from core.utils.workers import OwnerWorkerPools
from server.live._context import (
    UNCERTAIN_DELIVERY,
    VOICE_STOPPED,
    JsonObject,
    LiveContext,
    LiveToolError,
    count_phrase,
    join_words,
    live_layout_text,
    live_slice,
    text_field,
)
from server.live._programs import (
    CliPrompt,
    CodingProgram,
    program_input_visible,
    program_prompt,
    program_ready,
    program_start_failure,
    program_text_pending,
    selected_answer,
)
from server.live._targets import (
    TERMINAL,
    LiveCatalog,
    LiveRefs,
    coding_program,
    terminal_label,
    terminal_title,
)
from server.live._terminal_layout import (
    FINISHED_STATES,
    LiveTerminalLayout,
    action_target,
)
from server.rpc.errors import RPC_ERROR_TERMINAL_PROGRAM_NOT_RUNNING, RpcError

_LOGGER = logging.getLogger("vbot.server.live")
_WORKDIR_WORKERS = OwnerWorkerPools[Path](name="live-terminal-directory", max_workers=1)

KEY_SEQUENCES = {
    "enter": "\r",
    "escape": "\x1b",
    "tab": "\t",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "left": "\x1b[D",
    "right": "\x1b[C",
    "ctrl-c": "\x03",
}
_KEY_LABELS = {
    "enter": "Enter",
    "escape": "Escape",
    "tab": "Tab",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "ctrl-c": "Ctrl+C",
}
_PASTE_START = "\x1b[200~"
_PASTE_END = "\x1b[201~"
# Terminal states in which the shell runs and its program may have ended.
_RUNNING = frozenset({"ready", "working"})
_STATE_WORDS = {
    "starting": "starting",
    "ready": "idle",
    "working": "working",
    "exited": "exited",
    "error": "failed",
}
# The Terminal manager's message when input was based on an older screen.
_STALE_SCREEN = "Terminal screen changed"
_INPUT_ATTEMPTS = 3
_MAX_SCREEN_CHARS = 8_000


@dataclass(frozen=True)
class TerminalTimings:
    """How Live waits for a coding program before typing into it."""

    # How often the screen is read while waiting for the program.
    poll_seconds: float = 0.05
    ready_timeout_seconds: float = 25.0
    stable_seconds: float = 0.8
    # How long typed text may take to show before Enter is given up.
    echo_timeout_seconds: float = 1.5


@dataclass(frozen=True)
class _Snapshot:
    screen: str
    display: str
    revision: int | None
    bracketed_paste: bool
    finished: bool


@dataclass(frozen=True)
class _Outcome:
    """What happened to one Terminal of a start or a message."""

    status: str
    prompt: CliPrompt | None = None
    detail: str = ""


def terminal_state(item: JsonObject) -> str:
    state = str(item.get("state") or "")
    return _STATE_WORDS.get(state, state or "unknown")


def terminal_line(ref: str, item: JsonObject, *, program_running: bool | None = None) -> str:
    """One overview line: ref, program, call name, folder, state.

    ``program_running`` False marks a coding Terminal whose program ended or
    never started: its shell is still open, so its state alone says idle.
    """
    program = coding_program(item)
    parts = [ref, program.label if program else terminal_label(item)]
    call_name = item.get("call_name")
    if isinstance(call_name, str) and call_name and program is not None:
        parts.append(call_name)
    folder = item.get("workdir")
    if isinstance(folder, str) and folder:
        parts.append(f"in {model_path(folder)}")
    if program is not None and program_running is False and item.get("state") in _RUNNING:
        return f"{' '.join(parts)}: {program.label} is not running; only the command line is open"
    return f"{' '.join(parts)}: {terminal_state(item)}"


def text_problem(text: str) -> str | None:
    """Why *text* cannot be typed into a Terminal, or ``None``."""
    if len(text) > MAX_LIVE_TEXT_CHARS:
        return f"The text is longer than {MAX_LIVE_TEXT_CHARS} characters."
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        return "The text contains control characters; send plain text only."
    return None


class LiveTerminals:
    """Coding Terminal operations for one Live call's Tool executions.

    Layout actions of the ``terminal`` Tool go to :class:`LiveTerminalLayout`.
    """

    def __init__(
        self,
        ctx: LiveContext,
        refs: LiveRefs,
        *,
        timings: TerminalTimings,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ctx = ctx
        self._refs = refs
        self._timings = timings
        self._sleep = sleep
        self._clock = clock
        self._layout = LiveTerminalLayout(ctx, refs)
        # Terminals a start is still typing its task into.
        self._typing: set[str] = set()

    # -- start_coding_terminal --------------------------------------------

    async def start(
        self,
        *,
        program: CodingProgram,
        count: int,
        folder: str,
        task: str,
        catalog: LiveCatalog,
    ) -> JsonObject:
        """Start *count* Terminals running *program*, then type *task* into each."""
        if task and (problem := text_problem(task)):
            raise LiveToolError(
                "invalid_task",
                f"{problem} Call start_coding_terminal again with the task as plain text.",
            )
        workdir = await self._workdir(folder, catalog)
        self._ctx.ensure_active()
        started: list[str] = []
        titles: dict[str, str] = {}
        try:
            for _ in range(count):
                self._ctx.ensure_active()
                params: JsonObject = {"command": program.command, "workdir": workdir}
                result = await self._ctx.call("terminal.start", params)
                terminal_id = str(result["terminal"]["terminal_id"])
                started.append(terminal_id)
                titles[terminal_id] = terminal_title(result["terminal"])
        except Exception as exc:
            catalog.forget_terminals()
            return self._start_failure(program, count, started, exc)
        catalog.forget_terminals()
        refs = [self._refs.terminal(terminal_id, titles[terminal_id]) for terminal_id in started]
        head = (
            f"Started {program.label} in {count_phrase(len(refs), 'Terminal')} in "
            f"{model_path(workdir)}: {', '.join(refs)}."
        )
        if not await self._layout.show_quietly("show", terminal_id=started[0]):
            head += " The app did not switch to it."
        # Waiting for the programs takes up to the ready timeout: other calls run
        # meanwhile, but none writes to these Terminals until the program is
        # ready and the task is typed.
        self._typing.update(started)
        try:
            self._ctx.let_others_run()
            outcomes = [
                _outcome(item)
                for item in await asyncio.gather(
                    *(
                        self._start_task(terminal_id, program, task)
                        if task
                        else self._await_ready(terminal_id, program)
                        for terminal_id in started
                    ),
                    return_exceptions=True,
                )
            ]
        finally:
            self._typing.difference_update(started)
        timeout = self._timings.ready_timeout_seconds
        done = "sent" if task else "ready"
        report = (
            _task_report(program, refs, outcomes, timeout_seconds=timeout)
            if task
            else _ready_report(program, refs, outcomes, timeout_seconds=timeout)
        )
        if all(outcome.status == done for outcome in outcomes):
            return live_success(f"{head} {report}")
        # The Terminals run, but the program or the call's task is not ready in
        # every one of them.
        return live_failure("partial", f"{head} {report}")

    def _start_failure(
        self, program: CodingProgram, count: int, started: list[str], exc: Exception
    ) -> JsonObject:
        if isinstance(exc, LiveToolError | RpcError):
            reason = exc.message
            uncertain = isinstance(exc, RpcError) and exc.code == "internal_error"
        else:
            _LOGGER.exception("Live Terminal start failed unexpectedly")
            reason = "The start failed unexpectedly."
            uncertain = True
        title = terminal_title({"launch_command": program.command})
        refs = [self._refs.terminal(terminal_id, title) for terminal_id in started]
        done = f"Started {program.label} in {join_words(refs)}; " if refs else ""
        if uncertain:
            return live_failure(
                "partial" if refs else "start_failed",
                f"{done}Could not confirm whether Terminal {len(refs) + 1} of {count} started. "
                "No task was typed. Check overview before starting another Terminal.",
            )
        if not done:
            done = "No Terminal was started; "
        message = (
            f"{done}starting Terminal {len(refs) + 1} of {count} failed: {reason} Nothing was "
            "retried and no task was typed."
        )
        return live_failure("partial" if refs else "start_failed", message)

    async def _start_task(self, terminal_id: str, program: CodingProgram, task: str) -> _Outcome:
        readiness = await self._await_ready(terminal_id, program)
        if readiness.status != "ready":
            return readiness
        return await self._type(terminal_id, program, task)

    async def _await_ready(self, terminal_id: str, program: CodingProgram) -> _Outcome:
        """Poll until the program is ready or asks a startup question on a stable screen."""
        timings = self._timings
        deadline = self._clock() + timings.ready_timeout_seconds
        last_screen: str | None = None
        stable_since = self._clock()
        while True:
            self._ctx.ensure_active()
            snapshot = await self._read(terminal_id)
            now = self._clock()
            if snapshot.finished:
                return _Outcome("exited")
            if snapshot.screen != last_screen:
                last_screen = snapshot.screen
                stable_since = now
            stable = now - stable_since >= timings.stable_seconds
            prompt = program_prompt(program, snapshot.screen)
            if stable and prompt is not None:
                return _Outcome("prompt", prompt=prompt)
            if stable and program_ready(program, snapshot.screen):
                return _Outcome("ready")
            if stable and program_start_failure(program, snapshot.screen) is not None:
                return _Outcome(
                    "not_started",
                    detail=program_start_failure(program, snapshot.display) or "(no output)",
                )
            if now >= deadline:
                return _Outcome("not_ready", prompt=prompt)
            await self._sleep(timings.poll_seconds)

    async def _workdir(self, folder: str, catalog: LiveCatalog) -> str:
        if folder:
            path = Path(folder)
            # A tilde can also be part of a Project name without a matching home directory.
            with contextlib.suppress(RuntimeError):
                path = path.expanduser()
            if path.is_absolute():
                try:
                    is_directory = await _WORKDIR_WORKERS.for_owner(path).run(is_dir_strict, path)
                except OSError as exc:
                    raise LiveToolError(
                        "folder_unavailable",
                        f'No Terminal was started. vBot could not check the folder "{folder}". '
                        "Check that vBot can access it, then try again.",
                    ) from exc
                if is_directory:
                    return str(path)
                raise LiveToolError(
                    "folder_not_found",
                    f'No Terminal was started. The folder "{folder}" is not an existing '
                    "directory. Pass an existing absolute folder path or the intended Project.",
                )
            key = spelling(folder)
            projects = await catalog.projects()
            exact = [
                project
                for project in projects
                if project.folder
                and folder.casefold() in {project.name.casefold(), project.project_id.casefold()}
            ]
            matches = exact or [
                project
                for project in projects
                if project.folder
                and key
                and key in {spelling(project.name), spelling(project.project_id)}
            ]
            if len(matches) == 1:
                return matches[0].folder
            if len(matches) > 1:
                choices = ", ".join(f"{p.name} ({p.project_id})" for p in matches)
                raise LiveToolError(
                    "ambiguous_folder",
                    f'No Terminal was started. "{folder}" matches several Projects: {choices}. '
                    "Pass the intended Project id or an existing absolute folder path.",
                )
            names = ", ".join(project.name for project in projects[:12])
            listed = f" Projects: {names}." if names else ""
            raise LiveToolError(
                "folder_not_found",
                f'No Project or existing folder matches "{folder}".{listed} Ask the user which '
                "Project or folder to use, then call start_coding_terminal again with it as "
                "folder.",
            )
        project = await catalog.selected_project()
        if project is not None and project.folder:
            return project.folder
        raise LiveToolError(
            "folder_missing",
            "No Terminal was started. The app has no selected Project with a folder. "
            "Pass a Project name or an existing absolute folder path as folder.",
        )

    # -- send_message, read, stop ------------------------------------------

    async def send(self, terminal: JsonObject, text: str) -> JsonObject:
        """Type *text* into a coding Terminal and send it with Enter."""
        ref, program = self._writable(terminal, "send_message")
        if problem := text_problem(text):
            raise LiveToolError(
                "invalid_text", f"{problem} Call send_message again with the message as text."
            )
        try:
            outcome = await self._type(str(terminal["terminal_id"]), program, text)
        except LiveToolError:
            raise
        except RpcError as exc:
            return live_failure(
                "send_failed",
                f"Nothing was sent to {ref}: {exc.message} Call read_output with {ref}.",
            )
        except Exception:
            _LOGGER.exception("Live Terminal message failed unexpectedly")
            return live_failure(
                "send_failed", f"Sending to {ref} failed unexpectedly. {UNCERTAIN_DELIVERY}"
            )
        if outcome.status == "sent":
            return live_success(f"Sent to {ref} ({program.label}).")
        return live_failure("not_sent", _message_problem(ref, program, outcome))

    async def read(self, terminal: JsonObject) -> JsonObject:
        """The coding Terminal's screen as quoted text."""
        ref, program = self._coding(terminal, TOOL_READ_OUTPUT)
        snapshot = await self._read(str(terminal["terminal_id"]))
        lines = live_layout_text(snapshot.display).rstrip().splitlines()
        screen = "\n".join(line.rstrip() for line in lines)
        truncated = len(screen) > _MAX_SCREEN_CHARS
        screen = live_slice(screen, -_MAX_SCREEN_CHARS, len(screen))
        state = "exited" if snapshot.finished else terminal_state(terminal)
        quoted = "\n".join(f"> {line}" if line else ">" for line in screen.splitlines())
        head = f"{ref} ({program.label}), {state}. Screen"
        head += ", last part" if truncated else ""
        return live_success(f"{head}, quoted:\n{quoted or '> (empty)'}")

    async def interrupt(self, terminal: JsonObject) -> JsonObject:
        """Press the program's interrupt key."""
        ref, program = self._writable(terminal, "stop")
        return await self._press(terminal, ref, program, program.interrupt_key, tool="stop")

    # -- terminal -----------------------------------------------------------

    async def run_action(self, arguments: JsonObject, catalog: LiveCatalog) -> JsonObject:
        """Run one ``terminal`` Tool action."""
        action = str(arguments.get("action") or "")
        if action != "key":
            return await self._layout.run(action, arguments, catalog)
        target = await action_target(arguments, action, {TERMINAL}, self._refs, catalog)
        terminal = target.terminal
        assert terminal is not None
        ref = self._refs.terminal(str(terminal["terminal_id"]), terminal_title(terminal))
        key = text_field(arguments, "key")
        if key not in KEY_SEQUENCES:
            raise LiveToolError(
                "missing_key",
                f"No key was pressed in {ref}. Pass the intended key: {', '.join(KEY_SEQUENCES)}.",
            )
        ref, program = self._writable(terminal, TOOL_MANAGE_TERMINALS)
        return await self._press(terminal, ref, program, key, tool=TOOL_MANAGE_TERMINALS)

    # -- shared -------------------------------------------------------------

    def _coding(self, terminal: JsonObject, tool: str) -> tuple[str, CodingProgram]:
        ref = self._refs.terminal(str(terminal["terminal_id"]), terminal_title(terminal))
        program = coding_program(terminal)
        if program is None:
            raise LiveToolError(
                "not_a_coding_terminal",
                f"{ref} does not run Codex or Claude Code; {tool} works only with coding "
                "Terminals. Use open to show it to the user.",
            )
        return ref, program

    def _writable(self, terminal: JsonObject, tool: str) -> tuple[str, CodingProgram]:
        """A coding Terminal no start is still typing into; nothing else may write there."""
        ref, program = self._coding(terminal, tool)
        if str(terminal["terminal_id"]) in self._typing:
            raise LiveToolError(
                "terminal_busy",
                f"{program.label} in {ref} is still starting and its task is not typed yet, so "
                f"nothing was done. The start reports when the task is sent; then call {tool} "
                "again if still needed.",
            )
        return ref, program

    async def _press(
        self, terminal: JsonObject, ref: str, program: CodingProgram, key: str, *, tool: str
    ) -> JsonObject:
        terminal_id = str(terminal["terminal_id"])
        label = _KEY_LABELS[key]
        for _ in range(_INPUT_ATTEMPTS):
            self._ctx.ensure_active()
            snapshot = await self._read(terminal_id)
            if snapshot.finished:
                raise LiveToolError("terminal_exited", f"{ref} has exited; no key was pressed.")
            if key == "enter" and (refusal := _unconfirmed_answer(program, ref, snapshot)):
                return refusal
            try:
                await self._input(terminal_id, KEY_SEQUENCES[key], snapshot.revision, program)
            except RpcError as exc:
                if _STALE_SCREEN in exc.message:
                    continue
                if exc.code == RPC_ERROR_TERMINAL_PROGRAM_NOT_RUNNING:
                    return live_failure(
                        "program_not_running",
                        f"{label} was not pressed: {program.label} no longer runs in {ref}, so the "
                        f"key would reach its shell. Call read_output with {ref} to see its "
                        "screen.",
                    )
                return live_failure(
                    "key_failed", f"{label} was not pressed in {ref}: {exc.message}"
                )
            if tool == "stop":
                return live_success(
                    f"Pressed {label} in {ref} to interrupt it. Call read_output with {ref} to "
                    "check that "
                    "it stopped."
                )
            return live_success(
                f"Pressed {label} in {ref}. Call read_output with {ref} to see the result."
            )
        return live_failure(
            "screen_busy",
            f"{ref} kept changing its screen, so {label} was not pressed. Call {tool} again.",
        )

    async def _type(self, terminal_id: str, program: CodingProgram, text: str) -> _Outcome:
        """Type *text* at the program's input line, then send Enter once the line shows it."""
        for _ in range(_INPUT_ATTEMPTS):
            self._ctx.ensure_active()
            snapshot = await self._read(terminal_id)
            if snapshot.finished:
                return _Outcome("exited")
            if not program_input_visible(program, snapshot.screen):
                return _Outcome("not_at_input", prompt=program_prompt(program, snapshot.screen))
            if snapshot.bracketed_paste:
                data = f"{_PASTE_START}{text}{_PASTE_END}"
            else:
                # Without paste mode each line break would send a line on its own.
                data = re.sub(r"[\r\n]+", " ", text)
            try:
                await self._input(terminal_id, data, snapshot.revision, program)
            except RpcError as exc:
                if exc.code == RPC_ERROR_TERMINAL_PROGRAM_NOT_RUNNING:
                    return _Outcome("not_running")
                if _STALE_SCREEN not in exc.message:
                    raise
                continue
            break
        else:
            return _Outcome("busy")
        # Text and Enter in one burst only fill the input line: Enter follows
        # as soon as the program shows the text.
        deadline = self._clock() + self._timings.echo_timeout_seconds
        while self._clock() < deadline:
            await self._sleep(self._timings.poll_seconds)
            self._ctx.ensure_active()
            snapshot = await self._read(terminal_id)
            if snapshot.finished:
                return _Outcome("typed_program_ended")
            if not program_text_pending(program, snapshot.screen, text):
                # The echo may still be on its way; a menu that appeared never matches.
                continue
            try:
                await self._input(terminal_id, KEY_SEQUENCES["enter"], snapshot.revision, program)
            except RpcError as exc:
                if exc.code == RPC_ERROR_TERMINAL_PROGRAM_NOT_RUNNING:
                    return _Outcome("typed_program_ended")
                if _STALE_SCREEN in exc.message:
                    continue
                return _Outcome("typed_not_sent", detail=exc.message)
            return _Outcome("sent")
        return _Outcome("typed_unconfirmed")

    async def _read(self, terminal_id: str) -> _Snapshot:
        snapshot = await self._ctx.call("terminal.read", {"terminal_id": terminal_id})
        summary = snapshot.get("terminal")
        summary = summary if isinstance(summary, dict) else {}
        revision = summary.get("screen_revision")
        return _Snapshot(
            screen=str(snapshot.get("screen") or ""),
            display=str(snapshot.get("live_screen", snapshot.get("screen")) or ""),
            revision=revision
            if isinstance(revision, int) and not isinstance(revision, bool)
            else None,
            bracketed_paste=snapshot.get("bracketed_paste") is True,
            finished=summary.get("state") in FINISHED_STATES,
        )

    async def _input(
        self, terminal_id: str, data: str, revision: int | None, program: CodingProgram
    ) -> None:
        # The manager writes only while the program runs, never into its shell.
        params: JsonObject = {
            "terminal_id": terminal_id,
            "data": data,
            "expected_program": program.command,
        }
        if revision is not None:
            # The manager rejects the input if the screen changed since this read.
            params["expected_screen_revision"] = revision
        await self._ctx.call("terminal.input", params)


def _unconfirmed_answer(program: CodingProgram, ref: str, snapshot: _Snapshot) -> JsonObject | None:
    """Why Enter must not confirm the startup question on screen, or ``None``.

    Live's guidance selects one answer by keys; Enter confirms it only while it
    is the selected one, never an answer that moved there by position.
    """
    prompt = program_prompt(program, snapshot.screen)
    if prompt is None:
        return None
    answer = selected_answer(program, snapshot.screen)
    if answer is not None and answer.startswith(prompt.choice):
        return None
    shown = selected_answer(program, snapshot.display, display=True)
    selected = f'"{shown}" selected' if shown else "no visible answer selected"
    return live_failure(
        "answer_not_selected",
        f'{program.label} in {ref} has {selected}, not "{prompt.choice}", so Enter was not '
        f'pressed. To answer "{prompt.choice}", press up or down with manage_terminals until '
        "read_output with "
        f"{ref} shows it selected, then press Enter. Other answers are for the user to choose in "
        "the app.",
    )


def _outcome(item: _Outcome | BaseException) -> _Outcome:
    if isinstance(item, _Outcome):
        return item
    if isinstance(item, LiveToolError):
        return _Outcome("stopped" if item.code == VOICE_STOPPED else "failed", detail=item.message)
    if isinstance(item, RpcError):
        return _Outcome("failed", detail=item.message)
    if isinstance(item, Exception):
        _LOGGER.error("Live task typing failed unexpectedly", exc_info=item)
        return _Outcome("uncertain")
    raise item


def _task_report(
    program: CodingProgram,
    refs: list[str],
    outcomes: list[_Outcome],
    *,
    timeout_seconds: float,
) -> str:
    """Sentences grouping the Terminals by what happened to the task."""
    groups: dict[tuple[str, str, str], list[str]] = {}
    for ref, outcome in zip(refs, outcomes, strict=True):
        kind = outcome.prompt.kind if outcome.prompt else ""
        groups.setdefault((outcome.status, kind, outcome.detail), []).append(ref)
    sentences = []
    for (status, kind, detail), members in groups.items():
        prompt = next((item for item in program.prompts if item.kind == kind), None)
        sentences.append(_task_sentence(program, members, status, prompt, detail, timeout_seconds))
    return " ".join(sentences)


def _task_sentence(
    program: CodingProgram,
    refs: list[str],
    status: str,
    prompt: CliPrompt | None,
    detail: str,
    timeout_seconds: float,
) -> str:
    who = join_words(refs)
    first = refs[0]
    later = f'send_message with {{"target": "{first}", "text": "<the task>"}}'
    # The next calls name the first Terminal; the others need the same.
    others = f" Do the same for {join_words(refs[1:])}." if len(refs) > 1 else ""
    if status == "sent":
        return f"Typed the task into {who} and sent it."
    if status == "not_started":
        return (
            f"{program.label} did not start in {who}, so the task was not typed. The Terminal "
            f'shows: "{detail}" Tell the user.'
        )
    if prompt is not None and status in {"prompt", "not_ready", "not_at_input"}:
        return f"{_prompt_sentence(program, who, first, prompt)} Afterwards, call {later}.{others}"
    if status == "not_ready":
        return (
            f"{who} did not show {program.label}'s input line within "
            f"{round(timeout_seconds)} seconds, so the task was not typed. "
            f"Call read_output with {first} to check it, then {later}.{others}"
        )
    if status == "exited":
        return f"{who} ended before {program.label} was ready; the task was not typed."
    if status == "not_running":
        return (
            f"{program.label} no longer runs in {who}, so the task was not typed. Call "
            "read_output with "
            f"{first} to see why."
        )
    if status in {"not_at_input", "busy"}:
        return (
            f"{who} did not show {program.label}'s input line, so the task was not typed. Call "
            f"read_output with {first}, then {later}.{others}"
        )
    if status == "typed_program_ended":
        return f"{program.label} ended in {who} after the task was typed; it was not sent."
    if status == "typed_unconfirmed":
        return (
            f"The task was typed into {who}, but {program.label}'s input line does not show it, "
            f"so it was not sent. Call read_output with {first} to see the screen.{others}"
        )
    if status == "typed_not_sent":
        return (
            f"The task was typed into {who} but not sent ({detail or 'Enter failed'}). Call "
            f"read_output with {first}; if its input line shows the task, call manage_terminals "
            "with "
            f'{{"action": "key", "target": "{first}", "key": "enter"}} to send it.{others}'
        )
    if status == "stopped":
        return f"The voice call ended before the task was typed into {who}."
    if status == "uncertain":
        return f"Typing the task into {who} failed unexpectedly. {UNCERTAIN_DELIVERY}"
    return (
        f"The task was not typed into {who}: {detail} Call read_output with {first}, then "
        f"{later}.{others}"
    )


def _ready_report(
    program: CodingProgram,
    refs: list[str],
    outcomes: list[_Outcome],
    *,
    timeout_seconds: float,
) -> str:
    """Sentences grouping the Terminals by whether the program is ready in them."""
    groups: dict[tuple[str, str, str], list[str]] = {}
    for ref, outcome in zip(refs, outcomes, strict=True):
        kind = outcome.prompt.kind if outcome.prompt else ""
        groups.setdefault((outcome.status, kind, outcome.detail), []).append(ref)
    sentences = []
    for (status, kind, detail), members in groups.items():
        who, first = join_words(members), members[0]
        prompt = next((item for item in program.prompts if item.kind == kind), None)
        if status == "ready":
            sentences.append(f"{program.label} is ready in {who}.")
        elif prompt is not None:
            sentences.append(_prompt_sentence(program, who, first, prompt, consequence=""))
        elif status == "not_started":
            sentences.append(
                f'{program.label} did not start in {who}. The Terminal shows: "{detail}" Tell '
                "the user."
            )
        elif status == "not_ready":
            sentences.append(
                f"{who} did not show {program.label}'s input line within "
                f"{round(timeout_seconds)} seconds. Call read_output with {first} to check it."
            )
        elif status == "exited":
            sentences.append(f"{who} ended before {program.label} was ready.")
        elif status == "stopped":
            sentences.append(f"The voice call ended before {program.label} was ready in {who}.")
        elif status == "uncertain":
            sentences.append(f"Checking {who} failed unexpectedly. Call read_output with {first}.")
        else:
            sentences.append(f"Checking {who} failed: {detail} Call read_output with {first}.")
    return " ".join(sentences)


def _prompt_sentence(
    program: CodingProgram,
    who: str,
    first: str,
    prompt: CliPrompt,
    *,
    consequence: str = ", so the task was not typed",
) -> str:
    keys = " then ".join(
        f'{{"action": "key", "target": "{first}", "key": "{key}"}}' for key in prompt.keys
    )
    if prompt.kind == "trust":
        return (
            f"{program.label} in {who} asks whether to trust the folder{consequence}. Ask the "
            f"user; if they agree, call manage_terminals with {keys}."
        )
    if prompt.kind == "update":
        return (
            f"{program.label} in {who} offers an update and waits{consequence}. Ask the user; "
            f"to skip the update, call manage_terminals with {keys}."
        )
    return (
        f"{program.label} in {who} asks a question{consequence}. Call read_output with {first} and "
        "ask the user."
    )


def _message_problem(ref: str, program: CodingProgram, outcome: _Outcome) -> str:
    if outcome.status == "exited":
        return f"{ref} has exited; nothing was sent."
    if outcome.prompt is not None:
        return (
            f"{program.label} in {ref} is asking a startup question, so nothing was sent. Call "
            f"read_output with {ref} and ask the user how to answer."
        )
    if outcome.status == "not_running":
        return (
            f"{program.label} no longer runs in {ref}, so nothing was sent. Call read_output with "
            f"{ref} "
            "to see its screen."
        )
    if outcome.status in {"not_at_input", "busy"}:
        return (
            f"{ref} does not show {program.label}'s input line right now (it may be showing a "
            f"menu or question), so nothing was sent. Call read_output with {ref} to see its "
            "screen."
        )
    if outcome.status == "typed_program_ended":
        return f"{program.label} ended in {ref} after the message was typed; nothing was sent."
    if outcome.status == "typed_unconfirmed":
        return (
            f"The message was typed into {ref}, but {program.label}'s input line does not show "
            f"it, so it was not sent. Call read_output with {ref} to see the screen."
        )
    return (
        f"The message was typed into {ref} but not sent ({outcome.detail or 'Enter failed'}). "
        f"Call read_output with {ref}; if its input line shows the message, call manage_terminals "
        "with "
        f'{{"action": "key", "target": "{ref}", "key": "enter"}} to send it.'
    )
