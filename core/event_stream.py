"""Replay, fan-out, and lag eviction for in-process ordered event streams."""

from __future__ import annotations

import asyncio
import sys
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import overload


def retained_event_size(value: object) -> int:
    """Conservative retained Python payload size, including Unicode storage."""
    size = sys.getsizeof(value)
    if type(value) is str:
        return size
    if isinstance(value, dict):
        for key, item in value.items():
            size += sys.getsizeof(key) if type(key) is str else retained_event_size(key)
            size += retained_event_size(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            size += retained_event_size(item)
    return size


@dataclass
class _Subscriber[EventT]:
    queue: asyncio.Queue[tuple[EventT, int]]
    include: Callable[[EventT], bool] | None = None
    closed: bool = False
    queued_bytes: int = 0
    # While True, publish drops on a full queue instead of evicting. Catch-up
    # re-reads the retention buffer, so live traffic during a slow historical
    # replay must not silently kill the subscriber mid-stream.
    catching_up: bool = True


class ReplayEventStream[EventT]:
    """Own retained replay, live fan-out, and bounded subscriber queues.

    The event's shape and terminal semantics stay with the consuming domain.
    This owner only requires a contiguous sequence extractor (each publish is
    exactly one greater than the previous) and, optionally, a terminal-event
    predicate. A lagging subscriber is removed and its queue shut down, which
    discards what it still held and wakes its async iterator to close without
    leaking.

    The first event a subscription yields may start beyond the requested cursor
    when older events already left retention; accessors treat it as the replay
    head. After that head, a subscription never skips a sequence: if the next
    event it could deliver is no longer contiguous because the missing events
    fell out of retention while the subscriber lagged, it is evicted exactly
    like a subscriber whose live queue overflowed, so the accessor reconnects.
    """

    def __init__(
        self,
        *,
        event_retention_limit: int,
        subscriber_queue_limit: int,
        sequence_of: Callable[[EventT], int],
        terminal_when: Callable[[EventT], bool] | None = None,
        on_lagged: Callable[[], None] | None = None,
        byte_limit: int | None = None,
        size_of: Callable[[EventT], int] | None = None,
    ) -> None:
        if event_retention_limit < 1:
            raise ValueError("event_retention_limit must be positive")
        if subscriber_queue_limit < 1:
            raise ValueError("subscriber_queue_limit must be positive")
        if byte_limit is not None and (byte_limit < 1 or size_of is None):
            raise ValueError("byte_limit requires a positive limit and size_of")
        self._events: deque[tuple[EventT, int]] = deque()
        self._event_retention_limit = event_retention_limit
        self._retained_bytes = 0
        self._byte_limit = byte_limit
        self._size_of = size_of or (lambda event: 0)
        self._subscribers: list[_Subscriber[EventT]] = []
        self._subscriber_queue_limit = subscriber_queue_limit
        self._sequence_of = sequence_of
        self._terminal_when = terminal_when
        self._on_lagged = on_lagged

    @property
    def events(self) -> list[EventT]:
        """Return a new list holding the currently retained replay window."""

        return [event for event, _size in self._events]

    @property
    def oldest_sequence(self) -> int | None:
        return self._sequence_of(self._events[0][0]) if self._events else None

    @property
    def subscriber_count(self) -> int:
        """Return the number of active live subscribers."""

        return len(self._subscribers)

    def publish(self, event: EventT) -> None:
        """Retain one event and fan it out to every live subscriber."""

        size = self._size_of(event)
        self._events.append((event, size))
        self._retained_bytes += size
        while len(self._events) > self._event_retention_limit or (
            self._byte_limit is not None and self._retained_bytes > self._byte_limit
        ):
            _old, old_size = self._events.popleft()
            self._retained_bytes -= old_size
        for subscriber in list(self._subscribers):
            self._publish_to_subscriber(subscriber, event, size)

    def compact(self, *, limit: int, keep: Callable[[EventT], bool]) -> None:
        """Shrink retention to the newest events a settled stream still replays.

        The newest event always stays retained, followed backwards by the
        longest unbroken run of events that satisfy ``keep``, at most ``limit``
        events in total. Everything older leaves retention. The window stays a
        contiguous sequence suffix, so a later subscription receives it as an
        ordinary replay head, while a subscriber that still needs a dropped
        event is evicted as lagging exactly as after a normal retention trim.
        """

        if limit < 1:
            raise ValueError("limit must be positive")
        # Keep the short ending in a fresh deque. Popping the entire prefix in
        # Python would leave the old deque's spare blocks on every settled Run.
        retained: deque[tuple[EventT, int]] = deque()
        retained_bytes = 0
        for entry in reversed(self._events):
            event, size = entry
            if len(retained) >= limit or (retained and not keep(event)):
                break
            retained.appendleft(entry)
            retained_bytes += size
        self._retained_bytes = retained_bytes
        self._events = retained

    @overload
    def subscribe(
        self,
        *,
        after_sequence: int = 0,
        live: bool = True,
        include: Callable[[EventT], bool] | None = None,
    ) -> AsyncGenerator[EventT]: ...

    @overload
    def subscribe(
        self,
        *,
        after_sequence: int = 0,
        live: bool = True,
        include: Callable[[EventT], bool] | None = None,
        idle_interval_seconds: float,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncGenerator[EventT | None]: ...

    async def subscribe(
        self,
        *,
        after_sequence: int = 0,
        live: bool = True,
        include: Callable[[EventT], bool] | None = None,
        idle_interval_seconds: float | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncGenerator[EventT | None]:
        """Replay then follow live events, yielding None during configured idle periods."""

        subscriber: _Subscriber[EventT] | None = None
        stop_task: asyncio.Task[None] | None = None
        head_yielded = False

        def skips_events(sequence: int) -> bool:
            return head_yielded and sequence > after_sequence + 1

        try:
            # Historical replay happens before live registration so a slow
            # consumer cannot fill its live queue (and get evicted) while
            # walking a large retained window. Events published during that
            # walk stay in retention and are picked up by catch-up below.
            async for event in self._iter_retained(after_sequence=after_sequence):
                sequence = self._sequence_of(event)
                if skips_events(sequence):
                    self._report_lagged()
                    return
                if include is None or include(event) or self._is_terminal(event):
                    yield event
                head_yielded = True
                after_sequence = sequence
                if self._is_terminal(event):
                    return

            if not live:
                return
            # Only an oversized publish can empty a previously nonempty window.
            # It arrived during replay, before live registration, and left no
            # next sequence for the catch-up gap check to inspect.
            if head_yielded and not self._events:
                self._report_lagged()
                return

            subscriber = _Subscriber(
                queue=asyncio.Queue(maxsize=self._subscriber_queue_limit), include=include
            )
            self._subscribers.append(subscriber)

            # Catch up anything published during historical replay or between
            # registration and the live wait. Dropped full-queue publishes
            # during this phase are safe while retention still holds them; a
            # sequence gap proves they fell out and evicts the subscriber.
            while True:
                progressed = False
                async for event in self._iter_retained(
                    after_sequence=after_sequence,
                    subscriber=subscriber,
                ):
                    sequence = self._sequence_of(event)
                    if skips_events(sequence):
                        self._evict_lagging_subscriber(subscriber)
                        return
                    if include is None or include(event) or self._is_terminal(event):
                        yield event
                    head_yielded = True
                    after_sequence = sequence
                    progressed = True
                    if self._is_terminal(event):
                        return

                drained = self._drain_subscriber_queue(subscriber)
                for event in drained:
                    sequence = self._sequence_of(event)
                    if sequence <= after_sequence:
                        continue
                    if skips_events(sequence):
                        self._evict_lagging_subscriber(subscriber)
                        return
                    if include is None or include(event) or self._is_terminal(event):
                        yield event
                    head_yielded = True
                    after_sequence = sequence
                    progressed = True
                    if self._is_terminal(event):
                        return

                if subscriber.closed:
                    return
                if not progressed:
                    break

            subscriber.catching_up = False
            if stop_event is not None:
                if stop_event.is_set():
                    return
                stop_task = asyncio.create_task(
                    self._stop_live_subscription(subscriber, stop_event)
                )

            while True:
                try:
                    if idle_interval_seconds is not None and subscriber.queue.empty():
                        # Expire only this queue read. The live subscription still
                        # owns its place in the stream after a heartbeat.
                        async with asyncio.timeout(idle_interval_seconds):
                            event, size = await subscriber.queue.get()
                    else:
                        event, size = await subscriber.queue.get()
                except TimeoutError:
                    yield None
                    continue
                except asyncio.QueueShutDown:
                    return
                subscriber.queued_bytes -= size
                sequence = self._sequence_of(event)
                if sequence <= after_sequence:
                    if self._is_terminal(event):
                        return
                    continue
                # Filtered live queues receive every matching publish or are evicted.
                if include is None and skips_events(sequence):
                    self._evict_lagging_subscriber(subscriber)
                    return
                yield event
                head_yielded = True
                after_sequence = sequence
                if self._is_terminal(event):
                    return
        finally:
            if subscriber is not None:
                self._remove_subscriber(subscriber)
            if stop_task is not None:
                stop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stop_task

    async def _stop_live_subscription(
        self, subscriber: _Subscriber[EventT], stop_event: asyncio.Event
    ) -> None:
        await stop_event.wait()
        if not subscriber.closed:
            self._remove_subscriber(subscriber)
            subscriber.queue.shutdown(immediate=True)

    async def _iter_retained(
        self,
        *,
        after_sequence: int,
        subscriber: _Subscriber[EventT] | None = None,
    ) -> AsyncGenerator[EventT]:
        # Take a stable slice before yielding. Reconnect cursors usually need
        # only the newest few events, and a caught-up reader needs none.
        recent = []
        for event, _size in reversed(self._events):
            if self._sequence_of(event) <= after_sequence:
                break
            recent.append(event)
        for event in reversed(recent):
            if subscriber is not None and subscriber.closed:
                return
            yield event
            if self._is_terminal(event):
                return

    def _drain_subscriber_queue(self, subscriber: _Subscriber[EventT]) -> list[EventT]:
        drained: list[EventT] = []
        while True:
            try:
                event, size = subscriber.queue.get_nowait()
            except asyncio.QueueEmpty:
                return drained
            except asyncio.QueueShutDown:
                # A byte-budget eviction can also close a catch-up subscriber.
                subscriber.closed = True
                return drained
            subscriber.queued_bytes -= size
            drained.append(event)

    def _is_terminal(self, event: EventT) -> bool:
        return self._terminal_when is not None and self._terminal_when(event)

    def _publish_to_subscriber(
        self, subscriber: _Subscriber[EventT], event: EventT, size: int
    ) -> None:
        if subscriber.closed:
            return
        if (
            not subscriber.catching_up
            and subscriber.include is not None
            and not subscriber.include(event)
            and not self._is_terminal(event)
        ):
            return
        if self._byte_limit is not None and subscriber.queued_bytes + size > self._byte_limit:
            self._evict_lagging_subscriber(subscriber)
            return
        try:
            subscriber.queue.put_nowait((event, size))
            subscriber.queued_bytes += size
        except asyncio.QueueFull:
            if subscriber.catching_up:
                # Retention still holds the event for the catch-up rescan.
                return
            self._evict_lagging_subscriber(subscriber)

    def _evict_lagging_subscriber(self, subscriber: _Subscriber[EventT]) -> None:
        if subscriber.closed:
            return
        self._remove_subscriber(subscriber)
        subscriber.queue.shutdown(immediate=True)
        subscriber.queued_bytes = 0
        self._report_lagged()

    def _report_lagged(self) -> None:
        if self._on_lagged is not None:
            self._on_lagged()

    def _remove_subscriber(self, subscriber: _Subscriber[EventT]) -> None:
        subscriber.closed = True
        if subscriber in self._subscribers:
            self._subscribers.remove(subscriber)
