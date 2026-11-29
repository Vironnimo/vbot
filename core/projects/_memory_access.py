"""Coordinate reads of a Project Anchor and its Memory with changes to that Project."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from threading import Condition, RLock


class ProjectMemoryAccess:
    def __init__(self) -> None:
        self._condition = Condition()
        self._anchor_lock = RLock()
        self._anchor_revision = 0
        self._active = False
        self._changes = 0
        self._waiters: set[asyncio.Future[None]] = set()

    def anchor_revision(self) -> int:
        """Wait out a publication, including rollback, before observing its revision."""
        with self._anchor_lock:
            return self._anchor_revision

    @contextmanager
    def publish_anchor(self) -> Iterator[None]:
        with self._anchor_lock:
            try:
                yield
            finally:
                self._anchor_revision += 1

    @contextmanager
    def memory(self) -> Iterator[None]:
        with self._condition:
            self._condition.wait_for(lambda: not self._changes and not self._active)
            self._active = True
        try:
            yield
        finally:
            with self._condition:
                self._active = False
                self._condition.notify_all()
                for waiter in self._waiters:
                    with suppress(RuntimeError):  # A waiter may belong to a closed loop.
                        waiter.get_loop().call_soon_threadsafe(_wake, waiter)

    @contextmanager
    def _reserve(self) -> Iterator[None]:
        # Reservations may nest across the RPC and its Store worker. The Store
        # lock serializes their actual publications, and Memory waits for all.
        with self._condition:
            self._changes += 1
        try:
            yield
        finally:
            with self._condition:
                self._changes -= 1
                self._condition.notify_all()

    @contextmanager
    def change(self) -> Iterator[None]:
        with self._reserve():
            with self._condition:
                self._condition.wait_for(lambda: not self._active)
            yield

    @asynccontextmanager
    async def change_async(self) -> AsyncIterator[None]:
        with self._reserve():
            with self._condition:
                waiter = asyncio.get_running_loop().create_future() if self._active else None
                if waiter is not None:
                    self._waiters.add(waiter)
            try:
                if waiter is not None:
                    await waiter
                yield
            finally:
                if waiter is not None:
                    with self._condition:
                        self._waiters.discard(waiter)


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)
