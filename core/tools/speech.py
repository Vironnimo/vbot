"""Built-in text-to-speech tool."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

from core.model_tasks import (
    SpeechConfigurationError,
    SpeechError,
    SpeechExecutionError,
    SpeechOutcomeUnknownError,
    SpeechUnsupportedTargetError,
    TaskUsageContext,
)
from core.model_tasks.artifacts import OutputWriteError
from core.model_tasks.speech_playback import SpeechPlayback
from core.model_tasks.speech_types import SpeechAudioChunk, SpeechOptionRejectedError
from core.providers.errors import ProviderContentRefusedError
from core.storage.layout import DataDirectoryLayout
from core.storage.temp_files import artifact_owner
from core.tools._media_failures import (
    provider_detail,
    provider_failure_message,
    unavailable_message,
)
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments, spelling
from core.tools.channel import channel_send_supports_files
from core.tools.contracts import ToolContractError, compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayField,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.utils.atomic import atomic_write_stream
from core.utils.paths import model_path
from core.utils.workers import OwnerWorkerPools

_SPEECH_ARTIFACT = OwnerWorkerPools[Path](name="speech_artifact", max_workers=1)

GENERATE_SPEECH_TOOL_NAME = "generate_speech"
GENERATE_SPEECH_TOOL_DESCRIPTION = (
    "Convert text to a speech recording. Web chat playback can start before the call finishes."
)
GENERATE_SPEECH_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "text": {
            "type": "string",
            "minLength": 1,
        },
        "autoplay": {
            "type": "boolean",
            "description": (
                "Play aloud in the web chat. Defaults to true for WebUI/Desktop replies "
                "and false elsewhere."
            ),
        },
    },
    "required": ["text"],
}

_GENERATE_SPEECH_CONTRACT = compile_tool_contract(
    name=GENERATE_SPEECH_TOOL_NAME,
    input_schema={
        **GENERATE_SPEECH_TOOL_PARAMETERS,
        "properties": {
            **GENERATE_SPEECH_TOOL_PARAMETERS["properties"],
            "silent": {"type": "boolean"},
        },
    },
    require_closed_input=False,
)
# Names other speech Tools use for the text to speak (OpenAI's speech API uses input).
_FIELD_ALIASES = SpellingAliases(
    {
        "text": ("input", "content", "transcript"),
        "autoplay": ("play", "play_audio", "playback", "enable_autoplay", "enable_playback"),
        "silent": (
            "mute",
            "muted",
            "mute_audio",
            "no_autoplay",
            "no_playback",
            "disable_autoplay",
            "disable_playback",
            "suppress_playback",
            "file_only",
            "save_only",
        ),
        "volume": (
            "audio_volume",
            "playback_volume",
            "output_volume",
            "volume_percent",
            "volume_range",
        ),
    }
)
_SPEECH_OPTIONS = frozenset(
    {
        "voice",
        "voiceid",
        "speed",
        "provider",
        "pitch",
        "rate",
        "speakingrate",
        "style",
        "tone",
        "format",
        "responseformat",
        "audioformat",
        "model",
        "instructions",
    }
)
_SETTING = "Text to speech"
# The temporary-file category of the audio a restricted Session receives.
_SESSION_CATEGORY = "speech"


def _normalize_generate_speech_arguments(arguments: Any) -> Any:
    normalized = normalize_call_arguments(
        _GENERATE_SPEECH_CONTRACT,
        arguments,
        field_aliases=_FIELD_ALIASES,
        empty_as_omitted=("autoplay", "silent"),
    )
    if not isinstance(normalized, dict):
        return normalized
    if "silent" in normalized:
        silent = normalized.pop("silent")
        if not isinstance(silent, bool):
            raise ToolContractError(
                "No speech was generated. The silent flag needs a boolean. "
                "Use autoplay: false to return only the recording."
            )
        autoplay = not silent
        if "autoplay" in normalized and normalized["autoplay"] is not autoplay:
            raise ToolContractError.conflicting_values(
                "autoplay",
                ("autoplay", normalized["autoplay"]),
                ("silent", silent),
                tool_name=GENERATE_SPEECH_TOOL_NAME,
            )
        normalized["autoplay"] = autoplay
    volume = normalized.pop("volume", None)
    if volume is not None and not (isinstance(volume, str) and not volume.strip()):
        raise ToolContractError(
            "No speech was generated. This call cannot set the playback volume. "
            "For a recording to play later, set autoplay to false."
        )
    unsupported = [name for name in normalized if spelling(name) in _SPEECH_OPTIONS]
    if unsupported:
        raise ToolContractError(
            f"No speech was generated. {', '.join(unsupported)} cannot be selected per call. "
            "The user can choose the available speech options in Settings → Voice → Speech models."
        )
    return normalized


def _speech_failure(
    error: SpeechError | OutputWriteError, *, playback_announced: bool
) -> JsonObject:
    """Project an expected speech failure with wording the Agent can act on."""
    code = "speech_error"
    if isinstance(error, SpeechOutcomeUnknownError):
        code = error.code
        message = (
            "No complete recording was returned. The provider could have completed or billed "
            "the request. Ask the user whether to "
            "generate the speech again at possible additional cost."
        )
    elif isinstance(error, OutputWriteError):
        code = error.code
        message = (
            f"The speech was generated, but saving the recording failed because {error.reason}."
        )
    elif playback_announced:
        message = f"No complete recording was returned ({provider_detail(error)})."
    elif isinstance(error, SpeechOptionRejectedError):
        message = (
            f"No audio was returned. {error} Ask the user to choose another {error.option} "
            "in Settings → Voice → Speech models."
        )
    elif isinstance(error.__cause__, ProviderContentRefusedError):
        message = (
            f"No audio was generated. {provider_detail(error.__cause__).rstrip('.!?')}. "
            "Tell the user the requested words could not be spoken."
        )
    elif isinstance(error, SpeechExecutionError):
        message = provider_failure_message(error, task="text-to-speech", setting=_SETTING)
    elif isinstance(error, (SpeechConfigurationError, SpeechUnsupportedTargetError)):
        message = unavailable_message(error, setting=_SETTING)
    else:
        message = str(error)
    if playback_announced:
        message += " The web chat could already have played part of the speech."
        if not isinstance(error, (SpeechOutcomeUnknownError, OutputWriteError)):
            message += " Ask the user whether to start the speech again."
    if isinstance(error, OutputWriteError):
        message += (
            " Ask the user to fix audio storage and confirm whether to generate the speech again."
            if playback_announced
            else " Tell the user to fix audio storage before generating it again."
        )
    retryable = (
        not playback_announced
        and not isinstance(error, SpeechOutcomeUnknownError)
        and bool(getattr(error, "retryable", False))
    )
    return tool_failure(code, message, retryable=retryable, attempts_made=error.attempts_made)


def make_generate_speech_handler(speech_service: Any):
    """Create a text-to-speech tool handler bound to the runtime speech service."""

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:

        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            return tool_failure(
                "invalid_arguments",
                "No speech was generated. Pass the words to speak in text.",
                retryable=False,
            )

        playback: SpeechPlayback | None = None
        announced = False
        surface = context.reply_surface
        autoplay = arguments.get("autoplay", surface is not None and surface.kind == "webui")

        async def publish_audio(chunk: SpeechAudioChunk) -> None:
            nonlocal playback, announced
            if context.emit_hook is None or not chunk.audio:
                return
            if playback is None:
                playback = speech_service.playbacks.create()
            if playback is None:
                return
            await playback.append(chunk.audio, chunk.sample_rate_hz)
            if not announced:
                announced = True
                await context.emit(
                    "speech_playback",
                    {"tool_call_id": context.tool_call_id, "url": playback.url},
                )

        try:
            artifact = await speech_service.synthesize_artifact(
                text,
                on_audio=publish_audio if autoplay else None,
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
        except (SpeechError, OutputWriteError) as exc:
            if playback is not None:
                playback.finish("failed")
            return _speech_failure(exc, playback_announced=announced)
        except BaseException as exc:
            if playback is not None:
                playback.finish(
                    "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                )
            raise
        else:
            if playback is not None:
                playback.finish()

        player = {**artifact.to_dict(), "audience": "user"}
        if not autoplay:
            player["autoplay"] = False
        recording: JsonObject = {
            "media_type": artifact.media_type,
            "size_bytes": artifact.size_bytes,
        }
        data: JsonObject = {"artifact": recording}
        missing_path = ""
        if context.ssh_directory is not None:
            missing_path = "This SSH Session cannot access the recording's server file."
        else:
            server_audio = Path(artifact.file_path)
            if context.permissions.restricted:
                owner = artifact_owner(context.project_id, context.agent_id, context.session_id)
                audio = await _SPEECH_ARTIFACT.for_owner(server_audio).run(
                    _session_audio, server_audio, context.data_root, owner
                )
            else:
                audio = server_audio
            if audio is None:
                missing_path = "This Session could not make a copy for its file tools."
            else:
                recording["path"] = model_path(audio)

        notes = [missing_path] if missing_path else []
        if surface is not None and surface.kind == "tui":
            notes.append(
                "The terminal does not play audio. The user can download the recording "
                "from Files (F8)."
            )
        elif surface is not None and surface.kind == "channel":
            notes.append(f"The recording was not sent to {surface.platform_display_name}.")
            if surface.platform == "telegram" and not missing_path and context.offers("telegram"):
                notes.append("To deliver it here, call telegram with action send and file_paths.")
            elif (
                channel_send_supports_files(surface.platform)
                and not missing_path
                and context.can_call("channel_send")
            ):
                notes.append(
                    "To deliver it here, give this Channel id and pass the returned path "
                    "in channel_send.file_paths."
                )
            else:
                notes.append("The user can open the recording in the web chat.")
        elif surface is not None and surface.kind == "cli" and not missing_path:
            notes.append(
                "The CLI does not play audio. Give the user the returned server file path."
            )
        elif missing_path:
            notes.append("The user can open the recording in the web chat.")
        if notes:
            data["note"] = " ".join(notes)
        return tool_success(data, artifacts=[player])

    return handler


def _session_audio(audio: Path, data_root: Path, owner: str) -> Path | None:
    """Blocking: *audio* in the Session's own temporary-file folder, linked or copied.

    The folder keeps the file for the ``speech`` retention; the shared audio
    store keeps its own. Only return a path after the link or copy succeeds.
    """
    try:
        folder = DataDirectoryLayout(data_root.resolve()).temporary / _SESSION_CATEGORY / owner
        target = folder / audio.name
        if folder.resolve() != folder:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        try:
            os.link(audio, target)
        except FileExistsError:
            return target if not target.is_symlink() and target.samefile(audio) else None
        except OSError:
            with audio.open("rb") as source:
                atomic_write_stream(target, lambda out: shutil.copyfileobj(source, out))
    except OSError:
        return None
    return target


def register_generate_speech_tool(registry: ToolRegistry, speech_service: Any) -> None:
    """Register the text-to-speech tool with a vBot tool registry."""

    registry.register(
        GENERATE_SPEECH_TOOL_NAME,
        GENERATE_SPEECH_TOOL_DESCRIPTION,
        GENERATE_SPEECH_TOOL_PARAMETERS,
        make_generate_speech_handler(speech_service),
        summary="Convert text to spoken audio.",
        family="media",
        open_input_schema=True,
        argument_normalizer=_normalize_generate_speech_arguments,
        announce_changes=("description", "parameters.autoplay"),
        result_schema={"type": "object", "required": ["artifact"]},
        display=ToolDisplay(
            primary_candidates=(ToolDisplayField("text", kind="text", quote=True),)
        ),
    )
