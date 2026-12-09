"""Output speed of a completed step: which tokens over which window, and when there is none."""

from __future__ import annotations

from typing import Any

import pytest

from core.chat._output_speed import OutputTimer, complete_output_speed, output_measurements
from core.chat.messages import ChatMessage, ToolCall
from core.chat.streaming import StreamingAccumulator
from core.providers._gemini_wire import GeminiStreamDecoder
from core.utils.tokens import estimate_tokens

JsonObject = dict[str, Any]


@pytest.mark.parametrize("window_ms", [0, 199, 200, 1000])
def test_stream_speed_counts_only_arrivals_after_the_first_of_the_answering_attempt(window_ms):
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    timer.request_sent()
    timer.output("discarded", answer=False)
    timer.output("also discarded", answer=True, content=True)
    now[0] = 10
    timer.request_sent()
    now[0] += 2
    timer.output("a large first block " * 100, answer=False)
    now[0] += window_ms / 1000
    timer.output("thinking", answer=False)
    timer.output("next", answer=True, content=True)
    timer.output("read{}", answer=True)
    now[0] += 5  # Trailing Usage and finish.
    timer.finish()
    message = ChatMessage.assistant(
        content="next",
        model="provider/model",
        usage={
            "output_tokens": 100_000,
            "last_request_usage": {"reasoning_tokens": 1000},
            "stream_timing": timer.marks(),
            "reported_output_tokens_per_second": 42,
            "reported_output_duration_ms": 1000,
        },
    )
    result = complete_output_speed(message, timer).usage
    assert result is not None and "stream_timing" not in result
    speed = result["speed"]
    assert speed["first_token_ms"] == 2000
    assert speed["basis"] == "streaming"
    if window_ms >= 200:
        tokens = estimate_tokens("thinkingnextread{}")[0]
        assert (speed["tokens"], speed["window_ms"], speed["estimated"]) == (
            tokens,
            window_ms,
            True,
        )
        assert speed["output_tokens_per_second"] == tokens * 1000 / window_ms
    else:
        assert "tokens" not in speed and "output_tokens_per_second" not in speed
    assert speed["provider"] == {
        "basis": "provider",
        "tokens": 42,
        "window_ms": 1000,
        "output_tokens_per_second": 42,
    }


def _complete_stream(
    accumulator: StreamingAccumulator, timer: OutputTimer, *, model: str = "provider/model"
) -> JsonObject:
    timer.finish()
    fields = accumulator.finalize_assistant_fields()
    message = ChatMessage.assistant(
        content=fields.content,
        reasoning=fields.reasoning,
        reasoning_meta=fields.reasoning_meta,
        reasoning_summary=fields.reasoning_summary,
        tool_calls=[ToolCall.from_dict(call) for call in fields.tool_calls]
        if fields.tool_calls
        else None,
        model=model,
        usage={"stream_timing": accumulator.output_timing},
    )
    usage = complete_output_speed(message, timer).usage
    assert usage is not None
    speed = usage["speed"]
    assert isinstance(speed, dict)
    return speed


@pytest.mark.parametrize(
    ("reasoning_delta", "meta_delta"),
    [
        pytest.param(
            {"type": "reasoning_delta", "text": "Plan", "summary_index": 0, "summary_text": "Plan"},
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    "reasoning_items": [
                        {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}
                    ]
                },
            },
            id="responses-summary-and-encrypted",
        ),
        pytest.param(
            {"type": "reasoning_delta", "text": "Plan", "summary_index": 0, "summary_text": "Plan"},
            None,
            id="responses-summary-only",
        ),
        pytest.param(
            {"type": "reasoning_delta", "text": "Summarized thinking"},
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    "content_blocks": [
                        {
                            "type": "thinking",
                            "thinking": "Summarized thinking",
                            "signature": "sig-1",
                        }
                    ]
                },
            },
            id="anthropic-signed-thinking",
        ),
        pytest.param(
            {"type": "reasoning_delta", "text": "Thought summary"},
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    "gemini_parts": [
                        {"text": "Thought summary", "thought": True, "thoughtSignature": "sig-1"}
                    ]
                },
            },
            id="gemini-thought-summary",
        ),
        pytest.param(
            {"type": "reasoning_delta", "text": "Router summary"},
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    "reasoning_details": [
                        {"type": "reasoning.summary", "summary": "Router summary"}
                    ]
                },
            },
            id="openrouter-reasoning-summary",
        ),
        pytest.param(
            {"type": "reasoning_delta", "text": "Signed detail"},
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    "reasoning_details": [
                        {"type": "reasoning.text", "text": "Signed detail", "signature": "sig-1"}
                    ]
                },
            },
            id="openrouter-signed-detail",
        ),
    ],
)
def test_hidden_or_summarized_reasoning_is_excluded_from_stream_speed(
    reasoning_delta: JsonObject,
    meta_delta: JsonObject | None,
) -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    now[0] = 2.0
    timer.packet_received()
    accumulator.add_delta(reasoning_delta)
    # Long silent thinking hidden behind the summary/meta reasoning.
    now[0] = 15.0
    timer.packet_received()
    if meta_delta is not None:
        accumulator.add_delta(meta_delta)
    accumulator.add_delta({"type": "content_delta", "text": "Answer "})
    now[0] = 16.0
    timer.packet_received()
    accumulator.add_delta({"type": "content_delta", "text": "streams fast."})

    speed = _complete_stream(accumulator, timer)
    expected_tokens = estimate_tokens("streams fast.")[0]
    assert speed["first_token_ms"] == 2000
    assert speed["first_answer_ms"] == 15000
    assert speed["duration_ms"] == 16000
    assert (speed["tokens"], speed["window_ms"], speed["estimated"]) == (
        expected_tokens,
        1000,
        True,
    )
    assert speed["output_tokens_per_second"] == expected_tokens * 1000 / 1000


@pytest.mark.parametrize(
    "interleaved_meta",
    [
        pytest.param(
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    "reasoning_items": [
                        {"type": "reasoning", "id": "rs_2", "encrypted_content": "opaque-2"}
                    ]
                },
            },
            id="responses-interleaved-reasoning",
        ),
        pytest.param(
            {
                "type": "reasoning_meta",
                "reasoning_meta": {
                    "content_blocks": [{"type": "redacted_thinking", "data": "opaque"}]
                },
            },
            id="anthropic-redacted-thinking",
        ),
    ],
)
def test_interleaved_hidden_reasoning_excludes_the_gap_between_answer_segments(
    interleaved_meta: JsonObject,
) -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    now[0] = 1.0
    timer.packet_received()
    accumulator.add_delta({"type": "content_delta", "text": "Let me "})
    now[0] = 2.0
    timer.packet_received()
    accumulator.add_delta({"type": "content_delta", "text": "check that file."})

    # Ten seconds of unobservable reasoning between commentary and Tool Call.
    now[0] = 12.0
    timer.packet_received()
    accumulator.add_delta(interleaved_meta)

    now[0] = 12.1
    timer.packet_received()
    accumulator.add_delta(
        {
            "type": "tool_call_delta",
            "id": "call_1",
            "name_delta": "read",
            "arguments_delta": '{"p":',
        }
    )
    now[0] = 12.6
    timer.packet_received()
    accumulator.add_delta(
        {"type": "tool_call_delta", "id": "call_1", "name_delta": "", "arguments_delta": '"a.py"}'}
    )

    speed = _complete_stream(accumulator, timer)
    expected_tokens = estimate_tokens("check that file.")[0] + estimate_tokens('"a.py"}')[0]
    assert (speed["tokens"], speed["window_ms"]) == (expected_tokens, 1500)
    assert speed["output_tokens_per_second"] == expected_tokens * 1000 / 1500


def test_short_answer_after_summarized_reasoning_reports_latency_without_fake_rate() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    now[0] = 1.5
    timer.packet_received()
    accumulator.add_delta(
        {"type": "reasoning_delta", "text": "Plan", "summary_index": 0, "summary_text": "Plan"}
    )
    now[0] = 12.0
    timer.packet_received()
    accumulator.add_delta(
        {
            "type": "tool_call_delta",
            "id": "call_1",
            "name_delta": "read",
            "arguments_delta": '{"path":"a.py"}',
        }
    )

    speed = _complete_stream(accumulator, timer)
    assert speed["first_token_ms"] == 1500
    assert speed["first_answer_ms"] == 12000
    assert "output_tokens_per_second" not in speed
    assert "tokens" not in speed


def test_gemini_plain_finish_snapshot_does_not_split_the_active_answer_segment() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    decoder = GeminiStreamDecoder()
    accumulator.request_sent()

    chunks: list[tuple[float, JsonObject]] = [
        (
            2.0,
            {
                "candidates": [
                    {"content": {"parts": [{"text": "Thought summary", "thought": True}]}}
                ]
            },
        ),
        (12.0, {"candidates": [{"content": {"parts": [{"text": "First "}]}}]}),
        (
            13.0,
            {
                "candidates": [
                    {
                        "content": {"parts": [{"text": "answer chunk."}]},
                        "finishReason": "STOP",
                    }
                ]
            },
        ),
    ]
    for moment, chunk in chunks:
        now[0] = moment
        timer.packet_received()
        for delta in decoder.normalize(chunk):
            accumulator.add_delta(delta)

    speed = _complete_stream(accumulator, timer)
    expected_tokens = estimate_tokens("answer chunk.")[0]
    assert (speed["tokens"], speed["window_ms"]) == (expected_tokens, 1000)
    assert speed["output_tokens_per_second"] == expected_tokens * 1000 / 1000


@pytest.mark.parametrize(
    "plain_meta_deltas",
    [
        pytest.param([], id="plain-cot-no-meta"),
        pytest.param(
            [
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "reasoning_details": [{"type": "reasoning.text", "text": "Step 1"}]
                    },
                },
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {},
                    "append_text_to": "reasoning_details",
                    "text": " step 2",
                },
            ],
            id="plain-reasoning-details",
        ),
        pytest.param(
            [
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "content_blocks": [{"type": "thinking", "thinking": "Step 1 step 2"}]
                    },
                }
            ],
            id="unsigned-messages-thinking",
        ),
    ],
)
def test_plain_readable_reasoning_keeps_full_unbroken_stream_speed(
    plain_meta_deltas: list[JsonObject],
) -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    now[0] = 1.0
    timer.packet_received()
    accumulator.add_delta({"type": "reasoning_delta", "text": "Step 1"})
    if plain_meta_deltas:
        accumulator.add_delta(plain_meta_deltas[0])

    now[0] = 1.8
    timer.packet_received()
    accumulator.add_delta({"type": "reasoning_delta", "text": " step 2"})
    for extra in plain_meta_deltas[1:]:
        accumulator.add_delta(extra)

    now[0] = 2.0
    timer.packet_received()
    accumulator.add_delta({"type": "content_delta", "text": "Final answer"})

    speed = _complete_stream(accumulator, timer)
    expected_tokens = estimate_tokens(" step 2Final answer")[0]
    assert (speed["tokens"], speed["window_ms"]) == (expected_tokens, 1000)
    assert speed["output_tokens_per_second"] == expected_tokens * 1000 / 1000


def test_opening_tcp_burst_is_absorbed_before_measuring_steady_stream() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    # Four back-to-back TCP reads drain a buffered opening flush within 12 ms.
    for moment in (4.000, 4.004, 4.008, 4.012):
        now[0] = moment
        timer.packet_received()
        accumulator.add_delta({"type": "content_delta", "text": "buffered token " * 40})

    # Steady streaming follows over the next 300 ms.
    steady_chunks = ["steady " * 3] * 10
    for step, chunk in enumerate(steady_chunks, start=1):
        now[0] = 4.012 + step * 0.030
        timer.packet_received()
        accumulator.add_delta({"type": "content_delta", "text": chunk})

    speed = _complete_stream(accumulator, timer)
    expected_tokens = estimate_tokens("".join(steady_chunks))[0]
    assert (speed["tokens"], speed["window_ms"]) == (expected_tokens, 300)
    assert speed["output_tokens_per_second"] == expected_tokens * 1000 / 300


@pytest.mark.parametrize(
    "arrivals",
    [
        pytest.param(
            [(4.002, "Hello. "), (4.345, "buffered output token " * 150)],
            id="single-end-dump",
        ),
        pytest.param(
            [
                (4.000, "buffered output token " * 50),
                (4.170, "buffered output token " * 50),
                (4.343, "buffered output token " * 50),
            ],
            id="sparse-multi-dump",
        ),
    ],
)
def test_buffered_dump_segments_emit_latency_without_fake_stream_rate(
    arrivals: list[tuple[float, str]],
) -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    for moment, text in arrivals:
        now[0] = moment
        timer.packet_received()
        accumulator.add_delta({"type": "content_delta", "text": text})

    speed = _complete_stream(accumulator, timer)
    assert speed["first_token_ms"] == round(arrivals[0][0] * 1000)
    assert speed["duration_ms"] == round(arrivals[-1][0] * 1000)
    assert "output_tokens_per_second" not in speed
    assert "tokens" not in speed


def test_sustained_ultra_fast_stream_is_not_rejected_as_a_burst() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    now[0] = 1.000
    timer.packet_received()
    accumulator.add_delta({"type": "content_delta", "text": "opening "})

    # Continuous fast stream (~300 chars per 50 ms bucket across 300 ms).
    streamed_chunks: list[str] = []
    for step in range(1, 13):
        now[0] = 1.000 + step * 0.025
        timer.packet_received()
        chunk = "fast output token stream " * 6
        streamed_chunks.append(chunk)
        accumulator.add_delta({"type": "content_delta", "text": chunk})

    speed = _complete_stream(accumulator, timer)
    expected_tokens = estimate_tokens("".join(streamed_chunks))[0]
    assert (speed["tokens"], speed["window_ms"]) == (expected_tokens, 300)
    assert speed["output_tokens_per_second"] == expected_tokens * 1000 / 300


def test_unstreamed_complete_blocks_do_not_inflate_stream_speed() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    accumulator = StreamingAccumulator(timer)
    accumulator.request_sent()

    now[0] = 1.0
    timer.packet_received()
    accumulator.add_delta({"type": "content_delta", "text": "Checking "})
    now[0] = 1.5
    timer.packet_received()
    accumulator.add_delta({"type": "content_delta", "text": "the code now."})
    # Complete non-streamed tool_use block dumped after text (claude-agent / backfill).
    now[0] = 1.6
    timer.packet_received()
    accumulator.add_delta(
        {
            "type": "tool_call_delta",
            "id": "call_1",
            "name_delta": "edit",
            "arguments_delta": '{"content":"' + ("x" * 2000) + '"}',
            "streamed": False,
        }
    )

    speed = _complete_stream(accumulator, timer)
    expected_tokens = estimate_tokens("the code now.")[0]
    assert (speed["tokens"], speed["window_ms"]) == (expected_tokens, 500)
    assert speed["duration_ms"] == 1600
    assert speed["output_tokens_per_second"] == expected_tokens * 1000 / 500


@pytest.mark.parametrize(
    ("speed", "keys"),
    [
        pytest.param(
            {"output_tokens_per_second": 20.0, "first_token_ms": 700, "basis": "streaming"},
            {"output_speed", "output_latency"},
            id="both",
        ),
        pytest.param(
            {"basis": "effective", "output_tokens_per_second": 20.0, "first_token_ms": 700},
            {"output_latency"},
            id="historical-request-rate",
        ),
        pytest.param({"first_token_ms": 0}, {"output_latency"}, id="latency-only-including-zero"),
        pytest.param(
            {"output_tokens_per_second": 20.0, "basis": "provider"},
            set(),
            id="historical-provider-rate",
        ),
        pytest.param({"output_tokens_per_second": 0, "first_token_ms": -1}, set(), id="range"),
        pytest.param({"output_tokens_per_second": True, "first_token_ms": False}, set(), id="bool"),
        pytest.param(
            {"output_tokens_per_second": float("nan"), "first_token_ms": float("inf")},
            set(),
            id="non-finite",
        ),
        pytest.param(
            {"output_tokens_per_second": 10**400, "first_token_ms": 10**400},
            set(),
            id="numeric-overflow",
        ),
    ],
)
def test_output_measurements_selects_rate_and_latency_independently(
    speed: JsonObject, keys: set[str]
) -> None:
    projected = output_measurements(
        {"speed": speed}, model="provider/model", message_id="message-one"
    )

    assert set(projected) == keys
    for measurement in projected.values():
        assert measurement == {**speed, "model": "provider/model", "message_id": "message-one"}
        assert measurement is not speed
    assert "model" not in speed
