"""Establish buffered and streaming requests, retrying only before output."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from time import perf_counter
from typing import TYPE_CHECKING, Any, Never

import httpx

from core.providers._http_client import (
    build_streaming_request,
    transport_error_cause,
    wrap_network_error,
)
from core.providers._http_stream import decode_response_json
from core.providers.errors import (
    ProviderError,
    provider_rejection_message,
    rejected_image_media_types,
)
from core.utils.retry import (
    request_attempt_restarted,
    request_payload_dispatched,
    retry_async,
)

if TYPE_CHECKING:
    from core.providers.http import PreparedRequest, RequestBodyCompression
    from core.providers.token_getter import OAuthRequestRecovery


def json_body_headers(headers: Mapping[str, str]) -> httpx.Headers:
    """Return one attempt's headers for an encoded JSON body.

    ``Content-Type`` defaults to JSON, as httpx's ``json=`` would set it; an
    explicit value in any letter case wins.
    """
    prepared = httpx.Headers(headers)
    prepared.setdefault("Content-Type", "application/json")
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


def _raise_status(
    response: httpx.Response,
    error_body: str,
    compression: RequestBodyCompression | None,
    handle_error_status: HttpErrorStatusHandler,
) -> Never:
    _check_encoding_rejection(compression, response.status_code, error_body, response.headers)
    handle_error_status(response.status_code, error_body, response.headers)
    # An Adapter's error handler must raise for HTTP errors.
    raise ProviderError(f"Provider error: {response.status_code}", retryable=False)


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
        async def dispatch() -> T:
            try:
                return await send(body, compression)
            except httpx.DecodingError as exc:
                raise ProviderError(
                    "Could not decode the provider response", retryable=False
                ) from exc

        async def retry() -> T:
            return await retry_async(dispatch)

        return await auth_recovery.run(retry) if auth_recovery is not None else await retry()

    if isinstance(request, bytes):
        return await attempt(request, None)

    body = await request._http_body()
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


async def _require_complete_response(response: httpx.Response) -> None:
    # The Adapter has classified HTTP errors. A redirect body or an unsolicited
    # byte range can still look like a whole answer, even a complete SSE event.
    if response.is_success and response.status_code != 206:
        return
    await response.aclose()
    error = ProviderError(
        f"Unexpected provider HTTP status {response.status_code}", retryable=False
    )
    error.status_code = response.status_code
    raise error


def _dispatch_extensions(
    request: bytes | PreparedRequest, body: bytes, compression: RequestBodyCompression | None
) -> dict[str, Any]:
    """Time one HTTP POST through response headers, including pooled transports."""
    observe = request_payload_dispatched(
        transport="http",
        encoding=compression.encoding if compression else "identity",
        json_bytes=len(request) if isinstance(request, bytes) else len(request.body),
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
            response = await client.send(request, stream=True, follow_redirects=False)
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
            _raise_status(response, error_body, compression, handle_error_status)
        await _require_complete_response(response)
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
                endpoint_path,
                content=body_bytes,
                headers=headers,
                extensions=extensions,
                follow_redirects=False,
            )
        except httpx.TransportError as exc:
            raise wrap_transport_error(exc) from transport_error_cause(exc)

        if auth_recovery is not None:
            auth_recovery.record_response(
                response.status_code, headers, response.text if response.status_code >= 400 else ""
            )
        if response.status_code >= 400:
            _raise_status(response, response.text, compression, handle_error_status)
        await _require_complete_response(response)
        return decode_response_json(response, provider_context)

    return await _send_request_body(body, _do_request, auth_recovery)
