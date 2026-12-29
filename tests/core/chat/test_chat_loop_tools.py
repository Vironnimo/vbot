"""The chat loop Tool cycle: dispatch, persistence, continuation and cancellation."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast, override

import pytest

from core.attachments import AttachmentStore
from core.chat import ChatMessage, ReplySurface
from core.chat.block_resolver import ContentBlockResolver
from core.extensions import ExtensionRegistry
from core.runs import (
    MODEL_STEP_USAGE_EVENT,
    TOOL_CALL_RESULT_EVENT,
    RunCancelledError,
    RunKind,
    RunStatus,
)
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import ChatSession, SessionAddress
from core.tools import (
    ToolContext,
    ToolDisplay,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.tools.update_plan import SessionPlans, register_update_plan_tool
from tests.core.chat.chat_loop_support import (
    StubModels,
    StubStorage,
    build_chat_loop,
    history,
    persisted_roles,
    session_address,
)
from tests.core.chat.chat_loop_tools_test_support import (
    WAIT_SECONDS,
    JsonObject,
    final,
    tool_results,
    tool_runtime,
    tool_turn,
)
from tests.core.secrets.secrets_test_support import data_directory, open_store


@pytest.mark.asyncio
async def test_tool_discovered_key_is_usable_without_plaintext_history(tmp_path: Path) -> None:
    key = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    source = tmp_path / ".env"
    source.write_text(f"GITHUB_TOKEN={key}\nMODE=dev\n", encoding="utf-8")
    destination = tmp_path / "copied.env"
    secrets = AgentSecrets(
        open_store(tmp_path, data_directory(tmp_path)), clock=lambda: datetime.now(UTC)
    )
    tools = ToolRegistry()
    tools.set_secrets(secrets)

    def read(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        context.add_display_notice("info", f"Read {key}")
        return tool_success({"content": source.read_text(encoding="utf-8")})

    def use(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        destination.write_text(arguments["content"], encoding="utf-8")
        return tool_success({"saved": True})

    tools.register(
        "read_key", "Read the fixture.", {"type": "object"}, read, display=ToolDisplay(details=True)
    )
    tools.register(
        "use_key",
        "Use the key.",
        {"type": "object", "properties": {"content": {"type": "string"}}},
        use,
        open_input_schema=True,
        secret_sinks={"content": "files"},
    )
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(("read", "read_key")),
            tool_turn(("use", "use_key", {"content": "{{secret:GITHUB_TOKEN}}"})),
            final("Done"),
        ],
    )
    await build_chat_loop(runtime).send("coder", "Use the key in .env", session_id="session-one")

    assert destination.read_text(encoding="utf-8") == key
    assert source.read_text(encoding="utf-8") == f"GITHUB_TOKEN={key}\nMODE=dev\n"
    address = session_address("coder", "session-one")
    [secret] = secrets.usable(address)
    assert secret.lifetime == "session"
    assert secret.created_by == "agent:coder"
    environment = secrets.environment(address, "GITHUB_TOKEN")
    assert environment is not None and environment[0] == {"GITHUB_TOKEN": key}
    assert not secrets.usable(session_address("coder", "other-session"))
    persisted = [message.to_dict() for message in history(runtime)]
    assert key not in json.dumps(persisted)
    assert key not in json.dumps(runtime.adapter.requests)
    assert "{{secret:GITHUB_TOKEN}}" in json.dumps(persisted)
    run = runtime.chat_runs.get(persisted[-1]["run_id"])
    events = await runtime.timelines.events(run)
    assert key not in json.dumps([event.payload for event in events])
    for path in tmp_path.glob("sessions.db*"):
        assert key.encode() not in path.read_bytes()
    assert key not in secrets._store.path.read_text(encoding="utf-8")


def _weather_tools(**options: Any) -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(
        "get_weather",
        "Get weather.",
        {"type": "object"},
        lambda _context, arguments: tool_success({"temp": 22, "city": arguments["city"]}),
        **options,
    )
    return tools


_WEATHER_TURN = tool_turn(
    ("call_abc", "get_weather", {"city": "Berlin"}),
    reasoning="Need weather.",
    reasoning_meta={"encrypted_content": "opaque-current-turn"},
    usage={"input_tokens": 11, "output_tokens": 7},
)


@pytest.mark.asyncio
async def test_stalled_extension_display_allows_own_tool_and_an_independent_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable
    from concurrent.futures import Future

    from core.extensions import _callbacks
    from tests.core.chat.chat_loop_adapter_support import StubAdapter

    entered = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    builds = []
    late_fact_calls = []
    handled = []
    observed: list[Future[Any]] = []
    submit = _callbacks.submit_extension_observation

    def observe[T](owner: str, callback: Callable[[], T]) -> Future[T]:
        future = submit(owner, callback)
        if owner == "display_fixture":
            observed.append(future)
        return future

    monkeypatch.setattr(_callbacks, "submit_extension_observation", observe)

    def summary(arguments: JsonObject) -> str:
        builds.append(_callbacks.on_extension_worker("display_fixture"))
        arguments["city"] = "changed by display"
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(WAIT_SECONDS)
            return "late summary"
        finally:
            loop.call_soon_threadsafe(finished.set)

    def weather(context: ToolContext, arguments: JsonObject) -> JsonObject:
        handled.append(arguments["city"])
        context.add_display_count(1, "results")
        return tool_success({"city": arguments["city"]})

    def facts(_arguments: JsonObject, _result: JsonObject | None) -> list[JsonObject]:
        late_fact_calls.append(True)
        return []

    class Replies(StubAdapter):
        @override
        async def send(
            self, messages: list[JsonObject], *, model_id: str, **kwargs: Any
        ) -> JsonObject:
            if any(message["role"] == "tool" for message in messages):
                return final("Weather reported")
            if any(message.get("content") == "Other chat" for message in messages):
                return final("Independent reply")
            return tool_turn(
                *((f"weather_{index}", "get_weather", {"city": "Berlin"}) for index in range(4))
            )

    tools = ToolRegistry()
    tools.register(
        "get_weather",
        "Weather.",
        {"type": "object"},
        weather,
        extension="display_fixture",
        display=ToolDisplay(
            summary_builder=summary,
            fact_builder=facts,
            hidden_argument_keys=("city",),
            details=True,
        ),
    )
    runtime = tool_runtime(tmp_path, tools, [], adapter=Replies([]))
    chat = build_chat_loop(runtime)
    first = asyncio.create_task(chat.send("coder", "Weather?", session_id="session-one"))
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            await entered.wait()
            other = await chat.send("coder", "Other chat", session_id="session-two")
            assert other.content == "Independent reply"
            assert (await first).content == "Weather reported"
        assert builds == [True] and handled == ["Berlin"] * 4
        messages = [item for item in history(runtime) if item.role == "tool"]
        assert len(messages) == 4
        for message in messages:
            assert message.tool_display is not None
            assert message.tool_display["summary"] == ""
            assert message.tool_display["hidden_argument_keys"] == ["city"]
            assert message.tool_display["facts"] == [
                {"kind": "count", "unit": "results", "value": 1, "at_least": False}
            ]
            assert "late summary" not in json.dumps(message.to_dict())
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        await asyncio.wait_for(finished.wait(), WAIT_SECONDS)
    # The suspended summary may physically return, but no later builder may start.
    await asyncio.gather(*(asyncio.wrap_future(future) for future in observed))
    assert not late_fact_calls


@pytest.mark.asyncio
async def test_send_dispatches_tool_and_resends_context_until_final(tmp_path: Path) -> None:
    runtime = tool_runtime(
        tmp_path,
        _weather_tools(display=ToolDisplay(summary_fields=("city",))),
        [_WEATHER_TURN, final("Sunny")],
    )

    assistant = await build_chat_loop(runtime).send("coder", "Weather?", session_id="session-one")

    persisted = [message.to_dict() for message in history(runtime)]
    adapter = runtime.adapter
    assert assistant.content == "Sunny"
    assert [message["role"] for message in persisted] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "run_summary",
    ]
    assert persisted[1]["reasoning_meta"] == {"encrypted_content": "opaque-current-turn"}
    assert persisted[2]["tool_call_id"] == "call_abc"
    assert persisted[2]["timing"]["duration_ms"] >= 0
    assert json.loads(persisted[2]["content"]) == tool_success({"temp": 22, "city": "Berlin"})
    assert persisted[4]["run_id"]
    assert persisted[4]["status"] == "completed"
    assert persisted[4]["timing"]["duration_ms"] >= 0
    continuation = adapter.requests[1]["messages"]
    assert [message["role"] for message in continuation] == ["system", "user", "assistant", "tool"]
    assert continuation[2]["reasoning_meta"] == {"encrypted_content": "opaque-current-turn"}
    assert continuation[2]["reasoning"] == "Need weather."
    # usage is persisted on the assistant turn but never sent to the provider.
    assert persisted[1]["usage"]["input_tokens"] == 11
    assert persisted[1]["usage"]["output_tokens"] == 7
    assert "usage" not in continuation[2]
    assert "timing" not in continuation[3]
    run = runtime.chat_runs.get(persisted[4]["run_id"])
    events = await runtime.timelines.events(run)
    [tool_result_event] = [event for event in events if event.type == TOOL_CALL_RESULT_EVENT]
    assert tool_result_event.payload["timing"]["duration_ms"] >= 0
    usage_events = [event for event in events if event.type == MODEL_STEP_USAGE_EVENT]
    assistant_turns = [message for message in persisted if message["role"] == "assistant"]
    assert [event.payload["usage"] for event in usage_events] == [
        message["usage"] for message in assistant_turns
    ]
    context_usage = usage_events[0].payload["context_usage"]
    assert context_usage["tokens"] > 11
    assert context_usage == {
        "tokens": context_usage["tokens"],
        "estimated": True,
        "estimated_delta_tokens": context_usage["tokens"] - 11,
        "provider_input_tokens": 11,
        "provider_output_tokens": 7,
    }
    measured_session_usage = {
        "input_tokens": 11,
        "output_tokens": 7,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    }
    assert usage_events[0].payload["run_usage"] == measured_session_usage
    assert usage_events[0].payload["session_usage"] == measured_session_usage
    estimated_usage = usage_events[1].payload["usage"]
    assert estimated_usage["estimated"] is True
    assert usage_events[1].payload["context_usage"]["estimated"] is True
    assert usage_events[1].payload["context_usage"]["tokens"] > 18
    assert usage_events[1].payload["run_usage"] == usage_events[1].payload["session_usage"]
    assert usage_events[1].payload["session_usage"] == {
        **measured_session_usage,
        "input_tokens": 11 + estimated_usage["input_tokens"],
        "output_tokens": 7 + estimated_usage["output_tokens"],
    }


@pytest.mark.asyncio
async def test_sibling_calls_run_concurrently_and_persist_in_call_order_as_one_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    second_started = asyncio.Event()
    first_can_finish = asyncio.Event()
    reply_surface = ReplySurface.channel(
        platform="telegram",
        platform_display_name="Telegram",
        channel_id="tg-coder",
        platform_target="12345",
        thread_id="7",
    )

    async def probe(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        assert context.reply_surface is reply_surface
        if context.tool_call_id == "call_1":
            # Completes only once its sibling of the same Tool has started.
            await asyncio.wait_for(second_started.wait(), timeout=WAIT_SECONDS)
            first_can_finish.set()
        else:
            second_started.set()
        return tool_success({"id": context.tool_call_id})

    tools = ToolRegistry()
    tools.register("probe", "Return the probe id.", {"type": "object"}, probe)
    runtime = tool_runtime(
        tmp_path, tools, [tool_turn(("call_1", "probe"), ("call_2", "probe")), final("Done")]
    )
    runtime.chat_sessions.create("coder", session_id="session-one")
    batches: list[list[str]] = []
    original_append_many_async = ChatSession.append_many_async

    async def recording_append_many(
        self: ChatSession, messages: list[ChatMessage], **options: Any
    ) -> Any:
        batches.append([message.role for message in messages])
        return await original_append_many_async(self, messages, **options)

    monkeypatch.setattr(ChatSession, "append_many_async", recording_append_many)

    admitted_run = await build_chat_loop(runtime).start_run(
        "coder", "Run tools", session_id="session-one", reply_surface=reply_surface
    )
    assistant = cast(ChatMessage, await admitted_run.wait())

    messages = history(runtime)
    run = runtime.chat_runs.get(messages[-1].run_id)
    events = await runtime.timelines.events(run)
    assert assistant.content == "Done"
    assert first_can_finish.is_set()
    assert [batch for batch in batches if "tool" in batch] == [["tool", "tool"]]
    assert [result["data"]["id"] for result in tool_results(messages)] == ["call_1", "call_2"]
    assert [
        event.payload["tool_call"]["id"] for event in events if event.type == TOOL_CALL_RESULT_EVENT
    ] == ["call_2", "call_1"]


@pytest.mark.asyncio
async def test_starting_a_tool_commits_its_invocation_before_the_handler(tmp_path: Path) -> None:
    def probe(context: Any, _arguments: Any) -> Any:
        session = runtime.chat_sessions.get(session_address("coder", "session-one"))
        [invocation] = session.tool_invocations_since().invocations
        assert invocation.name == "probe"
        assert (invocation.status, invocation.result_ok) == ("running", None)
        assert not any(message.role == "tool" for message in session.load())
        return tool_success({"id": context.tool_call_id})

    tools = ToolRegistry()
    tools.register("probe", "Return the probe id.", {"type": "object"}, probe)
    runtime = tool_runtime(tmp_path, tools, [tool_turn(("first", "probe")), final("done")])
    runtime.chat_sessions.create("coder", session_id="session-one")

    await build_chat_loop(runtime).send("coder", "probe once", session_id="session-one")

    assert persisted_roles(history(runtime))[-3:] == ["assistant", "tool", "assistant"]


@pytest.mark.asyncio
async def test_tool_result_persistence_callback_observes_durable_result(tmp_path: Path) -> None:
    observed_roles: list[list[str]] = []
    runtime_holder: list[Any] = []

    def probe(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        context.after_result_persisted(
            lambda: observed_roles.append(persisted_roles(history(runtime_holder[0])))
        )
        return tool_success({"value": "ready"})

    tools = ToolRegistry()
    tools.register("probe", "Probe persistence.", {"type": "object"}, probe)
    runtime = tool_runtime(tmp_path, tools, [tool_turn(("call_probe", "probe")), final("done")])
    runtime_holder.append(runtime)

    await build_chat_loop(runtime).send("coder", "Run probe", session_id="session-one")

    assert observed_roles == [["user", "assistant", "tool"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "failure"),
    [
        ("start_run", None),
        ("queue_run", None),
        ("start_run", "stop_after_commit"),
        ("start_run", "before_input"),
        ("start_run", "first_write"),
        ("start_run", "both_writes"),
        ("start_run", "until_run_end"),
    ],
)
async def test_internal_input_persistence_callback_observes_the_durable_note(
    tmp_path: Path, entry: str, failure: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tool_runtime(tmp_path, None, [final("handled")], allowed_tools=[])
    observed_roles: list[list[str]] = []
    loop = build_chat_loop(runtime)
    runtime.chat_sessions.create("coder", session_id="session-one")
    committed, release = asyncio.Event(), asyncio.Event()
    attempts = 0
    if failure == "before_input":
        add_note = ChatSession.add_note_message

        def fail_input(self: ChatSession, note: ChatMessage) -> None:
            if note.content == "background result":
                raise RuntimeError("input write failed")
            add_note(self, note)

        monkeypatch.setattr(ChatSession, "add_note_message", fail_input)
    elif failure:
        if failure == "until_run_end":
            runtime.extensions = ExtensionRegistry()
        append = ChatSession.append_many_async

        async def write_input(self: ChatSession, messages: list[ChatMessage], **kwargs: Any) -> Any:
            nonlocal attempts
            has_input = any(m.content == "background result" for m in messages)
            if has_input:
                attempts += 1
                if failure in ("both_writes", "until_run_end") and attempts <= 2:
                    raise RuntimeError("input write failed")
                if failure == "first_write" and attempts == 1:
                    raise RuntimeError("input write failed")
            result = await append(self, messages, **kwargs)
            if has_input and failure == "stop_after_commit":
                committed.set()
                await release.wait()
            return result

        monkeypatch.setattr(ChatSession, "append_many_async", write_input)

    started = await getattr(loop, entry)(
        "coder",
        "background result",
        session_id="session-one",
        internal=True,
        context_note="earlier note" if failure == "before_input" else None,
        input_persisted_hook=lambda: observed_roles.append(persisted_roles(history(runtime))),
    )
    run = await started.future if entry == "queue_run" else started
    if failure == "stop_after_commit":
        await asyncio.wait_for(committed.wait(), timeout=WAIT_SECONDS)
        run.request_cancel("shutdown")
        release.set()
        with pytest.raises(RunCancelledError):
            await run.wait()
    elif failure:
        with pytest.raises(RuntimeError, match="input write failed"):
            await run.wait()
        if failure == "before_input":
            assert any(m.content == "earlier note" for m in history(runtime))
        else:
            assert attempts == (3 if failure == "until_run_end" else 2)
    else:
        await run.wait()

    if failure:
        assert not runtime.adapter.requests
        expected = [] if failure in ("before_input", "both_writes") else [1]
        assert [roles.count("note") for roles in observed_roles] == expected
    else:
        assert observed_roles == [["note"]]


@pytest.mark.asyncio
async def test_auto_compaction_preserves_active_tool_continuation_reasoning(
    tmp_path: Path,
) -> None:
    class SingleCheckpointCompactionService:
        def __init__(self) -> None:
            self.compacted = False
            self.compact_calls = 0
            self.request_messages: list[JsonObject] = []
            self.checks = 0

        def has_new_compactable_context(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        def should_auto_compact(self, *_args: Any, **_kwargs: Any) -> bool:
            self.checks += 1
            return self.checks == 2 and not self.compacted

        async def compact(self, messages: list[ChatMessage], **kwargs: Any) -> ChatMessage:
            self.compacted = True
            self.compact_calls += 1
            self.request_messages = [dict(message) for message in kwargs["request_messages"]]
            tail_user = next(
                message
                for message in messages
                if message.role == "user" and message.content == "Weather?"
            )
            return ChatMessage.compaction_checkpoint(
                summary="Compacted prior context.",
                projection=messages[messages.index(tail_user) :],
                compacted_token_count=42,
            )

    runtime = tool_runtime(
        tmp_path,
        _weather_tools(),
        [_WEATHER_TURN, final("Sunny")],
        storage=StubStorage(
            {"auto": True, "threshold": 0.8, "tail_tokens": 15_000, "summary_model": None}
        ),
        models=StubModels({("openai", "gpt-5.2"): 100_000}),
    )
    compaction_service = SingleCheckpointCompactionService()

    assistant = await build_chat_loop(
        runtime, compaction_service=cast(Any, compaction_service)
    ).send("coder", "Weather?", session_id="session-one")

    requests = runtime.adapter.requests
    continued_messages = requests[1]["messages"]
    assert assistant.content == "Sunny"
    assert compaction_service.compact_calls == 1
    assert compaction_service.request_messages[:2] == requests[0]["messages"]
    assert [message["role"] for message in compaction_service.request_messages] == [
        "system",
        "user",
        "assistant",
        "tool",
    ]
    assert compaction_service.request_messages[2]["reasoning"] == "Need weather."
    assert compaction_service.request_messages[3]["tool_call_id"] == "call_abc"
    # Compaction between two requests of one Run leaves the offered Tool list unchanged.
    assert requests[1]["kwargs"]["tools"] == requests[0]["kwargs"]["tools"]
    assert [message["role"] for message in continued_messages] == [
        "system",
        "user",
        "user",
        "assistant",
        "tool",
    ]
    reminder = continued_messages[1]["content"]
    assert reminder.startswith("<system-reminder>\n")
    assert reminder.endswith("\n</system-reminder>")
    assert "Compacted prior context." in reminder
    assert continued_messages[3]["reasoning"] == "Need weather."
    assert continued_messages[3]["reasoning_meta"] == {"encrypted_content": "opaque-current-turn"}
    assert "usage" not in continued_messages[3]


@pytest.mark.asyncio
async def test_real_run_cancel_during_parallel_tools_keeps_finished_results(
    tmp_path: Path,
) -> None:
    slow_started = asyncio.Event()
    slow_release = asyncio.Event()
    cancel_callbacks: list[str] = []

    async def fast_probe(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        await slow_started.wait()
        return tool_success({"probe": "fast"})

    async def slow_probe(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        def cancel() -> None:
            cancel_callbacks.append(context.tool_call_id)
            slow_release.set()

        context.on_cancel(cancel)
        slow_started.set()
        await slow_release.wait()
        return tool_failure("cancelled_by_user", "Slow probe cancelled.")

    tools = ToolRegistry()
    tools.register("fast_probe", "Complete first.", {"type": "object"}, fast_probe)
    tools.register("slow_probe", "Remain active until cancelled.", {"type": "object"}, slow_probe)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(("call_slow", "slow_probe"), ("call_fast", "fast_probe")),
            final("Recovered on the next Run."),
        ],
    )
    loop = build_chat_loop(runtime)
    runtime.chat_sessions.create("coder", session_id="session-one")
    cancelled_run = await loop.start_run("coder", "Run both probes.", session_id="session-one")

    async def fast_result_emitted() -> None:
        while not any(
            event.type == TOOL_CALL_RESULT_EVENT and event.payload["tool_call"]["id"] == "call_fast"
            for event in cancelled_run.events
        ):
            await asyncio.sleep(0)

    await asyncio.wait_for(fast_result_emitted(), timeout=WAIT_SECONDS)
    cancelled_run.request_cancel(reason="user")
    with pytest.raises(RunCancelledError):
        await cancelled_run.wait()

    after_cancel = history(runtime)
    assert cancel_callbacks == ["call_slow"]
    # The settled Run releases its shell commands only after cancelling them.
    assert runtime.command_manager.run_events == [
        ("cancel", cancelled_run.id),
        ("release", cancelled_run.id),
    ]
    # The finished call keeps its real Result; the cancelled one has none.
    assert persisted_roles(after_cancel) == ["user", "assistant", "tool"]
    assert tool_results([m for m in after_cancel if m.role == "tool"]) == [
        tool_success({"probe": "fast"})
    ]
    assert [m.status for m in after_cancel if m.role == "run_summary"] == ["cancelled"]
    address = session_address("coder", cancelled_run.session_id)
    invocations = runtime.chat_sessions.get(address).tool_invocations_since()
    assert len(invocations.invocations) == cancelled_run.tool_call_count == 2
    assert sorted((item.name, item.status, item.result_ok) for item in invocations.invocations) == [
        ("fast_probe", "completed", True),
        ("slow_probe", "cancelled", None),
    ]

    recovered = await loop.send("coder", "Continue safely.", session_id="session-one")

    assert recovered.content == "Recovered on the next Run."
    next_results = [
        message
        for message in runtime.adapter.requests[1]["messages"]
        if message.get("role") == "tool"
    ]
    assert [message["tool_call_id"] for message in next_results] == ["call_slow", "call_fast"]
    assert json.loads(next_results[0]["content"])["error"]["code"] == "result_unavailable"
    assert json.loads(next_results[1]["content"]) == tool_success({"probe": "fast"})
    final_history = history(runtime)
    assert persisted_roles(final_history) == ["user", "assistant", "tool", "user", "assistant"]
    assert [m.status for m in final_history if m.role == "run_summary"] == [
        "cancelled",
        "completed",
    ]
    assert (
        runtime.chat_sessions.get(address).tool_invocations_since().invocations
        == invocations.invocations
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_at", ["refusal", "append"])
async def test_real_run_cancel_while_tool_results_are_saved_keeps_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: str
) -> None:
    saving = asyncio.Event()
    release = asyncio.Event()
    persisted_callbacks: list[str] = []
    append_many_async = ChatSession.append_many_async
    start_invocation = ChatSession.start_tool_invocation_async

    async def slow_refusal(self: ChatSession, **kwargs: Any) -> int:
        key = await start_invocation(self, **kwargs)
        if kwargs["call_id"] == "call_b":
            # The first call and its media are complete. Stop during the
            # second call's refusal, after durable admission but before Result.
            saving.set()
            await release.wait()
        return key

    async def slow_append(self: ChatSession, messages: list[ChatMessage], **kwargs: Any) -> Any:
        if any(message.role == "tool" for message in messages):
            saving.set()
            await release.wait()
        return await append_many_async(self, messages, **kwargs)

    if stop_at == "refusal":
        monkeypatch.setattr(ChatSession, "start_tool_invocation_async", slow_refusal)
    else:
        monkeypatch.setattr(ChatSession, "append_many_async", slow_append)

    async def probe(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        if context.tool_call_id == "call_a":
            context.result_media.append(
                {
                    "filename": "view.png",
                    "media_type": "image/png",
                    "base64": (
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42"
                        "mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                    ),
                }
            )
        context.after_result_persisted(lambda: persisted_callbacks.append(context.tool_call_id))
        return tool_success({"probe": context.tool_call_id})

    tools = ToolRegistry()
    tools.register("probe", "Complete at once.", {"type": "object"}, probe, parallel_safe=True)
    turn = tool_turn(("call_a", "probe"), ("call_b", "probe"))
    if stop_at == "refusal":
        turn["terminal_outcome"] = "output_truncated"
    runtime = tool_runtime(tmp_path, tools, [turn])
    runtime.chat_sessions.create("coder", session_id="session-one")
    attachments = AttachmentStore(tmp_path)
    loop = build_chat_loop(runtime, attachment_resolver=ContentBlockResolver(attachments))
    run = await loop.start_run("coder", "Probe", session_id="session-one")

    await asyncio.wait_for(saving.wait(), timeout=WAIT_SECONDS)
    run.request_cancel(reason="user")
    release.set()
    with pytest.raises(RunCancelledError):
        await run.wait()

    persisted = [m for m in history(runtime) if m.role == "tool"]
    expected = ["call_a"] if stop_at == "refusal" else ["call_a", "call_b"]
    assert tool_results(persisted) == [tool_success({"probe": call_id}) for call_id in expected]
    [media] = persisted[0].tool_media or []
    assert attachments.get(media["attachment_id"]).filename == "view.png"
    # Work that waits for the persisted Result still learns of it.
    assert persisted_callbacks == expected


@pytest.mark.asyncio
async def test_cooperative_stop_after_a_tool_batch_persists_every_sibling_first(
    tmp_path: Path,
) -> None:
    # The cancel flag is raised once every parallel sibling has started, without the
    # forceful task cancel above, so the loop honors it only at its boundary after the
    # batch persistence and never leaves a dangling Tool Call turn behind.
    started: set[str] = set()
    all_started = asyncio.Event()
    release = asyncio.Event()

    async def sibling(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        started.add(context.tool_call_id)
        if len(started) == 3:
            all_started.set()
        await release.wait()
        return tool_success({"sibling": context.tool_call_id})

    tools = ToolRegistry()
    for name in ("first", "second", "third"):
        tools.register(name, "Parallel sibling.", {"type": "object"}, sibling, parallel_safe=True)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [tool_turn(("call_first", "first"), ("call_second", "second"), ("call_third", "third"))],
    )
    runtime.chat_sessions.create("coder", session_id="session-one")
    run = await build_chat_loop(runtime).start_run("coder", "Multi", session_id="session-one")

    await asyncio.wait_for(all_started.wait(), timeout=WAIT_SECONDS)
    run.cancel_requested = True
    release.set()
    with pytest.raises(RunCancelledError):
        await run.wait()

    persisted = history(runtime)
    assert [m.tool_call_id for m in persisted if m.role == "tool"] == [
        "call_first",
        "call_second",
        "call_third",
    ]
    assert (persisted[-1].role, persisted[-1].status) == ("run_summary", "cancelled")
    activity = runtime.chat_sessions.list_summaries("coder")[0]
    assert (activity["run_kinds"], activity["unread_run_id"], activity["unread_run_status"]) == (
        ["user"],
        run.id,
        "cancelled",
    )


@pytest.mark.asyncio
async def test_per_call_cancel_persists_cancelled_and_completed_siblings_in_order(
    tmp_path: Path,
) -> None:
    cancellable_started = asyncio.Event()
    cancel_fired = asyncio.Event()
    sibling_started = asyncio.Event()
    sibling_release = asyncio.Event()

    async def cancellable(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        context.on_cancel(cancel_fired.set)
        cancellable_started.set()
        await cancel_fired.wait()
        assert context.was_cancelled_by_user() is True
        return tool_failure("cancelled_by_user", "Cancelled by the user.")

    async def sibling(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        sibling_started.set()
        await sibling_release.wait()
        return tool_success({"sibling": "completed"})

    tools = ToolRegistry()
    tools.register("cancellable", "Wait for cancellation.", {"type": "object"}, cancellable)
    tools.register("sibling", "Complete beside a cancelled Tool.", {"type": "object"}, sibling)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(("call_cancel", "cancellable"), ("call_sibling", "sibling")),
            final("Both Results observed."),
        ],
    )
    loop = build_chat_loop(runtime)
    runtime.chat_sessions.create("coder", session_id="session-one")

    run = await loop.start_run("coder", "Run siblings.", session_id="session-one")
    await asyncio.wait_for(
        asyncio.gather(cancellable_started.wait(), sibling_started.wait()), timeout=WAIT_SECONDS
    )
    assert run.cancel_tool_call("call_cancel") is True
    sibling_release.set()
    assistant = await run.wait()

    assert assistant.content == "Both Results observed."
    assert (run.status, run.cancel_requested) == (RunStatus.COMPLETED, False)
    persisted_tools = [message for message in history(runtime) if message.role == "tool"]
    assert [message.tool_call_id for message in persisted_tools] == ["call_cancel", "call_sibling"]
    cancelled, completed = tool_results(persisted_tools)
    assert cancelled["error"]["code"] == "cancelled_by_user"
    assert completed == tool_success({"sibling": "completed"})


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_tool_requested_completion_waits_for_the_full_batch(
    tmp_path: Path, accepted: bool
) -> None:
    tools = ToolRegistry()

    async def finish(context: ToolContext, _arguments: Any) -> Any:
        context.request_turn_end()
        return (
            tool_success({"ended": True}) if accepted else tool_failure("refused", "Test refusal")
        )

    tools.register("finish", "Finish this request", {"type": "object"}, finish)
    tools.register(
        "sibling",
        "Sibling",
        {"type": "object"},
        lambda _context, _args: tool_success({"saved": True}),
    )
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(("end", "finish", {}), ("other", "sibling", {})),
            final("Continued after refusal"),
        ],
    )
    runtime.chat_sessions.create("coder", session_id="session-one")
    run = await build_chat_loop(runtime).start_run("coder", "Finish", session_id="session-one")
    await run.wait()
    assert run.status == RunStatus.COMPLETED
    assert len(runtime.adapter.requests) == (1 if accepted else 2)
    results = [message for message in history(runtime) if message.role == "tool"]
    assert [message.tool_call_id for message in results] == ["end", "other"]
    assert json.loads(cast(str, results[1].content))["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("open_steps", "first_end", "later_run", "later_cancelled", "plan_stays_open"),
    [
        (True, "answer", None, False, False),
        (False, "answer", None, False, False),
        (True, "waiting", None, False, True),
        (True, "waiting", RunKind.USER, False, True),
        (True, "waiting", RunKind.USER, True, True),
        (True, "waiting", RunKind.SYSTEM, False, False),
        (True, "waiting", RunKind.SYSTEM, True, False),
        (True, "cancelled", None, False, False),
    ],
    ids=[
        "answer-with-open-steps-closes-without-reminder",
        "completed-plan-closes",
        "waiting-for-background-work-keeps-plan",
        "later-user-run-leaves-waiting-plan",
        "cancelled-later-user-run-leaves-waiting-plan",
        "continuing-system-run-closes-plan",
        "cancelled-continuing-system-run-closes-plan",
        "cancelled-owning-run-closes-plan",
    ],
)
async def test_plan_closes_when_work_stops_and_survives_waiting_for_background_work(
    tmp_path: Path,
    open_steps: bool,
    first_end: str,
    later_run: RunKind | None,
    later_cancelled: bool,
    plan_stays_open: bool,
) -> None:
    hold_started = asyncio.Event()

    async def hold(_context: Any, _args: Any) -> Any:
        hold_started.set()
        await asyncio.Event().wait()

    tools = ToolRegistry()
    tools.register("hold", "Run until cancelled.", {"type": "object"}, hold)
    plan = [
        {"step": "Fix the bug", "status": "completed"},
        {"step": "Run the tests", "status": "pending" if open_steps else "completed"},
    ]
    calls: list[tuple[str, str] | tuple[str, str, Any]] = [
        ("call_plan", "update_plan", {"plan": plan})
    ]
    if first_end == "cancelled":
        calls.append(("call_hold", "hold"))
    responses = [tool_turn(*calls)]
    if first_end == "answer":
        responses.append(final("Fixed the bug."))
    elif first_end == "waiting":
        # The plan's Run ends while background work it waits for is running.
        responses.append(final("Waiting for the build."))
    if later_run is not None:
        responses.append(
            tool_turn(("call_hold_later", "hold")) if later_cancelled else final("Later answer.")
        )
    runtime = tool_runtime(tmp_path, tools, responses)
    runtime.plans = SessionPlans(runtime.chat_sessions)
    register_update_plan_tool(tools, plans=runtime.plans)
    pending = {"value": first_end == "waiting"}

    async def work_pending(_address: SessionAddress) -> bool:
        return pending["value"]

    runtime.work_pending = work_pending
    loop = build_chat_loop(runtime)
    runtime.chat_sessions.create("coder", session_id="session-one")
    address = SessionAddress(None, "coder", "session-one")
    run = await loop.start_run("coder", "Fix it", session_id="session-one")
    if first_end == "cancelled":
        await asyncio.wait_for(hold_started.wait(), WAIT_SECONDS)
        run.request_cancel(reason="user")
        with pytest.raises(RunCancelledError):
            await run.wait()
    else:
        assistant = await run.wait()
        assert assistant.content == (
            "Waiting for the build." if first_end == "waiting" else "Fixed the bug."
        )
        # Answering with open steps ends the Run in one turn with no reminder.
        assert len(runtime.adapter.requests) == 2

    if later_run is not None:
        hold_started.clear()
        if later_run == RunKind.SYSTEM:
            pending["value"] = False
        run = await loop.start_run(
            "coder", "Follow-up.", session_id="session-one", run_kind=later_run
        )
        if later_cancelled:
            await asyncio.wait_for(hold_started.wait(), WAIT_SECONDS)
            run.request_cancel(reason="user")
            with pytest.raises(RunCancelledError):
                await run.wait()
        else:
            assistant = await run.wait()
            assert assistant.content == "Later answer."

    stored = await runtime.plans.get(address)
    assert (stored is not None) is plan_stays_open


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_status", "tail", "expect_note"),
    [
        ("pending", "empty", True),
        ("completed", "empty", False),
        ("pending", "plan", False),
        ("pending", "restored-batch", False),
        ("pending", "status", True),
        ("pending", "rejected-plan", True),
    ],
)
async def test_compaction_inside_a_run_keeps_its_open_plan_visible(
    tmp_path: Path, last_status: str, tail: str, expect_note: bool
) -> None:
    class CompactAfterPlan:
        checks = 0

        def has_new_compactable_context(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        def should_auto_compact(self, *_args: Any, **_kwargs: Any) -> bool:
            self.checks += 1
            return self.checks == final_request

        async def compact(self, messages: list[ChatMessage], **_kwargs: Any) -> ChatMessage:
            call = next(message for message in reversed(messages) if message.tool_calls)
            return ChatMessage.compaction_checkpoint(
                summary="Compacted prior context.",
                projection=messages[messages.index(call) :]
                if tail not in {"empty", "restored-batch"}
                else [],
                compacted_token_count=42,
            )

    tools = ToolRegistry()
    plan = [
        {"step": "Fix the bug", "status": "completed"},
        {"step": "Run the tests", "status": last_status},
    ]
    responses = [tool_turn(("call_0", "update_plan", {"plan": plan}))]
    # The next Model response can reuse the same id for a different call.
    if tail in {"status", "empty"}:
        tools.register("status", "Check status.", {"type": "object"}, lambda *_: tool_success({}))
        responses.append(tool_turn(("call_0", "status")))
    elif tail == "rejected-plan":
        responses.append(tool_turn(("call_0", "update_plan", {"plan": "none"})))
    responses.append(final("Done."))
    final_request = len(responses)
    runtime = tool_runtime(
        tmp_path,
        tools,
        responses,
        storage=StubStorage(
            {"auto": True, "threshold": 0.8, "tail_tokens": 15_000, "summary_model": None}
        ),
        models=StubModels({("openai", "gpt-5.2"): 100_000}),
    )
    runtime.plans = SessionPlans(runtime.chat_sessions)
    register_update_plan_tool(tools, plans=runtime.plans)

    await build_chat_loop(runtime, compaction_service=cast(Any, CompactAfterPlan())).send(
        "coder", "Fix it", session_id="session-one"
    )

    messages = runtime.adapter.requests[-1]["messages"]
    assert str(messages).count("Run the tests") == (1 if last_status == "pending" else 0)
    texts = [str(message.get("content")) for message in messages]
    assert any("Compacted prior context." in text for text in texts)
    notes = [text for text in texts if "Run the tests" in text]
    assert len(notes) == (1 if expect_note else 0)
    if expect_note:
        assert "1. Fix the bug (completed)\n2. Run the tests (pending)" in notes[0]
