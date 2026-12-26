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

import json
from dataclasses import replace
from typing import TYPE_CHECKING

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
    RESULT_ID_PREFIXES,
    SESSION_ID_PREFIX,
    SUBAGENT_ID_PREFIX,
    TERMINAL_ID_PREFIX,
    _no_effect_notes,
    is_message_action,
    normalize_background_tasks_arguments,
)
from core.tools._shell_display import command_result_details
from core.tools._shell_results import (
    TERMINAL_TOOL_NAME,
    ToolNames,
    named_tools,
    stop_call,
)
from core.tools._tool_display import display_notice, display_results
from core.tools.availability import TOOL_ACTIVATION_FOLLOWS
from core.tools.command_manager import CommandManager
from core.tools.model_names import BASH_TOOL_NAME, SUBAGENT_TOOL_NAME
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger

from ._background_commands import BackgroundCommands, _command_row, _shown_task
from ._background_groups import BackgroundGroups
from ._background_subagents import (
    _LIST_FAILED_NOTE,
    _LIST_RESUME_NOTE,
    _is_resumable_unfinished,
    _subagent_fields,
    _subagent_identity,
    _subagent_next,
    _Tree,
)

if TYPE_CHECKING:
    # Imported for annotations only: ``core.subagents`` imports the Tool package.
    from core.subagents import SubAgentTree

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

# A list shows at most this many Sub-Agents of a tree.
_SUBAGENT_ROWS_SHOWN = 1_000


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
        self._groups = BackgroundGroups(registry)
        self._command_actions = BackgroundCommands(commands)
        self._subagents = subagents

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
            return await self._groups.saved_task(context, arguments)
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
            or self._command_actions.visible(task_id, tree) is None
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
            return await self._command_actions.output_page(context, task_id, arguments, tree)
        no_effect = arguments.get(NO_EFFECT_FIELDS) or {}
        if action == "list":
            data = await self._list(caller, tree, context)
            ignored = _no_effect_notes(no_effect, shown="list")
            if ignored:
                data["notes"] = [*ignored, *data.get("notes", [])]
            return tool_success(data)
        task_id = arguments.get("id")
        if not isinstance(task_id, str) or not task_id:
            return tool_failure("invalid_arguments", self._command_actions.missing_id(action, tree))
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
            data = await self._subagent_task(context, task_id, action, tree)
        else:
            data = await self._command_actions.act(
                context, task_id, action, names, tree, requested_page
            )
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
                log = self._command_actions.location(task_id)
                notes.extend(_no_effect_notes(no_effect, shown="output", log=log))
        if notes:
            data["notes"] = [*notes, *data.get("notes", [])]
        return tool_success(data)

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
        subagent_id: str,
        action: str,
        tree: _Tree,
    ) -> JsonObject:
        subagent = tree.subagent(subagent_id)
        if subagent is None or self._subagents is None:
            return tool_failure(
                "task_not_found", self._command_actions.not_found(subagent_id, action, tree)
            )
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

    # list

    async def _list(self, caller: SessionAddress, tree: _Tree, context: ToolContext) -> JsonObject:
        candidates, failed = await self._groups.collect(context)
        # A later group's lookup may outlive the grant for an earlier row.
        if not _can_manage_processes(context):
            tree = _Tree((), {})
        reports = self._command_actions.listed(tree)
        shown = tree.subagents if context.programmatic else tree.subagents[:_SUBAGENT_ROWS_SHOWN]
        rows = [_subagent_fields(item, local_files=tree.ssh_host is None) for item in shown]
        rows.extend(_command_row(report, tree.sessions[report.owner]) for report in reports)
        for group, row in candidates:
            source = row.get("_source_tool")
            if self._groups.current(group, context) and (
                source is None or context.can_call(source)
            ):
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
