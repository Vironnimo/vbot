"""Reserve a wake phrase recording, start its recorder and submit completed audio."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from desktop.wakeword import contracts as voice

if TYPE_CHECKING:
    from desktop.speech.capture import CaptureSubscription
    from desktop.wakeword._publication import VoiceOutput
    from desktop.wakeword.commands import RecordingResult
    from desktop.wakeword.detection import Detection
    from desktop.wakeword.listener import ListenerSession

logger = logging.getLogger("vbot.desktop.wakeword.controller")
_STAGE_TRANSCRIBING = "transcribing"


class RecordingStart:
    """Subscribe under the controller lock. Open the recorder after releasing it."""

    def __init__(
        self,
        session: ListenerSession,
        recording: voice._Recording,
        detection: Detection,
        recheck: Callable[[], str | None] | None,
    ) -> None:
        self._session = session
        self._recording = recording
        self._detection = detection
        self._recheck = recheck
        self._subscription: CaptureSubscription | None = None
        # Bind the in-memory queue before a stop can arrive. Even the
        # first stop must cut off new blocks without losing the history.
        from desktop.wakeword.commands import SUBSCRIPTION_SECONDS

        try:
            assert session.capture is not None
            self._subscription = session.capture.subscribe(
                max_seconds=SUBSCRIPTION_SECONDS,
                after_index=detection.pre_roll[-1].index if detection.pre_roll else None,
                until=recording.finish_requested,
            )
        except Exception:
            logger.exception("Voice command subscription failed")

    def start(self, done: Callable[[RecordingResult], None]) -> None:
        from desktop.wakeword.commands import OUTCOME_FAILED, RecordingResult

        session, subscription = self._session, self._subscription
        if subscription is not None:
            try:
                assert session.recorder is not None
                if self._recheck is None:
                    session.prepare_transcription()
                if session.recorder.start(
                    self._detection.pre_roll,
                    subscription,
                    done,
                    finish_requested=self._recording.finish_requested,
                    recheck=self._recheck,
                ):
                    return
            except Exception:
                logger.exception("Voice command recording could not start")
            subscription.close()
        done(RecordingResult(OUTCOME_FAILED, error_code=voice.ERROR_PIPELINE_FAILED))


def finish_recording(
    session: ListenerSession | None,
    recording: voice._Recording,
    result: RecordingResult,
    output: VoiceOutput,
) -> dict[str, Any] | None:
    """Report the outcome and return the initial command status only after admission."""
    from desktop.wakeword.commands import (
        OUTCOME_AUDIO,
        OUTCOME_FAILED,
        OUTCOME_NO_SPEECH,
        Command,
    )

    output.recording(
        voice.EVENT_RECORDING_ENDED, recording, completed=result.outcome == OUTCOME_AUDIO
    )
    if result.outcome == OUTCOME_NO_SPEECH:
        output.emit(
            voice.EVENT_NO_SPEECH,
            command_id=recording.command_id,
            model_id=recording.model_id,
        )
    elif result.outcome == OUTCOME_FAILED:
        output.emit(
            voice.EVENT_COMMAND_FAILED,
            command_id=recording.command_id,
            model_id=recording.model_id,
            agent_id=recording.agent_id,
            error_code=result.error_code or voice.ERROR_PIPELINE_FAILED,
        )
    elif (
        result.outcome == OUTCOME_AUDIO
        and result.wav is not None
        and recording.agent_id is not None
    ):
        command = Command(
            command_id=recording.command_id,
            model_id=recording.model_id,
            agent_id=recording.agent_id,
            session_behavior=recording.session_behavior,
            session_id=recording.session_id,
            wav=result.wav,
        )
        # Submit before another detection can start its recording: the
        # pipeline's per-Agent order must match the recordings' order.
        if session and session.pipeline and session.pipeline.submit(command):
            return {
                "command_id": command.command_id,
                "model_id": command.model_id,
                "stage": _STAGE_TRANSCRIBING,
            }
        else:
            output.emit(
                voice.EVENT_COMMAND_FAILED,
                command_id=command.command_id,
                model_id=command.model_id,
                agent_id=command.agent_id,
                error_code=voice.ERROR_PIPELINE_FAILED,
            )
    return None
