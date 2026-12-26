"""Keep transport and Model-progress windows separate from the recovery deadline."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

from core.chat._stream_deltas import _stream_delta
from core.chat._stream_recovery import StreamingChunkTimeoutError, StreamingProgressTimeoutError
from core.utils.logging import get_logger

JsonObject = dict[str, Any]

_LOGGER = get_logger("chat")


class _StreamReadTimer:
    """One timer for a stream; only the task currently inside anext can time out."""

    def __init__(
        self,
        timeout_seconds: float | None,
        progress_timeout_seconds: float | None,
        deadline: float | None,
        clock: Callable[[], float],
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.progress_timeout_seconds = progress_timeout_seconds
        self.deadline = deadline
        self.clock = clock
        self.progress_remaining = progress_timeout_seconds
        self.provider_backoff_until = 0.0
        self.loop = asyncio.get_running_loop()
        self.handle: asyncio.TimerHandle | None = None
        self.scope: asyncio.Timeout | None = None
        self.when = 0.0

    async def next_chunk(self, iterator: AsyncIterator[JsonObject]) -> JsonObject:
        """Bound one read and charge elapsed time only while waiting for the Provider."""
        started = self.clock()
        deadline_remaining = None if self.deadline is None else max(0.0, self.deadline - started)
        backoff = max(0.0, self.provider_backoff_until - started)
        transport_wait = None if self.timeout_seconds is None else self.timeout_seconds + backoff
        progress_wait = (
            None if self.progress_remaining is None else self.progress_remaining + backoff
        )
        wait_timeout = _minimum_timeout(transport_wait, progress_wait, deadline_remaining)
        try:
            assert wait_timeout is not None
            chunk = await self.read(iterator, wait_timeout)
        except TimeoutError as exc:
            try:
                await _close_model_stream(iterator)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
            # Attribute the failure to the bound that sized this read.
            if deadline_remaining is not None and wait_timeout == deadline_remaining:
                raise StreamingProgressTimeoutError("Model recovery time budget exhausted") from exc
            if progress_wait is not None and wait_timeout == progress_wait:
                raise StreamingProgressTimeoutError(
                    "provider connection stayed alive but produced no Model delta for "
                    f"{self.progress_timeout_seconds:g} seconds"
                ) from exc
            active_stall_seconds = (
                self.timeout_seconds if self.timeout_seconds is not None else wait_timeout
            )
            raise StreamingChunkTimeoutError(
                f"provider stream stalled for {active_stall_seconds or 0.0:g} seconds"
            ) from exc
        chunk = _stream_delta(chunk)
        if chunk["type"] == "provider_retry":
            self.provider_backoff_until = self.clock() + chunk.get("delay_seconds", 0)
            self.progress_remaining = self.progress_timeout_seconds
        elif chunk["type"] in ("heartbeat", "usage_limit_warning"):
            if self.progress_remaining is not None:
                active_wait = self.clock() - max(started, self.provider_backoff_until)
                self.progress_remaining = max(0.0, self.progress_remaining - max(0.0, active_wait))
        else:
            self.provider_backoff_until = 0.0
            self.progress_remaining = self.progress_timeout_seconds
        return chunk

    async def read(self, iterator: AsyncIterator[JsonObject], delay: float) -> JsonObject:
        if delay <= 0:
            raise TimeoutError
        self.when = self.loop.time() + delay
        if self.handle is None or self.when < self.handle.when():
            if self.handle is not None:
                self.handle.cancel()
            self.handle = self.loop.call_at(self.when, self._check)
        self.scope = asyncio.Timeout(None)
        try:
            async with self.scope:
                return await anext(iterator)
        finally:
            self.scope = None

    def _check(self) -> None:
        self.handle = None
        if self.scope is None:
            return
        if self.when > self.loop.time():
            self.handle = self.loop.call_at(self.when, self._check)
        else:
            self.scope.reschedule(self.loop.time())

    def close(self) -> None:
        if self.handle is not None:
            self.handle.cancel()
        self.scope = None


def _minimum_timeout(*timeouts: float | None) -> float | None:
    values = [value for value in timeouts if value is not None]
    return min(values) if values else None


async def _close_async_iterator(iterator: AsyncIterator[JsonObject]) -> None:
    close = getattr(iterator, "aclose", None)
    if close is None:
        return
    result = close()
    if result is not None:
        await result


async def _close_model_stream(iterator: AsyncIterator[JsonObject]) -> None:
    """Close an abandoned stream without replacing its output or primary failure."""
    try:
        await _close_async_iterator(iterator)
    except Exception as exc:
        # The caller reports the primary failure. Cleanup must not discard
        # already visible output or started Tool Calls.
        _LOGGER.debug("Failed to close Model stream (error_type=%s)", type(exc).__name__)
