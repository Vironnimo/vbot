"""generate_speech: the artifact it returns, other names for the text, and what refused or
failed calls say."""

from __future__ import annotations

import asyncio
import struct
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.chat import ReplySurface
from core.computers.ssh import SshDirectory
from core.model_tasks import (
    SpeechConfigurationError,
    SpeechExecutionError,
    SpeechOutcomeUnknownError,
    TaskUsageContext,
)
from core.model_tasks.artifacts import OutputWriteError
from core.model_tasks.speech_playback import SpeechPlaybackStore
from core.model_tasks.speech_types import SpeechAudioChunk, SpeechOptionRejectedError
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.providers.errors import ProviderAuthError, ProviderContentRefusedError, ProviderError
from core.runs.run import RunExecutionOwner
from core.tools.speech import (
    GENERATE_SPEECH_TOOL_NAME,
    GENERATE_SPEECH_TOOL_PARAMETERS,
    register_generate_speech_tool,
)
from core.tools.tools import ToolContext, ToolRegistry, tool_failure_for_exception
from core.utils.paths import model_path

_ARTIFACT_PAYLOAD = {
    "id": "artifact-1",
    "kind": "speech",
    "filename": "artifact-1.mp3",
    "media_type": "audio/mpeg",
    "size_bytes": 5,
    "url": "/api/speech/artifacts/artifact-1",
}


class _SpeechService:
    def __init__(self, file_path: Path, *, error: Exception | None = None) -> None:
        self._file_path = file_path
        self._error = error
        self.spoken: str | None = None
        self.usage_context: TaskUsageContext | None = None
        self.playbacks = SpeechPlaybackStore()
        self.after_audio: Any = None

    async def synthesize_artifact(
        self, text: str, *, usage_context: TaskUsageContext, on_audio: Any
    ) -> object:
        self.usage_context = usage_context
        if self._error is not None:
            raise self._error
        self.spoken = text
        if on_audio is not None:
            await on_audio(SpeechAudioChunk(audio=b"\x01\x00", sample_rate_hz=24_000))
        if self.after_audio is not None:
            await self.after_audio()
        return SimpleNamespace(
            file_path=self._file_path,
            media_type="audio/mpeg",
            size_bytes=5,
            to_dict=lambda: dict(_ARTIFACT_PAYLOAD),
        )


async def _speak(
    tmp_path: Path, arguments: dict[str, Any], service: _SpeechService, **context: Any
) -> dict[str, Any]:
    registry = ToolRegistry()
    register_generate_speech_tool(registry, service)
    tool_context = ToolContext(
        agent_id="agent",
        session_id="session",
        run_id="run",
        tool_call_id="tool-call",
        tool_name=GENERATE_SPEECH_TOOL_NAME,
        tool_call_index=0,
        workspace=tmp_path,
        vbot_root=tmp_path,
        data_root=tmp_path,
        permissions=PermissionBoundary.UNRESTRICTED,
        reply_surface=ReplySurface.webui(),
    )
    try:
        return await registry.dispatch(replace(tool_context, **context), arguments)
    except Exception as error:
        return tool_failure_for_exception(GENERATE_SPEECH_TOOL_NAME, error)


@pytest.mark.asyncio
async def test_speech_is_returned_as_an_artifact_for_the_run(tmp_path: Path) -> None:
    audio_path = tmp_path / "artifact-1.mp3"
    service = _SpeechService(audio_path)
    registry = ToolRegistry()
    register_generate_speech_tool(registry, service)
    tool = registry.get(GENERATE_SPEECH_TOOL_NAME)
    events = []

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))
        playback = service.playbacks.get(payload["url"].rsplit("/", 1)[-1])
        assert playback is not None
        assert playback.finished_at is None
        assert await anext(playback.frames()) == struct.pack("<II", 24_000, 2) + b"\x01\x00"

    result = await _speak(
        tmp_path,
        {"text": "hello"},
        service,
        emit_hook=emit,
        project_id="project",
        execution_owner=RunExecutionOwner(
            "extension", "group", "participant", "generation", "epoch"
        ),
    )

    assert tool.parameters == GENERATE_SPEECH_TOOL_PARAMETERS
    assert "additionalProperties" not in tool.parameters
    assert tool.open_input_schema is True
    assert service.usage_context == TaskUsageContext(
        agent_id="agent",
        project_id="project",
        session_id="session",
        run_id="run",
        owner_name="extension",
        group_id="group",
    )
    # The UI-facing artifacts payload stays path-free; the WebUI renders from url.
    assert result["artifacts"] == [{**_ARTIFACT_PAYLOAD, "audience": "user"}]
    # The model-facing copy carries the absolute file path for out-of-chat delivery.
    assert result["data"] == {
        "artifact": {"media_type": "audio/mpeg", "size_bytes": 5, "path": model_path(audio_path)}
    }
    remote = await _speak(
        tmp_path,
        {"text": "hello", "autoplay": False},
        service,
        ssh_directory=SshDirectory("host", "/work"),
        reply_surface=ReplySurface.tui(),
        emit_hook=emit,
    )
    assert remote["data"]["artifact"] == {"media_type": "audio/mpeg", "size_bytes": 5}
    assert "SSH" in remote["data"]["note"] and "F8" in remote["data"]["note"]
    assert remote["artifacts"] == [{**_ARTIFACT_PAYLOAD, "audience": "user", "autoplay": False}]
    assert len(events) == 1
    assert events[0][0] == "speech_playback"
    assert events[0][1]["tool_call_id"] == "tool-call"
    playback = service.playbacks.get(events[0][1]["url"].rsplit("/", 1)[-1])
    assert playback is not None
    assert [frame async for frame in playback.frames()][-1] == bytes(8)


@pytest.mark.asyncio
async def test_restricted_speech_only_returns_a_readable_session_copy(tmp_path: Path) -> None:
    audio = tmp_path / "recording.mp3"
    audio.write_bytes(b"audio")
    service = _SpeechService(audio)
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"write": "work_area"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path),
    )
    arguments = {"text": "Hello", "autoplay": False}
    result = await _speak(tmp_path, arguments, service, permissions=boundary)
    audio_copy = Path(result["data"]["artifact"]["path"])
    assert result["artifacts"][0]["autoplay"] is False
    assert audio_copy != audio
    assert audio_copy.read_bytes() == audio.read_bytes()

    unavailable = await _speak(
        tmp_path,
        arguments,
        service,
        permissions=boundary,
        data_root=audio,
        reply_surface=ReplySurface.cli(),
    )
    assert unavailable["artifacts"] == [
        {**_ARTIFACT_PAYLOAD, "audience": "user", "autoplay": False}
    ]
    assert unavailable["data"]["artifact"] == {"media_type": "audio/mpeg", "size_bytes": 5}
    assert "path" not in unavailable["data"]["artifact"]
    assert "web chat" in unavailable["data"]["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["failed", "cancelled", "storage"])
async def test_interrupted_speech_terminates_playback_without_a_completed_artifact(
    tmp_path: Path, ending: str
) -> None:
    service = _SpeechService(tmp_path / "unused.mp3")
    playbacks = []

    async def emit(_event_type: str, payload: dict[str, Any]) -> None:
        playback = service.playbacks.get(payload["url"].rsplit("/", 1)[-1])
        assert playback is not None
        playbacks.append(playback)

    async def fail() -> None:
        if ending == "cancelled":
            raise asyncio.CancelledError
        if ending == "storage":
            raise OutputWriteError(tmp_path, "the disk is full")
        raise SpeechExecutionError("synthesis interrupted")

    service.after_audio = fail
    if ending == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await _speak(tmp_path, {"text": "hello"}, service, emit_hook=emit)
    else:
        result = await _speak(tmp_path, {"text": "hello"}, service, emit_hook=emit)
        assert result["ok"] is False
        assert result["artifacts"] == []
        assert result["error"]["retryable"] is False
        assert "played" in result["error"]["message"]
        if ending == "storage":
            assert result["error"]["code"] == "output_write_failed"
            assert "disk is full" in result["error"]["message"]
            assert "confirm" in result["error"]["message"]
        else:
            assert "synthesis interrupted" in result["error"]["message"]
    playback = playbacks[0]
    frames = [frame async for frame in playback.frames()]
    assert frames[-1][8:] == (b"cancelled" if ending == "cancelled" else b"failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "options"),
    [
        ("input", {"volume": None}),
        ("content", {"autoPlay": "true", "volume": ""}),
        ("Transcript", {"muted": False, "disableAutoplay": False}),
    ],
)
async def test_other_names_for_the_text_are_spoken(
    tmp_path: Path, field: str, options: dict[str, Any]
) -> None:
    service = _SpeechService(tmp_path / "artifact-1.mp3")

    result = await _speak(tmp_path, {field: "Hello there", **options}, service)

    assert result["ok"] is True
    assert service.spoken == "Hello there"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"autoplay": "false"},
        {"disableAutoplay": True},
        {"playAudio": False},
        {"file_only": True, "autoplay": False},
        {"silent": True},
    ],
)
async def test_file_only_speech_returns_a_manual_recording_without_starting_playback(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    audio = tmp_path / "recording.mp3"
    service = _SpeechService(audio)

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        pytest.fail(f"Unexpected {event_type}: {payload}")

    result = await _speak(tmp_path, {"text": "Hello", **options}, service, emit_hook=emit)

    assert service.spoken == "Hello"
    assert result["data"]["artifact"] == {
        "media_type": "audio/mpeg",
        "size_bytes": 5,
        "path": model_path(audio),
    }
    assert result["artifacts"] == [{**_ARTIFACT_PAYLOAD, "audience": "user", "autoplay": False}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface", "options", "plays", "guidance"),
    [
        (None, {}, False, None),
        (ReplySurface.tui(), {}, False, "F8"),
        (ReplySurface.cli(), {}, False, "server file path"),
        (ReplySurface.cli(), {"autoplay": True}, True, "server file path"),
        (
            ReplySurface.channel(
                platform="slack", platform_display_name="Slack", channel_id="voice"
            ),
            {},
            False,
            "channel_send",
        ),
        (
            ReplySurface.channel(
                platform="telegram", platform_display_name="Telegram", channel_id="voice"
            ),
            {},
            False,
            "telegram",
        ),
        (
            ReplySurface.channel(
                platform="email", platform_display_name="Email", channel_id="inbox"
            ),
            {},
            False,
            "web chat",
        ),
        (
            ReplySurface.channel(
                platform="extension-chat", platform_display_name="Custom", channel_id="custom"
            ),
            {},
            False,
            "web chat",
        ),
    ],
)
async def test_speech_playback_and_delivery_outside_web_chat(
    tmp_path: Path,
    surface: ReplySurface | None,
    options: dict[str, bool],
    plays: bool,
    guidance: str | None,
) -> None:
    events = []

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        events.append(event_type)

    result = await _speak(
        tmp_path,
        {"text": "Hello", **options},
        _SpeechService(tmp_path / "speech.mp3"),
        reply_surface=surface,
        emit_hook=emit,
    )
    assert events == (["speech_playback"] if plays else [])
    assert result["artifacts"][0].get("autoplay", True) is plays
    assert result["data"]["artifact"]["path"] == model_path(tmp_path / "speech.mp3")
    if guidance is not None:
        assert guidance in result["data"]["note"]
    if surface is not None and surface.platform in {"email", "telegram", "extension-chat"}:
        assert "channel_send" not in result["data"]["note"]


def _provider_failure(cause: ProviderError) -> SpeechExecutionError:
    cause.attempts_made = 3
    error = SpeechExecutionError.from_provider(cause)
    error.attempts_made = cause.attempts_made
    error.__cause__ = cause
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "error", "expected"),
    [
        *(
            pytest.param(
                {"text": "hello", field: "1"},
                None,
                {"code": "invalid_arguments", "message": [field]},
                id=field,
            )
            for field in ("provider", "pitch", "rate", "speaking_rate", "style", "tone")
        ),
        pytest.param(
            {"text": "hello", "voice_id": "nova"},
            None,
            {
                "code": "invalid_arguments",
                "message": ["voice_id", "Settings"],
            },
            id="configured-voice",
        ),
        pytest.param(
            {"text": "hello", "response_format": "wav", "speed": 2},
            None,
            {"code": "invalid_arguments", "message": ["response_format", "speed", "Settings"]},
            id="incompatible-format-and-speed",
        ),
        pytest.param(
            {"text": "hello", "autoplay": True, "file_only": True},
            None,
            {"code": "invalid_arguments", "message": ["Conflicting", "autoplay"]},
            id="conflicting-playback",
        ),
        pytest.param(
            {"text": "hello", "silent": "sometimes"},
            None,
            {"code": "invalid_arguments", "message": ["autoplay"]},
            id="ambiguous-silence",
        ),
        pytest.param(
            {"text": "hello", "autoplay": "later"},
            None,
            {"code": "invalid_arguments", "message": ["autoplay"]},
            id="ambiguous-playback",
        ),
        pytest.param(
            {"text": "hello", "volume": 0},
            None,
            {"code": "invalid_arguments", "message": ["volume"]},
            id="zero-volume",
        ),
        pytest.param(
            {"text": "hello", "playbackVolume": "10%"},
            None,
            {"code": "invalid_arguments", "message": ["volume"]},
            id="requested-volume",
        ),
        pytest.param(
            {"text": "Hello", "input": "Goodbye"},
            None,
            {
                "code": "invalid_arguments",
                "message": ['"Hello"', '"Goodbye"', "Conflicting"],
            },
            id="two-texts",
        ),
        pytest.param(
            {"text": "hello"},
            SpeechOutcomeUnknownError(
                "provider_outcome_unknown (operation_key=speech-op): request may have completed",
                operation_key="speech-op",
            ),
            {
                "code": "provider_outcome_unknown",
                "message": ["billed", "recording"],
                "retryable": False,
            },
            id="outcome-unknown",
        ),
        pytest.param(
            {"text": "hello"},
            _provider_failure(
                ProviderAuthError('Authentication error: 401 {"error": {"message": "Invalid key"}}')
            ),
            {
                "code": "speech_error",
                "message": ["HTTP 401", "Invalid key", "API key", "Settings"],
                "retryable": False,
            },
            id="credentials",
        ),
        pytest.param(
            {"text": "hello"},
            _provider_failure(ProviderError("503 unavailable", retryable=True)),
            {
                "code": "speech_error",
                "message": ["3 times", "instead of repeating"],
                "retryable": True,
            },
            id="exhausted-provider-retries",
        ),
        pytest.param(
            {"text": "hello"},
            SpeechOptionRejectedError("voice"),
            {
                "code": "speech_error",
                "message": ["voice", "Settings → Voice → Speech models"],
                "retryable": False,
            },
            id="rejected-voice",
        ),
        pytest.param(
            {"text": "hello"},
            _provider_failure(ProviderContentRefusedError("Policy refusal")),
            {
                "code": "speech_error",
                "message": ["No audio", "Policy refusal", "requested words"],
                "retryable": False,
            },
            id="content-refused",
        ),
        pytest.param(
            {"text": "hello"},
            OutputWriteError(Path("speech"), "the disk is full"),
            {
                "code": "output_write_failed",
                "message": ["generated", "disk is full", "storage"],
                "retryable": False,
            },
            id="could-not-save-recording",
        ),
        pytest.param(
            {"text": "hello"},
            SpeechConfigurationError("No task model configured for text_to_speech"),
            {
                "code": "speech_error",
                "message": ["not available", "Settings → Voice → Speech models"],
                "retryable": False,
            },
            id="not-configured",
        ),
    ],
)
async def test_refused_and_failed_calls_say_what_happened(
    tmp_path: Path, arguments: dict[str, Any], error: Exception | None, expected: dict[str, Any]
) -> None:
    service = _SpeechService(tmp_path / "unused.mp3", error=error)

    result = await _speak(tmp_path, arguments, service)

    assert result["error"]["code"] == expected["code"]
    assert result["error"].get("retryable") == expected.get("retryable")
    assert all(part in result["error"]["message"] for part in expected["message"])
    if isinstance(error, SpeechExecutionError) and error.attempts_made:
        assert result["error"]["attempts_made"] == error.attempts_made
    assert "speech-op" not in result["error"]["message"]
    assert service.spoken is None
