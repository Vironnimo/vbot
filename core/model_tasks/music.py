"""Provider-neutral Music generation execution service."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from core import model_tasks
from core.model_tasks.artifacts import (
    BeforeOutputWrite,
    GeneratedMediaArtifact,
    ensure_output_dir,
    guarded_artifact_path,
    persist_artifacts,
    prepare_guarded_output_dir,
    write_generated_media_artifact,
)
from core.model_tasks.constants import TASK_MUSIC_GENERATION
from core.model_tasks.image import load_image_inputs_async
from core.model_tasks.image_profile import unsupported_reference_message
from core.model_tasks.model_tasks import TaskModelTargetRef, model_supports_task
from core.model_tasks.music_types import MusicGenerationResult
from core.model_tasks.task_execution import (
    TaskAttempt,
    TaskBindingResolver,
    TaskCandidateMismatchError,
    TaskUsage,
    TaskUsageContext,
    task_debug_context,
)
from core.providers.errors import ProviderContentRefusedError, ProviderOutcomeUnknownError
from core.providers.task_client import TaskClientRuntime, prepare_task_client
from core.usage import UsageRecorder
from core.utils.errors import ConfigError, TaskError, VBotError

#: Providers with a Music wire route in ``ProviderMusicClient``.
MUSIC_PROVIDERS = frozenset({"openrouter", "google"})


class MusicError(TaskError):
    """Base class for expected Music generation errors."""

    code = "music_error"
    retryable = False


class MusicConfigurationError(MusicError):
    """Raised when Music generation is not configured or usable."""


class MusicTrackCountError(MusicConfigurationError):
    """The saved track count is incompatible with single-track generation."""


class MusicOptionError(MusicError):
    """Raised when a call asks for input the configured Music Model does not accept."""

    code = "invalid_arguments"


class MusicExecutionError(MusicError):
    """Raised when a Provider Music request fails."""

    code = "provider_error"


class MusicRefusedError(MusicExecutionError):
    """Raised when the provider declined to create the requested music."""

    code = ProviderContentRefusedError.code

    def __init__(self, reason: str | None) -> None:
        self.reason = reason
        super().__init__(
            f"Music generation was refused: {reason}"
            if reason
            else "Music generation was refused without a reason"
        )


class MusicOutcomeUnknownError(MusicExecutionError):
    """Raised when Music generation may have completed and been billed."""

    code = ProviderOutcomeUnknownError.code

    def __init__(self, message: str, *, operation_key: str) -> None:
        self.operation_key = operation_key
        super().__init__(message)


@dataclass(frozen=True)
class MusicArtifact(GeneratedMediaArtifact):
    """A saved track plus the text the Model returned beside its audio."""

    transcript: str = ""
    text: str = ""


class MusicService:
    """Execute ``music_generation`` through its configured Task Model."""

    def __init__(
        self,
        model_tasks: Any,
        runtime: TaskClientRuntime,
        *,
        usage_recorder: UsageRecorder | None = None,
    ) -> None:
        self._model_tasks = model_tasks
        self._runtime = runtime
        self._usage_recorder = usage_recorder
        self._resolver = TaskBindingResolver(
            model_tasks,
            configuration_error=MusicConfigurationError,
            throttled_error=MusicExecutionError,
        )

    def generation_supports_source_images(self) -> bool:
        """Return whether the configured Music Model accepts image input."""

        model = self._configured_model()
        input_modalities = getattr(getattr(model, "capabilities", None), "input_modalities", ())
        return "image" in input_modalities

    async def generate(
        self,
        prompt: str,
        *,
        source_paths: Sequence[str | Path] = (),
        usage_context: TaskUsageContext | None = None,
    ) -> MusicGenerationResult:
        normalized_prompt = prompt.strip() if isinstance(prompt, str) else ""
        if not normalized_prompt:
            raise MusicConfigurationError("Prompt must not be empty")

        async def execute(attempt: TaskAttempt) -> MusicGenerationResult:
            _binding, options, target_ref = attempt.binding, attempt.options, attempt.target

            try:
                model = self._validated_model(target_ref)
                if source_paths and "image" not in model.capabilities.input_modalities:
                    raise MusicOptionError(unsupported_reference_message("music", "source_images"))
            except (MusicConfigurationError, MusicOptionError) as exc:
                raise TaskCandidateMismatchError(exc) from exc

            images = await load_image_inputs_async(source_paths)

            try:
                client = await prepare_task_client(
                    lambda: model_tasks.ProviderMusicClient,
                    self._runtime,
                    target_ref,
                    usage_observer=TaskUsage(
                        self._usage_recorder,
                        TASK_MUSIC_GENERATION,
                        target_ref,
                        context=usage_context,
                    ),
                    debug_context=task_debug_context(usage_context, target_ref, streaming=True),
                )
            except (ConfigError, KeyError) as exc:
                raise MusicConfigurationError(str(exc)) from exc
            try:
                return await client.generate(
                    normalized_prompt,
                    options=options,
                    input_images=images,
                )
            except MusicTrackCountError:
                # An explicit track count must not turn into one track on a fallback.
                raise
            except ProviderContentRefusedError as exc:
                raise MusicRefusedError(exc.reason) from exc
            except ProviderOutcomeUnknownError as exc:
                raise MusicOutcomeUnknownError(str(exc), operation_key=exc.operation_key) from exc
            except VBotError as exc:
                raise MusicExecutionError.from_provider(exc) from exc

        return await self._resolver.execute(TASK_MUSIC_GENERATION, execute)

    async def generate_artifact(
        self,
        prompt: str,
        *,
        output_dir: str | Path,
        source_paths: Sequence[str | Path] = (),
        usage_context: TaskUsageContext | None = None,
        before_output_write: BeforeOutputWrite | None = None,
    ) -> MusicArtifact:
        """Generate Music and persist it in the caller-owned directory.

        The directory is created before the request, so an unusable folder
        raises :class:`OutputDirectoryError` without paying for a track.
        The artifact carries the text the Model returned beside the audio.
        """

        directory = (
            await prepare_guarded_output_dir(output_dir, before_output_write)
            if before_output_write is not None
            else await persist_artifacts(
                ensure_output_dir, output_dir, resource=Path(output_dir).absolute()
            )
        )
        result = await self.generate(prompt, source_paths=source_paths, usage_context=usage_context)
        if before_output_write is not None:
            extension = _music_extension(result.media_type)
            artifact = await guarded_artifact_path(
                directory,
                "mus",
                extension,
                before_output_write,
                lambda path: write_generated_media_artifact(
                    result.data,
                    output_dir=directory,
                    extension=extension,
                    media_type=result.media_type,
                    file_path=path,
                ),
            )
            return MusicArtifact(**asdict(artifact), transcript=result.transcript, text=result.text)
        artifact = await persist_artifacts(
            write_generated_media_artifact,
            result.data,
            output_dir=directory,
            extension=_music_extension(result.media_type),
            media_type=result.media_type,
        )
        return MusicArtifact(**asdict(artifact), transcript=result.transcript, text=result.text)

    def _configured_model(self) -> Any | None:
        try:
            _binding, _options, target_ref = self._resolver.resolve(TASK_MUSIC_GENERATION)
        except MusicConfigurationError:
            return None
        if target_ref.kind != "provider" or target_ref.provider_id not in MUSIC_PROVIDERS:
            return None
        return self._model_tasks.model_for_target(target_ref)

    def _validated_model(self, target_ref: TaskModelTargetRef) -> Any:
        if target_ref.kind != "provider" or target_ref.provider_id not in MUSIC_PROVIDERS:
            raise MusicConfigurationError("the chosen provider does not offer Music generation")
        model = self._model_tasks.model_for_target(target_ref)
        if model is None:
            raise MusicConfigurationError("the chosen Music generation model is no longer offered")
        if not model_supports_task(model, TASK_MUSIC_GENERATION):
            raise MusicConfigurationError("the chosen model does not generate music")
        return model


def _music_extension(media_type: str) -> str:
    normalized = media_type.split(";", 1)[0].strip().lower()
    return {
        "audio/wav": "wav",
        "audio/x-wav": "wav",
        "audio/flac": "flac",
        "audio/ogg": "ogg",
        "audio/aac": "aac",
        "audio/mp4": "m4a",
    }.get(normalized, "mp3")
