"""Prepared Provider requests: built and encoded off the Event Loop, exact bytes and limits.

Every request path builds its payload in one request-body worker hop that also
encodes and checks the body, in the caller's context; retries resend those
bytes, and an established stream releases them.
"""

from __future__ import annotations

import asyncio
import gc
import gzip
import json
import threading
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any, override
from weakref import ref

import httpx
import httpx._content
import pytest
import respx

from core.attachments.images import PixelExactImageData
from core.providers import http
from core.providers.adapter import (
    request_body_recovery,
    request_input_budget,
    resolve_request_input_budget,
)
from core.providers.errors import ProviderError, ProviderRequestTooLargeError
from core.providers.http import PreparedRequest
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.providers import RequestInput
from core.providers.wire_profile import RequestRules
from core.utils.retry import caller_owns_retries

from . import anthropic_test_support as anthropic
from . import ollama_test_support as ollama
from . import openai_test_support as openai
from . import opencode_go_test_support as go
from . import openrouter_test_support as router_support
from . import wire_paths_test_support as paths
from .openai_compatible_test_support import (
    MODEL_ID,
    OPENAI_CONFIG,
    OPENAI_URL,
    SUCCESS_RESPONSE,
    collect,
    make_adapter,
    sse,
    sse_response,
)

_MESSAGES = [{"role": "user", "content": 'Grüße 😀 "quoted" \\ slash\n\tline end'}]
_MODES = pytest.mark.parametrize("streaming", [False, True], ids=["send", "stream"])
_BUDGET = RequestInput.measured(4321, estimated_change=21)


def _messages_sse() -> httpx.Response:
    return anthropic.sse_response(
        anthropic.sse(
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "ok"},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        )
    )


_STREAMING_PATHS = [
    pytest.param(paths.CHAT.streaming(paths.chat_sse), id="chat-stream"),
    pytest.param(paths.MESSAGES.streaming(lambda: _messages_sse()), id="messages-stream"),
    pytest.param(paths.PLATFORM.streaming(paths.responses_sse), id="platform-responses-stream"),
    pytest.param(paths.CODEX.streaming(paths.responses_sse), id="codex-sse-stream"),
    pytest.param(paths.OPENROUTER.streaming(paths.responses_sse), id="openrouter-stream"),
    pytest.param(
        paths.COPILOT_RESPONSES.streaming(paths.responses_sse), id="copilot-responses-stream"
    ),
    pytest.param(paths.COPILOT_MESSAGES_STREAM, id="copilot-messages-stream"),
    pytest.param(
        paths.GO_RESPONSES.streaming(lambda: go.success_response("responses", streaming=True)),
        id="go-responses-stream",
    ),
    pytest.param(
        paths.GO_MESSAGES.streaming(lambda: go.success_response("messages", streaming=True)),
        id="go-inner-messages-stream",
    ),
    pytest.param(paths.ZEN_GEMINI_STREAM, id="zen-gemini-stream"),
    pytest.param(
        paths.OLLAMA.streaming(lambda: ollama.ndjson(ollama.TEXT_RESPONSE)),
        id="ollama-native-stream",
    ),
]

_EVERY_HTTP_PATH = [
    pytest.param(paths.CHAT, id="chat-send"),
    pytest.param(paths.MESSAGES, id="messages-send"),
    pytest.param(paths.PLATFORM, id="platform-responses-send"),
    pytest.param(paths.CODEX, id="codex-sse-send"),
    pytest.param(paths.OPENROUTER, id="openrouter-send"),
    pytest.param(paths.COPILOT_RESPONSES, id="copilot-responses-send"),
    pytest.param(paths.COPILOT_MESSAGES, id="copilot-messages-send"),
    pytest.param(paths.GO_RESPONSES, id="go-responses-send"),
    pytest.param(paths.GO_MESSAGES, id="go-inner-messages-send"),
    pytest.param(paths.ZEN_RESPONSES, id="zen-responses-send"),
    pytest.param(paths.ZEN_GEMINI, id="zen-gemini-send"),
    pytest.param(paths.OLLAMA, id="ollama-native-send"),
    *_STREAMING_PATHS,
]


def _reply(streaming: bool) -> httpx.Response:
    if streaming:
        return sse_response(
            sse({"choices": [{"delta": {"content": "Hello!"}, "finish_reason": "stop"}]})
        )
    return httpx.Response(200, json=SUCCESS_RESPONSE)


async def _invoke(adapter: OpenAICompatibleAdapter, streaming: bool) -> None:
    if streaming:
        assert {"type": "content_delta", "text": "Hello!"} in await collect(adapter, _MESSAGES)
    else:
        assert await adapter.send(_MESSAGES, model_id=MODEL_ID) == SUCCESS_RESPONSE


def _httpx_json_bytes(payload: dict[str, Any]) -> bytes:
    return httpx.Request("POST", OPENAI_URL, json=payload).content


class _Preparation:
    """Records the thread and visible Chat budget of every payload build and body encoding.

    Every payload builder applies its request body rules once, last, so that
    call marks where the build ran. Replies built with ``json=`` must exist
    before :meth:`record` starts, or their encoding is recorded too.
    """

    def __init__(self, model_id: str = MODEL_ID) -> None:
        self.model_id = model_id
        self.builds: list[tuple[int, RequestInput]] = []
        self.encodings: list[int] = []
        self.hops = 0

    def record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        apply_body = RequestRules.apply_body
        encode = httpx._content.json_dumps
        hop = http._REQUEST_BODY_WORKERS.run

        def record_build(rules: RequestRules, payload: dict[str, Any]) -> None:
            budget = resolve_request_input_budget(self.model_id, -1)
            self.builds.append((threading.get_ident(), budget))
            apply_body(rules, payload)

        def record_encoding(*args: Any, **kwargs: Any) -> str:
            self.encodings.append(threading.get_ident())
            return encode(*args, **kwargs)

        async def count_hop(*args: Any, **kwargs: Any) -> Any:
            self.hops += 1
            return await hop(*args, **kwargs)

        monkeypatch.setattr(RequestRules, "apply_body", record_build)
        monkeypatch.setattr(httpx._content, "json_dumps", record_encoding)
        monkeypatch.setattr(http._REQUEST_BODY_WORKERS, "run", count_hop)

    @property
    def build_threads(self) -> list[int]:
        return [thread for thread, _budget in self.builds]


@pytest.mark.parametrize("path", _EVERY_HTTP_PATH)
@pytest.mark.asyncio
async def test_every_request_path_builds_and_encodes_off_the_event_loop_in_one_hop(
    monkeypatch: pytest.MonkeyPatch, path: paths.RequestPath
) -> None:
    """The build sees the caller's Chat budget, so it resolves the same output limit."""

    adapter = path.adapter()
    reply = path.success()
    preparation = _Preparation(path.model_id)
    try:
        with respx.mock:
            respx.post(path.url).mock(return_value=reply)
            preparation.record(monkeypatch)
            with request_input_budget(path.model_id, _BUDGET):
                await paths.request(adapter, path, {})
    finally:
        await adapter.aclose()

    ((build_thread, budget),) = preparation.builds
    assert build_thread != threading.get_ident()
    assert budget == _BUDGET
    assert preparation.encodings == [build_thread]
    assert preparation.hops == 1


@pytest.mark.asyncio
async def test_codex_websocket_request_is_built_continued_and_encoded_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One hop builds the request; a second chains it to the socket's continuation."""

    socket = openai.FakeCodexWebSocket(
        [[{"type": "response.completed", "response": openai.COMPLETED_RESPONSE}]]
    )
    adapter = openai.codex_adapter(
        responses_websocket_connect=openai.FakeCodexWebSocketConnector([socket]),
        model_lookup=openai.bundled_model_lookup(),
    )
    preparation = _Preparation(paths.CODEX.model_id)
    preparation.record(monkeypatch)
    try:
        with request_input_budget(paths.CODEX.model_id, _BUDGET):
            stream = adapter.stream(
                paths.HELLO, model_id=paths.CODEX.model_id, conversation_id="a:s"
            )
            [_ async for _ in stream]
    finally:
        await adapter.aclose()

    ((build_thread, budget),) = preparation.builds
    assert build_thread != threading.get_ident()
    assert budget == _BUDGET
    assert preparation.hops == 2
    assert [payload["type"] for payload in socket.sent_payloads] == ["response.create"]


@pytest.mark.parametrize("path", _STREAMING_PATHS)
@pytest.mark.asyncio
async def test_an_established_stream_releases_its_prepared_request(
    monkeypatch: pytest.MonkeyPatch, path: paths.RequestPath
) -> None:
    """Nothing resends the request once a delta arrived, so its payload and body are dropped."""

    prepared: list[PreparedRequest] = []
    initialize = PreparedRequest.__init__

    def capture(request: PreparedRequest, *args: Any) -> None:
        initialize(request, *args)
        prepared.append(request)

    adapter = path.adapter()
    reply = path.success()
    monkeypatch.setattr(PreparedRequest, "__init__", capture)
    try:
        with respx.mock:
            respx.post(path.url).mock(return_value=reply)
            stream = adapter.stream(paths.HELLO, model_id=path.model_id)
            try:
                await anext(stream)
                (request,) = prepared
                with pytest.raises(RuntimeError):
                    _ = request.payload
                with pytest.raises(RuntimeError):
                    _ = request.body
            finally:
                await stream.aclose()
    finally:
        await adapter.aclose()


class _TokenSource:
    """Issues a fresh token per header build and accepts one rejected-token refresh."""

    def __init__(self) -> None:
        self.issued: list[str] = []
        self.refreshes = 0

    async def __call__(self) -> str:
        self.issued.append(f"token-{len(self.issued) + 1}")
        return self.issued[-1]

    async def refresh_after_rejection(
        self, rejected_access_token: str, *, status_code: int, response_body: str
    ) -> str:
        assert (rejected_access_token, status_code) == (self.issued[-1], 401)
        self.refreshes += 1
        return "refreshed"


@_MODES
@pytest.mark.parametrize(
    ("first_reply", "recovery"),
    [
        pytest.param(lambda: httpx.Response(503), "transient", id="transient-retry"),
        pytest.param(lambda: httpx.Response(401), "oauth", id="oauth-refresh"),
        pytest.param(
            lambda: httpx.Response(400, text="Unsupported parameter: 'temperature'"),
            "sampling",
            id="sampling-fallback",
        ),
    ],
)
@pytest.mark.asyncio
async def test_retries_resend_bytes_encoded_off_loop_once_per_payload_revision(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, first_reply, recovery: str
) -> None:
    """Retries reuse the prepared bytes; only a sampling fallback rebuilds its new payload.

    The rebuild runs off the Event Loop in its own hop, like the first build.
    Headers, including the credential, are rebuilt for every attempt.
    """
    tokens = _TokenSource()
    preparation = _Preparation()
    replies = [first_reply(), _reply(streaming)]  # built before encodings are recorded
    async with make_adapter(token_getter=tokens) as adapter:
        with monkeypatch.context() as patched, respx.mock as router:
            preparation.record(patched)
            route = router.post(OPENAI_URL).mock(side_effect=replies)
            await _invoke(adapter, streaming)

    sampling = recovery == "sampling"
    assert len(preparation.encodings) == (2 if sampling else 1)
    assert threading.get_ident() not in preparation.encodings
    assert preparation.build_threads == preparation.encodings
    assert preparation.hops == len(preparation.encodings)
    first, retry = (call.request for call in route.calls)
    first_payload = json.loads(first.content)
    assert first.content == _httpx_json_bytes(first_payload)
    if sampling:
        assert "temperature" in first_payload
        first_payload.pop("temperature")
    assert retry.content == _httpx_json_bytes(first_payload)
    for request in (first, retry):
        assert request.headers.get_list("content-type") == ["application/json"]
        assert int(request.headers["content-length"]) == len(request.content)
    assert [request.headers["authorization"] for request in (first, retry)] == [
        f"Bearer {token}" for token in tokens.issued
    ]
    assert tokens.refreshes == (1 if recovery == "oauth" else 0)


@_MODES
@pytest.mark.parametrize(
    ("repair", "status"),
    [(False, 400), (True, 200), (True, 429)],
    ids=["refused", "repaired", "rate-limited-after-repair"],
)
@pytest.mark.asyncio
async def test_request_plans_and_rejections_release_the_image_check_without_cyclic_gc(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, repair: bool, status: int
) -> None:
    # A worker can still hold its arguments briefly after waking the caller.
    async def inline(function: Callable[..., Any], *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr(http._REQUEST_BODY_WORKERS, "run", inline)
    replies = [_reply(streaming) if status == 200 else httpx.Response(status, text="Refused")]
    if repair:
        replies.insert(0, httpx.Response(400, text="Unsupported parameter: 'temperature'"))
    async with make_adapter() as adapter:
        with respx.mock as router, caller_owns_retries():
            route = router.post(OPENAI_URL).mock(side_effect=replies)
            upload = adapter.image_upload_check(MODEL_ID, 32 * 1024**2, lambda *_: None)
            assert upload is not None
            retained = ref(upload)
            enabled = gc.isenabled()
            gc.disable()
            try:
                with request_body_recovery(MODEL_ID, None, upload=upload):
                    del upload
                    with nullcontext() if status == 200 else pytest.raises(ProviderError):
                        await _invoke(adapter, streaming)
                assert route.call_count == len(replies)
                assert retained() is None
            finally:
                if enabled:
                    gc.enable()


@_MODES
@pytest.mark.asyncio
async def test_declared_body_limit_counts_the_exact_wire_bytes_before_io(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    async with make_adapter() as adapter:
        with respx.mock as router:
            route = router.post(OPENAI_URL).mock(side_effect=lambda request: _reply(streaming))
            await _invoke(adapter, streaming)
            size = len(route.calls.last.request.content)

            monkeypatch.setattr(adapter, "request_body_limit", lambda model_id: size)
            await _invoke(adapter, streaming)
            monkeypatch.setattr(adapter, "request_body_limit", lambda model_id: size - 1)
            with pytest.raises(ProviderRequestTooLargeError) as exc_info:
                await _invoke(adapter, streaming)

    assert route.call_count == 2
    assert (exc_info.value.size_bytes, exc_info.value.max_bytes) == (size, size - 1)
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_lazy_http_fallback_checks_limits_without_encoding_obviously_small_bodies() -> None:
    screenshot = {"image_url": PixelExactImageData("data:image/png;base64,AAAA")}
    payload = {"input": [*_MESSAGES, screenshot, "\x00" * 2048, True, None, -(2**63), 1.5e-16]}
    expected = _httpx_json_bytes(payload)

    def plan(limit: int) -> http.RequestPlan:
        return http.RequestPlan(lambda: payload, body_limit=limit, lazy_body=True)

    prepared = await http.prepare_request(plan(512_000_000))
    with pytest.raises(RuntimeError, match="not encoded"):
        _ = prepared.body
    assert await prepared.encode_body() == expected

    size = len(expected)
    assert (await http.prepare_request(plan(size))).body == expected
    with pytest.raises(ProviderRequestTooLargeError) as rejected:
        await http.prepare_request(plan(size - 1))
    assert rejected.value.size_bytes == size


@pytest.mark.parametrize(
    ("path", "error_reply"),
    [
        pytest.param(paths.MESSAGES, None, id="messages-success"),
        pytest.param(
            paths.MESSAGES,
            {
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "Unsupported input image"},
            },
            id="messages-error",
        ),
        pytest.param(
            paths.RequestPath(
                router_support.openrouter_adapter,
                router_support.CHAT_URL,
                "openai/gpt-4o-mini",
                lambda: httpx.Response(200, json=router_support.CHAT_SUCCESS),
            ),
            {"error": {"code": 400, "message": "Unsupported input image"}, "choices": []},
            id="chat-error",
        ),
        pytest.param(paths.OPENROUTER, None, id="responses-success-with-null-error"),
        pytest.param(
            paths.OPENROUTER,
            {"object": "response", "status": "failed", "error": None},
            id="responses-failed",
        ),
        pytest.param(
            paths.RequestPath(
                go.go_adapter,
                go.GEMINI_URL,
                go.GEMINI_MODEL,
                lambda: go.success_response("gemini", streaming=False),
            ),
            {
                "error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "message": "Unsupported input image",
                }
            },
            id="gemini-error",
        ),
    ],
)
@pytest.mark.asyncio
async def test_encoding_fallback_confirms_only_an_accepted_json_reply(
    path: paths.RequestPath, error_reply: dict[str, Any] | None
) -> None:
    messages = (
        anthropic.COMPRESSIBLE_IMAGE_MESSAGES
        if path is paths.MESSAGES
        else [{"role": "user", "content": "a" * http.COMPRESSED_BODY_MIN_BYTES}]
    )
    expected_reply = path.success().json() if error_reply is None else error_reply
    if path is paths.OPENROUTER and error_reply is None:
        expected_reply["error"] = None
    async with path.adapter() as adapter:
        with respx.mock as router:
            route = router.post(path.url).mock(
                side_effect=[
                    httpx.Response(415, text="Unsupported input image"),
                    httpx.Response(200, json=expected_reply),
                    path.success(),
                ]
            )
            if error_reply is not None and path.url in {
                router_support.CHAT_URL,
                router_support.RESPONSES_URL,
            }:
                # OpenRouter can return a failed generation with HTTP 200.
                with pytest.raises(ProviderError):
                    await adapter.send(messages, model_id=path.model_id)
            else:
                reply = await adapter.send(messages, model_id=path.model_id)
                assert reply == expected_reply
            await adapter.send(messages, model_id=path.model_id)

    sent = [call.request for call in route.calls]
    assert [request.headers.get("content-encoding") for request in sent] == [
        "gzip",
        None,
        None if error_reply is None else "gzip",
    ]
    assert gzip.decompress(sent[0].content) == sent[1].content


class _CustomContentTypeAdapter(OpenAICompatibleAdapter):
    @override
    def _payload_request_headers(
        self, messages: list[dict[str, Any]], payload: Any
    ) -> dict[str, str]:
        return {"content-type": "application/test-request+json", "X-Test": "preserved"}


@_MODES
@pytest.mark.asyncio
async def test_prepared_body_keeps_a_request_content_type_case_insensitively(
    streaming: bool,
) -> None:
    async with _CustomContentTypeAdapter(OPENAI_CONFIG, "test-key") as adapter:
        with respx.mock as router:
            route = router.post(OPENAI_URL).mock(return_value=_reply(streaming))
            await _invoke(adapter, streaming)

    request = route.calls.last.request
    assert request.headers.get_list("content-type") == ["application/test-request+json"]
    assert request.headers["x-test"] == "preserved"


@_MODES
@pytest.mark.asyncio
async def test_cancelling_request_preparation_never_sends_late(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    encode = http._encode_json_body

    def blocked_encode(payload: dict[str, Any]) -> bytes:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        return encode(payload)

    monkeypatch.setattr(http, "_encode_json_body", blocked_encode)
    async with make_adapter() as adapter:
        with respx.mock(assert_all_called=False) as router:
            route = router.post(OPENAI_URL).mock(return_value=_reply(streaming))
            pending = asyncio.create_task(_invoke(adapter, streaming))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                pending.cancel()
                # Let cancellation reach the preparation await while blocked.
                await asyncio.sleep(0)
                assert not pending.done()
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            assert route.call_count == 0
