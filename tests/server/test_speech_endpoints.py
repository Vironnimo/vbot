"""Speech HTTP endpoints: JSON and progress-stream answers, body guards and live phases."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import threading
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override

import httpx
import pytest
import respx
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from starlette.requests import ClientDisconnect  # type: ignore[import-not-found]

import server._media_transfers as media_transfers
import server._speech_routes as speech_routes
from core.debug import SpeechDebugStore
from core.model_tasks import (
    SpeechArtifactNotFoundError,
    SpeechConfigurationError,
    SpeechError,
    SpeechExecutionError,
    SpeechService,
    SpeechSynthesisResult,
    SpeechTranscriptionResult,
    SpeechUnsupportedTargetError,
    TaskModelBinding,
)
from core.model_tasks.speech_input import SpeechInputError
from core.model_tasks.speech_playback import PLAYBACK_MEDIA_TYPE, SpeechPlaybackStore
from core.model_tasks.speech_types import SpeechAudioChunk, SpeechBusyError
from core.providers.task_client import TaskClientRuntime
from desktop.speech.capture import encode_wav
from desktop.speech.server_client import SpeechServerClient
from server._request_bodies import JSON_REQUEST_BODY_MAX_BYTES
from server._speech_routes import _stream_speech, _stream_synthesis
from server.app import create_app
from server.events import ServerEventBus
from tests.core.model_tasks.test_speech_providers import OPENAI_BASE, OPENROUTER_BASE
from tests.core.model_tasks.test_speech_providers import _client as speech_provider_client
from tests.core.model_tasks.test_task_execution import _StubModelTasks
from tests.desktop.speech.speech_test_support import uploaded_audio_part
from tests.server.app_test_support import ServerStubRuntime

_AUDIO_FILE = {"file": ("clip.webm", b"audio", "audio/webm")}
_NDJSON = {"Accept": "application/x-ndjson"}


@respx.mock
@pytest.mark.parametrize(
    ("provider_id", "convert_to", "upload_as", "reject", "formats"),
    [
        ("openrouter", "wav", "wav", None, ["wav"]),
        ("openrouter", "flac", "wav", None, ["flac"]),
        ("openrouter", "flac", "wav", "flac", ["flac", "wav"]),
        ("openrouter", "wav", "wav", "wav", ["wav", "flac"]),
        ("gateway", "flac", "wav", None, ["wav"]),
        ("openrouter", "wav", "flac", None, ["flac"]),
    ],
    ids=["custom-wav", "verified", "flac-retry", "wav-retry", "unverified", "direct-flac"],
)
def test_desktop_transcription_preserves_native_audio_across_the_provider_wire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_id: str,
    convert_to: str,
    upload_as: str,
    reject: str | None,
    formats: list[str],
) -> None:
    import soundfile

    runtime = ServerStubRuntime(tmp_path / "data", speech_upload_max_size_bytes=1_000_000)
    runtime.storage.update_settings_sections({"debug": {"enabled": True}})
    debug = SpeechDebugStore(runtime.storage.data_dir, runtime.storage.load_debug_settings)
    binding = TaskModelBinding("speech_to_text", f"{provider_id}/test-stt::api-key")
    service = SpeechService(
        _StubModelTasks(binding),
        cast(TaskClientRuntime, runtime),
        runtime.storage.data_dir,
        transcription_audio_getter=lambda: {
            "transcription_audio": {
                "profile": "custom",
                "format": convert_to,
                "sample_rate_hz": 16_000,
            }
        },
        debug_recordings=debug,
    )
    runtime.speech = service
    provider = speech_provider_client(provider_id, "test-stt")
    monkeypatch.setattr(type(provider), "from_runtime", lambda *_args, **_kwargs: provider)
    forwarded: list[tuple[str, bytes]] = []

    def provider_reply(request: httpx.Request) -> httpx.Response:
        if provider_id == "openrouter":
            payload = json.loads(request.content)["input_audio"]
            audio_format = payload["format"]
            audio = base64.b64decode(payload["data"])
        else:
            media_type, audio = uploaded_audio_part(request)
            audio_format = media_type.removeprefix("audio/")
        forwarded.append((audio_format, audio))
        if audio_format == reject:
            return httpx.Response(415, json={"error": {"message": "Unsupported audio format"}})
        return httpx.Response(200, json={"text": "hello"})

    endpoint = OPENROUTER_BASE if provider_id == "openrouter" else OPENAI_BASE
    respx.post(f"{endpoint}/audio/transcriptions").mock(side_effect=provider_reply)

    pcm = (struct.pack("<4h", -32768, 32767, 241, -132) + bytes(248)) * 750
    wav = encode_wav(pcm, 48_000)
    audio = wav
    if upload_as == "flac":
        buffer = io.BytesIO()
        with soundfile.SoundFile(buffer, "w", 48_000, 1, subtype="PCM_16", format="FLAC") as file:
            file.buffer_write(pcm, dtype="int16")
        audio = buffer.getvalue()

    with TestClient(create_app(runtime=runtime)) as server:
        uploads: list[bytes] = []

        def forward(request: httpx.Request) -> httpx.Response:
            media_type, uploaded = uploaded_audio_part(request)
            assert media_type == "audio/flac"
            uploads.append(uploaded)
            response = server.post(
                request.url.path,
                content=request.content,
                headers={"Content-Type": request.headers["content-type"]},
            )
            return httpx.Response(response.status_code, content=response.content)

        assert server.portal is not None
        try:
            with SpeechServerClient(
                "http://remote.test",
                cancel=threading.Event(),
                transport=httpx.MockTransport(forward),
            ) as desktop:
                transcript = desktop.transcribe(
                    audio, filename=f"command.{upload_as}", media_type=f"audio/{upload_as}"
                )
            assert transcript == "hello"
            (uploaded,) = uploads
            assert len(uploaded) < len(wav)
            assert [audio_format for audio_format, _ in forwarded] == formats
            for audio_format, provider_audio in forwarded:
                if audio_format == "flac":
                    assert provider_audio == uploaded
                with soundfile.SoundFile(io.BytesIO(provider_audio)) as recording:
                    assert (recording.samplerate, recording.channels) == (48_000, 1)
                    assert recording.buffer_read(recording.frames, dtype="int16") == pcm

            (capture,) = server.portal.call(debug.list_async).recordings
            response = server.get(f"/api/debug/speech/{capture['recording_id']}/audio")
            assert response.headers["content-type"] == "audio/flac"
            assert response.content == uploaded
        finally:
            server.portal.call(service.aclose)


def test_transcription_ticket_recovers_stream_result_without_another_inference(
    tmp_path: Path,
) -> None:
    speech = _Speech()
    url = "/api/media/transfers/transcription"
    with _client(tmp_path, speech) as client:
        headers = {"X-Vbot-Media-Transfer": client.post(url).json()["ticket"]}
        streamed = client.post(
            "/api/speech/transcribe", files=_AUDIO_FILE, headers={**headers, **_NDJSON}
        )
        replay = client.get(url, headers=headers)
        assert (
            client.post("/api/speech/transcribe", files=_AUDIO_FILE, headers=headers).status_code
            == 409
        )
    assert speech.transcribe_calls == 1
    events = [json.loads(line) for line in streamed.text.splitlines()]
    assert events[-1] == {"type": "result", "result": replay.json()}
    assert replay.json()["text"] == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["complete", "discard", "expire", "discard_connected"])
async def test_browser_can_resume_or_discard_transcription(
    tmp_path: Path, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    expiries: list[tuple[asyncio.TimerHandle, Callable[[], None]]] = []

    def capture_timer(
        delay: float, callback: Callable[..., Any], *args: Any, **kw: Any
    ) -> asyncio.TimerHandle:
        handle = call_later(delay, callback, *args, **kw)
        if delay == media_transfers._LIFETIME:
            expiries.append((handle, callback))
        return handle

    def elapse_idle_lifetime() -> None:
        assert expiries
        for handle, callback in expiries:
            if not handle.cancelled():
                handle.cancel()
                callback()

    monkeypatch.setattr(loop, "call_later", capture_timer)
    entered, finish, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class PendingSpeech(_Speech):
        @override
        async def transcribe(
            self, _audio: bytes, *, filename: str, media_type: str, progress: Any = None
        ) -> SpeechTranscriptionResult:
            self.transcribe_calls += 1
            entered.set()
            try:
                await finish.wait()
                return SpeechTranscriptionResult(text="recovered")
            except asyncio.CancelledError:
                if outcome == "discard_connected":
                    return SpeechTranscriptionResult(text="late result")
                raise
            finally:
                ended.set()

    speech = PendingSpeech()
    runtime = ServerStubRuntime(tmp_path / "data", speech=speech, speech_upload_max_size_bytes=1024)
    app = create_app(runtime=runtime)
    app.state.runtime = runtime
    app.state.event_bus = ServerEventBus()
    url = "/api/media/transfers/transcription"
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        reservation = await client.post(url)
        headers = {"X-Vbot-Media-Transfer": reservation.json()["ticket"]}
        request = asyncio.create_task(
            client.post("/api/speech/transcribe", files=_AUDIO_FILE, headers=headers)
        )
        try:
            async with asyncio.timeout(1):
                await entered.wait()
                elapse_idle_lifetime()
                assert not ended.is_set()
                if outcome == "discard_connected":
                    assert (await client.delete(url, headers=headers)).status_code == 204
                    assert (await request).status_code == 410
                    return
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                assert not ended.is_set()
                if outcome == "discard":
                    assert (await client.delete(url, headers=headers)).status_code == 204
                elif outcome == "expire":
                    elapse_idle_lifetime()
                else:
                    finish.set()
                await ended.wait()
                replay = await client.get(url, headers=headers)
                if outcome != "complete":
                    assert replay.status_code == 410
                else:
                    assert replay.json()["text"] == "recovered"
                    elapse_idle_lifetime()
                    assert (await client.get(url, headers=headers)).status_code == 410
                assert speech.transcribe_calls == 1
        finally:
            finish.set()
            await app.state.media_transfers.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["audio/wav", "audio/flac", "text/html"])
async def test_debug_speech_audio_is_exact_and_authorization_follows_the_live_switch(
    tmp_path: Path,
    media_type: str,
) -> None:
    runtime = ServerStubRuntime(tmp_path / "data", speech=_Speech())
    runtime.storage.update_settings_sections({"debug": {"enabled": True}})
    store = SpeechDebugStore(runtime.storage.data_dir, runtime.storage.load_debug_settings)
    audio = b"RIFF original upload sentinel"
    if media_type == "audio/flac":
        import soundfile

        output = io.BytesIO()
        with soundfile.SoundFile(output, "w", 48_000, 1, subtype="PCM_16", format="FLAC") as file:
            file.buffer_write(bytes(9600), dtype="int16")
        audio = output.getvalue()
    capture = store.begin(audio, media_type)
    assert capture is not None
    capture.finish("transcription sentinel", None)
    recording_id = (await store.list_async()).recordings[0]["recording_id"]
    url = f"/api/debug/speech/{recording_id}/audio"
    with TestClient(create_app(runtime=runtime)) as client:
        response = client.get(url)
        assert response.status_code == 200
        assert response.content == audio
        assert response.headers["content-type"] == (
            media_type if media_type.startswith("audio/") else "application/octet-stream"
        )
        if media_type == "audio/flac":
            with soundfile.SoundFile(io.BytesIO(response.content)) as file:
                assert file.samplerate == 48_000
                assert file.buffer_read(file.frames, dtype="int16") == bytes(9600)
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store"
        assert client.get("/api/debug/speech/invalid/audio").status_code == 400
        assert client.get("/api/debug/speech/stt_missing/audio").status_code == 404
        runtime.storage.update_settings_sections({"debug": {"enabled": False}})
        assert client.get(url).status_code == 403


@pytest.mark.parametrize(
    ("error", "status"),
    [
        pytest.param(None, 200, id="success"),
        pytest.param(SpeechConfigurationError("configuration sentinel"), 409, id="configuration"),
        pytest.param(SpeechUnsupportedTargetError("target sentinel"), 422, id="unsupported-target"),
        pytest.param(SpeechExecutionError("execution sentinel"), 502, id="execution"),
        pytest.param(SpeechBusyError("capacity sentinel"), 429, id="capacity"),
        pytest.param(SpeechInputError("invalid media sentinel"), 400, id="invalid-media"),
        pytest.param(
            SpeechInputError("input limit sentinel", too_large=True), 413, id="input-limit"
        ),
    ],
)
def test_transcribe_answers_json_or_one_terminal_progress_event(
    tmp_path: Path, error: SpeechError | None, status: int
) -> None:
    with _client(tmp_path, _FailingSpeech(error) if error is not None else _Speech()) as client:
        plain = client.post("/api/speech/transcribe", files=_AUDIO_FILE)
        streamed = client.post(
            "/api/speech/transcribe",
            headers=[
                ("Accept", "*/*;q=0.1"),
                ("Accept", 'Application/X-NDJSON; profile="speech;q=0"; q=0.8'),
            ],
            files=_AUDIO_FILE,
        )

    events = [json.loads(line) for line in streamed.text.splitlines()]
    assert streamed.headers["content-type"].startswith("application/x-ndjson")
    assert events[0]["type"] == "progress"
    assert len([event for event in events if event["type"] != "progress"]) == 1
    if error is not None:
        assert (plain.status_code, plain.json()["detail"]) == (status, str(error))
        assert events[-1] == {"type": "error", "detail": str(error), "status": status}
    else:
        assert (plain.status_code, plain.json()) == (200, {"text": "hello"})
        assert events[-1] == {"type": "result", "result": {"text": "hello"}}


def test_synthesize_answers_audio_or_a_progress_stream_with_the_artifact(tmp_path: Path) -> None:
    path = tmp_path / "sample.mp3"
    path.write_bytes(b"audio")

    class SavedSpeech(_Speech):
        @override
        async def get_artifact_async(self, artifact_id: str) -> Any:
            if artifact_id == "aud_test":
                return SimpleNamespace(file_path=path, filename=path.name, media_type="audio/mpeg")
            return await super().get_artifact_async(artifact_id)

    with _client(tmp_path, SavedSpeech()) as client:
        audio = client.post(
            "/api/speech/synthesize",
            json={"text": "hello"},
            headers={
                "Accept": "application/x-ndjson;q=0, application/x-ndjson-test, "
                'audio/*;profile="x,application/x-ndjson;q=1,other"'
            },
        )
        streamed = client.post("/api/speech/synthesize", json={"text": "hello"}, headers=_NDJSON)
        events = [json.loads(line) for line in streamed.text.splitlines()]
        playback_event = next(event for event in events if event["type"] == "playback")
        playback = client.get(playback_event["url"])
        suffix = client.get(events[-1]["result"]["url"], headers={"Range": "bytes=-100"})
        assert suffix.status_code == 206 and suffix.content == audio.content
        unavailable = client.get("/api/speech/playback/expired")
        missing_artifact = client.get("/api/speech/artifacts/aud_missing")
        assert missing_artifact.status_code == 404

    assert audio.headers["content-type"].startswith("audio/mpeg")
    assert audio.content == b"audio"
    assert streamed.headers["x-accel-buffering"] == "no"
    assert events[0]["type"] == "progress"
    assert events[-1] == {"type": "result", "result": {"url": "/api/speech/artifacts/aud_test"}}
    assert [event["type"] for event in events if event["type"] != "progress"] == [
        "playback",
        "result",
    ]
    assert playback.headers["content-type"] == PLAYBACK_MEDIA_TYPE
    assert playback.headers["cache-control"] == "no-store"
    assert playback.content == struct.pack("<II", 24_000, 2) + bytes(2) + bytes(8)
    assert unavailable.status_code == 410


def test_speech_endpoints_reject_bad_bodies_before_calling_speech(tmp_path: Path) -> None:
    speech = _Speech()
    json_type = {"content-type": "application/json"}

    with _client(tmp_path, speech, speech_upload_max_size_bytes=3) as client:
        malformed = [
            client.post("/api/speech/synthesize", content=content, headers=json_type)
            for content in ("{", b"\xff")
        ]
        wrong_media_type = client.post(
            "/api/speech/synthesize",
            content='{"text":"hello"}',
            headers={"content-type": "text/plain"},
        )
        oversized = client.post(
            "/api/speech/synthesize",
            content=b"x" * (JSON_REQUEST_BODY_MAX_BYTES + 1),
            headers=json_type,
        )
        oversized_audio = client.post("/api/speech/transcribe", files=_AUDIO_FILE)

    for response in malformed:
        assert (response.status_code, response.json()["detail"]) == (
            400,
            "Request body must be valid JSON",
        )
    assert wrong_media_type.status_code == 415
    assert oversized.status_code == oversized_audio.status_code == 413
    assert speech.synthesize_calls == speech.transcribe_calls == 0


@pytest.mark.asyncio
async def test_transcription_stream_reports_the_live_phase_and_reaps_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # TestClient reads whole responses, so the heartbeat and disconnect reaping
    # are observed on the endpoint's progress stream directly. The shortened
    # heartbeat is the one real wait here.
    monkeypatch.setattr(speech_routes, "SPEECH_PROGRESS_HEARTBEAT_SECONDS", 0.01)
    cancelled = asyncio.Event()

    async def transcribe(progress: Any) -> Any:
        try:
            progress.update("transcribing")
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    stream = _stream_speech(transcribe)
    assert json.loads(await anext(stream))["phase"] == "preparing"
    event = json.loads(await anext(stream))
    assert event["phase"] == "transcribing"
    assert event["elapsed_seconds"] >= 0
    await stream.aclose()
    assert cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_synthesis_publishes_playable_audio_before_artifact_and_reaps_disconnect(
    disconnect: bool,
) -> None:
    release = asyncio.Event()
    ended = asyncio.Event()

    class PendingSpeech(_Speech):
        @override
        async def synthesize_artifact(self, text: str, *, progress: Any, on_audio: Any) -> Any:
            result = await super().synthesize_artifact(text, progress=progress, on_audio=on_audio)
            try:
                await release.wait()
            finally:
                ended.set()
            return result

    speech = PendingSpeech()
    stream = _stream_synthesis(speech, "hello")
    assert json.loads(await anext(stream))["type"] == "progress"
    event = json.loads(await anext(stream))
    assert event["type"] == "playback"
    assert not ended.is_set()
    playback = speech.playbacks.get(event["url"].rsplit("/", 1)[-1])
    assert playback is not None
    audio = playback.frames()
    assert await anext(audio) == struct.pack("<II", 24_000, 2) + bytes(2)
    if disconnect:
        await stream.aclose()
        assert (await anext(audio))[8:] == b"cancelled"
    else:
        release.set()
        events = [json.loads(line) async for line in stream]
        assert events[-1]["type"] == "result"
        assert await anext(audio) == bytes(8)
    assert ended.is_set()
    await audio.aclose()
    await speech.playbacks.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["transcribe", "synthesize", "playback"])
@pytest.mark.parametrize("ending", ["send_failure", "disconnect"])
async def test_speech_responses_close_generators_when_connection_ends_during_send(
    monkeypatch: pytest.MonkeyPatch, surface: str, ending: str
) -> None:
    started, suspended, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    retained_responses: list[Any] = []
    original_call = speech_routes._SpeechStreamingResponse.__call__

    async def retain_response(response: Any, *args: Any, **kwargs: Any) -> None:
        # Retain the generator too: cleanup must happen before GC can finalize it.
        retained_responses.append(response)
        await original_call(response, *args, **kwargs)

    monkeypatch.setattr(speech_routes._SpeechStreamingResponse, "__call__", retain_response)

    async def pending(*_args: Any, **_kwargs: Any) -> Any:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    speech = _Speech()
    speech.transcribe = pending  # type: ignore[method-assign]
    speech.synthesize_artifact = pending  # type: ignore[method-assign]
    path = f"/api/speech/{surface}"
    headers = [(b"accept", b"application/x-ndjson")]
    if surface == "transcribe":
        body = (
            b"--speech-upload\r\n"
            b'Content-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
            b"Content-Type: audio/wav\r\n\r\naudio\r\n--speech-upload--\r\n"
        )
        headers.append((b"content-type", b"multipart/form-data; boundary=speech-upload"))
    elif surface == "synthesize":
        body = b'{"text":"hello"}'
        headers.append((b"content-type", b"application/json"))
    else:
        playback = speech.playbacks.create()
        assert playback is not None
        await playback.append(bytes(2), 24_000)
        frames = playback.frames()

        async def observed_frames() -> AsyncGenerator[bytes]:
            try:
                async for frame in frames:
                    yield frame
            finally:
                await frames.aclose()
                ended.set()

        monkeypatch.setattr(playback, "frames", observed_frames)
        path = playback.url
        body = b""
        started.set()

    runtime = SimpleNamespace(speech=speech, speech_upload_max_size_bytes=1024)
    app = create_app(runtime=runtime)
    app.state.runtime = runtime
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4" if ending == "send_failure" else "2.3"},
        "http_version": "1.1",
        "method": "GET" if surface == "playback" else "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8420),
    }
    incoming.put_nowait({"type": "http.request", "body": body, "more_body": False})

    async def send(message: Any) -> None:
        if message["type"] == "http.response.body":
            await started.wait()
            suspended.set()
            if ending == "send_failure":
                raise OSError("Connection closed during send")
            await asyncio.Event().wait()

    before = asyncio.all_tasks()
    task = asyncio.create_task(app(scope, incoming.get, send))
    try:
        async with asyncio.timeout(1):
            await suspended.wait()
            if ending == "disconnect":
                incoming.put_nowait({"type": "http.disconnect"})
                await task
            else:
                with pytest.raises(ClientDisconnect):
                    await task
        assert retained_responses and ended.is_set()
        assert not (asyncio.all_tasks() - before)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await speech.playbacks.aclose()


def _client(
    tmp_path: Path, speech: _Speech, *, speech_upload_max_size_bytes: int = 104_857_600
) -> TestClient:
    runtime = ServerStubRuntime(
        tmp_path / "data",
        speech=speech,
        speech_upload_max_size_bytes=speech_upload_max_size_bytes,
    )
    return TestClient(create_app(runtime=runtime))


class _Speech:
    def __init__(self) -> None:
        self.transcribe_calls = 0
        self.synthesize_calls = 0
        self.playbacks = SpeechPlaybackStore()

    def preload_configured(self) -> None:
        return None

    async def get_artifact_async(self, artifact_id: str) -> Any:
        raise SpeechArtifactNotFoundError("Speech artifact not found")

    async def transcribe(
        self,
        _audio: bytes,
        *,
        filename: str,
        media_type: str,
        progress: Any = None,
    ) -> SpeechTranscriptionResult:
        self.transcribe_calls += 1
        return SpeechTranscriptionResult(text="hello")

    async def synthesize(self, _text: str) -> SpeechSynthesisResult:
        self.synthesize_calls += 1
        return SpeechSynthesisResult(audio=b"audio", media_type="audio/mpeg", format="mp3")

    async def synthesize_artifact(self, text: str, *, progress: Any, on_audio: Any) -> Any:
        assert text == "hello"
        progress.update("synthesizing")
        await on_audio(SpeechAudioChunk(audio=bytes(2), sample_rate_hz=24_000))
        return SimpleNamespace(to_dict=lambda: {"url": "/api/speech/artifacts/aud_test"})


class _FailingSpeech(_Speech):
    def __init__(self, error: SpeechError) -> None:
        super().__init__()
        self.error = error

    @override
    async def transcribe(
        self,
        _audio: bytes,
        *,
        filename: str,
        media_type: str,
        progress: Any = None,
    ) -> SpeechTranscriptionResult:
        raise self.error
