"""Built-in Video and Music generation Tools."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from core.model_tasks import (
    ImageInputError,
    MusicConfigurationError,
    MusicError,
    MusicExecutionError,
    MusicOutcomeUnknownError,
    MusicRefusedError,
    TaskUsageContext,
    VideoConfigurationError,
    VideoError,
    VideoExecutionError,
    VideoOutcomeUnknownError,
    VideoRefusedError,
)
from core.model_tasks.artifacts import OutputDirectoryError, OutputWriteError
from core.model_tasks.music import MusicTrackCountError
from core.model_tasks.video import VideoProfile
from core.model_tasks.video_recovery import VideoDelivery
from core.permissions import PermissionDenied
from core.tools._image_inputs import (
    UnusableImageError,
    normalize_generate_music_arguments,
    normalize_generate_video_arguments,
    preflight_image_paths,
    resolve_local_image,
    resolve_local_images,
)
from core.tools._media_failures import (
    outcome_unknown_message,
    output_failure_message,
    provider_failure_message,
    refusal_message,
    settings_place,
    unavailable_message,
    unfinished_job_message,
)
from core.tools._media_permissions import check_generated_output
from core.tools._permission_preflight import authorize_paths
from core.tools.arguments import optional_bool, optional_int, optional_string
from core.tools.contracts import compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDefinitionProfile,
    ToolDefinitionProfileContext,
    ToolDisplay,
    ToolDisplayField,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.utils.paths import model_path

GENERATE_VIDEO_TOOL_NAME = "generate_video"
GENERATE_MUSIC_TOOL_NAME = "generate_music"
_VIDEO_DIRECTORY_NAME = "video-gen"
_MUSIC_DIRECTORY_NAME = "music-gen"

GENERATE_VIDEO_DESCRIPTION = "Generate a video from a text prompt and save it as a local file."
# Only the profile of a Model that can generate audio adds this to the prompt text.
_AUDIO_PROMPT_SENTENCE = (
    " For a video with audio, describe the sound too: spoken lines in quotes with who says "
    "them, sound effects, and ambient sound or music."
)
_VIDEO_PROMPT_CLOSING = " Detailed prompts produce markedly better videos than short vague ones."
GENERATE_VIDEO_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Be specific and concrete: name the subject "
                "and its appearance, the action and how it unfolds over the clip, the setting, "
                "the shot and camera movement (for example close-up, wide shot, slow dolly-in, "
                "handheld tracking shot), lighting, mood, and the visual style (for example "
                "cinematic live action, anime, stop-motion, 3D animation). Keep the action to "
                "what fits in the clip's length." + _VIDEO_PROMPT_CLOSING
            ),
        },
        "duration": {
            "type": "integer",
            "minimum": 1,
            "description": "Length in seconds. Omit to use the default.",
        },
        "aspect_ratio": {
            "type": "string",
            "pattern": r".*\S.*",
            "description": "Aspect ratio, width:height. Omit to use the default.",
        },
        "resolution": {
            "type": "string",
            "pattern": r".*\S.*",
            "description": "Output resolution. Omit to use the default.",
        },
        "generate_audio": {
            "type": "boolean",
            "description": (
                "true to generate audio with the video, false for a silent video. Omit to "
                "use the default."
            ),
        },
        "first_frame": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Local image to start the video with. Relative paths start at the working "
                "directory. With a first_frame, describe in prompt what happens from that "
                "image on rather than the image itself. Omit to start from the prompt alone."
            ),
        },
        "last_frame": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Local image to end the video with. Relative paths start at the working "
                "directory. Omit to let the model choose the ending."
            ),
        },
        "output_dir": {
            "type": "string",
            "description": (
                "Destination folder, created if missing. Relative paths start at the working "
                "directory. Omit for video-gen in your Workspace, or in the working directory "
                "if you have no Workspace."
            ),
        },
    },
    "required": ["prompt"],
}

GENERATE_MUSIC_DESCRIPTION = (
    "Generate a music track from a text prompt and save it as a local file."
)
GENERATE_MUSIC_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Describe genre, mood, tempo (e.g. 90 BPM), instruments, production and "
                "structure. Specify the voice and language or ask for an instrumental. "
                "For sung lyrics, include the full text with section labels such as [Verse] "
                "and [Chorus]. Detailed prompts produce markedly better music than short "
                "vague ones."
            ),
        },
        "source_images": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
            "description": (
                "Local images to use as references for the track. Relative paths start at the "
                "working directory. Omit to generate from the prompt alone."
            ),
        },
        "output_dir": {
            "type": "string",
            "description": (
                "Destination folder, created if missing. Relative paths start at the working "
                "directory. Omit for music-gen in your Workspace, or in the working directory "
                "if you have no Workspace."
            ),
        },
    },
    "required": ["prompt"],
}


_VIDEO_CONTRACT = compile_tool_contract(
    name=GENERATE_VIDEO_TOOL_NAME,
    input_schema=GENERATE_VIDEO_PARAMETERS,
    require_closed_input=False,
)
_MUSIC_CONTRACT = compile_tool_contract(
    name=GENERATE_MUSIC_TOOL_NAME,
    input_schema=GENERATE_MUSIC_PARAMETERS,
    require_closed_input=False,
)


def _normalize_video_arguments(context: ToolContext, arguments: Any) -> Any:
    return normalize_generate_video_arguments(_VIDEO_CONTRACT, arguments, context.input_contract)


def _normalize_music_arguments(context: ToolContext, arguments: Any) -> Any:
    return normalize_generate_music_arguments(_MUSIC_CONTRACT, arguments, context.input_contract)


def _invalid(message: str) -> JsonObject:
    return tool_failure("invalid_arguments", message, retryable=False)


def _media_failure(
    error: VideoError | MusicError, task: str, setting: str, product: str
) -> JsonObject:
    """Project an expected media failure with wording the Agent can act on."""
    message = str(error)
    if isinstance(error, (VideoRefusedError, MusicRefusedError)):
        message = refusal_message(error.reason, task=task)
    elif isinstance(error, VideoOutcomeUnknownError) and error.collection_pending:
        return tool_success(
            {
                "status": "pending",
                "job_id": error.job_id,
                "message": (
                    "The video request was accepted. vBot will collect it and send the result "
                    "to this Session. No further call is needed."
                ),
            }
        )
    elif isinstance(error, VideoOutcomeUnknownError) and error.job_id is not None:
        message = unfinished_job_message(
            task=task, product=product, job_id=error.job_id, reason=str(error)
        )
    elif isinstance(error, MusicOutcomeUnknownError):
        message = (
            "No track was saved. The provider may already have generated and billed it. "
            "Tell the user and ask whether to start another generation at new cost."
        )
    elif isinstance(error, VideoOutcomeUnknownError):
        message = outcome_unknown_message(task=task, product=product)
    elif isinstance(error, (VideoExecutionError, MusicExecutionError)):
        message = provider_failure_message(error, task=task, setting=setting)
    elif isinstance(error, MusicTrackCountError):
        message = (
            f"Nothing was generated. {error} Ask the user to open {settings_place(setting)} "
            f"and remove n from the {setting} model's Extra options or set it to the integer 1."
        )
    elif isinstance(error, (VideoConfigurationError, MusicConfigurationError)):
        message = unavailable_message(error, setting=setting)
    return tool_failure(
        error.code, message, retryable=error.retryable, attempts_made=error.attempts_made
    )


def _output_failure(
    error: OutputDirectoryError | OutputWriteError, product: str, *, explicit_dir: bool
) -> JsonObject:
    return tool_failure(
        error.code,
        output_failure_message(error, product=product, explicit_dir=explicit_dir),
        retryable=False,
    )


def generate_video_parameters(profile: VideoProfile) -> JsonObject:
    """Return the video Tool schema for what the configured Model offers."""

    parameters = copy.deepcopy(GENERATE_VIDEO_PARAMETERS)
    properties = parameters["properties"]
    for name in ("duration", "aspect_ratio", "resolution"):
        choices = profile.call_choices.get(name)
        if not choices:
            properties.pop(name)
        elif name == "duration":
            seconds = [int(value) for value in choices]
            properties[name].pop("minimum")
            if seconds == list(range(seconds[0], seconds[-1] + 1)):
                properties[name].update(minimum=seconds[0], maximum=seconds[-1])
            else:
                properties[name]["enum"] = seconds
        else:
            properties[name].pop("pattern")
            properties[name]["enum"] = list(choices)
    if profile.generate_audio:
        prompt = properties["prompt"]
        prompt["description"] = prompt["description"].replace(
            _VIDEO_PROMPT_CLOSING, _AUDIO_PROMPT_SENTENCE + _VIDEO_PROMPT_CLOSING
        )
    else:
        properties.pop("generate_audio")
    for frame in ("first_frame", "last_frame"):
        if frame not in profile.frame_images:
            properties.pop(frame)
    if profile.paired_frame_max_seconds is not None and "last_frame" in properties:
        properties["last_frame"]["description"] += (
            " Requires first_frame and a duration of at most "
            f"{profile.paired_frame_max_seconds} seconds."
        )
    return parameters


def _video_profile_resolver(video_service: Any):
    def resolve(_context: ToolDefinitionProfileContext) -> ToolDefinitionProfile:
        profile = video_service.generation_profile()
        choices = ";".join(
            f"{name}={','.join(values)}" for name, values in sorted(profile.call_choices.items())
        )
        return ToolDefinitionProfile(
            key=(
                f"frames={','.join(profile.frame_images)};pair={profile.paired_frame_max_seconds};"
                f"audio={profile.generate_audio};{choices}"
            ),
            description=(
                "Generate a video from a text prompt and optional local frame images "
                "and save it as a local file."
                if profile.frame_images
                else GENERATE_VIDEO_DESCRIPTION
            ),
            parameters=generate_video_parameters(profile),
        )

    return resolve


def _music_profile_resolver(music_service: Any):
    def resolve(_context: ToolDefinitionProfileContext) -> ToolDefinitionProfile:
        if music_service.generation_supports_source_images():
            return ToolDefinitionProfile(
                key="text-and-reference-images",
                description=GENERATE_MUSIC_DESCRIPTION,
                parameters=GENERATE_MUSIC_PARAMETERS,
            )
        parameters = copy.deepcopy(GENERATE_MUSIC_PARAMETERS)
        parameters["properties"].pop("source_images", None)
        return ToolDefinitionProfile(
            key="text-only",
            description=GENERATE_MUSIC_DESCRIPTION,
            parameters=parameters,
        )

    return resolve


def make_generate_video_handler(video_service: Any):
    """Create a Video generation handler bound to the runtime service."""

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return _invalid(
                'Describe the video as prompt, for example {"prompt": "A paper boat drifting '
                'down a rainy street, slow tracking shot"}.'
            )
        try:
            call_options = _video_call_options(arguments)
            output_dir = _output_dir(
                context,
                arguments,
                default_name=_VIDEO_DIRECTORY_NAME,
            )
        except ValueError as exc:
            return _invalid(str(exc))
        try:
            frame_paths = _video_frame_paths(context, arguments)
        except UnusableImageError as problem:
            return tool_failure(problem.code, str(problem), retryable=False)

        explicit_dir = optional_string(arguments.get("output_dir"), field_name="output_dir")
        root = explicit_dir or (
            (context.workspace if context.project_id is None else context.effective_cwd)
            / _VIDEO_DIRECTORY_NAME
        )

        async def before_output_write(path: Path) -> None:
            await check_generated_output(context, root, path)

        await context.revalidate_permissions()
        try:
            artifact = await video_service.generate_artifact(
                prompt,
                output_dir=output_dir,
                before_output_write=before_output_write,
                call_options=call_options,
                frame_paths=frame_paths,
                **(
                    {
                        "delivery": VideoDelivery(
                            context.session_generation_id,
                            context.run_id,
                            context.tool_call_id,
                            context.path_target(root, access="write"),
                        )
                    }
                    if context.session_generation_id
                    else {}
                ),
                usage_context=TaskUsageContext(
                    agent_id=context.agent_id,
                    project_id=context.project_id,
                    session_id=context.session_id,
                    run_id=context.run_id,
                    owner_name=context.execution_owner.extension
                    if context.execution_owner
                    else None,
                    group_id=context.execution_owner.group_id if context.execution_owner else None,
                ),
            )
        except ImageInputError as exc:
            return tool_failure(exc.code, f"Nothing was generated. {exc}", retryable=False)
        except VideoError as exc:
            return _media_failure(exc, "video-generation", "Video generation", "video")
        except (OutputDirectoryError, OutputWriteError) as exc:
            return _output_failure(exc, "video", explicit_dir=bool(explicit_dir))
        context.add_display_media(artifact.file_path, artifact.media_type)
        return tool_success({"video": _artifact_payload(artifact)})

    return handler


def make_generate_music_handler(music_service: Any):
    """Create a Music generation handler bound to the runtime service."""

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return _invalid(
                'Describe the music as prompt, for example {"prompt": "Calm lo-fi piano, '
                '80 bpm, no vocals"}.'
            )
        try:
            output_dir = _output_dir(
                context,
                arguments,
                default_name=_MUSIC_DIRECTORY_NAME,
            )
        except ValueError as exc:
            return _invalid(str(exc))
        source_paths: tuple[Path, ...] = ()
        if "source_images" in arguments:
            try:
                source_paths = tuple(
                    resolve_local_images(context, arguments["source_images"], "source_images")
                )
            except UnusableImageError as problem:
                return tool_failure(problem.code, str(problem), retryable=False)

        explicit_dir = optional_string(arguments.get("output_dir"), field_name="output_dir")
        root = explicit_dir or (
            (context.workspace if context.project_id is None else context.effective_cwd)
            / _MUSIC_DIRECTORY_NAME
        )

        async def before_output_write(path: Path) -> None:
            await check_generated_output(context, root, path)

        await context.revalidate_permissions()
        try:
            artifact = await music_service.generate_artifact(
                prompt,
                output_dir=output_dir,
                before_output_write=before_output_write,
                source_paths=source_paths,
                usage_context=TaskUsageContext(
                    agent_id=context.agent_id,
                    project_id=context.project_id,
                    session_id=context.session_id,
                    run_id=context.run_id,
                    owner_name=context.execution_owner.extension
                    if context.execution_owner
                    else None,
                    group_id=context.execution_owner.group_id if context.execution_owner else None,
                ),
            )
        except ImageInputError as exc:
            return tool_failure(exc.code, f"Nothing was generated. {exc}", retryable=False)
        except MusicError as exc:
            return _media_failure(exc, "music-generation", "Music generation", "music track")
        except (OutputDirectoryError, OutputWriteError) as exc:
            return _output_failure(exc, "music track", explicit_dir=bool(explicit_dir))
        context.add_display_media(artifact.file_path, artifact.media_type)
        music = _artifact_payload(artifact)
        # The audio transcript and the text the music model sent beside the audio.
        for key, name in (("transcript", "transcript"), ("model_reply", "text")):
            value = getattr(artifact, name, "")
            if value:
                music[key] = value
        return tool_success({"music": music})

    return handler


def _video_call_options(arguments: JsonObject) -> JsonObject:
    options: JsonObject = {}
    duration = optional_int(arguments.get("duration"), field_name="duration", minimum=1)
    if duration is not None:
        options["duration"] = duration
    for name in ("resolution", "aspect_ratio"):
        value = optional_string(arguments.get(name), field_name=name)
        if value == "":
            raise ValueError(f"{name} must be a non-empty string when provided")
        if value is not None:
            options[name] = value
    if "generate_audio" in arguments:
        options["generate_audio"] = optional_bool(
            arguments.get("generate_audio"),
            field_name="generate_audio",
            default=False,
        )
    return options


def _video_frame_paths(context: ToolContext, arguments: JsonObject) -> dict[str, Path]:
    return {
        name: resolve_local_image(context, arguments[name], name)
        for name in ("first_frame", "last_frame")
        if arguments.get(name) is not None
    }


def _output_dir(context: ToolContext, arguments: JsonObject, *, default_name: str) -> Path:
    context.require_local_filesystem()
    value = optional_string(arguments.get("output_dir"), field_name="output_dir")
    if value:
        return context.resolve_path(value, access="write")
    # The default is checked like an explicit folder (``image.py``).
    base = context.workspace if context.project_id is None else context.effective_cwd
    default = base / default_name
    refusal = context.permission_access.check_path(default, "write")
    if refusal is not None:
        raise PermissionDenied(refusal)
    return default


def _artifact_payload(artifact: Any) -> JsonObject:
    return {
        "path": model_path(artifact.file_path),
        "media_type": artifact.media_type,
        "size_bytes": artifact.size_bytes,
    }


async def _preflight_media(
    context: ToolContext, arguments: JsonObject, *, default_name: str
) -> None:
    prompt = arguments.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return
    output: str | Path | None = optional_string(
        arguments.get("output_dir"), field_name="output_dir"
    )
    if not output:
        base = context.workspace if context.project_id is None else context.effective_cwd
        output = base / default_name
    paths: list[str] = []
    try:
        if "source_images" in arguments:
            paths.extend(preflight_image_paths(arguments["source_images"], "source_images"))
        for name in ("first_frame", "last_frame"):
            if arguments.get(name) is not None:
                paths.extend(preflight_image_paths([arguments[name]], name))
    except UnusableImageError:
        return
    await authorize_paths(
        context,
        [(output, "write", {}), *((path, "read", {}) for path in paths)],
        arguments=arguments,
    )


async def _preflight_video(context: ToolContext, arguments: JsonObject) -> None:
    try:
        _video_call_options(arguments)
    except ValueError:
        return
    await _preflight_media(context, arguments, default_name=_VIDEO_DIRECTORY_NAME)


async def _preflight_music(context: ToolContext, arguments: JsonObject) -> None:
    await _preflight_media(context, arguments, default_name=_MUSIC_DIRECTORY_NAME)


def register_generate_video_tool(registry: ToolRegistry, video_service: Any) -> None:
    """Register the Video generation Tool."""

    registry.register(
        GENERATE_VIDEO_TOOL_NAME,
        GENERATE_VIDEO_DESCRIPTION,
        GENERATE_VIDEO_PARAMETERS,
        make_generate_video_handler(video_service),
        summary="Generate videos.",
        constraints=("local_working_directory",),
        family="media",
        open_input_schema=True,
        contextual_argument_normalizer=_normalize_video_arguments,
        preflight=_preflight_video,
        result_schema={
            "type": "object",
            "properties": {
                "video": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "minLength": 1},
                        "media_type": {"type": "string", "minLength": 1},
                        "size_bytes": {"type": "integer", "minimum": 1},
                    },
                    "required": ["path", "media_type", "size_bytes"],
                    "additionalProperties": False,
                },
                "status": {"const": "pending"},
                "job_id": {"type": "string", "minLength": 1},
                "message": {"type": "string", "minLength": 1},
            },
            "oneOf": [{"required": ["video"]}, {"required": ["status", "job_id", "message"]}],
            "additionalProperties": False,
        },
        display=ToolDisplay(
            primary_candidates=(ToolDisplayField("prompt", kind="text", quote=True),),
            secondary_fields=(
                ToolDisplayField("duration"),
                ToolDisplayField("aspect_ratio"),
                ToolDisplayField("resolution"),
            ),
            details=True,
        ),
        definition_profile_resolver=_video_profile_resolver(video_service),
    )


def register_generate_music_tool(registry: ToolRegistry, music_service: Any) -> None:
    """Register the Music generation Tool."""

    registry.register(
        GENERATE_MUSIC_TOOL_NAME,
        GENERATE_MUSIC_DESCRIPTION,
        GENERATE_MUSIC_PARAMETERS,
        make_generate_music_handler(music_service),
        summary="Generate music.",
        constraints=("local_working_directory",),
        family="media",
        open_input_schema=True,
        contextual_argument_normalizer=_normalize_music_arguments,
        preflight=_preflight_music,
        result_schema={
            "type": "object",
            "properties": {
                "music": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "minLength": 1},
                        "media_type": {"type": "string", "minLength": 1},
                        "size_bytes": {"type": "integer", "minimum": 1},
                        "transcript": {"type": "string", "minLength": 1},
                        "model_reply": {"type": "string", "minLength": 1},
                    },
                    "required": ["path", "media_type", "size_bytes"],
                    "additionalProperties": False,
                }
            },
            "required": ["music"],
            "additionalProperties": False,
        },
        display=ToolDisplay(
            primary_candidates=(ToolDisplayField("prompt", kind="text", quote=True),),
            details=True,
        ),
        definition_profile_resolver=_music_profile_resolver(music_service),
    )
