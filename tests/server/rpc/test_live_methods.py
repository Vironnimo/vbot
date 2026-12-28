"""Live voice RPCs: status, start/stop and the owner's UI request answers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from core.model_tasks.live import LiveStartRejected
from server.live._conversation import WorkSelection
from server.live.registry import LiveRegistryClosedError
from server.rpc._contracts import SERVICE_EXCLUSIONS
from server.rpc.dispatcher import dispatch_method
from server.rpc.errors import RpcError
from server.rpc.live_methods import _start, _stop, _ui_result
from server.rpc.methods import build_method_handlers
from server.rpc.validation import service_request_fields

JsonObject = dict[str, Any]


class FakeRegistry:
    def __init__(self) -> None:
        self.starts: list[tuple[Any, str, str | None, tuple[str, ...]]] = []
        self.selections: list[WorkSelection | None] = []
        self.focuses: list[tuple[str, JsonObject]] = []
        self.focus_result: JsonObject = {"ok": True}
        self.stops: list[str] = []
        self.answers: list[tuple[str, str, JsonObject | None, str | None]] = []
        self.start_error: Exception | None = None

    async def start(
        self,
        service: Any,
        *,
        media: str,
        offer_sdp: str | None = None,
        wake_phrases: tuple[str, ...] = (),
        selection: WorkSelection | None = None,
    ) -> Any:
        self.starts.append((service, media, offer_sdp, wake_phrases))
        self.selections.append(selection)
        if self.start_error is not None:
            raise self.start_error
        if media == "relay":
            return SimpleNamespace(id="call-1", media={"type": "relay", "audio": {}})
        return SimpleNamespace(id="call-1", media={"type": "webrtc", "sdp": "answer"})

    async def focus(self, call_id: str, selection: JsonObject) -> JsonObject:
        self.focuses.append((call_id, selection))
        return self.focus_result

    def stop(self, call_id: str) -> bool:
        self.stops.append(call_id)
        return call_id == "call-1"

    def resolve_ui_request(
        self,
        call_id: str,
        request_id: str,
        *,
        result: JsonObject | None = None,
        error: str | None = None,
    ) -> bool:
        self.answers.append((call_id, request_id, result, error))
        return True


def state(*, agent_id: str = "", mode: str = "fixed") -> Any:
    def load_settings() -> dict[str, str]:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return {"agent_id": agent_id, "session_mode": mode}

    def status(*, bound: bool) -> JsonObject:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return {"configured": True, "usable": bound, "target": "openai/x::api-key"}

    service = SimpleNamespace(status=status)
    storage = SimpleNamespace(load_live_assistant_settings=load_settings)
    runtime = SimpleNamespace(live_voice=service, storage=storage)
    return SimpleNamespace(runtime=runtime, live_calls=FakeRegistry())


@pytest.mark.asyncio
async def test_status_reports_the_live_voice_binding() -> None:
    current = state()
    methods = build_method_handlers()
    assert await dispatch_method(current, "live.status", {}, methods) == {
        "configured": True,
        "usable": False,
        "target": "openai/x::api-key",
    }
    with pytest.raises(RpcError):
        await dispatch_method(current, "live.status", {"extra": True}, methods)


_CONVERSATION = {"agent_id": "coder", "session_id": "chat", "generation_id": "generation"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("explicit", "available"),
    [
        pytest.param(False, True, id="global"),
        pytest.param(True, True, id="chat-overrides-global"),
        pytest.param(True, False, id="stale-chat"),
    ],
)
async def test_status_checks_the_same_selection_that_start_passes_to_the_registry(
    monkeypatch: pytest.MonkeyPatch, explicit: bool, available: bool
) -> None:
    current = state(agent_id="assistant", mode="new")
    methods = build_method_handlers()
    params = {"conversation": _CONVERSATION} if explicit else {}
    expected = (
        WorkSelection(current, **_CONVERSATION)
        if explicit
        else WorkSelection(current, "assistant", mode="new")
    )
    checked: list[WorkSelection] = []

    async def check(selection: WorkSelection) -> bool:
        checked.append(selection)
        return available

    monkeypatch.setattr(WorkSelection, "check", check)
    status = await dispatch_method(current, "live.status", params, methods)
    assert checked == [expected]
    assert current.live_calls.starts == []
    assert status == {
        "configured": True,
        "usable": available,
        "target": "openai/x::api-key",
        **({} if available else {"reason": "conversation_unavailable"}),
    }
    if not available:
        current.live_calls.start_error = LiveStartRejected("conversation_unavailable", "detail")
    result = await dispatch_method(current, "live.start", {"media": "relay", **params}, methods)
    assert current.live_calls.selections == [expected]
    if not available:
        assert result == {"error": "conversation_unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conversation",
    [
        pytest.param(None, id="null"),
        pytest.param({"agent_id": "assistant"}, id="missing-session"),
        pytest.param({**_CONVERSATION, "agent_id": " "}, id="blank-agent"),
        pytest.param({**_CONVERSATION, "session_id": 1}, id="invalid-session"),
        pytest.param({**_CONVERSATION, "generation_id": ""}, id="empty-generation"),
        pytest.param({**_CONVERSATION, "mode": "new"}, id="unsupported-field"),
    ],
)
async def test_invalid_explicit_selection_never_falls_back_to_the_global_assistant(
    conversation: Any,
) -> None:
    current = state(agent_id="assistant")
    methods = build_method_handlers()
    requests = {
        "live.status": {"conversation": conversation},
        "live.start": {"media": "relay", "conversation": conversation},
    }
    if isinstance(conversation, dict):
        requests["live.focus"] = {"call_id": "call-1", **conversation}
    for method, params in requests.items():
        with pytest.raises(RpcError) as error:
            await dispatch_method(current, method, params, methods)
        assert error.value.code == "invalid_request"
    assert current.live_calls.starts == current.live_calls.focuses == []


@pytest.mark.asyncio
async def test_focus_requires_the_call_id_and_passes_the_chat_address_to_the_registry() -> None:
    current = state()
    methods = build_method_handlers()
    for call_id in ("", " ", None):
        with pytest.raises(RpcError):
            await dispatch_method(
                current, "live.focus", {"call_id": call_id, **_CONVERSATION}, methods
            )
    assert current.live_calls.focuses == []
    for error in ("no_live_call", "conversation_unavailable"):
        current.live_calls.focus_result = {"error": error}
        assert await dispatch_method(
            current, "live.focus", {"call_id": "call-1", **_CONVERSATION}, methods
        ) == {"error": error}
    assert current.live_calls.focuses == [("call-1", _CONVERSATION)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "offer", "media"),
    [
        pytest.param(
            {"media": "webrtc", "sdp": "v=0 offer"},
            "v=0 offer",
            {"type": "webrtc", "sdp": "answer"},
            id="webrtc-offer",
        ),
        pytest.param({"media": "relay"}, None, {"type": "relay", "audio": {}}, id="relay"),
    ],
)
async def test_start_passes_the_media_request_to_the_registry_with_the_live_voice_service(
    params: JsonObject, offer: str | None, media: JsonObject
) -> None:
    current = state()
    assert await _start(current, params) == {"call_id": "call-1", "media": media}
    assert current.live_calls.starts == [(current.runtime.live_voice, params["media"], offer, ())]
    assert current.live_calls.selections == [None]


@pytest.mark.asyncio
async def test_start_returns_a_rejection_code_as_its_result() -> None:
    current = state()
    current.live_calls.start_error = LiveStartRejected("access_denied", "private detail")
    assert await _start(current, {"media": "webrtc", "sdp": "v=0"}) == {"error": "access_denied"}


@pytest.mark.asyncio
async def test_start_is_refused_while_the_server_shuts_down() -> None:
    current = state()
    current.live_calls.start_error = LiveRegistryClosedError()
    with pytest.raises(RpcError) as exc_info:
        await _start(current, {"media": "relay"})
    assert exc_info.value.code == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        pytest.param({}, id="missing-media"),
        pytest.param({"media": 1}, id="non-string-media"),
        pytest.param({"media": "sip"}, id="unknown-media"),
        pytest.param({"media": "webrtc"}, id="webrtc-without-offer"),
        pytest.param({"media": "webrtc", "sdp": ""}, id="webrtc-empty-offer"),
        pytest.param({"media": "relay", "sdp": "v=0"}, id="relay-with-offer"),
        pytest.param({"media": "webrtc", "sdp": "v=0", "model": "x"}, id="unsupported-field"),
    ],
)
async def test_start_rejects_invalid_params(params: JsonObject) -> None:
    current = state()
    with pytest.raises(RpcError):
        await _start(current, params)
    assert current.live_calls.starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wake_phrases", "passed"),
    [
        pytest.param([], (), id="empty"),
        # Phrases are trimmed; case-insensitive duplicates keep the first spelling.
        pytest.param(
            ["  Hey Nabu ", "hey nabu", "Hey Jarvis", " HEY NABU"],
            ("Hey Nabu", "Hey Jarvis"),
            id="trimmed-and-deduplicated",
        ),
        pytest.param(
            [f"Phrase {index}" for index in range(7)] + ["x" * 60],
            (*(f"Phrase {index}" for index in range(7)), "x" * 60),
            id="eight-phrases-of-up-to-sixty-chars",
        ),
        pytest.param(
            ["Hallo, Jürgen!", 'Say "go"'],
            ("Hallo, Jürgen!", 'Say "go"'),
            id="printable",
        ),
    ],
)
async def test_start_passes_normalized_wake_phrases(
    wake_phrases: list[str], passed: tuple[str, ...]
) -> None:
    current = state()
    await _start(current, {"media": "relay", "wake_phrases": wake_phrases})
    assert current.live_calls.starts == [(current.runtime.live_voice, "relay", None, passed)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wake_phrases",
    [
        pytest.param("Hey Nabu", id="string"),
        pytest.param(None, id="null"),
        pytest.param([1], id="non-string-item"),
        pytest.param([f"Phrase {index}" for index in range(9)], id="too-many"),
        pytest.param(["x" * 61], id="too-long"),
        pytest.param(["   "], id="blank"),
        # Phrases are quoted into the voice instructions.
        pytest.param(["Hey\nNabu"], id="control-character"),
        pytest.param(["Hey\u200bNabu"], id="format-character"),
        pytest.param(["Hey\u2028Nabu"], id="line-separator"),
        pytest.param(["Hey" + chr(0xD800) + "Nabu"], id="lone-surrogate"),
    ],
)
async def test_start_rejects_invalid_wake_phrases(wake_phrases: Any) -> None:
    current = state()
    with pytest.raises(RpcError) as exc_info:
        await _start(current, {"media": "relay", "wake_phrases": wake_phrases})
    assert exc_info.value.code == "invalid_request"
    assert "params.wake_phrases" in exc_info.value.message
    assert current.live_calls.starts == []


def test_stop_reports_whether_a_call_is_stopping() -> None:
    current = state()
    assert _stop(current, {"call_id": "call-1"}) == {"stopping": True}
    assert _stop(current, {"call_id": "other"}) == {"stopping": False}
    with pytest.raises(RpcError):
        _stop(current, {})


def test_ui_result_forwards_a_result_or_an_error_code() -> None:
    current = state()
    ids = {"call_id": "call-1", "request_id": "ui-1"}
    assert _ui_result(current, {**ids, "result": {"applied": True}}) == {"accepted": True}
    assert _ui_result(current, {**ids, "error": "unknown_view"}) == {"accepted": True}
    assert current.live_calls.answers == [
        ("call-1", "ui-1", {"applied": True}, None),
        ("call-1", "ui-1", None, "unknown_view"),
    ]


_UI_IDS = {"call_id": "call-1", "request_id": "ui-1"}


@pytest.mark.parametrize(
    "params",
    [
        pytest.param({"call_id": "call-1", "result": {}}, id="missing-request-id"),
        pytest.param(_UI_IDS, id="neither-result-nor-error"),
        pytest.param({**_UI_IDS, "result": {}, "error": "x"}, id="result-and-error"),
        pytest.param({**_UI_IDS, "result": ["applied"]}, id="non-object-result"),
        pytest.param({**_UI_IDS, "error": {"code": "x"}}, id="non-string-error"),
        pytest.param({**_UI_IDS, "error": "x" * 65}, id="too-long-error"),
        pytest.param({**_UI_IDS, "result": {}, "extra": 1}, id="unsupported-field"),
    ],
)
def test_ui_result_rejects_invalid_answers(params: JsonObject) -> None:
    current = state()
    with pytest.raises(RpcError):
        _ui_result(current, params)
    assert current.live_calls.answers == []


@pytest.mark.asyncio
async def test_live_methods_are_registered() -> None:
    methods = build_method_handlers()
    current = state()
    assert await dispatch_method(current, "live.start", {"media": "relay"}, methods) == {
        "call_id": "call-1",
        "media": {"type": "relay", "audio": {}},
    }
    assert current.live_calls.starts == [(current.runtime.live_voice, "relay", None, ())]
    address = {"agent_id": "coder", "session_id": "chat"}
    assert await dispatch_method(
        current, "live.focus", {"call_id": "call-1", **address}, methods
    ) == {"ok": True}
    assert current.live_calls.focuses == [("call-1", address)]
    assert "live.focus" in SERVICE_EXCLUSIONS
    assert "conversation" not in service_request_fields("live.status")
    assert await dispatch_method(current, "live.stop", {"call_id": "call-1"}, methods) == {
        "stopping": True
    }
    assert current.live_calls.stops == ["call-1"]
    assert await dispatch_method(
        current,
        "live.ui_result",
        {"call_id": "call-1", "request_id": "ui-1", "result": {"applied": True}},
        methods,
    ) == {"accepted": True}
    assert current.live_calls.answers == [("call-1", "ui-1", {"applied": True}, None)]
    assert "live.create" not in methods
