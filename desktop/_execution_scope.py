"""Native handler lifecycle and outstanding work retained across socket reconnects."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from core.utils.ids import new_id
from desktop._execution_grants import SharingError
from desktop.credentials import StoredComputerIdentity
from desktop.extensions import ExecutionHandler, NativeCapability
from desktop.wakeword.sharing import WakewordRouting

if TYPE_CHECKING:
    from desktop.wakeword.controller import VoiceController

logger = logging.getLogger("vbot.desktop.execution")
_wait_for_retirement = asyncio.wait


async def _cleanup_capability(hook: Callable[[], Awaitable[None]]) -> None:
    # gather() cannot collect a SystemExit once it escapes a child Task.
    try:
        await hook()
    except SystemExit as error:
        raise RuntimeError("Native capability cleanup called sys.exit()") from error


@dataclass
class ExecutionScope:
    origin: str
    identity: StoredComputerIdentity
    instance_id: str = field(default_factory=lambda: new_id("pci"))
    server_instance: str | None = None
    capability_updates: bool = False
    catalog_revision: int = 0
    handlers: dict[str, ExecutionHandler] = field(default_factory=dict)
    ready: set[str] = field(default_factory=set)
    revoked: set[str] = field(default_factory=set)
    declarations: dict[str, NativeCapability] = field(default_factory=dict)
    retiring: dict[str, tuple[ExecutionHandler, NativeCapability]] = field(default_factory=dict)
    retirement_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    calls: set[asyncio.Task[None]] = field(default_factory=set)
    capability_calls: dict[asyncio.Task[None], str] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)
    seen_order: deque[str] = field(default_factory=deque)
    connection: int = 0
    closing: bool = False

    async def configure(
        self,
        declarations: dict[str, NativeCapability],
        enabled: set[str],
        *,
        revoked: set[str],
        voice: VoiceController | None,
        emit_event: Callable[[ExecutionScope, str, NativeCapability, str, dict[str, Any]], None],
        retirement_timeout: float,
    ) -> dict[str, str]:
        """Retire obsolete handlers before admitting replacements. Preserve failed cleanups."""
        errors: dict[str, str] = {}
        retired = {
            name
            for name in self.handlers
            if name in revoked
            or name not in enabled
            or self.declarations[name].identity != declarations[name].identity
        }
        self._start_retirements(retired)
        if self.retirement_tasks:
            # One budget covers the entire batch. A timed-out close or admitted
            # call remains owned and quarantined; cancelling its await could hide
            # a still-running worker and incorrectly admit a second handler.
            loop = asyncio.get_running_loop()
            started = loop.time()
            await _wait_for_retirement(self.retirement_tasks.values(), timeout=retirement_timeout)
            retirement_timeout = max(0.0, retirement_timeout - (loop.time() - started))
        for capability in tuple(self.retirement_tasks):
            if failure := self._collect_retirement(capability):
                errors[capability] = failure
        failed_initializations: set[str] = set()
        for capability in sorted(enabled):
            if capability in self.retiring:
                continue
            try:
                handler = self.handlers.get(capability)
                if handler is None:
                    # The event sink is fenced by object identity. A retry can
                    # create a new handler from the very same catalog entry.
                    declaration = replace(declarations[capability])

                    def emit(
                        event: str,
                        data: dict[str, Any],
                        cap: str = capability,
                        declared: NativeCapability = declaration,
                    ) -> None:
                        emit_event(self, cap, declared, event, data)

                    handler = declaration.factory(emit)
                    if isinstance(handler, WakewordRouting):
                        if voice is None:
                            raise RuntimeError("Desktop Voice is unavailable")
                        handler.bind(voice, self.origin)
                    self.handlers[capability] = handler
                    self.declarations[capability] = declaration
                    if not all(
                        callable(getattr(handler, method, None))
                        for method in ("execute", "disconnected", "close")
                    ):
                        raise TypeError("A capability factory must return an execution handler")
                ready = getattr(handler, "ready", None)
                reason = await ready() if ready is not None else None
                if reason is None:
                    self.ready.add(capability)
                    continue
                errors[capability] = str(reason)
            except (Exception, SystemExit) as error:
                errors[capability] = type(error).__name__
            # Failed initialization must not break another capability's native
            # lifetime or advertise the incomplete handler on the next link.
            failed = self.handlers.pop(capability, None)
            self.ready.discard(capability)
            self.declarations.pop(capability, None)
            if failed is not None and callable(getattr(failed, "close", None)):
                # A live reconfiguration may be cancelled by a socket loss. Keep
                # ownership until cleanup settles, just as for a revoked grant.
                self.retiring[capability] = failed, declarations[capability]
                self.retirement_tasks[capability] = asyncio.create_task(
                    self._retire_handler(capability, failed)
                )
                failed_initializations.add(capability)
        if failed_initializations:
            await _wait_for_retirement(
                [self.retirement_tasks[name] for name in failed_initializations],
                timeout=retirement_timeout,
            )
            for capability in failed_initializations:
                if failure := self._collect_retirement(capability):
                    errors[capability] += f"; {failure}"
        return errors

    def _collect_retirement(self, capability: str) -> str | None:
        task = self.retirement_tasks[capability]
        if not task.done():
            return "retirement: timeout; cleanup still pending"
        self.retirement_tasks.pop(capability)
        if task.cancelled():
            return "close: CancelledError"
        try:
            task.result()
        except Exception as error:
            return f"close: {type(error).__name__}"
        self.retiring.pop(capability)
        return None

    def _start_retirements(self, retired: set[str]) -> None:
        for capability in retired:
            self.ready.discard(capability)
            self.retiring[capability] = (
                self.handlers.pop(capability),
                self.declarations.pop(capability),
            )
        for capability, (handler, _declaration) in self.retiring.items():
            if capability not in self.retirement_tasks:
                self.retirement_tasks[capability] = asyncio.create_task(
                    self._retire_handler(capability, handler)
                )

    async def _retire_handler(self, capability: str, handler: ExecutionHandler) -> None:
        """Close exactly once while pending; retain every admitted call to settlement."""
        await _cleanup_capability(handler.close)
        pending = [task for task, name in self.capability_calls.items() if name == capability]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def disconnect(self) -> None:
        handlers = tuple(self.handlers.items())
        results = await asyncio.gather(
            *(_cleanup_capability(handler.disconnected) for _, handler in handlers),
            return_exceptions=True,
        )
        for (capability, _), result in zip(handlers, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "Desktop capability disconnect failed (capability=%s error_type=%s)",
                    capability,
                    type(result).__name__,
                )

    async def close(self) -> None:
        self.closing = True
        await self.disconnect()
        self._start_retirements(set(self.handlers))
        tasks = tuple(self.retirement_tasks.items())
        closed = await asyncio.gather(*(task for _, task in tasks), return_exceptions=True)
        for (capability, _), result in zip(tasks, closed, strict=True):
            self.retirement_tasks.pop(capability)
            if isinstance(result, BaseException):
                logger.warning(
                    "Desktop capability close failed (capability=%s error_type=%s)",
                    capability,
                    type(result).__name__,
                )
            else:
                self.retiring.pop(capability)
        if self.retiring:
            raise SharingError(
                "computer_capability_unavailable",
                "Could not close the previous computer capabilities",
            )
        if self.calls:
            await asyncio.gather(*tuple(self.calls), return_exceptions=True)
