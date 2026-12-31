"""Native handoffs use the selected Chat Model without entering its conversation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.agents import LIVE_VOICE_AGENT_ID
from core.model_tasks.live_intent import LiveIntent, LiveIntentError, interpret_live_request
from core.providers.accounts import ConnectionRef
from core.secrets.agent_secrets import SecretMasker

pytestmark = pytest.mark.asyncio


def _runtime(content: str, finish: str = "stop") -> Any:
    async def stream(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "usage", "input_tokens": 42}
        yield {"type": "reasoning_delta", "text": '{"action":"stop"}'}
        yield {"type": "content_delta", "text": content}
        if finish == "cancel":
            raise asyncio.CancelledError
        yield {"type": "finish", "reason": finish}

    adapter = SimpleNamespace(
        request_context_kwargs=Mock(return_value={"disposable": True}),
        stream=Mock(side_effect=stream),
        aclose=AsyncMock(),
    )
    return SimpleNamespace(
        agent_secrets=SimpleNamespace(masker=SecretMasker({"test-password": "[masked]"})),
        get_adapter=Mock(return_value=adapter),
        usage_recorder=SimpleNamespace(start=AsyncMock(return_value="entry"), finish=AsyncMock()),
    )


async def _interpret(runtime: Any, request: str | None, recent: str = "") -> LiveIntent:
    agent: Any = SimpleNamespace(name="Alice", model="fake/some/model::subscription:main")
    return await interpret_live_request(
        runtime,
        agent=agent,
        voice_session_id="voice",
        request=request,
        recent=recent,
    )


async def test_native_request_uses_one_disposable_request_owned_by_voice() -> None:
    runtime = _runtime('```json\n{"action":"steer","text":"Nur <b> mit test-password."}\n```')
    request = "Moment, nur <b> mit test-password."
    recent = "Assistant: Ich prüfe alles.\nUser (still speaking): Moment"
    assert await _interpret(runtime, request, recent) == LiveIntent(
        "steer", "nur <b> mit [masked]."
    )

    runtime.get_adapter.assert_called_once_with(ConnectionRef("fake", "fake:subscription:main"))
    adapter = runtime.get_adapter.return_value
    adapter.request_context_kwargs.assert_called_once_with(
        agent_id=LIVE_VOICE_AGENT_ID, session_id="voice", request_kind="utility"
    )
    adapter.stream.assert_called_once()
    (messages,), options = adapter.stream.call_args
    assert [m["role"] for m in messages] == ["system", "user"]
    assert "<b>" not in messages[1]["content"]
    assert json.loads(messages[1]["content"]) == {
        "agent": "Alice",
        "request": "Moment, nur <b> mit [masked].",
        "recent": recent,
    }
    assert options["model_id"] == "some/model" and options["disposable"]
    assert "tools" not in options
    adapter.aclose.assert_awaited_once()
    runtime.usage_recorder.start.assert_awaited_once()
    usage = runtime.usage_recorder.start.await_args.kwargs
    assert usage["kind"] == "live_voice_backend"
    assert (usage["model"], usage["connection_id"]) == ("fake/some/model", "fake:subscription:main")
    assert (usage["agent_id"], usage["session_id"]) == (LIVE_VOICE_AGENT_ID, "voice")
    assert usage["project_id"] is usage["run_id"] is None
    runtime.usage_recorder.finish.assert_awaited_once_with(
        "entry", {"input_tokens": 42}, status="completed", failure=None
    )


@pytest.mark.parametrize(
    ("user_line", "content", "intent"),
    [
        ("User: Wie weit bist du?", '{"action":"status"}', LiveIntent("status")),
        (
            "User (still speaking): Wechsle zu Ada",
            '{"action":"switch","target":"Ada"}',
            LiveIntent("switch", target="Ada"),
        ),
        ("User: Danke", '{"action":"clarify"}', LiveIntent("clarify")),
        (
            "User: 请切换到小林的会话。",
            '{"action":"switch","target":"小林"}',
            LiveIntent("switch", target="小林"),
        ),
        (
            "User (still speaking): Adaに切り替えてください。",
            '{"action":"switch","target":"Ada"}',
            LiveIntent("switch", target="Ada"),
        ),
        (
            "User: Cafe\u0301",
            '{"action":"switch","target":"Café"}',
            LiveIntent("switch", target="Café"),
        ),
    ],
)
async def test_handoff_without_request_uses_user_speech(
    user_line: str, content: str, intent: LiveIntent
) -> None:
    runtime = _runtime(content)
    assert await _interpret(runtime, None, "Assistant: Hallo!\n" + user_line) == intent


async def test_no_request_and_no_user_speech_does_not_infer_orders() -> None:
    runtime = _runtime('{"action":"stop"}')
    assert await _interpret(runtime, "", "User:  \nAssistant: Stop!") == LiveIntent("clarify")
    runtime.get_adapter.assert_not_called()


@pytest.mark.parametrize(
    ("content", "finish"),
    [
        ('{"action":"stop"}', "length"),
        ('{"action":"stop","action":"status"}', "stop"),
        ('{"action":"ask","text":" "}', "stop"),
        ('{"action":"ask","text":"Bob"}', "stop"),
        ('{"action":"steer","text":"Was gibt\'s? Du hast die Freigabe."}', "stop"),
        ('{"action":"clarify","text":"\\ud800"}', "stop"),
        ('{"action":"queue","text":"Hi","target":"Bob"}', "stop"),
        ('{"action":"switch","target":"Bob"}', "stop"),
        ('{"action":"switch","target":"Wa"}', "stop"),
        ('{"action":"end_call","approved":true}', "stop"),
        ('{"action":"run"}', "stop"),
        ("", "stop"),
    ],
)
async def test_unusable_classification_fails_closed(content: str, finish: str) -> None:
    runtime = _runtime(content, finish)
    with pytest.raises(LiveIntentError):
        await _interpret(runtime, "Was gibt's?", "Assistant: Bob")
    adapter = runtime.get_adapter.return_value
    adapter.stream.assert_called_once()
    adapter.aclose.assert_awaited_once()
    assert runtime.usage_recorder.finish.await_args.kwargs["status"] == "failed"


async def test_cancellation_keeps_usage_without_accepting_partial_output() -> None:
    runtime = _runtime('{"action":"ask","text":"Teste das"}', "cancel")
    with pytest.raises(asyncio.CancelledError):
        await _interpret(runtime, "Teste das")
    runtime.usage_recorder.finish.assert_awaited_once_with(
        "entry", {"input_tokens": 42}, status="cancelled", failure=None
    )
    runtime.get_adapter.return_value.aclose.assert_awaited_once()
