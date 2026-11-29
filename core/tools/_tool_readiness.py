"""Shared readiness observations for registered Tools and their live dispatch guards."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from concurrent.futures import Future
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple, cast

from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.tools._tool_definitions import Tool

_LOGGER = get_logger("tools")
# An Extension readiness predicate is required to be cheap and I/O-free.
_READINESS_TIMEOUT = 1.0
_BUILTIN_READINESS_WORKERS = BoundedWorkerPool(
    name="builtin-catalog-readiness", max_workers=4, daemon=True
)


def evaluate_readiness(tool: Tool) -> bool:
    if tool.ready is None:
        return True
    try:
        return bool(tool.ready())
    except (Exception, SystemExit, asyncio.CancelledError) as error:
        _LOGGER.warning("Tool %s readiness predicate raised: %s", tool.name, error)
        return False


class _Observation:
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.lock = threading.RLock()
        self.pending: Future[bool] | None = None
        self.deadline = 0.0
        self.last_ready = False
        self.timed_out = False

    def start(self, tool: Tool) -> tuple[Future[bool], float, bool]:
        from core.extensions._callbacks import submit_extension_observation

        with self.lock:
            if self.pending is not None and not self.pending.done():
                return self.pending, self.deadline, True
            check = partial(evaluate_readiness, tool)
            owner = getattr(tool, "extension", None)
            self.deadline = monotonic() + _READINESS_TIMEOUT
            future = (
                submit_extension_observation(owner, check)
                if owner
                else _BUILTIN_READINESS_WORKERS.submit_observation(check)
            )
            self.pending = future
            self.timed_out = False
            future.add_done_callback(self._finished)
            return future, self.deadline, False

    def unavailable(self, future: Future[bool]) -> bool:
        with self.lock:
            if self.pending is future and not self.timed_out:
                self.timed_out = True
                _LOGGER.warning(
                    "Tool %s readiness timed out after %gs", self.tool_name, _READINESS_TIMEOUT
                )
        return False

    def _finished(self, future: Future[bool]) -> None:
        with self.lock:
            if future is self.pending:
                self.pending = None
                self.last_ready = (
                    monotonic() <= self.deadline
                    and not future.cancelled()
                    and future.exception() is None
                    and future.result()
                )


def _observation(tool: Tool) -> _Observation:
    # Registrations are immutable. A replacement gets its own probe and cannot
    # inherit a late result from the old registration.
    state = vars(tool).get("_readiness_observation")
    if state is None:
        state = vars(tool).setdefault("_readiness_observation", _Observation(tool.name))
    return cast(_Observation, state)


class _Read(NamedTuple):
    state: _Observation
    future: Future[bool]
    deadline: float
    joined: bool


def _start(tool: Tool) -> bool | _Read:
    if tool.ready is None:
        return True
    from core.extensions._callbacks import ExtensionCallbackBusyError

    state = _observation(tool)
    try:
        future, deadline, joined = state.start(tool)
    except ExtensionCallbackBusyError:
        return False
    except (OSError, RuntimeError) as error:
        _LOGGER.warning("Tool %s readiness worker unavailable: %s", tool.name, error)
        return False
    return _Read(state, future, deadline, joined)


def _sync_start(tool: Tool) -> bool | _Read:
    if tool.ready is None:
        return True
    from core.extensions._callbacks import on_extension_worker

    owner = getattr(tool, "extension", None)
    if owner and on_extension_worker(owner):
        return evaluate_readiness(tool)
    return _start(tool)


def _sync_result(read: bool | _Read, *, allow_previous: bool = True) -> bool:
    if isinstance(read, bool):
        return read
    state, future, deadline, _ = read
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            return future.result(max(0, deadline - monotonic()))
        except TimeoutError:
            return state.unavailable(future)
    if future.done():
        return not future.cancelled() and future.result()
    return allow_previous and state.last_ready and monotonic() < deadline


def tool_is_ready(tool: Tool) -> bool:
    """Read current readiness. Synchronous loop callers get the last timely observation."""
    return _sync_result(_sync_start(tool))


def current_sync_readiness(tool: Tool) -> bool:
    """A synchronous authority check may only accept a current result."""
    return _sync_result(_sync_start(tool), allow_previous=False)


def ready_tools(tools: Sequence[Tool]) -> list[Tool]:
    """Start all catalog reads together so their deadlines overlap."""
    reads = [_sync_start(tool) for tool in tools]
    return [tool for tool, read in zip(tools, reads, strict=True) if _sync_result(read)]


async def _async_result(read: bool | _Read) -> bool:
    if isinstance(read, bool):
        return read
    state, future, deadline, _ = read
    if future.done():
        return not future.cancelled() and future.result()
    timeout = deadline - monotonic()
    if timeout <= 0:
        return state.unavailable(future)
    completed, _ = await asyncio.wait((asyncio.wrap_future(future),), timeout=timeout)
    if not completed:
        return state.unavailable(future)
    return not future.cancelled() and future.result()


async def tool_is_ready_async(tool: Tool, *, fresh: bool = False) -> bool:
    """Read readiness without blocking the loop or cancelling another observer."""
    read = _start(tool)
    ready = await _async_result(read)
    if fresh and isinstance(read, _Read) and read.joined and read.future.done():
        # A shared check may have observed the previous configuration. Measure again
        # once it settles. A timed-out check still running keeps this Tool unavailable.
        return await _async_result(_start(tool))
    return ready


async def current_ready_tools(tools: Sequence[Tool]) -> list[Tool]:
    """Wait concurrently for an up-to-date view of the selected registrations."""
    readiness = await asyncio.gather(*(tool_is_ready_async(tool, fresh=True) for tool in tools))
    return [tool for tool, ready in zip(tools, readiness, strict=True) if ready]
