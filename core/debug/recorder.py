"""Provider debug recorder for vBot.

A :class:`ProviderDebugRecorder` is attached to a Provider adapter. The
shared HTTP capture transport (see ``core/providers/_http_client.py``)
calls :meth:`begin_capture` for HTTP requests; a stateful non-HTTP
transport may feed the same recorder directly. The capture builds one
canonical trace (see ``.vorch/domain-maps/debug.md``), applies structured
secret redaction, and persists it through :class:`DebugTraceStore`.

Adapters normally only set the per-request :class:`DebugContext` and build
their client through the shared factory. OpenAI Subscription WebSocket
streaming is the sanctioned direct-capture exception because its frames do
not pass through httpx.
"""

from __future__ import annotations

import gzip
import time
import zlib
from collections import deque
from compression import zstd
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import uuid4

import httpx

from core.debug.redaction import redact_error, redact_headers, redact_url
from core.debug.store import DebugTraceStore
from core.utils.logging import get_logger

_logger = get_logger("debug")

_TRACE_TYPE_PROVIDER_REQUEST = "provider_request"
# Captures a finished request can still name; one request rarely has several.
_RECENT_CAPTURES = 64


@dataclass(frozen=True)
class DebugContext:
    """Per-request context set by the chat loop before each provider call.

    Stored separately from the provider payload — it must never enter
    ``**kwargs`` or any provider-bound request body.
    """

    run_id: str
    agent_id: str
    session_id: str
    provider_id: str
    connection_id: str
    model_id: str
    streaming: bool
    iteration_number: int


class ProviderDebugRecorder:
    """Holds the active :class:`DebugContext` and the trace store.

    Each request gets its own :class:`_TraceCapture` so concurrent or retried
    requests never share buffers; the recorder only remembers their ids.

    Args:
        store: Destination for finalized traces.
    """

    def __init__(self, store: DebugTraceStore, *, body_limit: int | None = None) -> None:
        self._store = store
        self._context: DebugContext | None = None
        self._recent: deque[tuple[DebugContext | None, str]] = deque(maxlen=_RECENT_CAPTURES)
        # Bytes kept of each request and response body; None keeps them whole.
        self._body_limit = body_limit

    def set_context(self, ctx: DebugContext) -> None:
        """Set the context used for the next captured request(s)."""
        self._context = ctx

    def begin_capture(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> _TraceCapture:
        """Start capturing one request/response cycle.

        Called by the capturing transport immediately before the request
        is handed to the underlying transport. Request headers and URL are
        redacted here; immutable body bytes are retained for decoding on the
        trace thread (prompts are never redacted).
        """
        capture = _TraceCapture(
            store=self._store,
            context=self._context,
            method=method,
            url=redact_url(url),
            headers=redact_headers(headers),
            request_body=body,
            body_limit=self._body_limit,
        )
        self._recent.append((self._context, capture.trace_id))
        return capture

    def keep_slow(self, ctx: DebugContext, waited_ms: int) -> list[str]:
        """Mark the finished captures of ``ctx`` as slow; return their ids."""
        trace_ids = [trace_id for context, trace_id in self._recent if context == ctx]
        if trace_ids:
            self._store.keep_slow_in_background(trace_ids, waited_ms)
        return trace_ids


class _TraceCapture:
    """Accumulates one trace and persists it on :meth:`finalize`.

    Body bytes (for both streaming and non-streaming responses) arrive
    through :meth:`feed_body` exactly as they crossed the socket. On
    finalize, the complete aggregate body — every byte of a streamed SSE
    response, the JSON of a non-streaming response, or the text of an
    error response — is stored under ``response.body`` with its
    ``Content-Encoding`` undone, so it reads as the payload the Adapter
    received. No per-frame split is produced; the canonical trace is one
    request and one response.
    """

    def __init__(
        self,
        *,
        store: DebugTraceStore,
        context: DebugContext | None,
        method: str,
        url: str,
        headers: dict[str, str],
        request_body: bytes | None,
        body_limit: int | None = None,
    ) -> None:
        self._store = store
        self._body_limit = body_limit
        self._body_bytes = 0
        self._context = context
        self._start = time.monotonic()
        self.trace_id = uuid4().hex
        self._request = {
            "method": method,
            "url": url,
            "headers": headers,
        }
        self._request_body = request_body
        self._request_body_chunks: list[bytes] = []
        self._request_body_bytes = 0
        self._request_encoding = _content_encoding(headers)
        self._response: dict[str, Any] | None = None
        self._error: dict[str, str] | None = None
        self._body_chunks: list[bytes] = []
        self._content_encoding: str | None = None
        self._finalized = False

    def record_response_head(self, status_code: int, headers: dict[str, str]) -> None:
        """Record response status and (redacted) headers before the body."""
        self._response = {
            "status_code": status_code,
            "headers": redact_headers(headers),
            "body": None,
        }
        self._content_encoding = _content_encoding(headers)

    def feed_body(self, chunk: bytes) -> None:
        """Accumulate one raw response body chunk as it is read, up to the body limit."""
        kept = self._body_bytes
        self._body_bytes += len(chunk)
        if self._body_limit is None:
            self._body_chunks.append(chunk)
        elif kept < self._body_limit:
            self._body_chunks.append(chunk[: self._body_limit - kept])

    def feed_request_body(self, chunk: bytes) -> None:
        """Capture a streamed upload as sent, retaining at most the body limit."""
        kept = self._request_body_bytes
        self._request_body_bytes += len(chunk)
        if self._body_limit is None:
            self._request_body_chunks.append(chunk)
        elif kept < self._body_limit:
            self._request_body_chunks.append(chunk[: self._body_limit - kept])

    def record_error(self, error: BaseException) -> None:
        """Record a transport-level failure (connect/timeout/etc.)."""
        self._error = redact_error(error)

    def finalize(self) -> None:
        """Hand the canonical trace to the store without waiting. Runs at most once.

        Duration, timestamp and received body are fixed here; building and
        writing the trace happen on the store's trace thread, so the Provider
        call never waits for the durable write. Best-effort: any failure, or
        a full trace backlog, is logged and swallowed.
        """
        if self._finalized:
            return
        self._finalized = True

        try:
            build_trace = partial(
                self._build_trace,
                duration_ms=int((time.monotonic() - self._start) * 1000),
                timestamp=datetime.now(UTC).isoformat(),
                response=self._response,
                error=self._error,
                body_chunks=tuple(self._body_chunks),
                body_bytes=self._body_bytes,
                content_encoding=self._content_encoding,
                request_body_chunks=tuple(self._request_body_chunks),
                request_body_bytes=self._request_body_bytes,
            )
            if not self._store.save_trace_in_background(self.trace_id, build_trace):
                _logger.warning("Debug trace dropped: earlier traces are still being written")
        except Exception:
            _logger.warning("Failed to persist debug trace", exc_info=True)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _build_trace(
        self,
        *,
        duration_ms: int,
        timestamp: str,
        response: dict[str, Any] | None,
        error: dict[str, str] | None,
        body_chunks: tuple[bytes, ...],
        body_bytes: int,
        content_encoding: str | None,
        request_body_chunks: tuple[bytes, ...],
        request_body_bytes: int,
    ) -> dict[str, Any]:
        received = b"".join(body_chunks)
        if len(received) == body_bytes:
            # A complete compressed response may expand past the capture limit.
            body_text = (
                self._body_text(_decode_content(received, content_encoding)) if received else None
            )
        else:
            body_text = (_decode_body(received) or "") + _omitted_note(body_bytes - len(received))

        # The complete aggregate body — including every byte of an SSE
        # stream — lives in response.body. We never split it into per-frame
        # metadata; the canonical trace is one request and one response. When
        # no response head was recorded, the whole response stays None.
        trace_response: dict[str, Any] | None = None
        if response is not None:
            trace_response = {**response, "body": body_text}

        trace: dict[str, Any] = {
            "trace_id": self.trace_id,
            "type": _TRACE_TYPE_PROVIDER_REQUEST,
            "timestamp": timestamp,
            "duration_ms": duration_ms,
            "context": self._context_dict(),
            "provider_id": self._context.provider_id if self._context else "",
            "model_id": self._context.model_id if self._context else "",
            "request": {
                **self._request,
                "body": self._request_body_text(request_body_chunks, request_body_bytes),
            },
            "response": trace_response,
        }

        if error is not None:
            trace["error"] = error

        return trace

    def _request_body_text(self, chunks: tuple[bytes, ...], total_bytes: int) -> str | None:
        body = self._request_body
        if body is None:
            body = b"".join(chunks)
            if len(body) < total_bytes:
                return (_decode_body(body) or "") + _omitted_note(total_bytes - len(body))
        if body:
            # A compressed request body reads as the payload the Adapter built.
            body = _decode_request_content(body, self._request_encoding)
        return self._body_text(body)

    def _body_text(self, body: bytes) -> str | None:
        """Bound a complete request or response after undoing its Content-Encoding."""
        if not body or self._body_limit is None or len(body) <= self._body_limit:
            return _decode_body(body)
        text = _decode_body(body[: self._body_limit]) or ""
        return text + _omitted_note(len(body) - self._body_limit)

    def _context_dict(self) -> dict[str, Any] | None:
        if self._context is None:
            return None
        return {
            "run_id": self._context.run_id,
            "agent_id": self._context.agent_id,
            "session_id": self._context.session_id,
            # A resolved Connection may include its private Account suffix.
            "connection_id": ":".join(self._context.connection_id.split(":", 2)[:2]),
            "iteration_number": self._context.iteration_number,
            "streaming": self._context.streaming,
        }


def _content_encoding(headers: dict[str, str]) -> str | None:
    # The transport already decoded these headers, including non-ASCII field values.
    return (
        ", ".join(value for key, value in headers.items() if key.lower() == "content-encoding")
        or None
    )


def _decode_content(body: bytes, content_encoding: str | None) -> bytes:
    """Undo a response ``Content-Encoding`` exactly as httpx does for the Adapter.

    Encodings httpx does not support stay as received, as they do for the
    Adapter. Bytes that fail to decode are kept raw: the trace then shows
    what arrived, and the Adapter meets the same decoding error.
    """
    if not content_encoding or not content_encoding.isascii():
        return body
    try:
        return httpx.Response(
            200, headers={"content-encoding": content_encoding}, content=body
        ).content
    except httpx.DecodingError:
        return body


def _decode_request_content(body: bytes, content_encoding: str | None) -> bytes:
    """Undo the request encodings vBot sends, retaining bodies we cannot decode.

    Bytes that fail to decode are kept raw, so the trace shows what was sent.
    """
    encoding = (content_encoding or "").strip().lower()
    try:
        if encoding == "gzip":
            return gzip.decompress(body)
        if encoding == "zstd":
            return zstd.decompress(body)
    except OSError, EOFError, zlib.error, zstd.ZstdError:
        pass
    return body


def _omitted_note(omitted: int) -> str:
    return f"\n[{omitted} more bytes not recorded]" if omitted > 0 else ""


def _decode_body(body: bytes | None) -> str | None:
    """Decode raw wire bytes to text, replacing undecodable bytes."""
    if not body:
        return None
    return body.decode("utf-8", errors="replace")
