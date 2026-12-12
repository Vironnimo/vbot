"""OpenAI Adapter requests: wire selection, payload shaping, headers and reasoning efforts."""

from __future__ import annotations

import base64
import io
import json
from dataclasses import replace
from typing import Any, Literal

import httpx
import pytest
import respx
from PIL import Image

from core.attachments.images import ImageResolution
from core.providers.adapter import (
    IMAGE_WIRE_MEDIA_TYPES,
    TOOL_RESULT_CONTENT_BLOCKS_FIELD,
    request_input_budget,
    session_request_context,
)
from core.providers.errors import ProviderAuthError, ProviderError
from core.providers.openai import (
    CODEX_EXTRA_HEADERS,
    OPENAI_SUBSCRIPTION_DEFAULT_INSTRUCTIONS,
    OpenAIAdapter,
)
from core.providers.providers import RequestInput
from core.sessions import SessionAddress
from core.utils.tokens import estimate_structured_tokens, estimate_tokens

from .openai_test_support import (
    ACCOUNT_ID,
    API_KEY,
    CHAT_COMPLETIONS_URL,
    CODEX_TOOLS,
    COMPLETED_RESPONSE,
    OPENAI_SUBSCRIPTION_URL,
    PLATFORM_RESPONSES_URL,
    SAMPLE_MESSAGES,
    RotatingTokenGetter,
    bundled_model_lookup,
    codex_adapter,
    codex_payload,
    codex_sse,
    codex_sse_response,
    gpt_reasoning_model,
    jwt_with_account,
    ladder_model_lookup,
    platform_adapter,
    platform_payload,
    send_codex_request,
    sse_response,
    subscription_config,
)


@pytest.mark.asyncio
async def test_subscription_cache_routing_by_agent_and_working_project() -> None:
    subscription = codex_adapter()
    platform = platform_adapter()
    first = SessionAddress(None, "coder", "first")
    second = SessionAddress(None, "coder", "second")

    def context(
        adapter: OpenAIAdapter,
        address: SessionAddress,
        working_project: str | None,
        kind: Literal["chat", "compaction"] = "chat",
    ) -> dict[str, Any]:
        return session_request_context(
            adapter,
            address,
            working_project_id=working_project,
            lineage_id=address.session_id,
            generation_id=None,
            kind=kind,
        )

    try:
        start = context(subscription, first, "repo")
        route = start["prompt_cache_affinity_id"]
        other = context(subscription, second, "repo")
        assert other["prompt_cache_affinity_id"] == route
        assert other["conversation_id"] != start["conversation_id"]
        assert context(subscription, second, "repo", "compaction") == other
        for address, working_project in [
            (second, "another-repo"),
            (SessionAddress(None, "other-agent", "second"), "repo"),
            (SessionAddress("repo", "coder", "second"), "repo"),
        ]:
            assert (
                context(subscription, address, working_project)["prompt_cache_affinity_id"] != route
            )
        assert context(subscription, second, None)["prompt_cache_affinity_id"] == second.session_id
        assert context(platform, second, "repo")["prompt_cache_affinity_id"] == second.session_id
    finally:
        await subscription.aclose()
        await platform.aclose()


# ---------------------------------------------------------------------------
# api-key connection: public Responses defaults and legacy Chat Completions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("completion", "outcome"),
    [
        pytest.param(
            {
                "id": "chatcmpl-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello back"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            },
            {"usage": {"input_tokens": 1, "output_tokens": 2}, "terminal_outcome": "stop"},
            id="finished-with-usage",
        ),
        pytest.param(
            {"choices": [{"message": {"role": "assistant", "content": "Hello back"}}]},
            {"terminal_outcome": "unknown"},
            id="no-finish-reason-or-usage",
        ),
    ],
)
@pytest.mark.asyncio
async def test_api_key_legacy_chat_posts_chat_completions_without_codex_routing(
    completion, outcome
) -> None:
    """Legacy chat keeps its endpoint; Codex headers and context stay off."""

    adapter = platform_adapter()
    context = adapter.request_context_kwargs(
        agent_id="orchestrator",
        session_id="sess-42",
        prompt_cache_affinity_id="shared-cache-lineage",
    )

    with respx.mock:
        route = respx.post(CHAT_COMPLETIONS_URL).mock(
            return_value=httpx.Response(200, json=completion)
        )
        response = await adapter.send(SAMPLE_MESSAGES, model_id="gpt-4.1", **context)

    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    for codex_header in (
        "OpenAI-Beta",
        "originator",
        "chatgpt-account-id",
        "session_id",
        "x-client-request-id",
    ):
        assert codex_header not in request.headers
    payload = json.loads(request.content)
    assert payload.pop("max_tokens") > 0
    assert payload == {
        "model": "gpt-4.1",
        "messages": SAMPLE_MESSAGES,
        "prompt_cache_key": "shared-cache-lineage",
    }
    assert adapter.normalize_response(response) == {
        "role": "assistant",
        "content": "Hello back",
        "reasoning": None,
        "reasoning_meta": None,
        "tool_calls": None,
        **outcome,
    }


@pytest.mark.parametrize(
    ("model_id", "explicit_key", "expected_key"),
    [
        ("gpt-5.2", None, "shared-lineage"),
        ("gpt-5.5-pro", "override", "override"),
        ("gpt-5.6", None, None),
        ("gpt-6.2-sol", "accounting-key", "accounting-key"),
        ("future-model", None, None),
    ],
)
@pytest.mark.asyncio
async def test_platform_responses_routes_only_earlier_models_by_affinity(
    model_id: str, explicit_key: str | None, expected_key: str | None
) -> None:
    adapter = platform_adapter()
    try:
        context = adapter.request_context_kwargs(
            agent_id="agent", session_id="fork", prompt_cache_affinity_id="shared-lineage"
        )
        if explicit_key is not None:
            context["prompt_cache_key"] = explicit_key
        body = await platform_payload(adapter, model_id=model_id, **context)
        assert body.get("prompt_cache_key") == expected_key
        assert "prompt_cache_retention" not in body and "prompt_cache_options" not in body
    finally:
        await adapter.aclose()


@pytest.mark.parametrize(
    ("model_id", "endpoint", "reasoning_fact"),
    [
        pytest.param("future-platform-model", PLATFORM_RESPONSES_URL, None, id="unknown-family"),
        pytest.param(
            "future-platform-model",
            PLATFORM_RESPONSES_URL,
            False,
            id="explicit-catalog-non-reasoning-beats-modern-default",
        ),
        pytest.param("gpt-99-sol", PLATFORM_RESPONSES_URL, None, id="new-generation"),
        pytest.param("gpt-6.2-sol-2026-12-01", PLATFORM_RESPONSES_URL, None, id="new-snapshot"),
        pytest.param(
            "ft:gpt-6.2-sol:org:custom:abc", PLATFORM_RESPONSES_URL, None, id="modern-fine-tune"
        ),
        pytest.param("gpt-4", CHAT_COMPLETIONS_URL, None, id="original-legacy-gpt"),
        pytest.param("gpt-4o-2024-08-06", CHAT_COMPLETIONS_URL, None, id="legacy-snapshot"),
        pytest.param(
            "ft:gpt-4o-2024-08-06:org:custom:abc",
            CHAT_COMPLETIONS_URL,
            None,
            id="legacy-fine-tune",
        ),
        pytest.param(
            "ft:gpt-4o-2024-08-06:org:custom:abc",
            CHAT_COMPLETIONS_URL,
            True,
            id="legacy-fine-tune-explicit-catalog-reasoning",
        ),
        pytest.param("gpt-audio-2", CHAT_COMPLETIONS_URL, None, id="chat-audio-family"),
    ],
)
@pytest.mark.asyncio
async def test_platform_listed_models_inherit_current_defaults_or_legacy_family_routes(
    model_id: str, endpoint: str, reasoning_fact: bool | None
) -> None:
    model = OpenAIAdapter.normalize_catalog_entry(
        {"id": model_id, "object": "model", "supports_reasoning": reasoning_fact}
    )
    adapter = platform_adapter(model_lookup=lambda _model_id: model)
    try:
        with respx.mock:
            route = respx.post(endpoint).mock(
                return_value=httpx.Response(200, json={"output": [], "choices": []})
            )
            await adapter.send(
                SAMPLE_MESSAGES, model_id=model_id, thinking_effort="max", tools=CODEX_TOOLS
            )

        profile = adapter.wire_profile(model_id)
        assert profile.status == "inferred"
        request = route.calls.last.request
        payload = json.loads(request.content)
        assert payload["model"] == model_id
        assert "OpenAI-Beta" not in request.headers
        assert "chatgpt-account-id" not in request.headers
        if endpoint == PLATFORM_RESPONSES_URL:
            if reasoning_fact is False:
                assert "reasoning" not in payload
            else:
                assert payload["reasoning"] == {"effort": "max", "summary": "auto"}
            assert payload["store"] is False
            assert payload["max_output_tokens"] > 0
            assert "messages" not in payload
            assert all(tool["strict"] is False for tool in payload["tools"])
        else:
            assert payload["messages"] == SAMPLE_MESSAGES
            assert "store" not in payload
            if reasoning_fact is True:
                assert payload["reasoning_effort"] == "high"
            else:
                assert "reasoning_effort" not in payload
            assert "reasoning" not in payload
            assert all(tool["function"]["strict"] is False for tool in payload["tools"])
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_platform_401_does_not_refresh_static_api_key() -> None:
    """Static API keys never acquire an OAuth recovery capability."""

    adapter = platform_adapter(model_lookup=gpt_reasoning_model)

    with respx.mock:
        route = respx.post(PLATFORM_RESPONSES_URL).mock(
            return_value=httpx.Response(401, json={"error": {"message": "Invalid API key"}})
        )
        with pytest.raises(ProviderAuthError):
            await adapter.send(SAMPLE_MESSAGES, model_id="gpt-5.6-terra")

    assert route.call_count == 1


@pytest.mark.parametrize(
    ("model_id", "effort", "reasoning_context"),
    [
        pytest.param("gpt-5.6-sol", "high", "all_turns", id="gpt-5.6-all-turns"),
        pytest.param("gpt-5.5", None, None, id="earlier-model-without-context"),
    ],
)
@pytest.mark.asyncio
async def test_platform_responses_sends_reasoning_context_only_when_the_wire_profile_declares_it(
    model_id: str, effort: str | None, reasoning_context: str | None
) -> None:
    adapter = platform_adapter(model_lookup=gpt_reasoning_model)
    output = [
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"},
        {
            "type": "message",
            "role": "assistant",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": "Done."}],
        },
    ]
    completed: dict[str, Any] = {"id": "resp_1", "status": "completed", "output": output}
    if reasoning_context is not None:
        completed["reasoning"] = {"context": reasoning_context}

    with respx.mock:
        route = respx.post(PLATFORM_RESPONSES_URL).mock(
            return_value=httpx.Response(200, json=completed)
        )
        response = await adapter.send(SAMPLE_MESSAGES, model_id=model_id, thinking_effort=effort)

    payload = json.loads(route.calls.last.request.content)
    normalized = adapter.normalize_response(response, model_id=model_id)
    if reasoning_context is None:
        assert "reasoning" not in payload
    else:
        assert payload["reasoning"] == {
            "effort": effort,
            "summary": "auto",
            "context": reasoning_context,
        }
    assert payload["store"] is False
    assert "stream" not in payload
    assert normalized["content"] == "Done."
    assert normalized["phase"] == "final_answer"
    assert normalized["reasoning_meta"]["response_output"] == output
    assert normalized["reasoning_meta"].get("reasoning_context") == reasoning_context
    assert adapter.reasoning_replay_policy(model_id) == "full_history"


@pytest.mark.asyncio
async def test_platform_output_budget_uses_the_api_key_context_window() -> None:
    """Output budgeting clamps against the active Connection's window, not the Model-wide one."""

    model = gpt_reasoning_model(
        "gpt-5.5", connection_context_windows={"api-key": 16_000, "subscription": 272_000}
    )
    adapter = platform_adapter(model_lookup=lambda _model_id: model)

    payload = await platform_payload(adapter, model_id="gpt-5.5")

    assert 0 < payload["max_output_tokens"] < 16_000


_ASTRA_AUDIO = {"audio/wav", "audio/mpeg", "audio/mp4", "audio/ogg", "audio/webm"}


@pytest.mark.parametrize(
    ("adapter_factory", "model_id", "expected"),
    [
        pytest.param(
            platform_adapter,
            "gpt-4.1",
            IMAGE_WIRE_MEDIA_TYPES | {"audio/wav", "audio/mpeg", "application/pdf"},
            id="chat-completions",
        ),
        pytest.param(
            platform_adapter,
            "gpt-5.5",
            IMAGE_WIRE_MEDIA_TYPES | {"application/pdf"},
            id="platform-responses",
        ),
        pytest.param(codex_adapter, "gpt-5.5", IMAGE_WIRE_MEDIA_TYPES, id="codex-responses"),
        pytest.param(
            platform_adapter,
            "gpt-6.3-astra",
            IMAGE_WIRE_MEDIA_TYPES | _ASTRA_AUDIO | {"application/pdf"},
            id="platform-astra-audio",
        ),
        pytest.param(
            codex_adapter,
            "gpt-6.3-astra",
            IMAGE_WIRE_MEDIA_TYPES | _ASTRA_AUDIO,
            id="codex-astra-audio",
        ),
    ],
)
def test_wire_media_support_follows_the_selected_wire(adapter_factory, model_id, expected) -> None:
    assert adapter_factory().wire_media_support(model_id) == expected


@pytest.mark.parametrize(
    ("make_adapter", "get_payload"),
    [(platform_adapter, platform_payload), (codex_adapter, codex_payload)],
)
@pytest.mark.asyncio
async def test_astra_audio_uses_responses_parts_in_user_input_and_tool_results(
    make_adapter, get_payload
) -> None:
    model_id = "gpt-6.3-astra"
    adapter = make_adapter()
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "compare"},
                {"type": "media", "media_type": "audio/wav", "base64": "d2F2"},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "read-audio",
            "content": "loaded",
            TOOL_RESULT_CONTENT_BLOCKS_FIELD: [
                {"type": "media", "media_type": "audio/ogg", "base64": "b2dn"},
            ],
        },
    ]
    try:
        payload = await get_payload(adapter, messages, model_id=model_id)
        user, tool = payload["input"]
        assert user["content"] == [
            {"type": "input_text", "text": "compare"},
            {"type": "input_audio", "audio_url": "data:audio/wav;base64,d2F2"},
        ]
        assert tool["output"] == [
            {"type": "input_text", "text": "loaded"},
            {"type": "input_audio", "audio_url": "data:audio/ogg;base64,b2dn"},
        ]
        estimated = estimate_structured_tokens(payload["input"], model_id=model_id)[0]
        if instructions := payload.get("instructions"):
            estimated += estimate_tokens(instructions)[0]
        assert adapter.estimate_request_input_tokens(messages, model_id=model_id) == estimated
    finally:
        await adapter.aclose()


# ---------------------------------------------------------------------------
# subscription connection: Codex Responses request shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_send_posts_responses_payload_with_account_and_beta_headers() -> None:
    """Codex send() targets ``/codex/responses`` with only the adapter-owned headers."""

    access_token = jwt_with_account()
    config = replace(subscription_config(), extra_headers={"X-Injected": "leak"})
    adapter = codex_adapter(access_token, config=config)
    output = [{"type": "message", "content": [{"type": "output_text", "text": "Hi"}]}]

    with respx.mock:
        route = respx.post(OPENAI_SUBSCRIPTION_URL).mock(
            return_value=codex_sse_response(
                {
                    "id": "resp_1",
                    "status": "completed",
                    "output": output,
                    "usage": {"input_tokens": 2, "output_tokens": 3},
                }
            )
        )
        response = await adapter.send(
            SAMPLE_MESSAGES,
            model_id="gpt-5-codex",
            thinking_effort="max",
            response_format={"type": "json_object"},
            temperature=0.2,
            tools=[
                {
                    "name": "search",
                    "description": "Search docs",
                    "parameters": {"type": "object"},
                    "strict": True,
                }
            ],
        )

    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {access_token}"
    assert request.headers["chatgpt-account-id"] == ACCOUNT_ID
    assert request.headers["OpenAI-Beta"] == CODEX_EXTRA_HEADERS["OpenAI-Beta"]
    assert request.headers["originator"] == CODEX_EXTRA_HEADERS["originator"]
    assert "X-Injected" not in request.headers
    assert json.loads(request.content) == {
        "model": "gpt-5-codex",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "Hello"}]}],
        "instructions": "Use concise answers.",
        "tools": [
            {
                "type": "function",
                "name": "search",
                "description": "Search docs",
                "parameters": {"type": "object"},
                "strict": False,
            }
        ],
        "reasoning": {"effort": "max", "summary": "auto"},
        "include": ["reasoning.encrypted_content"],
        "text": {"format": {"type": "json_object"}},
        "store": False,
        "stream": True,
    }
    assert adapter.normalize_response(response) == {
        "role": "assistant",
        "content": "Hi",
        "reasoning": None,
        "reasoning_meta": {"response_id": "resp_1", "response_output": output},
        "tool_calls": None,
        "usage": {"input_tokens": 2, "output_tokens": 3},
        "terminal_outcome": "stop",
    }


@pytest.mark.parametrize(("top_p", "model_id"), [(None, "gpt-5.6-luna"), (0.9, "gpt-6.2-sol")])
@pytest.mark.asyncio
async def test_codex_payload_adds_required_fields_and_drops_rejected_parameters(
    top_p, model_id
) -> None:
    """Codex needs instructions and ``store: false`` and rejects output limits and top_p."""

    payload = await codex_payload(
        codex_adapter(),
        [{"role": "user", "content": "Hello"}],
        model_id=model_id,
        max_tokens=2048,
        max_output_tokens=1024,
        top_p=top_p,
    )

    assert payload["instructions"] == OPENAI_SUBSCRIPTION_DEFAULT_INSTRUCTIONS
    assert payload["store"] is False
    for rejected in ("max_tokens", "max_output_tokens", "top_p"):
        assert rejected not in payload


@pytest.mark.parametrize(
    ("make_adapter", "get_payload", "model_id", "required_field"),
    [
        (platform_adapter, platform_payload, "gpt-6.2-astra-2026-11-20", None),
        (platform_adapter, platform_payload, "ft:gpt-6.2-sol:org:custom:abc", None),
        (codex_adapter, codex_payload, "gpt-6.2-sol", ""),
        (platform_adapter, platform_payload, "gpt-6.3-astra", None),
        (codex_adapter, codex_payload, "gpt-6.3-astra", ""),
    ],
)
@pytest.mark.asyncio
async def test_responses_sends_and_budgets_the_standing_prompt_as_the_first_developer_message(
    make_adapter, get_payload, model_id, required_field
) -> None:
    adapter = make_adapter()
    messages = [
        {"role": "system", "content": "first block"},
        {"role": "system", "content": "second block"},
        {"role": "user", "content": "checkpoint summary"},
    ]
    payload = await get_payload(adapter, messages, model_id=model_id)
    if required_field is None:
        assert "instructions" not in payload
    else:
        assert payload["instructions"] == required_field
    assert payload["input"] == [
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "first block\n\nsecond block"}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "checkpoint summary"}]},
    ]
    assert (
        adapter.estimate_request_input_tokens(messages, model_id=model_id)
        == (estimate_structured_tokens(payload["input"], model_id=model_id)[0])
    )
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_adapter,get_payload,model_id,expected,detail",
    [
        (
            platform_adapter,
            platform_payload,
            "gpt-5.4",
            ImageResolution(6000, 32, 10_000),
            "original",
        ),
        (
            platform_adapter,
            platform_payload,
            "gpt-5.4-mini-2026-03-17",
            ImageResolution(6000, 32, 10_000),
            "original",
        ),
        (codex_adapter, codex_payload, "gpt-5.5", ImageResolution(6000, 32, 10_000), None),
        (codex_adapter, codex_payload, "gpt-6.2-sol", ImageResolution(65535, 32, 30_000), None),
        (codex_adapter, codex_payload, "gpt-6.3-astra", ImageResolution(65535, 32, 30_000), None),
        (
            platform_adapter,
            platform_payload,
            "gpt-6.3-astra",
            ImageResolution(65535, 32, 30_000),
            None,
        ),
        (platform_adapter, platform_payload, "unknown", None, None),
    ],
)
async def test_responses_budgets_the_selected_image_detail_for_user_and_tool_images(
    make_adapter, get_payload, model_id, expected, detail
) -> None:
    adapter = make_adapter()
    # Auto would truncate this input to 2048px on GPT-5.4 and undercount it.
    stream = io.BytesIO()
    Image.new("RGB", (4096, 8), "blue").save(stream, "PNG")
    data = base64.b64encode(stream.getvalue()).decode("ascii")
    image = {"type": "media", "media_type": "image/png", "base64": data}
    messages = [
        {"role": "user", "content": [image]},
        {
            "role": "tool",
            "tool_call_id": "read-image",
            "content": "loaded",
            TOOL_RESULT_CONTENT_BLOCKS_FIELD: [image],
        },
    ]
    try:
        assert adapter.image_resolution(model_id) == expected
        platform = make_adapter is platform_adapter
        if model_id == "gpt-6.3-astra":
            assert adapter.input_token_limit(model_id) == (922_000 if platform else None)
        assert adapter.request_body_limit(model_id) == (512_000_000 if platform else None)
        assert adapter.request_image_limit(model_id) == (1500 if platform else None)
        if expected and expected.max_patches == 10_000:
            assert expected.fit((4096, 4096)) == (3200, 3200)
            assert expected.fit((800, 8000)) == (600, 6000)
        payload = await get_payload(adapter, messages, model_id=model_id)
        user, tool = payload["input"]
        for part in (user["content"][0], tool["output"][-1]):
            assert part["type"] == "input_image"
            assert part.get("detail") == detail
        estimated = estimate_structured_tokens(payload["input"], model_id=model_id)[0]
        if instructions := payload.get("instructions"):
            estimated += estimate_tokens(instructions)[0]
        assert adapter.estimate_request_input_tokens(messages, model_id=model_id) == estimated
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_codex_budgets_like_every_wire_but_never_sends_an_output_limit() -> None:
    """Input that fits goes out without an output field; input beyond the window fails locally.

    The estimation margin only shrinks an allowance Codex never sends, so a
    request whose input still fits is never refused over it.
    """

    model_id = "gpt-5.6-luna"
    adapter = codex_adapter(model_lookup=ladder_model_lookup(("low", "medium", "high", "xhigh")))
    with request_input_budget(model_id, RequestInput.estimate(127_999)):
        payload = await codex_payload(adapter, model_id=model_id)
    assert "max_output_tokens" not in payload
    assert "max_tokens" not in payload

    with (
        respx.mock,
        request_input_budget(model_id, RequestInput.measured(128_000)),
        pytest.raises(ProviderError) as error,
    ):
        route = respx.post(OPENAI_SUBSCRIPTION_URL)
        await adapter.send(SAMPLE_MESSAGES, model_id=model_id)
    assert error.value.retryable is False
    assert route.call_count == 0


@pytest.mark.parametrize(
    ("context", "expected_scope"),
    [
        pytest.param(
            {
                "agent_id": "orchestrator",
                "session_id": "sess-42",
                "prompt_cache_affinity_id": "shared-cache-lineage",
            },
            "shared-cache-lineage",
            id="affinity",
        ),
        pytest.param(None, None, id="no-conversation"),
    ],
)
@pytest.mark.asyncio
async def test_codex_sse_cache_scope_headers_follow_the_request_context(
    context, expected_scope
) -> None:
    """The cache affinity rides on headers only; no conversation means no blank headers."""

    adapter = codex_adapter(responses_transport="sse")
    request_kwargs = adapter.request_context_kwargs(**context) if context else {}
    if context:
        assert request_kwargs == {
            "conversation_id": "orchestrator:sess-42",
            "prompt_cache_affinity_id": "shared-cache-lineage",
        }

    request = await send_codex_request(adapter, model_id="gpt-5-codex", **request_kwargs)

    assert request.headers.get("session_id") == expected_scope
    assert request.headers.get("x-client-request-id") == expected_scope
    body = json.loads(request.content)
    assert "conversation_id" not in body
    assert "prompt_cache_affinity_id" not in body
    assert "prompt_cache_key" not in body


@pytest.mark.asyncio
async def test_codex_sse_routing_token_follows_the_conversation_and_account() -> None:
    header = "x-codex-turn-state"
    tokens = RotatingTokenGetter([jwt_with_account(a) for a in ["a", "a", "b", "a", "a"]])
    adapter = codex_adapter(tokens, responses_transport="sse")
    body = codex_sse(
        {"type": "response.metadata", "headers": {header: "bad\r\nvalue"}},
        {"type": "response.metadata", "headers": {header: "first"}},
        {"type": "codex.response.metadata", "headers": {header: "later"}},
        {"type": "response.completed", "response": COMPLETED_RESPONSE},
    )
    try:
        with respx.mock:
            route = respx.post(OPENAI_SUBSCRIPTION_URL).mock(return_value=sse_response(body))
            for conversation in ["one", "one", "one", "one", "two"]:
                await adapter.send(
                    SAMPLE_MESSAGES,
                    model_id="gpt-5-codex",
                    conversation_id=conversation,
                    prompt_cache_affinity_id="project",
                )
            assert [call.request.headers["chatgpt-account-id"] for call in route.calls] == [
                "a",
                "a",
                "b",
                "a",
                "a",
            ]
            assert [call.request.headers.get(header) for call in route.calls] == [
                None,
                "first",
                None,
                None,
                None,
            ]
    finally:
        await adapter.aclose()


def test_codex_discovery_headers_add_account_routing_and_beta_headers() -> None:
    config = subscription_config()
    connection = config.connections[0]
    headers = OpenAIAdapter.discovery_headers(
        config, jwt_with_account(), {"User-Agent": "vbot-test"}, connection=connection
    )

    assert headers == {
        "User-Agent": "vbot-test",
        "chatgpt-account-id": ACCOUNT_ID,
        **CODEX_EXTRA_HEADERS,
    }
    with pytest.raises(ProviderAuthError):
        OpenAIAdapter.discovery_headers(config, "not-a-jwt", {}, connection=connection)


# ---------------------------------------------------------------------------
# Reasoning effort rendering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("levels", "effort", "expected"),
    [
        pytest.param(None, "max", "max", id="unknown-model-inherits-current-maximum"),
        pytest.param((), "max", "max", id="sparse-future-catalog-inherits-current-maximum"),
        pytest.param((), "none", "low", id="sparse-future-catalog-inherits-current-minimum"),
        pytest.param(
            ("medium", "high"), "none", "medium", id="catalog-minimum-overrides-inferred-off"
        ),
        pytest.param(("low", "medium"), "max", "medium", id="catalog-ladder-wins"),
    ],
)
@pytest.mark.asyncio
async def test_codex_effort_snaps_to_the_model_ladder_or_the_subscription_floor(
    levels, effort, expected
) -> None:
    model_id = "future-codex-model"
    if levels == ():
        model = OpenAIAdapter.normalize_catalog_entry({"slug": model_id})
        adapter = codex_adapter(model_lookup=lambda _model_id: model)
    else:
        adapter = codex_adapter(
            model_lookup=ladder_model_lookup(levels) if levels is not None else None
        )

    try:
        payload = await codex_payload(adapter, model_id=model_id, thinking_effort=effort)
        assert adapter.wire_profile(model_id).status == "inferred"
    finally:
        await adapter.aclose()

    assert payload["reasoning"] == {"effort": expected, "summary": "auto"}


@pytest.mark.parametrize("model_id", ["gpt-6-astra", "gpt-6.1-sol"])
@pytest.mark.parametrize(
    ("effort", "expected"),
    [
        pytest.param(None, None, id="omitted-keeps-provider-default"),
        pytest.param("turbo", None, id="unknown-effort-dropped"),
        pytest.param("none", "low", id="none-raised-to-verified-minimum"),
        pytest.param("minimal", "low", id="minimal-snaps-to-ladder"),
        pytest.param("max", "max", id="catalog-level-above-subscription-floor"),
    ],
)
@pytest.mark.asyncio
async def test_codex_gpt6_uses_catalog_efforts_and_verified_minimum(
    model_id, effort, expected
) -> None:
    lookup = bundled_model_lookup()
    adapter = codex_adapter(model_lookup=lookup)

    try:
        payload = await codex_payload(
            adapter,
            model_id=model_id,
            thinking_effort=effort,
            max_output_tokens=1234,
            top_p=0.9,
            tools=CODEX_TOOLS,
        )
    finally:
        await adapter.aclose()

    assert payload.get("reasoning", {}).get("effort") == expected
    assert "context" not in payload.get("reasoning", {})
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["store"] is False
    assert "max_output_tokens" not in payload
    assert "top_p" not in payload
    assert all(tool["strict"] is False for tool in payload["tools"])
    assert adapter.reasoning_replay_policy(model_id) == "full_history"
    intent = adapter.describe_reasoning_render(model_id, effort)
    assert intent.effort_level == expected


@pytest.mark.parametrize(
    ("model_id", "make_adapter", "send_payload", "effort", "wire_effort"),
    [
        pytest.param(
            "gpt-5.6-luna", codex_adapter, codex_payload, "none", None, id="gpt56-luna-codex-off"
        ),
        pytest.param(
            "gpt-5.6-sol", codex_adapter, codex_payload, "none", None, id="gpt56-sol-codex-off"
        ),
        pytest.param(
            "gpt-5.6-terra", codex_adapter, codex_payload, "none", None, id="gpt56-terra-codex-off"
        ),
        pytest.param(
            "gpt-5.2",
            platform_adapter,
            platform_payload,
            "max",
            "xhigh",
            id="gpt52-platform-preserves-legacy-floor",
        ),
        pytest.param(
            "gpt-6-sol",
            platform_adapter,
            platform_payload,
            "none",
            "none",
            id="platform-explicit-none",
        ),
        pytest.param(
            "gpt-6-sol", platform_adapter, platform_payload, "max", "max", id="platform-max"
        ),
        pytest.param(
            "gpt-6-sol", codex_adapter, codex_payload, "none", "low", id="codex-verified-minimum"
        ),
        pytest.param(
            "gpt-6.1-sol",
            platform_adapter,
            platform_payload,
            "none",
            "low",
            id="gpt61-platform-minimum",
        ),
        pytest.param(
            "gpt-6.1-sol",
            platform_adapter,
            platform_payload,
            "minimal",
            "low",
            id="gpt61-platform-minimal",
        ),
        pytest.param(
            "gpt-6.1-sol", platform_adapter, platform_payload, "max", "max", id="gpt61-platform-max"
        ),
        pytest.param(
            "gpt-6.1-terra",
            platform_adapter,
            platform_payload,
            "none",
            "none",
            id="terra-platform-off",
        ),
        pytest.param(
            "gpt-6.1-terra", codex_adapter, codex_payload, "none", "low", id="terra-codex-minimum"
        ),
        pytest.param(
            "gpt-6.1-terra", codex_adapter, codex_payload, "max", "max", id="terra-codex-max"
        ),
        pytest.param(
            "gpt-6.2-astra",
            platform_adapter,
            platform_payload,
            "none",
            "low",
            id="gpt62-astra-platform-minimum",
        ),
        pytest.param(
            "gpt-6.2-sol", codex_adapter, codex_payload, "none", "low", id="gpt62-sol-codex-minimum"
        ),
        pytest.param(
            "gpt-6.3-astra",
            codex_adapter,
            codex_payload,
            "none",
            "low",
            id="gpt63-astra-codex-minimum",
        ),
        pytest.param(
            "gpt-6.3-astra",
            platform_adapter,
            platform_payload,
            "max",
            "max",
            id="gpt63-astra-platform-max",
        ),
    ],
)
@pytest.mark.asyncio
async def test_bundled_openai_models_render_catalog_effort_or_their_legacy_floor(
    model_id, make_adapter, send_payload, effort, wire_effort
) -> None:
    """Catalog efforts win; an older Model without a ladder keeps its exact floor."""

    adapter = make_adapter(model_lookup=bundled_model_lookup())
    try:
        payload = await send_payload(
            adapter, model_id=model_id, thinking_effort=effort, tools=CODEX_TOOLS
        )
    finally:
        await adapter.aclose()

    assert payload["model"] == model_id
    if wire_effort is None:
        assert "reasoning" not in payload
    else:
        assert payload["reasoning"] == {"effort": wire_effort, "summary": "auto"}
    assert payload["store"] is False
    assert all(tool["strict"] is False for tool in payload["tools"])


@pytest.mark.asyncio
async def test_codex_gpt_5_6_does_not_assume_the_public_reasoning_context() -> None:
    adapter = codex_adapter(model_lookup=gpt_reasoning_model)

    payload = await codex_payload(adapter, model_id="gpt-5.6-sol", thinking_effort="high")

    assert payload["reasoning"] == {"effort": "high", "summary": "auto"}
    assert adapter.reasoning_replay_policy("gpt-5.6-sol") == "full_history"


@pytest.mark.parametrize(
    ("factory", "model_id", "enabled", "expected"),
    [
        (codex_adapter, "gpt-6.1-sol", True, "priority"),
        (codex_adapter, "gpt-6.1-sol", False, None),
        (codex_adapter, "gpt-6.1-terra", True, "priority"),
        (codex_adapter, "gpt-6.3-astra", True, "priority"),
        (codex_adapter, "gpt-5-codex", True, None),
        (platform_adapter, "gpt-6.1-sol", True, None),
    ],
)
@pytest.mark.asyncio
async def test_fast_mode_reaches_only_supported_routes(
    factory, model_id, enabled, expected
) -> None:
    adapter = factory()
    try:
        with respx.mock:
            route = respx.post(
                OPENAI_SUBSCRIPTION_URL if factory is codex_adapter else PLATFORM_RESPONSES_URL
            ).mock(
                return_value=codex_sse_response(
                    {"id": "resp_fast", "status": "completed", "output": []}
                )
            )
            # All callers use the same Provider-owned speed translation.
            async for _ in adapter.stream(
                SAMPLE_MESSAGES,
                model_id=model_id,
                **adapter.fast_mode_kwargs(model_id, enabled=enabled),
            ):
                pass
        request = route.calls.last.request
        assert json.loads(request.content).get("service_tier") == expected
        assert request.headers.get("x-codex-routing-hint") == (
            f"model={model_id};tier=priority" if expected else None
        )
    finally:
        await adapter.aclose()
