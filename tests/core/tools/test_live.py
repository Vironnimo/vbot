"""Live Tools: only the Agents of a Live call get them, and calls reach that call."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from core.permissions import PermissionBoundary
from core.tools import ToolCall, ToolExecutor, ToolRegistry, tool_success
from core.tools._tool_context import ToolContext
from core.tools.availability import ToolAccess, resolve_tool_access
from core.tools.live import LIVE_TOOL_NAMES, MAX_LIVE_TEXT_CHARS, LiveToolHosts, register_live_tools
from tests.core.tools.tools_test_support import (
    dispatch_as_executor,
    make_context,
    make_execution_config,
)


class FakeCall:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def run_live_tool(self, name: str, arguments: Any) -> dict[str, Any]:
        self.calls.append((name, arguments))
        return tool_success({"content": f"ran {name}"})

    async def vbot_request(self, request: str | None) -> dict[str, Any]:
        self.calls.append(("vbot_request", request))
        return tool_success({"content": "answered"})


def _registry() -> tuple[ToolRegistry, LiveToolHosts]:
    registry, hosts = ToolRegistry(), LiveToolHosts()
    register_live_tools(registry, hosts)
    return registry, hosts


async def _run(registry: ToolRegistry, name: str, session_id: str, arguments: Any) -> Any:
    context = ToolContext(
        agent_id="live-voice",
        session_id=session_id,
        run_id="run-1",
        tool_call_id="call-1",
        tool_name=name,
        tool_call_index=0,
        workspace=Path("."),
        vbot_root=Path("."),
        data_root=Path("."),
        permissions=PermissionBoundary.UNRESTRICTED,
    )
    result = registry.get(name).handler(context, arguments)
    return await result if inspect.isawaitable(result) else result


def test_live_tools_need_a_live_call_policy() -> None:
    registry, _hosts = _registry()

    for name in (*LIVE_TOOL_NAMES, "vbot_request", "live_session"):
        tool = registry.get(name)
        assert tool.constraints == ("live_call",)
        # An All-mode policy without the Live call flag never gets them.
        assert (
            name
            not in resolve_tool_access(ToolAccess(), registry.list_tools(), "off").allowed_tools
        )
    # The call picks its own voice Tool. Settings never lists either.
    for name in ("vbot_request", "live_session"):
        assert not registry.get(name).catalog_visible
        assert name not in LIVE_TOOL_NAMES
    assert (
        "live_session"
        not in resolve_tool_access(
            ToolAccess(live_call=True), registry.list_tools(), "off"
        ).allowed_tools
    )


@pytest.mark.asyncio
async def test_calls_reach_the_call_their_session_is_bound_to() -> None:
    registry, hosts = _registry()
    call = FakeCall()
    hosts.bind("voice-1", call)

    ran = await _run(registry, "overview", "voice-1", {"agent": "Coder"})
    asked = await _run(registry, "vbot_request", "voice-1", {"request": "  Open s1  "})
    unworded = await _run(registry, "vbot_request", "voice-1", {})

    assert (ran, asked) == (
        tool_success({"content": "ran overview"}),
        tool_success({"content": "answered"}),
    )
    assert unworded["ok"] is True
    # Explicit wording is preserved; native voice delegation can omit it.
    assert call.calls == [
        ("overview", {"agent": "Coder"}),
        ("vbot_request", "  Open s1  "),
        ("vbot_request", None),
    ]


@pytest.mark.asyncio
async def test_voice_requests_keep_the_explicit_wording_or_refuse_before_handing_on() -> None:
    registry, hosts = _registry()
    call = FakeCall()
    hosts.bind("voice-1", call)
    context = make_context("vbot_request", session_id="voice-1")
    for arguments in ({"request": "Read s1"}, '{"request":"Read s1"}', "Read s1", {}):
        assert (await dispatch_as_executor(registry, context, arguments))["ok"]
    for invalid in (
        {"request": ["s1"]},
        {"request": ""},
        {"request": " \n\t"},
        {"target": "s1"},
        {"request": "Read s1", "target": "s2"},
        '{"request":',
        '{"request":"Read s1","request":"Read s2"}',
        {"request": "a" * MAX_LIVE_TEXT_CHARS + " "},
    ):
        result = await dispatch_as_executor(registry, context, invalid)
        assert result["error"]["code"] == "invalid_arguments"
    assert call.calls == [("vbot_request", "Read s1")] * 3 + [("vbot_request", None)]


@pytest.mark.asyncio
async def test_live_session_keeps_status_and_focus_separate_from_messages() -> None:
    registry, hosts = _registry()
    call = FakeCall()
    hosts.bind("voice-1", call)
    context = make_context("live_session", session_id="voice-1")
    valid = [
        {"action": "ask", "text": '  Use "test.csv".\nKeep the header.  '},
        {"action": "steer", "text": "Keep all rows."},
        {"action": "queue", "text": "Then compare both files."},
        {"action": "status"},
        {"action": "switch", "target": "previous"},
        {"action": "stop"},
    ]
    for arguments in valid:
        assert (await dispatch_as_executor(registry, context, arguments))["ok"]
    assert (await dispatch_as_executor(registry, context, '{"operation":"ASK","message":"yes"}'))[
        "ok"
    ]
    for invalid in (
        {},
        {"text": "Do this."},
        {"request": '{"action":"stop"}'},
        {"action": "ask"},
        {"action": "steer", "text": " \n\t"},
        {"action": "queue", "text": "a" * (MAX_LIVE_TEXT_CHARS + 1)},
        {"action": "ask", "text": "yes", "message": "no"},
        {"action": "ask", "text": "yes", "target": "Coder"},
        {"action": "switch", "target": "  "},
        {"action": "switch", "target": "Coder", "text": "Start."},
        {"action": "status", "text": "Do this."},
        {"action": "stop", "target": "another Session"},
        {"action": "stop", "dryRun": True},
        {"action": "end_call", "text": "Cancel everything."},
        '{"action":"status","action":"stop"}',
    ):
        result = await dispatch_as_executor(registry, context, invalid)
        assert result["error"]["code"] == "invalid_arguments"
    assert call.calls == [
        ("live_session", arguments) for arguments in [*valid, {"action": "ask", "text": "yes"}]
    ]


@pytest.mark.asyncio
async def test_a_session_without_a_running_call_gets_a_failure_instead_of_a_result() -> None:
    registry, hosts = _registry()
    call = FakeCall()
    hosts.bind("voice-1", call)
    hosts.unbind("voice-1", call)

    for name in ("overview", "vbot_request", "live_session"):
        result = await _run(registry, name, "voice-1", {})
        assert result["ok"] is False
        assert result["error"]["code"] == "no_live_call"
    assert call.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "ends_turn"),
    [
        ("end_call", {}, True),
        ("overview", {}, False),
        ("live_session", {"action": "end_call"}, True),
        ("live_session", {"action": "stop"}, False),
    ],
)
async def test_only_a_successful_hangup_requests_turn_completion(
    name: str, arguments: dict[str, Any], ends_turn: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, hosts = _registry()
    hosts.bind("voice-1", FakeCall())
    endings: list[str] = []
    monkeypatch.setattr(
        ToolContext, "request_turn_end", lambda context: endings.append(context.tool_call_id)
    )
    config = make_execution_config(
        agent_id="live-voice",
        session_id="voice-1",
        allowed_tools=[name],
        tool_turn_end_registrar=endings.append,
    )
    [result] = await ToolExecutor(registry).execute_many(
        [ToolCall(id="call-1", name=name, arguments=arguments)], config
    )
    assert result["ok"] is True
    assert endings == (["call-1"] if ends_turn else [])
