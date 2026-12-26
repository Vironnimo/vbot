"""Approval identity, slot-free waits and authority refresh for a single Tool call."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, cast

from core.computers import normalize_execution
from core.permissions import ApprovalRequirement
from core.runs import is_unattended_run_kind
from core.tools.contracts import JsonObject

if TYPE_CHECKING:
    from core.tools._tool_context import ToolContext


class ToolApprovalCancelledError(Exception):
    """The user cancelled this Tool call while it waited, before it did anything."""


def approval_invocation(
    context: ToolContext, arguments: JsonObject, cwd: Path | None
) -> tuple[str, Path | PurePosixPath | None]:
    display_cwd: Path | PurePosixPath | None = cwd
    if (
        context.ssh_directory is not None
        and context.tool_name in {"bash", "terminal"}
        and (cwd is not None or isinstance(arguments.get("workdir"), str))
    ):
        # The shell reviewer supplies the expanded SSH workdir in the arguments.
        # An SSH path stays in the target's dialect even on a Windows server.
        display_cwd = PurePosixPath(context.ssh_directory.resolve(arguments.get("workdir") or "."))
        directory: str | None = display_cwd.as_posix()
    else:
        directory = str(cwd.resolve()) if cwd is not None else None
    identity = json.dumps(
        [context.tool_name, arguments, directory, context.permission_access.computer_id],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return identity, display_cwd


async def wait_without_slot[T](context: ToolContext, pending: Awaitable[T]) -> T:
    """Wait without an execution slot until *pending* settles or this call is cancelled."""
    waiting = asyncio.ensure_future(pending)
    # The wrapper includes slot reacquisition; stopping the Tool must also
    # interrupt that wait after the approval Future has already settled.
    finishing = (
        asyncio.ensure_future(context.approval_wait_hook(waiting))
        if context.approval_wait_hook
        else waiting
    )

    def cancel_wait() -> None:
        if not finishing.done():
            finishing.cancel()
        if not waiting.done():
            waiting.cancel()

    context.on_cancel(cancel_wait)
    try:
        result = await finishing
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if (
            finishing.cancelled()
            and context.was_cancelled_by_user()
            and not context.is_cancelled()
            and current is not None
            and not current.cancelling()
        ):
            raise ToolApprovalCancelledError from None
        raise
    if context.is_cancelled():
        raise asyncio.CancelledError
    if context.was_cancelled_by_user():
        raise ToolApprovalCancelledError
    return cast(T, result)


async def ask_for_approval(
    context: ToolContext,
    reason: str,
    requirements: Sequence[ApprovalRequirement],
    arguments: JsonObject,
    cwd: Path | None,
) -> bool:
    hook = context.approval_hook
    if hook is None or context.permissions.refuses_approvals:
        object.__setattr__(context, "approval_unavailable", True)
        if hook is not None:
            _, display_cwd = approval_invocation(context, arguments, cwd)
            await hook(context, reason, requirements, arguments, display_cwd)
        return False
    invocation, display_cwd = approval_invocation(context, arguments, cwd)
    object.__setattr__(context, "approval_requested", True)
    object.__setattr__(context, "_approval_waited", True)
    allowed = await wait_without_slot(
        context, hook(context, reason, requirements, arguments, display_cwd)
    )
    if not allowed and not context.is_cancelled() and not is_unattended_run_kind(context.run_kind):
        object.__setattr__(context, "approval_rejected", True)
    if allowed is True and all(
        requirement.computer_id == context.permission_access.computer_id
        for requirement in requirements
    ):
        context._approved_invocations.add(invocation)
    return bool(allowed) and not context.is_cancelled()


async def refresh_permissions(context: ToolContext, force_refresh: bool) -> bool:
    if context.approval_refresh_hook is None:
        return False
    boundary, execution = await context.approval_refresh_hook(force_refresh)
    if normalize_execution(execution) != normalize_execution(context.execution):
        return False
    object.__setattr__(context, "permissions", boundary)
    context.permission_access.boundary = boundary
    object.__setattr__(context, "_approval_waited", False)
    return True


async def recheck_authority(context: ToolContext, enforce_cancel: bool) -> None:
    if enforce_cancel and context.is_cancelled():
        raise asyncio.CancelledError
    if enforce_cancel and context.was_cancelled_by_user():
        raise ToolApprovalCancelledError
    if context._async_authority_recheck is not None:
        await context._async_authority_recheck()
    elif context.authority_recheck is not None:
        context.authority_recheck()
