"""Public Provider HTTP plumbing for Adapters, task clients and catalog discovery.

Owns request preparation, shared client/transport construction, SSE framing,
HTTP error classification and retries. Consumers use these operations instead
of reproducing Provider transport policy; wire-specific codecs stay with their
Adapters.
"""

from __future__ import annotations

import contextvars
import gzip
import math
from collections.abc import Callable, Mapping
from compression import zstd
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import httpx

from core.providers._http_client import (
    PROVIDER_NON_STREAMING_READ_TIMEOUT_SECONDS as PROVIDER_NON_STREAMING_READ_TIMEOUT_SECONDS,
)
from core.providers._http_client import build_async_client as build_async_client
from core.providers._http_client import build_streaming_request as build_streaming_request
from core.providers._http_client import classify_http_status as classify_http_status
from core.providers._http_client import is_network_host as is_network_host
from core.providers._http_client import provider_chat_timeout as provider_chat_timeout
from core.providers._http_client import provider_streaming_timeout as provider_streaming_timeout
from core.providers._http_client import raise_stream_read_error as raise_stream_read_error
from core.providers._http_client import transport_error_cause as transport_error_cause
from core.providers._http_client import transport_error_detail as transport_error_detail
from core.providers._http_client import wrap_network_error as wrap_network_error
from core.providers._http_dispatch import HttpErrorStatusHandler as HttpErrorStatusHandler
from core.providers._http_dispatch import TransportErrorWrapper as TransportErrorWrapper
from core.providers._http_dispatch import (
    connect_streaming_with_retry as connect_streaming_with_retry,
)
from core.providers._http_dispatch import format_http_error_detail as format_http_error_detail
from core.providers._http_dispatch import json_body_headers as json_body_headers
from core.providers._http_dispatch import post_json_with_retry as post_json_with_retry
from core.providers._http_pool import (
    ProviderHTTPTransports as ProviderHTTPTransports,
)
from core.providers._http_pool import (
    ProviderHTTPTransportScope as ProviderHTTPTransportScope,
)
from core.providers._http_stream import SSEEvent as SSEEvent
from core.providers._http_stream import decode_response_json as decode_response_json
from core.providers._http_stream import iter_sse_data as iter_sse_data
from core.providers._http_stream import iter_sse_events as iter_sse_events
from core.providers._http_stream import iter_stream_lines as iter_stream_lines
from core.providers._http_stream import parse_sse_json_data as parse_sse_json_data
from core.providers._http_stream import split_stream_lines as split_stream_lines
from core.providers.errors import (
    ProviderRequestTooLargeError,
)
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    pass

_LOGGER = get_logger("providers.http")


# Payload builds and their JSON bodies grow with the Session. Keep them off the
# Event Loop, bounded, and apart from Chat transforms and the loop's default
# executor. Threads start only on the first request.
_REQUEST_BODY_WORKERS = BoundedWorkerPool(name="provider-request-body", max_workers=2)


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

    async def _http_body(self) -> bytes:
        """Check deferred image uploads when sending a full request over HTTP."""
        body = await self.encode_body()
        guard = self.image_upload
        if guard is not None and len(body) > guard.limit:
            await _REQUEST_BODY_WORKERS.run(guard.check, len(body), self.payload)
        return body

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
