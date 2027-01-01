"""Wire-contract tests for provider-backed speech clients.

Speech-to-text sends base64 JSON to OpenRouter and multipart form data to
OpenAI-compatible Providers; text-to-speech sends the same JSON body to both.
Mistral and Google have native routes of their own.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
import wave
from collections.abc import AsyncIterator
from dataclasses import replace
from email.parser import BytesParser
from email.policy import default as default_policy
from pathlib import Path
from typing import Any, cast, override
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import respx

from core.debug import DebugTraceStore, ProviderDebugRecorder
from core.debug.store import drain_debug_traces
from core.model_tasks.speech_input import SpeechInputError
from core.model_tasks.speech_providers import (
    ProviderSpeechClient,
    audio_format_from,
    rejects_transcription_format,
)
from core.model_tasks.speech_types import SpeechAudioChunk, SpeechOptionRejectedError
from core.providers.errors import (
    ProviderContentRefusedError,
    ProviderError,
    ProviderOutcomeUnknownError,
)
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
OPENAI_BASE = "https://api.openai.com/v1"
MISTRAL_BASE = "https://api.mistral.ai/v1"
GOOGLE_BASE = "https://generativelanguage.googleapis.com/v1beta"


def test_audio_format_from_prefers_browser_mime_type() -> None:
    assert audio_format_from(filename="clip.bin", media_type="audio/webm;codecs=opus") == "webm"
    assert audio_format_from(filename="clip.wav", media_type="") == "wav"
    assert audio_format_from(filename="clip.bin", media_type="Audio/WAVE;rate=16000") == "wav"


@pytest.mark.parametrize(
    ("diagnostic", "sent", "expected"),
    [
        ("Unsupported audio format: WMA", "flac", False),
        ("Invalid audio format: MP3", "flac", False),
        ("Unsupported audio format: WMA. Supported formats: FLAC, WAV.", "flac", False),
        ("WMA audio format is not supported", "flac", False),
        ("Audio format is not supported: WMA", "flac", False),
        ("Unsupported audio format: FLAC", "flac", True),
        ("The input audio format 'audio/x-wav' is not accepted.", "wav", True),
        ("This model does not support audio/mpeg.", "mp3", True),
        ("Invalid file format. Supported formats: ['wav', 'flac'].", "webm", True),
        ("Unsupported input audio format", "ogg", True),
        ("Access denied. Unsupported input audio format", "flac", False),
        ("Unsupported audio format: FLAC. Request timed out.", "flac", False),
    ],
)
def test_transcription_format_rejection_identifies_the_actual_input(diagnostic, sent, expected):
    error = ProviderError(f"Provider error: 400: {diagnostic}")
    error.status_code = 400
    assert rejects_transcription_format(error, sent) is expected


@pytest.mark.parametrize(
    ("provider_id", "formats", "max_request_bytes"),
    [
        ("openai", {"flac", "mp3", "mp4", "mpeg", "mpga", "m4a", "ogg", "wav", "webm"}, None),
        ("openrouter", {"wav", "mp3", "flac", "m4a", "ogg", "webm", "aac"}, 36_000_000),
        ("custom", {"wav", "flac"}, None),
        ("mistral", {"wav", "flac"}, None),
        ("google", {"wav", "mp3", "flac", "ogg", "webm", "aac", "m4a"}, None),
    ],
)
def test_transcription_policy_preserves_only_the_targets_supported_formats(
    provider_id: str, formats: set[str], max_request_bytes: int | None
) -> None:
    policy = _client(provider_id, "test-stt").transcription_input_policy()
    assert policy.accepted_formats == formats
    assert policy.max_audio_bytes == 25_000_000
    assert policy.max_request_bytes == max_request_bytes


@pytest.mark.parametrize("provider_id", ["openai", "openrouter", "custom", "mistral"])
@pytest.mark.parametrize("audio_size", [8, 9], ids=["at-limit", "over-limit"])
@pytest.mark.asyncio
@respx.mock
async def test_transcription_payload_limit_is_checked_before_encoding_or_http(
    provider_id: str, audio_size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(provider_id, "test-stt")
    policy = replace(client.transcription_input_policy(), max_audio_bytes=8)
    monkeypatch.setattr(ProviderSpeechClient, "transcription_input_policy", lambda self: policy)
    encode = Mock(wraps=base64.b64encode)
    monkeypatch.setattr("core.model_tasks.speech_providers.base64.b64encode", encode)
    route = respx.post(url__regex=r".*/audio/transcriptions").respond(200, json={"text": "hello"})
    transcription = client.transcribe(
        b"a" * audio_size, filename="recording.wav", media_type="audio/wav", options={}
    )
    if audio_size > policy.max_audio_bytes:
        with pytest.raises(SpeechInputError) as raised:
            await transcription
        assert raised.value.too_large is True
        assert route.call_count == encode.call_count == 0
    else:
        assert (await transcription).text == "hello"
        assert route.call_count == 1


@pytest.mark.parametrize("budget_delta", [0, -1], ids=["at-limit", "over-limit"])
@pytest.mark.asyncio
@respx.mock
async def test_openrouter_request_limit_includes_base64_padding_and_utf8_options(
    budget_delta: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client("openrouter", "hör-stt")
    expected = {
        "model": "hör-stt",
        "input_audio": {"data": "+//+gA==", "format": "wav"},
        "note": {"data": "", "context": "Sprachprüfung 🎙️"},
    }
    # Use the transport's actual encoding as the independent size oracle.
    expected_body = httpx.Request("POST", OPENROUTER_BASE, json=expected).content
    request_size = len(expected_body)
    policy = replace(
        client.transcription_input_policy(), max_request_bytes=request_size + budget_delta
    )
    monkeypatch.setattr(ProviderSpeechClient, "transcription_input_policy", lambda self: policy)
    monkeypatch.setattr("core.model_tasks.speech_providers._INLINE_AUDIO_CHUNK_BYTES", 3)
    encode = Mock(wraps=base64.b64encode)
    monkeypatch.setattr("core.model_tasks.speech_providers.base64.b64encode", encode)
    route = respx.post(f"{OPENROUTER_BASE}/audio/transcriptions").respond(
        200, json={"text": "hello"}
    )
    transcription = client.transcribe(
        b"\xfb\xff\xfe\x80",
        filename="recording.bin",
        media_type="Audio/Wave;rate=16000",
        options={"extra_options": {"note": expected["note"]}},
    )
    if budget_delta < 0:
        with pytest.raises(SpeechInputError) as raised:
            await transcription
        assert raised.value.too_large is True
        assert route.call_count == encode.call_count == 0
    else:
        assert (await transcription).text == "hello"
        request = route.calls.last.request
        assert request.content == expected_body
        assert request.headers["content-length"] == str(request_size)
        assert request.headers.get_list("content-type") == ["application/json"]
        assert encode.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_openrouter_transcription_reuses_the_captured_body_on_safe_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = respx.post(f"{OPENROUTER_BASE}/audio/transcriptions").mock(
        side_effect=[
            httpx.Response(429, json={"error": {"message": "Test rate limit"}}),
            httpx.Response(200, json={"text": "hello", "usage": {"seconds": 1.2}}),
        ]
    )
    store = DebugTraceStore(tmp_path, trace_limit=10)
    observer = AsyncMock()
    observer.start.side_effect = ["first", "second"]
    encode = Mock(wraps=base64.b64encode)
    monkeypatch.setattr("core.model_tasks.speech_providers.base64.b64encode", encode)

    result = await _client(
        "openrouter",
        "openai/gpt-4o-transcribe",
        usage_observer=observer,
        debug_recorder=ProviderDebugRecorder(store),
    ).transcribe(
        b"abc",
        filename="clip.webm",
        media_type="audio/webm",
        options={"language": "auto", "temperature": 0, "extra_options": {"beam": 4}},
    )

    request = route.calls.last.request
    # "auto" language is left to the Provider; extra options join the body.
    assert json.loads(request.content) == {
        "model": "openai/gpt-4o-transcribe",
        "input_audio": {"data": "YWJj", "format": "webm"},
        "temperature": 0.0,
        "beam": 4,
    }
    assert request.headers["authorization"] == "Bearer sk-test"
    assert (result.text, result.usage) == ("hello", {"seconds": 1.2})
    assert route.call_count == 2 and encode.call_count == 1
    assert route.calls[0].request.content == request.content
    assert [
        (call.args[0], call.kwargs["status"], call.kwargs["usage"])
        for call in observer.finish.await_args_list
    ] == [("first", "failed", None), ("second", "completed", {"seconds": 1.2})]
    await drain_debug_traces()
    traces = store.get_traces()
    assert len(traces) == 2
    for entry in traces:
        trace = store.get_trace(entry["trace_id"])
        assert trace["request"]["body"] == request.content.decode("utf-8")


@pytest.mark.asyncio
@respx.mock(assert_all_called=False)
async def test_cancelled_inline_transcription_preparation_creates_no_http_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    encode = base64.b64encode

    def blocked_encode(audio: memoryview) -> bytes:
        loop.call_soon_threadsafe(started.set)
        assert threading.get_ident() != loop_thread
        assert release.wait(timeout=5)
        return encode(audio)

    monkeypatch.setattr("core.model_tasks.speech_providers.base64.b64encode", blocked_encode)
    route = respx.post(f"{OPENROUTER_BASE}/audio/transcriptions").respond(200, json={"text": "hi"})
    observer = AsyncMock()
    pending = asyncio.create_task(
        _client("openrouter", "test-stt", usage_observer=observer).transcribe(
            b"audio", filename="clip.webm", media_type="audio/webm", options={}
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    observer.start.assert_not_awaited()
    assert route.call_count == 0


@pytest.mark.parametrize(
    ("response", "language", "prompt", "expected_fields"),
    [
        pytest.param(
            httpx.Response(200, json={"text": "hallo"}),
            "de",
            " Names: vBot ",
            {"language": "de", "prompt": "Names: vBot"},
            id="json-response",
        ),
        # Text response formats come back as the body itself.
        pytest.param(
            httpx.Response(
                200, text="hallo", headers={"content-type": "Text/Plain; charset=utf-8"}
            ),
            "auto",
            "Auto",
            {"prompt": "Auto"},
            id="text-response",
        ),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_multipart_transcription_sends_every_field_as_a_string(
    response: httpx.Response,
    language: str,
    prompt: str,
    expected_fields: dict[str, str],
) -> None:
    route = respx.post(f"{OPENAI_BASE}/audio/transcriptions").mock(return_value=response)

    result = await _client("openai", "whisper-1").transcribe(
        b"recording",
        filename="",
        media_type="audio/wav",
        options={
            "language": language,
            "prompt": prompt,
            "response_format": "text",
            "temperature": 0,
            "extra_options": {
                "chunking_strategy": {"type": "server_vad"},
                "stream": False,
                "temperature_boost": 1.5,
                "note": "hi",
                "empty": "",
            },
        },
    )

    assert _form_parts(route.calls.last.request) == {
        "model": "whisper-1",
        **expected_fields,
        "response_format": "text",
        "temperature": "0.0",
        "chunking_strategy": json.dumps({"type": "server_vad"}),
        "stream": "false",
        "temperature_boost": "1.5",
        "note": "hi",
        # A missing filename is derived from the media type.
        "file": ("recording.wav", "audio/wav", b"recording"),
    }
    assert result.text == "hallo"


@pytest.mark.parametrize(
    ("content_type", "body", "transcript"),
    [
        ("text/html; charset=utf-8", "<html>Maintenance</html>", None),
        ("text/csv", "service,status", None),
        ("text/plain", "<html>Maintenance</html>", "<html>Maintenance</html>"),
        ("application/json", '{"text":"<html>Maintenance</html>"}', "<html>Maintenance</html>"),
        ("Text/VTT; charset=utf-8", "WEBVTT\n", "WEBVTT\n"),
        ("text/plain; charset=utf-8", b"Hi \xe2\x82", None),
        ("text/vtt; charset=utf-16le", b"H\x00i", None),
        ("application/x-subrip; charset=utf-16le", "Hi \ufffd".encode("utf-16le"), "Hi \ufffd"),
        (
            "application/x-subrip",
            "1\n00:00:00,000 --> 00:00:01,000\nHi",
            "1\n00:00:00,000 --> 00:00:01,000\nHi",
        ),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_multipart_transcription_requires_a_transcript_response_type(
    content_type: str, body: str | bytes, transcript: str | None
) -> None:
    route = respx.post(f"{OPENAI_BASE}/audio/transcriptions").respond(
        200, content=body, headers={"content-type": content_type}
    )
    observer = AsyncMock()
    observer.start.return_value = "test-call"
    request = _client("custom", "test-stt", usage_observer=observer).transcribe(
        b"recording",
        filename="clip.wav",
        media_type="audio/wav",
        options={"response_format": "json"},
    )
    if transcript is None:
        with pytest.raises(ProviderOutcomeUnknownError) as caught:
            await request
        assert str(body) not in str(caught.value)
        assert observer.finish.await_args.kwargs["status"] == "failed"
    else:
        assert (await request).text == transcript
    assert route.call_count == 1


@pytest.mark.parametrize("diarize", [False, True])
@pytest.mark.asyncio
@respx.mock
async def test_mistral_transcription_sends_repeated_fields_and_normalizes_speaker_timestamps(
    diarize: bool,
) -> None:
    payload = {
        "text": "test transcript",
        "language": "en",
        "segments": [{"text": "test transcript", "start": 0, "end": 1, "speaker_id": "speaker_1"}],
        "words": [{"word": "test", "start": 0, "end": 0.5}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    route = respx.post(MISTRAL_BASE + "/audio/transcriptions").respond(200, json=payload)
    result = await _client("mistral", "voxtral-mini-2602").transcribe(
        b"recording",
        filename="sample.flac",
        media_type="audio/flac",
        options={
            "language": "auto",
            "temperature": 0,
            "context_bias": " weather \n\nmeeting ",
            "timestamp_granularities": "word",
            "diarize": diarize,
            "extra_options": {"return_language": True},
        },
    )
    expected = {
        "model": "voxtral-mini-2602",
        "stream": "false",
        "temperature": "0.0",
        "context_bias": ["weather", "meeting"],
        "timestamp_granularities": "segment" if diarize else "word",
        "return_language": "true",
        "file": ("sample.flac", "audio/flac", b"recording"),
    }
    if diarize:
        expected["diarize"] = "true"
    assert _form_parts(route.calls.last.request) == expected
    assert result.to_dict() == payload


@pytest.mark.parametrize(
    ("provider_id", "model_id", "field"),
    [
        pytest.param("openrouter", "openai/gpt-4o-transcribe", "model", id="json-model"),
        pytest.param("openai", "whisper-1", "model", id="multipart-model"),
        pytest.param("openai", "whisper-1", "file", id="multipart-file"),
        pytest.param("mistral", "voxtral-mini-latest", "model", id="mistral-model"),
        pytest.param("mistral", "voxtral-mini-latest", "file_url", id="mistral-input"),
        pytest.param("mistral", "voxtral-mini-latest", "stream", id="mistral-stream"),
        pytest.param("google", "gemini-3.5-transcribe", "contents", id="google-contents"),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_transcription_extra_options_cannot_override_request_fields(
    provider_id: str, model_id: str, field: str
) -> None:
    route = respx.post(url__regex=r".*/audio/transcriptions").respond(200, json={"text": "x"})

    with pytest.raises(ProviderError, match=field) as caught:
        await _client(provider_id, model_id).transcribe(
            b"recording",
            filename="recording.wav",
            media_type="audio/wav",
            options={"extra_options": {field: "replacement"}},
        )

    assert caught.value.retryable is False
    assert route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_mistral_tts_decodes_json_audio_and_sends_its_own_voice_field() -> None:
    audio = _wav_audio(b"\x01\x00" * 128)
    route = respx.post(MISTRAL_BASE + "/audio/speech").respond(
        200, json={"audio_data": base64.b64encode(audio).decode()}
    )
    result = await _client("mistral", "voxtral-mini-tts-3-0").synthesize(
        "test speech",
        options={
            "voice": "voice_481",
            "response_format": "wav",
            "extra_options": {"expressiveness": 1.2},
        },
    )
    assert (result.audio, result.format, result.media_type) == (audio, "wav", "audio/wav")
    assert json.loads(route.calls.last.request.content) == {
        "model": "voxtral-mini-tts-3-0",
        "input": "test speech",
        "voice_id": "voice_481",
        "response_format": "wav",
        "stream": False,
        "expressiveness": 1.2,
    }


@pytest.mark.parametrize(
    ("event", "option"),
    [
        ({"type": "error", "code": "voice_unavailable"}, "voice"),
        ({"error": {"code": "unsupported_output_format"}}, "output format"),
        ({"error": {"code": "content_policy_violation"}}, None),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_mistral_speech_reports_explicit_rejection_before_audio(
    event: dict[str, Any], option: str | None
) -> None:
    body = f"data: {json.dumps(event)}\n\n".encode()
    route = respx.post(MISTRAL_BASE + "/audio/speech").mock(
        return_value=httpx.Response(
            200, stream=httpx.ByteStream(body), headers={"content-type": "text/event-stream"}
        )
    )
    callback = AsyncMock()
    with pytest.raises(
        SpeechOptionRejectedError if option else ProviderContentRefusedError
    ) as error:
        await _client("mistral", "test-tts").synthesize(
            "test speech", options={"response_format": "pcm"}, on_audio=callback
        )
    if option:
        assert isinstance(error.value, SpeechOptionRejectedError) and error.value.option == option
    callback.assert_not_awaited()
    assert route.call_count == 1


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({}, id="missing-audio"),
        pytest.param({"audio_data": ""}, id="empty-audio"),
        pytest.param({"audio_data": "!invalid"}, id="invalid-base64"),
        pytest.param(
            b'data: {"type":"speech.audio.delta","audio_data":"AQABAA=="}\n\n',
            id="unfinished-stream",
        ),
        pytest.param(b'data: {"type":"error"}\n\n', id="stream-error"),
        pytest.param(
            b'data: {"type":"speech.audio.delta","audio_data":"AQABAA=="}\n\n'
            b'data: {"type":"error","code":"voice_unavailable"}\n\n',
            id="rejection-after-audio",
        ),
        pytest.param(
            b'data: {"type":"speech.audio.delta","audio_data":"AQABAA=="}\n\n'
            b'data: {"type":"speech.audio.done","error":{"code":500},'
            b'"usage":{"prompt_tokens":8}}\n\n',
            id="done-with-error",
        ),
        pytest.param(b"data: []\n\n", id="non-object-event"),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_mistral_tts_rejects_unusable_results_without_repeating_generation(body: Any) -> None:
    streaming = isinstance(body, bytes)
    response = (
        httpx.Response(
            200, stream=httpx.ByteStream(body), headers={"content-type": "text/event-stream"}
        )
        if streaming
        else httpx.Response(200, json=body)
    )
    route = respx.post(MISTRAL_BASE + "/audio/speech").mock(return_value=response)
    observer = AsyncMock()
    with pytest.raises(ProviderOutcomeUnknownError) as error:
        await _client("mistral", "test-tts", usage_observer=observer).synthesize(
            "test speech",
            options={"response_format": "pcm"},
            on_audio=AsyncMock() if streaming else None,
        )
    assert not error.value.retryable
    assert route.call_count == 1
    if streaming and b'"usage"' in body:
        observer.update_latest.assert_awaited_once_with({"prompt_tokens": 8})


@pytest.mark.parametrize(
    ("model_id", "options", "headers", "body", "result"),
    [
        # OpenRouter forwards speaking instructions as OpenAI provider options.
        pytest.param(
            "openai/gpt-4o-mini-tts-2025-12-15",
            {
                "voice": "nova",
                "response_format": "mp3",
                "speed": 1,
                "instructions": "Warm tone.",
                "extra_options": {"sample_rate": 44100},
            },
            {"content-type": "audio/mpeg", "x-generation-id": "gen_1"},
            {
                "voice": "nova",
                "response_format": "mp3",
                "speed": 1.0,
                "provider": {"options": {"openai": {"instructions": "Warm tone."}}},
                "sample_rate": 44100,
            },
            ("audio/mpeg", "mp3", "gen_1"),
            id="instructions-and-extra-options",
        ),
        # A model-specific voice outside the OpenAI list is forwarded verbatim.
        pytest.param(
            "hexgrad/kokoro-82m",
            {"voice": "af_aoede", "response_format": "pcm", "speed": 1.25},
            {"content-type": "audio/mpeg"},
            {"voice": "af_aoede", "response_format": "pcm", "speed": 1.25},
            ("audio/mpeg", "pcm", None),
            id="model-specific-voice",
        ),
        pytest.param(
            "test-tts",
            {"extra_options": {"response_format": "wav"}},
            {"content-type": "application/octet-stream"},
            {"response_format": "wav"},
            ("audio/wav", "wav", None),
            id="format-from-final-payload",
        ),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_openrouter_tts_sends_json_and_returns_audio_bytes(
    model_id: str,
    options: dict[str, object],
    headers: dict[str, str],
    body: dict[str, object],
    result: tuple[str, str, str | None],
) -> None:
    route = respx.post(f"{OPENROUTER_BASE}/audio/speech").mock(
        return_value=httpx.Response(200, content=b"audio", headers=headers)
    )

    synthesized = await _client("openrouter", model_id).synthesize("hello", options=options)

    assert json.loads(route.calls.last.request.content) == {
        "model": model_id,
        "input": "hello",
        **body,
    }
    assert synthesized.audio == b"audio"
    assert (synthesized.media_type, synthesized.format, synthesized.generation_id) == result


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(502, text="invalid upstream response"), id="ambiguous-502"),
        pytest.param(httpx.Response(200, content=b""), id="empty-success"),
        pytest.param(httpx.Response(200, html="<h1>Maintenance</h1>"), id="html-success"),
        pytest.param(
            httpx.Response(
                200, content=b"\x89PNG\r\n\x1a\n", headers={"content-type": "image/png"}
            ),
            id="wrong-binary-media",
        ),
        pytest.param(
            httpx.Response(
                200,
                headers={"content-type": "Application/Problem+JSON; charset=utf-8"},
                json={"error": "failure", "usage": {"prompt_tokens": 7}},
            ),
            id="json-error-with-usage",
        ),
        pytest.param(
            httpx.Response(200, content=b"\x00\x01", headers={"content-type": "audio/pcm"}),
            id="pcm-with-unknown-rate",
        ),
        pytest.param(
            httpx.Response(200, content=b"\x00\x01", headers={"content-type": "audio/L16"}),
            id="l16-with-unknown-rate",
        ),
        pytest.param(
            httpx.Response(
                200,
                content=b"\x00",
                headers={"content-type": "audio/pcm;rate=22050;channels=1"},
            ),
            id="pcm-with-incomplete-sample",
        ),
    ],
)
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
@pytest.mark.asyncio
@respx.mock
async def test_openrouter_tts_never_replays_an_unknown_outcome(
    response: httpx.Response, streaming: bool
) -> None:
    observer = AsyncMock()
    if streaming:
        response = httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=httpx.ByteStream(response.content),
        )
    route = respx.post(f"{OPENROUTER_BASE}/audio/speech").mock(return_value=response)
    chunks: list[SpeechAudioChunk] = []

    async def on_audio(chunk: SpeechAudioChunk) -> None:
        chunks.append(chunk)

    with pytest.raises(ProviderOutcomeUnknownError) as raised:
        await _client("openrouter", "openai/gpt-4o-mini-tts", usage_observer=observer).synthesize(
            "hello", options={"voice": "alloy"}, on_audio=on_audio if streaming else None
        )

    assert raised.value.retryable is False
    assert route.call_count == 1
    assert chunks == []
    if "+JSON" in response.headers.get("content-type", ""):
        assert observer.finish.await_args.kwargs["usage"] == {"prompt_tokens": 7}


@pytest.mark.parametrize(
    ("provider_id", "content_type", "sample_rate", "channels"),
    [
        ("openai", "audio/pcm", 24000, 1),
        ("openai", "application/octet-stream", 24000, 1),
        ("openrouter", "audio/pcm;rate=22050;channels=1", 22050, 1),
        ("openrouter", "audio/pcm;rate=22050;channels=2", 22050, 2),
        ("openrouter", "application/octet-stream;rate=22050;channels=1", 22050, 1),
        ("custom", "audio/L16; rate=24000", 24000, 1),
        ("custom", "audio/l16;rate=8000;channels=2", 8000, 2),
        ("mistral", "application/json", 24000, 1),
    ],
    ids=[
        "openai-pcm",
        "openai-generic",
        "openrouter-pcm",
        "openrouter-stereo",
        "openrouter-generic",
        "custom-l16",
        "custom-l16-stereo",
        "mistral-pcm",
    ],
)
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
@pytest.mark.asyncio
@respx.mock
async def test_pcm_synthesis_returns_a_playable_wav_with_the_original_samples(
    provider_id: str, content_type: str, sample_rate: int, channels: int, streaming: bool
) -> None:
    pcm = b"\x01\x00\xff\xff" * 128
    body = b"\x00\x01\xff\xff" * 128 if content_type.lower().startswith("audio/l16") else pcm
    if provider_id == "mistral":
        body = (
            (_speech_event(pcm) + _speech_done())
            if streaming
            else json.dumps({"audio_data": base64.b64encode(pcm).decode()}).encode()
        )
    route = respx.post(url__regex=r".*/audio/speech").mock(
        return_value=httpx.Response(
            200,
            stream=httpx.ByteStream(body),
            headers={"content-type": content_type, "x-generation-id": "test-generation"},
        )
    )
    chunks: list[SpeechAudioChunk] = []

    async def on_audio(chunk: SpeechAudioChunk) -> None:
        chunks.append(chunk)

    options: dict[str, Any] = {"response_format": "pcm"}
    if content_type.startswith("application/octet-stream"):
        options = {"extra_options": options}
    result = await _client(provider_id, "test-tts").synthesize(
        "hello", options=options, on_audio=on_audio if streaming else None
    )
    assert json.loads(route.calls.last.request.content)["response_format"] == "pcm"

    assert (result.media_type, result.format, result.generation_id) == (
        "audio/wav",
        "wav",
        None if provider_id == "mistral" else "test-generation",
    )
    with wave.open(io.BytesIO(result.audio), "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (
            sample_rate,
            channels,
            2,
        )
        assert wav.readframes(wav.getnframes()) == pcm
    assert route.call_count == 1
    if streaming:
        # The opposite stereo samples cancel in mono playback.
        expected = pcm if channels == 1 else bytes(len(pcm) // 2)
        assert b"".join(chunk.audio for chunk in chunks) == expected
        assert all(chunk.sample_rate_hz == sample_rate for chunk in chunks)


@pytest.mark.parametrize("outcome", ["completed", "read_failure", "cancelled"])
@pytest.mark.parametrize("provider_id", ["openai", "mistral"])
@pytest.mark.asyncio
@respx.mock
async def test_streamed_tts_plays_before_provider_completion_and_closes_without_replay(
    outcome: str,
    provider_id: str,
) -> None:
    first_pcm, last_pcm = b"\x01\x00" * 32768, b"\xfe\xff" * 1024

    class AudioStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.release = asyncio.Event()
            self.closed = False

        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _speech_event(first_pcm) if provider_id == "mistral" else first_pcm
            await self.release.wait()
            if outcome == "read_failure":
                raise httpx.ReadError("test interrupted audio response")
            yield (
                (_speech_event(last_pcm) + _speech_done()) if provider_id == "mistral" else last_pcm
            )

        @override
        async def aclose(self) -> None:
            self.closed = True

    stream = AudioStream()
    route = respx.post(url__regex=r".*/audio/speech").mock(
        return_value=httpx.Response(200, stream=stream, headers={"content-type": "audio/pcm"})
    )
    first_received = asyncio.Event()
    chunks: list[SpeechAudioChunk] = []
    observer = AsyncMock()
    observer.start.return_value = "test-call"

    async def on_audio(chunk: SpeechAudioChunk) -> None:
        chunks.append(chunk)
        first_received.set()

    task = asyncio.create_task(
        _client(provider_id, "test-tts", usage_observer=observer).synthesize(
            "hello", options={"response_format": "pcm"}, on_audio=on_audio
        )
    )
    try:
        await first_received.wait()
        assert not task.done() and not stream.closed
        assert chunks[0].audio and chunks[0].sample_rate_hz == 24000
        if outcome == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            stream.release.set()
            if outcome == "read_failure":
                with pytest.raises(ProviderOutcomeUnknownError) as raised:
                    await task
                assert raised.value.retryable is False
            else:
                result = await task
                with wave.open(io.BytesIO(result.audio), "rb") as wav:
                    assert wav.readframes(wav.getnframes()) == first_pcm + last_pcm
                assert b"".join(chunk.audio for chunk in chunks) == first_pcm + last_pcm
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert stream.closed and route.call_count == 1
    if provider_id == "mistral" and outcome == "completed":
        observer.update_latest.assert_awaited_once_with(
            {"prompt_tokens": 3, "completion_tokens": 5}
        )


@pytest.mark.parametrize(
    ("options", "config", "parts", "text", "segments"),
    [
        pytest.param(
            {
                "language": "de-DE",
                "mode": "smart",
                "context_bias": " vBot \n\nGemini ",
                "word_timestamps": False,
                "diarize": False,
            },
            {"languageCodes": ["de-DE"], "mode": "SMART", "customVocabulary": ["vBot", "Gemini"]},
            [
                {"thoughtSignature": "abc"},
                {"thought": True, "text": "reasoning"},
                {"audioTranscription": {"text": "Hallo vBot."}},
            ],
            "Hallo vBot.",
            [],
            id="smart-vocabulary",
        ),
        # Google rejects smart mode and vocabulary with speaker labels or word times.
        pytest.param(
            {
                "language": "auto",
                "mode": "smart",
                "context_bias": "vBot",
                "word_timestamps": True,
                "diarize": True,
            },
            {"wordTimestamp": True, "diarization": True},
            [
                {
                    "text": "Hello, vBot.",
                    "audioTranscription": {
                        "text": "Hello, vBot.",
                        "speakerLabel": "spk:0",
                        "words": [
                            {"word": "Hello,", "startOffset": "1s", "endOffset": "1.800s"},
                            {"word": "invalid", "startOffset": "NaNs", "endOffset": "1s"},
                            {"word": "vBot.", "startOffset": "0.300s", "endOffset": "1.500s"},
                        ],
                    },
                },
                {"audioTranscription": {"text": "Hi.", "speakerLabel": "spk:1", "words": 1}},
            ],
            "Hello, vBot.\nHi.",
            [
                {
                    "text": "Hello, vBot.",
                    "start": 0.3,
                    "end": 1.8,
                    "speaker": "spk:0",
                    "words": [
                        {"word": "Hello,", "start": 1.0, "end": 1.8},
                        {"word": "vBot.", "start": 0.3, "end": 1.5},
                    ],
                },
                {"text": "Hi.", "speaker": "spk:1"},
            ],
            id="diarized-word-times",
        ),
        pytest.param(
            {"word_timestamps": True},
            {"wordTimestamp": True},
            [{"audioTranscription": {"text": "", "words": []}}],
            "",
            [],
            id="silence",
        ),
        pytest.param(
            {"word_timestamps": True},
            {"wordTimestamp": True},
            [
                {
                    "text": "Hi.",
                    "audioTranscription": {
                        "text": None,
                        "words": [{"word": "Hi", "startOffset": "0s", "endOffset": "1s"}],
                    },
                },
            ],
            "Hi.",
            [
                {
                    "text": "Hi.",
                    "start": 0,
                    "end": 1,
                    "words": [{"word": "Hi", "start": 0, "end": 1}],
                }
            ],
            id="part-text-with-word-times",
        ),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_google_transcription_sends_inline_audio_and_reads_transcription_parts(
    options: dict[str, Any],
    config: dict[str, Any],
    parts: list[dict[str, Any]],
    text: str,
    segments: list[dict[str, Any]],
) -> None:
    route = respx.post(f"{GOOGLE_BASE}/models/gemini-3.5-transcribe:generateContent").respond(
        200,
        json={
            "candidates": [
                {"index": 1, "content": {"parts": [{"text": "other"}]}, "finishReason": "SAFETY"},
                {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"},
            ],
            "usageMetadata": {"promptTokenCount": 130, "candidatesTokenCount": 12},
        },
    )
    observer = AsyncMock()
    observer.start.return_value = "test-call"

    result = await _client("google", "gemini-3.5-transcribe", usage_observer=observer).transcribe(
        b"recording", filename="clip.webm", media_type="audio/webm", options=options
    )

    body = json.loads(route.calls.last.request.content)
    assert body == {
        "contents": [
            {
                "role": "user",
                "parts": [{"inlineData": {"mimeType": "audio/webm", "data": "cmVjb3JkaW5n"}}],
            }
        ],
        "generationConfig": {"audioTranscriptionConfig": config},
    }
    assert (result.text, list(result.segments)) == (text, segments)
    usage = {"input_tokens": 130, "output_tokens": 12, "cache_read_tokens": 0}
    assert result.usage == usage
    assert observer.finish.await_args.kwargs["usage"] == usage


_PRIVATE_WORDS = [{"word": "private", "startOffset": "0s", "endOffset": "1s"}]


@pytest.mark.parametrize(
    "candidate",
    [
        {},
        {"content": None},
        {"content": "private"},
        {"content": {}},
        {"content": {"parts": "private"}},
        {"content": {"parts": {"audioTranscription": {"text": "private"}}}},
        {"content": {"parts": [{"audioTranscription": {"text": "First."}}, "private"]}},
        {"content": {"parts": [{"text": "First."}, {"audioTranscription": "private"}]}},
        {"content": {"parts": [{"audioTranscription": [{"text": "private"}]}]}},
        {"content": {"parts": [{"audioTranscription": {"text": 1}}]}},
        {"content": {"parts": [{"text": "First."}, {"text": 5}]}},
        {"content": {"parts": [{"audioTranscription": {"words": _PRIVATE_WORDS}}]}},
        {
            "content": {
                "parts": [
                    {"audioTranscription": {"text": "First."}},
                    {"audioTranscription": {"text": None, "words": _PRIVATE_WORDS}},
                ]
            }
        },
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_google_transcription_rejects_unreadable_or_incomplete_results(
    candidate: dict[str, Any],
) -> None:
    route = respx.post(f"{GOOGLE_BASE}/models/gemini-3.5-transcribe:generateContent").respond(
        200,
        json={
            "candidates": [{**candidate, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 130, "candidatesTokenCount": 12},
        },
    )
    observer = AsyncMock()
    observer.start.return_value = "test-call"
    with pytest.raises(ProviderOutcomeUnknownError) as exc_info:
        await _client("google", "gemini-3.5-transcribe", usage_observer=observer).transcribe(
            b"recording",
            filename="clip.webm",
            media_type="audio/webm",
            options={"word_timestamps": True},
        )
    assert route.call_count == 1
    assert "private" not in str(exc_info.value)
    assert observer.finish.await_args.kwargs["usage"]["input_tokens"] == 130
    assert observer.finish.await_args.kwargs["status"] == "failed"


@pytest.mark.parametrize(
    ("model_id", "options", "inline", "rate"),
    [
        # 3.8 Models answer a WAV and take the style as speech metadata.
        pytest.param(
            "gemini-3.8-flash-tts",
            {"voice": "Puck", "style": " calm and warm "},
            {"mimeType": "audio/wav", "pcm": "wav"},
            24000,
            id="wav",
        ),
        # Older Models answer headerless little-endian L16 PCM.
        pytest.param(
            "gemini-2.5-flash-preview-tts",
            {"voice": "Puck"},
            {"mimeType": "audio/L16;codec=pcm;rate=16000", "pcm": "raw"},
            16000,
            id="l16",
        ),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_google_tts_returns_a_wav_from_inline_audio(
    model_id: str, options: dict[str, Any], inline: dict[str, str], rate: int
) -> None:
    pcm = b"\x01\x00\xff\xff" * 128
    audio = _wav_audio(pcm, rate) if inline["pcm"] == "wav" else pcm
    route = respx.post(f"{GOOGLE_BASE}/models/{model_id}:generateContent").respond(
        200, json=_google_audio_answer(audio, inline["mimeType"], finish="STOP")
    )
    observer = AsyncMock()
    observer.start.return_value = "test-call"

    result = await _client("google", model_id, usage_observer=observer).synthesize(
        "Hello", options={**options, "extra_options": {"cachedContent": "cachedContents/test"}}
    )

    part: dict[str, Any] = {"text": "Hello"}
    if "style" in options:
        part["speech_metadata"] = {"style": "calm and warm"}
    assert json.loads(route.calls.last.request.content) == {
        "contents": [{"role": "user", "parts": [part]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Puck"}}},
        },
        "cachedContent": "cachedContents/test",
    }
    assert (result.media_type, result.format) == ("audio/wav", "wav")
    with wave.open(io.BytesIO(result.audio), "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (rate, 1, 2)
        assert wav.readframes(wav.getnframes()) == pcm
    assert observer.finish.await_args.kwargs["usage"] == {
        "input_tokens": 13,
        "output_tokens": 129,
        "cache_read_tokens": 0,
    }


@pytest.mark.asyncio
@respx.mock
async def test_google_streamed_tts_plays_l16_chunks_and_keeps_the_latest_usage() -> None:
    first, last = b"\x01\x00" * 64, b"\xfe\xff" * 32
    mime_type = "audio/l16; rate=24000; channels=1"
    events = [
        _google_audio_answer(first, mime_type),
        _google_audio_answer(last, mime_type),
        {
            "candidates": [{"content": {"parts": [{"text": ""}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 13, "candidatesTokenCount": 111},
        },
    ]
    route = respx.post(
        f"{GOOGLE_BASE}/models/gemini-3.8-flash-tts:streamGenerateContent?alt=sse"
    ).respond(
        200,
        content="".join(f"data: {json.dumps(event)}\n\n" for event in events).encode(),
        headers={"content-type": "text/event-stream"},
    )
    observer = AsyncMock()
    observer.start.return_value = "test-call"
    chunks: list[SpeechAudioChunk] = []

    async def on_audio(chunk: SpeechAudioChunk) -> None:
        chunks.append(chunk)

    result = await _client("google", "gemini-3.8-flash-tts", usage_observer=observer).synthesize(
        "Hello", options={"voice": "Kore"}, on_audio=on_audio
    )

    assert route.call_count == 1
    assert b"".join(chunk.audio for chunk in chunks) == first + last
    assert all(chunk.sample_rate_hz == 24000 for chunk in chunks)
    with wave.open(io.BytesIO(result.audio), "rb") as wav:
        assert wav.readframes(wav.getnframes()) == first + last
    observer.update_latest.assert_awaited_with(
        {"input_tokens": 13, "output_tokens": 111, "cache_read_tokens": 0}
    )


def _wav_audio(pcm: bytes, rate: int = 24000) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue()


def _google_audio_answer(audio: bytes, mime_type: str, finish: str | None = None) -> dict[str, Any]:
    candidate: dict[str, Any] = {
        "content": {
            "role": "model",
            "parts": [
                {"inlineData": {"mimeType": mime_type, "data": base64.b64encode(audio).decode()}}
            ],
        }
    }
    if finish is not None:
        candidate["finishReason"] = finish
    return {
        "candidates": [candidate],
        "usageMetadata": {"promptTokenCount": 13, "candidatesTokenCount": 129},
    }


@pytest.mark.parametrize(
    ("body", "error"),
    [
        pytest.param(
            {"candidates": [{"finishReason": "STOP"}]}, ProviderOutcomeUnknownError, id="no-audio"
        ),
        pytest.param(
            _google_audio_answer(_wav_audio(b"\x01\x00" * 8)[:-4], "audio/wav", "STOP"),
            ProviderOutcomeUnknownError,
            id="truncated-wav",
        ),
        pytest.param(
            'data: {"error":{"code":500},"usageMetadata":{"promptTokenCount":8}}\n\n',
            ProviderOutcomeUnknownError,
            id="stream-error-with-usage",
        ),
        pytest.param(
            {"candidates": [{"finishReason": "MAX_TOKENS"}]},
            ProviderOutcomeUnknownError,
            id="truncated",
        ),
        pytest.param(
            {"candidates": [{"finishReason": "SAFETY"}]},
            ProviderContentRefusedError,
            id="safety",
        ),
        pytest.param(
            {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}},
            ProviderContentRefusedError,
            id="blocked-prompt",
        ),
        pytest.param(
            'data: {"candidates": [{"content": {"parts": [{"inlineData": '
            '{"mimeType": "audio/l16; rate=24000", "data": "AQA="}}]}}]}\n\n',
            ProviderOutcomeUnknownError,
            id="unfinished-stream",
        ),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_google_tts_reports_refusals_and_unusable_results_without_replay(
    body: Any, error: type[ProviderError]
) -> None:
    streaming = isinstance(body, str)
    observer = AsyncMock()
    route = respx.post(url__regex=r".*/models/gemini-3\.8-flash-tts:.*").mock(
        return_value=httpx.Response(200, text=body) if streaming else httpx.Response(200, json=body)
    )
    with pytest.raises(error) as raised:
        await _client("google", "gemini-3.8-flash-tts", usage_observer=observer).synthesize(
            "Hello", options={}, on_audio=AsyncMock() if streaming else None
        )
    assert not raised.value.retryable
    assert route.call_count == 1
    if streaming and "usageMetadata" in body:
        assert observer.update_latest.await_args.args[0]["input_tokens"] == 8


def _form_parts(request: httpx.Request) -> dict[str, object]:
    message = BytesParser(policy=default_policy).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    )
    parts: dict[str, object] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = cast(bytes, part.get_payload(decode=True))
        filename = part.get_filename()
        value = (filename, part.get_content_type(), payload) if filename else payload.decode()
        key = str(name)
        if key in parts:
            previous = parts[key]
            parts[key] = [*previous, value] if isinstance(previous, list) else [previous, value]
        else:
            parts[key] = value
    return parts


def _speech_event(audio: bytes) -> bytes:
    return (
        "data: "
        + json.dumps({"type": "speech.audio.delta", "audio_data": base64.b64encode(audio).decode()})
        + "\n\n"
    ).encode()


def _speech_done() -> bytes:
    return (
        b'data: {"type":"speech.audio.done","usage":{"prompt_tokens":3,"completion_tokens":5}}\n\n'
    )


def _client(provider_id: str, model_id: str, **kwargs: Any) -> ProviderSpeechClient:
    provider = ProviderConfig(
        id=provider_id,
        name=provider_id,
        adapter=provider_id,
        base_url={
            "openrouter": OPENROUTER_BASE,
            "mistral": MISTRAL_BASE,
            "google": GOOGLE_BASE,
        }.get(provider_id, OPENAI_BASE),
        connections=[],
    )
    connection = ConnectionConfig(
        id="api-key",
        type="api_key",
        label="API Key",
        auth=AuthConfig(header="Authorization", prefix="Bearer "),
    )
    return ProviderSpeechClient(
        provider=provider, connection=connection, credential="sk-test", model_id=model_id, **kwargs
    )
