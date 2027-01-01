"""Streaming throughput and first-output latency of the answering Model request."""

from __future__ import annotations

import math
import time
from array import array
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from core.chat.messages import ChatMessage, JsonObject
from core.providers.reasoning import has_hidden_reasoning_meta
from core.usage import (
    MAX_REQUEST_TOKENS,
    normalize_request_usage,
    request_token_count,
)
from core.utils.tokens import estimate_tokens

SPEED_FIELD = "speed"
STREAM_TIMING_FIELD = "stream_timing"
REPORTED_SPEED_FIELD = "reported_output_tokens_per_second"
REPORTED_DURATION_FIELD = "reported_output_duration_ms"
MIN_STREAM_WINDOW_MS = 200
OPENING_BURST_SECONDS = 0.020
BURST_BUCKET_SECONDS = 0.050
MIN_LARGE_BURST_CHARS = 200
MAX_SINGLE_BURST_SHARE = 0.5
MIN_ACTIVE_BUCKET_SHARE = 0.5


@dataclass
class _StreamSegment:
    opened_at: float
    first: float
    last: float
    parts: list[str] = field(default_factory=list)
    arrivals: array[float] = field(default_factory=lambda: array("d"))


def _is_buffered_burst(segment: _StreamSegment, duration: float) -> bool:
    """Whether a segment's arrivals look like buffered dumps instead of steady streaming."""
    if not segment.arrivals:
        return True
    buckets: dict[int, int] = {}
    total_chars = 0
    for moment, part in zip(segment.arrivals, segment.parts, strict=True):
        char_count = len(part)
        bucket = max(0, int((moment - segment.first) / BURST_BUCKET_SECONDS))
        buckets[bucket] = buckets.get(bucket, 0) + char_count
        total_chars += char_count
    if total_chars <= 0:
        return True
    max_bucket = max(buckets.values())
    if max_bucket < MIN_LARGE_BURST_CHARS:
        return False
    if max_bucket > total_chars * MAX_SINGLE_BURST_SHARE:
        return True
    large_burst_chars = sum(chars for chars in buckets.values() if chars >= MIN_LARGE_BURST_CHARS)
    total_buckets = max(1, int(duration / BURST_BUCKET_SECONDS) + 1)
    return (
        large_burst_chars > total_chars * MAX_SINGLE_BURST_SHARE
        and len(buckets) < total_buckets * MIN_ACTIVE_BUCKET_SHARE
    )


class _SegmentTrack:
    """Measure active streaming intervals, skipping closed gaps and buffered bursts."""

    def __init__(self) -> None:
        self._segments: list[_StreamSegment] = []
        self._open = False

    def reset(self) -> None:
        self._segments.clear()
        self._open = False

    def pause(self) -> None:
        self._open = False

    def output(self, text: str, now: float, *, packet_at: float | None) -> None:
        if not self._open:
            self._segments.append(_StreamSegment(opened_at=now, first=now, last=now))
            self._open = True
            return
        segment = self._segments[-1]
        if not segment.parts and (
            (packet_at is not None and packet_at == segment.first)
            or (now - segment.opened_at) <= OPENING_BURST_SECONDS
        ):
            segment.first = now
            segment.last = now
            return
        segment.parts.append(text)
        segment.arrivals.append(now)
        segment.last = now

    def sample(self) -> JsonObject:
        total_seconds = 0.0
        tokens = 0
        for segment in self._segments:
            duration = segment.last - segment.first
            if duration <= 0 or not segment.parts or _is_buffered_burst(segment, duration):
                continue
            count, _ = estimate_tokens("".join(segment.parts))
            if count > 0:
                total_seconds += duration
                tokens += count
        window = max(0, round(total_seconds * 1000))
        if window < MIN_STREAM_WINDOW_MS or not request_token_count(tokens):
            return {}
        return {
            "tokens": tokens,
            "window_ms": window,
            "estimated": True,
            "output_tokens_per_second": tokens * 1000 / window,
        }


class OutputTimer:
    """Time the response boundary. Fragment offsets only resolve inline Reasoning's first answer."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.perf_counter
        self._all = _SegmentTrack()
        self._answer = _SegmentTrack()
        self._packet_at: float | None = None
        self._sent: float | None = None
        self._first_sent: float | None = None
        self._started: float | None = None
        self._first: float | None = None
        self._last: float | None = None
        self._first_tool: float | None = None
        self._finished: float | None = None
        self._content_ends = array("Q")
        self._content_times = array("d")

    def request_sent(self) -> None:
        self._packet_at = None
        self._all.reset()
        self._answer.reset()
        self._sent = self._clock()
        if self._first_sent is None:
            self._first_sent = self._sent
        self._started = None
        self._first = self._last = self._first_tool = self._finished = None
        self._content_ends = array("Q")
        self._content_times = array("d")

    @property
    def first_sent_at(self) -> float | None:
        """When this attempt first began to send, before any transparent resend."""
        return self._first_sent

    @property
    def sent_at(self) -> float | None:
        return self._sent

    @property
    def first_output_at(self) -> float | None:
        """When the first output arrived; without streaming, when the response did."""
        return self._finished if self._first is None else self._first

    @property
    def model_started_at(self) -> float | None:
        """When the Model showed that it works; ``None`` unless that came before its output."""
        if self._started is None or (self._first is not None and self._started >= self._first):
            return None
        return self._started

    def model_active(self) -> None:
        """Mark a sign of the Model's work, such as Reasoning that begins or stays hidden."""
        if self._started is None and self._sent is not None:
            self._started = self._packet_at if self._packet_at is not None else self._clock()

    def model_restarts(self) -> None:
        """Forget that sign: a native Provider repeats the request by itself."""
        self._started = None

    def packet_received(self) -> None:
        self._packet_at = self._clock()

    def pause_for_hidden_reasoning(self) -> None:
        """Close the active streaming segment before or after unobservable Reasoning."""
        self._all.pause()
        self._answer.pause()

    def stream_sample(self, *, exclude_reasoning: bool = False) -> JsonObject:
        """Count the post-first-packet text once, on the Chat transform worker."""
        if self._finished is None or self._last is None or self._first is None:
            return {}
        track = self._answer if exclude_reasoning else self._all
        return track.sample()

    def output(
        self, text: str, *, answer: bool, content: bool = False, streamed: bool = True
    ) -> None:
        if self._sent is None or not text:
            return
        now = self._packet_at if self._packet_at is not None else self._clock()
        if self._first is None:
            self._first = now
        self._last = now
        if streamed:
            self._all.output(text, now, packet_at=self._packet_at)
            if answer:
                self._answer.output(text, now, packet_at=self._packet_at)
            else:
                self._answer.pause()
        else:
            self._all.pause()
            self._answer.pause()
        if content:
            self._content_ends.append(
                (self._content_ends[-1] if self._content_ends else 0) + len(text)
            )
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


def complete_output_speed(message: ChatMessage, timer: OutputTimer) -> ChatMessage:
    """Keep observed stream measurements and native decode timing separate from billed Usage."""
    usage = dict(message.usage or {})
    marks = usage.pop(STREAM_TIMING_FIELD, None)
    native_rate = reported_speed(usage.pop(REPORTED_SPEED_FIELD, None))
    native_ms = reported_speed(usage.pop(REPORTED_DURATION_FIELD, None))
    speed: JsonObject = {"basis": "streaming"}
    if native_rate is not None and (provider := _reported_speed(native_rate, native_ms)):
        speed["provider"] = provider
    if isinstance(marks, dict):
        for key in ("first_token_ms", "first_answer_ms", "duration_ms"):
            if key in marks:
                speed[key] = marks[key]
        exclude_reasoning = bool(message.reasoning_summary) or has_hidden_reasoning_meta(
            message.reasoning_meta
        )
        speed.update(timer.stream_sample(exclude_reasoning=exclude_reasoning))
    usage[SPEED_FIELD] = speed
    return replace(message, usage=usage)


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
        speed.get("basis") == "streaming"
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
