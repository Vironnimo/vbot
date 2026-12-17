"""Agent-facing actions for interactive PTY/ConPTY terminals."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
from collections.abc import Awaitable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.computers import ComputerError, normalize_execution
from core.permissions import CommandChecker, PermissionDenied
from core.projects import ProjectStore
from core.sessions import SessionAddress
from core.tools._permission_preflight import authorize_command, authorize_paths
from core.tools._programmatic_results import fits_response, result_too_large
from core.tools._terminal_arguments import (
    normalize_terminal_arguments,
)
from core.tools._terminal_launch import integrated_shell_kind
from core.tools._tool_workers import run_tool_worker
from core.tools._workdir import (
    ProjectWorkdirError,
    is_project_workdir,
    project_workdir,
    validate_project_workdir,
)
from core.tools.arguments import (
    optional_int,
    optional_string,
    required_string,
)
from core.tools.contracts import ToolContractError
from core.tools.model_names import BASH_TOOL_NAME
from core.tools.scratch_areas import ScratchAreas, ScratchUnavailableError
from core.tools.shell_environment import scratch_environment
from core.tools.terminal_backend import (
    UnpassableArgumentError,
    default_terminal_argv,
    split_terminal_command,
)
from core.tools.terminal_manager import (
    TERMINAL_DEFAULT_COLUMNS,
    TERMINAL_DEFAULT_ROWS,
    TERMINAL_INPUT_MAX_CHARS,
    TERMINAL_MAX_COLUMNS,
    TERMINAL_MAX_ROWS,
    TERMINAL_MIN_COLUMNS,
    TERMINAL_MIN_ROWS,
    TERMINAL_STATUS_DEFAULT_LINES,
    TERMINAL_STATUS_MAX_LINES,
    TerminalAlreadyAttachedError,
    TerminalCapacityError,
    TerminalClosedError,
    TerminalInfo,
    TerminalInputUnconfirmedError,
    TerminalLaunchError,
    TerminalManager,
    TerminalManagerError,
    TerminalNotAttachedError,
    TerminalNotFoundError,
    TerminalNotOwnedError,
    TerminalOwner,
    TerminalStaleScreenError,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolRegistry,
    result_count_fact_builder,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.runs.run import ToolBackgroundReason
    from core.subagents import SubAgentTree

from ._terminal_definition import (
    _MATCHED_LINE_CHARS,
    TERMINAL_KEYS,
    TERMINAL_REPLY_SECONDS,
    TERMINAL_TOOL_DESCRIPTION,
    TERMINAL_TOOL_NAME,
    TERMINAL_TOOL_PARAMETERS,
    TERMINAL_UNADVERTISED_PARAMETERS,
    TERMINAL_WAIT_DEFAULT_SECONDS,
    TERMINAL_WAIT_MAX_SECONDS,
    _terminal_description,
)
from ._terminal_definition import (
    TERMINAL_ACTIONS as TERMINAL_ACTIONS,
)
from ._terminal_display import _terminal_detail_blocks, _terminal_display_parts
from ._terminal_permissions import (
    PreparationChangedError,
    UnfollowableInput,
    attach_refused_message,
    attached_access_refused_message,
    authorize_input,
    check_start,
    may_attach,
    permission_scope,
    screen_hidden_note,
)
from ._terminal_results import (
    _DELIVERIES_TEXT,
    _PAUSED_TEXT,
    _REPLY_PENDING_TEXT,
    _RESULT_MASKER,
    _TERMINAL_PREVIEW_CHARS,
    _agent_state,
    _attachment,
    _background_task_refusal,
    _call,
    _capacity_message,
    _capped_wait_note,
    _closed_message,
    _computer_result,
    _find,
    _first_screen_pending_text,
    _layout_text,
    _not_attached_text,
    _not_found_message,
    _not_found_program_message,
    _not_owned_message,
    _prefix,
    _status_result,
    _terminal_facts,
    _terminal_info,
    _terminals_text,
    _unknown_key_message,
    _unpassable_argument_message,
    _unread_output_result,
    _unseen_from,
    _UnsentStartInput,
    _update_result,
    _wait_ended_notes,
    _wait_pattern,
    _wait_seconds,
    _with_notes,
)
from ._terminal_state import TerminalInputAttachmentChangedError
from ._terminal_target import (
    allowed_computers,
    check_terminal_target,
    optional_string_array,
    start_remote,
    start_ssh,
)

_LOGGER = get_logger("tools.terminal")
_PREPARE_WORKER = BoundedWorkerPool(name="terminal_prepare", max_workers=4)


def project_terminal_tool_definitions(definitions: list[JsonObject]) -> list[JsonObject]:
    """Fit the terminal definition to one request: the Tools offered with it.

    The shell Tool is named by its Model name, and only when it is offered.
    """
    offered = frozenset(str(definition.get("name")) for definition in definitions)
    if TERMINAL_TOOL_NAME not in offered or BASH_TOOL_NAME in offered:
        return definitions
    description = _terminal_description(shell=None)
    projected: list[JsonObject] = []
    for definition in definitions:
        if definition.get("name") != TERMINAL_TOOL_NAME:
            projected.append(definition)
            continue
        fitted = deepcopy(definition)
        fitted["description"] = description
        projected.append(fitted)
    return projected


def make_terminal_handler(
    terminal_manager: TerminalManager,
    projects: ProjectStore,
    subagents: SubAgentTree | None = None,
    *,
    scratch_areas: ScratchAreas | None = None,
    command_checker: CommandChecker | None = None,
):
    """Create a terminal Tool handler bound to one Terminal Manager."""

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        with _RESULT_MASKER.set(terminal_manager.output_masker):
            result = await _handle_terminal(
                terminal_manager,
                projects,
                subagents,
                context,
                arguments,
                scratch_areas,
                command_checker,
            )
        return _computer_result(result, allowed=allowed_computers(context))

    return handler


async def _handle_terminal(
    terminal_manager: TerminalManager,
    projects: ProjectStore,
    subagents: SubAgentTree | None,
    context: ToolContext,
    arguments: JsonObject,
    scratch_areas: ScratchAreas | None,
    command_checker: CommandChecker | None,
) -> JsonObject:
    action = arguments["action"]
    if context.ssh_directory is not None or action == "attach":
        await context.revalidate_permissions(force_refresh=True)
    if context.ssh_directory is not None:
        context.permissions.require_ssh_access()
    # Target checks, permission rechecks and the action must use one identifier.
    terminal_id = optional_string(arguments.get("terminal_id"), field_name="terminal_id") or None
    if terminal_id != arguments.get("terminal_id"):
        arguments = {**arguments, "terminal_id": terminal_id}
    owner = _owner(context)
    if action not in {"start", "list"} and terminal_id is None:
        return tool_failure(
            "invalid_arguments",
            f"terminal was not run: {action} needs terminal_id. "
            f"{_terminals_text(terminal_manager, owner, allowed=allowed_computers(context))}",
            retryable=False,
        )
    if terminal_id is not None:
        refusal = _background_task_refusal(context, terminal_id, action)
        if refusal is not None:
            return tool_failure("not_a_terminal", refusal, retryable=False)

    try:
        # An unknown id is reported by the action, after its argument checks.
        known = None if action in {"start", "list"} else _find(terminal_manager, str(terminal_id))
        if known is not None:
            check_terminal_target(terminal_manager, context, known, arguments)
            if action in {"wait", "input", "resize", "kill"}:

                async def recheck_attachment() -> None:
                    info = terminal_manager.terminal(known.terminal_id, owner)
                    check_terminal_target(terminal_manager, context, info, arguments)
                    if not may_attach(context.permissions, info):
                        raise ComputerError(
                            "permission_denied", attached_access_refused_message(info.terminal_id)
                        )

                context.add_permission_recheck(recheck_attachment)
                await context.revalidate_permissions()
        if action == "start":
            return await _handle_start(
                terminal_manager, projects, context, arguments, scratch_areas, command_checker
            )
        if action == "list":
            return await _handle_list(terminal_manager, subagents, context, arguments)
        if action == "attach":
            return _handle_attach(terminal_manager, context, arguments)
        if action == "detach":
            return _handle_detach(terminal_manager, context, arguments)
        if action == "status":
            return await _handle_status(terminal_manager, subagents, context, arguments)
        if action == "wait":
            return await _handle_wait(terminal_manager, context, arguments)
        if action == "input":
            return await _handle_input(terminal_manager, context, arguments, command_checker)
        if action == "resize":
            return await _handle_resize(terminal_manager, context, arguments)
        return await _handle_kill(terminal_manager, context, arguments)
    except TerminalNotFoundError:
        return tool_failure(
            "terminal_not_found",
            _not_found_message(
                terminal_manager, owner, str(terminal_id), allowed=allowed_computers(context)
            ),
            retryable=False,
        )
    except TerminalAlreadyAttachedError:
        return tool_failure(
            "terminal_already_attached",
            f"{terminal_id} is attached to another Session, and a terminal is attached to one "
            "Session at a time. Nothing was changed. To read its screen without attaching it, "
            f"call terminal {_call('status', str(terminal_id))}.",
            retryable=False,
        )
    except TerminalNotAttachedError:
        return tool_failure(
            "terminal_not_attached",
            f"{terminal_id} is not attached to this Session, so there is nothing to detach. "
            "Nothing was changed.",
            retryable=False,
        )
    except TerminalInputAttachmentChangedError as error:
        code = "terminal_input_unconfirmed" if error.characters_sent else "terminal_not_owned"
        return tool_failure(
            code,
            f"{error} Check its status with terminal {_call('status', str(terminal_id))}.",
            retryable=False,
        )
    except TerminalNotOwnedError:
        return tool_failure(
            "terminal_not_owned",
            _not_owned_message(terminal_manager, str(terminal_id), action),
            retryable=False,
        )
    except TerminalInputUnconfirmedError as error:
        prior = (
            f"The preceding {error.characters_sent} characters were sent. "
            if error.characters_sent
            else ""
        )
        subject = "following key" if error.characters_sent else "input"
        return tool_failure(
            "terminal_input_unconfirmed",
            prior + f"The terminal did not confirm the {subject} write; some input may have "
            "been sent. Inspect its current state with terminal "
            f"{_call('status', str(terminal_id))} before repeating input.",
            retryable=False,
        )
    except TerminalClosedError:
        return tool_failure(
            "terminal_closed",
            _closed_message(terminal_manager, str(terminal_id), action),
            retryable=False,
        )
    except TerminalCapacityError as error:
        allowed = allowed_computers(context)
        stoppable = [
            info
            for info in error.terminals
            if info.attachment == owner
            and info.computer_id in allowed
            and info.computer_online
            and may_attach(context.permissions, info)
        ]
        return tool_failure(
            "terminal_capacity", _capacity_message(error, stoppable), retryable=True
        )
    except TerminalStaleScreenError:
        return tool_failure(
            "stale_screen",
            f"The screen of {terminal_id} changed after the revision you passed, so the input "
            f"was not sent. Read the current screen with terminal "
            f"{_call('status', str(terminal_id))}, then send the input again if it still fits.",
            retryable=True,
        )
    except ProjectWorkdirError as error:
        code = "invalid_arguments" if error.code == "invalid_workdir" else error.code
        return tool_failure(code, f"No terminal was started: {error}", retryable=False)
    except TerminalLaunchError as error:
        cause = error.__cause__
        if isinstance(cause, FileNotFoundError):
            return tool_failure(
                "terminal_command_not_found",
                _not_found_program_message(cause, arguments),
                retryable=False,
            )
        if isinstance(cause, PermissionError):
            recovery = (
                "Access was denied. Ask the user to check access to the program, its directory "
                "and the terminal log directory."
            )
        elif isinstance(cause, OSError) and (
            cause.errno == errno.ENOEXEC or getattr(cause, "winerror", None) == 193
        ):
            recovery = "The program cannot run on this computer. Pass an executable for this host."
        else:
            recovery = (
                "The terminal could not be opened. Check command, args and workdir. "
                "If they are correct, ask the user to check the terminal setup."
            )
        return tool_failure(
            "terminal_launch_failed",
            f"No terminal was started. {recovery}",
            retryable=False,
        )
    except PreparationChangedError as error:
        return tool_failure("terminal_preparation_changed", str(error), retryable=True)
    except ToolContractError as error:
        return tool_failure("invalid_arguments", str(error), retryable=False)
    except ComputerError as error:
        if action == "start" and error.code in {
            "terminal_command_not_found",
            "terminal_start_failed",
        }:
            reason = (
                "The Desktop could not find the program or its working directory."
                if error.code == "terminal_command_not_found"
                else "The Desktop could not open the terminal."
            )
            return tool_failure(
                error.code,
                f"No terminal was started. {reason} Check command and workdir on "
                "that computer, and ask the user to check access if both are correct.",
                retryable=False,
            )
        return tool_failure(error.code, error.message, retryable=False)
    except TerminalManagerError as error:
        if action == "kill" and terminal_id:
            message = (
                str(error).rstrip(". ") + ". "
                f"Check its status with terminal {_call('status', terminal_id)} before retrying."
            )
        else:
            check = _call("status", terminal_id) if terminal_id else '{"action": "list"}'
            message = (
                "The terminal operation was not confirmed. "
                f"Check its state with terminal {check} before retrying."
            )
        return tool_failure("terminal_failed", message, retryable=True)


async def _handle_start(
    terminal_manager: TerminalManager,
    projects: ProjectStore,
    context: ToolContext,
    arguments: JsonObject,
    scratch_areas: ScratchAreas | None,
    command_checker: CommandChecker | None,
) -> JsonObject:
    notes: list[str] = []
    requested_id = arguments.get("terminal_id")
    # A live terminal can be what the Agent means to use; a finished one cannot be.
    if requested_id and any(
        item.terminal_id == requested_id and not item.finished
        for item in terminal_manager.list_terminals()
    ):
        raise ToolContractError(
            f"No terminal was started. {requested_id} is already running. To type into it, "
            f'call terminal with action "input", terminal_id "{requested_id}" and the intended '
            "text or key. To start another terminal, omit terminal_id."
        )
    unsent = _UnsentStartInput.of(arguments)
    raw_command = arguments.get("command")
    command = (
        None if raw_command in (None, "") else required_string(raw_command, field_name="command")
    )
    args = optional_string_array(arguments.get("args"), field_name="args")
    if command is None and args:
        raise ToolContractError(
            "No terminal was started: args needs command, the program to start with them."
        )
    columns, rows = _dimensions(arguments, starting=True)
    assert columns is not None and rows is not None
    requested_computer = optional_string(arguments.get("computer_id"), field_name="computer_id")
    if arguments.get("group") not in (None, ""):
        notes.append(
            "group has no effect: the user sees each terminal under the conversation that "
            "started it."
        )
    if arguments.get("name") not in (None, ""):
        notes.append("name has no effect: the user calls each terminal by its call_name.")
    if context.ssh_directory is not None:
        started = await start_ssh(
            terminal_manager,
            context,
            arguments,
            requested_computer=requested_computer,
            command=command,
            args=args,
            columns=columns,
            rows=rows,
        )
        return await _started_result(terminal_manager, context, arguments, started, notes, unsent)
    if terminal_manager.computers is not None:
        computer = terminal_manager.computers.resolve(context, requested_computer, "terminal")
        if computer.id != "server":
            started = await start_remote(
                terminal_manager,
                context,
                arguments,
                computer,
                command=command,
                args=args,
                columns=columns,
                rows=rows,
            )
            return await _started_result(
                terminal_manager, context, arguments, started, notes, unsent
            )
    else:
        execution = normalize_execution(context.execution)
        target = requested_computer or execution["computer_id"]
        if target != "server" or "server" not in execution["allowed_computer_ids"]:
            recovery = (
                'To run on the server, explicitly set computer_id to "server".'
                if "server" in execution["allowed_computer_ids"]
                else "Ask the user to enable an available computer for this Session."
            )
            raise ComputerError(
                "computer_not_found",
                f"No terminal was started. Computer {target!r} is unavailable in this Session. "
                f"{recovery}",
            )
    # start sends no input: the program gets it once it is ready for it.
    raw_workdir = arguments.get("workdir")
    workdir_value = optional_string(raw_workdir, field_name="workdir")
    if raw_workdir == "":
        workdir_value = None
    workdir = _resolve_workdir(projects, context, workdir_value)
    context.record_worked_paths(workdir)
    argv, split_note = await _PREPARE_WORKER.run(
        _start_argv, terminal_manager, command, args, workdir
    )
    if split_note is not None:
        notes.append(split_note)
    owner = _owner(context)
    overlay = None
    if scratch_areas is not None:
        try:
            folder = await scratch_areas.folder_for(owner.address)
        except ScratchUnavailableError:
            # The owner logged the failure; an optional Scratch folder must not
            # prevent the Agent's program from starting.
            pass
        else:
            overlay = scratch_environment(folder)
    scope = permission_scope(context.permissions)
    if scope is not None:
        confined = await terminal_manager.confined_environment(overlay)
        if integrated_shell_kind(argv) is not None:
            await authorize_paths(
                context, [(workdir, "start_dir", {})], arguments=arguments, cwd=workdir
            )
        else:
            refused = await check_start(
                command_checker, context.permissions, argv, cwd=workdir, env=confined
            )
            if refused is not None and refused.reason != "not_permitted":
                raise PermissionDenied(refused)
            if command_checker is not None:
                await authorize_command(
                    context,
                    command_checker,
                    arguments=arguments,
                    argv=argv,
                    cwd=workdir,
                    env=confined,
                )
    if workdir_value is not None and is_project_workdir(workdir_value):
        await _PREPARE_WORKER.run(validate_project_workdir, workdir_value, workdir)
    elif not await _PREPARE_WORKER.run(workdir.is_dir):
        raise ToolContractError(
            f"No terminal was started: workdir {model_path(workdir)} is not a directory. Pass "
            "an existing directory, or omit workdir to use the working directory."
        )
    await context.revalidate_permissions(force_refresh=True)
    if permission_scope(context.permissions) != scope:
        raise PreparationChangedError(
            "No terminal was started. Permission Rules changed while the terminal was "
            "prepared. Call terminal again."
        )
    try:
        started = await terminal_manager.spawn(
            owner,
            argv,
            cwd=workdir,
            env=overlay,
            columns=columns,
            rows=rows,
            origin_run_id=context.run_id,
            execution_owner=context.execution_owner,
            permission_scope=scope,
        )
    except TerminalLaunchError as error:
        cause = error.__cause__
        if isinstance(cause, UnpassableArgumentError) and cause.index is not None:
            raise ToolContractError(_unpassable_argument_message(argv[0], cause.value)) from error
        raise
    return await _started_result(terminal_manager, context, arguments, started, notes, unsent)


def _dimensions(arguments: JsonObject, *, starting: bool) -> tuple[int | None, int | None]:
    try:
        columns = optional_int(
            arguments.get("columns"),
            field_name="columns",
            default=TERMINAL_DEFAULT_COLUMNS if starting else None,
            minimum=TERMINAL_MIN_COLUMNS,
            maximum=TERMINAL_MAX_COLUMNS,
        )
        rows = optional_int(
            arguments.get("rows"),
            field_name="rows",
            default=TERMINAL_DEFAULT_ROWS if starting else None,
            minimum=TERMINAL_MIN_ROWS,
            maximum=TERMINAL_MAX_ROWS,
        )
    except ToolContractError as error:
        outcome = "No terminal was started" if starting else "The terminal was not resized"
        raise ToolContractError(f"{outcome}: {error}. Pass a size within these bounds.") from error
    return columns, rows


def _start_argv(
    manager: TerminalManager, command: str | None, args: list[str], workdir: Path
) -> tuple[list[str], str | None]:
    """Resolve the local environment and executable off the Event Loop."""
    environment = manager.local_environment()
    if command is None:
        return default_terminal_argv(environment), None
    words = split_terminal_command(command, environment, cwd=workdir)
    if words is None:
        return [command, *args], None
    return [*words, *args], (
        f'command "{command}" is a whole command line, so it started as command '
        f'"{words[0]}" with args {json.dumps(words[1:], ensure_ascii=False)}.'
    )


async def _new_output(
    manager: TerminalManager, context: ToolContext, terminal_id: str, owner: TerminalOwner
) -> JsonObject:
    return await manager.snapshot(
        terminal_id,
        owner,
        incremental=True,
        update_limit=None if context.programmatic else _TERMINAL_PREVIEW_CHARS,
    )


async def _started_result(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
    started: TerminalInfo,
    notes: list[str],
    unsent: _UnsentStartInput,
) -> JsonObject:
    terminal_id = started.terminal_id
    owner = _owner(context)
    shown_nothing = False
    screen_withheld = False
    try:
        await terminal_manager.wait_for_startup(terminal_id)
        snapshot = await _new_output(terminal_manager, context, terminal_id, owner)
    except Exception as error:
        # The program runs: a screen that cannot be read must not hide that.
        data = _unread_output_result(
            terminal_manager, terminal_id, error, done="The program started"
        )
    else:
        if await _screen_allowed(terminal_manager, context, terminal_id, owner):
            data = _update_result(snapshot, starting=True)
            _acknowledge_after_persistence(terminal_manager, context, owner, snapshot)
            shown_nothing = not data.get("output") and not snapshot["update"].omitted
        else:
            current = _terminal_info(terminal_manager, terminal_id)
            data = {**_terminal_facts(current, owner), "note": screen_hidden_note()}
            screen_withheld = True
    running = data["state"] == "running"
    if launch_note := _terminal_info(terminal_manager, terminal_id).launch_note:
        notes.append(launch_note)
    unsent_note = unsent.note(terminal_id, running=running)
    if unsent_note is not None:
        notes.append(unsent_note)
    requested_id = arguments.get("terminal_id")
    if requested_id is not None:
        notes.append(f"start assigns the terminal_id: use {terminal_id}, not {requested_id}.")
    data = _with_notes(data, notes)
    if running and not screen_withheld:
        data["next"] = (
            _first_screen_pending_text(terminal_id) if shown_nothing else _DELIVERIES_TEXT
        )
    return tool_success(data)


async def _handle_list(
    terminal_manager: TerminalManager,
    subagents: SubAgentTree | None,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    owner = _owner(context)
    allowed = allowed_computers(context)
    terminals = [info for info in terminal_manager.list_terminals() if info.computer_id in allowed]
    holders = await _subagent_holders(subagents, owner, terminals)
    rows: list[JsonObject] = []
    for info in terminals:
        row = _terminal_facts(
            info, owner, full_program=context.programmatic and may_attach(context.permissions, info)
        )
        row.update(_attachment_fields(info, owner, holders))
        rows.append(row)
    data: JsonObject = {"terminals": rows}
    if arguments.get("computer_id"):
        data["note"] = (
            "computer_id does not filter list. It shows terminals on all computers enabled "
            "for this Session."
        )
    if context.ssh_directory is not None:
        target = context.ssh_directory
        data["computers"] = [
            {
                "computer_id": target.computer_id,
                "name": target.host,
                "platform": target.platform,
                "terminal": True,
            }
        ]
    elif terminal_manager.computers is not None:
        data["computers"] = [
            {
                "computer_id": item.id,
                "name": item.name,
                "platform": item.platform,
                "online": item.online,
                "terminal": "terminal" in item.capabilities,
            }
            for item in terminal_manager.computers.list()
            if item.id in allowed
        ]
    return tool_success(data)


async def _subagent_holders(
    subagents: SubAgentTree | None, owner: TerminalOwner, terminals: Sequence[TerminalInfo]
) -> Mapping[SessionAddress, str]:
    """The Sessions of this Session's Sub-Agents (any depth) by Sub-Agent id, when one of
    *terminals* is attached to another Session.

    A Session the user took over, and every Session below it, works for the user, so
    its terminals count as another Session's.
    """
    if subagents is None or all(info.attachment in (None, owner) for info in terminals):
        return {}
    return {subagent.session: subagent.id for subagent in await subagents.subagents(owner.address)}


def _attachment_fields(
    info: TerminalInfo, owner: TerminalOwner, holders: Mapping[SessionAddress, str]
) -> JsonObject:
    """``attached``, and ``subagent`` for a terminal a Sub-Agent of this Session holds."""
    attached = _attachment(info, owner)
    subagent = (
        holders.get(info.attachment.address)
        if attached == "other" and info.attachment is not None
        else None
    )
    if subagent is None:
        return {"attached": attached}
    return {"attached": "subagent", "subagent": subagent}


def _handle_attach(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    owner = _owner(context)
    if not may_attach(context.permissions, _terminal_info(terminal_manager, terminal_id)):
        return tool_failure(
            "permission_denied", attach_refused_message(terminal_id), retryable=False
        )
    info, changed = terminal_manager.attach(
        terminal_id,
        owner,
        origin_run_id=context.run_id,
        execution_owner=context.execution_owner,
    )
    data = _terminal_facts(info, owner, full_program=context.programmatic)
    if not changed:
        data["note"] = "The terminal was already attached to this Session; nothing changed."
    elif data["state"] == "running":
        data["next"] = _DELIVERIES_TEXT
    return tool_success(data)


def _handle_detach(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    owner = _owner(context)
    info = terminal_manager.detach(terminal_id, owner)
    return tool_success(
        _terminal_facts(
            info, owner, full_program=context.programmatic and may_attach(context.permissions, info)
        )
    )


async def _handle_status(
    terminal_manager: TerminalManager,
    subagents: SubAgentTree | None,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    start_line = optional_int(arguments.get("start_line"), field_name="start_line", minimum=0)
    default_lines = TERMINAL_STATUS_DEFAULT_LINES if start_line is not None else 0
    requested_lines = optional_int(
        arguments.get("lines"), field_name="lines", default=default_lines, minimum=0
    )
    assert requested_lines is not None
    lines = requested_lines or default_lines
    if not context.programmatic:
        lines = min(lines, TERMINAL_STATUS_MAX_LINES)
    owner = _owner(context)
    info = _terminal_info(terminal_manager, terminal_id)
    holders = await _subagent_holders(subagents, owner, [info])

    def hidden() -> JsonObject:
        info = _terminal_info(terminal_manager, terminal_id)
        facts = {**_terminal_facts(info, owner), **_attachment_fields(info, owner, holders)}
        return tool_success({**facts, "note": screen_hidden_note()})

    if not await _screen_allowed(terminal_manager, context, terminal_id):
        return hidden()
    snapshot = await terminal_manager.read(terminal_id, lines=lines, start_line=start_line)
    if not await _screen_allowed(terminal_manager, context, terminal_id):
        return hidden()
    info = _terminal_info(terminal_manager, terminal_id)
    attached_here = info.attachment == owner
    if attached_here:
        terminal_manager.follow_from(terminal_id, owner, context.run_id, context.execution_owner)
    data = _status_result(
        snapshot,
        page_lines=lines,
        unseen_from=None if start_line is not None else _unseen_from(snapshot, attached_here),
        unseen_by_you=attached_here,
        requested_start=start_line,
        programmatic=context.programmatic,
    )
    if requested_lines > lines:
        _with_notes(
            data,
            [
                f"lines was capped at {lines}; "
                "use the scrollback paging requests to read more history."
            ],
        )
    if not attached_here:
        data.update(_attachment_fields(info, owner, holders))
        if not info.finished and start_line is None:
            data["next"] = _not_attached_text(info, terminal_id)
    result = tool_success(data)
    if context.programmatic and lines:
        # A dense ANSI history can exceed the bridge limit. Never acknowledge
        # output the program cannot receive.
        _computer_result(result, allowed=allowed_computers(context))
        fits = await run_tool_worker(fits_response, result)
        if not await _screen_allowed(terminal_manager, context, terminal_id):
            return hidden()
        if not fits:
            return result_too_large()
    if attached_here and start_line is None:
        _acknowledge_after_persistence(terminal_manager, context, owner, snapshot)
    return result


async def _handle_wait(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    owner = _owner(context)
    seconds, notes, capped = _wait_seconds(
        arguments, default=TERMINAL_WAIT_DEFAULT_SECONDS, zero=TERMINAL_WAIT_MAX_SECONDS
    )
    pattern, pattern_notes = await _wait_pattern(arguments)
    notes.extend(pattern_notes)
    after_revision = optional_int(
        arguments.get("after_revision"),
        field_name="after_revision",
        default=None,
        minimum=0,
    )
    matched: list[str] = []
    terminal_manager.follow_from(terminal_id, owner, context.run_id, context.execution_owner)
    ended = await _wait_unless_released(
        context,
        terminal_manager.wait(
            terminal_id,
            owner,
            seconds=seconds,
            pattern=pattern,
            after_revision=after_revision,
            on_match=matched.append,
        ),
    )
    notes.extend(_wait_ended_notes(ended, pattern=pattern is not None, seconds=seconds))
    if capped and ended == "timeout":
        notes.append(_capped_wait_note())
    snapshot = await _new_output(terminal_manager, context, terminal_id, owner)
    await context.revalidate_permissions()
    data = _update_result(snapshot)
    _acknowledge_after_persistence(terminal_manager, context, owner, snapshot)
    data["wait_ended"] = _wait_end(ended, data)
    if ended == "timeout" and pattern is None and data["state"] == "running":
        data["next"] = "New output and exit arrive automatically."
    if matched:
        data["matched"] = _matched_line(matched[0], programmatic=context.programmatic)
    return tool_success(_with_notes(data, notes))


def _wait_end(ended: str, data: JsonObject) -> str:
    """How a wait ended, as its result's state tells it.

    A program that was stopped did not exit on its own: ``exited`` beside the
    state ``stopped`` contradicted it.
    """
    return "stopped" if ended == "exited" and data.get("state") == "stopped" else ended


async def _wait_unless_released(context: ToolContext, waiting: Awaitable[str]) -> str:
    """How *waiting* ended, including a manual release or a pending Steer."""
    released: asyncio.Future[ToolBackgroundReason] = asyncio.get_running_loop().create_future()

    def release(reason: ToolBackgroundReason) -> bool:
        if released.done() or (reason == "steering" and context.programmatic):
            return False
        released.set_result(reason)
        return True

    if context.background_registration_hook is not None:
        context.background_registration_hook(release)
    wait = asyncio.ensure_future(waiting)
    try:
        await asyncio.wait((wait, released), return_when=asyncio.FIRST_COMPLETED)
    finally:
        wait.cancel()
        released.cancel()
        await asyncio.gather(wait, return_exceptions=True)
    if not wait.cancelled():
        return wait.result()
    return released.result()


def _matched_line(line: str, *, programmatic: bool) -> str:
    """The line a pattern matched, as a result shows it."""
    line = _layout_text(line)
    if programmatic:
        return line
    line = line.strip()
    if len(line) <= _MATCHED_LINE_CHARS:
        return line
    return _prefix(line, _MATCHED_LINE_CHARS - 3) + "..."


async def _handle_input(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
    command_checker: CommandChecker | None,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    raw_data = arguments.get("data")
    if raw_data is not None and not isinstance(raw_data, str):
        raise ToolContractError("terminal was not run: data must be text.")
    if raw_data == "":
        raw_data = None
    text = arguments.get("text")
    if text is not None and not isinstance(text, str):
        raise ToolContractError("terminal was not run: text must be text.")
    if text == "":
        text = None
    key = optional_string(arguments.get("key"), field_name="key")
    if key == "":
        key = None
    if raw_data is not None and (text is not None or key is not None):
        raise ToolContractError(
            "terminal was not run: data is sent exactly as given, so it cannot be combined "
            'with text or key; put the whole sequence in data (end it with "\\r" to press '
            "Enter), or send text and key without data."
        )
    if key is not None and key not in TERMINAL_KEYS:
        raise ToolContractError(_unknown_key_message(key))
    # The schema checked references. The terminal receives their substituted values.
    for field, value in (("text", text), ("data", raw_data)):
        if isinstance(value, str) and len(value) > TERMINAL_INPUT_MAX_CHARS:
            raise ToolContractError(
                f"No input was sent. {field} exceeds {TERMINAL_INPUT_MAX_CHARS} characters "
                "after expanding references. Use smaller inputs and send the final key only once."
            )
    # A pattern or a longer wait after input is accepted for other harnesses'
    # habits, not advertised; a pattern makes input wait as wait does.
    pattern, pattern_notes = await _wait_pattern(arguments)
    seconds, notes, capped = _wait_seconds(
        arguments,
        default=TERMINAL_WAIT_DEFAULT_SECONDS if pattern is not None else TERMINAL_REPLY_SECONDS,
    )
    notes.extend(pattern_notes)
    expected_revision = optional_int(
        arguments.get("expected_screen_revision"),
        field_name="expected_screen_revision",
        default=None,
        minimum=0,
    )
    owner = _owner(context)
    info = terminal_manager.terminal(terminal_id, owner)
    prior_attention_revision = info.attention_revision if info.attention is not None else None
    revision_before_input = info.attention_revision
    scope = permission_scope(context.permissions)

    def prompt_identity() -> tuple[Any, ...]:
        current = terminal_manager.shell_state(terminal_id, owner)
        shell = terminal_manager.terminal(terminal_id, owner).shell
        if current is None:
            return (shell, None)
        return (
            shell,
            current,
            current.at_prompt,
            current.prompt_count,
            current.cwd,
            current.line(),
        )

    prepared_prompt = prompt_identity()

    async def check_input_state() -> None:
        if permission_scope(context.permissions) != scope:
            raise PreparationChangedError(
                "No input was sent. Permission Rules changed while the terminal was "
                "prepared. Call terminal again."
            )
        if prompt_identity() != prepared_prompt:
            raise PreparationChangedError(
                "No input was sent. The terminal prompt changed while the input was "
                "prepared. Call terminal again."
            )
        current = terminal_manager.terminal(terminal_id, owner)
        if current.finished or current.finished_at is not None:
            raise TerminalClosedError("Terminal Session is no longer running")
        if expected_revision is not None and expected_revision != current.screen_revision:
            raise TerminalStaleScreenError("Terminal screen changed")

    context.add_permission_recheck(check_input_state)
    await check_input_state()
    checked = await authorize_input(
        command_checker,
        context,
        terminal_manager.shell_state(terminal_id, owner),
        info.shell,
        data=raw_data,
        text=text,
        key=key,
        arguments=context.public_arguments or arguments,
    )
    if isinstance(checked, UnfollowableInput):
        return tool_failure("permission_denied", checked.message(), retryable=False)
    if scope is None and checked is None:
        # An unrestricted unfollowable key intentionally forgets the tracked line.
        prepared_prompt = prompt_identity()
    if context.permissions.restricted and checked is not None and expected_revision is None:
        expected_revision = info.screen_revision
    await context.revalidate_permissions()
    await context.commit_prepared_secrets()
    await context.revalidate_permissions()
    sent = await terminal_manager.send_input(
        terminal_id,
        owner,
        data=raw_data if isinstance(raw_data, str) else None,
        text=text if isinstance(text, str) else None,
        key=key,
        expected_screen_revision=expected_revision,
        origin_run_id=context.run_id,
        execution_owner=context.execution_owner,
    )
    if checked is not None:
        checked.sent(pasted=bool(sent.get("pasted")))
    if not sent["characters_sent"]:
        return tool_success(
            {
                "terminal_id": terminal_id,
                "note": "Nothing was typed, because text, key and data were empty. To see what "
                f"the terminal shows, call terminal {_call('status', terminal_id)}.",
            }
        )
    if prior_attention_revision is not None:
        context.after_result_persisted(
            lambda: terminal_manager.acknowledge_attention(
                terminal_id, owner, prior_attention_revision
            )
        )
    typed: JsonObject = {}
    if isinstance(text, str) and ("\n" in text or "\r" in text):
        # Whether the lines went as one pasted block, or each line break as Enter.
        typed["pasted"] = bool(sent.get("pasted"))
    if typed.get("pasted") and isinstance(text, str) and "\x1b[201~" in text:
        notes.append("The embedded bracketed-paste end marker was removed from text.")
    if isinstance(text, str) and key is None and raw_data is None:
        notes.insert(
            0,
            "Line breaks pressed Enter; the last line was sent without Enter."
            if typed.get("pasted") is False
            else "Sent without Enter.",
        )
    key_unsent = sent.get("key_unsent")
    if key_unsent == "ended":
        # The program ended on the text, as on "q" for quit: typing it again
        # would repeat what it did.
        notes.insert(0, f'Text was typed, but key "{key}" was not sent: terminal input had closed.')
    elif key_unsent == "refused":
        press = json.dumps({"action": "input", "terminal_id": terminal_id, "key": key})
        notes.insert(
            0,
            f'Text was typed, but the terminal refused key "{key}". To press it, call '
            f"terminal {press}.",
        )
    matched: list[str] = []
    try:
        if pattern is not None:
            # A long wait is no typing: the program works without the focus.
            await terminal_manager.release_focus(terminal_id, owner)
            ended = await _wait_unless_released(
                context,
                terminal_manager.wait(
                    terminal_id,
                    owner,
                    seconds=seconds,
                    pattern=pattern,
                    after_revision=revision_before_input,
                    on_match=matched.append,
                ),
            )
        else:
            # The reply: the output pauses after the input, as start's first screen does.
            ended = await terminal_manager.wait_for_reply(
                terminal_id,
                owner,
                seconds=seconds,
                after_quiet=None if key_unsent == "ended" else int(sent["quiet_boundaries"]),
            )
        snapshot = await _new_output(terminal_manager, context, terminal_id, owner)
    except Exception as error:
        # The input was sent: a screen that cannot be read must not hide that.
        data = _unread_output_result(
            terminal_manager, terminal_id, error, done="The input was sent"
        )
        return tool_success(_with_notes({**data, **typed}, notes))
    finally:
        with contextlib.suppress(Exception):
            await terminal_manager.release_focus(terminal_id, owner)
    if not await _screen_allowed(terminal_manager, context, terminal_id, owner):
        current = _terminal_info(terminal_manager, terminal_id)
        data = {**_terminal_facts(current, owner), "note": screen_hidden_note()}
        return tool_success(_with_notes({**data, **typed}, notes))
    notes.extend(_wait_ended_notes(ended, pattern=pattern is not None, seconds=seconds))
    if capped and ended == "timeout":
        notes.append(_capped_wait_note())
    data = _update_result(snapshot)
    _acknowledge_after_persistence(terminal_manager, context, owner, snapshot)
    if pattern is not None:
        data["wait_ended"] = _wait_end(ended, data)
    elif snapshot.get("state") == "working":
        # The reply paused or ran out of time while the program still works.
        data["next"] = _REPLY_PENDING_TEXT
    elif data["state"] == "running" and snapshot.get("idle_reason") != "declared":
        # Its work ended only by evidence: it can go on without declaring it.
        data["next"] = _PAUSED_TEXT
    if matched:
        data["matched"] = _matched_line(matched[0], programmatic=context.programmatic)
    result = _with_notes({**data, **typed}, notes)
    if "next" in result:
        # What to do next closes the result, after what was typed.
        result["next"] = result.pop("next")
    return tool_success(result)


async def _handle_resize(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    owner = _owner(context)
    columns, rows = _dimensions(arguments, starting=False)
    info = terminal_manager.terminal(terminal_id, owner)
    if columns is None and rows is None:
        raise ToolContractError(
            f"terminal was not run: resize needs columns, rows or both. {terminal_id} is "
            f"{info.columns} columns x {info.rows} rows; columns can be "
            f"{TERMINAL_MIN_COLUMNS}-{TERMINAL_MAX_COLUMNS}, rows "
            f"{TERMINAL_MIN_ROWS}-{TERMINAL_MAX_ROWS}."
        )
    columns = info.columns if columns is None else columns
    rows = info.rows if rows is None else rows
    terminal_manager.follow_from(terminal_id, owner, context.run_id, context.execution_owner)
    changed = await terminal_manager.resize(
        terminal_id, owner, columns=columns, rows=rows, seconds=TERMINAL_REPLY_SECONDS
    )
    snapshot = await _new_output(terminal_manager, context, terminal_id, owner)
    if not await _screen_allowed(terminal_manager, context, terminal_id, owner):
        current = _terminal_info(terminal_manager, terminal_id)
        return tool_success({**_terminal_facts(current, owner), "note": screen_hidden_note()})
    data = _update_result(snapshot)
    _acknowledge_after_persistence(terminal_manager, context, owner, snapshot)
    # The Agent asked for this size; the notice is for sizes it did not set.
    data.pop("size_change", None)
    notes = [] if changed else [f"{terminal_id} already had this size; nothing changed."]
    result = _with_notes(data, notes)
    if snapshot.get("state") == "working":
        # What to do next closes the result.
        result["next"] = _REPLY_PENDING_TEXT
    return tool_success(result)


async def _handle_kill(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    owner = _owner(context)
    before = _terminal_info(terminal_manager, terminal_id)
    after = await terminal_manager.kill(terminal_id, owner)
    data: JsonObject = {"terminal_id": terminal_id, "state": _agent_state(after)}
    if after.exit_code is not None:
        data["exit_code"] = after.exit_code
    if before.finished:
        snapshot = await _new_output(terminal_manager, context, terminal_id, owner)
        if await _screen_allowed(terminal_manager, context, terminal_id, owner):
            data = _update_result(snapshot)
            _acknowledge_after_persistence(terminal_manager, context, owner, snapshot)
        else:
            _with_notes(data, [screen_hidden_note()])
        _with_notes(data, ["The program had already ended; nothing was stopped."])
    else:
        context.after_result_persisted(
            lambda: terminal_manager.acknowledge_exit(terminal_id, owner)
        )
    return tool_success(data)


async def _screen_allowed(
    manager: TerminalManager,
    context: ToolContext,
    terminal_id: str,
    owner: TerminalOwner | None = None,
) -> bool:
    """Refresh permission to publish output after a launch, action, or screen read."""
    boundary = context.permissions
    allowed = allowed_computers(context)
    if context.approval_refresh_hook is not None:
        boundary, execution = await context.approval_refresh_hook(False)
        allowed = set(normalize_execution(execution)["allowed_computer_ids"])
    info = _find(manager, terminal_id)
    return (
        info is not None
        and (owner is None or info.attachment == owner)
        and info.computer_id in allowed
        and (info.computer_id == "server" or not boundary.restricted)
        and may_attach(boundary, info)
    )


def _acknowledge_after_persistence(
    terminal_manager: TerminalManager,
    context: ToolContext,
    owner: TerminalOwner,
    snapshot: dict[str, Any],
) -> None:
    """Once the result is durable, advance the attachment's output position."""
    observation = snapshot["observation"]
    if observation is None:
        return
    attention = snapshot.get("attention")
    terminal_id = str(snapshot["terminal_id"])
    ended = snapshot.get("state") in {"exited", "error"}

    def acknowledge() -> None:
        if not terminal_manager.acknowledge_screen(terminal_id, owner, observation):
            return
        if isinstance(attention, dict) and isinstance(attention.get("revision"), int):
            terminal_manager.acknowledge_attention(terminal_id, owner, attention["revision"])
        if ended:
            terminal_manager.acknowledge_exit(terminal_id, owner)

    context.after_result_persisted(acknowledge, requires_output=True)


def _resolve_workdir(
    projects: ProjectStore,
    context: ToolContext,
    workdir_value: str | None,
) -> Path:
    if workdir_value is None:
        return context.path_target(context.effective_cwd, access="start_dir")
    if is_project_workdir(workdir_value):
        return project_workdir(
            projects, workdir_value, permissions=context.permissions, prepare_only=True
        )
    return context.path_target(workdir_value, access="start_dir")


def _owner(context: ToolContext) -> TerminalOwner:
    return TerminalOwner(context.project_id, context.agent_id, context.session_id)


def register_terminal_tool(
    registry: ToolRegistry,
    terminal_manager: TerminalManager,
    projects: ProjectStore,
    *,
    subagents: SubAgentTree | None = None,
    scratch_areas: ScratchAreas | None = None,
    command_checker: CommandChecker | None = None,
) -> None:
    """Register the Agent-facing terminal Tool.

    *subagents* tells which Sessions descend from the caller, so ``list`` and
    ``status`` name the Sub-Agent that holds a terminal; without it such a
    terminal shows as attached to another Session. *command_checker* checks
    a restricted Session's programs and shell lines (``_terminal_permissions``).
    """
    registry.register(
        TERMINAL_TOOL_NAME,
        TERMINAL_TOOL_DESCRIPTION,
        TERMINAL_TOOL_PARAMETERS,
        make_terminal_handler(
            terminal_manager,
            projects,
            subagents,
            scratch_areas=scratch_areas,
            command_checker=command_checker,
        ),
        summary="Drive interactive programs such as REPLs and coding-agent CLIs.",
        family="execution",
        open_input_schema=True,
        unadvertised_parameters=TERMINAL_UNADVERTISED_PARAMETERS,
        argument_normalizer=normalize_terminal_arguments,
        announce_changes=(
            "description",
            "parameters.computer_id",
            "parameters.workdir",
            "parameters.lines",
        ),
        # Answers password prompts; the length limit applies to the real value.
        secret_sinks={"text": "terminal", "data": "terminal"},
        defer_secret_consumption=True,
        result_schema={"type": "object"},
        display=ToolDisplay(
            parts_builder=_terminal_display_parts,
            fact_builder=result_count_fact_builder("terminals", when_arguments={"action": "list"}),
            detail_builder=_terminal_detail_blocks,
        ),
    )


__all__ = [
    "TERMINAL_ACTIONS",
    "TERMINAL_KEYS",
    "TERMINAL_TOOL_DESCRIPTION",
    "TERMINAL_TOOL_NAME",
    "TERMINAL_TOOL_PARAMETERS",
    "TERMINAL_UNADVERTISED_PARAMETERS",
    "TERMINAL_WAIT_DEFAULT_SECONDS",
    "TERMINAL_WAIT_MAX_SECONDS",
    "make_terminal_handler",
    "project_terminal_tool_definitions",
    "register_terminal_tool",
]
