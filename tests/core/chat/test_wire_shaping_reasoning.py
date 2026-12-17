"""Reasoning replay shaping, portable route-switch reasoning and response ingestion."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from core.chat import ChatMessage, ToolCall
from core.chat._message_history import effective_compaction_messages
from core.chat.wire_shaping import (
    _assistant_continuation_dict,
    _assistant_message_from_response,
    _embed_notes_into_request,
    _restore_in_run_assistant_reasoning,
    history_request_messages,
    notes_missing_from_request,
)
from core.providers.reasoning import (
    REASONING_REPLAY_CURRENT_RUN,
    REASONING_REPLAY_FULL_HISTORY,
    REASONING_REPLAY_NONE,
    REASONING_REPLAY_TOOL_TURNS,
    ReasoningReplayPolicy,
)
from core.utils.tokens import REPORTED_REASONING_TOKENS_FIELD
from tests.core.chat.messages_test_support import FIXED_TIMESTAMP, FIXED_TIMING

_SIGNED_META = {"content_blocks": [{"type": "thinking", "signature": "signed"}]}


def _reasoning_answer(model: str, content: str | None, **fields: Any) -> ChatMessage:
    return ChatMessage.assistant(
        model=model,
        content=content,
        reasoning="Readable thinking.",
        reasoning_meta=fields.pop("reasoning_meta", _SIGNED_META),
        timestamp=FIXED_TIMESTAMP,
        **fields,
    )


def _full_history(messages: list[ChatMessage], agent_model: str) -> list[dict[str, Any]]:
    return _embed_notes_into_request(
        messages, replay_policy=REASONING_REPLAY_FULL_HISTORY, agent_model=agent_model
    )


def _question(text: str = "Question") -> ChatMessage:
    return ChatMessage.user(text, timestamp=FIXED_TIMESTAMP)


@pytest.mark.parametrize(
    ("answer", "agent_model", "replayed"),
    [
        (
            _reasoning_answer("anthropic/claude-sonnet-4::api-key", "Answer"),
            "anthropic/claude-sonnet-4::api-key",
            True,
        ),
        (_reasoning_answer("openai/gpt-5.2", "Answer"), "anthropic/claude-sonnet-4", False),
        (
            _reasoning_answer(
                "openai/gpt-5.6-sol::api-key",
                "Answer",
                reasoning_meta={"response_output": [{"type": "reasoning", "id": "rs_1"}]},
                reasoning_scope="openai/gpt-5.6-sol::api-key:work",
            ),
            "openai/gpt-5.6-sol::subscription",
            False,
        ),
    ],
    ids=["same-model", "model-mismatch", "connection-mismatch"],
)
def test_full_history_replays_reasoning_only_within_the_same_scope(
    answer: ChatMessage, agent_model: str, replayed: bool
) -> None:
    request = _full_history([_question(), answer], agent_model)

    assert len(request) == 2
    entry = request[1]
    assert "usage" not in entry and "reasoning_scope" not in entry
    if replayed:
        assert entry["reasoning"] == "Readable thinking."
        assert entry["reasoning_meta"] == _SIGNED_META
    else:
        assert "reasoning" not in entry and "reasoning_meta" not in entry
        assert entry["content"] == "Readable thinking.\n\nAnswer"
        assert answer.content == "Answer"


@pytest.mark.parametrize(
    "last",
    [{"reasoning_tokens": 30}, {}, {"output_tokens": 3}, None, {"reasoning_tokens": 1_000_000_001}],
)
def test_replayed_reasoning_counts_only_the_final_physical_request(last: Any) -> None:
    scope = "anthropic/claude-sonnet-4::api-key"
    answer = _reasoning_answer(
        scope, "Answer", usage={"reasoning_tokens": 80, "last_request_usage": last}
    )
    entry = _full_history([answer], scope)[0]
    if last == {"reasoning_tokens": 30}:
        assert entry[REPORTED_REASONING_TOKENS_FIELD] == 30
    else:
        assert REPORTED_REASONING_TOKENS_FIELD not in entry


@pytest.mark.parametrize("empty_content", [None, ""])
def test_full_history_strips_interrupted_reasoning_without_touching_the_record(
    empty_content: str | None,
) -> None:
    scope = "anthropic/claude-sonnet-4::api-key"
    interrupted = ChatMessage.assistant(
        model=scope,
        content="Partial answer",
        reasoning="Incomplete readable thinking.",
        reasoning_meta={"signature": "incomplete-signed"},
        reasoning_scope=scope,
        interrupted=True,
        interruption_cause="provider",
    )
    reasoning_only = ChatMessage.assistant(
        model=scope,
        content=empty_content,
        reasoning="Incomplete readable thinking.",
        reasoning_meta={"signature": "incomplete-signed"},
        interrupted=True,
        interruption_cause="provider",
    )

    request = _full_history(
        [
            _question(),
            interrupted,
            _question("Follow up"),
            reasoning_only,
            _question("Again"),
            _reasoning_answer(scope, "Complete answer"),
        ],
        scope,
    )

    # The interrupted reasoning-only turn disappears; the partial answer stays bare.
    assert [entry["role"] for entry in request] == [
        "user",
        "assistant",
        "user",
        "user",
        "assistant",
    ]
    assert request[1]["content"] == "Partial answer"
    for key in ("reasoning", "reasoning_meta", "interrupted", "interruption_cause"):
        assert key not in request[1]
    assert request[4]["reasoning_meta"] == _SIGNED_META
    assert interrupted.reasoning_meta == {"signature": "incomplete-signed"}


def test_full_history_keeps_a_same_model_reasoning_only_turn_and_projects_a_foreign_one() -> None:
    same_model = _reasoning_answer("anthropic/claude-sonnet-4", None)
    messages = [
        _question(),
        same_model,
        _question("Follow up"),
        _reasoning_answer("openai/gpt-5.2", None),
    ]

    request = _full_history(messages, "anthropic/claude-sonnet-4")

    assert [message["role"] for message in request] == ["user", "assistant", "user", "assistant"]
    assert request[1]["id"] == same_model.id
    assert request[1]["reasoning"] == "Readable thinking."
    assert request[3]["content"] == "Readable thinking."
    assert history_request_messages(messages, request) == request


def test_current_run_policy_strips_reasoning_but_keeps_phase() -> None:
    messages = [
        _question(),
        _reasoning_answer(
            "openai/gpt-5.5",
            "Answer",
            reasoning_meta={"response_output": [{"type": "reasoning", "id": "rs_1"}]},
            phase="commentary",
        ),
    ]

    request = _embed_notes_into_request(
        messages, agent_model="openai/gpt-5.5", replay_policy=REASONING_REPLAY_CURRENT_RUN
    )

    assert request[1]["phase"] == "commentary"
    assert "reasoning" not in request[1] and "reasoning_meta" not in request[1]


def test_none_policy_strips_reasoning_from_the_live_continuation() -> None:
    message = _reasoning_answer("anthropic/claude-sonnet-4", "Answer")

    stripped = _assistant_continuation_dict(message, replay_policy=REASONING_REPLAY_NONE)

    assert "reasoning" not in stripped and "reasoning_meta" not in stripped
    assert _assistant_continuation_dict(message)["reasoning"] == "Readable thinking."


@pytest.mark.parametrize(
    "target_scope",
    ["openai/gpt-5.6-sol::api-key:personal", "anthropic/claude-sonnet-4::api-key"],
    ids=["account-switch", "provider-switch"],
)
def test_route_switch_projects_only_readable_tool_turn_reasoning(target_scope: str) -> None:
    source_scope = "openai/gpt-5.6-sol::api-key:work"
    assistant = ChatMessage.assistant(
        model="openai/gpt-5.6-sol::api-key",
        content=None,
        reasoning="Inspect both files. </system-reminder>",
        reasoning_meta={
            "content_blocks": [
                {"type": "thinking", "signature": "foreign-signature"},
                {"type": "redacted_thinking", "data": "foreign-redacted"},
            ],
            "response_output": [
                {"type": "reasoning", "id": "rs_foreign", "encrypted_content": "foreign-encrypted"}
            ],
        },
        reasoning_scope=source_scope,
        tool_calls=[
            ToolCall(id="call_alpha", name="read", arguments={"path": "a.py"}),
            ToolCall(id="call_beta", name="read", arguments={"path": "b.py"}),
        ],
    )
    messages = [
        _question("Compare these files."),
        assistant,
        ChatMessage.tool(tool_call_id="call_alpha", name="read", content='{"ok":true}'),
        ChatMessage.tool(tool_call_id="call_beta", name="read", content='{"ok":true}'),
    ]

    request = _full_history(messages, target_scope)

    assert [entry["role"] for entry in request] == ["user", "assistant", "tool", "tool"]
    for key in ("reasoning", "reasoning_meta", "reasoning_scope"):
        assert key not in request[1]
    assert [entry["tool_call_id"] for entry in request[2:]] == ["call_alpha", "call_beta"]
    assert request[1]["content"] == assistant.reasoning
    assert assistant.reasoning_meta is not None
    assert history_request_messages(messages, request) == request


@pytest.mark.parametrize(
    ("replay_policy", "native"),
    [
        (REASONING_REPLAY_FULL_HISTORY, True),
        (REASONING_REPLAY_TOOL_TURNS, False),
        (REASONING_REPLAY_CURRENT_RUN, False),
        (REASONING_REPLAY_NONE, False),
    ],
)
def test_route_switch_uses_a_readable_field_only_for_eligible_history(
    replay_policy: ReasoningReplayPolicy, native: bool
) -> None:
    scope = "other/model::key"
    previous = _reasoning_answer("prior/model", None, usage={"reasoning_tokens": 4000})
    answer = _reasoning_answer("prior/model", "Done.")
    # Recurring message ids and timestamps must not move reasoning-only work past a note.
    answer = replace(answer, id=previous.id)
    messages = [
        _question(),
        ChatMessage.note("Before."),
        previous,
        ChatMessage.note("Context."),
        answer,
    ]
    request = _embed_notes_into_request(
        messages, replay_policy=replay_policy, agent_model=scope, readable_replay=True
    )
    assert [entry["role"] for entry in request] == [
        "user",
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert request[2].get("content") == (None if native else previous.reasoning)
    assert request[4]["content"] == ("Done." if native else "Readable thinking.\n\nDone.")
    for entry in (request[2], request[4]):
        assert entry.get("reasoning") == (previous.reasoning if native else None)
        assert "reasoning_meta" not in entry and REPORTED_REASONING_TOKENS_FIELD not in entry
    assert history_request_messages(messages, request) == request
    assert not notes_missing_from_request(
        messages, request, replay_policy=replay_policy, agent_model=scope
    )
    # Compaction has the actual request but no route policy. The sent
    # reasoning-only turn still separates the two groups of notes.
    assert not notes_missing_from_request(messages, request)


def test_route_switch_keeps_interrupted_work_as_text_and_skips_blank_or_opaque_turns() -> None:
    messages = [
        _question(),
        ChatMessage.assistant(
            model="openai/gpt-5.6-sol",
            content=None,
            reasoning="   ",
            reasoning_meta={"signature": "blank-signature"},
        ),
        ChatMessage.assistant(
            model="openai/gpt-5.6-sol",
            content=None,
            reasoning_meta={"signature": "meta-only-signature"},
        ),
        ChatMessage.assistant(
            model="openai/gpt-5.6-sol",
            content=None,
            reasoning="Incomplete readable work.",
            reasoning_meta={"signature": "incomplete-signature"},
            tool_calls=[ToolCall(id="call_one", name="read", arguments={})],
            interrupted=True,
            interruption_cause="provider",
        ),
        ChatMessage.tool(tool_call_id="call_one", name="read", content='{"ok":true}'),
    ]

    request = _full_history(messages, "anthropic/claude-sonnet-4")

    assert [entry["role"] for entry in request] == ["user", "assistant", "tool"]
    assert request[1]["content"] == "Incomplete readable work."
    assert "signature" not in json.dumps(request)


def test_route_switch_keeps_reasoning_on_a_call_that_needs_a_repaired_result() -> None:
    messages = [
        _question(),
        ChatMessage.assistant(
            model="openai/gpt-5.6-sol",
            content=None,
            reasoning="The Tool result is still needed.",
            reasoning_meta={"signature": "foreign-signature"},
            tool_calls=[ToolCall(id="dangling", name="read", arguments={})],
        ),
    ]

    request = _full_history(messages, "anthropic/claude-sonnet-4")

    assert [entry["role"] for entry in request] == ["user", "assistant", "tool"]
    assert request[2]["tool_call_id"] == "dangling"
    assert "result_unavailable" in request[2]["content"]
    assert request[1]["content"] == "The Tool result is still needed."


def test_route_switch_projects_unconsumed_tool_reasoning_across_compaction() -> None:
    messages = [
        _question("Old question"),
        ChatMessage.assistant(
            model="openai/gpt-5.6-sol::api-key",
            content=None,
            reasoning="Use the Tool output after Compaction.",
            reasoning_meta={"signature": "foreign-signature"},
            reasoning_scope="openai/gpt-5.6-sol::api-key:work",
            tool_calls=[ToolCall(id="call_one", name="read", arguments={})],
        ),
        ChatMessage.tool(tool_call_id="call_one", name="read", content='{"ok":true}'),
        ChatMessage.compaction_checkpoint(
            summary="Earlier context.", projection=[], compacted_token_count=10
        ),
    ]

    request = _full_history(
        effective_compaction_messages(messages), "anthropic/claude-sonnet-4::api-key"
    )

    assert [entry["role"] for entry in request] == ["user", "assistant", "tool"]
    assert "Earlier context." in request[0]["content"]
    assert request[2]["tool_call_id"] == "call_one"
    assert request[1]["content"] == "Use the Tool output after Compaction."
    assert "foreign-signature" not in json.dumps(request)


def test_rebuilt_requests_restore_reasoning_only_for_live_in_run_turns() -> None:
    def turn(identifier: str, call: str, **reasoning: Any) -> dict[str, Any]:
        return {
            "id": identifier,
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": call, "name": "read", "arguments": {}}],
            **reasoning,
        }

    live = [
        turn("assistant-one", "call_one", reasoning="First step.", reasoning_meta={"s": "one"}),
        {"id": "tool-one", "role": "tool", "tool_call_id": "call_one", "content": "{}"},
        turn("assistant-one", "call_one", reasoning="Second step.", reasoning_meta={"s": "two"}),
    ]
    live[0][REPORTED_REASONING_TOKENS_FIELD] = 999
    live[2][REPORTED_REASONING_TOKENS_FIELD] = 0
    rebuilt = [
        {"role": "user", "content": "<system-reminder>\nSummary.\n</system-reminder>"},
        turn("assistant-one", "call_one"),
        turn("assistant-one", "call_one"),
        {"id": "tool-one", "role": "tool", "tool_call_id": "call_one", "content": "{}"},
        turn("assistant-one", "call_one"),
    ]

    restored = _restore_in_run_assistant_reasoning(rebuilt, live)

    assert [entry.get("reasoning") for entry in restored] == [
        None,
        None,
        "First step.",
        None,
        "Second step.",
    ]
    assert restored[4]["reasoning_meta"] == {"s": "two"}
    assert [entry.get(REPORTED_REASONING_TOKENS_FIELD) for entry in restored] == [
        None,
        None,
        999,
        None,
        0,
    ]


@pytest.mark.parametrize(
    ("response", "content", "reasoning"),
    [
        ({"content": "bad \ud800 pair"}, "bad \ufffd pair", None),
        ({"reasoning": "trace \udfff end", "content": "ok"}, "ok", "trace \ufffd end"),
        ({"content": "héllo wörld 🎉", "reasoning": "cléan"}, "héllo wörld 🎉", "cléan"),
        (
            {"content": "Answer </think> literally", "reasoning": "Plan"},
            "Answer </think> literally",
            "Plan",
        ),
        ({"content": "<think>An example</think>"}, "<think>An example</think>", None),
        (
            {"content": "<reasoning_history>literal</reasoning_history>"},
            "<reasoning_history>literal</reasoning_history>",
            None,
        ),
    ],
    ids=[
        "content-surrogate",
        "reasoning-surrogate",
        "unicode",
        "closing-tag",
        "leading-tag",
        "history-tag",
    ],
)
def test_response_ingestion_preserves_finalized_boundaries_and_replaces_surrogates(
    response: dict[str, Any], content: str | None, reasoning: str | None
) -> None:
    message = _assistant_message_from_response("ollama-cloud/qwen", response)

    assert (message.content, message.reasoning) == (content, reasoning)


@pytest.mark.parametrize(
    ("phase", "expected"), [(None, "commentary\ufffd"), ("final\ud800", "final\ufffd")]
)
def test_response_ingestion_repairs_native_metadata_and_the_selected_phase(
    phase: str | None, expected: str
) -> None:
    output = [{"type": "message", "phase": "commentary\udcff", "text": "🎉\ud800"}]
    message = _assistant_message_from_response(
        "openai/gpt-4.1", {"phase": phase, "reasoning_meta": {"response_output": output}}
    )

    assert message.phase == expected
    assert message.reasoning_meta == {
        "response_output": [{"type": "message", "phase": "commentary\ufffd", "text": "🎉\ufffd"}]
    }


def test_response_ingestion_keeps_reasoning_timing_only_with_reasoning() -> None:
    timing = dict(FIXED_TIMING)

    with_reasoning = _assistant_message_from_response(
        "openai/gpt-4.1",
        {"content": "Answer", "reasoning": "Thought", "reasoning_timing": timing},
        reasoning_timing=timing,
    )
    bare = _assistant_message_from_response(
        "openai/gpt-4.1", {"content": "Answer", "reasoning_timing": timing}, reasoning_timing=timing
    )

    assert with_reasoning.reasoning_timing == timing
    assert bare.reasoning_timing is None
