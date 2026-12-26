"""The ``background_tasks`` Tool: manage background work and read saved Tool results.

Background work is what runs on after the call that started it: shell commands
that continue in the background (``cmd_`` ids, owned by ``CommandManager``) and
Sub-Agents (``sub_`` ids, owned by the ``SubAgentCoordinator``), each together
with those of the caller's Sub-Agents at every depth. The Tool shows the caller
its own Session's work and that of its descendant Sessions, never a parent's or
a sibling's (``SubAgentTree``). It never waits and never writes input or
messages: results and answers arrive as new messages.

The id's prefix selects the owner. Groups resolve their own deferred calls and
saved results against the calling Session. A ``term_`` id belongs to ``terminal``,
a ``ses_`` id names the Sub-Agent working in that Session. This module owns the
schema, the texts and the result layout. Command results use the shell result's
fields (``_shell_results``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from core.permissions import PermissionBoundary
from core.sessions import SessionAddress
from core.tools._background_tasks_arguments import (
    ACTION_MISSING,
    BACKGROUND_TASK_ACTIONS,
    BACKGROUND_TASKS_TOOL_NAME,
    BACKGROUND_TASKS_UNADVERTISED_PARAMETERS,
    COMMAND_ID_PREFIX,
    COMMAND_OFFSET,
    INPUT_ACTION,
    MESSAGE_CONTENT,
    NO_EFFECT_FIELDS,
    NO_EFFECT_WAIT,
    RESULT_ID_PREFIXES,
    SESSION_ID_PREFIX,
    SUBAGENT_ID_PREFIX,
    TERMINAL_ID_PREFIX,
    is_message_action,
    normalize_background_tasks_arguments,
)
from core.tools._shell_display import command_result_details, record_command_stop
from core.tools._shell_results import (
    COMMAND_LOG_READ,
    TERMINAL_TOOL_NAME,
    ToolNames,
    duration,
    ended_result,
    exit_code_hex,
    lost_output,
    named_tools,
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
from core.tools._tool_context import ToolApprovalCancelledError
from core.tools._tool_display import display_notice, display_results
from core.tools.availability import TOOL_ACTIVATION_FOLLOWS
from core.tools.command_manager import (
    CommandManager,
    CommandNotFoundError,
    CommandReport,
    CommandStopError,
    StopReason,
)
from core.tools.model_names import BASH_TOOL_NAME, SUBAGENT_TOOL_NAME
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolNotFoundError,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger
from core.utils.paths import model_path

if TYPE_CHECKING:
    # Imported for annotations only: ``core.subagents`` imports the Tool package.
    from core.subagents import SubAgentState, SubAgentTree
    from core.tools._tool_definitions import Tool

_LOGGER = get_logger("tools.background_tasks")

BACKGROUND_TASKS_TOOL_DESCRIPTION = (
    "Manage background commands, Sub-Agents and Tool calls, and read saved results."
)
BACKGROUND_TASKS_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": list(BACKGROUND_TASK_ACTIONS),
            "description": (
                "status shows task state and recent command output. stop ends commands and "
                "Sub-Agents with their work or requests cancellation of a Tool call."
            ),
        },
        "id": {
            "type": "string",
            "description": "Task id from list or result_id from a Tool. Required except for list.",
        },
        "pointer": {
            "type": "string",
            "description": "JSON Pointer for read, e.g. /content/0/text. Omit for the root.",
        },
        "offset": {
            "type": "integer",
            "minimum": 0,
            "description": "For read, characters or entries to skip. Omit for the start.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": "For read, maximum characters or entries. Omit for one page.",
        },
        "fields": {
            "type": "array",
            "items": {"type": "string"},
            "description": "For read, object fields to include. Omit for all fields.",
        },
    },
    "required": ["action"],
}

# The unknown-id error names at most this many of the caller's running tasks.
_YOURS_SHOWN = 5
# From this status of one running command on, its result says how often it was checked.
_CHECKS_NAMED = 3
# A list shows at most this many Sub-Agents of a tree.
_SUBAGENT_ROWS_SHOWN = 1_000
_STOPPED_BY_YOU = "you stopped it."
# Sub-Agent statuses whose answers are still to come.
_WORKING = frozenset({"working", "queued"})
_UNFINISHED_RUN_STATUSES = frozenset({"cancelled", "interrupted", "failed"})
_LIST_RESUME_NOTE = (
    "An idle Sub-Agent whose last turn stopped unfinished keeps its Session history; "
    "send it a message with subagent action send to continue."
)
_LIST_FAILED_NOTE = (
    "After a failed turn, a message fails again while the cause of the failure lasts."
)


@dataclass(frozen=True)
class _Tree:
    """The caller's complete Sub-Agent tree and its background command scopes."""

    subagents: Sequence[SubAgentState]
    # Each Session with the id of the Sub-Agent working in it; the caller's own is None.
    sessions: Mapping[SessionAddress, str | None]
    ssh_host: str | None = None
    ssh_allowed: bool = False

    def permits(self, report: CommandReport) -> bool:
        return report.ssh_host == self.ssh_host and (self.ssh_host is None or self.ssh_allowed)

    def subagent(self, subagent_id: str) -> SubAgentState | None:
        return next((item for item in self.subagents if item.id == subagent_id), None)

    def working_in(self, session_id: str) -> SubAgentState | None:
        """The one Sub-Agent below the caller working in *session_id*."""
        matches = [item for item in self.subagents if item.session.session_id == session_id]
        return matches[0] if len(matches) == 1 else None


def _can_manage_processes(context: ToolContext) -> bool:
    # A Run restricted to background_tasks alone has no command or
    # Sub-Agent access, even if its App is absent from the allowlist.
    return context.can_call(BASH_TOOL_NAME) or context.can_call(SUBAGENT_TOOL_NAME)


class BackgroundTasksTool:
    """Serves ``background_tasks`` calls from the ``CommandManager`` and the Sub-Agent tree.

    Without *subagents* the caller sees only its own Session's commands.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        commands: CommandManager,
        subagents: SubAgentTree | None = None,
    ) -> None:
        self._registry = registry
        self._commands = commands
        self._subagents = subagents
        # How often status showed each command still running.
        self._checks: dict[str, int] = {}

    def _count_check(self, command_id: str) -> int:
        """Count a status of a running command; forget commands vBot no longer keeps."""
        for known in [item for item in self._checks if item != command_id]:
            if self._commands.status(known) != "running":
                del self._checks[known]
        self._checks[command_id] = self._checks.get(command_id, 0) + 1
        return self._checks[command_id]

    async def __call__(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        names = named_tools(context)
        caller = SessionAddress(
            project_id=context.project_id,
            agent_id=context.agent_id,
            session_id=context.session_id,
        )
        input_action = arguments.get(INPUT_ACTION)
        if isinstance(input_action, str):
            refusal = await self._input_refusal(context, caller, input_action, arguments, names)
            return tool_failure("invalid_arguments", refusal)
        action = arguments["action"]
        task_id = arguments.get("id")
        if action != "list" and isinstance(task_id, str) and task_id.startswith(RESULT_ID_PREFIXES):
            return await self._saved_task(context, arguments)
        if action == "read":
            return tool_failure(
                "invalid_arguments", "read needs id. Copy the result_id from the Tool result."
            )
        tree = _Tree((), {})
        unavailable = False
        if _can_manage_processes(context):
            try:
                tree = await self._tree(caller, strict=True)
            except Exception:
                _LOGGER.warning(
                    "Sub-Agent tree read failed (session=%s)", caller.session_id, exc_info=True
                )
                unavailable = True
                tree = _Tree((), {caller: None})
        # Resolving the tree may outlive the Run, the call or its process access.
        await context.revalidate_permissions(force_refresh=context.ssh_directory is not None)
        if not _can_manage_processes(context):
            tree = _Tree((), {})
        if context.ssh_directory is not None:
            tree = replace(
                tree,
                ssh_host=context.ssh_directory.host,
                ssh_allowed=not context.permissions.restricted,
            )
        # The caller's own command needs no descendant link to prove ownership.
        if unavailable and (
            action == "list"
            or not isinstance(task_id, str)
            or not task_id.startswith(COMMAND_ID_PREFIX)
            or self._visible(task_id, tree) is None
        ):
            prefix = "Nothing was stopped. " if action == "stop" else ""
            return tool_failure(
                "task_unavailable",
                prefix + "vBot could not read the full Sub-Agent tree. "
                "Retry list or status once. If it fails again, tell the user.",
            )
        requested_page = (
            COMMAND_OFFSET in arguments or "offset" in arguments or "limit" in arguments
        )
        if context.ssh_directory is not None and requested_page:
            task_id = arguments.get("id")
            if action != "status" or not isinstance(task_id, str) or not task_id.startswith("cmd_"):
                return tool_failure(
                    "invalid_arguments", "Use offset and limit with a command id and action status."
                )
            return await self._output_page(context, task_id, arguments, tree)
        no_effect = arguments.get(NO_EFFECT_FIELDS) or {}
        if action == "list":
            data = await self._list(caller, tree, context)
            ignored = _no_effect_notes(no_effect, shown="list")
            if ignored:
                data["notes"] = [*ignored, *data.get("notes", [])]
            return tool_success(data)
        task_id = arguments.get("id")
        if not isinstance(task_id, str) or not task_id:
            return tool_failure("invalid_arguments", self._missing_id(action, tree))
        if task_id.startswith(TERMINAL_ID_PREFIX):
            return tool_failure("not_a_background_task", _terminal_refusal(task_id, action, names))
        notes: list[str] = []
        if task_id.startswith(SESSION_ID_PREFIX):
            # A Session id from a result names the Sub-Agent working in it.
            working = tree.working_in(task_id)
            if working is not None:
                notes.append(f"session_id {task_id} was read as Sub-Agent {working.id}.")
                task_id = working.id
        if task_id.startswith(SUBAGENT_ID_PREFIX):
            data = await self._subagent_task(context, caller, task_id, action, tree)
        else:
            data = await self._command_task(context, task_id, action, names, tree, requested_page)
        if data.get("ok") is False:
            return data
        if arguments.get(ACTION_MISSING) is True:
            missing = "action is missing, so the status is shown."
            missing += f" To stop it, call {stop_call(task_id)}."
            notes.append(missing)
        if no_effect:
            if task_id.startswith(SUBAGENT_ID_PREFIX):
                subagent = tree.subagent(task_id)
                activity = (
                    subagent.activity_file
                    if subagent is not None and tree.ssh_host is None
                    else None
                )
                notes.extend(_no_effect_notes(no_effect, shown="subagent", log=activity))
            else:
                log = self._output_location(task_id)
                notes.extend(_no_effect_notes(no_effect, shown="output", log=log))
        if notes:
            data["notes"] = [*notes, *data.get("notes", [])]
        return tool_success(data)

    async def _task_groups(self, context: ToolContext) -> list[Tool]:
        """Only ask groups admitted on this route and allowed by the Run."""
        groups = [
            tool.name
            for tool in self._registry.list_tools(context.dispatch_allowed_tools)
            if tool.background_tasks is not None
            and (context.ssh_directory is None or tool.supports_ssh_working_directory)
            and context.can_call(tool.name)
        ]
        return await self._registry.list_ready_tools(groups) if groups else []

    def _current_group(self, group: Tool, context: ToolContext) -> bool:
        """A previous lookup may have outlived a grant or the registration itself."""
        try:
            current = self._registry.get(group.name)
        except ToolNotFoundError:
            return False
        return current._dispatch_identity is group._dispatch_identity and context.can_call(
            group.name
        )

    async def _ask_group(
        self, group: Tool, context: ToolContext, request: JsonObject
    ) -> tuple[JsonObject | None, bool]:
        """Return a group's answer, or ``None`` and whether it failed.

        Groups come from Extensions. A broken one must not hide the commands,
        Sub-Agents and results of the others.
        """
        from core.extensions._callbacks import invoke_extension_handler

        async def ask() -> JsonObject | None:
            if context.is_cancelled() or not self._current_group(group, context):
                return None
            if context.was_cancelled_by_user():
                raise ToolApprovalCancelledError
            assert group.background_tasks is not None
            # A failing group must not change the action, target or fields of the next lookup.
            return await group.background_tasks(context, deepcopy(request))

        try:
            result = await invoke_extension_handler(
                ask, extension_name=group.extension or f"tool:{group.name}"
            )
            if result is not None:
                result = self._registry.validate_result(BACKGROUND_TASKS_TOOL_NAME, result)
        except Exception as error:
            # The isolated callback may itself have observed the Run's cancellation.
            if context.is_cancelled():
                raise asyncio.CancelledError from None
            if isinstance(error, ToolApprovalCancelledError) and context.was_cancelled_by_user():
                raise
            _LOGGER.exception("background work of %s could not be read", group.name)
            return None, True
        if context.is_cancelled():
            raise asyncio.CancelledError
        return result, False

    async def _saved_task(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        request: JsonObject = {
            key: arguments[key]
            for key in ("action", "id", "pointer", "offset", "limit", "fields")
            if key in arguments
        }
        if isinstance(request.get("offset"), str):
            # The SSH definition admits opaque command cursors. Saved results
            # always use the regular contract's non-negative integer offset.
            contract = self._registry.get(BACKGROUND_TASKS_TOOL_NAME).contract
            request = contract.normalize_arguments(request)
            contract.validate_arguments(request)
        failed: list[str] = []
        for group in await self._task_groups(context):
            result, broken = await self._ask_group(group, context, request)
            if broken:
                failed.append(group.name)
            if result is not None:
                if not self._current_group(group, context):
                    # The owner already handled this id. Never repeat its stop elsewhere.
                    failed.append(group.name)
                    break
                if result["ok"] and (ignored := arguments.get(NO_EFFECT_FIELDS)):
                    notes = _no_effect_notes(ignored, shown="output")
                    result["data"]["notes"] = [*notes, *result["data"].get("notes", [])]
                return result
        if failed:
            stopping = arguments["action"] == "stop"
            return tool_failure(
                "task_unavailable",
                f"{', '.join(failed)} could not look up {arguments['id']} because of an internal "
                "error. "
                + (
                    "The call may still be running. Use status with this id to check it."
                    if stopping
                    else "Try again once. If it fails again, tell the user."
                ),
            )
        stopped = "Nothing was stopped. " if arguments["action"] == "stop" else ""
        return tool_failure(
            "task_not_found",
            f"{stopped}No Tool call or result with id {arguments['id']} is available here. "
            "Use the id from the Tool result or list running tasks.",
        )

    async def _input_refusal(
        self,
        context: ToolContext,
        caller: SessionAddress,
        action: str,
        arguments: JsonObject,
        names: ToolNames,
    ) -> str:
        """The refusal of a call that asked to give a task input or a message."""
        target = arguments.get("id")
        if not is_message_action(action) or not isinstance(target, str):
            return _no_input(names)
        can_send = context.can_call(SUBAGENT_TOOL_NAME)
        if not can_send:
            return _message_refusal(None, None, can_send=False)
        tree = await self._tree(caller)
        recipient = (
            tree.working_in(target)
            if target.startswith(SESSION_ID_PREFIX)
            else tree.subagent(target)
        )
        if recipient is not None and recipient.parent_id is not None:
            return (
                f"Nothing was sent. Only its Parent {recipient.parent_id} can message "
                f"{recipient.id}. Ask the Sub-Agent you started to pass the message down."
            )
        content = arguments.get(MESSAGE_CONTENT)
        return _message_refusal(
            recipient.id if recipient is not None else None,
            content if isinstance(content, str) else None,
            can_send=True,
        )

    async def _tree(self, caller: SessionAddress, *, strict: bool = False) -> _Tree:
        everyone = (
            await self._subagents.subagents(caller, strict=strict)
            if self._subagents is not None
            else ()
        )
        sessions: dict[SessionAddress, str | None] = {caller: None}
        sessions.update((item.session, item.id) for item in everyone)
        return _Tree(subagents=everyone, sessions=sessions)

    async def _subagent_task(
        self,
        context: ToolContext,
        caller: SessionAddress,
        subagent_id: str,
        action: str,
        tree: _Tree,
    ) -> JsonObject:
        subagent = tree.subagent(subagent_id)
        if subagent is None or self._subagents is None:
            return tool_failure("task_not_found", self._not_found(subagent_id, action, tree))
        if action == "status":
            data = _subagent_fields(subagent, with_project=True, local_files=tree.ssh_host is None)
            running = await self._subagents.running_work(subagent)
            if running:
                data["running"] = list(running)
            data["next"] = _subagent_next(subagent, can_send=context.can_call(SUBAGENT_TOOL_NAME))
            return data
        outcome = await self._subagents.stop_subagent(context, subagent)
        data = _subagent_identity(subagent)
        if outcome == "stopped":
            data["status"] = "stopped"
            note = (
                "Stopped: its current turn, its queued messages, its background commands and "
                "terminals, and its own Sub-Agents. Its Session keeps the history"
            )
            if not context.can_call(SUBAGENT_TOOL_NAME):
                # Without subagent, the caller cannot reach it with a message.
                note += "."
            else:
                # Only the Sub-Agent's own Parent can message it.
                sender = (
                    "send it a message"
                    if subagent.parent_id is None
                    else f"your Sub-Agent {subagent.parent_id} can send it a message"
                )
                note += f"; {sender} to continue."
        else:
            data["status"] = "idle"
            note = (
                f"Sub-Agent {subagent.id} and its own Sub-Agents were idle and ran no background "
                "commands or terminals, so nothing needed stopping."
            )
        data["notes"] = [note]
        return data

    async def _command_task(
        self,
        context: ToolContext,
        task_id: str,
        action: str,
        names: ToolNames,
        tree: _Tree,
        requested_page: bool,
    ) -> JsonObject:
        report = self._visible(task_id, tree) if task_id.startswith(COMMAND_ID_PREFIX) else None
        if report is None:
            return tool_failure("task_not_found", self._not_found(task_id, action, tree))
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

    async def _output_page(
        self, context: ToolContext, command_id: str, arguments: JsonObject, tree: _Tree
    ) -> JsonObject:
        """Read only the selected SSH command's own spool, in the same windows as read."""
        from core.tools._read_arguments import normalize_read_arguments
        from core.tools._read_text import render_text_path

        try:
            report = self._commands.report(command_id)
        except CommandNotFoundError:
            return tool_failure("task_not_found", self._not_found(command_id, "status", tree))
        if report.owner not in tree.sessions or not tree.permits(report):
            return tool_failure("task_not_found", self._not_found(command_id, "status", tree))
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

    # list

    async def _list(self, caller: SessionAddress, tree: _Tree, context: ToolContext) -> JsonObject:
        candidates: list[tuple[Tool, JsonObject]] = []
        failed: list[str] = []
        for group in await self._task_groups(context):
            result, broken = await self._ask_group(group, context, {"action": "list"})
            match result:
                case None if not broken:
                    # The group no longer participates (e.g. a revoked grant).
                    continue
                case {"ok": True, "data": {"tasks": list(tasks)}}:
                    for row in tasks:
                        if isinstance(row, dict) and isinstance(row.get("_source_tool", ""), str):
                            candidates.append((group, row))
                        elif group.name not in failed:
                            failed.append(group.name)
                case _:
                    failed.append(group.name)
        # A later group's lookup may outlive the grant for an earlier row.
        if not _can_manage_processes(context):
            tree = _Tree((), {})
        reports = [r for r in self._commands.commands(tree.sessions) if tree.permits(r)]
        shown = tree.subagents if context.programmatic else tree.subagents[:_SUBAGENT_ROWS_SHOWN]
        rows = [_subagent_fields(item, local_files=tree.ssh_host is None) for item in shown]
        rows.extend(_command_row(report, tree.sessions[report.owner]) for report in reports)
        for group, row in candidates:
            source = row.get("_source_tool")
            if self._current_group(group, context) and (source is None or context.can_call(source)):
                rows.append({key: value for key, value in row.items() if key != "_source_tool"})
        data: JsonObject = {"tasks": rows}
        notes: list[str] = []
        missing = [name for name in failed if context.can_call(name)]
        if missing:
            problem = f"Task list incomplete: could not list all calls of {', '.join(missing)}."
            context.add_display_notice("warning", problem)
            notes.append(
                f"{problem} "
                'Retry background_tasks {"action": "list"} or use status with a known id.'
            )
        elif not rows and not tree.sessions:
            notes.append("No Tool calls are running in this Session.")
        elif not rows:
            notes.append(
                "You have no Sub-Agents, and no background commands ran in this Session or its "
                "Sub-Agents in the last 30 minutes."
            )
        if rows:
            if any(row.get("type") == "tool" for row in rows):
                notes.append("Final Tool results arrive as messages in this Session.")
            if any(item.answer_pending for item in tree.subagents) or any(
                report.owner == caller and not report.ended for report in reports
            ):
                notes.append(
                    "vBot sends you the answers addressed to you and the result of each of "
                    "your running commands as a new message; calling list again does not make them "
                    "finish faster."
                )
            if context.can_call(SUBAGENT_TOOL_NAME) and any(
                _is_resumable_unfinished(item) for item in shown
            ):
                turn_failed = any(
                    _is_resumable_unfinished(item) and item.last_run_status == "failed"
                    for item in shown
                )
                notes.append(
                    f"{_LIST_RESUME_NOTE} {_LIST_FAILED_NOTE}" if turn_failed else _LIST_RESUME_NOTE
                )
        if len(tree.subagents) > len(shown):
            notes.append(
                f"Showing the first {_SUBAGENT_ROWS_SHOWN} of {len(tree.subagents)} Sub-Agents. "
                "Use status with a Sub-Agent id from its run result to check it directly."
            )
        if notes:
            data["notes"] = notes
        return data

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
            return tool_failure("task_not_found", self._not_found(command_id, "stop", tree))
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

    def _visible(self, task_id: str, tree: _Tree) -> CommandReport | None:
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
            for report in self._commands.commands(tree.sessions)
            if tree.permits(report) and (not report.ended or report.still_running)
        )
        if not running:
            return "Use list to find running tasks."
        entries = ", ".join(running[:_YOURS_SHOWN])
        more = len(running) - _YOURS_SHOWN
        return f"Running now: {entries}{f' and {more} more' if more > 0 else ''}."

    def _output_location(self, command_id: str) -> str | None:
        """The sentence naming the file with the complete output of *command_id*
        (``output_location``)."""
        try:
            report = self._commands.report(command_id)
        except CommandNotFoundError:
            return None
        return output_location(report, "")

    def _missing_id(self, action: str, tree: _Tree) -> str:
        if action == "stop":
            problem = "Nothing was stopped. stop needs the id of a running task."
        else:
            problem = f"{action} needs a task id from list or a result_id from a Tool."
        return f"{problem} {self._yours(tree)}"

    def _not_found(self, task_id: str, action: str, tree: _Tree) -> str:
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


# Results


def _subagent_identity(subagent: SubAgentState) -> JsonObject:
    data: JsonObject = {
        "id": subagent.id,
        "type": "subagent",
        "agent_id": subagent.agent_id,
        "session_id": subagent.session.session_id,
    }
    if subagent.session.project_id is not None:
        data["project_id"] = subagent.session.project_id
    return data


def _subagent_fields(
    subagent: SubAgentState, *, local_files: bool, with_project: bool = False
) -> JsonObject:
    """One Sub-Agent in a list, or with its Project for its status."""
    data: JsonObject = {
        "id": subagent.id,
        "type": "subagent",
        "title": subagent.title,
        "agent_id": subagent.agent_id,
        "session_id": subagent.session.session_id,
    }
    if with_project and subagent.session.project_id is not None:
        data["project_id"] = subagent.session.project_id
    if subagent.parent_id is not None:
        data["parent_id"] = subagent.parent_id
    data["status"] = subagent.status
    if (last_turn := _unfinished_last_turn(subagent)) is not None:
        data["last_turn"] = last_turn
    if subagent.reply_target == "user":
        data["reply_to"] = "user"
    if subagent.status == "working" and subagent.last_tool is not None:
        data["last_tool"] = subagent.last_tool
    if local_files and subagent.activity_file is not None:
        data["activity_file"] = subagent.activity_file
    return data


def _is_user_cancelled(subagent: SubAgentState) -> bool:
    return subagent.last_run_status == "cancelled" and subagent.last_run_reason == "user"


def _is_resumable_unfinished(subagent: SubAgentState) -> bool:
    """A direct, Parent-addressed idle Sub-Agent whose last turn stopped without user cancel."""
    return (
        subagent.parent_id is None
        and subagent.status == "idle"
        and subagent.reply_target != "user"
        and subagent.last_run_status in _UNFINISHED_RUN_STATUSES
        and not _is_user_cancelled(subagent)
    )


def _unfinished_last_turn(subagent: SubAgentState) -> str | None:
    """Short label for an idle Sub-Agent whose last turn ended unfinished; None otherwise."""
    if subagent.status != "idle" or subagent.last_run_status not in _UNFINISHED_RUN_STATUSES:
        return None
    status, reason = subagent.last_run_status, subagent.last_run_reason
    if status == "cancelled":
        if reason == "shutdown":
            return "stopped (vBot shut down)"
        if reason == "user":
            return "cancelled by user"
        if reason == "parent_agent":
            return "stopped by you" if subagent.parent_id is None else "stopped by parent"
        return "cancelled"
    if status == "interrupted":
        if reason == "process_restart":
            return "stopped (vBot restarted)"
        return "interrupted"
    return "failed"


def _unfinished_turn_clause(subagent: SubAgentState) -> str | None:
    """Sentence clause explaining why an idle Sub-Agent's last turn ended unfinished."""
    if subagent.status != "idle" or subagent.last_run_status not in _UNFINISHED_RUN_STATUSES:
        return None
    status, reason = subagent.last_run_status, subagent.last_run_reason
    if status == "cancelled":
        if reason == "shutdown":
            return "its last turn stopped before it was complete because vBot shut down."
        if reason == "user":
            return "the user stopped its last turn before it was complete."
        if reason == "parent_agent":
            if subagent.parent_id is None:
                return "you stopped its last turn before it was complete."
            return "its Parent stopped its last turn before it was complete."
        return "its last turn was cancelled before it was complete."
    if status == "interrupted":
        if reason == "process_restart":
            return "its last turn stopped before it was complete because vBot restarted."
        if reason == "network":
            return (
                "its last turn stopped before it was complete because the connection to the "
                "Model provider failed."
            )
        if reason == "timeout":
            return (
                "its last turn stopped before it was complete because the Model provider "
                "stopped responding."
            )
        if reason == "provider":
            return (
                "its last turn stopped before it was complete because the Model provider "
                "returned an error."
            )
        return "its last turn was interrupted before it was complete."
    return "its last turn failed."


def _subagent_next(subagent: SubAgentState, *, can_send: bool) -> str:
    """What the caller can do about the Sub-Agent now; *can_send*: it can call ``subagent``."""
    if subagent.reply_target == "user":
        return (
            "Its final answers currently go to the user. "
            + (
                "Send it a message with subagent to receive its next answer. "
                if can_send and subagent.parent_id is None
                else ""
            )
            + f"To stop it, call {stop_call(subagent.id)}."
        )
    parent_id = subagent.parent_id
    if subagent.status in _WORKING:
        stop = f"To stop it, call {stop_call(subagent.id)}."
        if parent_id is None:
            return (
                "The Sub-Agent is working; its answer arrives as a new message when its turn "
                f"ends, so do not poll for it. {stop}"
            )
        return (
            f"The Sub-Agent is working for your Sub-Agent {parent_id}, which receives its "
            f"answer. {stop}"
        )
    if (unfinished := _unfinished_turn_clause(subagent)) is not None:
        if parent_id is not None:
            return (
                f"The Sub-Agent is idle: {unfinished} Its Session keeps its history; "
                f"only your Sub-Agent {parent_id} can send it messages."
            )
        if not can_send or _is_user_cancelled(subagent):
            return f"The Sub-Agent is idle: {unfinished} Its Session keeps its history."
        if subagent.last_run_status == "failed":
            return (
                f"The Sub-Agent is idle: {unfinished} Its Session keeps its history; a message "
                "with subagent action send continues it, but fails again while the cause lasts."
            )
        return (
            f"The Sub-Agent is idle: {unfinished} Its Session keeps its history; "
            "send it a message with subagent action send to continue."
        )
    if parent_id is None:
        if not can_send:
            return "The Sub-Agent is idle."
        return (
            "The Sub-Agent is idle. To give it more work, send it a message with subagent "
            "action send."
        )
    return f"The Sub-Agent is idle; only your Sub-Agent {parent_id} can send it messages."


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


def _no_input(names: ToolNames) -> str:
    if names(TERMINAL_TOOL_NAME):
        return (
            "Nothing was sent: background commands get no input. Run a program you need to "
            f"answer with {TERMINAL_TOOL_NAME}."
        )
    return (
        "Nothing was sent: background commands get no input. Give the command its input "
        "through a file or a pipeline instead."
    )


def _message_refusal(subagent_id: str | None, content: str | None, *, can_send: bool) -> str:
    """*subagent_id*: the Sub-Agent the message was for, None when no id names one."""
    refusal = f"{BACKGROUND_TASKS_TOOL_NAME} sends no messages; nothing was sent."
    if not can_send:
        return f"{refusal} Its actions are: {', '.join(BACKGROUND_TASK_ACTIONS)}."
    if subagent_id is None:
        return (
            f"{refusal} To message a Sub-Agent, call {SUBAGENT_TOOL_NAME} with action send, the "
            "Sub-Agent's id and your message as content."
        )
    refusal = f"{refusal} To message Sub-Agent {subagent_id}, call {SUBAGENT_TOOL_NAME}"
    if content is None:
        return f"{refusal} with action send, this id and your message as content."
    call = {"action": "send", "id": subagent_id, "content": content}
    return f"{refusal} {json.dumps(call, ensure_ascii=False)}."


def _no_effect_notes(
    fields: Mapping[str, str],
    *,
    shown: Literal["list", "output", "subagent"],
    log: str | None = None,
) -> list[str]:
    """Notes for fields that asked to wait for a task or to filter its output.

    *fields* maps each key as the call sent it to its kind (``NO_EFFECT_FIELDS``);
    *shown* is what the result shows. *log* is what the Agent can search instead:
    for a command the sentence naming its log file (``output_location``), for a
    Sub-Agent its activity file.
    """
    notes: list[str] = []
    waits = [key for key, kind in fields.items() if kind == NO_EFFECT_WAIT]
    if waits:
        named = " and ".join([", ".join(waits[:-1]), waits[-1]] if len(waits) > 1 else waits)
        verb = "has" if len(waits) == 1 else "have"
        notes.append(f"{named} {verb} no effect: {BACKGROUND_TASKS_TOOL_NAME} never waits.")
    for key, kind in fields.items():
        if kind == NO_EFFECT_WAIT:
            continue
        if shown == "list":
            notes.append(f"{key} has no effect: the task list is unfiltered.")
        elif shown == "subagent":
            where = f" The Sub-Agent's activity log is {log}." if log is not None else ""
            notes.append(f"{key} has no effect.{where}")
        elif log is not None:
            notes.append(f"{key} has no effect: the output is shown unfiltered. {log}")
        else:
            notes.append(f"{key} has no effect: the output is shown unfiltered.")
    return notes


def _terminal_refusal(terminal_id: str, action: str, names: ToolNames) -> str:
    refusal = f"{terminal_id} is a terminal, not a background task. Nothing was changed."
    if not names(TERMINAL_TOOL_NAME):
        return refusal
    call = {"action": "kill" if action == "stop" else "status", "terminal_id": terminal_id}
    return f"{refusal} Call {TERMINAL_TOOL_NAME} {json.dumps(call, ensure_ascii=False)}."


# Display


def _display_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    # Persisted calls keep the Model's own spelling; label what the call meant.
    try:
        normalized = normalize_background_tasks_arguments(arguments)
    except ValueError:
        normalized = arguments
    if not isinstance(normalized, dict):
        return ()
    action = normalized.get(INPUT_ACTION) or normalized.get("action")
    if not isinstance(action, str) or not action:
        return ()
    parts = [ToolDisplayPart(action, truncate="never", tooltip="none")]
    task_id = normalized.get("id")
    if action != "list" and isinstance(task_id, str) and task_id:
        parts.append(ToolDisplayPart(task_id, kind="identifier", truncate="middle"))
    return tuple(parts)


def background_tasks_detail_blocks(
    arguments: JsonObject, result: JsonObject | None
) -> list[JsonObject]:
    """Show the user the listed tasks, a Sub-Agent's state or stop, or a command's output.

    ``subagent`` shows the calls it ran as ``background_tasks`` the same way.
    """
    data = result.get("data") if isinstance(result, dict) and result.get("ok") is True else None
    if not isinstance(data, dict):
        return []
    tasks = data.get("tasks")
    if isinstance(tasks, list):
        rows = [row for row in tasks if isinstance(row, dict)]
        if not rows:
            return [display_notice("info", "No background tasks listed.")]
        return [display_results([_shown_task(row) for row in rows])]
    if data.get("type") == "subagent":
        try:
            normalized = normalize_background_tasks_arguments(arguments)
        except ValueError:
            normalized = arguments
        if isinstance(normalized, dict) and normalized.get("action") == "stop":
            stopped = data.get("status") == "stopped"
            return [
                display_notice(
                    "info",
                    "The Sub-Agent was stopped."
                    if stopped
                    else "The Sub-Agent was idle; nothing needed stopping.",
                )
            ]
        return [display_results([_shown_task(data)])]
    return command_result_details(data)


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


def register_background_tasks_tool(
    registry: ToolRegistry,
    command_manager: CommandManager,
    *,
    subagents: SubAgentTree | None = None,
) -> BackgroundTasksTool:
    """Follow the shell, Sub-Agents and groups that provide background work."""
    tool = BackgroundTasksTool(registry, command_manager, subagents)
    registry.register(
        BACKGROUND_TASKS_TOOL_NAME,
        BACKGROUND_TASKS_TOOL_DESCRIPTION,
        BACKGROUND_TASKS_TOOL_PARAMETERS,
        tool,
        summary="Manage background work and read saved Tool results.",
        catalog_visible=False,
        family="execution",
        activation=TOOL_ACTIVATION_FOLLOWS,
        activation_source=(BASH_TOOL_NAME, SUBAGENT_TOOL_NAME),
        open_input_schema=True,
        unadvertised_parameters=BACKGROUND_TASKS_UNADVERTISED_PARAMETERS,
        argument_normalizer=normalize_background_tasks_arguments,
        result_schema={"type": "object"},
        display=ToolDisplay(
            parts_builder=_display_parts,
            detail_builder=background_tasks_detail_blocks,
            recorded_details_first=True,
        ),
    )
    return tool


__all__ = [
    "BACKGROUND_TASKS_TOOL_DESCRIPTION",
    "BACKGROUND_TASKS_TOOL_NAME",
    "BACKGROUND_TASKS_TOOL_PARAMETERS",
    "BackgroundTasksTool",
    "background_tasks_detail_blocks",
    "register_background_tasks_tool",
]
