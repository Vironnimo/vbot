"""MCP Resources and Prompts through the same deferred catalog as remote Tools."""

from __future__ import annotations

from dataclasses import replace

import pytest
from mcp import types
from mcp.server import MCPServer
from mcp.server.lowlevel import Server

from core.tools.availability import ToolAccess
from core.tools.load_tools import register_load_tools_tool
from resources.extensions.mcp._tasks import TASKS_EXTENSION
from resources.extensions.mcp._transport import ConnectionTransport
from tests.resources.extensions.mcp.mcp_test_support import (
    allowed_tools,
    context,
    runner_for,
    start_service,
)


async def _search(registry, host, query):
    call = replace(
        context(host),
        tool_name="load_tools",
        offered_tools=frozenset({"load_tools"}),
        loadable_tools={"mcp_example": {"name": "mcp_example"}},
        catalog_allowed_tools=lambda: allowed_tools(registry, host),
    )
    result = await registry.dispatch(
        call, {"query": query}, allowed_tools=["load_tools", *allowed_tools(registry, host)]
    )
    assert result["ok"], result
    return result["data"]["content"]


async def _invoke(registry, host, tool, **arguments):
    call = replace(context(host), tool_name=tool.name, input_contract=tool.contract)
    return await registry.dispatch(call, arguments, allowed_tools=allowed_tools(registry, host))


@pytest.mark.asyncio
async def test_resource_and_prompt_only_server_is_searchable_and_callable(host, monkeypatch):
    server = MCPServer("library", instructions="Library search tips")

    @server.resource("test://shelf")
    def shelf() -> str:
        return "shelf contents"

    @server.resource("test://volumes/{number}")
    def volume(number: str) -> str:
        return f"volume {number}"

    @server.prompt()
    def review(title: str, style: str = "short") -> str:
        return f"{style} review of {title}"

    async def in_memory(runner, stack):
        return server

    monkeypatch.setattr(ConnectionTransport, "open", in_memory)
    service, registry = await start_service(host)
    register_load_tools_tool(registry)
    try:
        await service.management.manage(
            "save", {"connection": {"id": "example", "transport": "stdio", "command": "unused"}}
        )
        search = await _search(registry, host, "example volumes")
        followers = {tool.summary: tool for tool in registry.list_tools() if tool.deferred}
        assert not any(tool.search_kind == "tool" for tool in followers.values())
        read, prompt = followers["resources/read"], followers["review"]
        assert read.name in search and prompt.name not in search
        assert prompt.name in await _search(registry, host, "example review")
        assert all(tool.activation_source == "mcp_example" for tool in followers.values())
        guidance = await _invoke(registry, host, followers["guidance"])
        assert guidance["data"]["instructions"] == "Library search tips"

        page = await _invoke(registry, host, read)
        resource, template = page["data"]["resources"]
        assert resource["uri"] == "test://shelf"
        assert template["uriTemplate"] == "test://volumes/{number}"
        result = await _invoke(registry, host, read, uri=resource["uri"])
        assert "shelf contents" in result["data"]["content"]
        result = await _invoke(registry, host, read, uri="test://volumes/42")
        assert "volume 42" in result["data"]["content"]

        assert prompt.parameters["required"] == ["title"]
        assert set(prompt.parameters["properties"]) == {"title", "style"}
        result = await _invoke(registry, host, prompt, title="Testing")
        assert result["ok"] and "External MCP prompt" in result["data"]["content"]
        assert "[user]\nshort review of Testing" in result["data"]["content"]
        # This registry grants the Prompt but has no background_tasks Tool.
        large = await _invoke(registry, host, prompt, title="x" * 7000)
        assert "result_id" in large["data"] and "background_tasks" not in large["data"]["note"]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_resource_catalog_size_does_not_change_the_registered_tools(context_service, host):
    service, registry, runner, calls = context_service
    register_load_tools_tool(registry)
    resources = [{"name": "note", "uri": f"demo://docs/{i}"} for i in range(24)]
    runner.catalog.update(resources=resources[:1], resource_templates=[])
    service._publish(runner, runner.catalog)
    before = [tool for tool in registry.list_tools() if tool.search_kind == "resource"]
    [read] = before
    runner.catalog["resources"] = resources
    resources[-1]["description"] = "lighthouse"
    service._publish(runner, runner.catalog)
    [updated] = [tool for tool in registry.list_tools() if tool.search_kind == "resource"]
    assert updated.handler is read.handler
    search = await _search(registry, host, "example lighthouse")
    assert updated.name in search and "demo://docs/" not in search
    first = (await _invoke(registry, host, read))["data"]
    assert len(first["resources"]) == first["next_offset"] < len(resources)
    following = (await _invoke(registry, host, read, offset=first["next_offset"]))["data"]
    assert following["resources"][0] == resources[first["next_offset"]]
    filtered = await _invoke(registry, host, read, query="lighthouse")
    assert filtered["data"]["resources"] == resources[-1:]
    assert calls == []


@pytest.mark.asyncio
async def test_standard_operations_follow_capabilities_and_current_access(context_service, host):
    service, registry, runner, calls = context_service
    runner.catalog.update(
        protocol_version="2026-07-28",
        capabilities={
            "extensions": {TASKS_EXTENSION: {}},
            "resources": {"subscribe": True},
            "completions": {},
        },
        prompts=[{"name": "inspect", "arguments": [{"name": "topic"}]}],
    )
    service._publish(runner, runner.catalog)
    tools = {t.summary: t for t in registry.list_tools() if t.search_kind == "operation"}
    assert {"tasks/get", "tasks/cancel", "completion/complete", "events", "catalog"} <= tools.keys()
    assert {"resources/subscribe", "resources/unsubscribe"} <= tools.keys()
    assert "logging/setLevel" in tools  # Per-request metadata even without legacy logging.
    assert {"tasks/result", "tasks/list", "tools/call"}.isdisjoint(tools)
    [prompt] = [t for t in registry.list_tools() if t.search_kind == "prompt"]
    assert prompt.name != next(
        t.name for t in registry.list_tools() if t.search_kind == "tool" and t.summary == "inspect"
    )
    await _invoke(registry, host, tools["resources/subscribe"], uri="test://scene")
    assert calls == [("resources/subscribe", {"uri": "test://scene"})]
    calls.clear()

    runner.catalog["prompts"][0]["arguments"].append({"name": "language"})
    service._publish(runner, runner.catalog)
    changed = await _invoke(registry, host, prompt, topic="trees")
    assert changed["error"]["code"] == "mcp_tool_changed"
    host.resolve_agent(None, "alice").tool_access = ToolAccess(mode="none")
    denied = await registry.dispatch(
        replace(context(host), tool_name=tools["events"].name),
        {},
        allowed_tools=[tools["events"].name, "mcp_example"],
    )
    assert denied["error"]["code"] == "mcp_access_denied"
    assert calls == []


@pytest.mark.asyncio
async def test_resource_server_may_omit_template_listing(host, monkeypatch):
    async def list_resources(context, params):
        return types.ListResourcesResult(resources=[types.Resource(name="book", uri="test://book")])

    runner = runner_for(host, Server("library", on_list_resources=list_resources), monkeypatch)
    try:
        catalog = await runner.invoke("catalog", {})
        assert catalog["resources"][0]["uri"] == "test://book"
        assert catalog["resource_templates"] == []
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_catalog_filters_denied_definitions_and_refuses_stale_pages(context_service, host):
    service, registry, runner, calls = context_service
    runner.catalog.update(
        prompts=[{"name": "review", "description": "private prompt"}],
        resources=[{"name": "report", "uri": "test://report"}],
        resource_templates=[{"name": "records", "uriTemplate": "test://records/{id}"}],
        pages={"resources": [{"nextCursor": "private cursor"}]},
    )
    runner.catalog["tools"].append({"name": "allowed", "inputSchema": {"type": "object"}})
    service._publish(runner, runner.catalog)
    tools = {t.summary: t for t in registry.list_tools() if t.deferred}
    catalog = tools["catalog"]
    host.resolve_agent(None, "alice").tool_access = ToolAccess(
        denied=(tools["inspect"].name, tools["guidance"].name)
    )
    denied = {tools["review"].name, tools["resources/read"].name}
    result = await registry.dispatch(
        replace(
            context(host),
            tool_name=catalog.name,
            tool_denial_resolver=lambda name: "blocked" if name in denied else None,
        ),
        {},
        allowed_tools=allowed_tools(registry, host),
    )
    data = result["data"]
    assert [item["name"] for item in data["tools"]] == ["allowed"]
    assert not (data["resources"] or data["resource_templates"] or data["prompts"])
    assert "pages" not in data and "instructions" not in data
    assert runner.catalog["prompts"][0]["name"] == "review"

    runner.catalog["prompts"][0]["description"] = "private prompt " * 600
    service._publish(runner, runner.catalog)
    saved = await _invoke(registry, host, catalog)
    request = {"id": saved["data"]["result_id"], "action": "read", "pointer": "/prompts/0/name"}
    call = replace(context(host), tool_name="background_tasks")
    assert (await service._background_tasks("example", call, request))["ok"]
    call = replace(call, tool_denial_resolver=lambda name: "blocked" if name in denied else None)
    assert await service._background_tasks("example", call, request) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference", "blocked"),
    [
        ({"type": "ref/prompt", "name": "review"}, "review"),
        ({"uri": "test://records/{id}"}, "resources/read"),
    ],
)
async def test_completion_requires_the_referenced_item(
    context_service, host, monkeypatch, reference, blocked
):
    service, registry, runner, calls = context_service
    runner.catalog.update(
        capabilities={"resources": {"subscribe": True}, "completions": {}, "prompts": {}},
        prompts=[{"name": "review", "arguments": [{"name": "id"}]}],
        resource_templates=[{"name": "records", "uriTemplate": "test://records/{id}"}],
    )
    service._publish(runner, runner.catalog)
    tools = {t.summary: t for t in registry.list_tools() if t.deferred}
    completion = tools["completion/complete"]
    args = {"ref": reference, "argument": {"name": "id", "value": "a"}}
    result = await _invoke(registry, host, completion, **args)
    assert result["ok"] and calls == [("completion/complete", args)]
    calls.clear()
    host.resolve_agent(None, "alice").tool_access = ToolAccess(denied=(tools[blocked].name,))
    denied = await _invoke(registry, host, completion, **args)
    assert denied["error"]["code"] == "mcp_access_denied"
    if blocked == "resources/read":
        denied = await _invoke(registry, host, tools["resources/subscribe"], uri="test://records/a")
        assert denied["error"]["code"] == "mcp_access_denied"
    else:
        missing = await _invoke(
            registry, host, completion, ref={"name": "missing"}, argument=args["argument"]
        )
        assert missing["error"]["code"] == "mcp_unknown_target"
        assert "review" not in missing["error"]["message"]

        async def reconnect():
            runner.catalog["prompts"] = []
            service._publish(runner, runner.catalog)
            runner.state = "connected"

        host.resolve_agent(None, "alice").tool_access = ToolAccess()
        runner.state = "failed"
        monkeypatch.setattr(runner, "_connected", reconnect)
        changed = await _invoke(registry, host, completion, **args)
        assert changed["error"]["code"] == "mcp_tool_changed"
    assert calls == []
