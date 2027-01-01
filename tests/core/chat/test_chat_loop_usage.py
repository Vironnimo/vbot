"""Usage in Chat Runs: measured and estimated counters on the answer, the history and the Run
end, the Context guard, price snapshots and the usage record of every Model attempt."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, override
from unittest.mock import Mock

import pytest

from core.chat import _run_execution, compaction_host
from core.chat.messages import ChatMessage
from core.extensions import ExtensionRegistry
from core.models.pricing import TokenPricing
from core.providers.errors import NetworkError, ProviderError, ProviderStreamingUnsupportedError
from core.runs import RunCancelledError
from core.tools import ToolRegistry, tool_success
from core.usage import UsageRecorder
from core.utils import tokens as token_utils
from core.utils.errors import ConfigError
from core.utils.tokens import estimate_output_tokens, estimate_request_input_tokens
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubCompactionService,
    StubModels,
    StubRuntime,
    build_chat_loop,
    history,
    last_run,
    session_address,
)
from tests.core.chat.usage_recorder_support import RecordingUsageRecorder
from tests.core.usage.usage_test_support import read_ledger

JsonObject = dict[str, Any]

MEASURED = {
    "input_tokens": 1000,
    "output_tokens": 40,
    "cache_read_tokens": 700,
    "cache_write_tokens": 200,
    "reasoning_tokens": 25,
}
SESSION = session_address("coder", "session-one")


@pytest.fixture(autouse=True)
def _stable_token_estimates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Run and assertion estimates independent of background tokenizer loading."""
    monkeypatch.setattr(token_utils, "_load_estimation_encoding", lambda: None)
    monkeypatch.setattr(token_utils, "_COUNT_CACHE", OrderedDict())


def _runtime(tmp_path: Path, adapter: StubAdapter, **runtime_options: Any) -> Any:
    agent = StubAgent(id="coder", model="openai/gpt-4.1", allowed_tools=["*"])
    return StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, **runtime_options)


def _adapter(text: str = "Hello", usage: JsonObject | None = None) -> StubAdapter:
    """One streamed answer; ``usage`` holds the token counters its stream reports."""
    response: JsonObject = {"content": text, "tool_calls": None}
    if usage is not None:
        response["usage"] = usage
    return StubAdapter([response])


def _weather_adapter(
    first_usage: JsonObject | None = None, adapter_type: type[StubAdapter] = StubAdapter
) -> StubAdapter:
    call: JsonObject = {
        "content": None,
        "tool_calls": [{"id": "call_1", "name": "get_weather", "arguments": {"city": "Berlin"}}],
    }
    if first_usage is not None:
        call["usage"] = first_usage
    return adapter_type([call, {"content": "Sunny", "tool_calls": None}])


def _weather_tools(report: str = "", *, install: bool = False) -> ToolRegistry:
    """A weather Tool; with *install* each call also enables another Tool."""
    tools = ToolRegistry()

    def weather(_context: Any, arguments: JsonObject) -> JsonObject:
        if install:
            tools.register("extra", "Extra Tool.", {"type": "object"}, weather)
        return tool_success({"temp": 22, "city": arguments["city"], "report": report})

    tools.register("get_weather", "Get weather.", {"type": "object"}, weather)
    return tools


def _counters(usage: JsonObject | None) -> JsonObject:
    assert usage is not None
    return {key: value for key, value in usage.items() if key.endswith(("_tokens", "estimated"))}


def _run_completed(runtime: Any, session_id: str = "session-one") -> JsonObject:
    run = last_run(runtime, session_id)
    [payload] = [event.payload for event in run.events if event.type == "run_completed"]
    return dict(payload)


def _saved_answer(runtime: Any, session_id: str = "session-one") -> Any:
    """The Session's last saved Assistant step."""
    return [message for message in history(runtime, session_id) if message.role == "assistant"][-1]


def _hello_tokens() -> int:
    """The estimated size the saved "Hello" answer adds to the next request."""
    return estimate_request_input_tokens([{"role": "assistant", "content": "Hello"}])[0]


@pytest.mark.asyncio
async def test_cache_retention_only_learns_from_a_compatible_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = {**MEASURED, "input_tokens": 10_000}
    adapter = StubAdapter([{"content": "Done", "tool_calls": None, "usage": usage}] * 4)
    runtime = _runtime(tmp_path, adapter)
    recorder = runtime.usage_recorder = RecordingUsageRecorder()
    loop = build_chat_loop(runtime, compaction_service=StubCompactionService(should_auto=False))
    first = await loop.send("coder", "Hi", session_id=SESSION.session_id)
    later = datetime.fromisoformat(first.timestamp).timestamp() + 1_200
    monkeypatch.setattr(
        compaction_host, "cache_state", partial(compaction_host.cache_state, now=lambda: later)
    )
    # A new Run still has the previous request's measurement after restart.
    runtime.chat_sessions.close()
    runtime = _runtime(tmp_path, adapter)
    runtime.usage_recorder = recorder
    runtime.extensions = ExtensionRegistry()
    loop = build_chat_loop(runtime, compaction_service=StubCompactionService(should_auto=False))
    await loop.send("coder", "Continue", session_id=SESSION.session_id)
    assert [probe.prefix_tokens for probe in recorder.cache_probes] == [10_000]

    # Same System Prompt, Tools and Model. A hook changes the old history.
    def insert_context(_context: Any, *, messages: list[JsonObject]) -> list[JsonObject]:
        return [messages[0], {"role": "user", "content": "Added by hook"}, *messages[1:]]

    runtime.extensions.install_handler("probe", "context", insert_context)
    await loop.send("coder", "New context", session_id=SESSION.session_id)
    assert len(recorder.cache_probes) == 1

    # The same Model need not have the same System Prompt after a pause.
    monkeypatch.setattr(runtime.system_prompts, "build_system_prompt", lambda *_a, **_kw: "Changed")
    await loop.send("coder", "Again", session_id=SESSION.session_id)
    assert len(recorder.cache_probes) == 1


@pytest.mark.asyncio
async def test_warm_run_refreshes_lineage_and_preserves_own_audit_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = {"content": "Done", "tool_calls": None, "usage": MEASURED}
    adapter = StubAdapter([response] * 5)
    runtime = _runtime(tmp_path, adapter)
    loop = build_chat_loop(runtime)
    session = runtime.chat_sessions.create("coder", session_id=SESSION.session_id)
    original = ChatMessage.user("Original question")
    session.append(original)
    store = runtime.chat_sessions._store
    history_reads = Mock(wraps=store.run_history)
    monkeypatch.setattr(store, "run_history", history_reads)

    await loop.send("coder", "First Run", session_id=session.id)
    session.append(ChatMessage.note("Independent note"))
    await loop.send("coder", "Second Run", session_id=session.id)
    assert history_reads.call_count == 1
    assert any("Independent note" in str(message) for message in adapter.requests[-1]["messages"])

    fork = await runtime.chat_sessions.fork(session.address)
    await loop.send("coder", "Fork Run", session_id=fork.id)
    assert _run_completed(runtime, fork.id)["session_usage"] == MEASURED

    session.apply_edit(original.id, [ChatMessage.user("Replacement question")])
    await loop.send("coder", "After edit", session_id=session.id)
    assert history_reads.call_count == 3
    sent = adapter.requests[-1]["messages"]
    assert any(message.get("content") == "Replacement question" for message in sent)
    assert all(message.get("content") != "Original question" for message in sent)
    assert _run_completed(runtime)["session_usage"] == {
        key: count * 3 for key, count in MEASURED.items()
    }

    await runtime.chat_sessions.archive(session.address)
    replacement = runtime.chat_sessions.create("coder", session_id=session.id)
    assert replacement.generation_id != session.generation_id
    await loop.send("coder", "New Session", session_id=replacement.id)
    assert history_reads.call_count == 4
    assert _run_completed(runtime)["session_usage"] == MEASURED
    assert all(
        message.get("content") != "Replacement question"
        for message in adapter.requests[-1]["messages"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_for", ["request", "usage", "window"])
async def test_history_cache_counts_only_still_needed_payloads_against_its_byte_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retained_for: str
) -> None:
    monkeypatch.setattr(_run_execution, "_HISTORY_CACHE_BYTES", 32_000)
    response = {"content": "Done", "tool_calls": None, "usage": MEASURED}
    runtime = _runtime(
        tmp_path,
        StubAdapter([response, response]),
        models=StubModels({("openai", "gpt-4.1"): 100_000}),
    )
    loop = build_chat_loop(runtime)
    session = runtime.chat_sessions.create("coder", session_id=SESSION.session_id)
    large = "Large history " * 4_000
    if retained_for == "request":
        session.append(ChatMessage.user(large))
    else:
        # Each old measurement needs a large Message until a newer Assistant
        # reports it. Usage can already be current while the window is stale.
        usage: JsonObject = dict(MEASURED)
        if retained_for == "window":
            usage["context_usage"] = {"context_window": 20_000}
        session.append_many(
            [
                ChatMessage.assistant(model="model", content=large, usage=usage),
                ChatMessage.assistant(model="model", content="Unmeasured"),
                ChatMessage.compaction_checkpoint(
                    summary="Earlier", projection=[], compacted_token_count=5
                ),
            ]
        )
        if retained_for == "window":
            session.append(ChatMessage.assistant(model="model", content="New", usage=MEASURED))
    store = runtime.chat_sessions._store
    reads = Mock(wraps=store.run_history)
    monkeypatch.setattr(store, "run_history", reads)

    await loop.send("coder", "First Run", session_id=session.id)
    await loop.send("coder", "Second Run", session_id=session.id)
    assert reads.call_count == (2 if retained_for == "request" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("subagent", [False, True], ids=["own-chat", "subagent-chat"])
async def test_measured_usage_reaches_the_answer_the_run_end_and_the_usage_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subagent: bool,
) -> None:
    runtime = _runtime(tmp_path, _adapter(usage=MEASURED))
    if subagent:
        runtime.chat_sessions.create("coder", session_id=SESSION.session_id)
        runtime.chat_sessions.set_metadata(SESSION, {"is_subagent_session": True})
    recorder = runtime.usage_recorder = UsageRecorder(tmp_path / "model-usage.db")
    writes = Mock(wraps=recorder.database.write)
    monkeypatch.setattr(recorder.database, "write", writes)
    try:
        answer = await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")

        assert answer.usage is not None
        saved = _saved_answer(runtime)
        completed = _run_completed(runtime)
        # Measured counters are kept as reported, without an estimated flag.
        for usage in (answer.usage, saved.usage, completed["usage"]):
            assert _counters(usage) == MEASURED
            # A streamed step records its latency; "Hello" is too short for a speed.
            assert usage["speed"]["basis"] == "streaming"
            assert usage["speed"]["first_token_ms"] <= usage["speed"]["first_answer_ms"]
            assert "output_tokens_per_second" not in usage["speed"]
            assert "stream_timing" not in usage
        assert saved.usage["context_usage"] == answer.usage["context_usage"]
        assert completed["status"] == "completed"
        assert completed["timing"]["duration_ms"] >= 0
        assert completed["session_usage"] == {
            "input_tokens": 1000,
            "output_tokens": 40,
            "cache_read_tokens": 700,
            "cache_write_tokens": 200,
            "reasoning_tokens": 25,
        }
        assert completed["run_usage"] == completed["session_usage"]
        assert completed["context_usage"] == {
            "tokens": 1000 + _hello_tokens(),
            "estimated": True,
            "estimated_delta_tokens": _hello_tokens(),
            "provider_input_tokens": 1000,
            "provider_output_tokens": 40,
        }

        # The usage record keeps only the canonical counters and speed, and outlives the Session.
        runtime.chat_sessions.delete(SESSION)
        revision, records = read_ledger(recorder)
        # Dispatch and final accounting each commit one SQLite transaction.
        assert writes.call_count == revision == 2
        assert [record.id for record in records] == [answer.usage["usage_call_id"]]
        assert _counters(records[0].usage) == MEASURED
        assert records[0].usage["speed"] == saved.usage["speed"]
        assert records[0].chat_origin == ("subagent" if subagent else "user")
        assert not {"estimated", "context_usage"} & set(records[0].usage)
    finally:
        recorder.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("last", [{"input_tokens": 1000, "output_tokens": 40}, {}])
async def test_retry_usage_keeps_total_and_anchors_only_the_final_request(
    tmp_path: Path, last: JsonObject
) -> None:
    adapter = StubAdapter(
        [],
        stream_responses=[
            [
                {
                    "type": "usage",
                    "input_tokens": 1500,
                    "output_tokens": 55,
                    "last_request_usage": last,
                },
                {"type": "content_delta", "text": "Hello"},
                {"type": "finish", "reason": "stop"},
            ]
        ],
    )
    runtime = _runtime(tmp_path, adapter)
    recorder = runtime.usage_recorder = UsageRecorder(tmp_path / "model-usage.db")
    try:
        answer = await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")
        assert answer.usage is not None
        assert answer.usage["input_tokens"] == 1500
        assert answer.usage["output_tokens"] == 55
        assert answer.usage["last_request_usage"] == last
        assert _saved_answer(runtime).usage["last_request_usage"] == last
        context = answer.usage["context_usage"]
        if last:
            assert context["provider_input_tokens"] == 1000
            assert context["provider_output_tokens"] == 40
        else:
            assert "provider_input_tokens" not in context
            assert "provider_output_tokens" not in context
        [record] = read_ledger(recorder)[1]
        assert record.usage["input_tokens"] == 1500
        assert record.usage["output_tokens"] == 55
        assert "last_request_usage" not in record.usage
    finally:
        recorder.close()


@pytest.mark.asyncio
async def test_wire_repair_times_the_answering_stream_and_excludes_its_entire_first_packet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import httpx
    import respx

    from core.chat import _output_speed
    from core.utils.retry import request_attempt_restarted
    from tests.core.providers.openai_compatible_test_support import (
        OPENAI_URL,
        make_adapter,
        sse,
        sse_response,
    )

    now = [0.0]
    monkeypatch.setattr(_output_speed, "time", SimpleNamespace(perf_counter=lambda: now[0]))

    async def respond(request: httpx.Request) -> httpx.Response:
        if b'"temperature"' in request.content:
            now[0] += 40
            return sse_response(
                sse(
                    {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 0}},
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "message": "Unsupported parameter: 'temperature'",
                        }
                    },
                )
            )
        # An unrelated Task spawned by the Adapter inherits its execution context.
        now[0] += 1

        async def unrelated():
            request_attempt_restarted()

        await asyncio.create_task(unrelated())
        now[0] += 1

        async def body():
            yield sse(
                {"choices": [{"delta": {"content": "begin", "reasoning_content": "plan " * 100}}]},
                {"choices": [{"delta": {"content": " buffered text"}}]},
                done=False,
            ).encode()
            now[0] += 1
            yield sse({"choices": [{"delta": {"content": " end"}}]}, done=False).encode()
            now[0] += 3
            yield sse(
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 100}},
            ).encode()

        return httpx.Response(200, content=body(), headers={"content-type": "text/event-stream"})

    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-4.1", temperature=0.5),
        adapter=make_adapter(),  # type: ignore[arg-type]
    )
    with respx.mock:
        route = respx.post(OPENAI_URL).mock(side_effect=respond)
        await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")
    assert route.call_count == 2
    usage = _saved_answer(runtime).usage
    assert usage["input_tokens"] == 1020
    assert usage["last_request_usage"]["input_tokens"] == 20
    assert usage["output_tokens"] == 100
    assert usage["last_request_usage"]["output_tokens"] == 100
    speed = usage["speed"]
    assert speed["first_token_ms"] == 2000
    assert speed["window_ms"] == 1000
    assert (
        speed["tokens"]
        == speed["output_tokens_per_second"]
        == token_utils.estimate_tokens(" end")[0]
    )
    assert speed["estimated"] is True


@pytest.mark.asyncio
async def test_completed_answer_saves_a_price_snapshot_with_its_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = {"input_tokens": 1000, "output_tokens": 100, "cache_read_tokens": 500}
    runtime = _runtime(tmp_path, _adapter(usage=usage))
    pricing = TokenPricing.from_cost(
        {"input": 2, "output": 8, "cache_read": 0.2}, source="models.dev:openai/gpt-4.1"
    )
    monkeypatch.setattr(runtime.models, "pricing_for", lambda _: pricing)

    answer = await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")

    assert answer.usage is not None
    assert answer.usage["cost"]["amount_usd"] == pytest.approx(0.0019)
    assert answer.usage["cost"]["source"] == "catalog"
    assert _saved_answer(runtime).usage["cost"] == answer.usage["cost"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("with_tool", "with_hook"),
    [(False, False), (True, False), (True, True)],
    ids=["answer", "after-tool-results", "changing-context-hook"],
)
async def test_missing_usage_is_estimated_from_the_sent_request_and_answer(
    tmp_path: Path, with_tool: bool, with_hook: bool
) -> None:
    if with_tool:
        adapter = _weather_adapter()
        runtime = _runtime(tmp_path, adapter, tools=_weather_tools())
    else:
        adapter = _adapter()
        runtime = _runtime(tmp_path, adapter)

    if with_hook:
        runtime.extensions = ExtensionRegistry()
        hook_calls = 0

        def change_context(_context: Any, *, messages: list[JsonObject]) -> list[JsonObject]:
            nonlocal hook_calls
            hook_calls += 1
            return [*messages, {"role": "user", "content": "request-only " * (hook_calls * 20)}]

        runtime.extensions.install_handler("request-context", "context", change_context)

    answer = await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")

    # The last request includes the previous Tool Call and its result.
    request = adapter.requests[-1]
    expected = {
        "input_tokens": estimate_request_input_tokens(
            request["messages"], request["kwargs"]["tools"]
        )[0],
        "input_tokens_estimated": True,
        "output_tokens": estimate_output_tokens({"content": answer.content}),
        "output_tokens_estimated": True,
        "estimated": True,
    }
    for usage in (answer.usage, _saved_answer(runtime).usage, _run_completed(runtime)["usage"]):
        assert _counters(usage) == expected
    # Every saved Assistant snapshot counts the exact request, including a hook's
    # latest replacement and the previous Tool results, then its replayed answer.
    saved_steps = [message for message in history(runtime) if message.role == "assistant"]
    events = await runtime.timelines.events(last_run(runtime, "session-one"))
    starts = [
        event
        for event in events
        if event.type == "provider_request_status" and event.payload["state"] == "waiting"
    ]
    finishes = [event for event in events if event.type == "model_step_usage"]
    for start, finish, step, sent in zip(
        starts, finishes, saved_steps, adapter.requests, strict=True
    ):
        assert start.sequence < finish.sequence
        assert step.usage is not None
        assert start.payload["context_usage"]["tokens"] == step.usage["input_tokens"]
        replay: JsonObject = {"role": "assistant", "content": step.content}
        if step.tool_calls:
            replay["tool_calls"] = [call.to_dict() for call in step.tool_calls]
        assert (
            step.usage["input_tokens"]
            == estimate_request_input_tokens(sent["messages"], sent["kwargs"]["tools"])[0]
        )
        assert (
            step.usage["context_usage"]["tokens"]
            == estimate_request_input_tokens([*sent["messages"], replay], sent["kwargs"]["tools"])[
                0
            ]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reported",
    [
        {"output_tokens": 2572},
        {"input_tokens": 0, "output_tokens": 2572},
        {"input_tokens": 1_000_000_001, "output_tokens": 2572, "reported_cost_usd": 0.12},
    ],
    ids=["output-only", "zero-input", "oversized-input"],
)
async def test_unusable_provider_input_is_estimated_and_measured_output_kept(
    tmp_path: Path, reported: JsonObject
) -> None:
    runtime = _runtime(tmp_path, _adapter(usage=reported))

    answer = await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")

    assert answer.usage is not None
    estimated_input = answer.usage["input_tokens"]
    assert 0 < estimated_input < 1_000_000_000
    if "reported_cost_usd" in reported:
        assert answer.usage["cost"]["amount_usd"] == reported["reported_cost_usd"]
    assert _counters(answer.usage) == {
        "input_tokens": estimated_input,
        "input_tokens_estimated": True,
        "output_tokens": 2572,
        "estimated": True,
    }
    completed = _run_completed(runtime)
    # Session totals include the estimated input.
    assert completed["session_usage"] == {
        "input_tokens": estimated_input,
        "output_tokens": 2572,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    }
    assert completed["context_usage"] == {
        "tokens": estimated_input + _hello_tokens(),
        "estimated": True,
    }


@pytest.mark.asyncio
async def test_missing_output_is_estimated_beside_reported_reasoning(tmp_path: Path) -> None:
    response: JsonObject = {
        "content": "Hello",
        "reasoning": "Thinking it through. " * 50,
        "tool_calls": None,
        "usage": {"input_tokens": 50, "reasoning_tokens": 300},
    }
    runtime = _runtime(tmp_path, StubAdapter([response]))

    answer = await build_chat_loop(runtime).send("coder", "Hi", session_id="session-one")

    # The reported reasoning is part of the output; only the answer is estimated.
    assert _counters(answer.usage) == {
        "input_tokens": 50,
        "output_tokens": estimate_output_tokens({"content": "Hello"}) + 300,
        "output_tokens_estimated": True,
        "reasoning_tokens": 300,
        "estimated": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("measured_input", "report", "estimation_bias", "install", "window", "input_limit", "fits"),
    [
        (950, "x" * 400, 0, False, 1_000, None, False),
        # An enabled Tool leaves the pinned Tool list, and so the measurement, valid.
        (950, "x" * 400, 0, True, 1_000, None, False),
        (300, "", 0, False, 1_000, None, True),
        (300, "", 2_000, False, 1_000, None, True),
        # A Provider-reported input limit below the window is the Context capacity.
        (300, "", 0, False, 1_000, 250, False),
        (300, "", 0, False, None, 250, False),
        # The same 500 input tokens fit an input limit but fill a 500-token window.
        (400, "", None, False, 1_000, 500, True),
        (400, "", None, False, 500, None, False),
    ],
    ids=[
        "measured-fills-window",
        "measured-fills-window-after-tool-install",
        "measured-below-window",
        "biased-estimate-below-window",
        "measured-exceeds-input-limit",
        "measured-exceeds-input-limit-without-window",
        "measured-exactly-at-input-limit",
        "measured-exactly-at-window",
    ],
)
async def test_measured_context_decides_whether_the_next_request_fits_the_capacity(
    tmp_path: Path,
    measured_input: int,
    report: str,
    estimation_bias: int | None,
    install: bool,
    window: int | None,
    input_limit: int | None,
    fits: bool,
) -> None:
    class BiasedAdapter(StubAdapter):
        @override
        def estimate_request_input_tokens(self, messages, *, model_id, tools=None):
            if estimation_bias is None:
                # Pin the Tool round's delta to 100 tokens for the two boundary cases.
                return 200 if any(message["role"] == "tool" for message in messages) else 100
            return estimation_bias + estimate_request_input_tokens(messages, tools)[0]

        @override
        def input_token_limit(self, model_id: str) -> int | None:
            return input_limit

    adapter = _weather_adapter(
        {"input_tokens": measured_input, "output_tokens": 20}, adapter_type=BiasedAdapter
    )
    runtime = _runtime(
        tmp_path,
        adapter,
        tools=_weather_tools(report, install=install),
        models=StubModels({("openai", "gpt-4.1"): window} if window is not None else {}),
    )
    loop = build_chat_loop(runtime)

    # A measured anchor that fills the window fails cleanly before the next send; an
    # estimation bias never overrides a measurement below the window.
    if fits:
        answer = await loop.send("coder", "Weather?", session_id="session-one")
        assert answer.content == "Sunny"
        assert len(adapter.requests) == 2
    else:
        with pytest.raises(ProviderError) as raised:
            await loop.send("coder", "Weather?", session_id="session-one")
        assert raised.value.retryable is False
        assert len(adapter.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported_window", "input_limit", "route_error", "capacity"),
    [
        pytest.param(None, None, None, 1_000, id="catalog-window"),
        pytest.param(800, None, None, 800, id="reported-window"),
        pytest.param(800, 600, None, 600, id="input-limit-caps-the-window"),
        pytest.param(800, 600, ConfigError("bad credential"), 1_000, id="no-route"),
    ],
)
async def test_context_capacity_is_the_one_a_run_of_the_agent_budgets_against(
    tmp_path: Path,
    reported_window: int | None,
    input_limit: int | None,
    route_error: Exception | None,
    capacity: int,
) -> None:
    class ReportingAdapter(StubAdapter):
        @override
        def reported_context_window(self, model_id: str) -> int | None:
            return reported_window

        @override
        def input_token_limit(self, model_id: str) -> int | None:
            return input_limit

    runtime = _runtime(
        tmp_path,
        ReportingAdapter([]),
        models=StubModels({("openai", "gpt-4.1"): 1_000}),
        raise_on_connection={"openai:api-key": route_error} if route_error else None,
    )

    # Without a usable route the Model route's catalog window remains.
    assert await build_chat_loop(runtime).context_capacity(runtime.agents.get("coder")) == capacity


@pytest.mark.asyncio
async def test_first_response_persists_the_window_reported_while_loading(tmp_path: Path) -> None:
    class LoadingAdapter(StubAdapter):
        @override
        def reported_context_window(self, model_id: str) -> int | None:
            return 16_384 if self.requests else None

    runtime = _runtime(
        tmp_path,
        LoadingAdapter([{"content": "Loaded"}]),
        models=StubModels({("openai", "gpt-4.1"): 32_768}),
    )
    await build_chat_loop(runtime).send("coder", "Work", session_id="session-one")
    assert _saved_answer(runtime).usage["context_usage"]["context_window"] == 16_384


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True], ids=["empty", "restarted"])
async def test_empty_or_restarted_attempt_keeps_reported_usage_and_links_saved_step(
    tmp_path: Path, recovery_waits: list[float], restarted: bool
) -> None:
    adapter = StubAdapter(
        [],
        stream_responses=[
            [
                {"type": "usage", "input_tokens": 20, "output_tokens": 4},
                NetworkError("retry this attempt")
                if restarted
                else {"type": "finish", "reason": "stop"},
            ],
            [
                {"type": "content_delta", "text": "Recovered"},
                {"type": "usage", "input_tokens": 30},
                {"type": "finish", "reason": "stop"},
            ],
        ],
    )
    runtime = _runtime(tmp_path, adapter)
    recorder = runtime.usage_recorder = RecordingUsageRecorder()

    answer = await build_chat_loop(runtime).send("coder", "Work", session_id="session-one")

    failed, completed = recorder.calls
    assert failed["status"] == "failed"
    assert failed["failure_class"] == ("network" if restarted else "incomplete")
    assert failed["usage"] == {
        "input_tokens": 20,
        "output_tokens": 4,
        "usage_call_id": failed["id"],
    }
    assert completed["status"] == "completed"
    assert completed["usage"]["input_tokens"] == 30
    assert completed["usage"]["output_tokens_estimated"] is True
    assert completed["usage"]["cost"]["source"] == "unknown"
    assert (completed["model"], completed["session_id"], completed["run_id"]) == (
        "openai/gpt-4.1",
        "session-one",
        last_run(runtime).id,
    )
    # The Run's Session generation and the serving Connection are recorded with
    # every attempt, without a lookup.
    address = session_address("coder", "session-one")
    generation = runtime.chat_sessions.list_history_versions([address])[address][0]
    assert failed["session_generation_id"] == completed["session_generation_id"] == generation
    assert failed["connection_id"] == completed["connection_id"] == "openai:api-key"
    assert failed["chat_origin"] == completed["chat_origin"] == "user"
    # Only the saved step's measured input teaches the input estimate calibration.
    assert [
        (model.split("::")[0], measured) for model, measured, _ in recorder.input_estimates
    ] == [("openai/gpt-4.1", 30)]
    # Only the saved step links to its usage record.
    assert answer.usage is not None
    assert answer.usage["usage_call_id"] == completed["id"]
    assert _saved_answer(runtime).usage["usage_call_id"] == completed["id"]
    assert [message.role for message in history(runtime)].count("assistant") == 1
    assert len(recovery_waits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("report", ["before-stop", "on-stop", "plain-on-stop", "failure-on-stop"])
async def test_cancel_before_visible_output_keeps_reported_counters(
    tmp_path: Path, report: str
) -> None:
    waiting = asyncio.Event()
    usage = {"input_tokens": 42, "reported_cost_usd": 0.02}
    plain = report in {"plain-on-stop", "failure-on-stop"}

    async def wait_for_stop() -> None:
        waiting.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.Event().wait()

    class UsageThenWaitAdapter(StubAdapter):
        @override
        async def stream(self, messages, **kwargs):
            if plain:
                raise ProviderStreamingUnsupportedError("no stream")
            if report == "before-stop":
                yield {"type": "usage", **usage}
                waiting.set()
                await asyncio.Event().wait()
            else:
                await wait_for_stop()
                yield {"type": "usage", **usage}
                yield {"type": "content_delta", "text": "Late answer"}

        @override
        async def send(self, messages, **kwargs):
            await wait_for_stop()
            if report == "failure-on-stop":
                failure = NetworkError("cancelled transport")
                failure.failure_usage = usage
                raise failure
            return {"content": "Late answer", "usage": usage}

    runtime = _runtime(tmp_path, UsageThenWaitAdapter([]))
    runtime.chat_sessions.create("coder", session_id="session-one")
    recorder = runtime.usage_recorder = RecordingUsageRecorder()
    run = await build_chat_loop(runtime).start_run("coder", "Work", session_id="session-one")
    await waiting.wait()
    run.request_cancel()
    with pytest.raises(RunCancelledError):
        await run.wait()

    *refused, call = recorder.calls
    assert [row["status"] for row in refused] == (["failed"] if plain else [])
    assert call["status"] == "cancelled"
    assert call["usage"] == {**usage, "usage_call_id": call["id"]}
    assert all(message.role != "assistant" for message in history(runtime))


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_projection", [False, True])
async def test_fatal_request_without_counters_records_unknown_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_projection: bool
) -> None:
    error = ProviderError("not available", retryable=False)
    adapter = StubAdapter([error])
    runtime = _runtime(tmp_path, adapter)
    recorder = runtime.usage_recorder = RecordingUsageRecorder()
    if fail_projection:
        monkeypatch.setattr(
            "core.chat.wire_shaping.ModelFacingHistory.project", Mock(side_effect=error)
        )

    with pytest.raises(ProviderError):
        await build_chat_loop(runtime).send("coder", "Work", session_id="session-one")

    [call] = recorder.calls
    assert call["status"] == "failed"
    assert call["failure_class"] == "provider"
    assert call["usage"] == {"usage_call_id": call["id"]}
    assert bool(adapter.stream_requests or adapter.requests) is not fail_projection


@pytest.mark.asyncio
async def test_failed_plain_fallback_records_its_own_charge_once(tmp_path: Path) -> None:
    failed = ProviderError("Failed after accepting the request")
    failed.failure_usage = {"input_tokens": 18, "reported_cost_usd": 0.02}
    adapter = StubAdapter(
        [failed], stream_responses=[ProviderStreamingUnsupportedError("no stream")]
    )
    runtime = _runtime(tmp_path, adapter)
    recorder = runtime.usage_recorder = RecordingUsageRecorder()
    with pytest.raises(ProviderError, match="Failed after accepting"):
        await build_chat_loop(runtime).send("coder", "Work", session_id="session-one")
    refused, charged = recorder.calls
    assert "reported_cost_usd" not in refused["usage"]
    assert charged["status"] == "failed"
    assert charged["usage"] == {**failed.failure_usage, "usage_call_id": charged["id"]}


@pytest.mark.asyncio
async def test_local_response_preparation_failure_keeps_the_provider_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path, _adapter("Visible answer", {"input_tokens": 42}))
    recorder = runtime.usage_recorder = UsageRecorder(tmp_path / "model-usage.db")

    def broken_pricing(_model: str) -> None:
        raise RuntimeError("local pricing failed")

    monkeypatch.setattr(runtime.models, "pricing_for", broken_pricing)
    try:
        with pytest.raises(RuntimeError, match="local pricing failed"):
            await build_chat_loop(runtime).send("coder", "Work", session_id="session-one")
        revision, (record,) = read_ledger(recorder)
        assert revision == 2
        assert record.status == "completed"
        assert record.usage["input_tokens"] == 42
        assert "output_tokens" not in record.usage
    finally:
        recorder.close()


@pytest.mark.asyncio
async def test_cancel_during_usage_persistence_keeps_visible_answer(tmp_path: Path) -> None:
    saving = asyncio.Event()
    release = asyncio.Event()

    class WaitingUsageRecorder(RecordingUsageRecorder):
        @override
        async def finish(
            self,
            call_id,
            usage=None,
            *,
            status="completed",
            failure=None,
            input_estimate=None,
            cache_probe=None,
        ):
            saving.set()
            await release.wait()
            return await super().finish(
                call_id,
                usage,
                status=status,
                failure=failure,
                input_estimate=input_estimate,
                cache_probe=cache_probe,
            )

    runtime = _runtime(
        tmp_path, _adapter("Visible answer", {"input_tokens": 42, "output_tokens": 5})
    )
    runtime.chat_sessions.create("coder", session_id="session-one")
    recorder = runtime.usage_recorder = WaitingUsageRecorder()
    run = await build_chat_loop(runtime).start_run("coder", "Work", session_id="session-one")
    await saving.wait()
    run.request_cancel()
    release.set()
    with pytest.raises(RunCancelledError):
        await run.wait()

    saved = _saved_answer(runtime)
    assert saved.content == "Visible answer"
    assert saved.usage["usage_call_id"] == recorder.calls[0]["id"]
