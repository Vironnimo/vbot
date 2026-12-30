"""Decode Provider response bodies, including incremental SSE and NDJSON framing."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from core.providers.errors import (
    ProviderError,
)
from core.utils.retry import (
    stream_packet_received,
)


@dataclass(frozen=True)
class SSEEvent:
    """One framed SSE data payload or transport comment."""

    data: str | None = None
    comment: str | None = None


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
    try:
        async for chunk in response.aiter_bytes():
            stream_packet_received()
            for line in line_decoder.decode(text_decoder.decode(chunk)):
                yield line
    except httpx.DecodingError as exc:
        raise ProviderError("Could not decode the provider response", retryable=False) from exc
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
