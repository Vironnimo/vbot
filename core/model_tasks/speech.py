"""Provider-neutral speech execution service."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from core import model_tasks
from core.debug import SpeechDebugStore
from core.model_tasks._worker_process import MODEL_CLEANUP_WORKERS
from core.model_tasks.artifacts import (
    OutputWriteError,
    StoredArtifact,
    TaskArtifactStore,
    os_error_reason,
    persist_artifacts,
)
from core.model_tasks.constants import (
    DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS,
    TASK_SPEECH_TO_TEXT,
    TASK_TEXT_TO_SPEECH,
)
from core.model_tasks.model_tasks import TaskModelBinding
from core.model_tasks.speech_audio import synthesis_format_from_media_type
from core.model_tasks.speech_input import (
    PreparedTranscriptionAudio,
    SpeechInputError,
    TranscriptionInputPolicy,
    prepare_transcription_audio,
)
from core.model_tasks.speech_local import (
    PRELOAD_OPTION,
    LocalSpeechError,
    LocalSpeechExecutionError,
    LocalSpeechExecutor,
    LocalSpeechSetup,
)
from core.model_tasks.speech_loudness import SpeechPlaybackLevels, normalize_recording
from core.model_tasks.speech_playback import SpeechPlaybackStore
from core.model_tasks.speech_types import (
    SpeechAudioCallback,
    SpeechAudioChunk,
    SpeechBusyError,
    SpeechError,
    SpeechProgress,
    SpeechSynthesisResult,
    SpeechTranscriptionResult,
)
from core.model_tasks.task_execution import (
    TASK_BINDING_WORKERS,
    TaskAttempt,
    TaskBindingResolver,
    TaskUsage,
    TaskUsageContext,
)
from core.providers.errors import ProviderError, ProviderOutcomeUnknownError
from core.providers.task_client import TaskClientRuntime, TaskRequestRoute, prepare_task_client
from core.settings import DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES
from core.storage.layout import DataDirectoryLayout
from core.usage import UsageRecorder
from core.utils.errors import VBotError
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, cancel_and_wait, settle_before_cancelling

if TYPE_CHECKING:
    from core.model_tasks.speech_providers import ProviderSpeechClient

JsonObject = dict[str, Any]
_LOGGER = get_logger("speech")
_MAX_CONCURRENT_TRANSCRIPTIONS = 2
_MAX_PENDING_TRANSCRIPTIONS = 4


class SpeechConfigurationError(SpeechError):
    """Raised when STT/TTS is not configured."""


class SpeechArtifactNotFoundError(SpeechError):
    """Raised when a requested speech artifact no longer exists."""


class SpeechUnsupportedTargetError(SpeechError):
    """Raised when a configured speech target has no execution adapter."""


class SpeechExecutionError(SpeechError):
    """Raised when a provider speech request fails."""


class SpeechOutcomeUnknownError(SpeechExecutionError):
    """Raised when a speech request may have completed at the provider."""

    code = ProviderOutcomeUnknownError.code

    def __init__(self, message: str, *, operation_key: str) -> None:
        self.operation_key = operation_key
        super().__init__(message)


@dataclass(frozen=True)
class SpeechArtifact:
    """Persisted TTS artifact metadata."""

    id: str
    filename: str
    media_type: str
    size_bytes: int
    file_path: Path

    @property
    def url(self) -> str:
        return f"/api/speech/artifacts/{self.id}"

    def to_dict(self) -> JsonObject:
        return {
            "id": self.id,
            "kind": "speech",
            "filename": self.filename,
            "media_type": self.media_type,
            "size_bytes": self.size_bytes,
            "url": self.url,
        }


class SpeechService:
    """Execute STT/TTS through configured task-model bindings."""

    def __init__(
        self,
        model_tasks: Any,
        runtime: TaskClientRuntime,
        data_dir: str | Path,
        *,
        local_executor: LocalSpeechExecutor | None = None,
        transcription_audio_getter: Callable[[], Mapping[str, Any]] | None = None,
        usage_recorder: UsageRecorder | None = None,
        max_input_bytes: int = DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES,
        debug_recordings: SpeechDebugStore | None = None,
    ) -> None:
        self._runtime = runtime
        self._debug_recordings = debug_recordings
        self._max_input_bytes = max_input_bytes
        self._transcriptions = asyncio.Semaphore(_MAX_CONCURRENT_TRANSCRIPTIONS)
        self._pending_transcriptions = 0
        self._rejected_formats: dict[
            tuple[str, TaskRequestRoute | None, str], dict[str, float]
        ] = {}
        self._input_workers = BoundedWorkerPool(name="speech_input", max_workers=2)
        self._preload_jobs: dict[asyncio.Task[None], str] = {}
        self._closed = False
        self.playbacks = SpeechPlaybackStore()
        self._usage_recorder = usage_recorder
        self._resolver = TaskBindingResolver(
            model_tasks,
            configuration_error=SpeechConfigurationError,
            throttled_error=SpeechExecutionError,
        )
        self._artifact_dir = DataDirectoryLayout(data_dir).speech
        self._artifacts = TaskArtifactStore(
            self._artifact_dir,
            kind="speech",
            error=SpeechConfigurationError,
            not_found_error=SpeechArtifactNotFoundError,
        )
        self._local_executor = local_executor or LocalSpeechExecutor(
            engines_dir=DataDirectoryLayout(data_dir).speech_engines
        )
        self._transcription_audio_getter = transcription_audio_getter or (
            lambda: {"transcription_audio": dict(DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS)}
        )

    @property
    def has_transcription_capacity(self) -> bool:
        """Whether another recording fits in the bounded admission queue now."""
        return not self._closed and self._pending_transcriptions < _MAX_PENDING_TRANSCRIPTIONS

    def _require_open(self) -> None:
        if self._closed:
            raise SpeechConfigurationError("Speech service is closed")

    async def transcribe(
        self,
        audio: bytes,
        *,
        filename: str = "recording.webm",
        media_type: str = "application/octet-stream",
        progress: SpeechProgress | None = None,
    ) -> SpeechTranscriptionResult:
        """Transcribe one audio blob using the configured STT binding."""

        if not audio:
            raise SpeechConfigurationError("Audio input is empty")
        if len(audio) > self._max_input_bytes:
            raise SpeechInputError(
                "Audio input exceeds the configured upload limit", too_large=True
            )
        self._require_open()
        if not self.has_transcription_capacity:
            raise SpeechBusyError(
                "Transcription is busy. Retry after an active recording finishes."
            )
        # Admission and the counter run on the Event Loop before the first wait.
        # Bound retained queued recordings as well as decoder/Provider work.
        self._pending_transcriptions += 1
        try:
            if progress is not None:
                progress.update("queued")
            async with self._transcriptions:
                self._require_open()
                capture = (
                    await self._input_workers.run(self._debug_recordings.begin, audio, media_type)
                    if self._debug_recordings is not None
                    else None
                )
                result = None
                error = None
                try:
                    result = await self._transcribe(audio, filename, media_type, progress)
                    return result
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    if capture is not None:
                        capture.finish(result.text if result is not None else None, error)
        finally:
            self._pending_transcriptions -= 1

    async def _transcribe(
        self, audio: bytes, filename: str, media_type: str, progress: SpeechProgress | None
    ) -> SpeechTranscriptionResult:
        async def execute(attempt: TaskAttempt) -> SpeechTranscriptionResult:
            _binding, options, target_ref = attempt.binding, attempt.options, attempt.target

            usage = TaskUsage(self._usage_recorder, TASK_SPEECH_TO_TEXT, target_ref)
            if target_ref.kind == "local":
                try:
                    async with usage.attempt() as call_id:
                        result = await self._local_executor.transcribe(
                            target_ref.local_id,
                            audio,
                            filename=filename,
                            media_type=media_type,
                            options=options,
                            progress=progress,
                        )
                        await usage.update(call_id, result.usage)
                        return result
                except LocalSpeechExecutionError as exc:
                    raise SpeechExecutionError(str(exc)) from exc
                except LocalSpeechError as exc:
                    raise SpeechUnsupportedTargetError(str(exc)) from exc

            try:
                provider_client = await prepare_task_client(
                    lambda: model_tasks.ProviderSpeechClient,
                    self._runtime,
                    target_ref,
                    usage_observer=usage,
                )
                return await self._transcribe_provider(
                    provider_client, attempt, audio, media_type, progress
                )
            except SpeechError:
                raise
            except ProviderOutcomeUnknownError as exc:
                _LOGGER.warning(
                    "Speech transcription outcome unknown for target=%s", target_ref.target
                )
                raise SpeechOutcomeUnknownError(str(exc), operation_key=exc.operation_key) from exc
            except VBotError as exc:
                # ProviderError / NetworkError / ProviderAuthError / … are
                # expected provider failures, not crashes.
                _LOGGER.warning(
                    "Speech transcription failed for target=%s: %s",
                    target_ref.target,
                    exc,
                )
                raise SpeechExecutionError(str(exc)) from exc

            except Exception as exc:
                _LOGGER.error("Speech transcription failed", exc_info=True)
                raise SpeechExecutionError(str(exc)) from exc

        try:
            return await self._resolver.execute(TASK_SPEECH_TO_TEXT, execute)
        except SpeechConfigurationError as exc:
            _LOGGER.warning("Speech transcription unavailable: %s", exc)
            raise

    async def _transcribe_provider(
        self,
        provider_client: ProviderSpeechClient,
        attempt: TaskAttempt,
        audio: bytes,
        source_media_type: str,
        progress: SpeechProgress | None,
    ) -> SpeechTranscriptionResult:
        policy = provider_client.transcription_input_policy()
        route = (
            attempt.target.target,
            policy.route,
            sha256(json.dumps(attempt.options, sort_keys=True).encode()).hexdigest(),
        )
        known = self._rejected_formats.get(route, {})
        rejected = {name for name, expiry in known.items() if expiry > monotonic()}
        newly_rejected: set[str] = set()
        while True:
            self._require_open()
            if progress is not None:
                progress.update("preparing")
            prepared = await self._prepare_input(
                audio, source_media_type, replace(policy, rejected_formats=frozenset(rejected))
            )
            self._require_open()
            if progress is not None:
                progress.update("transcribing")
            try:
                result = await provider_client.transcribe(
                    prepared.audio,
                    filename=prepared.filename,
                    media_type=prepared.media_type,
                    options=attempt.options,
                )
            except ProviderError as exc:
                sent = prepared.filename.rsplit(".", 1)[-1]
                from core.model_tasks.speech_providers import rejects_transcription_format

                if not rejects_transcription_format(exc, sent) or not (
                    {"wav", "flac"} & policy.accepted_formats - rejected - {sent}
                ):
                    raise
                rejected.add(sent)
                newly_rejected.add(sent)
                continue
            if newly_rejected:
                if route not in self._rejected_formats and len(self._rejected_formats) >= 256:
                    del self._rejected_formats[next(iter(self._rejected_formats))]
                observations = self._rejected_formats.setdefault(route, {})
                observations.update(dict.fromkeys(newly_rejected, monotonic() + 3600))
            return result

    async def _prepare_input(
        self, audio: bytes, source_media_type: str, policy: TranscriptionInputPolicy
    ) -> PreparedTranscriptionAudio:
        cancelled = threading.Event()

        def check_cancel() -> None:
            if cancelled.is_set():
                raise asyncio.CancelledError()

        def prepare() -> PreparedTranscriptionAudio:
            return prepare_transcription_audio(
                audio,
                self._transcription_audio_getter(),
                policy,
                source_media_type=source_media_type,
                check_cancel=check_cancel,
            )

        work = asyncio.create_task(self._input_workers.run(prepare))
        try:
            await asyncio.wait((work,))
        except asyncio.CancelledError:
            cancelled.set()
            work.cancel()
            await settle_before_cancelling(asyncio.gather(work, return_exceptions=True))
            raise
        return work.result()

    async def prepare_transcription(self) -> str:
        """Start loading the bound local STT engine because a transcription is coming.

        Returns without waiting: ``loaded`` or ``loading`` for a local engine,
        ``not_local`` when a Provider transcribes, ``unavailable`` when no
        usable binding exists. Must run on the Event Loop.
        """
        result = "not_local"

        async def prepare(attempt: TaskAttempt) -> None:
            nonlocal result
            if attempt.target.kind == "local":
                state = await self._local_executor.prepare(attempt.target.local_id, attempt.options)
                if state == "unavailable":
                    raise SpeechConfigurationError("Local transcription is unavailable")
                result = state

        try:
            await self._resolver.resolve_async(TASK_SPEECH_TO_TEXT, validate=prepare)
        except SpeechConfigurationError:
            return "unavailable"
        return result

    def preload_configured(
        self, task_types: Iterable[str] = (TASK_SPEECH_TO_TEXT, TASK_TEXT_TO_SPEECH)
    ) -> None:
        """Start loading each bound local speech engine whose binding asks to preload.

        Called for both bindings after Runtime startup, and for a binding after it
        changed. A model that is already loaded stays; turning the option off
        unloads nothing.
        """
        if self._closed:
            return
        for task_type in task_types:
            # Superseded checks can still be settling an admitted binding read.
            # Keep them until completion so shutdown drains those workers too.
            for previous, kind in self._preload_jobs.items():
                if kind == task_type and not previous.cancelling():
                    previous.cancel()
            job = asyncio.create_task(self._preload_configured(task_type))
            self._preload_jobs[job] = task_type
            job.add_done_callback(self._preload_jobs.pop)

    async def _preload_configured(self, task_type: str) -> None:
        try:
            primary = await TASK_BINDING_WORKERS.run(self._resolver.binding_for, task_type)
            engines: dict[str, list[TaskModelBinding]] = {}
            for binding in (primary, *getattr(primary, "fallbacks", ())):
                if binding.target.startswith("local/"):
                    engines.setdefault(binding.target, []).append(binding)
            async with asyncio.TaskGroup() as group:
                for bindings in engines.values():
                    group.create_task(self._preload_engine(bindings))
        except SpeechConfigurationError:
            pass
        except Exception:
            _LOGGER.warning("Local speech preload check failed (task=%s)", task_type, exc_info=True)

    async def _preload_engine(self, bindings: list[TaskModelBinding]) -> None:
        # Repeated selections of one engine keep their configured option order.
        for binding in bindings:
            try:
                _, options, target = await TASK_BINDING_WORKERS.run(
                    self._resolver.resolve_binding, binding
                )
                if options.get(PRELOAD_OPTION) is True:
                    await self._local_executor.prepare(target.local_id, options)
            except SpeechConfigurationError:
                continue
            except Exception:
                _LOGGER.warning(
                    "Local speech preload check failed (target=%s)", binding.target, exc_info=True
                )

    async def transcription_binding_changed(self) -> None:
        """Retain every local STT engine selected in the configured chain."""
        local_ids: list[str] = []
        try:
            primary = await TASK_BINDING_WORKERS.run(
                self._resolver.binding_for, TASK_SPEECH_TO_TEXT
            )
            for binding in (primary, *getattr(primary, "fallbacks", ())):
                target = self._resolver.parse_target(binding.target)
                if target.kind == "local":
                    local_ids.append(target.local_id)
        except SpeechConfigurationError:
            pass
        self._local_executor.retain_transcription_model(
            local_ids[0] if local_ids else None,
            **({"fallback_ids": tuple(local_ids[1:])} if len(local_ids) > 1 else {}),
        )

    def local_setup_for(self, target: str) -> LocalSpeechSetup:
        return self._local_executor.setup_for(target)

    def local_memory_status(self) -> dict[str, Any]:
        return self._local_executor.memory_status()

    def local_activities(self) -> list[dict[str, Any]]:
        return self._local_executor.activities()

    async def unload_local(self, target: str) -> dict[str, Any]:
        return await self._local_executor.release_memory(target)

    def close(self) -> None:
        self._closed = True
        for job in self._preload_jobs:
            job.cancel()
        self.playbacks.close()
        self._local_executor.close()
        self._input_workers.shutdown()

    async def aclose(self) -> None:
        self._closed = True
        try:
            await cancel_and_wait(*self._preload_jobs)
        finally:
            await settle_before_cancelling(self._finish_close())

    async def _finish_close(self) -> None:
        await self.playbacks.aclose()
        await self._local_executor.aclose()
        await MODEL_CLEANUP_WORKERS.for_owner(self).run(self._input_workers.shutdown)

    async def synthesize(
        self,
        text: str,
        *,
        progress: SpeechProgress | None = None,
        usage_context: TaskUsageContext | None = None,
        on_audio: SpeechAudioCallback | None = None,
    ) -> SpeechSynthesisResult:
        """Synthesize one text string using the configured TTS binding."""

        normalized_text = text.strip() if isinstance(text, str) else ""
        if not normalized_text:
            raise SpeechConfigurationError("Text to synthesize must not be empty")
        self._require_open()

        playback = SpeechPlaybackLevels(on_audio) if on_audio is not None else None

        async def execute(attempt: TaskAttempt) -> SpeechSynthesisResult:
            self._require_open()
            _binding, options, target_ref = attempt.binding, attempt.options, attempt.target

            async def deliver_audio(chunk: SpeechAudioChunk) -> None:
                if chunk.audio and playback is not None:
                    attempt.seal()
                    await playback.deliver(chunk)

            callback = deliver_audio if on_audio is not None else None

            usage = TaskUsage(
                self._usage_recorder, TASK_TEXT_TO_SPEECH, target_ref, context=usage_context
            )
            if target_ref.kind == "local":
                try:
                    async with usage.attempt():
                        return await self._local_executor.synthesize(
                            target_ref.local_id,
                            normalized_text,
                            options=options,
                            progress=progress,
                            **({"on_audio": callback} if callback is not None else {}),
                        )
                except LocalSpeechExecutionError as exc:
                    raise SpeechExecutionError(str(exc)) from exc
                except LocalSpeechError as exc:
                    raise SpeechUnsupportedTargetError(str(exc)) from exc

            if progress is not None:
                progress.update("synthesizing")
            try:
                provider_client = await prepare_task_client(
                    lambda: model_tasks.ProviderSpeechClient,
                    self._runtime,
                    target_ref,
                    usage_observer=usage,
                )
                self._require_open()
                return await provider_client.synthesize(
                    normalized_text,
                    options=options,
                    **({"on_audio": callback} if callback is not None else {}),
                )
            except SpeechError:
                raise
            except ProviderOutcomeUnknownError as exc:
                _LOGGER.warning(
                    "Speech synthesis failed for target=%s: %s",
                    target_ref.target,
                    exc,
                )
                raise SpeechOutcomeUnknownError(
                    str(exc),
                    operation_key=exc.operation_key,
                ) from exc
            except VBotError as exc:
                # ProviderError / NetworkError / ProviderAuthError / … are
                # expected provider failures, not crashes.
                _LOGGER.warning(
                    "Speech synthesis failed for target=%s: %s",
                    target_ref.target,
                    exc,
                )
                raise SpeechExecutionError.from_provider(exc) from exc
            except Exception as exc:
                _LOGGER.error("Speech synthesis failed", exc_info=True)
                raise SpeechExecutionError(str(exc)) from exc

        result = await self._resolver.execute(TASK_TEXT_TO_SPEECH, execute)
        if playback is not None:
            try:
                await playback.finish()
            except Exception as exc:
                # A short reply can reach the consumer for the first time here.
                # Synthesis has succeeded and must never be retried for this.
                _LOGGER.warning(
                    "Speech playback failed after synthesis (error=%s)", type(exc).__name__
                )
                raise SpeechExecutionError("Could not finish speech playback") from exc
        audio_format = _extension_for_audio(result.media_type, result.format)
        return replace(result, audio=await normalize_recording(result.audio, audio_format))

    async def synthesize_artifact(
        self,
        text: str,
        *,
        progress: SpeechProgress | None = None,
        usage_context: TaskUsageContext | None = None,
        on_audio: SpeechAudioCallback | None = None,
    ) -> SpeechArtifact:
        """Synthesize speech and persist it as a runtime artifact."""

        result = await self.synthesize(
            text, progress=progress, usage_context=usage_context, on_audio=on_audio
        )
        try:
            stored = await persist_artifacts(
                self._artifacts.write,
                result.audio,
                extension=_extension_for_audio(result.media_type, result.format),
                media_type=result.media_type,
            )
        except OSError as exc:
            raise OutputWriteError(self._artifact_dir, os_error_reason(exc)) from exc
        return _speech_artifact(stored)

    def get_artifact(self, artifact_id: str) -> SpeechArtifact:
        """Return a persisted speech artifact by id."""

        return _speech_artifact(self._artifacts.read(artifact_id))

    async def get_artifact_async(self, artifact_id: str) -> SpeechArtifact:
        """Resolve a persisted artifact on the bounded artifact pool."""
        return await persist_artifacts(
            self.get_artifact, artifact_id, resource=(self._artifacts, artifact_id)
        )


def _speech_artifact(stored: StoredArtifact) -> SpeechArtifact:
    return SpeechArtifact(
        id=stored.id,
        filename=stored.filename,
        media_type=stored.media_type,
        size_bytes=stored.size_bytes,
        file_path=stored.file_path,
    )


def _extension_for_audio(media_type: str, fallback_format: str) -> str:
    if recognized := synthesis_format_from_media_type(media_type):
        return recognized
    fallback = fallback_format.lower().strip()
    return fallback if fallback in {"mp3", "wav", "aac", "flac", "opus", "pcm"} else "bin"
