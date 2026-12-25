"""Reasoning replay in Chat Run requests: which earlier reasoning each Provider replay policy
receives, across Runs, Model switches, Tool continuations and Compaction."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from core.chat import (
    ChatMessage,
    ToolCall,
)
from core.providers.reasoning import (
    REASONING_REPLAY_CURRENT_RUN,
    REASONING_REPLAY_FULL_HISTORY,
    REASONING_REPLAY_NONE,
    REASONING_REPLAY_TOOL_TURNS,
)
from core.tools import (
    ToolRegistry,
    tool_success,
)
from core.utils.tokens import REPORTED_REASONING_TOKENS_FIELD
from tests.core.chat.chat_loop_support import (
    PolicyStubAdapter,
    StubAdapter,
    StubAgent,
    StubModels,
    StubRuntime,
    StubStorage,
    build_chat_loop,
    session_address,
)

JsonObject = dict[str, Any]

# Replay sends reasoning byte-exact, including non-ASCII text and trailing newlines.
EXACT_REASONING = "EXACT prior Reasoning: äöü\nsecond line\n"


@pytest.mark.asyncio
async def test_current_run_policy_sends_earlier_runs_without_their_reasoning(
    tmp_path: Path,
) -> None:
    agent = StubAgent(id="coder", model="anthropic/claude-sonnet-4", allowed_tools=["*"])
    adapter = PolicyStubAdapter(
        [{"content": "Fresh answer", "tool_calls": None}],
        policy=REASONING_REPLAY_CURRENT_RUN,
    )
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Previous question"))
    answered = ChatMessage.assistant(
        model="anthropic/claude-sonnet-4",
        content="Previous answer",
        reasoning="Old readable reasoning",
        reasoning_scope="anthropic/claude-sonnet-4::api-key",
        reasoning_meta={
            "content_blocks": [{"type": "thinking", "thinking": "Old readable reasoning"}]
        },
    )
    session.append(answered)
    session.append(ChatMessage.user("Second question"))
    reasoning_only = ChatMessage.assistant(
        model="anthropic/claude-sonnet-4",
        content=None,
        reasoning="Reasoning without an answer",
        reasoning_meta={"opaque": "provider-signed"},
        reasoning_scope="anthropic/claude-sonnet-4::api-key",
    )
    session.append(reasoning_only)

    await build_chat_loop(runtime).send("coder", "Follow up", session_id="session-one")

    # The answered turn loses its reasoning; the reasoning-only turn has nothing left.
    request = adapter.requests[0]["messages"]
    assert [message["role"] for message in request] == [
        "system",
        "user",
        "assistant",
        "user",
        "user",
    ]
    assert request[2] == {
        "id": answered.id,
        "timestamp": answered.timestamp,
        "role": "assistant",
        "model": "anthropic/claude-sonnet-4",
        "content": "Previous answer",
    }
    assert request[4]["content"] == "Follow up"
    # Persistence is unaffected by request shaping.
    persisted = {message.id: message for message in session.load()}
    for original in (answered, reasoning_only):
        saved = persisted[original.id]
        assert (saved.reasoning, saved.reasoning_meta) == (
            original.reasoning,
            original.reasoning_meta,
        )


@pytest.mark.asyncio
async def test_full_history_policy_replays_same_model_reasoning_exactly_across_runs(
    tmp_path: Path,
) -> None:
    # Arrange: a prior-run same-model assistant turn (persisted with a
    # connection suffix) and a model-mismatched turn, both carrying reasoning.
    agent = StubAgent(id="coder", model="anthropic/claude-sonnet-4", allowed_tools=["*"])
    adapter = PolicyStubAdapter(
        [{"content": "Fresh answer", "tool_calls": None}],
        policy=REASONING_REPLAY_FULL_HISTORY,
    )
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Q1"))
    session.append(
        ChatMessage.assistant(
            model="anthropic/claude-sonnet-4::api-key",
            content="A1",
            reasoning=EXACT_REASONING,
            reasoning_meta={"content_blocks": [{"type": "thinking", "signature": "signed"}]},
            usage={"input_tokens": 100, "output_tokens": 40, "reasoning_tokens": 30},
        )
    )
    session.append(ChatMessage.user("Q2"))
    session.append(
        ChatMessage.assistant(
            model="openai/gpt-5.2",
            content="A2",
            reasoning="Foreign model thinking",
            reasoning_meta={"opaque": "foreign"},
        )
    )

    await build_chat_loop(runtime).send("coder", "Q3", session_id="session-one")

    request = adapter.requests[0]["messages"]
    assert [message["role"] for message in request] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    # The policy hook is queried with the provider-local model id.
    assert adapter.policy_queries[0] == "claude-sonnet-4"
    same_model_entry = request[2]
    assert same_model_entry["reasoning"] == EXACT_REASONING
    assert same_model_entry["reasoning_meta"] == {
        "content_blocks": [{"type": "thinking", "signature": "signed"}]
    }
    assert "usage" not in same_model_entry
    # Context estimates count replayed reasoning by its reported tokens.
    assert same_model_entry[REPORTED_REASONING_TOKENS_FIELD] == 30
    mismatched_entry = request[4]
    assert mismatched_entry["content"] == "Foreign model thinking\n\nA2"
    assert "reasoning" not in mismatched_entry
    assert "reasoning_meta" not in mismatched_entry


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["readable-field", "assistant-text"])
async def test_session_model_switch_preserves_readable_tool_reasoning_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    agent = StubAgent(id="coder", model="target/chat", thinking_effort="high", allowed_tools=["*"])
    adapter = PolicyStubAdapter(
        [{"content": "Fresh answer", "tool_calls": None}],
        policy=REASONING_REPLAY_TOOL_TURNS,
    )
    monkeypatch.setattr(
        adapter,
        "supports_readable_reasoning_replay",
        lambda model_id, *, thinking_effort: (
            native and model_id == "chat" and thinking_effort == "high"
        ),
    )
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Inspect the file."))
    session.append(
        ChatMessage.assistant(
            model="openai/gpt-5.6-sol::api-key",
            content=None,
            reasoning="The Tool output needs validation.",
            reasoning_meta={
                "response_output": [
                    {
                        "type": "reasoning",
                        "id": "rs_foreign",
                        "encrypted_content": "foreign-encrypted",
                    }
                ]
            },
            reasoning_scope="openai/gpt-5.6-sol::api-key:work",
            tool_calls=[ToolCall(id="call_one", name="read", arguments={"path": "a.py"})],
        )
    )
    session.append(
        ChatMessage.tool(
            tool_call_id="call_one",
            name="read",
            content='{"ok":true,"data":"contents"}',
        )
    )

    await build_chat_loop(runtime).send("coder", "Continue.", session_id="session-one")

    request = adapter.requests[0]["messages"]
    assert [message["role"] for message in request] == [
        "system",
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert request[2].get("reasoning") == ("The Tool output needs validation." if native else None)
    assert "reasoning_meta" not in request[2]
    assert request[3]["tool_call_id"] == "call_one"
    assert request[2].get("content") == (None if native else "The Tool output needs validation.")
    assert "rs_foreign" not in str(request)
    assert "foreign-encrypted" not in str(request)
    assert request[4]["content"] == "Continue."


@pytest.mark.asyncio
async def test_none_policy_strips_reasoning_from_live_tool_continuation(
    tmp_path: Path,
) -> None:
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["get_weather"])
    adapter = PolicyStubAdapter(
        [
            {
                "content": None,
                "reasoning": "Need weather.",
                "reasoning_meta": {"encrypted_content": "opaque-current-turn"},
                "tool_calls": [
                    {"id": "call_abc", "name": "get_weather", "arguments": {"city": "Berlin"}}
                ],
            },
            {"content": "Sunny", "tool_calls": None},
        ],
        policy=REASONING_REPLAY_NONE,
    )
    tools = ToolRegistry()
    tools.register(
        "get_weather",
        "Get weather.",
        {"type": "object"},
        lambda _context, arguments: tool_success({"temp": 22, "city": arguments["city"]}),
    )
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)

    assistant = await build_chat_loop(runtime).send("coder", "Weather?", session_id="session-one")

    # The live tool-continuation entry never carries reasoning fields.
    continuation = adapter.requests[1]["messages"]
    assert [message["role"] for message in continuation] == ["system", "user", "assistant", "tool"]
    assert "reasoning" not in continuation[2]
    assert "reasoning_meta" not in continuation[2]
    # Persistence is unaffected by request shaping.
    persisted = runtime.chat_sessions.get(session_address("coder", "session-one")).load()
    assert persisted[1].reasoning == "Need weather."
    assert persisted[1].reasoning_meta == {"encrypted_content": "opaque-current-turn"}
    assert assistant.content == "Sunny"


@pytest.mark.asyncio
async def test_tool_turns_policy_replays_only_tool_call_reasoning_unchanged_across_runs(
    tmp_path: Path,
) -> None:
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["get_weather"])
    adapter = PolicyStubAdapter(
        [
            {
                "content": None,
                "reasoning": EXACT_REASONING,
                "reasoning_meta": {"encrypted_content": "opaque-tool-turn"},
                "tool_calls": [
                    {"id": "call_abc", "name": "get_weather", "arguments": {"city": "Berlin"}}
                ],
            },
            {
                "content": "Sunny",
                "reasoning": "Answer reasoning",
                "reasoning_meta": {"encrypted_content": "opaque-answer-turn"},
                "tool_calls": None,
            },
            {"content": "No umbrella", "tool_calls": None},
        ],
        policy=REASONING_REPLAY_TOOL_TURNS,
    )
    tools = ToolRegistry()
    tools.register(
        "get_weather",
        "Get weather.",
        {"type": "object"},
        lambda _context, arguments: tool_success({"temp": 22, "city": arguments["city"]}),
    )
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=tools)
    chat = build_chat_loop(runtime)

    await chat.send("coder", "Weather?", session_id="session-one")
    await chat.send("coder", "Umbrella?", session_id="session-one")

    continuation = adapter.requests[1]["messages"]
    later_run = adapter.requests[2]["messages"]
    assert [message["role"] for message in later_run] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    # The Tool Call turn keeps its reasoning and is sent in the later Run exactly
    # as in its own Tool loop, so the Provider prompt cache keeps its prefix.
    assert continuation[2]["reasoning"] == EXACT_REASONING
    assert later_run[2] == continuation[2]
    # The answer turn never carries its reasoning.
    assert later_run[4]["content"] == "Sunny"
    assert "reasoning" not in later_run[4]
    assert "reasoning_meta" not in later_run[4]
    persisted = runtime.chat_sessions.get(session_address("coder", "session-one")).load()
    assert persisted[3].reasoning == "Answer reasoning"


@pytest.mark.asyncio
async def test_auto_compaction_preserves_reasoning_for_all_current_run_turns(
    tmp_path: Path,
) -> None:
    # Regression: the mid-run rebuild used to restore reasoning only for the
    # latest tool-continuation turn; earlier current-run turns lost theirs.
    class SecondCycleCompactionService:
        def __init__(self) -> None:
            self.checks = 0
            self.compacted = False

        def has_new_compactable_context(
            self,
            _messages: list[ChatMessage],
            _settings: Any,
            **_kwargs: Any,
        ) -> bool:
            return True

        def should_auto_compact(
            self,
            _input_tokens: int,
            _context_window: int,
            _threshold: float,
            **_kwargs: Any,
        ) -> bool:
            if self.compacted:
                return False
            self.checks += 1
            return self.checks == 3

        async def compact(
            self,
            messages: list[ChatMessage],
            *,
            session_address: Any,
            summary_adapter: Any,
            summary_model_id: str,
            storage: Any,
            settings: Any,
            **kwargs: Any,
        ) -> ChatMessage:
            del session_address, summary_adapter, summary_model_id, storage, settings

            self.compacted = True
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

    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["get_weather"])
    adapter = StubAdapter(
        [
            {
                "content": None,
                "reasoning": "First step.",
                "reasoning_meta": {"signature": "one"},
                "usage": {"input_tokens": 11, "output_tokens": 7},
                "tool_calls": [
                    {"id": "call_one", "name": "get_weather", "arguments": {"city": "Berlin"}}
                ],
            },
            {
                "content": None,
                "reasoning": "Second step.",
                "reasoning_meta": {"signature": "two"},
                "usage": {"input_tokens": 13, "output_tokens": 9},
                "tool_calls": [
                    {"id": "call_two", "name": "get_weather", "arguments": {"city": "Hamburg"}}
                ],
            },
            {"content": "Sunny in both.", "tool_calls": None},
        ]
    )
    tools = ToolRegistry()
    tools.register(
        "get_weather",
        "Get weather.",
        {"type": "object"},
        lambda _context, arguments: tool_success({"temp": 22, "city": arguments["city"]}),
    )
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=agent,
        adapter=adapter,
        tools=tools,
        storage=StubStorage(
            {
                "auto": True,
                "threshold": 0.8,
                "tail_tokens": 15_000,
                "summary_model": None,
            }
        ),
        models=StubModels({("openai", "gpt-5.2"): 100_000}),
    )
    compaction_service = SecondCycleCompactionService()

    assistant = await build_chat_loop(
        runtime,
        compaction_service=cast(Any, compaction_service),
    ).send("coder", "Weather?", session_id="session-one")

    assert assistant.content == "Sunny in both."
    rebuilt = adapter.requests[2]["messages"]
    assert [message["role"] for message in rebuilt] == [
        "system",
        "user",
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
    ]
    reminder = rebuilt[1]["content"]
    assert reminder.startswith("<system-reminder>\n")
    assert reminder.endswith("\n</system-reminder>")
    assert "Compacted prior context." in reminder
    # Both current-run assistant turns keep their reasoning after the rebuild,
    # not just the latest tool continuation.
    assert rebuilt[3]["reasoning"] == "First step."
    assert rebuilt[3]["reasoning_meta"] == {"signature": "one"}
    assert rebuilt[5]["reasoning"] == "Second step."
    assert rebuilt[5]["reasoning_meta"] == {"signature": "two"}
    assert "usage" not in rebuilt[3]
    assert "usage" not in rebuilt[5]
