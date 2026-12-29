"""Native work owned by a single PTY and the renderer that serves it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from core.tools.terminal_backend import TerminalWriteClosedError
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools

# Starting a PTY is admitted by its manager. Neither a blocked input nor a
# slow native launch can take another terminal's only worker.
launch_workers = OwnerWorkerPools[object](name="terminal_launch", max_workers=1)
lifecycle_workers = OwnerWorkerPools[object](name="terminal_lifecycle", max_workers=1)
renderer_workers = OwnerWorkerPools[object](name="terminal_renderer_setup", max_workers=1)

# Scan terminal text for Secrets outside the event loop.
terminal_mask_workers = BoundedWorkerPool(name="terminal_mask", max_workers=2)


class TerminalWorkers:
    """A single physical writer, independent native queries, and interruptible waiters.

    A caller may leave while native input is still in progress. Admission belongs
    to the physical operation, so a later write cannot pass it. Once the adapter
    has been stopped, close wakes every waiter, including callers waiting for
    admission behind a device that may never return from write.
    """

    def __init__(self) -> None:
        self._reader = BoundedWorkerPool(name="terminal_read", max_workers=1, daemon=True)
        self._input = BoundedWorkerPool(name="terminal_write", max_workers=1, daemon=True)
        self._queries = BoundedWorkerPool(name="terminal_control", max_workers=1, daemon=True)
        self._waiting: dict[asyncio.Task[Any], BoundedWorkerPool] = {}
        self._input_closed = False
        self._closed = False

    async def read[T](self, function: Callable[..., T], *args: Any) -> T:
        return await self._call(self._reader, function, args)

    async def write[T](self, function: Callable[..., T], *args: Any) -> T:
        # The reader can close the terminal after the adapter returns but
        # before asyncio delivers its result. Record it on the writer thread.
        outcome = Future[T]()

        def write_and_record() -> T:
            try:
                result = function(*args)
            except BaseException as error:
                outcome.set_exception(error)
                raise
            outcome.set_result(result)
            return result

        try:
            return await self._call(self._input, write_and_record, ())
        except EOFError:
            if outcome.done():
                return outcome.result()
            # Never wait for an unconfirmed native write during shutdown.
            raise

    async def query[T](self, function: Callable[..., T], *args: Any) -> T:
        return await self._call(self._queries, function, args)

    async def _call[T](
        self, lane: BoundedWorkerPool, function: Callable[..., T], args: tuple[Any, ...]
    ) -> T:
        if self._closed or (lane is self._input and self._input_closed):
            if lane is self._input:
                raise TerminalWriteClosedError("Terminal is closed")
            raise EOFError("Terminal is closed")

        async def execute() -> T:
            future = await lane.submit_guarded(None, function, *args)
            # The native call may finish after its observer is disconnected or
            # the terminal is closed. Observe its exception in that case too.
            future.add_done_callback(_observe)
            await asyncio.wait({future})
            return future.result()

        task = asyncio.create_task(execute())
        self._waiting[task] = lane
        try:
            return await task
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if (
                (self._closed or (lane is self._input and self._input_closed))
                and caller is not None
                and not caller.cancelling()
            ):
                raise EOFError("Terminal is closed") from None
            raise
        finally:
            del self._waiting[task]

    def stop_input(self) -> None:
        self._input_closed = True
        for task, lane in self._waiting.items():
            if lane is self._input:
                task.cancel()
        self._input.shutdown(wait=False)

    def close(self) -> None:
        self._closed = True
        self.stop_input()
        for task in self._waiting:
            task.cancel()
        self._reader.shutdown(wait=False)
        self._queries.shutdown(wait=False)


def _observe(future: asyncio.Future[Any]) -> None:
    if not future.cancelled():
        future.exception()
