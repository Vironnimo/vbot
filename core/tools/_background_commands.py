"""Command actions and output pages for the background_tasks Tool."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from core.permissions import PermissionBoundary
from core.tools._background_tasks_arguments import (
    BACKGROUND_TASKS_TOOL_NAME,
    COMMAND_ID_PREFIX,
    COMMAND_OFFSET,
)
from core.tools._shell_display import record_command_stop
from core.tools._shell_results import (
    COMMAND_LOG_READ,
    ToolNames,
    duration,
    ended_result,
    exit_code_hex,
    lost_output,
    output_encoding_note,
    output_location,
    process_text,
    processes_text,
    programmatic_output,
    running_output_note,
    running_output_text,
    silence_note,
    stop_call,
)
from core.tools.command_manager import (
    CommandManager,
    CommandNotFoundError,
    CommandReport,
    CommandStopError,
    StopReason,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
    tool_success,
)
from core.utils.paths import model_path

from ._background_subagents import _WORKING, _Tree

if TYPE_CHECKING:
    # Imported for annotations only: ``core.subagents`` imports the Tool package.
    pass


# The unknown-id error names at most this many of the caller's running tasks.
_YOURS_SHOWN = 5
# From this status of one running command on, its result says how often it was checked.
_CHECKS_NAMED = 3
_STOPPED_BY_YOU = "you stopped it."


class BackgroundCommands:
    """Apply the caller's tree to command lookups, status, stops and acknowledgements."""

    def __init__(self, commands: CommandManager) -> None:
        self._commands = commands
        # How often status showed each command still running.
        self._checks: dict[str, int] = {}

    def _count_check(self, command_id: str) -> int:
        """Count a status of a running command; forget commands vBot no longer keeps."""
        for known in [item for item in self._checks if item != command_id]:
            if self._commands.status(known) != "running":
                del self._checks[known]
        self._checks[command_id] = self._checks.get(command_id, 0) + 1
        return self._checks[command_id]

    async def act(
        self,
        context: ToolContext,
        task_id: str,
        action: str,
        names: ToolNames,
        tree: _Tree,
        requested_page: bool,
    ) -> JsonObject:
        report = self.visible(task_id, tree) if task_id.startswith(COMMAND_ID_PREFIX) else None
        if report is None:
            return tool_failure("task_not_found", self.not_found(task_id, action, tree))
        subagent = tree.sessions[report.owner]
        if action == "status":
            data = self._status(context, report, subagent, names)
            if requested_page:
                note = "For local commands, offset and limit have no effect on status."
                if (
                    report.log_path is not None
                    and report.not_run is None
                    and names("read")
                    and (subagent is None or not context.permissions.restricted)
                ):
                    note += (
                        " For specific lines, pass the log path, offset and limit to the read Tool."
                    )
                data.setdefault("notes", []).append(note)
            return await self._command_result(context, report, data, subagent)
        return await self._stop(context, report, subagent, names, tree)

    async def output_page(
        self, context: ToolContext, command_id: str, arguments: JsonObject, tree: _Tree
    ) -> JsonObject:
        """Read only the selected SSH command's own spool, in the same windows as read."""
        from core.tools._read_arguments import normalize_read_arguments
        from core.tools._read_text import render_text_path

        try:
            report = self._commands.report(command_id)
        except CommandNotFoundError:
            return tool_failure("task_not_found", self.not_found(command_id, "status", tree))
        if report.owner not in tree.sessions or not tree.permits(report):
            return tool_failure("task_not_found", self.not_found(command_id, "status", tree))
        if report.ssh_host is None:
            return tool_failure(
                "invalid_arguments", "For a local command, read the log file named in its status."
            )
        if report.log_path is None:
            return _unavailable_output_page(report, "This command has no output file.")
        try:
            page_arguments = {"limit": arguments["limit"]} if "limit" in arguments else {}
            if COMMAND_OFFSET in arguments:
                page_arguments["offset"] = arguments[COMMAND_OFFSET]
            window = normalize_read_arguments(page_arguments)
            page = await COMMAND_LOG_READ.for_owner(report.log_path).run(
                render_text_path, report.log_path, window, command_log=True
            )
        except ValueError as error:
            return tool_failure("invalid_arguments", str(error))
        except OSError:
            page = None
        await context.revalidate_permissions(force_refresh=True)
        context.permissions.require_ssh_access()
        if context.ssh_directory is None or context.ssh_directory.host != report.ssh_host:
            return tool_failure("task_not_found", "This command belongs to another SSH host.")
        if page is None:
            return _unavailable_output_page(report, "The output file could not be read.")
        data = page.data()
        if page.next_offset is not None:
            data["next_offset"] = str(page.next_offset)
        return tool_success({"command_id": command_id, **data})

    # status

    def _status(
        self,
        context: ToolContext,
        report: CommandReport,
        subagent: str | None,
        names: ToolNames,
    ) -> JsonObject:
        # The call names only the id: the user sees which command it is.
        context.add_display_results([_shown_task(_command_row(report, subagent))])
        if report.ended:
            record_command_stop(context, report, subagent=subagent)
            self._checks.pop(report.command_id, None)
            return _ended(report, subagent, names, context.permissions)
        data: JsonObject = {"status": "running", "command_id": report.command_id}
        if subagent is not None:
            data["subagent"] = subagent
        output = running_output_text(report)
        if output:
            data["output"] = output
        if encoding := output_encoding_note(report):
            data["notes"] = [encoding]
        checks = self._count_check(report.command_id)
        if subagent is None and checks >= _CHECKS_NAMED:
            # Agents checked one command dozens of times, seconds apart.
            delivery = (
                f"You have checked it {checks} times while it runs; checking does not bring its "
                "result sooner. The result arrives as a new message when it exits. Continue with "
                "other work your task still needs. When no such work is left, end your turn: "
                "reply with a short status and no tool call. Your next turn starts when the "
                "result arrives."
            )
        elif subagent is None:
            delivery = (
                "Its result arrives as a new message when it exits; do not sleep or poll for "
                "that result."
            )
        else:
            delivery = f"Its result goes to the Sub-Agent {subagent}."
        data["next"] = (
            f"The command has run for {duration(report.elapsed_seconds)} and keeps running."
            f"{silence_note(report)}{running_output_note(report)} {delivery} Stop it with "
            f"{stop_call(report.command_id)} if you no longer need it."
        )
        return data

    # stop

    async def _stop(
        self,
        context: ToolContext,
        before: CommandReport,
        subagent: str | None,
        names: ToolNames,
        tree: _Tree,
    ) -> JsonObject:
        """Stop the command; an ancestor's stop is delivered to the command's own Session."""
        command_id = before.command_id
        # The Agent of the command's Session sees this result; an ancestor's
        # Sub-Agent did not see the stop and gets a message.
        reason: StopReason = "agent" if subagent is None else "parent"
        try:
            report, stopped_here = await self._commands.stop_with_outcome(command_id, reason)
        except CommandNotFoundError:
            return tool_failure("task_not_found", self.not_found(command_id, "stop", tree))
        except CommandStopError as error:
            survivors = processes_text(error.survivors)
            still = (
                f" These processes still ran when vBot stopped waiting: {survivors}."
                if survivors
                else " Whether its processes ended is unknown."
            )
            return tool_failure(
                "stop_failed",
                f"Stopping {command_id} failed: the operating system did not confirm that its "
                f"processes ended.{still} Call {stop_call(command_id)} again; if it fails the "
                "same way, tell the user.",
                retryable=True,
            )
        context.add_display_results([_shown_task(_command_row(report, subagent))])
        record_command_stop(context, report, subagent=subagent, stopped_here=stopped_here)
        data = _ended(report, subagent, names, context.permissions)
        notes: list[str] = []
        if before.ended or report.stop_reason is None:
            if before.still_running:
                notes.append(
                    "The shell had already exited; the processes it left running were stopped: "
                    f"{processes_text(before.still_running)}."
                )
            else:
                notes.append("The command had already ended; nothing was stopped.")
        elif stopped_here and data["status"] == "stopped":
            if report.ssh_host is None:
                data["stopped_because"] = _STOPPED_BY_YOU
            if subagent is not None:
                notes.append(f"Sub-Agent {subagent} receives a message about this stop.")
        if notes:
            data["notes"] = [*notes, *data.get("notes", [])]
        return await self._command_result(context, report, data, subagent)

    async def _command_result(
        self, context: ToolContext, report: CommandReport, data: JsonObject, subagent: str | None
    ) -> JsonObject:
        if context.programmatic:
            error = await programmatic_output(report, data)
            if report.ssh_host is not None:
                await context.revalidate_permissions(force_refresh=True)
                context.permissions.require_ssh_access()
                if context.ssh_directory is None or context.ssh_directory.host != report.ssh_host:
                    return tool_failure(
                        "task_not_found", "This command belongs to another SSH host."
                    )
            if error is not None:
                return error
        if report.ended and subagent is None:
            self._acknowledge_when_persisted(context, report.command_id)
        return data

    def _acknowledge_when_persisted(self, context: ToolContext, command_id: str) -> None:
        """Once this result showing the end is stored, nothing more is delivered."""
        context.after_result_persisted(
            lambda: self._commands.acknowledge(command_id), requires_output=True
        )

    # Lookups and errors

    def listed(self, tree: _Tree) -> list[CommandReport]:
        """Only commands owned by the selected Sessions on the calling host."""
        return [report for report in self._commands.commands(tree.sessions) if tree.permits(report)]

    def visible(self, task_id: str, tree: _Tree) -> CommandReport | None:
        """The background command *task_id* when one of the *tree* Sessions owns it."""
        try:
            report = self._commands.report(task_id)
        except CommandNotFoundError:
            return None
        if not report.background or report.owner not in tree.sessions or not tree.permits(report):
            return None
        return report

    def _yours(self, tree: _Tree) -> str:
        """Name the caller's working Sub-Agents and running commands, for an error."""
        running = [
            f"{item.id} ({item.title or item.agent_id})"
            for item in tree.subagents
            if item.status in _WORKING
        ]
        running.extend(
            f"{report.command_id} ({report.label})"
            for report in self.listed(tree)
            if not report.ended or report.still_running
        )
        if not running:
            return "Use list to find running tasks."
        entries = ", ".join(running[:_YOURS_SHOWN])
        more = len(running) - _YOURS_SHOWN
        return f"Running now: {entries}{f' and {more} more' if more > 0 else ''}."

    def location(self, command_id: str) -> str | None:
        """The sentence naming the file with the complete output of *command_id*
        (``output_location``)."""
        try:
            report = self._commands.report(command_id)
        except CommandNotFoundError:
            return None
        return output_location(report, "")

    def missing_id(self, action: str, tree: _Tree) -> str:
        if action == "stop":
            problem = "Nothing was stopped. stop needs the id of a running task."
        else:
            problem = f"{action} needs a task id from list or a result_id from a Tool."
        return f"{problem} {self._yours(tree)}"

    def not_found(self, task_id: str, action: str, tree: _Tree) -> str:
        message = (
            f"No background command or Sub-Agent {task_id} belongs to this Session or its "
            "Sub-Agents"
        )
        if task_id.startswith(COMMAND_ID_PREFIX):
            message += "; vBot keeps an ended command for 30 minutes"
        message += "."
        if action == "stop":
            message += " Nothing was stopped."
        return f"{message} {self._yours(tree)}"


def _command_row(report: CommandReport, subagent: str | None) -> JsonObject:
    """One background command in a list."""
    row: JsonObject = {"id": report.command_id, "type": "command", "command": report.label}
    if subagent is not None:
        row["subagent"] = subagent
    if not report.ended:
        row["status"] = "running"
    elif report.not_run is not None:
        # The shell ran nothing of it; status says why.
        row["status"] = "not_run"
    elif report.stop_reason is not None:
        # Its exit code is vBot's kill, not the command's.
        row["status"] = "stopped"
    else:
        row["status"] = "exited"
        if report.exit_code is not None:
            row["exit_code"] = report.exit_code
            if hexadecimal := exit_code_hex(report.exit_code):
                row["exit_code_hex"] = hexadecimal
    if report.still_running:
        # The shell exited, but processes it started run on until stopped.
        row["still_running"] = [process_text(process) for process in report.still_running]
    row["runtime"] = duration(report.elapsed_seconds)
    if report.log_path is not None and report.not_run is None:
        row["log"] = output_location(report, "") if report.ssh_host else model_path(report.log_path)
    lost = lost_output(report, name_file=False)
    if lost is not None:
        row["log_incomplete"] = f"{lost}."
    return row


def _ended(
    report: CommandReport,
    subagent: str | None,
    names: ToolNames,
    permissions: PermissionBoundary,
) -> JsonObject:
    """An ended command as the shell reports it, with its id and its complete output's file.

    For a Sub-Agent's command, ``stopped_because`` speaks to the caller above it.
    """
    shell = ended_result(report, names, subagent=subagent, permissions=permissions)
    data: JsonObject = {"status": shell.pop("status"), "command_id": report.command_id}
    if subagent is not None:
        data["subagent"] = subagent
    shell.pop("command_id", None)
    data.update(shell)
    shown = "\n".join([data.get("output", ""), data.get("next", ""), *data.get("notes", [])])
    location = output_location(report, shown)
    if location is not None:
        data["next"] = f"{data['next']} {location}" if "next" in data else location
    return data


def _unavailable_output_page(report: CommandReport, reason: str) -> JsonObject:
    call = {"action": "status", "id": report.command_id}
    return tool_failure(
        "output_unavailable",
        f"{reason} Command status: {report.status}. For its available output, "
        f"call {BACKGROUND_TASKS_TOOL_NAME} {json.dumps(call)}.",
    )


def _shown_task(row: JsonObject) -> JsonObject:
    """A command by its label or a Sub-Agent by its title, with id, status and what it runs."""
    return {
        "title": str(row.get("command") or row.get("title") or row.get("id")),
        "meta": " · ".join(
            str(row[key])
            for key in ("id", "status", "last_turn", "runtime", "last_tool")
            if row.get(key) is not None
        ),
    }
