"""Script calls share Run authority while retaining activity outside Model Context."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

import core.tools.execute_code as execute_code
from core.chat._model_step import ModelStepBoundary
from core.chat.messages import ToolCall
from core.chat.wire_shaping import _embed_notes_into_request
from core.extensions import ExtensionRegistry
from core.runs import TOOL_CALL_RESULT_EVENT, RunCancelledError
from core.sessions import SessionAddress
from core.tools import ToolContext, ToolRegistry, tool_success
from core.tools import _programmatic_results as bridge
from core.tools._code_process import CodeExecutionResult
from core.tools.call_tool import register_call_tool
from core.tools.load_tools import register_load_tools_tool
from tests.core.chat.chat_loop_support import StubAdapter, StubAgent, StubRuntime, build_chat_loop
from tests.core.chat.tool_dispatch_test_support import ToolDispatchHarness, call
from tests.core.permissions.command_check_support import FakeAnalyzer, fake_checker

_ADDRESS = SessionAddress(None, "coder", "session-one")


def _runtime(tmp_path: Path, handler: Any) -> Any:
    tools = ToolRegistry()
    tools.register("bash", "test-sentinel", {"type": "object"}, lambda _c, _a: tool_success({}))
    tools.register("probe", "test-sentinel", {"type": "object"}, handler)
    execute_code.register_execute_code_tool(
        tools, command_checker=fake_checker(FakeAnalyzer()), credential_names=lambda: set()
    )
    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["*"]),
        tools=tools,
        adapter=StubAdapter(
            [
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "program",
                            "name": "code_mode",
                            "arguments": {"code": "print('selected')"},
                        }
                    ],
                },
                {"content": "done"},
            ]
        ),
    )
    runtime.chat_sessions.create("coder", session_id="session-one")
    return runtime


@pytest.mark.asyncio
async def test_script_dispatch_preserves_authority_payloads_and_hides_intermediates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts: list[ToolContext] = []
    acknowledgements: list[str] = []
    payload_ids: list[str] = []
    denied = False
    intermediate = "private intermediate body" * 3000

    def probe(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        contexts.append(context)
        payload_ids.append(context.attach_result_payload({"complete": [1, 2, 3]}))
        context.after_result_persisted(
            lambda: acknowledgements.append(context.tool_call_id), requires_output=True
        )
        return tool_success({"intermediate": intermediate, "arguments": arguments})

    runtime = _runtime(tmp_path, probe)
    hooks: list[str] = []
    extensions = ExtensionRegistry()
    extensions.install_handler(
        "observer", "tool_call", lambda _c, **p: hooks.append(p["tool_name"])
    )
    runtime.extensions = extensions

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        nonlocal denied
        result = await kwargs["invoke"]("probe", {"value": 7})
        assert result["data"]["intermediate"] == intermediate
        assert acknowledgements == [contexts[0].tool_call_id]
        assert await runtime.chat_sessions.tool_result_payload_async(
            _ADDRESS, payload_ids[0], owner_name="tool:probe"
        ) == {"complete": [1, 2, 3]}
        denied = True
        refused = await kwargs["invoke"]("probe", {})
        assert refused["ok"] is False
        return CodeExecutionResult("failed", 1, "selected\n", "caught error\n", 2, 1, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    loop = build_chat_loop(runtime)
    run = await loop.start_run(
        "coder",
        "go",
        session_id="session-one",
        tool_denial_resolver=lambda name: "policy changed" if denied and name == "probe" else None,
    )
    await run.wait()
    assert len(contexts) == 1
    assert contexts[0].run_id == run.id and contexts[0].programmatic
    assert hooks == ["code_mode", "probe"]
    messages = runtime.chat_sessions.get(_ADDRESS).load()
    children = [message for message in messages if message.programmatic]
    assert [message.role for message in children] == ["assistant", "tool", "assistant", "tool"]
    assert json.loads(str(children[1].content))["data"]["intermediate"] == intermediate
    assert all(message.parent_tool_call_id == "program" for message in children)
    invocations = runtime.chat_sessions.get(_ADDRESS).tool_invocations_since().invocations
    assert len(invocations) == run.tool_call_count == 3
    assert run.top_level_tool_call_count == 1
    history = runtime.chat_sessions.get(_ADDRESS).read_chat_history_snapshot(limit=1)
    assert history.runs[0]["tool_call_count"] == 1
    assert len({item.invocation_key for item in invocations}) == 3
    assert [item.result_ok for item in invocations if item.name == "probe"] == [True, False]
    # Build from reloaded canonical history, including normal Tools in the same Run.
    wire = _embed_notes_into_request(messages)
    wire_text = json.dumps(wire)
    assert "private intermediate body" not in wire_text
    assert "pcall_" not in wire_text
    assert "selected" in wire_text and '"name": "code_mode"' in wire_text
    assert all(not message.get("programmatic") for message in wire)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("restriction", "permitted"),
    [
        (None, True),
        (("code_mode", "app", "remote"), True),
        (("code_mode", "app"), False),
        (("code_mode", "remote"), False),
    ],
)
async def test_script_calls_stop_when_the_deferred_tools_source_is_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restriction: tuple[str, ...] | None,
    permitted: bool,
) -> None:
    runtime = _runtime(tmp_path, lambda _c, _a: tool_success({}))
    register_load_tools_tool(runtime.tools)
    register_call_tool(runtime.tools)

    async def discover(_context: ToolContext) -> None:
        runtime.tools.register(
            "remote",
            "test remote",
            {"type": "object"},
            lambda context, _a: tool_success({"shown": context.offers("remote")}),
            deferred=True,
            catalog_visible=False,
            activation="follows",
            activation_source="app",
        )

    runtime.tools.register(
        "app",
        "Test app.",
        {"type": "object"},
        lambda _c, _a: tool_success({}),
        catalog_refresh=discover,
    )
    runtime.tools.register(
        "background_tasks",
        "Test background work.",
        {"type": "object"},
        lambda context, _a: tool_success({"remote": context.can_call("remote")}),
    )
    results: list[dict[str, Any]] = []

    managed: list[dict[str, Any]] = []

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        results.append(await kwargs["invoke"]("load_tools", {"query": "app remote"}))
        managed.append(await kwargs["invoke"]("background_tasks", {}))
        results.append(await kwargs["invoke"]("remote", {}))
        results.append(await kwargs["invoke"]("remote", {}))
        return CodeExecutionResult("completed", 0, "", "", 3, 1, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    run = await build_chat_loop(runtime).start_run(
        "coder",
        "go",
        session_id="session-one",
        tool_restriction=restriction,
        tool_denial_resolver=lambda name: (
            "policy changed" if len(results) >= 2 and name == "app" else None
        ),
    )
    await run.wait()
    found, first, second = results
    assert found["ok"] and ("test remote" in found["data"]["content"]) == permitted
    if permitted:
        assert first == tool_success({"shown": False})
        if restriction is None:
            # Managing a call started by an action found in this same program.
            assert managed == [tool_success({"remote": True})]
        assert second["error"]["code"] == "tool_not_allowed"
    else:
        assert not first["ok"] and not second["ok"]


@pytest.mark.asyncio
async def test_script_result_over_the_wire_limit_fails_once_in_history_and_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "MAX_RESPONSE_BYTES", 512)
    received: list[dict[str, Any]] = []
    receipts: list[str] = []

    def probe(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        context.after_result_persisted(lambda: receipts.append("effect"))
        context.after_result_persisted(lambda: receipts.append("output"), requires_output=True)
        # The text fits until the wire encoder escapes the quotes.
        return tool_success({"text": '"' * 300})

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        received.append(await kwargs["invoke"]("probe", {}))
        return CodeExecutionResult("completed", 0, "caught\n", "", 1, 1, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    runtime = _runtime(tmp_path, probe)
    run = await build_chat_loop(runtime).start_run("coder", "go", session_id="session-one")
    await run.wait()
    [result] = received
    assert result["error"]["code"] == "code_result_too_large"
    assert receipts == ["effect"]
    [event] = [
        event
        for event in await runtime.timelines.events(run)
        if event.type == TOOL_CALL_RESULT_EVENT and event.payload.get("programmatic")
    ]
    assert event.payload["result"] == result
    [stored] = [
        msg
        for msg in runtime.chat_sessions.get(_ADDRESS).load()
        if msg.programmatic and msg.role == "tool"
    ]
    assert json.loads(str(stored.content)) == result


@pytest.mark.asyncio
async def test_script_repetitions_warn_the_model_without_exposing_intermediates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invocations: list[dict[str, Any]] = []

    def probe(_context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        invocations.append(arguments)
        return tool_success({"intermediate": "private intermediate body"})

    runtime = _runtime(tmp_path, probe)

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        for _ in range(9):
            result = await kwargs["invoke"]("probe", {})
            assert result["ok"]
        return CodeExecutionResult("completed", 0, "selected\n", "", 9, 0, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    await build_chat_loop(runtime).send("coder", "go", session_id="session-one")

    messages = runtime.chat_sessions.get(_ADDRESS).load()
    notes = [message for message in messages if message.role == "note"]
    assert len(invocations) == 9
    assert len(notes) == 3
    sent = "\n".join(
        str(message.get("content")) for message in runtime.adapter.requests[-1]["messages"]
    )
    assert all(str(note.content) in sent for note in notes)
    assert all('"probe"' in str(note.content) for note in notes)
    assert "private intermediate body" not in sent
    assert "pcall_" not in sent


@pytest.mark.asyncio
async def test_cancelled_program_keeps_completed_children_and_settles_unfinished_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = asyncio.Event()
    acknowledged: list[str] = []

    async def probe(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments.get("wait"):
            context.attach_result_payload({"orphan": True})
            waiting.set()
            await asyncio.Event().wait()
        context.after_result_persisted(lambda: acknowledged.append(context.tool_call_id))
        return tool_success({"saved": True})

    runtime = _runtime(tmp_path, probe)

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        await kwargs["invoke"]("probe", {})
        await kwargs["invoke"]("probe", {"wait": True})
        raise AssertionError("unreachable")

    monkeypatch.setattr(execute_code, "run_python", worker)
    run = await build_chat_loop(runtime).start_run("coder", "go", session_id="session-one")
    await waiting.wait()
    run.request_cancel(reason="user")
    with pytest.raises(RunCancelledError):
        await run.wait()
    session = runtime.chat_sessions.get(_ADDRESS)
    children = [message for message in session.load() if message.programmatic]
    assert [message.role for message in children] == ["assistant", "tool", "assistant"]
    assert acknowledged == [children[1].tool_call_id]
    invocations = [
        item for item in session.tool_invocations_since().invocations if item.name == "probe"
    ]
    assert [(item.status, item.result_ok) for item in invocations] == [
        ("completed", True),
        ("cancelled", None),
    ]
    assert session.read_chat_history_snapshot(limit=1).runs[0]["tool_call_count"] == 1
    assert "pcall_" not in json.dumps(_embed_notes_into_request(session.load()))


@pytest.mark.asyncio
async def test_programmatic_calls_keep_serial_barriers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []

    async def probe(_context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        label = arguments.get("label", "serial")
        order.append(f"{label}:start")
        if label == "first":
            started.set()
            await release.wait()
        order.append(f"{label}:end")
        return tool_success({})

    runtime = _runtime(tmp_path, probe)
    runtime.tools.register(
        "serial", "test-sentinel", {"type": "object"}, probe, parallel_safe=False
    )

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        invoke = kwargs["invoke"]
        results = await asyncio.gather(
            invoke("probe", {"label": "first"}),
            invoke("serial", {}),
            invoke("probe", {"label": "last"}),
        )
        assert all(result["ok"] for result in results)
        return CodeExecutionResult("completed", 0, "selected\n", "", 3, 0, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    run = await build_chat_loop(runtime).start_run("coder", "go", session_id="session-one")
    await started.wait()
    assert order == ["first:start"]
    release.set()
    await run.wait()
    assert order == [
        "first:start",
        "first:end",
        "serial:start",
        "serial:end",
        "last:start",
        "last:end",
    ]


@pytest.mark.asyncio
async def test_parallel_script_calls_apply_each_durable_history_delta_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts: list[Any] = []
    tool_context = ModelStepBoundary.tool_context

    def capture_context(self: Any, context: Any, *args: Any, **kwargs: Any) -> Any:
        contexts.append(context)
        return tool_context(self, context, *args, **kwargs)

    async def worker(_code: str, **kwargs: Any) -> CodeExecutionResult:
        results = await asyncio.gather(*(kwargs["invoke"]("probe", {}) for _ in range(12)))
        assert all(result["ok"] for result in results)
        return CodeExecutionResult("completed", 0, "selected\n", "", 12, 0, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    monkeypatch.setattr(ModelStepBoundary, "tool_context", capture_context)
    runtime = _runtime(tmp_path, lambda _c, _a: tool_success({"value": 1}))
    run = await build_chat_loop(runtime).start_run("coder", "go", session_id="session-one")
    await run.wait()
    snapshot = contexts[0].session_snapshot
    assert len(snapshot.active_lineage) == len({message.id for message in snapshot.active_lineage})
    assert sum(message.programmatic for message in snapshot.active_lineage) == 24
    reloaded = runtime.chat_sessions.get(_ADDRESS).load_active()
    snapshot_ids = [message.id for message in snapshot.active_lineage]
    assert [message.id for message in reloaded if message.role != "run_summary"] == snapshot_ids


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_programmatic_removed_name_never_remaps_to_another_operation(tmp_path: Path) -> None:
    tools = ToolRegistry()

    async def program(context: ToolContext, _arguments: Any) -> Any:
        return await context.call_tool("remote_write_a", {})

    def other(_context: ToolContext, _arguments: Any) -> Any:
        pytest.fail("removed name was remapped to another operation")

    tools.register("program", "test-sentinel", {"type": "object"}, program)
    tools.register("remote_write_b", "test-sentinel", {"type": "object"}, other)
    harness = ToolDispatchHarness(tmp_path, tools)
    result = await harness.dispatch(
        [call("program")],
        base_allowed_tools=["program", "remote_write_b"],
        removed_tool_names=frozenset({"remote_write_a"}),
    )
    assert result.results[0]["error"]["code"] == "tool_removed"
    children = [message for message in harness.session.load() if message.programmatic]
    assert children[-1].name == "remote_write_a"


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize(
    ("positional", "named", "expected"),
    [
        (["a.txt"], {}, {"path": "a.txt"}),
        (["a.txt", 5], {"offset": 5.0}, {"path": "a.txt", "offset": 5}),
        (
            ["a.txt", {"values": [1]}],
            {"offset": {"values": [1.0]}},
            {"path": "a.txt", "offset": {"values": [1]}},
        ),
        (["a.txt", {"values": [1]}], {"offset": {"values": [True]}}, None),
        (["a.txt", 5], {"offset": 6}, None),
        (["a.txt", 1], {"offset": True}, None),
        (["a.txt", 5, 9], {}, None),
    ],
)
async def test_programmatic_positional_values_fill_parameters_in_schema_order(
    tmp_path: Path, positional: list[Any], named: dict[str, Any], expected: dict[str, Any] | None
) -> None:
    tools = ToolRegistry()
    received: list[Any] = []

    async def program(context: ToolContext, _arguments: Any) -> Any:
        return await context.call_tool("probe", named, positional)

    def probe(_context: ToolContext, arguments: Any) -> Any:
        received.append(arguments)
        return tool_success({})

    tools.register("program", "test-sentinel", {"type": "object"}, program)
    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "offset": {}},
        "additionalProperties": False,
    }
    tools.register("probe", "test-sentinel", schema, probe)
    harness = ToolDispatchHarness(tmp_path, tools)
    result = await harness.dispatch([call("program")], base_allowed_tools=["program", "probe"])
    if expected is None:
        # Conflicting or surplus values are refused before the Tool runs.
        assert result.results[0]["error"]["code"] == "invalid_arguments"
        assert received == []
    else:
        assert result.results[0]["ok"] is True
        assert received == [expected]


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize("cancelled", [False, True])
async def test_proxied_call_waits_for_the_proxied_command_before_it(
    tmp_path: Path, cancelled: bool
) -> None:
    tools = ToolRegistry()
    register_call_tool(tools)
    waiting, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def bash(_context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        await release.wait()
        finished.set()
        return tool_success({})

    async def follower(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        earlier = context.unfinished_earlier_calls("bash")
        assert earlier is not None
        assert context.unfinished_earlier_calls("follower") is None
        waiting.set()
        await earlier()
        return tool_success({"after_command": finished.is_set()})

    for name, handler in (("bash", bash), ("follower", follower)):
        tools.register(name, "test-sentinel", {"type": "object"}, handler)
    harness = ToolDispatchHarness(tmp_path, tools)
    dispatch = asyncio.create_task(
        harness.dispatch(
            [ToolCall(target, "call_tool", {"name": target}) for target in ("bash", "follower")]
        )
    )
    async with asyncio.timeout(10):
        await waiting.wait()
        if cancelled:
            assert harness.run.cancel_tool_call("follower")
            while all(event.type != TOOL_CALL_RESULT_EVENT for event in harness.run.events):
                await asyncio.sleep(0)
            assert not finished.is_set()
        release.set()
        dispatched = await dispatch

    command, following = dispatched.results
    assert command["ok"]
    if cancelled:
        assert following["error"]["code"] == "cancelled_by_user"
    else:
        assert following == tool_success({"after_command": True})
