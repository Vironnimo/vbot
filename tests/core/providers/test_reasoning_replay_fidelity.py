"""Fidelity tests for reasoning replay serialization.

The replay *scope* (how far back reasoning may go) is chat-layer policy; these
tests pin the *fidelity* dimension: each wire declares which class of persisted
reasoning state it carries back, and the base OpenAI-compatible serializer emits
exactly one class — opaque meta when present and allowed, otherwise readable
text, never both — and the request estimator counts exactly that class.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx

from core.providers.adapter import ProviderAdapter, estimate_wire_request_input_tokens
from core.providers.anthropic_compatible import AnthropicCompatibleAdapter
from core.providers.kimi import KimiAdapter
from core.providers.minimax import MiniMaxAdapter
from core.providers.mistral import MistralAdapter
from core.providers.ollama import OLLAMA_CLOUD_MODE, OllamaCloudAdapter
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.openrouter import OpenRouterAdapter
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.reasoning import (
    REASONING_REPLAY_FIDELITY_META_ONLY,
    REASONING_REPLAY_FIDELITY_META_PREFERRED,
    REASONING_REPLAY_FIDELITY_READABLE_ONLY,
)
from core.utils.tokens import (
    REPLAYED_REASONING_FRAMING_TOKENS,
    REPORTED_REASONING_TOKENS_FIELD,
    estimate_structured_tokens,
)

from .adapter_test_support import bind_connection
from .github_copilot_test_support import copilot_metadata
from .github_copilot_test_support import make_adapter as make_copilot_adapter

API_KEY = "test-api-key-12345"
CHAT_RESPONSE = {
    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]
}
REASONING_KEYS = ("reasoning", "reasoning_content", "reasoning_details", "encrypted_content")

# Large enough that counting an unserialized class would move the estimate.
READABLE = "Readable accounting sentinel. " * 200
DETAILS = [{"type": "reasoning.text", "text": "Metadata accounting sentinel. " * 100}]

ANSWER: dict[str, Any] = {"role": "assistant", "content": "Answer", "tool_calls": None}
READABLE_ONLY_MESSAGE: dict[str, Any] = {**ANSWER, "reasoning": READABLE}
BOTH_CLASSES_MESSAGE: dict[str, Any] = {
    **READABLE_ONLY_MESSAGE,
    "reasoning_meta": {"reasoning_details": DETAILS},
}


def _config(provider_id: str) -> ProviderConfig:
    return ProviderConfig(
        id=provider_id,
        name=provider_id,
        adapter="openai_compatible",
        base_url=f"https://{provider_id}.example/v1",
        connections=[
            ConnectionConfig(
                id="api-key",
                type="api_key",
                label="Key",
                auth=AuthConfig(
                    header="Authorization",
                    prefix="Bearer ",
                    credential_key=f"{provider_id.upper()}_API_KEY",
                ),
            )
        ],
    )


@pytest.mark.parametrize(
    ("build_adapter", "model_id", "expected", "readable"),
    [
        # OpenRouter's documented contract: reasoning_details supersede plaintext.
        pytest.param(
            lambda: OpenRouterAdapter(_config("openrouter"), API_KEY),
            "anthropic/claude",
            REASONING_REPLAY_FIDELITY_META_PREFERRED,
            True,
            id="openrouter-inherits-meta-preferred",
        ),
        # The M2.x key-wire captures reasoning_details; meta must keep winning.
        pytest.param(
            lambda: MiniMaxAdapter(_config("minimax"), API_KEY),
            "minimax-m2.5",
            REASONING_REPLAY_FIDELITY_META_PREFERRED,
            True,
            id="minimax-key-wire-declares-nothing-narrower",
        ),
        # The subscription speaks Messages: only signed thinking blocks replay.
        pytest.param(
            lambda: bind_connection(
                MiniMaxAdapter(_config("minimax"), API_KEY),
                provider_id="minimax",
                connection_id="subscription",
                model_lookup=None,
            ),
            "MiniMax-M2.7",
            REASONING_REPLAY_FIDELITY_META_ONLY,
            False,
            id="minimax-subscription-messages-meta-only",
        ),
        # Copilot's Messages wire carries only signed thinking blocks.
        pytest.param(
            lambda: make_copilot_adapter(
                metadata=copilot_metadata("Anthropic", "claude-sonnet-4.6", ["/v1/messages"])
            ),
            "claude-sonnet-4.6",
            REASONING_REPLAY_FIDELITY_META_ONLY,
            False,
            id="github-copilot-messages-meta-only",
        ),
        pytest.param(
            lambda: KimiAdapter(_config("kimi"), API_KEY),
            "kimi-k3",
            REASONING_REPLAY_FIDELITY_READABLE_ONLY,
            True,
            id="kimi-readable-only",
        ),
        # Without a catalog lookup the Cloud profile disables Reasoning.
        pytest.param(
            lambda: OllamaCloudAdapter(
                _config("ollama-cloud"), "ollama-secret", connection_mode=OLLAMA_CLOUD_MODE
            ),
            "glm-5.2",
            REASONING_REPLAY_FIDELITY_READABLE_ONLY,
            False,
            id="ollama-cloud-without-catalog",
        ),
        pytest.param(
            lambda: AnthropicCompatibleAdapter(_config("anthropic-compatible"), "secret"),
            "claude",
            REASONING_REPLAY_FIDELITY_META_ONLY,
            False,
            id="anthropic-compatible-meta-only",
        ),
        pytest.param(
            lambda: MistralAdapter(_config("mistral"), API_KEY),
            "mistral-large",
            REASONING_REPLAY_FIDELITY_META_ONLY,
            False,
            id="mistral-meta-only",
        ),
    ],
)
def test_wire_declares_its_reasoning_replay_fidelity(
    build_adapter: Callable[[], ProviderAdapter], model_id: str, expected: str, readable: bool
) -> None:
    adapter = build_adapter()
    assert adapter.reasoning_replay_fidelity(model_id) == expected
    assert adapter.supports_readable_reasoning_replay(model_id) is readable


@pytest.mark.parametrize(
    ("adapter_class", "provider_id", "message", "expected_reasoning"),
    [
        pytest.param(
            OpenAICompatibleAdapter,
            "minimal",
            BOTH_CLASSES_MESSAGE,
            {"reasoning_details": DETAILS},
            id="meta-preferred-meta-supersedes-readable",
        ),
        pytest.param(
            OpenAICompatibleAdapter,
            "minimal",
            {**READABLE_ONLY_MESSAGE, "reasoning_meta": {"encrypted_content": "opaque-bytes"}},
            {"encrypted_content": "opaque-bytes"},
            id="meta-preferred-encrypted-content-alone-counts-as-meta",
        ),
        pytest.param(
            OpenAICompatibleAdapter,
            "minimal",
            READABLE_ONLY_MESSAGE,
            {"reasoning_content": READABLE},
            id="meta-preferred-readable-only-turn-replays-readably",
        ),
        pytest.param(
            OpenAICompatibleAdapter,
            "minimal",
            ANSWER,
            {},
            id="meta-preferred-turn-without-reasoning-carries-nothing",
        ),
        pytest.param(
            KimiAdapter,
            "kimi",
            BOTH_CLASSES_MESSAGE,
            {"reasoning_content": READABLE},
            id="readable-only-strips-stray-meta",
        ),
        pytest.param(
            MistralAdapter,
            "mistral",
            READABLE_ONLY_MESSAGE,
            {},
            id="meta-only-never-emits-readable-field",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_replay_serializes_and_estimates_exactly_one_reasoning_class(
    adapter_class: type[OpenAICompatibleAdapter],
    provider_id: str,
    message: dict[str, Any],
    expected_reasoning: dict[str, Any],
) -> None:
    route = respx.post(f"https://{provider_id}.example/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=CHAT_RESPONSE)
    )
    adapter = adapter_class(_config(provider_id), API_KEY)
    history = [
        {"role": "user", "content": "Question"},
        dict(message),
        {"role": "user", "content": "Next"},
    ]

    try:
        await adapter.send(history, model_id="m")
        estimate = adapter.estimate_request_input_tokens(history, model_id="m")
    finally:
        await adapter.aclose()

    wire_messages = json.loads(route.calls.last.request.content)["messages"]
    replayed = wire_messages[1]
    assert {key: replayed[key] for key in REASONING_KEYS if key in replayed} == expected_reasoning
    assert estimate == estimate_structured_tokens(wire_messages)[0]


@respx.mock
@pytest.mark.asyncio
async def test_replayed_reasoning_counts_its_reported_tokens_and_never_reaches_the_wire() -> None:
    """Replay costs what the Provider reported for the turn (measured 2026-10-19)."""
    route = respx.post("https://minimal.example/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=CHAT_RESPONSE)
    )
    adapter = OpenAICompatibleAdapter(_config("minimal"), API_KEY)
    replayed = {**BOTH_CLASSES_MESSAGE, REPORTED_REASONING_TOKENS_FIELD: 2476}
    history = [
        {"role": "user", "content": "Question"},
        replayed,
        {"role": "user", "content": "Next"},
    ]
    without_reasoning = [history[0], dict(ANSWER), history[2]]
    unreplayed = {**ANSWER, REPORTED_REASONING_TOKENS_FIELD: 2476}

    try:
        await adapter.send(history, model_id="m")
        estimate = estimate_wire_request_input_tokens(adapter, history, model_id="m")
        baseline = estimate_wire_request_input_tokens(adapter, without_reasoning, model_id="m")
        stripped = estimate_wire_request_input_tokens(
            adapter, [history[0], unreplayed, history[2]], model_id="m"
        )
    finally:
        await adapter.aclose()

    sent = json.loads(route.calls.last.request.content)["messages"][1]
    assert REPORTED_REASONING_TOKENS_FIELD not in sent
    assert sent["reasoning_details"] == DETAILS
    assert estimate == baseline + 2476 + REPLAYED_REASONING_FRAMING_TOKENS
    # A turn whose reasoning is not replayed adds nothing.
    assert stripped == baseline
