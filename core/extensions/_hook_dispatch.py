"""Ordered Chat Hooks and Channel interaction dispatch in one Extension registry."""

from __future__ import annotations

import copy
import time
from collections import defaultdict
from typing import Any

from core.extensions._callbacks import (
    HANDLER_FAILED as _HANDLER_FAILED,
)
from core.extensions._callbacks import (
    _guard_current_handler,
    _log_slow_extension_handler,
    invoke_hook_fail_open,
    invoke_isolated_handler,
)
from core.extensions._declarations import (
    Deny,
    HookContext,
    HookHandler,
    Modify,
    RegisteredHandler,
    Replace,
    ToolCallDecision,
    ToolResultValidator,
)
from core.extensions.interactions import (
    InteractionEvent,
    InteractionResponder,
)
from core.utils.logging import get_logger

_LOGGER = get_logger("extensions")


class HookDispatch:
    """Keep the live handlers and their retry windows together through retirement."""

    def __init__(self) -> None:
        self._handlers: dict[str, list[RegisteredHandler]] = defaultdict(list)
        self._hook_retry_after: dict[tuple[str, str, int], float] = {}
        self._interaction_handlers: dict[str, RegisteredHandler] = {}

    def _clear_handlers(self) -> None:
        self._handlers = defaultdict(list)
        self._hook_retry_after.clear()
        self._interaction_handlers = {}

    def install_handler(self, extension_name: str, event: str, handler: HookHandler) -> None:
        """Add one hook handler to the live dispatch table under *extension_name*.

        The apply phase's primitive: it threads each loaded extension's hook
        declarations into ``_handlers`` in load order. Tests build a dispatch
        table through this seam without the full filesystem load path.
        """
        self._handlers[event].append((extension_name, handler))

    def _remove_handlers(self, extension_name: str) -> None:
        """Drop every hook handler registered under *extension_name* from dispatch."""
        for key in tuple(self._hook_retry_after):
            if key[0] == extension_name:
                del self._hook_retry_after[key]
        for event in list(self._handlers):
            self._handlers[event] = [
                pair for pair in self._handlers[event] if pair[0] != extension_name
            ]

    def _remove_interaction_handlers(self, extension_name: str) -> None:
        """Drop every interaction prefix registered under *extension_name*."""
        self._interaction_handlers = {
            prefix: entry
            for prefix, entry in self._interaction_handlers.items()
            if entry[0] != extension_name
        }

    async def _invoke_hook(
        self,
        event: str,
        extension_name: str,
        handler: HookHandler,
        ctx: HookContext,
        payload: dict[str, Any],
    ) -> Any:
        def current() -> bool:
            return any(
                name == extension_name and candidate is handler
                for name, candidate in self._handlers.get(event, ())
            )

        return await invoke_hook_fail_open(
            event,
            extension_name,
            _guard_current_handler(handler, current),
            ctx,
            payload,
            self._hook_retry_after,
            id(handler),
        )

    async def dispatch_run_start(self, ctx: HookContext, *, session_id: str, agent_id: str) -> None:
        """Observer event: run all ``run_start`` handlers; ignore return values."""
        payload = {"session_id": session_id, "agent_id": agent_id}
        for extension_name, handler in self._handlers.get("run_start", []):
            await self._invoke_hook("run_start", extension_name, handler, ctx, payload)

    async def dispatch_run_end(
        self, ctx: HookContext, *, session_id: str, agent_id: str, outcome: str
    ) -> None:
        """Observer event: run all ``run_end`` handlers; ignore return values."""
        payload = {"session_id": session_id, "agent_id": agent_id, "outcome": outcome}
        for extension_name, handler in self._handlers.get("run_end", []):
            await self._invoke_hook("run_end", extension_name, handler, ctx, payload)

    @property
    def has_context_handlers(self) -> bool:
        """Whether a Context hook can read or rewrite the request."""
        return bool(self._handlers.get("context"))

    @property
    def has_tool_call_handlers(self) -> bool:
        """Whether a Tool call has a decision pipeline to dispatch."""
        return bool(self._handlers.get("tool_call"))

    @property
    def has_tool_result_handlers(self) -> bool:
        """Whether a Tool result has a replacement pipeline to dispatch."""
        return bool(self._handlers.get("tool_result"))

    async def dispatch_context(self, ctx: HookContext, *, messages: list) -> list:
        """Pipeline event: each handler may replace the running message list.

        Threads the list through every handler in load order: a handler returning
        a list makes it the current list (the next handler sees it); any other
        return leaves the running list unchanged. Returns the final list.

        Each handler gets a private message list. Only a completed handler's
        changes reach the next handler or the request. Without a context
        handler the caller's list is returned as it is and nothing is copied.
        """
        handlers = self._handlers.get("context", [])
        if not handlers:
            return messages
        current = messages
        for extension_name, handler in handlers:
            payload = {"messages": copy.deepcopy(current)}
            result = await self._invoke_hook("context", extension_name, handler, ctx, payload)
            if result is _HANDLER_FAILED:
                continue
            current = result if isinstance(result, list) else payload["messages"]
        return copy.deepcopy(current)

    async def dispatch_tool_call(
        self,
        ctx: HookContext,
        *,
        tool_name: str,
        tool_call_id: str,
        input: dict[str, Any],
        validator: ToolResultValidator,
    ) -> ToolCallDecision:
        """Decision pipeline: handlers may modify the input, deny, or replace.

        Each handler returns ``None`` (continue unchanged), ``Modify(input)``
        (the input is replaced and the next handler sees it), ``Deny(reason)``
        (stops the pipeline; the tool is not executed), or ``Replace(result)``
        (stops the pipeline; ``result`` must pass ``validator`` or it is logged
        and treated as continue). Any other return is ignored with a warning —
        plain dicts no longer short-circuit a tool call. Returns a
        ``ToolCallDecision`` describing the effective input and disposition.
        """
        current_input = input
        for extension_name, handler in self._handlers.get("tool_call", []):
            hook_input = copy.deepcopy(current_input)
            payload = {
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "input": hook_input,
            }
            decision = await self._invoke_hook("tool_call", extension_name, handler, ctx, payload)
            if decision is _HANDLER_FAILED:
                continue
            current_input = copy.deepcopy(hook_input)
            if decision is None:
                continue
            if isinstance(decision, Modify):
                if isinstance(decision.input, dict):
                    current_input = copy.deepcopy(decision.input)
                else:
                    _LOGGER.warning(
                        "Extension %r tool_call Modify ignored: input is not a dict",
                        extension_name,
                    )
                continue
            if isinstance(decision, Deny):
                return ToolCallDecision(
                    effective_input=current_input,
                    deny_reason=decision.reason,
                    deny_extension=extension_name,
                )
            if isinstance(decision, Replace):
                validated = validator(extension_name, decision.result)
                if validated is None:
                    continue
                return ToolCallDecision(
                    effective_input=current_input, replacement=copy.deepcopy(validated)
                )
            _LOGGER.warning(
                "Extension %r tool_call handler returned an unsupported value (%s); "
                "ignoring. Return None, Modify, Deny, or Replace.",
                extension_name,
                type(decision).__name__,
            )
        return ToolCallDecision(effective_input=current_input)

    async def dispatch_tool_result(
        self,
        ctx: HookContext,
        *,
        tool_name: str,
        tool_call_id: str,
        input: dict[str, Any],
        result: dict[str, Any],
        validator: ToolResultValidator,
    ) -> dict[str, Any]:
        """Replace-style pipeline: each handler may swap in a full envelope.

        Each handler receives the running envelope and returns a full
        replacement envelope (validated; valid replaces the running result,
        invalid is dropped) or ``None`` to leave it unchanged. There is no
        shallow-merge patching. Returns the final (possibly unchanged) envelope.
        """
        current = result
        for extension_name, handler in self._handlers.get("tool_result", []):
            payload: dict[str, Any] = {
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "input": copy.deepcopy(input),
                "result": copy.deepcopy(current),
            }
            hook_result = await self._invoke_hook(
                "tool_result", extension_name, handler, ctx, payload
            )
            if hook_result is _HANDLER_FAILED:
                continue
            if hook_result is None:
                current = payload["result"]
                continue
            if isinstance(hook_result, dict):
                validated = validator(extension_name, hook_result)
                if validated is not None:
                    current = validated
        return current if current is result else copy.deepcopy(current)

    async def dispatch_channel_interaction(
        self, event: InteractionEvent, responder: InteractionResponder
    ) -> bool:
        """Route one channel button-tap to the extension registered for its prefix.

        The prefix is ``event.data`` up to the first ``":"``. Returns ``False``
        when no handler is registered for that prefix (the channel still
        acknowledges the tap itself). When a handler matches it is invoked
        ``handler(event, responder)`` with the same fail-open isolation as hook
        dispatch — a raising handler is logged at ``warning`` and swallowed — and
        ``True`` is returned (a handler *matched*, even if it raised), so the
        channel does not mistake a raising handler for an unhandled tap.
        """
        prefix = event.data.split(":", 1)[0]
        entry = self._interaction_handlers.get(prefix)
        if entry is None:
            return False
        extension_name, handler = entry
        started_at = time.perf_counter()
        try:
            await invoke_isolated_handler(
                _guard_current_handler(
                    handler, lambda: self._interaction_handlers.get(prefix) is entry
                ),
                event,
                responder,
                extension_name=extension_name,
                description=f"interaction:{prefix} handler",
            )
        except Exception as exc:
            _LOGGER.warning(
                "Extension %r interaction handler %r raised: %s",
                extension_name,
                prefix,
                exc,
                exc_info=True,
            )
        finally:
            _log_slow_extension_handler(
                extension_name=extension_name,
                handler_kind=f"interaction:{prefix}",
                started_at=started_at,
            )
        return True
