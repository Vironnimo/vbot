"""Automatic and user-requested Compaction at the boundaries of a running Agentic Run."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, cast, override

import pytest

from core.chat import ChatMessage
from core.chat.messages import COMPACTION_CHECKPOINT_GUIDANCE
from core.chat.usage import aggregate_session_usage
from core.compaction import MIN_AUTO_COMPACTION_RECLAIM_TOKENS, CompactionService
from core.compaction.compaction import (
    COMPACTION_CONTINUATION_REFERENCE_PREFIX,
    COMPACTION_SUMMARY_END_MARKER,
)
from core.runs import COMPACTION_ABORTED_EVENT, COMPACTION_COMPLETED_EVENT, COMPACTION_STARTED_EVENT
from core.tools import ToolRegistry, tool_success
from core.utils.tokens import estimate_request_input_tokens
from tests.core.chat.chat_loop_compaction_test_support import (
    WAIT_SECONDS,
    JsonObject,
    RecordingCompactionAdapter,
    auto_compact,
    compaction_runtime,
    real_compaction_runtime,
    seed_tail,
    word_count_tools,
)
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubCompactionService,
    build_chat_loop,
    persisted_roles,
)


class _RecordingCompactionService(StubCompactionService):
    """Compact at every boundary and record the Session history each attempt received."""

    def __init__(self) -> None:
        super().__init__(should_auto=True)
        self.compacted_contents: list[list[Any]] = []

    @override
    async def compact(self, messages: list[ChatMessage], **_kwargs: Any) -> ChatMessage:
        self.compacted_contents.append([message.content for message in messages])
        return ChatMessage.compaction_checkpoint(
            summary=f"SUMMARY {len(self.compacted_contents)}",
            projection=[],
            compacted_token_count=10,
        )


class _AffinityAdapter(StubAdapter):
    @override
    def request_context_kwargs(self, **context: Any) -> JsonObject:
        return {"_test_context": context}


def _probe_tools() -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(
        "probe",
        "Return a fixed value.",
        {"type": "object"},
        lambda _context, _arguments: tool_success({"value": 1}),
    )
    return tools


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reservation", "input_limit", "input_tokens", "window", "capacity", "reason"),
    [
        pytest.param(0, None, 90_000, 100_000, 100_000, "context_ratio", id="context-ratio"),
        # Measured input carries no estimation margin: the thinking budget's
        # room alone (200,000 - 32,769) decides.
        pytest.param(
            32_769, None, 167_232, 200_000, 200_000, "output_reservation", id="output-reservation"
        ),
        # A Provider-reported input limit below the window is the Context capacity.
        pytest.param(0, 128_000, 128_001, 200_000, 128_000, "input_limit", id="input-limit"),
    ],
)
async def test_automatic_compaction_commits_a_checkpoint_and_rebuilds_the_request(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    reservation: int,
    input_limit: int | None,
    input_tokens: int,
    window: int,
    capacity: int,
    reason: str,
) -> None:
    # Exact before/after assertions must not race the tokenizer's cold load.
    monkeypatch.setattr("core.utils.tokens._load_estimation_encoding", lambda: None)
    runtime = compaction_runtime(tmp_path, context_window=window)
    monkeypatch.setattr(runtime.adapter, "minimum_output_tokens", lambda *_args: reservation)
    monkeypatch.setattr(runtime.adapter, "input_token_limit", lambda _model_id: input_limit)
    agent = runtime.agents.get("coder")
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    checkpoint = seed_tail(session)
    service = StubCompactionService(should_auto=reason == "context_ratio", checkpoint=checkpoint)
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    caplog.set_level(logging.INFO, logger="vbot.compaction.coordination")
    probe = await auto_compact(loop, agent, session, usage={"input_tokens": input_tokens})

    # One INFO line reports the committed Compaction; per-step detail stays at DEBUG.
    [completed] = [
        record.getMessage()
        for record in caplog.records
        if record.name == "vbot.compaction.coordination" and record.levelno >= logging.INFO
    ]
    fields = (
        "session=session-one",
        "trigger=auto",
        f"reason={reason}",
        f"input_tokens={input_tokens}",
    )
    assert all(field in completed for field in fields)
    assert all(key in completed for key in ("tokens_after=", "carried_notes=0", "duration_ms="))
    assert persisted_roles(session.load()) == ["user", "assistant", "compaction_checkpoint"]
    [call] = service.compact_calls
    assert call["summary_model_id"] == "gpt-5.2"
    assert call["summary_adapter"] is runtime.adapter
    assert call["request_messages"] == probe.request
    assert call["minimum_reclaim_tokens"] == MIN_AUTO_COMPACTION_RECLAIM_TOKENS

    # The rebuilt request is the summary reminder followed by the native Tail.
    assert [message["role"] for message in probe.rebuilt] == ["system", "user", "user", "assistant"]
    reminder = probe.rebuilt[1]["content"]
    assert reminder.startswith("<system-reminder>\n") and reminder.endswith("\n</system-reminder>")
    assert "Compacted tail context." in reminder
    assert [message["content"] for message in probe.rebuilt[2:]] == ["Tail user", "Tail assistant"]

    # The after-count estimates the rebuilt request with the Agent's Tool definitions.
    tokens_after, _ = estimate_request_input_tokens(
        probe.rebuilt, runtime.system_prompts.provider_tool_definitions(agent)
    )
    lifecycle = [
        event
        for event in probe.run.events
        if event.type in {COMPACTION_STARTED_EVENT, COMPACTION_COMPLETED_EVENT}
    ]
    assert [event.type for event in lifecycle] == [
        COMPACTION_STARTED_EVENT,
        COMPACTION_COMPLETED_EVENT,
    ]
    assert lifecycle[0].payload == {
        "context_tokens_before": input_tokens,
        "context_usage": {
            "tokens": input_tokens,
            "estimated": False,
            "provider_input_tokens": input_tokens,
            "context_window": capacity,
        },
    }
    assert service.should_auto_calls == [(input_tokens, capacity, 0.8)]
    assert lifecycle[1].payload["checkpoint"] == 1
    assert lifecycle[1].payload["checkpoint_id"] == checkpoint.id
    assert lifecycle[1].payload["context_tokens_before"] == input_tokens
    assert lifecycle[1].payload["context_tokens_after"] == tokens_after
    assert lifecycle[1].payload["context_usage"] == {"tokens": tokens_after, "estimated": True}
    usage = dict(session.load()[-1].usage or {})
    duration_ms = usage.pop("compaction_duration_ms")
    assert usage == {
        "compacted_token_count": 42,
        "context_tokens_before": input_tokens,
        "context_tokens_after": tokens_after,
        # The factor newer messages are estimated with (no calibration here).
        "context_estimation": {"factor": 1.0},
    }
    assert isinstance(duration_ms, int) and duration_ms >= 0
    assert lifecycle[1].payload["duration_ms"] == duration_ms
    assert lifecycle[1].payload["message"]["usage"]["compaction_duration_ms"] == duration_ms


@pytest.mark.asyncio
async def test_automatic_compaction_boundaries_never_reload_complete_history(
    tmp_path: Path,
) -> None:
    adapter = _AffinityAdapter(
        [
            {"content": None, "tool_calls": [{"id": "call-one", "name": "probe", "arguments": {}}]},
            {"content": "done", "tool_calls": None},
        ]
    )
    runtime = compaction_runtime(
        tmp_path, adapter=adapter, tools=_probe_tools(), context_window=1_000_000
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    previous = ChatMessage.compaction_checkpoint(
        summary="Earlier checkpoint",
        projection=[],
        compacted_token_count=100,
        context_tokens_before=200,
        context_tokens_after=100,
    )
    session.append_many(
        [
            ChatMessage.user("Earlier context"),
            ChatMessage.assistant(
                model="openai/gpt-5.2", content="Old answer", usage={"input_tokens": 1234}
            ),
            # Reused public ids still count as two checkpoints in append order.
            previous,
            previous,
        ]
    )
    service = _RecordingCompactionService()
    store = runtime.chat_sessions._store
    reads = store.run_history
    snapshot_reads: list[Any] = []

    def recording_run_history(address: Any, generation: Any, *, full: bool = False) -> Any:
        assert not full
        snapshot_reads.append(address)
        return reads(address, generation, full=full)

    store.run_history = recording_run_history
    affinity_before = runtime.chat_sessions.prompt_cache_affinity_id(session.address)

    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    run = await loop.start_run("coder", "Go", session_id=session.id)
    await run.wait()

    # Each needed Model request compacted, yet only the Run-start snapshot
    # read history. The final answer triggers no further work.
    assert len(service.compacted_contents) == 2
    assert snapshot_reads == [session.address]
    manual = await loop.start_compaction_run("coder", session.id)
    await manual.wait()
    assert snapshot_reads == [session.address, session.address]
    assert service.compacted_contents[0].count(previous.content) == 1
    assert previous.content not in service.compacted_contents[-1]
    assert manual.terminal_payload_extras["session_usage"] == aggregate_session_usage(
        session.load()
    )
    # All three checkpoints follow the two already in History, including
    # the one outside the Run snapshot. Guidance and live events must agree.
    completed = [
        event.payload
        for attempt in (run, manual)
        for event in await runtime.timelines.events(attempt)
        if event.type == COMPACTION_COMPLETED_EVENT
    ]
    assert [event["checkpoint"] for event in completed] == [3, 4, 5]
    for event in completed:
        guidance = COMPACTION_CHECKPOINT_GUIDANCE.format(ordinal=event["checkpoint"])
        assert guidance in event["message"]["projection"][0]["content"]
    # Every request carries the Session's one prompt-cache affinity across checkpoints.
    affinities = [
        affinity_before,
        *(
            request["kwargs"]["_test_context"]["prompt_cache_affinity_id"]
            for request in adapter.requests
        ),
        runtime.chat_sessions.prompt_cache_affinity_id(session.address),
    ]
    assert len(set(affinities)) == 1


@pytest.mark.asyncio
async def test_edit_run_compacts_only_its_edited_lineage(tmp_path: Path) -> None:
    runtime = compaction_runtime(
        tmp_path, adapter=StubAdapter([{"content": "new answer"}]), context_window=1_000_000
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    original = ChatMessage.user("old request")
    session.append_many(
        [
            original,
            ChatMessage.assistant(model="openai/gpt-5.2", content="old answer"),
            ChatMessage.compaction_checkpoint(
                summary="Superseded", projection=[], compacted_token_count=123
            ),
            ChatMessage.user("later request"),
        ]
    )
    service = _RecordingCompactionService()
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    run = await loop.edit_run(
        "coder", "edited request", session_id="session-one", message_id=original.id
    )
    await run.wait()

    # The pre-request boundary sees the edited lineage, never the replaced tail.
    assert service.compacted_contents[0] == ["edited request"]
    assert persisted_roles(session.load_active())[:3] == [
        "user",
        "compaction_checkpoint",
        "assistant",
    ]


@pytest.mark.asyncio
async def test_real_compaction_repeats_between_complete_tool_iterations(tmp_path: Path) -> None:
    first_payload = "FIRST_TOOL_PAYLOAD " + ("alpha " * 8_000)
    second_payload = "SECOND_TOOL_PAYLOAD " + ("beta " * 8_000)
    usage = {"input_tokens": 50_000, "output_tokens": 10}
    adapter = RecordingCompactionAdapter(
        [
            {
                "content": None,
                "usage": usage,
                "tool_calls": [
                    {"id": "call-one", "name": "word_count", "arguments": {"text": first_payload}}
                ],
            },
            {
                "content": None,
                "usage": usage,
                "tool_calls": [
                    {"id": "call-two", "name": "word_count", "arguments": {"text": second_payload}}
                ],
            },
            {"content": "AUTO_DONE", "usage": usage, "tool_calls": None},
        ],
        summaries=["SUMMARY ONE", "SUMMARY TWO"],
    )
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        {
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 40_000},
            "strategy": {"type": "summary_tail", "tail_tokens": 1, "summary_model": None},
        },
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["word_count"]),
        tools=word_count_tools(),
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("OLD_CONTEXT_MARKER " + ("old context " * 5_000)))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="old answer " * 5_000))

    assistant = await build_chat_loop(runtime, compaction_service=CompactionService()).send(
        "coder", "CURRENT_USER_MARKER: continue the agreed work", session_id=session.id
    )

    persisted = session.load()
    checkpoints = [message for message in persisted if message.role == "compaction_checkpoint"]
    assert assistant.content == "AUTO_DONE"
    assert adapter.events == ["agent", "compaction"] * 2 + ["agent"]
    assert runtime.storage.prompt_fragment_reads == ["compaction.md"] * 2
    assert persisted_roles(persisted)[-7:] == [
        *("assistant", "tool", "compaction_checkpoint") * 2,
        "assistant",
    ]
    for ordinal, checkpoint in enumerate(checkpoints, start=1):
        projection = checkpoint.projection
        assert projection is not None
        [summary] = [
            str(message.get("content") or "")
            for message in projection
            if COMPACTION_SUMMARY_END_MARKER in str(message.get("content") or "")
        ]
        assert summary.endswith(COMPACTION_SUMMARY_END_MARKER)
        assert summary.index(
            COMPACTION_CHECKPOINT_GUIDANCE.format(ordinal=ordinal)
        ) < summary.index(COMPACTION_SUMMARY_END_MARKER)
        # Tool Results always stay directly behind the Assistant step that called them.
        for index, message in enumerate(projection):
            if message["role"] == "tool":
                carrier = projection[index - 1]
                assert carrier["role"] == "assistant"
                assert message["tool_call_id"] in {call["id"] for call in carrier["tool_calls"]}

    compaction_requests = [json.dumps(call["messages"]) for call in adapter.stream_requests]
    assert all("<retained_tail>" not in request for request in compaction_requests)
    assert "CURRENT_USER_MARKER" in compaction_requests[0]
    assert "FIRST_TOOL_PAYLOAD" not in compaction_requests[0]
    assert "FIRST_TOOL_PAYLOAD" in compaction_requests[1]
    assert "SECOND_TOOL_PAYLOAD" not in compaction_requests[1]
    third_agent_request = adapter.requests[2]["messages"]
    assert "CURRENT_USER_MARKER" in json.dumps(third_agent_request)
    assert "SECOND_TOOL_PAYLOAD" in json.dumps(third_agent_request)
    assert [message["role"] for message in third_agent_request][-3:] == [
        "user",
        "assistant",
        "tool",
    ]
    final_projection = json.dumps(checkpoints[-1].projection)
    assert "SUMMARY TWO" in final_projection
    assert "SUMMARY ONE" not in final_projection


_CONTINUATION_POLICY: JsonObject = {
    "enabled": True,
    "trigger": {"type": "input_tokens", "tokens": 1},
    "strategy": {"type": "continuation"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["summary_tail", "continuation"])
async def test_automatic_compaction_waits_for_the_next_runs_request(
    tmp_path: Path, strategy: str
) -> None:
    adapter = RecordingCompactionAdapter(
        [
            {"content": "".join(f"LONG_FINAL {index}\n" for index in range(8_000))},
            {"content": "NEXT_ANSWER"},
        ],
        summaries=["SUMMARY"],
    )
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        {
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 10_000},
            "strategy": {
                "type": strategy,
                **({"tail_tokens": 1} if strategy == "summary_tail" else {}),
            },
        },
    )
    session = runtime.chat_sessions.create("coder", session_id="one")
    loop = build_chat_loop(runtime, compaction_service=CompactionService())

    first = await loop.start_run("coder", "First", session_id=session.id)
    await first.wait()

    assert adapter.events == ["agent"]
    assert not any(message.role == "compaction_checkpoint" for message in session.load())
    assert first.terminal_payload_extras["context_usage"]["tokens"] > 10_000

    second = await loop.start_run("coder", "Continue", session_id=session.id)
    assert (await second.wait()).content == "NEXT_ANSWER"

    assert adapter.events == ["agent", "compaction", "agent"]
    assert persisted_roles(session.load()) == [
        "user",
        "assistant",
        "user",
        "compaction_checkpoint",
        "assistant",
    ]
    checkpoint = next(
        message for message in session.load() if message.role == "compaction_checkpoint"
    )
    assert checkpoint.run_id == second.id


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["summary_tail", "continuation"])
@pytest.mark.parametrize("tool_step", [False, True], ids=["after-answer", "after-tools"])
async def test_automatic_compaction_counts_delivered_steering_before_the_next_request(
    tmp_path: Path, strategy: str, tool_step: bool
) -> None:
    steering = "STEER_MARKER " + "new " * 7_000

    class SteeringAdapter(RecordingCompactionAdapter):
        @override
        async def stream(self, messages: list[JsonObject], *, model_id: str, **kwargs: Any) -> Any:
            async for delta in super().stream(messages, model_id=model_id, **kwargs):
                if self.events[-1] == "compaction" and delta["type"] == "content_delta":
                    await loop.queue_run(
                        "coder", "During Compaction", session_id="one", steering=True
                    )
                yield delta

        @override
        async def send(
            self, messages: list[JsonObject], *, model_id: str, **kwargs: Any
        ) -> JsonObject:
            if not self.requests:
                item = await loop.queue_run("coder", steering, session_id="one")
                runtime.chat_run_manager.steer_queued("coder", "one", item.item_id, project_id=None)
            return await super().send(messages, model_id=model_id, **kwargs)

    adapter = SteeringAdapter(
        [
            {
                "content": "First answer",
                "tool_calls": [{"id": "probe", "name": "probe", "arguments": {}}]
                if tool_step
                else None,
            },
            {"content": "STEER_DONE"},
        ],
        summaries=["SUMMARY_WITH_STEERING"],
    )
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        {
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 8_000},
            "strategy": {
                "type": strategy,
                **({"tail_tokens": 1} if strategy == "summary_tail" else {}),
            },
        },
        tools=_probe_tools(),
    )
    session = runtime.chat_sessions.create("coder", session_id="one")
    session.append(ChatMessage.user("old " * 6_000))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="Old answer"))
    loop = build_chat_loop(runtime, compaction_service=CompactionService())

    run = await loop.start_run("coder", "Start", session_id=session.id)
    assert (await run.wait()).content == "STEER_DONE"

    assert adapter.events == ["agent", "compaction", "agent"]
    assert run.iteration_count == 2
    history = session.load()
    checkpoint = next(message for message in history if message.role == "compaction_checkpoint")
    steered = next(message for message in history if message.content == steering)
    assert steered.run_id == checkpoint.run_id == run.id
    assert history.index(steered) < history.index(checkpoint)
    # A second Steer while the summary streams leaves it untouched and reaches
    # the very next Agent request, after the checkpoint, in the same Run.
    late = [message for message in history if message.content == "During Compaction"]
    assert len(late) == 1 and late[0].run_id == run.id
    assert history.index(checkpoint) < history.index(late[0])
    assert "During Compaction" not in json.dumps(adapter.stream_requests[0]["messages"])
    assert [m["content"] for m in adapter.requests[1]["messages"]].count("During Compaction") == 1
    if tool_step:
        assert next(
            i for i, message in enumerate(history) if message.role == "tool"
        ) < history.index(steered)
    if strategy == "summary_tail":
        assert steering in json.dumps(adapter.requests[1]["messages"])
    else:
        assert steering in json.dumps(adapter.stream_requests[0]["messages"])


@pytest.mark.asyncio
async def test_continuation_compacts_before_first_request_and_after_complete_tool_results(
    tmp_path: Path,
) -> None:
    current_user = "CURRENT_CONTINUATION_USER " + ("current work " * 5_000)
    usage = {"input_tokens": 50_000, "output_tokens": 10}
    adapter = RecordingCompactionAdapter(
        [
            {
                "content": None,
                "usage": usage,
                "tool_calls": [
                    {
                        "id": "call-one",
                        "name": "word_count",
                        "arguments": {"text": "alpha beta " * 5_000},
                    }
                ],
            },
            {
                "content": None,
                "usage": usage,
                "tool_calls": [
                    {"id": "call-two", "name": "word_count", "arguments": {"text": "small"}}
                ],
            },
            {"content": "CONTINUATION_DONE", "usage": usage, "tool_calls": None},
        ],
        summaries=["PREFLIGHT CHECKPOINT", "TOOL CHECKPOINT"],
    )
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        _CONTINUATION_POLICY,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["word_count"]),
        tools=word_count_tools(),
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("OLD CONTEXT " + ("old work " * 5_000)))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="old answer " * 5_000))

    assistant = await build_chat_loop(runtime, compaction_service=CompactionService()).send(
        "coder", current_user, session_id=session.id
    )

    # No final-response check: no work remains in the Run to continue from it.
    assert assistant.content == "CONTINUATION_DONE"
    # The first large Tool batch stays native until the second step consumes it.
    assert adapter.events == ["compaction", "agent", "agent", "compaction", "agent"]
    assert runtime.storage.prompt_fragment_reads == ["compaction-continuation.md"] * 2
    assert current_user in json.dumps(adapter.stream_requests[0]["messages"])
    second_compaction_roles = [
        message["role"] for message in adapter.stream_requests[1]["messages"]
    ]
    assert second_compaction_roles[-3:] == ["assistant", "tool", "user"]
    assert [
        message.content for message in session.load() if message.role == "compaction_checkpoint"
    ] == [
        (
            f"{COMPACTION_CONTINUATION_REFERENCE_PREFIX}\n"
            f"PREFLIGHT CHECKPOINT\n{COMPACTION_SUMMARY_END_MARKER}"
        ),
        (
            f"{COMPACTION_CONTINUATION_REFERENCE_PREFIX}\n"
            f"TOOL CHECKPOINT\n{COMPACTION_SUMMARY_END_MARKER}"
        ),
    ]


@pytest.mark.asyncio
async def test_continuation_skips_model_call_without_reclaimable_new_context(
    tmp_path: Path,
) -> None:
    # Fixed overhead keeps the request above the trigger after a Continuation
    # checkpoint. A small Tool batch cannot reclaim the minimum, so the next
    # boundary must not pay for a Continuation call the reclaim floor discards.
    usage = {"input_tokens": 50_000, "output_tokens": 10}
    adapter = RecordingCompactionAdapter(
        [
            {
                "content": None,
                "usage": usage,
                "tool_calls": [
                    {"id": "call-one", "name": "word_count", "arguments": {"text": "a b"}}
                ],
            },
            {"content": "CONTINUATION_DONE", "usage": usage, "tool_calls": None},
        ],
        summaries=["PREFLIGHT CHECKPOINT", "UNEXPECTED CHECKPOINT"],
    )
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        _CONTINUATION_POLICY,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["word_count"]),
        tools=word_count_tools(),
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("OLD CONTEXT " + ("old work " * 5_000)))

    assistant = await build_chat_loop(runtime, compaction_service=CompactionService()).send(
        "coder", "Count the words", session_id=session.id
    )

    assert assistant.content == "CONTINUATION_DONE"
    assert adapter.events == ["compaction", "agent", "agent"]
    assert [
        message.content for message in session.load() if message.role == "compaction_checkpoint"
    ] == [
        (
            f"{COMPACTION_CONTINUATION_REFERENCE_PREFIX}\n"
            f"PREFLIGHT CHECKPOINT\n{COMPACTION_SUMMARY_END_MARKER}"
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True], ids=["completed", "failed"])
async def test_user_compaction_waits_for_tool_result_and_continues_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: bool
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(_context: Any, _arguments: Any) -> Any:
        started.set()
        await release.wait()
        return tool_success({"done": True})

    tools = ToolRegistry()
    tools.register(
        "wait_test",
        "Test sentinel",
        {"type": "object", "properties": {}, "additionalProperties": False},
        handler,
    )
    runtime = compaction_runtime(
        tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["wait_test"]),
        adapter=StubAdapter(
            [
                {
                    "content": None,
                    "tool_calls": [{"id": "call-one", "name": "wait_test", "arguments": {}}],
                },
                {"content": "finished", "tool_calls": None},
            ]
        ),
        tools=tools,
        settings={"auto": False, "threshold": 0.99},
        context_window=1_000_000,
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Earlier context"))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="Earlier answer"))
    service = StubCompactionService(
        should_auto=False,
        checkpoint=ChatMessage.compaction_checkpoint(
            summary="SUMMARY_SENTINEL", projection=[], compacted_token_count=8000
        ),
        compact_error=RuntimeError("test failure") if failure else None,
    )
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    caplog.set_level(logging.INFO, logger="vbot.compaction.coordination")

    run = await loop.start_run("coder", "Continue", session_id=session.id)
    await asyncio.wait_for(started.wait(), WAIT_SECONDS)
    # Requests coalesce while pending and wait for the complete Tool batch.
    assert run.request_compaction()
    assert run.request_compaction()
    assert run.compaction_state == "pending"
    assert service.compact_calls == []
    release.set()
    result = await asyncio.wait_for(run.wait(), WAIT_SECONDS)

    assert result.content == "finished"
    [call] = service.compact_calls
    assert call["message_roles"][-2:] == ["assistant", "tool"]
    assert call["minimum_reclaim_tokens"] == MIN_AUTO_COMPACTION_RECLAIM_TOKENS
    # The one outcome line labels the user request as manual, never as automatic.
    [outcome] = [
        record.getMessage()
        for record in caplog.records
        if record.name == "vbot.compaction.coordination" and record.levelno >= logging.INFO
    ]
    assert "trigger=manual" in outcome
    roles = persisted_roles(session.load())
    events = await runtime.timelines.events(run)
    controls = [
        event.payload["compaction"] for event in events if event.type == "run_controls_changed"
    ]
    assert controls[-2:] == ["idle", "unavailable"]
    event_types = {event.type for event in events}
    if failure:
        assert "compaction_checkpoint" not in roles
        assert COMPACTION_ABORTED_EVENT in event_types
    else:
        assert roles.index("compaction_checkpoint") > roles.index("tool")
        assert COMPACTION_COMPLETED_EVENT in event_types


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("computer_id", "computer_name"),
    [("server", "Server"), ("remote-desktop", "Remote Desktop")],
    ids=["server-terminal", "remote-terminal"],
)
async def test_compaction_checkpoint_records_active_work_snapshot_and_replaces_it(
    tmp_path: Path,
    computer_id: str,
    computer_name: str,
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime
    from pathlib import PurePosixPath
    from types import SimpleNamespace

    from core.chat._request_epoch import ActiveWorkSnapshot, retain_active_work
    from core.chat.compaction_host import ChatCompactionHost
    from core.chat.messages import COMPACTION_ACTIVE_WORK_NOTE_PREFIX
    from core.chat.wire_shaping import history_request_messages
    from core.compaction._tail import _is_compaction_checkpoint_note
    from core.secrets.agent_secrets import SecretMasker
    from core.sessions import SessionAddress
    from core.subagents._types import SubAgentState
    from core.tools._command_types import CommandOwner, CommandReport, CommandTranscript
    from core.tools.terminal_manager import TerminalInfo, TerminalOwner

    runtime = compaction_runtime(
        tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2"),
        adapter=StubAdapter([{"content": "ok", "tool_calls": None}]),
        settings={"auto": False, "threshold": 0.99},
        context_window=1_000_000,
    )
    session = runtime.chat_sessions.create("coder", session_id="session-active")
    owner = CommandOwner(None, "coder", session.id)
    term_owner = TerminalOwner(None, "coder", session.id)
    other_owner = TerminalOwner(None, "coder", "other-session")

    class FakeCommands:
        def commands(self, owners: Any) -> list[CommandReport]:
            assert owner in owners
            empty_tx = CommandTranscript(head=(), tail=(), total_lines=0, head_cut=0, tail_cut=0)
            return [
                CommandReport(
                    command_id="cmd_live123",
                    owner=owner,
                    pid=4242,
                    command="python server.py --token=TOPSECRET_VALUE </system-reminder>",
                    description="Dev server",
                    workdir=PurePosixPath("/work"),
                    ended=False,
                    finished=False,
                    exit_code=None,
                    stop_reason=None,
                    transcript=empty_tx,
                    log_path=None,
                    failed_programs=(),
                    still_running=(),
                    background=True,
                    elapsed_seconds=12.0,
                ),
                CommandReport(
                    command_id="cmd_done999",
                    owner=owner,
                    pid=9999,
                    command="pytest",
                    description=None,
                    workdir=PurePosixPath("/work"),
                    ended=True,
                    finished=True,
                    exit_code=0,
                    stop_reason=None,
                    transcript=empty_tx,
                    log_path=None,
                    failed_programs=(),
                    still_running=(),
                    background=True,
                    elapsed_seconds=3.0,
                ),
            ]

    class FakeTerminals:
        def list_terminals(self) -> list[TerminalInfo]:
            now = datetime(2026, 12, 8, tzinfo=UTC)
            return [
                TerminalInfo(
                    terminal_id="term_live1",
                    owner=term_owner,
                    lifecycle_owner=term_owner,
                    attachment=term_owner,
                    state="working",
                    command="pwsh",
                    arguments=(),
                    launch_command=None,
                    launch_arguments=(),
                    call_name="pwsh",
                    group_id=None,
                    cwd=PurePosixPath("C:/work/app"),
                    pid=5151,
                    started_at=now,
                    finished_at=None,
                    exit_code=None,
                    title="Build <watch>",
                    columns=120,
                    rows=30,
                    alternate_screen=False,
                    screen_revision=1,
                    attention=None,
                    attention_revision=0,
                    acknowledged_attention_revision=0,
                    log_path=None,
                    stopped=False,
                    permission_scope=None,
                    shell=None,
                    computer_id=computer_id,
                    computer_name=computer_name,
                    computer_online=True,
                    launch_pending=False,
                    launch_note="",
                ),
                TerminalInfo(
                    terminal_id="term_exited",
                    owner=term_owner,
                    lifecycle_owner=term_owner,
                    attachment=term_owner,
                    state="exited",
                    command="pwsh",
                    arguments=(),
                    launch_command=None,
                    launch_arguments=(),
                    call_name="pwsh",
                    group_id=None,
                    cwd=PurePosixPath("C:/work/app"),
                    pid=5152,
                    started_at=now,
                    finished_at=now,
                    exit_code=0,
                    title="Done",
                    columns=120,
                    rows=30,
                    alternate_screen=False,
                    screen_revision=1,
                    attention=None,
                    attention_revision=0,
                    acknowledged_attention_revision=0,
                    log_path=None,
                    stopped=False,
                    permission_scope=None,
                    shell=None,
                    computer_online=True,
                    launch_pending=False,
                    launch_note="",
                ),
                TerminalInfo(
                    terminal_id="term_other",
                    owner=other_owner,
                    lifecycle_owner=other_owner,
                    attachment=other_owner,
                    state="ready",
                    command="pwsh",
                    arguments=(),
                    launch_command=None,
                    launch_arguments=(),
                    call_name="pwsh",
                    group_id=None,
                    cwd=PurePosixPath("C:/other"),
                    pid=5153,
                    started_at=now,
                    finished_at=None,
                    exit_code=None,
                    title="Other",
                    columns=120,
                    rows=30,
                    alternate_screen=False,
                    screen_revision=1,
                    attention=None,
                    attention_revision=0,
                    acknowledged_attention_revision=0,
                    log_path=None,
                    stopped=False,
                    permission_scope=None,
                    shell=None,
                    computer_online=True,
                    launch_pending=False,
                    launch_note="",
                ),
            ]

    async def fake_subagents(_address: SessionAddress) -> list[SubAgentState]:
        return [
            SubAgentState(
                id="sub_active1",
                title="Engine fixes",
                agent_id="coder",
                session=SessionAddress(None, "coder", "sub-1"),
                parent_id=None,
                status="working",
                last_tool="bash",
                activity_file=None,
                reply_target="parent",
                last_run_status=None,
                last_run_reason=None,
            ),
            SubAgentState(
                id="sub_idle2",
                title="Finished review",
                agent_id="coder",
                session=SessionAddress(None, "coder", "sub-2"),
                parent_id=None,
                status="idle",
                last_tool=None,
                activity_file=None,
                reply_target="parent",
                last_run_status="completed",
                last_run_reason=None,
            ),
        ]

    class FakeSecrets:
        def masker_for(self, _address: SessionAddress) -> SecretMasker:
            return SecretMasker({"TOPSECRET_VALUE": "{{secret:API_TOKEN}}"})

    loop = build_chat_loop(runtime, compaction_service=CompactionService())
    deps = replace(
        loop._dependencies,
        get_command_manager=lambda: cast(Any, FakeCommands()),
        get_terminal_manager=lambda: cast(Any, FakeTerminals()),
        list_subagents=fake_subagents,
        secrets=cast(Any, FakeSecrets()),
    )
    host = ChatCompactionHost(deps, loop._requests, CompactionService())
    summary_note = ChatMessage.note("[compaction-summary] Summary body")
    raw_cp = ChatMessage.compaction_checkpoint(
        summary="Summary body",
        projection=[summary_note],
        compacted_token_count=1000,
    )
    finalized = await host.finalize_checkpoint(
        raw_cp,
        [ChatMessage.user("Start server")],
        cast(Any, SimpleNamespace(address=session.address, run_id=None)),
        ordinal=1,
    )
    assert finalized.projection is not None
    active_notes = [
        ChatMessage.from_dict(entry)
        for entry in finalized.projection
        if entry.get("role") == "note"
        and str(entry.get("content") or "").startswith(COMPACTION_ACTIVE_WORK_NOTE_PREFIX)
    ]
    assert len(active_notes) == 1
    note = active_notes[0]
    assert _is_compaction_checkpoint_note(note)
    wire_msgs = history_request_messages([note])
    rendered = str(wire_msgs[0]["content"])
    assert COMPACTION_ACTIVE_WORK_NOTE_PREFIX not in rendered
    assert "sub_active1" in rendered and "sub_idle2" not in rendered
    assert "cmd_live123" in rendered and "cmd_done999" not in rendered
    assert (
        "term_live1" in rendered and "term_exited" not in rendered and "term_other" not in rendered
    )
    snapshot = json.loads(next(line for line in rendered.splitlines() if line.startswith("{")))
    [terminal] = snapshot["open_terminals"]
    assert terminal.get("computer") == (None if computer_id == "server" else computer_name)
    assert "TOPSECRET_VALUE" not in rendered
    assert (
        "</system-reminder>\n"
        not in rendered.split("<system-reminder>\n", 1)[1].rsplit("\n</system-reminder>", 1)[0]
    )
    # Empty snapshot emits no note.
    unchanged = retain_active_work(raw_cp, ActiveWorkSnapshot())
    assert unchanged.projection == raw_cp.projection
