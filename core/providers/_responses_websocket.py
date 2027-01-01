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
Adapter), limits idle sockets per Session and Connection, and tracks WebSocket
availability and the backend's message size refusals per Connection.
:class:`ResponsesWebSocket` streams one Adapter's requests over those sockets.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import sys
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import aclosing
from typing import TYPE_CHECKING, Any

from websockets.exceptions import ConnectionClosed
from websockets.frames import CloseCode

from core.providers._codex_turn_state import TURN_STATE_HEADER, CodexTurnState
from core.providers._openai_constants import (
    _RESPONSES_WEBSOCKET_CONNECT_TIMEOUT_SECONDS,
    _RESPONSES_WEBSOCKET_PING_TIMEOUT_SECONDS,
    _RESPONSES_WEBSOCKET_STATUS_CODE,
    ResponsesWebSocketConnector,
    ResponsesWebSocketRoute,
)
from core.providers._request_digest import string_digest as _string_digest
from core.providers._responses_continuation import (
    ResponsesRequestDigest,
    _completed_continuation,
    responses_request_digest,
)
from core.providers._responses_frame import (
    _DeflatedText,
    _PrecompressingDeflateFactory,
    _render_websocket_message,
)
from core.providers._responses_frame import _PrecompressedDeflate as _PrecompressedDeflate
from core.providers._responses_socket_pool import (
    RESPONSES_SOCKET_IDLE_SECONDS as RESPONSES_SOCKET_IDLE_SECONDS,
)
from core.providers._responses_socket_pool import (
    RESPONSES_SOCKET_MAX_AGE_SECONDS as RESPONSES_SOCKET_MAX_AGE_SECONDS,
)
from core.providers._responses_socket_pool import (
    RESPONSES_WEBSOCKET_RETRY_AFTER_SECONDS as RESPONSES_WEBSOCKET_RETRY_AFTER_SECONDS,
)
from core.providers._responses_socket_pool import (
    RESPONSES_WEBSOCKET_RETRY_DELAYS,
    ResponsesConnectionKey,
    ResponsesTransports,
    _PooledRoute,
    _PooledSocket,
    _ResponsesWebSocketTransportError,
    _SocketKey,
)
from core.providers._responses_wire import (
    ResponsesStreamState,
    normalize_responses_stream_event,
    responses_error_deltas,
)
from core.providers.errors import NetworkError, ProviderError
from core.providers.http import _REQUEST_BODY_WORKERS, ImageUploadCheck, parse_sse_json_data
from core.utils.retry import (
    provider_times_reported,
    request_attempt_restarted,
    request_payload_dispatched,
    stream_packet_received,
)
from core.utils.tls import shared_ssl_context

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder

_FRESH_SOCKET_CODES = frozenset(
    {"previous_response_not_found", "websocket_connection_limit_reached"}
)
_TIMING_EVENT = "responsesapi.websocket_timing"
_GO_FRAME_LIMIT = 32 * 1024 * 1024
_AUTH_HANDSHAKE_STATUSES = frozenset({401, 403})
_UPGRADE_REQUIRED_STATUS = 426
_CACHED_STRING_DIGEST_MAX_BYTES = 16 * 1024 * 1024
_CACHED_STRING_DIGEST_ENTRY_BYTES = 64


def responses_conversation_id(agent_id: str, session_id: str, project_id: str | None = None) -> str:
    """Scope local sockets to the Session address, including a Project Agent's owner."""
    if project_id is not None:
        return f"{project_id}:{agent_id}:{session_id}"
    return f"{agent_id}:{session_id}"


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


class _FreshSocketRequiredError(Exception):
    """The socket's continuation or connection ended before any model output."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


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
    # Model failures can carry output or billable Usage directly on the
    # error frame as well as under response. Neither is a socket refusal.
    if (
        event.get("type") != "error"
        or isinstance(event.get("response"), Mapping)
        or event.get("output")
        or event.get("usage")
    ):
        return None
    error = event.get("error")
    if isinstance(error, Mapping):
        code = error.get("code")
        if isinstance(code, str) and code:
            return code
    code = event.get("code")
    return code if isinstance(code, str) and code else None


def _provider_times(event: Mapping[str, Any]) -> dict[str, float]:
    """Read the durations the ChatGPT backend reports just before it completes a response.

    The event is undocumented, so a field that is missing or no number is left out.
    """
    metrics = event.get("timing_metrics")
    if not isinstance(metrics, Mapping):
        return {}
    path = metrics.get("critical_path")
    reported = {
        "total_ms": metrics.get("server_timing_total_ms"),
        # Producing tokens, including hidden Reasoning and Tool arguments held back.
        "generating_ms": path.get("sampling_and_stream_total_ms")
        if isinstance(path, Mapping)
        else None,
    }
    return {
        name: round(float(value), 1)
        for name, value in reported.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < 1e9
    }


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
                return None  # The Session warmed up or the Connection entered backoff.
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
                if (
                    error.keepalive_timeout
                    and not error.events_received
                    and not error.delivery_uncertain
                ):
                    # A ping can queue behind a large upload. Repeating the full
                    # frame twice can use up Chat's timeout before HTTP gets a turn.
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
                if event_name == _TIMING_EVENT:
                    provider_times_reported(_provider_times(event_data))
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
                for delta in responses_error_deltas(event_name, event_data, state):
                    yield delta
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
                keepalive_timeout=(
                    isinstance(exc, ConnectionClosed)
                    and not exc.rcvd_then_sent
                    and exc.sent is not None
                    and exc.sent.code == CloseCode.INTERNAL_ERROR
                    and exc.sent.reason == "keepalive ping timeout"
                ),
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
                ping_timeout=_RESPONSES_WEBSOCKET_PING_TIMEOUT_SECONDS,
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
