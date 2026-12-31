"""Offline verification of the two GPT-Live wires against the verified wire facts."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from websockets.exceptions import ConnectionClosedError

from core.model_tasks._live_call import LiveCallSession
from core.model_tasks._live_openai import (
    CODEX_LIVE_HEADERS,
    ControlJoinError,
    OpenAIBackend,
    OpenAILiveWire,
    chunk_text,
    open_openai_live_wire,
)
from core.model_tasks._live_wire import (
    WireCaption,
    WireClosed,
    WireConnection,
    WireDelegation,
    WireProblem,
    WireSendError,
    WireStarted,
    WireToolCall,
    WireUsage,
)
from core.model_tasks.model_tasks import parse_task_model_target_id
from core.providers.errors import ProviderAuthError, ProviderOutcomeUnknownError
from core.providers.openai_subscription_auth import OPENAI_AUTH_CLAIM
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.token_getter import StaticTokenGetter
from core.tools.live import LiveToolHosts
from tests.core.model_tasks.model_tasks_test_support import task_http_transport

CODEX_CALLS_URL = (
    "https://chatgpt.com/backend-api/codex/realtime/calls?intent=quicksilver&architecture=avas"
)
PUBLIC_SESSIONS_URL = "https://api.openai.com/v1/live/sessions"
OFFER = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
ANSWER = "v=0\r\no=- answer\r\n"


def _subscription_token(account_id: str = "account-123") -> str:
    def encode(payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    claims = {OPENAI_AUTH_CLAIM: {"chatgpt_account_id": account_id}}
    return f"{encode({'alg': 'none'})}.{encode(claims)}."


def _runtime(token: str) -> SimpleNamespace:
    provider = ProviderConfig(
        id="openai",
        name="OpenAI",
        adapter="openai",
        base_url="https://api.openai.com/v1",
        connections=[
            ConnectionConfig(
                id="api-key",
                type="api_key",
                label="API Key",
                auth=AuthConfig(
                    header="Authorization", prefix="Bearer ", credential_key="OPENAI_API_KEY"
                ),
            ),
            ConnectionConfig(
                id="subscription",
                type="oauth",
                label="ChatGPT Plus/Pro",
                auth=AuthConfig(header="Authorization", prefix="Bearer ", credential_key=""),
                base_url="https://chatgpt.com/backend-api",
                mode="codex_responses",
            ),
        ],
    )
    return SimpleNamespace(
        providers=SimpleNamespace(get=lambda provider_id: provider),
        prepare_provider_http=lambda connection: (
            StaticTokenGetter(token),
            task_http_transport(connection),
        ),
    )


class FakeSocket:
    """A control WebSocket fed from a queue of frames; ``None`` ends it abruptly."""

    def __init__(self, frames: list[Any] | None = None) -> None:
        self.frames: asyncio.Queue[Any] = asyncio.Queue()
        for frame in frames or []:
            self.frames.put_nowait(frame)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> Any:
        frame = await self.frames.get()
        if frame is None or self.closed:
            raise ConnectionClosedError(None, None)
        return frame if isinstance(frame, str) else json.dumps(frame)

    async def send(self, message: str) -> None:
        if self.closed:
            raise ConnectionClosedError(None, None)
        event = json.loads(message)
        assert message == json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        self.sent.append(event)

    async def close(self) -> None:
        self.closed = True
        self.frames.put_nowait(None)


class FakeConnect:
    def __init__(self, socket: FakeSocket | None = None, error: Exception | None = None) -> None:
        self.socket = socket or FakeSocket()
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, url: str, **options: Any) -> FakeSocket:
        self.calls.append((url, options))
        if self.error is not None:
            raise self.error
        return self.socket


async def _collect(wire: OpenAILiveWire) -> list[Any]:
    return [event async for event in wire.events()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "voice", "selection", "context"),
    [
        (
            "gpt-live-1-codex",
            "cove",
            {"model": "gpt-live-1-codex", "audio": {"output": {"voice": "cove"}}},
            None,
        ),
        ("chatgpt-live", "auto", {}, '{"history": [{"role": "user", "text": "old task"}]}'),
        ("chatgpt-live", "juniper", {"audio": {"output": {"voice": "juniper"}}}, None),
    ],
)
@respx.mock
async def test_codex_call_uses_verified_route_and_joins_control_with_same_headers(
    model: str, voice: str, selection: dict[str, Any], context: str | None
) -> None:
    route = respx.post(CODEX_CALLS_URL).respond(
        201,
        text=ANSWER,
        headers={"content-type": "text/plain", "location": "/v1/realtime/calls/rtc_abc-123"},
    )
    connect = FakeConnect()
    token = _subscription_token()

    wire = await open_openai_live_wire(
        _runtime(token),
        parse_task_model_target_id(f"openai/{model}::subscription"),
        offer_sdp=OFFER,
        instructions="be brief",
        voice=voice,
        work_context=context,
        connect=connect,
    )

    request = route.calls[0].request
    body = json.loads(request.content)
    if context is not None:
        (item,) = body["session"].pop("initial_items")
        assert item["type"] == "message" and item["role"] == "assistant"
        (part,) = item["content"]
        assert part["type"] == "output_text" and context in part["text"]
    assert body == {
        "sdp": OFFER,
        "session": {
            **selection,
            "instructions": "be brief",
            "delegation": {"type": "client"},
        },
    }
    assert request.headers["authorization"] == f"Bearer {token}"
    assert request.headers["chatgpt-account-id"] == "account-123"
    for name, value in CODEX_LIVE_HEADERS.items():
        assert request.headers[name] == value
    assert {"session-id", "thread-id", "x-session-id"} <= set(request.headers)
    assert wire.call_id == "rtc_abc-123"
    assert wire.media == {"type": "webrtc", "sdp": ANSWER}
    assert wire.announces_as_user_input is False
    url, options = connect.calls[0]
    assert url == "wss://api.openai.com/v1/live/rtc_abc-123"
    control_headers = {key.lower(): value for key, value in options["additional_headers"].items()}
    assert control_headers["authorization"] == f"Bearer {token}"
    assert control_headers["chatgpt-account-id"] == "account-123"
    assert control_headers["session-id"] == request.headers["session-id"]
    assert options["ssl"] is not None


@pytest.mark.asyncio
@respx.mock
async def test_public_session_locks_the_page_data_channel_and_attaches_sideband():
    route = respx.post(PUBLIC_SESSIONS_URL).respond(
        201,
        json={
            "session": {"id": "live_123", "private": "hidden"},
            "transport": {"type": "webrtc", "sdp": ANSWER},
        },
    )
    connect = FakeConnect()

    wire = await open_openai_live_wire(
        _runtime("sk-test"),
        parse_task_model_target_id("openai/gpt-live-1::api-key"),
        offer_sdp=OFFER,
        instructions="be brief",
        voice=None,
        work_context='{"title":"Existing chat"}',
        connect=connect,
    )

    body = json.loads(route.calls[0].request.content)
    (item,) = body["session"].pop("input")
    assert item["type"] == "message" and item["role"] == "assistant"
    (part,) = item["content"]
    assert part["type"] == "output_text" and "Existing chat" in part["text"]
    assert body == {
        "session": {
            "model": "gpt-live-1",
            "instructions": "be brief",
            "delegation": {"type": "client"},
            "client": {"data_channel": {"allowed_client_events": [], "allowed_server_events": []}},
        },
        "transport": {"type": "webrtc", "sdp": OFFER},
    }
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-test"
    assert wire.call_id == "live_123"
    url, options = connect.calls[0]
    assert url == "wss://api.openai.com/v1/live/sessions/live_123/attach"
    assert options["additional_headers"]["Authorization"] == "Bearer sk-test"


@pytest.mark.asyncio
@respx.mock
async def test_a_hosted_backend_answers_delegations_with_vbot_function_tools():
    route = respx.post(PUBLIC_SESSIONS_URL).respond(
        201, json={"session": {"id": "live_1"}, "transport": {"sdp": ANSWER}}
    )
    overview = {
        "name": "overview",
        "description": "What runs.",
        "parameters": {"type": "object", "properties": {"agent": {"type": "string"}}},
    }

    await open_openai_live_wire(
        _runtime("sk-test"),
        parse_task_model_target_id("openai/gpt-live-1::api-key"),
        offer_sdp=OFFER,
        instructions="be brief",
        voice=None,
        backend=OpenAIBackend(
            model="gpt-6-luna", instructions="operate vBot", tools=[overview, {"name": "end_call"}]
        ),
        connect=FakeConnect(),
    )

    assert json.loads(route.calls[0].request.content)["session"]["delegation"] == {
        "type": "responses",
        "responses": {
            "model": "gpt-6-luna",
            "instructions": "operate vBot",
            "tools": [
                {"type": "function", **overview},
                {
                    "type": "function",
                    "name": "end_call",
                    "description": "",
                    "parameters": {"type": "object", "properties": {}},
                },
            ],
        },
    }


@pytest.mark.asyncio
async def test_hosted_backend_function_calls_run_once_and_continue_after_every_output():
    call_item = {
        "type": "function_call",
        "call_id": "fc_1",
        "name": "overview",
        "arguments": "{}",
    }
    socket = FakeSocket(
        [
            {
                "type": "response.output_item.done",
                "item": {**call_item, "status": "incomplete", "arguments": '{"draft": true}'},
            },
            {
                "type": "delegation.event",
                "event": {
                    "type": "delegation.output_item.done",
                    "item": {**call_item, "status": "incomplete", "call_id": "fc_abandoned"},
                },
            },
            {"type": "response.output_item.done", "item": {**call_item, "status": "completed"}},
            # The same call again, flat and wrapped, is not run twice.
            {"type": "response.function_call_arguments.done", **call_item},
            {
                "type": "delegation.event",
                "event": {"type": "delegation.function_call", **call_item},
            },
            {
                "type": "delegation.event",
                "event": {
                    "type": "delegation.function_call",
                    "call_id": "fc_2",
                    "name": "end_call",
                    "arguments": None,
                },
            },
            {"type": "response.output_item.done", "item": {"type": "message", "id": "m1"}},
        ]
    )
    wire = OpenAILiveWire(call_id="rtc_1", answer_sdp=ANSWER, socket=socket, dialect="public")
    events: list[Any] = []

    async def read() -> None:
        async for event in wire.events():
            events.append(event)

    reader = asyncio.create_task(read())
    async with asyncio.timeout(2):
        while len(events) < 2:
            await asyncio.sleep(0.005)
    await wire.deliver_result("fc_1", "Nothing runs.")
    sent_after_first = list(socket.sent)
    await wire.deliver_result("fc_2", "Hanging up.")
    await socket.close()
    async with asyncio.timeout(2):
        await reader

    assert [event for event in events if isinstance(event, WireToolCall)] == [
        WireToolCall(call_id="fc_1", name="overview", arguments="{}"),
        WireToolCall(call_id="fc_2", name="end_call", arguments=None),
    ]
    output = {"type": "function_call_output", "call_id": "fc_1", "output": "Nothing runs."}
    # The hosted backend continues once every call it made has an output.
    assert sent_after_first == [{"type": "response.item.create", "item": output}]
    assert socket.sent[1:] == [
        {
            "type": "response.item.create",
            "item": {"type": "function_call_output", "call_id": "fc_2", "output": "Hanging up."},
        },
        {"type": "response.create"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "error"),
    [
        (
            httpx.Response(201, text="not sdp", headers={"location": "/calls/rtc_1"}),
            ProviderOutcomeUnknownError,
        ),
        (httpx.Response(201, text=ANSWER), ProviderOutcomeUnknownError),
        (httpx.Response(401, json={"error": {"message": "denied"}}), ProviderAuthError),
    ],
    ids=["no-sdp", "no-call-id", "denied"],
)
@respx.mock
async def test_codex_creation_failures_are_never_replayed(response, error):
    route = respx.post(CODEX_CALLS_URL).mock(return_value=response)
    connect = FakeConnect()

    with pytest.raises(error):
        await open_openai_live_wire(
            _runtime(_subscription_token()),
            parse_task_model_target_id("openai/gpt-live-1-codex::subscription"),
            offer_sdp=OFFER,
            instructions="",
            voice=None,
            connect=connect,
        )

    assert route.call_count == 1
    assert connect.calls == []


@pytest.mark.asyncio
@respx.mock
async def test_subscription_token_without_account_is_rejected_before_creation():
    route = respx.post(CODEX_CALLS_URL).respond(201, text=ANSWER)

    with pytest.raises(ProviderAuthError):
        await open_openai_live_wire(
            _runtime("opaque-token"),
            parse_task_model_target_id("openai/gpt-live-1-codex::subscription"),
            offer_sdp=OFFER,
            instructions="",
            voice=None,
            connect=FakeConnect(),
        )
    assert route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_control_join_failure_reports_the_created_call():
    respx.post(PUBLIC_SESSIONS_URL).respond(
        201, json={"session": {"id": "live_9"}, "transport": {"sdp": ANSWER}}
    )

    with pytest.raises(ControlJoinError) as caught:
        await open_openai_live_wire(
            _runtime("sk-test"),
            parse_task_model_target_id("openai/gpt-live-1::api-key"),
            offer_sdp=OFFER,
            instructions="",
            voice=None,
            connect=FakeConnect(error=OSError("refused")),
        )
    assert caught.value.call_id == "live_9"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final", "expected"),
    [
        ({}, "Please check"),
        ({"transcript": None}, "Please check"),
        ({"transcript": "Corrected"}, "Corrected"),
    ],
)
async def test_codex_events_become_turn_captions_delegations_and_close(final, expected):
    socket = FakeSocket(
        [
            {"type": "session.started", "session": {"id": "rtc_1", "expires_at": 1790287137}},
            {"type": "session.input_audio.append", "audio": "AAAA"},
            {"type": "turn.created", "turn": {"id": "t1", "role": "user", "transcript": " Please"}},
            {"type": "input_transcript.added", "item": {"text": " check"}},
            {"type": "turn.delta", "turn_id": "t1", "delta": " check"},
            {"type": "turn.delta", "turn_id": "unknown", "delta": "x"},
            {
                "type": "delegation.created",
                "item": {
                    "id": "item_1",
                    "type": "delegation",
                    "content": [{"type": "input_text", "text": "Check whether the build passed"}],
                    "target": "client",
                },
            },
            {
                "type": "turn.done",
                "turn": {"id": "t1", "role": "user", **final},
            },
            {
                "type": "session.usage.updated",
                "usage": {"audio_duration_ms": 1200, "input_tokens": 32, "cache_read_tokens": 1},
            },
            {
                "type": "session.usage.updated",
                "usage": {"cache_read_tokens": 33, "cache_write_tokens": 65},
            },
            {"type": "session.usage.updated", "usage": {"input_tokens": 80}},
            {"type": "error", "error": {"code": "invalid_value", "message": "bad"}},
            "not json",
            {
                "type": "session.closed",
                "reason": "client_request",
                "usage": {
                    "audio_duration_ms": 1700,
                    "input_tokens": 10**400,
                    "output_tokens": 1_000_000_001,
                    "cost": 0.1,
                },
            },
            {"type": "turn.created", "turn": {"id": "late", "role": "user", "transcript": "x"}},
        ]
    )
    wire = OpenAILiveWire(call_id="rtc_1", answer_sdp=ANSWER, socket=socket, dialect="codex")

    assert await _collect(wire) == [
        WireStarted(expires_at=1790287137.0),
        WireCaption(role="user", text="Please", final=False),
        WireCaption(role="user", text="Please check", final=False),
        WireDelegation(delegation_id="item_1", request="Check whether the build passed"),
        WireCaption(role="user", text=expected, final=True, turn=1),
        WireUsage({"audio_duration_ms": 1200, "input_tokens": 32, "cache_read_tokens": 1}),
        WireUsage({"input_tokens": 32, "cache_read_tokens": 1}),
        WireUsage({"input_tokens": 80, "cache_read_tokens": 1}),
        WireProblem(code="invalid_value", message="bad"),
        WireClosed(
            reason="client_request",
            usage={
                "audio_duration_ms": 1700,
                "input_tokens": 80,
                "cache_read_tokens": 1,
                "cost": 0.1,
            },
            confirmed=True,
        ),
    ]


@pytest.mark.asyncio
async def test_public_events_split_captions_by_role_and_carry_no_request_text():
    socket = FakeSocket(
        [
            {"type": "session.input_transcript.delta", "delta": "Start two"},
            {"type": "session.input_transcript.delta", "delta": " terminals"},
            {
                "type": "session.delegation.created",
                "delegation": {"id": "del_1", "target": "client"},
            },
            {
                "type": "session.delegation.created",
                "delegation": {"id": "del_2", "target": "responses"},
            },
            {"type": "session.output_transcript.delta", "delta": "session.output_audio.delta"},
            {"delta": "session.input_audio.append", "type": "session.input_transcript.delta"},
            {"type": "session.closed", "reason": "close_requested", "usage": {"seconds": 12}},
        ]
    )
    wire = OpenAILiveWire(call_id="live_1", answer_sdp=ANSWER, socket=socket, dialect="public")

    assert await _collect(wire) == [
        WireCaption(role="user", text="Start two", final=False),
        WireCaption(role="user", text="Start two terminals", final=False),
        WireCaption(role="user", text="Start two terminals", final=True),
        WireDelegation(delegation_id="del_1", request=None),
        WireCaption(role="assistant", text="session.output_audio.delta", final=False),
        WireCaption(role="assistant", text="session.output_audio.delta", final=True),
        WireCaption(role="user", text="session.input_audio.append", final=False),
        WireCaption(role="user", text="session.input_audio.append", final=True),
        WireClosed(reason="close_requested", usage={"seconds": 12}, confirmed=True),
    ]


@pytest.mark.asyncio
async def test_lost_control_channel_ends_with_unconfirmed_close():
    wire = OpenAILiveWire(
        call_id="rtc_1", answer_sdp=ANSWER, socket=FakeSocket([None]), dialect="codex"
    )

    assert await _collect(wire) == [WireClosed(reason=None, usage=None, confirmed=False)]


@pytest.mark.asyncio
async def test_control_reattachment_keeps_turn_state_and_does_not_replay_commands():
    done = {
        "type": "turn.done",
        "event_id": "e1",
        "turn": {"id": "t0", "role": "assistant", "transcript": "OK"},
    }
    first = FakeSocket(
        [
            done,
            done,
            {"type": "turn.done", "turn": {"id": "empty", "role": "user"}},
            {"type": "turn.created", "turn": {"id": "t1", "role": "user", "transcript": "Hello"}},
            None,
        ]
    )
    second = FakeSocket(
        [
            {"type": "turn.done", "turn": {"id": "empty", "role": "user", "transcript": "Late"}},
            {"type": "turn.delta", "turn_id": "t1", "delta": " world"},
            done,
            {**done, "event_id": "e2"},
            {**done, "event_id": "e3", "turn": {**done["turn"], "id": "t2"}},
            {**done, "event_id": "e4", "turn": {**done["turn"], "transcript": "Revised"}},
            done,
            {"type": "session.closed", "reason": "client_request"},
        ]
    )
    reconnect = AsyncMock(return_value=second)
    wire = OpenAILiveWire(
        call_id="rtc_1", answer_sdp=ANSWER, socket=first, dialect="codex", reconnect=reconnect
    )
    await wire.deliver_result("d1", "Already delivered")
    assert await _collect(wire) == [
        WireCaption("assistant", "OK", final=True, turn=1),
        WireCaption("user", "", final=True, turn=1),
        WireCaption("user", "Hello", final=False),
        WireConnection(True),
        WireConnection(False),
        WireCaption("user", "Late", final=True, turn=1, late=True),
        WireCaption("user", "Hello world", final=False),
        WireCaption("assistant", "OK", final=True, turn=2),
        WireCaption("assistant", "Revised", final=True, turn=1, correction=True),
        WireClosed("client_request", None, confirmed=True),
    ]
    reconnect.assert_awaited_once()
    assert first.closed and not second.sent
    await wire.aclose()


@pytest.mark.asyncio
async def test_control_reconnect_has_a_finite_retry_budget(monkeypatch: pytest.MonkeyPatch):
    import core.model_tasks._live_openai as module

    monkeypatch.setattr(module, "_sleep", AsyncMock())
    reconnect = AsyncMock(side_effect=OSError("offline"))
    wire = OpenAILiveWire(
        call_id="rtc_1",
        answer_sdp=ANSWER,
        socket=FakeSocket([None]),
        dialect="codex",
        reconnect=reconnect,
    )
    assert await _collect(wire) == [WireConnection(True), WireClosed(None, None, confirmed=False)]
    assert reconnect.await_count == 3
    await wire.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_reattachment_rebuilds_token_headers_without_creating_another_call():
    route = respx.post(CODEX_CALLS_URL).respond(
        201, text=ANSWER, headers={"location": "/v1/realtime/calls/rtc_same"}
    )
    runtime = _runtime(_subscription_token())
    getter = AsyncMock(side_effect=[_subscription_token("old"), _subscription_token("new")])
    runtime.prepare_provider_http = lambda connection: (getter, task_http_transport(connection))
    connect = AsyncMock(
        side_effect=[
            FakeSocket([None]),
            FakeSocket([{"type": "session.closed", "reason": "client_request"}]),
        ]
    )
    wire = await open_openai_live_wire(
        runtime,
        parse_task_model_target_id("openai/gpt-live-1-codex::subscription"),
        offer_sdp=OFFER,
        instructions="test",
        voice="cove",
        connect=connect,
    )
    await _collect(wire)
    assert route.call_count == 1 and connect.await_count == 2
    first, second = connect.call_args_list
    assert first.args == second.args
    assert first.kwargs["additional_headers"]["chatgpt-account-id"] == "old"
    assert second.kwargs["additional_headers"]["chatgpt-account-id"] == "new"
    assert (
        first.kwargs["additional_headers"]["session-id"]
        == second.kwargs["additional_headers"]["session-id"]
    )
    await wire.aclose()


@pytest.mark.asyncio
async def test_closing_while_reattaching_retires_a_late_socket():
    entered, release = asyncio.Event(), asyncio.Event()
    late = FakeSocket()

    async def reconnect():
        entered.set()
        await release.wait()
        return late

    wire = OpenAILiveWire(
        call_id="rtc_1",
        answer_sdp=ANSWER,
        socket=FakeSocket([None]),
        dialect="codex",
        reconnect=reconnect,
    )
    events = asyncio.create_task(_collect(wire))
    await entered.wait()
    await wire.aclose()
    release.set()
    await asyncio.wait_for(events, 1)
    assert late.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["codex", "public"])
async def test_confirmed_live_call_closure_retires_its_control_socket(dialect: str):
    socket = FakeSocket(
        [{"type": "session.closed", "reason": "client_request", "usage": {"seconds": 12}}]
    )
    wire = OpenAILiveWire(call_id="rtc_1", answer_sdp=ANSWER, socket=socket, dialect=dialect)
    updates: list[dict[str, Any]] = []
    host: Any = SimpleNamespace(publish=updates.append, conversation=None)
    voice: Any = SimpleNamespace(agent_id="live-voice", session_id="voice-1", finish=AsyncMock())
    call = LiveCallSession(
        wire=wire,
        voice=voice,
        backend_factory=None,
        host=host,
        hosts=LiveToolHosts(),
        target="openai/test-live",
    )
    call.start()

    await asyncio.wait_for(call.wait_closed(), 1)
    await call.close()
    await call.abort()

    assert socket.closed
    assert [update for update in updates if update["type"] == "closed"] == [
        {"type": "closed", "reason": "client_request", "usage": {"seconds": 12}}
    ]


@pytest.mark.asyncio
async def test_codex_results_and_announcements_use_bounded_speakable_appends():
    socket = FakeSocket()
    wire = OpenAILiveWire(call_id="rtc_1", answer_sdp=ANSWER, socket=socket, dialect="codex")
    long_text = "Grüße " * 150

    await wire.deliver_result("item_1", long_text)
    await wire.announce("vBot update: done")
    await wire.request_close()

    results = [event for event in socket.sent if event["type"] == "delegation.context.append"]
    assert len(results) > 1
    for event in results:
        assert event["delegation_item_id"] == "item_1"
        assert event["channel"] == "speakable"
        assert len(event["content"][0]["text"].encode("utf-8")) <= 500
    assert "".join(event["content"][0]["text"] for event in results) == long_text.strip()
    assert socket.sent[-2] == {
        "type": "session.context.append",
        "channel": "speakable",
        "content": [{"type": "input_text", "text": "vBot update: done"}],
    }
    assert socket.sent[-1] == {"type": "session.close"}


@pytest.mark.asyncio
async def test_public_results_use_commentary_and_closed_socket_raises_send_error():
    socket = FakeSocket()
    wire = OpenAILiveWire(call_id="live_1", answer_sdp=ANSWER, socket=socket, dialect="public")

    await wire.deliver_result("del_1", "Two terminals started.")
    await wire.announce("vBot update: done")

    assert socket.sent == [
        {
            "type": "session.commentary.append",
            "delegation_id": "del_1",
            "content": "Two terminals started.",
        },
        {
            "type": "session.commentary.append",
            "delegation_id": None,
            "content": "vBot update: done",
        },
    ]
    await wire.aclose()
    with pytest.raises(WireSendError):
        await wire.request_close()


def test_chunk_text_respects_byte_budget_without_splitting_characters():
    text = "é" * 50 + "\t3456" + "é" * 45 + " \n\nparagraph " + "é" * 100 + " tail"
    chunks = chunk_text(text, 100)

    assert all(len(chunk.encode("utf-8")) <= 100 for chunk in chunks)
    assert "".join(chunks) == text
    assert chunk_text("   ", 100) == []
