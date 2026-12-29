"""Tests for the generate_video and generate_music built-in Tools."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.model_tasks import (
    ImageUnsupportedMediaTypeError,
    MusicExecutionError,
    MusicOutcomeUnknownError,
    VideoConfigurationError,
    VideoExecutionError,
    VideoOutcomeUnknownError,
    VideoRefusedError,
)
from core.model_tasks.video import VideoProfile
from core.model_tasks.video_recovery import VideoDelivery
from core.permissions import (
    BoundaryContext,
    PermissionBoundary,
    PermissionDenied,
    normalize_permission_rules,
)
from core.providers.errors import ProviderRateLimitError
from core.tools.media_generation import (
    GENERATE_MUSIC_TOOL_NAME,
    GENERATE_VIDEO_TOOL_NAME,
    register_generate_music_tool,
    register_generate_video_tool,
)
from core.tools.tools import ToolDefinitionProfileContext, ToolRegistry
from core.utils.paths import model_path
from tests.core.tools.image_test_support import (
    ImageService,
    image_registry,
    make_context,
    write_image,
)
from tests.core.tools.tools_test_support import dispatch_as_executor


def _profile(*offered: str) -> VideoProfile:
    """A video Model offering the named per-call options and frame positions."""
    choices = {
        "duration": ("4", "6", "8"),
        "aspect_ratio": ("16:9", "9:16"),
        "resolution": ("720p", "1080p"),
    }
    return VideoProfile(
        call_choices={name: values for name, values in choices.items() if name in offered},
        generate_audio="generate_audio" in offered,
        frame_images=tuple(name for name in ("first_frame", "last_frame") if name in offered),
    )


@pytest.mark.parametrize(
    ("profile", "offered"),
    [
        pytest.param(
            _profile("duration", "resolution", "first_frame"),
            {
                "duration": {"type": "integer", "enum": [4, 6, 8]},
                "resolution": {"type": "string", "enum": ["720p", "1080p"]},
                "first_frame": {"type": "string"},
            },
            id="choices-and-first-frame",
        ),
        pytest.param(
            VideoProfile(
                call_choices={"duration": ("4", "5", "6")},
                generate_audio=True,
                frame_images=("first_frame", "last_frame"),
            ),
            {
                "duration": {"type": "integer", "minimum": 4, "maximum": 6},
                "generate_audio": {"type": "boolean"},
                "first_frame": {"type": "string"},
                "last_frame": {"type": "string"},
            },
            id="duration-range-audio-and-frames",
        ),
        pytest.param(VideoProfile(), {}, id="nothing-offered"),
    ],
)
def test_video_profile_only_exposes_configured_model_capabilities(
    tmp_path: Path, profile: VideoProfile, offered: dict[str, dict[str, object]]
) -> None:
    registry = ToolRegistry()
    register_generate_video_tool(registry, _VideoService(tmp_path / "video.mp4", profile))

    definition = registry.provider_definitions(
        [GENERATE_VIDEO_TOOL_NAME],
        profile_context=ToolDefinitionProfileContext(agent_id="agent"),
    )[0]

    properties = definition["parameters"]["properties"]
    assert set(properties) == {"prompt", "output_dir", *offered}
    for name, facts in offered.items():
        assert facts.items() <= properties[name].items()
    # No text mentions a field this Model does not offer.
    optional = {"duration", "aspect_ratio", "resolution", "generate_audio", "first_frame"}
    absent = (optional | {"last_frame"}) - set(offered)
    assert [name for name in absent if name in json.dumps(definition)] == []
    assert ("audio" in json.dumps(definition)) == ("generate_audio" in offered)


@pytest.mark.asyncio
async def test_video_tool_resolves_frames_and_caller_owned_default(tmp_path: Path) -> None:
    service = _VideoService(tmp_path / "video.mp4", _profile("duration", "first_frame"))
    service.index = 2
    registry = ToolRegistry()
    register_generate_video_tool(registry, service)
    context = make_context(tmp_path, GENERATE_VIDEO_TOOL_NAME)
    write_image(tmp_path / "start.png")

    result = await registry.dispatch(
        context,
        {"prompt": "A river at dawn", "duration": 8, "first_frame": "start.png"},
    )

    assert result["data"]["video"] == {
        "path": model_path(tmp_path / "video.mp4"),
        "media_type": "video/mp4",
        "size_bytes": 5,
    }
    assert service.call_options == {"duration": 8}
    assert "video 3" in result["data"]["note"] and "1-2" in result["data"]["note"]
    assert service.frame_paths == {"first_frame": (tmp_path / "start.png").resolve()}
    assert service.output_dir == tmp_path / "video-gen"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "project"),
    [
        ({"output_dir": "../outside"}, False),
        # The default folder is checked too: in the Project and in the Workspace.
        ({}, True),
        ({}, False),
        ({"first_frame": "../outside/start.png"}, False),
    ],
)
async def test_media_paths_the_rules_refuse_are_refused_before_generating(
    tmp_path: Path, arguments: dict[str, str], project: bool
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    write_image(tmp_path / "outside" / "start.png")
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area", "write": "scratch"}),
        BoundaryContext(workdir=work, home=tmp_path / "home", data_dir=tmp_path / "data"),
    )
    service = _VideoService(tmp_path / "video.mp4", _profile("first_frame"))
    registry = ToolRegistry()
    register_generate_video_tool(registry, service)
    context = make_context(
        work,
        GENERATE_VIDEO_TOOL_NAME,
        permissions=boundary,
        **({"project_id": "p1", "cwd": work} if project else {}),
    )

    with pytest.raises(PermissionDenied):
        await registry.dispatch(context, {"prompt": "A river at dawn", **arguments})

    assert service.output_dir is None


@pytest.mark.asyncio
async def test_music_profile_hides_reference_images_for_text_only_model(tmp_path: Path) -> None:
    registry = ToolRegistry()
    register_generate_music_tool(
        registry,
        _MusicService(tmp_path / "music.mp3", supports_images=False),
    )

    definitions = registry.provider_definitions(
        [GENERATE_MUSIC_TOOL_NAME],
        profile_context=ToolDefinitionProfileContext(agent_id="agent"),
    )
    contract = registry.contracts_for_provider_definitions(definitions)[GENERATE_MUSIC_TOOL_NAME]

    assert "source_images" not in json.dumps(definitions[0])
    assert contract.input_schema["properties"].get("source_images") is None
    context = make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME, input_contract=contract)
    refused = await dispatch_as_executor(
        registry, context, {"prompt": "A sunrise", "reference_images": "missing.png"}
    )
    assert refused["error"]["code"] == "invalid_arguments"
    assert "Music generation model that accepts images" in refused["error"]["message"]
    assert (await registry.dispatch(context, {"prompt": "A sunrise", "source_images": []}))["ok"]


@pytest.mark.asyncio
async def test_music_tool_returns_local_artifact_facts(tmp_path: Path) -> None:
    service = _MusicService(tmp_path / "music.mp3", supports_images=True)
    registry = ToolRegistry()
    register_generate_music_tool(registry, service)
    profile_context = ToolDefinitionProfileContext(agent_id="agent")
    definitions = registry.provider_definitions(
        [GENERATE_MUSIC_TOOL_NAME], profile_context=profile_context
    )
    contract = registry.contracts_for_provider_definitions(definitions)[GENERATE_MUSIC_TOOL_NAME]
    context = make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME, input_contract=contract)
    write_image(tmp_path / "cover.png")

    result = await registry.dispatch(
        context,
        {"prompt": "Dreamy synthwave", "source_images": ["cover.png"]},
    )

    assert result["data"]["music"] == {
        "path": model_path(tmp_path / "music.mp3"),
        "media_type": "audio/mpeg",
        "size_bytes": 5,
        "model_reply": "A calm piano piece",
    }
    assert service.source_paths == ((tmp_path / "cover.png").resolve(),)
    assert service.output_dir == tmp_path / "music-gen"
    # The user sees the cover the music started from and gets a player for the music.
    display = registry.display_for_call(
        GENERATE_MUSIC_TOOL_NAME, {"prompt": "Dreamy synthwave"}, context=context, result=result
    )
    assert display["media_files"] == [
        {
            "path": str((tmp_path / "cover.png").resolve()),
            "kind": "image",
            "filename": "cover.png",
            "role": "source",
        },
        {"path": str(tmp_path / "music.mp3"), "kind": "audio", "filename": "music.mp3"},
    ]
    assert display["details"] == []


@pytest.mark.asyncio
async def test_video_tool_accepts_other_spellings_and_empty_options(tmp_path: Path) -> None:
    service = _VideoService(
        tmp_path / "video.mp4",
        _profile(
            "first_frame", "last_frame", "resolution", "duration", "aspect_ratio", "generate_audio"
        ),
    )
    registry = ToolRegistry()
    register_generate_video_tool(registry, service)
    start = write_image(tmp_path / "start.png")
    end = write_image(tmp_path / "end.png")

    definition = registry.provider_definitions(
        [GENERATE_VIDEO_TOOL_NAME], profile_context=ToolDefinitionProfileContext(agent_id="agent")
    )
    [contract] = registry.contracts_for_provider_definitions(definition).values()
    context = make_context(
        tmp_path, GENERATE_VIDEO_TOOL_NAME, input_contract=contract, session_generation_id="gen"
    )
    result = await registry.dispatch(
        context,
        {
            "prompt": "A river at dawn",
            "start_frame": {"path": "start.png"},
            "end_image": "end.png",
            "resolution": "",
            "duration_seconds": "6s",
            "aspect": "9x16",
            "audio": False,
            "muted": "yes",
            "output_directory": "output/../clips",
        },
    )

    assert result["ok"] is True
    assert service.frame_paths == {"first_frame": start.resolve(), "last_frame": end.resolve()}
    assert service.call_options == {"duration": 6, "aspect_ratio": "9:16", "generate_audio": False}
    service.call_options = None
    conflict = await dispatch_as_executor(
        registry, context, {"prompt": "A river", "sound": True, "mute": True}
    )
    assert conflict["error"]["code"] == "invalid_arguments" and service.call_options is None
    ratios = await dispatch_as_executor(
        registry, context, {"prompt": "A river", "aspect_ratio": "9:16", "aspect": "16x9"}
    )
    assert ratios["error"]["code"] == "invalid_arguments" and service.call_options is None
    service.profile = _profile()
    definition = registry.provider_definitions(
        [GENERATE_VIDEO_TOOL_NAME], profile_context=ToolDefinitionProfileContext(agent_id="agent")
    )
    [contract] = registry.contracts_for_provider_definitions(definition).values()
    for choice in ({"with_audio": False}, {"mute": False}, {"aspect": "16:9"}):
        refused = await dispatch_as_executor(
            registry, replace(context, input_contract=contract), {"prompt": "A river", **choice}
        )
        assert refused["error"]["code"] == "invalid_arguments" and service.call_options is None
    assert service.output_dir == (tmp_path / "clips").resolve()
    assert service.delivery == VideoDelivery("gen", "run", "call", tmp_path / "output/../clips")


@pytest.mark.asyncio
async def test_missing_frame_names_the_similar_file_as_a_single_path(tmp_path: Path) -> None:
    service = _VideoService(tmp_path / "video.mp4", _profile("first_frame"))
    registry = ToolRegistry()
    register_generate_video_tool(registry, service)
    write_image(tmp_path / "start.png")

    result = await registry.dispatch(
        make_context(tmp_path, GENERATE_VIDEO_TOOL_NAME),
        {"prompt": "A river at dawn", "first_frame": "start.jpg"},
    )

    assert result["error"] == {
        "code": "image_not_found",
        "message": "No image at start.jpg (similar: start.png).\n"
        'If you meant that file, pass {"first_frame": "start.png"}.',
        "retryable": False,
    }
    assert service.frame_paths is None


@pytest.mark.asyncio
async def test_music_reference_choices_reach_generation(tmp_path: Path) -> None:
    service = _MusicService(tmp_path / "music.mp3", supports_images=True)
    registry = ToolRegistry()
    register_generate_music_tool(registry, service)
    cover = write_image(tmp_path / "cover.png")

    result = await registry.dispatch(
        make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME),
        {"prompt": "Dreamy synthwave", "reference_images": "cover.png"},
    )
    assert result["ok"] is True
    assert service.source_paths == (cover.resolve(),)

    prompt_only = await registry.dispatch(
        make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME),
        {"prompt": "Dreamy synthwave", "source_images": [], "lyrics": None, "genre": "  "},
    )
    assert prompt_only["ok"] and service.source_paths == ()
    invalid = await dispatch_as_executor(
        registry,
        make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME),
        {"prompt": "Dreamy synthwave", "source_images": [None]},
    )
    assert invalid["error"]["code"] == "invalid_arguments"
    write_image(tmp_path / "photos" / "cover.png")
    for entry in ("photos", "photos/cover.jpg"):
        result = await registry.dispatch(
            make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME),
            {"prompt": "Dreamy synthwave", "source_images": ["cover.png", entry]},
        )
        guidance = result["error"]["message"]
        assert entry in guidance and "photos/cover.png" in guidance and "source_images" in guidance
        assert '{"source_images":' not in guidance


@pytest.mark.asyncio
async def test_music_failures_report_what_happened_and_how_to_continue(tmp_path: Path) -> None:
    service = _MusicService(tmp_path / "music.mp3", supports_images=True)
    registry = ToolRegistry()
    register_generate_music_tool(registry, service)
    cover = write_image(tmp_path / "cover.png")
    limit = ProviderRateLimitError("Rate limited: 429 slow down")
    limit.status_code = 429
    limit.attempts_made = 2
    error = MusicExecutionError.from_provider(limit)
    error.attempts_made = limit.attempts_made
    error.__cause__ = limit
    service.error = error
    result = await registry.dispatch(
        make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME), {"prompt": "Dreamy synthwave"}
    )
    assert result["error"]["code"] == "provider_error"
    assert result["error"]["retryable"] and result["error"]["attempts_made"] == 2
    assert result["error"]["message"] == (
        "The music-generation provider is limiting requests or its usage limit is reached "
        "(HTTP 429: slow down). Tell the user instead of repeating the call right away."
    )

    service.error = ImageUnsupportedMediaTypeError(
        "Pass a readable image.", image_index=0, source_path=cover
    )
    result = await registry.dispatch(
        make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME),
        {"prompt": "Dreamy synthwave", "source_images": ["cover.png"]},
    )
    assert result["error"]["code"] == "unsupported_image_type"
    assert cover.name in result["error"]["message"]
    assert "Nothing was generated" in result["error"]["message"]

    service.error = MusicOutcomeUnknownError("stream ended", operation_key="local-key")
    result = await registry.dispatch(
        make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME), {"prompt": "Dreamy synthwave"}
    )
    assert result["error"]["code"] == "provider_outcome_unknown"
    assert result["error"]["retryable"] is False
    assert "ask" in result["error"]["message"] and "cost" in result["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choices",
    [
        {"lyrics": "Hello"},
        *({key: 1} for key in ("format", "output_format", "model", "provider", "seed", "quality")),
        {"instrumental": False, "duration": 30},
        {"voice": "baritone", "production": "lo-fi", "length_seconds": 45},
    ],
)
async def test_music_does_not_generate_without_requested_track_choices(
    tmp_path: Path, choices: dict[str, object]
) -> None:
    service = _MusicService(tmp_path / "music.mp3", supports_images=False)
    registry = ToolRegistry()
    register_generate_music_tool(registry, service)
    result = await dispatch_as_executor(
        registry,
        make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME),
        {"prompt": "Dreamy synthwave", **choices},
    )
    assert result["error"]["code"] == "invalid_arguments"
    assert all(field in result["error"]["message"] for field in choices)
    assert service.output_dir is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("medium", "choices"),
    [
        ("image", {"n": 2}),
        ("image", {"mask": "mask.png"}),
        ("video", {"fps": 60}),
        ("image", {"style": "watercolor"}),
        ("video", {"negative_prompt": "faces"}),
    ],
)
async def test_visual_generation_keeps_explicit_rendering_choices(
    tmp_path: Path, medium: str, choices: dict[str, Any]
) -> None:
    image = ImageService()
    registry = image_registry(image)
    video = _VideoService(tmp_path / "clip.mp4", _profile())
    register_generate_video_tool(registry, video)

    name = f"generate_{medium}"
    result = await dispatch_as_executor(
        registry, make_context(tmp_path, name), {"prompt": "A river", **choices}
    )

    assert result["error"]["code"] == "invalid_arguments"
    assert all(key in result["error"]["message"] for key in choices)
    assert image.generated is None and video.output_dir is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        pytest.param(
            ImageUnsupportedMediaTypeError("Pass a readable image.", image_index=0),
            "unsupported_image_type",
            "Nothing was generated. Image 1: Pass a readable image.",
            id="unreadable-frame",
        ),
        pytest.param(
            VideoConfigurationError("no Video generation model is chosen"),
            "video_error",
            "Video generation is not available (no Video generation model is chosen). Tell the "
            "user to choose a working Video generation model in Settings → Tools → Images, "
            "video & music.",
            id="not-available",
        ),
        pytest.param(
            VideoExecutionError("Provider error: 400 prompt rejected by safety filter"),
            "provider_error",
            "The video-generation provider rejected the request (HTTP 400: prompt rejected by "
            "safety filter). If the reason names something in the call, change it and repeat "
            "the call; otherwise tell the user, who can choose another Video generation model "
            "in Settings → Tools → Images, video & music.",
            id="provider-rejection",
        ),
        pytest.param(
            VideoRefusedError("Your request was rejected by the safety system."),
            "generation_refused",
            "The video-generation provider refused the request and created nothing. Its "
            "reason: Your request was rejected by the safety system. Repeating the unchanged "
            "request gets the same refusal. Change what the prompt asks for, for example an "
            "original design instead of a named character, brand or real person, or tell the "
            "user.",
            id="refused",
        ),
        pytest.param(
            VideoOutcomeUnknownError("no usable reply", operation_key="local-operation"),
            "provider_outcome_unknown",
            "Nothing was saved. The video-generation provider may already have created the "
            "video. Ask the user whether to generate it again at possible additional cost.",
            id="outcome-unknown",
        ),
        pytest.param(
            VideoOutcomeUnknownError(
                "it had not finished after 20 minutes", operation_key="job-1", job_id="job-1"
            ),
            "provider_outcome_unknown",
            "Nothing was saved. The video-generation provider accepted the request as job "
            "job-1, but it had not finished after 20 minutes. If the job finishes, the provider "
            "bills it. Give the user the job ID. Ask before starting a second video job at "
            "additional cost.",
            id="job-unfinished",
        ),
    ],
)
async def test_video_failures_say_what_happened_and_what_to_do(
    tmp_path: Path, error: Exception, code: str, message: str
) -> None:
    service = _VideoService(tmp_path / "video.mp4", _profile("duration"))
    service.error = error
    registry = ToolRegistry()
    register_generate_video_tool(registry, service)

    result = await registry.dispatch(
        make_context(tmp_path, GENERATE_VIDEO_TOOL_NAME), {"prompt": "A river", "duration": 7}
    )

    assert result["error"] == {"code": code, "message": message, "retryable": False}
    if isinstance(error, VideoOutcomeUnknownError) and error.job_id:
        error.collection_pending = True
        pending = await registry.dispatch(
            make_context(tmp_path, GENERATE_VIDEO_TOOL_NAME), {"prompt": "A river", "duration": 7}
        )
        assert pending["ok"] and pending["data"]["status"] == "pending"
        assert pending["data"]["job_id"] == error.job_id
        assert "No further call is needed" in pending["data"]["message"]


class _VideoService:
    def __init__(self, file_path: Path, profile: VideoProfile) -> None:
        self.file_path = file_path
        self.index = 0
        self.profile = profile
        self.call_options: dict[str, object] | None = None
        self.frame_paths: dict[str, Path] | None = None
        self.delivery: VideoDelivery | None = None
        self.output_dir: Path | None = None
        self.error: Exception | None = None

    def generation_profile(self) -> VideoProfile:
        return self.profile

    async def generate_artifact(
        self,
        _prompt: str,
        *,
        output_dir: Path,
        call_options: dict[str, object],
        frame_paths: dict[str, Path],
        delivery: VideoDelivery | None = None,
        usage_context: object = None,
        before_output_write: object = None,
    ) -> object:
        if self.error is not None:
            raise self.error
        self.call_options = call_options
        self.frame_paths = frame_paths
        self.delivery = delivery
        self.usage_context = usage_context
        self.output_dir = output_dir
        return SimpleNamespace(
            file_path=self.file_path,
            media_type="video/mp4",
            size_bytes=5,
            index=self.index,
        )


class _MusicService:
    def __init__(self, file_path: Path, *, supports_images: bool) -> None:
        self.file_path = file_path
        self.supports_images = supports_images
        self.source_paths: tuple[Path, ...] | None = None
        self.output_dir: Path | None = None
        self.error: Exception | None = None

    def generation_supports_source_images(self) -> bool:
        return self.supports_images

    async def generate_artifact(
        self,
        _prompt: str,
        *,
        output_dir: Path,
        source_paths: tuple[Path, ...],
        usage_context: object = None,
        before_output_write: object = None,
    ) -> object:
        if self.error is not None:
            raise self.error
        self.source_paths = source_paths
        self.usage_context = usage_context
        self.output_dir = output_dir
        return SimpleNamespace(
            file_path=self.file_path,
            media_type="audio/mpeg",
            size_bytes=5,
            transcript="",
            text="A calm piano piece",
        )
