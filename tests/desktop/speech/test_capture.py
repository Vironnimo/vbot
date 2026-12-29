"""Microphone capture: device selection, projections, gaps, recovery and the echo stage."""

from __future__ import annotations

import io
import logging
import sys
import threading
import time
import wave
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from desktop.speech._microphones import (
    CaptureFormat,
    MicrophoneUnavailableError,
    close_input_stream,
    list_microphones,
    open_input_stream,
    refresh_microphone_devices,
)
from desktop.speech.capture import (
    AudioBlock,
    AudioCapture,
    CaptureGap,
    CaptureStatus,
    CaptureSubscription,
    EchoStage,
    EchoStagePool,
    encode_wav,
)
from desktop.speech.microphone import MicrophoneSelection
from tests.desktop.speech.speech_test_support import (
    FakeEchoStage,
    FakeSoundDevice,
    Overflow,
    tone,
    wait_until,
)

BLOCK_16K = 640  # samples of one 40 ms block at 16 kHz
BLOCK_48K = 1920


@dataclass
class Running:
    capture: AudioCapture
    stop: threading.Event
    statuses: list[CaptureStatus] = field(default_factory=list)

    def states(self) -> list[tuple[str, str | None]]:
        return [(status.state, status.error_code) for status in list(self.statuses)]

    def has_status(self) -> bool:
        return bool(self.statuses)


@pytest.fixture
def start_capture() -> Iterator[Callable[..., Running]]:
    running: list[Running] = []

    def start(
        sd: FakeSoundDevice,
        *,
        echo_cancellation: bool = False,
        echo_stages: EchoStagePool | None = None,
        microphone: MicrophoneSelection | None = None,
        subscribe: Callable[[AudioCapture], Any] | None = None,
        **kwargs: Any,
    ) -> Running:
        stop = threading.Event()
        statuses: list[CaptureStatus] = []
        capture = AudioCapture(
            microphone=microphone,
            echo_cancellation=echo_cancellation,
            echo_stages=echo_stages,
            on_status=statuses.append,
            stop_event=stop,
            backend=sd,
            reconnect_interval=kwargs.pop("reconnect_interval", 0.05),
            block_seconds=kwargs.pop("block_seconds", 0.04),
            user_idle_seconds=kwargs.pop("user_idle_seconds", lambda: None),
            **kwargs,
        )
        run = Running(capture, stop, statuses)
        running.append(run)
        if subscribe is not None:
            subscribe(capture)
        capture.start()
        return run

    yield start
    for run in running:
        run.stop.set()
        assert run.capture.join(5), "capture thread did not stop"


def read_items(
    subscription: CaptureSubscription, count: int, timeout: float = 5.0
) -> list[AudioBlock | CaptureGap]:
    items: list[AudioBlock | CaptureGap] = []
    deadline = time.monotonic() + timeout
    while len(items) < count:
        assert time.monotonic() < deadline, f"only {len(items)} of {count} items arrived"
        item = subscription.read(0.1)
        if item is not None:
            items.append(item)
    return items


def samples(block: AudioBlock | CaptureGap, *, projection: str = "recording") -> np.ndarray:
    assert isinstance(block, AudioBlock)
    return np.frombuffer(getattr(block, projection), dtype=np.int16)


def subscribe_to(target: list[CaptureSubscription], **kwargs: Any) -> Callable[..., None]:
    def subscribe(capture: AudioCapture) -> None:
        target.append(capture.subscribe(max_seconds=kwargs.get("max_seconds", 30.0)))

    return subscribe


def read_items_until(
    subscription: CaptureSubscription,
    done: Callable[[AudioBlock | CaptureGap], bool],
    timeout: float = 5.0,
) -> list[AudioBlock | CaptureGap]:
    """Read items until ``done(item)`` holds for the last one read."""
    items: list[AudioBlock | CaptureGap] = []
    deadline = time.monotonic() + timeout
    while not items or not done(items[-1]):
        assert time.monotonic() < deadline, f"no matching item among {len(items)}"
        item = subscription.read(0.1)
        if item is not None:
            items.append(item)
    return items


def pool_of(*stages: EchoStage | None) -> tuple[EchoStagePool, list[int]]:
    """A pool whose factory hands out ``stages`` in order and counts its calls."""
    calls: list[int] = []
    queue = list(stages)

    def factory() -> EchoStage | None:
        calls.append(1)
        return queue.pop(0)

    return EchoStagePool(factory), calls


@contextmanager
def gated_pool(
    stage: EchoStage | None,
) -> Iterator[tuple[EchoStagePool, threading.Event, list[int]]]:
    """Hold the factory until released; always release it when the test ends."""
    ready = threading.Event()
    calls: list[int] = []

    def factory() -> EchoStage | None:
        calls.append(1)
        ready.wait()
        return stage

    try:
        yield EchoStagePool(factory), ready, calls
    finally:
        ready.set()


# -- Projections ---------------------------------------------------------------------


@pytest.mark.parametrize("rate", [16000, 44100, 48000])
def test_default_capture_delivers_twenty_ms_blocks_without_losing_samples(rate: int) -> None:
    sd = FakeSoundDevice(default_samplerate=rate)
    signal = tone(0.1, rate)
    sd.feed(signal)
    stop = threading.Event()
    capture = AudioCapture(
        microphone=None,
        echo_cancellation=False,
        echo_stages=None,
        on_status=lambda status: None,
        stop_event=stop,
        backend=sd,
    )
    subscription = capture.subscribe(max_seconds=1.0)

    capture.start()
    try:
        blocks = read_items(subscription, 5)
        assert all(isinstance(block, AudioBlock) for block in blocks)
        assert [block.duration for block in blocks if isinstance(block, AudioBlock)] == (
            pytest.approx([0.02] * 5)
        )
        assert np.array_equal(np.concatenate([samples(block) for block in blocks]), signal)
        assert all(
            block.recording_rate == rate for block in blocks if isinstance(block, AudioBlock)
        )
        assert sd.streams[0].blocksize == 0
        assert sd.streams[0].requested_latency == "high"
    finally:
        stop.set()
        assert capture.join(5)


def test_blocks_carry_the_detection_projection_and_the_recording(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice(default_samplerate=16000)
    signal = tone(0.2, 16000)
    sd.feed(signal)
    subscriptions: list[CaptureSubscription] = []

    run = start_capture(sd, subscribe=subscribe_to(subscriptions))
    blocks = read_items(subscriptions[0], 5)

    assert [block.index for block in blocks if isinstance(block, AudioBlock)] == [0, 1, 2, 3, 4]
    for block in blocks:
        assert isinstance(block, AudioBlock)
        assert block.recording_rate == 16000
        assert block.pcm16 == block.recording
        assert block.duration == pytest.approx(0.04)
    assert np.array_equal(np.concatenate([samples(block) for block in blocks]), signal)
    first = run.statuses[0]
    assert first.state == "capturing"
    assert first.echo_state == "off"
    assert first.microphone is not None
    assert first.microphone.to_status() == {
        "index": 0,
        "name": "Mic",
        "host_api": "Windows WASAPI",
        "sample_rate": 16000,
    }


def test_a_48k_microphone_is_captured_natively_and_projected_continuously(
    start_capture: Callable[..., Running],
) -> None:
    soxr = pytest.importorskip("soxr")
    sd = FakeSoundDevice(default_samplerate=48000)
    t = np.arange(12 * BLOCK_48K)
    signal = (3000 * np.sin(2 * np.pi * 1000 * t / 48000)).astype(np.int16)
    sd.feed(signal)
    subscriptions: list[CaptureSubscription] = []

    start_capture(sd, subscribe=subscribe_to(subscriptions))
    blocks = read_items(subscriptions[0], len(signal) // BLOCK_48K)

    assert {block.recording_rate for block in blocks if isinstance(block, AudioBlock)} == {48000}
    assert np.array_equal(np.concatenate([samples(block) for block in blocks]), signal)
    projected = np.concatenate([samples(block, projection="pcm16") for block in blocks])
    # One stateful resampler across blocks: the stream equals a one-shot resample.
    reference = soxr.resample(signal, 48000, 16000).astype(np.int16)
    assert len(projected) > len(reference) * 0.95
    assert np.abs(projected.astype(int) - reference[: len(projected)].astype(int)).max() <= 2


def test_the_detection_projection_is_anti_aliased(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice(default_samplerate=48000)
    t = np.arange(48000 // 2)
    # 12 kHz lies above the 8 kHz Nyquist limit of the 16 kHz projection.
    sd.feed((3000 * np.sin(2 * np.pi * 12000 * t / 48000)).astype(np.int16))
    subscriptions: list[CaptureSubscription] = []

    start_capture(sd, subscribe=subscribe_to(subscriptions))
    blocks = read_items(subscriptions[0], len(t) // BLOCK_48K)

    projected = np.concatenate([samples(block, projection="pcm16") for block in blocks])
    assert np.sqrt(np.mean(projected.astype(float) ** 2)) < 30  # naive decimation: ~2100


def test_a_float32_microphone_is_converted_to_int16(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice(default_samplerate=16000, dtypes=("float32",))
    signal = tone(0.08, 16000)
    sd.feed(signal)
    subscriptions: list[CaptureSubscription] = []

    start_capture(sd, subscribe=subscribe_to(subscriptions))
    blocks = read_items(subscriptions[0], 2)

    assert sd.streams[0].dtype == "float32"
    recorded = np.concatenate([samples(block) for block in blocks])
    assert np.abs(recorded.astype(int) - signal.astype(int)).max() <= 1


# -- Gaps and recovery -------------------------------------------------------------------


def test_an_overflow_delivers_a_gap_and_keeps_reading(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    sd.feed(tone(0.08, 16000), Overflow(), tone(0.08, 16000))
    subscriptions: list[CaptureSubscription] = []

    start_capture(sd, subscribe=subscribe_to(subscriptions))
    items = read_items(subscriptions[0], 5)

    assert [type(item).__name__ for item in items] == [
        "AudioBlock",
        "AudioBlock",
        "CaptureGap",
        "AudioBlock",
        "AudioBlock",
    ]
    assert items[2] == CaptureGap("overflow")
    assert len(sd.streams) == 1


def test_a_failed_read_reopens_the_stream(start_capture: Callable[..., Running]) -> None:
    sd = FakeSoundDevice()
    sd.feed(tone(0.04, 16000), OSError("read failed"), tone(0.04, 16000))
    subscriptions: list[CaptureSubscription] = []

    run = start_capture(sd, subscribe=subscribe_to(subscriptions))
    items = read_items(subscriptions[0], 3)

    assert isinstance(items[0], AudioBlock)
    assert items[1] == CaptureGap("read_failed")
    assert isinstance(items[2], AudioBlock)
    late = run.capture.subscribe(max_seconds=10, after_index=items[0].index)
    assert read_items(late, 2) == [CaptureGap("history"), items[2]]
    assert len(sd.streams) == 2
    assert sd.streams[0].closed
    assert run.states()[:2] == [("capturing", None), ("capturing", None)]


def test_repeated_read_failures_disconnect_until_the_microphone_returns(
    start_capture: Callable[..., Running],
    caplog: pytest.LogCaptureFixture,
) -> None:
    sd = FakeSoundDevice()
    sd.feed(OSError("gone"), OSError("gone"), OSError("gone"))
    pool, _ = pool_of(FakeEchoStage())

    run = start_capture(sd, echo_cancellation=True, echo_stages=pool)
    wait_until(lambda: len(run.statuses) >= 5)

    assert run.states()[:5] == [
        ("capturing", None),
        ("capturing", None),
        ("capturing", None),
        ("disconnected", "microphone_read_failed"),
        ("capturing", None),
    ]
    # No capture runs while disconnected, so echo cancellation is off until it reopens.
    assert [status.echo_state for status in list(run.statuses)[2:5]] == ["active", "off", "active"]
    assert [
        r.args
        for r in caplog.records
        if r.name == "vbot.desktop.speech.capture" and r.levelno >= logging.WARNING
    ] == [("microphone_read_failed", "OSError")]
    # PortAudio is refreshed only while no Voice stream is open.
    refresh = sd.events.index("terminate")
    assert sd.events[refresh - 1] == "stream.close"
    assert sd.events[refresh + 1 : refresh + 3] == ["initialize", "stream.open"]


def _returning_user() -> Callable[[], float | None]:
    """Away for the first two polls, then back at the keyboard."""
    polls = iter((600.0, 600.0))
    return lambda: next(polls, 0.0)


@pytest.mark.parametrize(
    ("idle_level", "options", "reopened"),
    [
        (0, {"silence_reopen_interval": 0.2}, True),
        (3, {"silence_reopen_interval": 0.2}, False),
        (0, {"silence_restart_seconds": 0.2, "user_idle_seconds": lambda: 0.0}, False),
        (0, {"silence_restart_seconds": 0.2, "user_idle_seconds": _returning_user()}, True),
    ],
    ids=["long-silence", "noise-floor", "quiet-user-present", "user-returned"],
)
def test_a_microphone_delivering_digital_silence_is_reopened_rarely(
    start_capture: Callable[..., Running],
    idle_level: int,
    options: dict[str, Any],
    reopened: bool,
) -> None:
    sd = FakeSoundDevice()
    sd.idle_level = idle_level
    subscriptions: list[CaptureSubscription] = []

    # Advance wall time without making the test wait for activity polls.
    now = count()
    run = start_capture(
        sd, subscribe=subscribe_to(subscriptions), clock=lambda: next(now) / 4, **options
    )
    items = read_items(subscriptions[0], 12)

    if reopened:
        # A dongle that lost its headset link sends zeros until every client lets go.
        assert CaptureGap("read_failed") in items
        assert sd.streams[0].closed
        assert run.capture.status.state == "capturing"
        if "user_idle_seconds" in options:
            # A noise gate sends the same zeros: one reopen per return, not per silence.
            assert len(sd.streams) == 2
            before_gap = items[: items.index(CaptureGap("read_failed"))]
            assert (
                sum(item.duration for item in before_gap if isinstance(item, AudioBlock))
                >= options["silence_restart_seconds"]
            )
    else:
        assert all(isinstance(item, AudioBlock) for item in items)
        assert len(sd.streams) == 1


def test_a_microphone_missing_at_start_is_retried_after_a_refresh(
    start_capture: Callable[..., Running],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sd = FakeSoundDevice()
    sd.open_failures = 3
    caplog.set_level(logging.INFO, logger="vbot.desktop.speech")

    def refresh() -> None:
        sd.log("initialize")
        if sd.open_failures == 1:
            raise OSError("Device refresh failed during reconnect")

    monkeypatch.setattr(sd, "_initialize", refresh)

    run = start_capture(sd, reconnect_interval=0)
    wait_until(lambda: len(run.statuses) >= 2)

    assert run.states()[:2] == [
        ("disconnected", "microphone_unavailable"),
        ("capturing", None),
    ]
    assert sd.events[:10] == [
        "open_failed",
        "terminate",
        "initialize",
        "open_failed",
        "terminate",
        "initialize",
        "open_failed",
        "terminate",
        "initialize",
        "stream.open",
    ]
    records = [r for r in caplog.records if r.name.startswith("vbot.desktop.speech.")]
    assert [r.levelno for r in records] == [logging.WARNING, logging.INFO]
    assert records[0].args == ("microphone_unavailable", "OSError")


def test_a_selected_microphone_that_disappeared_is_not_replaced(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()

    run = start_capture(
        sd, microphone=MicrophoneSelection(index=0, name="Headset", host_api="Windows WASAPI")
    )
    wait_until(lambda: bool(run.statuses))

    assert run.states()[0] == ("disconnected", "microphone_unavailable")
    assert sd.streams == []


# -- Subscriptions -----------------------------------------------------------------------


def test_a_late_subscription_starts_right_after_a_block_already_seen(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    subscriptions: list[CaptureSubscription] = []
    run = start_capture(sd, subscribe=subscribe_to(subscriptions))
    first = read_items(subscriptions[0], 3)

    late = run.capture.subscribe(max_seconds=30.0, after_index=first[0].index)  # type: ignore[union-attr]
    items = read_items(late, 3)

    assert [item.index for item in items] == [1, 2, 3]  # type: ignore[union-attr]


def test_a_subscription_older_than_the_history_starts_with_a_gap(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    subscriptions: list[CaptureSubscription] = []
    run = start_capture(sd, subscribe=subscribe_to(subscriptions), history_seconds=0.1)
    read_items(subscriptions[0], 6)

    late = run.capture.subscribe(max_seconds=30.0, after_index=0)
    items = read_items(late, 2)

    assert items[0] == CaptureGap("history")
    assert isinstance(items[1], AudioBlock)
    assert items[1].index > 1


@pytest.mark.parametrize("drain", [False, True])
def test_a_slow_subscription_overruns_with_a_gap(
    start_capture: Callable[..., Running], drain: bool
) -> None:
    sd = FakeSoundDevice()
    subscriptions: list[CaptureSubscription] = []
    run = start_capture(sd, subscribe=subscribe_to(subscriptions))
    slow = run.capture.subscribe(max_seconds=0.1)

    read_items(subscriptions[0], 8)
    if drain:
        buffered = slow.drain_pending()
        assert buffered is not None
        items = list(buffered)
    else:
        items = read_items(slow, 3)

    assert items[0] == CaptureGap("overrun")
    indices = [item.index for item in items[1:]]  # type: ignore[union-attr]
    assert indices[1] == indices[0] + 1
    assert indices[0] > 0


def test_stopping_closes_the_stream_and_every_subscription(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    subscriptions: list[CaptureSubscription] = []
    run = start_capture(sd, subscribe=subscribe_to(subscriptions))
    read_items(subscriptions[0], 1)

    run.stop.set()

    assert run.capture.join(5)
    assert subscriptions[0].closed
    assert subscriptions[0].read(0) is None
    assert subscriptions[0].drain_pending() is None
    assert run.capture.status == CaptureStatus("stopped")
    assert all(stream.closed for stream in sd.streams)
    assert run.capture.subscribe(max_seconds=1.0).closed


def test_arrival_accounts_for_audio_still_waiting_in_the_device(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    sd.read_available = 320
    stage = FakeEchoStage()
    pool, _ = pool_of(stage)
    subscriptions: list[CaptureSubscription] = []

    start_capture(
        sd,
        echo_cancellation=True,
        echo_stages=pool,
        clock=lambda: 10.0,
        subscribe=subscribe_to(subscriptions),
    )
    read_items(subscriptions[0], 1)

    assert stage.processed[0] == (BLOCK_16K, "int16", pytest.approx(9.98))


# -- Echo stage ------------------------------------------------------------------------


def test_disabled_echo_cancellation_never_creates_a_stage(
    start_capture: Callable[..., Running],
) -> None:
    pool, calls = pool_of(FakeEchoStage())
    subscriptions: list[CaptureSubscription] = []

    run = start_capture(FakeSoundDevice(), echo_stages=pool, subscribe=subscribe_to(subscriptions))
    read_items(subscriptions[0], 1)

    assert calls == []
    assert run.statuses[0].echo_state == "off"


def test_the_echo_stage_output_is_the_recording_and_feeds_the_projection(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice(default_samplerate=16000)
    sd.feed(tone(0.2, 16000))
    stage = FakeEchoStage(rate=48000)
    pool, _ = pool_of(stage)
    subscriptions: list[CaptureSubscription] = []

    run = start_capture(
        sd, echo_cancellation=True, echo_stages=pool, subscribe=subscribe_to(subscriptions)
    )
    blocks = read_items(subscriptions[0], 5)

    assert stage.log[0] == "stage.open:16000"
    assert stage.processed[0][:2] == (BLOCK_16K, "int16")
    for block in blocks:
        assert isinstance(block, AudioBlock)
        assert block.recording_rate == 48000
        assert len(samples(block)) == 3 * BLOCK_16K
    projected = sum(len(samples(block, projection="pcm16")) for block in blocks)
    assert 0.9 * 5 * BLOCK_16K < projected <= 5 * BLOCK_16K
    assert run.statuses[0].echo_state == "active"


def test_variable_stage_output_keeps_the_block_numbering_continuous(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    signal = tone(0.32, 16000)
    sd.feed(signal)
    stage = FakeEchoStage(rate=48000)
    stage.hold = True
    pool, _ = pool_of(stage)
    subscriptions: list[CaptureSubscription] = []

    start_capture(
        sd, echo_cancellation=True, echo_stages=pool, subscribe=subscribe_to(subscriptions)
    )
    blocks = read_items(subscriptions[0], 4)

    assert [block.index for block in blocks] == [0, 1, 2, 3]  # type: ignore[union-attr]
    assert all(len(samples(block)) == 6 * BLOCK_16K for block in blocks)
    assert np.array_equal(
        np.concatenate([samples(block) for block in blocks]), np.repeat(signal, 3)
    )


def test_echo_state_changes_are_published(start_capture: Callable[..., Running]) -> None:
    stage = FakeEchoStage()
    pool, _ = pool_of(stage)
    run = start_capture(FakeSoundDevice(), echo_cancellation=True, echo_stages=pool)
    wait_until(lambda: bool(run.statuses))

    stage.state = "no_reference"

    wait_until(lambda: run.capture.status.echo_state == "no_reference")
    assert run.capture.status.state == "capturing"


@pytest.mark.parametrize("device_rate", [16000, 48000], ids=["other-rate", "stage-rate"])
def test_a_failing_stage_is_replaced_by_pass_through(
    start_capture: Callable[..., Running], device_rate: int
) -> None:
    sd = FakeSoundDevice(default_samplerate=device_rate)
    stage = FakeEchoStage(rate=48000)
    pool, _ = pool_of(stage)
    subscriptions: list[CaptureSubscription] = []
    run = start_capture(
        sd, echo_cancellation=True, echo_stages=pool, subscribe=subscribe_to(subscriptions)
    )
    read_items(subscriptions[0], 2)

    stage.fail_process = True
    items = read_items(subscriptions[0], 12)

    assert CaptureGap("echo_failed") in items
    after = items[items.index(CaptureGap("echo_failed")) + 1 :]
    assert len(after) >= 2
    assert all(
        isinstance(item, AudioBlock) and item.recording_rate == device_rate for item in after
    )
    assert "stage.close" in stage.log
    wait_until(lambda: run.capture.status.echo_state == "unavailable")
    assert run.capture.status.state == "capturing"


@pytest.mark.parametrize("mid_capture", [False, True], ids=["startup", "mid-capture"])
def test_a_stage_that_cannot_open_passes_the_microphone_through(
    start_capture: Callable[..., Running],
    mid_capture: bool,
) -> None:
    stage = FakeEchoStage()
    stage.fail_open = True
    subscriptions: list[CaptureSubscription] = []
    with gated_pool(stage) as (pool, ready, _):
        if not mid_capture:
            ready.set()
        run = start_capture(
            FakeSoundDevice(default_samplerate=44100),
            echo_cancellation=True,
            echo_stages=pool,
            echo_stage_wait=0 if mid_capture else 5,
            subscribe=subscribe_to(subscriptions),
        )
        if mid_capture:
            first = read_items(subscriptions[0], 1)[0]
            assert isinstance(first, AudioBlock) and first.recording_rate == 48000
            assert run.statuses[0].echo_state == "starting"
            ready.set()
        items = read_items_until(
            subscriptions[0],
            lambda item: isinstance(item, AudioBlock) and item.recording_rate == 44100,
        )
        assert [item for item in items if isinstance(item, CaptureGap)] == (
            [CaptureGap("echo_failed")] if mid_capture else []
        )
        assert run.capture.status.echo_state == "unavailable"
        assert "stage.close" in stage.log


def test_an_unavailable_echo_canceller_is_asked_once(
    start_capture: Callable[..., Running],
) -> None:
    pool, calls = pool_of(None)

    for _ in range(2):
        run = start_capture(FakeSoundDevice(), echo_cancellation=True, echo_stages=pool)
        wait_until(run.has_status)
        assert run.statuses[0].echo_state == "unavailable"
        run.stop.set()
        assert run.capture.join(5)

    assert calls == [1]


def test_the_pool_reuses_the_stage_a_finished_capture_returned(
    start_capture: Callable[..., Running],
) -> None:
    stage = FakeEchoStage()
    pool, calls = pool_of(stage)

    for _ in range(2):
        run = start_capture(FakeSoundDevice(), echo_cancellation=True, echo_stages=pool)
        wait_until(run.has_status)
        run.stop.set()
        assert run.capture.join(5)

    assert calls == [1]
    assert [entry for entry in stage.log if entry.startswith("stage.")] == [
        "stage.open:16000",
        "stage.flush",
        "stage.close",
        "stage.open:16000",
        "stage.flush",
        "stage.close",
    ]


def test_a_stage_still_lent_out_is_never_shared(start_capture: Callable[..., Running]) -> None:
    held, fresh = FakeEchoStage(), FakeEchoStage()
    pool, calls = pool_of(held, fresh)
    assert pool.acquire(5) is held  # an abandoned capture still holds it

    run = start_capture(FakeSoundDevice(), echo_cancellation=True, echo_stages=pool)
    wait_until(lambda: bool(run.statuses))

    assert calls == [1, 1]
    assert fresh.log[0] == "stage.open:16000"
    assert held.log == []


@pytest.mark.parametrize("failure", ["process", "flush", "close"])
def test_a_stage_that_failed_is_never_lent_again(
    start_capture: Callable[..., Running], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    failing, fresh = FakeEchoStage(), FakeEchoStage()
    pool, calls = pool_of(failing, fresh)
    subscriptions: list[CaptureSubscription] = []
    run = start_capture(
        FakeSoundDevice(),
        echo_cancellation=True,
        echo_stages=pool,
        subscribe=subscribe_to(subscriptions),
    )
    read_items(subscriptions[0], 1)
    if failure == "process":
        failing.fail_process = True
        wait_until(lambda: run.capture.status.echo_state == "unavailable")
    else:

        def fail() -> None:
            failing.log.append(f"stage.{failure}")
            raise RuntimeError("echo stage teardown failed")

        monkeypatch.setattr(failing, failure, fail)
    run.stop.set()
    assert run.capture.join(5)

    again = start_capture(FakeSoundDevice(), echo_cancellation=True, echo_stages=pool)
    wait_until(lambda: again.capture.status.echo_state == "active")

    assert calls == [1, 1]
    assert fresh.log[0] == "stage.open:16000"
    assert failing.log.count("stage.open:16000") == 1
    assert "stage.close" in failing.log
    if failure == "flush":
        assert failing.log.index("stage.flush") < failing.log.index("stage.close")


def test_a_slow_echo_canceller_does_not_hold_back_listening(
    start_capture: Callable[..., Running],
) -> None:
    stage = FakeEchoStage(rate=48000)
    with gated_pool(stage) as (pool, ready, _):
        subscriptions: list[CaptureSubscription] = []
        run = start_capture(
            FakeSoundDevice(),
            echo_cancellation=True,
            echo_stages=pool,
            echo_stage_wait=0.05,
            subscribe=subscribe_to(subscriptions),
        )

        before = read_items(subscriptions[0], 3)
        assert all(isinstance(item, AudioBlock) and item.recording_rate == 48000 for item in before)
        assert run.statuses[0].echo_state == "starting"

        ready.set()
        items = read_items_until(
            subscriptions[0],
            lambda _item: len(stage.processed) >= 3,
        )

        # A cold echo stage keeps the recording's sample rate and history intact.
        combined = before + items
        assert all(
            isinstance(item, AudioBlock) and item.recording_rate == 48000 for item in combined
        )
        assert [item.index for item in combined if isinstance(item, AudioBlock)] == list(
            range(len(combined))
        )
        assert stage.log[0] == "stage.open:16000"
        wait_until(lambda: run.capture.status.echo_state == "active")


def test_an_echo_canceller_at_the_capture_rate_attaches_without_a_gap(
    start_capture: Callable[..., Running],
) -> None:
    pytest.importorskip("soxr")
    stage = FakeEchoStage(rate=48000)
    with gated_pool(stage) as (pool, ready, _):
        subscriptions: list[CaptureSubscription] = []
        run = start_capture(
            FakeSoundDevice(default_samplerate=48000),
            echo_cancellation=True,
            echo_stages=pool,
            echo_stage_wait=0.05,
            subscribe=subscribe_to(subscriptions),
        )
        before = read_items(subscriptions[0], 2)
        assert run.statuses[0].echo_state == "starting"

        ready.set()
        items = before + read_items_until(subscriptions[0], lambda _item: len(stage.processed) >= 3)

        assert [item.index for item in items] == list(range(len(items)))  # type: ignore[union-attr]
        assert {item.recording_rate for item in items} == {48000}  # type: ignore[union-attr]
        assert stage.log[0] == "stage.open:48000"
        wait_until(lambda: run.capture.status.echo_state == "active")


def test_an_echo_canceller_that_turns_out_unavailable_is_not_asked_again(
    start_capture: Callable[..., Running],
) -> None:
    with gated_pool(None) as (pool, ready, calls):
        run = start_capture(
            FakeSoundDevice(), echo_cancellation=True, echo_stages=pool, echo_stage_wait=0.05
        )
        wait_until(run.has_status)
        assert run.statuses[0].echo_state == "starting"

        ready.set()
        wait_until(lambda: run.capture.status.echo_state == "unavailable")
        run.stop.set()
        assert run.capture.join(5)
        again = start_capture(FakeSoundDevice(), echo_cancellation=True, echo_stages=pool)
        wait_until(again.has_status)

        assert again.statuses[0].echo_state == "unavailable"
        assert calls == [1]


def test_a_gap_releases_the_held_back_audio_before_the_discontinuity(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    sd.feed(tone(0.04, 16000), Overflow(), tone(0.04, 16000))
    stage = FakeEchoStage(rate=48000)
    stage.flush_output = np.full(96, 7, dtype=np.int16)
    pool, _ = pool_of(stage)
    subscriptions: list[CaptureSubscription] = []

    start_capture(
        sd, echo_cancellation=True, echo_stages=pool, subscribe=subscribe_to(subscriptions)
    )
    items = read_items(subscriptions[0], 4)

    assert isinstance(items[0], AudioBlock)
    assert np.array_equal(samples(items[1]), np.full(96, 7, dtype=np.int16))
    assert items[2] == CaptureGap("overflow")
    assert isinstance(items[3], AudioBlock)
    assert stage.log[1:3] == ["stage.flush", "stage.reset"]


def test_the_echo_reference_closes_before_portaudio_refreshes(
    start_capture: Callable[..., Running],
) -> None:
    sd = FakeSoundDevice()
    sd.feed(OSError("gone"), OSError("gone"), OSError("gone"))
    stage = FakeEchoStage(sd.events)
    pool, _ = pool_of(stage)

    run = start_capture(sd, echo_cancellation=True, echo_stages=pool)
    wait_until(lambda: len(run.statuses) >= 5)

    refresh = sd.events.index("terminate")
    assert "stage.close" in sd.events[:refresh]
    assert sd.events[refresh:].index("stage.open:16000") > sd.events[refresh:].index("initialize")


# -- Microphone selection ----------------------------------------------------------------


def _sound_device(
    devices: list[tuple[str, int]],
    host_apis: list[tuple[str, int]],
    *,
    default_input: int = 0,
) -> FakeSoundDevice:
    """A FakeSoundDevice with ``(name, host API)`` inputs and ``(name, default input)`` APIs."""
    sd = FakeSoundDevice(default_samplerate=48000)
    sd.devices = [
        {"name": name, "hostapi": api, "max_input_channels": 1, "default_samplerate": 48000}
        for name, api in devices
    ]
    sd.host_apis = [{"name": name, "default_input_device": index} for name, index in host_apis]
    sd.default = SimpleNamespace(device=(default_input, -1))
    return sd


def _headset() -> FakeSoundDevice:
    """One headset on two host APIs; the exclusive WDM-KS one is the default input."""
    sd = _sound_device(
        [("Headset", 0), ("Headset", 1)], [("Windows WDM-KS", 0), ("Windows WASAPI", 1)]
    )
    sd.devices.append(
        {"name": "Speakers", "hostapi": 1, "max_input_channels": 0, "default_samplerate": 48000}
    )
    return sd


def _windows_defaults() -> FakeSoundDevice:
    """PortAudio's legacy default and the Windows WASAPI default may differ."""
    return _sound_device(
        [("Legacy mic", 0), ("Windows default mic", 1)],
        [("MME", 0), ("Windows WASAPI", 1)],
    )


def _opened_format(sd: FakeSoundDevice, requested: dict[str, Any] | None) -> CaptureFormat:
    stream, capture_format = open_input_stream(sd, requested)
    close_input_stream(stream)
    assert (stream.device, stream.samplerate) == (capture_format.device, capture_format.sample_rate)
    return capture_format


def test_list_microphones_is_empty_without_sounddevice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sounddevice", None)

    assert list_microphones() == []
    assert refresh_microphone_devices() is False


def test_a_refresh_makes_a_microphone_connected_later_visible() -> None:
    sd = FakeSoundDevice(default_samplerate=48000)
    connected = sd.devices
    sd.devices = []
    sd._initialize = lambda: setattr(sd, "devices", connected)  # type: ignore[method-assign]

    assert list_microphones(sd) == []
    assert refresh_microphone_devices(sd) is True
    assert list_microphones(sd) == [
        {
            "index": 0,
            "name": "Mic",
            "host_api": "Windows WASAPI",
            "default_sample_rate": 48000,
            "supported": True,
            "capture_sample_rate": 48000,
        }
    ]


def test_no_refresh_while_a_voice_stream_is_open() -> None:
    sd = FakeSoundDevice()
    stream, _ = open_input_stream(sd, None)
    try:
        assert refresh_microphone_devices(sd) is False
    finally:
        close_input_stream(stream)
    assert refresh_microphone_devices(sd) is True


@pytest.mark.parametrize(
    ("default_rate", "supported", "expected"),
    [
        (44100, None, 44100),
        (48000, None, 48000),
        (96000, {48000, 16000}, 48000),
        (8000, {8000, 16000}, 16000),
    ],
)
def test_capture_prefers_the_device_rate(
    default_rate: int, supported: set[int] | None, expected: int
) -> None:
    sd = FakeSoundDevice(default_samplerate=default_rate, rates=supported)

    assert _opened_format(sd, None).sample_rate == expected


_STUDIO = {"index": 0, "name": "Studio mic", "host_api": "ASIO"}


@pytest.mark.parametrize(
    ("sd_factory", "requested", "expected"),
    [
        pytest.param(
            lambda: _sound_device(
                [("Webcam mic", 0), ("Studio mic", 1)], [("WASAPI", -1), ("ASIO", -1)]
            ),
            _STUDIO,
            (1, "ASIO"),
            id="saved-identity-survives-reordering",
        ),
        pytest.param(
            lambda: _sound_device([("Webcam mic", 0)], [("WASAPI", -1), ("ASIO", -1)]),
            _STUDIO,
            None,
            id="saved-identity-never-uses-a-recycled-index",
        ),
        pytest.param(_headset, None, (1, "Windows WASAPI"), id="automatic-skips-exclusive-wdm-ks"),
        pytest.param(
            _windows_defaults,
            None,
            (1, "Windows WASAPI"),
            id="automatic-prefers-the-wasapi-system-default",
        ),
        pytest.param(
            _windows_defaults,
            {"index": 0, "name": "Legacy mic", "host_api": "MME"},
            (0, "MME"),
            id="saved-mme-is-never-remapped-to-wasapi",
        ),
        pytest.param(
            lambda: _sound_device([("Default mic", 0), ("Other mic", 0)], [("ALSA", 1)]),
            None,
            (0, "ALSA"),
            id="other-platforms-keep-the-backend-default",
        ),
        pytest.param(
            lambda: _sound_device([("Legacy mic", 0)], [("MME", 0), ("Windows WASAPI", -1)]),
            None,
            (0, "MME"),
            id="missing-wasapi-default-keeps-the-backend-default",
        ),
        pytest.param(
            _headset,
            {"index": 0, "name": "Headset", "host_api": "Windows WDM-KS"},
            None,
            id="saved-wdm-ks-is-unavailable",
        ),
    ],
)
def test_open_input_stream_only_uses_a_shared_microphone_matching_its_identity(
    sd_factory: Callable[[], FakeSoundDevice],
    requested: dict[str, Any] | None,
    expected: tuple[int, str] | None,
) -> None:
    sd = sd_factory()

    if expected is None:
        with pytest.raises(MicrophoneUnavailableError):
            open_input_stream(sd, requested)
        assert sd.streams == []
    else:
        capture_format = _opened_format(sd, requested)
        assert (capture_format.device, capture_format.host_api) == expected


@pytest.mark.parametrize("failure", ["open", "start"])
@pytest.mark.parametrize("explicit", [False, True], ids=["automatic", "explicit"])
def test_failed_streams_are_closed_before_automatic_fallback(failure: str, explicit: bool) -> None:
    sd = _windows_defaults()
    requested = (
        {"index": 1, "name": "Windows default mic", "host_api": "Windows WASAPI"}
        if explicit
        else None
    )
    if failure == "open":
        sd.open_failures = 1
    else:
        sd.start_errors.append(OSError("Device stopped during startup"))

    if explicit:
        with pytest.raises(OSError):
            open_input_stream(sd, requested)
        assert sd.open_attempts == [1]
    else:
        stream, capture_format = open_input_stream(sd, requested)
        try:
            assert sd.open_attempts == [1, 0]
            assert (capture_format.device, capture_format.host_api) == (0, "MME")
            assert all(failed.closed for failed in sd.streams[:-1])
            if failure == "start":
                assert sd.events[:4] == [
                    "stream.open",
                    "start_failed",
                    "stream.close",
                    "stream.open",
                ]
            assert refresh_microphone_devices(sd) is False
        finally:
            close_input_stream(stream)

    assert all(stream.closed for stream in sd.streams)
    # Failed opens/starts must not leak the active-stream count.
    assert refresh_microphone_devices(sd) is True


def test_microphone_learns_a_format_that_actually_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    sd = _windows_defaults()

    class PortAudioError(Exception):
        pass

    monkeypatch.setattr(sd, "PortAudioError", PortAudioError, raising=False)
    selected = {"index": 1, "name": "Windows default mic", "host_api": "Windows WASAPI"}
    sd.start_errors.append(PortAudioError("sample format not supported", -9994))

    assert _opened_format(sd, selected).dtype == "float32"
    assert [stream.dtype for stream in sd.streams] == ["int16", "float32"]
    assert _opened_format(sd, selected).dtype == "float32"
    assert sd.open_attempts == [1, 1, 1]
    assert all(stream.closed for stream in sd.streams)
    assert refresh_microphone_devices(sd)
    assert _opened_format(sd, selected).dtype == "int16"


def test_interrupted_stream_start_cleans_up_without_trying_another_microphone() -> None:
    sd = _windows_defaults()
    sd.start_errors.append(KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        open_input_stream(sd, None)

    assert sd.open_attempts == [1]
    assert len(sd.streams) == 1
    assert sd.streams[0].closed
    assert refresh_microphone_devices(sd) is True


def test_the_microphone_list_hides_wdm_ks_devices() -> None:
    devices = list_microphones(_headset())

    assert [(device["index"], device["host_api"]) for device in devices] == [(1, "Windows WASAPI")]


def test_encode_wav_wraps_pcm_at_the_given_rate() -> None:
    pcm = tone(0.1, 48000).tobytes()

    with wave.open(io.BytesIO(encode_wav(pcm, 48000)), "rb") as wav_file:
        assert wav_file.getframerate() == 48000
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        assert wav_file.readframes(wav_file.getnframes()) == pcm
