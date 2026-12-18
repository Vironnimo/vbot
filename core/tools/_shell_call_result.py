"""Build shell Tool results and confirm the recovery checkpoint for a background handoff."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.sessions import SessionAddress
from core.tools._background_tasks_arguments import BACKGROUND_TASKS_TOOL_NAME
from core.tools._shell_arguments import _ShellCall
from core.tools._shell_definition import SHELL_DEFAULT_WAIT_SECONDS
from core.tools._shell_display import record_command_stop
from core.tools._shell_results import (
    CONSUMED_SECRETS_NOTE,
    SHELL_TOOL_NAME,
    ToolNames,
    duration,
    ended_result,
    holding_stage,
    not_run_problem,
    output_encoding_note,
    powershell_start_problem,
    process_text,
    programmatic_output,
    running_output_note,
    running_output_text,
    silence_note,
    stop_action,
)
from core.tools.command_manager import CommandManager, CommandReport, DetachedStart
from core.tools.shell_hints import sleeps
from core.tools.tools import JsonObject, ToolContext, tool_failure, tool_success
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.subagents import SubAgentTree

_LOGGER = get_logger("tools.shell")


# A command that sleeps and runs this long while work that wakes the caller
# still runs is waiting for that work (Session, 2026-10-23: an Agent slept
# 45-270 seconds per call for 17 minutes while its Sub-Agents worked).
_WAITED_SECONDS = 20.0
# The waiting hint names at most this many of the caller's running tasks.
_WAITED_SHOWN = 5

_STEERING_BACKGROUND = (
    "An incoming message ended the wait. The command continues in the background as"
)


async def waited_hint(
    commands: CommandManager,
    subagents: SubAgentTree | None,
    context: ToolContext,
    report: CommandReport,
) -> str | None:
    """Tell a command that slept while the caller's own work runs how to wait instead.

    That work is its direct Sub-Agents whose answers reach it and its
    background commands that will deliver a result.
    """
    if report.elapsed_seconds < _WAITED_SECONDS or not sleeps(report.command):
        return None
    caller = SessionAddress(context.project_id, context.agent_id, context.session_id)
    running = [f"command {command_id}" for command_id in commands.pending_wake_ids(caller)]
    if subagents is not None:
        try:
            tree = await subagents.subagents(caller)
        except Exception:
            _LOGGER.warning("Reading the Sub-Agents of %s failed", caller, exc_info=True)
            tree = []
        running[:0] = [
            f"Sub-Agent {item.id} ({item.title})" for item in tree if item.answer_pending
        ]
    if not running:
        return None
    named = ", ".join(running[:_WAITED_SHOWN])
    if len(running) > _WAITED_SHOWN:
        named += f" and {len(running) - _WAITED_SHOWN} more"
    return (
        f"This command took {duration(report.elapsed_seconds)} and slept while work that "
        f"reports to you still runs: {named}. Each result arrives as a new message by "
        "itself; sleeping or checking files and logs does not bring it sooner. Continue with "
        "other work your task still needs. When no such work is left, end your turn: reply "
        "with a short status and no tool call. Your next turn starts when a result arrives."
    )


async def background_result(
    commands: CommandManager,
    call: _ShellCall,
    report: CommandReport,
    names: ToolNames,
    context: ToolContext,
    *,
    reason: str,
    idle: bool = False,
) -> JsonObject:
    recovery_failed = False
    try:
        await commands.flush(report.command_id)
    except Exception:
        _LOGGER.warning(
            "Command recovery state unavailable (command=%s)", report.command_id, exc_info=True
        )
        report = commands.report(report.command_id)
        recovery_failed = True
    return await shell_result(
        call,
        report,
        names,
        context,
        reason=reason,
        idle=idle,
        recovery_failed=recovery_failed,
    )


def detached_result(
    call: _ShellCall, receipt: DetachedStart | None, spent: bool, shell_name: str
) -> JsonObject:
    """Report only what was observed at startup. A launcher may exit before its app."""
    if receipt is None:
        message = (
            "vBot could not confirm the detached launch. The command may have run. "
            "Check its effects before retrying."
        )
        if spent:
            message += f" {CONSUMED_SECRETS_NOTE}"
        return tool_failure("command_start_unknown", message, retryable=False)
    if problem := powershell_start_problem(receipt.not_run, call.workdir, spent):
        return tool_failure(
            "command_not_started", f"{shell_name} was not run: {problem[0]}", retryable=problem[1]
        )
    # PowerShell normally waits for a console program but can exit as soon
    # as a GUI opens. Prefer the actual app's PID in both cases.
    data: JsonObject
    if len(receipt.children) == 1 and not receipt.exit_code:
        child = receipt.children[0]
        data = {"status": "detached", "pid": child.pid, "process": child.name}
    else:
        if receipt.exit_code is None:
            data = {"status": "detached", "pid": receipt.pid}
        else:
            data = {"status": "exited", "shell_pid": receipt.pid, "exit_code": receipt.exit_code}
        if receipt.children:
            data["still_running"] = [process_text(child) for child in receipt.children]
    notes = list(call.notes)
    if receipt.powershell_error:
        data["powershell_error"] = True
        notes.append(
            "PowerShell reported an error during startup. Check what started before retrying."
        )
    if spent and (receipt.powershell_error or receipt.exit_code):
        notes.append(CONSUMED_SECRETS_NOTE)
    if notes:
        data["notes"] = notes
    return tool_success(data)


async def shell_result(
    call: _ShellCall,
    report: CommandReport,
    names: ToolNames,
    context: ToolContext,
    *,
    reason: str = "",
    idle: bool = False,
    recovery_failed: bool = False,
    waited: str | None = None,
) -> JsonObject:
    """The Tool result of one call; *reason* says why a running command was
    returned, *idle* that its processes were idle when the wait passed, and
    *waited* is the hint for an ended command that slept while the caller's
    own work runs, shown when no other hint is."""
    shell_name = context.model_tool_name(SHELL_TOOL_NAME)
    if report.ended:
        not_run = not_run_problem(report)
        if not_run is not None:
            problem, retryable = not_run
            return tool_failure(
                "command_not_started",
                f"{shell_name} was not run: {problem}",
                retryable=retryable,
            )
        data = ended_result(report, names, permissions=context.permissions)
        record_command_stop(context, report)
        if waited is not None and "hint" not in data:
            data["hint"] = waited
    else:
        data = {"status": "running", "command_id": report.command_id}
        output = running_output_text(report)
        if output:
            data["output"] = output
        data["next"] = _running_next(
            report, names, reason=reason, wait_seconds=call.wait_seconds, idle=idle
        )
    if call.notes:
        data.setdefault("notes", []).extend(call.notes)
    if not report.ended and (encoding_note := output_encoding_note(report)) is not None:
        data.setdefault("notes", []).append(encoding_note)
    if recovery_failed:
        data.setdefault("notes", []).append(
            "vBot could not save recovery state for this command. The command has already "
            "started; its completion notification is not guaranteed. Check its status and "
            "effects before repeating it."
        )
        if not report.ended:
            opening = _STEERING_BACKGROUND if reason == "steering" else "The command continues as"
            data["next"] = (
                f"{opening} {report.command_id}."
                f"{running_output_note(report, can_page=names(BACKGROUND_TASKS_TOOL_NAME))} "
                f"If you no longer need it, {stop_action(report, names)}."
            ).rstrip()
    if context.programmatic and (error := await programmatic_output(report, data)):
        return error
    return tool_success(data)


def _running_next(
    report: CommandReport, names: ToolNames, *, reason: str, wait_seconds: float, idle: bool
) -> str:
    """What to do about a command that continues in the background.

    *reason* is ``background`` for a call with ``run_in_background``, ``user``
    for a manual move, ``steering`` for an incoming message,
    ``timeout`` when the Agent's timeout passed, and
    ``default`` when the default wait passed. *idle*: the command's processes
    were idle over the end of the wait (``CommandManager.wait``).
    """
    command_id = report.command_id
    log = running_output_note(report, can_page=names(BACKGROUND_TASKS_TOOL_NAME))
    silence = silence_note(report)
    stop = stop_action(report, names)
    if reason == "background":
        # Often a server: its result arrives only once it is stopped, and the
        # Agent checks that it is ready itself.
        return (
            f"The command runs in the background as {command_id}.{log} Its result arrives as a "
            "new message when it exits; do not start it again, and do not sleep or poll for "
            "that result. If it runs until stopped, such as a server, check that it is ready "
            "before you use it, for example with a request to its port, and "
            f"{stop} once it is no longer needed. Otherwise continue with other work your task "
            "still needs. When no such work is left, end your turn: reply with a short status "
            "and no tool call. Your next turn starts when the result arrives."
        )
    # "or it runs until stopped" keeps an Agent from waiting for a server's exit.
    stopping = f"If you no longer need it, or it runs until stopped, such as a server, {stop}."
    if (
        idle
        and reason in ("timeout", "default")
        and not report.transcript.total_lines
        # A stage that holds the output until the end explains the silence, and an
        # idle program behind it, such as one in a retry back-off, may print later.
        and holding_stage(report.command) is None
    ):
        # A program that waits for the console never ends, and its result
        # otherwise reads like a slow command's that delivers later.
        silence = ""
        stopping = (
            "It has printed nothing and its processes are idle. If it waits for console input, "
            f"which commands never get, {stop} and pass the answer as an option or "
            "argument. If you no longer need it, or it runs until stopped, such as a server, "
            "stop it the same way."
        )
    tail = (
        "Its result arrives as a new message when it exits; do not start it again, and do not "
        f"sleep or poll for that result. {stopping} Otherwise continue with other work your "
        "task still needs. When no such work is left, end your turn: reply with a short status "
        "and no tool call. Your next turn starts when the result arrives."
    )
    if reason == "steering":
        return f"{_STEERING_BACKGROUND} {command_id}.{silence}{log} {tail}"
    if reason == "user":
        return (
            "The user moved the command to the background after "
            f"{duration(report.elapsed_seconds)}; it continues as {command_id}."
            f"{silence}{log} {tail}"
        )
    if reason == "timeout":
        opening = f"The command was still running at its {wait_seconds:g}-second timeout"
    else:
        opening = f"The command was still running after {SHELL_DEFAULT_WAIT_SECONDS:g} seconds"
    return f"{opening} and continues in the background as {command_id}.{silence}{log} {tail}"
