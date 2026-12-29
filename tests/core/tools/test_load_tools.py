"""The load_tools Tool through production dispatch: outcomes, tolerated forms and refusals.

Chat hands the call the Tools of its Model request (input contracts) and the
On-demand Tools it can load. That a successful load becomes part of the prompt
epoch is Chat's contract (``tests/core/chat/test_chat_loop_tool_definitions.py``).
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from core.providers.adapter import tool_result_text
from core.tools import ToolCall, ToolContext, ToolExecutor, ToolRegistry, tool_success
from core.tools.load_tools import register_load_tools_tool
from core.tools.on_demand import LOAD_TOOLS_TOOL_NAME
from tests.core.tools.tools_test_support import JsonObject, make_context, make_execution_config

_SEARCH_PARAMETERS = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "What to search for."}},
    "required": ["query"],
}
_FETCH_PARAMETERS = {
    "type": "object",
    "properties": {"url": {"type": "string", "description": "Page address."}},
    "required": ["url"],
}
_ON_DEMAND = ("web_search", "web_fetch")
_MAPS_HINT = "Requires a Maps connection - set the API key in Settings -> Extensions."


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    register_load_tools_tool(registry)
    for name, description, parameters in (
        ("read", "Read a file.", {"type": "object", "properties": {}}),
        ("web_search", "Search the web.\nReturns titles and links.", _SEARCH_PARAMETERS),
        ("web_fetch", "Fetch one web page as text.", _FETCH_PARAMETERS),
    ):
        registry.register(
            name,
            description,
            parameters,
            lambda _c, _a: tool_success({}),
            open_input_schema=True,
        )
    registry.register(
        "maps",
        "Find places.",
        {"type": "object", "properties": {}},
        lambda _c, _a: tool_success({}),
        open_input_schema=True,
        ready=lambda: False,
        readiness_hint=_MAPS_HINT,
    )
    return registry


async def _load(
    arguments: Any,
    *,
    loadable: tuple[str, ...] = _ON_DEMAND,
    unloadable: tuple[str, ...] = (),
    allowed: tuple[str, ...] = (),
) -> JsonObject:
    """Call load_tools in a request that lists read and load_tools.

    *unloadable* are listed On-demand Tools that cannot be loaded now.
    """
    registry = _registry()
    names = ["read", LOAD_TOOLS_TOOL_NAME, *_ON_DEMAND]
    definitions = registry.provider_definitions(
        [name for name in names if name not in unloadable], include_internal=True
    )
    config = make_execution_config(
        allowed_tools=list(allowed or [*names, *unloadable]),
        input_contracts=registry.contracts_for_provider_definitions(definitions),
        loadable_tools={
            str(definition["name"]): definition
            for definition in definitions
            if definition["name"] in loadable
        },
        unloadable_tools=frozenset(unloadable),
    )
    [result] = await ToolExecutor(registry).execute_many(
        [ToolCall(id="call-1", name=LOAD_TOOLS_TOOL_NAME, arguments=arguments)], config
    )
    return result


def _text(result: JsonObject) -> str:
    return str(tool_result_text(json.dumps(result, ensure_ascii=False)))


_SEARCH_SECTION = (
    "Tool: web_search\n"
    "Description: Search the web.\nReturns titles and links.\n"
    'Parameters (JSON Schema): {"type":"object","properties":{"query":{"type":"string",'
    '"description":"What to search for."}},"required":["query"]}'
)
_FETCH_SECTION = (
    "Tool: web_fetch\n"
    "Description: Fetch one web page as text.\n"
    'Parameters (JSON Schema): {"type":"object","properties":{"url":{"type":"string",'
    '"description":"Page address."}},"required":["url"]}'
)
_CALL_LOADED = (
    "Call a loaded Tool through call_tool: set name to its name and arguments to its "
    "parameter values."
)
_ALREADY = (
    "already callable; call it directly when your Tool list shows it, otherwise through call_tool"
)


@pytest.mark.asyncio
async def test_loading_returns_each_definition_and_how_to_call_it() -> None:
    result = await _load({"names": ["web_search", "web_fetch"]})

    assert _text(result) == "\n\n".join(
        [
            "- web_search: loaded\n- web_fetch: loaded",
            _SEARCH_SECTION,
            _FETCH_SECTION,
            _CALL_LOADED,
        ]
    )


@pytest.mark.asyncio
async def test_action_search_loads_matching_definitions_and_combines_known_names() -> None:
    result = await _load({"query": "find titles and links", "names": ["web_fetch"]})
    assert result["ok"]
    assert _text(result).endswith("\n\n".join([_FETCH_SECTION, _SEARCH_SECTION, _CALL_LOADED]))
    assert _SEARCH_SECTION in _text(await _load({"query": "web_search"}))
    assert _SEARCH_SECTION not in _text(
        await _load({"query": "titles"}, allowed=("load_tools", "web_fetch"))
    )
    miss = await _load({"query": "unrelated"})
    assert miss["ok"]
    assert not any(name in _text(miss) for name in _ON_DEMAND)


@pytest.mark.asyncio
async def test_search_limits_results_to_matching_permitted_live_actions() -> None:
    registry = _registry()
    for index in range(10):
        registry.register(
            f"remote_{index}",
            "Capture an image."
            if index != 8
            else "Panorama. Geräteliste. Ku\u0308chenplan. " + "details " * 1600,
            _FETCH_PARAMETERS,
            lambda _c, _a: tool_success({}),
            summary=f"takeWindowScreenshot{index}",
            deferred=True,
            catalog_visible=False,
            activation="follows",
            activation_source="web_search" if index == 9 else "web_fetch",
            ready=(lambda: False) if index == 0 else None,
            open_input_schema=True,
        )
    registry.register(
        "hidden",
        "Capture an image.",
        _FETCH_PARAMETERS,
        lambda _c, _a: tool_success({}),
        deferred=True,
        open_input_schema=True,
    )
    names = ["load_tools", *_ON_DEMAND]
    definitions = registry.provider_definitions(names, include_internal=True)
    config = make_execution_config(
        allowed_tools=[*names, "hidden", *(f"remote_{i}" for i in range(10) if i != 1)],
        input_contracts=registry.contracts_for_provider_definitions(definitions),
        loadable_tools={str(d["name"]): d for d in definitions if d["name"] in _ON_DEMAND},
    )

    async def load(*, programmatic: bool = False, **arguments: Any) -> str:
        [result] = await ToolExecutor(registry).execute_many(
            [ToolCall(id="find", name="load_tools", arguments=arguments)],
            replace(config, programmatic=programmatic),
        )
        assert result["ok"]
        return _text(result)

    text = await load(query="web fetch window screenshot")
    assert text.count("Parameters (JSON Schema)") == 5
    assert "offset 5" in text
    second = await load(query="web fetch window screenshot", offset=5)
    assert "remote_7" in second and "remote_2" not in second and "offset 6" in second
    exhausted = await load(query="web fetch window screenshot", offset=50)
    assert exhausted != await load(query="unrelated") and "remote_" not in exhausted
    mixed = await load(query="web fetch window screenshot", names=["remote_2"], offset=5)
    assert "remote_7" not in mixed and "remote_8" in mixed and "remote_2" in mixed
    assert "remote_2" in text and "takeWindowScreenshot2" in text and '"url"' in text
    assert not any(name in text for name in ("remote_0", "remote_1", "remote_9", "hidden"))
    assert "remote_9" not in await load(query="web fetch takeWindowScreenshot9")
    assert "remote_8" not in await load(query="web search panorama")
    complete = await load(query="web fetch window screenshot", programmatic=True)
    assert complete.count("Parameters (JSON Schema)") == 7 and complete.count("details") == 1600
    assert "tools.call(name, arguments)" in complete and "call_tool" not in complete
    oversized = await load(query="panorama")
    assert "remote_8" in oversized and "details " not in oversized
    assert "remote_8" in await load(query="Gera\u0308teliste")
    assert "remote_8" in await load(query="Küchenplan")
    assert "remote_8" not in await load(query="Kuchenplan")
    assert (await load(names=["remote_8"])).count("details") == 1600
    combined = await load(query="takeWindowScreenshot9", names=["web_search"])
    assert "remote_9" in combined and _SEARCH_SECTION in combined
    assert "takeWindowScreenshot2" in await load(names=["remote_2"])
    for query in ("web fetch and web_search", "web_search and web fetch"):
        both = await load(query=query, programmatic=True)
        assert "remote_2" in both and "remote_9" in both


@pytest.mark.asyncio
async def test_shared_action_uses_any_live_source_in_the_search_scope() -> None:
    registry = _registry()
    apps = ("mcp_alpha", "mcp_beta")
    revoked: set[str] = set()
    revoke_during_load: tuple[str, ...] = ()

    async def refresh(_context: ToolContext) -> None:
        pass

    def ready() -> bool:
        revoked.update(revoke_during_load)
        return True

    for app in apps:
        registry.register(
            app,
            "App",
            _SEARCH_PARAMETERS,
            lambda _c, _a: {},
            catalog_refresh=refresh,
            open_input_schema=True,
        )
    registry.register(
        "shared_action",
        "Read data.",
        _FETCH_PARAMETERS,
        lambda _c, _a: {},
        ready=ready,
        deferred=True,
        activation="follows",
        activation_source=apps,
        open_input_schema=True,
    )

    async def search(query: str, *revoke: str) -> str:
        nonlocal revoke_during_load
        revoke_during_load = revoke
        revoked.clear()
        context = make_context(
            "load_tools",
            loadable_tools={app: {"name": app} for app in apps},
            tool_denial_resolver=lambda name: "denied" if name in revoked else None,
        )
        return _text(await registry.dispatch(context, {"query": query}))

    for app in apps:
        assert "shared_action" in await search(app)
        assert "shared_action" not in await search(app, app)
        assert "shared_action" in await search("read data", app)
    assert (await search("mcp_alpha and mcp_beta")).count("Parameters (JSON Schema)") == 1
    assert "shared_action" not in await search("read data", *apps)


@pytest.mark.asyncio
async def test_only_named_apps_refresh_and_their_management_handlers_are_never_offered() -> None:
    registry = _registry()
    refreshes = []

    async def refresh(context: ToolContext) -> None:
        refreshes.append(context.tool_call_id)
        if len(refreshes) > 1:
            raise ValueError("Sign in to reconnect.")

    registry.register(
        "mcp_maps",
        "Private management operations.",
        _SEARCH_PARAMETERS,
        lambda _c, _a: pytest.fail("management called from the Model"),
        catalog_refresh=refresh,
        open_input_schema=True,
    )
    registry.register(
        "read_map",
        "Read one map.",
        _FETCH_PARAMETERS,
        lambda _c, _a: tool_success({}),
        deferred=True,
        activation="follows",
        activation_source="mcp_maps",
        catalog_visible=False,
        open_input_schema=True,
    )
    other_checks: list[int] = []

    def other_ready() -> bool:
        other_checks.append(1)
        return True

    registry.register(
        "other_action",
        "Read unrelated data.",
        _FETCH_PARAMETERS,
        lambda _c, _a: tool_success({}),
        ready=other_ready,
        deferred=True,
        activation="follows",
        activation_source="web_search",
        catalog_visible=False,
        open_input_schema=True,
    )
    allowed = ["load_tools", "mcp_maps", "read_map", "read", "other_action", "web_search"]
    definitions = registry.provider_definitions(allowed, include_internal=True)
    config = make_execution_config(
        allowed_tools=allowed,
        input_contracts=registry.contracts_for_provider_definitions(definitions),
        loadable_tools={"mcp_maps": {"name": "mcp_maps"}},
    )

    async def call(name: str = "load_tools", **arguments: Any) -> JsonObject:
        [result] = await ToolExecutor(registry).execute_many(
            [ToolCall(id="find", name=name, arguments=arguments)],
            config,
        )
        return result

    assert "read_map" in _text(await call(query="read map"))
    assert not refreshes
    # A listed Tool's name can also be the action to find.
    assert "Tool: read_map" in _text(await call(query="read"))
    gone = await call("mcp_maps_gone")
    assert not gone["ok"] and "mcp_maps" in _text(gone) and "load_tools" in _text(gone)
    assert not refreshes
    other_checks.clear()
    found = _text(await call(names=["mcp_maps"]))
    assert "Tool: read_map" in found and "Private management" not in found
    assert not other_checks
    assert refreshes == ["find"]
    failed = await call(query="mcp_maps read")
    assert not failed["ok"] and "Sign in" in _text(failed) and "read_map" not in _text(failed)
    refused = await call("mcp_maps", query="read")
    assert not refused["ok"] and "load_tools" in _text(refused)


@pytest.mark.asyncio
async def test_paging_a_partial_catalog_distinguishes_a_failed_page_from_the_end() -> None:
    registry = _registry()
    offline = False

    async def alpha(context: ToolContext) -> None:
        if offline:
            raise ValueError()

    async def beta(context: ToolContext) -> None:
        pass

    apps = {"mcp_alpha": alpha, "mcp_beta": beta}
    allowed = ["load_tools", *apps]
    for app, refresh in apps.items():
        registry.register(
            app,
            "App",
            _SEARCH_PARAMETERS,
            lambda _c, _a: {},
            catalog_refresh=refresh,
            open_input_schema=True,
        )
        for index in range(5):
            name = f"{app}_{index}"
            allowed.append(name)
            registry.register(
                name,
                "Read data.",
                _FETCH_PARAMETERS,
                lambda _c, _a: {},
                deferred=True,
                activation="follows",
                activation_source=app,
                catalog_visible=False,
                open_input_schema=True,
            )
    definitions = registry.provider_definitions(allowed, include_internal=True)
    config = make_execution_config(
        allowed_tools=allowed,
        input_contracts=registry.contracts_for_provider_definitions(definitions),
        loadable_tools={app: {"name": app} for app in apps},
    )

    async def search(offset: int, query: str = "mcp_alpha and mcp_beta") -> JsonObject:
        arguments = {"query": query, "offset": offset}
        [result] = await ToolExecutor(registry).execute_many(
            [ToolCall(id="find", name="load_tools", arguments=arguments)], config
        )
        return result

    assert "offset 5" in _text(await search(0))
    second = _text(await search(5))
    assert all(f"mcp_beta_{i}" in second for i in range(5))
    assert (await search(10))["ok"]
    offline = True
    unavailable = await search(0, "mcp_alpha")
    assert unavailable["error"]["code"] == "tool_unavailable"
    assert "mcp_alpha" in _text(unavailable)
    failed = await search(5)
    assert failed["error"]["code"] == "tool_unavailable"
    assert "mcp_alpha" in _text(failed) and "offset 0" in _text(failed)
    assert _text(await search(0, "mcp_beta")) == second
    partial = await search(0)
    assert partial["ok"] and "mcp_alpha" in _text(partial)
    assert "mcp_beta_0" in _text(partial) and "mcp_alpha_0" not in _text(partial)
    offline = False
    assert _text(await search(5)) == second


@pytest.mark.asyncio
async def test_each_name_reports_its_outcome_in_call_order() -> None:
    result = await _load({"names": ["read", "WebSearch", "nope", "web_search"]})

    assert result["ok"] is True
    assert _text(result) == "\n\n".join(
        [
            f"- read: {_ALREADY}\n"
            "- web_search: loaded\n"
            "- nope: not available to load\n"
            "Tools you can load: web_fetch.",
            _SEARCH_SECTION,
            _CALL_LOADED,
        ]
    )


@pytest.mark.asyncio
async def test_a_listed_tool_that_cannot_be_loaded_now_is_told_apart_from_an_unknown_name() -> None:
    # web_fetch is listed but not offered on this route; maps is listed but not ready.
    result = await _load(
        {"names": ["web_search", "web_fetch", "maps", "nope"]},
        loadable=("web_search",),
        unloadable=("web_fetch", "maps"),
    )

    assert result["ok"] is True
    assert _text(result) == "\n\n".join(
        [
            "- web_search: loaded\n"
            "- web_fetch: listed, but cannot be used right now; continue without it\n"
            "- maps: listed, but cannot be used right now (Requires a Maps connection - set the "
            "API key in Settings -> Extensions); continue without it\n"
            "- nope: not available to load",
            _SEARCH_SECTION,
            _CALL_LOADED,
        ]
    )
    for names in (["web_fetch"], ["maps"], ["web_search", "web_fetch", "maps"]):
        explicit = await _load({"names": names}, unloadable=("web_fetch", "maps"))
        by_query = await _load({"query": ",".join(names)}, unloadable=("web_fetch", "maps"))
        assert _text(by_query) == _text(explicit)


@pytest.mark.asyncio
async def test_already_available_tools_succeed_with_nothing_to_load() -> None:
    result = await _load({"names": ["read", "web_fetch"]}, loadable=("web_search",))

    assert _text(result) == f"- read: {_ALREADY}\n- web_fetch: {_ALREADY}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"names": "web_search, web_fetch"}, id="comma-separated-text"),
        pytest.param({"names": '["web_search", "web_fetch"]'}, id="json-array-text"),
        pytest.param(
            {"names": '[{"name":"web_search","name":"web_search"}, "web_fetch"]'},
            id="json-array-equal-keys",
        ),
        pytest.param({"query": "select:web_search,web_fetch"}, id="claude-code-select"),
        pytest.param({"query": "web_search,web_fetch"}, id="legacy-query-names"),
        pytest.param({"tools": ["web_search", "web_fetch"]}, id="tools-alias"),
        pytest.param({"name": "web_search\nweb_fetch"}, id="name-alias-lines"),
        pytest.param({"tool_names": ["`web_search`", "'web_fetch'"]}, id="quoted-names"),
        pytest.param({"names": ["functions.web_search", "Web-Fetch"]}, id="called-name-rules"),
        pytest.param({"names": [{"name": "web_search"}, {"tool": "web_fetch"}]}, id="objects"),
        pytest.param(
            {"names": [{"name": "web_search", "tool": "web_search"}, "web_fetch"]},
            id="equal-selector-aliases",
        ),
        pytest.param(["web_search", "web_fetch"], id="bare-list"),
        pytest.param("web_search web_fetch", id="bare-text"),
    ],
)
async def test_tolerated_call_forms_load_the_named_tools(arguments: Any) -> None:
    result = await _load(arguments)

    assert _text(result).startswith("- web_search: loaded\n- web_fetch: loaded\n\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selector",
    [
        {"name": "web_search", "tool": "web_fetch"},
        {"name": "web_search", "filter": {"scope": "test"}},
        {"filter": "web_search"},
        '[{"name":"web_search","name":"web_fetch"}]',
    ],
)
async def test_ambiguous_or_unrecognized_selector_refuses_the_whole_load(selector: Any) -> None:
    result = await _load({"names": ["web_fetch", selector]})

    assert not result["ok"]
    assert result["error"]["code"] == "invalid_arguments"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "loadable", "unloadable", "allowed", "code", "message"),
    [
        pytest.param(
            {"names": ["nope", "missing"]},
            _ON_DEMAND,
            (),
            (),
            "invalid_arguments",
            'Nothing was loaded: no Tool named "nope" or "missing" can be loaded. '
            "Tools you can load: web_fetch, web_search. Call load_tools again with "
            '"names" set to the Tools the task needs from that list, for example '
            '{"names": ["web_fetch"]}.',
            id="unknown-names",
        ),
        pytest.param(
            {"names": ["web_fetch"]},
            _ON_DEMAND,
            (),
            ("read", LOAD_TOOLS_TOOL_NAME, "web_search"),
            "tool_unavailable",
            "Nothing was loaded.\n"
            "- web_fetch: listed, but cannot be used right now; continue without it",
            id="not-allowed-in-this-run",
        ),
        pytest.param(
            {"names": ["maps", "nope"]},
            _ON_DEMAND,
            ("maps",),
            (),
            "tool_unavailable",
            "Nothing was loaded.\n"
            "- maps: listed, but cannot be used right now (Requires a Maps connection - set the "
            "API key in Settings -> Extensions); continue without it\n"
            "- nope: not available to load\n"
            "Tools you can load: web_fetch, web_search.",
            id="not-ready",
        ),
        pytest.param(
            {},
            _ON_DEMAND,
            (),
            (),
            "invalid_arguments",
            'Nothing was loaded. Provide an action in "query" or Tool names in "names". '
            "Tools you can load: web_fetch, "
            'web_search. Call load_tools again with "names" set to the Tools the task needs '
            'from that list, for example {"names": ["web_fetch"]}.',
            id="no-names",
        ),
        pytest.param(
            {"names": ["nope"]},
            (),
            (),
            (),
            "invalid_arguments",
            'Nothing was loaded: no Tool named "nope" can be loaded. Every Tool you can use '
            "is already available; call it directly when your Tool list shows it, otherwise "
            "through call_tool.",
            id="nothing-to-load",
        ),
        pytest.param(
            {"names": ["nope"]},
            (),
            ("web_fetch",),
            (),
            "invalid_arguments",
            'Nothing was loaded: no Tool named "nope" can be loaded. No listed Tool can be '
            "loaded right now; continue with the Tools you can already call.",
            id="nothing-loadable-now",
        ),
    ],
)
async def test_a_call_that_loads_nothing_is_refused_with_the_tools_to_load(
    arguments: Any,
    loadable: tuple[str, ...],
    unloadable: tuple[str, ...],
    allowed: tuple[str, ...],
    code: str,
    message: str,
) -> None:
    result = await _load(arguments, loadable=loadable, unloadable=unloadable, allowed=allowed)

    assert result["ok"] is False
    assert result["error"]["code"] == code
    assert result["error"]["message"] == message
