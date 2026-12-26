"""Validate fetch requests and resolve the site and identity of page URLs."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Literal, cast
from urllib.parse import parse_qsl, unquote, urljoin, urlparse

from core.tools._web_fetch_arguments import EMPTY_FIND, ScalarFind
from core.tools._web_fetch_find import MAX_FIND_CHARS
from core.tools._web_fetch_pages import MAX_CHARS, MIN_CHARS
from core.tools.tools import JsonObject, tool_failure

# The name of a page that stands in for a missing one: not-found and login pages
# (``page-not-found``, ``seite-nicht-gefunden``, ``404``, ``sign_in``).
_STAND_IN_PAGE = re.compile(
    r"(?:^|[-_])(?:404|not[-_]?found|nicht[-_]gefunden)(?:[-_]|$)|^(?:log|sign)[-_]?(?:in|on)$"
)

WebFetchOutput = Literal["markdown", "text", "raw"]

WEB_FETCH_TOOL_NAME = "web_fetch"

_PROMPT_NOTE = (
    "web_fetch returns page text and does not answer prompts; read the content for the answer."
)


@dataclass(frozen=True)
class _Request:
    """One validated web_fetch call."""

    urls: tuple[str, ...]
    ref: str | None
    output: WebFetchOutput
    view: dict[str, Any]
    notes: tuple[str, ...]


def _parse_request(arguments: JsonObject, *, programmatic: bool) -> _Request:
    urls: list[Any] = [arguments["url"]] if "url" in arguments else list(arguments.get("urls", []))
    ref = arguments.get("ref")
    if not urls and ref is None:
        raise ValueError(
            'Pass url to fetch a page, for example {"url": "https://example.com/page"}, or ref '
            "to read a page fetched earlier."
        )
    if ref is not None and len(urls) > 1:
        raise ValueError("ref reads one saved page and urls fetch new pages; pass one of them.")
    if ref is not None and (not isinstance(ref, str) or not ref.strip()):
        raise ValueError("ref must be a non-empty string")
    find = arguments.get("find", [])
    terms = [ScalarFind(find)] if isinstance(find, str) else find
    view: dict[str, Any] = {key: arguments[key] for key in ("scope", "offset") if key in arguments}
    if terms:
        # Keep the supplied form for copyable retries on an expired or mistyped ref.
        if len(terms) == 1 and isinstance(terms[0], ScalarFind):
            view["find"] = str(terms[0])
            if encoded := terms[0].encoded_terms():
                terms = encoded
                view["decoded_terms"] = terms
        else:
            view["find"] = terms
    for term in terms:
        if not isinstance(term, str) or not term.strip():
            raise ValueError(EMPTY_FIND)
        if len(term) > MAX_FIND_CHARS:
            raise ValueError(
                f"find is limited to {MAX_FIND_CHARS} characters; received {len(term)}. "
                "Search for a shorter, distinctive phrase."
            )
    if ref is not None and "output" in arguments:
        raise ValueError(
            "output applies only when fetching a url; a saved page keeps the output it was "
            "fetched with. Omit output when using ref."
        )
    offset = arguments.get("offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 2_000_000:
        raise ValueError("offset must be an integer between 0 and 2000000")
    notes = [_PROMPT_NOTE] if "prompt" in arguments else []
    if "timeout" in arguments:
        notes.append("timeout had no effect. web_fetch uses its own request time limits.")
    if "max_chars" in arguments:
        requested = arguments["max_chars"]
        view["max_chars"] = requested if programmatic else min(MAX_CHARS, max(MIN_CHARS, requested))
        if arguments["max_chars"] != view["max_chars"]:
            notes.append(f"max_chars {arguments['max_chars']} was limited to {view['max_chars']}.")
    if ref is not None:
        view["ref"] = ref.strip()
    return _Request(
        urls=tuple(url.strip() for url in urls),
        ref=ref.strip() if isinstance(ref, str) else None,
        output=cast(WebFetchOutput, arguments.get("output", "markdown")),
        view=view,
        notes=tuple(notes),
    )


def _page_address(url: str) -> tuple[str, set[tuple[str, str]]]:
    """Return what names a page in ``url``: its path and its query parameters.

    Scheme, host, a trailing slash or index file, letter case and percent-encoding
    vary between addresses of one page, as do tracking parameters.
    """
    parsed = urlparse(url)
    path = re.sub(r"/index\.(?:html?|php)$", "", unquote(parsed.path).rstrip("/")).lower()
    query = {
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.startswith("utm_")
    }
    return path, query


def _page_name(path: str) -> str:
    """The last segment of a page path without its file extension (``add-order.md``)."""
    return re.sub(r"\.[a-z0-9]{1,5}$", "", path.rsplit("/", 1)[-1])


def _redirect_note(requested: str, final: str) -> str:
    """Say where a redirect led, and that it is another page where that is clear.

    A redirect to the site root, a parent path, a shallower page of another name
    (a section's or site's index) or a not-found or login page means the requested
    page was not served. Documentation sites that move a page often rename it or
    move it deeper too (2026-10-21), so other redirects are only named.
    """
    requested_path, requested_query = _page_address(requested)
    final_path, final_query = _page_address(final)
    if requested_path == final_path and requested_query <= final_query:
        return ""
    requested_name, final_name = _page_name(requested_path), _page_name(final_path)
    other_page = (
        # A requested query parameter is missing or changed.
        requested_path == final_path
        # The site root or a parent path.
        or requested_path.startswith(final_path + "/")
        or (
            final_name != requested_name
            and (
                final_path.count("/") < requested_path.count("/")
                or (
                    _STAND_IN_PAGE.search(final_name) is not None
                    and _STAND_IN_PAGE.search(requested_name) is None
                )
            )
        )
    )
    if other_page:
        return f"This is not the requested page: {requested} redirected here."
    return f"Redirected here from {requested}."


def _is_site_path(url: str) -> bool:
    """Whether ``url`` is a root-relative path such as ``/wiki/Iron``."""
    return url.startswith("/") and not url.startswith("//")


def _with_site(request: _Request, base: str | None) -> _Request | JsonObject:
    """Resolve root-relative urls against the page this conversation read last.

    A saved page shows links to its own site as root-relative paths, and Agents
    pass them on as url. Returns the resolved request with a note per path, or a
    failure when no page gives the site.
    """
    paths = [url for url in request.urls if _is_site_path(url)]
    if not paths:
        return request
    if base is None:
        return tool_failure(
            "invalid_url",
            f"{paths[0]} is a path without its site, and the site is not known here. Pass "
            f"the full address: the scheme and host of the page that links to it (its url) "
            f"followed by {paths[0]}.",
            retryable=False,
        )
    resolved = {path: urljoin(base, path) for path in paths}
    if len(resolved) == 1:
        ((path, address),) = resolved.items()
        note = f"url {path} was read as {address}, on the site of the page read last."
    else:
        site = urljoin(base, "/").rstrip("/")
        note = (
            f"The paths {', '.join(resolved)} were read on {site}, the site of the page read last."
        )
    return replace(
        request,
        urls=tuple(resolved.get(url, url) for url in request.urls),
        notes=(note, *request.notes),
    )
