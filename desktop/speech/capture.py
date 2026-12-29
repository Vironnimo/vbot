"""Microphone capture for Desktop speech input: one input stream, fanned out to subscribers.

:class:`AudioCapture` owns the microphone stream on one daemon thread
(``vbot-mic-capture``). Every blocking read goes through one chain::

    native read -> mono int16 -> echo stage (native rate in, stage.rate out)
    -> stateful soxr projection of the stage output to 16 kHz -> AudioBlock

Each :class:`AudioBlock` carries both projections: ``pcm16`` (16 kHz mono, for
detection, the speech gate and endpointing) and ``recording`` (the echo stage
output at ``recording_rate``, for the command WAV). Blocks are numbered
continuously; consumers read them through a :class:`CaptureSubscription`, a
bounded queue that never blocks the capture thread. A short history lets a
new subscription start right after a block another consumer already saw, so
the command recorder starts at the detection pre-roll without losing audio.

Failures: an overflowing read delivers a :class:`CaptureGap` to every
subscription and keeps reading; a failed read also reopens the stream. Three
consecutive failed reads, or a reopen that fails, disconnect the microphone:
the status reports ``disconnected`` and the thread retries every
``reconnect_interval`` seconds, refreshing the PortAudio device list first
while no input stream is open. A microphone that cannot open at start is
refreshed and retried once before it counts as disconnected.

The echo stage (:class:`EchoStage`) comes from an :class:`EchoStagePool`
when echo cancellation is enabled: the capture thread borrows it before it
opens the microphone and returns it when it ends, so the slow creation of the
echo canceller happens once per process, in the background. A capture waits
at most ``echo_stage_wait`` seconds for a stage still being created, then
listens through a pass-through stage in state ``starting`` and attaches the
stage at a block boundary once it is ready. While it starts, pass-through audio
uses the echo stage's 48 kHz recording rate, so attachment loses no recording.
A disabled setting uses a pass-through
stage in state ``off``; no pool, an unavailable library or a failing stage
fall back to a pass-through stage in state ``unavailable`` for the rest of
the capture, and a failed stage is never returned to the pool. Only the
capture thread calls the stage, except for reading ``state``.
"""

from __future__ import annotations

import io
import logging
import threading
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from desktop.speech._microphones import (
    CaptureFormat,
    close_input_stream,
    open_input_stream,
    refresh_microphone_devices,
)
from desktop.speech._user_activity import user_idle_seconds
from desktop.speech.microphone import MicrophoneSelection

logger = logging.getLogger("vbot.desktop.speech.capture")

DETECTION_SAMPLE_RATE = 16000
"""Rate of every block's ``pcm16`` projection."""

BLOCK_SECONDS = 0.02
"""Native audio read per blocking call."""

HISTORY_SECONDS = 3.0
"""Recent blocks kept for subscriptions that start at an earlier block."""

RECONNECT_INTERVAL_SECONDS = 30.0
"""Wait between attempts to reopen a disconnected microphone."""

ECHO_STAGE_WAIT_SECONDS = 0.5
"""How long a starting capture waits for an echo stage still being created."""

ECHO_RECORDING_SAMPLE_RATE = 48000
"""Stable recording rate while the WebRTC echo stage initializes."""

SILENCE_REOPEN_INTERVAL_SECONDS = 600.0
"""Uninterrupted digital silence after which the microphone is released and reopened.

A wireless headset dongle can keep delivering exact zeros after its radio link
dropped, without Windows seeing a device change, until every client closes the
stream. Capture holds the stream for hours, so it releases the device itself;
Desktop dictation and other applications on the same microphone recover with
it. A working headset with a noise gate delivers the same zeros whenever the
user is quiet, and every reopen makes the Windows microphone indicator
disappear and reappear, so reopens stay rare: at this interval while the
silence lasts, and once when the user returns (``USER_AWAY_SECONDS``).
"""

USER_AWAY_SECONDS = 120.0
"""Time without keyboard or mouse input after which the next input counts as a return."""

SILENCE_RESTART_SECONDS = 5.0
"""Digital silence a returning user's microphone must show to be reopened at once."""

_SILENCE_RELEASE_SECONDS = 0.5  # closed long enough for the device to stop its stream
_DIGITAL_SILENCE_PEAK = 2  # int16 sample magnitude a noise floor exceeds

_MAX_CONSECUTIVE_READ_FAILURES = 3

CAPTURE_OPENING = "opening"
CAPTURE_CAPTURING = "capturing"
CAPTURE_DISCONNECTED = "disconnected"
CAPTURE_STOPPED = "stopped"
CAPTURE_FAILED = "failed"

ECHO_OFF = "off"
ECHO_STARTING = "starting"
ECHO_UNAVAILABLE = "unavailable"

ERROR_MICROPHONE_UNAVAILABLE = "microphone_unavailable"
ERROR_MICROPHONE_READ_FAILED = "microphone_read_failed"
ERROR_PIPELINE_FAILED = "pipeline_failed"

GAP_OVERFLOW = "overflow"
"""The device delivered audio faster than it was read; samples were lost."""
GAP_READ_FAILED = "read_failed"
"""A read failed; the stream was reopened or the microphone disconnected."""
GAP_ECHO_FAILED = "echo_failed"
"""The echo stage failed and was replaced by a pass-through stage."""
GAP_ECHO_ATTACHED = "echo_attached"
"""The echo stage became ready mid-capture and changed the recording rate."""
GAP_OVERRUN = "overrun"
"""This subscription fell behind; its oldest blocks were dropped."""
GAP_HISTORY = "history"
"""A subscription could not start right after the requested block."""


class EchoStage(Protocol):
    """Echo cancellation between the microphone read and every consumer.

    Only the capture thread calls the methods; ``state`` may be read from any
    thread.

    - ``open(capture_rate)``: called after the microphone stream opened; may
      open its own reference stream. Never raises for a missing reference,
      ``state`` reports it.
    - ``rate``: output (recording) rate after ``open``.
    - ``process(mic, arrival)``: mono int16 samples at the capture rate in,
      mono int16 at ``rate`` out. ``arrival`` is the ``time.perf_counter()``
      time at which the block's last sample was available. The output length
      varies: the stage may hold audio back while it waits for its reference
      and release it later (possibly as an empty array).
    - ``flush()``: release held-back audio (on a gap and on stop).
    - ``reset()``: forget held-back audio and timing after a capture gap.
    - ``state``: ``off`` | ``starting`` | ``active`` | ``no_reference`` |
      ``unavailable`` (``off``, ``starting`` and ``unavailable`` are
      pass-through states of the capture).
    - ``close()``: close the reference; called before a PortAudio refresh and
      on stop. ``open`` follows when the microphone reopens.
    """

    rate: int
    state: str

    def open(self, capture_rate: int) -> None: ...

    def process(self, mic: np.ndarray, arrival: float) -> np.ndarray: ...

    def flush(self) -> np.ndarray: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


EchoStageFactory = Callable[[], EchoStage | None]
"""Creates an echo stage; ``None`` means the echo canceller is unavailable."""


class EchoStagePool:
    """Creates echo stages in the background and keeps a returned one for the next capture.

    Creating the real stage loads a native library (up to seconds), so it runs
    on a daemon thread (``vbot-echo-init``) that :meth:`prepare` or
    :meth:`acquire` starts, and every capture after the first reuses the stage
    the previous one returned. A stage is lent to one capture at a time: while
    an abandoned capture thread still holds it, the next capture gets a new
    one. A factory that returns ``None`` or raises makes the pool
    ``unavailable`` for the rest of the process; it is not asked again.
    """

    def __init__(self, factory: EchoStageFactory) -> None:
        self._factory = factory
        self._condition = threading.Condition()
        self._idle: EchoStage | None = None
        self._creating = False
        self._unavailable = False

    @property
    def unavailable(self) -> bool:
        """Whether the factory failed; no stage will ever be ready."""
        with self._condition:
            return self._unavailable

    def prepare(self) -> None:
        """Start creating a stage in the background unless one is idle or already coming."""
        with self._condition:
            if self._idle is not None or self._creating or self._unavailable:
                return
            # The factory publishes under this same condition. A failed start
            # must leave the next listener free to try again.
            threading.Thread(target=self._create, name="vbot-echo-init", daemon=True).start()
            self._creating = True

    def acquire(self, timeout: float = 0.0) -> EchoStage | None:
        """Lend a closed stage, waiting up to ``timeout`` seconds for one being created.

        ``None`` when no stage is ready yet (its creation continues) or the pool
        is unavailable.
        """
        self.prepare()
        with self._condition:
            self._condition.wait_for(lambda: self._idle is not None or not self._creating, timeout)
            stage, self._idle = self._idle, None
            return stage

    def release(self, stage: EchoStage) -> None:
        """Take back a closed, working stage for the next capture."""
        with self._condition:
            if self._idle is None:
                self._idle = stage
                self._condition.notify_all()

    def _create(self) -> None:
        stage: EchoStage | None
        try:
            stage = self._factory()
        except Exception:
            logger.exception("Echo cancellation could not be created")
            stage = None
        with self._condition:
            self._creating = False
            if stage is None:
                self._unavailable = True
            elif self._idle is None:
                self._idle, stage = stage, None
            self._condition.notify_all()
        if stage is not None:
            # A capture returned a stage while this one was created.
            _close_stage_quietly(stage)


class PassThroughEchoStage:
    """An echo stage that returns the microphone audio unchanged."""

    def __init__(self, state: str, *, output_rate: int | None = None) -> None:
        self.state = state
        self.rate = 0
        self._output_rate = output_rate
        self._resampler: Any = None

    def open(self, capture_rate: int) -> None:
        self.rate = self._output_rate or capture_rate
        self._resampler = _create_resampler(capture_rate, self.rate)

    def process(self, mic: np.ndarray, arrival: float) -> np.ndarray:
        if self._resampler is None:
            return mic
        return np.asarray(self._resampler.resample_chunk(mic), dtype=np.int16)

    def flush(self) -> np.ndarray:
        empty = np.zeros(0, dtype=np.int16)
        if self._resampler is None:
            return empty
        return np.asarray(self._resampler.resample_chunk(empty, last=True), dtype=np.int16)

    def reset(self) -> None:
        if self._resampler is not None:
            self._resampler.clear()

    def close(self) -> None:
        return None


@dataclass(frozen=True)
class AudioBlock:
    """One processed stretch of microphone audio in both projections."""

    index: int
    pcm16: bytes
    """16 kHz mono int16 projection."""
    recording: bytes
    """Echo-processed mono int16 audio at ``recording_rate``."""
    recording_rate: int

    @property
    def duration(self) -> float:
        """Length of the block in seconds."""
        return len(self.recording) / 2 / self.recording_rate


def encode_wav(pcm16: bytes, sample_rate: int) -> bytes:
    """Wrap mono 16-bit PCM (an :class:`AudioBlock` projection) in a WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm16)
    return buffer.getvalue()


@dataclass(frozen=True)
class CaptureGap:
    """A discontinuity: audio between the previous and the next block is missing."""

    reason: str


@dataclass(frozen=True)
class CaptureStatus:
    """Observable state of one capture."""

    state: str
    error_code: str | None = None
    microphone: CaptureFormat | None = None
    echo_state: str = ECHO_OFF


class CaptureSubscription:
    """A bounded, ordered queue of blocks and gaps for one consumer.

    The capture thread never blocks on it: once more than ``max_seconds`` of
    audio is waiting, the oldest blocks are dropped and the next read returns
    a :class:`CaptureGap` (``overrun``) before the remaining blocks.
    """

    def __init__(
        self,
        max_seconds: float,
        on_close: Callable[[CaptureSubscription], None] | None = None,
        *,
        until: threading.Event | None = None,
    ) -> None:
        self._condition = threading.Condition()
        self._items: deque[AudioBlock | CaptureGap] = deque()
        self._buffered_seconds = 0.0
        self._max_seconds = max_seconds
        self._overrun = False
        self._closed = False
        self._on_close = on_close
        self._until = until

    @property
    def closed(self) -> bool:
        """Whether the subscription ended (closed by its reader or its capture)."""
        with self._condition:
            return self._closed

    def read(self, timeout: float | None = None) -> AudioBlock | CaptureGap | None:
        """Return the next block or gap, or ``None`` after ``timeout`` or once closed."""
        with self._condition:
            self._condition.wait_for(
                lambda: self._closed or self._overrun or bool(self._items), timeout
            )
            if self._closed:
                return None
            if self._overrun:
                self._overrun = False
                return CaptureGap(GAP_OVERRUN)
            if not self._items:
                return None
            item = self._items.popleft()
            if isinstance(item, AudioBlock):
                self._buffered_seconds -= item.duration
            return item

    def close(self) -> None:
        """End the subscription and wake a waiting reader."""
        on_close = self._end()
        if on_close is not None:
            on_close(self)

    def drain_pending(self) -> deque[AudioBlock | CaptureGap] | None:
        """Take all currently buffered blocks and gaps, or None if capture already closed."""
        with self._condition:
            if self._closed:
                return None
            items, self._items = self._items, deque()
            if self._overrun:
                items.appendleft(CaptureGap(GAP_OVERRUN))
            self._overrun = False
            self._buffered_seconds = 0.0
            return items

    def _end(self) -> Callable[[CaptureSubscription], None] | None:
        with self._condition:
            if self._closed:
                return None
            self._closed = True
            self._items.clear()
            self._buffered_seconds = 0.0
            self._condition.notify_all()
            on_close, self._on_close = self._on_close, None
            return on_close

    def _push(self, item: AudioBlock | CaptureGap) -> None:
        with self._condition:
            if self._closed or (self._until is not None and self._until.is_set()):
                return
            self._items.append(item)
            if isinstance(item, AudioBlock):
                self._buffered_seconds += item.duration
                while self._buffered_seconds > self._max_seconds and len(self._items) > 1:
                    dropped = self._items.popleft()
                    if isinstance(dropped, AudioBlock):
                        self._buffered_seconds -= dropped.duration
                    self._overrun = True
            self._condition.notify_all()


class _ReadError(Exception):
    """A read that returned no trustworthy audio."""


class AudioCapture:
    """Owns the microphone stream of one listener and fans its audio out.

    ``stop_event`` ends the capture thread; it closes its stream and echo
    stage itself and closes every subscription. ``on_status`` receives every
    :class:`CaptureStatus` change on the capture thread and must not block.
    ``backend`` is the sounddevice module (imported on the capture thread when
    ``None``).
    """

    def __init__(
        self,
        *,
        microphone: MicrophoneSelection | None,
        echo_cancellation: bool,
        echo_stages: EchoStagePool | None,
        on_status: Callable[[CaptureStatus], None],
        stop_event: threading.Event,
        backend: Any = None,
        reconnect_interval: float = RECONNECT_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.perf_counter,
        block_seconds: float = BLOCK_SECONDS,
        history_seconds: float = HISTORY_SECONDS,
        echo_stage_wait: float = ECHO_STAGE_WAIT_SECONDS,
        silence_restart_seconds: float = SILENCE_RESTART_SECONDS,
        silence_reopen_interval: float = SILENCE_REOPEN_INTERVAL_SECONDS,
        user_away_seconds: float = USER_AWAY_SECONDS,
        user_idle_seconds: Callable[[], float | None] = user_idle_seconds,
    ) -> None:
        self._requested = microphone.to_dict() if microphone is not None else None
        self._echo_cancellation = echo_cancellation
        self._echo_stages = echo_stages
        self._echo_stage_wait = echo_stage_wait
        self._on_status = on_status
        self._stop = stop_event
        self._backend = backend
        self._reconnect_interval = reconnect_interval
        self._clock = clock
        self._block_seconds = block_seconds
        self._history_seconds = history_seconds
        self._silence_restart_seconds = silence_restart_seconds
        self._silence_reopen_interval = silence_reopen_interval
        self._user_away_seconds = user_away_seconds
        self._user_idle_seconds = user_idle_seconds
        self._thread: threading.Thread | None = None

        self._lock = threading.Lock()
        self._subscriptions: list[CaptureSubscription] = []
        self._history: deque[AudioBlock] = deque()
        self._history_seconds_buffered = 0.0
        self._next_index = 0
        self._contiguous_from = 0
        self._finished = False
        self._status = CaptureStatus(CAPTURE_OPENING)

        # Capture-thread state.
        self._sd: Any = None
        self._stream: Any = None
        self._failure_type: str | None = None
        self._format: CaptureFormat | None = None
        self._stage: EchoStage = PassThroughEchoStage(ECHO_OFF)
        self._borrowed_stage: EchoStage | None = None  # returned to the pool at the end
        self._awaiting_stage = False  # the pool is still creating this capture's stage
        self._stage_rate = 0  # output rate of the open stage; 0 while closed
        self._stage_open_rate = 0  # capture rate the stage was opened for
        self._resampler: Any = None

    # -- Public interface ----------------------------------------------------

    @property
    def status(self) -> CaptureStatus:
        """The latest published status."""
        with self._lock:
            return self._status

    def start(self) -> None:
        """Start the capture thread (once)."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="vbot-mic-capture", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._thread = None
            raise

    def join(self, timeout: float) -> bool:
        """Wait for the capture thread after ``stop_event``; ``True`` once it ended."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def subscribe(
        self,
        *,
        max_seconds: float,
        after_index: int | None = None,
        until: threading.Event | None = None,
    ) -> CaptureSubscription:
        """Open a subscription for blocks after ``after_index`` (``None``: from now on).

        Blocks after ``after_index`` still in the history are delivered first.
        When the history cannot supply every block after it (trimmed, or a gap
        occurred since), a :class:`CaptureGap` (``history``) comes first. A
        subscription opened after the capture ended is closed at once. Setting
        ``until`` stops delivery but keeps queued blocks and gaps readable.
        """
        subscription = CaptureSubscription(max_seconds, on_close=self._unsubscribe, until=until)
        with self._lock:
            if self._finished:
                subscription._end()
                return subscription
            if after_index is not None:
                first_index = after_index + 1
                if first_index < self._contiguous_from:
                    subscription._push(CaptureGap(GAP_HISTORY))
                for block in self._history:
                    if block.index >= first_index:
                        subscription._push(block)
            self._subscriptions.append(subscription)
        return subscription

    # -- Capture thread ------------------------------------------------------

    def _run(self) -> None:
        final = CaptureStatus(CAPTURE_STOPPED)
        try:
            self._sd = self._backend if self._backend is not None else _import_sounddevice()
            self._stage = self._initial_stage()
            opened = self._open_first() if not self._stop.is_set() else False
            while not self._stop.is_set():
                opened = self._read_until_failure() if opened else self._wait_for_microphone()
        except Exception:
            logger.exception("Microphone capture stopped unexpectedly")
            final = CaptureStatus(CAPTURE_FAILED, ERROR_PIPELINE_FAILED)
        finally:
            self._close_stream()
            self._close_stage()
            if self._borrowed_stage is not None and self._echo_stages is not None:
                self._echo_stages.release(self._borrowed_stage)
            with self._lock:
                self._finished = True
                subscriptions, self._subscriptions = self._subscriptions, []
                self._history.clear()
            for subscription in subscriptions:
                subscription._end()
            self._publish(final)

    def _open_first(self) -> bool:
        if self._open_stream():
            return True
        if self._stop.is_set():
            return False
        # A device connected after startup is only visible after a refresh.
        if refresh_microphone_devices(self._sd) and self._open_stream():
            return True
        self._disconnect(ERROR_MICROPHONE_UNAVAILABLE)
        return False

    def _wait_for_microphone(self) -> bool:
        if self._stop.wait(self._reconnect_interval):
            return False
        refresh_microphone_devices(self._sd, reconnecting=True)
        if self._stop.is_set():
            return False
        return self._open_stream()

    def _read_until_failure(self) -> bool:
        """Read until stopped (``True``) or until the microphone disconnects (``False``)."""
        failures = 0
        silent_seconds = 0.0
        user_away = False
        next_activity_check = float("-inf")
        user_returned = False  # back at the computer; the microphone showed no sound since
        while not self._stop.is_set():
            if self._awaiting_stage:
                self._attach_ready_stage()
            try:
                samples, arrival = self._read_block()
            except _ReadError as exc:
                failures += 1
                self._failure_type = type(exc.__cause__ or exc).__name__
                logger.debug("Microphone read failed", exc_info=True)
                self._end_segment(GAP_READ_FAILED)
                self._close_stream()
                if self._stop.is_set():
                    return True
                if failures >= _MAX_CONSECUTIVE_READ_FAILURES or not self._open_stream():
                    self._disconnect(ERROR_MICROPHONE_READ_FAILED)
                    return False
                continue
            if failures:
                logger.info("Microphone recovered after a read gap (failed_reads=%d)", failures)
                failures = 0
            self._process(samples, arrival)
            now = self._clock()
            if now >= next_activity_check:
                next_activity_check = now + 1.0
                idle_seconds = self._user_idle_seconds()
                if idle_seconds is not None:
                    if idle_seconds >= self._user_away_seconds:
                        user_away = True
                    elif user_away:
                        user_away = False
                        user_returned = True
            if not _is_digital_silence(samples):
                silent_seconds = 0.0
                user_returned = False
                continue
            assert self._format is not None
            silent_seconds += len(samples) / self._format.sample_rate
            if silent_seconds < self._silence_reopen_interval and not (
                user_returned and silent_seconds >= self._silence_restart_seconds
            ):
                continue
            logger.info(
                "Microphone delivered digital silence for %.0f s%s; reopening it",
                silent_seconds,
                " and the user returned" if user_returned else "",
            )
            user_returned = False
            self._end_segment(GAP_READ_FAILED)
            self._close_stream()
            if self._stop.wait(_SILENCE_RELEASE_SECONDS):
                return True
            if not self._open_stream():
                self._disconnect(ERROR_MICROPHONE_READ_FAILED)
                return False
            silent_seconds = 0.0
        return True

    def _read_block(self) -> tuple[np.ndarray, float]:
        capture_format = self._format
        assert capture_format is not None
        frames = max(1, round(capture_format.sample_rate * self._block_seconds))
        try:
            audio, overflowed = self._stream.read(frames)
            arrival = self._clock() - _read_available(self._stream) / capture_format.sample_rate
            samples = np.asarray(audio).reshape(-1)
        except Exception as exc:
            raise _ReadError("The microphone read failed") from exc
        if len(samples) != frames:
            raise _ReadError(f"The microphone returned {len(samples)} of {frames} samples")
        if overflowed:
            logger.info("Microphone input overflowed; delivering a capture gap")
            self._end_segment(GAP_OVERFLOW)
        return _to_int16(samples, capture_format.dtype), arrival

    def _process(self, samples: np.ndarray, arrival: float) -> None:
        try:
            output = self._stage.process(samples, arrival)
        except Exception:
            logger.warning(
                "Echo cancellation failed; passing the microphone through", exc_info=True
            )
            self._replace_failed_stage()
            output = self._stage.process(samples, arrival)
        self._emit(output)
        self._publish_echo_state()

    def _emit(self, output: np.ndarray) -> None:
        recording = np.asarray(output, dtype=np.int16).reshape(-1)
        if recording.size == 0:
            return
        if self._resampler is None:
            detection = recording
        else:
            detection = np.asarray(self._resampler.resample_chunk(recording), dtype=np.int16)
        with self._lock:
            block = AudioBlock(
                index=self._next_index,
                pcm16=detection.tobytes(),
                recording=recording.tobytes(),
                recording_rate=self._stage_rate,
            )
            self._next_index += 1
            self._history.append(block)
            self._history_seconds_buffered += block.duration
            while self._history_seconds_buffered > self._history_seconds and len(self._history) > 1:
                self._history_seconds_buffered -= self._history.popleft().duration
            self._contiguous_from = max(self._contiguous_from, self._history[0].index)
            for subscription in self._subscriptions:
                subscription._push(block)

    def _end_segment(self, reason: str) -> None:
        """Release held-back audio, then mark a discontinuity for every consumer."""
        try:
            self._emit(self._stage.flush())
            self._stage.reset()
        except Exception:
            logger.warning(
                "Echo cancellation failed; passing the microphone through", exc_info=True
            )
            self._replace_failed_stage()
        self._resampler = _create_resampler(self._stage_rate)
        self._deliver_gap(reason)

    def _deliver_gap(self, reason: str) -> None:
        gap = CaptureGap(reason)
        with self._lock:
            self._history.clear()
            self._history_seconds_buffered = 0.0
            # Reserve the gap's position even before the next block arrives.
            # A subscriber starting after the last pre-gap block must see it.
            self._next_index += 1
            self._contiguous_from = self._next_index
            for subscription in self._subscriptions:
                subscription._push(gap)

    def _open_stream(self) -> bool:
        """Open the microphone and prepare the echo stage for it; ``False`` on failure."""
        try:
            stream, capture_format = open_input_stream(self._sd, self._requested)
        except Exception as exc:
            self._failure_type = type(exc).__name__
            logger.debug("Microphone could not be opened", exc_info=True)
            return False
        if self._stop.is_set():
            close_input_stream(stream)
            return False
        self._failure_type = None
        self._stream = stream
        self._format = capture_format
        self._prepare_stage(capture_format.sample_rate)
        latency = getattr(stream, "latency", None)
        latency_ms = round(latency * 1000, 1) if isinstance(latency, (int, float)) else None
        logger.info(
            "Microphone %s (device=%s host_api=%s rate=%s echo=%s "
            "reported_latency_ms=%s read_ms=%s)",
            "reconnected" if self.status.state == CAPTURE_DISCONNECTED else "opened",
            capture_format.name,
            capture_format.host_api,
            capture_format.sample_rate,
            self._stage.state,
            latency_ms,
            round(self._block_seconds * 1000, 1),
        )
        self._publish(
            CaptureStatus(
                CAPTURE_CAPTURING,
                microphone=capture_format,
                echo_state=self._stage.state,
            )
        )
        return True

    def _prepare_stage(self, capture_rate: int) -> bool:
        """Open the stage for this rate. Return false when it needed a fallback."""
        if self._stage_rate and self._stage_open_rate == capture_rate:
            return True
        if self._stage_rate:
            self._close_stage()
        try:
            self._stage.open(capture_rate)
            rate = int(self._stage.rate)
            if rate <= 0:
                raise ValueError(f"Echo stage reported an invalid rate: {rate}")
        except Exception:
            logger.warning(
                "Echo cancellation could not start; passing the microphone through", exc_info=True
            )
            self._stage_rate = 0
            self._replace_failed_stage()
            return False
        self._stage_open_rate = capture_rate
        self._stage_rate = rate
        self._resampler = _create_resampler(rate)
        return True

    def _replace_failed_stage(self) -> None:
        """Pass the microphone through (``unavailable``) for the rest of this capture.

        The failed stage is closed and dropped: the pool never lends it again.
        """
        failed = self._stage
        self._stage = PassThroughEchoStage(ECHO_UNAVAILABLE)
        self._drop_borrowed_stage(failed)
        _close_stage_quietly(failed)
        capture_rate = self._format.sample_rate if self._format is not None else 0
        previous_rate = self._stage_rate
        self._stage.open(capture_rate)
        self._stage_open_rate = capture_rate
        self._stage_rate = capture_rate
        self._resampler = _create_resampler(capture_rate)
        # Audio the failed stage and the resampler held back is lost, at any rate.
        if previous_rate:
            self._deliver_gap(GAP_ECHO_FAILED)

    def _disconnect(self, error_code: str) -> None:
        if self._stop.is_set():
            return
        logger.warning(
            "Microphone disconnected (reason=%s error_type=%s)", error_code, self._failure_type
        )
        self._close_stream()
        # The reference stream must be closed before PortAudio is refreshed.
        self._close_stage()
        self._publish(CaptureStatus(CAPTURE_DISCONNECTED, error_code, echo_state=ECHO_OFF))

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        self._format = None
        if stream is not None:
            close_input_stream(stream)

    def _close_stage(self) -> None:
        if not self._stage_rate:
            return
        self._stage_rate = 0
        self._stage_open_rate = 0
        self._resampler = None
        try:
            # Held-back audio is dropped: a close ends the stretch it belonged to.
            self._stage.flush()
        except Exception:
            logger.warning("Echo stage did not flush cleanly", exc_info=True)
            self._drop_borrowed_stage(self._stage)
        try:
            self._stage.close()
        except Exception:
            logger.warning("Echo stage did not close cleanly", exc_info=True)
            self._drop_borrowed_stage(self._stage)

    def _drop_borrowed_stage(self, stage: EchoStage) -> None:
        if stage is self._borrowed_stage:
            self._borrowed_stage = None

    def _initial_stage(self) -> EchoStage:
        """The pool's stage when ready in time, else a pass-through that awaits it."""
        if not self._echo_cancellation:
            return PassThroughEchoStage(ECHO_OFF)
        pool = self._echo_stages
        stage = pool.acquire(self._echo_stage_wait) if pool is not None else None
        if stage is not None:
            self._borrowed_stage = stage
            return stage
        if pool is None or pool.unavailable:
            return PassThroughEchoStage(ECHO_UNAVAILABLE)
        logger.info("Echo cancellation is still starting; listening without it meanwhile")
        self._awaiting_stage = True
        return PassThroughEchoStage(ECHO_STARTING, output_rate=ECHO_RECORDING_SAMPLE_RATE)

    def _attach_ready_stage(self) -> None:
        """Replace the ``starting`` pass-through once the pool has the stage (between blocks)."""
        pool = self._echo_stages
        capture_format = self._format
        assert pool is not None and capture_format is not None
        stage = pool.acquire()
        if stage is None:
            if pool.unavailable:
                self._awaiting_stage = False
                self._stage.state = ECHO_UNAVAILABLE  # still the pass-through
                self._publish_echo_state()
            return
        self._awaiting_stage = False
        self._borrowed_stage = stage
        pass_through_rate = self._stage_rate
        resampler = self._resampler
        self._emit(self._stage.flush())
        self._stage = stage
        self._stage_rate = 0  # the pass-through holds nothing to close
        attached = self._prepare_stage(capture_format.sample_rate)
        if self._stage_rate == pass_through_rate:
            self._resampler = resampler  # the 16 kHz projection continues seamlessly
        else:
            self._deliver_gap(GAP_ECHO_ATTACHED if attached else GAP_ECHO_FAILED)
        if attached:
            logger.info("Echo cancellation became ready mid-capture (state=%s)", self._stage.state)
        self._publish_echo_state()

    def _publish_echo_state(self) -> None:
        state = self._stage.state
        with self._lock:
            current = self._status
        if current.state == CAPTURE_CAPTURING and current.echo_state != state:
            self._publish(
                CaptureStatus(current.state, current.error_code, current.microphone, state)
            )

    def _publish(self, status: CaptureStatus) -> None:
        with self._lock:
            self._status = status
        try:
            self._on_status(status)
        except Exception:
            logger.exception("Capture status listener failed")

    def _unsubscribe(self, subscription: CaptureSubscription) -> None:
        with self._lock:
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)


def _close_stage_quietly(stage: EchoStage) -> None:
    try:
        stage.close()
    except Exception:
        logger.debug("Echo stage did not close cleanly", exc_info=True)


def _import_sounddevice() -> Any:
    import sounddevice  # type: ignore[import-untyped]

    return sounddevice


def _read_available(stream: Any) -> int:
    try:
        return max(0, int(stream.read_available))
    except Exception:
        return 0


def _is_digital_silence(samples: np.ndarray) -> bool:
    return not samples.size or int(np.abs(samples.astype(np.int32)).max()) <= _DIGITAL_SILENCE_PEAK


def _to_int16(samples: np.ndarray, dtype: str) -> np.ndarray:
    if dtype == "float32":
        scaled = np.clip(samples.astype(np.float32), -1.0, 1.0) * 32767.0
        return np.asarray(np.clip(scaled, -32768, 32767), dtype=np.int16)
    return np.asarray(samples, dtype=np.int16)


def _create_resampler(source_rate: int, output_rate: int = DETECTION_SAMPLE_RATE) -> Any:
    """A stateful int16 resampler to 16 kHz, or ``None`` when no projection is needed."""
    if source_rate in (0, output_rate):
        return None
    import soxr  # type: ignore[import-untyped]

    return soxr.ResampleStream(source_rate, output_rate, 1, dtype="int16")
