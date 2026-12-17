"""Voice commands: recording a spoken command, then transcribing and sending it.

:class:`CommandRecorder` records one command at a time on its own thread
(``vbot-voice-recorder``) from a dedicated capture subscription that starts at
the detection pre-roll. Its own speech detector finds the start and the end
of the utterance on 32 ms hops, including the detection pre-roll:

- the pre-roll and later non-speech audio wait in a short pre-speech buffer
  (:data:`PRE_SPEECH_SECONDS`) and are kept once speech starts, so the first
  syllable is never clipped;
- :data:`SPEECH_END_SILENCE_SECONDS` of silence after speech ends the
  recording; no speech within :data:`SPEECH_START_TIMEOUT_SECONDS` ends it as
  ``no_speech``;
- the kept audio never reaches the server's upload budget, and a recording
  ends after :data:`MAX_RECORDING_SECONDS` at the latest; both end it like
  the trailing silence does, keeping what was captured;
- a user stop ends the recording and keeps what was captured;
- a capture gap discards the recording: ``microphone_read_failed`` when the
  microphone could not be read, ``recording_interrupted`` for any other
  missing audio (an overflow, a lagging reader, the echo stage attaching or
  failing, a changed recording rate).

The WAV uses the capture's recording rate (the echo stage output).

:class:`CommandPipeline` processes finished recordings on up to three daemon
workers (``vbot-voice-command-N``): transcribe, drop reserved cancel phrases,
then check wakeword commands and send misses to the resolved Session. Commands
run in submission order per Agent. A ready transcript waiting for an earlier
command occupies no worker. The pipeline never blocks the listener, and stops
without publishing once its stop event is set.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from desktop.speech.capture import (
    GAP_READ_FAILED,
    AudioBlock,
    CaptureGap,
    CaptureSubscription,
    encode_wav,
)
from desktop.speech.server_client import SpeechRequestCancelled, SpeechServerError
from desktop.wakeword._speech_detection import (
    ERROR_SPEECH_DETECTOR_UNAVAILABLE,
    SPEECH_HOP_SAMPLES,
    SpeechDetector,
)
from desktop.wakeword.contracts import EVENT_WAKEWORD_COMPLETED, EVENT_WAKEWORD_FAILED
from desktop.wakeword.server_client import VoiceServerClient, WakewordResult

logger = logging.getLogger("vbot.desktop.wakeword.commands")

PRE_SPEECH_SECONDS = 0.4
"""Audio kept from before the first speech (covers the detection pre-roll)."""

SPEECH_END_SILENCE_SECONDS = 1.0
SPEECH_START_TIMEOUT_SECONDS = 1.5
MAX_RECORDING_SECONDS = 120.0
"""Longest recording; audio read from the capture, the pre-roll not counted."""
SUBSCRIPTION_SECONDS = 10.0
"""Queue bound of the recording subscription."""

OUTCOME_AUDIO = "audio"
OUTCOME_NO_SPEECH = "no_speech"
OUTCOME_FAILED = "failed"
OUTCOME_CANCELLED = "cancelled"

STAGE_TRANSCRIBING = "transcribing"
STAGE_SENDING = "sending"

EVENT_SENT = "sent"
EVENT_NO_SPEECH = "no_speech"
EVENT_CANCELLED = "cancelled"
EVENT_TRANSCRIPTION_FAILED = "transcription_failed"
EVENT_COMMAND_FAILED = "command_failed"

ERROR_MICROPHONE_READ_FAILED = "microphone_read_failed"
ERROR_RECORDING_INTERRUPTED = "recording_interrupted"
ERROR_PIPELINE_FAILED = "pipeline_failed"

MAX_COMMAND_WORKERS = 3

_HOP_BYTES = SPEECH_HOP_SAMPLES * 2
_HOP_SECONDS = SPEECH_HOP_SAMPLES / 16000
_SILENCE_HOPS = int(SPEECH_END_SILENCE_SECONDS / _HOP_SECONDS)
_START_TIMEOUT_HOPS = int(SPEECH_START_TIMEOUT_SECONDS / _HOP_SECONDS)
_READ_TIMEOUT_SECONDS = 0.1
_VOICE_CANCEL_PHRASES = frozenset(["abbrechen", "vergiss es"])


def is_voice_cancel_phrase(transcript: str) -> bool:
    """Whether a transcript is, or ends with, a reserved cancel phrase."""
    normalized = re.sub(r"[^\wäöüß]+", " ", transcript.casefold(), flags=re.UNICODE).strip()
    return any(
        normalized == phrase or normalized.endswith(f" {phrase}")
        for phrase in _VOICE_CANCEL_PHRASES
    )


@dataclass(frozen=True)
class RecordingResult:
    """How one recording ended; ``wav`` is set for ``audio``, ``error_code`` for ``failed``."""

    outcome: str
    wav: bytes | None = None
    error_code: str | None = None


class CommandRecorder:
    """Records one spoken command at a time.

    ``budget_bytes`` returns the current upload budget for the recorded audio
    payload without blocking. The speech detector is created on the first
    recording and reused. A failed detector discards the recording.
    """

    def __init__(
        self,
        *,
        stop_event: threading.Event,
        speech_detector_factory: Callable[[], SpeechDetector | None],
        budget_bytes: Callable[[], int],
    ) -> None:
        self._stop = stop_event
        self._speech_detector_factory = speech_detector_factory
        self._budget_bytes = budget_bytes
        self._lock = threading.Lock()
        self._busy = False
        self._threads: list[threading.Thread] = []
        self._detector: SpeechDetector | None = None

    def start(
        self,
        pre_roll: Sequence[AudioBlock],
        subscription: CaptureSubscription,
        on_done: Callable[[RecordingResult], None],
        *,
        finish_requested: threading.Event | None = None,
        recheck: Callable[[], str | None] | None = None,
    ) -> bool:
        """Record from ``subscription`` seeded with ``pre_roll``; ``False`` while busy.

        Pass the subscription's ``until`` event as ``finish_requested`` to keep
        exactly the blocks and gaps delivered before a manual stop.
        ``on_done`` receives the result on the recorder thread, also when the
        recording is cancelled or fails. The recorder closes the subscription
        and is ready for the next recording before ``on_done`` runs, so the
        handler may already start one.
        """
        with self._lock:
            if self._busy:
                return False
            thread = threading.Thread(
                target=self._run,
                args=(
                    tuple(pre_roll),
                    subscription,
                    on_done,
                    finish_requested or threading.Event(),
                    recheck,
                ),
                name="vbot-voice-recorder",
                daemon=True,
            )
            thread.start()
            self._busy = True
            self._threads = [*(alive for alive in self._threads if alive.is_alive()), thread]
        return True

    def join(self, timeout: float) -> bool:
        """Wait for the recording threads; ``True`` once none runs."""
        deadline = time.monotonic() + timeout
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)

    def _run(
        self,
        pre_roll: tuple[AudioBlock, ...],
        subscription: CaptureSubscription,
        on_done: Callable[[RecordingResult], None],
        user_stop: threading.Event,
        recheck: Callable[[], str | None] | None,
    ) -> None:
        try:
            problem = recheck() if recheck is not None else None
            if problem is not None:
                result = RecordingResult(OUTCOME_FAILED, error_code=problem)
            else:
                result = self._record(pre_roll, subscription, user_stop)
        except Exception:
            logger.exception("Voice command recording failed unexpectedly")
            result = RecordingResult(OUTCOME_FAILED, error_code=ERROR_PIPELINE_FAILED)
        finally:
            subscription.close()
            with self._lock:
                self._busy = False
        try:
            on_done(result)
        except Exception:
            logger.exception("Voice recording result handler failed")

    def _record(
        self,
        pre_roll: tuple[AudioBlock, ...],
        subscription: CaptureSubscription,
        user_stop: threading.Event,
    ) -> RecordingResult:
        if self._detector is None:
            self._detector = self._speech_detector_factory()
        detector = self._detector
        if detector is None:
            return RecordingResult(OUTCOME_FAILED, error_code=ERROR_SPEECH_DETECTOR_UNAVAILABLE)
        detector.reset()
        budget = self._budget_bytes()
        rate = pre_roll[-1].recording_rate if pre_roll else None
        pre_speech: deque[AudioBlock] = deque()
        pre_speech_seconds = 0.0
        remaining_pre_roll = deque(pre_roll)
        kept: list[bytes] = []
        kept_bytes = 0
        has_speech = False
        silent_hops = 0
        waited_hops = 0
        recorded_seconds = 0.0
        pending = bytearray()

        while True:
            if self._stop.is_set():
                return RecordingResult(OUTCOME_CANCELLED)
            # The subscription stops accepting new audio at the button press.
            # Process everything already delivered, even if scoring fell behind.
            finishing = user_stop.is_set()
            from_pre_roll = bool(remaining_pre_roll)
            item = (
                remaining_pre_roll.popleft()
                if from_pre_roll
                else subscription.read(0.0 if finishing else _READ_TIMEOUT_SECONDS)
            )
            if item is None:
                if subscription.closed:
                    return RecordingResult(OUTCOME_CANCELLED)
                if finishing:
                    logger.info("Voice recording stopped by the user")
                    break
                continue
            if isinstance(item, CaptureGap):
                logger.warning("Voice recording lost audio (%s); discarding it", item.reason)
                return RecordingResult(
                    OUTCOME_FAILED,
                    error_code=(
                        ERROR_MICROPHONE_READ_FAILED
                        if item.reason == GAP_READ_FAILED
                        else ERROR_RECORDING_INTERRUPTED
                    ),
                )
            if rate is None:
                rate = item.recording_rate
            elif item.recording_rate != rate:
                logger.warning("Voice recording rate changed; discarding it")
                return RecordingResult(OUTCOME_FAILED, error_code=ERROR_RECORDING_INTERRUPTED)

            if not from_pre_roll:
                recorded_seconds += item.duration
            pending += item.pcm16
            decisions: list[bool] = []
            while len(pending) >= _HOP_BYTES:
                hop = bytes(pending[:_HOP_BYTES])
                del pending[:_HOP_BYTES]
                try:
                    decisions.append(detector.is_speech(hop))
                except Exception:
                    logger.warning("Command speech detection failed", exc_info=True)
                    self._detector = None
                    return RecordingResult(
                        OUTCOME_FAILED, error_code=ERROR_SPEECH_DETECTOR_UNAVAILABLE
                    )
            trailing_silence = _trailing_silence(decisions)

            if has_speech:
                if kept_bytes + len(item.recording) > budget:
                    logger.warning("Voice recording reached the speech upload budget; stopping")
                    break
                kept.append(item.recording)
                kept_bytes += len(item.recording)
                if any(decisions):
                    silent_hops = trailing_silence
                else:
                    silent_hops += len(decisions)
            elif any(decisions):
                has_speech = True
                # A small server budget may be shorter than the pre-roll. Keep
                # the first speech ahead of the oldest background audio, and
                # respect the budget from the very first retained block.
                first_speech = item.recording[: budget // 2 * 2]
                prefix = b"".join(block.recording for block in pre_speech)
                prefix_bytes = (budget - len(first_speech)) // 2 * 2
                if prefix_bytes:
                    kept.append(prefix[-prefix_bytes:])
                kept.append(first_speech)
                kept_bytes = sum(len(chunk) for chunk in kept)
                pre_speech.clear()
                silent_hops = trailing_silence
            else:
                pre_speech.append(item)
                pre_speech_seconds += item.duration
                while (
                    len(pre_speech) > 1
                    and pre_speech_seconds - pre_speech[0].duration >= PRE_SPEECH_SECONDS
                ):
                    pre_speech_seconds -= pre_speech.popleft().duration
                if not from_pre_roll:
                    waited_hops += len(decisions)

            if has_speech and silent_hops >= _SILENCE_HOPS:
                break
            if not has_speech and waited_hops >= _START_TIMEOUT_HOPS:
                break
            if recorded_seconds >= MAX_RECORDING_SECONDS:
                logger.warning("Voice recording reached %.0f seconds; stopping", recorded_seconds)
                break

        if not has_speech or rate is None:
            logger.info("Voice recording heard no speech")
            return RecordingResult(OUTCOME_NO_SPEECH)
        return RecordingResult(OUTCOME_AUDIO, wav=encode_wav(b"".join(kept), rate))


def _trailing_silence(decisions: list[bool]) -> int:
    count = 0
    for is_speech in reversed(decisions):
        if is_speech:
            break
        count += 1
    return count


@dataclass(frozen=True)
class Command:
    """One recorded command waiting for the server."""

    command_id: str
    model_id: str
    agent_id: str
    session_behavior: str
    session_id: str | None
    wav: bytes


@dataclass(frozen=True)
class CommandOutcome:
    """How one command ended: ``kind`` is an event kind (``sent``, ``command_failed``, ...)."""

    command_id: str
    model_id: str
    kind: str
    agent_id: str | None = None
    session_id: str | None = None
    error_code: str | None = None
    wakeword_result: WakewordResult | None = None


@dataclass(eq=False)
class _PendingCommand:
    command: Command
    transcript: str | None = None


class CommandPipeline:
    """Transcribes and sends recorded commands on up to ``max_workers`` daemon threads.

    ``on_stage(command_id, stage)`` reports ``transcribing`` and ``sending``;
    ``on_outcome`` receives exactly one :class:`CommandOutcome` per command,
    unless the request was cancelled or the pipeline stopped or closed before delivery.
    Transcriptions run in parallel; Session resolution and sending follow
    submission order per Agent. Waiting transcripts leave workers free.
    """

    def __init__(
        self,
        client: VoiceServerClient,
        *,
        stop_event: threading.Event,
        on_stage: Callable[[str, str], None],
        on_outcome: Callable[[CommandOutcome], None],
        max_workers: int = MAX_COMMAND_WORKERS,
    ) -> None:
        self._client = client
        self._stop = stop_event
        self._on_stage = on_stage
        self._on_outcome = on_outcome
        self._max_workers = max_workers
        self._condition = threading.Condition()
        self._queue: deque[_PendingCommand] = deque()
        self._ready: deque[_PendingCommand] = deque()
        self._pending: dict[str, deque[_PendingCommand]] = {}
        self._workers: list[threading.Thread] = []
        self._idle_workers = 0
        self._closed = False

    def submit(self, command: Command) -> bool:
        """Queue one command; return False if stopped or a worker could not start."""
        with self._condition:
            if self._closed or self._stop.is_set():
                return False
            if (
                len(self._queue) + len(self._ready) >= self._idle_workers
                and len(self._workers) < self._max_workers
            ):
                worker = threading.Thread(
                    target=self._work,
                    name=f"vbot-voice-command-{len(self._workers) + 1}",
                    daemon=True,
                )
                try:
                    worker.start()
                except RuntimeError:
                    logger.exception("Voice command worker could not start")
                    return False
                self._workers.append(worker)
            # Only admit the recording after startup. A later submission
            # must never pick up audio from a rejected command.
            pending = _PendingCommand(command)
            self._pending.setdefault(command.agent_id, deque()).append(pending)
            self._queue.append(pending)
            self._condition.notify()
        return True

    def close(self, timeout: float) -> bool:
        """Discard commands waiting to transcribe or send and wait for the workers.

        A command already talking to the server finishes its current request
        first; ``False`` when a worker is still busy after ``timeout``.
        """
        with self._condition:
            self._closed = True
            self._queue.clear()
            self._ready.clear()
            self._pending.clear()
            self._condition.notify_all()
            workers = list(self._workers)
        deadline = time.monotonic() + timeout
        for worker in workers:
            worker.join(max(0.0, deadline - time.monotonic()))
        return not any(worker.is_alive() for worker in workers)

    def _work(self) -> None:
        while True:
            with self._condition:
                self._idle_workers += 1
                self._condition.wait_for(
                    lambda: self._closed or bool(self._ready) or bool(self._queue)
                )
                self._idle_workers -= 1
                if self._closed:
                    return
                pending = self._ready.popleft() if self._ready else self._queue.popleft()
            result = self._process(pending.command, pending.transcript)
            if isinstance(result, str):
                with self._condition:
                    if not self._closed:
                        pending.transcript = result
                        pending.command = replace(pending.command, wav=b"")
                        if self._pending[pending.command.agent_id][0] is pending:
                            self._ready.append(pending)
                            self._condition.notify()
                continue
            if result is not None and not self._stop.is_set():
                try:
                    self._on_outcome(result)
                except Exception:
                    logger.exception("Voice command outcome handler failed")
            self._finish(pending)

    def _finish(self, pending: _PendingCommand) -> None:
        with self._condition:
            commands = self._pending.get(pending.command.agent_id)
            if commands is None:
                return  # close() discarded all pending commands.
            was_first = commands[0] is pending
            commands.remove(pending)
            if not commands:
                del self._pending[pending.command.agent_id]
            elif was_first and commands[0].transcript is not None:
                self._ready.append(commands[0])
                self._condition.notify()

    def _process(self, command: Command, transcript: str | None) -> str | CommandOutcome | None:
        def outcome(kind: str, **fields: Any) -> CommandOutcome:
            return CommandOutcome(command.command_id, command.model_id, kind, **fields)

        try:
            if self._stop.is_set():
                return None
            if transcript is None:
                self._on_stage(command.command_id, STAGE_TRANSCRIBING)
                try:
                    transcript = self._client.transcribe(command.wav).strip()
                except SpeechServerError as exc:
                    logger.warning(
                        "Voice command transcription failed (%s): %s", exc.error_code, exc
                    )
                    return outcome(EVENT_TRANSCRIPTION_FAILED, error_code=exc.error_code)
                if not transcript:
                    logger.info("Voice command transcript was empty")
                    return outcome(EVENT_NO_SPEECH)
                if is_voice_cancel_phrase(transcript):
                    logger.info("Voice command cancelled by a cancel phrase")
                    return outcome(EVENT_CANCELLED)
                return transcript
            self._on_stage(command.command_id, STAGE_SENDING)
            target = self._client.resolve_session(
                command.agent_id, command.session_behavior, command.session_id
            )
            result = self._client.try_wakeword_command(command.agent_id, target, transcript)
            if result is not None:
                logger.log(
                    logging.INFO
                    if result.ok and not result.notification_failed
                    else logging.WARNING,
                    "Wakeword command finished (ok=%s, notification_failed=%s)",
                    result.ok,
                    result.notification_failed,
                )
                return outcome(
                    EVENT_WAKEWORD_COMPLETED if result.ok else EVENT_WAKEWORD_FAILED,
                    agent_id=command.agent_id,
                    wakeword_result=result,
                )
            session_id = self._client.send_command(command.agent_id, target, transcript)
        except SpeechRequestCancelled:
            logger.debug("Voice command stopped with its listener")
            return None
        except SpeechServerError as exc:
            logger.warning("Voice command failed (%s)", exc.error_code)
            return outcome(
                EVENT_COMMAND_FAILED, agent_id=command.agent_id, error_code=exc.error_code
            )
        except Exception:
            if self._stop.is_set():
                logger.debug("Voice command stopped with its listener", exc_info=True)
                return None
            logger.exception("Voice command failed unexpectedly")
            return outcome(
                EVENT_COMMAND_FAILED, agent_id=command.agent_id, error_code=ERROR_PIPELINE_FAILED
            )
        logger.info(
            "Voice command sent (agent_id=%s, session_behavior=%s)",
            command.agent_id,
            command.session_behavior,
        )
        return outcome(EVENT_SENT, agent_id=command.agent_id, session_id=session_id)
