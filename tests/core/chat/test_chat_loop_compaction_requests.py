"""Requests around Compaction: the summary call's target and what later requests see."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast, override
from unittest.mock import Mock

import pytest

from core.chat import ChatMessage
from core.chat._effort_epoch import EffortPin
from core.chat._request_history import _restore_in_run_tool_result_content
from core.chat.local_date import local_date_reminder
from core.compaction import TOOL_RESULT_COMPACTED_FIELD, CompactionService
from core.extensions import ExtensionRegistry
from core.prompts.pinned_context import PINNED_THINKING_EFFORT_SLOT
from core.providers.accounts import Account
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.providers.errors import ProviderUsageLimitError
from core.providers.token_getter import OAuthTokenGetter
from core.providers.token_store import OAuthToken, TokenStore
from core.secrets import SecretStore
from core.sessions import SessionAddress
from core.utils.tokens import estimate_request_input_tokens
from tests.core.chat.chat_loop_compaction_test_support import (
    CompactOnceService,
    JsonObject,
    RecordingCompactionAdapter,
    compaction_runtime,
    real_compaction_runtime,
    word_count_tools,
)
from tests.core.chat.chat_loop_support import (
    ClosingStubAdapter,
    StubAdapter,
    StubAgent,
    StubCompactionService,
    StubModels,
    StubProject,
    StubProjects,
    build_chat_loop,
    build_request_messages,
    session_address,
)
from tests.core.providers.oauth_test_support import openai_oauth_config
from tests.core.tools.scheduling_tool_support import clock_at


class _ContextAdapter(RecordingCompactionAdapter):
    @override
    def request_cache_affinity(
        self, lineage_id: str, address: SessionAddress, *, working_project_id: str | None
    ) -> str:
        return f"{working_project_id}:{lineage_id}"

    @override
    def request_context_kwargs(self, **context: Any) -> JsonObject:
        return {"_test_context": {**context, "adapter": id(self)}}


@pytest.mark.asyncio
async def test_compaction_counts_hook_context_and_renders_the_changed_request(
    tmp_path: Path,
) -> None:
    runtime = compaction_runtime(
        tmp_path, adapter=StubAdapter([{"content": "Done"}]), context_window=1_000_000
    )
    runtime.extensions = ExtensionRegistry()
    hook_inputs: list[str] = []

    def hook(context: Any, *, messages: list[JsonObject]) -> list[JsonObject]:
        hook_inputs.append(json.dumps(messages))
        context.add_note(f"HOOK_NOTE_{len(hook_inputs)}")
        return [*messages, {"role": "user", "content": f"HOOK_INPUT_{len(hook_inputs)}"}]

    runtime.extensions.install_handler("probe", "context", hook)
    session = runtime.chat_sessions.create("coder", session_id="one")
    service = StubCompactionService(
        should_auto=True,
        checkpoint=ChatMessage.compaction_checkpoint(
            summary="COMPACTED_CONTEXT", projection=[], compacted_token_count=8_000
        ),
    )
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    await loop.send("coder", "Go", session_id=session.id)

    [compaction] = service.compact_calls
    assert "HOOK_INPUT_1" in json.dumps(compaction["request_messages"])
    assert "HOOK_NOTE_1" in json.dumps(compaction["request_messages"])
    assert len(service.should_auto_calls) == 1
    assert len(hook_inputs) == 2
    assert "COMPACTED_CONTEXT" in hook_inputs[1]
    [request] = runtime.adapter.requests
    assert "HOOK_INPUT_2" in json.dumps(request["messages"])
    assert "HOOK_INPUT_1" not in json.dumps(request["messages"])
    assert "HOOK_NOTE_2" in json.dumps(request["messages"])
    # The first post-checkpoint request and later history replay must agree on
    # the message boundaries of the summary and the note the hook appended.
    replay = await build_request_messages(loop, runtime.agents.get("coder"), session)
    sent_context = [
        m
        for m in request["messages"]
        if m.get("role") == "user" and "<system-reminder>" in m["content"]
    ]
    assert [m for m in replay if m.get("role") == "user"] == sent_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "manual", "summary_model"),
    [
        ("summary_tail", False, None),
        ("summary_tail", False, "other/summary"),
        ("summary_tail", False, "openai/gpt-5.2"),
        ("summary_tail", False, "openai/gpt-5.2::api-key:default"),
        ("summary_tail", False, "openai/gpt-5.2::api-key:spare"),
        ("summary_tail", True, None),
        ("summary_tail", True, "other/summary"),
        ("summary_tail", True, "openai/gpt-5.2"),
        ("continuation", False, None),
        ("continuation", True, None),
    ],
    ids=[
        "automatic-summary-tail-active-target",
        "automatic-summary-tail-summary-target",
        "automatic-summary-tail-summary-model-names-active-target",
        "automatic-summary-tail-explicit-active-account",
        "automatic-summary-tail-other-account",
        "manual-summary-tail-active-target",
        "manual-summary-tail-summary-target",
        "manual-summary-tail-summary-model-names-active-target",
        "automatic-continuation",
        "manual-continuation",
    ],
)
async def test_compaction_routes_session_context_through_selected_adapter(
    tmp_path: Path, strategy: str, manual: bool, summary_model: str | None
) -> None:
    separate_summary = summary_model in ("other/summary", "openai/gpt-5.2::api-key:spare")
    active = _ContextAdapter(
        [{"content": "finished", "tool_calls": None}], summaries=["ACTIVE SUMMARY"]
    )
    summary = _ContextAdapter([], summaries=["SEPARATE SUMMARY"])
    strategy_settings: JsonObject = {"type": strategy}
    if strategy == "summary_tail":
        strategy_settings.update(tail_tokens=100, summary_model=summary_model)
    runtime = real_compaction_runtime(
        tmp_path,
        active,
        {
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 10_000},
            "strategy": strategy_settings,
        },
        provider_ids={"openai", "other"},
        projects=StubProjects({"repo": StubProject("repo", str(tmp_path), [])}),
        adapters_by_connection={
            "other:api-key:default": summary,
            "openai:api-key:spare": summary,
        },
        models=StubModels({("openai", "gpt-5.2"): 1_000_000, ("other", "summary"): 1_000_000}),
    )
    # The stub returns one object per route. Production creates a new Adapter on every call.
    runtime.get_adapter = Mock(wraps=runtime.get_adapter)
    session = runtime.chat_sessions.create(
        "coder", session_id="child-session", working_project_id="repo"
    )
    session.append(ChatMessage.user("old context " * 8_000))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="old response " * 8_000))
    session.append(ChatMessage.user("recent request"))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="recent answer"))
    affinity = runtime.chat_sessions.prompt_cache_affinity_id(session.address)
    loop = build_chat_loop(runtime, compaction_service=CompactionService())

    if manual:
        run = await loop.start_compaction_run("coder", session.id)
        await run.wait()
        snapshot = session.read_chat_history_snapshot(limit=1)
        terminal = run.events[-1]
        assert run.contributes_to_agent_activity
        assert terminal.payload["history_persisted"] is True
        assert terminal.payload["history_cursor"] == snapshot.after_cursor
        assert snapshot.page.record_run_ids == (run.id,)
    else:
        await loop.send("coder", "Continue", session_id=session.id)

    # The Engine asks the selected target's own Adapter for request context. A
    # summary Model naming the active Model is the active target. On the active
    # target the summary call keeps the Agent's reasoning setting, which shapes
    # the rendered prompt; another target gets the Provider default.
    selected, other = (summary, active) if separate_summary else (active, summary)
    assert runtime.get_adapter.call_count == (2 if separate_summary else 1)
    [compaction_request] = selected.stream_requests
    assert compaction_request["kwargs"]["_test_context"] == {
        "agent_id": "coder",
        "session_id": session.id,
        "project_id": None,
        "prompt_cache_affinity_id": f"repo:{affinity}",
        "session_generation_id": session.generation_id,
        "request_kind": "compaction",
        "adapter": id(selected),
    }
    assert compaction_request["kwargs"]["thinking_effort"] == ("" if separate_summary else "high")
    assert other.stream_requests == []
    assert sum(message.role == "compaction_checkpoint" for message in session.load()) == 1
    # The checkpoint keeps the affinity, so the Provider routes the next request
    # to the cache holding the unchanged System Prompt and Tool prefix.
    assert runtime.chat_sessions.prompt_cache_affinity_id(session.address) == affinity
    if not manual:
        assert (
            active.requests[0]["kwargs"]["_test_context"]["prompt_cache_affinity_id"]
            == f"repo:{affinity}"
        )


@pytest.mark.asyncio
async def test_manual_and_automatic_compaction_share_the_summary_accounts_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000
    monkeypatch.setattr("core.utils.tokens._load_estimation_encoding", lambda: None)
    monkeypatch.setattr("core.chat.recovery._wall_clock", lambda: now)
    active = RecordingCompactionAdapter(
        [{"content": "Finished"}] * 2, summaries=["Earlier work"] * 5
    )
    account = Account("openai", "subscription", "spare")
    store = TokenStore(SecretStore(tmp_path))
    getter = OAuthTokenGetter(store, account, openai_oauth_config())
    reads = 0

    async def load_token(selected: Account) -> OAuthToken:
        nonlocal reads
        assert selected == account
        reads += 1
        if reads == 1:
            # Reconnect after acquisition, while building the first request headers.
            loop.account_credentials_changed("openai", "subscription", "spare")
        return OAuthToken("replacement")

    monkeypatch.setattr(store, "load_async", load_token)

    class Subscription(StubAdapter):
        @override
        async def send(self, messages, *, model_id, **kwargs):
            await getter()
            return await super().send(messages, model_id=model_id, **kwargs)

    spare = Subscription(
        [
            ProviderUsageLimitError("quota", resets_at=datetime.fromtimestamp(t, UTC))
            for t in (1300, 1600)
        ]
    )
    runtime = real_compaction_runtime(
        tmp_path,
        active,
        {
            "enabled": True,
            "trigger": {"type": "input_tokens", "tokens": 10_000},
            "strategy": {
                "type": "summary_tail",
                "tail_tokens": 1,
                "summary_model": "openai/summary::subscription:spare",
            },
        },
        adapters_by_connection={
            "openai:subscription": active,
            "openai:subscription:spare": spare,
        },
    )
    loop = build_chat_loop(runtime, compaction_service=CompactionService())
    # Replace the first credential before the worker hands its Adapter back.
    # The old Adapter must close unused; the replacement's reset must stick.
    stale = ClosingStubAdapter([])
    event_loop = asyncio.get_running_loop()
    get_adapter = runtime.get_adapter

    def rotate_on_first_acquisition(connection: Any) -> StubAdapter:
        adapter = get_adapter(connection)
        if adapter is spare and not stale.closed:
            event_loop.call_soon_threadsafe(
                loop.account_credentials_changed, "openai", "subscription", "spare"
            )
            return stale
        return cast(StubAdapter, adapter)

    monkeypatch.setattr(runtime, "get_adapter", rotate_on_first_acquisition)
    # Each path observes a limit that the other path must honor, while the
    # default Account stays available for Chat. The first request never sends
    # with a token from a different revision; the next one can use it normally.
    for now, manual, attempts in (
        (999, True, 0),
        (1000, True, 1),
        (1299, False, 1),
        (1300, False, 2),
        (1301, True, 2),
    ):
        session = runtime.chat_sessions.create("coder", session_id=f"session-{now}")
        session.append_many(
            [
                ChatMessage.user("old task"),
                ChatMessage.assistant(model="openai/gpt-5.2", content="x" * 48_000),
                ChatMessage.user("recent request"),
                ChatMessage.assistant(model="openai/gpt-5.2", content="recent answer"),
            ]
        )
        if manual:
            await (await loop.start_compaction_run("coder", session.id)).wait()
        else:
            await loop.send("coder", "Continue", session_id=session.id)
        assert stale.closed and not stale.requests
        assert reads == attempts + 1
        assert len(spare.requests) == attempts
        [checkpoint] = [
            message for message in session.load() if message.role == "compaction_checkpoint"
        ]
        assert checkpoint.usage and checkpoint.usage["model_call"]["model"] == "openai/gpt-5.2"


@pytest.mark.asyncio
async def test_manual_compaction_uses_the_new_window_and_the_effort_of_its_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("core.utils.tokens._load_estimation_encoding", lambda: None)
    active = RecordingCompactionAdapter([], summaries=["Earlier work"])
    monkeypatch.setattr(
        active,
        "supports_readable_reasoning_replay",
        lambda model_id, *, thinking_effort: thinking_effort == "high",
    )
    runtime = real_compaction_runtime(
        tmp_path,
        active,
        {"enabled": False, "strategy": {"type": "summary_tail", "tail_tokens": 15_000}},
        agent=StubAgent(id="coder", model="openai/small", thinking_effort="high"),
        models=StubModels({("openai", "small"): 8_000}),
    )
    session = runtime.chat_sessions.create("coder", session_id="manual")
    runtime.chat_sessions.ensure_prompt_pin(
        session.address,
        PINNED_THINKING_EFFORT_SLOT,
        EffortPin.start("none").to_payload(),
        lambda _: True,
    )
    for index in range(4):
        session.append(ChatMessage.user(f"Old task {index} " + "x" * 4_400))
        session.append(
            ChatMessage.assistant(
                model="other/large",
                content="answer " + "y" * 4_400,
                reasoning=f"trace {index}",
                reasoning_meta={"signature": "foreign"},
                usage={"context_usage": {"tokens": 9_000, "context_window": 100_000}},
            )
        )
    loop = build_chat_loop(runtime, compaction_service=CompactionService())
    run = await loop.start_compaction_run("coder", session.id)
    await run.wait()
    [summary] = active.stream_requests
    assert summary["kwargs"]["thinking_effort"] == "none"
    first = next(m for m in summary["messages"] if m["role"] == "assistant")
    assert first["content"].startswith("trace 0\n\nanswer ")
    assert "reasoning" not in first and "reasoning_meta" not in first
    assert "Old task 3" not in str(summary["messages"])
    # The display keeps the last Assistant step until the new Model answers.
    assert run.terminal_payload_extras["context_usage"]["context_window"] == 100_000
    assert run.terminal_payload_extras["context_usage"]["tokens"] < 8_000


@pytest.mark.asyncio
@pytest.mark.parametrize("spare_account", [False, True], ids=["exhausted", "other-account"])
async def test_smaller_fallback_compacts_with_an_available_account_and_keeps_the_tool_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spare_account: bool
) -> None:
    # Keep both the prefix and the rebuilt request below 8k, while their
    # combined history exceeds the new window but fits the configured Tail.
    monkeypatch.setattr("core.utils.tokens._load_estimation_encoding", lambda: None)
    primary = StubAdapter(
        [
            {
                "content": None,
                "tool_calls": [{"id": "count", "name": "word_count", "arguments": {"text": "a b"}}],
            },
            ProviderUsageLimitError("quota"),
        ]
    )
    fallback = RecordingCompactionAdapter(
        [{"content": "Finished", "tool_calls": None}], summaries=["Earlier work"]
    )
    spare = RecordingCompactionAdapter([], summaries=["Earlier work"])
    summary_model = "openai/summary::api-key" + (":spare" if spare_account else "")
    trigger = (
        {"type": "context_ratio", "threshold": 0.8}
        if spare_account
        else {"type": "input_tokens", "tokens": 100_000}
    )
    runtime = real_compaction_runtime(
        tmp_path,
        primary,
        {
            "enabled": True,
            "trigger": trigger,
            "strategy": {
                "type": "summary_tail",
                "tail_tokens": 15_000,
                "summary_model": summary_model,
            },
        },
        agent=StubAgent(
            id="coder",
            model="openai/gpt-5.2",
            fallback_models=["other/small::api-key"],
            allowed_tools=["word_count"],
        ),
        tools=word_count_tools(),
        provider_ids={"openai", "other"},
        models=StubModels({("openai", "gpt-5.2"): 1_000_000, ("other", "small"): 8_000}),
        adapters_by_connection={"openai:api-key:spare": spare, "other:api-key": fallback},
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    for index in range(4):
        session.append(ChatMessage.user(f"Old task {index} " + "x" * 4_400))
        session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="y" * 4_400))
    loop = build_chat_loop(runtime, compaction_service=CompactionService())
    await loop.send("coder", "Continue", session_id=session.id)

    assert len(primary.requests) == 2
    [summary] = (spare if spare_account else fallback).stream_requests
    [continued] = fallback.requests
    for request in (summary, continued):
        assert (
            estimate_request_input_tokens(request["messages"], request["kwargs"]["tools"])[0]
            < 8_000
        )
    assert "Old task 0" in str(summary["messages"])
    assert "Old task 0" not in str(continued["messages"])
    assert "Old task 3" in str(continued["messages"])
    assert "Earlier work" in str(continued["messages"])
    assert [m for m in continued["messages"] if m.get("tool_calls") or m["role"] == "tool"] == [
        m for m in primary.requests[-1]["messages"] if m.get("tool_calls") or m["role"] == "tool"
    ]
    assert sum(m.role == "compaction_checkpoint" for m in session.load()) == 1


@pytest.mark.asyncio
async def test_request_after_checkpoints_holds_only_the_latest_summary_and_its_tail(
    tmp_path: Path,
) -> None:
    runtime = compaction_runtime(tmp_path)
    agent = runtime.agents.get("coder")
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    old_question = ChatMessage.user("Old question")
    session.append(old_question)
    session.append(
        ChatMessage.compaction_checkpoint(
            summary="Superseded summary.", projection=[old_question], compacted_token_count=10
        )
    )
    tail = [
        ChatMessage.user("Tail question"),
        ChatMessage.assistant(model=agent.model, content="Tail answer"),
    ]
    session.append_many(tail)
    session.append(
        ChatMessage.compaction_checkpoint(
            summary="Compacted historical context.", projection=tail, compacted_token_count=123
        )
    )

    request = await build_request_messages(build_chat_loop(runtime), agent, session)

    assert [message["role"] for message in request] == ["system", "user", "user", "assistant"]
    assert request[1]["content"] == (
        "<system-reminder>\nCompacted historical context.\n</system-reminder>"
    )
    assert [message["content"] for message in request[2:]] == ["Tail question", "Tail answer"]
    request_text = json.dumps(request)
    assert "Old question" not in request_text and "Superseded summary." not in request_text


@pytest.mark.asyncio
async def test_rebuilt_request_never_restores_rich_content_for_an_aged_tool_result() -> None:
    aged_content = json.dumps(
        {
            TOOL_RESULT_COMPACTED_FIELD: True,
            "tool": "read",
            "original_chars": 50_000,
            "outcome": {"ok": True},
        }
    )
    rebuilt = [
        {"id": "msg_image", "role": "tool", "tool_call_id": "call-image", "content": aged_content}
    ]
    live = [
        {
            "id": "msg_image",
            "role": "tool",
            "tool_call_id": "call-image",
            "content": '{"ok":true}',
            TOOL_RESULT_CONTENT_BLOCKS_FIELD: [{"type": "text", "text": "rich"}],
        }
    ]

    restored = await _restore_in_run_tool_result_content(rebuilt, live)

    assert TOOL_RESULT_CONTENT_BLOCKS_FIELD not in restored[0]


@pytest.mark.asyncio
async def test_rebuilt_request_restores_each_turns_media_when_tool_call_ids_repeat() -> None:
    # Ollama and id-less streams name the first call of every response tool_call_0.
    live = [
        {
            "id": f"msg_result_{turn}",
            "role": "tool",
            "tool_call_id": "tool_call_0",
            "content": '{"ok":true}',
            TOOL_RESULT_CONTENT_BLOCKS_FIELD: [{"type": "text", "text": f"turn-{turn}"}],
        }
        for turn in (1, 2)
    ]
    rebuilt = [
        {key: value for key, value in message.items() if key != TOOL_RESULT_CONTENT_BLOCKS_FIELD}
        for message in live
    ]

    restored = await _restore_in_run_tool_result_content(rebuilt, live)

    assert [message[TOOL_RESULT_CONTENT_BLOCKS_FIELD] for message in restored] == [
        [{"type": "text", "text": "turn-1"}],
        [{"type": "text", "text": "turn-2"}],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_last", [2, None], ids=["date-compacted", "date-retained"])
async def test_next_run_compaction_counts_its_request_and_keeps_the_tool_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keep_last: int | None,
) -> None:
    adapter = StubAdapter(
        [
            {
                "content": "First answer",
                "reasoning": "Provider-owned final-turn reasoning",
                "reasoning_meta": {"encrypted_content": "opaque-final-turn"},
                "tool_calls": None,
            },
            {"content": "Second answer", "tool_calls": None},
        ]
    )
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["word_count"])
    runtime = compaction_runtime(tmp_path, agent=agent, adapter=adapter, tools=word_count_tools())
    monkeypatch.setattr(
        "core.chat.local_date.datetime", clock_at(datetime(2026, 12, 5, tzinfo=UTC))
    )
    runtime.local_date_reminder = partial(local_date_reminder, timezone_name=lambda: "UTC")
    loop = build_chat_loop(
        runtime, compaction_service=cast(Any, CompactOnceService(keep_last=keep_last))
    )

    await loop.send("coder", "First", session_id="session-one")

    session = runtime.chat_sessions.get(session_address("coder", "session-one"))
    assert not any(message.role == "compaction_checkpoint" for message in session.load())
    await loop.send("coder", "Second", session_id="session-one")
    checkpoint = next(
        message for message in session.load() if message.role == "compaction_checkpoint"
    )
    next_request = adapter.requests[1]
    assert (
        sum("Local date: 2026-12-05." in str(m.get("content")) for m in next_request["messages"])
        == 1
    )
    # The stored after-count covers the next request on the Run's route, including
    # the Tail's replayed reasoning and its Tool definitions.
    tokens_after, _ = estimate_request_input_tokens(
        next_request["messages"], next_request["kwargs"]["tools"]
    )
    messages_only_tokens, _ = estimate_request_input_tokens(next_request["messages"])
    assert checkpoint.usage is not None
    assert checkpoint.usage["context_tokens_after"] == tokens_after > messages_only_tokens

    # Compaction leaves the Tool list, and with it the Provider prompt cache prefix, unchanged.
    tool_names = [
        [tool["name"] for tool in request["kwargs"]["tools"]] for request in adapter.requests
    ]
    assert tool_names == [["word_count"], ["word_count"]]


@pytest.mark.asyncio
async def test_next_run_continues_the_compacting_runs_request_byte_for_byte(
    tmp_path: Path,
) -> None:
    usage = {"input_tokens": 50_000, "output_tokens": 10}
    adapter = RecordingCompactionAdapter(
        [
            {
                "content": None,
                "reasoning": "TAIL_PLAN",
                "reasoning_meta": {"encrypted_content": "opaque-tail"},
                "usage": usage,
                "tool_calls": [
                    {"id": "call-one", "name": "word_count", "arguments": {"text": "a"}}
                ],
            },
            {"content": "FIRST_DONE", "usage": {"input_tokens": 10}, "tool_calls": None},
            {"content": "SECOND_DONE", "usage": {"input_tokens": 10}, "tool_calls": None},
        ],
        summaries=["SUMMARY"],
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
    session.append(ChatMessage.user("OLD_CONTEXT " + ("old context " * 5_000)))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="old answer " * 5_000))
    loop = build_chat_loop(runtime, compaction_service=CompactionService())

    await loop.send("coder", "First", session_id=session.id)
    await loop.send("coder", "Second", session_id=session.id)

    def sent(request: JsonObject) -> list[tuple[Any, ...]]:
        return [
            tuple(message.get(key) for key in ("role", "content", "reasoning", "reasoning_meta"))
            + (json.dumps(message.get("tool_calls"), sort_keys=True), message.get("tool_call_id"))
            for message in request["messages"]
        ]

    assert adapter.events == ["agent", "compaction", "agent", "agent"]
    _, after_compaction, next_run = (sent(request) for request in adapter.requests)
    # The Tail keeps its native reasoning in the stored checkpoint, so the next
    # Run resends the compacting Run's post-Compaction request unchanged.
    assert ("assistant", None, "TAIL_PLAN", {"encrypted_content": "opaque-tail"}) in [
        entry[:4] for entry in after_compaction
    ]
    assert next_run[: len(after_compaction)] == after_compaction
