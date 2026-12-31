"""Offline verification of the Gemini Live wire against the verified wire facts."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response
from websockets.protocol import State

from core.database import write_bootstrap_marker
from core.model_tasks._live_google import GoogleLiveWire, open_google_live_wire
from core.model_tasks._live_google_session import GoogleSession
from core.model_tasks._live_results import LIVE_FOCUS_UPDATE
from core.model_tasks._live_wire import (
    PlaybackReceipt,
    WireAudio,
    WireCaption,
    WireClosed,
    WireConnection,
    WirePlaybackClear,
    WireProblem,
    WireStarted,
    WireToolCall,
    WireUsage,
    relay_media,
)
from core.model_tasks.model_tasks import parse_task_model_target_id
from core.model_tasks.task_execution import TaskUsage
from core.models.pricing import TokenPricing, TokenRates
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
)
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.token_getter import StaticTokenGetter
from core.usage import UsageRecorder
from tests.core.usage.usage_test_support import read_ledger

TARGET = "google/gemini-3.8-live::api-key"
INSTRUCTIONS = "Talk with the user."
TOOLS = [
    {
        "name": "open",
        "description": "Show something.",
        "parameters": {
            "type": "object",
            "properties": {"targets": {"type": "array", "items": {"type": "string"}}},
            "required": ["targets"],
            "additionalProperties": False,
        },
    }
]
SAMPLES = 2400  # one tenth of a second at 24 kHz


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _session(*, clock: Clock | None = None, playback: bool = True, **kwargs: Any) -> GoogleSession:
    session = GoogleSession(
        model_id="gemini-3.8-live",
        instructions=INSTRUCTIONS,
        voice=kwargs.pop("voice", "kore"),
        tools=kwargs.pop("tools", TOOLS),
        clock=clock or Clock(),
        **kwargs,
    )
    session.start()
    if playback:
        session.playback(PlaybackReceipt(1, 0, enabled=True))
    return session


def _audio(samples: int = SAMPLES, mime: str = "audio/pcm;rate=24000") -> dict:
    data = base64.b64encode(bytes(samples * 2)).decode("ascii")
    part = {"inlineData": {"mimeType": mime, "data": data}}
    return {"serverContent": {"modelTurn": {"parts": [part]}}}


def _said(text: str) -> dict:
    return {"serverContent": {"outputTranscription": {"text": text}}}


def _heard(text: str) -> dict:
    return {"serverContent": {"inputTranscription": {"text": text}}}


def _turn_complete(**extra: Any) -> dict:
    return {"serverContent": {"turnComplete": True, **extra}}


def _call(call_id: str, name: str = "open", args: Any = None) -> dict:
    call = {
        "id": call_id,
        "name": name,
        "args": {"targets": ["terminals"]} if args is None else args,
    }
    return {"toolCall": {"functionCalls": [call]}}


def _handle(handle: str = "h1") -> dict:
    return {"sessionResumptionUpdate": {"newHandle": handle, "resumable": True}}


def _announcements(commands: list[dict]) -> list[list[str]]:
    return [
        [part["text"] for part in command["clientContent"]["turns"][0]["parts"]]
        for command in commands
        if "clientContent" in command
    ]


# -- session ------------------------------------------------------------------


def test_setup_names_the_model_voice_thinking_transcripts_and_json_schema_tools():
    setup = _session(thinking_level="low", non_blocking_tools=True).setup()["setup"]

    assert setup["model"] == "models/gemini-3.8-live"
    assert setup["generationConfig"] == {
        "responseModalities": ["AUDIO"],
        "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "kore"}}},
        "thinkingConfig": {"thinkingLevel": "low"},
    }
    assert setup["systemInstruction"] == {"parts": [{"text": INSTRUCTIONS}]}
    assert setup["inputAudioTranscription"] == setup["outputAudioTranscription"] == {}
    assert setup["contextWindowCompression"] == {"slidingWindow": {}}
    assert setup["sessionResumption"] == {}
    # The typed ``parameters`` field rejects keywords the canonical schema uses.
    assert setup["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "open",
                    "description": "Show something.",
                    "parametersJsonSchema": TOOLS[0]["parameters"],
                    "behavior": "NON_BLOCKING",
                }
            ]
        }
    ]
    plain = _session(voice=None, tools=[]).setup()["setup"]
    assert "speechConfig" not in plain["generationConfig"]
    assert "thinkingConfig" not in plain["generationConfig"]
    assert "tools" not in plain


def test_a_model_turn_streams_audio_and_captions_and_finishes_them_once():
    session = _session()
    session.receive(_heard("What is"))
    heard = session.receive(_heard(" the time?"))
    first = session.receive(_audio())
    said = session.receive(_said("It is"))
    second = session.receive(
        {"serverContent": {**_audio()["serverContent"], "outputTranscription": {"text": " noon."}}}
    )
    done = session.receive(_turn_complete())

    assert heard.events == [WireCaption("user", "What is the time?", final=False)]
    # The model answers, so the user's turn is over.
    assert first.events[0] == WireCaption("user", "What is the time?", final=True)
    assert first.events[1] == WireAudio("turn_1", bytes(SAMPLES * 2), 1, 0)
    assert said.events == [WireCaption("assistant", "It is", final=False)]
    assert second.events == [
        WireAudio("turn_1", bytes(SAMPLES * 2), 1, SAMPLES),
        WireCaption("assistant", "It is noon.", final=False),
    ]
    assert done.events == [WireCaption("assistant", "It is noon.", final=True)]
    assert session.receive(_turn_complete()).events == []


def test_only_relay_audio_advances_the_playback_offset():
    session = _session()
    for mime in (
        "image/png",
        "audio/pcm;rate=16000",
        "audio/pcm;RATE=16000",
        'audio/pcm;rate="16000"',
    ):
        assert session.receive(_audio(mime=mime)).events == []
    for index, mime in enumerate(("audio/pcm", "audio/pcm;RATE=24000", 'Audio/L16; rate="24000"')):
        assert session.receive(_audio(mime=mime)).events == [
            WireAudio("turn_1", bytes(SAMPLES * 2), 1, index * SAMPLES)
        ]


def test_playback_starts_at_zero_after_skipping_disabled_audio():
    session = _session(playback=False)
    for generation in (1, 2):
        assert session.receive(_audio(480)).events == []
        session.playback(PlaybackReceipt(generation, 0, enabled=True))
        assert session.receive(_audio()).events == [
            WireAudio("turn_1", bytes(SAMPLES * 2), generation, 0)
        ]
        session.playback(PlaybackReceipt(generation, SAMPLES, enabled=False))


def test_microphone_audio_goes_out_at_the_relay_rate_only_while_attached():
    session = _session()

    assert session.audio(b"\x01\x00") == [
        {"realtimeInput": {"audio": {"data": "AQA=", "mimeType": "audio/pcm;rate=24000"}}}
    ]
    session.receive(_handle())
    session.detach()
    assert session.audio(b"\x01\x00") == []


def test_barge_in_clears_playback_and_later_audio_starts_a_new_generation():
    session = _session()
    session.receive(_audio())
    session.receive(_said("Once upon"))

    interrupted = session.receive({"serverContent": {"interrupted": True}})
    after = session.receive(_audio())

    assert interrupted.events == [
        WireCaption("assistant", "Once upon", final=True),
        WirePlaybackClear(2),
    ]
    assert after.events == [WireAudio("turn_2", bytes(SAMPLES * 2), 2, 0)]
    # A receipt for the cleared generation cannot hold the gate.
    session.receive(_turn_complete())
    session.playback(PlaybackReceipt(2, SAMPLES, enabled=True))
    assert _announcements(session.announce("vBot update")) == [["vBot update"]]


def test_function_calls_run_once_and_results_return_as_tool_responses():
    session = _session()

    called = session.receive(_call("c1"))
    repeated = session.receive(_call("c1"))
    answered = session.deliver("c1", "Opened.")

    assert called.events == [WireToolCall("c1", "open", {"targets": ["terminals"]})]
    assert repeated.events == []
    assert answered == [
        {
            "toolResponse": {
                "functionResponses": [
                    {"id": "c1", "name": "open", "response": {"output": "Opened."}}
                ]
            }
        }
    ]
    assert session.deliver("c1", "Again.") == []
    # The cancellation reaches the outstanding call and suppresses any late result.
    pending = session.receive(_call("c2")).events[0]
    session.receive({"toolCallCancellation": {"ids": ["c2", "c2", "c3", None]}})
    assert isinstance(pending, WireToolCall) and pending.withdrawn.is_set()
    assert session.deliver("c2", "Too late.") == []
    # A delayed replay after resuming still belongs to the same call.
    for index in range(300):
        session.receive(_call(f"other-{index}"))
        session.deliver(f"other-{index}", "Done.")
    session.detach()
    session.attach()
    assert session.receive(_call("c1")).events == []
    assert session.receive(_call("c2")).events == []
    assert session.receive(_call("c3")).events == []


@pytest.mark.parametrize(
    ("busy", "release"),
    [
        ([_said("Hi.")], [_turn_complete()]),
        (
            [{"voiceActivity": {"type": "ACTIVITY_START"}}],
            [{"voiceActivity": {"type": "ACTIVITY_END"}}],
        ),
        # The answer to the result is a model turn of its own.
        ([_call("c1")], ["deliver", _turn_complete()]),
        ([_audio(), _turn_complete()], ["drained"]),
    ],
    ids=["model-speaking", "user-speaking", "call-waiting", "playback-undrained"],
)
def test_announcements_wait_for_an_idle_conversation_and_go_out_as_one_user_turn(busy, release):
    session = _session()
    for message in busy:
        session.receive(message)

    assert session.announce("First.") == []
    assert session.announce("Second.") == []

    commands: list[dict] = []
    for message in release:
        if message == "deliver":
            commands += session.deliver("c1", "Done.")
        elif message == "drained":
            commands += session.playback(PlaybackReceipt(1, SAMPLES, enabled=True)).commands
        else:
            commands += session.receive(message).commands
    assert _announcements(commands) == [["First.", "Second."]]
    assert commands[-1]["clientContent"]["turnComplete"] is True


@pytest.mark.parametrize("turn", ["user", "speech-ended", "model"])
def test_focus_change_discards_old_announcements_and_refuses_the_previous_turns_calls(
    turn: str,
) -> None:
    session = _session()
    if turn == "model":
        session.receive(_said("Checking"))
    else:
        session.receive({"voiceActivity": {"type": "ACTIVITY_START"}})
        if turn == "user":
            session.receive(_heard("Old request"))
        else:
            session.receive({"voiceActivity": {"type": "ACTIVITY_END"}})
    if turn != "speech-ended":
        assert not session.announce("Old update")
    session.focus_changed()
    assert not session.announce("New selection")
    if turn == "user":
        assert not session.receive({"voiceActivity": {"type": "ACTIVITY_END"}}).commands

    stale = session.receive(_call("c1", "live_session", {"action": "stop"}))
    assert not stale.events
    response = stale.commands[0]["toolResponse"]["functionResponses"][0]
    assert response["id"] == "c1" and "focus_changed" in response["response"]["output"]
    assert not session.receive(_turn_complete(interactionStatus="IN_PROGRESS")).commands
    assert _announcements(session.receive(_turn_complete()).commands) == [["New selection"]]
    assert not session.receive(_call("c1")).events
    assert session.receive(_call("c2", "live_session", {"action": "status"})).events == [
        WireToolCall("c2", "live_session", {"action": "status"})
    ]


def test_a_stalled_turn_stops_blocking_and_extended_thinking_keeps_its_turn_open():
    clock = Clock()
    session = _session(clock=clock)
    session.receive(_said("Let me check."))
    filler = session.receive(_turn_complete(interactionStatus="IN_PROGRESS"))
    assert filler.events == [WireCaption("assistant", "Let me check.", final=True)]
    assert session.announce("vBot update") == []
    assert session.next_deadline() == 160.0

    clock.now = 159.0
    assert session.tick().commands == []
    clock.now = 160.0
    assert _announcements(session.tick().commands) == [["vBot update"]]


def test_usage_sums_every_turn_and_counts_thoughts_as_output():
    session = _session()
    assert (
        session.receive(
            {"usageMetadata": {"promptTokenCount": False, "responseTokenCount": -1}}
        ).events
        == []
    )
    zero = {"input_tokens": 0, "output_tokens": 0}
    assert session.receive(
        {"usageMetadata": {"promptTokenCount": 0, "responseTokenCount": 0}}
    ).events == [WireUsage(zero)]
    assert session.finish()[-1].usage == zero

    session = _session()
    first = session.receive(
        {
            "usageMetadata": {
                "promptTokenCount": 500,
                "responseTokenCount": 50,
                "cachedContentTokenCount": 501,
                "thoughtsTokenCount": 40,
            }
        }
    )
    second = session.receive(
        {
            "usageMetadata": {
                "promptTokenCount": 600,
                "responseTokenCount": 10,
                "toolUsePromptTokenCount": None,
                "thoughtsTokenCount": None,
                "cachedContentTokenCount": 0,
            }
        }
    )

    assert first.events == [
        WireUsage({"input_tokens": 500, "output_tokens": 90, "reasoning_tokens": 40})
    ]
    totals = {
        "input_tokens": 1100,
        "output_tokens": 100,
        "reasoning_tokens": 40,
        "cache_read_tokens": 0,
    }
    assert second.events == [WireUsage(totals)]
    assert session.receive({"usageMetadata": {}}).events == []
    # The prompt still counts when an impossible component spoils the output.
    assert session.receive(
        {
            "usageMetadata": {
                "promptTokenCount": 3,
                "responseTokenCount": 10,
                "thoughtsTokenCount": 1_000_000_001,
            }
        }
    ).events == [WireUsage({**totals, "input_tokens": 1103, "incomplete_token_usage": True})]
    assert session.finish()[-1].usage == {
        **totals,
        "input_tokens": 1103,
        "incomplete_token_usage": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("partial", "output_rate", "counters", "amount"),
    [
        ({"totalTokenCount": 70, "responseTokenCount": 20}, 2, (250, 30, None), 0.00031),
        ({"totalTokenCount": 70, "promptTokenCount": 50}, 2, (250, 30, None), 0.00031),
        ({"totalTokenCount": 70}, 1, (200, 10, 70), 0.00028),
        ({"totalTokenCount": 70}, 2, (200, 10, 70), None),
        ({"totalTokenCount": 0}, 2, (200, 10, None), 0.00022),
        ({"promptTokenCount": 50}, 2, (250, 10, None), None),
        ({"totalTokenCount": 70, "promptTokenCount": -1}, 1, (200, 10, None), None),
        (
            {"totalTokenCount": 70, "promptTokenCount": 0, "responseTokenCount": 0},
            1,
            (200, 10, None),
            None,
        ),
    ],
)
async def test_partial_turn_usage_never_prices_a_subtotal_as_the_whole_call(
    tmp_path: Path, partial, output_rate, counters, amount
):
    write_bootstrap_marker(tmp_path)
    path = tmp_path / "model-usage.db"
    rates = TokenPricing("test", TokenRates(input=1, output=output_rate))
    recorder = UsageRecorder(path, pricing_lookup=lambda _: rates)
    complete = {"promptTokenCount": 200, "responseTokenCount": 10, "totalTokenCount": 210}
    try:
        for reports in ((complete, partial), (partial, complete)):
            accounting = TaskUsage(recorder, "live_voice", parse_task_model_target_id(TARGET))
            call_id = await accounting.start()
            session = _session()
            for report in reports:
                step = session.receive({**_turn_complete(), "usageMetadata": report})
                for event in step.events:
                    if isinstance(event, WireUsage):
                        await accounting.update(call_id, event.usage)
            final = session.finish()[-1]
            assert isinstance(final, WireClosed)
            await accounting.finish(call_id, usage=final.usage)
    finally:
        recorder.close()
    reopened = UsageRecorder(path)
    try:
        _, records = read_ledger(reopened)
        assert len(records) == 2
        for record in records:
            usage = record.usage
            assert (
                usage["input_tokens"],
                usage["output_tokens"],
                usage.get("unclassified_tokens"),
            ) == counters
            assert usage["cost"]["amount_usd"] == amount
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("messages", "code", "resumes", "closed"),
    [
        ([_handle()], 1006, True, WireClosed(None, None, confirmed=False)),
        ([_handle()], 1011, True, None),
        ([_handle()], 1012, True, None),
        ([_handle()], 1013, True, None),
        ([], 1006, False, WireClosed(None, None, confirmed=False)),
        ([_handle()], 1000, False, WireClosed(None, None, confirmed=False)),
        (
            [_handle(), {"goAway": {"timeLeft": "50s"}}],
            1000,
            True,
            WireClosed("max_duration", None, confirmed=True),
        ),
        ([_handle()], 1007, False, None),
    ],
    ids=[
        "dropped",
        "internal-error",
        "restart",
        "overload",
        "no-handle",
        "normal-close",
        "go-away",
        "setup-error",
    ],
)
def test_connection_ends_decide_between_resuming_and_closing(messages, code, resumes, closed):
    session = _session()
    for message in messages:
        session.receive(message)

    assert session.resumes_after(code) is resumes
    events = session.finish(code=code, reason="Internal error encountered.")
    if closed is None:
        # Error closes report the server's reason and end the call.
        assert events == [
            WireProblem(f"close_{code}", "Internal error encountered.", fatal=True),
            WireClosed("provider_error", None, confirmed=True),
        ]
    else:
        assert events == [closed]


# -- socket wire ----------------------------------------------------------------


class FakeSocket:
    """A Live WebSocket fed from a queue: frames, close errors, ``None`` for a bare end."""

    def __init__(self, *frames: Any, setup_complete: bool = True) -> None:
        self.frames: asyncio.Queue[Any] = asyncio.Queue()
        if setup_complete:
            self.push({"setupComplete": {}})
        for frame in frames:
            self.push(frame)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def push(self, frame: Any) -> None:
        self.frames.put_nowait(frame)

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> Any:
        return await self.recv()

    async def recv(self) -> Any:
        frame = await self.frames.get()
        if isinstance(frame, BaseException):
            raise frame
        if frame is None or self.closed:
            raise ConnectionClosedError(None, None)
        # Gemini sends its JSON in binary frames.
        return frame if isinstance(frame, str | bytes) else json.dumps(frame).encode()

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
    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, url: str, **options: Any) -> FakeSocket:
        self.calls.append((url, options))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, FakeSocket)
        return outcome


def _runtime() -> SimpleNamespace:
    provider = ProviderConfig(
        id="google",
        name="Google AI Studio",
        adapter="google",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        connections=[
            ConnectionConfig(
                id="api-key",
                type="api_key",
                label="API Key",
                auth=AuthConfig(header="x-goog-api-key", prefix="", credential_key=""),
            )
        ],
    )
    return SimpleNamespace(
        providers=SimpleNamespace(get=lambda provider_id: provider),
        prepare_provider_http=lambda connection: (StaticTokenGetter("google-key"), None),
    )


def _closed(code: int, reason: str) -> ConnectionClosedError:
    return ConnectionClosedError(Close(code, reason), None)


def _rejected(status: int, body: bytes = b'{"error":{"message":"denied"}}') -> InvalidStatus:
    return InvalidStatus(Response(status, "Rejected", Headers(), body))


async def _open(connect: FakeConnect, **kwargs: Any) -> GoogleLiveWire:
    return await open_google_live_wire(
        _runtime(),
        parse_task_model_target_id(TARGET),
        instructions=INSTRUCTIONS,
        voice=kwargs.pop("voice", "kore"),
        tools=kwargs.pop("tools", TOOLS),
        connect=connect,
        **kwargs,
    )


async def _until(events: list[Any], kind: type, count: int = 1) -> None:
    async with asyncio.timeout(2):
        while sum(isinstance(event, kind) for event in events) < count:
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_open_joins_with_the_api_key_header_and_returns_after_setup_completes():
    socket = FakeSocket()
    connect = FakeConnect(socket)

    wire = await _open(connect, thinking_level="low")

    url, options = connect.calls[0]
    assert url == (
        "wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    )
    assert options["additional_headers"]["x-goog-api-key"] == "google-key"
    assert options["max_size"] == 16 * 1024 * 1024
    assert options["ssl"] is not None
    assert socket.sent[0]["setup"]["model"] == "models/gemini-3.8-live"
    assert socket.sent[0]["setup"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert re.fullmatch(r"live_[a-z0-9]{16}", wire.call_id)
    assert wire.media == relay_media()
    assert wire.announces_as_user_input is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error", "retryable"),
    [
        (
            _closed(1007, "API key not valid. Please pass a valid API key."),
            ProviderAuthError,
            False,
        ),
        (_closed(1008, "models/x is not found for API version v1beta"), ProviderError, False),
        (_closed(1007, "Thinking level is not supported for this model."), ProviderError, False),
        (_closed(1011, "Quota exceeded for metric ..., limit: 0, model: x"), ProviderError, False),
        (
            _closed(1011, "You exceeded your current quota. Please retry in 7s."),
            ProviderRateLimitError,
            True,
        ),
        (_closed(1011, "Internal error encountered."), ProviderError, True),
        (ConnectionClosedError(None, None), NetworkError, True),
    ],
    ids=[
        "invalid-key",
        "unknown-model",
        "invalid-setup",
        "zero-limit",
        "throttled",
        "internal",
        "dropped",
    ],
)
async def test_setup_closes_are_classified_with_the_adapter_status_policy(
    failure, error, retryable
):
    socket = FakeSocket(failure, setup_complete=False)

    with pytest.raises(error) as caught:
        await _open(FakeConnect(socket))

    assert type(caught.value) is error
    assert caught.value.retryable is retryable
    if error is ProviderRateLimitError:
        assert caught.value.retry_after == 7
    assert socket.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (_rejected(403), ProviderAuthError),
        (_rejected(429), ProviderRateLimitError),
        (_rejected(404), ProviderError),
        (OSError("refused"), NetworkError),
        (TimeoutError(), NetworkError),
    ],
    ids=["403", "429", "404", "refused", "timeout"],
)
async def test_handshake_failures_map_to_provider_errors(failure, error):
    with pytest.raises(error):
        await _open(FakeConnect(failure))


@pytest.mark.asyncio
async def test_socket_messages_are_normalized_and_the_wire_answers_on_the_socket():
    socket = FakeSocket()
    wire = await _open(FakeConnect(socket))
    events: list[Any] = []

    async def read() -> None:
        async for event in wire.events():
            events.append(event)

    reader = asyncio.create_task(read())
    socket.push("not json")
    socket.push(b"\xff")
    socket.push(_call("c1"))
    await _until(events, WireToolCall)
    await wire.send_audio(b"\x01\x00")
    await wire.deliver_result("c1", "Done.")
    await wire.request_close()
    async with asyncio.timeout(2):
        await reader

    assert events == [
        WireStarted(expires_at=None),
        WireToolCall("c1", "open", {"targets": ["terminals"]}),
        WireClosed(reason=None, usage=None, confirmed=False),
    ]
    assert [next(iter(command)) for command in socket.sent[1:]] == ["realtimeInput", "toolResponse"]


@pytest.mark.asyncio
async def test_a_stalled_caption_finishes_before_the_next_turn():
    clock, socket = Clock(), FakeSocket(_said("First."))
    wire = await _open(FakeConnect(socket), clock=clock)
    events = wire.events()
    assert await anext(events) == WireStarted(None)
    assert await anext(events) == WireCaption("assistant", "First.", final=False)

    clock.now += 60
    await wire.announce("Next")
    await _until(socket.sent, dict, 2)
    socket.push(_said("Second."))
    socket.push(None)
    assert [event async for event in events] == [
        WireCaption("assistant", "First.", final=True),
        WireCaption("assistant", "Second.", final=False),
        WireCaption("assistant", "Second.", final=True),
        WireClosed(None, None, confirmed=False),
    ]


@pytest.mark.asyncio
async def test_cancelling_a_planned_resume_before_the_swap_closes_the_new_socket():
    first, second = FakeSocket(), FakeSocket(setup_complete=False)
    wire = await _open(FakeConnect(first, second))
    events = wire.events()
    assert await anext(events) == WireStarted(None)
    first.push(_handle())
    first.push({"goAway": {"timeLeft": "3s"}})
    reader = asyncio.ensure_future(anext(events))
    await _until(second.sent, dict)

    # Hold the swap while the second connection completes setup.
    async with wire._lock:
        second.push({"setupComplete": {}})
        while not second.frames.empty():
            await asyncio.sleep(0)
        assert wire._session.next_deadline() is None
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
    await wire.aclose()
    assert first.closed and second.closed


@pytest.mark.asyncio
async def test_go_away_moves_the_idle_session_to_a_resumed_connection_unnoticed():
    first, second = FakeSocket(), FakeSocket()
    wire = await _open(FakeConnect(first, second))
    await wire.update_playback(PlaybackReceipt(1, 0, enabled=True))
    events: list[Any] = []

    async def read() -> None:
        async for event in wire.events():
            events.append(event)

    reader = asyncio.create_task(read())
    first.push(_handle("h1"))
    first.push({"goAway": {"timeLeft": "50s"}})
    async with asyncio.timeout(2):
        while not first.closed:
            await asyncio.sleep(0.005)
    second.push(_said("Still here."))
    second.push(_turn_complete())
    await _until(events, WireCaption)
    await wire.announce("vBot update")
    await wire.request_close()
    async with asyncio.timeout(2):
        await reader

    assert second.sent[0]["setup"]["sessionResumption"] == {"handle": "h1"}
    assert _announcements(second.sent) == [["vBot update"]]
    assert not any(isinstance(event, WireConnection) for event in events)
    assert events[-1] == WireClosed(reason=None, usage=None, confirmed=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", ["unsent", "playback", "unknown", "accepted", "sent", "switch"])
async def test_resumption_replays_only_announcement_batches_never_passed_to_the_socket(attempt):
    class InterruptedSocket(FakeSocket):
        state = State.OPEN

        @override
        async def send(self, message: str) -> None:
            if "clientContent" in json.loads(message):
                assert "run-" not in message
                if attempt in {"unknown", "switch", "accepted"}:
                    if attempt == "accepted":
                        await super().send(message)
                    raise _closed(1006, "unknown")
            await super().send(message)

    first = InterruptedSocket(_handle(), _said("Speaking"))
    second = FakeSocket()
    wire = await _open(FakeConnect(first, second))
    events = wire.events()
    assert await anext(events) == WireStarted(None)
    if attempt == "playback":
        await wire.update_playback(PlaybackReceipt(1, 0, enabled=True))
        first.push(_audio())
    assert await anext(events) == WireCaption("assistant", "Speaking", final=False)
    if attempt == "switch":
        await wire.announce(LIVE_FOCUS_UPDATE)
    else:
        await wire.announce("First", notice_id="run-1")
    await wire.announce("Second", notice_id="run-2")
    if attempt in {"unsent", "playback"}:
        first.state = State.CLOSED
    first.push(_turn_complete())
    if attempt == "playback":
        assert isinstance(await anext(events), WireAudio)
        assert await anext(events) == WireCaption("assistant", "Speaking", final=True)
        cleared = await wire.update_playback(PlaybackReceipt(1, 0, enabled=False, cleared=True))
        assert cleared == [WirePlaybackClear(2)]
    first.push(_closed(1006, ""))
    if attempt == "switch":
        warning = await anext(events)
        assert isinstance(warning, WireProblem) and warning.code == "notification_failed"
        assert warning.notice_ids == ("run-2",)
        problem = await anext(events)
        assert isinstance(problem, WireProblem) and problem.fatal
        assert not any(
            isinstance(event, WireConnection) for event in [event async for event in events]
        )
        assert not second.sent
        await wire.aclose()
        return
    if attempt in {"unknown", "accepted"}:
        problem = await anext(events)
        assert isinstance(problem, WireProblem) and not problem.fatal
        assert problem.code == "notification_failed"
        assert problem.notice_ids == ("run-1", "run-2")
    if attempt != "playback":
        assert await anext(events) == WireCaption("assistant", "Speaking", final=True)
    assert await anext(events) == WireConnection(True)
    assert await anext(events) == WireConnection(False)
    assert second.sent[0]["setup"]["sessionResumption"] == {"handle": "h1"}
    assert _announcements(first.sent) == (
        [["First", "Second"]] if attempt in {"sent", "accepted"} else []
    )
    await wire.announce("Third")
    second.push(_turn_complete())
    second.push(_closed(1000, ""))
    assert [event async for event in events] == [WireClosed(None, None, confirmed=False)]
    await wire.aclose()
    expected = [["First", "Second"]] if attempt in {"unsent", "playback"} else []
    assert _announcements(second.sent) == [*expected, ["Third"]]


@pytest.mark.asyncio
async def test_a_dropped_connection_resumes_and_sends_results_held_while_detached():
    first = FakeSocket()
    blocked = asyncio.Event()

    class SlowSocket(FakeSocket):
        @override
        async def send(self, message: str) -> None:
            await blocked.wait()
            await super().send(message)

    second = SlowSocket()
    wire = await _open(FakeConnect(first, second))
    events: list[Any] = []

    async def read() -> None:
        async for event in wire.events():
            events.append(event)

    reader = asyncio.create_task(read())
    first.push(_handle("h1"))
    first.push(_call("c1"))
    await _until(events, WireToolCall)
    first.push(_closed(1006, ""))
    await _until(events, WireConnection)
    await wire.deliver_result("c1", "Opened.")
    blocked.set()
    await _until(events, WireConnection, 2)
    await wire.request_close()
    async with asyncio.timeout(2):
        await reader

    assert [event for event in events if isinstance(event, WireConnection)] == [
        WireConnection(reconnecting=True),
        WireConnection(reconnecting=False),
    ]
    assert first.sent[1:] == []
    assert second.sent[0]["setup"]["sessionResumption"] == {"handle": "h1"}
    assert second.sent[1]["toolResponse"]["functionResponses"][0]["id"] == "c1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disconnect", "failure", "code", "delay"),
    [
        (1006, _rejected(403, b"private"), "access_denied", None),
        (1011, _rejected(429), "rate_limited", None),
        (1012, _closed(1007, "API key not valid. private"), "access_denied", None),
        (1013, _closed(1008, "models/private is not found"), "model_unavailable", None),
        (1011, _closed(1011, "Quota exceeded. Please retry in 7s."), "rate_limited", 7),
    ],
)
async def test_failed_resume_reports_the_last_rejection_without_provider_details(
    disconnect, failure, code, delay, caplog
):
    first = FakeSocket(_handle("private"), _closed(disconnect, "old transport"))
    second = (
        FakeSocket(failure, setup_complete=False)
        if isinstance(failure, ConnectionClosedError)
        else failure
    )
    connect = FakeConnect(first, second)
    wire = await _open(connect)
    events = [event async for event in wire.events()]
    assert len(connect.calls) == 2
    assert events[:2] == [WireStarted(None), WireConnection(True)]
    problem, closed = events[2:]
    assert isinstance(problem, WireProblem) and problem.fatal
    assert (problem.code, problem.retry_after) == (code, delay)
    assert "private" not in repr(events) + caplog.text
    assert closed == WireClosed("provider_error", None, confirmed=True)
    if isinstance(second, FakeSocket):
        assert second.closed


@pytest.mark.asyncio
async def test_failed_planned_resume_keeps_the_current_socket_usable():
    first = FakeSocket(_handle(), {"goAway": {"timeLeft": "50s"}})

    class RejectedSocket(FakeSocket):
        @override
        async def close(self) -> None:
            await super().close()
            first.push(_said("Still here."))

    second = RejectedSocket(_closed(1007, "API key not valid."), setup_complete=False)
    wire = await _open(FakeConnect(first, second))
    events = wire.events()
    assert await anext(events) == WireStarted(None)
    assert await asyncio.wait_for(anext(events), 1) == WireCaption(
        "assistant", "Still here.", final=False
    )
    assert second.closed and not first.closed
    await wire.request_close()
    assert not [event async for event in events if isinstance(event, WireProblem)]


@pytest.mark.asyncio
async def test_an_error_close_during_the_call_ends_it_without_resuming():
    socket = FakeSocket()
    connect = FakeConnect(socket)
    wire = await _open(connect)
    events: list[Any] = []
    socket.push(_handle())
    socket.push(_closed(1008, "Policy violation"))

    async with asyncio.timeout(2):
        async for event in wire.events():
            events.append(event)

    assert len(connect.calls) == 1
    assert events[-2:] == [
        WireProblem("close_1008", "Policy violation", fatal=True),
        WireClosed("provider_error", None, confirmed=True),
    ]
