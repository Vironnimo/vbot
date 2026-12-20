"""The fixed proxy preserves the target Tool's dispatch and Run contracts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import pytest

import core.tools.call_tool as proxy_tool
import core.tools.execute_code as execute_code
from core.chat._message_history import compaction_projection_without_active_skills
from core.chat._step_outcomes import _RepeatedToolCalls
from core.chat.messages import ToolCall
from core.chat.wire_shaping import _embed_notes_into_request
from core.sessions import ChatSessionManager
from core.tools import ToolContext, ToolRegistry, tool_failure, tool_success
from core.tools._code_process import CodeExecutionResult
from core.tools.call_tool import register_call_tool
from core.tools.load_tools import register_load_tools_tool
from resources.extensions.mcp.content import RESULT_VIEW_CHARACTERS, ContentStore
from tests.core.chat.chat_loop_support import StubAdapter, StubAgent, StubRuntime, build_chat_loop
from tests.core.chat.tool_dispatch_test_support import ToolDispatchHarness, call
from tests.core.permissions.command_check_support import FakeAnalyzer, fake_checker

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("current_format_data_directory")]


def _proxy(name: str, arguments: dict[str, Any], call_id: str = "proxy") -> ToolCall:
    return ToolCall(id=call_id, name="call_tool", arguments={"name": name, "arguments": arguments})


@pytest.mark.parametrize(
    ("arguments", "received"),
    [
        ({"name": "target"}, {}),
        ({"name": "target", "arguments": None}, {}),
        ({"name": "target", "arguments": ""}, {}),
        ({"name": "target", "value": 7}, {"value": 7}),
        ({"name": "target", "arguments": {}, "value": 7}, {"value": 7}),
        ({"name": "target", "arguments": {"other": 1}, "value": 7}, {"other": 1, "value": 7}),
        (
            {"name": "target", "content": "", "items": [], "config": {}, "option": None},
            {"content": "", "items": [], "config": {}, "option": None},
        ),
        ({"name": "target", "request": {"name": "nested"}}, {"request": {"name": "nested"}}),
        ({"request": {"tool": "target", "content": ""}}, {"content": ""}),
        ({"request": {"tool": "target"}, "content": ""}, {"content": ""}),
        ({"name": "target", "arguments": {"value": 7}, "value": 7}, {"value": 7}),
        ({"tool": "target", "input": '{"value": 7}'}, {"value": 7}),
    ],
    ids=[
        "omitted",
        "null",
        "empty",
        "flat",
        "flat-empty",
        "flat-beside",
        "empty-payload",
        "request-payload",
        "request-wrapper",
        "wrapped-target",
        "same-value",
        "dialect",
    ],
)
async def test_proxy_repairs_how_a_call_carries_its_target_arguments(
    tmp_path: Path, arguments: dict[str, Any], received: dict[str, Any]
) -> None:
    seen: list[dict[str, Any]] = []
    tools = ToolRegistry()
    register_call_tool(tools)

    def target(_context: ToolContext, target_arguments: dict[str, Any]) -> dict[str, Any]:
        seen.append(target_arguments)
        return tool_success({})

    tools.register("target", "test sentinel", {"type": "object"}, target, open_input_schema=True)
    result = await ToolDispatchHarness(tmp_path, tools).dispatch(
        [ToolCall(id="proxy", name="call_tool", arguments=arguments)],
        base_allowed_tools=["call_tool", "target"],
    )
    assert result.results == [tool_success({})]
    assert seen == [received]


@pytest.mark.parametrize(("nested", "flat"), [(1, 2), (False, 0)])
async def test_proxy_refuses_conflicting_target_parameters(
    tmp_path: Path, nested: object, flat: object
) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    ran: list[str] = []

    def target(_context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append("target")
        return tool_success({})

    tools.register("target", "test sentinel", {"type": "object"}, target, open_input_schema=True)
    result = await ToolDispatchHarness(tmp_path, tools).dispatch(
        [
            ToolCall(
                id="proxy",
                name="call_tool",
                arguments={"name": "target", "arguments": {"value": nested}, "value": flat},
            )
        ],
        base_allowed_tools=["call_tool", "target"],
    )
    assert result.results[0]["error"]["code"] == "invalid_arguments"
    assert not ran


@pytest.mark.parametrize(
    ("target", "overlap"),
    [("safe", 3), ("serial", 1), ("unknown", 1)],
)
async def test_proxy_calls_keep_the_scheduling_of_their_target(
    tmp_path: Path, target: str, overlap: int
) -> None:
    active = 0
    peak = 0
    tools = ToolRegistry()
    register_call_tool(tools)

    async def run(_context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return tool_success({})

    tools.register("safe", "test sentinel", {"type": "object"}, run, parallel_safe=True)
    tools.register("serial", "test sentinel", {"type": "object"}, run, parallel_safe=False)
    calls = [
        _proxy("safe" if index == 2 and target == "unknown" else target, {}, f"call-{index}")
        for index in range(3)
    ]
    await ToolDispatchHarness(tmp_path, tools).dispatch(
        calls, base_allowed_tools=["call_tool", "safe", "serial"]
    )
    assert peak == overlap


async def test_following_calls_wait_for_direct_and_proxied_file_changes(tmp_path: Path) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    changes = {"write", "edit", "apply_patch"}
    changing = asyncio.Barrier(3)
    # An earlier independent call can stay active until both following calls start.
    overlapping = asyncio.Barrier(3)
    finished: set[str] = set()
    observed: dict[str, set[str]] = {}

    async def run(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        name = context.tool_name
        if name in changes:
            await changing.wait()
            finished.add(name)
            if name == "edit":
                return tool_failure("invalid_arguments", "Test edit failed.")
        else:
            if name != "lookup":
                observed[name] = finished.copy()
            await overlapping.wait()
        return tool_success({})

    names = [*changes, "lookup", "bash", "read"]
    for name in names:
        tools.register(name, "test sentinel", {"type": "object"}, run, open_input_schema=True)
    calls = [
        call("lookup"),
        call("write", path="a.txt"),
        _proxy("edit", {"path": "b.txt"}),
        call("apply_patch", path="c.txt"),
        call("bash"),
        call("read"),
    ]
    async with asyncio.timeout(2):
        result = await ToolDispatchHarness(tmp_path, tools).dispatch(
            calls, base_allowed_tools=["call_tool", *names]
        )
    assert observed == {"bash": changes, "read": changes}
    assert [item["ok"] for item in result.results] == [True, True, False, True, True, True]


@pytest.mark.parametrize(
    ("gate", "restriction"),
    [
        ("allowed", ("connection", "remote")),
        ("withheld", None),
        ("revoked", None),
        ("source only", ("connection",)),
        ("target only", ("remote",)),
    ],
)
async def test_deferred_call_needs_both_the_connection_and_its_own_permission(
    tmp_path: Path, gate: str, restriction: tuple[str, ...] | None
) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    seen: list[str] = []

    def target(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        seen.append(context.tool_name)
        return tool_success({})

    tools.register("connection", "test connection", {"type": "object"}, target)
    tools.register(
        "remote",
        "test remote",
        {"type": "object"},
        target,
        deferred=True,
        catalog_visible=False,
        activation="follows",
        activation_source="connection",
    )
    harness = ToolDispatchHarness(
        tmp_path, tools, allowed_tools=[] if gate == "revoked" else ["connection"]
    )
    result = await harness.dispatch(
        [_proxy("remote", {})],
        base_allowed_tools=["call_tool"] if gate == "withheld" else ["call_tool", "connection"],
        tool_restriction=restriction,
    )
    if gate == "allowed":
        assert seen == ["remote"] and result.results == [tool_success({})]
    else:
        assert not seen
        assert result.results[0]["error"]["code"] == "tool_not_allowed"


@pytest.mark.parametrize(
    "denial", [None, "transport", "restriction", "live", "removed", "arguments"]
)
async def test_proxy_preserves_target_validation_authority_and_result(
    tmp_path: Path, denial: str | None
) -> None:
    seen: list[dict[str, Any]] = []
    tools = ToolRegistry()
    register_call_tool(tools)

    def target(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        seen.append(arguments)
        assert context.parent_tool_name == "call_tool"
        assert not context.programmatic
        return tool_success({"value": arguments["value"]})

    tools.register(
        "target",
        "test sentinel",
        {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]},
        target,
        open_input_schema=True,
    )
    harness = ToolDispatchHarness(tmp_path, tools)
    result = await harness.dispatch(
        [_proxy("target", {} if denial == "arguments" else {"value": 7})],
        base_allowed_tools=["call_tool", "target"],
        tool_restriction=[] if denial == "restriction" else None,
        tool_denial_resolver={
            # A Run's denial lists what it allows; the proxy is never among the names.
            "transport": lambda name: None if name == "target" else "test refusal",
            "live": lambda name: "test refusal" if name == "target" else None,
        }.get(str(denial)),
        removed_tool_names=frozenset({"target"}) if denial == "removed" else frozenset(),
    )
    [envelope] = result.results
    if denial in (None, "transport"):
        assert envelope == tool_success({"value": 7})
        assert seen == [{"value": 7}]
    else:
        assert not seen and not envelope["ok"]
        assert (
            envelope["error"]["code"]
            == {
                "restriction": "tool_not_allowed",
                "live": "tool_not_allowed",
                "removed": "tool_removed",
                "arguments": "invalid_arguments",
            }[denial]
        )


async def test_proxy_forwards_request_media_and_counts_the_target_for_repetition(
    tmp_path: Path,
) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    tracker = _RepeatedToolCalls()
    observed: list[str] = []
    notes: list[str] = []

    def observe(name: str, arguments: dict[str, Any]) -> str | None:
        observed.append(name)
        note = tracker.observe(name, arguments)
        if note:
            notes.append(note)
        return note

    def target(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        context.result_media.append({"media_type": "image/png", "data": "test-owned-data"})
        return tool_success({"value": 7})

    tools.register("target", "test sentinel", {"type": "object"}, target)
    harness = ToolDispatchHarness(tmp_path, tools)
    result = await harness.dispatch(
        [_proxy("target", {}, str(index)) for index in range(3)],
        base_allowed_tools=["call_tool", "target"],
        tool_repetition_observer=observe,
    )
    assert len(result.media_outputs) == 3
    assert {media["tool_call_id"] for media in result.media_outputs} == {"0", "1", "2"}
    assert result.media_outputs[0]["data"] == "test-owned-data"
    assert observed == ["target"] * 3
    assert len(notes) == 1


async def test_proxy_can_execute_python_and_python_still_cannot_recurse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    tools.register("bash", "test sentinel", {"type": "object"}, lambda _c, _a: tool_success({}))
    execute_code.register_execute_code_tool(
        tools, command_checker=fake_checker(FakeAnalyzer()), credential_names=lambda: set()
    )

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        result = await kwargs["invoke"]("code_mode", {"code": "print('recursive')"})
        assert result["error"]["code"] == "code_recursion"
        return CodeExecutionResult("completed", 0, "selected\n", "", 1, 1, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    harness = ToolDispatchHarness(tmp_path, tools)
    result = await harness.dispatch(
        [_proxy("code_mode", {"code": "test-owned program"})],
        base_allowed_tools=["call_tool", "code_mode"],
    )
    assert result.results[0]["data"]["status"] == "completed"
    assert result.results[0]["data"]["output"] == "selected\n"


async def test_proxy_refuses_recursion_before_the_target_runs(tmp_path: Path) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    result = await ToolDispatchHarness(tmp_path, tools).dispatch(
        [_proxy("call_tool", {"name": "call_tool", "arguments": {}})],
        base_allowed_tools=["call_tool"],
    )
    assert result.results[0]["error"]["code"] == "proxy_recursion"


async def test_proxy_preserves_mcp_pagination_instead_of_python_raw_results(tmp_path: Path) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    content = "test-owned-content " * RESULT_VIEW_CHARACTERS

    async def target(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        view, artifacts = await ContentStore(cast(Any, None)).present(
            {"content": [{"type": "text", "text": content}]}, context, "example"
        )
        return tool_success(view, artifacts=artifacts)

    tools.register("mcp_example", "test sentinel", {"type": "object"}, target, extension="mcp")
    harness = ToolDispatchHarness(tmp_path, tools)
    result = await harness.dispatch(
        [_proxy("mcp_example", {})], base_allowed_tools=["call_tool", "mcp_example"]
    )
    data = result.results[0]["data"]
    assert data["result_id"] and len(json.dumps(data)) < RESULT_VIEW_CHARACTERS
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        document = await manager.tool_result_payload_async(
            harness.session.address, data["result_id"], owner_name="mcp"
        )
    finally:
        manager.close()
    assert document is not None
    assert document["payload"]["content"][0]["text"] == content


async def test_proxy_skill_body_uses_the_expiring_context_note_once(tmp_path: Path) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    body = "test-owned Skill instructions"

    def skill(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        context.activate_skill("example", body, None)
        return tool_success({"status": "loaded", "name": "example", "content": body})

    tools.register("skill", "test sentinel", {"type": "object"}, skill)
    harness = ToolDispatchHarness(tmp_path, tools)
    result = await harness.dispatch(
        [_proxy("skill", {})], base_allowed_tools=["call_tool", "skill"]
    )
    messages = [*harness.session.load(), *result.messages]
    assert body not in json.dumps(result.results)
    assert str(_embed_notes_into_request(messages)).count(body) == 1
    compacted = compaction_projection_without_active_skills(messages)
    assert body not in str(_embed_notes_into_request(compacted))


@pytest.mark.parametrize(
    "late_registration", [False, True, None], ids=["running", "registering", "before-child"]
)
async def test_stopping_the_proxy_cancels_its_target_without_cancelling_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_registration: bool | None
) -> None:
    tools = ToolRegistry()
    original = proxy_tool._call_tool

    async def stop_before_child(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        active = runtime.chat_run_manager.active_run(
            agent_id="coder", session_id="session-one", project_id=None
        )
        assert active is not None and active.cancel_tool_call(context.tool_call_id)
        return await original(context, arguments)

    if late_registration is None:
        monkeypatch.setattr(proxy_tool, "_call_tool", stop_before_child)
    register_call_tool(tools)
    register_load_tools_tool(tools)
    entered, register, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def target(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        if not late_registration:
            context.on_cancel(stopped.set)
        entered.set()
        if late_registration:
            await register.wait()
            context.on_cancel(stopped.set)
        await stopped.wait()
        return tool_failure("cancelled_by_user", "test-owned cancellation")

    tools.register("target", "test sentinel", {"type": "object"}, target)
    runtime = StubRuntime(
        data_dir=tmp_path,
        tools=tools,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["target"]),
        adapter=StubAdapter(
            [
                {
                    "tool_calls": [
                        {
                            "id": "proxy",
                            "name": "call_tool",
                            "arguments": {"name": "target", "arguments": {}},
                        }
                    ]
                },
                {"content": "Finished"},
            ],
        ),
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    run = await build_chat_loop(runtime).start_run("coder", "go", session_id="session-one")
    if late_registration is None:
        await run.wait()
        assert run.tool_call_count == run.top_level_tool_call_count == 1
        assert not entered.is_set() and not run.cancel_requested
        return
    await entered.wait()
    assert run.tool_call_count == 2 and run.top_level_tool_call_count == 1
    assert run.cancel_tool_call("proxy")
    register.set()
    await run.wait()
    assert session.read_chat_history_snapshot(limit=1).runs[0]["tool_call_count"] == 1
    assert stopped.is_set() and not run.cancel_requested


async def test_stopping_proxied_python_keeps_the_conversation_run_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    register_load_tools_tool(tools)
    tools.register("bash", "test sentinel", {"type": "object"}, lambda _c, _a: tool_success({}))
    execute_code.register_execute_code_tool(
        tools, command_checker=fake_checker(FakeAnalyzer()), credential_names=lambda: set()
    )
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        entered.set()
        try:
            await kwargs["stop"].wait()
            return CodeExecutionResult("stopped", None, "", "", 0, 0, [])
        finally:
            stopped.set()

    monkeypatch.setattr(execute_code, "run_python", worker)
    runtime = StubRuntime(
        data_dir=tmp_path,
        tools=tools,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["code_mode"]),
        adapter=StubAdapter(
            [
                {
                    "tool_calls": [
                        {
                            "id": "proxy",
                            "name": "call_tool",
                            "arguments": {
                                "name": "code_mode",
                                "arguments": {"code": "test-owned program"},
                            },
                        }
                    ]
                },
                {"content": "Finished"},
            ],
        ),
    )
    runtime.chat_sessions.create("coder", session_id="session-one")
    run = await build_chat_loop(runtime).start_run("coder", "go", session_id="session-one")
    await entered.wait()
    assert run.cancel_tool_call("proxy")
    await run.wait()
    assert stopped.is_set() and not run.cancel_requested
