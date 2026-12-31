"""Tool Calls start while the Model still streams, and a later stream break keeps them."""

from __future__ import annotations

import asyncio
import gc
import json
import weakref
from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, override

import pytest

from core.chat._step_outcomes import TOOL_CALLS_STREAM_RECOVERY_NOTE
from core.providers.errors import NetworkError
from core.runs import (
    TOOL_CALL_DELTA_EVENT,
    TOOL_CALL_RESULT_EVENT,
    TOOL_CALL_STARTED_EVENT,
    RunCancelledError,
)
from core.tools import ToolContext, ToolDisplay, ToolRegistry, tool_success
from tests.core.chat.chat_loop_streaming_test_support import SESSION_ID, answer
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubRuntime,
    build_chat_loop,
    history,
    last_run,
    session_address,
)
from tests.core.chat.usage_recorder_support import RecordingUsageRecorder

JsonObject = dict[str, Any]
Script = Callable[[], AsyncIterator[JsonObject]]


class _ScriptedStreamAdapter(StubAdapter):
    """Streams one scripted async generator per request."""

    def __init__(self, *scripts: Script) -> None:
        super().__init__([], stream_responses=[])
        self._scripts = list(scripts)

    @override
    async def stream(
        self, messages: list[JsonObject], *, model_id: str, **kwargs: Any
    ) -> AsyncIterator[JsonObject]:
        self.stream_requests.append({"messages": deepcopy(messages), "model_id": model_id})
        async for delta in self._scripts.pop(0)():
            yield delta


def _call(call_id: str, city: str) -> JsonObject:
    return {
        "type": "tool_call_delta",
        "id": call_id,
        "name_delta": "get_weather",
        "arguments_delta": f'{{"city":"{city}"}}',
    }


def _runtime(
    tmp_path: Path, adapter: StubAdapter, started: list[str], display: ToolDisplay | None = None
) -> Any:
    tools = ToolRegistry()

    def get_weather(context: ToolContext, arguments: JsonObject) -> JsonObject:
        started.append(context.tool_call_id)
        return tool_success({"city": arguments["city"]})

    tools.register("get_weather", "Get weather.", {"type": "object"}, get_weather, display=display)
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["get_weather"])
    return StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_completed_tool_call_runs_while_the_model_still_streams(tmp_path: Path) -> None:
    started: list[str] = []

    async def tool_turn() -> AsyncIterator[JsonObject]:
        # Half a character, written as a JSON escape: no UTF-8 text can hold it.
        yield _call("call_berlin", "Berl\\ud83din")
        yield _call("call_paris", "Paris")
        # The stream moved past the first call: it runs before the turn ends.
        await _until(lambda: started == ["call_berlin"])
        session = runtime.chat_sessions.get(session_address("coder", SESSION_ID))
        [invocation] = session.tool_invocations_since().invocations
        # Dispatch is durable even before its Assistant turn or Result commits.
        assert invocation.name == "get_weather"
        assert (invocation.status, invocation.result_ok) == ("running", None)
        assert not any(message.role == "tool" for message in history(runtime))
        yield {"type": "finish", "reason": "tool_calls"}

    async def final_turn() -> AsyncIterator[JsonObject]:
        for delta in answer("Sunny in both"):
            yield delta

    adapter = _ScriptedStreamAdapter(tool_turn, final_turn)
    runtime = _runtime(tmp_path, adapter, started)

    assistant = await build_chat_loop(runtime).send("coder", "Weather?", session_id=SESSION_ID)

    assert assistant.content == "Sunny in both"
    assert started == ["call_berlin", "call_paris"]
    tool_turn_message = history(runtime)[1]
    assert [call.id for call in tool_turn_message.tool_calls or []] == [
        "call_berlin",
        "call_paris",
    ]
    events = await runtime.timelines.events(last_run(runtime))
    started_events = [event for event in events if event.type == TOOL_CALL_STARTED_EVENT]
    # Started calls name the Assistant turn they belong to.
    assert {event.payload["assistant_message_id"] for event in started_events} == {
        tool_turn_message.id
    }
    # The early call ran with exactly the arguments its turn persisted.
    berlin = {"city": "Berl\ufffdin"}
    assert started_events[0].payload["tool_call"]["arguments"] == berlin
    assert (tool_turn_message.tool_calls or [])[0].arguments == berlin
    invocations = (
        runtime.chat_sessions.get(session_address("coder", SESSION_ID))
        .tool_invocations_since()
        .invocations
    )
    assert len(invocations) == last_run(runtime).tool_call_count == 2
    assert all(item.status == "completed" and item.result_ok is True for item in invocations)


@pytest.mark.asyncio
async def test_a_call_the_model_still_writes_shows_its_tool_display(tmp_path: Path) -> None:
    started: list[str] = []

    def previews() -> list[JsonObject]:
        [run] = runtime.chat_runs.active_runs()
        return [
            event.payload["display"]
            for event in run.events
            if event.type == TOOL_CALL_DELTA_EVENT and "display" in event.payload
        ]

    async def tool_turn() -> AsyncIterator[JsonObject]:
        yield {
            "type": "tool_call_delta",
            "id": "call_paris",
            "name_delta": "get_weather",
            "arguments_delta": '{"city":"Paris"',
        }
        # A completed field shows as the Tool displays it before the call runs.
        await _until(lambda: bool(previews()))
        assert started == []
        yield {"type": "tool_call_delta", "id": "call_paris", "arguments_delta": "}"}
        yield {"type": "finish", "reason": "tool_calls"}

    async def final_turn() -> AsyncIterator[JsonObject]:
        for delta in answer("Sunny"):
            yield delta

    adapter = _ScriptedStreamAdapter(tool_turn, final_turn)
    runtime = _runtime(tmp_path, adapter, started, ToolDisplay(summary_fields=("city",)))

    await build_chat_loop(runtime).send("coder", "Weather?", session_id=SESSION_ID)

    events = await runtime.timelines.events(last_run(runtime))
    shown = [
        (event.type, event.payload.get("display", {}).get("summary"))
        for event in events
        if event.type == TOOL_CALL_STARTED_EVENT
        or (event.type == TOOL_CALL_DELTA_EVENT and "display" in event.payload)
    ]
    assert shown == [(TOOL_CALL_DELTA_EVENT, "Paris"), (TOOL_CALL_STARTED_EVENT, "Paris")]
    first_fragment = next(event for event in events if event.type == TOOL_CALL_DELTA_EVENT)
    timing = next(item.timing for item in history(runtime) if item.role == "tool")
    assert timing is not None
    assert datetime.fromisoformat(timing["preview_started_at"]) == datetime.fromisoformat(
        first_fragment.timestamp
    )
    assert timing["preview_started_at"] <= timing["started_at"]


@pytest.mark.asyncio
async def test_a_stream_break_after_a_started_tool_call_keeps_it_and_continues(
    tmp_path: Path,
) -> None:
    started: list[str] = []

    async def broken_turn() -> AsyncIterator[JsonObject]:
        yield {"type": "content_delta", "text": "Checking."}
        yield _call("call_berlin", "Berlin")
        yield {"type": "tool_call_delta", "id": "call_paris", "name_delta": "get_weather"}
        await _until(lambda: started == ["call_berlin"])
        raise NetworkError("connection reset")

    async def continued_turn() -> AsyncIterator[JsonObject]:
        for delta in answer("Berlin is sunny"):
            yield delta

    adapter = _ScriptedStreamAdapter(broken_turn, continued_turn)
    runtime = _runtime(tmp_path, adapter, started)

    assistant = await build_chat_loop(runtime).send("coder", "Weather?", session_id=SESSION_ID)

    # The started call ran once and was not replayed; the unfinished one never ran.
    assert started == ["call_berlin"]
    assert assistant.content == "Berlin is sunny"
    user, tool_turn, tool_result, note, final = history(runtime)[:5]
    assert (tool_turn.content, tool_turn.interrupted) == ("Checking.", False)
    assert [call.id for call in tool_turn.tool_calls or []] == ["call_berlin"]
    assert tool_result.tool_call_id == "call_berlin"
    assert note.content == TOOL_CALLS_STREAM_RECOVERY_NOTE
    assert final is assistant or final.id == assistant.id
    # The continuation request carries the started call and its result.
    continuation = adapter.stream_requests[1]["messages"]
    assert any(
        message.get("role") == "tool" and message.get("tool_call_id") == "call_berlin"
        for message in continuation
    )


@pytest.mark.asyncio
async def test_a_cancel_during_the_stream_keeps_the_results_of_finished_tool_calls(
    tmp_path: Path,
) -> None:
    started: list[str] = []

    async def tool_turn() -> AsyncIterator[JsonObject]:
        yield _call("call_berlin", "Berlin")
        yield {"type": "content_delta", "text": "Checking."}
        # The Model is still writing when the user cancels.
        await asyncio.Event().wait()
        yield {"type": "finish", "reason": "tool_calls"}

    runtime = _runtime(tmp_path, _ScriptedStreamAdapter(tool_turn), started)
    runtime.chat_sessions.create("coder", session_id=SESSION_ID)
    run = await build_chat_loop(runtime).start_run("coder", "Weather?", session_id=SESSION_ID)
    await _until(lambda: any(event.type == TOOL_CALL_RESULT_EVENT for event in run.events))

    run.request_cancel(reason="user")
    with pytest.raises(RunCancelledError):
        await run.wait()

    persisted = history(runtime)
    tool_turn_message = next(message for message in persisted if message.tool_calls)
    assert [call.id for call in tool_turn_message.tool_calls or []] == ["call_berlin"]
    results = [message for message in persisted if message.role == "tool"]
    assert [message.tool_call_id for message in results] == ["call_berlin"]
    assert json.loads(str(results[0].content)) == tool_success({"city": "Berlin"})


@pytest.mark.asyncio
async def test_a_cancel_while_the_finished_stream_records_usage_keeps_started_calls(
    tmp_path: Path,
) -> None:
    started: list[str] = []
    recording = asyncio.Event()
    release = asyncio.Event()

    class WaitingUsageRecorder(RecordingUsageRecorder):
        @override
        async def finish(
            self,
            call_id: Any,
            usage: Any = None,
            *,
            status: str = "completed",
            failure: Any = None,
            input_estimate: tuple[str, int] | None = None,
            cache_probe: Any = None,
        ) -> Any:
            recording.set()
            await release.wait()
            return await super().finish(
                call_id,
                usage,
                status=status,
                failure=failure,
                input_estimate=input_estimate,
                cache_probe=cache_probe,
            )

    async def tool_turn() -> AsyncIterator[JsonObject]:
        yield _call("call_berlin", "Berlin")
        yield {"type": "content_delta", "text": "Checking."}
        await _until(lambda: started == ["call_berlin"])
        yield {"type": "finish", "reason": "tool_calls"}

    runtime = _runtime(tmp_path, _ScriptedStreamAdapter(tool_turn), started)
    runtime.usage_recorder = WaitingUsageRecorder()
    runtime.chat_sessions.create("coder", session_id=SESSION_ID)
    run = await build_chat_loop(runtime).start_run("coder", "Weather?", session_id=SESSION_ID)
    await asyncio.wait_for(recording.wait(), timeout=2)

    run.request_cancel(reason="user")
    release.set()
    with pytest.raises(RunCancelledError):
        await run.wait()

    persisted = history(runtime)
    tool_turn_message = next(message for message in persisted if message.tool_calls)
    assert [call.id for call in tool_turn_message.tool_calls or []] == ["call_berlin"]
    results = [message for message in persisted if message.role == "tool"]
    assert [message.tool_call_id for message in results] == ["call_berlin"]


@pytest.mark.asyncio
async def test_an_unexpected_failure_after_a_started_tool_call_keeps_it(tmp_path: Path) -> None:
    started: list[str] = []

    async def failing_turn() -> AsyncIterator[JsonObject]:
        yield _call("call_berlin", "Berlin")
        yield {"type": "content_delta", "text": "Checking."}
        await _until(lambda: started == ["call_berlin"])
        raise RuntimeError("malformed delta")

    runtime = _runtime(tmp_path, _ScriptedStreamAdapter(failing_turn), started)

    with pytest.raises(RuntimeError):
        await build_chat_loop(runtime).send("coder", "Weather?", session_id=SESSION_ID)

    # The call ran once and its turn and Result are durable, then the Run failed.
    assert started == ["call_berlin"]
    persisted = history(runtime)
    tool_turn_message = next(message for message in persisted if message.tool_calls)
    assert [call.id for call in tool_turn_message.tool_calls or []] == ["call_berlin"]
    results = [message for message in persisted if message.role == "tool"]
    assert json.loads(str(results[0].content)) == tool_success({"city": "Berlin"})


@pytest.mark.asyncio
async def test_a_started_tool_call_writes_to_its_session_while_its_turn_is_persisted(
    tmp_path: Path,
) -> None:
    started: list[str] = []
    address = session_address("coder", SESSION_ID)
    tasks: list[weakref.ReferenceType[asyncio.Task[Any]]] = []
    calls: list[weakref.ReferenceType[ToolContext]] = []

    def track_call(context: ToolContext) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.append(weakref.ref(task))
        calls.append(weakref.ref(context))

    async def child(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        track_call(context)
        return tool_success({})

    async def write_note(context: ToolContext, arguments: JsonObject) -> JsonObject:
        track_call(context)
        # Wait until Chat holds the Session lock to persist this turn and waits
        # for this call, then write under the same lock (as channel_send does).
        await _until(lambda: any(message.tool_calls for message in history(runtime)))
        async with runtime.chat_sessions.write_lock(address):
            started.append(context.tool_call_id)
        return await context.call_tool("child", {})

    tools = ToolRegistry()
    tools.register("write_note", "Write a note.", {"type": "object"}, write_note)
    tools.register("child", "Child.", {"type": "object"}, child)

    async def tool_turn() -> AsyncIterator[JsonObject]:
        yield {"type": "tool_call_delta", "id": "call_note", "name_delta": "write_note"}
        yield {"type": "tool_call_delta", "id": "call_note", "arguments_delta": "{}"}
        yield {"type": "content_delta", "text": "Noted."}
        yield {"type": "finish", "reason": "tool_calls"}

    async def final_turn() -> AsyncIterator[JsonObject]:
        # Neither the outer batch nor the child scheduler retains tasks or
        # execution contexts while the Model works on the next step.
        parent_task, child_task = tasks
        assert parent_task() is None and child_task() is None
        assert all(call() is None for call in calls)
        for delta in answer("Done"):
            yield delta

    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["write_note", "child"])
    adapter = _ScriptedStreamAdapter(tool_turn, final_turn)
    runtime = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)

    enabled = gc.isenabled()
    gc.disable()
    try:
        async with asyncio.timeout(5):
            assistant = await build_chat_loop(runtime).send(
                "coder", "Note it", session_id=SESSION_ID
            )
    finally:
        if enabled:
            gc.enable()

    assert assistant.content == "Done"
    assert started == ["call_note"]
