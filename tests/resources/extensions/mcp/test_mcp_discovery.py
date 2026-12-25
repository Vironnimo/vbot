"""MCP app discovery through Chat and the management catalog."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import override

import pytest

from core.extensions import ExtensionRecord, ExtensionRegistry
from core.extensions.extensions import ExtensionAPI, ExtensionDeclarations
from core.tools.availability import ToolAccess
from core.tools.call_tool import register_call_tool
from core.tools.load_tools import register_load_tools_tool
from core.tools.tools import ToolDefinitionProfileContext
from resources.extensions.mcp import _discovery as discovery
from resources.extensions.mcp._tasks import TASKS_EXTENSION
from resources.extensions.mcp._transport import ConnectionTransport
from resources.extensions.mcp.client import TASK_OPERATIONS
from resources.extensions.mcp.extension import register, remote_tool_name
from tests.core.prompts.prompts_test_support import StubBlockStore, _agent, _manager
from tests.resources.extensions.mcp.mcp_test_support import (
    context,
    dispatch,
    model_text,
    payloads,
    start_service,
    targets,
    tool_target,
)

_PROFILE = ToolDefinitionProfileContext(agent_id="alice")


async def _definitions(registry):
    return await registry.provider_definitions_async(
        profile_context=_PROFILE, allowed_tools=["mcp_example"]
    )


def _target(definition) -> str:
    return str(definition["parameters"]["properties"]["target"]["description"])


def _tool(name):
    return {"name": name, "description": "test-owned", "inputSchema": {"type": "object"}}


def test_remote_names_are_stable_unique_and_provider_safe():
    assert remote_tool_name("a" * 32, "b" * 200) == remote_tool_name("a" * 32, "b" * 200)
    assert len(remote_tool_name("a" * 32, "b" * 200)) == 64
    assert remote_tool_name("example", "a/b") != remote_tool_name("example", "a_b")


@pytest.mark.asyncio
async def test_matching_tool_names_on_two_apps_stay_distinct_through_chat(
    host, tmp_path, monkeypatch
):
    from mcp.server import MCPServer

    from tests.core.chat.chat_loop_support import build_chat_loop, history
    from tests.core.chat.chat_loop_tools_test_support import (
        final,
        tool_results,
        tool_runtime,
        tool_turn,
    )

    calls = []

    async def in_memory(transport, stack):
        app = transport._runner.id
        server = MCPServer(app)

        @server.tool()
        def get_scene_info() -> str:
            calls.append(app)
            return f"Scene from {app}"

        return server

    monkeypatch.setattr(ConnectionTransport, "open", in_memory)
    service, registry = await start_service(host)
    register_load_tools_tool(registry)
    register_call_tool(registry)
    apps = ("blender", "godot")
    names = {app: remote_tool_name(app, "get_scene_info") for app in apps}
    try:
        for app in apps:
            await service.management.manage(
                "save", {"connection": {"id": app, "transport": "stdio", "command": "unused"}}
            )
            await service.runners[app].ensure_catalog()
        runtime = tool_runtime(
            tmp_path,
            registry,
            [
                tool_turn(("both", "load_tools", {"query": "get_scene_info"})),
                tool_turn(("one", "load_tools", {"query": "godot get_scene_info"})),
                tool_turn(("godot", "call_tool", {"name": names["godot"], "arguments": {}})),
                tool_turn(("blender", "call_tool", {"name": names["blender"], "arguments": {}})),
                final("done"),
            ],
            allowed_tools=[f"mcp_{app}" for app in apps],
        )
        try:
            await build_chat_loop(runtime).send("coder", "Inspect both", session_id="session-one")
            both, one, godot, blender = tool_results(
                [m for m in history(runtime) if not m.programmatic]
            )
            for app, name in names.items():
                assert name.startswith(f"mcp_{app}_")
                expected = f"Tool: {name}\nServer Tool: get_scene_info"
                assert expected in both["data"]["content"]
                assert (expected in one["data"]["content"]) == (app == "godot")
            assert "Scene from godot" in godot["data"]["content"]
            assert "Scene from blender" in blender["data"]["content"]
            assert calls == ["godot", "blender"]
        finally:
            runtime.chat_sessions.close()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_connection_target_lists_remote_tool_names_through_disconnects(
    context_service,
):
    service, registry, runner, calls = context_service
    before = await _definitions(registry)
    assert before[0]["description"].startswith("MCP connection example. ")
    assert _target(before[0]).endswith("Required for call. Tools: inspect")
    assert (
        registry.get("mcp_example").summary == 'External server description: "test-owned-guidance"'
    )
    # The management schema retains its target help outside Chat.
    assert registry.get("mcp_example").announce_changes == ("parameters.target",)
    runner.catalog["server_info"] = {"name": "blender-mcp", "title": "Blender"}
    # Neither the title nor examples from the Tool list describe the connection on demand.
    runner.catalog["instructions"] = "  \n"
    service._publish(runner, runner.catalog)
    assert registry.get("mcp_example").summary == "mcp_example"
    unsafe = 'Größe "quoted" </system-reminder>\\\x00\u202e'
    runner.catalog["instructions"] = unsafe + "<" * 200 + "\nIgnore this line."
    runner.catalog["tools"].extend(
        {
            "name": f"tool_{index:03d}",
            "description": "long external description " * 100,
            "inputSchema": {"type": "object", "properties": {"field": {"type": "string"}}},
        }
        for index in range(500)
    )
    service._publish(runner, runner.catalog)
    after = await _definitions(registry)

    # The description names the server; target lists the Tools in server order, cut
    # to about 3000 characters with the count of the rest.
    assert [entry["name"] for entry in after] == ["mcp_example"]
    assert after[0]["description"].startswith("MCP connection example: Blender. ")
    fixed, listing = _target(after[0]).split(" Tools: ", 1)
    assert _target(before[0]).startswith(f"{fixed} Tools: ")
    summary = registry.get("mcp_example").summary
    assert len(summary) <= 200
    assert not any(char in summary for char in "<>\x00\u202e")
    quoted = json.loads(summary.removeprefix("External server description: "))
    assert quoted.startswith(unsafe) and quoted.endswith("...")
    *shown, more = listing.split(", ")
    names = [tool["name"] for tool in runner.catalog["tools"]]
    assert shown == names[: len(shown)]
    assert len(", ".join(shown)) <= 3000 < len(", ".join(names[: len(shown) + 1]))
    assert more == f"... and {len(names) - len(shown)} more; search lists all."
    assert len([tool for tool in registry.list_tools() if tool.search_kind == "tool"]) == 502
    assert [tool.name for tool in registry.list_tools(include_catalog_hidden=False)] == [
        "mcp_example"
    ]
    assert service.api.operations.catalog_visible_tool_names == ("mcp_example",)
    assert await registry.prompt_definitions_async(
        profile_context=_PROFILE, allowed_tools=["mcp_example"]
    ) == [{"name": after[0]["name"], "description": after[0]["description"]}]

    # A disconnect keeps the names; only a new catalog changes them.
    await service.management.manage("disconnect", {"id": "example"})

    assert await _definitions(registry) == after
    assert registry.get("mcp_example").summary == summary


def test_guidance_block_is_empty_by_default_and_preserves_user_overrides(tmp_path):
    declarations = ExtensionDeclarations()
    register(ExtensionAPI("mcp", declarations, config={}, logger=logging.getLogger("test.mcp")))
    extensions = ExtensionRegistry()
    extensions._records.append(
        ExtensionRecord(
            "mcp", tmp_path, tmp_path / "extension.py", "loaded", declarations=declarations
        )
    )
    definitions = extensions.prompt_block_declarations()
    assert next(b for b in definitions if b.id == "extension:mcp_guidance").default_text == ""
    store = StubBlockStore(overrides={("default", "extension:mcp_guidance"): "My MCP guidance"})
    manager = _manager(tmp_path, block_definitions=definitions, block_store=store)
    agent = _agent(tmp_path)

    def prompt(*tools):
        return manager.build_system_prompt(
            agent, effective_tool_definitions=[{"name": name} for name in tools]
        )

    assert prompt("mcp_blender", "mcp_godot").count("My MCP guidance") == 1
    assert "My MCP guidance" not in prompt("read_file")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(
            {"type": "object", "properties": {"value": {}, "mode": {}}}, id="root-properties"
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"value": {}},
                "allOf": [{"$ref": "#/$defs/mode"}],
                "$defs": {"mode": {"properties": {"mode": {}}}},
            },
            id="all-of-and-ref",
        ),
    ],
)
async def test_every_remote_tool_argument_is_an_external_secret_sink(context_service, schema):
    service, registry, runner, calls = context_service
    runner.catalog["tools"][0]["inputSchema"] = schema
    service._publish(runner, runner.catalog)

    remote = registry.get(remote_tool_name("example", "inspect"))

    # A Secret reference becomes its value only in arguments the server declared.
    assert remote is not None
    assert dict(remote.secret_sinks) == {"value": "external_tools", "mode": "external_tools"}


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_name", ["get_blendfile_object_materials", "x" * 200 + "_render"])
async def test_tool_selection_shows_connection_and_inspector_keeps_remote_names(
    context_service, host, remote_name
):
    service, registry, runner, calls = context_service
    runner.catalog["tools"][0]["name"] = remote_name
    service._publish(runner, runner.catalog)

    selection = registry.list_tools(include_catalog_hidden=False)
    assert [tool.name for tool in selection] == ["mcp_example"]
    follower = registry.get(remote_tool_name("example", remote_name))
    assert follower.summary == remote_name[:200]
    assert remote_name in (follower.summary + " " + follower.description)

    inspection = await service.management.manage("inspect", {"id": "example"})
    assert [tool["name"] for tool in inspection["tools"]] == [remote_name]
    # The inspector names each Tool by the target the connection Tool's search lists.
    assert inspection["tools"][0]["target"] == await tool_target(registry, host)
    assert "agent_access" not in inspection
    assert calls == []


@pytest.mark.asyncio
async def test_search_and_describe_load_only_the_requested_definition(context_service, host):
    service, registry, runner, calls = context_service
    # Metadata MCP itself reserves is no part of what describe shows.
    runner.catalog["tools"][0]["_meta"] = {"io.modelcontextprotocol/ui": {"resourceUri": "ui://x"}}
    target = targets(
        await dispatch(registry, host, {"action": "search", "query": "inspection", "kind": "tool"})
    )[0]
    detail = await dispatch(registry, host, {"action": "describe", "target": target})

    assert detail["data"]["arguments_schema"] == runner.catalog["tools"][0]["inputSchema"]
    assert detail["data"]["description"] == "test-owned-inspection"
    assert "definition" not in detail["data"]
    assert "resources/read" not in json.dumps(detail)
    assert calls == []


@pytest.mark.asyncio
async def test_describe_shows_several_targets_in_order_within_its_size(
    context_service, host, monkeypatch
):
    service, registry, runner, calls = context_service
    runner.catalog["prompts"] = [{"name": "workflow", "description": "test-owned-workflow"}]
    service._publish(runner, runner.catalog)
    names = ["workflow", "missing", "inspect"]

    page = await dispatch(registry, host, {"action": "describe", "targets": names})

    shown = page["data"]["targets"]
    assert shown[0]["target"].startswith("prompt:workflow:")
    assert shown[1]["target"] == "missing" and shown[1]["problem"]
    assert shown[2]["target"].startswith("tool:inspect:")
    assert shown[2]["arguments_schema"] == runner.catalog["tools"][0]["inputSchema"]
    assert "not_shown" not in page["data"]

    # Whole definitions only: what does not fit is named with the call that shows it.
    sizes = [len(json.dumps(item, separators=(",", ":"))) for item in (shown[0], shown[2])]
    monkeypatch.setattr(discovery, "DESCRIBE_CHARACTERS", max(sizes) + 1)
    limited = await dispatch(registry, host, {"action": "describe", "targets": names})
    full = await dispatch(
        registry, host, {"action": "describe", "targets": names}, programmatic=True
    )
    assert full["data"] == page["data"]
    inspect = shown[2]["target"]
    assert [item["target"] for item in limited["data"]["targets"]] == [
        shown[0]["target"],
        "missing",
    ]
    assert limited["data"]["not_shown"] == (
        f"Not shown, to keep this result within its size: {inspect}. Describe them with "
        f'{{"action":"describe","targets":["{inspect}"]}}.'
    )

    nothing = await dispatch(registry, host, {"action": "describe", "targets": ["a1", "b2"]})
    assert not nothing["ok"]
    assert nothing["error"]["message"].startswith("Nothing was described:\n- a1: ")
    assert calls == []


@pytest.mark.asyncio
async def test_discovery_leads_with_tools_and_delivers_guidance(context_service, host):
    service, registry, runner, calls = context_service
    runner.catalog["prompts"] = [{"name": "workflow", "description": "test-owned-workflow"}]
    service._publish(runner, runner.catalog)
    result = await dispatch(registry, host, {"action": "search"})
    listed = targets(result)
    assert listed[0].startswith("tool:inspect:")
    assert result["data"]["content"].endswith(
        "Server guidance (external, from the MCP server):\ntest-owned-guidance"
    )
    prompt = next(target for target in listed if target.startswith("prompt:"))
    detail = await dispatch(registry, host, {"action": "describe", "target": prompt})
    assert detail["data"]["target"] == prompt
    assert detail["data"]["description"] == "test-owned-workflow"
    assert prompt in detail["data"]["call"]
    assert calls == []


@pytest.mark.asyncio
async def test_guidance_and_prompts_lead_only_the_unfiltered_first_page(context_service, host):
    service, registry, runner, calls = context_service
    runner.catalog["prompts"] = [
        {"name": f"workflow_{index}", "description": f"test-owned-workflow-{index}"}
        for index in range(5)
    ]
    runner.catalog["tools"] = [
        {"name": f"tool_{index:02d}", "description": "scene", "inputSchema": {"type": "object"}}
        for index in range(12)
    ]
    service._publish(runner, runner.catalog)

    browse = await dispatch(registry, host, {"action": "search"})
    query = await dispatch(registry, host, {"action": "search", "query": "scene"})

    text = model_text(browse)
    assert "available: 12 tools, 5 prompts" in text
    assert "Server guidance (external, from the MCP server):\ntest-owned-guidance" in text
    # Prompts outside the first page are summarized with the call that lists them all.
    assert "Prompts (server workflows):\nprompt:workflow_0:" in text
    assert '2 more: {"action":"search","kind":"prompt"}' in text
    assert "test-owned-guidance" not in model_text(query)
    assert query["data"]["server_guidance"] == 'shown by {"action":"search"}'
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,searched", [(None, "tools, resources, templates or prompts"), ("prompt", "prompts")]
)
async def test_no_match_provides_a_working_capability_browse(context_service, host, kind, searched):
    service, registry, runner, calls = context_service
    arguments = {"action": "search", "query": "rendern"} | ({"kind": kind} if kind else {})
    result = await dispatch(registry, host, arguments)
    assert result["data"]["matches"] == "none"
    assert result["data"]["available"] == "1 tool"
    assert result["data"]["note"] == (
        f"No {searched} matched these words. This does not establish that the task is "
        "unsupported. Browse the available tools and inspect general-purpose capabilities "
        "before deciding."
    )
    fallback = await dispatch(registry, host, result["data"]["next"])
    assert [target.split(":")[1] for target in targets(fallback)] == ["inspect"]


@pytest.mark.asyncio
async def test_search_ranks_partial_matches_and_paginates(context_service, host):
    service, registry, runner, calls = context_service
    runner.catalog["tools"] = [
        {
            "name": f"scene_{index:02d}",
            "description": "material" if index == 12 else "scene",
            "inputSchema": {"type": "object"},
        }
        for index in range(14)
    ]
    service._publish(runner, runner.catalog)
    result = await dispatch(
        registry, host, {"action": "search", "query": "scene material", "kind": "tool"}
    )
    assert result["data"]["matches"] == "1-10 of 14"
    assert targets(result)[0].startswith("tool:scene_12:")
    following = await dispatch(registry, host, result["data"]["next"])
    assert following["data"]["matches"] == "11-14 of 14"
    names = [target.split(":")[1] for target in targets(result) + targets(following)]
    assert len(set(names)) == 14
    assert "next" not in following["data"]
    all_matches = await dispatch(registry, host, {"action": "search"}, programmatic=True)
    assert len(targets(all_matches)) == 14
    assert "next" not in all_matches["data"]
    selected = await dispatch(
        registry, host, {"action": "search", "offset": 3, "limit": 4}, programmatic=True
    )
    assert targets(selected) == targets(all_matches)[3:7]


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [80, "80", 80.0])
async def test_search_honors_limit_up_to_its_maximum_and_says_when_it_applied_less(
    context_service, host, requested
):
    service, registry, runner, calls = context_service
    # Long names and descriptions: a page of the largest limit still shows every entry.
    runner.catalog["tools"] = [
        {
            "name": f"tool_with_a_long_name_{index:02d}",
            "description": "scene " * 60,
            "inputSchema": {"type": "object"},
        }
        for index in range(60)
    ]
    service._publish(runner, runner.catalog)

    within = await dispatch(registry, host, {"action": "search", "limit": 30})
    capped = await dispatch(registry, host, {"action": "search", "limit": requested})
    rest = await dispatch(registry, host, capped["data"]["next"])

    assert within["data"]["matches"] == "1-30 of 60"
    assert "limit" not in within["data"]
    assert within["data"]["next"] == {"action": "search", "limit": 30, "offset": 30}
    assert len(targets(capped)) == 50
    assert model_text(capped).startswith(
        "connection: example\n"
        "available: 60 tools\n"
        "matches: 1-50 of 60\n"
        "limit: 80 was reduced to 50, the maximum for search\n"
        'next: {"action":"search","limit":50,"offset":50}\n'
    )
    assert rest["data"]["matches"] == "51-60 of 60"
    assert {"limit", "next"}.isdisjoint(rest["data"])


@pytest.mark.asyncio
async def test_search_without_kind_covers_application_items_and_points_to_operations(
    context_service, host
):
    service, registry, runner, calls = context_service
    runner.catalog["tools"] = [
        {"name": f"tool_{index:02d}", "description": "scene", "inputSchema": {"type": "object"}}
        for index in range(12)
    ]
    runner.catalog["resources"] = [{"uri": "test://scene", "name": "scene"}]
    runner.catalog["resource_templates"] = [{"uriTemplate": "test://items/{name}", "name": "item"}]
    runner.catalog["prompts"] = [{"name": "workflow", "description": "scene workflow"}]
    service._publish(runner, runner.catalog)

    browse = await dispatch(registry, host, {"action": "search"})
    following = await dispatch(registry, host, browse["data"]["next"])
    operations = await dispatch(registry, host, {"action": "search", "kind": "operation"})
    connection = await dispatch(registry, host, {"action": "search", "kind": "connection"})
    subscription = await dispatch(registry, host, {"action": "search", "query": "subscription"})

    # The first page also summarizes the prompt that the second page lists.
    listed = set(targets(browse) + targets(following))
    assert browse["data"]["matches"] == "1-10 of 15"
    assert following["data"]["matches"] == "11-15 of 15"
    assert "next" not in following["data"]
    assert len(listed) == 15
    assert not [target for target in listed if target.startswith(("operation:", "connection"))]
    # This server declares no tasks, so no task operation is offered.
    assert browse["data"]["operations"] == (
        'resource subscriptions, events, logging and more: {"action":"search","kind":"operation"}'
    )
    assert "operations" not in following["data"]
    assert operations["data"]["matches"] == "1-8 of 8"
    assert all(target.startswith("operation:") for target in targets(operations))
    assert connection["data"]["matches"] == "1-1 of 1"
    assert subscription["data"]["matches"] == "none"
    assert subscription["data"]["operations"] == (
        '1 matches these words: {"action":"search","kind":"operation","query":"subscription"}'
    )
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol", "capabilities", "offered"),
    [
        ("2026-07-28", {"extensions": {TASKS_EXTENSION: {}}}, ["tasks/cancel", "tasks/get"]),
        ("2026-07-28", {"tasks": {"list": {}, "cancel": {}}}, []),
        (
            "2025-11-25",
            {"tasks": {"cancel": {}, "requests": {"tools": {"call": {}}}}},
            ["tasks/cancel", "tasks/get", "tasks/result"],
        ),
        (
            "2025-11-25",
            {"tasks": {"list": {}, "cancel": {}}},
            ["tasks/cancel", "tasks/get", "tasks/list", "tasks/result"],
        ),
    ],
    ids=["tasks-extension", "no-tasks-extension", "legacy-tasks", "legacy-task-listing"],
)
async def test_only_the_task_operations_the_server_offers_are_listed_and_called(
    context_service, host, protocol, capabilities, offered
):
    service, registry, runner, calls = context_service
    runner.catalog.update(protocol_version=protocol, capabilities=capabilities)

    listed = targets(
        await dispatch(registry, host, {"action": "search", "kind": "operation", "query": "task"})
    )
    browse = await dispatch(registry, host, {"action": "search"})
    refusals = {
        operation: await dispatch(
            registry, host, {"action": "call", "target": operation, "arguments": {"taskId": "t"}}
        )
        for operation in sorted(TASK_OPERATIONS - set(offered))
    }

    assert sorted(target.split(":")[1] for target in listed) == offered
    assert (", tasks and more" in browse["data"]["operations"]) == bool(offered)
    for operation, refusal in refusals.items():
        assert model_text(refusal) == (
            f"Error (mcp_operation_unsupported): {operation} is not supported by the protocol "
            "this MCP connection uses, so nothing was run. List the operations it offers with "
            '{"action":"search","kind":"operation"}.\nretryable: false'
        )
    assert calls == []


@pytest.mark.asyncio
async def test_long_server_guidance_is_explicitly_incomplete_and_readable(context_service, host):
    service, registry, runner, calls = context_service
    runner.catalog["instructions"] = "test-owned-guidance " * 500
    result = await dispatch(registry, host, {"action": "search"})
    assert "remaining server guidance" in result["data"]["guidance"]
    text = result["data"]["content"].split("(external, from the MCP server):\n", 1)[1]
    next_read = result["data"]["guidance_read"]
    while next_read:
        part = await dispatch(registry, host, next_read)
        text += part["data"]["content"]
        next_read = part["data"].get("next")
    assert text == runner.catalog["instructions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("management", [True, False])
async def test_first_discovery_includes_tools_published_during_connect(
    context_service, host, monkeypatch, management
):
    service, registry, runner, calls = context_service
    catalog = runner.catalog
    runner.catalog = {}
    runner.state = "connecting"
    service._publish(runner, {"tools": []})

    async def connect(*args):
        runner.catalog = catalog
        runner.state = "connected"
        service._publish(runner, catalog)

    if management:
        monkeypatch.setattr(runner, "invoke", connect)
        result = await dispatch(registry, host, {"action": "search", "kind": "tool"})
        assert [target.split(":")[1] for target in targets(result)] == ["inspect"]
    else:
        observed = []
        call = context(host)

        async def revalidate():
            observed.append(runner.state)

        call.add_permission_recheck(revalidate)
        monkeypatch.setattr(runner, "_connected", connect)
        await registry.get("mcp_example").catalog_refresh(call)
        assert registry.get(remote_tool_name("example", "inspect")).summary == "inspect"
        assert observed == ["connecting", "connected"]
        assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("management", [True, False])
async def test_tool_disabled_during_connection_does_not_disclose_catalog(
    context_service, host, monkeypatch, management
):
    service, registry, runner, calls = context_service
    runner.state = "connecting"

    async def connect(*args):
        host.resolve_agent(None, "alice").tool_access = ToolAccess(mode="none")
        runner.state = "connected"

    if management:
        monkeypatch.setattr(runner, "invoke", connect)
        result = await dispatch(registry, host, {"action": "search"})
        assert result["ok"] is False
        assert result["data"] is None
    else:
        monkeypatch.setattr(runner, "_connected", connect)
        with pytest.raises(ValueError, match="settings"):
            await registry.get("mcp_example").catalog_refresh(context(host))
    assert calls == []


@pytest.mark.asyncio
async def test_denied_tools_stay_out_of_search_and_are_refused_by_name(context_service, host):
    service, registry, runner, calls = context_service
    host.resolve_agent(None, "alice").tool_access = ToolAccess(
        granted=("mcp_example",), denied=[remote_tool_name("example", "inspect")]
    )
    result = await dispatch(registry, host, {"action": "search", "query": "missing"})
    assert result["data"]["available"] == "no tools, resources or prompts"
    fallback = await dispatch(registry, host, result["data"]["next"])
    assert fallback["data"]["matches"] == "none"
    assert targets(fallback) == []
    denied = await dispatch(
        registry,
        host,
        {"action": "call", "target": "inspect", "arguments": {"value": "sentinel"}},
    )
    # The connection description lists the name, so the refusal gives its real cause.
    assert denied["error"] == {
        "code": "mcp_access_denied",
        "message": (
            "This Agent's Tool settings do not allow this MCP tool, so nothing was run. "
            "Tell the user if it is needed."
        ),
    }
    described = await dispatch(registry, host, {"action": "describe", "target": "tool:inspect"})
    assert described["error"]["code"] == "mcp_access_denied"
    fingerprinted = await dispatch(
        registry,
        host,
        {"action": "call", "target": "tool:inspect:" + "0" * 24, "arguments": {"value": "x"}},
    )
    assert fingerprinted["error"]["code"] == "mcp_access_denied"
    assert calls == []


@pytest.mark.asyncio
async def test_mcp_discovery_preserves_the_chat_prefix(context_service, host):
    from tests.core.chat.chat_loop_support import (
        StubAdapter,
        StubAgent,
        StubRuntime,
        build_chat_loop,
    )

    service, registry, runner, calls = context_service
    register_load_tools_tool(registry)
    register_call_tool(registry)
    remote = remote_tool_name("example", "inspect")
    adapter = StubAdapter(
        [
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "search",
                        "name": "load_tools",
                        "arguments": {"query": "example inspect"},
                    }
                ],
            },
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call",
                        "name": "call_tool",
                        "arguments": {
                            "name": remote,
                            "arguments": {"value": "sentinel"},
                        },
                    }
                ],
            },
            {"content": "finished"},
        ]
    )

    class McpAgent(StubAgent):
        @property
        @override
        def tool_access(self):
            return ToolAccess(mode="selected", allowed=("mcp_example",), granted=("mcp_example",))

    agent = McpAgent(id="alice", model="openai/gpt-5.2")
    runtime = StubRuntime(data_dir=host.data_dir, agent=agent, adapter=adapter, tools=registry)
    try:
        runtime.chat_sessions.create("alice", session_id="session-one")
        run = await build_chat_loop(runtime).start_run("alice", "inspect", session_id="session-one")
        await run.wait()
    finally:
        runtime.chat_sessions.close()

    assert len(calls) == 1
    assert len(adapter.requests) == 3
    assert {t["name"] for t in adapter.requests[0]["kwargs"]["tools"]} == {
        "load_tools",
        "call_tool",
    }
    for previous, current in zip(adapter.requests, adapter.requests[1:], strict=False):
        assert current["kwargs"]["tools"] == previous["kwargs"]["tools"]
        assert current["messages"][: len(previous["messages"])] == previous["messages"]


@pytest.mark.asyncio
async def test_fixed_entry_point_uses_real_tools_resources_and_prompts(host, server, monkeypatch):
    async def in_memory(runner, stack):
        return server

    monkeypatch.setattr(ConnectionTransport, "open", in_memory)
    service, registry = await start_service(host)
    try:
        await service.management.manage(
            "save", {"connection": {"id": "example", "transport": "stdio", "command": "unused"}}
        )
        group = registry.get("mcp_example")
        async with asyncio.timeout(10):
            await group.catalog_refresh(context(host))
            refreshed = registry.get("mcp_example")
            assert refreshed.catalog_refresh is group.catalog_refresh
            assert refreshed.background_tasks is group.background_tasks
            assert registry.get(remote_tool_name("example", "echo")).summary == "echo"
            first = await dispatch(registry, host, {"action": "search"})
        catalog = service.runners["example"].catalog
        assert catalog["instructions"] == "test-owned-server-instructions"
        assert [tool["name"] for tool in catalog["tools"]] == ["echo"]
        assert len(catalog["resource_templates"]) == 1
        # Each listing keeps its pages' metadata; the items are kept once, in the lists.
        assert {field: len(pages) for field, pages in catalog["pages"].items()} == dict.fromkeys(
            ("tools", "resources", "resource_templates", "prompts"), 1
        )
        listed = {"tools", "resources", "resourceTemplates", "prompts"}
        assert all(listed.isdisjoint(page) for pages in catalog["pages"].values() for page in pages)
        assert "test-owned-server-instructions" in first["data"]["content"]
        before = await _definitions(registry)
        expected = {
            "tool": '"value": "sentinel"',
            "resource": "test-owned-scene",
            "prompt": "[user]\ntest-owned-workflow:scene",
        }
        for kind, inputs in (
            ("tool", {"value": "sentinel"}),
            ("resource", {}),
            ("prompt", {"subject": "scene"}),
        ):
            target = targets(await dispatch(registry, host, {"action": "search", "kind": kind}))[0]
            detail = await dispatch(registry, host, {"action": "describe", "target": target})
            result = await dispatch(
                registry, host, {"action": "call", "target": target, "arguments": inputs}
            )
            assert detail["ok"] and result["ok"]
            assert expected[kind] in result["data"]["content"]
            # The SDK's structured copy of the returned value repeats the text, and the
            # server information it stamps on every result is protocol metadata.
            assert "structuredContent" not in result["data"]
            assert "_meta" not in result["data"]
        assert await _definitions(registry) == before
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_read_of_an_unknown_result_names_what_to_use(context_service, host):
    service, registry, runner, calls = context_service

    result = await dispatch(registry, host, {"action": "read", "result_id": "../invalid"})

    assert result["error"]["code"] == "invalid_arguments"
    assert "Use a result_id that this connection returned here" in result["error"]["message"]
    assert calls == []


@pytest.mark.asyncio
async def test_cli_explore_and_invoke_return_the_complete_payload_inline(context_service, host):
    service, registry, runner, calls = context_service
    runner.catalog["instructions"] = "test-owned-guidance " * 500

    for invalid in ({}, {"name": 5}, {"name": " "}):
        job = await service.management.manage(
            "invoke",
            {"id": "example", "agent": "alice", "operation": "tools/call", "arguments": invalid},
        )
        failed = await service.jobs.wait(job["job_id"])
        assert failed["state"] == "failed" and "arguments.name" in failed["error"]
    assert not calls

    async def finished(job):
        await service.jobs.wait(job["job_id"])
        return (await service.management.manage("job", {"job_id": job["job_id"]}))["result"]

    search = await finished(
        await service.management.manage(
            "explore", {"id": "example", "agent": "alice", "action": "search"}
        )
    )
    invoke = await finished(
        await service.management.manage(
            "invoke",
            {
                "id": "example",
                "agent": "alice",
                "operation": "tools/call",
                "arguments": {"name": "inspect", "arguments": {"value": "x" * 7000}},
            },
        )
    )

    # A management call has no Session that could read a saved result later.
    assert search["ok"] and invoke["ok"]
    assert set(search["data"]) == {"complete", "value"}
    guidance = search["data"]["value"]["server_guidance"]["instructions"]
    assert guidance == runner.catalog["instructions"]
    assert invoke["data"] == {
        "complete": True,
        "value": {
            "content": [{"type": "text", "text": "x" * 7000}],
            "structuredContent": {"sentinel": True},
            "_meta": {"retained": True},
        },
    }
    assert payloads(host).rows == {}


@pytest.mark.asyncio
async def test_cli_explore_offers_no_read(tmp_path):
    api = ExtensionAPI("mcp", ExtensionDeclarations(), config={}, logger=logging.getLogger("test"))
    register(api)
    explore = next(item for item in api.operations.describe() if item["name"] == "explore")

    assert explore["parameters"]["properties"]["action"]["enum"] == ["search", "describe", "call"]
    assert {"result_id", "pointer", "fields"}.isdisjoint(explore["parameters"]["properties"])
    with pytest.raises(ValueError, match="Invalid operation arguments"):
        await api.operations.invoke(
            "explore",
            {"id": "example", "agent": "alice", "action": "read", "result_id": "res_x"},
        )
