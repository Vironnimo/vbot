"""Public Provider HTTP plumbing for Adapters, task clients and catalog discovery.

Owns request preparation, shared client/transport construction, SSE framing,
HTTP error classification and retries. Consumers use these operations instead
of reproducing Provider transport policy; wire-specific codecs stay with their
Adapters.
"""

from __future__ import annotations

import codecs
import contextvars
import gzip
import ipaddress
import json
import math
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from compression import zstd
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal, Never, override

import httpx

from core.providers._http_pool import (
    ProviderHTTPTransports as ProviderHTTPTransports,
)
from core.providers._http_pool import (
    ProviderHTTPTransportScope as ProviderHTTPTransportScope,
)
from core.providers._http_pool import (
    standalone_transport,
)
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderRequestTooLargeError,
    ProviderTimeoutError,
    context_overflow_error,
    provider_rejection_message,
    rejected_image_media_types,
)
from core.utils.http_status import (
    is_retryable_status,
    parse_rate_limit_retry_after,
    parse_retry_after,
)
from core.utils.ipv4 import parse_ipv4
from core.utils.logging import get_logger
from core.utils.retry import (
    request_attempt_restarted,
    request_payload_dispatched,
    retry_async,
    stream_packet_received,
)
from core.utils.tls import shared_ssl_context
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder
    from core.providers.token_getter import OAuthRequestRecovery

_LOGGER = get_logger("providers.http")


# ---------------------------------------------------------------------------
# HTTP status constants
# ---------------------------------------------------------------------------

# Auth-related HTTP status codes — not retryable.
_AUTH_ERROR_STATUS_CODES: frozenset[int] = frozenset({401, 403})
_PROVIDER_HTTP_TIMEOUT_SECONDS = 60.0
PROVIDER_NON_STREAMING_READ_TIMEOUT_SECONDS = 180.0
# Payload builds and their JSON bodies grow with the Session. Keep them off the
# Event Loop, bounded, and apart from Chat transforms and the loop's default
# executor. Threads start only on the first request.
_REQUEST_BODY_WORKERS = BoundedWorkerPool(name="provider-request-body", max_workers=2)


@dataclass(frozen=True)
class SSEEvent:
    """One framed SSE data payload or transport comment."""

    data: str | None = None
    comment: str | None = None


def provider_chat_timeout() -> httpx.Timeout:
    """Return the bounded default for non-streaming Provider requests."""
    return httpx.Timeout(
        connect=_PROVIDER_HTTP_TIMEOUT_SECONDS,
        read=PROVIDER_NON_STREAMING_READ_TIMEOUT_SECONDS,
        write=_PROVIDER_HTTP_TIMEOUT_SECONDS,
        pool=_PROVIDER_HTTP_TIMEOUT_SECONDS,
    )


def provider_streaming_timeout() -> httpx.Timeout:
    """Return the Provider timeout with stream reads owned by Chat clocks."""
    return httpx.Timeout(
        connect=_PROVIDER_HTTP_TIMEOUT_SECONDS,
        read=None,
        write=_PROVIDER_HTTP_TIMEOUT_SECONDS,
        pool=_PROVIDER_HTTP_TIMEOUT_SECONDS,
    )


# ---------------------------------------------------------------------------
# Provider HTTP client factory + debug capture
# ---------------------------------------------------------------------------


_UPLOAD_CHUNK_BYTES = 256 * 1024


class _BufferedUpload(httpx.AsyncByteStream):
    """Replay the same bytes in bounded pieces, keeping the original Content-Length."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), _UPLOAD_CHUNK_BYTES):
            yield self._body[start : start + _UPLOAD_CHUNK_BYTES]


async def _bound_buffered_upload(request: httpx.Request) -> None:
    # httpcore 1.0.9 slices the remaining input for every HTTP/2 DATA frame.
    # Bound those copies before TLS negotiates the protocol. Leave streaming
    # uploads alone and retain request.content for capture and retries.
    if request.url.scheme != "https" or not isinstance(request.stream, httpx.ByteStream):
        return
    try:
        body = request.content
    except httpx.RequestNotRead:
        return
    if len(body) > _UPLOAD_CHUNK_BYTES:
        request.stream = _BufferedUpload(body)


def build_async_client(
    *,
    base_url: str,
    timeout: httpx.Timeout | None = None,
    debug_recorder: ProviderDebugRecorder | None = None,
    http_transport: ProviderHTTPTransportScope | None = None,
) -> httpx.AsyncClient:
    """Build the provider HTTP client — the single place wire capture is wired.

    When *debug_recorder* is provided, the client's transport is wrapped so
    every request and response (including streamed bodies) is captured raw and
    persisted as a debug trace. Without a recorder there is no capture wrapper.
    A Runtime scope borrows its network pools while this client keeps its own
    headers, cookies and lifetime. Without a scope the client owns its transport.

    This is the only sanctioned way for a provider adapter to construct its
    client; adapters must not build a bare ``httpx.AsyncClient`` directly, or
    their traffic will silently not be traced.
    """
    effective_timeout = timeout if timeout is not None else provider_chat_timeout()
    transport = http_transport.borrow() if http_transport is not None else None
    if debug_recorder is not None:
        transport = _DebugCaptureTransport(
            transport if transport is not None else standalone_transport(),
            debug_recorder,
        )
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=effective_timeout,
        verify=shared_ssl_context(http2=True),
        http2=True,
        transport=transport,
        event_hooks={"request": [_bound_buffered_upload]},
    )


def build_streaming_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    **kwargs: Any,
) -> httpx.Request:
    """Build a request whose read stalls are governed by Chat streaming clocks."""
    return client.build_request(
        method,
        url,
        timeout=provider_streaming_timeout(),
        **kwargs,
    )


class _DebugCaptureTransport(httpx.AsyncBaseTransport):
    """httpx transport wrapper that records raw request/response traffic.

    Capture is best-effort: it must never change the bytes the adapter sees
    or surface its own errors to the caller.
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        recorder: ProviderDebugRecorder,
    ) -> None:
        self._inner = inner
        self._recorder = recorder

    @override
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            request_body = request.content
        except httpx.RequestNotRead:
            request_body = None
        capture = self._recorder.begin_capture(
            method=request.method,
            url=str(request.url),
            headers=dict(request.headers),
            body=request_body,
        )
        if request_body is None and isinstance(request.stream, httpx.AsyncByteStream):
            request.stream = _CaptureRequestByteStream(request.stream, capture)
        try:
            response = await self._inner.handle_async_request(request)
        except BaseException as exc:
            capture.record_error(exc)
            capture.finalize()
            raise

        capture.record_response_head(response.status_code, dict(response.headers))
        if response.is_closed:
            # Terminal Runtime shutdown can close an admitted response before
            # this outer capture wrapper resumes from its transport await.
            capture.finalize()
            return response
        inner_stream = response.stream
        if isinstance(inner_stream, httpx.AsyncByteStream):
            response.stream = _CaptureByteStream(inner_stream, capture)
        else:
            # An async transport always yields an async stream; finalize
            # defensively so a trace is never left unpersisted.
            capture.finalize()
        return response

    @override
    async def aclose(self) -> None:
        await self._inner.aclose()


class _CaptureRequestByteStream(httpx.AsyncByteStream):
    """Tee an upload as the transport consumes it, without reading ahead."""

    def __init__(self, inner: httpx.AsyncByteStream, capture: Any) -> None:
        self._inner = inner
        self._capture = capture

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            self._capture.feed_request_body(chunk)
            yield chunk

    @override
    async def aclose(self) -> None:
        await self._inner.aclose()


class _CaptureByteStream(httpx.AsyncByteStream):
    """Tees response body chunks into a trace capture as they are read.

    Yields each chunk straight through without buffering ahead, so streaming
    latency and back-pressure are unchanged. The trace is finalized when the
    stream is closed (covers both full reads and streamed iteration).
    """

    def __init__(self, inner: httpx.AsyncByteStream, capture: Any) -> None:
        self._inner = inner
        self._capture = capture

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            self._capture.feed_body(chunk)
            yield chunk

    @override
    async def aclose(self) -> None:
        try:
            await self._inner.aclose()
        finally:
            self._capture.finalize()


# Retry-After parsing lives in core.utils.http_status (shared with the HTTP
# tools); ``parse_retry_after`` is re-imported above for the callers here.


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------


def classify_http_status(
    status_code: int,
    *,
    idempotent: bool,
    extra_retryable: set[int] | None = None,
    detail: str = "",
    response_headers: httpx.Headers | None = None,
) -> None:
    """Classify an HTTP status code and raise the appropriate provider error.

    If *status_code* indicates success (< 400) the function returns
    silently.  Otherwise it raises the correct subclass of
    ``ProviderError`` with the ``retryable`` flag set appropriately.

    Args:
        status_code: HTTP response status code.
        idempotent: Whether the request is safe to repeat. Idempotent requests
            additionally retry HTTP 500 under the shared status policy.
        extra_retryable: Provider-specific status codes to treat as retryable
            in addition to the shared set (e.g. ``{529}`` for Anthropic's
            overloaded error). See ``core.utils.http_status`` for the policy.
        detail: Optional detail string for the error message. If empty,
            ``str(status_code)`` is used.
        response_headers: The response headers, when available. Used to parse a
            ``Retry-After`` hint that is attached to retryable errors so
            ``retry_async`` can honor the provider's requested wait. Without
            it, a 429 takes the reported reset of its exhausted rate limits
            (``parse_rate_limit_retry_after``).

    Raises:
        ProviderAuthError: 401 / 403 (not retryable).
        ProviderRateLimitError: 429 (retryable).
        ProviderError: Other 4xx/5xx. Retryability follows the shared
            idempotency-aware ``is_retryable_status`` policy plus any
            ``extra_retryable`` codes.
    """
    if not detail:
        detail = str(status_code)

    if status_code in _AUTH_ERROR_STATUS_CODES:
        auth_error = ProviderAuthError(f"Authentication error: {detail}")
        auth_error.status_code = status_code
        raise auth_error

    if status_code == 413:
        too_large = ProviderRequestTooLargeError(detail=detail)
        too_large.status_code = status_code
        raise too_large

    if status_code in {400, 422}:
        overflow = context_overflow_error(detail)
        if overflow is not None:
            overflow.status_code = status_code
            raise overflow

    retry_after: float | None = None
    if response_headers is not None:
        retry_after = (
            parse_rate_limit_retry_after(response_headers)
            if status_code == 429
            else parse_retry_after(response_headers)
        )

    if status_code == 429:
        rate_limit_error = ProviderRateLimitError(f"Rate limited: {detail}")
        rate_limit_error.status_code = status_code
        rate_limit_error.retry_after = retry_after
        raise rate_limit_error
    if status_code >= 400:
        retryable = is_retryable_status(
            status_code,
            idempotent=idempotent,
            extra=extra_retryable,
        )
        provider_error = ProviderError(f"Provider error: {detail}", retryable=retryable)
        provider_error.status_code = status_code
        if retryable:
            provider_error.retry_after = retry_after
        raise provider_error


# ---------------------------------------------------------------------------
# Network error wrapping
# ---------------------------------------------------------------------------


def transport_error_cause(error: Exception) -> Exception | None:
    """Keep raw protocol diagnostics out of tracebacks as well as messages."""
    return None if isinstance(error, httpx.ProtocolError) else error


def transport_error_detail(error: Exception) -> str:
    """HTTP protocol errors may quote a whole credential-bearing header."""
    if transport_error_cause(error) is None:
        return type(error).__name__
    return str(error).strip() or type(error).__name__


def raise_stream_read_error(error: httpx.TransportError) -> Never:
    raise NetworkError(
        f"Stream read failed: {transport_error_detail(error)}"
    ) from transport_error_cause(error)


def wrap_network_error(error: Exception) -> NetworkError | ProviderTimeoutError:
    """Wrap an httpx network exception with the appropriate error type.

    Maps ``httpx.TimeoutException`` (and its subclasses) to
    ``ProviderTimeoutError`` (retryable). All other ``httpx.TransportError``
    subclasses — ``ConnectError``, ``ReadError``, ``WriteError``,
    ``RemoteProtocolError``, ``ProtocolError``, ``ProxyError``, ``UnsupportedProtocol``,
    ``LocalProtocolError``, ``NetworkError``, and any other transport-level
    failure — are wrapped as ``NetworkError`` (retryable and not
    provider-specific). ``NetworkError`` stays a non-``ProviderError``; Chat owns
    its recovery budget and any configured Model fallback.
    """
    if isinstance(error, httpx.TimeoutException):
        detail = str(error).strip() or "No response received within the request timeout."
        return ProviderTimeoutError(f"Request timed out ({type(error).__name__}): {detail}")
    return NetworkError(f"Connection failed: {transport_error_detail(error)}")


# ---------------------------------------------------------------------------
# Request establishment with retry
# ---------------------------------------------------------------------------


def _encode_json_body(payload: dict[str, Any]) -> bytes:
    # Use httpx itself so Unicode, JSON escaping and framing match json= exactly.
    # Constructing a Request performs serialization only, never network I/O.
    return httpx.Request("POST", "https://request.invalid", json=payload).content


def _json_size_bound(value: Any) -> int | float:
    """Upper bound for compact UTF-8 JSON, used only to prove a lazy body fits.

    A code point takes at most six bytes including any JSON escaping. Count
    one separator per item (even the last) and a colon per mapping entry.
    Defer unusual values to the real encoder, as for any inconclusive bound.
    """
    if isinstance(value, str):
        # Image URLs may carry a pixel policy on a str subclass. The JSON
        # encoder reads the underlying string, independent of overrides.
        return 2 + 6 * str.__len__(value)
    if type(value) is list or type(value) is tuple:
        return 2 + len(value) + sum(map(_json_size_bound, value))
    if type(value) is dict:
        if not all(type(key) is str for key in value):
            return math.inf
        return (
            2
            + 2 * len(value)
            + sum(map(_json_size_bound, value))
            + sum(map(_json_size_bound, value.values()))
        )
    if value is None or type(value) is bool:
        return 5
    if type(value) is int and value.bit_length() <= 64:
        return 21
    if type(value) is float and math.isfinite(value):
        return 32
    return math.inf


def json_body_headers(headers: Mapping[str, str]) -> httpx.Headers:
    """Return one attempt's headers for an encoded JSON body.

    ``Content-Type`` defaults to JSON, as httpx's ``json=`` would set it; an
    explicit value in any letter case wins.
    """
    prepared = httpx.Headers(headers)
    prepared.setdefault("Content-Type", "application/json")
    return prepared


def is_network_host(host: str) -> bool:
    host = host.rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return False
    address: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = parse_ipv4(host)
    return address is None or not (address.is_loopback or address.is_unspecified)


@dataclass(frozen=True)
class ImageUploadCheck:
    """A Chat preflight for full image uploads, run on the request-body worker."""

    protocol: str
    limit: int
    on_excess: Callable[[int, tuple[int, ...]], None]

    def check(self, size: int, payload: Mapping[str, Any]) -> None:
        if size > self.limit:
            from core.providers._wire_compatibility import inline_image_sizes

            sizes = inline_image_sizes(payload, self.protocol)
            if sizes:
                self.on_excess(size, sizes)


@dataclass(frozen=True, eq=False)
class RequestPlan:
    """How one Provider request is rendered: its payload build and the checks on it.

    ``build`` renders the wire payload from the caller's messages and kwargs.
    ``body_limit`` is the wire's verified request byte limit, when known.
    ``payload_headers`` returns the headers that depend on the finished payload
    and may refuse it with a ``ProviderError``; it runs once per payload, not
    once per attempt. ``lazy_body`` defers the JSON body to its first use
    (:meth:`PreparedRequest.encode_body`) for a wire that may send something
    else, such as a WebSocket continuation. A ``body_limit`` forces encoding
    only when a conservative upper bound cannot prove the body fits. ``digest``
    summarizes the finished payload in the same hop for a wire that compares
    each request with what it sent before (:attr:`PreparedRequest.digest`).
    """

    build: Callable[[], dict[str, Any]]
    body_limit: int | None = None
    payload_headers: Callable[[Mapping[str, Any]], dict[str, str]] | None = None
    lazy_body: bool = False
    digest: Callable[[Mapping[str, Any]], object] | None = None
    plain_available: bool = True
    compression: RequestBodyCompression | None = None
    # Minimum safe local load window for this complete rendered payload, if knowable.
    local_load_floor: Callable[[Mapping[str, Any]], int | None] | None = None
    # Keep PNG format and try a smaller copy on a networked native Ollama request.
    repack_png: bool = False
    image_upload: ImageUploadCheck | None = None


ZSTD_BODY_LEVEL = 3
"""The zstd level of a compressed request body; OpenAI's Codex client uses it too."""
GZIP_BODY_LEVEL = 3
COMPRESSED_BODY_MIN_BYTES = 4 * 1024
type RequestBodyEncoding = Literal["gzip", "zstd"]


@dataclass(frozen=True)
class RequestBodyCompression:
    """Encoding and rejection policy for one HTTP request route."""

    encoding: RequestBodyEncoding
    scope: ProviderHTTPTransportScope
    max_ratio: int | None = None
    retry_uncompressed_header: str | None = None
    max_input_bytes: int | None = None

    def eligible(self, body: bytes) -> bool:
        """Check size and current Connection policy before doing compression work."""
        return (
            len(body) >= COMPRESSED_BODY_MIN_BYTES
            and (self.max_input_bytes is None or len(body) <= self.max_input_bytes)
            and self.scope.allows_request_encoding(self.encoding)
        )


class PreparedRequest:
    """One rendered request: its payload, exact JSON body and payload headers.

    Ordinary retries send the same bytes. A lazily planned request encodes
    its body on first use off the Event Loop. The prepared request retains
    the JSON bytes for an encoding fallback and the compressed variant for
    retries. An established stream never sends its request again, so the stream owner
    calls :meth:`release` and the payload and bodies need not live as long as
    the stream; reading any of them afterwards is a programming error.
    ``digest`` is the plan's digest of the payload, if it has one; it is small
    and outlives :meth:`release`.
    A pending encoding rejection also outlives the body until the plain reply
    completes.
    """

    __slots__ = (
        "_body",
        "_compressed_bodies",
        "_encoding_rejection",
        "_payload",
        "_released",
        "compression",
        "image_upload",
        "digest",
        "headers",
    )

    def __init__(
        self,
        payload: dict[str, Any],
        body: bytes | None,
        headers: dict[str, str],
        digest: object | None = None,
        compression: RequestBodyCompression | None = None,
    ) -> None:
        self._payload: dict[str, Any] | None = payload
        self._body: bytes | None = body
        self._compressed_bodies: dict[RequestBodyEncoding, bytes] = {}
        self._released = False
        self._encoding_rejection: int | None = None
        self.headers = headers
        self.digest = digest
        self.compression = compression
        self.image_upload: ImageUploadCheck | None = None

    @property
    def payload(self) -> dict[str, Any]:
        if self._payload is None:
            raise RuntimeError("The Provider request was released after it was established")
        return self._payload

    @property
    def body(self) -> bytes:
        """The exact JSON body; a lazily planned request needs :meth:`encode_body` first."""
        if self._released:
            raise RuntimeError("The Provider request was released after it was established")
        if self._body is None:
            raise RuntimeError("The lazily planned Provider request body was not encoded yet")
        return self._body

    async def encode_body(self) -> bytes:
        """Return the exact JSON body, encoding it on the request-body worker on first use."""
        if self._body is None:
            self._body = await _REQUEST_BODY_WORKERS.run(_encode_json_body, self.payload)
        return self._body

    async def compressed_body(self, encoding: RequestBodyEncoding) -> bytes:
        """Compress the exact JSON bytes off the Event Loop once per encoding."""
        compressed = self._compressed_bodies.get(encoding)
        if compressed is None:
            body = await self.encode_body()
            compress = _body_compressor(encoding)
            compressed = await _REQUEST_BODY_WORKERS.run(compress, body)
            self._compressed_bodies[encoding] = compressed
        return compressed

    def confirm_encoding_rejection(self) -> None:
        """Publish the fallback's transport result once the Adapter accepts the reply."""
        status = self._encoding_rejection
        if status is None:
            return
        self._encoding_rejection = None
        compression = self.compression
        assert compression is not None
        if compression.scope.reject_request_encoding(compression.encoding):
            _LOGGER.warning(
                "Provider rejected request encoding (encoding=%s status=%s)",
                compression.encoding,
                status,
            )

    def release(self) -> None:
        """Drop the payload and bodies; the headers stay for diagnostics."""
        self._released = True
        self._payload = None
        self.image_upload = None
        self._body = None
        self._compressed_bodies.clear()


def _gzip_compress(body: bytes) -> bytes:
    return gzip.compress(body, compresslevel=GZIP_BODY_LEVEL, mtime=0)


def _zstd_compress(body: bytes) -> bytes:
    return zstd.compress(body, level=ZSTD_BODY_LEVEL)


def _body_compressor(encoding: RequestBodyEncoding) -> Callable[[bytes], bytes]:
    return _gzip_compress if encoding == "gzip" else _zstd_compress


type PayloadRevision = Callable[[dict[str, Any]], bool]
"""Adjusts a freshly built payload in place and says whether it is worth sending."""


async def estimate_local_request_floor(estimate: Callable[[], int | None]) -> int | None:
    """Count a local Model request on its preparation pool with the caller's input budget."""
    return await _REQUEST_BODY_WORKERS.run(contextvars.copy_context().run, estimate)


async def prepare_request(plan: RequestPlan) -> PreparedRequest:
    """Build, encode, check and digest one request in a single request-body worker hop.

    A ``plan.lazy_body`` request defers encoding unless needed to check its
    size. The build runs in a copy of the caller's context, so a
    scoped Chat input budget decides the same output limit it would on the
    Event Loop. A cancelled caller waits until a started hop settles and sends
    nothing.

    Raises:
        ProviderRequestTooLargeError: the body exceeds ``plan.body_limit``.
        ProviderError: the build or ``plan.payload_headers`` refused the request.
    """
    prepared = await _REQUEST_BODY_WORKERS.run(
        _render_request, contextvars.copy_context(), plan, None
    )
    assert prepared is not None  # only a revision can decline
    return prepared


async def prepare_json_body(
    build_envelope: Callable[[], dict[str, Any]], *, finish_body: Callable[[bytes], bytes]
) -> bytes:
    """Render a JSON body that incorporates a value already in its wire representation.

    The request-body worker renders and serializes the envelope with the same
    encoder as PreparedRequest, then completes the bytes in the same hop.
    """

    def render() -> bytes:
        return finish_body(_encode_json_body(build_envelope()))

    return await _REQUEST_BODY_WORKERS.run(contextvars.copy_context().run, render)


async def revise_request(plan: RequestPlan, revise: PayloadRevision) -> PreparedRequest | None:
    """Rebuild one request with ``revise`` applied, in one hop like :func:`prepare_request`.

    Returns ``None`` when ``revise`` declines the rebuilt payload.
    """
    return await _REQUEST_BODY_WORKERS.run(
        _render_request, contextvars.copy_context(), plan, revise
    )


def _render_request(
    context: contextvars.Context, plan: RequestPlan, revise: PayloadRevision | None
) -> PreparedRequest | None:
    payload = context.run(plan.build)
    if revise is not None and not revise(payload):
        return None
    defer = plan.lazy_body and (
        plan.body_limit is None or _json_size_bound(payload) <= plan.body_limit
    )
    body = None if defer else _encode_json_body(payload)
    overflow = body is not None and plan.body_limit is not None and len(body) > plan.body_limit
    # A lazy request may send a tiny WebSocket continuation. Wait for the
    # selected transport unless even the complete input violates a hard limit.
    if (
        body is not None
        and (overflow or not plan.lazy_body)
        and revise is None
        and plan.image_upload is not None
    ):
        plan.image_upload.check(len(body), payload)
    if overflow and body is not None:
        raise ProviderRequestTooLargeError(len(body), plan.body_limit)
    headers = context.run(plan.payload_headers, payload) if plan.payload_headers is not None else {}
    digest = plan.digest(payload) if plan.digest is not None else None
    compression = plan.compression
    prepared = PreparedRequest(payload, body, headers, digest, compression)
    if plan.lazy_body and revise is None:
        prepared.image_upload = plan.image_upload
    if (
        body is not None
        and not plan.lazy_body
        and revise is None
        and compression is not None
        and compression.eligible(body)
    ):
        prepared._compressed_bodies[compression.encoding] = _body_compressor(compression.encoding)(
            body
        )
    return prepared


# Receives (status_code, error_body, response_headers) for every HTTP >= 400
# establishment response and must raise the appropriate ProviderError
# subclass; it is never expected to return. The adapter owns detail formatting
# and status policy here, so provider-specific shapes survive one shared path.
HttpErrorStatusHandler = Callable[[int, str, httpx.Headers], None]

# Re-labels a transport failure, keeping the shared retryable taxonomy while
# letting an adapter name the likely cause (e.g. "local server not running").
TransportErrorWrapper = Callable[[httpx.TransportError], Exception]


def format_http_error_detail(status_code: int, body: str | None = None) -> str:
    """Return the default wire detail ``"<status> <body>"`` (bare status if empty)."""
    return f"{status_code} {body}".strip() if body else str(status_code)


_ENCODING_REJECTION = re.compile(
    r"content[- _]encoding|unsupported (?:request )?(?:encoding|compression)|"
    r"\b(?:gzip|zstd|decompress\w*|(?:request|body) compression)\b",
    re.IGNORECASE,
)


class _RequestEncodingRejectedError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(status_code)
        self.status_code = status_code


def _check_encoding_rejection(
    compression: RequestBodyCompression | None,
    status_code: int,
    error_body: str,
    headers: httpx.Headers,
) -> None:
    if compression is None:
        return
    hint = compression.retry_uncompressed_header
    # A 415 naming an image format can be repaired by wire learning. Replaying
    # the identical image without HTTP compression only repeats that upload.
    if (
        (
            status_code == 415
            and not rejected_image_media_types(provider_rejection_message(error_body))
        )
        or (status_code in {400, 415} and _ENCODING_REJECTION.search(error_body))
        or (hint is not None and headers.get(hint, "").strip().lower() == "true")
    ):
        raise _RequestEncodingRejectedError(status_code)


def _attempt_body_headers(
    headers: Mapping[str, str], body: bytes, compression: RequestBodyCompression | None
) -> httpx.Headers:
    prepared = json_body_headers(headers)
    if compression is not None:
        prepared["Content-Encoding"] = compression.encoding
        prepared["Content-Length"] = str(len(body))
        if "Transfer-Encoding" in prepared:
            del prepared["Transfer-Encoding"]
    return prepared


def _plain_reply_can_confirm_encoding(reply: httpx.Response | dict[str, Any]) -> bool:
    if isinstance(reply, httpx.Response):
        return reply.is_success
    return (
        reply.get("error") is None
        and reply.get("type") not in ("error", "response.failed")
        and reply.get("status") not in ("failed", "cancelled")
    )


async def _send_request_body[T: httpx.Response | dict[str, Any]](
    request: bytes | PreparedRequest,
    send: Callable[[bytes, RequestBodyCompression | None], Awaitable[T]],
    auth_recovery: OAuthRequestRecovery | None,
) -> T:
    """Send an encoded body, replaying it once as plain JSON if the wire rejects compression."""

    async def attempt(body: bytes, compression: RequestBodyCompression | None) -> T:
        async def retry() -> T:
            return await retry_async(lambda: send(body, compression))

        return await auth_recovery.run(retry) if auth_recovery is not None else await retry()

    if isinstance(request, bytes):
        return await attempt(request, None)

    body = await request.encode_body()
    guard = request.image_upload
    if guard is not None and len(body) > guard.limit:
        await _REQUEST_BODY_WORKERS.run(guard.check, len(body), request.payload)
    compression = request.compression
    if compression is not None and compression.eligible(body):
        encoded = await request.compressed_body(compression.encoding)
        if (
            len(encoded) < len(body)
            and (compression.max_ratio is None or len(body) <= len(encoded) * compression.max_ratio)
            and compression.scope.allows_request_encoding(compression.encoding)
        ):
            try:
                return await attempt(encoded, compression)
            except _RequestEncodingRejectedError as rejected:
                request_attempt_restarted()
                response = await attempt(body, None)
                if _plain_reply_can_confirm_encoding(response):
                    # The Adapter confirms the rejection after the plain reply completes.
                    request._encoding_rejection = rejected.status_code
                return response
    return await attempt(body, None)


def _dispatch_extensions(
    request: bytes | PreparedRequest, body: bytes, compression: RequestBodyCompression | None
) -> dict[str, Any]:
    """Time one HTTP POST through response headers, including pooled transports."""
    observe = request_payload_dispatched(
        transport="http",
        encoding=compression.encoding if compression else "identity",
        json_bytes=len(request.body) if isinstance(request, PreparedRequest) else len(request),
        payload_bytes=len(body),
    )
    if observe is None:
        return {}
    dispatched = perf_counter()
    uploading: float | None = None
    waiting: float | None = None

    async def trace(event: str, info: dict[str, Any]) -> None:
        nonlocal uploading, waiting
        # httpcore also traces proxy CONNECT on this exchange. Keep only the
        # POST phase boundaries, never the request, headers or response data.
        if event in {"http11.send_request_body.started", "http2.send_request_body.started"}:
            if getattr(info.get("request"), "method", None) == b"POST":
                uploading = perf_counter()
                observe("http_prepare_upload", dispatched, uploading)
        elif event in {"http11.send_request_body.complete", "http2.send_request_body.complete"}:
            if uploading is not None:
                waiting = perf_counter()
                observe("http_upload", uploading, waiting)
                uploading = None
        elif (
            event
            in {
                "http11.receive_response_headers.complete",
                "http2.receive_response_headers.complete",
            }
            and waiting is not None
        ):
            observe("http_wait_headers", waiting, perf_counter())
            waiting = None

    return {"trace": trace}


async def connect_streaming_with_retry(
    client: httpx.AsyncClient,
    endpoint_path: str,
    body: bytes | PreparedRequest,
    *,
    build_headers: Callable[[], Awaitable[Mapping[str, str]]],
    handle_error_status: HttpErrorStatusHandler,
    auth_recovery: OAuthRequestRecovery | None = None,
    wrap_transport_error: TransportErrorWrapper = wrap_network_error,
) -> httpx.Response:
    """Establish one streaming POST of encoded JSON ``body``, retrying only the establishment.

    Headers rebuild on every attempt so a token refreshed during a retry
    backoff is re-consulted each time; ``Content-Type`` defaults to JSON. An
    error response is fully read and closed before ``handle_error_status``
    classifies it — this frees the connection for the next attempt.
    Mid-stream failures are out of scope: once this returns the response,
    Chat owns preservation and recovery. Attempts reuse the prepared body,
    with an uncompressed retry on explicit rejection of its encoding.
    """

    async def _connect(
        body_bytes: bytes, compression: RequestBodyCompression | None
    ) -> httpx.Response:
        headers = _attempt_body_headers(await build_headers(), body_bytes, compression)
        request = build_streaming_request(
            client,
            "POST",
            endpoint_path,
            content=body_bytes,
            headers=headers,
        )
        request.extensions.update(_dispatch_extensions(body, body_bytes, compression))
        try:
            response = await client.send(request, stream=True)
        except httpx.TransportError as exc:
            raise wrap_transport_error(exc) from transport_error_cause(exc)

        if auth_recovery is not None:
            auth_recovery.record_response(response.status_code, headers)
        if response.status_code >= 400:
            try:
                try:
                    error_body = (await response.aread()).decode("utf-8", errors="replace")
                finally:
                    await response.aclose()
            except httpx.TransportError as exc:
                raise wrap_transport_error(exc) from transport_error_cause(exc)
            if auth_recovery is not None:
                auth_recovery.record_response(response.status_code, headers, error_body)
            _check_encoding_rejection(
                compression, response.status_code, error_body, response.headers
            )
            handle_error_status(response.status_code, error_body, response.headers)
            # handle_error_status always raises for >= 400; unreachable but
            # satisfies type checkers.
            raise ProviderError(f"Provider error: {response.status_code}", retryable=False)
        return response

    return await _send_request_body(body, _connect, auth_recovery)


async def post_json_with_retry(
    client: httpx.AsyncClient,
    endpoint_path: str,
    body: bytes | PreparedRequest,
    *,
    build_headers: Callable[[], Awaitable[Mapping[str, str]]],
    handle_error_status: HttpErrorStatusHandler,
    provider_context: str,
    auth_recovery: OAuthRequestRecovery | None = None,
    wrap_transport_error: TransportErrorWrapper = wrap_network_error,
) -> dict[str, Any]:
    """POST one encoded JSON ``body`` and decode the object reply under shared retry.

    ``Content-Type`` defaults to JSON and attempts reuse the prepared body,
    with an uncompressed retry on explicit rejection of its encoding.
    Non-streaming responses arrive fully buffered, so the error hook receives
    ``response.text`` as the body. ``provider_context`` names the provider in
    malformed-body errors (e.g. ``"OpenAI provider"``).
    """

    async def _do_request(
        body_bytes: bytes, compression: RequestBodyCompression | None
    ) -> dict[str, Any]:
        headers = _attempt_body_headers(await build_headers(), body_bytes, compression)
        extensions = _dispatch_extensions(body, body_bytes, compression)
        try:
            response = await client.post(
                endpoint_path, content=body_bytes, headers=headers, extensions=extensions
            )
        except httpx.TransportError as exc:
            raise wrap_transport_error(exc) from transport_error_cause(exc)

        if auth_recovery is not None:
            auth_recovery.record_response(
                response.status_code, headers, response.text if response.status_code >= 400 else ""
            )
        if response.status_code >= 400:
            error_body = response.text
            _check_encoding_rejection(
                compression, response.status_code, error_body, response.headers
            )
            handle_error_status(response.status_code, error_body, response.headers)
            raise ProviderError(f"Provider error: {response.status_code}", retryable=False)
        return decode_response_json(response, provider_context)

    return await _send_request_body(body, _do_request, auth_recovery)


# SSE (WHATWG HTML event-stream grammar) and NDJSON end lines only with CRLF,
# LF, or CR. ``str.splitlines`` and httpx's ``aiter_lines`` additionally split
# on U+000B/U+000C/U+001C-U+001E/U+0085/U+2028/U+2029, which JSON permits
# unescaped inside strings, so they would cut one valid data line in two.
_STREAM_LINE_BREAK = re.compile(r"\r\n|\r|\n")


class _StreamLineDecoder:
    """Incrementally split decoded text at CR, LF, and CRLF only.

    A CR ending one chunk terminates its line immediately; a LF beginning the
    next chunk is then the second half of that CRLF, not an extra empty line.
    Like ``str.splitlines``, a final terminator yields no trailing empty line.
    """

    def __init__(self) -> None:
        self._partial: list[str] = []
        self._pending_crlf = False

    def decode(self, text: str) -> list[str]:
        if not text:
            return []
        if self._pending_crlf and text.startswith("\n"):
            text = text[1:]
        self._pending_crlf = False
        if not text:
            return []
        self._pending_crlf = text.endswith("\r")
        parts = _STREAM_LINE_BREAK.split(text) if "\r" in text else text.split("\n")
        if len(parts) == 1:
            self._partial.append(parts[0])
            return []
        if self._partial:
            self._partial.append(parts[0])
            parts[0] = "".join(self._partial)
        self._partial = [parts[-1]] if parts[-1] else []
        parts.pop()
        return parts

    def flush(self) -> list[str]:
        remainder = "".join(self._partial)
        self._partial = []
        self._pending_crlf = False
        return [remainder] if remainder else []


def split_stream_lines(text: str) -> list[str]:
    """Split complete stream text at CR, LF, and CRLF only (see ``iter_stream_lines``)."""

    decoder = _StreamLineDecoder()
    return [*decoder.decode(text), *decoder.flush()]


async def iter_stream_lines(response: httpx.Response) -> AsyncIterator[str]:
    """Yield the lines of a streamed UTF-8 SSE or NDJSON response body.

    Every Provider stream reads lines through this iterator rather than
    ``httpx.Response.aiter_lines()``: it decodes UTF-8 incrementally across
    chunk boundaries and splits only at CR, LF, or CRLF (including a CRLF split
    across chunks), so Unicode line separators inside JSON strings remain part
    of their data line.
    """

    # A stream may start with a UTF-8 BOM split over several transport chunks.
    text_decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
    line_decoder = _StreamLineDecoder()
    async for chunk in response.aiter_bytes():
        stream_packet_received()
        for line in line_decoder.decode(text_decoder.decode(chunk)):
            yield line
    for line in line_decoder.decode(text_decoder.decode(b"", final=True)):
        yield line
    for line in line_decoder.flush():
        yield line


_SSE_NON_SPACE = re.compile(r"[^ ]")


def _sse_value(line: str, start: int) -> str:
    """Skip ASCII spaces after the colon before slicing a potentially large value."""
    first = _SSE_NON_SPACE.search(line, start)
    return line[first.start() :] if first else ""


async def iter_sse_events(response: httpx.Response) -> AsyncIterator[SSEEvent]:
    """Yield framed Server-Sent Event data payloads and transport comments.

    SSE events may contain multiple ``data:`` lines. The shared line iterator
    yields individual lines, so adapters should consume framed events instead
    of parsing every line as complete JSON. Comments are yielded immediately
    without disturbing an in-progress multi-line data event; an Adapter may
    translate them into a Provider heartbeat when the concrete wire uses
    comments as keepalives.
    """
    data_parts: list[str] = []
    async for line in iter_stream_lines(response):
        if line == "":
            if data_parts:
                yield SSEEvent(data="\n".join(data_parts))
                data_parts = []
            continue
        if line.startswith(":"):
            yield SSEEvent(comment=_sse_value(line, 1))
            continue
        if line.startswith("data:"):
            data_parts.append(_sse_value(line, len("data:")))

    if data_parts:
        yield SSEEvent(data="\n".join(data_parts))


async def iter_sse_data(response: httpx.Response) -> AsyncIterator[str]:
    """Yield complete SSE data payloads while ignoring transport comments."""

    async for event in iter_sse_events(response):
        if event.data is not None:
            yield event.data


def parse_sse_json_data(data: str, *, context: str) -> Any:
    """Parse one SSE data payload and classify malformed JSON as provider error."""
    try:
        return json.loads(data)
    except (ValueError, RecursionError) as exc:
        detail = exc.msg if isinstance(exc, json.JSONDecodeError) else "decoder limit exceeded"
        raise ProviderError(
            f"{context} sent malformed JSON in stream: {detail}",
            retryable=False,
        ) from exc


def decode_response_json(response: httpx.Response, context: str) -> dict[str, Any]:
    """Decode a 2xx response body to JSON or raise a non-retryable ProviderError.

    Used by non-streaming request paths in provider adapters to assert the
    response body is a JSON object. Mirrors :func:`parse_sse_json_data` for the
    streaming path: malformed JSON and non-object payloads both surface as
    non-retryable ``ProviderError`` (the caller's classify step already
    filtered the HTTP status).
    """
    try:
        decoded = response.json()
    except (ValueError, RecursionError) as exc:
        raise ProviderError(
            f"{context} sent malformed JSON in response: {exc}",
            retryable=False,
        ) from exc
    if not isinstance(decoded, dict):
        raise ProviderError(
            f"{context} sent non-object JSON in response",
            retryable=False,
        )
    return decoded
