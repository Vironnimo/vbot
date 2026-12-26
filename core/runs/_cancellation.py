"""Schedule and drain Run and per-Tool cancellation callbacks together."""

import asyncio
import inspect
import logging
from collections.abc import Callable, Coroutine
from typing import Any, cast

CancelCallback = Callable[[], Any]
_LOGGER = logging.getLogger("vbot.runs")


class _CancelledToolCallSentinel:
    """Internal marker that a per-tool-call cancel was already invoked."""


_CANCELLED_TOOL_CALL = _CancelledToolCallSentinel()


class _ActiveToolCallSentinel:
    """Internal marker for a started call whose cancel callback is not ready yet."""


_ACTIVE_TOOL_CALL = _ActiveToolCallSentinel()


class CancelCleanup:
    def __init__(self, run_id: str, timeout: float) -> None:
        self._run_id = run_id
        self._timeout = timeout
        self.callbacks: list[CancelCallback] = []
        self.tools: dict[
            str,
            CancelCallback | _ActiveToolCallSentinel | _CancelledToolCallSentinel,
        ] = {}
        self.pending: set[asyncio.Future[Any]] = set()
        self._deadline: float | None = None
        self._expired = False

    def schedule(self, callback: CancelCallback) -> None:
        future = _schedule_callback(callback)
        if future is None:
            return
        if self._expired:
            future.cancel()
            return
        self.pending.add(future)
        future.add_done_callback(self.pending.discard)

    async def drain(self) -> None:
        """Drain async cancellation callbacks within one shared time budget.

        Callbacks may register further cancellation work while an earlier
        callback is completing, so drain snapshots until the owned set is
        empty. Callback failures are logged by their completion callback and do
        not prevent the Run from reaching its terminal cancelled state. At the
        deadline, cancel remaining work without waiting for cancellation-resistant
        callbacks; cleanup remains best effort and the Session can advance.
        """
        loop = asyncio.get_running_loop()
        if self._deadline is None:
            self._deadline = loop.time() + self._timeout
        deadline = self._deadline
        while self.pending:
            cleanup_futures = tuple(self.pending)
            done, pending = await asyncio.wait(
                cleanup_futures,
                timeout=max(0.0, deadline - loop.time()),
            )
            # Retire settled Futures directly while preserving cleanup work
            # registered by a callback in this snapshot.
            self.pending.difference_update(done)
            if pending or (self.pending and loop.time() >= deadline):
                self._expired = True
                _LOGGER.warning(
                    "Run cancel cleanup timed out (run=%s pending=%d)",
                    self._run_id,
                    len(self.pending),
                )
                for future in self.pending:
                    future.cancel()
                self.pending.clear()
                return

    def release(self) -> None:
        self.callbacks.clear()
        self.tools = {
            tool_call_id: entry
            for tool_call_id, entry in self.tools.items()
            if entry is _CANCELLED_TOOL_CALL
        }


def _schedule_callback(callback: CancelCallback) -> asyncio.Future[Any] | None:
    try:
        result = callback()
    except Exception, asyncio.CancelledError:
        _LOGGER.warning("Run cancel callback failed", exc_info=True)
        return None
    if inspect.isawaitable(result):
        future = asyncio.ensure_future(cast(Coroutine[Any, Any, Any], result))
        future.add_done_callback(_on_cancel_callback_done)
        return future
    return None


def _on_cancel_callback_done(future: asyncio.Future[Any]) -> None:
    if future.cancelled():
        return
    try:
        future.result()
    except Exception:
        _LOGGER.warning("Run async cancel callback failed", exc_info=True)
