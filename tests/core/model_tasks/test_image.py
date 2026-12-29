"""Tests for image."""

from __future__ import annotations

import asyncio
import errno
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from core.model_tasks import (
    TASK_IMAGE_GENERATION,
    ImageConfigurationError,
    ImageExecutionError,
    ImageInputError,
    ImageOptionError,
    ImageOutcomeUnknownError,
    ImageService,
    ImageTooLargeError,
    ImageUnsupportedTargetError,
    task_execution,
)
from core.model_tasks import artifacts as artifact_module
from core.model_tasks import image as image_module
from core.model_tasks.artifacts import OutputDirectoryError, OutputWriteError
from core.model_tasks.image_profile import ImageWire, build_image_profile
from core.model_tasks.image_types import GeneratedImage, ImageGenerationResult
from core.model_tasks.model_tasks import TaskModelBinding
from core.providers.errors import (
    ProviderContentRefusedError,
    ProviderError,
    ProviderOutcomeUnknownError,
    ProviderRateLimitError,
)
from core.utils import ids
from core.utils.errors import ConfigError
from core.utils.workers import BoundedWorkerPool
from tests.core.model_tasks.image_providers_test_support import PNG, _raster
from tests.core.model_tasks.image_test_support import (
    _MissingModelTasks,
)
from tests.core.model_tasks.model_tasks_test_support import configured_task_target


@pytest.mark.asyncio
async def test_generate_without_configured_binding_is_expected_error(tmp_path: Path) -> None:
    """A missing image-generation binding is an expected configuration error."""

    service = ImageService(_MissingModelTasks(), cast(Any, object()))

    with pytest.raises(ImageConfigurationError):
        await service.generate("a cat")


def test_generation_profile_follows_configured_model() -> None:
    text_model = _image_model({})
    text_model.capabilities.input_modalities = ("text",)

    def profile(model_tasks: Any) -> Any:
        return ImageService(model_tasks, cast(Any, object())).generation_profile()

    assert profile(_RoutingModelTasks(_image_model({}))).accepts_source_images is True
    assert profile(_RoutingModelTasks(text_model)).accepts_source_images is False
    # Without a usable binding nothing is offered.
    assert profile(_MissingModelTasks()).accepts_source_images is False
    assert profile(_MissingModelTasks()).call_choices == {}


@pytest.mark.asyncio
async def test_generate_with_local_target_is_unsupported(tmp_path: Path) -> None:
    """Local image targets are out of scope for this iteration."""

    service = ImageService(_LocalModelTasks(), cast(Any, object()))

    with pytest.raises(ImageUnsupportedTargetError):
        await service.generate("a cat")


@pytest.mark.parametrize(
    ("media_type", "extension", "images", "dimensions"),
    [
        ("image/png", ".png", (PNG, PNG), (3, 2)),
        ("image/avif", ".avif", (_raster("AVIF"),) * 2, (3, 2)),
        ("image/tiff", ".tiff", (_raster("TIFF"),) * 2, (3, 2)),
        # Vector images have no pixel size.
        ("image/svg+xml", ".svg", (b"<svg/>", b"<svg></svg>"), (None, None)),
    ],
)
@pytest.mark.asyncio
async def test_generate_artifacts_stores_each_image_in_the_caller_owned_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    media_type: str,
    extension: str,
    images: tuple[bytes, bytes],
    dimensions: tuple[int | None, int | None],
) -> None:
    service = ImageService(_MissingModelTasks(), cast(Any, object()))

    async def generate(_prompt: str, **_kwargs: Any) -> ImageGenerationResult:
        return ImageGenerationResult(
            images=tuple(
                GeneratedImage(data, media_type, index) for index, data in enumerate(images)
            ),
            model="provider/model",
        )

    monkeypatch.setattr(service, "generate", generate)

    output_dir = tmp_path / "workspace" / "image-gen"
    approved: list[Path] = []

    async def approve(path: Path) -> None:
        approved.append(path)

    artifacts = (
        await service.generate_artifacts(
            "a cat",
            output_dir=output_dir,
            before_output_write=approve if extension == ".avif" else None,
        )
    ).artifacts
    if extension == ".avif":
        assert approved[-2:] == [artifact.file_path for artifact in artifacts]

    assert len(artifacts) == 2
    assert {artifact.file_path.parent for artifact in artifacts} == {output_dir}
    assert {(artifact.media_type, artifact.file_path.suffix) for artifact in artifacts} == {
        (media_type, extension)
    }
    assert artifacts[0].file_path != artifacts[1].file_path
    assert [artifact.file_path.read_bytes() for artifact in artifacts] == list(images)
    assert {(artifact.width, artifact.height) for artifact in artifacts} == {dimensions}
    assert list(output_dir.glob("*.json")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        pytest.param("existing-file", "a file with that name exists", id="file-in-the-way"),
        # The host's own message is localized; the reason comes from the error number.
        pytest.param("mkdir", "access is denied", id="access-denied"),
        pytest.param("file-creation", "access is denied", id="existing-unwritable-folder"),
    ],
)
async def test_unusable_output_folder_fails_before_generating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, reason: str
) -> None:
    service = ImageService(_MissingModelTasks(), cast(Any, object()))
    folder = tmp_path / "notes.txt"
    if failure != "existing-file":

        def deny(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError(errno.EACCES, "Zugriff verweigert")

        if failure == "mkdir":
            monkeypatch.setattr(Path, "mkdir", deny)
        else:
            folder.mkdir()
            monkeypatch.setattr(Path, "open", deny)
    else:
        folder.write_text("a file, not a folder", encoding="utf-8")

    # The missing binding would fail generation; the folder check comes first.
    with pytest.raises(OutputDirectoryError) as caught:
        await service.generate_artifacts("a cat", output_dir=folder)

    assert caught.value.reason == reason


@pytest.mark.asyncio
async def test_failed_save_names_the_images_already_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ImageService(_MissingModelTasks(), cast(Any, object()))

    async def generate(_prompt: str, **_kwargs: Any) -> ImageGenerationResult:
        return ImageGenerationResult(
            images=(GeneratedImage(b"one", "image/png", 0), GeneratedImage(b"two", "image/png", 1)),
            model="m",
        )

    monkeypatch.setattr(service, "generate", generate)
    real_write = image_module.write_id_file
    writes: list[Path] = []

    def write_until_full(directory: Path, prefix: str, suffix: str, payload: bytes) -> Path:
        if writes:
            raise OSError(errno.ENOSPC, "Nicht genügend Speicherplatz")
        writes.append(real_write(directory, prefix, suffix, payload))
        return writes[-1]

    monkeypatch.setattr(image_module, "write_id_file", write_until_full)

    with pytest.raises(OutputWriteError) as caught:
        await service.generate_artifacts("a cat", output_dir=tmp_path)

    assert caught.value.reason == "the disk is full"
    assert caught.value.saved == (tmp_path / writes[0].name,)
    assert (tmp_path / writes[0].name).read_bytes() == b"one"


@pytest.mark.asyncio
async def test_guarded_batch_reports_earlier_saved_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ImageService(_MissingModelTasks(), cast(Any, object()))

    async def generate(_prompt: str, **_kwargs: Any) -> ImageGenerationResult:
        return ImageGenerationResult(
            images=(GeneratedImage(b"one", "image/png", 0), GeneratedImage(b"two", "image/png", 1)),
            model="m",
        )

    checked: list[Path] = []

    async def guard(path: Path) -> None:
        checked.append(path)
        if len(checked) == 3:
            raise PermissionError("permission changed")

    monkeypatch.setattr(service, "generate", generate)
    with pytest.raises(OutputWriteError) as caught:
        await service.generate_artifacts("a cat", output_dir=tmp_path, before_output_write=guard)
    assert caught.value.saved == (checked[1],)
    assert checked[1].read_bytes() == b"one"
    assert not checked[2].exists()


@pytest.mark.asyncio
async def test_artifact_batch_settles_on_cancel_and_waiting_preflight_is_not_billed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ImageService(_MissingModelTasks(), cast(Any, object()))
    pool = BoundedWorkerPool(name="test-artifacts", max_workers=1)
    monkeypatch.setattr(artifact_module._PERSISTENCE_WORKERS, "for_owner", lambda _resource: pool)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    writes: list[bytes] = []
    calls: list[str] = []
    real_write = image_module.write_id_file

    async def generate(prompt: str, **_kwargs: Any) -> ImageGenerationResult:
        calls.append(prompt)
        return ImageGenerationResult(
            images=(GeneratedImage(b"one", "image/png", 0), GeneratedImage(b"two", "image/png", 1)),
            model="m",
        )

    def write(directory: Path, prefix: str, suffix: str, payload: bytes) -> Path:
        assert threading.current_thread() is not threading.main_thread()
        if not writes:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2)
        writes.append(payload)
        return real_write(directory, prefix, suffix, payload)

    monkeypatch.setattr(service, "generate", generate)
    monkeypatch.setattr(image_module, "write_id_file", write)
    active = asyncio.create_task(service.generate_artifacts("active", output_dir=tmp_path))
    waiting = None
    try:
        await entered.wait()
        waiting = asyncio.create_task(service.generate_artifacts("waiting", output_dir=tmp_path))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        active.cancel()
        await asyncio.sleep(0)
        active.cancel()
        await asyncio.sleep(0)
        assert not active.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert writes == [b"one", b"two"]
        assert calls == ["active"]
        assert len(list(tmp_path.glob("img_*.png"))) == 2
    finally:
        release.set()
        await asyncio.gather(active, *([waiting] if waiting else []), return_exceptions=True)
        pool.shutdown()


@pytest.mark.asyncio
async def test_generate_artifacts_never_overwrite_an_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ImageService(_MissingModelTasks(), cast(Any, object()))

    async def generate(_prompt: str, **_kwargs: Any) -> ImageGenerationResult:
        return ImageGenerationResult(images=(GeneratedImage(b"new", "image/png"),), model="m")

    monkeypatch.setattr(service, "generate", generate)
    existing = tmp_path / "img_000000000001.png"
    existing.write_bytes(b"keep")
    # The first generated id collides with the existing file.
    values = iter((1, 2))
    monkeypatch.setattr(ids.secrets, "randbits", lambda _bits: next(values))

    [artifact] = (await service.generate_artifacts("a cat", output_dir=tmp_path)).artifacts

    assert artifact.id == "img_000000000002"
    assert artifact.file_path.read_bytes() == b"new"
    assert existing.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_guarded_image_collision_checks_each_concrete_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ImageService(_MissingModelTasks(), cast(Any, object()))
    existing = tmp_path / "img_000000000001.svg"
    existing.write_bytes(b"keep")

    async def generate(_prompt: str, **_kwargs: Any) -> ImageGenerationResult:
        bits = iter((1 << 20, 2 << 20))
        monkeypatch.setattr(ids.secrets, "randbits", lambda _bits: next(bits))
        return ImageGenerationResult(images=(GeneratedImage(b"new", "image/svg+xml"),), model="m")

    checked: list[Path] = []

    async def guard(path: Path) -> None:
        checked.append(path)

    monkeypatch.setattr(service, "generate", generate)
    [artifact] = (
        await service.generate_artifacts("a cat", output_dir=tmp_path, before_output_write=guard)
    ).artifacts
    assert checked[1:] == [existing, artifact.file_path]
    assert artifact.file_path.name == "img_000000000002.svg"
    assert existing.read_bytes() == b"keep"
    assert artifact.file_path.read_bytes() == b"new"


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", ["provider", "connection", "credentials"])
async def test_generate_maps_configuration_removed_after_preflight(
    removed: str, caplog: Any
) -> None:
    account_id = "private_account"
    target = f"openrouter/openai/gpt-image-1::api-key:{account_id}"

    def missing(*_args: Any) -> Any:
        error = ConfigError if removed == "credentials" else KeyError
        raise error(f"Missing {removed} for {account_id}")

    provider = SimpleNamespace(
        get_connection=missing if removed == "connection" else lambda _: None
    )
    runtime = SimpleNamespace(
        providers=SimpleNamespace(get=missing if removed == "provider" else lambda _: provider),
        prepare_provider_http=missing,
    )
    service = ImageService(_ProviderModelTasks(target=target), runtime)
    with pytest.raises(ImageConfigurationError) as error:
        await service.generate("a cat")
    assert "[REDACTED]" in str(error.value)
    assert account_id not in str(error.value)
    assert account_id not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["preparation", "request"])
async def test_generate_logs_provider_error_at_warning_without_traceback(
    tmp_path: Path,
    caplog: Any,
    phase: str,
) -> None:
    """A provider :class:`ProviderError` (a VBotError) logs at warning, no traceback."""

    service = ImageService(_ProviderModelTasks(), cast(Any, object()))
    provider_error = ProviderError("rate limited", retryable=True)
    provider_error.attempts_made = 3
    failing_client = _FailingProviderImageClient(provider_error)

    with (
        patch(
            "core.model_tasks.image_providers.ProviderImageClient.from_runtime",
            return_value=failing_client,
            side_effect=provider_error if phase == "preparation" else None,
        ),
        caplog.at_level(logging.WARNING, logger="vbot.image"),
        pytest.raises(ImageExecutionError, match="rate limited") as caught,
    ):
        await service.generate("a cat")

    assert caught.value.retryable and caught.value.attempts_made == 3
    relevant = [r for r in caplog.records if "Image generation failed" in r.getMessage()]
    assert relevant, "expected a log record for the failed image generation"
    assert all(r.levelno == logging.WARNING for r in relevant)
    assert all(r.exc_info is None for r in relevant)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True])
async def test_generate_redacts_pinned_account_from_error_and_log(
    refused: bool,
    caplog: Any,
) -> None:
    account_id = "private_account"
    target = f"openrouter/openai/gpt-image-1::api-key:{account_id}"
    service = ImageService(_ProviderModelTasks(target=target), cast(Any, object()))
    detail = f"request for {target} via {account_id} failed"
    failing_client = _FailingProviderImageClient(
        ProviderContentRefusedError(detail) if refused else ProviderError(detail)
    )

    with (
        patch(
            "core.model_tasks.image_providers.ProviderImageClient.from_runtime",
            return_value=failing_client,
        ),
        caplog.at_level(logging.WARNING, logger="vbot.image"),
        pytest.raises(ImageExecutionError) as error,
    ):
        await service.generate("a cat")

    if refused:
        assert isinstance(error.value, image_module.ImageRefusedError)
        assert error.value.reason is not None and account_id not in error.value.reason
    assert "openrouter/openai/gpt-image-1" in str(error.value)
    assert "[REDACTED]" in str(error.value)
    assert account_id not in str(error.value)
    assert account_id not in caplog.text
    assert target not in caplog.text
    assert "target=openrouter/openai/gpt-image-1" in caplog.text


@pytest.mark.asyncio
async def test_generate_preserves_unknown_provider_outcome(
    tmp_path: Path,
    caplog: Any,
) -> None:
    service = ImageService(_ProviderModelTasks(), cast(Any, object()))
    unknown = ProviderOutcomeUnknownError("request may have completed", operation_key="image-op")
    unknown.attempts_made = 3
    failing_client = _FailingProviderImageClient(unknown)

    with (
        patch(
            "core.model_tasks.image_providers.ProviderImageClient.from_runtime",
            return_value=failing_client,
        ),
        caplog.at_level(logging.WARNING, logger="vbot.image"),
        pytest.raises(ImageOutcomeUnknownError) as exc_info,
    ):
        await service.generate("a cat")

    assert exc_info.value.code == "provider_outcome_unknown"
    assert exc_info.value.operation_key == "image-op"
    assert exc_info.value.attempts_made == 3 and not exc_info.value.retryable
    assert caplog.records


def _image_model(parameters: dict[str, Any]) -> Any:
    """A minimal model double exposing image-generation parameter specs."""

    return SimpleNamespace(
        capabilities=SimpleNamespace(
            task_options={TASK_IMAGE_GENERATION: {"parameters": parameters}},
            input_modalities=("image", "text"),
        )
    )


# ---------------------------------------------------------------------------
# ImageService.generate — per-call routing integration
# ---------------------------------------------------------------------------
class _RecordingImageClient:
    def __init__(self, revised_prompt: str | None = None) -> None:
        self.revised_prompt = revised_prompt
        self.prompt: str | None = None
        self.options: dict[str, Any] | None = None
        self.input_images: tuple[Any, ...] = ()

    async def generate(
        self,
        prompt: str,
        *,
        options: dict[str, Any],
        input_images: tuple[Any, ...] = (),
        wire: str | None = None,
    ) -> ImageGenerationResult:
        self.prompt = prompt
        self.options = options
        self.input_images = input_images
        return ImageGenerationResult(
            images=(
                GeneratedImage(b"x", "image/png", revised_prompt=self.revised_prompt),
                GeneratedImage(b"y", "image/webp", 1, "a different second image"),
            ),
            model="m",
        )


class _RoutingModelTasks:
    def __init__(
        self,
        model: Any,
        binding_options: dict[str, Any] | None = None,
        wire: ImageWire = "openrouter",
    ) -> None:
        self._model = model
        self._binding_options = binding_options or {}
        self._wire = wire

    def binding_for(self, task_type: str) -> object:
        return SimpleNamespace(
            task_type=task_type,
            target="openrouter/foo/bar::api-key",
            options={},
        )

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: object) -> dict[str, Any]:
        return dict(self._binding_options)

    def model_for_target(self, _target_ref: object) -> Any:
        return self._model

    def image_profile(self, _target_ref: object) -> Any:
        return build_image_profile(self._model, self._wire)


_GPT_IMAGE_PARAMETERS = {
    "size": {"type": "string"},
    "response_format": {"type": "enum", "values": ["url", "b64_json"]},
}


@pytest.mark.parametrize(
    ("wire", "parameters", "binding_options", "call_options", "wire_options"),
    [
        pytest.param(
            "openrouter",
            {"aspect_ratio": {"type": "enum", "values": ("1:1", "16:9")}},
            {"aspect_ratio": "1:1"},
            {"aspect_ratio": "16:9"},
            {"aspect_ratio": "16:9"},
            id="call-choice-overrides-settings",
        ),
        # The profile translates the choice, and vBot always asks for Base64 images.
        pytest.param(
            "openai_images",
            _GPT_IMAGE_PARAMETERS,
            {"size": "1024x1024", "response_format": "url"},
            {"aspect_ratio": "16:9"},
            {"size": "1280x720", "response_format": "b64_json"},
            id="translated-choice-and-fixed-option",
        ),
        pytest.param(
            "openrouter",
            {},
            {"size": "1024x1024"},
            None,
            {"size": "1024x1024"},
            id="no-call-options-reproduce-binding",
        ),
    ],
)
@pytest.mark.asyncio
async def test_generate_applies_call_choices_over_settings(
    wire: ImageWire,
    parameters: dict[str, Any],
    binding_options: dict[str, Any],
    call_options: dict[str, Any] | None,
    wire_options: dict[str, Any],
) -> None:
    model_tasks = _RoutingModelTasks(_image_model(parameters), binding_options, wire)
    service = ImageService(model_tasks, cast(Any, object()))
    client = _RecordingImageClient()

    with patch(
        "core.model_tasks.image_providers.ProviderImageClient.from_runtime", return_value=client
    ):
        await service.generate("a cat", call_options=call_options)

    assert (client.options, client.prompt) == (wire_options, "a cat")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [False, True], ids=["aspect-ratio", "source-image"])
async def test_generation_probes_a_cooling_route_when_the_ready_fallback_cannot_do_the_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: bool
) -> None:
    now = 0
    monkeypatch.setattr(task_execution, "_clock", lambda: now)
    primary = _RoutingModelTasks(
        _image_model({"aspect_ratio": {"type": "enum", "values": ("1:1", "16:9")}})
    )
    limited = _image_model({})
    limited.capabilities.input_modalities = ("text",)
    binding = TaskModelBinding(
        TASK_IMAGE_GENERATION,
        "openrouter/alpha::api-key",
        fallbacks=(TaskModelBinding(TASK_IMAGE_GENERATION, "openrouter/beta::api-key"),),
    )
    monkeypatch.setattr(primary, "binding_for", lambda _: binding)
    profile = primary.image_profile
    monkeypatch.setattr(
        primary,
        "image_profile",
        lambda ref: (
            profile(ref) if ref.model_id == "alpha" else build_image_profile(limited, "openrouter")
        ),
    )
    service = ImageService(primary, cast(Any, object()))
    client = _RecordingImageClient()
    generate = client.generate
    calls = []

    async def respond(prompt: str, **kwargs: Any) -> ImageGenerationResult:
        calls.append(prompt)
        if len(calls) == 1:
            error = ProviderRateLimitError("busy")
            error.retry_after = 60
            raise error
        return await generate(prompt, **kwargs)

    monkeypatch.setattr(client, "generate", respond)
    path = tmp_path / "photo.png"
    path.write_bytes(PNG)
    request: dict[str, Any] = (
        {"source_paths": [path]} if source else {"call_options": {"aspect_ratio": "16:9"}}
    )
    with patch(
        "core.model_tasks.image_providers.ProviderImageClient.from_runtime", return_value=client
    ):
        with pytest.raises(ImageExecutionError) as failed:
            await service.generate("initial", **request)
        assert failed.value.attempts_made == 1
        now = 1
        with pytest.raises(ImageExecutionError) as blocked:
            await service.generate("blocked", **request)
        assert blocked.value.attempts_made == 0
        assert isinstance(blocked.value.__cause__, ProviderRateLimitError)
        assert blocked.value.__cause__.retry_after == 59
        await service.generate("simple")
        now = 60
        await service.generate("probe", **request)
    assert calls == ["initial", "simple", "probe"]
    if source:
        assert client.input_images[0].data == PNG
    else:
        assert client.options == {"aspect_ratio": "16:9"}


@pytest.mark.asyncio
async def test_generate_refuses_a_choice_the_model_lacks_before_any_request() -> None:
    model = _image_model({"aspect_ratio": {"type": "enum", "values": ("1:1", "16:9")}})
    service = ImageService(_RoutingModelTasks(model), cast(Any, object()))

    with (
        patch("core.model_tasks.image_providers.ProviderImageClient.from_runtime") as client,
        pytest.raises(ImageOptionError, match="Pass one of 1:1, 16:9"),
    ):
        await service.generate("a cat", call_options={"aspect_ratio": "21:9"})

    client.assert_not_called()


@pytest.mark.parametrize(
    ("revised_prompt", "reported"),
    [
        pytest.param("A cat  ", None, id="same-as-prompt"),
        pytest.param("an original tabby cat", "an original tabby cat", id="rewritten"),
    ],
)
@pytest.mark.asyncio
async def test_generate_reports_only_a_revision_that_changes_the_prompt(
    revised_prompt: str, reported: str | None
) -> None:
    service = ImageService(_RoutingModelTasks(_image_model({})), cast(Any, object()))
    client = _RecordingImageClient(revised_prompt)

    with patch(
        "core.model_tasks.image_providers.ProviderImageClient.from_runtime", return_value=client
    ):
        result = await service.generate("a cat")

    assert result.images[0].revised_prompt == reported
    assert result.images[1].revised_prompt == "a different second image"


@pytest.mark.asyncio
async def test_generate_loads_any_reachable_local_source_image(tmp_path: Path) -> None:
    source_dir = tmp_path / "outside-workspace"
    source_dir.mkdir()
    source = source_dir / "photo.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\nsource-bytes")
    model_tasks = _RoutingModelTasks(_image_model({}))
    service = ImageService(model_tasks, cast(Any, object()))
    client = _RecordingImageClient()

    with patch(
        "core.model_tasks.image_providers.ProviderImageClient.from_runtime", return_value=client
    ):
        await service.generate("make it rainy", source_paths=[source])

    assert len(client.input_images) == 1
    image = client.input_images[0]
    assert image.filename == "photo.png"
    assert image.media_type == "image/png"
    assert image.data == b"\x89PNG\r\n\x1a\nsource-bytes"


@pytest.mark.asyncio
async def test_generate_gives_extensionless_source_a_provider_filename(tmp_path: Path) -> None:
    source = tmp_path / "attachment-blob"
    source.write_bytes(b"\xff\xd8\xffsource-bytes")
    model_tasks = _RoutingModelTasks(_image_model({}))
    service = ImageService(model_tasks, cast(Any, object()))
    client = _RecordingImageClient()

    with patch(
        "core.model_tasks.image_providers.ProviderImageClient.from_runtime", return_value=client
    ):
        await service.generate("make it rainy", source_paths=[source])

    assert client.input_images[0].filename == "attachment-blob.jpg"
    assert client.input_images[0].media_type == "image/jpeg"


@pytest.mark.asyncio
async def test_generate_rejects_source_image_for_text_only_model(tmp_path: Path) -> None:
    source = tmp_path / "photo.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\nsource")
    model = _image_model({})
    model.capabilities.input_modalities = ("text",)
    service = ImageService(_RoutingModelTasks(model), cast(Any, object()))

    with pytest.raises(ImageUnsupportedTargetError):
        await service.generate("make it rainy", source_paths=[source])


@pytest.mark.asyncio
async def test_generate_rejects_more_source_images_than_the_model_takes(tmp_path: Path) -> None:
    source = tmp_path / "photo.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\nsource")
    model = _image_model({"input_references": {"type": "range", "max": 2}})
    service = ImageService(_RoutingModelTasks(model), cast(Any, object()))

    with pytest.raises(ImageTooLargeError, match="at most 2 source images, but received 3"):
        await service.generate("make it rainy", source_paths=[source] * 3)


@pytest.mark.asyncio
async def test_generate_rejects_missing_or_non_image_source(tmp_path: Path) -> None:
    model_tasks = _RoutingModelTasks(_image_model({}))
    service = ImageService(model_tasks, cast(Any, object()))

    with pytest.raises(ImageInputError):
        await service.generate("make it rainy", source_paths=[tmp_path / "missing.png"])

    text_file = tmp_path / "notes.txt"
    text_file.write_text("not an image", encoding="utf-8")
    with pytest.raises(ImageInputError):
        await service.generate("make it rainy", source_paths=[text_file])


class _LocalModelTasks:
    def binding_for(self, task_type: str) -> object:
        return SimpleNamespace(task_type=task_type, target="local/sd", options={})

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: object) -> dict[str, object]:
        return {}


class _ProviderModelTasks:
    def __init__(
        self,
        *,
        target: str = "openrouter/openai/gpt-image-1::api-key",
    ) -> None:
        self._target = target

    def binding_for(self, task_type: str) -> object:
        return SimpleNamespace(
            task_type=task_type,
            target=self._target,
            options={},
        )

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: object) -> dict[str, object]:
        return {}

    def image_profile(self, _target_ref: object) -> Any:
        return build_image_profile(None, "openrouter")


class _FailingProviderImageClient:
    def __init__(self, exception: Exception) -> None:
        self._exception = exception

    async def generate(self, *_args: object, **_kwargs: object) -> object:
        raise self._exception
