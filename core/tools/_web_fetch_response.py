"""Convert downloaded bodies into Tool Results and combine multi-page reads."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlparse

from core.attachments import (
    AttachmentError,
    AttachmentTooLargeError,
    AttachmentTypeNotAllowedError,
    sniff_media_type,
)
from core.tools._public_http import PublicResponse, failure_url
from core.tools._web_fetch_request import WebFetchOutput
from core.tools._web_fetch_services import clean_service_text
from core.tools._web_fetch_walls import (
    WALL_GUIDANCE,
    bot_wall,
    client_redirect,
    firewall_block,
    is_script_shell,
)
from core.tools.read_extract import (
    ExtractionError,
    ExtractionLimitExceededError,
    detect_extractable_document,
    extract_document_text,
    unreadable_document_problem,
)
from core.tools.read_extract import _looks_binary as looks_binary
from core.tools.tools import JsonObject, read_media_artifact, tool_failure, tool_success

# A tag, comment or doctype: what a body labelled HTML must show to be read as HTML.
_MARKUP = re.compile(r"<(?:!doctype|!--|/?[a-z][a-z0-9-]*(?:\s[^<>]*)?/?>)", re.I)


def _response_media_type(headers: dict[str, str]) -> str:
    """Return the lower-cased content-type without parameters (charset, boundary)."""
    return headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _filename_from_url(url: str) -> str:
    """Derive a display filename from a URL's last path segment.

    Used only to name the stored attachment or notice; the image media type comes
    from the magic-byte sniff of the bytes, not this name, so a missing or
    query-decorated extension is harmless.
    """
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1]).strip()
    return name or "download"


def is_html_page(media_type: str, body: str) -> bool:
    """Whether a fetched text body is an HTML page, read through its extracted text.

    A server can label data such as CSV text/html; without any markup near the
    start it reads as plain text, which keeps its tabs and line breaks.
    """
    return ("html" in media_type and bool(_MARKUP.search(body[:4096]))) or bool(
        media_type in {"", "text/plain", "application/octet-stream"}
        and re.match(
            r"(?:(?:<!--[\s\S]*?-->|<\?xml[^>]*\?>)\s*)*"
            r"<(?:!doctype\s+html|html|head|title|body|article|main|div|p|h[1-6]"
            r"|nav|section|table|ul|ol|script|meta)(?:\s|>)",
            body[:4096].lstrip("\ufeff \t\r\n"),
            re.I,
        )
    )


def is_textual_content_type(media_type: str) -> bool:
    """Return whether a content-type denotes text that should be returned as-is.

    Guards genuinely textual responses (HTML, JSON, XML, plain text, source) from
    the binary notice even when their bytes are not UTF-8 (a legacy charset), since
    the server labelled them text.
    """
    return (
        media_type.startswith("text/")
        or "html" in media_type
        or "json" in media_type
        or "xml" in media_type
        or "javascript" in media_type
    )


def _is_binary_payload(media_type: str, sniffed: str, raw: bytes) -> bool:
    """Decide whether a non-image response is binary (→ notice) or text (→ returned).

    A textual content-type always wins. Otherwise anything the magic-byte sniff
    does not classify as text — audio, video, PDF, archives, executables — is
    binary, as is any payload carrying a NUL in its leading bytes.
    """
    if is_textual_content_type(media_type):
        return False
    if not sniffed.startswith("text/"):
        return True
    return looks_binary(raw)


def _fetch_image_result(attachment_store: Any, url: str, raw: bytes) -> JsonObject:
    """Store a fetched image and expose it as rich Tool Result content."""
    if attachment_store is None:
        return tool_failure(
            "attachment_error",
            f"The image at {url} could not be returned because image storage is unavailable. "
            "Use another source or ask the user to attach the image.",
            retryable=False,
        )
    try:
        record = attachment_store.store(_filename_from_url(url), raw)
    except AttachmentTooLargeError as error:
        return tool_failure(
            "attachment_error", f"{error}. Use a smaller version of the image.", retryable=False
        )
    except AttachmentTypeNotAllowedError as error:
        return tool_failure(
            "attachment_error", f"{error}. Use an image in an allowed format.", retryable=False
        )
    except AttachmentError:
        return tool_failure(
            "attachment_error",
            f"The image at {url} could not be saved. Check available disk space and "
            "write access to attachment storage before retrying.",
            retryable=False,
        )

    return tool_success(
        {"content": (f"Fetched image {record.filename} ({record.media_type}) from {url}.")},
        artifacts=[
            read_media_artifact(
                attachment_id=record.id,
                filename=record.filename,
                media_type=record.media_type,
            )
        ],
    )


def _binary_notice(url: str, media_type: str, size_bytes: int) -> JsonObject:
    """Return a short notice for binary content instead of decoding it to garbage."""
    label = media_type or "application/octet-stream"
    return tool_success(
        {
            "content": (
                f"[Binary content at {url} ({label}, {size_bytes:,} bytes). "
                "It contains non-text (binary) data and is not shown as text.]"
            )
        }
    )


def _fetch_document_result(
    url: str, media_type: str, sniffed: str, data: bytes, *, programmatic: bool
) -> JsonObject | None:
    """Render a fetched PDF/Office/notebook as text, or ``None`` to fall through.

    ``None`` means the payload is not an extractable document, or is text that
    only carries a document's name — the caller then returns it as text. A binary
    payload whose text cannot be extracted fails. An empty extraction (e.g. a
    scanned PDF with no text layer) becomes an explicit note. Text then follows
    saved-page sizing and paging.
    """
    kind = detect_extractable_document(_filename_from_url(url), sniffed)
    if kind is None:
        return None
    try:
        document = extract_document_text(data, kind)
    except ExtractionLimitExceededError as error:
        return tool_failure(
            "document_too_large",
            f"Could not read {failure_url(url)} because the {error}. Try another source.",
            retryable=False,
        )
    except ExtractionError as error:
        if not _is_binary_payload(media_type, sniffed, data):
            return None
        return tool_failure(
            "document_unreadable",
            f"The text of {failure_url(url)} cannot be extracted. "
            f"{unreadable_document_problem(kind, error, len(data))} Try another source.",
            retryable=False,
        )

    # A trailing tab can be an empty spreadsheet cell.
    content = document.text if programmatic else document.text.strip()
    result: JsonObject = {"content": content, "url": url, "source": "document"}
    if document.warning:
        result["warnings"] = [document.warning]
    return tool_success(result)


def _redirect_stub_message(url: str, target: str) -> str:
    return f"{url} returned a redirect page. Fetch {target} to read the destination."


def _shape_success(
    attachment_store: Any,
    result: PublicResponse,
    *,
    output_mode: WebFetchOutput,
    programmatic: bool,
) -> JsonObject:
    """Turn a successful fetch into an image / binary-notice / text envelope."""
    media_type = _response_media_type(result.headers)
    # Derive the filename from the final URL (after redirects) so
    # extension-based detection (.ipynb, legacy .doc/.xls) works when the
    # start URL was extensionless but the redirect target was not.
    final_url = result.url
    sniffed = sniff_media_type(result.content, _filename_from_url(final_url))

    # Images are shown to the model regardless of the HTML output mode; there is no
    # textual "raw" form of an image.
    if sniffed.startswith("image/"):
        return _fetch_image_result(attachment_store, final_url, result.content)

    # A PDF/Word/Excel document becomes readable text instead of a binary notice.
    # Detection is by sniffed type first (a fetched URL often has no usable
    # extension); a malformed binary document fails.
    document = _fetch_document_result(
        final_url, media_type, sniffed, result.content, programmatic=programmatic
    )
    if document is not None:
        return document

    # Binary payloads (executable, archive, media) would decode to mojibake;
    # a short notice — also regardless of the HTML output mode — replaces the garbage.
    if _is_binary_payload(media_type, sniffed, result.content):
        return _binary_notice(final_url, sniffed, len(result.content))

    raw_body = result.text
    if output_mode == "raw" or not is_html_page(media_type, raw_body):
        if not raw_body.strip():
            return tool_failure(
                "no_content",
                f"{final_url} returned an empty response. Try another source.",
                retryable=False,
            )
        body = (
            raw_body
            if output_mode == "raw"
            else clean_service_text(
                raw_body,
                include_links=not (output_mode == "text" and "markdown" in media_type),
                programmatic=programmatic,
            )
        )
        if output_mode != "raw" and (target := client_redirect(final_url, raw_body)):
            return tool_failure(
                "no_content", _redirect_stub_message(final_url, target), retryable=False
            )
        return tool_success(
            {
                "content": body,
                "url": final_url,
                "source": "direct-markdown" if "markdown" in media_type else "direct",
            }
        )

    # HTML codecs are only needed here, already inside the Tool worker.
    from core.tools._web_fetch_html import extract_views

    main, page, metadata, warnings = extract_views(
        raw_body,
        final_url,
        include_links=output_mode == "markdown",
    )
    block = firewall_block(final_url, metadata, main)
    if block is not None:
        return tool_failure("rate_limited", block, retryable=False)
    wall = bot_wall(final_url, metadata, main)
    if wall is not None:
        return tool_failure("access_denied", wall, retryable=False)
    if target := client_redirect(
        final_url,
        reference=metadata.pop("redirect_reference", ""),
        base=metadata.pop("redirect_base", ""),
    ):
        return tool_failure(
            "no_content", _redirect_stub_message(final_url, target), retryable=False
        )
    if is_script_shell(main, page=page, url=final_url, title=metadata.get("title", "")):
        return tool_failure(
            "no_content",
            (
                f"{final_url} has no readable content without JavaScript, or shows an "
                f"access check instead. {WALL_GUIDANCE}"
            ),
            retryable=False,
        )
    return tool_success(
        {
            "content": main,
            "page": page,
            "url": final_url,
            "source": "direct-html",
            **metadata,
            "warnings": warnings,
        }
    )


def _with_notes(result: JsonObject, notes: list[str]) -> JsonObject:
    notes = [note for note in notes if note]
    if not result["ok"] or not notes:
        return result
    data = result["data"]
    data["note"] = " ".join([*notes, *([data["note"]] if data.get("note") else [])])
    return result


def _multi_page_result(urls: tuple[str, ...], results: list[JsonObject]) -> JsonObject:
    """Combine several page results into one readable result."""
    failures = [result for result in results if not result["ok"]]
    if len(failures) == len(results):
        codes = {failure["error"]["code"] for failure in failures}
        lines = [
            f"[{index}/{len(urls)}] {failure_url(url)}: Error ({result['error']['code']}): "
            f"{result['error']['message']}"
            for index, (url, result) in enumerate(zip(urls, results, strict=True), start=1)
        ]
        return tool_failure(
            codes.pop() if len(codes) == 1 else "fetch_failed",
            "None of the pages could be fetched.\n" + "\n".join(lines),
            retryable=any(failure["error"].get("retryable") for failure in failures),
        )
    lines = []
    artifacts: list[JsonObject] = []
    for index, (url, result) in enumerate(zip(urls, results, strict=True), start=1):
        if lines:
            lines.append("")
        lines.append(f"[{index}/{len(urls)}] {url if result['ok'] else failure_url(url)}")
        if not result["ok"]:
            error = result["error"]
            lines.append(f"Error ({error['code']}): {error['message']}")
            continue
        data = result["data"]
        facts = [
            f"{key}: {value}"
            for key, value in data.items()
            if key != "content" and isinstance(value, str) and not (key == "url" and value == url)
        ]
        lines.extend([*facts, "", data["content"]])
        artifacts.extend(result["artifacts"])
    return tool_success({"content": "\n".join(lines)}, artifacts=artifacts)
