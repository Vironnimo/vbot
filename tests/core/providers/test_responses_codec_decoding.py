"""Stateless Responses decoding: non-stream normalization, SSE deltas, usage, and errors."""

from __future__ import annotations

from typing import Any

import pytest

from core.chat.messages import final_answer_text
from core.chat.streaming import StreamingAccumulator
from core.providers._responses_wire import (
    ResponsesStreamState,
    iter_responses_sse_deltas_with_state,
    normalize_responses_response,
)
from core.providers.adapter import (
    TERMINAL_OUTCOME_CONTENT_FILTERED,
    TERMINAL_OUTCOME_ERROR,
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
)
from core.providers.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from tests.core.chat.assistant_turn_test_support import assistant_turn_from_response
from tests.core.providers.responses_test_support import decode_responses_sse, sse_event

_FINISH_STOP = {"type": "finish", "reason": TERMINAL_OUTCOME_STOP}
_FINISH_TOOL_CALLS = {"type": "finish", "reason": TERMINAL_OUTCOME_TOOL_CALLS}
_SUMMARY_ITEM = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Need docs lookup."}],
    "encrypted_content": "opaque",
}


def _tool_delta(call_id: str, name: str = "", arguments: str = "") -> dict[str, str]:
    return {
        "type": "tool_call_delta",
        "id": call_id,
        "name_delta": name,
        "arguments_delta": arguments,
    }


def _summary_delta(text: str) -> dict[str, Any]:
    return {"type": "reasoning_delta", "text": text, "summary_index": 0, "summary_text": text}


def _completion_meta(response_id: str, output: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``reasoning_meta`` delta a completion with reasoning items emits."""

    return {
        "type": "reasoning_meta",
        "reasoning_meta": {
            "response_id": response_id,
            "response_output": output,
            "reasoning_items": [item for item in output if item["type"] == "reasoning"],
            "encrypted_content": ["opaque"],
        },
    }


def _completed(response: dict[str, Any]) -> str:
    return sse_event("response.completed", {"response": {"status": "completed", **response}})


def _function_call(call_id: str, name: str, arguments: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        **fields,
    }


# ---------------------------------------------------------------------------
# Non-stream normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["completed", "done", "deltas"])
def test_refusal_is_visible_once_with_or_without_streamed_fragments(mode: str) -> None:
    output = [{"type": "message", "content": [{"type": "refusal", "refusal": "Cannot help."}]}]
    response = {"status": "completed", "output": output}
    assert normalize_responses_response(response)["content"] == "Cannot help."
    lines = []
    if mode == "deltas":
        lines.extend(
            [
                sse_event(
                    "response.refusal.delta",
                    {"output_index": 0, "content_index": 0, "delta": "Cannot "},
                ),
                sse_event(
                    "response.refusal.delta",
                    {"output_index": 0, "content_index": 0, "delta": "help."},
                ),
                sse_event(
                    "response.refusal.done",
                    {"output_index": 0, "content_index": 0, "refusal": "Cannot help."},
                ),
            ]
        )
    elif mode == "done":
        lines.append(
            sse_event(
                "response.refusal.done",
                {"output_index": 0, "content_index": 0, "refusal": "Cannot help."},
            )
        )
    if mode == "completed":
        lines.append(sse_event("response.output_item.done", {"output_index": 0, "item": output[0]}))
    lines.append(_completed(response))
    accumulator = StreamingAccumulator()
    for delta in decode_responses_sse(lines):
        accumulator.add_delta(delta)
    assert accumulator.finalize_assistant_fields().content == "Cannot help."


@pytest.mark.parametrize(
    "completion", ["output_text.done", "content_part.done", "output_item.done"]
)
def test_completed_text_parts_precede_later_deltas_even_when_their_text_repeats(
    completion: str,
) -> None:
    first = {"type": "output_text", "text": "Alpha"}
    repeated = {"type": "output_text", "text": "Beta"}
    item = {"type": "message", "content": [first, repeated]}
    part = {"output_index": 0, "content_index": 0}
    lines = [sse_event("response.output_text.delta", {**part, "delta": "Al"})]
    if completion == "output_item.done":
        lines.append(sse_event("response.output_item.done", {"output_index": 0, "item": item}))
    else:
        snapshot = {"text": "Alpha"} if completion == "output_text.done" else {"part": first}
        lines.extend(
            [
                sse_event(f"response.{completion}", {**part, **snapshot}),
                sse_event(
                    "response.output_text.delta", {**part, "content_index": 1, "delta": "Beta"}
                ),
                sse_event("response.output_item.done", {"output_index": 0, "item": item}),
            ]
        )
    lines.extend(
        [
            sse_event("response.output_text.delta", {**part, "output_index": 1, "delta": "Beta"}),
            sse_event("response.output_text.done", {**part, "output_index": 1, "text": "Beta"}),
            _completed({"output": [item] if completion == "output_item.done" else []}),
        ]
    )
    state = ResponsesStreamState()
    accumulator = StreamingAccumulator()
    for delta in decode_responses_sse(lines, state):
        accumulator.add_delta(delta)
    assert accumulator.finalize_assistant_fields().content == "AlphaBetaBeta"
    normalized = state.normalized_response()
    assert normalized["content"] == "AlphaBetaBeta"
    assert normalized["reasoning_meta"]["response_output"] == [
        item,
        {"type": "message", "role": "assistant", "content": [repeated]},
    ]


@pytest.mark.parametrize("separate_messages", [False, True])
def test_complete_answer_restores_missing_earlier_parts_in_order(separate_messages: bool) -> None:
    parts = [{"type": "output_text", "text": text} for text in ("Start. ", "Middle. ", "End.")]
    messages: list[dict[str, Any]] = [
        {"type": "message", "id": f"msg_{i}", "status": "completed", "content": content}
        for i, content in enumerate([[part] for part in parts] if separate_messages else [parts])
    ]
    lines = [
        sse_event(
            "response.output_text.delta",
            {"output_index": i, "content_index": j, "delta": part["text"]},
        )
        for i, message in enumerate(messages)
        for j, part in enumerate(message["content"])
        if part["text"] != ("Middle. " if separate_messages else "Start. ")
    ]
    response = {"status": "completed", "output": messages, "usage": {"output_tokens": 9}}
    lines.append(_completed(response))
    state = ResponsesStreamState()
    accumulator = StreamingAccumulator()
    for delta in decode_responses_sse(lines, state):
        accumulator.add_delta(delta)
    buffered = normalize_responses_response(response)
    for result in (
        state.normalized_response(),
        accumulator.finalize_assistant_fields().to_response_dict(),
    ):
        assert result["content"] == buffered["content"] == "Start. Middle. End."
        assert result["usage"] == buffered["usage"]
        assert result["reasoning_meta"] == buffered["reasoning_meta"]


@pytest.mark.parametrize(
    ("final", "expected"),
    [
        ({"content": "Friday"}, "Friday"),
        ({"content": ""}, None),
        ({"content": "Unconfirmed", "status": "in_progress"}, None),
        (None, None),
    ],
)
def test_commentary_stays_in_replay_and_only_a_final_answer_is_deliverable(
    final: dict[str, str] | None,
    expected: str | None,
) -> None:
    items = [{"type": "message", "phase": "commentary", "content": "Draft"}]
    if final is not None:
        items.append({"type": "message", "phase": "final_answer", **final})
        # An unusable final item is most dangerous when it comes first.
        if expected is None:
            items.reverse()
    response = {"status": "completed", "output": items}
    lines = []
    for i, item in enumerate(items):
        lines.append(
            sse_event(
                "response.output_item.added",
                {
                    "output_index": i,
                    "item": {**item, "content": []},
                },
            )
        )
        lines.append(
            sse_event("response.output_text.delta", {"output_index": i, "delta": item["content"]})
        )
    state = ResponsesStreamState()
    accumulator = StreamingAccumulator()
    starts = []
    for delta in decode_responses_sse([*lines, _completed(response)], state):
        for visible in accumulator.add_delta(delta):
            if visible.payload.get("starts_message"):
                starts.append(visible.payload["content_delta"])
    assert starts == ([expected] if expected else [])
    if expected:
        # The final snapshot alone can supply both the rest of the draft and the answer.
        backfill = decode_responses_sse(
            [
                sse_event("response.output_text.delta", {"output_index": 0, "delta": "Dr"}),
                _completed(response),
            ]
        )
        assert [
            (delta["text"], delta.get("starts_message", False))
            for delta in backfill
            if delta["type"] == "content_delta"
        ] == [("Dr", False), ("aft", False), (expected, True)]
    for normalized in (
        normalize_responses_response(response),
        state.normalized_response(),
        accumulator.finalize_assistant_fields().to_response_dict(),
    ):
        turn = assistant_turn_from_response("openai/gpt-4.1", normalized)
        assert turn.phase == ("final_answer" if expected else "commentary")
        assert final_answer_text(turn) == expected
        assert turn.display_fields().get("commentary") == (["Draft"] if expected else None)
        assert turn.reasoning_meta == {"response_output": items}


def test_refusal_blocks_are_not_reasoning() -> None:
    response = {
        "output": [
            {"type": "reasoning", "content": [{"type": "refusal", "refusal": "Not reasoning"}]}
        ]
    }
    assert normalize_responses_response(response)["reasoning"] is None


@pytest.mark.parametrize(("prefix", "wrapped"), [("", False), ("Gate", True), ("Gate North", True)])
def test_failed_response_emits_partial_text_and_usage_before_the_original_error(
    prefix: str,
    wrapped: bool,
) -> None:
    state = ResponsesStreamState()
    message = {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": "Gate North",
    }
    response = {
        "status": "failed",
        "error": {"code": "server_error", "message": "failed"},
        "output": [
            message,
            {**message, "status": "in_progress", "content": "draft"},
            _function_call("ignored", "write", "{}", status="completed"),
        ],
        "usage": {"input_tokens": 1000, "output_tokens": 250},
    }
    data = {"status": 503, "response": response} if wrapped else {**response, "status_code": 503}
    event = sse_event("response.failed", {**data, "headers": {"retry-after": "9"}})
    lines = [sse_event("response.output_text.delta", {"delta": prefix})] if prefix else []
    deltas = []
    with pytest.raises(ProviderError) as caught:
        for delta in iter_responses_sse_deltas_with_state([*lines, event], state):
            deltas.append(delta)
    assert all(delta["type"] == "content_delta" for delta in deltas[:-1])
    assert "".join(delta["text"] for delta in deltas[:-1]) == "Gate North"
    assert deltas[-1] == {"type": "usage", "input_tokens": 1000, "output_tokens": 250}
    assert caught.value.retryable
    assert (caught.value.status_code, caught.value.retry_after) == (503, 9)
    assert state.usage == {"input_tokens": 1000, "output_tokens": 250}


def test_normalize_response_maps_text_reasoning_tool_calls_and_usage() -> None:
    reasoning_item = {**_SUMMARY_ITEM, "summary": [{"type": "summary_text", "text": "Considered."}]}
    response = {
        "id": "resp_1",
        "output": [
            reasoning_item,
            {"type": []},
            {
                "type": "message",
                "content": [{"type": {}}, {"type": "output_text", "text": "Done."}],
            },
            _function_call("call_1", "search", '{"q":"docs"}'),
        ],
        "usage": {"input_tokens": 11, "output_tokens": 7},
    }

    assert normalize_responses_response(response) == {
        "terminal_outcome": TERMINAL_OUTCOME_UNKNOWN,
        "role": "assistant",
        "content": "Done.",
        "reasoning": "Considered.",
        "reasoning_summary": ["Considered."],
        "reasoning_meta": {
            "response_id": "resp_1",
            "response_output": response["output"],
            "reasoning_items": [reasoning_item],
            "encrypted_content": ["opaque"],
        },
        "tool_calls": [{"id": "call_1", "name": "search", "arguments": {"q": "docs"}}],
        "usage": {"input_tokens": 11, "output_tokens": 7},
    }


def test_normalize_response_reads_reasoning_text_from_content_blocks() -> None:
    reasoning_item = {
        "type": "reasoning",
        "id": "rs_1",
        "content": [{"type": "reasoning_text", "text": "Need docs lookup."}],
        "encrypted_content": "opaque",
    }

    normalized = normalize_responses_response({"id": "resp_1", "output": [reasoning_item]})

    assert normalized["reasoning"] == "Need docs lookup."
    assert normalized["reasoning_meta"] == {
        "response_id": "resp_1",
        "response_output": [reasoning_item],
        "reasoning_items": [reasoning_item],
        "encrypted_content": ["opaque"],
    }


def _call_facts(tool_call: dict[str, Any]) -> dict[str, Any]:
    """Tool call fields without the generated recovery ids and rejection prose."""

    facts: dict[str, Any] = {
        key: tool_call[key] for key in ("name", "arguments") if key in tool_call
    }
    if not tool_call["id"].startswith("tool_call_recovered_"):
        facts["id"] = tool_call["id"]
    if "rejection" in tool_call:
        facts["rejection"] = tool_call["rejection"]["code"]
    if "argument_sequence_index" in tool_call:
        facts["sequence"] = tool_call["argument_sequence_index"]
    return facts


_SEARCH_CALL = {"id": "call_1", "name": "search", "arguments": {"q": "docs"}}


@pytest.mark.parametrize(
    ("output", "expected_calls"),
    [
        pytest.param(
            _function_call("call_1", "search", '{"q":"docs"}'),
            [_SEARCH_CALL],
            id="collapsed-single-output-item",
        ),
        pytest.param(
            [
                _SUMMARY_ITEM,
                {"type": "function_call", "name": "read", "arguments": "{}"},
                {"type": "function_call", "name": "search", "arguments": '{"q":"docs"}'},
                {"type": "function_call", "call_id": "broken"},
            ],
            [
                {"id": "tool_call_1", "name": "read", "arguments": {}},
                {**_SEARCH_CALL, "id": "tool_call_2"},
                {
                    "id": "broken",
                    "name": "invalid_tool_call",
                    "arguments": {},
                    "rejection": "malformed_tool_call",
                },
            ],
            id="idless-calls-and-empty-attempt-keep-their-positions",
        ),
        pytest.param(
            [
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "search",
                    "arguments": {"q": "docs"},
                },
                {
                    "type": "function_call",
                    "call_id": "bad",
                    "name": "search",
                    "arguments": ["docs"],
                },
            ],
            [
                _SEARCH_CALL,
                {
                    "id": "bad",
                    "name": "search",
                    "arguments": {},
                    "rejection": "malformed_tool_arguments",
                },
            ],
            id="structured-arguments-and-malformed-sibling",
        ),
        pytest.param(
            [
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "function": {"name": "search", "arguments": '{"q":"docs"}'},
                }
            ],
            [_SEARCH_CALL],
            id="nested-function-only",
        ),
        pytest.param(
            [
                _function_call(
                    "call_1",
                    "",
                    "",
                    id="fc_1",
                    function={"name": "search", "arguments": '{"q":"docs"}'},
                )
            ],
            [_SEARCH_CALL],
            id="blank-top-level-defers-to-nested-function",
        ),
        pytest.param(
            [
                _function_call(
                    "call_1",
                    "tool",
                    "",
                    id="fc_1",
                    function={"name": "bash", "arguments": '{"command":"pwd"}'},
                )
            ],
            [{"id": "call_1", "name": "bash", "arguments": {"command": "pwd"}}],
            id="placeholder-name-defers-to-nested-function",
        ),
        pytest.param(
            [
                _function_call("call_bad", "search", "{not json"),
                _function_call("call_ok", "read_file", '{"path":"README.md"}'),
            ],
            [
                {
                    "id": "call_bad",
                    "name": "search",
                    "arguments": {},
                    "rejection": "malformed_tool_arguments",
                },
                {"id": "call_ok", "name": "read_file", "arguments": {"path": "README.md"}},
            ],
            id="malformed-arguments-rejected-and-valid-sibling-kept",
        ),
        pytest.param(
            [_function_call("call_batch", "bash", '{"command":"echo one"}{"command":"echo two"}')],
            [
                {
                    "id": "call_batch",
                    "name": "bash",
                    "arguments": {"command": "echo one"},
                    "sequence": 0,
                },
                {"name": "bash", "arguments": {"command": "echo two"}, "sequence": 1},
            ],
            id="consecutive-argument-objects-recovered",
        ),
    ],
)
def test_normalize_response_extracts_tool_calls(
    output: Any, expected_calls: list[dict[str, Any]]
) -> None:
    tool_calls = normalize_responses_response({"output": output})["tool_calls"]

    assert [_call_facts(call) for call in tool_calls] == expected_calls
    accumulator = StreamingAccumulator()
    state = ResponsesStreamState()
    for delta in decode_responses_sse([_completed({"output": output})], state):
        accumulator.add_delta(delta)
    streamed = accumulator.finalize_assistant_fields().tool_calls or []
    assert [_call_facts(call) for call in streamed] == expected_calls
    assert [
        _call_facts(call) for call in state.normalized_response()["tool_calls"]
    ] == expected_calls


@pytest.mark.parametrize(
    ("status", "reason", "outcome"),
    [
        ("incomplete", "max_output_tokens", TERMINAL_OUTCOME_OUTPUT_TRUNCATED),
        ("incomplete", "content_filter", TERMINAL_OUTCOME_CONTENT_FILTERED),
        ("incomplete", "other", TERMINAL_OUTCOME_UNKNOWN),
        pytest.param(
            "incomplete", ["content_filter"], TERMINAL_OUTCOME_UNKNOWN, id="malformed-reason"
        ),
        ("failed", "", TERMINAL_OUTCOME_ERROR),
        ("completed", "", TERMINAL_OUTCOME_TOOL_CALLS),
        (None, "", TERMINAL_OUTCOME_UNKNOWN),
    ],
)
def test_normalize_response_terminal_outcome_guards_incomplete_calls(
    status: str | None, reason: str | list[str], outcome: str
) -> None:
    response = {
        "status": status,
        "incomplete_details": {"reason": reason},
        "output": [_function_call("first", "write", "{}"), _function_call("second", "read", "{}")],
    }
    normalized = normalize_responses_response(response)
    assert normalized["terminal_outcome"] == outcome

    # Both Calls arrive with the terminal event. Even a complete first Call
    # must wait for the outcome while Chat consumes the second Call's delta.
    state = ResponsesStreamState()
    accumulator = StreamingAccumulator()
    for delta in decode_responses_sse([_completed(response)], state):
        accumulator.add_delta(delta)
        if accumulator.finish_reason is None:
            assert accumulator.take_completed_tool_calls() == []
    assert state.normalized_response()["terminal_outcome"] == accumulator.finish_reason == outcome
    calls = normalized["tool_calls"]
    assert accumulator.finalize_assistant_fields().tool_calls == calls
    assert accumulator.take_completed_tool_calls() == (
        calls if outcome == TERMINAL_OUTCOME_TOOL_CALLS else []
    )


@pytest.mark.parametrize(
    ("status", "outcome"),
    [("incomplete", TERMINAL_OUTCOME_OUTPUT_TRUNCATED), ("completed", TERMINAL_OUTCOME_UNKNOWN)],
)
def test_an_unfinished_item_does_not_start_when_the_next_call_arrives(
    status: str, outcome: str
) -> None:
    calls = [
        _function_call("first", "write", "{}", status="incomplete"),
        _function_call("second", "read", "{}", status="completed"),
    ]
    lines = [
        sse_event("response.output_item.done", {"output_index": index, "item": item})
        for index, item in enumerate(calls)
    ]
    response: dict[str, Any] = {"status": status, "output": calls}
    if status == "incomplete":
        response["incomplete_details"] = {"reason": "max_output_tokens"}
    lines.append(sse_event(f"response.{status}", {"response": response}))
    accumulator = StreamingAccumulator()
    for delta in decode_responses_sse(lines):
        accumulator.add_delta(delta)
        assert accumulator.take_completed_tool_calls() == []
    normalized = normalize_responses_response(response)
    assert accumulator.finish_reason == normalized["terminal_outcome"] == outcome
    assert accumulator.finalize_assistant_fields().tool_calls == normalized["tool_calls"]


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        pytest.param(
            {
                "input_tokens": 11,
                "output_tokens": 7,
                "input_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 2},
                "output_tokens_details": {"reasoning_tokens": 5},
            },
            {
                "input_tokens": 11,
                "output_tokens": 7,
                "cache_read_tokens": 8,
                "cache_write_tokens": 2,
                "reasoning_tokens": 5,
            },
            id="token-details",
        ),
        pytest.param(
            {
                "input_tokens": 11,
                "output_tokens": 7,
                "input_tokens_details": {"cached_tokens": 12, "cache_write_tokens": 2},
                "output_tokens_details": {"reasoning_tokens": 8},
            },
            {"input_tokens": 11, "output_tokens": 7, "cache_write_tokens": 2},
            id="only-impossible-subsets-are-dropped",
        ),
        pytest.param(
            {
                "input_tokens": 11,
                "output_tokens": 7,
                "input_tokens_details": {"cached_tokens": None},
            },
            {"input_tokens": 11, "output_tokens": 7},
            id="non-int-cached-tokens-ignored",
        ),
        pytest.param({"input_tokens": 0}, {"input_tokens": 0}, id="real-zero-kept"),
        pytest.param(
            {"prompt_tokens": 12, "cached_tokens": 7, "cache_creation_input_tokens": 2},
            {"input_tokens": 12, "cache_read_tokens": 7, "cache_write_tokens": 2},
            id="chat-usage-aliases",
        ),
        pytest.param(
            {
                "input_tokens": 20,
                "prompt_tokens": 20,
                "cache_read_input_tokens": 8,
                "cache_creation_input_tokens": 2,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": None},
            },
            {"input_tokens": 20, "cache_read_tokens": 0, "cache_write_tokens": 2},
            id="responses-zero-wins-independent-chat-write-fallback",
        ),
        pytest.param(
            {"input_tokens": 3, "cache_read_input_tokens": 9},
            {"input_tokens": 3},
            id="messages-counters-without-chat-total-have-different-semantics",
        ),
        pytest.param({"completion_tokens": 7}, {"output_tokens": 7}, id="completion-tokens-alias"),
        pytest.param(
            {"input_tokens_details": {"cached_tokens": 2}},
            {"cache_read_tokens": 2},
            id="details-without-counters",
        ),
    ],
)
def test_normalize_response_usage(usage: dict[str, Any], expected: dict[str, int] | None) -> None:
    assert normalize_responses_response({"usage": usage}).get("usage") == expected


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        pytest.param(
            {"input_tokens": 17, "output_tokens": "12"},
            {"input_tokens": 17},
            id="non-int-output",
        ),
        pytest.param(
            {"input_tokens": True, "output_tokens": 17},
            {"output_tokens": 17},
            id="bool-input",
        ),
        pytest.param(
            {"input_tokens": 17, "output_tokens": -1},
            {"input_tokens": 17},
            id="negative-output",
        ),
        pytest.param(
            {"input_tokens": 2**62, "prompt_tokens": 0, "output_tokens": 11},
            {"input_tokens": 0, "output_tokens": 11},
            id="oversized-primary-falls-back-to-reported-zero",
        ),
        pytest.param(
            {
                "output_tokens": 2**62,
                "completion_tokens": 3,
                "prompt_tokens_details": {"cache_write_tokens": 2},
                "output_tokens_details": {"reasoning_tokens": 1},
            },
            {"output_tokens": 3, "cache_write_tokens": 2, "reasoning_tokens": 1},
            id="output-and-cache-details-use-independent-aliases",
        ),
    ],
)
def test_usage_keeps_only_valid_counters_in_responses_and_streams(
    usage: dict[str, Any], expected: dict[str, int]
) -> None:
    response = {
        "status": "completed",
        "output": [],
        "usage": {**usage, "input_tokens_details": {"cached_tokens": 4}},
    }
    if expected.get("input_tokens") != 0:
        expected = {**expected, "cache_read_tokens": 4}

    assert normalize_responses_response(response)["usage"] == expected
    accumulator = StreamingAccumulator()
    for delta in decode_responses_sse([_completed(response)]):
        accumulator.add_delta(delta)
    assert accumulator.finalize_assistant_fields().usage == expected


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


def test_stream_decodes_text_reasoning_tool_calls_usage_and_finish() -> None:
    reasoning_item = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}
    lines = [
        sse_event("response.output_text.delta", {"delta": "Hel"}),
        sse_event("response.reasoning_summary_text.delta", {"delta": "Thinking"}),
        sse_event(
            "response.output_item.added",
            {"item": {"type": "function_call", "call_id": "call_1", "name": "search"}},
        ),
        sse_event("response.function_call_arguments.delta", {"item_id": "call_1", "delta": '{"q"'}),
        sse_event(
            "response.function_call_arguments.delta", {"item_id": "call_1", "delta": ':"docs"}'}
        ),
        sse_event("response.output_item.done", {"item": reasoning_item}),
        _completed(
            {
                "id": "resp_1",
                "output": [reasoning_item],
                "usage": {
                    "input_tokens": 5,
                    "output_tokens": 3,
                    "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 1},
                    "output_tokens_details": {"reasoning_tokens": 2},
                },
            }
        ),
        "data: [DONE]\n\n",
    ]

    decoded = decode_responses_sse(lines)
    assert decode_responses_sse("".join(lines).splitlines()) == decoded
    assert decoded == [
        {"type": "content_delta", "text": "Hel"},
        _summary_delta("Thinking"),
        _tool_delta("call_1", name="search"),
        _tool_delta("call_1", arguments='{"q"'),
        _tool_delta("call_1", arguments=':"docs"}'),
        {"type": "reasoning_meta", "reasoning_meta": {"reasoning_items": [reasoning_item]}},
        _completion_meta("resp_1", [reasoning_item]),
        {
            "type": "usage",
            "input_tokens": 5,
            "output_tokens": 3,
            "cache_read_tokens": 2,
            "cache_write_tokens": 1,
            "reasoning_tokens": 2,
        },
        _FINISH_TOOL_CALLS,
    ]


_NESTED_SEARCH_ITEM = _function_call(
    "call_1", "", "", id="fc_1", function={"name": "search", "arguments": '{"q":"docs"}'}
)
_PLACEHOLDER_BASH_ITEM = _function_call(
    "call_1", "tool", "", id="fc_1", function={"name": "bash", "arguments": '{"command":"pwd"}'}
)
_PARTIAL_MESSAGE = {"type": "message", "id": "msg_1", "role": "assistant", "content": []}
_EARLIER_MESSAGE = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "Almost"}],
}
_FINAL_MESSAGE = {
    **_PARTIAL_MESSAGE,
    "phase": "final_answer",
    "content": [{"type": "output_text", "text": "Done"}],
}
_EARLIER_THEN_FINAL = [
    {"type": "content_delta", "text": "Almost"},
    {"type": "content_delta", "text": "Done", "streamed": False},
    {
        "type": "reasoning_meta",
        "reasoning_meta": {"response_output": [_EARLIER_MESSAGE, _FINAL_MESSAGE]},
    },
    _FINISH_STOP,
]
_READ_ITEM = _function_call("call", "read", "", id="item")
_DOCS_SEARCH = _function_call("call_1", "search", '{"q":"docs"}', id="fc_1")
_INCOMPLETE_WRITE = _function_call("call_incomplete", "write", '{"path":"partial')


def _added(item: dict[str, Any], **fields: Any) -> str:
    return sse_event("response.output_item.added", {**fields, "item": item})


def _arguments(delta: str, **fields: Any) -> str:
    return sse_event("response.function_call_arguments.delta", {**fields, "delta": delta})


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        pytest.param(
            [sse_event("response.reasoning.delta", {"delta": "Thinking"})],
            [{"type": "reasoning_delta", "text": "Thinking"}],
            id="openrouter-reasoning-delta",
        ),
        pytest.param(
            [sse_event("response.unrecognized", {"type": "response.unrecognized", "value": 1})],
            [],
            id="unknown-event-ignored",
        ),
        pytest.param(
            [
                _added(
                    {"type": "function_call", "call_id": "call_stable", "name": "search"},
                    output_index=0,
                ),
                _arguments('{"q"', output_index=0),
                _arguments(':"docs"}', output_index=0),
                _completed({"output": [{"type": "function_call", "call_id": "call_stable"}]}),
            ],
            [
                _tool_delta("call_stable", name="search"),
                _tool_delta("call_stable", arguments='{"q"'),
                _tool_delta("call_stable", arguments=':"docs"}'),
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_output": [{"type": "function_call", "call_id": "call_stable"}]
                    },
                },
                _FINISH_TOOL_CALLS,
            ],
            id="output-index-only-deltas-keep-the-call-id",
        ),
        pytest.param(
            [
                _added(
                    {"type": "function_call", "call_id": "call_1", "function": {"name": "search"}}
                ),
                sse_event("response.reasoning_summary_text.delta", {"delta": "Need docs lookup."}),
                _completed(
                    {
                        "id": "resp_1",
                        "output": [_SUMMARY_ITEM],
                        "usage": {"input_tokens": 1, "output_tokens": 2},
                    }
                ),
            ],
            [
                _tool_delta("call_1", name="search"),
                _summary_delta("Need docs lookup."),
                _completion_meta("resp_1", [_SUMMARY_ITEM]),
                {"type": "usage", "input_tokens": 1, "output_tokens": 2},
                _FINISH_TOOL_CALLS,
            ],
            id="nested-item-name-and-streamed-call-finish-with-tool-calls",
        ),
        pytest.param(
            [
                _added(_NESTED_SEARCH_ITEM, output_index=0),
                _arguments('{"q":"docs"}', output_index=0, item_id="fc_1", call_id="call_1"),
                _completed({}),
            ],
            [
                _tool_delta("call_1", name="search", arguments='{"q":"docs"}'),
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_output": [{**_NESTED_SEARCH_ITEM, "arguments": '{"q":"docs"}'}]
                    },
                },
                _FINISH_TOOL_CALLS,
            ],
            id="replayed-argument-delta-deduplicated",
        ),
        pytest.param(
            [
                _added(
                    _function_call("call_1", "", "", id="fc_1", function={"name": "search"}),
                    output_index=0,
                ),
                _arguments('{"q":"docs"}', item_id="fc_1"),
            ],
            [
                _tool_delta("call_1", name="search"),
                _tool_delta("call_1", arguments='{"q":"docs"}'),
            ],
            id="item-id-only-delta-resolves-the-call-id",
        ),
        pytest.param(
            [
                _added(_PLACEHOLDER_BASH_ITEM, output_index=0),
                _arguments('{"command":"pwd"}', item_id="fc_1"),
                _completed({"id": "resp_1", "output": []}),
            ],
            [
                _tool_delta("call_1", name="bash", arguments='{"command":"pwd"}'),
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_id": "resp_1",
                        "response_output": [
                            {**_PLACEHOLDER_BASH_ITEM, "arguments": '{"command":"pwd"}'}
                        ],
                    },
                },
                _FINISH_TOOL_CALLS,
            ],
            id="placeholder-name-and-replayed-arguments-emit-one-call",
        ),
        pytest.param(
            [
                _added(
                    {
                        "type": "function_call",
                        "call_id": "call_stable",
                        "function": {"name": "search", "arguments": '{"q"'},
                    },
                    output_index=0,
                ),
                _arguments('{"q":"docs"}', output_index=0, call_id="call_stable"),
                _completed({}),
            ],
            [
                _tool_delta("call_stable", name="search", arguments='{"q"'),
                _tool_delta("call_stable", arguments=':"docs"}'),
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_output": [
                            {
                                "type": "function_call",
                                "call_id": "call_stable",
                                "arguments": '{"q":"docs"}',
                                "function": {"name": "search", "arguments": '{"q":"docs"}'},
                            }
                        ]
                    },
                },
                _FINISH_TOOL_CALLS,
            ],
            id="only-the-missing-argument-suffix-is-backfilled",
        ),
        pytest.param(
            [
                _added(_function_call("call_1", "search", '{"q"', id="fc_1"), output_index=0),
                _arguments(':"docs"}', item_id="fc_1"),
                sse_event("response.output_item.done", {"output_index": 0, "item": _DOCS_SEARCH}),
                _completed({"output": [_DOCS_SEARCH]}),
            ],
            [
                _tool_delta("call_1", name="search", arguments='{"q"'),
                _tool_delta("call_1", arguments=':"docs"}'),
                {"type": "reasoning_meta", "reasoning_meta": {"response_output": [_DOCS_SEARCH]}},
                _FINISH_TOOL_CALLS,
            ],
            id="first-delta-continues-a-partial-item-snapshot",
        ),
        pytest.param(
            [
                _added(_function_call("call_1", "search", "", id="fc_1"), output_index=0),
                _arguments('{"q"', item_id="fc_1"),
                sse_event(
                    "response.function_call_arguments.done",
                    {"item_id": "other", "output_index": 0, "arguments": '{"q":"wrong"}'},
                ),
                sse_event(
                    "response.function_call_arguments.done",
                    {"item_id": "fc_1", "output_index": 0, "arguments": '{"q":"docs"}'},
                ),
                _completed({"output": []}),
            ],
            [
                _tool_delta("call_1", name="search"),
                _tool_delta("call_1", arguments='{"q"'),
                {**_tool_delta("call_1", arguments=':"docs"}'), "streamed": False},
                {"type": "reasoning_meta", "reasoning_meta": {"response_output": [_DOCS_SEARCH]}},
                _FINISH_TOOL_CALLS,
            ],
            id="argument-snapshot-fills-only-its-own-call-without-releasing-it",
        ),
        pytest.param(
            [
                _added(_function_call("call_1", "search", '{"q"', id="fc_1")),
                sse_event("response.function_call_arguments.done", {"item_id": "fc_1"}),
                sse_event(
                    "response.output_item.done", {"item": {**_DOCS_SEARCH, "status": "completed"}}
                ),
            ],
            [
                _tool_delta("call_1", name="search", arguments='{"q"'),
                {**_tool_delta("call_1", arguments=':"docs"}'), "streamed": False},
                {"type": "tool_call_done", "id": "call_1"},
            ],
            id="completed-item-releases-call-after-argument-backfill",
        ),
        pytest.param(
            [
                sse_event(
                    "response.output_item.done", {"item": {**_DOCS_SEARCH, "status": "incomplete"}}
                )
            ],
            [{**_tool_delta("call_1", name="search", arguments='{"q":"docs"}'), "streamed": False}],
            id="incomplete-item-with-valid-arguments-waits-for-terminal-outcome",
        ),
        pytest.param(
            [_arguments('{"value":"ab', call_id="call_1"), _arguments('ab"}', call_id="call_1")],
            [
                _tool_delta("call_1", arguments='{"value":"ab'),
                _tool_delta("call_1", arguments='ab"}'),
            ],
            id="repeated-boundary-text-kept",
        ),
        pytest.param(
            [
                _arguments('{"pattern":"abc","value":"', call_id="call_1"),
                _arguments("abc", call_id="call_1"),
                _arguments('"}', call_id="call_1"),
            ],
            [
                _tool_delta("call_1", arguments='{"pattern":"abc","value":"'),
                _tool_delta("call_1", arguments="abc"),
                _tool_delta("call_1", arguments='"}'),
            ],
            id="delta-seen-elsewhere-in-arguments-kept",
        ),
        pytest.param(
            [
                _added(_READ_ITEM, output_index=0),
                _arguments('{"path":', item_id="item"),
                _arguments('"x"}', item_id="item"),
                _completed({"id": "resp", "output": []}),
            ],
            [
                _tool_delta("call", name="read"),
                _tool_delta("call", arguments='{"path":'),
                _tool_delta("call", arguments='"x"}'),
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_id": "resp",
                        "response_output": [{**_READ_ITEM, "arguments": '{"path":"x"}'}],
                    },
                },
                _FINISH_TOOL_CALLS,
            ],
            id="empty-completion-replays-accumulated-arguments",
        ),
        pytest.param(
            [
                _completed(
                    {
                        "id": "resp_tool",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "function": {"name": "search", "arguments": '{"q":"docs"}'},
                            }
                        ],
                    }
                )
            ],
            [
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_id": "resp_tool",
                        "response_output": [
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "function": {"name": "search", "arguments": '{"q":"docs"}'},
                            }
                        ],
                    },
                },
                {
                    **_tool_delta("call_1", name="search", arguments='{"q":"docs"}'),
                    "streamed": False,
                    "defer_tool_calls": True,
                },
                _FINISH_TOOL_CALLS,
            ],
            id="terminal-only-call-emits-tool-deltas-and-tool-calls-finish",
        ),
        pytest.param(
            [
                sse_event(
                    "response.incomplete",
                    {
                        "type": "response.incomplete",
                        "response": {
                            "status": "incomplete",
                            "incomplete_details": {"reason": "max_output_tokens"},
                            "output": [_INCOMPLETE_WRITE],
                        },
                    },
                )
            ],
            [
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {"response_output": [_INCOMPLETE_WRITE]},
                },
                {
                    **_tool_delta("call_incomplete", name="write", arguments='{"path":"partial'),
                    "streamed": False,
                    "defer_tool_calls": True,
                },
                {"type": "finish", "reason": TERMINAL_OUTCOME_OUTPUT_TRUNCATED},
            ],
            id="incomplete-response-finishes-as-truncated",
        ),
        pytest.param(
            [
                _added(_DOCS_SEARCH),
                sse_event(
                    "response.incomplete",
                    {
                        "response": {
                            "status": "completed",
                            "incomplete_details": {"reason": "content_filter"},
                        }
                    },
                ),
            ],
            [
                _tool_delta("call_1", name="search", arguments='{"q":"docs"}'),
                {"type": "reasoning_meta", "reasoning_meta": {"response_output": [_DOCS_SEARCH]}},
                {"type": "finish", "reason": TERMINAL_OUTCOME_CONTENT_FILTERED},
            ],
            id="incomplete-event-never-authorizes-calls-despite-conflicting-status",
        ),
        pytest.param(
            [
                sse_event("response.output_item.done", {"output_index": 0, "item": _SUMMARY_ITEM}),
                sse_event("response.output_text.delta", {"output_index": 1, "delta": "Done"}),
                sse_event("response.output_item.done", {"output_index": 2, "item": _DOCS_SEARCH}),
                _completed({"id": "resp_1", "output": [_SUMMARY_ITEM, _DOCS_SEARCH]}),
            ],
            [
                _summary_delta("Need docs lookup."),
                {"type": "reasoning_meta", "reasoning_meta": {"reasoning_items": [_SUMMARY_ITEM]}},
                {"type": "content_delta", "text": "Done"},
                {
                    **_tool_delta("call_1", name="search", arguments='{"q":"docs"}'),
                    "streamed": False,
                },
                _completion_meta(
                    "resp_1",
                    [
                        _SUMMARY_ITEM,
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": _FINAL_MESSAGE["content"],
                        },
                        _DOCS_SEARCH,
                    ],
                ),
                _FINISH_TOOL_CALLS,
            ],
            id="nonempty-terminal-output-omits-message-between-reasoning-and-call",
        ),
        pytest.param(
            [
                sse_event("response.output_item.done", {"output_index": 0, "item": _SUMMARY_ITEM}),
                _added(
                    {**_PARTIAL_MESSAGE, "phase": "final_answer", "status": "in_progress"},
                    output_index=1,
                ),
                sse_event("response.output_text.delta", {"item_id": "msg_1", "delta": "Do"}),
                sse_event("response.output_text.done", {"text": "Done"}),
                _completed({"id": "resp_1", "output": []}),
            ],
            [
                _summary_delta("Need docs lookup."),
                {"type": "reasoning_meta", "reasoning_meta": {"reasoning_items": [_SUMMARY_ITEM]}},
                {"type": "content_delta", "text": "Do"},
                {"type": "content_delta", "text": "ne", "streamed": False},
                _completion_meta("resp_1", [_SUMMARY_ITEM, _FINAL_MESSAGE]),
                _FINISH_STOP,
            ],
            id="unfinished-message-keeps-its-identity-after-reasoning",
        ),
        pytest.param(
            [
                sse_event("response.output_text.delta", {"delta": "Checking"}),
                _added(_DOCS_SEARCH),
                _completed({"output": []}),
            ],
            [
                {"type": "content_delta", "text": "Checking"},
                _tool_delta("call_1", name="search", arguments='{"q":"docs"}'),
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "Checking"}],
                            },
                            _DOCS_SEARCH,
                        ],
                    },
                },
                _FINISH_TOOL_CALLS,
            ],
            id="unindexed-text-precedes-sibling-call-on-replay",
        ),
        pytest.param(
            [
                sse_event("response.output_text.delta", {"delta": "Almost"}),
                sse_event("response.output_text.done", {"output_index": 0, "text": "Done"}),
                _completed({"output": [_FINAL_MESSAGE]}),
            ],
            _EARLIER_THEN_FINAL,
            id="unindexed-text-precedes-indexed-text-at-the-same-position",
        ),
        pytest.param(
            [
                _added({"type": "message", "content": []}, output_index=0),
                sse_event("response.output_text.delta", {"delta": "Almost"}),
                sse_event("response.output_text.done", {"output_index": 0, "text": "Done"}),
                _completed({"output": [_FINAL_MESSAGE]}),
            ],
            _EARLIER_THEN_FINAL,
            id="unindexed-text-precedes-a-message-that-gains-its-id-at-completion",
        ),
        pytest.param(
            [
                _added(
                    {**_PARTIAL_MESSAGE, "content": [{"type": "output_text", "text": ""}]},
                    output_index=0,
                ),
                sse_event("response.output_text.delta", {"delta": "Almost"}),
                sse_event("response.output_text.done", {"output_index": 0, "text": "Done"}),
                _completed({"output": [_FINAL_MESSAGE]}),
            ],
            _EARLIER_THEN_FINAL,
            id="unindexed-text-precedes-a-message-with-an-empty-text-placeholder",
        ),
        pytest.param(
            [
                sse_event("response.output_text.delta", {"delta": "Almost"}),
                sse_event("response.output_text.done", {"output_index": 0, "text": "Done"}),
                sse_event(
                    "response.output_item.done",
                    {
                        "output_index": 0,
                        "item": {**_PARTIAL_MESSAGE, "content": _FINAL_MESSAGE["content"]},
                    },
                ),
                _completed({"output": [_FINAL_MESSAGE]}),
            ],
            _EARLIER_THEN_FINAL,
            id="unindexed-text-precedes-a-message-that-gains-its-phase-at-completion",
        ),
        pytest.param(
            [
                sse_event("response.output_text.delta", {"delta": "Almost"}),
                sse_event("response.output_item.done", {"output_index": 0, "item": _FINAL_MESSAGE}),
                _completed({"output": []}),
            ],
            _EARLIER_THEN_FINAL,
            id="unindexed-text-precedes-indexed-item-without-terminal-output",
        ),
        pytest.param(
            [
                sse_event("response.output_text.delta", {"delta": "Almost"}),
                sse_event("response.output_item.done", {"item": _FINAL_MESSAGE}),
                sse_event("response.output_text.delta", {"delta": "Done"}),
                _completed({"output": []}),
            ],
            [
                {"type": "content_delta", "text": "Almost"},
                {"type": "content_delta", "text": "Done", "streamed": False},
                {"type": "content_delta", "text": "Done"},
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_output": [
                            _EARLIER_MESSAGE,
                            _FINAL_MESSAGE,
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": _FINAL_MESSAGE["content"],
                            },
                        ],
                    },
                },
                _FINISH_STOP,
            ],
            id="unindexed-complete-message-between-delta-only-items",
        ),
        pytest.param(
            [
                sse_event("response.output_text.delta", {"output_index": 4, "delta": "Do"}),
                sse_event("response.output_item.done", {"item": _FINAL_MESSAGE}),
                _completed({"output": []}),
            ],
            [
                {"type": "content_delta", "text": "Do"},
                {"type": "content_delta", "text": "ne", "streamed": False},
                {"type": "reasoning_meta", "reasoning_meta": {"response_output": [_FINAL_MESSAGE]}},
                _FINISH_STOP,
            ],
            id="unindexed-final-item-completes-a-sparse-output-slot-once",
        ),
        pytest.param(
            [
                _added(_PARTIAL_MESSAGE),
                sse_event("response.output_item.done", {"item": _FINAL_MESSAGE}),
                _completed({"id": "resp_1", "output": []}),
            ],
            [
                {"type": "content_delta", "text": "Done", "streamed": False},
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "response_id": "resp_1",
                        "response_output": [_FINAL_MESSAGE],
                    },
                },
                _FINISH_STOP,
            ],
            id="same-item-without-output-index-is-replaced",
        ),
        pytest.param(
            [
                sse_event("response.output_text.delta", {"output_index": 0, "delta": "Do"}),
                sse_event("response.output_text.delta", {"delta": "ne"}),
                sse_event("response.output_text.done", {"text": "Done"}),
                sse_event("response.output_item.done", {"output_index": 0, "item": _FINAL_MESSAGE}),
                _completed({"output": []}),
            ],
            [
                {"type": "content_delta", "text": "Do"},
                {"type": "content_delta", "text": "ne"},
                {"type": "reasoning_meta", "reasoning_meta": {"response_output": [_FINAL_MESSAGE]}},
                _FINISH_STOP,
            ],
            id="a-missing-output-index-in-the-middle-never-repeats-the-suffix",
        ),
    ],
)
def test_stream_decodes_tool_call_and_item_events(
    lines: list[str], expected: list[dict[str, Any]]
) -> None:
    assert decode_responses_sse(lines) == expected


_SPLIT_REASONING_ITEM = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Need docs"}],
    "content": [{"type": "reasoning_text", "text": " lookup."}],
    "encrypted_content": "opaque",
}


@pytest.mark.parametrize(
    ("streamed_events", "output_item", "expected_reasoning"),
    [
        pytest.param(
            [],
            _SUMMARY_ITEM,
            [_summary_delta("Need docs lookup.")],
            id="completed-output-only",
        ),
        pytest.param(
            [sse_event("response.reasoning_summary_text.delta", {"delta": "Need docs lookup."})],
            _SUMMARY_ITEM,
            [_summary_delta("Need docs lookup.")],
            id="streamed-text-not-duplicated",
        ),
        pytest.param(
            [sse_event("response.reasoning_summary_text.delta", {"delta": "Need docs lookup."})],
            {**_SUMMARY_ITEM, "content": [{"type": "reasoning_text", "text": "Need docs lookup."}]},
            [_summary_delta("Need docs lookup.")],
            id="gateway-mirrors-summary-in-content",
        ),
        pytest.param(
            [sse_event("response.reasoning_text.delta", {"delta": "Need docs lookup."})],
            {**_SUMMARY_ITEM, "content": [{"type": "reasoning_text", "text": "Need docs lookup."}]},
            [{"type": "reasoning_delta", "text": "Need docs lookup."}],
            id="gateway-mirrors-streamed-content-in-summary",
        ),
        pytest.param(
            [
                sse_event(
                    "response.reasoning_summary_text.delta", {"summary_index": 1, "delta": "Need"}
                )
            ],
            {**_SUMMARY_ITEM, "summary": [{"type": "other"}, *_SUMMARY_ITEM["summary"]]},
            [_summary_delta("Need"), _summary_delta(" docs lookup.")],
            id="summary-index-includes-unknown-parts",
        ),
        pytest.param(
            [sse_event("response.reasoning_summary_text.delta", {"delta": "Need docs"})],
            _SPLIT_REASONING_ITEM,
            [
                _summary_delta("Need docs"),
                {"type": "reasoning_delta", "text": " lookup.", "streamed": False},
            ],
            id="only-the-missing-suffix-is-backfilled",
        ),
        pytest.param(
            [sse_event("response.output_item.done", {"item": _SUMMARY_ITEM})],
            _SUMMARY_ITEM,
            [
                _summary_delta("Need docs lookup."),
                {"type": "reasoning_meta", "reasoning_meta": {"reasoning_items": [_SUMMARY_ITEM]}},
            ],
            id="reasoning-output-item-done",
        ),
    ],
)
def test_stream_backfills_visible_reasoning_from_completed_items(
    streamed_events: list[str],
    output_item: dict[str, Any],
    expected_reasoning: list[dict[str, Any]],
) -> None:
    lines = [*streamed_events, _completed({"id": "resp_1", "output": [output_item]})]

    assert decode_responses_sse(lines) == [
        *expected_reasoning,
        _completion_meta("resp_1", [output_item]),
        _FINISH_STOP,
    ]


@pytest.mark.parametrize("summary_first", [True, False])
def test_mirrored_live_reasoning_is_shown_once_per_item(summary_first: bool) -> None:
    channels = ["response.reasoning_summary_text.delta", "response.reasoning_text.delta"]
    if not summary_first:
        channels.reverse()
    output = []
    lines: list[str] = []
    for index in (0, 1):
        item = {
            **_SUMMARY_ITEM,
            "id": f"rs_{index}",
            "content": [{"type": "reasoning_text", "text": "Need docs lookup."}],
        }
        output.append(item)
        for name, text in [
            (channels[0], "Need"),
            (channels[1], "Need docs"),
            (channels[0], " docs lookup."),
            (channels[1], " lookup."),
        ]:
            lines.append(sse_event(name, {"output_index": index, "delta": text}))
        lines.append(
            sse_event(
                "response.reasoning_summary_text.done",
                {"output_index": index, "text": "Need docs lookup."},
            )
        )
        lines.append(sse_event("response.output_item.done", {"output_index": index, "item": item}))
    lines.append(_completed({"output": output}))
    visible = [d["text"] for d in decode_responses_sse(lines) if d["type"] == "reasoning_delta"]
    assert "".join(visible) == "Need docs lookup.\n\nNeed docs lookup."


@pytest.mark.parametrize(
    ("suffix", "output", "expected"),
    [
        (" logs", [], "Need docsNeed logs"),
        (" docs lookup.", [], "Need docs lookup."),
        (" docs lookup.", [_SUMMARY_ITEM], "Need docs lookup."),
        (
            " docs lookup.",
            [{**_SUMMARY_ITEM, "summary": [{"type": "summary_text", "text": "Need docs"}]}],
            "Need docs lookup.",
        ),
    ],
)
def test_live_reasoning_survives_a_shared_prefix_and_partial_output(
    suffix: str, output: list[dict[str, Any]], expected: str
) -> None:
    lines = [
        sse_event("response.reasoning_summary_text.delta", {"delta": "Need docs"}),
        sse_event("response.reasoning_text.delta", {"delta": "Need"}),
        sse_event("response.reasoning_text.delta", {"delta": suffix}),
    ]
    if output:
        lines.append(sse_event("response.output_item.done", {"item": output[0]}))
    lines.append(_completed({"output": output}))
    visible = [d["text"] for d in decode_responses_sse(lines) if d["type"] == "reasoning_delta"]
    assert "".join(visible) == expected


@pytest.mark.parametrize(
    ("summary", "content", "expected"),
    [
        (["A", "B"], ["A"], "A\n\nB"),
        (["A"], ["A", "B"], "AB"),
        (["A"], ["AB", "C"], "AABC"),
        (["AB"], ["A"], "ABA"),
        (["A", "B"], ["AB", "C"], "A\n\nBABC"),
    ],
)
def test_only_matching_parts_of_a_summary_are_mirrored(
    summary: list[str], content: list[str], expected: str
) -> None:
    item = {
        **_SUMMARY_ITEM,
        "summary": [{"type": "summary_text", "text": text} for text in summary],
        "content": [{"type": "reasoning_text", "text": text} for text in content],
    }
    lines = [
        sse_event("response.reasoning_summary_text.delta", {"delta": summary[0]}),
        sse_event("response.reasoning_summary_text.done", {"text": summary[0]}),
        *(
            sse_event("response.reasoning_text.delta", {"content_index": i, "delta": text})
            for i, text in enumerate(content)
        ),
        *(
            sse_event("response.reasoning_summary_text.delta", {"summary_index": i, "delta": text})
            for i, text in enumerate(summary[1:], 1)
        ),
        sse_event("response.output_item.done", {"item": item}),
        # A partial completion must not release the deferred content a second time.
        _completed({"output": [{**item, "content": []}]}),
    ]
    state = ResponsesStreamState()
    deltas = decode_responses_sse(lines, state)
    assert normalize_responses_response({"output": [item]})["reasoning"] == expected
    assert "".join(d["text"] for d in deltas if d["type"] == "reasoning_delta") == expected
    assert state.normalized_response()["reasoning"] == expected


@pytest.mark.parametrize(
    ("events", "expected", "partial"),
    [
        (
            [("summary", "A"), ("content", "C"), ("content", "D"), ("summary", "B")],
            "AC\n\nBD",
            False,
        ),
        (
            [("summary", "A"), ("content", "C"), ("summary", "B"), ("content", "D")],
            "AC\n\nBD",
            False,
        ),
        (
            [("summary", "A"), ("content", "C"), ("content", "BD"), ("summary", "B")],
            "AC\n\nBBD",
            True,
        ),
        (
            [
                ("content", "A"),
                ("content", "B"),
                ("summary", "A"),
                ("summary", "B"),
                ("content", "C"),
            ],
            "ABC",
            False,
        ),
    ],
)
def test_snapshot_recovers_each_part_once_when_live_order_differs(
    events: list[tuple[str, str]], expected: str, partial: bool
) -> None:
    parts: dict[str, list[dict[str, str]]] = {"content": [], "summary": []}
    lines = []
    for channel, text in events:
        summary = channel == "summary"
        event = (
            "response.reasoning_summary_text.delta" if summary else "response.reasoning_text.delta"
        )
        lines.append(sse_event(event, {f"{channel}_index": len(parts[channel]), "delta": text}))
        parts[channel].append(
            {"type": "summary_text" if summary else "reasoning_text", "text": text}
        )
    item = {**_SUMMARY_ITEM, **parts}
    lines.append(sse_event("response.output_item.done", {"item": item}))
    lines.append(_completed({"output": [{**item, "content": []} if partial else item]}))
    state = ResponsesStreamState()
    deltas = decode_responses_sse(lines, state)
    assert "".join(d["text"] for d in deltas if d["type"] == "reasoning_delta") == expected
    assert state.normalized_response()["reasoning"] == expected


@pytest.mark.parametrize(
    ("content", "position"),
    [(" lookup.", {}), ("Need docs lookup.", {}), ("Need docs lookup.", {"output_index": 4})],
)
def test_live_content_before_different_summary_is_not_repeated_at_completion(
    content: str, position: dict[str, int]
) -> None:
    item = {**_SPLIT_REASONING_ITEM, "content": [{"type": "reasoning_text", "text": content}]}
    lines = [
        sse_event("response.reasoning_text.delta", {**position, "delta": content}),
        sse_event("response.reasoning_summary_text.delta", {**position, "delta": "Need docs"}),
        _completed({"output": [item]}),
    ]
    state = ResponsesStreamState()
    visible = [
        d["text"] for d in decode_responses_sse(lines, state) if d["type"] == "reasoning_delta"
    ]
    assert "".join(visible) == content + "\n\nNeed docs"
    assert state.normalized_response()["reasoning_summary"] == ["Need docs"]


@pytest.mark.parametrize(
    ("delta_position", "item_position"),
    [({"output_index": 4}, {}), ({}, {"output_index": 4})],
)
def test_reasoning_backfill_handles_missing_and_compacted_indices(
    delta_position: dict[str, int], item_position: dict[str, int]
) -> None:
    item = {**_SUMMARY_ITEM, "content": [{"type": "reasoning_text", "text": "Need docs lookup."}]}
    lines = [
        sse_event("response.reasoning_text.delta", {**delta_position, "delta": "Need docs"}),
        sse_event("response.output_item.done", {**item_position, "item": item}),
        _completed({"output": [item]}),
    ]
    deltas = decode_responses_sse(lines)
    assert [d["text"] for d in deltas if d["type"] == "reasoning_delta"] == [
        "Need docs",
        " lookup.",
    ]


@pytest.mark.parametrize("item_done", [False, True])
def test_reasoning_backfill_keeps_repeated_sections_and_suffixes_by_item(item_done: bool) -> None:
    output = [_SPLIT_REASONING_ITEM, {**_SPLIT_REASONING_ITEM, "id": "rs_2"}]
    lines: list[str] = []
    if item_done:
        lines.extend(
            sse_event("response.output_item.done", {"output_index": index, "item": item})
            for index, item in enumerate(output)
        )
    lines.append(_completed({"output": output}))
    accumulator = StreamingAccumulator()
    for delta in decode_responses_sse(lines):
        accumulator.add_delta(delta)
    fields = accumulator.finalize_assistant_fields()
    assert fields.reasoning == "Need docs lookup.\n\nNeed docs lookup."
    assert fields.reasoning_summary == ["Need docs", "Need docs"]


@pytest.mark.parametrize("runaway", [False, True])
def test_endless_reasoning_items_without_output_end_the_response(runaway: bool) -> None:
    call = _function_call("call_1", "bash", "{}", id="fc_1", status="completed")
    lines = [sse_event("response.output_item.done", {"output_index": 0, "item": call})]
    ids = [f"rs_{index}" for index in range(1, 1_000 if runaway else 61)]
    for index, item_id in enumerate(ids, start=1):
        item = {"type": "reasoning", "id": item_id, "summary": [], "encrypted_content": item_id}
        lines.append(sse_event("response.output_item.done", {"output_index": index, "item": item}))
    lines += [sse_event("response.output_text.delta", {"delta": "Done"}), _completed({})]
    accumulator = StreamingAccumulator()
    failure = None

    try:
        for delta in iter_responses_sse_deltas_with_state(lines, ResponsesStreamState()):
            accumulator.add_delta(delta)
    except ProviderError as error:
        failure = error

    fields = accumulator.finalize_assistant_fields()
    assert fields.tool_calls == [{"id": "call_1", "name": "bash", "arguments": {}}]
    assert fields.reasoning_meta is not None
    kept = [item["id"] for item in fields.reasoning_meta["reasoning_items"]]
    if runaway:
        # Chat's recovery takes over, and the runaway part does not reach the Context.
        assert failure is not None and failure.retryable
        assert kept == ids[: len(kept)] and len(kept) < 50
    else:
        assert failure is None and fields.content == "Done"
        assert kept == ids


@pytest.mark.parametrize(
    ("lines", "call_id"),
    [
        pytest.param(
            [
                _added(
                    _function_call("call_1", "tool", "", id="fc_1", function={"name": "bash"}),
                    output_index=0,
                ),
                _arguments('{"command":"pwd"}', item_id="fc_1"),
                _completed({}),
            ],
            "call_1",
            id="item-id",
        ),
        pytest.param(
            [
                _added({"type": "function_call", "id": "fc_1", "name": "bash"}, output_index=0),
                _arguments('{"command":"pwd"}', item_id="fc_1"),
                _completed({"output": [_PLACEHOLDER_BASH_ITEM]}),
            ],
            "call_1",
            id="late-call-id",
        ),
        pytest.param(
            [
                _added({"type": "function_call", "name": "bash"}, output_index=4),
                _arguments('{"command":"pwd"}'),
                sse_event(
                    "response.output_item.done",
                    {
                        "item": {
                            "type": "function_call",
                            "name": "bash",
                            "arguments": '{"command":"pwd"}',
                        }
                    },
                ),
                _completed({"output": []}),
            ],
            "tool_call_4",
            id="sparse-slot-without-ids",
        ),
    ],
)
def test_stream_tool_call_accumulates_into_a_valid_chat_tool_call(
    lines: list[str], call_id: str
) -> None:
    accumulator = StreamingAccumulator()
    state = ResponsesStreamState()
    for delta in decode_responses_sse(lines, state):
        accumulator.add_delta(delta)

    expected = [{"id": call_id, "name": "bash", "arguments": {"command": "pwd"}}]
    assert accumulator.finalize_assistant_fields().tool_calls == expected
    assert state.normalized_response()["tool_calls"] == expected


@pytest.mark.parametrize(
    ("fragments", "respelled", "call_arguments"),
    [
        pytest.param(
            ['{"value":', '{"value":', "1}}"],
            '{"value": {"value": 1}}',
            [{"value": {"value": 1}}],
            id="repeated-fragment",
        ),
        pytest.param(
            ['{"value":', '{"value":1}}'],
            '{"value": {"value": 1}}',
            [{"value": {"value": 1}}],
            id="prefix-overlapping-fragment",
        ),
        # Two identical sibling values the Model streamed stay two calls; only
        # a snapshot restating them must not add a third.
        pytest.param(
            ['{"value":"\\u2014"}', '{"value":"\\u2014"}'],
            '{"value": "—"}\n{"value": "—"}',
            [{"value": "—"}, {"value": "—"}],
            id="sibling-values-in-one-item",
        ),
    ],
)
@pytest.mark.parametrize("snapshot", ["none", "identical", "respelled"])
def test_argument_deltas_are_kept_verbatim_and_snapshots_never_append(
    fragments: list[str], respelled: str, call_arguments: list[Any], snapshot: str
) -> None:
    item = _function_call("call_1", "write", "", id="fc_1")
    arguments = "".join(fragments)
    snapshot_arguments = {"none": arguments, "identical": arguments, "respelled": respelled}[
        snapshot
    ]
    # A complete snapshot arrives with the finished arguments, the finished
    # item and the terminal output. Spelled differently from the deltas (whitespace,
    # escaping), it restates the same arguments.
    done_item = {**item, "arguments": snapshot_arguments}
    snapshot_events = (
        []
        if snapshot == "none"
        else [
            sse_event(
                "response.function_call_arguments.done",
                {"item_id": "fc_1", "arguments": snapshot_arguments},
            ),
            sse_event("response.output_item.done", {"item": done_item}),
        ]
    )
    lines = [
        _added(item, output_index=0),
        *(_arguments(part, item_id="fc_1") for part in fragments),
        *snapshot_events,
        _completed({"output": [] if snapshot == "none" else [done_item]}),
    ]
    state = ResponsesStreamState()

    deltas = decode_responses_sse(lines, state)

    assert (
        "".join(delta["arguments_delta"] for delta in deltas if delta["type"] == "tool_call_delta")
        == arguments
    )
    result = state.normalized_response()
    assert result["reasoning_meta"]["response_output"][0]["arguments"] == snapshot_arguments
    # Chat appends the true deltas verbatim, so the streamed Calls match the
    # completed ones even after terminal snapshots.
    accumulator = StreamingAccumulator()
    for delta in deltas:
        accumulator.add_delta(delta)
    streamed_calls = accumulator.finalize_assistant_fields().tool_calls or []
    for calls in (result["tool_calls"], streamed_calls):
        assert [(call["name"], call["arguments"]) for call in calls] == [
            ("write", value) for value in call_arguments
        ]
        assert calls[0]["id"] == "call_1"


# ---------------------------------------------------------------------------
# Stream errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event_name", "event_data", "expected_type", "retryable"),
    [
        pytest.param(
            "response.failed",
            {"error": {"message": "Bad request."}},
            ProviderError,
            False,
            id="error-without-code",
        ),
        pytest.param(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "status": "failed",
                    "error": {"code": "server_error", "message": "OpenAI failed."},
                },
            },
            ProviderError,
            True,
            id="openai-platform-transient-server",
        ),
        pytest.param(
            "response.failed",
            {
                "response": {
                    "status": "failed",
                    "status_code": 401,
                    "error": {"message": "Authentication failed."},
                },
            },
            ProviderAuthError,
            False,
            id="failure-status-keeps-http-status-code",
        ),
        pytest.param(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "status": "failed",
                    "error": {"code": "invalid_prompt", "message": "Invalid prompt."},
                },
            },
            ProviderError,
            False,
            id="openai-platform-fatal-prompt",
        ),
        pytest.param(
            "error",
            {"type": "error", "code": "rate_limit_exceeded", "message": "Codex rate limit."},
            ProviderRateLimitError,
            True,
            id="openai-codex-transient-rate-limit",
        ),
        pytest.param(
            "error",
            {"type": "error", "code": "invalid_api_key", "message": "Codex authentication failed."},
            ProviderAuthError,
            False,
            id="openai-codex-fatal-auth",
        ),
        pytest.param(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "status": "failed",
                    "error": {"code": "server_error", "message": "Provider overloaded."},
                    "error_type": "provider_overloaded",
                },
            },
            ProviderError,
            True,
            id="openrouter-transient-overload",
        ),
        pytest.param(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "status": "failed",
                    "error": {"code": "server_error", "message": "Authentication failed."},
                    "error_type": "authentication",
                },
            },
            ProviderAuthError,
            False,
            id="openrouter-fatal-auth-overrides-native-code",
        ),
        pytest.param(
            "response.error",
            {
                "type": "response.error",
                "error": {"code": "timeout", "message": "Copilot timed out."},
            },
            ProviderTimeoutError,
            True,
            id="github-copilot-transient-timeout",
        ),
    ],
)
def test_stream_error_events_are_classified_and_keep_the_provider_message(
    event_name: str,
    event_data: dict[str, Any],
    expected_type: type[ProviderError],
    retryable: bool,
) -> None:
    with pytest.raises(ProviderError) as caught:
        decode_responses_sse([sse_event(event_name, event_data)])

    error = event_data.get("response", event_data).get("error", event_data)
    assert type(caught.value) is expected_type
    assert caught.value.retryable is retryable
    assert error["message"] in str(caught.value)


@pytest.mark.parametrize(
    ("outer", "inner", "expected_type", "status"),
    [
        ({"status": 429}, {}, ProviderRateLimitError, 429),
        ({"status_code": 503}, {"status_code": 503}, ProviderError, 503),
        ({"status": 401}, {"status_code": 429}, ProviderError, None),
    ],
)
def test_failed_response_classifies_a_unique_http_status_across_envelopes(
    outer, inner, expected_type, status
) -> None:
    event = {
        **outer,
        "headers": {"retry-after": "12"},
        "response": {"status": "failed", **inner, "error": {"message": "refused"}},
    }
    observed: list[int] = []
    state = ResponsesStreamState(on_error_status=lambda code, *_: observed.append(code))
    with pytest.raises(ProviderError) as caught:
        decode_responses_sse([sse_event("response.failed", event)], state)

    assert type(caught.value) is expected_type
    assert caught.value.status_code == status
    assert caught.value.retryable is (status is not None)
    assert caught.value.retry_after == (12 if status is not None else None)
    assert observed == ([status] if status is not None else [])
    assert "refused" in str(caught.value)
    assert "retry-after" not in str(caught.value)


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param('{"test_frame":', id="malformed"),
        pytest.param('["test_frame"]', id="non-object"),
    ],
)
def test_stream_bad_frames_keep_payload_out_of_provider_errors(frame: str) -> None:
    with pytest.raises(ProviderError) as caught:
        decode_responses_sse([f"data: {frame}"])

    assert caught.value.retryable is False
    assert "test_frame" not in str(caught.value)
    # The shared decoder serves several Providers, so it names none of them.
    assert "GitHub Copilot" not in str(caught.value)
