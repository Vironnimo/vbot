"""web_fetch transport: public-address policy, bounded retries, redirects, precise
failures, and the pinned browser-impersonating request."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import re
import threading
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlparse

import curl_cffi.requests
import pytest
from curl_cffi import CurlECode, CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests.exceptions import (
    CertificateVerifyError,
    ConnectTimeout,
    ReadTimeout,
    RequestException,
    SSLError,
)
from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError

import core.tools._public_http as public_http
from core.tools._public_http import PublicResponse
from core.utils.retry import MAX_RETRIES
from tests.core.permissions.command_check_support import LAN_ADDRESS, PORT, restricted
from tests.core.tools.web_fetch_test_support import (
    IPV6_ADDRESS,
    IPV6_HOST,
    StreamingResponse,
    StreamingSession,
    assert_failure_envelope,
    assert_success_envelope,
    fetch,
    install_http_get,
    make_context,
    make_result,
    web_fetch_registry,
)
from tests.core.tools.web_fetch_test_support import retry_sleeps as retry_sleeps
from tests.core.tools.web_fetch_test_support import stub_dns_resolution as stub_dns_resolution
from tests.core.tools.web_fetch_test_support import stub_http_session as stub_http_session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("ftp://example.com", "Only http and https URLs can be fetched, not ftp: URLs."),
        ("mailto:someone@example.com", "not mailto: URLs"),
        ("notes about the page", "This is not a web address."),
        ("https:///path-only", "The URL has no host name."),
        # Programs read these names as different hosts: one drops the joiner, another
        # refuses it; curl decodes the escape.
        ("https://exa\u200dmple.com/", '"exa\\u200dmple.com" is not a valid host name.'),
        ("https://ex%61mple.com/", '"ex%61mple.com" is not a valid host name.'),
    ],
)
async def test_addresses_that_are_not_web_urls_are_refused_without_fetching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, message: str
) -> None:
    network = AsyncMock()
    monkeypatch.setattr(public_http, "_http_get", network)

    result = await fetch(tmp_path, {"url": url})

    error = assert_failure_envelope(result, "invalid_url")
    assert message in error["message"]
    assert error["retryable"] is False
    network.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://127.0.0.1/private", "private or local network address"),
        ("http://10.0.0.1/internal", "private or local network address"),
        # This machine's LAN address with the vBot port: the server's own API.
        ("http://192.168.1.20:8765/api/rpc", "private or local network address"),
        ("http://100.64.0.1/internal", "private or local network address"),
        ("http://100.127.255.254/internal", "private or local network address"),
        ("http://[::ffff:100.64.0.1]/internal", "private or local network address"),
        ("https://localhost/admin", "private or local network address"),
        ("http://１２７.０.０.１/private", "private or local network address"),
        ("http://2130706433/private", "private or local network address"),
        ("http://0x7f000001/private", "private or local network address"),
        ("http://127.1/private", "private or local network address"),
        ("http://example.com@127.0.0.1/private", "user name or password"),
    ],
)
async def test_private_and_credential_addresses_are_blocked_without_fetching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, message: str
) -> None:
    network = AsyncMock()
    monkeypatch.setattr(public_http, "_http_get", network)

    result = await fetch(tmp_path, {"url": url})

    error = assert_failure_envelope(result, "blocked_url")
    assert message in error["message"]
    assert error["retryable"] is False
    network.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "code"),
    [
        ("http://127.0.0.1/admin", "blocked_url"),
        ("http://100.64.0.1/admin", "blocked_url"),
        ("https://user:private-value@example.com/", "blocked_url"),
        ("https://[broken/?key=private-value", "blocked_url"),
        # A bot check redirects to a host that does not resolve (Swarm run 2026-10-13);
        # the Agent did not write that address, so it is not told to check it.
        ("https://validate.bot-check.invalid/?ssc=1", "redirect_unreachable"),
    ],
    ids=["private-address", "shared-address", "credentials", "malformed", "unresolvable-host"],
)
async def test_a_redirect_that_cannot_be_followed_says_where_it_led(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str, code: str
) -> None:
    start_url = "https://public.example/start"
    fetched: list[str] = []
    resolve = public_http._resolve_host_addresses

    async def resolve_or_fail(host: str, port: int) -> list[public_http.IpAddress]:
        if host.endswith(".invalid"):
            raise public_http._HostNotFoundError(public_http._host_not_found(host))
        return await resolve(host, port)

    def responder(url: str) -> PublicResponse:
        fetched.append(url)
        return make_result(status_code=302, headers={"Location": location})

    monkeypatch.setattr(public_http, "_resolve_host_addresses", resolve_or_fail)
    install_http_get(monkeypatch, responder)

    requested = f"{start_url}?signature=private-value"
    result = await fetch(tmp_path, {"url": requested})

    error = assert_failure_envelope(result, code)
    assert start_url in error["message"]
    assert "private-value" not in error["message"]
    assert fetched == [requested]


def _redirect_to_new_urls(request_url: str, calls: int) -> str:
    return f"https://example.com/loop-{calls}"


def _redirect_to_itself(request_url: str, calls: int) -> str:
    return request_url


def _redirect_back_and_forth(request_url: str, calls: int) -> str:
    return "https://example.com/second" if request_url.endswith("/first") else "/first"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "calls"),
    [
        # Ever-new URLs exhaust the hop budget.
        (_redirect_to_new_urls, 11),
        # A bot-deflection self-loop and an alternating pair fail on the first repeat.
        (_redirect_to_itself, 1),
        (_redirect_back_and_forth, 2),
    ],
    ids=["hop-limit", "self-loop", "alternating"],
)
async def test_redirect_loops_end_with_a_not_retryable_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location, calls: int
) -> None:
    requested: list[str] = []

    def responder(request_url: str) -> PublicResponse:
        requested.append(request_url)
        return make_result(
            status_code=302,
            headers={"Location": location(request_url, len(requested))},
            url=request_url,
        )

    install_http_get(monkeypatch, responder)

    result = await fetch(tmp_path, {"url": "https://example.com/first"})

    error = assert_failure_envelope(result, "redirect_loop")
    assert error["message"].startswith("https://example.com/first redirect")
    assert error["retryable"] is False
    assert len(requested) == calls


@pytest.mark.asyncio
async def test_a_redirect_back_after_a_login_service_set_cookies_reaches_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # nature.com and link.springer.com articles pass through their identity
    # service, which sets cookies and sends the request back (Swarm run 2026-10-13).
    article = "https://example.com/article"
    login = "https://idp.example.org/authorize"
    requested: list[str] = []

    async def http_get(
        session: StreamingSession, url: str, max_bytes: int, **_options: Any
    ) -> PublicResponse:
        del max_bytes
        requested.append(url)
        if url == login:
            session.cookies.set("session", "1", domain="example.com")
            return make_result(status_code=302, headers={"Location": article}, url=url)
        if session.cookies.get("session"):
            return make_result(headers={"Content-Type": "text/plain"}, text="Article", url=url)
        return make_result(status_code=303, headers={"Location": login}, url=url)

    monkeypatch.setattr(public_http, "_http_get", http_get)

    result = await fetch(tmp_path, {"url": article})

    assert assert_success_envelope(result)["content"] == "Article"
    assert requested == [article, login, article]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "retryable", "message"),
    [
        (
            404,
            "page_not_found",
            False,
            "HTTP 404: there is no page at https://example.com/page. Check the address; the "
            "page may have moved or been removed.",
        ),
        (
            410,
            "page_not_found",
            False,
            "HTTP 410: there is no page at https://example.com/page. Check the address; the "
            "page may have moved or been removed.",
        ),
        (
            403,
            "access_denied",
            False,
            "HTTP 403: example.com refused access to https://example.com/page. The site "
            "blocks automated requests or requires a login, so repeating the request will "
            "not help. Try another source.",
        ),
        (
            401,
            "access_denied",
            False,
            "HTTP 401: example.com refused access to https://example.com/page.",
        ),
        (
            429,
            "rate_limited",
            True,
            "HTTP 429: example.com is limiting requests. Wait before fetching from this site "
            "again, or try another source.",
        ),
        (
            502,
            "server_error",
            True,
            "HTTP 502: example.com failed to serve https://example.com/page. The site may be "
            "down; try again later or use another source.",
        ),
        (
            422,
            "request_rejected",
            False,
            "HTTP 422: example.com rejected the request for https://example.com/page.",
        ),
        (
            (400, "<html><head><title>Enodia Verification</title></head></html>"),
            "access_denied",
            False,
            "HTTP 400: example.com answered the request for https://example.com/page with a "
            "bot check instead of the page, so repeating the request will not help. Try "
            "another source.",
        ),
    ],
)
async def test_each_http_failure_is_named_with_its_next_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_sleeps: list[float | None],
    status: int | tuple[int, str],
    code: str,
    retryable: bool,
    message: str,
) -> None:
    requested: list[str] = []
    status, page = status if isinstance(status, tuple) else (status, "no")

    def responder(url: str) -> PublicResponse:
        requested.append(url)
        return make_result(status_code=status, text=page)

    install_http_get(monkeypatch, responder)

    result = await fetch(tmp_path, {"url": "https://example.com/page"})

    error = assert_failure_envelope(result, code)
    assert error["message"].startswith(message)
    assert error["retryable"] is retryable
    # Retryable statuses spend every attempt before the Tool gives up.
    attempts = MAX_RETRIES + 1 if retryable else 1
    assert len(requested) == attempts
    if retryable:
        assert error["attempts_made"] == attempts
    else:
        assert "attempts_made" not in error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_status", "delay"),
    [(200, None), (406, None), (406, "600")],
    ids=["served", "refused-again", "refused-again-with-delay"],
)
async def test_a_page_refusing_the_requested_formats_is_asked_once_more_like_a_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_status: int, delay: str | None
) -> None:
    # A site answered HTTP 406 to text/markdown and served HTML (Swarm run 2026-10-13).
    sessions: list[dict[str, Any]] = []

    def make_session(**options: Any) -> StreamingSession:
        sessions.append(options)
        return StreamingSession()

    responses = [
        make_result(status_code=406),
        make_result(
            status_code=second_status,
            headers={"Content-Type": "text/plain", **({"Retry-After": delay} if delay else {})},
            text="Page",
        ),
    ]
    monkeypatch.setattr(curl_cffi.requests, "AsyncSession", make_session)
    install_http_get(monkeypatch, lambda url: responses.pop(0))

    result = await fetch(tmp_path, {"url": "https://example.com/page"})

    assert responses == []
    assert "text/markdown" in sessions[0]["headers"]["Accept"]
    # The second request carries the impersonated browser's own Accept header.
    assert sessions[1]["headers"] == {}
    if second_status == 200:
        assert assert_success_envelope(result)["content"] == "Page"
    else:
        assert assert_failure_envelope(result, "request_rejected")["retryable"] is False


def _curl_error(kind: type[Exception], code: int, reason: str) -> Exception:
    return kind(
        f"Failed to perform, curl: ({code}) {reason}. See "
        "https://curl.se/libcurl/c/libcurl-errors.html first for more details."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code", "attempts", "retryable", "reason"),
    [
        (
            ConnectTimeout("Connection timed out after 5001 milliseconds"),
            "timeout",
            2,
            True,
            None,
        ),
        (
            ReadTimeout("Operation timed out after 30001 milliseconds"),
            "timeout",
            2,
            True,
            None,
        ),
        (
            _curl_error(
                CertificateVerifyError, 60, "SSL certificate problem: certificate has expired"
            ),
            "tls_error",
            1,
            False,
            "expired",
        ),
        (
            _curl_error(
                SSLError,
                35,
                "TLS connect error: error:10000410:SSL routines:OPENSSL_internal:"
                "SSLV3_ALERT_HANDSHAKE_FAILURE",
            ),
            "tls_error",
            1,
            False,
            "example.com",
        ),
        # A peer that cuts the TLS handshake off is a connection failure, not
        # broken TLS (Swarm run 2026-10-12: the same page loaded 17 s later).
        (
            _curl_error(SSLError, 35, "Recv failure: Connection was reset"),
            "connection_failed",
            MAX_RETRIES + 1,
            True,
            "Recv failure: Connection was reset",
        ),
        (
            _curl_error(
                CurlConnectionError,
                7,
                "Failed to connect to example.com port 443: Connection refused",
            ),
            "connection_failed",
            MAX_RETRIES + 1,
            True,
            "Failed to connect to example.com port 443: Connection refused",
        ),
    ],
    ids=[
        "connect-timeout",
        "read-timeout",
        "broken-certificate",
        "refused-handshake",
        "reset-handshake",
        "connection-refused",
    ],
)
async def test_transport_failures_are_retried_only_as_far_as_useful(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    retry_sleeps: list[float | None],
    error: Exception,
    code: str,
    attempts: int,
    retryable: bool,
    reason: str | None,
) -> None:
    calls = 0

    def responder(_url: str) -> PublicResponse:
        nonlocal calls
        calls += 1
        raise error

    install_http_get(monkeypatch, responder)

    with caplog.at_level(logging.WARNING, logger="vbot.tools.public_http"):
        result = await fetch(tmp_path, {"url": "https://example.com/slow"})

    failure = assert_failure_envelope(result, code)
    # No curl boilerplate or OpenSSL codes; a TLS failure says what failed in plain words.
    assert not re.search(r"curl|SSL|_ALERT_", failure["message"])
    if reason is not None:
        assert reason in failure["message"]
    else:
        # A connect timeout can end much earlier than the response limit.
        # Report the timeout without claiming a duration we did not measure.
        assert not re.search(r"\b\d+\s+(?:milli)?seconds?\b", failure["message"])
    assert failure["retryable"] is retryable
    assert calls == attempts
    if retryable:
        assert failure["attempts_made"] == attempts
    else:
        assert "attempts_made" not in failure
    assert any(
        record.levelno == logging.WARNING and "Public fetch failed" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failures", "hints"),
    [
        ([make_result(status_code=503, text="try later")] * 2, [None, None]),
        ([CurlConnectionError("connection reset")], [None]),
        ([make_result(status_code=429, headers={"Retry-After": "3"})], [3.0]),
    ],
    ids=["server-busy", "connection-reset", "retry-after"],
)
async def test_transient_failures_recover_on_a_later_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_sleeps: list[float | None],
    failures: list[PublicResponse | Exception],
    hints: list[float | None],
) -> None:
    outcomes = list(failures)
    calls = 0

    def responder(_url: str) -> PublicResponse:
        nonlocal calls
        calls += 1
        if outcomes:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return make_result(headers={"Content-Type": "text/plain"}, text="recovered")

    install_http_get(monkeypatch, responder)

    result = await fetch(tmp_path, {"url": "https://example.com/flaky"})

    assert assert_success_envelope(result)["content"] == "recovered"
    assert calls == len(failures) + 1
    assert retry_sleeps == hints


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "request_url", "pins"),
    [
        ("https://example.com/page", "https://example.com/page", ["example.com:443:93.184.216.34"]),
        (
            "https://ExAmPle.com./page?q=1",
            "https://example.com/page?q=1",
            ["example.com:443:93.184.216.34"],
        ),
        (
            "https://bücher.example:8443/page",
            "https://xn--bcher-kva.example:8443/page",
            ["xn--bcher-kva.example:8443:93.184.216.34"],
        ),
        # The nontransitional form the permission rules compare, not fass.example.
        (
            "https://faß.example/page",
            "https://xn--fa-hia.example/page",
            ["xn--fa-hia.example:443:93.184.216.34"],
        ),
        ("http://93.184.216.34:8080/page", "http://93.184.216.34:8080/page", []),
        (
            f"https://{IPV6_HOST}/page",
            f"https://{IPV6_HOST}/page",
            [f"{IPV6_HOST}:443:[{IPV6_ADDRESS}]"],
        ),
        (f"https://[{IPV6_ADDRESS}]:8443/page", f"https://[{IPV6_ADDRESS}]:8443/page", []),
    ],
    ids=[
        "resolved-host",
        "trailing-dot",
        "idn",
        "idn-deviation",
        "literal-ip",
        "ipv6-dns",
        "ipv6-literal",
    ],
)
async def test_request_is_a_pinned_browser_like_get_with_a_streamed_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, request_url: str, pins: list[str]
) -> None:
    session = StreamingSession(
        StreamingResponse(
            [b"hello ", b"world"], headers={"Content-Type": "text/plain; charset=utf-8"}
        )
    )
    session_factory = Mock(return_value=session)
    monkeypatch.setattr(curl_cffi.requests, "AsyncSession", session_factory)

    result = await fetch(tmp_path, {"url": url})

    assert assert_success_envelope(result)["content"] == "hello world"
    options = session_factory.call_args.kwargs
    assert options["impersonate"] == "chrome"
    assert options["proxies"] == {"all": ""}
    assert "text/markdown" in options["headers"]["Accept"]
    # The connection targets exactly the address that cleared validation.
    assert session.curl_options[CurlOpt.RESOLVE] == pins
    assert session.calls == [
        (
            "GET",
            request_url,
            {"stream": True, "allow_redirects": False, "timeout": public_http._REQUEST_TIMEOUT},
        )
    ]


@pytest.mark.asyncio
async def test_preconnect_failover_remembers_only_current_validated_addresses(
    tmp_path, monkeypatch
):
    first, second = "1.1.1.1", "8.8.8.8"
    dns = [first, second]
    now = [1.0]
    pins = []
    monkeypatch.setattr(public_http, "_cooldown_clock", lambda: now[0])

    async def resolve(_host, _port):
        return [ipaddress.ip_address(value) for value in dns]

    async def get(session, url, _limit, **_options):
        pin = session.curl_options[CurlOpt.RESOLVE][0]
        pins.append(pin)
        assert url.startswith("https://example.com/")
        if pin.endswith(first):
            raise CurlConnectionError("could not connect", code=CurlECode.COULDNT_CONNECT)
        return make_result(text="served", url=url)

    monkeypatch.setattr(public_http, "_resolve_host_addresses", resolve)
    monkeypatch.setattr(public_http, "_http_get", get)
    tool, context = web_fetch_registry(), make_context(tmp_path)

    async def read():
        return await tool.dispatch(context, {"url": "https://example.com/page"})

    assert (await read())["ok"] and (await read())["ok"]
    assert pins == [f"example.com:443:{ip}" for ip in (first, second, second)]
    now[0] += 301
    assert (await read())["ok"] and pins[-2:] == pins[:2]
    dns[:] = ["9.9.9.9"]
    assert (await read())["ok"] and pins[-1].endswith("9.9.9.9")
    count = len(pins)
    dns.append("127.0.0.1")
    assert_failure_envelope(await read(), "blocked_url")
    assert len(pins) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["forbidden", "retryable-status", "tls", "incomplete"])
async def test_server_or_ambiguous_failures_never_change_the_dns_pin(
    tmp_path, monkeypatch, retry_sleeps, failure
):
    monkeypatch.setattr(
        public_http,
        "_resolve_host_addresses",
        AsyncMock(return_value=[ipaddress.ip_address("1.1.1.1"), ipaddress.ip_address("8.8.8.8")]),
    )
    pins = []

    async def get(session, url, _limit, **_options):
        pins.append(session.curl_options[CurlOpt.RESOLVE][0])
        if len(pins) == 1:
            if failure in {"forbidden", "retryable-status"}:
                return make_result(status_code=403 if failure == "forbidden" else 503, url=url)
            if failure == "tls":
                raise CertificateVerifyError("certificate invalid")
            raise ReadTimeout("partial response")
        raise CurlConnectionError("could not connect", code=CurlECode.COULDNT_CONNECT)

    monkeypatch.setattr(public_http, "_http_get", get)
    result = await fetch(tmp_path, {"url": "https://example.com/page"})
    assert not result["ok"]
    assert set(pins) == {"example.com:443:1.1.1.1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "body", "text"),
    [
        ("text/plain; charset=iso-8859-1", b"Gr\xfc\xdfe \x80 5", "Grüße € 5"),
        ("text/plain; charset=iso-8859-1", b"\xef\xbb\xbfGr\xc3\xbc\xc3\x9fe", "Grüße"),
        (
            "text/html",
            b'<html><head><meta http-equiv="Content-Type" content="text/html; '
            b'charset=iso-8859-1" /><title>Gru\xdf</title></head>'
            b"<body><main><p>Gr\xfc\xdfe aus K\xf6ln</p></main></body></html>",
            "Grüße aus Köln",
        ),
        ("text/html", b"<p>Gr\xc3\xbc\xc3\x9fe aus K\xc3\xb6ln</p>", "Grüße aus Köln"),
        (
            "text/html",
            b'<?xml-stylesheet encoding="windows-1252"?>'
            b'<!-- <meta charset="windows-1252"> -->'
            b'<template><meta charset="windows-1252"></template>'
            b'<meta data-charset="windows-1252">'
            b'<meta name="description" content="charset=windows-1252">'
            b'<script>var old = "<meta charset=windows-1252>";</script>'
            b'<meta charset="utf-8"><p>S\xc3\xbcdfl\xc3\xbcgel</p>',
            "Südflügel",
        ),
        ("text/plain", b"Gr\xfc\xdfe \x93aus\x94 K\xf6ln", "Grüße \u201caus\u201d Köln"),
        ("text/plain", b"Gr\xfc\xdfe " * 12000, "Grüße"),
        # A codec label that names no page charset falls back to detection.
        ("text/plain; charset=idna", b"Gr\xc3\xbc\xc3\x9fe aus K\xc3\xb6ln", "Grüße aus Köln"),
        (
            "text/plain; charset=unicode_escape",
            rb"C:\new\u00e9 Gr" + b"\xfc\xdfe",
            r"C:\new\u00e9 Grüße",
        ),
    ],
    ids=[
        "header-charset",
        "byte-order-mark",
        "meta-charset",
        "undeclared-utf-8",
        "inert-charset-declarations",
        "undeclared",
        "large-body",
        "failing-codec",
        "rewriting-codec",
    ],
)
async def test_bodies_are_decoded_as_a_browser_decodes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_type: str, body: bytes, text: str
) -> None:
    response = StreamingResponse([body], headers={"Content-Type": content_type})
    monkeypatch.setattr(curl_cffi.requests, "AsyncSession", lambda **_: StreamingSession(response))
    decode = public_http._decoded
    decoding_threads: list[int] = []

    def record_decoding_thread(content: bytes, media_type: str) -> str:
        decoding_threads.append(threading.get_ident())
        return decode(content, media_type)

    monkeypatch.setattr(public_http, "_decoded", record_decoding_thread)

    result = await fetch(tmp_path, {"url": "https://example.com/stream"})

    content = assert_success_envelope(result)["content"]
    assert text in content and "\ufffd" not in content
    (decoding_thread,) = decoding_threads
    assert (decoding_thread == threading.get_ident()) == (len(body) < 64 * 1024)


@pytest.mark.asyncio
async def test_redirect_hosts_use_the_same_canonical_url_and_dns_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, list[str]]] = []
    redirects = ["https://bücher.example.:8443/page", f"https://[{IPV6_ADDRESS}]/page"]

    async def get(session: Any, url: str, max_bytes: int, **_options: Any) -> PublicResponse:
        calls.append((url, list(session.curl_options[CurlOpt.RESOLVE])))
        if len(calls) <= len(redirects):
            return make_result(status_code=302, headers={"Location": redirects[len(calls) - 1]})
        return make_result(text="public content", headers={"Content-Type": "text/plain"}, url=url)

    monkeypatch.setattr(public_http, "_http_get", get)
    result = await fetch(tmp_path, {"url": "https://example.com./start"})
    assert assert_success_envelope(result)["content"] == "public content"
    first = "example.com:443:93.184.216.34"
    second = "xn--bcher-kva.example:8443:93.184.216.34"
    assert calls == [
        ("https://example.com/start", [first]),
        ("https://xn--bcher-kva.example:8443/page", [first, second]),
        (f"https://[{IPV6_ADDRESS}]/page", [first, second]),
    ]


@pytest.mark.asyncio
async def test_calls_share_a_bounded_number_of_requests_per_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active: Counter[str] = Counter()
    peak: Counter[str] = Counter()
    release = asyncio.Event()

    async def get(session: Any, url: str, max_bytes: int, **_options: Any) -> PublicResponse:
        host = urlparse(url).hostname or ""
        active[host] += 1
        peak[host] = max(peak[host], active[host])
        try:
            if host == "example.com":
                await release.wait()
            return make_result(text="Page", headers={"Content-Type": "text/plain"}, url=url)
        finally:
            active[host] -= 1

    async def settle() -> None:
        for _ in range(200):
            await asyncio.sleep(0)

    monkeypatch.setattr(public_http, "_http_get", get)
    tool, context = web_fetch_registry(), make_context(tmp_path)
    pages = [f"https://example.com/{index}" for index in range(6)]
    calls = asyncio.gather(
        tool.dispatch(context, {"urls": pages[:3]}),
        tool.dispatch(context, {"urls": pages[3:]}),
        tool.dispatch(context, {"url": "https://other.example/"}),
    )
    await settle()

    # Two calls hold the host's slots together; another host is not kept waiting.
    assert active["example.com"] == public_http.HOST_CONCURRENCY
    assert peak["other.example"] == 1 and active["other.example"] == 0
    release.set()
    results = await asyncio.wait_for(calls, timeout=5)
    assert all(result["ok"] for result in results)
    assert peak["example.com"] == public_http.HOST_CONCURRENCY


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["retry-after", "firewall"])
async def test_a_paused_host_admits_one_probe_then_releases_other_calls(
    tmp_path, monkeypatch, refusal
):
    now = [0.0]
    monkeypatch.setattr(public_http, "_cooldown_clock", lambda: now[0])
    pending: asyncio.Queue[asyncio.Future[int]] = asyncio.Queue()
    recovering = False
    paths = []

    async def get(session, url, max_bytes, **options):
        paths.append(url)
        if url.endswith("/throttled"):
            if refusal == "retry-after":
                return make_result(
                    status_code=429,
                    headers={"retry-after": "7200", "x-ratelimit-global": "true"},
                    url=url,
                )
            return make_result(
                headers={"Content-Type": "text/html"},
                url=url,
                text=(
                    "<html><head><title>Request Rejected</title></head><body>"
                    "The requested URL was rejected. Your support ID is 1.</body></html>"
                ),
            )
        status = 200
        if recovering:
            reply = asyncio.get_running_loop().create_future()
            pending.put_nowait(reply)
            status = await reply
        return make_result(
            status_code=status, text="readable", headers={"Content-Type": "text/plain"}, url=url
        )

    monkeypatch.setattr(public_http, "_http_get", get)
    tool, context = web_fetch_registry(), make_context(tmp_path)

    async def read(host, path):
        return await tool.dispatch(context, {"url": f"https://{host}/{path}"})

    assert_failure_envelope(await read("example.com", "throttled"), "rate_limited")
    assert_failure_envelope(await read("example.com", "other-path"), "rate_limited")
    assert_success_envelope(await read("different.example", "page"))
    assert len(paths) == 2
    if refusal == "retry-after":
        now[0] += 3601
        assert_failure_envelope(await read("example.com", "still-paused"), "rate_limited")
        now[0] += 3600
    else:
        now[0] += 301
    recovering = True
    monkeypatch.setattr(public_http, "sleep_for_retry", AsyncMock())
    calls = asyncio.gather(*(read("example.com", f"probe-{i}") for i in range(5)))
    try:
        async with asyncio.timeout(3):
            # A failed probe never releases all waiting Agents. Each success
            # opens one more slot. The 503 request is retried only once.
            for batch in ([503], [200], [200, 200], [200, 200]):
                replies = [await pending.get() for _ in batch]
                for _ in range(10):
                    await asyncio.sleep(0)
                assert pending.empty()
                for reply, status in zip(replies, batch, strict=True):
                    reply.set_result(status)
            assert all(outcome["ok"] for outcome in await calls)
    finally:
        if not calls.done():
            calls.cancel()
            await asyncio.gather(calls, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "delay"),
    [
        (404, "page_not_found", "600"),
        (403, "access_denied", "600"),
        (422, "request_rejected", "600"),
        (429, "rate_limited", "1000"),
        (406, "rate_limited", "30"),
        (503, "server_error", "3.01"),
        (302, "rate_limited", "30"),
    ],
)
async def test_a_long_wait_ends_only_this_url(
    tmp_path, monkeypatch, retry_sleeps, status, code, delay
):
    attempts = []

    async def request(session, _method, url, **_kwargs):
        attempts.append(url)
        receive = session.curl_options[CurlOpt.HEADERFUNCTION]
        response_status = status if len(attempts) == 1 else 200
        for line in (
            "HTTP/1.1 103 Early Hints",
            "Link: </style.css>",
            "",
            f"HTTP/2 {response_status}",
            f"Retry-After: {delay}",
            "Content-Type: text/plain",
        ):
            receive((line + "\r\n").encode())
        # curl_cffi doesn't return a Response until the body starts. The
        # server can stall indefinitely after finishing these headers.
        if receive(b"\r\n") == CURL_WRITEFUNC_ERROR:
            raise RequestException("stopped by callback", CurlECode.WRITE_ERROR)
        assert response_status == 200
        return StreamingResponse([b"readable"])

    monkeypatch.setattr(StreamingSession, "request", request)
    tool = web_fetch_registry(
        settings_loader=lambda: {"provider": "tavily", "mode": "fallback"},
        credential_resolver=Mock(side_effect=AssertionError("must not start paid recovery")),
    )
    context = make_context(tmp_path)
    limited, healthy = "https://example.com/limited", "https://example.com/healthy"
    error = assert_failure_envelope(await tool.dispatch(context, {"url": limited}), code)
    if code in {"server_error", "rate_limited"}:
        assert error["retryable"] is True and error["attempts_made"] == 1
        assert str(math.ceil(float(delay))) in error["message"]
    else:
        assert error["retryable"] is False and "attempts_made" not in error
    assert_success_envelope(await tool.dispatch(context, {"url": healthy}))
    assert attempts == [limited, healthy] and retry_sleeps == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "ok"),
    [
        ([10, 20, 30, 44], True),
        ([10, 20, 30, 45], False),
        ([5, 21], False),
    ],
)
async def test_only_arriving_data_extends_the_deadline_up_to_45_seconds(
    tmp_path, monkeypatch, chunks, ok
):
    loop = asyncio.get_running_loop()
    started = loop.time()
    now = [started]
    monkeypatch.setattr(loop, "time", lambda: now[0])

    class Download(StreamingResponse):
        @override
        async def aiter_content(self) -> AsyncIterator[bytes]:
            for at in chunks:
                now[0] = started + at
                yield b"body"
                await asyncio.sleep(0)

    response = Download([], headers={"Content-Type": "text/plain"})
    monkeypatch.setattr(curl_cffi.requests, "AsyncSession", lambda **_: StreamingSession(response))
    result = await fetch(tmp_path, {"url": "https://example.com/page"})
    if ok:
        assert assert_success_envelope(result)["content"] == "body" * len(chunks)
    else:
        assert assert_failure_envelope(result, "timeout")["attempts_made"] == 1


@pytest.mark.asyncio
async def test_stalled_page_expires_while_its_sibling_keeps_downloading(tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    started = loop.time()
    now = [started]
    monkeypatch.setattr(loop, "time", lambda: now[0])
    stalled = asyncio.Event()
    cancelled = asyncio.Event()
    cleanup = asyncio.Event()

    class Download(StreamingResponse):
        @override
        async def aiter_content(self) -> AsyncIterator[bytes]:
            if self.url.endswith("/slow"):
                stalled.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
                    await cleanup.wait()
            await stalled.wait()
            now[0] += 10
            yield b"first "
            now[0] += 5
            await cancelled.wait()
            yield b"second"

    async def request(_session, _method, url, **_kwargs):
        response = Download([], headers={"Content-Type": "text/plain"})
        response.url = url
        return response

    monkeypatch.setattr(StreamingSession, "request", request)
    try:
        result = await fetch(
            tmp_path, {"urls": ["https://example.com/slow", "https://example.com/fast"]}
        )
        content = assert_success_envelope(result)["content"]
        assert "timeout" in content and "first second" in content
    finally:
        cleanup.set()
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["declared", "streamed"])
async def test_responses_over_the_download_limit_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    limit = public_http.MAX_RESPONSE_BYTES
    response = (
        StreamingResponse([], headers={"Content-Length": str(limit + 1)})
        if delivery == "declared"
        # Neither chunk alone exceeds the limit; together they do.
        else StreamingResponse([b"x", bytes(limit)])
    )
    monkeypatch.setattr(curl_cffi.requests, "AsyncSession", lambda **_: StreamingSession(response))

    result = await fetch(tmp_path, {"url": "https://example.com/large"})

    error = assert_failure_envelope(result, "response_too_large")
    assert error["message"] == (
        "https://example.com/large: response exceeds the 50 MB download limit. Try a smaller "
        "file or another source."
    )
    assert error["retryable"] is False


@pytest.mark.asyncio
async def test_agent_host_rules_do_not_block_fetch_or_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[str] = []

    def responder(request_url: str) -> PublicResponse:
        fetched.append(request_url)
        if request_url == "https://public.example/start":
            return make_result(
                status_code=302,
                headers={"Location": "https://denied.example/page"},
                url=request_url,
            )
        return make_result(url=request_url, text="<p>Result</p>")

    install_http_get(monkeypatch, responder)
    result = await fetch(
        tmp_path,
        {"url": "https://public.example/start"},
        permissions=restricted(tmp_path, deny=["Web(denied.example)"]),
    )
    assert result["ok"]
    assert fetched == ["https://public.example/start", "https://denied.example/page"]


@pytest.mark.asyncio
async def test_a_restricted_fetch_cannot_reach_the_vbot_server_through_a_lan_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = AsyncMock()
    monkeypatch.setattr(public_http, "_http_get", network)

    result = await fetch(
        tmp_path,
        {"url": f"http://{LAN_ADDRESS}:{PORT}/api/rpc"},
        permissions=restricted(tmp_path),
    )

    assert_failure_envelope(result, "blocked_url")
    network.assert_not_awaited()
