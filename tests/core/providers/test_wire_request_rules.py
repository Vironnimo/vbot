"""A wire profile's request body and header rules on every Adapter request path.

``request.body_defaults`` fill top-level body keys the request did not build,
``request.extra_body`` replaces whatever the body holds and
``request.extra_headers`` ride on the request, whichever protocol, transport and
call (send or stream) carries it.
"""

from __future__ import annotations

import base64
import copy
import io
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx
from PIL import Image

from core.providers._messages_wire import mark_recent_cache_turns
from core.providers._wire_profile_files import parse_wire_profile_file
from core.providers.wire_profile import thaw_json

from . import anthropic_test_support as anthropic
from . import ollama_test_support as ollama
from . import openai_test_support as openai
from . import opencode_go_test_support as go
from . import openrouter_test_support as openrouter
from . import wire_paths_test_support as paths

_MESSAGES = [
    {"role": "system", "content": "Be brief."},
    {"role": "user", "content": "Hello"},
]

type _Sent = tuple[Mapping[str, Any], Mapping[str, str]]
type _Capture = Callable[[Mapping[str, Any]], Awaitable[_Sent]]


def _bind_request_rules(adapter: Any, model_id: str, request: Mapping[str, Any]) -> None:
    """Add a rule naming ``model_id`` with ``request`` to the Adapter's wire profile data."""

    wire = adapter.wire
    issues: list[str] = []
    parsed = parse_wire_profile_file(
        wire.provider_id,
        {
            "format_version": 1,
            "rules": [{"when": {"ids": [model_id]}, "set": {"request": request}}],
        },
        source="test.json",
        report=issues.append,
    )
    assert parsed is not None and not issues
    profiles = wire.profiles
    current = profiles.files.get(wire.provider_id) or parsed
    rules = current.rules if current is not parsed else ()
    rule = replace(parsed.rules[0], index=len(rules))
    profiles.replace_files(
        {**profiles.files, wire.provider_id: replace(current, rules=(*rules, rule))}
    )


def _over_http(path: paths.RequestPath) -> _Capture:
    async def capture(request: Mapping[str, Any]) -> _Sent:
        adapter = path.adapter()
        _bind_request_rules(adapter, path.model_id, request)
        with respx.mock:
            route = respx.post(path.url).mock(return_value=path.success())
            await paths.request(adapter, path, {}, _MESSAGES)
        sent = route.calls.last.request
        return json.loads(sent.content), sent.headers

    return capture


async def _over_codex_websocket(request: Mapping[str, Any]) -> _Sent:
    socket = openai.FakeCodexWebSocket(
        [[{"type": "response.completed", "response": openai.COMPLETED_RESPONSE}]]
    )
    connector = openai.FakeCodexWebSocketConnector([socket])
    adapter = openai.codex_adapter(
        responses_websocket_connect=connector, model_lookup=openai.bundled_model_lookup()
    )
    _bind_request_rules(adapter, paths.CODEX.model_id, request)
    stream = adapter.stream(_MESSAGES, model_id=paths.CODEX.model_id, conversation_id="a:s")
    [_ async for _ in stream]
    await adapter.aclose()
    ((_url, connect_kwargs),) = connector.calls
    return socket.sent_payloads[0], connect_kwargs["additional_headers"]


@pytest.mark.parametrize(
    ("capture", "built", "replaced"),
    [
        pytest.param(_over_http(paths.CHAT), "model", "messages", id="chat-send"),
        pytest.param(
            _over_http(paths.CHAT.streaming(paths.chat_sse)), "model", "messages", id="chat-stream"
        ),
        pytest.param(_over_http(paths.MESSAGES), "model", "messages", id="messages-send"),
        pytest.param(
            _over_http(paths.MESSAGES.streaming(lambda: anthropic.sse_response(anthropic.sse()))),
            "model",
            "messages",
            id="messages-stream",
        ),
        pytest.param(
            _over_http(paths.GO_MESSAGES), "model", "messages", id="go-inner-messages-send"
        ),
        pytest.param(
            _over_http(replace(paths.PLATFORM, model_id="gpt-6.2-sol")),
            "model",
            "instructions",
            id="platform-responses-send",
        ),
        pytest.param(
            _over_http(paths.PLATFORM.streaming(paths.responses_sse)),
            "model",
            "instructions",
            id="platform-responses-stream",
        ),
        pytest.param(
            _over_http(paths.ZEN_RESPONSES), "model", "instructions", id="zen-responses-send"
        ),
        pytest.param(_over_http(paths.CODEX), "model", "instructions", id="codex-sse-send"),
        pytest.param(_over_codex_websocket, "model", "instructions", id="codex-websocket-stream"),
        pytest.param(_over_http(paths.OPENROUTER), "model", "instructions", id="openrouter-send"),
        pytest.param(
            _over_http(paths.OPENROUTER.streaming(paths.responses_sse)),
            "model",
            "instructions",
            id="openrouter-stream",
        ),
        pytest.param(
            _over_http(paths.COPILOT_RESPONSES),
            "model",
            "instructions",
            id="copilot-responses-send",
        ),
        pytest.param(
            _over_http(paths.COPILOT_RESPONSES.streaming(paths.responses_sse)),
            "model",
            "instructions",
            id="copilot-responses-stream",
        ),
        pytest.param(
            _over_http(paths.COPILOT_MESSAGES), "model", "system", id="copilot-messages-send"
        ),
        pytest.param(
            _over_http(paths.COPILOT_MESSAGES_STREAM),
            "model",
            "system",
            id="copilot-messages-stream",
        ),
        pytest.param(
            _over_http(paths.GO_RESPONSES), "model", "instructions", id="go-responses-send"
        ),
        pytest.param(
            _over_http(
                paths.GO_RESPONSES.streaming(
                    lambda: go.success_response("responses", streaming=True)
                )
            ),
            "model",
            "instructions",
            id="go-responses-stream",
        ),
        pytest.param(
            _over_http(paths.ZEN_GEMINI), "contents", "systemInstruction", id="zen-gemini-send"
        ),
        pytest.param(
            _over_http(paths.ZEN_GEMINI_STREAM),
            "contents",
            "systemInstruction",
            id="zen-gemini-stream",
        ),
        pytest.param(_over_http(paths.OLLAMA), "model", "messages", id="ollama-native-send"),
        pytest.param(
            _over_http(paths.OLLAMA.streaming(lambda: ollama.ndjson(ollama.TEXT_RESPONSE))),
            "model",
            "messages",
            id="ollama-native-stream",
        ),
    ],
)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra_value",
    [
        "extra-body",
        {"custom": True},
        [None, "custom", {}, {"images": None}, {"images": "opaque"}],
    ],
)
async def test_body_and_header_rules_reach_every_request_path(
    capture: _Capture, built: str, replaced: str, extra_value: Any
) -> None:
    """``built`` is a key every request builds; ``replaced`` a built key ``extra_body`` replaces."""

    body, headers = await capture(
        {
            "body_defaults": {"vbot_default": {"tiers": ["flex"]}, built: "body-default"},
            "extra_body": {"vbot_extra": {"on": True}, replaced: extra_value},
            "extra_headers": {"X-Wire-Extra": "on"},
        }
    )

    assert body["vbot_default"] == {"tiers": ["flex"]}
    assert body[built] not in (None, "body-default")
    assert body["vbot_extra"] == {"on": True}
    if replaced == "system" and isinstance(extra_value, str):
        assert body[replaced] == [
            {"type": "text", "text": extra_value, "cache_control": {"type": "ephemeral"}}
        ]
    else:
        assert body[replaced] == extra_value
    if replaced == "instructions":
        assert all(item.get("role") != "developer" for item in body["input"])
    assert headers["X-Wire-Extra"] == "on"


@pytest.mark.parametrize(
    "path",
    [
        paths.MESSAGES,
        paths.COPILOT_MESSAGES,
        paths.RequestPath(
            openrouter.openrouter_adapter,
            openrouter.CHAT_URL,
            "anthropic/claude-haiku-4.5",
            lambda: httpx.Response(200, json=openrouter.CHAT_SUCCESS),
        ),
    ],
    ids=["anthropic", "copilot", "openrouter"],
)
@pytest.mark.parametrize("marker_on", [None, "request", "system", "message", "tool"])
@pytest.mark.asyncio
async def test_prompt_caching_uses_overrides_and_preserves_the_callers_plan(
    path: paths.RequestPath, marker_on: str | None
) -> None:
    messages_wire = path in (paths.MESSAGES, paths.COPILOT_MESSAGES)
    marker = {"type": "ephemeral", "ttl": "1h"}
    text = {"type": "text", "text": "Replacement system"}
    system = [{**text, "cache_control": marker}] if marker_on == "system" else text["text"]
    user = {"type": "text", "text": "Replacement history"}
    schema = {"type": "object", "properties": {"cache_control": {"type": "string"}}}
    tool: dict[str, Any] = (
        {"name": "lookup", "input_schema": schema}
        if messages_wire
        else {"type": "function", "function": {"name": "lookup", "parameters": schema}}
    )
    if marker_on == "tool":
        tool["cache_control"] = marker
    history = [
        {
            "role": "user",
            "content": [{**user, "cache_control": marker} if marker_on == "message" else user],
        }
    ]
    extras: dict[str, Any] = {"messages": history, "tools": [tool]}
    if messages_wire:
        extras["system"] = system
    else:
        extras["messages"] = [{"role": "system", "content": system}, *history]
    if marker_on == "request":
        extras["cache_control"] = marker
    original = copy.deepcopy(extras)

    body, _ = await _over_http(path)({"extra_body": extras})

    assert extras == original
    if marker_on is not None:
        assert {key: body[key] for key in extras} == original
    else:
        ephemeral = {"cache_control": {"type": "ephemeral"}}
        system_blocks = body["system"] if messages_wire else body["messages"][0]["content"]
        assert system_blocks == [{**text, **ephemeral}]
        assert body["messages"][-1]["content"] == [{**user, **ephemeral}]
        assert body["tools"] == [{**tool, **ephemeral} if messages_wire else tool]


@pytest.mark.asyncio
async def test_messages_image_preparation_preserves_opaque_overrides() -> None:
    """Prepare recognized images after overrides without interpreting opaque entries."""
    output = io.BytesIO()
    Image.new("RGB", (8001, 1), "red").save(output, format="PNG")
    image = {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(output.getvalue()).decode("ascii"),
        },
    }
    opaque = [None, "extension", {"extension": True}, {"type": "tool_result"}]
    messages = [
        *opaque,
        {"role": "user", "content": [*opaque, image]},
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "image", "content": [*opaque, image]}
            ],
        },
    ]
    original = copy.deepcopy(messages)
    adapter = anthropic.make_adapter()
    _bind_request_rules(adapter, anthropic.MODEL_ID, {"extra_body": {"messages": messages}})

    request = await anthropic.send_request(adapter, _MESSAGES)
    sent = json.loads(request.content)["messages"]

    assert sent[: len(opaque)] == opaque
    for blocks in (sent[-2]["content"], sent[-1]["content"][0]["content"]):
        assert blocks[: len(opaque)] == opaque
        source = next(
            block["source"]
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "image"
        )
        with Image.open(io.BytesIO(base64.b64decode(source["data"]))) as resized:
            assert resized.size == (8000, 1)
    assert messages == original
    assert thaw_json(adapter.wire_profile(anthropic.MODEL_ID).request.extra_body) == {
        "messages": original
    }


@pytest.mark.parametrize("limit", [0, -1])
def test_mark_recent_cache_turns_marks_nothing_without_budget(limit: int) -> None:
    messages = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ]
    original = copy.deepcopy(messages)

    marked = mark_recent_cache_turns(messages, limit, lambda message: {**message, "marked": True})

    assert marked == 0
    assert messages == original
