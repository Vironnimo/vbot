"""Shared readiness observations for registered Tools and their live dispatch guards."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from concurrent.futures import CancelledError, Future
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


class _Measurement(NamedTuple):
    ready: bool
    completed_at: float

    def ready_by(self, deadline: float) -> bool:
        return self.ready and self.completed_at <= deadline


class _Observation:
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.lock = threading.RLock()
        self.pending: Future[_Measurement] | None = None
        self.deadline = 0.0
        self.last_ready = False
        self.timed_out = False
        self.retired = False

    def retire(self) -> None:
        with self.lock:
            self.retired = True
            self.last_ready = False
            if self.pending is not None:
                self.pending.cancel()

    def measure(self, tool: Tool, deadline: float) -> _Measurement:
        with self.lock:
            started = monotonic()
            if self.retired or started > deadline:
                return _Measurement(False, started)
        # The callback, Future notification and Event Loop delivery have different timings.
        ready = evaluate_readiness(tool)
        return _Measurement(ready, monotonic())

    def start(self, tool: Tool, deadline: float) -> tuple[Future[_Measurement], float, bool] | None:
        from core.extensions._callbacks import submit_extension_observation

        with self.lock:
            if self.retired:
                return None
            if self.pending is not None:
                if not self.pending.done():
                    return self.pending, min(self.deadline, deadline), True
                self._finished(self.pending)
            check = partial(self.measure, tool, deadline)
            owner = getattr(tool, "extension", None)
            self.deadline = deadline
            future = (
                submit_extension_observation(owner, check)
                if owner
                else _BUILTIN_READINESS_WORKERS.submit_observation(check)
            )
            self.pending = future
            self.timed_out = False
            future.add_done_callback(self._finished)
            return future, self.deadline, False

    def unavailable(self, future: Future[_Measurement]) -> bool:
        with self.lock:
            if self.pending is future and not self.timed_out:
                self.timed_out = True
                _LOGGER.warning(
                    "Tool %s readiness timed out after %gs", self.tool_name, _READINESS_TIMEOUT
                )
        return False

    def _finished(self, future: Future[_Measurement]) -> None:
        with self.lock:
            if future is self.pending:
                self.pending = None
                self.last_ready = (
                    not self.retired
                    and not future.cancelled()
                    and future.exception() is None
                    and future.result().ready_by(self.deadline)
                )


def _observation(tool: Tool) -> _Observation:
    state = vars(tool).get("_readiness_observation")
    if state is None:
        state = vars(tool).setdefault("_readiness_observation", _Observation(tool.name))
    return cast(_Observation, state)


def retire_tool_readiness(tool: Tool, replacement: Tool | None = None) -> None:
    if tool.ready is None or tool is replacement:
        return
    state = _observation(tool)
    if replacement is not None and tool._dispatch_identity is replacement._dispatch_identity:
        # Presentation refreshes retain the same live predicate and its pending work.
        vars(replacement)["_readiness_observation"] = state
    else:
        state.retire()


class _Read(NamedTuple):
    state: _Observation
    future: Future[_Measurement]
    deadline: float
    joined: bool

    def accepts(self, result: _Measurement) -> bool:
        return not self.state.retired and result.ready_by(self.deadline)


def _start(tool: Tool, deadline: float) -> bool | _Read:
    if tool.ready is None:
        return True
    from core.extensions._callbacks import ExtensionCallbackBusyError

    state = _observation(tool)
    try:
        started = state.start(tool, deadline)
    except ExtensionCallbackBusyError:
        return False
    except (OSError, RuntimeError) as error:
        _LOGGER.warning("Tool %s readiness worker unavailable: %s", tool.name, error)
        return False
    return _Read(state, *started) if started is not None else False


def _sync_start(tool: Tool) -> bool | _Read:
    if tool.ready is None:
        return True
    from core.extensions._callbacks import on_extension_worker

    owner = getattr(tool, "extension", None)
    deadline = monotonic() + _READINESS_TIMEOUT
    if owner and on_extension_worker(owner):
        state = _observation(tool)
        result = state.measure(tool, deadline)
        return not state.retired and result.ready_by(deadline)
    return _start(tool, deadline)


def _sync_result(read: bool | _Read, *, allow_previous: bool = True) -> bool:
    if isinstance(read, bool):
        return read
    state, future, deadline, _ = read
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            return read.accepts(future.result(max(0, deadline - monotonic())))
        except CancelledError:
            return False
        except TimeoutError:
            return state.unavailable(future)
    if future.done():
        return not future.cancelled() and read.accepts(future.result())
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
    if not future.done():
        timeout = deadline - monotonic()
        if timeout > 0:
            await asyncio.wait((asyncio.wrap_future(future),), timeout=timeout)
    if future.done():
        return not future.cancelled() and read.accepts(future.result())
    return state.unavailable(future)


async def tool_is_ready_async(
    tool: Tool, *, fresh: bool = False, deadline: float | None = None
) -> bool:
    """Read readiness without blocking the loop or cancelling another observer."""
    if tool.ready is None:
        return True
    if deadline is None:
        deadline = monotonic() + _READINESS_TIMEOUT
    read = _start(tool, deadline)
    ready = await _async_result(read)
    if fresh and isinstance(read, _Read) and read.joined and read.future.done():
        # A shared check may have observed the previous configuration. Measure again
        # once it settles. A timed-out check still running keeps this Tool unavailable.
        if monotonic() >= deadline:
            return False
        return await _async_result(_start(tool, deadline))
    return ready


async def current_tool_readiness(tools: Sequence[Tool]) -> dict[str, bool]:
    """Measure one catalog snapshot by Tool name under a single deadline."""
    deadline = monotonic() + _READINESS_TIMEOUT
    skipped = 0

    async def check(tool: Tool) -> bool:
        nonlocal skipped
        # A pause while submitting earlier checks can exhaust the catalog budget.
        # Do not fill the owner's workers with checks that can no longer succeed.
        if tool.ready is not None and monotonic() > deadline:
            skipped += 1
            return False
        return await tool_is_ready_async(tool, fresh=True, deadline=deadline)

    readiness = await asyncio.gather(*(check(tool) for tool in tools))
    if skipped:
        _LOGGER.warning("Tool catalog readiness deadline expired (skipped=%d)", skipped)
    return {tool.name: ready for tool, ready in zip(tools, readiness, strict=True)}


async def current_ready_tools(tools: Sequence[Tool]) -> list[Tool]:
    """Keep the currently ready registrations in catalog order."""
    readiness = await current_tool_readiness(tools)
    return [tool for tool in tools if readiness[tool.name]]
