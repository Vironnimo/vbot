"""Responses over WebSocket: one request's exchange and the sockets that outlive it.

ChatGPT Codex, the OpenAI Platform and OpenCode Go share this transport.
Go inherits unchanged request options and limits the reconstructed context.

A request that extends the previous request and its response unchanged
continues it on the same socket with ``previous_response_id`` and only the new
input items. ``store`` is false, so that continuation lives on the connection,
not on the server. A socket remembers the request it continues by its
:class:`ResponsesRequestDigest`, never the request itself, so an idle socket does
not hold a Session's screenshots. :class:`ResponsesTransports` is the Runtime-wide owner that keeps
a Session's socket and its continuation open between Runs (each Run has its own
Adapter), bounds how many stay open and for how long, and tracks WebSocket
availability and the backend's message size refusals per Connection.
:class:`ResponsesWebSocket` streams one Adapter's requests over those sockets.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import sys
import threading
import time
import zlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import aclosing, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, override

from websockets.exceptions import ConnectionClosed, ProtocolError
from websockets.extensions.base import Extension
from websockets.extensions.permessage_deflate import (
    ClientPerMessageDeflateFactory,
    PerMessageDeflate,
)
from websockets.frames import CONT, CTRL_OPCODES, CloseCode, Frame
from websockets.protocol import State
from websockets.typing import ExtensionParameter

from core.providers._codex_turn_state import TURN_STATE_HEADER, CodexTurnState
from core.providers._openai_constants import (
    _RESPONSES_WEBSOCKET_CONNECT_TIMEOUT_SECONDS,
    _RESPONSES_WEBSOCKET_STATUS_CODE,
    ResponsesWebSocketConnector,
    ResponsesWebSocketRoute,
)
from core.providers._request_digest import json_digest
from core.providers._request_digest import string_digest as _string_digest
from core.providers._responses_wire import (
    ResponsesStreamState,
    normalize_responses_stream_event,
    responses_error_usage_delta,
)
from core.providers.errors import (
    NetworkError,
    ProviderError,
)
from core.providers.http import _REQUEST_BODY_WORKERS, ImageUploadCheck, parse_sse_json_data
from core.utils.logging import get_logger
from core.utils.retry import (
    request_attempt_restarted,
    request_payload_dispatched,
    stream_packet_received,
)
from core.utils.tls import shared_ssl_context

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder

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

DEFLATE_LEVEL = 2
"""permessage-deflate level. Base64 screenshots, the bulk of a large Session,
compress as well as at zlib's default level 6 in about 60 % of the time
(53 MB: 0.58 s against 0.99 s, both to 75 %); text compresses to 22 % instead
of 16 %."""

_FRESH_SOCKET_CODES = frozenset(
    {"previous_response_not_found", "websocket_connection_limit_reached"}
)
# The latest output limit travels on every response.create, including continuations.
_PER_RESPONSE_FIELDS = frozenset({"input", "previous_response_id", "max_output_tokens"})
_GO_FRAME_LIMIT = 32 * 1024 * 1024
_AUTH_HANDSHAKE_STATUSES = frozenset({401, 403})
_UPGRADE_REQUIRED_STATUS = 426
_EMPTY_UNCOMPRESSED_BLOCK = b"\x00\x00\xff\xff"
_CACHED_STRING_DIGEST_MAX_BYTES = 16 * 1024 * 1024
_CACHED_STRING_DIGEST_ENTRY_BYTES = 64

type ResponsesConnectionKey = tuple[str, str]
"""``(provider id, local Connection id)``: the unit of WebSocket availability,
message size and credential-change closing."""

type _SocketKey = tuple[ResponsesConnectionKey, str]
"""A Connection and a Session's conversation id."""


type _PooledRoute = tuple[ResponsesWebSocketRoute, str | None, str | None]


def responses_conversation_id(agent_id: str, session_id: str, project_id: str | None = None) -> str:
    """Scope local sockets to the Session address, including a Project Agent's owner."""
    if project_id is not None:
        return f"{project_id}:{agent_id}:{session_id}"
    return f"{agent_id}:{session_id}"


@dataclass(frozen=True, slots=True)
class ResponsesRequestDigest:
    """What a continuation compares of one Responses request.

    ``fields`` identifies the shared request settings and the standing
    developer message, when present. The output budget applies to one response.
    ``items`` holds one digest per input item, or is
    ``None`` when the input is not a list. Two values share a digest only when
    they are the same JSON value: any change at any depth changes it, strings,
    numbers, booleans and ``null`` keep their type, and only an object's key
    order does not count, as in a dict comparison.
    """

    fields: bytes
    items: tuple[bytes, ...] | None
    # A full frame can exceed a learned limit while its continuation fits.
    full_frame_too_big: bool = False
    # Local only: utility jobs can have the same headers, settings and prompt as Chat.
    utility: bool = False


class ResponsesStringDigests:
    """Keep immutable large-string digests on one Adapter, never an idle socket."""

    def __init__(self) -> None:
        self._digests: dict[str, bytes] = {}
        self._size = 0
        self._closed = False
        self._lock = threading.Lock()

    def digest(self, value: str) -> bytes:
        with self._lock:
            if (existing := self._digests.get(value)) is not None:
                return existing
        digest = _string_digest(value)
        size = sys.getsizeof(value) + sys.getsizeof(digest) + _CACHED_STRING_DIGEST_ENTRY_BYTES
        with self._lock:
            # Keep the repeatedly visited prefix if the history is longer than
            # the budget. Cycling all entries would miss every time in that case.
            if (
                not self._closed
                and self._size + size <= _CACHED_STRING_DIGEST_MAX_BYTES
                and value not in self._digests
            ):
                self._digests[value] = digest
                self._size += size
        return digest

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._digests.clear()
            self._size = 0


def responses_request_digest(
    payload: Mapping[str, Any],
    string_digests: ResponsesStringDigests | None = None,
    *,
    message_limit: int | None = None,
    utility: bool = False,
) -> ResponsesRequestDigest:
    """Digest one request in its preparation hop, off the Event Loop.

    Every item is hashed once per request, however often the request is sent.
    Large immutable strings may reuse their content's digest.
    """
    items = payload.get("input")
    cached_digest = string_digests.digest if string_digests is not None else None
    fields = json_digest(
        {key: value for key, value in payload.items() if key not in _PER_RESPONSE_FIELDS},
        cached_digest,
    )
    too_big = message_limit is not None and (
        _minimum_json_bytes({"type": "response.create", **payload}) >= message_limit
    )
    if not isinstance(items, list):
        return ResponsesRequestDigest(fields, None, too_big, utility)
    item_digests = tuple(json_digest(item, cached_digest) for item in items)
    if item_digests and isinstance(items[0], Mapping) and items[0].get("role") == "developer":
        # Chat and auxiliary requests can have identical tools and options.
        # Keep their sockets separate when input carries the standing prompt.
        fields += item_digests[0]
    return ResponsesRequestDigest(fields, item_digests, too_big, utility)


def _minimum_json_bytes(value: Any) -> int:
    """Lower bound for compact UTF-8 frames, without copying inline images.

    Count a byte per character and the framing. Unicode and JSON escaping
    may cost more. The exact check after rendering still owns that boundary.
    """
    if isinstance(value, str):
        return str.__len__(value) + 2
    if type(value) is dict:
        return (
            2
            + max(0, len(value) - 1)
            + len(value)
            + sum(map(_minimum_json_bytes, value))
            + sum(map(_minimum_json_bytes, value.values()))
        )
    if type(value) is list or type(value) is tuple:
        return 2 + max(0, len(value) - 1) + sum(map(_minimum_json_bytes, value))
    if value is None or value is True:
        return 4
    if value is False:
        return 5
    if type(value) is int:
        return len(str(value))
    return 0


def _string_length(value: Any) -> int:
    """Cheap lower bound on UTF-8 bytes, including inline image data."""
    if isinstance(value, str):
        return str.__len__(value)
    if isinstance(value, dict):
        return sum(map(_string_length, value.values()))
    if isinstance(value, list | tuple):
        return sum(map(_string_length, value))
    return 0


def opencode_go_request_digest(
    payload: Mapping[str, Any], string_digests: ResponsesStringDigests
) -> ResponsesRequestDigest | None:
    # Go limits the entire context as well as each frame. Skip the handshake,
    # hashing and frame encoding if even the string values exceed that budget.
    if _string_length(payload) > _GO_FRAME_LIMIT:
        return None
    digest = responses_request_digest(payload, string_digests)
    # A changed budget travels on the next frame. Dropping it entirely needs
    # a full frame because Go inherits omitted options.
    fields = digest.fields + bytes(["max_output_tokens" in payload])
    return ResponsesRequestDigest(fields, digest.items)


@dataclass(frozen=True)
class _ResponsesContinuation:
    """What the next request on a socket may chain to with ``previous_response_id``.

    ``items`` holds the digests of the previous input followed by the Provider's
    own final output. This lets the pool compare branches without retaining or
    re-reading the images, Assistant messages or Tool Calls.
    """

    fields: bytes
    items: tuple[bytes, ...]
    response_id: str
    utility: bool

    def matches(self, digest: ResponsesRequestDigest) -> bool:
        return (
            self.fields == digest.fields
            and digest.items is not None
            and digest.items[: len(self.items)] == self.items
        )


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


# ---------------------------------------------------------------------------
# permessage-deflate off the Event Loop
# ---------------------------------------------------------------------------


class _DeflatedText(bytes):
    """A text message's UTF-8 payload, already deflated for the negotiated window."""


class _PrecompressedDeflate(PerMessageDeflate):
    """permessage-deflate whose outgoing messages arrive compressed.

    The request-body worker uses the negotiated encoder while the socket is
    checked out exclusively. The Event Loop only sets RSV1 on precompressed
    messages. The inbound decoder keeps its own state.
    """

    def compress_message(self, data: bytes) -> _DeflatedText:
        compressor = (
            zlib.compressobj(DEFLATE_LEVEL, zlib.DEFLATED, -self.local_max_window_bits)
            if self.local_no_context_takeover
            else self.encoder
        )
        compressed = compressor.compress(data) + compressor.flush(zlib.Z_SYNC_FLUSH)
        return _DeflatedText(compressed.removesuffix(_EMPTY_UNCOMPRESSED_BLOCK))

    @override
    def encode(self, frame: Frame) -> Frame:
        if frame.opcode in CTRL_OPCODES:
            return frame
        if frame.opcode is CONT or not frame.fin:
            raise ProtocolError("Responses WebSocket messages are never fragmented")
        if not isinstance(frame.data, _DeflatedText):
            return frame
        return Frame(frame.opcode, frame.data, frame.fin, True, frame.rsv2, frame.rsv3)


class _PrecompressingDeflateFactory(ClientPerMessageDeflateFactory):
    """Offers permessage-deflate like websockets' default.

    The negotiated extension is a :class:`_PrecompressedDeflate`.
    """

    @override
    def process_response_params(
        self,
        params: Sequence[ExtensionParameter],
        accepted_extensions: Sequence[Extension],
    ) -> PerMessageDeflate:
        negotiated = super().process_response_params(params, accepted_extensions)
        return _PrecompressedDeflate(
            negotiated.remote_no_context_takeover,
            negotiated.local_no_context_takeover,
            negotiated.remote_max_window_bits,
            negotiated.local_max_window_bits,
            compress_settings={"level": DEFLATE_LEVEL},
        )


def _negotiated_deflate(websocket: Any) -> _PrecompressedDeflate | None:
    extensions = getattr(getattr(websocket, "protocol", None), "extensions", None) or ()
    for extension in extensions:
        if isinstance(extension, _PrecompressedDeflate):
            return extension
    return None


# ---------------------------------------------------------------------------
# One request
# ---------------------------------------------------------------------------


class _FreshSocketRequiredError(Exception):
    """The socket's continuation or connection ended before any model output."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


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


@dataclass(frozen=True, slots=True)
class _ResponsesMessage:
    """One rendered ``response.create``: the request, its UTF-8 text and the bytes to send.

    ``data`` is ``None`` when the text reaches the size the backend refused.
    """

    request: dict[str, Any]
    text: bytes
    data: bytes | None


def _websocket_response_header_items(websocket: Any) -> list[tuple[str, str]]:
    headers = getattr(getattr(websocket, "response", None), "headers", None)
    # websockets' Headers refuses dict() for repeated names, including Set-Cookie.
    raw_items = getattr(headers, "raw_items", None)
    try:
        return list(raw_items() if callable(raw_items) else dict(headers or {}).items())
    except TypeError, ValueError:
        return []


def _websocket_response_head(websocket: Any) -> tuple[int, dict[str, str]]:
    response = getattr(websocket, "response", None)
    raw_status = getattr(response, "status_code", _RESPONSES_WEBSOCKET_STATUS_CODE)
    status_code = (
        raw_status
        if isinstance(raw_status, int) and not isinstance(raw_status, bool)
        else _RESPONSES_WEBSOCKET_STATUS_CODE
    )
    headers: dict[str, str] = {}
    for name, value in _websocket_response_header_items(websocket):
        key = str(name)
        headers[key] = f"{headers[key]}, {value}" if key in headers else str(value)
    return status_code, headers


def _handshake_status(error: BaseException) -> int | None:
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _socket_rejection_code(event: Mapping[str, Any]) -> str | None:
    # A wrapped response is a Model failure and can include billable Usage.
    if event.get("type") != "error" or isinstance(event.get("response"), Mapping):
        return None
    error = event.get("error")
    if isinstance(error, Mapping):
        code = error.get("code")
        if isinstance(code, str) and code:
            return code
    code = event.get("code")
    return code if isinstance(code, str) and code else None


def _render_websocket_message(
    payload: dict[str, Any],
    digest: ResponsesRequestDigest,
    continuation: _ResponsesContinuation | None,
    deflate: _PrecompressedDeflate | None,
    size_limit: int | None,
    turn_token: str | None,
    opencode_go: bool,
    upload_check: ImageUploadCheck | None = None,
) -> _ResponsesMessage:
    """Chain ``payload`` to ``continuation``, encode it and deflate it if negotiated.

    The request is ``payload`` itself unless it extends ``continuation``'s
    request and output unchanged; then it carries only the new input items
    after ``previous_response_id``. A text of ``size_limit`` bytes or more is
    not deflated: it will not be sent. The encoding and the compression grow
    with the Session, so this runs on the request-body worker.
    """

    request = _continued_request(payload, digest, continuation)
    if opencode_go and request is not payload:
        # Go inherits every unchanged setting, including tools, on this socket.
        # client_metadata is per turn. The budget can change on each request.
        request = {
            key: value
            for key, value in request.items()
            if key in _PER_RESPONSE_FIELDS or key == "client_metadata"
        }
    if turn_token is not None:
        # Routing belongs to this frame, outside the canonical request digest.
        metadata = request.get("client_metadata")
        request = {
            **request,
            "client_metadata": {
                **(metadata if isinstance(metadata, Mapping) else {}),
                TURN_STATE_HEADER: turn_token,
            },
        }
    text = json.dumps(
        {"type": "response.create", **request}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if upload_check is not None and "previous_response_id" not in request:
        upload_check.check(len(text), request)
    if size_limit is not None and len(text) >= size_limit:
        return _ResponsesMessage(request, text, None)
    data = text if deflate is None else deflate.compress_message(text)
    return _ResponsesMessage(request, text, data)


def _continued_request(
    payload: dict[str, Any],
    digest: ResponsesRequestDigest,
    continuation: _ResponsesContinuation | None,
) -> dict[str, Any]:
    """``payload`` after ``previous_response_id``, if it extends ``continuation`` unchanged.

    Its fields and leading input items must match the previous request's
    digests, and the items after them the previous response's output.
    """
    if continuation is None or not continuation.matches(digest):
        return payload
    return {
        **payload,
        "previous_response_id": continuation.response_id,
        "input": payload["input"][len(continuation.items) :],
    }


def _completed_continuation(
    digest: ResponsesRequestDigest,
    state: ResponsesStreamState,
    output_items: dict[int | None, dict[str, Any] | None],
) -> _ResponsesContinuation | None:
    """The continuation a completed exchange establishes, if its output is proven."""

    completed_response = state.completed_response
    if (
        digest.items is None
        or state.output_missing_text
        or not isinstance(completed_response, Mapping)
        or completed_response.get("status") != "completed"
    ):
        return None
    response_id = completed_response.get("id")
    response_items = completed_response.get("output")
    if not response_items:
        indices = sorted(index for index in output_items if index is not None)
        if (
            not output_items
            or any(item is None for item in output_items.values())
            or indices != list(range(len(output_items)))
        ):
            return None
        response_items = [output_items[index] for index in indices]
    if (
        not isinstance(response_id, str)
        or not response_id
        or not isinstance(response_items, list)
        or not all(isinstance(item, dict) for item in response_items)
    ):
        return None
    return _ResponsesContinuation(
        fields=digest.fields,
        items=digest.items + tuple(json_digest(item) for item in response_items),
        response_id=response_id,
        utility=digest.utility,
    )


def _handshake_fingerprint(url: str, headers: Mapping[str, str]) -> str:
    """Identify a socket's handshake; changed credentials or headers need a new socket."""
    digest = hashlib.sha256(url.encode("utf-8"))
    for name, value in sorted((name.lower(), value) for name, value in headers.items()):
        digest.update(b"\0" + name.encode("utf-8") + b"\0" + value.encode("utf-8"))
    return digest.hexdigest()


class ResponsesWebSocket:
    """Stream one Adapter's Responses requests over its Connection's pooled sockets."""

    def __init__(
        self,
        *,
        base_url: str,
        endpoint_path: str,
        connect: ResponsesWebSocketConnector,
        debug_recorder: ProviderDebugRecorder | None,
        transports: ResponsesTransports,
        connection: ResponsesConnectionKey,
        account_id: str | None,
        turn_state_for: Callable[[str, str], CodexTurnState | None],
        opencode_go: bool = False,
    ) -> None:
        self._opencode_go = opencode_go
        self._turn_state_for = turn_state_for
        self._base_url = base_url
        self._endpoint_path = endpoint_path
        self._websocket_connect = connect
        self._debug_recorder = debug_recorder
        self._transports = transports
        self._connection = connection
        self._account_id = account_id
        self._preconnect: asyncio.Task[_PooledSocket | None] | None = None
        self._preconnect_identity: tuple[ResponsesWebSocketRoute, str] | None = None

    def _pooled_route(
        self, route: ResponsesWebSocketRoute, headers: Mapping[str, str]
    ) -> _PooledRoute:
        # A different Account or Codex cache scope is another route. Only a
        # changed handshake within that route indicates replaced credentials.
        return route, self._account_id, headers.get("session-id")

    def start_preconnect(
        self,
        conversation_id: str,
        model_id: str,
        resolve_headers: Callable[[], Awaitable[tuple[dict[str, str], str]]],
    ) -> None:
        key = (self._connection, conversation_id)
        if self._preconnect is not None or not self._transports.can_preconnect(key):
            return

        async def connect() -> _PooledSocket | None:
            try:
                headers, account = await resolve_headers()
            except ProviderError, NetworkError:
                # The request authenticates again and owns any credential recovery.
                return None
            if not self._transports.can_preconnect(key):
                return None  # Another request took the space during authentication.
            url = self._websocket_url()
            route = (conversation_id, model_id, account)
            handshake = _handshake_fingerprint(url, headers)
            self._preconnect_identity = route, handshake
            return await self._open(
                url,
                key,
                headers=headers,
                route=route,
                handshake=handshake,
                turn=self._turn_state_for(conversation_id, account),
            )

        self._preconnect_identity = None
        self._preconnect = self._transports.preconnect(key, connect)

    async def cancel_preconnect(self) -> None:
        """Close an unused connection, including when its Run never sends a request."""
        task, self._preconnect = self._preconnect, None
        if task is not None:
            await self._transports.discard_preconnect(task)

    async def _finish_preconnect(self, route: ResponsesWebSocketRoute, handshake: str) -> None:
        task = self._preconnect
        if task is None:
            return
        if self._preconnect_identity != (route, handshake):
            # A changed request can open its own socket while the old one closes.
            self._preconnect = None
            self._transports.discard_preconnect(task)
            return
        # A cancelled waiter leaves the Adapter responsible for its handshake.
        # Pool invalidation cancels just the handshake; dispatch can open afresh.
        await asyncio.wait((task,))
        self._preconnect = None
        if not task.cancelled():
            task.result()  # A failed matching handshake consumes the normal retry budget.

    async def stream(
        self,
        payload: dict[str, Any],
        *,
        digest: ResponsesRequestDigest,
        image_upload: ImageUploadCheck | None = None,
        headers: dict[str, str],
        route: ResponsesWebSocketRoute,
        state: ResponsesStreamState,
    ) -> AsyncGenerator[dict[str, Any]]:
        """Stream ``payload``'s response, continuing the Session's socket where it can.

        A lost checkpoint or a connection limit allows one immediate restart.
        Transport errors use the Connection's delayed retries. Only errors with
        neither events nor uncertain delivery permit a replay or HTTP fallback. On Go, a
        disconnected socket after dispatch alone cannot prove non-delivery.
        """

        url = self._websocket_url()
        key = (self._connection, route[0])
        handshake = _handshake_fingerprint(url, headers)
        restarted = False
        retries = 0
        token = self._transports.connection_token(self._connection)
        # Only final Provider snapshots can prove what previous_response_id
        # restores. The decoder also retains incomplete/modified snapshots.
        output_items: dict[int | None, dict[str, Any] | None] = {}
        while True:
            retry = None
            try:
                pooled = await self._take_socket(
                    key, route, headers, handshake, digest, token, restarted=restarted
                )
                # A different Session may still have a live continuation. Only
                # new handshakes wait for or consume a reconnect attempt.
                if pooled is None:
                    retry = await self._transports.wait_for_websocket(self._connection, token)
                async with aclosing(
                    self._exchange(
                        payload,
                        digest=digest,
                        image_upload=image_upload,
                        url=url,
                        key=key,
                        headers=headers,
                        route=route,
                        handshake=handshake,
                        pooled=pooled,
                        state=state,
                        output_items=output_items,
                    )
                ) as deltas:
                    async for delta in deltas:
                        yield delta
            except _FreshSocketRequiredError as missing:
                if not self._transports.is_current_connection(self._connection, token):
                    raise ProviderError(
                        "Responses WebSocket Connection changed during the exchange",
                        retryable=True,
                    ) from None
                if restarted or retry is not None:
                    raise ProviderError(
                        f"Responses WebSocket failed on a fresh connection: {missing.code}",
                        retryable=True,
                    ) from None
            except _ResponsesWebSocketTransportError as error:
                # A retired exchange cannot put the replacement Connection into backoff.
                if not self._transports.is_current_connection(self._connection, token):
                    raise
                if error.message_too_big:
                    # A fresh socket would refuse the full request too; the
                    # Connection itself works, so nothing counts as a failure.
                    raise
                if error.handshake_status == _UPGRADE_REQUIRED_STATUS:
                    self._transports.mark_websocket_unavailable(self._connection)
                    raise
                if error.handshake_status in _AUTH_HANDSHAKE_STATUSES:
                    # The SSE request owns credential recovery.
                    raise
                unavailable = self._transports.record_websocket_failure(self._connection, retry)
                if (
                    error.events_received
                    or error.delivery_uncertain
                    or unavailable
                    or retries >= len(RESPONSES_WEBSOCKET_RETRY_DELAYS)
                ):
                    raise
                # Bound this request even if parallel successes reset the Connection.
                retries += 1
            else:
                if self._transports.is_current_connection(self._connection, token):
                    self._transports.record_websocket_success(self._connection, retry)
                return
            request_attempt_restarted()
            restarted = True
            output_items.clear()

    async def _take_socket(
        self,
        key: _SocketKey,
        route: ResponsesWebSocketRoute,
        headers: dict[str, str],
        handshake: str,
        digest: ResponsesRequestDigest,
        token: object,
        *,
        restarted: bool,
    ) -> _PooledSocket | None:
        if not restarted and self._preconnect is not None:
            if digest.full_frame_too_big:
                # The speculative handshake cannot provide a continuation.
                self._transports.discard_preconnect(self._preconnect)
                self._preconnect = None
            else:
                await self._finish_preconnect(route, handshake)
            if not self._transports.is_current_connection(self._connection, token):
                raise _ResponsesWebSocketTransportError(
                    "Responses WebSocket Connection changed during the handshake",
                    events_received=False,
                )
        pooled = (
            None
            if restarted
            else self._transports.take(
                key, route=self._pooled_route(route, headers), handshake=handshake, digest=digest
            )
        )
        if digest.full_frame_too_big and not (pooled and pooled.saved_items(digest)):
            if pooled is not None:
                await self._transports.release(pooled, reusable=True)
            raise _ResponsesWebSocketTransportError(
                "Full Responses WebSocket request reaches the Connection's message limit",
                events_received=False,
                message_too_big=True,
            )
        return pooled

    async def _exchange(
        self,
        payload: dict[str, Any],
        *,
        digest: ResponsesRequestDigest,
        image_upload: ImageUploadCheck | None,
        url: str,
        key: _SocketKey,
        headers: dict[str, str],
        route: ResponsesWebSocketRoute,
        handshake: str,
        pooled: _PooledSocket | None,
        state: ResponsesStreamState,
        output_items: dict[int | None, dict[str, Any] | None],
    ) -> AsyncGenerator[dict[str, Any]]:
        turn = self._turn_state_for(route[0], route[2])
        state.on_metadata_headers = turn.capture if turn is not None else None
        if pooled is None:
            pooled = await self._open(
                url, key, headers=headers, route=route, handshake=handshake, turn=turn
            )
        capture = None
        message_size: int | None = None
        unsent = False
        dispatched = False
        events_received = False
        restart_allowed = True
        completed = False
        try:
            message = await _REQUEST_BODY_WORKERS.run(
                _render_websocket_message,
                payload,
                digest,
                pooled.continuation,
                pooled.deflate,
                _GO_FRAME_LIMIT + 1
                if self._opencode_go
                else self._transports.websocket_message_limit(self._connection),
                turn.value if turn is not None else None,
                self._opencode_go,
                image_upload,
            )
            message_size = len(message.text)
            if message.data is None:
                # Preserve a previous checkpoint, but a new Go socket has
                # only 30 seconds to send its first frame.
                unsent = not self._opencode_go or pooled.continuation is not None
                raise _ResponsesWebSocketTransportError(
                    f"Responses WebSocket refuses {message_size}-byte requests",
                    events_received=False,
                    message_too_big=True,
                )
            continued = "previous_response_id" in message.request
            if self._debug_recorder is not None:
                upgrade = getattr(pooled.websocket, "request", None)
                sent_token = getattr(upgrade, "headers", {}).get(TURN_STATE_HEADER)
                capture = self._debug_recorder.begin_capture(
                    method="WEBSOCKET",
                    url=url,
                    headers={**headers, TURN_STATE_HEADER: sent_token} if sent_token else headers,
                    body=message.text,
                )
                capture.record_response_head(*_websocket_response_head(pooled.websocket))
            # Bytes go out as one text frame: no UTF-8 encoding on the Event Loop.
            observe = request_payload_dispatched(
                transport="websocket",
                encoding="deflate" if isinstance(message.data, _DeflatedText) else "identity",
                json_bytes=message_size,
                payload_bytes=len(message.data),
                continued=continued,
            )
            sending = time.perf_counter()
            dispatched = True
            send_result = pooled.websocket.send(message.data, text=True)
            if inspect.isawaitable(send_result):
                await send_result
            waiting = time.perf_counter()
            if observe is not None:
                observe("websocket_send", sending, waiting)
            while True:
                raw_frame = await pooled.websocket.recv()
                stream_packet_received()
                if observe is not None:
                    observe("websocket_wait", waiting, time.perf_counter())
                    observe = None
                if isinstance(raw_frame, bytes):
                    frame_text = raw_frame.decode("utf-8", errors="replace")
                elif isinstance(raw_frame, str):
                    frame_text = raw_frame
                else:
                    raise TypeError("Responses WebSocket returned a non-text frame")
                events_received = True
                if capture is not None:
                    frame_bytes = (
                        raw_frame if isinstance(raw_frame, bytes) else raw_frame.encode("utf-8")
                    )
                    capture.feed_body(frame_bytes + b"\n")
                # A malformed Provider payload is no evidence of a transport
                # outage. Apply the same JSON limits and errors as on SSE.
                event = parse_sse_json_data(frame_text, context="Responses WebSocket")
                if not isinstance(event, Mapping):
                    raise ProviderError(
                        "Responses WebSocket event must be an object", retryable=False
                    )
                event_data = dict(event)
                event_type = event_data.get("type")
                event_name = event_type if isinstance(event_type, str) else ""
                code = _socket_rejection_code(event_data)
                if (
                    code in _FRESH_SOCKET_CODES
                    and restart_allowed
                    and (continued or code != "previous_response_not_found")
                ):
                    raise _FreshSocketRequiredError(code)
                if event_name.startswith("response.") and (
                    self._opencode_go or event_name != "response.metadata"
                ):
                    # The turn has started. A failed response can carry Usage,
                    # even when its error code also describes socket rejection.
                    restart_allowed = False
                usage = responses_error_usage_delta(event_name, event_data, state)
                if usage is not None:
                    yield usage
                raw_item = event_data.get("item")
                final_item = (
                    copy.deepcopy(raw_item)
                    if event_name == "response.output_item.done" and isinstance(raw_item, dict)
                    else None
                )
                deltas = normalize_responses_stream_event(event_name, event_data, state)
                if (
                    "output_index" in event_data
                    or event_name in {"response.output_item.added", "response.output_item.done"}
                    or any(
                        delta.get("type") in {"content_delta", "reasoning_delta", "tool_call_delta"}
                        for delta in deltas
                    )
                ):
                    raw_index = event_data.get("output_index")
                    index = (
                        raw_index
                        if isinstance(raw_index, int)
                        and not isinstance(raw_index, bool)
                        and raw_index >= 0
                        else None
                    )
                    output_items.setdefault(index, None)
                    if index is not None and final_item is not None:
                        output_items[index] = final_item
                # Even an item without visible text changes decoder state. A new exchange
                # cannot reuse the state or retract deltas such as opaque Reasoning.
                if deltas or output_items:
                    restart_allowed = False
                if deltas and deltas[-1]["type"] == "finish":
                    pooled.continuation = (
                        _completed_continuation(digest, state, output_items)
                        if deltas[-1]["reason"] in {"stop", "tool_calls"}
                        and (not self._opencode_go or event_name == "response.completed")
                        else None
                    )
                    completed = True
                for delta in deltas:
                    yield delta
                if completed:
                    return
        except _FreshSocketRequiredError, _ResponsesWebSocketTransportError:
            raise
        except ProviderError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            too_big = False
            if (
                message_size is not None
                and not events_received
                and isinstance(exc, ConnectionClosed)
                and exc.rcvd is not None
                and exc.rcvd.code == CloseCode.MESSAGE_TOO_BIG
            ):
                too_big = True
                # Go also closes with 1009 for a full context or shared capacity.
                # Even a tiny delta can hit it, so it is no per-frame limit.
                if not self._opencode_go:
                    self._transports.record_message_too_big(self._connection, message_size)
            transport_error = _ResponsesWebSocketTransportError(
                f"Responses WebSocket failed: {exc}",
                events_received=events_received,
                message_too_big=too_big,
                # Go may have accepted a generation even before the first
                # event. Leave uncertain delivery to Chat's recovery budget.
                delivery_uncertain=self._opencode_go and dispatched and not too_big,
            )
            if capture is not None:
                capture.record_error(transport_error)
            raise transport_error from exc
        finally:
            if capture is not None:
                capture.finalize()
            await self._transports.release(pooled, reusable=completed or unsent)

    async def _open(
        self,
        url: str,
        key: _SocketKey,
        *,
        headers: dict[str, str],
        route: ResponsesWebSocketRoute,
        handshake: str,
        turn: CodexTurnState | None,
    ) -> _PooledSocket:
        if turn is not None and turn.value is not None:
            headers = {**headers, TURN_STATE_HEADER: turn.value}

        async def connect() -> Any:
            connection = self._websocket_connect(
                url,
                additional_headers=headers,
                open_timeout=_RESPONSES_WEBSOCKET_CONNECT_TIMEOUT_SECONDS,
                max_size=None,
                # Without a context, websockets parses the CA bundle per connection.
                ssl=shared_ssl_context() if url.startswith("wss://") else None,
                # The default offer, compressing off the Event Loop.
                compression=None,
                extensions=[_PrecompressingDeflateFactory()],
            )
            return await connection if inspect.isawaitable(connection) else connection

        try:
            pooled = await self._transports.open(
                key, route=self._pooled_route(route, headers), handshake=handshake, connect=connect
            )
            if turn is not None:
                turn.capture(_websocket_response_header_items(pooled.websocket))
            return pooled
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            transport_error = _ResponsesWebSocketTransportError(
                f"Responses WebSocket failed: {exc}",
                events_received=False,
                handshake_status=_handshake_status(exc),
            )
            if self._debug_recorder is not None:
                capture = self._debug_recorder.begin_capture(
                    method="WEBSOCKET", url=url, headers=headers, body=None
                )
                capture.record_error(transport_error)
                capture.finalize()
            raise transport_error from exc

    def _websocket_url(self) -> str:
        base_url = self._base_url.rstrip("/")
        if base_url.startswith("https://"):
            websocket_base = f"wss://{base_url.removeprefix('https://')}"
        elif base_url.startswith("http://"):
            websocket_base = f"ws://{base_url.removeprefix('http://')}"
        else:
            raise ProviderError(
                f"Responses WebSocket requires an HTTP(S) base URL, got {base_url!r}",
                retryable=False,
            )
        return f"{websocket_base}{self._endpoint_path}"
