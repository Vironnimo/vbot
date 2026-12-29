"""Negotiate and compress HTTP response representations at the server edge."""

from __future__ import annotations

import re
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Mapping
from compression import zstd
from dataclasses import dataclass
from typing import Literal

from core.utils.workers import BoundedWorkerPool
from server._http_dependencies import Request, Response

type ContentCoding = Literal["gzip", "zstd"]

_GZIP_LEVEL = 6
_ZSTD_LEVEL = 3
_MINIMUM_SIZE = 2048
_WORKER_THRESHOLD = 16 * 1024
_WORKERS = BoundedWorkerPool(name="http-compression", max_workers=2)
_QUALITY = re.compile(r"(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)", re.ASCII)
_QUOTED_VALUE = re.compile(r'"(?:[^"\\]|\\.)*"?')


@dataclass(frozen=True)
class EncodingPreference:
    coding: ContentCoding | None
    accepts_identity: bool

    def for_size(self, size: int) -> ContentCoding | None:
        return self.coding if size >= _MINIMUM_SIZE or not self.accepts_identity else None


_IDENTITY = EncodingPreference(None, True)


def accepts_ndjson(request: Request) -> bool:
    """Progress streams require an explicit, nonzero opt-in, even with a wildcard."""
    for field in request.headers.getlist("accept"):
        # Quoted parameter values can contain both separators, even an
        # apparent ";q=0". Leave quotes so a quoted quality stays invalid.
        for entry in _QUOTED_VALUE.sub('""', field.lower()).split(","):
            media_type, *parameters = entry.split(";")
            if media_type.strip() != "application/x-ndjson":
                continue
            for parameter in parameters:
                key, _, value = parameter.partition("=")
                if key.strip() == "q":
                    value = value.strip()
                    if not _QUALITY.fullmatch(value) or float(value) == 0:
                        break
            else:
                return True
    return False


def negotiate_encoding(
    request: Request, available: tuple[ContentCoding, ...] = ("gzip", "zstd")
) -> EncodingPreference | None:
    """Return the best offered representation, or None when all are refused."""
    if request.method in {"GET", "HEAD"} and "range" in request.headers:
        available = ()  # Byte ranges address the unencoded representation.

    weights: dict[str, float] = {}
    for field in request.headers.getlist("accept-encoding"):
        for entry in field.lower().split(","):
            name, separator, parameter = entry.partition(";")
            name = name.strip()
            if name not in {"gzip", "zstd", "identity", "*"}:
                continue
            quality = 1.0
            if separator:
                key, _, value = parameter.partition("=")
                value = value.strip()
                quality = float(value) if key.strip() == "q" and _QUALITY.fullmatch(value) else 0.0
            weights[name] = quality

    wildcard = weights.get("*", 0.0)
    accepts_identity = weights.get("identity", weights.get("*", 1.0)) > 0
    if not available:
        return _IDENTITY if accepts_identity else None
    # Prefer fast zstd on an explicit tie. For a wildcard only, gzip is the default.
    coding = max(
        available,
        key=lambda kind: (weights.get(kind, wildcard), kind == "zstd" and "zstd" in weights),
    )
    quality = weights.get(coding, wildcard)
    if quality > 0 and quality >= weights.get("identity", 0.0):
        return EncodingPreference(coding, accepts_identity)
    return _IDENTITY if accepts_identity else None


def encoding_refused(headers: Mapping[str, str] | None = None) -> Response:
    response = Response(status_code=406, headers=headers)
    response.headers.add_vary_header("Accept-Encoding")
    return response


def _compress(coding: ContentCoding, body: bytes) -> bytes:
    if coding == "gzip":
        return zlib.compress(body, level=_GZIP_LEVEL, wbits=31)
    return zstd.compress(body, level=_ZSTD_LEVEL)


def encode_body(body: bytes, encoding: EncodingPreference) -> tuple[bytes, ContentCoding | None]:
    coding = encoding.for_size(len(body))
    if coding is not None:
        compressed = _compress(coding, body)
        if len(compressed) < len(body) or not encoding.accepts_identity:
            return compressed, coding
    return body, None


def build_encoded_response(
    body: bytes,
    content_coding: ContentCoding | None,
    *,
    media_type: str,
    headers: Mapping[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    response = Response(body, media_type=media_type, status_code=status_code, headers=headers)
    response.headers.add_vary_header("Accept-Encoding")
    if content_coding is not None:
        response.headers["Content-Encoding"] = content_coding
    return response


async def encoded_response(
    body: bytes,
    *,
    encoding: EncodingPreference,
    media_type: str,
    headers: Mapping[str, str] | None = None,
    status_code: int = 200,
    workers: BoundedWorkerPool = _WORKERS,
) -> Response:
    if len(body) >= _WORKER_THRESHOLD and encoding.for_size(len(body)) is not None:
        body, content_coding = await workers.run(encode_body, body, encoding)
    else:
        body, content_coding = encode_body(body, encoding)
    return build_encoded_response(
        body, content_coding, media_type=media_type, headers=headers, status_code=status_code
    )


async def encoded_chunks(
    coding: ContentCoding, chunks: AsyncIterable[bytes]
) -> AsyncIterator[bytes]:
    """Compress one file incrementally, retaining one worker slot only per block."""
    compressor = (
        zlib.compressobj(level=_GZIP_LEVEL, wbits=31)
        if coding == "gzip"
        else zstd.ZstdCompressor(level=_ZSTD_LEVEL)
    )
    async for chunk in chunks:
        encoded = await _WORKERS.run(compressor.compress, chunk)
        if encoded:
            yield encoded
    yield await _WORKERS.run(compressor.flush)
