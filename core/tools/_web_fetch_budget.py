"""One interactive deadline per fresh web_fetch URL, shared by every route."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Coroutine, Mapping
from typing import Any
from urllib.parse import urlsplit

from core.tools.tools import JsonObject, tool_failure
from core.utils.http_status import parse_retry_after
from core.utils.logging import get_logger
from core.utils.workers import cancel_and_wait

_LOGGER = get_logger("tools.web_fetch")
_IDLE_SECONDS = 15
_TOTAL_SECONDS = 45
MAX_INLINE_WAIT = 3


class _ExpiredError(Exception):
    """A new attempt would start after expiry, before the timeout task woke."""


def long_retry(status: int, headers: Mapping[str, str]) -> float | None:
    if status >= 400 or status in {301, 302, 303, 307, 308}:
        delay = parse_retry_after(headers)
        if delay is not None and delay > MAX_INLINE_WAIT:
            return delay
    return None


def retry_message(host: str, status: int, delay: float) -> str:
    return (
        f"HTTP {status} from {host}. Try another source or wait at least "
        f"{math.ceil(delay)} seconds before retrying."
    )


class FetchBudget:
    """Keep waiting only while the requested content is arriving."""

    def __init__(self) -> None:
        self._clock = asyncio.get_running_loop().time
        started = self._clock()
        self._limit = started + _TOTAL_SECONDS
        self._deadline = started + _IDLE_SECONDS
        self._attempts = 0
        self._service_requested = False

    def begin_attempt(self, *, billable: bool = False) -> None:
        if self._clock() >= self._deadline:
            raise _ExpiredError
        self._attempts += 1
        self._service_requested |= billable

    def progress(self) -> None:
        now = self._clock()
        if now < self._deadline:
            self._deadline = min(now + _IDLE_SECONDS, self._limit)

    async def run(
        self,
        url: str,
        work: Coroutine[Any, Any, JsonObject],
        cleanup: set[asyncio.Task[JsonObject]],
    ) -> JsonObject:
        task = asyncio.create_task(work, name="web-fetch")
        try:
            # Recheck the latest deadline on wakeup instead of scheduling a
            # timer per chunk. Neither retries nor a change of route reset it.
            while (remaining := self._deadline - self._clock()) > 0:
                if task.done():
                    return task.result()
                await asyncio.wait((task,), timeout=remaining)
        except asyncio.CancelledError:
            await cancel_and_wait(task)
            raise

        # A browser context can take time to close. An admitted Tool worker
        # keeps its slot until it settles. Neither can publish a late result.
        def settled(done: asyncio.Task[JsonObject]) -> None:
            cleanup.discard(done)
            error = None if done.cancelled() else done.exception()
            if error is not None and not isinstance(error, _ExpiredError):
                _LOGGER.error("Web fetch cleanup failed", exc_info=error)

        task.cancel()
        cleanup.add(task)
        task.add_done_callback(settled)
        reason = (
            f"reached the {_TOTAL_SECONDS}-second limit"
            if self._deadline == self._limit
            else f"made no progress for {_IDLE_SECONDS} seconds"
        )
        message = f"Fetching from {urlsplit(url).hostname} {reason}. Try another source."
        if self._service_requested:
            message += " The extraction service may charge for another request."
        return tool_failure(
            "timeout", message, retryable=not self._service_requested, attempts_made=self._attempts
        )
