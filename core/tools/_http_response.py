"""Read streamed public HTTP headers and decode response bodies."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import override

from core.tools._web_fetch_budget import long_retry


@dataclass(frozen=True)
class PublicResponse:
    """Normalized outcome of a single GET, decoupled from the HTTP library.

    Header keys are lower-cased so lookups (``content-type``, ``location``) are
    case-insensitive. ``content`` holds the raw response bytes (needed to sniff
    and store images); ``text`` is the decoded body used for the text paths.
    """

    status_code: int
    headers: dict[str, str]
    text: str
    url: str
    content: bytes = b""
    attempts: int = 1
    retry_after: float | None = None


def _size_label(max_bytes: int) -> str:
    megabytes, remainder = divmod(max_bytes, 1024 * 1024)
    return f"{megabytes} MB" if megabytes and not remainder else f"{max_bytes:,} bytes"


class _ResponseHeaders:
    """Observe Retry-After even when the server stalls before the first body byte.

    curl_cffi only exposes a streamed response at that byte or at EOF. Installing
    HEADERFUNCTION replaces its header buffer, so keep the final block for the
    usual header decoding. The session's cookie jar is still managed by curl.
    """

    def __init__(self) -> None:
        self._status = 0
        self._lines: list[bytes] = []
        self.headers: dict[str, str] | None = None
        self.refusal: PublicResponse | None = None

    def receive(self, line: bytes) -> int:
        if line.startswith(b"HTTP/"):
            parts = line.split(maxsplit=2)
            self._status = (
                int(parts[1]) if len(parts) > 1 and parts[1].isdigit() and len(parts[1]) == 3 else 0
            )
            self._lines.clear()
        elif self._status >= 200 and self.headers is None:
            if not line.strip():
                from curl_cffi.curl import CURL_WRITEFUNC_ERROR
                from curl_cffi.requests.headers import Headers

                self.headers = {
                    name.lower(): value or "" for name, value in Headers(self._lines).items()
                }
                delay = long_retry(self._status, self.headers)
                if delay is not None:
                    self.refusal = PublicResponse(
                        self._status, self.headers, "", "", retry_after=delay
                    )
                    return CURL_WRITEFUNC_ERROR
            elif line.startswith((b" ", b"\t")) and self._lines:
                self._lines[-1] += line.rstrip()
            elif b":" in line:
                self._lines.append(line.rstrip())
        return len(line)


_BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
_HEADER_CHARSET = re.compile(r"""(?:^|;)\s*charset\s*=\s*["']?\s*([^"';\s]+)""", re.I)
_XML_ENCODING = re.compile(rb"""<\?xml(?=\s)[^>]*?\sencoding\s*=\s*["']([\w.:-]+)""")
# Text codecs that are no charset of a page, as browsers ignore them: they fail
# on ordinary bytes (``idna``, ``undefined``), rewrite them (the escape codecs,
# ``punycode``, ``utf-7``) or depend on the host (``mbcs``, ``oem``).
_NOT_CHARSETS = frozenset(
    {
        "idna",
        "undefined",
        "unicode-escape",
        "raw-unicode-escape",
        "punycode",
        "utf-7",
        "mbcs",
        "oem",
    }
)


class _MetaCharset(HTMLParser):
    """Read actual charset declarations from a bounded, ASCII-compatible prefix."""

    codec: str | None = None
    _templates = 0

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "template" and self._templates:
            self._templates -= 1

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template":
            self._templates += 1
        if tag != "meta" or self.codec is not None or self._templates:
            return
        # HTML keeps the first instance of a duplicate attribute.
        attributes = dict(reversed(attrs))
        label = attributes.get("charset")
        if label is None and (attributes.get("http-equiv") or "").lower() == "content-type":
            match = _HEADER_CHARSET.search(attributes.get("content") or "")
            label = match[1] if match else None
        if label and label.isascii():
            self.codec = _codec(label.strip(), in_body=True)


def _decoded(content: bytes, content_type: str) -> str:
    """Decode a response body the way a browser would.

    A byte order mark wins, then the charset of the Content-Type header, then for
    markup a charset declared in its first 4 KB (XML declaration, ``<meta>``),
    then UTF-8 if the bytes are valid UTF-8, else Windows-1252. Pages without a
    header charset that declare Latin-1 in a ``<meta>`` (German law portals, for
    example) otherwise lose every umlaut to U+FFFD.
    """
    for mark, marked in _BYTE_ORDER_MARKS:
        if content.startswith(mark):
            return content.decode(marked, errors="replace")
    declared = _HEADER_CHARSET.search(content_type)
    codec = _codec(declared[1], in_body=False) if declared else None
    media_type = content_type.split(";", 1)[0].strip().lower()
    head = content[:4096].lstrip()
    if codec is None and ("html" in media_type or "xml" in media_type or head[:1] == b"<"):
        if found := _XML_ENCODING.match(head):
            codec = _codec(found[1].decode("ascii"), in_body=True)
        elif b"<meta" in head.lower():
            parser = _MetaCharset()
            parser.feed(head.decode("latin1"))
            codec = parser.codec
    if codec is not None:
        return content.decode(codec, errors="replace")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


def _codec(label: str, *, in_body: bool) -> str | None:
    """Return the Python codec for a charset label, as browsers read the label."""
    try:
        name = codecs.lookup(label).name
        b"".decode(name)  # refuses codecs that do not decode text, such as base64
    except LookupError, ValueError:
        return None
    if name in _NOT_CHARSETS:
        return None
    if name in {"iso8859-1", "ascii"}:
        # Browsers decode both labels as Windows-1252, which pages labelled
        # Latin-1 use for characters such as the euro sign and typographic quotes.
        return "cp1252"
    if in_body and name.startswith(("utf-16", "utf-32")):
        # A page that could declare this in readable ASCII is not UTF-16 or UTF-32.
        return "utf-8"
    return name


def _declared_response_size(headers: dict[str, str]) -> int | None:
    """Return a valid declared body size, when the server sent one."""
    value = headers.get("content-length")
    if value is None:
        return None
    try:
        size = int(value)
    except ValueError:
        return None
    return size if size >= 0 else None
