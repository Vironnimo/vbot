"""web_fetch fetch services: vendor wire contracts and opt-in routing, without paid
network calls. Each service request is billable, so it is never repeated."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

import core.tools._public_http as public_http
from core.tools import _web_fetch_services as services
from tests.core.tools.web_fetch_test_support import (
    fetch,
    install_http_get,
    make_context,
    make_result,
    web_fetch_registry,
)
from tests.core.tools.web_fetch_test_support import stub_dns_resolution as stub_dns_resolution
from tests.core.tools.web_fetch_test_support import stub_http_session as stub_http_session

URL = "https://example.com/article"
TAVILY = "https://api.tavily.com/extract"
EXA = "https://api.exa.ai/contents"
_SERVICE_NOTE = (
    "Saved content covers only the service's extraction; inaccessible or interactive "
    "sections may be missing."
)


def _service(provider: str, mode: str, key: str | None = "fixture-key") -> dict[str, Any]:
    """Registration options selecting one fetch service in Settings."""
    return {
        "credential_resolver": lambda _variable: key,
        "settings_loader": lambda: {"provider": provider, "mode": mode},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,endpoint,response,field",
    [
        (
            "firecrawl",
            "https://api.firecrawl.dev/v2/scrape",
            {
                "success": True,
                "data": {
                    "markdown": "Full page",
                    "metadata": {"title": "Example", "sourceURL": URL},
                },
            },
            "url",
        ),
        ("tavily", TAVILY, {"results": [{"url": URL, "raw_content": "Full page"}]}, "urls"),
        ("exa", EXA, {"results": [{"url": URL, "text": "Full page"}]}, "ids"),
        (
            "parallel",
            "https://api.parallel.ai/v1/extract",
            {"results": [{"url": URL, "full_content": "Full page"}]},
            "urls",
        ),
    ],
)
async def test_preferred_service_gets_one_full_page_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    endpoint: str,
    response: dict[str, Any],
    field: str,
) -> None:
    direct = AsyncMock()
    monkeypatch.setattr(public_http, "_http_get", direct)
    with respx.mock() as router:
        route = router.post(endpoint).respond(json=response)
        result = await fetch(tmp_path, {"url": URL}, **_service(provider, "prefer"))

    assert route.call_count == 1
    request = route.calls[0].request
    payload = json.loads(request.content)
    assert payload[field] == (URL if field == "url" else [URL])
    assert request.headers.get("authorization", request.headers.get("x-api-key")) in {
        "Bearer fixture-key",
        "fixture-key",
    }
    if provider == "firecrawl":
        assert payload["onlyMainContent"] is False and payload["maxAge"] == 0
    elif provider == "tavily":
        assert "query" not in payload and payload["extract_depth"] == "advanced"
    elif provider == "exa":
        assert payload["text"] is True and payload["maxAgeHours"] == 0
    else:
        assert payload["advanced_settings"]["full_content"] is True
    assert result["ok"] and result["data"]["content"] == "Full page"
    assert result["data"]["note"] == _SERVICE_NOTE
    direct.assert_not_awaited()


@pytest.mark.asyncio
async def test_preferred_service_pauses_only_the_refusing_account(tmp_path, monkeypatch):
    now = [1.0]
    key = ["first-key"]
    monkeypatch.setattr("core.tools.web_fetch._route_clock", lambda: now[0])
    install_http_get(monkeypatch, lambda url: make_result(text="Direct content", url=url))
    tool = web_fetch_registry(
        credential_resolver=lambda _: key[0],
        settings_loader=lambda: {"provider": "tavily", "mode": "prefer"},
    )
    context = make_context(tmp_path)
    with respx.mock as routes:
        provider = routes.post(TAVILY).mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "7200"}),
                httpx.Response(200, json={"results": []}),
                httpx.Response(200, json={"results": [{"url": URL, "raw_content": "New account"}]}),
                httpx.Response(200, json={"results": [{"url": URL, "raw_content": "Recovered"}]}),
            ]
        )

        async def read():
            return (await tool.dispatch(context, {"url": URL}))["data"]["content"]

        assert await read() == "Direct content"
        now[0] += 3601
        assert await read() == "Direct content" and provider.call_count == 1
        key[0] = "second-key"
        assert await read() == "Direct content"
        assert await read() == "New account"
        key[0] = "first-key"
        assert await read() == "Direct content" and provider.call_count == 3
        now[0] += 3600
        assert await read() == "Recovered" and provider.call_count == 4


def _time_out(route: respx.Route) -> None:
    route.mock(side_effect=httpx.ReadTimeout("uncertain"))


def _status(status: int) -> Callable[[respx.Route], None]:
    def configure(route: respx.Route) -> None:
        route.respond(status, text="credential-like-body-must-stay-private")

    return configure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "provider", "configure", "max_bytes", "reason"),
    [
        (
            TAVILY,
            "tavily",
            _time_out,
            None,
            "tavily request failed or timed out. It was not automatically repeated; a retry "
            "may be billed again.",
        ),
        (TAVILY, "tavily", _status(401), None, "tavily returned HTTP 401. Check the API key."),
        (
            TAVILY,
            "tavily",
            _status(429),
            None,
            "tavily returned HTTP 429. Check the service quota and account.",
        ),
        (
            TAVILY,
            "tavily",
            _status(503),
            None,
            "tavily returned HTTP 503. Try another source or try later.",
        ),
        (
            EXA,
            "exa",
            lambda route: route.respond(json={"results": []}),
            None,
            "exa could not extract the page.",
        ),
        (
            EXA,
            "exa",
            lambda route: route.respond(content=b"x" * 31),
            30,
            "exa response exceeds the 12 MB limit.",
        ),
    ],
    ids=["timeout", "unauthorized", "quota", "unavailable", "empty", "oversized"],
)
async def test_failed_preferred_service_is_not_repeated_and_direct_fetch_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    provider: str,
    configure: Callable[[respx.Route], None],
    max_bytes: int | None,
    reason: str,
) -> None:
    if max_bytes is not None:
        monkeypatch.setattr(services, "_MAX_BYTES", max_bytes)
    install_http_get(monkeypatch, lambda url: make_result(text="Direct content", url=url))
    with respx.mock() as router:
        route = router.post(endpoint)
        configure(route)
        result = await fetch(tmp_path, {"url": URL}, **_service(provider, "prefer"))

    assert route.call_count == 1
    assert result["ok"] and result["data"]["content"] == "Direct content"
    assert result["data"]["note"] == f"Service unavailable; used direct fetch. {reason}"
    serialized = json.dumps(result)
    assert "fixture-key" not in serialized and "credential-like" not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "status"), [("fallback", 403), ("fallback", 429), ("prefer", 403)]
)
async def test_service_page_is_saved_and_followups_never_bill_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, status: int
) -> None:
    monkeypatch.setattr(public_http, "sleep_for_retry", AsyncMock())
    install_http_get(monkeypatch, lambda url: make_result(status_code=status, url=url))
    tool = web_fetch_registry(**_service("tavily", mode))
    context = make_context(tmp_path)
    page = {"results": [{"url": URL, "raw_content": "Service content " * 1000}]}
    with respx.mock() as router:
        route = router.post(TAVILY).respond(json=page)
        first = await tool.dispatch(context, {"url": URL})
        assert first["ok"] and first["data"]["content"].startswith("Service content")
        found = re.search(r"Continue with (\{.*?\})", first["data"]["more"])
        assert found is not None
        second = await tool.dispatch(context, json.loads(found[1]))

    assert second["ok"] and second["data"]["content"].startswith("Service content")
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "  "], ids=["missing", "blank"])
async def test_failed_recovery_keeps_the_direct_failure_and_adds_the_service_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str | None,
) -> None:
    install_http_get(monkeypatch, lambda url: make_result(status_code=403, url=url))

    result = await fetch(tmp_path, {"url": URL}, **_service("firecrawl", "fallback", key=key))

    assert result["error"]["code"] == "access_denied"
    assert result["error"]["message"].endswith(
        "source. The firecrawl fetch service also failed: The firecrawl fetch "
        "service is selected in Settings, but its API key (FIRECRAWL_API_KEY) is not set. "
        "Tell the user: they can enter the key in Settings under Web page reading, or set "
        "the service back to Direct there."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "block",
    [
        {"status_code": 429, "headers": {"X-RateLimit-Global": "true", "Retry-After": "600"}},
        {
            "headers": {"Content-Type": "text/html"},
            "text": "<!--" + "x" * 8192 + "--><title>Request Rejected</title>"
            "<p>The requested URL was rejected. "
            "Your support ID is: 1234567890</p>",
        },
    ],
    ids=["global-rate-limit", "firewall"],
)
async def test_host_pause_covers_all_fetch_modes_and_preserves_saved_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: dict[str, Any]
) -> None:
    now = [0.0]
    monkeypatch.setattr(public_http, "_cooldown_clock", lambda: now[0])
    direct_calls = []
    next_url = f"{URL}/after-pause"

    def get(url: str) -> public_http.PublicResponse:
        direct_calls.append(url)
        if url == URL:
            return make_result(text="Saved before the pause", url=url)
        if url == next_url:
            return make_result(status_code=403, url=url)
        return make_result(**block, url=url)

    install_http_get(monkeypatch, get)
    settings = {"provider": "tavily", "mode": "fallback"}
    tool = web_fetch_registry(settings_loader=lambda: settings, credential_resolver=lambda _: "key")
    context = make_context(tmp_path)
    with respx.mock(assert_all_called=False) as router:
        service = router.post(TAVILY)
        saved = await tool.dispatch(context, {"url": URL})
        for path, mode in [("first", "fallback"), ("second", "fallback"), ("third", "prefer")]:
            settings["mode"] = mode
            failure = await tool.dispatch(context, {"url": f"{URL}/{path}"})
            assert failure["error"]["code"] == "rate_limited"
        stored = await tool.dispatch(context, {"ref": saved["data"]["ref"]})
        assert stored["data"]["content"] == "Saved before the pause"
        assert direct_calls == [URL, f"{URL}/first"]
        assert not service.called

        now[0] += 601
        settings["mode"] = "fallback"
        service.respond(json={"results": [{"url": next_url, "raw_content": "Recovered"}]})
        recovered = await tool.dispatch(context, {"url": next_url})
    assert recovered["data"]["content"] == "Recovered"
    assert direct_calls[-1] == next_url and service.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "status", "location", "options"),
    [
        ("http://127.0.0.1/", 200, None, _service("tavily", "fallback")),
        (URL, 302, "http://127.0.0.1/", _service("tavily", "fallback")),
        (URL, 302, "https://user:password@public.example/", _service("tavily", "fallback")),
        (URL, 404, None, _service("tavily", "fallback")),
        # Direct stays the default even when a service key exists.
        (URL, 403, None, {"credential_resolver": lambda _variable: "fixture-key"}),
    ],
    ids=["private", "redirect-private", "redirect-credentials", "missing", "default-direct"],
)
async def test_no_service_for_blocked_targets_missing_pages_or_direct_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    status: int,
    location: str | None,
    options: dict[str, Any],
) -> None:
    install_http_get(
        monkeypatch,
        lambda target: make_result(
            status_code=status,
            headers={"location": location} if location else {},
            text="Blocked",
            url=target,
        ),
    )
    with respx.mock(assert_all_called=False) as router:
        route = router.post(TAVILY).respond(json={})
        result = await fetch(tmp_path, {"url": url}, **options)

    assert not result["ok"]
    assert route.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("at_limit", [False, True])
async def test_redirect_retry_and_paid_recovery_share_one_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at_limit: bool
) -> None:
    loop = asyncio.get_running_loop()
    now = [loop.time()]
    monkeypatch.setattr(loop, "time", lambda: now[0])
    monkeypatch.setattr(public_http, "sleep_for_retry", AsyncMock())
    statuses = iter([302, 503, 403])

    def get(url: str) -> public_http.PublicResponse:
        now[0] += 5 if at_limit else 4
        return make_result(status_code=next(statuses), headers={"Location": "/other"}, url=url)

    install_http_get(monkeypatch, get)

    def service(request: httpx.Request) -> httpx.Response:
        now[0] += 4
        return httpx.Response(200, json={"results": [{"url": URL, "raw_content": "Too late"}]})

    with respx.mock(assert_all_called=False) as routes:
        route = routes.post(TAVILY).mock(side_effect=service)
        result = await fetch(tmp_path, {"url": URL}, **_service("tavily", "fallback"))
        assert route.call_count == (0 if at_limit else 1)
    error = result["error"]
    assert error["code"] == "timeout"
    assert error["retryable"] is at_limit
    assert error["attempts_made"] == (3 if at_limit else 4)


@pytest.mark.asyncio
async def test_cancellation_propagates_without_direct_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    direct = AsyncMock()
    monkeypatch.setattr(public_http, "_http_get", direct)
    requests: list[httpx.Request] = []

    def cancel(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise asyncio.CancelledError

    # respx records no call when the side effect cancels, so count requests here.
    with respx.mock(assert_all_called=False) as router:
        router.post("https://api.parallel.ai/v1/extract").mock(side_effect=cancel)
        with pytest.raises(asyncio.CancelledError):
            await fetch(tmp_path, {"url": URL}, **_service("parallel", "prefer"))

    assert len(requests) == 1
    direct.assert_not_awaited()
