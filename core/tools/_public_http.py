"""Guarded HTTP GET for public internet addresses.

web_fetch reads pages with it and analyze_image downloads image URLs with it. The
guard is the same for every caller and is safety, not permission: only http(s)
URLs without credentials, only public addresses (the resolved address is pinned
for the connection, so DNS rebinding cannot swap in a private one), every
redirect hop revalidated, a bounded body and bounded retries. Failures carry
precise codes and wording that say what went wrong and what to try next. A
restricted caller passes its Permission Boundary: every hop is checked against
it too (``check_url``) and a refused one raises ``PermissionDenied``.

curl_cffi loads with the first request, in a Tool worker: importing it (with
markdownify, bs4 and charset_normalizer, which it imports) costs 0.3-0.4 s, which
every process that imports the Tools would otherwise pay, and which would block
the Event Loop where the request starts.
"""

from __future__ import annotations

import asyncio
import importlib
import math
import time
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal
from urllib.parse import urljoin, urlparse

from core.permissions import PermissionBoundary, PermissionGrant
from core.tools._http_failures import (
    _REDIRECT_STATUS_CODES,
    SELF_SOLVING_CHECK_TITLES,
    PublicFetchError,
    _delayed_retry,
    _global_rate_limit,
    _RedirectLimitExceededError,
    _RedirectTargetBlockedError,
    _RedirectTargetUnreachableError,
    _ResponseTooLargeError,
    _retries_allowed,
    _transport_error,
    _TransportFailedError,
    _url_error,
    status_error,
)
from core.tools._http_response import (
    PublicResponse,
    _declared_response_size,
    _decoded,
    _ResponseHeaders,
    _size_label,
)
from core.tools._http_targets import IpAddress as IpAddress
from core.tools._http_targets import (
    _check_hop,
    _curl_resolve_address,
    _HostNotFoundError,
    _parse_ip_literal,
    _resolve_host_addresses,
    _url_parts,
    _validate_public_target,
    failure_url,
    hop_refusal,
)
from core.tools._http_targets import _host_not_found as _host_not_found
from core.tools._web_fetch_budget import MAX_INLINE_WAIT, FetchBudget, long_retry
from core.tools.tools import run_tool_worker
from core.utils.http_status import is_retryable_status, parse_retry_after
from core.utils.logging import get_logger
from core.utils.retry import MAX_RETRIES, sleep_for_retry
from core.utils.workers import cancel_and_wait

if TYPE_CHECKING:
    from curl_cffi.requests import AsyncSession

_LOGGER = get_logger("tools.public_http")

MAX_RESPONSE_BYTES = 50 * 1024 * 1024
_DECODE_WORKER_MIN_BYTES = 64 * 1024

# Impersonate a recent real Chrome so the TLS/HTTP-2 fingerprint matches a
# browser. Header-only spoofing does not fool fingerprint-based bot walls
# (Cloudflare, Akamai, DataDome) — the request has to *look* like Chrome at the
# transport layer, which is exactly what curl_cffi's impersonation provides.
# "chrome" is a rolling alias for the newest profile, so it stays current
# without pinning a version (pinning would silently go stale).
_IMPERSONATE_TARGET: Literal["chrome"] = "chrome"

_CONNECT_TIMEOUT_SECONDS = 5.0
_TOTAL_TIMEOUT_SECONDS = 30.0
_REQUEST_TIMEOUT = (_CONNECT_TIMEOUT_SECONDS, _TOTAL_TIMEOUT_SECONDS)
_MAX_REDIRECTS = 10

# Requests to one host at once. A burst of parallel fetches to one host made its
# firewall block this machine for about 10 minutes (Swarm run 2026-10-20: about 40
# within 10 s); browsers open at most 6 connections per host.
HOST_CONCURRENCY = 4

_cooldown_clock = time.monotonic
_cooldown_sleep = asyncio.sleep
_FIREWALL_COOLDOWN = 300.0


@dataclass
class _HostPause:
    until: float
    concurrency: int = 1
    active: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def wake(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()


class HostSlots:
    """Limit concurrent direct requests and coordinate recovery across calls to one host."""

    def __init__(self, per_host: int = HOST_CONCURRENCY) -> None:
        self._per_host = per_host
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._users: Counter[str] = Counter()
        self._paused: OrderedDict[str, _HostPause] = OrderedDict()
        self._addresses: OrderedDict[tuple[str, int], tuple[str, float]] = OrderedDict()

    def address_order(self, target: tuple[str, int], current: tuple[str, ...]) -> tuple[str, ...]:
        preferred = self._addresses.get(target)
        if preferred is None:
            return current
        address, until = preferred
        if _cooldown_clock() >= until or address not in current:
            del self._addresses[target]
            return current
        return (address, *(other for other in current if other != address))

    def connected(self, target: tuple[str, int], address: str) -> None:
        self._addresses[target] = (address, _cooldown_clock() + 300)
        self._addresses.move_to_end(target)
        if len(self._addresses) > 1024:
            self._addresses.popitem(last=False)

    def is_paused(self, host: str) -> bool:
        """Whether the host's deadline still rules out an external fetch."""
        pause = self._paused.get(host)
        return pause is not None and _cooldown_clock() < pause.until

    def needs_probe(self, host: str) -> bool:
        return host in self._paused

    def firewall_blocked(self, host: str) -> None:
        self.pause(host, _FIREWALL_COOLDOWN)

    def pause(self, host: str, seconds: float) -> None:
        until = _cooldown_clock() + seconds
        previous = self._paused.get(host)
        if previous is not None and previous.until > until:
            until = previous.until
        if previous is not None:
            previous.wake()
        self._paused[host] = _HostPause(until)
        self._paused.move_to_end(host)
        if len(self._paused) > 1024:
            _, forgotten = self._paused.popitem(last=False)
            forgotten.wake()

    def answered(self, host: str, probe: _HostPause | None, status: int) -> None:
        if probe is None or self._paused.get(host) is not probe:
            return
        if 200 <= status < 400:
            # Each confirmed response admits one more concurrent probe.
            probe.concurrency += 1
            if probe.concurrency >= self._per_host:
                del self._paused[host]
        else:
            # This page did not establish that normal traffic can resume.
            probe.concurrency = 1
        probe.wake()

    @asynccontextmanager
    async def hold(self, host: str) -> AsyncIterator[_HostPause | None]:
        semaphore = self._semaphores.get(host)
        if semaphore is None:
            semaphore = self._semaphores[host] = asyncio.Semaphore(self._per_host)
        self._users[host] += 1
        try:
            async with semaphore:
                while (pause := self._paused.get(host)) is not None:
                    remaining = pause.until - _cooldown_clock()
                    if remaining > MAX_INLINE_WAIT:
                        raise PublicFetchError(
                            "rate_limited",
                            f"{host} is limiting requests. Try another source or wait at least "
                            f"{math.ceil(remaining)} seconds before retrying.",
                            retryable=True,
                            retry_after=remaining,
                        )
                    if pause.active >= pause.concurrency:
                        await pause.changed.wait()
                        continue
                    pause.active += 1
                    try:
                        if remaining > 0:
                            await _cooldown_sleep(remaining)
                        # An overlapping response may have extended the pause.
                        if self._paused.get(host) is not pause:
                            continue
                        yield pause
                        return
                    except Exception:
                        pause.concurrency = 1
                        raise
                    finally:
                        pause.active -= 1
                        pause.wake()
                yield None
        finally:
            self._users[host] -= 1
            if not self._users[host]:
                del self._users[host], self._semaphores[host]


_curl_cffi_loaded = False


async def _load_curl_cffi() -> None:
    """Import curl_cffi in a Tool worker once, before the first request uses it.

    Later imports of its modules, on the Event Loop too, then only look them up.
    Concurrent first requests each wait in a worker for the one import.
    """
    global _curl_cffi_loaded
    if not _curl_cffi_loaded:
        await run_tool_worker(importlib.import_module, "curl_cffi.requests")
        _curl_cffi_loaded = True


def _make_session(accept: str | None) -> AsyncSession:
    """Create a browser-impersonating session with an automatic cookie jar.

    ``impersonate`` gives every request a real Chrome TLS/HTTP-2 fingerprint,
    which is what gets past the fingerprint-based bot walls (Cloudflare, Akamai,
    DataDome) that reject a plain HTTP client no matter how browser-like its
    headers are. The session also keeps cookies across redirect hops, so a
    challenge cookie set on one hop is presented on the next. The connect target
    of each hop is pinned to a pre-validated public IP per request via
    ``CurlOpt.RESOLVE`` (see ``_fetch_with_retry``), so a DNS-rebinding answer
    cannot swap in a private address between validation and connection while the
    hostname still drives the Host header and TLS SNI / certificate check.
    ``accept`` ``None`` keeps the impersonated browser's own Accept header.
    """
    from curl_cffi.requests import AsyncSession

    headers = {} if accept is None else {"Accept": accept}
    # A proxy resolving the destination itself would bypass the validated DNS pins.
    return AsyncSession(impersonate=_IMPERSONATE_TARGET, headers=headers, proxies={"all": ""})


def _article(what: str) -> str:
    return f"{'an' if what[:1] in 'aeiou' else 'a'} {what}"


async def _http_get(
    session: AsyncSession,
    url: str,
    max_bytes: int,
    *,
    truncate: bool = False,
    budget: FetchBudget | None = None,
) -> PublicResponse:
    """Perform a bounded GET with redirects disabled — the patchable network seam.

    Tests substitute this coroutine to feed canned responses without touching
    the network; production streams into one bounded byte buffer so a missing or
    dishonest ``Content-Length`` cannot make the process retain an unlimited body.
    A longer body is refused, or with ``truncate`` cut at ``max_bytes``.
    """
    too_large = f"response exceeds the {_size_label(max_bytes)} download limit"
    # curl_cffi's stream context waits for the entire transfer on exit, even
    # after cancellation. Iteration closes a completed response. On early exit
    # fetch_public closes the owning session, aborting the outstanding transfer.
    from curl_cffi import CurlOpt
    from curl_cffi.requests.exceptions import RequestException

    received = _ResponseHeaders()
    if budget is not None:
        session.curl_options[CurlOpt.HEADERFUNCTION] = received.receive  # type: ignore[assignment]
    try:
        response = await session.request(
            "GET", url, stream=True, allow_redirects=False, timeout=_REQUEST_TIMEOUT
        )
    except RequestException:
        if received.refusal is not None:
            return replace(received.refusal, url=url)
        raise
    headers = (
        received.headers
        if received.headers is not None
        else {name.lower(): value or "" for name, value in response.headers.items()}
    )
    declared_size = _declared_response_size(headers)
    if not truncate and declared_size is not None and declared_size > max_bytes:
        raise _ResponseTooLargeError(too_large)

    body = bytearray()
    async for chunk in response.aiter_content():
        if chunk and budget is not None and 200 <= response.status_code < 300:
            budget.progress()
        size = len(body) + len(chunk)
        if truncate and size >= max_bytes:
            body.extend(chunk[: max_bytes - len(body)])
            # A truncated watch response can still redirect or retry on this
            # session. Release the transfer before starting the next one.
            if isinstance(response.astream_task, asyncio.Task):
                await cancel_and_wait(response.astream_task)
            else:
                await response.aclose()
            break
        if size > max_bytes:
            raise _ResponseTooLargeError(too_large)
        body.extend(chunk)

    content_type = headers.get("content-type", "")
    if len(body) >= _DECODE_WORKER_MIN_BYTES:
        content, text = await run_tool_worker(_decode_body, body, content_type)
    else:
        content, text = _decode_body(body, content_type)
    return PublicResponse(
        status_code=response.status_code,
        headers=headers,
        text=text,
        url=str(response.url),
        content=content,
    )


def _decode_body(body: bytearray, content_type: str) -> tuple[bytes, str]:
    content = bytes(body)
    return content, _decoded(content, content_type)


def _is_firewall_page(response: PublicResponse) -> bool:
    from core.tools._web_fetch_html import extract_views
    from core.tools._web_fetch_walls import firewall_block

    # Only the known block-page title warrants an HTML parse in this transport path.
    main, _page, metadata, _warnings = extract_views(
        response.text, response.url, include_links=False
    )
    return firewall_block(response.url, metadata, main) is not None


async def _request_with_retry(
    session: AsyncSession,
    url: str,
    max_bytes: int,
    *,
    addresses: tuple[str, ...],
    target: tuple[str, int],
    resolve_map: dict[tuple[str, int], str],
    truncate: bool = False,
    hosts: HostSlots | None = None,
    budget: FetchBudget | None = None,
) -> PublicResponse:
    """Fetch a URL and retry transient transport/status failures with backoff."""
    from curl_cffi import CurlECode, CurlOpt
    from curl_cffi.requests.exceptions import RequestException

    host, _ = target
    addresses = hosts.address_order(target, addresses) if hosts else addresses
    index = 0
    can_switch = True
    literal = _parse_ip_literal(host) is not None
    for attempt in range(MAX_RETRIES + 1):
        try:
            slot: AbstractAsyncContextManager[_HostPause | None] = (
                hosts.hold(host) if hosts is not None else nullcontext()
            )
            async with slot as probe:
                if not literal:
                    previous = resolve_map.get(target)
                    resolve_map[target] = addresses[index]
                    session.curl_options[CurlOpt.FRESH_CONNECT] = int(  # type: ignore[assignment]
                        previous is not None and previous != addresses[index]
                    )
                # curl's slist option accepts a list despite its narrower type stub.
                session.curl_options[CurlOpt.RESOLVE] = [  # type: ignore[assignment]
                    f"{name}:{port}:{_curl_resolve_address(ip)}"
                    for (name, port), ip in resolve_map.items()
                ]
                if budget is not None:
                    budget.begin_attempt()
                result = await _http_get(session, url, max_bytes, truncate=truncate, budget=budget)
                wait = result.retry_after or long_retry(result.status_code, result.headers)
                if budget is not None and wait is not None:
                    if hosts is not None and _global_rate_limit(result):
                        hosts.pause(host, wait)
                    return replace(result, attempts=attempt + 1, retry_after=wait)
                can_switch = False
                if hosts is not None and _global_rate_limit(result):
                    hint = parse_retry_after(result.headers)
                    delay = (
                        hint if hint is not None else (2**attempt if attempt < MAX_RETRIES else 30)
                    )
                    hosts.pause(host, delay)
                    if delay > MAX_INLINE_WAIT or attempt == MAX_RETRIES:
                        return replace(result, attempts=attempt + 1)
                    continue
                if (
                    hosts is not None
                    and result.status_code == 200
                    and "request rejected" in result.text[:8192].lower()
                    and await run_tool_worker(_is_firewall_page, result)
                ):
                    hosts.firewall_blocked(host)
                elif hosts is not None:
                    hosts.answered(host, probe, result.status_code)
                    if index and 200 <= result.status_code < 400:
                        hosts.connected(target, addresses[index])
        except RequestException as error:
            if attempt >= _retries_allowed(error):
                raise _TransportFailedError(error, attempt + 1, url) from error
            if (
                can_switch
                and error.code == CurlECode.COULDNT_CONNECT
                and not getattr(error.response, "status_code", 0)
                and index + 1 < len(addresses)
            ):
                index += 1
                continue
            # Once delivery is ambiguous, subsequent retries stay on this address.
            can_switch = False
            await sleep_for_retry(attempt)
            continue
        # GET is idempotent — safe to repeat (includes a transient 500).
        if (
            result.status_code >= 400
            and attempt < MAX_RETRIES
            and is_retryable_status(result.status_code, idempotent=True)
        ):
            await sleep_for_retry(attempt, parse_retry_after(result.headers))
            continue

        return replace(result, attempts=attempt + 1)

    raise RuntimeError("unreachable retry loop state")


async def _fetch_with_retry(
    session: AsyncSession,
    url: str,
    resolve_map: dict[tuple[str, int], str],
    max_bytes: int = MAX_RESPONSE_BYTES,
    what: str = "page",
    hosts: HostSlots | None = None,
    *,
    permissions: PermissionBoundary | PermissionGrant,
    truncate: bool = False,
    budget: FetchBudget | None = None,
) -> PublicResponse:
    """Fetch a URL, validating each redirect hop against SSRF rules and *permissions*.

    Each hop's host is pinned to the IP that just cleared validation via curl's
    ``RESOLVE`` map, so the session connects to exactly the address that was
    checked while the hostname still drives Host header and TLS verification.
    ``resolve_map`` accumulates ``(host, port) -> ip`` across hops so an earlier
    hop's pin survives a same-host redirect.
    """
    current_url = url
    # The cookies held when each address was requested. A login or consent
    # service sets cookies and sends the request back to the address it came
    # from (nature.com and link.springer.com articles return through their
    # identity service), which then serves the page; the same address with the
    # same cookies answers the same way again, so that is a loop.
    visited: dict[str, frozenset[tuple[str, str, str, str | None]]] = {}

    for redirect_count in range(_MAX_REDIRECTS + 1):
        cookies = _cookie_state(session)
        if visited.get(current_url) == cookies:
            raise _RedirectLimitExceededError(
                f"{url} redirects in a loop and never reaches {_article(what)}, also with "
                "the cookies it sets. Try another source."
            )
        visited[current_url] = cookies
        _check_hop(permissions, url, current_url)
        try:
            scheme, host, port = _url_parts(current_url)
            normalized_host, addresses = await _validate_public_target(
                scheme, host, port, _resolve_host_addresses
            )
        except _HostNotFoundError as error:
            if redirect_count > 0:
                raise _RedirectTargetUnreachableError(
                    f"{failure_url(url)} redirected to {host}, which could not be found "
                    f"(DNS lookup failed), so {_article(what)} cannot be reached there. Sites send "
                    "automated requests to such addresses to turn them away. Try another "
                    "source."
                ) from error
            raise
        except ValueError as error:
            if redirect_count > 0:
                raise _RedirectTargetBlockedError(url, error) from error
            raise
        # curl must parse exactly the host that was validated, including IDNA
        # and trailing-dot normalization. Otherwise RESOLVE misses its cache key
        # and curl performs a second, unchecked DNS lookup.
        parsed = urlparse(current_url)
        authority = f"[{normalized_host}]" if ":" in normalized_host else normalized_host
        if parsed.port is not None:
            authority = f"{authority}:{port}"
        current_url = parsed._replace(netloc=authority).geturl()
        result = await _request_with_retry(
            session,
            current_url,
            max_bytes,
            addresses=addresses,
            target=(normalized_host, port),
            resolve_map=resolve_map,
            truncate=truncate,
            hosts=hosts,
            budget=budget,
        )
        if result.retry_after is not None or result.status_code not in _REDIRECT_STATUS_CODES:
            return result

        location = result.headers.get("location")
        if not location:
            return result

        if redirect_count >= _MAX_REDIRECTS:
            raise _RedirectLimitExceededError(
                f"{url} redirected more than {_MAX_REDIRECTS} times without reaching "
                f"{_article(what)}. Try another source or a more direct address."
            )

        try:
            current_url = urljoin(current_url, location)
        except ValueError as error:
            raise _RedirectTargetBlockedError(url, error) from error

    raise RuntimeError("unreachable retry loop state")


def _cookie_state(session: AsyncSession) -> frozenset[tuple[str, str, str, str | None]]:
    """Return the cookies a session holds, to tell a revisit after a login hop from a loop."""
    jar = getattr(getattr(session, "cookies", None), "jar", ())
    return frozenset((cookie.domain, cookie.path, cookie.name, cookie.value) for cookie in jar)


async def check_public_url(url: str) -> str:
    """Return the canonical host of a public HTTP(S) address, or raise ``PublicFetchError``."""
    try:
        host, _ip = await _validate_public_target(*_url_parts(url), _resolve_host_addresses)
        return host
    except ValueError as error:
        raise _url_error(error) from error


async def resolve_public_address(host: str, port: int) -> str:
    """Return the public IP a connection to ``host:port`` must use.

    Raises ``PublicFetchError`` when the host is private, local or unresolvable.
    Callers connect to exactly the returned address, so a later DNS answer
    cannot swap in a private one.
    """
    try:
        return (await _validate_public_target("https", host, port, _resolve_host_addresses))[1][0]
    except ValueError as error:
        raise _url_error(error) from error


async def fetch_public(
    url: str,
    *,
    accept: str,
    max_bytes: int = MAX_RESPONSE_BYTES,
    what: str = "page",
    hosts: HostSlots | None = None,
    permissions: PermissionBoundary | PermissionGrant,
    truncate: bool = False,
    budget: FetchBudget | None = None,
) -> PublicResponse:
    """GET a public address and return its successful response.

    A body longer than ``max_bytes`` fails, or with ``truncate`` is cut there.
    ``what`` names the expected content in failure messages ("page", "image").
    ``hosts`` bounds the requests running at once against each host, shared with
    the caller's other fetches; ``None`` leaves them unbounded. ``permissions``
    are checked for the address and every redirect hop before it is requested
    (``PermissionDenied``). Every other failure, including an HTTP error status,
    raises ``PublicFetchError``.
    """
    # A refused address opens no session.
    _check_hop(permissions, url, url)
    await _load_curl_cffi()
    from curl_cffi.requests.exceptions import RequestException

    try:
        async with _make_session(accept) as session:
            result = await _fetch_with_retry(
                session,
                url,
                {},
                max_bytes,
                what,
                hosts,
                permissions=permissions,
                truncate=truncate,
                budget=budget,
            )
        if result.status_code == 406:
            # The site serves none of the formats asked for; a browser's own
            # request is what sites answer most (a page refused text/markdown).
            if result.retry_after is not None:
                raise _delayed_retry(result)
            async with _make_session(None) as session:
                result = await _fetch_with_retry(
                    session,
                    url,
                    {},
                    max_bytes,
                    what,
                    hosts,
                    permissions=permissions,
                    truncate=truncate,
                    budget=budget,
                )
    except _RedirectTargetBlockedError as error:
        raise PublicFetchError("blocked_url", str(error)) from error
    except _RedirectTargetUnreachableError as error:
        raise PublicFetchError("redirect_unreachable", str(error), recoverable=True) from error
    except ValueError as error:
        raise _url_error(error) from error
    except _ResponseTooLargeError as error:
        raise PublicFetchError(
            "response_too_large", f"{url}: {error}. Try a smaller file or another source."
        ) from error
    except _RedirectLimitExceededError as error:
        raise PublicFetchError("redirect_loop", str(error), recoverable=True) from error
    except _TransportFailedError as failure:
        _LOGGER.warning("Public fetch failed for %s: %s", url, failure.error)
        raise _transport_error(url, failure.error, failure.attempts, failure.url) from failure
    except RequestException as error:
        _LOGGER.warning("Public fetch failed for %s: %s", url, error)
        raise _transport_error(url, error, 1) from error

    if not 200 <= result.status_code < 300:
        raise status_error(url, result, what)
    return result


__all__ = [
    "HOST_CONCURRENCY",
    "MAX_RESPONSE_BYTES",
    "SELF_SOLVING_CHECK_TITLES",
    "HostSlots",
    "PublicFetchError",
    "PublicResponse",
    "check_public_url",
    "failure_url",
    "fetch_public",
    "hop_refusal",
    "resolve_public_address",
    "status_error",
]
