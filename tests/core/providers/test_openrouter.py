"""OpenRouter request shaping: reasoning render, routing policy, cache affinity and markers,
and the stateless Responses route for GPT-5.6."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx

from core.models.models import Capabilities, Model, ReasoningCapabilities
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.utils.tokens import estimate_structured_tokens
from tests.core.providers.openrouter_test_support import (
    CHAT_SUCCESS,
    CHAT_URL,
    HELLO,
    RESPONSES_MODEL,
    RESPONSES_URL,
    catalog_lookup,
    catalog_model,
    chat_sse,
    openrouter_adapter,
    responses_sse,
    sent_body,
)

EPHEMERAL = {"type": "ephemeral"}

_REASONING_CATALOG = catalog_lookup(
    catalog_model("deepseek/deepseek-v4-pro", control="levels", levels=("high", "xhigh")),
    catalog_model("some/model-without-ladder", control="levels"),
    catalog_model("some/toggle-model", control="on_off"),
    catalog_model("anthropic/claude-opus-4-1", control="budget"),
    catalog_model("openai/gpt-4o", reasoning=False),
)

_ALLOWED_ROUTING = {
    "mode": "allowed",
    "providers": ["anthropic", "amazon-bedrock"],
    "blocked": ["google-vertex"],
    "allow_fallbacks": False,
}


@pytest.mark.parametrize(
    ("model_id", "request_kwargs", "reasoning"),
    [
        pytest.param("openai/gpt-5.2", {"thinking_effort": "xhigh"}, {"effort": "xhigh"}),
        pytest.param(
            "openai/gpt-5.2",
            {"reasoning_effort": "xhigh"},
            {"effort": "xhigh"},
            id="generic-reasoning-effort-kwarg",
        ),
        pytest.param("openai/gpt-5.2", {"thinking_effort": "max"}, {"effort": "xhigh"}, id="max"),
        pytest.param("openai/gpt-5.2", {"thinking_effort": "none"}, {"effort": "none"}, id="off"),
        pytest.param("openai/gpt-5.2", {}, None, id="default-omits-reasoning"),
        pytest.param(
            "deepseek/deepseek-v4-pro",
            {"thinking_effort": "medium"},
            {"effort": "high"},
            id="snaps-within-model-ladder",
        ),
        pytest.param(
            "some/model-without-ladder",
            {"thinking_effort": "low"},
            {"effort": "low"},
            id="empty-ladder-uses-provider-floor",
        ),
        pytest.param(
            "some/toggle-model",
            {"thinking_effort": "high"},
            {"enabled": True},
            id="on-off-on",
        ),
        pytest.param(
            "some/toggle-model",
            {"thinking_effort": "none"},
            {"enabled": False},
            id="on-off-off",
        ),
        pytest.param(
            "anthropic/claude-opus-4-1",
            {"thinking_effort": "high"},
            {"effort": "high"},
            id="budget-renders-effort",
        ),
        pytest.param(
            "openai/gpt-4o",
            {"thinking_effort": "high", "reasoning": {"effort": "high"}, "include_reasoning": True},
            None,
            id="catalog-without-reasoning-strips-controls",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_reasoning_renders_openrouter_controls(
    model_id: str,
    request_kwargs: dict[str, Any],
    reasoning: dict[str, Any] | None,
) -> None:
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=CHAT_SUCCESS))

    await openrouter_adapter(_REASONING_CATALOG).send(HELLO, model_id=model_id, **request_kwargs)

    body = sent_body(route)
    assert body.get("reasoning") == reasoning
    assert "include_reasoning" not in body
    assert "reasoning_effort" not in body
    # OpenRouter maps effort to a budget itself; vBot never sends a token budget.
    assert "budget_tokens" not in body


@pytest.mark.parametrize(
    ("routing", "expected_provider"),
    [
        pytest.param(
            {"default": _ALLOWED_ROUTING, "models": {}},
            {
                "only": ["anthropic", "amazon-bedrock"],
                "ignore": ["google-vertex"],
                "allow_fallbacks": False,
            },
            id="global-allowed-and-blocked",
        ),
        pytest.param(
            {
                "default": {**_ALLOWED_ROUTING, "blocked": ["deepinfra"], "allow_fallbacks": True},
                "models": {
                    "anthropic/claude-sonnet-4": {
                        "mode": "ordered",
                        "providers": ["google-vertex/europe", "anthropic"],
                        "blocked": ["chutes"],
                        "allow_fallbacks": False,
                    }
                },
            },
            {
                "order": ["google-vertex/europe", "anthropic"],
                "ignore": ["deepinfra", "chutes"],
                "allow_fallbacks": False,
            },
            id="model-override-replaces-selection-and-adds-blocks",
        ),
        pytest.param(
            {
                "default": {
                    "mode": "ordered",
                    "providers": ["anthropic"],
                    "blocked": ["deepinfra"],
                    "allow_fallbacks": True,
                },
                "models": {
                    "anthropic/claude-sonnet-4": {
                        "mode": "automatic",
                        "providers": [],
                        "blocked": [],
                        "allow_fallbacks": True,
                    }
                },
            },
            {"ignore": ["deepinfra"]},
            id="automatic-override-clears-global-selection",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_routing_policy_renders_the_provider_preferences(
    routing: dict[str, Any], expected_provider: dict[str, Any]
) -> None:
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=CHAT_SUCCESS))

    await openrouter_adapter(routing=routing).send(HELLO, model_id="anthropic/claude-sonnet-4")

    assert sent_body(route)["provider"] == expected_provider


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        pytest.param({}, None, id="no-caller-limit"),
        pytest.param({"max_tokens": 900}, 900, id="caller-limit"),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_chat_leaves_the_output_allowance_to_openrouter(
    kwargs: dict[str, Any], expected: int | None
) -> None:
    """OpenRouter refuses ``input + max_tokens`` beyond the window before the Model runs."""
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=CHAT_SUCCESS))
    model = replace(
        catalog_model("stealth/crouton-alpha"), context_window=1_048_576, max_output_tokens=943_718
    )
    adapter = openrouter_adapter(model_lookup=catalog_lookup(model))

    await adapter.send(HELLO, model_id="stealth/crouton-alpha", **kwargs)

    assert sent_body(route).get("max_tokens") == expected


def test_session_id_is_stable_per_cache_lineage_scoped_and_opaque() -> None:
    adapter = openrouter_adapter()

    def session_id(session: str, lineage: str) -> str:
        kwargs = adapter.request_context_kwargs(
            project_id="vbot",
            agent_id="builder",
            session_id=session,
            prompt_cache_affinity_id=lineage,
        )
        return str(kwargs["session_id"])

    first = session_id("main", "shared-lineage")

    assert session_id("reflection-fork", "shared-lineage") == first
    assert session_id("main", "other-lineage") != first
    assert first.startswith("vbot-")
    for local_value in ("builder", "main", "shared-lineage"):
        assert local_value not in first
    assert len(first) < 256


def _marked(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(part, dict) and "cache_control" in part for part in content
    )


@pytest.mark.parametrize(
    ("model_id", "marked"),
    [
        ("anthropic/claude-sonnet-4.6", True),
        pytest.param("~anthropic/claude-haiku-latest", True, id="auto-router"),
        ("deepseek/deepseek-v3.2", True),
        ("qwen/qwen3-max", True),
        ("qwen/qwen-plus", True),
        ("qwen/qwen3.6-plus", True),
        ("qwen/qwen3-coder-plus", True),
        ("qwen/qwen3-coder-flash", True),
        ("qwen/qwen3.5-plus-02-15", False),
        ("qwen/qwen3.5-flash-02-23", False),
        ("qwen/qwen3-30b-a3b-instruct-2507", False),
        ("openai/gpt-5.2", False),
    ],
)
@pytest.mark.parametrize("streaming", [False, True], ids=["send", "stream"])
@respx.mock
@pytest.mark.asyncio
async def test_documented_explicit_cache_models_carry_an_envelope_cache_marker(
    model_id: str, marked: bool, streaming: bool
) -> None:
    route = respx.post(CHAT_URL).mock(
        return_value=(
            chat_sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
            if streaming
            else httpx.Response(200, json=CHAT_SUCCESS)
        )
    )
    adapter = openrouter_adapter()
    history = [{"role": "system", "content": "You are helpful."}, {"role": "user", "content": "Hi"}]
    if streaming:
        _ = [delta async for delta in adapter.stream(history, model_id=model_id)]
    else:
        await adapter.send(history, model_id=model_id)

    messages = sent_body(route)["messages"]
    if marked:
        assert messages[0]["content"] == [
            {"type": "text", "text": "You are helpful.", "cache_control": EPHEMERAL}
        ]
    else:
        # Models outside the documented opt-in set keep their ordinary wire content.
        assert messages[0]["content"] == "You are helpful."
        assert not any(_marked(message) for message in messages)


def _alternating(count: int) -> list[dict[str, Any]]:
    return [
        {"role": "user" if index % 2 == 0 else "assistant", "content": f"m{index}"}
        for index in range(count)
    ]


@pytest.mark.parametrize(
    ("history", "expected_marks"),
    [
        pytest.param(
            [{"role": "system", "content": "Sys"}, *_alternating(6)],
            [True, False, False, False, True, True, True],
            id="system-plus-three-most-recent-within-four-breakpoints",
        ),
        pytest.param(
            [
                {"role": "user", "content": "run the tool"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "call_1", "name": "do_it", "arguments": {"x": 1}}],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "done"},
            ],
            [True, False, True],
            id="pure-tool-call-turn-cannot-carry-a-marker",
        ),
        pytest.param(
            [
                *_alternating(4),
                {"role": "user", "content": "call tools"},
                {
                    "role": "assistant",
                    "content": "working",
                    "tool_calls": [
                        {"id": key, "name": "search", "arguments": {}} for key in ("a", "b", "c")
                    ],
                },
                *[
                    {"role": "tool", "tool_call_id": key, "content": "done"}
                    for key in ("a", "b", "c")
                ],
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "continue"},
                        {"type": "media", "base64": "aW1n", "media_type": "image/png"},
                    ],
                },
            ],
            [False, False, False, False, True, True, False, False, False, True],
            id="parallel-results-and-user-note-share-one-marker-on-text-before-image",
        ),
        pytest.param(
            [
                {"role": "system", "content": [{"type": "text", "text": "Sys"}]},
                {"role": "user", "content": "Hi"},
            ],
            [True, True],
            id="list-content-is-marked-on-a-copy",
        ),
    ],
)
@pytest.mark.parametrize("model_id", ["anthropic/claude-sonnet-4.6", "qwen/qwen3-coder-flash"])
@respx.mock
@pytest.mark.asyncio
async def test_explicit_cache_history_markers_roll_over_the_most_recent_markable_messages(
    history: list[dict[str, Any]], expected_marks: list[bool], model_id: str
) -> None:
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=CHAT_SUCCESS))
    original = copy.deepcopy(history)

    await openrouter_adapter().send(history, model_id=model_id)

    messages = sent_body(route)["messages"]
    assert [_marked(message) for message in messages] == expected_marks
    for message in messages:
        content = message["content"]
        if content is not None:
            assert isinstance(content, list)
            assert all(part["type"] == "text" for part in content if "cache_control" in part)
    # Chat sends its live history without copying it; markers stay on the wire.
    assert history == original


def _gpt_5_6_lookup(model_id: str) -> Model:
    return Model(
        model_id=model_id,
        name=model_id,
        capabilities=Capabilities(
            vision=True,
            tools=True,
            json_mode=True,
            reasoning=ReasoningCapabilities(
                supported=True, control="levels", levels=("low", "medium", "high", "xhigh")
            ),
            supported_parameters=("tools", "parallel_tool_calls", "response_format", "reasoning"),
        ),
        context_window=400_000,
        max_output_tokens=128_000,
    )


@respx.mock
@pytest.mark.asyncio
async def test_gpt_5_6_sends_stateless_responses_and_replays_exact_output() -> None:
    route = respx.post(RESPONSES_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "resp_new",
                "output": [
                    {"type": "reasoning", "id": "rs_new", "encrypted_content": "cipher-new"},
                    {
                        "type": "message",
                        "id": "msg_new",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": "Done"}],
                    },
                ],
                "usage": {"input_tokens": 9, "output_tokens": 4},
            },
        )
    )
    adapter = openrouter_adapter(
        _gpt_5_6_lookup, routing={"default": _ALLOWED_ROUTING, "models": {}}
    )
    prior_output = [
        {"type": "reasoning", "id": "rs_old", "encrypted_content": "cipher-old"},
        {
            "type": "message",
            "id": "msg_old",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "Earlier"}],
        },
    ]

    response = await adapter.send(
        [
            {"role": "user", "content": "First"},
            {
                "role": "assistant",
                "content": "Earlier",
                "phase": "commentary",
                "reasoning_meta": {"response_output": prior_output},
            },
            {"role": "user", "content": "Continue"},
        ],
        model_id=RESPONSES_MODEL,
        thinking_effort="high",
        session_id="vbot-session",
        tools=[
            {
                "name": "lookup",
                "description": "Look up a value.",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": [],
                },
            }
        ],
    )

    body = sent_body(route)
    assert body["input"][1:3] == prior_output
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["store"] is False
    assert body["session_id"] == "vbot-session"
    assert body["provider"]["only"] == ["anthropic", "amazon-bedrock"]
    # Explicit opt-out of Responses-style automatic strict Tool normalization.
    assert body["tools"][0]["strict"] is False
    assert body["tools"][0]["parameters"]["required"] == []
    assert "temperature" not in body
    normalized = adapter.normalize_response(response)
    assert normalized["content"] == "Done"
    assert normalized["phase"] == "final_answer"
    assert normalized["reasoning_meta"]["response_output"] == response["output"]


@respx.mock
@pytest.mark.asyncio
async def test_gpt_5_6_streams_through_responses() -> None:
    completed = {
        "id": "resp_stream",
        "output": [
            {
                "type": "message",
                "id": "msg_stream",
                "role": "assistant",
                "phase": "final_answer",
                "content": [{"type": "output_text", "text": "Hi"}],
            }
        ],
        "usage": {"input_tokens": 2, "output_tokens": 1},
    }
    route = respx.post(RESPONSES_URL).mock(
        return_value=responses_sse(
            ("response.output_text.delta", {"delta": "Hi"}),
            ("response.completed", {"response": completed}),
        )
    )

    adapter = openrouter_adapter(_gpt_5_6_lookup)
    model_id = "openai/gpt-5.6-terra"
    image = {"type": "media", "media_type": "image/png", "base64": "aW1n"}
    messages = [
        {"role": "user", "content": [image]},
        {
            "role": "assistant",
            "tool_calls": [{"id": "call_1", "name": "read", "arguments": {}}],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "loaded",
            TOOL_RESULT_CONTENT_BLOCKS_FIELD: [image],
        },
    ]
    deltas = [
        delta
        async for delta in adapter.stream(messages, model_id=model_id, thinking_effort="medium")
    ]

    body = sent_body(route)
    user, _, tool = body["input"]
    for part in (user["content"][0], tool["output"][-1]):
        assert part == {
            "type": "input_image",
            "image_url": "data:image/png;base64,aW1n",
            "detail": "auto",
        }
    estimated = estimate_structured_tokens(body["input"], model_id=model_id)[0]
    assert adapter.estimate_request_input_tokens(messages, model_id=model_id) == estimated
    assert body["stream"] is True
    assert body["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert [delta["type"] for delta in deltas] == [
        "content_delta",
        "reasoning_meta",
        "usage",
        "finish",
    ]


@respx.mock
@pytest.mark.asyncio
async def test_routing_options_normalize_global_and_model_catalogs() -> None:
    adapter = openrouter_adapter()
    respx.get("https://openrouter.ai/api/v1/providers").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"name": "Anthropic", "slug": "anthropic"},
                    {"name": "Google", "slug": "google-vertex"},
                ]
            },
        )
    )
    respx.get("https://openrouter.ai/api/v1/models/anthropic/claude-sonnet-4/endpoints").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "endpoints": [
                        {"provider_name": "Google", "tag": "google-vertex/europe"},
                        {"provider_name": "Anthropic", "tag": "anthropic"},
                    ]
                }
            },
        )
    )

    assert await adapter.routing_provider_options() == [
        {"slug": "anthropic", "name": "Anthropic"},
        {"slug": "google-vertex", "name": "Google"},
    ]
    assert await adapter.routing_provider_options("anthropic/claude-sonnet-4") == [
        {"slug": "anthropic", "name": "Anthropic"},
        {"slug": "google-vertex/europe", "name": "Google"},
    ]


@respx.mock
@pytest.mark.asyncio
async def test_routing_options_retry_http_500(monkeypatch: pytest.MonkeyPatch) -> None:

    route = respx.get("https://openrouter.ai/api/v1/providers")
    route.side_effect = [
        httpx.Response(500, text="Internal Server Error"),
        httpx.Response(200, json={"data": [{"name": "Anthropic", "slug": "anthropic"}]}),
    ]

    options = await openrouter_adapter().routing_provider_options()

    assert options == [{"slug": "anthropic", "name": "Anthropic"}]
    assert route.call_count == 2
