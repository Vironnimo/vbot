"""Whether an automatic Compaction boundary compacts: Policy, trigger, window and deferral."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, cast, override

import pytest

from core.chat import ChatMessage, ToolCall, compaction_host
from core.compaction import CompactionService
from core.providers.adapter import resolve_request_input_budget
from core.providers.errors import ProviderContextOverflowError, ProviderError
from core.providers.providers import (
    GLOBAL_CONTEXT_WINDOW_FLOOR,
    LOCAL_CONTEXT_DEFAULT_CAP,
    RequestInput,
)
from core.runs import COMPACTION_ABORTED_EVENT, COMPACTION_STARTED_EVENT, Run
from core.sessions.history import _skill_context_note_content
from core.tools import tool_success
from core.utils.tokens import estimate_request_input_tokens
from tests.core.chat.chat_loop_compaction_test_support import (
    JsonObject,
    RecordingCompactionAdapter,
    auto_compact,
    boundary_context,
    compaction_runtime,
    real_compaction_runtime,
)
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubCompactionService,
    StubModels,
    build_chat_loop,
    build_request_messages,
)
from tests.core.chat.usage_recorder_support import RecordingUsageRecorder

_UNUSED_CHECKPOINT = ChatMessage.compaction_checkpoint(
    summary="unused", projection=[ChatMessage.user("unused")], compacted_token_count=1
)


class WireEstimateAdapter(StubAdapter):
    """Report fixed selected-wire request estimates in order, repeating the last one."""

    def __init__(self, *estimates: int) -> None:
        super().__init__([])
        self._estimates = list(estimates)

    @override
    def estimate_request_input_tokens(
        self,
        _messages: list[JsonObject],
        *,
        model_id: str,
        tools: list[JsonObject] | None = None,
    ) -> int:
        del model_id, tools
        return self._estimates.pop(0) if len(self._estimates) > 1 else self._estimates[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "session_policy", "service_kwargs", "reservation", "evaluated", "context_checks"),
    [
        ({"auto": False}, None, {"should_auto": True}, 0, False, 0),
        (
            {},
            {
                "enabled": False,
                "trigger": {"type": "context_ratio", "threshold": 0.8},
                "strategy": {"type": "summary_tail", "tail_tokens": 15_000},
            },
            {"should_auto": True},
            0,
            False,
            0,
        ),
        ({}, None, {"should_auto": False}, 0, True, 0),
        # Measured input that leaves exactly the thinking budget's room needs no
        # Compaction: the estimation margin applies to estimated input only.
        ({}, None, {"should_auto": False}, 10, True, 0),
        ({}, None, {"should_auto": True, "has_compactable_context": False}, 0, True, 1),
    ],
    ids=[
        "global-policy-disabled",
        "session-policy-disabled",
        "below-trigger",
        "measured-input-leaves-the-thinking-room",
        "no-new-context",
    ],
)
async def test_automatic_compaction_needs_an_enabled_policy_a_trigger_and_new_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: JsonObject,
    session_policy: JsonObject | None,
    service_kwargs: JsonObject,
    reservation: int,
    evaluated: bool,
    context_checks: int,
) -> None:
    runtime = compaction_runtime(tmp_path, settings=settings, context_window=100)
    monkeypatch.setattr(runtime.adapter, "minimum_output_tokens", lambda *_args: reservation)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Hi"))
    if session_policy is not None:
        runtime.chat_sessions.mutate_metadata(
            session.address,
            lambda metadata: metadata.__setitem__("compaction_policy", session_policy),
        )
    service = StubCompactionService(checkpoint=_UNUSED_CHECKPOINT, **service_kwargs)
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    probe = await auto_compact(
        loop, runtime.agents.get("coder"), session, usage={"input_tokens": 90}
    )

    assert probe.rebuilt == probe.request
    assert service.should_auto_calls == ([(90, 100, 0.8)] if evaluated else [])
    assert len(service.compactable_context_calls) == context_checks
    assert service.compact_calls == []


@pytest.mark.asyncio
async def test_a_policy_change_applies_to_the_runs_next_compaction_decision(
    tmp_path: Path,
) -> None:
    runtime = compaction_runtime(tmp_path)
    agent = runtime.agents.get("coder")
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Hi"))
    service = StubCompactionService(should_auto=False)
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    run = Run(run_id="run-1", agent_id=agent.id, session_id=session.id)
    request = await build_request_messages(loop, agent, session)
    context = await boundary_context(loop, run, session, request)

    async def decide() -> float | None:
        calls = len(service.should_auto_calls)
        await loop._compaction_runs.maybe_auto_compact_state(context, context.primary_target, None)
        return service.should_auto_calls[-1][2] if len(service.should_auto_calls) > calls else None

    assert await decide() == await decide() == 0.8
    # An unchanged Policy is not resolved again.
    assert runtime.storage.compaction_settings_loads == 1

    def session_policy(policy: JsonObject | None) -> None:
        runtime.chat_sessions.mutate_metadata(
            session.address,
            lambda metadata: (
                metadata.pop("compaction_policy", None)
                if policy is None
                else metadata.__setitem__("compaction_policy", policy)
            ),
        )

    disabled = {
        "enabled": False,
        "trigger": {"type": "context_ratio", "threshold": 0.8},
        "strategy": {"type": "summary_tail", "tail_tokens": 15_000},
    }
    session_policy(disabled)
    assert await decide() is None
    session_policy(None)
    runtime.storage.save_compaction_settings(
        {**disabled, "enabled": True, "trigger": {"type": "context_ratio", "threshold": 0.5}}
    )
    assert await decide() == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage", "expected_tokens"),
    [({"input_tokens": 20}, 20), (None, 95)],
    ids=["measured-in-this-run", "estimated-for-a-new-run"],
)
async def test_trigger_counts_this_runs_measurement_or_the_selected_wire_estimate(
    tmp_path: Path, usage: JsonObject | None, expected_tokens: int
) -> None:
    # A measurement from this Run anchors the trigger even when the selected wire
    # estimates more; a new Run never reuses an older step's measurement.
    runtime = compaction_runtime(tmp_path, adapter=WireEstimateAdapter(95), context_window=100)
    agent = runtime.agents.get("coder")
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append_many(
        [
            ChatMessage.user("Earlier"),
            ChatMessage.assistant(
                model=agent.model,
                content="earlier " * 128,
                usage={"input_tokens": 20, "output_tokens": 0},
            ),
            ChatMessage.user("Current"),
        ]
    )
    service = StubCompactionService(should_auto=False)

    probe = await auto_compact(
        build_chat_loop(runtime, compaction_service=cast(Any, service)),
        agent,
        session,
        usage=usage,
    )

    generic_tokens, _ = estimate_request_input_tokens(probe.request)
    assert generic_tokens > 95
    assert service.should_auto_calls == [(expected_tokens, 100, 0.8)]


@pytest.mark.asyncio
async def test_summary_tail_uses_the_measurement_when_the_wire_overestimates_the_prefix(
    tmp_path: Path,
) -> None:
    # The image-heavy prefix already fit the Provider. Counting it from
    # scratch would reject the summary before the Provider saw it.
    budgets: list[RequestInput] = []

    class Adapter(RecordingCompactionAdapter):
        @override
        def estimate_request_input_tokens(
            self,
            messages: list[JsonObject],
            *,
            model_id: str,
            tools: list[JsonObject] | None = None,
        ) -> int:
            costs = {"Images": 316_000, "Tail": 22_000}
            return sum(100 + costs.get(str(item.get("content")), 0) for item in messages)

        @override
        async def stream(self, messages: list[JsonObject], *, model_id: str, **kwargs: Any) -> Any:
            budgets.append(resolve_request_input_budget(model_id, -1))
            async for delta in super().stream(messages, model_id=model_id, **kwargs):
                yield delta

    adapter = Adapter([], summaries=["Earlier work"])
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        {
            "enabled": True,
            "trigger": {"type": "context_ratio", "threshold": 0.8},
            "strategy": {"type": "summary_tail", "tail_tokens": 15_000},
        },
        models=StubModels({("openai", "gpt-5.2"): 272_000}),
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append_many(
        [
            ChatMessage.user("Images"),
            ChatMessage.assistant(model="openai/gpt-5.2", content="Review"),
            ChatMessage.user("Tail"),
        ]
    )
    await auto_compact(
        build_chat_loop(runtime, compaction_service=CompactionService()),
        runtime.agents.get("coder"),
        session,
        usage={"input_tokens": 237_000},
    )

    # The Tail is replaced by one instruction of the same framing size.
    assert budgets == [RequestInput.measured(215_000, estimated_change=-22_000)]
    assert session.load()[-1].role == "compaction_checkpoint"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "model_window", "reported_window", "local", "expected_window"),
    [
        pytest.param("openai/gpt-5.4", 400_000, None, False, 1_050_000, id="api-key-connection"),
        pytest.param(
            "openai/gpt-5.4::subscription",
            400_000,
            None,
            False,
            272_000,
            id="subscription-connection",
        ),
        pytest.param(
            "openai/gpt-5.4::subscription",
            None,
            None,
            False,
            GLOBAL_CONTEXT_WINDOW_FLOOR,
            id="unknown-window-uses-floor",
        ),
        pytest.param(
            "openai/gpt-5.4::subscription",
            400_000,
            64_000,
            False,
            64_000,
            id="reported-window-wins",
        ),
        pytest.param(
            "openai/gpt-5.4",
            400_000,
            None,
            True,
            LOCAL_CONTEXT_DEFAULT_CAP,
            id="local-model-default-cap",
        ),
    ],
)
async def test_trigger_uses_the_window_of_the_selected_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    model_window: int | None,
    reported_window: int | None,
    local: bool,
    expected_window: int,
) -> None:
    key = ("openai", "gpt-5.4")
    agent = StubAgent(id="coder", model=model, allowed_tools=["*"])
    models = StubModels(
        {key: model_window},
        connection_context_windows=(
            {key: {"api-key": 1_050_000, "subscription": 272_000}} if model_window else None
        ),
    )
    if local:
        models.get(*key).metadata["ollama"] = {"local": True}
    runtime = compaction_runtime(tmp_path, agent=agent, models=models)
    # A window the Provider reported for the route outranks every catalog window.
    monkeypatch.setattr(runtime.adapter, "reported_context_window", lambda _model: reported_window)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Hi"))
    service = StubCompactionService(should_auto=False)

    await auto_compact(
        build_chat_loop(runtime, compaction_service=cast(Any, service)),
        agent,
        session,
        usage={"input_tokens": 20},
    )

    assert service.should_auto_calls == [(20, expected_window, 0.8)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after", "limit", "reservation", "fits"),
    [(37, 37, 0, True), (100, None, 0, False), (38, 37, 0, False), (91, None, 10, False)],
)
async def test_checkpoint_must_fit_the_selected_wire_after_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after: int,
    limit: int | None,
    reservation: int,
    fits: bool,
) -> None:
    # Even a large reclaim is insufficient if the complete rebuilt request
    # still cannot be sent. An exact input-limit fit is allowed.
    before = 50_000
    runtime = compaction_runtime(
        tmp_path, adapter=WireEstimateAdapter(before, after), context_window=100
    )
    monkeypatch.setattr(runtime.adapter, "input_token_limit", lambda _model: limit)
    monkeypatch.setattr(runtime.adapter, "minimum_output_tokens", lambda *_args: reservation)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Head"))
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="Compacted snapshot.",
        projection=[ChatMessage.user("Tail")],
        compacted_token_count=50,
    )
    service = StubCompactionService(should_auto=True, checkpoint=checkpoint)

    probe = await auto_compact(
        build_chat_loop(runtime, compaction_service=cast(Any, service)),
        runtime.agents.get("coder"),
        session,
        usage=None,
    )

    if not fits:
        assert probe.rebuilt == probe.request
        assert [entry.role for entry in session.load()] == ["user"]
        assert any(event.type == COMPACTION_ABORTED_EVENT for event in probe.run.events)
        return
    persisted = session.load()[-1]
    assert persisted.role == "compaction_checkpoint"
    assert persisted.usage is not None
    assert (persisted.usage["context_tokens_before"], persisted.usage["context_tokens_after"]) == (
        before,
        after,
    )
    started = next(event for event in probe.run.events if event.type == COMPACTION_STARTED_EVENT)
    assert started.payload["context_tokens_before"] == before
    assert started.payload["context_usage"] == {
        "tokens": before,
        "estimated": True,
        "context_window": limit,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("compaction_requested", [False, True], ids=["automatic", "user-request"])
@pytest.mark.parametrize("activation", ["tool-result", "programmatic-note", "programmatic-eager"])
async def test_summary_tail_waits_until_this_runs_loaded_skill_result_is_consumed(
    tmp_path: Path, compaction_requested: bool, activation: str
) -> None:
    runtime = compaction_runtime(tmp_path)
    agent = runtime.agents.get("coder")
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Use the document workflow"))
    run_session = session.start_run("run-1")
    if activation != "tool-result":
        if activation == "programmatic-eager":
            _append_loaded_skill(
                run_session, agent.model, "Instructions", parent_tool_call_id="call-code"
            )
            run_session.add_note_message(
                ChatMessage.note(_skill_context_note_content("docx", "Instructions"))
            )
        parent = ChatMessage.assistant(
            model=agent.model,
            content=None,
            tool_calls=[ToolCall(id="call-code", name="execute_code")],
        )
        run_session.append(parent)
        run_session.assistant_message_id = parent.id
        run_session.append(
            ChatMessage.tool(
                tool_call_id="call-code", name="execute_code", content=json.dumps(tool_success({}))
            )
        )
        if activation == "programmatic-note":
            run_session.append(
                replace(
                    ChatMessage.assistant(model=agent.model, content="intermediate"),
                    programmatic=True,
                    parent_tool_call_id="call-code",
                )
            )
            run_session.add_note_message(
                ChatMessage.note(_skill_context_note_content("docx", "Instructions"))
            )
    else:
        _append_loaded_skill(run_session, agent.model, "Instructions")
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="Compacted after consumption.",
        projection=[ChatMessage.user("Tail")],
        compacted_token_count=20,
    )
    service = StubCompactionService(should_auto=True, checkpoint=checkpoint)
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    await auto_compact(
        loop, agent, session, usage={"input_tokens": 90}, compaction_requested=compaction_requested
    )

    # A user request compacts at once; the automatic trigger waits for the next Model step.
    assert len(service.compact_calls) == (1 if compaction_requested else 0)
    if compaction_requested:
        return
    assert service.compactable_context_calls == []
    run = Run(run_id="run-1", agent_id=agent.id, session_id=session.id)
    context = await boundary_context(
        loop, run, session, await build_request_messages(loop, agent, session)
    )
    assert (
        await loop._compaction_runs.maybe_auto_compact_state(
            context, context.primary_target, None, allow_continuation=True, provider_overflow=True
        )
        is context.request_state
    )
    assert not service.compact_calls

    run_session.append(ChatMessage.assistant(model=agent.model, content="Skill result consumed"))
    await auto_compact(loop, agent, session, usage={"input_tokens": 90})

    assert len(service.compact_calls) == 1
    if activation == "programmatic-eager":
        # A later Model step may reuse its Provider call id. The earlier
        # consumed Skill cannot defer this unrelated batch's Compaction.
        reused = ChatMessage.assistant(
            model=agent.model,
            content=None,
            tool_calls=[ToolCall(id="call-code", name="execute_code")],
        )
        run_session.append(reused)
        run_session.assistant_message_id = reused.id
        run_session.append(
            ChatMessage.tool(
                tool_call_id="call-code", name="execute_code", content=json.dumps(tool_success({}))
            )
        )
        await auto_compact(loop, agent, session, usage={"input_tokens": 90})
        assert len(service.compact_calls) == 2


def _append_loaded_skill(
    session: Any, model: str, content: str, *, parent_tool_call_id: str | None = None
) -> None:
    messages = [
        ChatMessage.assistant(
            model=model,
            content=None,
            tool_calls=[ToolCall(id="call-skill", name="skill", arguments={"name": "docx"})],
        ),
        ChatMessage.tool(
            tool_call_id="call-skill",
            name="skill",
            content=json.dumps(
                tool_success({"name": "docx", "status": "loaded", "content": content}),
                separators=(",", ":"),
            ),
        ),
    ]
    for message in messages:
        if parent_tool_call_id is not None:
            message = replace(message, programmatic=True, parent_tool_call_id=parent_tool_call_id)
        session.append(message)


class _OverflowingSkillAdapter(RecordingCompactionAdapter):
    """Reject every Agent request that still carries the oversized Skill instructions."""

    @override
    async def send(self, messages: list[JsonObject], *, model_id: str, **kwargs: Any) -> JsonObject:
        if "HUGE-SKILL" in json.dumps(messages):
            raise ProviderError("context_length_exceeded", retryable=False)
        return await super().send(messages, model_id=model_id, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reject_again", "tail_tokens"),
    [(False, 1), (True, 1), (False, 15_000)],
    ids=["recovered", "rejected-again", "tail-larger-than-history"],
)
async def test_remote_overflow_compacts_once_and_continues_same_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reject_again: bool, tail_tokens: int
) -> None:
    error = ProviderContextOverflowError("request exceeds the context window")
    answer = {"content": "Recovered", "tool_calls": None}
    initial = {"content": "Result", "tool_calls": None, "usage": {"input_tokens": 10_000}}
    adapter = RecordingCompactionAdapter(
        [initial, error, error if reject_again else answer], summaries=["A useful summary."]
    )
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        {
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 500_000},
            "strategy": {"type": "summary_tail", "tail_tokens": tail_tokens},
        },
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    runtime.usage_recorder = RecordingUsageRecorder()
    loop = build_chat_loop(runtime, compaction_service=CompactionService())
    first = await loop.send("coder", "Previous work " * 1024, session_id=session.id)
    later = datetime.fromisoformat(first.timestamp).timestamp() + 1_200
    monkeypatch.setattr(
        compaction_host, "cache_state", partial(compaction_host.cache_state, now=lambda: later)
    )
    request = loop.send("coder", "Continue", session_id="session-one")
    if reject_again:
        with pytest.raises(ProviderContextOverflowError):
            await request
    else:
        assert (await request).content == "Recovered"
    assert adapter.events == ["agent", "agent", "compaction", "agent"]
    # The successful retry starts from a checkpoint, not the pre-pause prefix.
    assert runtime.usage_recorder.cache_probes == []
    messages = session.load()
    assert sum(m.role == "compaction_checkpoint" for m in messages) == 1
    assert sum(m.role == "user" and m.content == "Continue" for m in messages) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tail_tokens", [15_000, 1], ids=["kept-in-tail", "summarized"])
async def test_a_failed_runs_loaded_skill_result_never_blocks_the_next_runs_compaction(
    tmp_path: Path, tail_tokens: int
) -> None:
    # The Run that loaded the Skill failed before a Model step consumed the Result, so
    # no later Assistant message exists; the next Run compacts the instructions away.
    adapter = _OverflowingSkillAdapter(
        [{"content": "Recovered", "tool_calls": None}], summaries=["The docx Skill was loaded."]
    )
    runtime = real_compaction_runtime(
        tmp_path,
        adapter,
        {
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 5_000},
            "strategy": {"type": "summary_tail", "tail_tokens": tail_tokens},
        },
    )
    agent = runtime.agents.get("coder")
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Use the document workflow"))
    _append_loaded_skill(session.start_run("run-failed"), agent.model, "HUGE-SKILL " * 5_000)
    loop = build_chat_loop(runtime, compaction_service=CompactionService())

    result = await loop.send("coder", "Try again", session_id="session-one")

    assert result.content == "Recovered"
    assert adapter.events == ["compaction", "agent"]
