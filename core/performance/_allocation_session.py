"""One bounded allocation capture per service. All lifecycle changes run on its loop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import perf_counter
from typing import TYPE_CHECKING, Any

import psutil  # type: ignore[import-untyped]

from core.performance._errors import (
    AllocationsActiveError,
    AllocationsInactiveError,
    AllocationsUnavailableError,
)
from core.performance._limits import DEFAULT_HEAP_TOP, MAX_ALLOCATION_SECONDS
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.performance._allocations import AllocationCapture
    from core.utils.workers import BoundedWorkerPool

_LOGGER = get_logger("performance")


class AllocationSession:
    """Serialize the two censuses with ordinary Heap Censuses, never the work between."""

    def __init__(
        self,
        workers: BoundedWorkerPool,
        census_lock: asyncio.Lock,
        memory: Callable[[], Awaitable[dict[str, Any]]],
    ) -> None:
        self._workers = workers
        self._lock = census_lock
        self._memory = memory
        self._capture: AllocationCapture | None = None
        self._started: float = 0
        self._status: dict[str, Any] | None = None
        self._before: dict[str, Any] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._finishing: asyncio.Task[None] | None = None
        self._ready: dict[str, Any] | None = None
        self._failed = False
        self._closed = False

    def status(self) -> dict[str, Any] | None:
        if self._status is None:
            return None
        if self._ready is not None:
            return {
                **self._status,
                "state": "ready",
                "elapsed_seconds": self._ready["elapsed_seconds"],
            }
        return {**self._status, "elapsed_seconds": round(perf_counter() - self._started, 3)}

    async def start(self, max_seconds: int) -> dict[str, Any]:
        from core.utils.workers import settle_before_cancelling

        if type(max_seconds) is not int or not 1 <= max_seconds <= MAX_ALLOCATION_SECONDS:
            raise ValueError(f"max_seconds must be an integer from 1 to {MAX_ALLOCATION_SECONDS}")
        async with self._lock:
            if self._closed:
                raise AllocationsUnavailableError("The server is shutting down")
            if self._capture is not None:
                raise AllocationsActiveError("Allocation sampling is already active")
            if self._ready is not None:
                raise AllocationsActiveError(
                    "Retrieve the previous report with allocations stop first"
                )
            return await settle_before_cancelling(self._start(max_seconds))

    async def _start(self, max_seconds: int) -> dict[str, Any]:
        before = await self._memory()
        try:
            capture = await self._workers.run(_new_capture)
            if self._closed:
                raise RuntimeError("Service closed during startup")
            self._capture = capture
            await self._workers.run(capture.start, max_seconds=max_seconds)
            if self._closed:
                raise RuntimeError("Service closed during startup")
        except BaseException as exc:
            owned, self._capture = self._capture, None
            if owned is not None:
                owned.discard()
            if isinstance(exc, (RuntimeError, OSError, psutil.Error)):
                raise AllocationsUnavailableError("Could not start allocation sampling") from exc
            raise
        self._ready = None
        self._failed = False
        self._before = before
        self._started = perf_counter()
        self._status = {
            "state": "active",
            "started_at": datetime.now(UTC).isoformat(),
            "max_seconds": max_seconds,
        }
        self._timer = asyncio.get_running_loop().call_later(max_seconds, self._expire, capture)
        _LOGGER.info("Allocation sampling started (max_seconds=%d)", max_seconds)
        return {**self._status, "elapsed_seconds": 0.0}

    def _expire(self, capture: AllocationCapture) -> None:
        if self._capture is capture and not self._closed:
            self._timer = None
            self._finishing = asyncio.create_task(
                self._publish(capture), name="vbot-performance-allocations"
            )

    async def _publish(self, capture: AllocationCapture) -> None:
        async with self._lock:
            if self._capture is not capture or self._closed:
                return
            try:
                self._ready = await self._finish("max_seconds")
            except AllocationsUnavailableError:
                self._failed = True
                _LOGGER.warning("Allocation report unavailable at automatic stop")
            except Exception:
                self._failed = True
                _LOGGER.error("Finishing allocation sampling failed", exc_info=True)

    async def stop(self) -> dict[str, Any]:
        from core.utils.workers import settle_before_cancelling

        async with self._lock:
            if self._failed:
                self._failed = False
                raise AllocationsUnavailableError("The automatic allocation report failed")
            if self._ready is not None:
                ready, self._ready = self._ready, None
                self._status = None
                return ready
            if self._capture is None:
                raise AllocationsInactiveError("No allocation sample is available")
            return await settle_before_cancelling(self._finish("requested"))

    async def _finish(self, reason: str) -> dict[str, Any]:
        capture = self._capture
        assert capture is not None and self._status is not None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._status["state"] = "finishing"
        elapsed = round(perf_counter() - self._started, 3)
        try:
            data = await self._workers.run(capture.stop, top=DEFAULT_HEAP_TOP)
            after = await self._memory()
            result = {
                "started_at": self._status["started_at"],
                "max_seconds": self._status["max_seconds"],
                "elapsed_seconds": elapsed,
                "stopped_reason": reason,
                "before": self._before,
                "after": after,
                **data,
            }
        except BaseException as exc:
            self._status = None
            if isinstance(exc, (OSError, psutil.Error)):
                raise AllocationsUnavailableError("Could not read server memory") from exc
            raise
        finally:
            self._capture = self._before = None
            capture.discard()
        if reason == "requested":
            self._status = None
        _LOGGER.info(
            "Allocation sampling stopped (reason=%s duration_seconds=%.1f)", reason, elapsed
        )
        return result

    def close(self) -> None:
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._capture is not None:
            self._capture.discard()
            self._capture = None
        self._ready = self._status = self._before = None

    async def aclose(self) -> None:
        async with self._lock:
            if self._capture is not None:
                try:
                    await self._workers.run(self._capture.discard)
                    self._capture = None
                except RuntimeError:
                    # Thread admission can fail during shutdown. Still signal and
                    # join the sampler before the performance workers go away.
                    _LOGGER.warning("Allocation cleanup fell back to the shutdown thread")
            self.close()
        if self._finishing is not None:
            await self._finishing


def _new_capture() -> AllocationCapture:
    from core.performance._allocations import AllocationCapture

    return AllocationCapture()
