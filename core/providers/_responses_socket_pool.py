"""Own reusable Responses sockets, reconnection and size limits across Runs."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from websockets.protocol import State

from core.providers._openai_constants import ResponsesWebSocketRoute
from core.providers._responses_continuation import ResponsesRequestDigest, _ResponsesContinuation
from core.providers._responses_frame import _negotiated_deflate, _PrecompressedDeflate
from core.providers.errors import NetworkError, ProviderError
from core.utils.logging import get_logger

_LOGGER = get_logger("providers.responses_websocket")

RESPONSES_SOCKET_IDLE_SECONDS = 15 * 60
"""An idle socket closes after this long. A Run's next step follows its Tool
calls within seconds to minutes and a user's next turn usually within minutes;
an hour-old continuation would expire anyway (``RESPONSES_SOCKET_MAX_AGE_SECONDS``)."""

RESPONSES_MAX_OPEN_SOCKETS = 16
"""Sockets kept open across all Connections. Idle sockets beyond it close, least
recently used first; a request is never refused, so in-use sockets of
concurrent Runs may briefly exceed it."""

RESPONSES_MAX_IDLE_SOCKETS_PER_CONVERSATION = 2
"""Idle sockets kept per Session: its Run's and one for a side request (Session
title, Extension sampling) with other instructions or Tools. Keep the latest
usable continuation and the longest of the remaining ones."""

RESPONSES_SOCKET_MAX_AGE_SECONDS = 55 * 60
"""The backend ends a connection after 60 minutes
(``websocket_connection_limit_reached``); an older socket is never reused."""

RESPONSES_WEBSOCKET_RETRY_DELAYS = (1.0, 3.0)
"""Seconds from each transport failure until the next fresh handshake."""

RESPONSES_WEBSOCKET_FAILURE_WINDOW_SECONDS = 5.0
"""Group failures of concurrent exchanges without consuming reconnect attempts."""

RESPONSES_WEBSOCKET_RETRY_AFTER_SECONDS = 10 * 60
"""How long a Connection whose WebSocket failed (or answered HTTP 426) uses SSE."""

type ResponsesConnectionKey = tuple[str, str]
"""``(provider id, local Connection id)``: the unit of WebSocket availability,
message size and credential-change closing."""

type _SocketKey = tuple[ResponsesConnectionKey, str]
"""A Connection and a Session's conversation id."""


type _PooledRoute = tuple[ResponsesWebSocketRoute, str | None, str | None]


class _ResponsesWebSocketTransportError(NetworkError):
    """Responses WebSocket failed before or after receiving a provider event.

    ``handshake_status`` is the HTTP status that refused the upgrade, if any.
    ``message_too_big`` means the backend refuses a message this large (close
    code 1009, or the size it refused before), so the request was not answered.
    """

    def __init__(
        self,
        message: str,
        *,
        events_received: bool,
        handshake_status: int | None = None,
        message_too_big: bool = False,
        delivery_uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.events_received = events_received
        self.delivery_uncertain = delivery_uncertain
        self.handshake_status = handshake_status
        self.message_too_big = message_too_big


@dataclass(eq=False)
class _OpeningSocket:
    """A checked-out request whose network handshake is still pending."""

    key: _SocketKey
    retired: bool = False


@dataclass(eq=False)
class _PooledSocket:
    """One open socket of one Session on one route, with its continuation."""

    key: _SocketKey
    route: _PooledRoute
    handshake: str
    websocket: Any
    deflate: _PrecompressedDeflate | None
    opened_at: float
    idle_since: float = 0.0
    continuation: _ResponsesContinuation | None = None
    retired: bool = False
    idle_timer: asyncio.TimerHandle | None = None

    def is_open(self) -> bool:
        return getattr(self.websocket, "state", State.OPEN) is State.OPEN

    def has_chat_continuation(self) -> bool:
        return self.continuation is not None and not self.continuation.utility

    def saved_items(self, digest: ResponsesRequestDigest | None = None) -> int:
        """Length of the reusable prefix, optionally for a specific request."""
        continuation = self.continuation
        if continuation is None or (digest is not None and not continuation.matches(digest)):
            return 0
        return len(continuation.items)


@dataclass(frozen=True, slots=True, eq=False)
class _WebSocketRetry:
    """Shared by all exchanges starting in the same reconnect round."""

    failed_at: float
    attempt: int

    @property
    def ready_at(self) -> float:
        return self.failed_at + RESPONSES_WEBSOCKET_RETRY_DELAYS[self.attempt - 1]


class ResponsesTransports:
    """Runtime-wide Responses transport state that outlives one Run's Adapter.

    Sockets are checked out per request, so two concurrent requests never
    share one; a completed exchange returns its socket with the continuation
    it established. An idle socket closes after ``idle_seconds``; at most
    ``max_sockets`` stay open (``RESPONSES_MAX_OPEN_SOCKETS``). Per Connection it
    remembers WebSocket reconnects and SSE fallback, the smallest message the
    backend closed a socket on as too big, and whether it rejected a
    compressed request body. Correctness never depends on the explicit
    closing calls: a socket is reused only on its route and handshake.
    """

    def __init__(
        self,
        *,
        idle_seconds: float = RESPONSES_SOCKET_IDLE_SECONDS,
        max_sockets: int = RESPONSES_MAX_OPEN_SOCKETS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._idle_seconds = idle_seconds
        self._max_sockets = max_sockets
        self._clock = clock
        self._sleep = sleep
        self._idle: dict[_SocketKey, list[_PooledSocket]] = {}
        self._opening: set[_OpeningSocket] = set()
        self._in_use: set[_PooledSocket] = set()
        self._closing: dict[asyncio.Task[None], _SocketKey] = {}
        self._preconnecting: dict[asyncio.Task[_PooledSocket | None], _SocketKey] = {}
        self._connection_tokens: dict[ResponsesConnectionKey, object] = {}
        self._reconnects: dict[ResponsesConnectionKey, _WebSocketRetry] = {}
        self._websocket_retry_at: dict[ResponsesConnectionKey, float] = {}
        self._message_limits: dict[ResponsesConnectionKey, int] = {}

    # -- WebSocket availability and message size --------------------------------

    def websocket_available(self, connection: ResponsesConnectionKey) -> bool:
        """Whether ``connection``'s requests try the WebSocket (not SSE) now."""
        retry_at = self._websocket_retry_at.get(connection)
        if retry_at is None:
            return True
        if self._clock() < retry_at:
            return False
        del self._websocket_retry_at[connection]
        return True

    def connection_token(self, connection: ResponsesConnectionKey) -> object:
        """Identify the Connection generation seen by a dispatched exchange."""
        return self._connection_tokens.setdefault(connection, object())

    def is_current_connection(self, connection: ResponsesConnectionKey, token: object) -> bool:
        return self._connection_tokens.get(connection) is token

    async def wait_for_websocket(
        self, connection: ResponsesConnectionKey, token: object
    ) -> _WebSocketRetry | None:
        """Honor the Connection's deadline across concurrent requests and Chat retries."""
        while True:
            if not self.is_current_connection(connection, token):
                raise ProviderError(
                    "Responses WebSocket Connection changed before retry", retryable=True
                )
            if not self.websocket_available(connection):
                raise _ResponsesWebSocketTransportError(
                    "Responses WebSocket unavailable during reconnect", events_received=False
                )
            retry = self._reconnects.get(connection)
            if retry is None:
                return None
            remaining = retry.ready_at - self._clock()
            if remaining <= 0:
                return retry
            await self._sleep(remaining)

    def record_websocket_failure(
        self, connection: ResponsesConnectionKey, tried: _WebSocketRetry | None
    ) -> bool:
        """Only a failed fresh attempt can advance the shared reconnect round."""
        if not self.websocket_available(connection):
            return True
        current = self._reconnects.get(connection)
        now = self._clock()
        if current is not None and tried is current:
            # Even a fast failure counts: this socket opened *after* the outage.
            if current.attempt == len(RESPONSES_WEBSOCKET_RETRY_DELAYS):
                self.mark_websocket_unavailable(connection)
                return True
            self._reconnects[connection] = _WebSocketRetry(now, current.attempt + 1)
        elif (
            current is None or now - current.failed_at > RESPONSES_WEBSOCKET_FAILURE_WINDOW_SECONDS
        ):
            self._reconnects[connection] = _WebSocketRetry(now, 1)
        return False

    def mark_websocket_unavailable(self, connection: ResponsesConnectionKey) -> None:
        """Send ``connection``'s requests over SSE for the retry window."""
        if not self.websocket_available(connection):
            return
        self._reconnects.pop(connection, None)
        self._websocket_retry_at[connection] = (
            self._clock() + RESPONSES_WEBSOCKET_RETRY_AFTER_SECONDS
        )
        _LOGGER.warning(
            "Responses WebSocket unavailable on %s:%s; using SSE for %d minutes",
            *connection,
            RESPONSES_WEBSOCKET_RETRY_AFTER_SECONDS // 60,
        )

    def record_websocket_success(
        self, connection: ResponsesConnectionKey, tried: _WebSocketRetry | None
    ) -> None:
        """An older exchange cannot clear a newer outage."""
        if tried is not None and tried is self._reconnects.get(connection):
            del self._reconnects[connection]

    def websocket_message_limit(self, connection: ResponsesConnectionKey) -> int | None:
        """The smallest ``response.create`` text, in bytes, ``connection`` refused as too big."""
        return self._message_limits.get(connection)

    def record_message_too_big(self, connection: ResponsesConnectionKey, size: int) -> None:
        """Send ``connection``'s messages of ``size`` bytes or more over SSE from now on.

        The backend refused the message, not the Connection: smaller messages
        keep the WebSocket.
        """
        limit = self._message_limits.get(connection)
        if limit is not None and limit <= size:
            return
        self._message_limits[connection] = size
        _LOGGER.info(
            "Responses WebSocket refused a %d-byte request as too big on %s:%s; "
            "requests this large use SSE",
            size,
            *connection,
        )

    # -- Sockets ----------------------------------------------------------------

    def can_preconnect(self, key: _SocketKey) -> bool:
        """Only speculate for a cold Session with space in the pool."""
        if key[0] in self._reconnects or not self.websocket_available(key[0]):
            return False
        self._prune_stale()
        busy = len(self._opening) + len(self._in_use)
        return (
            key not in self._idle and busy + sum(map(len, self._idle.values())) < self._max_sockets
        )

    def _prune_stale(self) -> None:
        now = self._clock()
        for sockets in list(self._idle.values()):
            for pooled in list(sockets):
                if not self._usable(pooled, now):
                    self._retire(pooled)

    def _usable(self, pooled: _PooledSocket, now: float) -> bool:
        return (
            pooled.is_open()
            and now - pooled.opened_at < RESPONSES_SOCKET_MAX_AGE_SECONDS
            and now - pooled.idle_since < self._idle_seconds
        )

    def preconnect(
        self, key: _SocketKey, connect: Callable[[], Awaitable[_PooledSocket | None]]
    ) -> asyncio.Task[_PooledSocket | None]:
        async def warm() -> _PooledSocket | None:
            pooled = await connect()
            if pooled is not None:
                # Invalidation can win while credentials or the network are pending.
                await self.release(pooled, reusable=task in self._preconnecting)
            return pooled

        def finished(done: asyncio.Task[_PooledSocket | None]) -> None:
            self._preconnecting.pop(done, None)
            if not done.cancelled():
                done.exception()  # May have been abandoned. Its consumer can still read it.

        task = asyncio.create_task(warm(), eager_start=False)
        self._preconnecting[task] = key
        task.add_done_callback(finished)
        return task

    def discard_preconnect(self, task: asyncio.Task[_PooledSocket | None]) -> asyncio.Task[None]:
        key = self._preconnecting.pop(task, None)
        if key is None and task.done() and not task.cancelled() and task.exception() is None:
            pooled = task.result()
            if pooled is not None:
                key = pooled.key
        if not task.cancelling():
            task.cancel()

        async def drain() -> None:
            await asyncio.wait((task,))
            if task.cancelled() or task.exception() is not None:
                return
            pooled = task.result()
            if (
                pooled is not None
                and pooled in self._idle.get(pooled.key, ())
                and pooled.continuation is None
            ):
                self._unidle(pooled)
                await self.release(pooled, reusable=False)

        closing = asyncio.create_task(drain())
        if key is not None:
            self._track_close(closing, key)
        return closing

    def take(
        self,
        key: _SocketKey,
        *,
        route: _PooledRoute,
        handshake: str,
        digest: ResponsesRequestDigest,
    ) -> _PooledSocket | None:
        """Check out an idle socket for the request ``digest`` describes, or ``None``.

        Only a socket on the same route and handshake qualifies. Prefer the
        longest exact continuation, then a socket with the same shared request
        fields, otherwise one without a continuation. A socket with
        another request kind's continuation stays for that kind. A closed,
        idle-expired or too old socket, or one on this route whose handshake
        changed (refreshed credentials), closes.
        """

        idle = self._idle.get(key)
        if not idle:
            return None
        now = self._clock()
        usable: list[_PooledSocket] = []
        for pooled in list(idle):
            same_route = pooled.route == route and (
                pooled.continuation is None or pooled.continuation.utility == digest.utility
            )
            if not self._usable(pooled, now) or (same_route and pooled.handshake != handshake):
                self._retire(pooled)
            elif same_route:
                usable.append(pooled)
        chosen = max(
            (
                pooled
                for pooled in reversed(usable)
                if pooled.continuation is not None and pooled.continuation.fields == digest.fields
            ),
            key=lambda pooled: pooled.saved_items(digest),
            default=None,
        ) or next((pooled for pooled in reversed(usable) if pooled.continuation is None), None)
        if chosen is None:
            return None
        self._unidle(chosen)
        self._in_use.add(chosen)
        return chosen

    async def open(
        self,
        key: _SocketKey,
        *,
        route: _PooledRoute,
        handshake: str,
        connect: Callable[[], Awaitable[Any]],
    ) -> _PooledSocket:
        """Open and check out a new socket, closing idle ones over the limit first."""
        self._prune_stale()
        self._evict_idle(self._max_sockets - 1)
        opening = _OpeningSocket(key)
        self._opening.add(opening)
        try:
            websocket = await connect()
        finally:
            self._opening.discard(opening)
        pooled = _PooledSocket(
            key=key,
            route=route,
            handshake=handshake,
            websocket=websocket,
            deflate=_negotiated_deflate(websocket),
            opened_at=self._clock(),
            retired=opening.retired,
        )
        self._in_use.add(pooled)
        return pooled

    async def release(self, pooled: _PooledSocket, *, reusable: bool) -> None:
        """Return a checked-out socket after a completed exchange, or close it."""
        self._in_use.discard(pooled)
        pooled.idle_since = self._clock()
        if not reusable or pooled.retired or not self._usable(pooled, pooled.idle_since):
            pooled.continuation = None
            await _close_websocket(pooled.websocket)
            return
        self._prune_stale()
        sockets = self._idle.setdefault(pooled.key, [])
        sockets.append(pooled)
        pooled.idle_timer = asyncio.get_running_loop().call_later(
            self._idle_seconds, self._expire, pooled
        )
        if len(sockets) > RESPONSES_MAX_IDLE_SOCKETS_PER_CONVERSATION:
            # A fresh Chat starts small. Keep its newest continuation even
            # when longer utility jobs finish before the next Tool Result.
            protected = next(
                (idle for idle in reversed(sockets) if idle.has_chat_continuation()),
                pooled if pooled.saved_items() else None,
            )
            candidates = (idle for idle in sockets if idle is not protected)
            self._retire(
                min(
                    candidates,
                    key=lambda idle: (
                        idle.has_chat_continuation(),
                        idle.saved_items(),
                        idle.idle_since,
                    ),
                )
            )
        self._evict_idle(self._max_sockets)

    # -- Closing ----------------------------------------------------------------

    async def close_conversations(self, conversation_ids: Collection[str]) -> None:
        """Close the sockets of these Sessions (archived or deleted)."""
        await self._close_matching(lambda key: key[1] in conversation_ids)

    async def close_connection(self, provider_id: str, connection_id: str | None = None) -> None:
        """Close a Connection's sockets (all of a Provider's without ``connection_id``).

        Called when its credentials change; it also gets a fresh WebSocket
        attempt.
        """

        def matches(connection: ResponsesConnectionKey) -> bool:
            return connection[0] == provider_id and connection_id in {None, connection[1]}

        for connection in [*self._connection_tokens, *self._reconnects, *self._websocket_retry_at]:
            if matches(connection):
                self._connection_tokens.pop(connection, None)
                self._reconnects.pop(connection, None)
                self._websocket_retry_at.pop(connection, None)
        await self._close_matching(lambda key: matches(key[0]))

    async def aclose(self) -> None:
        """Close every socket; sockets in use close when their request ends."""
        self._connection_tokens.clear()
        await self._close_matching(lambda _key: True)

    def abort(self) -> None:
        """Drop every socket without a closing handshake (synchronous shutdown)."""
        self._connection_tokens.clear()
        for opening in self._opening:
            opening.retired = True
        pending = tuple(self._preconnecting)
        self._preconnecting.clear()
        for task in pending:
            if not task.cancelling():
                task.cancel()
        sockets = [*self._in_use, *(pooled for idle in self._idle.values() for pooled in idle)]
        self._idle.clear()
        for pooled in sockets:
            pooled.retired = True
            pooled.continuation = None
            if pooled.idle_timer is not None:
                pooled.idle_timer.cancel()
                pooled.idle_timer = None
            _abort_websocket(pooled.websocket)

    async def _close_matching(self, matches: Callable[[_SocketKey], bool]) -> None:
        for opening in self._opening:
            if matches(opening.key):
                opening.retired = True
        for task, key in list(self._preconnecting.items()):
            if matches(key):
                self.discard_preconnect(task)
        for pooled in self._in_use:
            if matches(pooled.key):
                pooled.retired = True
        for pooled in [pooled for idle in self._idle.values() for pooled in idle]:
            if matches(pooled.key):
                self._retire(pooled)
        pending = {task for task, key in self._closing.items() if matches(key) and not task.done()}
        if pending:
            await asyncio.wait(pending)

    def _evict_idle(self, limit: int) -> None:
        idle = sorted(
            (pooled for sockets in self._idle.values() for pooled in sockets),
            # A preconnect can finish after a real request took the last slot.
            key=lambda pooled: (
                pooled.has_chat_continuation(),
                pooled.continuation is not None,
                pooled.idle_since,
            ),
        )
        excess = len(self._in_use) + len(idle) - limit
        for pooled in idle[: max(excess, 0)]:
            self._retire(pooled)

    def _expire(self, pooled: _PooledSocket) -> None:
        pooled.idle_timer = None
        if pooled in self._idle.get(pooled.key, ()):
            self._retire(pooled)

    def _retire(self, pooled: _PooledSocket) -> None:
        self._unidle(pooled)
        pooled.retired = True
        pooled.continuation = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _abort_websocket(pooled.websocket)
            return
        task = loop.create_task(_close_websocket(pooled.websocket))
        self._track_close(task, pooled.key)

    def _track_close(self, task: asyncio.Task[None], key: _SocketKey) -> None:
        self._closing[task] = key
        task.add_done_callback(lambda done: self._closing.pop(done, None))

    def _unidle(self, pooled: _PooledSocket) -> None:
        sockets = self._idle.get(pooled.key)
        if sockets is not None and pooled in sockets:
            sockets.remove(pooled)
            if not sockets:
                del self._idle[pooled.key]
        if pooled.idle_timer is not None:
            pooled.idle_timer.cancel()
            pooled.idle_timer = None


async def _close_websocket(websocket: Any) -> None:
    try:
        close_result = websocket.close()
        if inspect.isawaitable(close_result):
            await close_result
    except asyncio.CancelledError:
        _abort_websocket(websocket)
        raise
    except Exception:
        _abort_websocket(websocket)


def _abort_websocket(websocket: Any) -> None:
    transport = getattr(websocket, "transport", None)
    abort = getattr(transport, "abort", None)
    if callable(abort):
        with suppress(Exception):
            abort()
