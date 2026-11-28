"""Output speed of a completed step: which tokens over which window, and when there is none."""

from __future__ import annotations

from typing import Any

import pytest

from core.chat._output_speed import OutputTimer, complete_output_speed, output_measurements
from core.chat.messages import ChatMessage, ToolCall
from core.chat.wire_shaping import _complete_usage_with_estimates

JsonObject = dict[str, Any]

ANSWER = "word " * 100


def _arrivals(
    first_ms: int,
    last_ms: int,
    *,
    chars: int,
    first_chars: int,
    arrivals: int = 40,
    max_arrival_chars: int = 30,
    window_ms: int | None = None,
) -> JsonObject:
    return {
        "first_ms": first_ms,
        "last_ms": last_ms,
        "window_ms": last_ms - first_ms if window_ms is None else window_ms,
        "chars": chars,
        "first_chars": first_chars,
        "arrivals": arrivals,
        "max_arrival_chars": max_arrival_chars,
    }


# Output from 2.0 s (Reasoning first, when there is some), the answer from
# 4.0 s, the last output at 6.0 s; the first read carries a fifth of each.
MARKS = {
    "output": _arrivals(2000, 6000, chars=1000, first_chars=200),
    "answer": _arrivals(4000, 6000, chars=500, first_chars=100),
}


def _speed(
    usage: JsonObject,
    *,
    marks: JsonObject = MARKS,
    content: str | None = ANSWER,
    reasoning: str | None = None,
    reasoning_meta: JsonObject | None = None,
    reasoning_summary: list[str] | None = None,
    tool_calls: list[ToolCall] | None = None,
) -> JsonObject | None:
    completed = complete_output_speed(
        ChatMessage.assistant(
            content=content,
            reasoning=reasoning,
            reasoning_meta=reasoning_meta,
            reasoning_summary=reasoning_summary,
            tool_calls=tool_calls,
            model="openai/gpt-5",
            usage={"input_tokens": 10, **usage, "stream_timing": marks},
        )
    )
    assert completed.usage is not None
    assert "stream_timing" not in completed.usage
    assert "reported_output_tokens_per_second" not in completed.usage
    assert "reported_output_duration_ms" not in completed.usage
    return completed.usage.get("speed")


@pytest.mark.parametrize(
    ("usage", "reasoning", "marks", "rate"),
    [
        pytest.param(
            {"output_tokens": 300, "reasoning_tokens": 200},
            "thought " * 200,
            MARKS,
            {"output_tokens_per_second": 60.0, "tokens": 240, "window_ms": 4000, "basis": "output"},
            id="streamed-reasoning-counts-after-the-first-read",
        ),
        pytest.param(
            {"output_tokens": 2100, "reasoning_tokens": 2000},
            None,
            MARKS,
            {"output_tokens_per_second": 40.0, "tokens": 80, "window_ms": 2000, "basis": "answer"},
            id="hidden-reasoning-leaves-the-answer-over-its-window",
        ),
        pytest.param(
            {"output_tokens": 120},
            None,
            {
                "output": _arrivals(400, 550, chars=1000, first_chars=200),
                "answer": _arrivals(400, 550, chars=1000, first_chars=200),
            },
            {"output_tokens_per_second": 640.0, "tokens": 96, "window_ms": 150, "basis": "output"},
            id="a-fast-model-within-a-short-window",
        ),
        pytest.param(
            {
                "output_tokens": 101,
                "reported_output_tokens_per_second": 61.47,
                "reported_output_duration_ms": 1626.81,
            },
            None,
            MARKS,
            {
                "output_tokens_per_second": 61.5,
                "tokens": 100,
                "window_ms": 1627,
                "basis": "provider",
            },
            id="provider-measured-speed-wins",
        ),
        pytest.param(
            {"reported_output_tokens_per_second": 1e300, "reported_output_duration_ms": 1e300},
            None,
            MARKS,
            {},
            id="impossible-provider-token-window-keeps-latency",
        ),
        pytest.param(
            {"output_tokens": 100, "reported_output_tokens_per_second": 61.47},
            None,
            MARKS,
            {"output_tokens_per_second": 61.5, "basis": "provider"},
            id="provider-rate-without-a-window-does-not-invent-one",
        ),
    ],
)
def test_speed_divides_the_window_tokens_by_their_generation_window(
    usage: JsonObject, reasoning: str | None, marks: JsonObject, rate: JsonObject
) -> None:
    speed = _speed(usage, marks=marks, reasoning=reasoning)

    assert speed == {
        "first_token_ms": marks["output"]["first_ms"],
        "first_answer_ms": marks["answer"]["first_ms"],
        "duration_ms": marks["output"]["last_ms"],
        **rate,
    }


def test_retry_usage_speed_uses_only_the_last_attempt() -> None:
    expected = _speed({"output_tokens": 120})
    speed = _speed({"output_tokens": 900, "last_request_usage": {"output_tokens": 120}})
    assert speed == expected
    unknown = _speed({"output_tokens": 900, "last_request_usage": {}})
    assert unknown is not None
    assert "output_tokens_per_second" not in unknown


def _output_only(**changes: Any) -> JsonObject:
    output = {**MARKS["output"], **changes}
    if "window_ms" not in changes:
        output["window_ms"] = output["last_ms"] - output["first_ms"]
    return {"output": output, "answer": {**output}}


@pytest.mark.parametrize(
    ("output_tokens", "marks"),
    [
        pytest.param(12, MARKS, id="too-few-tokens"),
        pytest.param(100, _output_only(arrivals=1, max_arrival_chars=0), id="one-burst"),
        pytest.param(100, _output_only(arrivals=3), id="too-few-arrivals"),
        pytest.param(100, _output_only(max_arrival_chars=500), id="most-output-in-one-read"),
        pytest.param(100, _output_only(first_ms=5950), id="window-too-short"),
    ],
)
def test_an_unreliable_window_keeps_only_the_latency(output_tokens: int, marks: JsonObject) -> None:
    speed = _speed({"output_tokens": output_tokens}, marks=marks)

    assert speed is not None
    assert "output_tokens_per_second" not in speed
    assert speed["first_token_ms"] == marks["output"]["first_ms"]


def test_reasoning_counted_without_a_split_leaves_the_estimated_answer() -> None:
    speed = _speed({"output_tokens": 2100}, reasoning="A short summary.")

    # Only a summary streamed: the answer's local estimate over its own window.
    assert speed is not None
    assert speed["basis"] == "answer"
    assert speed["estimated"] is True
    assert speed["window_ms"] == 2000
    assert 60 <= speed["tokens"] <= 110


@pytest.mark.parametrize(
    ("output_tokens", "reasoning_tokens", "reasoning", "summary"),
    [
        pytest.param(140, 40, None, None, id="small-hidden-reasoning"),
        pytest.param(200, 100, "A short summary.", None, id="partial-readable-reasoning"),
        pytest.param(
            110, 10, "A short summary.", ["A short summary."], id="explicit-small-summary"
        ),
    ],
)
def test_hidden_reasoning_uses_answer_tokens_even_below_total_coverage_threshold(
    output_tokens: int,
    reasoning_tokens: int,
    reasoning: str | None,
    summary: list[str] | None,
) -> None:
    speed = _speed(
        {"output_tokens": output_tokens, "reasoning_tokens": reasoning_tokens},
        reasoning=reasoning,
        reasoning_summary=summary,
    )

    assert speed is not None
    assert speed["basis"] == "answer"
    assert speed["tokens"] == 80
    assert speed["window_ms"] == 2000
    assert speed["output_tokens_per_second"] == 40.0
    assert "estimated" not in speed


@pytest.mark.parametrize(
    ("speed", "keys"),
    [
        pytest.param(
            {"output_tokens_per_second": 20.0, "first_token_ms": 700},
            {"output_speed", "output_latency"},
            id="both",
        ),
        pytest.param({"first_token_ms": 0}, {"output_latency"}, id="latency-only-including-zero"),
        pytest.param(
            {"output_tokens_per_second": 20.0, "basis": "provider"},
            {"output_speed"},
            id="rate-only",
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


def test_output_timer_measures_fast_streams_and_aligns_window_after_first_burst() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    timer.request_sent()
    # Smooth 1000 tok/s stream (1 ms per token): must not chain into one burst.
    for index in range(200):
        now[0] = 0.5 + index * 0.001
        timer.output(4, answer=True, content=True)
    marks = timer.marks()
    assert marks is not None
    speed = _speed({"output_tokens": 200}, marks=marks, content="word" * 200)
    assert speed is not None
    assert speed["basis"] == "output"
    assert speed["output_tokens_per_second"] == 1000.0
    assert speed["first_token_ms"] == 500

    # Initial 5-delta burst spanning 0.8 ms followed by steady 100 tok/s.
    now[0] = 0.0
    burst_timer = OutputTimer(clock=lambda: now[0])
    burst_timer.request_sent()
    for step in range(5):
        now[0] = 0.5 + step * 0.0002
        burst_timer.output(4, answer=True, content=True)
    for step in range(1, 51):
        now[0] = 0.5008 + step * 0.01
        burst_timer.output(4, answer=True, content=True)
    burst_marks = burst_timer.marks()
    assert burst_marks is not None
    assert burst_marks["output"]["window_ms"] == 500
    burst_speed = _speed({"output_tokens": 55}, marks=burst_marks, content="word" * 55)
    assert burst_speed is not None
    assert burst_speed["output_tokens_per_second"] == 100.0

    # One buffered burst within 1 ms stays rejected.
    now[0] = 0.0
    single_burst = OutputTimer(clock=lambda: now[0])
    single_burst.request_sent()
    for step in range(20):
        now[0] = 0.5 + step * 0.00004
        single_burst.output(4, answer=True, content=True)
    single_marks = single_burst.marks()
    assert single_marks is not None
    single_speed = _speed({"output_tokens": 20}, marks=single_marks, content="word" * 20)
    assert single_speed is not None
    assert "output_tokens_per_second" not in single_speed


@pytest.mark.parametrize(
    ("reasoning_meta", "reasoning", "expected_basis"),
    [
        pytest.param(
            {"content_blocks": [{"type": "redacted_thinking", "data": "opaque"}]},
            None,
            "answer",
            id="anthropic-redacted-thinking",
        ),
        pytest.param(
            {"content_blocks": [{"type": "thinking", "thinking": "", "signature": "sig"}]},
            None,
            "answer",
            id="anthropic-omitted-thinking",
        ),
        pytest.param(
            {"encrypted_content": "enc_blob"},
            None,
            "answer",
            id="responses-encrypted-content",
        ),
        pytest.param(
            {
                "response_output": [
                    {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc_blob"},
                    {"type": "message", "content": [{"type": "output_text", "text": ANSWER}]},
                ]
            },
            None,
            "answer",
            id="responses-output-encrypted-reasoning",
        ),
        pytest.param(
            {"reasoning_details": [{"type": "reasoning.encrypted", "data": "enc"}]},
            None,
            "answer",
            id="openrouter-encrypted-details",
        ),
        pytest.param(
            {"reasoning_details": [{"type": "reasoning.summary", "summary": "brief"}]},
            "brief",
            "answer",
            id="openrouter-summary-details",
        ),
        pytest.param(
            {"reasoning_details": [{"type": "reasoning.text", "text": "", "signature": "sig"}]},
            None,
            "answer",
            id="openrouter-omitted-signed-details",
        ),
        pytest.param(
            {"gemini_parts": [{"text": "", "thoughtSignature": "opaque"}]},
            None,
            "answer",
            id="gemini-signed-empty-part",
        ),
        pytest.param(
            {"gemini_parts": [{"text": "think", "thought": True, "thoughtSignature": "opaque"}]},
            "think",
            "answer",
            id="gemini-thought-summary-part",
        ),
        pytest.param(
            {
                "gemini_parts": [
                    {
                        "functionCall": {"name": "search", "args": {"q": "vBot"}},
                        "thoughtSignature": "opaque",
                    }
                ]
            },
            None,
            "answer",
            id="gemini-signed-tool-call-part",
        ),
        pytest.param(
            {
                "response_output": [
                    {"type": "message", "content": [{"type": "output_text", "text": ANSWER}]}
                ]
            },
            None,
            "output",
            id="responses-message-only-stays-output",
        ),
        pytest.param(
            {"reasoning_items": [{"type": "reasoning", "id": "rs_1", "text": "full thought"}]},
            "full thought",
            "output",
            id="responses-readable-text-item-stays-output",
        ),
        pytest.param(
            {
                "content_blocks": [
                    {"type": "thinking", "thinking": "full thought", "signature": "sig"}
                ]
            },
            "full thought",
            "output",
            id="anthropic-readable-thinking-stays-output",
        ),
        pytest.param(
            {"reasoning_details": [{"type": "reasoning.text", "text": "full thought"}]},
            "full thought",
            "output",
            id="openrouter-readable-details-stay-output",
        ),
        pytest.param(
            {
                "content_chunks": [
                    {"type": "thinking", "thinking": [{"type": "text", "text": "full thought"}]},
                    {"type": "thinking", "thinking": [], "closed": True},
                    {"type": "text", "text": ANSWER},
                ]
            },
            "full thought",
            "output",
            id="mistral-closing-empty-thinking-chunk-stays-output",
        ),
    ],
)
def test_hidden_reasoning_meta_switches_to_answer_basis_even_within_coverage_ratio(
    reasoning_meta: JsonObject,
    reasoning: str | None,
    expected_basis: str,
) -> None:
    # 130 output tokens is within 1.5x of ANSWER (~100 tokens), so only
    # metadata inspection distinguishes hidden reasoning from streamed output.
    speed = _speed(
        {"output_tokens": 130},
        reasoning=reasoning,
        reasoning_meta=reasoning_meta,
    )

    assert speed is not None
    assert speed["basis"] == expected_basis


def test_interleaved_reasoning_excludes_pause_from_answer_window() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    timer.request_sent()
    # First answer segment: 10 arrivals over 1.0 s (1.0 s .. 2.0 s).
    for index in range(10):
        now[0] = 1.0 + index * (1.0 / 9)
        timer.output(10, answer=True, content=True)
    # 5.0 s interleaved hidden reasoning pause (2.5 s .. 7.0 s).
    now[0] = 2.5
    timer.output(20, answer=False)
    now[0] = 7.0
    timer.output(20, answer=False)
    # Second answer segment (Tool Call): 10 arrivals over 1.0 s (7.5 s .. 8.5 s).
    for index in range(10):
        now[0] = 7.5 + index * (1.0 / 9)
        timer.output(10, answer=True)

    marks = timer.marks()
    assert marks is not None
    assert marks["answer"]["first_ms"] == 1000
    assert marks["answer"]["last_ms"] == 8500
    assert marks["answer"]["window_ms"] == 2000
    # 200 chars total, 20 excluded (first arrival of each segment) -> 180/200 of 100 answer tokens.
    speed = _speed(
        {"output_tokens": 500, "reasoning_tokens": 400},
        marks=marks,
        reasoning="short summary",
        reasoning_summary=["short summary"],
    )
    assert speed is not None
    assert speed["basis"] == "answer"
    assert speed["window_ms"] == 2000
    assert speed["tokens"] == 90
    assert speed["output_tokens_per_second"] == 45.0


def test_answer_fallback_estimate_ignores_tool_call_ids() -> None:
    short_id = [ToolCall(id="c1", name="read_file", arguments={"path": "a.py"})]
    long_id = [
        ToolCall(
            id="call_" + "x9f2a7b4c8d1" * 12,
            name="read_file",
            arguments={"path": "a.py"},
        )
    ]
    marks = {
        "output": _arrivals(1000, 3000, chars=400, first_chars=40),
        "answer": _arrivals(1000, 3000, chars=400, first_chars=40),
    }

    first = _speed(
        {"output_tokens": 400},
        marks=marks,
        content=ANSWER,
        reasoning_meta={"encrypted_content": "enc"},
        tool_calls=short_id,
    )
    second = _speed(
        {"output_tokens": 400},
        marks=marks,
        content=ANSWER,
        reasoning_meta={"encrypted_content": "enc"},
        tool_calls=long_id,
    )

    assert first is not None and second is not None
    assert first["basis"] == "answer" and first["estimated"] is True
    assert first["tokens"] == second["tokens"]
    assert first["output_tokens_per_second"] == second["output_tokens_per_second"]


def test_interleaved_segments_survive_inline_normalization_and_single_burst_preamble() -> None:
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    timer.request_sent()
    # Inline <think> prefix followed by a 1-delta preamble, then a 4 s reasoning break,
    # then a 10-delta Tool Call segment over 1.0 s.
    now[0] = 0.5
    timer.output(16, answer=True, content=True)  # "<think>hi</think>"
    now[0] = 1.0
    timer.output(10, answer=True, content=True)  # "Checking: "
    now[0] = 5.0
    timer.reasoning_break()
    for index in range(10):
        now[0] = 5.5 + index * (1.0 / 9)
        timer.output(10, answer=True)

    marks = timer.marks(answer_content_span=(16, 26))
    assert marks is not None
    # Preamble had 1 arrival (0 ms window, 10 first_chars), Tool Call had 10 arrivals (1000 ms).
    assert marks["answer"]["first_ms"] == 1000
    assert marks["answer"]["last_ms"] == 6500
    assert marks["answer"]["window_ms"] == 1000
    assert marks["answer"]["arrivals"] == 10
    assert marks["answer"]["chars"] == 110
    assert marks["answer"]["first_chars"] == 20


def test_timing_only_usage_keeps_provider_speed_after_token_estimation() -> None:
    message = ChatMessage.assistant(
        content=ANSWER,
        model="custom/llama",
        usage={
            "reported_output_tokens_per_second": 52.34,
            "reported_output_duration_ms": 1910.6,
            "stream_timing": MARKS,
        },
    )
    estimated = _complete_usage_with_estimates(
        message, [{"role": "user", "content": "Hello"}], estimated_input_tokens=10
    )
    completed = complete_output_speed(estimated)

    assert completed.usage is not None
    assert completed.usage["input_tokens_estimated"] is True
    assert completed.usage["output_tokens_estimated"] is True
    assert completed.usage["speed"] == {
        "first_token_ms": 2000,
        "first_answer_ms": 4000,
        "duration_ms": 6000,
        "output_tokens_per_second": 52.3,
        "tokens": 100,
        "window_ms": 1911,
        "basis": "provider",
    }
