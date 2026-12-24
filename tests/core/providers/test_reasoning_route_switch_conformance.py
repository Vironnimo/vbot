"""Offline cross-wire conformance for Reasoning across Model route changes."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from core.chat import ChatMessage, ToolCall
from core.models.models import Capabilities, Model, ModelRegistry, ReasoningCapabilities
from core.providers._responses_wire import build_responses_payload
from core.providers.adapter import ProviderAdapter
from core.providers.anthropic_compatible import AnthropicCompatibleAdapter
from core.providers.mistral import MistralAdapter
from core.providers.ollama import OLLAMA_CLOUD_MODE, OllamaAdapter, OllamaCloudAdapter
from core.providers.openai import CODEX_RESPONSES_MODE, OpenAIAdapter
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.opencode_go import OpenCodeGoAdapter
from core.providers.opencode_zen import OpenCodeZenAdapter
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig, ProviderRegistry
from core.providers.reasoning import REASONING_REPLAY_FULL_HISTORY
from core.sessions.sessions import ChatSessionManager
from core.storage.layout import initialize_data_directory
from tests.core.chat.assistant_turn_test_support import (
    assistant_turn_from_response,
    request_history,
)
from tests.core.providers.openai_test_support import (
    COMPLETED_RESPONSE,
    codex_sse_response,
    jwt_with_account,
)
from tests.core.providers.responses_test_support import (
    keep_output_limit,
    responses_policy,
    responses_reasoning,
)

RESOURCES = Path(__file__).resolve().parents[3] / "resources"

SOURCE_SCOPE = "source/reasoning-model::connection:account"
READABLE_REASONING = "The two Tool outputs must be compared."
OPAQUE_SENTINELS = (
    "foreign-signature",
    "foreign-redacted",
    "foreign-encrypted",
    "rs_foreign",
    SOURCE_SCOPE,
)


def _provider_config(
    provider_id: str,
    adapter: str,
    *,
    base_url: str,
    max_tokens: int | None = None,
) -> ProviderConfig:
    defaults = {"max_tokens": max_tokens} if max_tokens is not None else None
    return ProviderConfig(
        id=provider_id,
        name=provider_id,
        adapter=adapter,
        base_url=base_url,
        connections=[
            ConnectionConfig(
                id="test",
                type="api_key",
                label="Test",
                auth=AuthConfig(
                    header="Authorization",
                    prefix="Bearer ",
                    credential_key="TEST_API_KEY",
                ),
            )
        ],
        defaults=defaults,
    )


def _foreign_tool_history() -> list[ChatMessage]:
    return [
        ChatMessage.user("Compare both files."),
        ChatMessage.assistant(
            model="source/reasoning-model::connection",
            content=None,
            reasoning=READABLE_REASONING,
            reasoning_meta={
                "content_blocks": [
                    {"type": "thinking", "thinking": "hidden", "signature": "foreign-signature"},
                    {"type": "redacted_thinking", "data": "foreign-redacted"},
                ],
                "response_output": [
                    {
                        "type": "reasoning",
                        "id": "rs_foreign",
                        "encrypted_content": "foreign-encrypted",
                    }
                ],
            },
            reasoning_scope=SOURCE_SCOPE,
            tool_calls=[
                ToolCall(
                    id="source-call:alpha/123",
                    name="read",
                    arguments={"path": "a.py"},
                ),
                ToolCall(
                    id="source-call:beta/456",
                    name="read",
                    arguments={"path": "b.py"},
                ),
            ],
        ),
        ChatMessage.tool(
            tool_call_id="source-call:alpha/123",
            name="read",
            content='{"ok":true,"data":"alpha"}',
        ),
        ChatMessage.tool(
            tool_call_id="source-call:beta/456",
            name="read",
            content='{"ok":true,"data":"beta"}',
        ),
    ]


CHAT_RESPONSE = {
    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]
}
MESSAGES_RESPONSE = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}
OLLAMA_RESPONSE = {"message": {"role": "assistant", "content": "ok"}, "done": True}


async def _sent_payload(
    adapter: ProviderAdapter,
    messages: list[dict[str, Any]],
    *,
    model_id: str,
    response: httpx.Response,
) -> dict[str, Any]:
    """Send once against a mocked endpoint and return the request body."""

    with respx.mock:
        route = respx.post().mock(return_value=response)
        await adapter.send(messages, model_id=model_id)
    payload: dict[str, Any] = json.loads(route.calls.last.request.content)
    return payload


async def _render(
    adapter: ProviderAdapter,
    messages: list[dict[str, Any]],
    *,
    model_id: str,
    response: dict[str, Any],
) -> dict[str, Any]:
    try:
        return await _sent_payload(
            adapter, messages, model_id=model_id, response=httpx.Response(200, json=response)
        )
    finally:
        await adapter.aclose()


async def _render_openai(messages: list[dict[str, Any]]) -> dict[str, Any]:
    config = _provider_config(
        "openai-compatible",
        "openai_compatible",
        base_url="https://openai-compatible.invalid/v1",
    )
    return await _render(
        OpenAICompatibleAdapter(config, "test-token"),
        messages,
        model_id="target-chat-model",
        response=CHAT_RESPONSE,
    )


async def _render_anthropic(messages: list[dict[str, Any]]) -> dict[str, Any]:
    config = _provider_config(
        "anthropic",
        "anthropic",
        base_url="https://anthropic.invalid/v1",
        max_tokens=4096,
    )
    return await _render(
        AnthropicCompatibleAdapter(config, "test-token"),
        messages,
        model_id="target-messages-model",
        response=MESSAGES_RESPONSE,
    )


async def _render_responses(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return build_responses_payload(
        messages,
        model_id="gpt-5.4",
        policy=responses_policy(),
        reasoning_renderer=responses_reasoning(),
        output_limit=keep_output_limit,
    )


async def _render_mistral(messages: list[dict[str, Any]]) -> dict[str, Any]:
    config = _provider_config(
        "mistral",
        "mistral",
        base_url="https://mistral.invalid/v1",
        max_tokens=4096,
    )
    return await _render(
        MistralAdapter(config, "test-token"),
        messages,
        model_id="target-mistral-model",
        response=CHAT_RESPONSE,
    )


async def _render_ollama(messages: list[dict[str, Any]]) -> dict[str, Any]:
    config = _provider_config(
        "ollama",
        "ollama",
        base_url="http://ollama.invalid",
    )
    return await _render(
        OllamaAdapter(config, "test-token"),
        messages,
        model_id="target-ollama-model",
        response=OLLAMA_RESPONSE,
    )


_Renderer = Callable[[list[dict[str, Any]]], Awaitable[dict[str, Any]]]
WIRE_PROFILES: tuple[tuple[str, str, _Renderer], ...] = (
    ("chat-completions", "openai/target-chat-model::api-key", _render_openai),
    ("messages", "anthropic/target-messages-model::api-key", _render_anthropic),
    ("responses", "github-copilot/gpt-5.4::oauth", _render_responses),
    ("mistral", "mistral/target-mistral-model::api-key", _render_mistral),
    ("ollama", "ollama/target-ollama-model::local", _render_ollama),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "target_scope", "renderer"),
    WIRE_PROFILES,
    ids=[profile for profile, _, _ in WIRE_PROFILES],
)
async def test_cross_route_history_is_safe_and_tool_correlated_on_every_wire(
    profile: str,
    target_scope: str,
    renderer: _Renderer,
) -> None:
    request_messages = request_history(
        _foreign_tool_history(),
        replay_policy=REASONING_REPLAY_FULL_HISTORY,
        agent_model=target_scope,
    )

    payload = await renderer(request_messages)

    serialized = json.dumps(payload)
    assert serialized.count(READABLE_REASONING) == 1
    assert serialized.index(READABLE_REASONING) < serialized.index("alpha")
    for opaque_sentinel in OPAQUE_SENTINELS:
        assert opaque_sentinel not in serialized
    call_ids, result_ids = _wire_tool_ids(profile, payload)
    assert len(call_ids) == 2
    assert call_ids == result_ids
    assert len(set(call_ids)) == 2
    if profile == "mistral":
        assert all(len(tool_call_id) == 9 and tool_call_id.isalnum() for tool_call_id in call_ids)


def _wire_tool_ids(profile: str, payload: dict[str, Any]) -> tuple[list[str], list[str]]:
    if profile == "responses":
        inputs = payload["input"]
        call_ids = [item["call_id"] for item in inputs if item.get("type") == "function_call"]
        result_ids = [
            item["call_id"] for item in inputs if item.get("type") == "function_call_output"
        ]
        return call_ids, result_ids
    if profile == "messages":
        blocks = [
            block
            for message in payload["messages"]
            for block in message["content"]
            if isinstance(block, dict)
        ]
        call_ids = [block["id"] for block in blocks if block.get("type") == "tool_use"]
        result_ids = [
            block["tool_use_id"] for block in blocks if block.get("type") == "tool_result"
        ]
        return call_ids, result_ids

    messages = payload["messages"]
    call_ids = [
        tool_call["id"]
        for message in messages
        if message.get("role") == "assistant"
        for tool_call in message.get("tool_calls", [])
    ]
    result_ids = [message["tool_call_id"] for message in messages if message.get("role") == "tool"]
    return call_ids, result_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["messages", "responses"])
async def test_same_route_full_history_keeps_exact_provider_owned_reasoning(profile: str) -> None:
    target_scope = (
        "anthropic/claude-sonnet-4::api-key"
        if profile == "messages"
        else "github-copilot/gpt-5.4::oauth"
    )
    reasoning_meta = (
        {
            "content_blocks": [
                {
                    "type": "thinking",
                    "thinking": "native thinking",
                    "signature": "native-signature",
                }
            ]
        }
        if profile == "messages"
        else {
            "response_output": [
                {
                    "type": "reasoning",
                    "id": "rs_native",
                    "encrypted_content": "native-encrypted",
                }
            ]
        }
    )
    messages = [
        ChatMessage.user("Continue."),
        ChatMessage.assistant(
            model=target_scope,
            content=None,
            reasoning="Native readable reasoning.",
            reasoning_meta=reasoning_meta,
            reasoning_scope=target_scope,
        ),
    ]

    request_messages = request_history(
        messages,
        replay_policy=REASONING_REPLAY_FULL_HISTORY,
        agent_model=target_scope,
    )
    payload = await (
        _render_anthropic(request_messages)
        if profile == "messages"
        else _render_responses(request_messages)
    )

    serialized = json.dumps(payload, sort_keys=True)
    expected_opaque = "native-signature" if profile == "messages" else "native-encrypted"
    assert expected_opaque in serialized
    assert "<system-reminder>" not in serialized


NATIVE_RESPONSES_OUTPUT: list[dict[str, Any]] = [
    {
        "type": "reasoning",
        "id": "rs_native",
        "encrypted_content": "native-encrypted",
        "summary": [{"type": "summary_text", "text": READABLE_REASONING}],
    },
    {
        "type": "message",
        "id": "msg_native",
        "role": "assistant",
        "phase": "commentary",
        "content": [{"type": "output_text", "text": "Reading the file."}],
    },
    {
        "type": "function_call",
        "id": "fc_native",
        "call_id": "call_native",
        "name": "read",
        "arguments": '{"path":"a.py"}',
    },
]


# Replay remains a contract after an id leaves the generated catalog. Pin the
# LongCat facts used by this regression; keep its real bundled wire profile.
_LONGCAT_REPLAY_MODEL = Model(
    model_id="longcat-2.5-preview-free",
    name="LongCat 2.5 Preview Free",
    capabilities=Capabilities(
        vision=True,
        tools=True,
        json_mode=False,
        reasoning=ReasoningCapabilities(supported=True, control="on_off"),
    ),
    context_window=1_000_000,
    max_output_tokens=131_072,
    family="longcat",
    metadata={"opencode_go": {"interleaved_field": "reasoning_content"}},
)


def _bundled_adapter(provider_id: str) -> ProviderAdapter:
    registry = ModelRegistry.load(RESOURCES)
    config = ProviderRegistry.load(RESOURCES).get(provider_id)

    def lookup(candidate: str) -> Model | None:
        if provider_id == "opencode-go" and candidate == _LONGCAT_REPLAY_MODEL.model_id:
            return _LONGCAT_REPLAY_MODEL
        try:
            return registry.get(provider_id, candidate)
        except KeyError:
            return None

    if provider_id == "openai":
        return OpenAIAdapter(
            config, jwt_with_account(), model_lookup=lookup, connection_mode=CODEX_RESPONSES_MODE
        )
    if provider_id == "ollama-cloud":
        return OllamaCloudAdapter(
            config, "test-token", model_lookup=lookup, connection_mode=OLLAMA_CLOUD_MODE
        )
    if provider_id == "opencode-zen":
        return OpenCodeZenAdapter(config, "test-token", model_lookup=lookup)
    return OpenCodeGoAdapter(config, "test-token", model_lookup=lookup)


def _native_response(profile: str, readable_field: str) -> dict[str, Any]:
    if profile == "responses":
        return {"output": NATIVE_RESPONSES_OUTPUT, "status": "completed"}
    return {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "Reading the file.",
                    readable_field: READABLE_REASONING,
                    "reasoning_details": [
                        {"type": "reasoning.encrypted", "data": "native-encrypted"}
                    ],
                    "tool_calls": [
                        {
                            "id": "call_native",
                            "type": "function",
                            "function": {"name": "read", "arguments": '{"path":"a.py"}'},
                        }
                    ],
                },
            }
        ]
    }


def _persist_and_restore(data_dir: Path, messages: list[ChatMessage]) -> list[ChatMessage]:
    initialize_data_directory(data_dir)
    manager = ChatSessionManager(data_dir)
    try:
        session = manager.create("audit", session_id="replay")
        session.append_many(messages)
        address = session.address
    finally:
        manager.close()
    manager = ChatSessionManager(data_dir)
    try:
        return manager.get(address).load()
    finally:
        manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_id", "model_id", "connection"),
    [
        pytest.param("openai", "gpt-6-astra", "subscription", id="responses"),
        pytest.param("openai", "gpt-6.1-sol", "subscription", id="gpt61-responses"),
        pytest.param("opencode-zen", "gpt-6.1-sol", "api-key", id="zen-gpt61-no-replay"),
        pytest.param("opencode-go", "deepseek-v4.1-flash", "api-key", id="go-readable-responses"),
        pytest.param("opencode-go", "hy4-flash", "api-key", id="go-hy41-flash"),
        pytest.param("opencode-go", "longcat-2.5-preview-free", "api-key", id="longcat-replay"),
        pytest.param("ollama-cloud", "deepseek-v4.1-flash", "api-key", id="chat-reasoning"),
        pytest.param("ollama-cloud", "kimi-k3.1-pro", "api-key", id="ollama-kimi-k31"),
        pytest.param("opencode-go", "kimi-k3.1-pro", "api-key", id="go-kimi-k31"),
        pytest.param("opencode-go", "kimi-k3.2-flash", "api-key", id="go-kimi-k32-flash"),
        pytest.param("opencode-go", "iceman-contributor-free", "api-key", id="go-iceman-opaque"),
    ],
)
async def test_bundled_models_replay_only_readable_reasoning_after_an_account_switch(
    tmp_path: Path, provider_id: str, model_id: str, connection: str
) -> None:
    """Opaque Reasoning follows the Model policy and never crosses a route change.

    Chat owns which route changes count (Provider, Model, Connection, account);
    one changed account stands for all of them here.
    """

    adapter = _bundled_adapter(provider_id)
    profile = adapter.wire_profile(model_id).protocol
    readable_field = "reasoning" if provider_id == "ollama-cloud" else "reasoning_content"
    response_field = "reasoning" if model_id == "hy4-flash" else readable_field
    scope = f"{provider_id}/{model_id}::{connection}:default"
    other_account_scope = f"{provider_id}/{model_id}::{connection}:other"
    response = (
        codex_sse_response(COMPLETED_RESPONSE)
        if provider_id == "openai"
        else httpx.Response(
            200, json=COMPLETED_RESPONSE if profile == "responses" else CHAT_RESPONSE
        )
    )
    payloads: dict[bool, dict[str, Any]] = {}
    try:
        normalized = adapter.normalize_response(
            _native_response(profile, response_field), model_id=model_id
        )
        assistant = assistant_turn_from_response(
            f"{provider_id}/{model_id}", normalized, reasoning_scope=scope
        )
        restored = _persist_and_restore(
            tmp_path / "data",
            [
                ChatMessage.user("Read the file."),
                assistant,
                ChatMessage.tool(tool_call_id="call_native", name="read", content="alpha"),
            ],
        )
        assert restored[1].reasoning == assistant.reasoning == READABLE_REASONING
        assert restored[1].reasoning_meta == assistant.reasoning_meta
        assert restored[1].reasoning_scope == scope

        for same_route, target_scope in ((True, scope), (False, other_account_scope)):
            messages = request_history(
                restored,
                replay_policy=adapter.reasoning_replay_policy(model_id),
                agent_model=target_scope,
                readable_replay=adapter.supports_readable_reasoning_replay(model_id),
            )
            payloads[same_route] = await _sent_payload(
                adapter, messages, model_id=model_id, response=response
            )
    finally:
        await adapter.aclose()

    for same_route, payload in payloads.items():
        assert _wire_tool_ids(profile, payload) == (["call_native"], ["call_native"])
        serialized = json.dumps(payload)
        if same_route and (provider_id == "opencode-zen" or model_id == "iceman-contributor-free"):
            assert READABLE_REASONING not in serialized
        else:
            assert serialized.count(READABLE_REASONING) == 1
        assert "foreign-encrypted" not in serialized
        if profile == "responses":
            if same_route and provider_id != "opencode-zen":
                assert payload["input"][1:4] == NATIVE_RESPONSES_OUTPUT
            elif provider_id == "opencode-go":
                assert "native-encrypted" not in serialized
                assert payload["input"][1] == {
                    "type": "reasoning",
                    "summary": [],
                    "content": [{"type": "reasoning_text", "text": READABLE_REASONING}],
                }
            else:
                assert "native-encrypted" not in serialized
                assert all(item.get("type") != "reasoning" for item in payload["input"])
            continue
        prior = next(item for item in payload["messages"] if item["role"] == "assistant")
        if model_id == "iceman-contributor-free":
            assert prior.get("reasoning_details") == (
                [{"type": "reasoning.encrypted", "data": "native-encrypted"}]
                if same_route
                else None
            )
            assert readable_field not in prior
            assert "reasoning" not in prior
            continue
        assert "native-encrypted" not in serialized
        assert prior.get(readable_field) == READABLE_REASONING
        assert READABLE_REASONING not in (prior.get("content") or "")
        other_field = "reasoning_content" if readable_field == "reasoning" else "reasoning"
        assert other_field not in prior
        assert "reasoning_details" not in prior
