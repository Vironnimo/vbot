"""Provider HTTP clients, debug capture and network error classification."""

from __future__ import annotations

import ipaddress
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Never, override

import httpx

from core.providers._http_pool import (
    ProviderHTTPTransportScope,
    standalone_transport,
)
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderRequestTooLargeError,
    ProviderTimeoutError,
    http_request_rejection,
)
from core.utils.http_status import (
    is_retryable_status,
    parse_rate_limit_retry_after,
    parse_retry_after,
)
from core.utils.ipv4 import parse_ipv4
from core.utils.tls import shared_ssl_context

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder

# Auth-related HTTP status codes — not retryable.
_AUTH_ERROR_STATUS_CODES: frozenset[int] = frozenset({401, 403})
_PROVIDER_HTTP_TIMEOUT_SECONDS = 60.0
PROVIDER_NON_STREAMING_READ_TIMEOUT_SECONDS = 180.0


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
    if status_code >= 400:
        # Construct in a separate frame. A local reference here would link
        # the exception to its own traceback and retain the entire request.
        raise _http_status_error(
            status_code,
            idempotent=idempotent,
            extra_retryable=extra_retryable,
            detail=detail or str(status_code),
            response_headers=response_headers,
        )


def _http_status_error(
    status_code: int,
    *,
    idempotent: bool,
    extra_retryable: set[int] | None,
    detail: str,
    response_headers: httpx.Headers | None,
) -> ProviderError:
    if status_code in _AUTH_ERROR_STATUS_CODES:
        auth_error = ProviderAuthError(f"Authentication error: {detail}")
        auth_error.status_code = status_code
        return auth_error

    if status_code == 413:
        too_large = ProviderRequestTooLargeError(detail=detail)
        too_large.status_code = status_code
        return too_large

    if status_code in {400, 422}:
        rejection = http_request_rejection(detail)
        if rejection is not None:
            rejection.status_code = status_code
            return rejection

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
        return rate_limit_error
    retryable = is_retryable_status(
        status_code,
        idempotent=idempotent,
        extra=extra_retryable,
    )
    provider_error = ProviderError(f"Provider error: {detail}", retryable=retryable)
    provider_error.status_code = status_code
    if retryable:
        provider_error.retry_after = retry_after
    return provider_error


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
