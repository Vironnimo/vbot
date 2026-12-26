"""Classify public URL, HTTP status and transport failures and their retry policies."""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from core.tools._http_response import PublicResponse
from core.tools._http_targets import (
    _BlockedUrlError,
    _host_not_found,
    _HostNotFoundError,
    failure_url,
)
from core.tools._web_fetch_budget import retry_message
from core.tools.tools import JsonObject, tool_failure
from core.utils.http_status import is_retryable_status, parse_retry_after
from core.utils.retry import MAX_RETRIES

if TYPE_CHECKING:
    from curl_cffi.requests.exceptions import RequestException

_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

# Titles of check pages that solve themselves in a real browser. The local browser
# waits while one shows, and a client error showing one is a bot check, which the
# browser can pass, rather than a refusal of the address.
SELF_SOLVING_CHECK_TITLES = frozenset(
    {
        "just a moment...",
        "checking your browser...",
        "checking your browser before accessing",
        "please wait...",
        "one moment, please...",
        "ddos-guard",
        "attention required! | cloudflare",
        "enodia verification",
    }
)
_PAGE_TITLE = re.compile(r"<title[^>]*>([^<]*)</title", re.I)


class PublicFetchError(Exception):
    """A public address could not be fetched; the message says why and what next.

    ``recoverable`` tells whether a different fetcher (such as a configured fetch
    service) may still succeed: true for refusals by the site or the network,
    false for addresses the guard refuses and for pages that do not exist.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        attempts_made: int | None = None,
        recoverable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.attempts_made = attempts_made
        self.recoverable = recoverable
        self.retry_after = retry_after

    def failure(self) -> JsonObject:
        """Return the Tool failure envelope for this error."""
        return tool_failure(
            self.code, str(self), retryable=self.retryable, attempts_made=self.attempts_made
        )


class _RedirectLimitExceededError(Exception):
    """Raised when a redirect chain loops or exceeds ``_MAX_REDIRECTS`` hops."""


class _RedirectTargetBlockedError(Exception):
    """Raised when a server redirect targets a blocked (private/non-http) address.

    The caller's URL was valid; the server chose the redirect target, so this is
    reported as a blocked address rather than as an argument problem.
    """

    def __init__(self, url: str, reason: ValueError) -> None:
        target = (
            reason.redirect_target
            if isinstance(reason, _BlockedUrlError)
            else "an invalid or unsupported address"
        )
        super().__init__(f"{failure_url(url)} redirected to {target}. Try another source.")


class _RedirectTargetUnreachableError(Exception):
    """Raised when a server redirects to a host name that does not resolve.

    Bot checks do this (a page redirects automated requests to a challenge host
    that does not exist for them); the caller did not write that address.
    """


class _ResponseTooLargeError(Exception):
    """Raised when a fetched response exceeds the bounded in-memory transfer limit."""


class _TransportFailedError(Exception):
    """A request to ``url`` (a redirect hop or the address asked for) failed below
    HTTP after the retries its kind allows."""

    def __init__(self, error: RequestException, attempts: int, url: str) -> None:
        self.error = error
        self.attempts = attempts
        self.url = url
        super().__init__(str(error))


# curl reports a connection the peer cut off during the TLS handshake as a TLS
# failure; only its reason shows the cut ("Recv failure: Connection was reset",
# "SSL_ERROR_SYSCALL", "unexpected eof while reading").
_CUT_OFF_HANDSHAKE = re.compile(
    r"\b(?:reset|aborted|broken pipe|closed|eof|unexpected_eof|recv failure|send failure"
    r"|ssl_error_syscall)\b",
    re.IGNORECASE,
)


def _is_tls_failure(error: RequestException) -> bool:
    """Whether the site's certificate or TLS setup failed, which repeats on every attempt.

    A handshake the peer cut off is a connection failure instead: the same page
    often loads seconds later.
    """
    from curl_cffi.requests.exceptions import CertificateVerifyError, SSLError

    if isinstance(error, CertificateVerifyError):
        return True
    return isinstance(error, SSLError) and not _CUT_OFF_HANDSHAKE.search(_curl_detail(error))


def _retries_allowed(error: RequestException) -> int:
    """How often a transport failure is worth repeating.

    A broken certificate or TLS setup fails the same way every time. A timeout
    during connection or response transfer gets one more bounded attempt.
    """
    from curl_cffi.requests.exceptions import DNSError, Timeout

    if isinstance(error, DNSError) or _is_tls_failure(error):
        return 0
    if isinstance(error, Timeout):
        return 1
    return MAX_RETRIES


def _global_rate_limit(response: PublicResponse) -> bool:
    return (
        response.status_code == 429
        and response.headers.get("x-ratelimit-global", "").strip().lower() == "true"
    )


def _url_error(error: ValueError) -> PublicFetchError:
    """Map an address the policy or DNS refused to its precise failure."""
    if isinstance(error, _BlockedUrlError):
        code = "blocked_url"
    elif isinstance(error, _HostNotFoundError):
        code = "host_not_found"
    else:
        code = "invalid_url"
    return PublicFetchError(code, str(error))


def _shows_bot_check(url: str, result: PublicResponse) -> bool:
    """Whether an error answer is a browser check: a challenge address it redirected
    to (``/.enodia/challenge``), or the title of a self-solving check page."""
    final_path = urlparse(result.url).path.lower()
    if "challenge" in final_path and "challenge" not in urlparse(url).path.lower():
        return True
    title = _PAGE_TITLE.search(result.text[:8192])
    return title is not None and html.unescape(title[1]).strip().lower() in (
        SELF_SOLVING_CHECK_TITLES
    )


def _delayed_retry(result: PublicResponse) -> PublicFetchError:
    """Report the wait only when it actually prevented a retry or redirect."""
    assert result.retry_after is not None
    return PublicFetchError(
        "server_error" if result.status_code >= 500 else "rate_limited",
        retry_message(
            urlparse(result.url).hostname or result.url, result.status_code, result.retry_after
        ),
        retryable=True,
        attempts_made=result.attempts,
        retry_after=result.retry_after,
    )


def status_error(url: str, result: PublicResponse, what: str) -> PublicFetchError:
    """Describe an HTTP error status and whether another fetcher may still help."""
    host = urlparse(url).hostname or url
    status = result.status_code
    if result.retry_after is not None and (
        status in _REDIRECT_STATUS_CODES or status == 429 or status >= 500
    ):
        return _delayed_retry(result)
    retryable = is_retryable_status(status, idempotent=True)
    attempts = result.attempts if retryable else None
    if status in {404, 410}:
        return PublicFetchError(
            f"{what}_not_found",
            f"HTTP {status}: there is no {what} at {url}. Check the address; the {what} may "
            "have moved or been removed.",
        )
    if status in {401, 403, 407}:
        code = "access_denied"
        message = (
            f"HTTP {status}: {host} refused access to {url}. The site blocks automated "
            "requests or requires a login, so repeating the request will not help. Try "
            "another source."
        )
    elif status == 429:
        code = "rate_limited"
        message = (
            f"HTTP 429: {host} is limiting requests. Wait before fetching from this site "
            "again, or try another source."
        )
    elif 500 <= status < 600:
        code = "server_error"
        message = (
            f"HTTP {status}: {host} failed to serve {url}. The site may be down; try again "
            "later or use another source."
        )
    elif status == 406:
        code = "request_rejected"
        message = (
            f"HTTP 406: {host} offers {url} in none of the formats requested, also not to "
            "an ordinary browser request. Try another source."
        )
    elif 400 <= status < 500 and _shows_bot_check(url, result):
        # The local browser can pass such a check (Enodia answers HTTP 400).
        code = "access_denied"
        message = (
            f"HTTP {status}: {host} answered the request for {url} with a bot check instead "
            f"of the {what}, so repeating the request will not help. Try another source."
        )
    elif 400 <= status < 500:
        code = "request_rejected"
        message = (
            f"HTTP {status}: {host} rejected the request for {url}. Check the address for "
            "mistakes; if it is right, try another source."
        )
    else:
        code = "unexpected_response"
        message = f"HTTP {status}: {host} answered without {what} content for {url}."
    return PublicFetchError(
        code,
        message,
        retryable=retryable,
        attempts_made=attempts,
        recoverable=result.retry_after is None and not _global_rate_limit(result),
        retry_after=parse_retry_after(result.headers) if retryable else None,
    )


def _curl_detail(error: RequestException) -> str:
    """Return curl's own reason without its boilerplate and documentation link."""
    text = str(error)
    match = re.search(r"curl: \(\d+\)\s*(.+?)(?:\. See https?://\S+.*)?$", text, re.S)
    detail = (match[1] if match else text).strip().rstrip(".")
    return detail[:300]


# What curl's certificate reasons mean, in words a reader knows.
_CERTIFICATE_PROBLEMS = (
    ("expired", "it has expired"),
    ("not yet valid", "it is not valid yet"),
    ("certificate chain", "it was not issued by a trusted authority"),
    ("self signed", "it is self-signed"),
    ("self-signed", "it is self-signed"),
    ("issuer", "it was not issued by a trusted authority"),
    ("unknown ca", "it was not issued by a trusted authority"),
    ("subject name", "it was issued for another address"),
    ("does not match", "it was issued for another address"),
    ("revoked", "it has been revoked"),
)


def _tls_message(host: str, error: RequestException, detail: str) -> str:
    from curl_cffi.requests.exceptions import CertificateVerifyError

    if isinstance(error, CertificateVerifyError):
        lowered = detail.lower()
        problem = next((text for marker, text in _CERTIFICATE_PROBLEMS if marker in lowered), "")
        reason = f" ({problem})" if problem else ""
        return (
            f"The security certificate of {host} could not be verified{reason}, so the "
            "connection was not trusted. Repeating the request will not help; try another source."
        )
    return (
        f"{host} refused a secure connection with the settings current browsers use, as "
        "outdated or misconfigured servers do. Repeating the request will not help; try "
        "another source."
    )


def _transport_error(
    url: str, error: RequestException, attempts: int, hop: str | None = None
) -> PublicFetchError:
    """Describe a failure below HTTP: timeout, TLS or connection.

    ``hop`` is the address that failed when a redirect led away from ``url``.
    """
    from curl_cffi.requests.exceptions import DNSError, Timeout

    host = urlparse(hop or url).hostname or url
    if host != (urlparse(url).hostname or url):
        host = f"{host} (where {url} redirected)"
    detail = _curl_detail(error)
    if isinstance(error, Timeout):
        return PublicFetchError(
            "timeout",
            f"Fetching from {host} timed out. The site may be slow or unreachable; "
            "try again later or use another source.",
            retryable=True,
            attempts_made=attempts,
            recoverable=True,
        )
    if _is_tls_failure(error):
        return PublicFetchError("tls_error", _tls_message(host, error, detail), recoverable=True)
    if isinstance(error, DNSError):
        return PublicFetchError("host_not_found", _host_not_found(host), recoverable=True)
    return PublicFetchError(
        "connection_failed",
        f"The connection to {host} failed ({detail}). The site may be down or refusing "
        "connections; try again later or use another source.",
        retryable=True,
        attempts_made=attempts,
        recoverable=True,
    )
