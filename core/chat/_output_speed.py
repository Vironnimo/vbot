"""Effective throughput and first-output latency of the answering Model request."""

from __future__ import annotations

import math
import time
from array import array
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from core.chat.messages import ChatMessage, JsonObject
from core.providers.reasoning import has_hidden_reasoning_meta
from core.usage import (
    MAX_REQUEST_TOKENS,
    last_request_usage,
    normalize_request_usage,
    request_token_count,
)
from core.utils.tokens import estimate_output_tokens

SPEED_FIELD = "speed"
STREAM_TIMING_FIELD = "stream_timing"
REPORTED_SPEED_FIELD = "reported_output_tokens_per_second"
REPORTED_DURATION_FIELD = "reported_output_duration_ms"
MIN_FOOTER_OUTPUT_TOKENS = 64


class OutputTimer:
    """Time the response boundary. Fragment offsets only resolve inline Reasoning's first answer."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._restarted = False
        self._sent: float | None = None
        self._first: float | None = None
        self._last: float | None = None
        self._first_tool: float | None = None
        self._finished: float | None = None
        self._content_ends = array("Q")
        self._content_times = array("d")

    def request_sent(self) -> None:
        self._restarted = self._sent is not None
        self._sent = self._clock()
        self._first = self._last = self._first_tool = self._finished = None
        self._content_ends = array("Q")
        self._content_times = array("d")

    def output(self, chars: int, *, answer: bool, content: bool = False) -> None:
        if self._sent is None or chars <= 0:
            return
        now = self._clock()
        if self._first is None:
            self._first = now
        self._last = now
        if content:
            self._content_ends.append((self._content_ends[-1] if self._content_ends else 0) + chars)
            self._content_times.append(now)
        elif answer and self._first_tool is None:
            self._first_tool = now

    def finish(self) -> None:
        if self._finished is None and self._sent is not None:
            self._finished = self._clock()

    def marks(self, *, answer_content_span: tuple[int, int] | None = None) -> JsonObject | None:
        if self._sent is None:
            return None
        marks: JsonObject = {}
        if self._restarted:
            marks["restarted"] = True
        if self._finished is not None:
            marks["window_ms"] = _elapsed_ms(self._sent, self._finished)
        if self._first is not None and self._last is not None:
            marks["first_token_ms"] = _elapsed_ms(self._sent, self._first)
            marks["duration_ms"] = _elapsed_ms(self._sent, self._last)
        first_answer = self._first_tool
        if self._content_ends:
            start, end = answer_content_span or (0, self._content_ends[-1])
            if end > start:
                index = bisect_right(self._content_ends, start)
                if index < len(self._content_times):
                    moment = self._content_times[index]
                    first_answer = moment if first_answer is None else min(first_answer, moment)
        if first_answer is not None:
            marks["first_answer_ms"] = _elapsed_ms(self._sent, first_answer)
        return marks or None


def complete_output_speed(message: ChatMessage) -> ChatMessage:
    """Combine final Usage with Chat's physical request window after token completion."""
    usage = dict(message.usage or {})
    marks = usage.pop(STREAM_TIMING_FIELD, None)
    native_rate = reported_speed(usage.pop(REPORTED_SPEED_FIELD, None))
    native_ms = reported_speed(usage.pop(REPORTED_DURATION_FIELD, None))
    # Even an unmeasurable new step records the basis: historical reconstruction
    # must never substitute the recorder's longer, logical-request duration.
    speed: JsonObject = {"basis": "effective"}
    if isinstance(marks, dict) and ("last_request_usage" not in usage or marks.get("restarted")):
        speed.update(
            {
                key: marks[key]
                for key in ("first_token_ms", "first_answer_ms", "duration_ms")
                if key in marks
            }
        )
        window = marks.get("window_ms")
        if window is not None:
            if native_rate is not None and (provider := _reported_speed(native_rate, native_ms)):
                speed["provider"] = provider
            tokens, estimated = _output_tokens(
                message, usage, repaired=bool(marks.get("restarted"))
            )
            if tokens is not None:
                speed.update(effective_output_speed(tokens, window, estimated=estimated))
    usage[SPEED_FIELD] = speed
    return replace(message, usage=usage)


def effective_output_speed(tokens: int, window_ms: int, *, estimated: bool = False) -> JsonObject:
    """Effective request throughput; short samples contribute to Statistics only."""
    speed: JsonObject = {"basis": "effective"}
    if tokens <= 0 or window_ms <= 0:
        return speed
    speed.update(tokens=tokens, window_ms=window_ms)
    if estimated:
        speed["estimated"] = True
    if tokens >= MIN_FOOTER_OUTPUT_TOKENS:
        speed["output_tokens_per_second"] = tokens * 1000 / window_ms
    return speed


def _output_tokens(
    message: ChatMessage, usage: JsonObject, *, repaired: bool
) -> tuple[int | None, bool]:
    final = last_request_usage(usage)
    tokens = request_token_count(final.get("output_tokens"))
    estimated = final.get("output_tokens_estimated") is True or tokens is None
    if not estimated:
        return tokens, False
    reasoning_tokens = request_token_count(final.get("reasoning_tokens"))
    if reasoning_tokens is None and (
        message.reasoning_summary
        or has_hidden_reasoning_meta(message.reasoning_meta)
        or (not message.reasoning and (repaired or message.thinking_effort not in ("none", "off")))
    ):
        # A repair can drop the requested off switch. Default effort or
        # opaque reasoning gives no reliable local count of hidden work.
        return None, False
    if tokens is None:
        # Billing may contain tokens from an earlier rejected attempt.
        tokens = request_token_count(
            estimate_output_tokens(message.to_dict(), reasoning_tokens=reasoning_tokens)
        )
    return tokens, True


def output_measurements(
    usage: object, *, model: str | None = None, message_id: str | None = None
) -> dict[str, JsonObject]:
    """Project independently available rate and latency for live/History readers."""
    if not isinstance(usage, dict):
        return {}
    speed = normalize_request_usage(usage).get(SPEED_FIELD)
    if not isinstance(speed, dict):
        return {}
    measurement = dict(speed)
    if model is not None:
        measurement["model"] = model
    if message_id is not None:
        measurement["message_id"] = message_id
    measurements: dict[str, JsonObject] = {}
    if (
        speed.get("basis") == "effective"
        and reported_speed(speed.get("output_tokens_per_second")) is not None
    ):
        measurements["output_speed"] = dict(measurement)
    latency = _finite_number(speed.get("first_token_ms"))
    if latency is not None and latency >= 0:
        measurements["output_latency"] = dict(measurement)
    return measurements


def reported_speed(value: Any) -> float | None:
    """Return a valid Provider-reported speed (finite, positive), else None."""
    number = _finite_number(value)
    return number if number is not None and number > 0 else None


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _reported_speed(rate: float, duration_ms: float | None) -> JsonObject:
    speed: JsonObject = {"output_tokens_per_second": round(rate, 1)}
    if duration_ms is not None and duration_ms > 0:
        # Preserve the actual measured window. Its effective token count can
        # differ from Usage output (llama.cpp excludes its first token).
        tokens = rate * (duration_ms / 1000)
        if not math.isfinite(tokens) or round(tokens) > MAX_REQUEST_TOKENS:
            return {}
        if round(tokens) > 0:
            speed.update(tokens=round(tokens), window_ms=max(1, round(duration_ms)))
    speed["basis"] = "provider"
    return speed


def _elapsed_ms(start: float, moment: float) -> int:
    return max(0, round((moment - start) * 1000))
