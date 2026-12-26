"""Terminal listing, status, output acknowledgement and waits for Agent actions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from core.computers import normalize_execution
from core.sessions import SessionAddress
from core.tools._programmatic_results import fits_response, result_too_large
from core.tools._tool_workers import run_tool_worker
from core.tools.arguments import (
    optional_int,
    required_string,
)
from core.tools.terminal_manager import (
    TERMINAL_STATUS_DEFAULT_LINES,
    TERMINAL_STATUS_MAX_LINES,
    TerminalInfo,
    TerminalManager,
    TerminalOwner,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_success,
)

if TYPE_CHECKING:
    from core.runs.run import ToolBackgroundReason
    from core.subagents import SubAgentTree

from ._terminal_definition import (
    _MATCHED_LINE_CHARS,
    TERMINAL_WAIT_DEFAULT_SECONDS,
    TERMINAL_WAIT_MAX_SECONDS,
)
from ._terminal_permissions import (
    may_attach,
    screen_hidden_note,
)
from ._terminal_results import (
    _TERMINAL_PREVIEW_CHARS,
    _attachment,
    _capped_wait_note,
    _computer_result,
    _find,
    _layout_text,
    _not_attached_text,
    _prefix,
    _status_result,
    _terminal_facts,
    _terminal_info,
    _unseen_from,
    _update_result,
    _wait_ended_notes,
    _wait_pattern,
    _wait_seconds,
    _with_notes,
)
from ._terminal_target import (
    _owner,
    allowed_computers,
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

    context.register_background_wait(release)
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
