"""Output speed of a completed step: which tokens over which window, and when there is none."""

from __future__ import annotations

from typing import Any

import pytest

from core.chat._output_speed import OutputTimer, complete_output_speed, output_measurements
from core.chat.messages import ChatMessage
from core.chat.wire_shaping import _complete_usage_with_estimates

JsonObject = dict[str, Any]

ANSWER = "word " * 100


@pytest.mark.parametrize(("tokens", "rate"), [(63, None), (64, 32), (1000, 500)])
def test_effective_speed_uses_the_answering_attempt_and_keeps_decode_separate(tokens, rate):
    now = [0.0]
    timer = OutputTimer(clock=lambda: now[0])
    timer.request_sent()
    now[0] = 45
    timer.request_sent()
    now[0] = 46.99
    timer.output(4000, answer=True, content=True)
    now[0] = 47
    timer.finish()
    message = ChatMessage.assistant(
        content=ANSWER,
        model="provider/model",
        usage={
            "output_tokens": 100_000,
            "last_request_usage": {"output_tokens": tokens},
            "stream_timing": timer.marks(),
            "reported_output_tokens_per_second": 42.0,
            "reported_output_duration_ms": 1000,
        },
    )
    result = complete_output_speed(message).usage
    assert result is not None and "stream_timing" not in result
    speed = result["speed"]
    assert speed.get("output_tokens_per_second") == rate
    assert (speed["first_token_ms"], speed["tokens"], speed["window_ms"]) == (1990, tokens, 2000)
    assert speed["provider"] == {
        "basis": "provider",
        "tokens": 42,
        "window_ms": 1000,
        "output_tokens_per_second": 42,
    }
    assert "estimated" not in speed


def test_estimate_requires_observable_output_and_a_matching_window():
    def speed(usage, **fields):
        message = ChatMessage.assistant(content=ANSWER, model="custom/model", usage=usage, **fields)
        completed = _complete_usage_with_estimates(message, [], estimated_input_tokens=100)
        return complete_output_speed(completed).usage["speed"]

    marks = {"stream_timing": {"window_ms": 1000}}
    assert speed(marks, thinking_effort="none")["estimated"] is True
    assert speed(marks) == {"basis": "effective"}
    assert speed(
        marks,
        thinking_effort="none",
        reasoning_meta={"content_blocks": [{"type": "redacted_thinking", "data": "opaque"}]},
    ) == {"basis": "effective"}
    # A repair can remove the original off switch from the wire request.
    assert speed(
        {"stream_timing": {"window_ms": 1000, "restarted": True}}, thinking_effort="none"
    ) == {"basis": "effective"}
    assert speed(marks, reasoning="summary", reasoning_summary=["summary"]) == {
        "basis": "effective"
    }
    assert (
        speed(
            {**marks, "reasoning_tokens": 250}, reasoning="summary", reasoning_summary=["summary"]
        )["tokens"]
        > 250
    )
    assert speed({**marks, "output_tokens": 500, "last_request_usage": {"output_tokens": 100}}) == {
        "basis": "effective"
    }
    for window in ({}, {**marks, "last_request_usage": {"output_tokens": 100}}):
        assert speed(
            {**window, "output_tokens": 500, "reported_output_tokens_per_second": 100}
        ) == {
            "basis": "effective",
            "provider": {"basis": "provider", "output_tokens_per_second": 100},
        }


@pytest.mark.parametrize(
    ("speed", "keys"),
    [
        pytest.param(
            {"output_tokens_per_second": 20.0, "first_token_ms": 700, "basis": "effective"},
            {"output_speed", "output_latency"},
            id="both",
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
