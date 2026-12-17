"""Tests for the Desktop speech server client (``desktop.speech.server_client``)."""

from __future__ import annotations

import asyncio
import io
import random
import threading
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from desktop.speech import server_client as server_client_module
from desktop.speech.capture import encode_wav
from desktop.speech.server_client import (
    DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES,
    MAX_ATTEMPTS,
    SpeechRequestCancelled,
    SpeechServerClient,
    SpeechServerError,
    SpeechServerInvalidResponse,
    SpeechServerRejected,
    SpeechServerUnreachable,
)
from tests.desktop.speech.speech_test_support import (
    Reply,
    ScriptedServer,
    connect_error,
    rpc_error,
    rpc_ok,
    uploaded_audio_part,
)

SERVER = "http://127.0.0.1:8421"
REMOTE_SERVER = "https://server.example.test"
# Captured before the autouse fixture replaces the seam.
_BACKOFF_DELAY = server_client_module._backoff_delay


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_client_module, "_backoff_delay", lambda _attempt: 0.0)


@pytest.fixture
def cancel() -> threading.Event:
    return threading.Event()


@pytest.fixture
def make_client(
    cancel: threading.Event,
) -> Iterator[Callable[..., SpeechServerClient]]:
    clients: list[SpeechServerClient] = []

    def factory(server: ScriptedServer, server_url: str = SERVER) -> SpeechServerClient:
        client = SpeechServerClient(
            f"{server_url}/", cancel=cancel, transport=httpx.MockTransport(server)
        )
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.close()


# -- Construction ----------------------------------------------------------------


def test_client_requires_a_server_url(cancel: threading.Event) -> None:
    with pytest.raises(ValueError):
        SpeechServerClient("  ", cancel=cancel)


def test_client_ignores_environment_proxies(
    cancel: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:9")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:9")
    context = server_client_module.ssl_context_for(SERVER)
    client_type = httpx.AsyncClient

    def create_client(**options: Any) -> httpx.AsyncClient:
        assert options["verify"] is context
        assert options["limits"].max_keepalive_connections == 0
        return client_type(**options)

    monkeypatch.setattr(httpx, "AsyncClient", create_client)

    with SpeechServerClient(f" {SERVER}/ ", cancel=cancel) as client:
        assert client.server_url == SERVER
        assert client._http.trust_env is False


def test_backoff_grows_exponentially_with_jitter_up_to_the_cap() -> None:
    assert 1.0 <= _BACKOFF_DELAY(0) < 2.0
    assert 2.0 <= _BACKOFF_DELAY(1) < 3.0
    assert _BACKOFF_DELAY(10) == server_client_module.MAX_BACKOFF_SECONDS


# -- Speech-to-text readiness ------------------------------------------------------


def test_speech_readiness_reports_a_usable_model(make_client: Callable[..., Any]) -> None:
    server = ScriptedServer(rpc_ok({"configured": True, "usable": True}))

    assert make_client(server).speech_readiness() is None
    assert str(server.requests[0].url) == f"{SERVER}/api/rpc"
    assert server.rpc_calls == [("task_model.status", {"task_type": "speech_to_text"})]


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        (rpc_ok({"configured": False, "usable": False}), "speech_to_text_unconfigured"),
        (rpc_ok({"configured": True, "usable": False}), "speech_to_text_unavailable"),
        (rpc_ok({"configured": True}), "speech_to_text_readiness_failed"),
        (rpc_ok(["not", "an", "object"]), "speech_to_text_readiness_failed"),
        (rpc_error("invalid_request"), "speech_to_text_readiness_failed"),
        (rpc_error("internal_error", status_code=500), "speech_to_text_readiness_failed"),
        (httpx.Response(200, content=b"<html>"), "speech_to_text_readiness_failed"),
        (httpx.Response(404), "speech_to_text_readiness_failed"),
    ],
)
def test_speech_readiness_reports_problems(
    make_client: Callable[..., Any], reply: httpx.Response, problem: str
) -> None:
    assert make_client(ScriptedServer(reply)).speech_readiness() == problem


def test_speech_readiness_reports_an_unreachable_server_after_retries(
    make_client: Callable[..., Any],
) -> None:
    server = ScriptedServer(*(connect_error() for _ in range(MAX_ATTEMPTS)))

    assert make_client(server).speech_readiness() == "server_unreachable"
    assert len(server.requests) == MAX_ATTEMPTS


def test_a_failed_http_worker_start_allows_the_next_request(
    make_client: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = ScriptedServer(rpc_ok({"configured": True, "usable": True}))
    client = make_client(server)

    def fail_start(thread: threading.Thread) -> None:
        raise RuntimeError("thread could not start")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        assert client.speech_readiness() == "server_unreachable"
    assert server.requests == []
    assert client.speech_readiness() is None
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    ("reply", "state"),
    [
        (rpc_ok({"state": "loading"}), "loading"),
        (rpc_error("method_not_found"), None),
        (connect_error(), None),
    ],
)
def test_speech_preparation_is_a_single_best_effort_request(
    make_client: Callable[..., Any], reply: Reply, state: str | None
) -> None:
    server = ScriptedServer(reply)

    assert make_client(server).prepare_transcription() == state
    assert server.rpc_calls == [("speech.prepare_transcription", {})]


# -- Transcription -----------------------------------------------------------------


@pytest.mark.parametrize("case", ["brief", "speech", "incompressible", "loopback"])
def test_transcribe_uploads_the_recording(make_client: Callable[..., Any], case: str) -> None:
    import av

    pcm = (b"\x00\x80\xff\x7f\x12\x00\x00\x00" + bytes(248)) * 320
    if case == "brief":
        pcm = pcm[:9600]
    if case == "incompressible":
        pcm = random.Random(42).randbytes(len(pcm))
    recording = encode_wav(pcm, 48_000)
    server = ScriptedServer(httpx.Response(200, json={"text": "turn on the lights"}))
    target = SERVER if case == "loopback" else REMOTE_SERVER

    transcript = make_client(server, target).transcribe(recording)

    assert transcript == "turn on the lights"
    request = server.requests[0]
    assert str(request.url) == f"{target}/api/speech/transcribe"
    assert request.headers["content-type"].startswith("multipart/form-data")
    media_type, contents = uploaded_audio_part(request)
    if case != "speech":
        assert b'name="file"; filename="recording.wav"' in request.content
        assert media_type == "audio/wav"
        assert contents == recording
        return
    assert b'name="file"; filename="recording.flac"' in request.content
    assert media_type == "audio/flac"
    assert b"Content-Type: audio/flac; vbot-source=pcm16-wav\r\n" in request.content
    assert len(request.content) < len(recording)
    with av.open(io.BytesIO(contents), mode="r") as encoded:
        stream = encoded.streams.audio[0]
        assert (stream.sample_rate, stream.channels) == (48_000, 1)
        assert b"".join(frame.to_ndarray().tobytes() for frame in encoded.decode(audio=0)) == pcm


def test_transcribe_accepts_another_container(make_client: Callable[..., Any]) -> None:
    server = ScriptedServer(httpx.Response(200, json={"text": ""}))

    transcript = make_client(server).transcribe(
        b"fLaC", filename="recording.flac", media_type="audio/flac"
    )

    assert transcript == ""
    assert b'filename="recording.flac"' in server.requests[0].content
    assert b"Content-Type: audio/flac" in server.requests[0].content


@pytest.mark.parametrize(
    ("reply", "delay"),
    [
        pytest.param(httpx.Response(429), 0.0, id="busy"),
        pytest.param(httpx.Response(429, headers={"Retry-After": "40"}), 40.0, id="retry-after"),
        pytest.param(
            httpx.Response(
                503,
                headers={"Retry-After": "NaN"},
                json={"ok": False, "error": {"code": "devices_unavailable"}},
            ),
            30.0,
            id="device-store-default-wait",
        ),
    ],
)
def test_transcribe_retries_retryable_failures(
    make_client: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    reply: httpx.Response,
    delay: float,
) -> None:
    waits: list[float] = []

    server = ScriptedServer(
        reply,
        connect_error(),
        httpx.Response(200, json={"text": "hi"}),
    )

    client = make_client(server)
    monkeypatch.setattr(client, "_wait_before_retry", waits.append)
    assert client.transcribe(b"audio") == "hi"
    assert len(server.requests) == 3
    assert waits == [delay, 0.0]


@pytest.mark.parametrize("status_code", [400, 409, 413, 422, 502, 503, 504])
def test_transcribe_does_not_retry_a_rejected_upload(
    make_client: Callable[..., Any], status_code: int
) -> None:
    server = ScriptedServer(httpx.Response(status_code))

    with pytest.raises(SpeechServerRejected) as raised:
        make_client(server).transcribe(b"audio")

    assert raised.value.error_code == "transcription_failed"
    assert raised.value.status_code == status_code
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError]
)
def test_transcribe_does_not_repeat_a_possibly_processed_upload(
    make_client: Callable[..., Any],
    failure: type[httpx.RequestError],
) -> None:
    server = ScriptedServer(failure("lost connection"))

    with pytest.raises(SpeechServerUnreachable):
        make_client(server).transcribe(b"audio")
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"transcript": "old key"}),
        httpx.Response(200, json=["text"]),
    ],
)
def test_transcribe_rejects_an_invalid_success_response(
    make_client: Callable[..., Any], reply: httpx.Response
) -> None:
    with pytest.raises(SpeechServerInvalidResponse) as raised:
        make_client(ScriptedServer(reply)).transcribe(b"audio")

    assert raised.value.error_code == "transcription_failed"


# -- Upload budget -------------------------------------------------------------------


def test_upload_budget_follows_the_server_limit_once(make_client: Callable[..., Any]) -> None:
    server = ScriptedServer(rpc_ok({"setting": {"value": 1_000_044}}))
    client = make_client(server)

    assert client.upload_budget_bytes() == 900_000
    assert client.wav_upload_budget_bytes() == 900_044
    assert server.rpc_calls == [("settings.get_path", {"path": "speech.upload_max_size_bytes"})]


@pytest.mark.parametrize(
    ("limit", "expected"), [(1, None), (44, None), (45, None), (46, 46), (100, 94)]
)
def test_wav_upload_budget_counts_the_header_once_and_honors_small_limits(
    make_client: Callable[..., Any], limit: int, expected: int | None
) -> None:
    client = make_client(ScriptedServer(*(rpc_ok({"setting": {"value": limit}}) for _ in range(2))))

    if expected is None:
        for budget in (client.wav_upload_budget_bytes, client.upload_budget_bytes):
            with pytest.raises(SpeechServerError) as raised:
                budget()
            assert raised.value.error_code == "speech_to_text_unavailable"
    else:
        assert client.wav_upload_budget_bytes() == expected
        assert client.upload_budget_bytes() == expected - 44


@pytest.mark.parametrize(
    "replies",
    [
        [rpc_error("invalid_request")],
        [rpc_ok({"setting": {"value": "big"}})],
        [rpc_ok({"setting": {"value": True}})],
        [rpc_ok({"setting": {"value": 0}})],
        [rpc_ok({})],
        [connect_error() for _ in range(MAX_ATTEMPTS)],
    ],
)
def test_upload_budget_falls_back_to_the_default_limit(
    make_client: Callable[..., Any], replies: list[Reply]
) -> None:
    client = make_client(ScriptedServer(*replies))

    assert client.upload_budget_bytes() == int((DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES - 44) * 0.9)


def test_upload_budget_asks_again_after_an_unreachable_server(
    make_client: Callable[..., Any],
) -> None:
    server = ScriptedServer(
        *[connect_error() for _ in range(MAX_ATTEMPTS)],
        rpc_ok({"setting": {"value": 1_000_044}}),
    )
    client = make_client(server)

    assert client.upload_budget_bytes() == int((DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES - 44) * 0.9)
    assert client.upload_budget_bytes() == 900_000
    assert client.upload_budget_bytes() == 900_000
    assert len(server.rpc_calls) == MAX_ATTEMPTS + 1


# -- Cancellation --------------------------------------------------------------------


def test_a_cancelled_client_sends_nothing(
    make_client: Callable[..., Any], cancel: threading.Event
) -> None:
    server = ScriptedServer()
    client = make_client(server)
    cancel.set()

    with pytest.raises(SpeechRequestCancelled):
        client.upload_budget_bytes()
    with pytest.raises(SpeechRequestCancelled):
        client.speech_readiness()
    assert client.prepare_transcription() is None
    assert server.requests == []


def test_cancellation_during_lossless_encoding_stops_before_upload(
    make_client: Callable[..., Any], cancel: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    import soundfile

    write = soundfile.SoundFile.buffer_write

    def cancel_after_write(encoder: Any, audio: bytes, *, dtype: str) -> None:
        write(encoder, audio, dtype)
        cancel.set()

    monkeypatch.setattr(soundfile.SoundFile, "buffer_write", cancel_after_write)
    server = ScriptedServer()
    client = make_client(server, REMOTE_SERVER)
    with pytest.raises(SpeechRequestCancelled):
        client.transcribe(encode_wav(bytes(96_000), 48_000))
    assert server.requests == []


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_cancellation_interrupts_a_retry_backoff(
    make_client: Callable[..., Any],
    cancel: threading.Event,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    waiting = threading.Event()

    def backoff(_attempt: int) -> float:
        waiting.set()
        return 30.0

    monkeypatch.setattr(server_client_module, "_backoff_delay", backoff)
    server = ScriptedServer(httpx.Response(429))
    client = make_client(server)
    errors: list[Exception] = []

    def transcribe() -> None:
        try:
            client.transcribe(b"audio")
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=transcribe)
    worker.start()
    try:
        assert waiting.wait(1)
        if stop == "cancel":
            cancel.set()
        else:
            client.close()
            assert not cancel.is_set()
        worker.join(1)
        assert not worker.is_alive()
    finally:
        cancel.set()
        worker.join(1)
    assert len(errors) == 1 and isinstance(errors[0], SpeechRequestCancelled)
    assert len(server.requests) == 1


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_cancellation_closes_an_in_flight_request_without_waiting_for_a_reply(
    cancel: threading.Event, stop: str
) -> None:
    started, request_closed = threading.Event(), threading.Event()
    failures: list[Exception] = []

    async def respond(_request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.Future()
        finally:
            request_closed.set()
        raise AssertionError("cancelled request resumed")

    with SpeechServerClient(
        SERVER, cancel=cancel, transport=httpx.MockTransport(respond)
    ) as client:

        def transcribe() -> None:
            try:
                client.transcribe(b"audio")
            except Exception as exc:
                failures.append(exc)

        worker = threading.Thread(target=transcribe)
        worker.start()
        try:
            assert started.wait(1)
            if stop == "cancel":
                cancel.set()
            else:
                client.close()
            assert request_closed.wait(1)
            worker.join(1)
            assert not worker.is_alive()
            assert len(failures) == 1
            assert isinstance(failures[0], SpeechRequestCancelled)
        finally:
            cancel.set()
            client.close()
            worker.join(1)


# -- Sign-in ---------------------------------------------------------------------------


class FakeAuthorization:
    """Hands out ``headers`` in turn; ``rejected`` answers whether a new one exists."""

    def __init__(self, *headers: str | None, renewable: bool) -> None:
        self._headers = list(headers)
        self.renewable = renewable
        self.rejections: list[tuple[str, str | None]] = []

    def header(self, server_url: str) -> str | None:
        return self._headers[0]

    def rejected(self, server_url: str, header: str | None) -> bool:
        self.rejections.append((server_url, header))
        if self.renewable and len(self._headers) > 1:
            self._headers.pop(0)
            return True
        return False


def _auth_required() -> httpx.Response:
    return httpx.Response(
        401, json={"ok": False, "error": {"code": "auth_required", "message": "Sign in"}}
    )


def _signed_in_client(
    server: ScriptedServer, authorization: FakeAuthorization, cancel: threading.Event
) -> SpeechServerClient:
    return SpeechServerClient(
        f"{SERVER}/",
        cancel=cancel,
        authorization=authorization,
        transport=httpx.MockTransport(server),
    )


def test_requests_carry_the_servers_credential(cancel: threading.Event) -> None:
    server = ScriptedServer(rpc_ok({"value": 1024}), httpx.Response(200, json={"text": "hi"}))
    authorization = FakeAuthorization("Bearer vbt_device", renewable=False)

    with _signed_in_client(server, authorization, cancel) as client:
        client.upload_budget_bytes()
        client.transcribe(b"audio")

    assert [request.headers.get("Authorization") for request in server.requests] == [
        "Bearer vbt_device",
        "Bearer vbt_device",
    ]


def test_a_refused_credential_is_replaced_once(cancel: threading.Event) -> None:
    server = ScriptedServer(_auth_required(), httpx.Response(200, json={"text": "hi"}))
    authorization = FakeAuthorization("Bearer vbl_old", "Bearer vbl_new", renewable=True)

    with _signed_in_client(server, authorization, cancel) as client:
        assert client.transcribe(b"audio") == "hi"

    assert authorization.rejections == [(SERVER, "Bearer vbl_old")]
    assert [request.headers.get("Authorization") for request in server.requests] == [
        "Bearer vbl_old",
        "Bearer vbl_new",
    ]


@pytest.mark.parametrize(
    ("headers", "renewable", "requests"),
    [
        pytest.param(("Bearer vbt_device",), False, 1, id="no-other-credential"),
        pytest.param(("Bearer vbl_old", "Bearer vbl_new"), True, 2, id="also-refused"),
    ],
)
def test_a_refusal_without_a_working_credential_fails_the_request(
    cancel: threading.Event, headers: tuple[str, ...], renewable: bool, requests: int
) -> None:
    server = ScriptedServer(*(_auth_required() for _ in range(requests)))
    authorization = FakeAuthorization(*headers, renewable=renewable)

    with (
        _signed_in_client(server, authorization, cancel) as client,
        pytest.raises(SpeechServerRejected) as raised,
    ):
        client.transcribe(b"audio")

    assert (raised.value.status_code, raised.value.rpc_code) == (401, "auth_required")
    assert len(server.requests) == requests
    # Every refusal is reported, so a lost sign-in reaches the window.
    assert [header for _url, header in authorization.rejections] == list(headers)
