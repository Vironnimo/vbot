"""MCP connections follow the shared Tool access policy, including temporary Agents."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.tools.availability import ToolAccess, resolve_tool_access
from core.tools.tools import ToolNotAllowedError, ToolNotFoundError
from resources.extensions.mcp import client as mcp_client
from resources.extensions.mcp._transport import ConnectionTransport
from resources.extensions.mcp.client import InvocationNotSentError
from resources.extensions.mcp.extension import remote_tool_name
from tests.resources.extensions.mcp.mcp_test_support import (
    allowed_tools,
    context,
    dispatch,
    model_text,
    runner_for,
    start_service,
    targets,
)

_CONNECTION = ("mcp_example",)


# The mode and denial combinations themselves are core Tool access rules
# (tests/core/tools/test_availability.py); these rows check that the connection Tool
# is an ordinary Tool whose remote Tools follow it, for ordinary and temporary Agents.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_id", "project_id", "policy", "enabled"),
    [
        ("alice", "studio", ToolAccess(), True),
        ("alice", None, ToolAccess(mode="selected", allowed=("read",)), False),
        ("tmp_peer", None, ToolAccess(mode="selected", allowed=_CONNECTION), True),
        ("alice", None, ToolAccess(denied=_CONNECTION), False),
    ],
)
async def test_connection_policy_controls_definitions_and_real_dispatch(
    context_service, host, agent_id, project_id, policy, enabled
):
    service, registry, runner, calls = context_service
    host.resolve_agent(None, "alice").tool_access = policy
    ctx = context(host, agent_id, project_id)
    allowed = resolve_tool_access(policy, registry.list_tools(), "off").allowed_tools
    assert bool(await registry.provider_definitions_async(allowed)) is enabled
    remote = remote_tool_name("example", "inspect")
    assert (remote in allowed) is enabled
    if not enabled:
        with pytest.raises(ToolNotAllowedError):
            await registry.dispatch(ctx, {"action": "search"}, allowed)
        with pytest.raises(ToolNotAllowedError):
            await registry.dispatch(replace(ctx, tool_name=remote), {"value": "sentinel"}, allowed)
        assert calls == []
        return
    result = await registry.dispatch(ctx, {"action": "search", "kind": "tool"}, allowed)
    target = targets(result)[0]
    result = await registry.dispatch(
        ctx, {"action": "call", "target": target, "arguments": {"value": "sentinel"}}, allowed
    )
    assert result["ok"]
    assert calls == [("tools/call", {"name": "inspect", "arguments": {"value": "sentinel"}})]


@pytest.mark.asyncio
async def test_tools_published_later_follow_the_connection_and_explicit_denials_win(
    context_service,
):
    service, registry, runner, calls = context_service
    denied = remote_tool_name("example", "denied")
    policy = ToolAccess(mode="selected", allowed=_CONNECTION, denied=(denied,))

    service._publish(
        runner,
        {
            "tools": [
                {"name": name, "inputSchema": {"type": "object"}}
                for name in ("inspect", "new", "denied")
            ]
        },
    )

    allowed = resolve_tool_access(policy, registry.list_tools(), "off").allowed_tools
    assert remote_tool_name("example", "new") in allowed
    assert denied not in allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", ["agent", "run", "live"])
async def test_direct_remote_dispatch_rechecks_revoked_parent(context_service, host, restriction):
    service, registry, runner, calls = context_service
    stale_allowed = allowed_tools(registry, host)
    ctx = replace(context(host), tool_name=remote_tool_name("example", "inspect"))
    if restriction == "agent":
        host.resolve_agent(None, "alice").tool_access = ToolAccess(mode="none")
    elif restriction == "run":
        ctx = replace(ctx, tool_restriction=(ctx.tool_name,))
    else:
        ctx = replace(
            ctx, tool_denial_resolver=lambda name: "denied" if name == "mcp_example" else None
        )
    result = await registry.dispatch(ctx, {"value": "sentinel"}, stale_allowed)
    assert result["error"]["code"] == "mcp_access_denied"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [None, "schema", "removed"])
async def test_known_tool_reconnects_and_checks_the_new_definition_before_dispatch(
    context_service, host, monkeypatch, changed
):
    service, registry, runner, calls = context_service
    runner.state = "failed"
    name = remote_tool_name("example", "inspect")

    async def reconnect():
        assert not calls
        if changed == "removed":
            runner.catalog["tools"] = []
        elif changed == "schema":
            runner.catalog["tools"][0]["inputSchema"]["properties"]["value"]["type"] = "integer"
        service._publish(runner, runner.catalog)
        runner.state = "connected"

    monkeypatch.setattr(runner, "_connected", reconnect)
    result = await registry.dispatch(
        replace(context(host), tool_name=name), {"value": "sentinel"}, allowed_tools(registry, host)
    )
    assert runner.state == "connected"
    if changed:
        assert result["error"]["code"] == "mcp_tool_changed"
        assert not calls
    else:
        assert result["ok"]
        assert calls == [("tools/call", {"name": "inspect", "arguments": {"value": "sentinel"}})]


@pytest.mark.asyncio
async def test_waiting_call_never_moves_to_a_reconfigured_server(
    context_service, host, monkeypatch
):
    service, registry, runner, calls = context_service
    monkeypatch.setattr(mcp_client.ConnectionRunner, "start", lambda self: None)
    name = remote_tool_name("example", "inspect")
    waiting = registry.get(name).handler
    await service.management.manage(
        "save",
        {"connection": {"id": "example", "transport": "stdio", "command": "new-command"}},
    )
    replacement = service.runners["example"]
    assert replacement is not runner
    replacement.catalog, replacement.state = runner.catalog, "connected"
    replacement.invoke = runner.invoke
    service._publish(replacement, replacement.catalog)

    result = await waiting(replace(context(host), tool_name=name), {"value": "sentinel"})

    assert result["error"]["code"] == "mcp_tool_changed"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "change"),
    [
        ("connection", "catalog"),
        ("remote", "catalog"),
        ("remote", "schema"),
        ("connection", "endpoint"),
        ("remote", "disable"),
        ("connection", "remove"),
    ],
)
async def test_prepared_call_keeps_its_connection_and_tool_contract(
    context_service, host, monkeypatch, entry, change
):
    service, registry, runner, calls = context_service
    monkeypatch.setattr(mcp_client.ConnectionRunner, "start", lambda self: None)
    allowed = allowed_tools(registry, host)
    ctx = context(host)
    arguments = {"value": "sentinel"}
    if entry == "connection":
        arguments = {"action": "call", "target": "tool:inspect", "arguments": arguments}
    else:
        ctx = replace(ctx, tool_name=remote_tool_name("example", "inspect"))
    prepared = asyncio.Event()
    release = asyncio.Event()

    async def wait_for_change():
        prepared.set()
        await release.wait()

    ctx.add_permission_recheck(wait_for_change)
    pending = asyncio.create_task(registry.dispatch(ctx, arguments, allowed))
    try:
        await asyncio.wait_for(prepared.wait(), 2)
        if change == "catalog":
            runner.catalog["tools"].append({"name": "new", "inputSchema": {"type": "object"}})
            service._publish(runner, runner.catalog)
        elif change == "schema":
            runner.catalog["tools"][0]["outputSchema"] = {"type": "object"}
            service._publish(runner, runner.catalog)
        elif change == "endpoint":
            await service.management.manage(
                "save",
                {"connection": {"id": "example", "transport": "stdio", "command": "new-command"}},
            )
        else:
            await service.management.manage(change, {"id": "example"})
    finally:
        release.set()
    if change == "catalog":
        assert (await pending)["ok"]
        assert calls == [("tools/call", {"name": "inspect", "arguments": {"value": "sentinel"}})]
    else:
        with pytest.raises(ToolNotFoundError if change == "remove" else ToolNotAllowedError):
            await pending
        assert calls == []


def _disable(service):
    service.connections["example"] = {**service.connections["example"], "enabled": False}


def _remove(service):
    del service.connections["example"]


def _stop(service):
    service._closed = True


_DISABLED = (
    "Error (mcp_access_denied): The MCP connection example is disabled, so nothing was "
    "run. Tell the user to enable it in Settings -> Integrations -> Extensions -> MCP "
    "connections if it is needed.\nretryable: false"
)
_REMOVED = (
    "Error (mcp_request_failed): The MCP connection example was removed, so nothing was run. "
    "Tell the user if it is needed.\nretryable: false"
)
_STOPPED = (
    "Error (mcp_request_failed): The MCP Extension is not running, so nothing was run. Try "
    "once more, and if it fails again, tell the user that the MCP Extension is not running."
    "\nretryable: true"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "while_connecting", "expected"),
    [
        pytest.param(_disable, True, _DISABLED, id="disabled-while-connecting"),
        pytest.param(_remove, True, _REMOVED, id="removed-while-connecting"),
        pytest.param(_stop, True, _STOPPED, id="stopped-while-connecting"),
        pytest.param(_stop, False, _STOPPED, id="stopped-before-the-call"),
    ],
)
async def test_connection_gone_before_any_effect_names_what_the_user_can_do(
    context_service, host, monkeypatch, change, while_connecting, expected
):
    # A connection disabled or removed, or an Extension stopped, runs nothing, so
    # none of them may read as an access denial or an unknown outcome.
    service, registry, runner, calls = context_service
    runner.state = "connecting"

    async def connect(*args):
        change(service)
        runner.state = "connected"

    monkeypatch.setattr(runner, "invoke", connect)
    if not while_connecting:
        change(service)
    result = await dispatch(registry, host, {"action": "search"})

    assert model_text(result) == expected
    assert calls == []


@pytest.mark.asyncio
async def test_same_name_in_other_project_does_not_inherit_access(context_service, host):
    service, registry, runner, calls = context_service
    allowed = host.resolve_agent(None, "alice")
    blocked = SimpleNamespace(
        tool_access=ToolAccess(mode="none"), memory_prompt_mode="off", workspace=""
    )
    service.host = replace(
        host, resolve_tool_agent=lambda ctx: allowed if ctx.project_id is None else blocked
    )

    own = await dispatch(registry, host, {"action": "search"})
    other = await dispatch(registry, host, {"action": "search"}, project="other")

    assert own["ok"]
    assert other["error"]["code"] == "mcp_access_denied"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "failure"),
    [
        ("deny", "mcp_access_denied"),
        ("remove", "mcp_tool_changed"),
        ("error", "mcp_request_failed"),
    ],
)
async def test_queued_call_rechecks_access_before_remote_effect(
    host, server, monkeypatch, change, failure
):
    # One call at a time, so the second waits in the queue while access changes.
    monkeypatch.setattr(mcp_client, "CONNECTION_CONCURRENCY", 1)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    @server.tool()
    async def hold(value: str) -> str:
        calls.append(value)
        started.set()
        await release.wait()
        return value

    async def in_memory(runner, stack):
        return server

    def unavailable(call_context):
        raise OSError("test-owned-policy-store-unavailable")

    def call(value):
        ctx = replace(context(host), tool_name=remote_tool_name("example", "hold"))
        return asyncio.create_task(
            registry.dispatch(ctx, {"value": value}, allowed_tools(registry, host))
        )

    monkeypatch.setattr(ConnectionTransport, "open", in_memory)
    service, registry = await start_service(host)
    first = second = None
    try:
        await service.management.manage(
            "save", {"connection": {"id": "example", "transport": "stdio", "command": "unused"}}
        )
        runner = service.runners["example"]
        await runner.ensure_catalog()
        async with asyncio.timeout(5):
            first = call("first")
            await started.wait()
            second = call("second")
            while runner._queue.empty():
                await asyncio.sleep(0)
            if change == "remove":
                runner.catalog["tools"] = []
                service._publish(runner, runner.catalog)
            elif change == "error":
                runner._authorize = unavailable
            else:
                host.resolve_agent(None, "alice").tool_access = ToolAccess(mode="none")
            release.set()
            assert (await first)["data"]["content"] == "first"
            assert (await second)["error"]["code"] == failure
        assert calls == ["first"]
    finally:
        for task in (first, second):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (first, second) if task), return_exceptions=True)
        await service.close()


@pytest.mark.asyncio
async def test_connection_loss_during_authorization_refuses_unsent_call(host, server, monkeypatch):
    monkeypatch.setattr(mcp_client, "CONNECTION_CONCURRENCY", 1)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    @server.tool()
    def record() -> str:
        calls.append("started")
        return "done"

    async def authorize(_context):
        entered.set()
        await release.wait()

    runner = runner_for(host, server, monkeypatch)
    runner._authorize = authorize
    call = asyncio.create_task(
        runner.invoke("tools/call", {"name": "record", "arguments": {}}, context(host))
    )
    try:
        async with asyncio.timeout(1):
            await entered.wait()
            runner._lose("test transport loss")
            release.set()
            with pytest.raises(InvocationNotSentError):
                await call
        assert calls == []
    finally:
        release.set()
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await runner.close()
