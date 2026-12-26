"""Resolve Extension task groups with live authorization before dispatch and publication."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import TYPE_CHECKING

from core.tools._background_tasks_arguments import (
    BACKGROUND_TASKS_TOOL_NAME,
    NO_EFFECT_FIELDS,
)
from core.tools._tool_context import ToolApprovalCancelledError
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolNotFoundError,
    ToolRegistry,
    tool_failure,
)
from core.utils.logging import get_logger

from ._background_tasks_arguments import _no_effect_notes

if TYPE_CHECKING:
    # Imported for annotations only: ``core.subagents`` imports the Tool package.
    from core.tools._tool_definitions import Tool

_LOGGER = get_logger("tools.background_tasks")


class BackgroundGroups:
    """Own group lookups and isolate a failed callback from other task sources."""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry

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

    def current(self, group: Tool, context: ToolContext) -> bool:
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
            if context.is_cancelled() or not self.current(group, context):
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

    async def saved_task(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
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
                if not self.current(group, context):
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

    async def collect(
        self, context: ToolContext
    ) -> tuple[list[tuple[Tool, JsonObject]], list[str]]:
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
        return candidates, failed
