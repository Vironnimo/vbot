"""web_search registration, Settings and calls: the advertised schema, clear calls
written for other search Tools, refusals before searching, and the result view."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from core.tools.contracts import ToolContractError
from core.tools.tools import ToolDefinitionProfileContext, ToolRegistry
from core.tools.web_search import (
    WEB_SEARCH_TOOL_DESCRIPTION,
    WEB_SEARCH_TOOL_NAME,
    WEB_SEARCH_TOOL_PARAMETERS,
    register_web_search_tool,
)
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.web_search_test_support import (
    BRAVE_ENDPOINT,
    DUCKDUCKGO_ENDPOINT,
    TAVILY_ENDPOINT,
    assert_failure_envelope,
    assert_success_envelope,
    make_context,
    request_json,
    result_urls,
    search,
    web_search_registry,
    without_result_notice,
)


@pytest.mark.asyncio
async def test_configured_fallback_preserves_filters_and_pauses_the_refusing_account(
    tmp_path, monkeypatch
):
    now = [10.0]
    monkeypatch.setattr("core.tools.web_search._clock", lambda: now[0])
    settings = {"provider": "brave", "fallback_provider": "tavily"}
    tool = web_search_registry(settings)
    context = make_context(tmp_path)
    query = {"query": "birds", "domains": ["example.org"], "recency": "week"}
    with respx.mock as routes:
        primary = routes.get(BRAVE_ENDPOINT).mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "7200"}),
                httpx.Response(200, json={"web": {"results": []}}),
                httpx.Response(401, json={}),
            ]
        )
        backup = routes.post(TAVILY_ENDPOINT).respond(200, json={"results": []})
        for _ in range(2):
            assert_success_envelope(await tool.dispatch(context, query))
        assert primary.call_count == 1 and backup.call_count == 2
        for call in backup.calls:
            assert request_json(call.request)["include_domains"] == ["example.org"]
            assert request_json(call.request)["time_range"] == "week"
        now[0] += 3601
        settings["fallback_provider"] = "duckduckgo"
        # This provider cannot satisfy a time window. No request goes to it.
        duck = routes.get(DUCKDUCKGO_ENDPOINT)
        assert_failure_envelope(await tool.dispatch(context, query), "provider_request_failed")
        assert not duck.called
        now[0] += 3600
        assert_success_envelope(await tool.dispatch(context, query))
        settings["fallback_provider"] = "tavily"
        assert_failure_envelope(await tool.dispatch(context, query), "provider_request_failed")
        assert backup.call_count == 2


@pytest.mark.asyncio
async def test_fallback_results_do_not_offer_another_page_of_the_primary_ranking(tmp_path):
    settings = {"provider": "tavily", "fallback_provider": "brave"}
    with respx.mock as routes:
        routes.post(TAVILY_ENDPOINT).respond(503)
        routes.get(BRAVE_ENDPOINT).respond(
            json={
                "web": {"results": [{"title": "Birds", "url": "https://example.org/birds"}]},
                "query": {"more_results_available": True},
            }
        )
        data = assert_success_envelope(
            await search(tmp_path, {"query": "birds"}, settings=settings)
        )

    assert result_urls(data) == ["https://example.org/birds"]
    assert "more" not in data


WEEK_NOTE = (
    "The search requested the past week, the shortest available window covering the "
    "requested period. Check result dates."
)


def _schema_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, item in value.items() for text in [key, *_schema_strings(item)]]
    if isinstance(value, list):
        return [text for item in value for text in _schema_strings(item)]
    return []


@pytest.fixture
def brave() -> Any:
    """Answer Brave searches with results from three sites and record each request."""
    with respx.mock(assert_all_called=False) as router:
        route = router.get(BRAVE_ENDPOINT).mock(
            return_value=httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {"title": "Docs", "url": "https://docs.python.org/3/", "age": "2d"},
                            {"title": "Thread", "url": "https://www.reddit.com/r/python/"},
                            {"title": "News", "url": "https://example.com/news"},
                        ]
                    }
                },
            )
        )
        yield route


def sent(route: Any) -> dict[str, str]:
    assert route.call_count == 1
    return dict(route.calls[0].request.url.params)


def test_registration_advertises_the_search_fields_without_credentials() -> None:
    registry = web_search_registry()

    tool = registry.get("web_search")
    assert tool.name == WEB_SEARCH_TOOL_NAME == "web_search"
    assert tool.description == WEB_SEARCH_TOOL_DESCRIPTION
    assert tool.parameters == WEB_SEARCH_TOOL_PARAMETERS
    assert tool.open_input_schema is True

    [definition] = registry.provider_definitions(["web_search"])
    assert definition["name"] == "web_search"
    assert definition["description"] == WEB_SEARCH_TOOL_DESCRIPTION
    parameters = definition["parameters"]
    assert parameters["type"] == "object"
    assert parameters["required"] == ["query"]
    assert "additionalProperties" not in parameters
    properties = parameters["properties"]
    assert set(properties) == {"query", "domains", "count", "page", "recency"}
    assert properties["domains"]["items"] == {"type": "string", "minLength": 1}
    assert (properties["domains"]["minItems"], properties["domains"]["maxItems"]) == (1, 10)
    assert (properties["count"]["minimum"], properties["count"]["maximum"]) == (1, 20)
    page = properties["page"]
    assert (page["minimum"], page["maximum"], page["default"]) == (1, 10, 1)
    assert properties["recency"]["enum"] == ["day", "week", "month", "year"]
    assert properties["recency"]["description"]
    assert all("default" not in schema for name, schema in properties.items() if name != "page")
    strings = _schema_strings(WEB_SEARCH_TOOL_PARAMETERS)
    for key in ("BRAVE", "TAVILY", "EXA", "SERPER", "FIRECRAWL", "PERPLEXITY"):
        assert all(f"{key}_API_KEY" not in value for value in strings)


@pytest.mark.parametrize(("settings", "named_count"), [({"default_count": 7}, "7"), (None, "12")])
def test_the_agent_sees_the_configured_result_count(settings: Any, named_count: str) -> None:
    registry = web_search_registry(settings)

    [definition] = registry.provider_definitions(
        ["web_search"], profile_context=ToolDefinitionProfileContext(agent_id="agent")
    )
    count = definition["parameters"]["properties"]["count"]
    assert named_count in count["description"]
    assert "default" not in count


def test_row_shows_the_description_or_the_search_words() -> None:
    registry = web_search_registry()

    def primary(arguments: dict[str, Any]) -> list[str]:
        return [
            part["value"] for part in registry.display_for_call("web_search", arguments)["primary"]
        ]

    assert primary({"description": "Find the release notes", "query": "vBot notes"}) == [
        "Find the release notes"
    ]
    assert primary({"q": "vbot"}) == ["vbot"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "label", "key"),
    [
        (None, "Brave Search", "BRAVE_API_KEY"),
        ("perplexity", "Perplexity", "PERPLEXITY_API_KEY"),
        ("firecrawl", "Firecrawl", "FIRECRAWL_API_KEY"),
        ("serper", "Serper", "SERPER_API_KEY"),
        ("tavily", "Tavily", "TAVILY_API_KEY"),
        ("exa", "Exa", "EXA_API_KEY"),
    ],
)
async def test_a_provider_without_its_key_tells_the_user_how_to_set_it_up(
    tmp_path: Path, provider: str | None, label: str, key: str
) -> None:
    result = await search(tmp_path, {"query": "vbot"}, provider=provider, credentials=lambda _: "")

    error = assert_failure_envelope(result, "missing_api_key")
    assert error["message"] == (
        f"Web search is not set up: the selected provider, {label}, needs an API key ({key}). "
        "Tell the user: they can enter the key in Settings under Web search, or choose "
        "another provider there (DuckDuckGo needs no key)."
    )
    assert error["retryable"] is False


@pytest.mark.asyncio
async def test_invalid_settings_are_a_configuration_failure(tmp_path: Path) -> None:
    result = await search(tmp_path, {"query": "vbot"}, settings={"default_count": 0})

    error = assert_failure_envelope(result, "configuration_error")
    assert error["message"] == (
        "Web search settings are invalid (web_search.default_count must be an integer "
        "between 1 and 20). Tell the user to check Settings under Web search."
    )


@pytest.mark.asyncio
async def test_crashing_settings_are_logged_and_a_configuration_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def crash() -> dict[str, Any]:
        raise RuntimeError("settings backend exploded")

    registry = ToolRegistry()
    register_web_search_tool(registry, lambda _key: "key", crash)

    with caplog.at_level(logging.ERROR, logger="vbot.tools.web_search"):
        result = await registry.dispatch(make_context(tmp_path), {"query": "vbot"})

    error = assert_failure_envelope(result, "configuration_error")
    assert error["message"] == (
        "Web search settings are invalid (web_search settings could not be loaded: settings "
        "backend exploded). Tell the user to check Settings under Web search."
    )
    [record] = [
        record
        for record in caplog.records
        if "settings resolver crashed unexpectedly" in record.getMessage()
    ]
    assert record.levelno == logging.ERROR and record.exc_info is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "params"),
    [
        ({"q": "python"}, {"q": "python"}),
        ({"search_query": "python", "num_results": 5}, {"q": "python", "count": "5"}),
        ({"query": ["python"], "maxResults": "5"}, {"q": "python", "count": "5"}),
        ({"query": "python", "limit": 5}, {"q": "python", "count": "5"}),
        ({"query": "python", "numResults": 5}, {"q": "python", "count": "5"}),
        ({"query": "python", "page_number": 2}, {"q": "python", "offset": "1"}),
        ({"query": "python", "freshness": "pw"}, {"q": "python", "freshness": "pw"}),
        ({"query": "python", "time_range": "past_week"}, {"q": "python", "freshness": "pw"}),
        ({"query": "python", "tbs": "qdr:m"}, {"q": "python", "freshness": "pm"}),
        ({"query": "python", "recency": "Last 24 hours"}, {"q": "python", "freshness": "pd"}),
        ({"query": "python", "recency": "past-24-hours"}, {"q": "python", "freshness": "pd"}),
        ({"query": "python", "recency": "7d"}, {"q": "python", "freshness": "pw"}),
        ({"query": "python", "since": "1 year ago"}, {"q": "python", "freshness": "py"}),
        ({"query": "python", "days": 30}, {"q": "python", "freshness": "pm"}),
        (
            {"query": "python", "count": "", "page": None, "recency": "any", "date_after": ""},
            {"q": "python"},
        ),
        ({"query": "python", "domains": ""}, {"q": "python"}),
        ({"query": "python", "domains": []}, {"q": "python"}),
    ],
)
async def test_other_spellings_run_the_same_search(
    tmp_path: Path, brave: Any, arguments: dict[str, Any], params: dict[str, str]
) -> None:
    result = await search(tmp_path, arguments)

    assert_success_envelope(result)
    request = sent(brave)
    assert {key: request[key] for key in params} == params
    for absent in {"offset", "freshness"} - set(params):
        assert absent not in request
    assert "note" not in result["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "query", "data", "read_as"),
    [
        (
            # Claude Code WebSearch
            {
                "query": "asyncio",
                "allowed_domains": ["docs.python.org"],
                "blocked_domains": ["reddit.com"],
            },
            "asyncio site:docs.python.org -site:reddit.com",
            {"domains": "docs.python.org", "excluded_domains": "reddit.com"},
            None,
        ),
        (
            {
                "query": "asyncio",
                "domains": ["docs.python.org", "news.example.com"],
                "exclude_domains": ["example.com"],
            },
            "asyncio (site:docs.python.org OR site:news.example.com) -site:example.com",
            {"domains": "docs.python.org, news.example.com", "excluded_domains": "example.com"},
            None,
        ),
        (
            {"query": "asyncio", "site": "https://docs.python.org/"},
            "asyncio site:docs.python.org",
            {"domains": "docs.python.org"},
            None,
        ),
        (
            {"query": "asyncio", "include_domains": "docs.python.org, example.com"},
            "asyncio (site:docs.python.org OR site:example.com)",
            {"domains": "docs.python.org, example.com"},
            None,
        ),
        (
            # OpenClaw-style deny entries
            {"query": "asyncio", "domain_filter": ["-reddit.com", "*.python.org"]},
            "asyncio site:python.org -site:reddit.com",
            {"domains": "python.org", "excluded_domains": "reddit.com"},
            None,
        ),
        (
            {"query": "asyncio (site:docs.python.org OR site:example.com) -site:reddit.com"},
            "asyncio (site:docs.python.org OR site:example.com) -site:reddit.com",
            {"domains": "docs.python.org, example.com", "excluded_domains": "reddit.com"},
            None,
        ),
        (
            {"query": "asyncio site:docs.python.org/3/library -site:reddit.com"},
            "asyncio site:docs.python.org/3/library -site:reddit.com",
            {"domains": "docs.python.org", "excluded_domains": "reddit.com"},
            "site:docs.python.org/3/library",
        ),
        (
            # An operator backend can search the path alone.
            {"query": "site:docs.python.org/3/library/asyncio-task.html"},
            "site:docs.python.org/3/library/asyncio-task.html",
            {"domains": "docs.python.org"},
            "site:docs.python.org/3/library/asyncio-task.html",
        ),
        (
            {"query": "site:docs.python.org/index.html"},
            "site:docs.python.org/index.html",
            {"domains": "docs.python.org"},
            "site:docs.python.org/index.html",
        ),
        (
            {"query": "(site:docs.python.org/library OR site:example.com/guide)"},
            "(site:docs.python.org/library OR site:example.com/guide)",
            {"domains": "docs.python.org, example.com"},
            "site:example.com/guide",
        ),
        (
            # With several sites the paths are alternatives and add no words.
            {"query": "asyncio (site:docs.python.org/3/library OR site:example.com/docs)"},
            "asyncio (site:docs.python.org/3/library OR site:example.com/docs)",
            {"domains": "docs.python.org, example.com"},
            "site:example.com/docs",
        ),
    ],
)
async def test_site_restrictions_in_any_form_filter_the_results(
    tmp_path: Path,
    brave: Any,
    arguments: dict[str, Any],
    query: str,
    data: dict[str, str],
    read_as: str | None,
) -> None:
    result = await search(tmp_path, arguments)

    assert sent(brave)["q"] == query
    shown = assert_success_envelope(result)
    assert {key: shown[key] for key in data} == data
    assert "reddit.com" not in shown["content"]
    if read_as is None:
        assert "https://docs.python.org/3/" in shown["content"]
        assert "note" not in shown
    else:
        assert read_as in shown["note"]
        assert result_urls(shown) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["brave", "tavily"])
async def test_site_paths_filter_parsed_urls_before_count(tmp_path: Path, provider: str) -> None:
    urls = [
        "https://example.com/repository",
        "https://example.com/Repo",
        "https://example.com/repo/../outside",
        "https://example.com/repo%2Fwrong",
        "https://example.com/repo/private/one",
        "https://other.test/repo",
        "https://example.com/%72epo",
        "https://example.com/repo/child?q=1",
        "https://other.test/docs",
    ]
    hits = [{"title": f"Hit {i}", "url": url} for i, url in enumerate(urls)]
    with respx.mock() as router:
        if provider == "brave":
            router.get(BRAVE_ENDPOINT).respond(200, json={"web": {"results": hits}})
        else:
            router.post(TAVILY_ENDPOINT).respond(200, json={"results": hits})
        result = await search(
            tmp_path,
            {
                "query": (
                    "topic (site:example.com/repo OR site:other.test/docs) "
                    "-site:example.com/repo/private"
                ),
                "count": 3,
            },
            provider=provider,
        )
    assert result_urls(assert_success_envelope(result)) == urls[-3:]


@pytest.mark.asyncio
async def test_agent_host_rules_do_not_filter_search_results(tmp_path: Path, brave: Any) -> None:
    result = await search(
        tmp_path,
        {"query": "asyncio"},
        permissions=restricted(tmp_path, web="listed", deny=["Web(reddit.com)"]),
    )
    shown = assert_success_envelope(result)
    assert result_urls(shown) == [
        "https://docs.python.org/3/",
        "https://www.reddit.com/r/python/",
        "https://example.com/news",
    ]
    assert "note" not in shown


@pytest.mark.asyncio
async def test_site_operators_become_native_filters_for_other_providers(tmp_path: Path) -> None:
    with respx.mock() as router:
        route = router.post(TAVILY_ENDPOINT).respond(
            200,
            json={
                "results": [
                    {"title": "Docs", "url": "https://docs.python.org/3/", "content": "Guide"},
                    {"title": "Leak", "url": "https://other.test/", "content": "Off site"},
                ]
            },
        )
        result = await search(
            tmp_path, {"query": 'asyncio "task group" site:python.org'}, provider="tavily"
        )

        path_only = await search(
            tmp_path, {"query": "site:docs.python.org/index.html"}, provider="tavily"
        )
        assert path_only["ok"] and request_json(route.calls[-1].request)["query"] == "index.html"
        alternative = await search(
            tmp_path,
            {"query": "(site:docs.python.org/a OR site:docs.python.org/b)"},
            provider="tavily",
        )
        assert_failure_envelope(alternative, "invalid_arguments")
        assert route.call_count == 2

    body = request_json(route.calls[0].request)
    assert body["query"] == 'asyncio "task group"'
    assert body["include_domains"] == ["python.org"]
    assert without_result_notice(assert_success_envelope(result)) == {
        "domains": "python.org",
        "content": "1. Docs\nhttps://docs.python.org/3/\nGuide",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "rust site:docs.rs OR python site:docs.python.org",
        "site:docs.rs rust OR python",
        "rust OR python site:docs.python.org",
        "rust site:docs.rs AND site:docs.python.org",
        "rust (site:docs.rs AND site:docs.python.org)",
        "rust NOT site:docs.rs",
        "rust (site:docs.rs OR -site:docs.python.org)",
    ],
)
@pytest.mark.parametrize("provider", ["brave", "tavily", "exa", "firecrawl", "perplexity"])
async def test_branch_specific_sites_are_preserved_or_refused_before_searching(
    tmp_path: Path, brave: Any, query: str, provider: str
) -> None:
    result = await search(tmp_path, {"query": query}, provider=provider)

    if provider == "brave":
        shown = assert_success_envelope(result)
        assert sent(brave)["q"] == query
        assert "domains" not in shown
        assert "excluded_domains" not in shown
    else:
        assert_failure_envelope(result, "invalid_arguments")
        assert brave.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {"query": "rust OR python", "domains": ["docs.rs", "docs.python.org"]},
            "(rust OR python) (site:docs.rs OR site:docs.python.org)",
        ),
        (
            {"query": "rust OR python", "exclude_domains": ["reddit.com"]},
            "(rust OR python) -site:reddit.com",
        ),
        (
            {"query": "(rust OR python) (site:docs.rs OR site:docs.python.org)"},
            "(rust OR python) (site:docs.rs OR site:docs.python.org)",
        ),
        (
            {"query": "(site:docs.rs OR site:docs.python.org) (rust OR python)"},
            "(rust OR python) (site:docs.rs OR site:docs.python.org)",
        ),
        (
            {"query": '"site:docs.rs OR site:docs.python.org"', "domains": ["example.com"]},
            '"site:docs.rs OR site:docs.python.org" site:example.com',
        ),
        (
            {"query": "rust site:docs.rs OR python site:python.org", "domains": ["docs.rs"]},
            "(rust site:docs.rs OR python site:python.org) site:docs.rs",
        ),
    ],
)
async def test_global_filters_apply_to_the_entire_query(
    tmp_path: Path, brave: Any, arguments: dict[str, Any], expected: str
) -> None:
    assert_success_envelope(await search(tmp_path, arguments))
    assert sent(brave)["q"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "domains", "expected_domains"),
    [
        (
            "(rust OR python) (site:docs.rs OR site:docs.python.org)",
            None,
            ["docs.rs", "docs.python.org"],
        ),
        (
            "(site:docs.rs OR site:docs.python.org) (rust OR python)",
            None,
            ["docs.rs", "docs.python.org"],
        ),
        ("python site:docs.python.org", ["python.org"], ["docs.python.org"]),
        ("python site:python.org", ["docs.python.org"], ["docs.python.org"]),
        ("python site:python.org site:python.org", None, ["python.org"]),
        ("python site:python.org AND site:python.org", None, ["python.org"]),
        ("python site:python.org AND site:docs.python.org", None, ["docs.python.org"]),
        (
            "python (site:python.org OR site:docs.rs) (site:docs.python.org OR site:docs.rs)",
            None,
            ["docs.python.org", "docs.rs"],
        ),
    ],
)
async def test_global_sites_retain_their_scope_with_native_filters(
    tmp_path: Path, query: str, domains: list[str] | None, expected_domains: list[str]
) -> None:
    with respx.mock() as router:
        route = router.post(TAVILY_ENDPOINT).respond(200, json={"results": []})
        arguments: dict[str, Any] = {"query": query}
        if domains is not None:
            arguments["domains"] = domains
        assert_success_envelope(await search(tmp_path, arguments, provider="tavily"))
    body = request_json(route.calls[0].request)
    assert body["include_domains"] == expected_domains
    assert body["query"] == ("(rust OR python)" if "rust OR python" in query else "python")


@pytest.mark.asyncio
async def test_disjoint_inline_and_explicit_sites_are_not_broadened(
    tmp_path: Path, brave: Any
) -> None:
    result = await search(tmp_path, {"query": "python site:python.org", "domains": ["docs.rs"]})
    assert_failure_envelope(result, "invalid_arguments")
    assert brave.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "freshness", "note"),
    [
        ({"query": "python", "days": 3}, "pw", WEEK_NOTE),
        ({"query": "python", "recency": "3 days"}, "pw", WEEK_NOTE),
        ({"query": "python", "recency": "week", "days": 5}, "pw", WEEK_NOTE),
        (
            {"query": "python", "days": 400},
            None,
            "Results are not limited by age: the longest available window is the past year, "
            "and the requested period is longer; check result dates.",
        ),
    ],
)
async def test_other_periods_use_the_shortest_covering_window_with_a_note(
    tmp_path: Path, brave: Any, arguments: dict[str, Any], freshness: str | None, note: str
) -> None:
    result = await search(tmp_path, arguments)

    assert sent(brave).get("freshness") == freshness
    assert result["data"]["note"] == note


@pytest.mark.asyncio
async def test_a_start_date_uses_the_shortest_covering_window(tmp_path: Path, brave: Any) -> None:
    start = (datetime.now(UTC) - timedelta(days=10)).date().isoformat()

    result = await search(tmp_path, {"query": "python", "published_after": start})

    assert sent(brave)["freshness"] == "pm"
    data = assert_success_envelope(result)
    assert data["recency"] == "month"
    assert data["note"] == WEEK_NOTE.replace("week", "month")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"queries": ["python asyncio", "python threading"]},
            "web_search runs one query per call; received 2. Make one web_search call per "
            "query; the calls can run at the same time.",
        ),
        (
            {"query": "python", "date_before": "2024-01-01"},
            "web_search cannot return only results published before a date: it can limit "
            "results to the past day, week, month or year (recency). Remove date_before, or "
            "name the period in query, for example 2024.",
        ),
        (
            {"query": "python", "freshness": "2024-01-01to2024-06-30"},
            "web_search cannot limit results to a date range",
        ),
        (
            {"query": "python", "since": "last release"},
            'date_after must be a date such as 2026-09-01; received "last release".',
        ),
        (
            {"query": "python", "date_after": "2026-07-01Z"},
            'date_after must be a date such as 2026-09-01; received "2026-07-01Z".',
        ),
        ({"query": "python", "date_after": "2026-07-01T10:00+05:75"}, "2026-07-01T10:00+05:75"),
        ({"query": "python", "date_after": "0001-01-01T00:00+01:00"}, "0001-01-01T00:00+01:00"),
        (
            {"query": "python", "domains": ["docs.python.org/3/library"]},
            'put "site:docs.python.org/3/library" in query',
        ),
        ({"query": "python", "domains": [{"domain": "example.com"}]}, '"domains[0]" must be'),
        ({"query": "python", "domains": [1]}, '"domains[0]"'),
        ({"query": "python", "domains": 1}, '"domains"'),
        ({"query": "python", "domains": ["https://docs.python.org:8443"]}, "hostname"),
        ({"query": "python", "domains": ["docs.python.org/search?edition=us"]}, "query string"),
        ({"query": "python", "exclude_domains": ["[broken"]}, "hostname"),
        ({"query": "python", "exclude_domains": [True]}, '"exclude_domains[0]"'),
        (
            {"query": "python", "domains": [f"site{index}.example" for index in range(11)]},
            '"domains" allows at most 10 items; received 11.',
        ),
        ({"q": "python", "query": "rust"}, "Conflicting values for query"),
        ({"query": "python", "freshness": "week", "recency": "day"}, "Conflicting values"),
        ({"query": "python", "recency": "decade"}, '"recency" must be one of'),
        ({"query": "python", "recency": "-7d"}, '"recency" must be one of'),
        ({"query": "python", "recency": "1 - 2 days"}, '"recency"'),
        ({"query": "python", "recency": "2-4 hours"}, '"recency"'),
        ({"query": "python", "count": 0}, '"count" must be at least 1; received 0.'),
        ({"query": "python", "count": 21}, '"count" must be at most 20; received 21.'),
        ({"query": "python", "page": 0}, '"page" must be at least 1; received 0.'),
        ({"query": "python", "page": 11}, '"page" must be at most 10; received 11.'),
        *[
            ({"query": "python", field: value}, f'"{field}"')
            for field, value in (
                ("country", "DE"),
                ("language", "de"),
                ("search_depth", "advanced"),
                ("topic", "news"),
                ("searchDepth", "advanced"),
                ("Language", "de"),
            )
        ],
    ],
)
async def test_unclear_or_impossible_requests_are_refused_before_searching(
    tmp_path: Path, brave: Any, arguments: dict[str, Any], message: str
) -> None:
    resolved: list[str] = []

    def credentials(key: str) -> str:
        resolved.append(key)
        return "key"

    with pytest.raises(ToolContractError) as error:
        await search(tmp_path, arguments, credentials=credentials)

    assert message in str(error.value)
    assert brave.call_count == 0
    assert resolved == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"query": "   "},
            'Pass the search words as query, for example {"query": "python asyncio"}.',
        ),
        (
            {"query": "python", "domains": ["bad domain.example"]},
            "domains[0] must be a valid domain",
        ),
        (
            {"query": "python", "recency": "week", "days": 30},
            "The result-age arguments disagree (days means month, recency means week). "
            "Pass one of them.",
        ),
        (
            {"query": "python", "date_after": "2999-01-01"},
            "date_after 2999-01-01 is in the future, so no result can match. Pass a past "
            "date, or omit date_after.",
        ),
        ({"query": "python", "domains": ["python.org"], "blocked_domains": ["python.org"]}, None),
        (
            {"query": "python", "domains": ["docs.python.org"], "exclude_domains": ["python.org"]},
            None,
        ),
    ],
)
async def test_empty_or_contradictory_requests_fail_without_searching(
    tmp_path: Path, brave: Any, arguments: dict[str, Any], message: str | None
) -> None:
    result = await search(tmp_path, arguments)

    error = assert_failure_envelope(result, "invalid_arguments")
    if message is not None:
        assert error["message"] == message
    assert error["retryable"] is False
    assert brave.call_count == 0


@pytest.mark.asyncio
async def test_results_read_as_a_numbered_list_and_show_the_user_linked_entries(
    tmp_path: Path,
) -> None:
    registry = web_search_registry()
    context = make_context(tmp_path)
    long_text = "word " * 150 + "final detail"
    with respx.mock() as router:
        router.get(BRAVE_ENDPOINT).respond(
            200,
            json={
                "web": {
                    "results": [
                        {
                            "title": "Release\n notes",
                            "url": "https://example.com/a",
                            "description": long_text,
                            "page_age": "2026-09-01T08:30:00Z",
                        },
                        {"url": "https://example.com/b"},
                    ]
                }
            },
        )
        result = await registry.dispatch(context, {"query": "release notes"})
        full = await registry.dispatch(
            replace(make_context(tmp_path), programmatic=True),
            {"query": "release notes", "count": 1},
        )

    full_content = assert_success_envelope(full)["content"]
    assert long_text in full_content and "2026-09-01T08:30:00Z" in full_content
    assert "https://example.com/b" not in full_content
    content = assert_success_envelope(result)["content"]
    notice, first, second = content.split("\n\n")
    assert notice and "\n" not in notice
    title, url, detail = first.split("\n")
    assert (title, url) == ("1. Release notes", "https://example.com/a")
    assert detail.startswith("2026-09-01 - word word")
    assert detail.endswith("...") and len(detail) <= len("2026-09-01 - ") + 403
    assert second == "2. https://example.com/b"
    assert context.presentation_facts == [
        {"kind": "count", "value": 2, "unit": "results", "at_least": False}
    ]
    # The user sees each result as a linked title with its site and date.
    [block] = context.presentation_details
    assert block["type"] == "results"
    first_item, second_item = block["items"]
    assert first_item["text"].startswith("word word") and len(first_item["text"]) == 600
    assert {key: value for key, value in first_item.items() if key != "text"} == {
        "title": "Release notes",
        "url": "https://example.com/a",
        "meta": "example.com · 2026-09-01",
    }
    assert second_item == {
        "title": "https://example.com/b",
        "url": "https://example.com/b",
        "meta": "example.com",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["tavily", "exa", "firecrawl", "perplexity"])
async def test_providers_without_paging_refuse_later_pages_before_searching(
    tmp_path: Path, provider: str
) -> None:
    with respx.mock() as router:
        result = await search(
            tmp_path,
            {"query": "vbot", "page": 2},
            settings={"provider": provider, "fallback_provider": "brave"},
        )
        assert not router.calls

    error = assert_failure_envelope(result, "invalid_arguments")
    assert error["retryable"] is False
    assert provider in error["message"].lower()
    assert "Narrow the query and omit page." in error["message"]
