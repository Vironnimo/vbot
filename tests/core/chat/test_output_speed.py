"""Output speed of a completed step: which tokens over which window, and when there is none."""

from __future__ import annotations

from typing import Any

import pytest

from core.chat._output_speed import OutputTimer, complete_output_speed, output_measurements
from core.chat.messages import ChatMessage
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
