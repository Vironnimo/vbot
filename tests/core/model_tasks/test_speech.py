"""Tests for the provider-neutral speech service."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import logging
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

from core.debug import SpeechDebugStore
from core.model_tasks import (
    LocalSpeechExecutor,
    SpeechArtifactNotFoundError,
    SpeechConfigurationError,
    SpeechExecutionError,
    SpeechOutcomeUnknownError,
    SpeechService,
    SpeechSynthesisResult,
    SpeechTranscriptionResult,
    TaskModelError,
)
from core.model_tasks.artifacts import OutputWriteError
from core.model_tasks.constants import TASK_SPEECH_TO_TEXT, TASK_TEXT_TO_SPEECH
from core.model_tasks.speech_input import (
    PreparedTranscriptionAudio,
    SpeechInputError,
    TranscriptionInputPolicy,
)
from core.model_tasks.speech_local import LocalSpeechExecutionError
from core.model_tasks.speech_types import SpeechAudioCallback, SpeechAudioChunk, SpeechBusyError
from core.providers.errors import ProviderError, ProviderOutcomeUnknownError
from core.storage.layout import DataDirectoryLayout
from core.utils.errors import ConfigError
from tests.core.model_tasks.model_tasks_test_support import configured_task_target


@pytest.mark.asyncio
async def test_transcribe_without_configured_binding_is_logged_expected_error(
    tmp_path: Path,
    caplog: Any,
) -> None:
    service = SpeechService(_MissingModelTasks(), cast(Any, object()), tmp_path)

    with (
        caplog.at_level(logging.WARNING, logger="vbot.speech"),
        pytest.raises(SpeechConfigurationError),
    ):
        await service.transcribe(b"audio")

    assert caplog.records


@pytest.mark.asyncio
async def test_synthesize_artifact_persists_metadata(tmp_path: Path) -> None:
    service = SpeechService(
        _TtsModelTasks(), cast(Any, object()), tmp_path, local_executor=_LocalTts()
    )
    chunks = []

    async def on_audio(chunk: SpeechAudioChunk) -> None:
        chunks.append(chunk)
        assert not DataDirectoryLayout(tmp_path).speech.exists()

    artifact = await service.synthesize_artifact("hello", on_audio=on_audio)
    assert chunks == [SpeechAudioChunk(b"\0\0", 24000)]

    assert artifact.media_type == "audio/mpeg"
    assert artifact.size_bytes == 5
    assert artifact.file_path.parent == DataDirectoryLayout(tmp_path).speech
    assert artifact.file_path.read_bytes() == b"audio"
    assert artifact.file_path.suffix == ".mp3"
    read_artifact = service.get_artifact

    def read_on_worker(artifact_id: str) -> Any:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return read_artifact(artifact_id)

    with patch.object(service, "get_artifact", side_effect=read_on_worker):
        loaded = await service.get_artifact_async(artifact.id)
    assert loaded.to_dict()["url"] == f"/api/speech/artifacts/{artifact.id}"
    with pytest.raises(SpeechArtifactNotFoundError):
        service.get_artifact("aud_missing")
    artifact.file_path.unlink()
    with pytest.raises(SpeechArtifactNotFoundError):
        service.get_artifact(artifact.id)
    with (
        patch.object(service._artifacts, "write", side_effect=OSError(errno.ENOSPC, "")),
        pytest.raises(OutputWriteError) as saving,
    ):
        await service.synthesize_artifact("hello")
    assert saving.value.directory == DataDirectoryLayout(tmp_path).speech
    assert saving.value.reason == "the disk is full"


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["audio/x-wav", "Audio/WAVE"])
@respx.mock
async def test_wav_response_overrides_requested_pcm_for_playback_and_storage(tmp_path, media_type):
    from core.model_tasks import TaskModelBinding
    from tests.core.model_tasks.test_speech_providers import OPENROUTER_BASE, _client
    from tests.core.model_tasks.test_task_execution import _StubModelTasks

    binding = TaskModelBinding(
        TASK_TEXT_TO_SPEECH, "openrouter/test::api-key", {"response_format": "pcm"}
    )
    service = SpeechService(_StubModelTasks(binding), cast(Any, object()), tmp_path)
    respx.post(f"{OPENROUTER_BASE}/audio/speech").respond(
        200, content=_wav_audio_bytes(), headers={"content-type": f"{media_type};rate=48000"}
    )
    heard = bytearray()

    async def listen(chunk: SpeechAudioChunk) -> None:
        heard.extend(chunk.audio)

    try:
        with patch(
            "core.model_tasks.speech.prepare_task_client",
            return_value=_client("openrouter", "test"),
        ):
            recording = await service.synthesize_artifact("hello", on_audio=listen)
        assert recording.file_path.suffix == ".wav"
        assert heard == bytes(4800 * 2)
        with wave.open(str(recording.file_path), "rb") as saved:
            assert saved.readframes(saved.getnframes()) == heard
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_cancelled_artifact_publication_finishes_without_blocking_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SpeechService(
        _TtsModelTasks(), cast(Any, object()), tmp_path, local_executor=_LocalTts()
    )
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    published = []
    write = service._artifacts.write

    def publish(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        result = write(*args, **kwargs)
        published.append(result.id)
        return result

    monkeypatch.setattr(service._artifacts, "write", publish)
    task = asyncio.create_task(service.synthesize_artifact("hello"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert service.get_artifact(published[0]).file_path.read_bytes() == b"audio"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await service.aclose()


class _MissingModelTasks:
    def binding_for(self, _task_type: str) -> object:
        raise TaskModelError("No task model configured")


@pytest.mark.asyncio
async def test_local_inference_failure_is_execution_error(tmp_path: Path) -> None:
    executor = LocalSpeechExecutor(engines=[])
    executor.transcribe = AsyncMock(side_effect=LocalSpeechExecutionError("GPU unavailable"))  # type: ignore[method-assign]
    service = SpeechService(
        _TtsModelTasks(), cast(Any, object()), tmp_path, local_executor=executor
    )
    try:
        with pytest.raises(SpeechExecutionError, match="GPU unavailable"):
            await service.transcribe(_wav_audio_bytes())
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_local_transcription_receives_original_input_without_reading_conversion_profile(
    tmp_path: Path,
) -> None:
    executor = LocalSpeechExecutor(engines=[])
    executor.transcribe = AsyncMock(return_value=SpeechTranscriptionResult(text="hello"))  # type: ignore[method-assign]
    profile = MagicMock(side_effect=AssertionError("Local STT must not read the upload profile"))
    diagnostics = SpeechDebugStore(tmp_path, lambda: {"enabled": True})
    service = SpeechService(
        _SttModelTasks("local/parakeet", {"language": "de"}),
        cast(Any, object()),
        tmp_path,
        local_executor=executor,
        transcription_audio_getter=profile,
        debug_recordings=diagnostics,
    )
    audio = _webm_audio_bytes()
    try:
        result = await service.transcribe(
            audio, filename="browser.webm", media_type="audio/webm;codecs=opus"
        )
        assert result.text == "hello"
        executor.transcribe.assert_awaited_once_with(
            "parakeet",
            audio,
            filename="browser.webm",
            media_type="audio/webm;codecs=opus",
            options={"language": "de"},
            progress=None,
        )
        profile.assert_not_called()
        record = (await diagnostics.list_async()).recordings[0]
        assert record["text"] == "hello"
        assert await diagnostics.audio_async(record["recording_id"]) == (audio, "audio/webm")
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_transcription_admission_limits_active_requests_and_discards_cancelled_waiters(
    tmp_path: Path,
) -> None:
    entered: asyncio.Queue[bytes] = asyncio.Queue()
    release = asyncio.Event()

    async def transcribe(_local_id: str, audio: bytes, **_kwargs: Any) -> SpeechTranscriptionResult:
        entered.put_nowait(audio)
        await release.wait()
        return SpeechTranscriptionResult(text="hello")

    executor = LocalSpeechExecutor(engines=[])
    executor.transcribe = AsyncMock(side_effect=transcribe)  # type: ignore[method-assign]
    service = SpeechService(
        _SttModelTasks("local/parakeet", {}),
        cast(Any, object()),
        tmp_path,
        local_executor=executor,
    )
    tasks = [asyncio.create_task(service.transcribe(audio)) for audio in (b"first", b"second")]
    try:
        assert {
            await asyncio.wait_for(entered.get(), 1),
            await asyncio.wait_for(entered.get(), 1),
        } == {b"first", b"second"}
        waiter = asyncio.create_task(service.transcribe(b"cancelled"))
        queued = asyncio.create_task(service.transcribe(b"queued"))
        tasks.extend((waiter, queued))
        await asyncio.sleep(0)
        assert entered.empty()
        with pytest.raises(SpeechBusyError):
            await asyncio.wait_for(service.transcribe(b"rejected"), 1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        replacement = asyncio.create_task(service.transcribe(b"replacement"))
        tasks.append(replacement)
        await asyncio.sleep(0)
        assert not replacement.done()
        assert entered.empty()
        with pytest.raises(SpeechBusyError):
            await asyncio.wait_for(service.transcribe(b"still full"), 1)
        release.set()
        await asyncio.gather(*tasks[:2], queued, replacement)
        assert {
            await asyncio.wait_for(entered.get(), 1),
            await asyncio.wait_for(entered.get(), 1),
        } == {b"queued", b"replacement"}
        assert (await service.transcribe(b"later")).text == "hello"
        assert await asyncio.wait_for(entered.get(), 1) == b"later"
        assert executor.transcribe.await_count == 5
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["local/parakeet", "openrouter/whisper-large-v3::api-key"])
async def test_transcription_rejects_oversized_source_before_target_execution(
    tmp_path: Path, target: str
) -> None:
    executor = LocalSpeechExecutor(engines=[])
    executor.transcribe = AsyncMock()  # type: ignore[method-assign]
    service = SpeechService(
        _SttModelTasks(target, {}),
        cast(Any, object()),
        tmp_path,
        local_executor=executor,
        max_input_bytes=4,
    )
    try:
        with (
            patch("core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime") as factory,
            pytest.raises(SpeechInputError) as error,
        ):
            await service.transcribe(b"oversized")
        assert error.value.too_large
        executor.transcribe.assert_not_awaited()
        factory.assert_not_called()
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_cancelled_audio_preparation_joins_worker_without_sending_to_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = asyncio.Event()
    release, finished, cancellation_observed = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    loop = asyncio.get_running_loop()

    def prepare(
        audio: bytes,
        _settings: object,
        _policy: object,
        *,
        source_media_type: str,
        check_cancel: Any = None,
    ) -> PreparedTranscriptionAudio:
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(1)
            assert check_cancel is not None
            try:
                check_cancel()
            except BaseException:
                cancellation_observed.set()
                raise
            return PreparedTranscriptionAudio(audio, "recording.wav", "audio/wav")
        finally:
            finished.set()

    monkeypatch.setattr("core.model_tasks.speech.prepare_transcription_audio", prepare)
    client = _CapturingProviderSpeechClient()
    service = SpeechService(_ProviderSttModelTasks(), cast(Any, object()), tmp_path)
    task: asyncio.Task[SpeechTranscriptionResult] | None = None
    try:
        with patch(
            "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
            return_value=client,
        ):
            task = asyncio.create_task(service.transcribe(_wav_audio_bytes()))
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        assert finished.is_set()
        assert cancellation_observed.is_set()
        assert client.audio == b""
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await service.aclose()


@pytest.mark.asyncio
async def test_provider_transcription_preserves_independent_local_models(tmp_path: Path) -> None:
    executor = LocalSpeechExecutor(engines=[])
    executor.release_memory = AsyncMock()  # type: ignore[method-assign]
    service = SpeechService(
        _ProviderSttModelTasks(), cast(Any, object()), tmp_path, local_executor=executor
    )
    client = _CapturingProviderSpeechClient()
    try:
        with patch(
            "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
            return_value=client,
        ):
            assert (await service.transcribe(_wav_audio_bytes())).text == "hello"
        executor.release_memory.assert_not_awaited()
    finally:
        await service.aclose()


@pytest.mark.parametrize(
    ("target", "options", "task_type", "state", "preloads"),
    [
        (None, {}, TASK_SPEECH_TO_TEXT, "unavailable", False),
        (
            "openrouter/whisper-large-v3::api-key",
            {"preload": True},
            TASK_SPEECH_TO_TEXT,
            "not_local",
            False,
        ),
        ("local/parakeet", {}, TASK_SPEECH_TO_TEXT, "loading", False),
        ("local/parakeet", {"preload": True}, TASK_SPEECH_TO_TEXT, "loading", True),
        # A text-to-speech binding preloads too, but never prepares a transcription.
        ("local/chatterbox", {"preload": True}, TASK_TEXT_TO_SPEECH, "unavailable", True),
    ],
)
@pytest.mark.asyncio
async def test_preparation_and_preload_load_only_the_bound_local_engine(
    tmp_path: Path,
    target: str | None,
    options: dict[str, object],
    task_type: str,
    state: str,
    preloads: bool,
) -> None:
    executor = LocalSpeechExecutor(engines=[])
    executor.prepare = AsyncMock(return_value="loading")  # type: ignore[method-assign]
    executor.retain_transcription_model = MagicMock()  # type: ignore[method-assign]
    service = SpeechService(
        _SttModelTasks(target, options, task_type),
        cast(Any, object()),
        tmp_path,
        local_executor=executor,
    )
    try:
        assert await service.prepare_transcription() == state
        assert executor.prepare.call_count == (state == "loading")
        executor.prepare.reset_mock()
        service.preload_configured()
        await asyncio.gather(*service._preload_jobs)
        if preloads:
            executor.prepare.assert_called_once_with(
                cast(str, target).removeprefix("local/"), options
            )
        else:
            executor.prepare.assert_not_called()
        await service.transcription_binding_changed()
        executor.retain_transcription_model.assert_called_once_with(
            target.removeprefix("local/")
            if task_type == TASK_SPEECH_TO_TEXT and target and target.startswith("local/")
            else None
        )
    finally:
        executor.close()


@pytest.mark.asyncio
async def test_shutdown_drains_superseded_preload_checks_before_closing_engines(tmp_path):
    executor = LocalSpeechExecutor(engines=[])
    service = SpeechService(
        _SttModelTasks("local/first", {"preload": True}),
        cast(Any, object()),
        tmp_path,
        local_executor=executor,
    )
    started, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def prepare(*_args):
        nonlocal calls
        calls += 1
        first = calls == 1
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            if first:
                await release.wait()
                settled.set()
            else:
                release.set()

    async def close():
        assert settled.is_set()

    try:
        with patch.object(executor, "prepare", prepare), patch.object(executor, "aclose", close):
            for _ in range(2):
                started.clear()
                service.preload_configured([TASK_SPEECH_TO_TEXT])
                await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(service.aclose(), 2)
    finally:
        release.set()
        await service.aclose()


@pytest.mark.parametrize(
    ("backup_target", "state", "prepared"),
    [
        ("local/backup", "loading", ["missing", "backup"]),
        ("openrouter/backup::api-key", "not_local", ["missing"]),
    ],
)
@pytest.mark.asyncio
async def test_prepare_transcription_skips_an_unavailable_local_primary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backup_target: str,
    state: str,
    prepared: list[str],
) -> None:
    from core.model_tasks import TaskModelBinding

    backup = TaskModelBinding(TASK_SPEECH_TO_TEXT, backup_target)
    primary = TaskModelBinding(TASK_SPEECH_TO_TEXT, "local/missing", {}, (backup,))
    tasks = _SttModelTasks(primary.target, {})
    monkeypatch.setattr(tasks, "binding_for", lambda _: primary)
    executor = LocalSpeechExecutor(engines=[])
    prepare = AsyncMock(
        side_effect=lambda local_id, _: "unavailable" if local_id == "missing" else "loading"
    )
    monkeypatch.setattr(executor, "prepare", prepare)
    service = SpeechService(tasks, cast(Any, object()), tmp_path, local_executor=executor)
    try:
        assert await service.prepare_transcription() == state
        assert [invocation.args[0] for invocation in prepare.call_args_list] == prepared
        if backup_target.startswith("local/"):
            release, backup_loading = asyncio.Event(), asyncio.Event()

            async def preload(local_id: str, _: object) -> str:
                if local_id == "missing":
                    await release.wait()
                else:
                    backup_loading.set()
                return "loading"

            prepare.side_effect = preload
            monkeypatch.setattr(tasks, "options_with_defaults", lambda _: {"preload": True})
            service.preload_configured([TASK_SPEECH_TO_TEXT])
            try:
                await asyncio.wait_for(backup_loading.wait(), 2)
            finally:
                release.set()
                await asyncio.gather(*service._preload_jobs)
    finally:
        service.close()


class _SttModelTasks:
    def __init__(
        self,
        target: str | None,
        options: dict[str, object],
        bound_task: str = TASK_SPEECH_TO_TEXT,
    ) -> None:
        self._target = target
        self._options = options
        self._bound_task = bound_task

    def binding_for(self, task_type: str) -> object:
        if self._target is None or task_type != self._bound_task:
            raise TaskModelError("No task model configured")
        return SimpleNamespace(task_type=task_type, target=self._target, options=self._options)

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: object) -> dict[str, object]:
        return dict(self._options)


class _TtsModelTasks:
    def binding_for(self, task_type: str) -> object:
        return SimpleNamespace(task_type=task_type, target="local/piper", options={})

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: object) -> dict[str, object]:
        return {}


class _LocalTts(LocalSpeechExecutor):
    @override
    async def synthesize(
        self,
        _local_id: str,
        _text: str,
        *,
        options: dict[str, object],
        progress: Any = None,
        on_audio: SpeechAudioCallback | None = None,
    ) -> SpeechSynthesisResult:
        if on_audio is not None:
            await on_audio(SpeechAudioChunk(b"\0\0", 24000))
        return SpeechSynthesisResult(audio=b"audio", media_type="audio/mpeg", format="mp3")


class _ProviderSttModelTasks:
    def binding_for(self, task_type: str) -> object:
        return SimpleNamespace(
            task_type=task_type,
            target="openrouter/whisper-large-v3::api-key",
            options={},
        )

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: object) -> dict[str, object]:
        return {}


class _ProviderTtsModelTasks:
    def binding_for(self, task_type: str) -> object:
        return SimpleNamespace(
            task_type=task_type,
            target="openrouter/openai/gpt-4o-mini-tts::api-key",
            options={},
        )

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: object) -> dict[str, object]:
        return {}


class _FailingProviderSpeechClient:
    def __init__(self, exception: Exception) -> None:
        self._exception = exception

    def transcription_input_policy(self) -> TranscriptionInputPolicy:
        return TranscriptionInputPolicy(accepted_formats=frozenset({"wav"}))

    async def transcribe(self, *_args: object, **_kwargs: object) -> object:
        raise self._exception

    async def synthesize(self, *_args: object, **_kwargs: object) -> object:
        raise self._exception


class _CapturingProviderSpeechClient:
    def __init__(
        self,
        accepted_formats: frozenset[str] = frozenset({"wav", "flac"}),
        *,
        max_audio_bytes: int = 25_000_000,
        prefer_flac: bool = False,
    ) -> None:
        self._policy = TranscriptionInputPolicy(
            accepted_formats=accepted_formats,
            max_audio_bytes=max_audio_bytes,
            prefer_flac=prefer_flac,
        )
        self.audio = b""
        self.filename = ""
        self.media_type = ""

    def transcription_input_policy(self) -> TranscriptionInputPolicy:
        return self._policy

    async def transcribe(
        self,
        audio: bytes,
        *,
        filename: str,
        media_type: str,
        options: dict[str, object],
    ) -> SpeechTranscriptionResult:
        self.audio = audio
        self.filename = filename
        self.media_type = media_type
        return SpeechTranscriptionResult(text="hello")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "configured_format", "rate", "output_format"),
    [
        ("compatibility", "wav", 16_000, "flac"),
        ("custom", "wav", 24_000, "wav"),
        ("custom", "flac", 24_000, "flac"),
    ],
)
async def test_transcribe_normalizes_unsupported_provider_audio_to_configured_profile(
    tmp_path: Path,
    profile: str,
    configured_format: str,
    rate: int,
    output_format: str,
) -> None:
    import av

    def settings() -> dict[str, Any]:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return {
            "transcription_audio": {
                "profile": profile,
                "format": configured_format,
                "sample_rate_hz": rate,
            }
        }

    client = _CapturingProviderSpeechClient(prefer_flac=True)
    service = SpeechService(
        _ProviderSttModelTasks(),
        cast(Any, object()),
        tmp_path,
        transcription_audio_getter=settings,
    )

    try:
        with patch(
            "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
            return_value=client,
        ):
            result = await service.transcribe(
                _webm_audio_bytes(),
                filename="browser.webm",
                media_type="audio/webm",
            )
    finally:
        await service.aclose()

    assert result.text == "hello"
    assert client.filename == f"recording.{output_format}"
    assert client.media_type == f"audio/{output_format}"
    container = av.open(io.BytesIO(client.audio), mode="r")
    try:
        stream = container.streams.audio[0]
        assert stream.codec_context.name == ("flac" if output_format == "flac" else "pcm_s16le")
        assert stream.sample_rate == rate
        assert stream.channels == 1
    finally:
        container.close()


@pytest.mark.asyncio
async def test_transcribe_preserves_accepted_compressed_audio_and_detects_its_format(
    tmp_path: Path,
) -> None:
    client = _CapturingProviderSpeechClient(frozenset({"webm", "wav"}))
    service = SpeechService(_ProviderSttModelTasks(), cast(Any, object()), tmp_path)
    audio = _webm_audio_bytes()
    try:
        with patch(
            "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
            return_value=client,
        ):
            result = await service.transcribe(
                audio, filename="misleading.wav", media_type="audio/wav"
            )
        assert result.text == "hello"
        assert client.audio == audio
        assert client.filename == "recording.webm"
        assert client.media_type == "audio/webm"
    finally:
        await service.aclose()


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("rejection", [400, 415, 422])
async def test_transcription_learns_confirmed_formats_per_target_and_probes_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejection: int
) -> None:
    from core.model_tasks import TaskModelBinding
    from core.providers.http import ProviderHTTPTransports
    from tests.core.model_tasks.test_speech_providers import OPENROUTER_BASE, _client
    from tests.core.model_tasks.test_task_execution import _StubModelTasks

    now = [100.0]
    monkeypatch.setattr("core.model_tasks.speech.monotonic", lambda: now[0])
    target = "openrouter/first::api-key"
    bindings = _StubModelTasks(TaskModelBinding(TASK_SPEECH_TO_TEXT, target))
    client = _client("openrouter", "first")
    service = SpeechService(bindings, cast(Any, object()), tmp_path)
    formats = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)["input_audio"]
        formats.append(sent["format"])
        if sent["format"] != "wav":
            return httpx.Response(
                rejection, json={"error": {"message": "Unsupported input audio format"}}
            )
        import base64

        assert base64.b64decode(sent["data"]).startswith(b"RIFF")
        return httpx.Response(200, json={"text": "recovered"})

    respx.post(f"{OPENROUTER_BASE}/audio/transcriptions").mock(side_effect=respond)
    audio = _webm_audio_bytes()
    try:
        with patch(
            "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
            return_value=client,
        ):
            assert (await service.transcribe(audio)).text == "recovered"
            assert (await service.transcribe(audio)).text == "recovered"
            assert formats == ["webm", "flac", "wav", "wav"]
            # The same binding now selects a different default Account.
            transports = ProviderHTTPTransports()
            monkeypatch.setattr(
                type(client),
                "request_route",
                property(
                    lambda _: (
                        OPENROUTER_BASE,
                        "first",
                        transports.scope("openrouter", "api-key", "second"),
                    )
                ),
            )
            await service.transcribe(audio)
            assert formats[-3:] == ["webm", "flac", "wav"]
            bindings._binding = TaskModelBinding(TASK_SPEECH_TO_TEXT, "openrouter/other::api-key")
            await service.transcribe(audio)
            assert formats[-3:] == ["webm", "flac", "wav"]
            bindings._binding = TaskModelBinding(TASK_SPEECH_TO_TEXT, target)
            now[0] += 3601
            await service.transcribe(audio)
            assert formats[-3:] == ["webm", "flac", "wav"]
    finally:
        await service.aclose()


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("failure", ["response_format", "language", "other_container", "ambiguous"])
async def test_unrelated_and_ambiguous_stt_failures_do_not_reencode_or_fail_over(
    tmp_path: Path, failure: str
) -> None:
    from core.model_tasks import TaskModelBinding
    from tests.core.model_tasks.test_speech_providers import OPENROUTER_BASE, _client
    from tests.core.model_tasks.test_task_execution import _StubModelTasks

    targets = _StubModelTasks(
        TaskModelBinding(
            TASK_SPEECH_TO_TEXT,
            "openrouter/first::api-key",
            fallbacks=(TaskModelBinding(TASK_SPEECH_TO_TEXT, "openrouter/second::api-key"),),
        )
    )
    service = SpeechService(targets, cast(Any, object()), tmp_path)
    client = _client("openrouter", "first")
    route = respx.post(f"{OPENROUTER_BASE}/audio/transcriptions")
    if failure == "ambiguous":
        route.mock(side_effect=httpx.ReadError("response lost"))
    elif failure == "other_container":
        route.respond(400, json={"error": {"message": "Unsupported audio format: WMA"}})
    else:
        route.respond(422, json={"error": {"message": f"Invalid {failure} for webm audio"}})
    try:
        with (
            patch(
                "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
                return_value=client,
            ),
            pytest.raises(
                SpeechOutcomeUnknownError if failure == "ambiguous" else SpeechExecutionError
            ),
        ):
            await service.transcribe(_webm_audio_bytes())
        assert route.call_count == 1
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["undecodable", "converted-limit", "empty-after-resampling"])
async def test_provider_input_rejection_remains_an_input_error_without_sending(
    tmp_path: Path, case: str
) -> None:
    client = _CapturingProviderSpeechClient(frozenset({"wav"}), max_audio_bytes=1024)
    if case == "empty-after-resampling":
        client = _CapturingProviderSpeechClient(frozenset({"flac"}), prefer_flac=True)
        audio = _wav_audio_bytes(samples=16)
    else:
        audio = _webm_audio_bytes() if case == "converted-limit" else b"not an audio recording"
    service = SpeechService(_ProviderSttModelTasks(), cast(Any, object()), tmp_path)
    try:
        with (
            patch(
                "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
                return_value=client,
            ),
            pytest.raises(SpeechInputError) as error,
        ):
            await service.transcribe(audio)
        assert error.value.too_large is (case == "converted-limit")
        assert client.audio == b""
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["transcribe", "synthesize"])
@pytest.mark.parametrize("preparation_failure", [False, True])
async def test_speech_logs_provider_error_at_warning_without_traceback(
    tmp_path: Path,
    caplog: Any,
    operation: str,
    preparation_failure: bool,
) -> None:
    """Provider preparation and execution failures share the Speech error boundary."""

    model_tasks = (
        _ProviderSttModelTasks() if operation == "transcribe" else _ProviderTtsModelTasks()
    )
    service = SpeechService(model_tasks, cast(Any, object()), tmp_path)
    provider_error = ProviderError("rate limited", retryable=True)
    provider_error.attempts_made = 3
    failing_client = _FailingProviderSpeechClient(provider_error)
    failure = "Account removed" if preparation_failure else "rate limited"

    try:
        with (
            patch(
                "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
                return_value=failing_client,
                side_effect=ConfigError(failure) if preparation_failure else None,
            ),
            caplog.at_level(logging.WARNING, logger="vbot.speech"),
            pytest.raises(SpeechExecutionError, match=failure) as caught,
        ):
            if operation == "transcribe":
                await service.transcribe(_wav_audio_bytes())
            else:
                await service.synthesize("hello")
        if operation == "synthesize" and not preparation_failure:
            assert caught.value.retryable and caught.value.attempts_made == 3
    finally:
        await service.aclose()

    relevant = [
        r for r in caplog.records if "Speech " in r.getMessage() and " failed" in r.getMessage()
    ]
    assert relevant, "expected a log record for the failed Speech request"
    assert all(r.levelno == logging.WARNING for r in relevant)
    assert all(r.exc_info is None for r in relevant)


@pytest.mark.asyncio
async def test_shutdown_blocks_new_synthesis_and_stops_pending_provider_submission(tmp_path):
    service = SpeechService(_ProviderTtsModelTasks(), cast(Any, object()), tmp_path)
    client = AsyncMock()

    async def prepare(*_args, **_kwargs):
        await service.aclose()
        return client

    with patch("core.model_tasks.speech.prepare_task_client", side_effect=prepare) as prepared:
        for _ in range(2):
            with pytest.raises(SpeechConfigurationError):
                await service.synthesize("hello")
    prepared.assert_awaited_once()
    client.synthesize.assert_not_awaited()


@pytest.mark.asyncio
async def test_synthesize_preserves_unknown_provider_outcome(
    tmp_path: Path,
    caplog: Any,
) -> None:
    service = SpeechService(_ProviderTtsModelTasks(), cast(Any, object()), tmp_path)
    failing_client = _FailingProviderSpeechClient(
        ProviderOutcomeUnknownError("request may have completed", operation_key="speech-op")
    )

    with (
        patch(
            "core.model_tasks.speech_providers.ProviderSpeechClient.from_runtime",
            return_value=failing_client,
        ),
        caplog.at_level(logging.WARNING, logger="vbot.speech"),
        pytest.raises(SpeechOutcomeUnknownError) as exc_info,
    ):
        await service.synthesize("hello")

    assert exc_info.value.code == "provider_outcome_unknown"
    assert exc_info.value.operation_key == "speech-op"
    assert caplog.records


def _wav_audio_bytes(*, samples: int = 4_800) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(48_000)
        wav_file.writeframes(b"\x00\x00" * samples)
    return output.getvalue()


def _webm_audio_bytes() -> bytes:
    import av

    source = av.open(io.BytesIO(_wav_audio_bytes()), mode="r")
    output = io.BytesIO()
    target = av.open(output, mode="w", format="webm")
    try:
        stream = target.add_stream("libopus", rate=48_000)
        stream.layout = "mono"
        for frame in source.decode(audio=0):
            for packet in stream.encode(frame):
                target.mux(packet)
        for packet in stream.encode(None):
            target.mux(packet)
    finally:
        source.close()
        target.close()
    return output.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, True])
async def test_synthesis_falls_back_only_before_delivering_audio(tmp_path, delivered):
    from core.model_tasks import TaskModelBinding
    from tests.core.model_tasks.test_task_execution import _StubModelTasks

    backup = TaskModelBinding(TASK_TEXT_TO_SPEECH, "local/backup", {"voice": "backup"})
    primary = TaskModelBinding(
        TASK_TEXT_TO_SPEECH, "local/primary", {"voice": "primary"}, (backup,)
    )
    executor = LocalSpeechExecutor(engines=[])
    calls, chunks = [], []
    # Enough PCM to start playback before the first engine fails.
    lead_in = bytes(24_000)

    async def synthesize(local_id, text, *, options, progress=None, on_audio=None):
        calls.append((local_id, options["voice"]))
        if local_id == "primary":
            if delivered:
                await on_audio(SpeechAudioChunk(lead_in, 24000))
            raise LocalSpeechExecutionError("engine failed")
        await on_audio(SpeechAudioChunk(b"\1\0", 24000))
        return SpeechSynthesisResult(b"audio", "audio/wav", "wav")

    executor.synthesize = synthesize

    async def on_audio(chunk):
        chunks.append(chunk.audio)

    service = SpeechService(
        _StubModelTasks(primary), cast(Any, None), tmp_path, local_executor=executor
    )
    try:
        if delivered:
            with pytest.raises(SpeechExecutionError):
                await service.synthesize("hello", on_audio=on_audio)
            assert calls == [("primary", "primary")]
            assert chunks and not any(b"".join(chunks))
        else:
            assert (await service.synthesize("hello", on_audio=on_audio)).audio == b"audio"
            assert calls == [("primary", "primary"), ("backup", "backup")]
            assert chunks == [b"\1\0"]
    finally:
        await service.aclose()
