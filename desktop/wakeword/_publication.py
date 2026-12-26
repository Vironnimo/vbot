"""Voice status and event delivery in the order committed under the controller lock."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from desktop.speech.cues import CUE_DONE, CuePlayer
from desktop.speech.destination import SpeechDestination
from desktop.wakeword import contracts as voice

if TYPE_CHECKING:
    from desktop.speech.ducking import AudioDucking

logger = logging.getLogger("vbot.desktop.wakeword.controller")


class VoiceOutput:
    """One sequence for the current window, including across server switches."""

    def __init__(
        self,
        destination: SpeechDestination,
        sink: voice.VoiceEventSink,
        cues: CuePlayer | None,
        ducking: AudioDucking | None,
        initial_state: tuple[str, str | None],
    ) -> None:
        self._destination = destination
        self._sink = sink
        self._cues = cues
        self._ducking = ducking
        self._reported_state = initial_state
        self._release_ducking: Callable[[], None] | None = None
        self.sequence = 0

    def transition(self, state: str, error_code: str | None) -> None:
        previous_state, previous_error = self._reported_state
        if (state, error_code) != (previous_state, previous_error):
            self._reported_state = (state, error_code)
            logger.info("Voice state: %s%s", state, f" ({error_code})" if error_code else "")
            if state == voice.STATE_MICROPHONE_DISCONNECTED:
                if previous_state != voice.STATE_MICROPHONE_DISCONNECTED:
                    self.emit(voice.EVENT_MICROPHONE_DISCONNECTED, error_code=error_code)
            elif (
                state == voice.STATE_LISTENING
                and previous_state == voice.STATE_MICROPHONE_DISCONNECTED
            ):
                self.emit(voice.EVENT_MICROPHONE_RECONNECTED)
            elif state == voice.STATE_ERROR:
                self.emit(voice.EVENT_ERROR, error_code=error_code)

    def push(self, build_status: Callable[[], dict[str, Any]]) -> None:
        self.sequence += 1
        status = build_status()
        try:
            self._sink.publish_status(status, origin=self._destination.origin)
        except Exception:
            logger.exception("Voice status push failed")

    def recording(self, kind: str, recording: voice._Recording, *, completed: bool = False) -> None:
        # Every command recording starts and ends here, so other apps play
        # quieter exactly while one records.
        release, self._release_ducking = self._release_ducking, None
        if release is not None:
            release()
        if kind == voice.EVENT_RECORDING_STARTED and self._ducking is not None:
            self._release_ducking = self._ducking.hold()
        self.emit(
            kind,
            command_id=recording.command_id,
            model_id=recording.model_id,
            agent_id=recording.agent_id,
        )
        if completed and self._cues is not None:
            self._cues.play(CUE_DONE)

    def emit(self, kind: str, **fields: Any) -> None:
        self.sequence += 1
        event = {"sequence": self.sequence, "kind": kind}
        event.update({key: value for key, value in fields.items() if value is not None})
        try:
            self._sink.publish_event(event, origin=self._destination.origin)
        except Exception:
            logger.exception("Voice event push failed")
        cue = voice._EVENT_CUES.get(kind)
        if cue is not None and self._cues is not None:
            self._cues.play(cue)
