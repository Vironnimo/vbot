"""Shared speech result dataclasses without service dependencies."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Any, Literal

from core.utils.errors import TaskError

JsonObject = dict[str, Any]


class SpeechError(TaskError):
    """Base class for expected speech errors."""


class SpeechBusyError(SpeechError):
    """The bounded transcription queue has no capacity for another recording."""


class SpeechOptionRejectedError(SpeechError):
    """The Provider explicitly rejected a configured synthesis option before audio."""

    def __init__(self, option: Literal["voice", "output format"]) -> None:
        self.option = option
        super().__init__(f"The provider rejected the selected {option}.")


@dataclass(frozen=True)
class SpeechAudioChunk:
    """Playable mono PCM16 little-endian samples, delivered before synthesis ends."""

    audio: bytes
    sample_rate_hz: int


type SpeechAudioCallback = Callable[[SpeechAudioChunk], Awaitable[None]]


class SpeechProgress:
    """One request's bounded progress snapshot, shared with its inference worker."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._phase = "preparing"
        self._started = monotonic()

    def update(self, phase: str) -> None:
        with self._lock:
            self._phase = phase

    def snapshot(self) -> JsonObject:
        with self._lock:
            return {"phase": self._phase, "elapsed_seconds": int(monotonic() - self._started)}


@dataclass(frozen=True)
class SpeechTranscriptionResult:
    """Normalized speech-to-text result."""

    text: str
    language: str | None = None
    segments: tuple[JsonObject, ...] = ()
    usage: JsonObject | None = None
    raw: JsonObject | None = None
    words: tuple[JsonObject, ...] = ()

    def to_dict(self) -> JsonObject:
        payload: JsonObject = {"text": self.text}
        if self.language:
            payload["language"] = self.language
        if self.segments:
            payload["segments"] = [dict(segment) for segment in self.segments]
        if self.words:
            payload["words"] = [dict(word) for word in self.words]
        if self.usage is not None:
            payload["usage"] = dict(self.usage)
        return payload


@dataclass(frozen=True)
class SpeechSynthesisResult:
    """Normalized text-to-speech result."""

    audio: bytes
    media_type: str
    format: str
    generation_id: str | None = None
