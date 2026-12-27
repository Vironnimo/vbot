"""OpenCode Go Adapter: profile-driven wire routing, request identity and request budgets."""

from __future__ import annotations

import gzip
import json
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx

import core.providers._responses_websocket as websocket_module
from core.models import Model
from core.providers._responses_websocket import ResponsesTransports
from core.providers._responses_wire import estimate_responses_input_tokens
from core.providers.adapter import IMAGE_WIRE_MEDIA_TYPES
from core.providers.anthropic_compatible import ANTHROPIC_VERSION
from core.providers.errors import NetworkError, ProviderError
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.opencode_go import (
    OPENCODE_SESSION_HEADER,
    OPENCODE_SESSION_ID_KWARG,
    OpenCodeGoAdapter,
)
from core.providers.providers import REQUEST_OUTPUT_ALLOWANCE_CAP, AuthConfig
from core.providers.wire_observations import WireObservations
from core.providers.wire_profiles import WireProfiles, bundled_wire_profile_files

from .adapter_test_support import request_json
from .openai_test_support import (
    FakeCodexWebSocket,
    FakeCodexWebSocketConnector,
    WebSocketClock,
    websocket_ping_timeout,
)
from .opencode_go_test_support import (
    API_KEY,
    CHAT_MODEL,
    CHAT_URL,
    CLOSED_TOOL,
    GATEWAY,
    GEMINI_MODEL,
    GEMINI_STREAM_URL,
    GEMINI_URL,
    HELLO,
    MESSAGES_MODEL,
    MESSAGES_URL,
    RESPONSES_COMPLETED,
    RESPONSES_MODEL,
    RESPONSES_URL,
    bundled_go,
    catalog_lookup,
    go_adapter,
    go_config,
    go_model,
    go_request,
    success_response,
)


def _mock_all_wires(*, streaming: bool) -> dict[str, respx.Route]:
    return {
        wire: respx.post(url).mock(return_value=success_response(wire, streaming=streaming))
        for wire, url in (
            ("chat", CHAT_URL),
            ("messages", MESSAGES_URL),
            ("responses", RESPONSES_URL),
            ("gemini", GEMINI_STREAM_URL if streaming else GEMINI_URL),
        )
    }


def test_request_context_is_an_opaque_prompt_cache_affinity() -> None:
    adapter = go_adapter()

    def context(session_id: str, affinity: str | None = None) -> dict[str, Any]:
        return adapter.request_context_kwargs(
            project_id="vbot",
            agent_id="builder",
            session_id=session_id,
            prompt_cache_affinity_id=affinity,
        )

    assert context("source", "shared-lineage") == {OPENCODE_SESSION_ID_KWARG: "vbot-shared-lineage"}
    assert context("fork", "shared-lineage") == context("source", "shared-lineage")
    fallback = context("source")
    assert fallback == context("source")
    assert fallback[OPENCODE_SESSION_ID_KWARG].startswith("vbot-")
    assert "source" not in fallback[OPENCODE_SESSION_ID_KWARG]


@pytest.mark.parametrize("streaming", [False, True], ids=["send", "stream"])
@pytest.mark.parametrize("model_id", ["kimi-k3", "kimi-k3.1-pro", "kimi-k3.2-flash"])
@pytest.mark.asyncio
async def test_kimi_catalog_fixed_sampling_is_omitted_on_the_wire(
    model_id: str, streaming: bool
) -> None:
    adapter, _, config = bundled_go()
    try:
        with respx.mock:
            url = adapter.openai_compatible_base_url(config.base_url) + "/chat/completions"
            route = respx.post(url).mock(return_value=success_response("chat", streaming=streaming))
            await go_request(
                adapter, model_id, streaming=streaming, temperature=0.3, top_p=0.9, top_k=10
            )
        payload = json.loads(route.calls.last.request.content)
        assert {"temperature", "top_p", "top_k"}.isdisjoint(payload)
    finally:
        await adapter.aclose()


@pytest.mark.parametrize(
    ("api", "url", "wire"),
    [
        ("chat-completions", CHAT_URL, "chat"),
        ("responses", RESPONSES_URL, "responses"),
        ("messages", MESSAGES_URL, "messages"),
        ("generate-content", f"{GATEWAY}/google/v1beta/models/new-model:generateContent", "gemini"),
    ],
)
@pytest.mark.asyncio
async def test_catalog_parameters_reach_the_selected_native_wire(
    api: str, url: str, wire: str
) -> None:
    routes: dict[str, dict[str, Any]] = {api: {}}
    raw: dict[str, Any] = {
        "id": "new-model",
        "api": routes,
        "limit": {"context": 512, "input": 64, "output": 128},
        "capabilities": {
            "tools": {"supported": False},
            "structured_output": True,
            "temperature": False,
            "top_p": False,
            "top_k": False,
        },
    }
    if wire == "gemini":
        raw["recommended_api"] = "interactions"
        routes["interactions"] = {}
    elif wire == "chat":
        # The tools denial also applies on the default wire of a partial listing.
        raw.pop("api")
    model = OpenCodeGoAdapter.normalize_catalog_entry(raw)
    adapter = go_adapter(lambda _: model)
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "additionalProperties": False,
    }
    descriptor = {"name": "result", "schema": schema, "strict": True}
    response_format = {"type": "json_schema", "json_schema": descriptor}
    tools = [{**CLOSED_TOOL, "description": "too large for the input cap " * 100}]
    try:
        tokens = adapter.estimate_request_input_tokens(HELLO, model_id="new-model")
        assert adapter.input_token_limit("new-model") == 64
        assert tokens < 64
        assert (
            adapter.estimate_request_input_tokens(HELLO, model_id="new-model", tools=tools)
            == tokens
        )
        with respx.mock:
            streaming = wire == "chat"
            route = respx.post(url).mock(return_value=success_response(wire, streaming=streaming))
            await go_request(
                adapter,
                model_id="new-model",
                streaming=streaming,
                **{
                    **adapter.request_context_kwargs(agent_id="agent", session_id="session"),
                    "tools": tools,
                    "tool_choice": "auto",
                    "temperature": 0.8,
                    "top_p": 0.9,
                    "top_k": 10,
                    "response_format": response_format,
                },
            )
        body = json.loads(route.calls.last.request.content)
        assert "tool_stream" not in body
        assert {"tools", "tool_choice", "toolConfig", "temperature", "top_p", "top_k"}.isdisjoint(
            body
        )
        if wire == "gemini":
            assert {"temperature", "topP", "topK"}.isdisjoint(body["generationConfig"])
            assert body["generationConfig"]["responseJsonSchema"] == schema
        elif wire == "messages":
            assert body["output_config"]["format"] == {"type": "json_schema", "schema": schema}
            assert "response_format" not in body
        elif wire == "responses":
            assert body["text"]["format"] == {"type": "json_schema", **descriptor}
        else:
            assert body["response_format"] == response_format
    finally:
        await adapter.aclose()


@pytest.mark.parametrize("streaming", [False, True], ids=["send", "stream"])
@pytest.mark.parametrize(
    ("wire", "model_id"),
    [
        pytest.param("messages", MESSAGES_MODEL, id="messages"),
        pytest.param("chat", CHAT_MODEL, id="chat"),
        pytest.param("chat", "minimax-m3.1-flash-free", id="minimax-chat-exception"),
        pytest.param("chat", "minimax-m3.1-flash", id="minimax-paid-chat-exception"),
        pytest.param("responses", "gpt-5.6-luna", id="responses"),
        pytest.param("gemini", GEMINI_MODEL, id="gemini"),
    ],
)
@pytest.mark.asyncio
async def test_each_wire_follows_the_profile_and_carries_identification_and_affinity(
    wire: str, model_id: str, streaming: bool
) -> None:
    adapter = go_adapter()
    context = adapter.request_context_kwargs(
        project_id="vbot",
        agent_id="builder",
        session_id="session",
        prompt_cache_affinity_id="cache-affinity",
    )

    with respx.mock:
        routes = _mock_all_wires(streaming=streaming)
        await go_request(adapter, model_id, streaming=streaming, tools=[CLOSED_TOOL], **context)

    assert [name for name, route in routes.items() if route.called] == [wire]
    request = routes[wire].calls.last.request
    body = json.loads(request.content)
    assert request.headers[OPENCODE_SESSION_HEADER] == "vbot-cache-affinity"
    assert request.headers["user-agent"] == "vBot"
    assert OPENCODE_SESSION_ID_KWARG not in body
    assert body.get("tool_stream") is (True if wire == "chat" and streaming else None)
    if wire == "messages":
        assert body["tools"][0].get("eager_input_streaming") is (True if streaming else None)
        assert request.headers["x-api-key"] == API_KEY
        assert request.headers["anthropic-version"] == ANTHROPIC_VERSION
        assert "authorization" not in request.headers
        assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    elif wire == "gemini":
        assert request.headers["x-goog-api-key"] == API_KEY
        assert "authorization" not in request.headers
        assert body["contents"][-1]["parts"] == [{"text": "hello"}]
    else:
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        assert "x-api-key" not in request.headers


@pytest.mark.parametrize(
    ("model_id", "wire", "path"),
    [
        ("unlisted-future", "chat", "openai/v1/chat/completions"),
        ("unlisted-future-free", "chat", "openai/v1/chat/completions"),
        ("deepseek-v99-flash-free", "chat", "openai/v1/chat/completions"),
        ("kimi-k99", "chat", "openai/v1/chat/completions"),
        ("gpt-99", "responses", "openai/v1/responses"),
        ("grok-99", "responses", "openai/v1/responses"),
        ("muse-spark-99", "responses", "openai/v1/responses"),
        ("claude-future", "messages", "anthropic/v1/messages"),
        ("minimax-m99", "messages", "anthropic/v1/messages"),
        ("qwen99", "messages", "anthropic/v1/messages"),
        ("gemini-future", "gemini", "google/v1beta/models/gemini-future:generateContent"),
    ],
)
@pytest.mark.asyncio
async def test_unlisted_models_inherit_their_family_or_provider_wire(
    model_id: str, wire: str, path: str
) -> None:
    """A new version needs no catalog facts or exact profile before its first request."""
    adapter = go_adapter()
    with respx.mock:
        route = respx.post(f"{GATEWAY}/{path}").mock(
            return_value=success_response(wire, streaming=False)
        )
        await adapter.send(HELLO, model_id=model_id, thinking_effort="minimal")
    await adapter.aclose()

    assert route.call_count == 1
    assert adapter.wire_profile(model_id).status == "inferred"
    if wire != "gemini":
        assert json.loads(route.calls.last.request.content)["model"] == model_id
    if model_id in ("claude-future", "gemini-future"):
        assert adapter.describe_reasoning_render(model_id, "minimal").effort_level == "low"
    if model_id == "muse-spark-99":
        assert adapter.describe_reasoning_render(model_id, "minimal").effort_level == "minimal"


@pytest.mark.parametrize("streaming", [False, True], ids=["send", "stream"])
@pytest.mark.parametrize("model_id", ["cat-jam-free", CHAT_MODEL])
@pytest.mark.asyncio
async def test_only_cat_jam_escapes_reserved_markers_in_historical_argument_values(
    model_id: str, streaming: bool
) -> None:
    marker = "</rfl:parameter>"
    arguments = {
        "text": f'before {marker} after <rfl:parameter name="text">',
        "nested": [{"text": marker}, marker, 1, False, None],
        marker: "property names stay exact",
        "escaped": "&lt;/rfl:parameter&gt;",
    }
    history: list[dict[str, Any]] = [
        {"role": "user", "content": marker},
        {
            "role": "assistant",
            "content": marker,
            "reasoning": marker,
            "tool_calls": [{"id": "call_1", "name": "probe", "arguments": arguments}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": marker},
    ]
    original = deepcopy(history)
    expected_arguments = deepcopy(arguments)
    if model_id == "cat-jam-free":
        expected_arguments["text"] = (
            'before &lt;/rfl:parameter&gt; after <rfl:parameter name="text">'
        )
        expected_arguments["nested"] = [
            {"text": "&lt;/rfl:parameter&gt;"},
            "&lt;/rfl:parameter&gt;",
            1,
            False,
            None,
        ]

    with respx.mock:
        route = respx.post(CHAT_URL).mock(
            return_value=success_response("chat", streaming=streaming)
        )
        await go_request(go_adapter(), model_id, streaming=streaming, messages=history)

    sent = json.loads(route.calls.last.request.content)["messages"]
    assert json.loads(sent[1]["tool_calls"][0]["function"]["arguments"]) == expected_arguments
    assert sent[1]["tool_calls"][0]["id"] == sent[2]["tool_call_id"] == "call_1"
    assert [message["content"] for message in sent] == [marker, marker, marker]
    assert sent[1]["reasoning_content"] == marker
    assert history == original


@pytest.mark.parametrize(
    ("wire", "model_id", "url", "parameter"),
    [
        ("messages", MESSAGES_MODEL, MESSAGES_URL, "top_p"),
        ("gemini", GEMINI_MODEL, GEMINI_URL, "topP"),
    ],
)
@pytest.mark.asyncio
async def test_composed_wire_reads_the_connection_binding_of_the_adapter(
    wire: str, model_id: str, url: str, parameter: str
) -> None:
    """A fact learned on the Adapter's Connection also shapes its Messages wire."""
    observations = WireObservations(None, save_delay=None)
    profiles = WireProfiles(
        files=bundled_wire_profile_files(),
        protocol_support=lambda _provider_id: OpenCodeGoAdapter.WIRE_PROTOCOLS,
        model_resolver=lambda _provider_id, model_id: catalog_lookup(model_id),
        report=lambda issue: None,
        observations=observations,
    )
    adapter = go_adapter()
    adapter.bind_wire_profiles(profiles.bind("opencode-go", "api-key"))
    observations.record_rejected_parameter("opencode-go", "api-key", model_id, "top_p")

    with respx.mock:
        route = respx.post(url).mock(return_value=success_response(wire, streaming=False))
        await adapter.send(HELLO, model_id=model_id, top_p=0.5)

    assert parameter not in json.dumps(json.loads(route.calls.last.request.content))


@pytest.mark.asyncio
async def test_runtime_base_url_and_connection_reach_every_wire() -> None:
    """The runtime factory's base URL and auth override the config on all four wires."""
    gateway = "https://runtime-opencode-go.example/proxy/go"
    runtime_url = f"{gateway}/v1"
    adapter = OpenCodeGoAdapter(
        go_config(),
        API_KEY,
        runtime_url,
        AuthConfig(header="X-Runtime-Key", prefix="Key ", credential_key="RUNTIME_OPENCODE_GO_KEY"),
        model_lookup=catalog_lookup,
    )

    with respx.mock:
        routes = {
            wire: respx.post(f"{gateway}/{path}").mock(
                return_value=success_response(wire, streaming=False)
            )
            for wire, path in (
                ("chat", "openai/v1/chat/completions"),
                ("messages", "anthropic/v1/messages"),
                ("responses", "openai/v1/responses"),
                ("gemini", f"google/v1beta/models/{GEMINI_MODEL}:generateContent"),
            )
        }
        for model_id in (CHAT_MODEL, MESSAGES_MODEL, "gpt-5.6-luna", GEMINI_MODEL):
            await adapter.send(HELLO, model_id=model_id)
    await adapter.aclose()

    assert routes["chat"].calls.last.request.headers["x-runtime-key"] == f"Key {API_KEY}"
    assert routes["responses"].calls.last.request.headers["x-runtime-key"] == f"Key {API_KEY}"
    assert routes["messages"].calls.last.request.headers["x-api-key"] == API_KEY
    assert routes["gemini"].calls.last.request.headers["x-goog-api-key"] == API_KEY


@pytest.mark.parametrize(
    ("wire", "model_id", "url"),
    [
        pytest.param("messages", MESSAGES_MODEL, MESSAGES_URL, id="messages"),
        pytest.param("chat", CHAT_MODEL, CHAT_URL, id="chat"),
        pytest.param("responses", "gpt-5.6-luna", RESPONSES_URL, id="responses"),
        pytest.param("gemini", GEMINI_MODEL, GEMINI_URL, id="gemini"),
    ],
)
@pytest.mark.asyncio
async def test_no_wire_enables_strict_tool_schemas(wire: str, model_id: str, url: str) -> None:
    """Gateway backends reject strict mode; even a large closed Tool set stays non-strict."""
    tools = [{**CLOSED_TOOL, "name": f"inspect_probe_{index}"} for index in range(21)]

    with respx.mock:
        route = respx.post(url).mock(return_value=success_response(wire, streaming=False))
        await go_adapter().send(HELLO, model_id=model_id, tools=tools)

    rendered = request_json(route.calls.last.request)["tools"]
    if wire == "gemini":
        rendered = rendered[0]["functionDeclarations"]
    assert len(rendered) == 21
    if wire == "messages":
        assert rendered[0] == {
            "name": "inspect_probe_0",
            "description": CLOSED_TOOL["description"],
            "input_schema": CLOSED_TOOL["parameters"],
        }
        assert all("strict" not in tool for tool in rendered)
    elif wire == "chat":
        assert all("strict" not in tool["function"] for tool in rendered)
    elif wire == "gemini":
        assert all("strict" not in tool for tool in rendered)
        assert rendered[0]["parametersJsonSchema"] == CLOSED_TOOL["parameters"]
        assert all("parameters" not in tool for tool in rendered)
    else:
        # The Responses wire carries the non-strict invariant explicitly.
        assert all(tool["type"] == "function" and tool["strict"] is False for tool in rendered)


def test_wire_media_support_follows_the_routed_wire() -> None:
    adapter = go_adapter()
    assert adapter.request_image_limit("glm-5.3-flash") == 30
    assert adapter.request_image_limit("glm-5.3") is None
    assert adapter.request_image_limit(CHAT_MODEL) is None
    chat_adapter = OpenAICompatibleAdapter(go_config(), API_KEY)

    assert adapter.wire_media_support("minimax-m2.7") == IMAGE_WIRE_MEDIA_TYPES
    assert adapter.wire_media_support(CHAT_MODEL) == chat_adapter.wire_media_support(CHAT_MODEL)

    def listed_model(model_id: str) -> Model:
        inputs = {
            "messages": ["text", "image/jpeg", "image/png", "image/webp"],
            "responses": ["text", "image/jpeg", "image/png", "application/pdf"],
            "generate-content": ["text", "image", "video/mp4"],
        }[model_id]
        return OpenCodeGoAdapter.normalize_catalog_entry(
            {"id": model_id, "api": {model_id: {}}, "modalities": {"input": inputs}}
        )

    listed = go_adapter(listed_model)
    assert listed.wire_media_support("messages") == {"image/jpeg", "image/png", "image/webp"}
    # The default Go Responses profile admits images even when the catalog also lists PDFs.
    assert listed.wire_media_support("responses") == {"image/jpeg", "image/png"}
    gemini_images = {
        mime for mime in adapter.wire_media_support(GEMINI_MODEL) if mime.startswith("image/")
    }
    assert listed.wire_media_support("generate-content") == gemini_images | {"video/mp4"}


@pytest.mark.asyncio
async def test_savant_responses_estimates_and_sends_the_pdf() -> None:
    # The promotional id is absent from fresh catalogs. Exercise its verified
    # profile against its original listing, independently of the paid ids.
    model_id = "subq-savant-1.4-free"
    model = OpenCodeGoAdapter.normalize_catalog_entry(
        {
            "id": model_id,
            "api": {"responses": {}},
            "capabilities": {"reasoning": {"supported": True, "effort": ["low", "high", "max"]}},
        }
    )
    adapter = go_adapter(lambda _: model)
    document = {
        "type": "document",
        "filename": "note.pdf",
        "media_type": "application/pdf",
        "base64": "JVBERi0=",
    }
    messages: list[dict[str, Any]] = [{"role": "user", "content": [document]}]

    try:
        assert adapter.wire_media_support(model_id) == {
            "image/png",
            "image/jpeg",
            "image/webp",
            "application/pdf",
        }
        assert adapter.estimate_request_input_tokens(messages, model_id=model_id) > 0
        with respx.mock:
            route = respx.post(RESPONSES_URL).mock(
                return_value=success_response("responses", streaming=False)
            )
            await adapter.send(messages, model_id=model_id, thinking_effort="none")
        body = json.loads(route.calls.last.request.content)
        assert body["reasoning"]["effort"] == "low"
        assert body["input"][0]["content"] == [
            {
                "type": "input_file",
                "filename": "note.pdf",
                "file_data": "data:application/pdf;base64,JVBERi0=",
            }
        ]
    finally:
        await adapter.aclose()


_CHAT_SHAPE = {"choices": [{"message": {"role": "assistant", "content": "chat wire"}}]}
_MESSAGES_SHAPE = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "text", "text": "messages wire"}],
    "stop_reason": "end_turn",
}
_RESPONSES_SHAPE = {
    "output": [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "responses wire"}],
        }
    ]
}
_ALL_SHAPES = {**_CHAT_SHAPE, **_MESSAGES_SHAPE, **_RESPONSES_SHAPE}


@pytest.mark.parametrize(
    ("response", "model_id", "content"),
    [
        pytest.param(_ALL_SHAPES, "minimax-m2.7", "messages wire", id="messages-model"),
        pytest.param(_ALL_SHAPES, "grok-4.6", "responses wire", id="responses-model"),
        pytest.param(_ALL_SHAPES, CHAT_MODEL, "chat wire", id="chat-model"),
        pytest.param(_ALL_SHAPES, None, "chat wire", id="choices-shape"),
        pytest.param(RESPONSES_COMPLETED, None, "Done", id="responses-shape"),
        pytest.param(_MESSAGES_SHAPE, None, "messages wire", id="messages-shape"),
    ],
)
def test_normalize_response_follows_the_model_wire_before_the_response_shape(
    response: dict[str, Any], model_id: str | None, content: str
) -> None:
    normalized = go_adapter().normalize_response(response, model_id=model_id)

    assert normalized["role"] == "assistant"
    assert normalized["content"] == content


@pytest.mark.asyncio
async def test_curated_output_limit_goes_past_the_general_cap() -> None:
    model_id = "deepseek-v4.1-flash"
    catalog = go_model(model_id, context_window=1_000_000, max_output_tokens=384_000)
    adapter = go_adapter({model_id: catalog}.get, defaults={"max_tokens": 4096})

    with respx.mock:
        route = respx.post(RESPONSES_URL).mock(
            return_value=success_response("responses", streaming=False)
        )
        await adapter.send(HELLO, model_id=model_id)

    assert json.loads(route.calls.last.request.content)["max_output_tokens"] == 384_000


@pytest.mark.parametrize(
    ("model_id", "context_window", "kwargs", "prompt", "bounds"),
    [
        pytest.param(
            CHAT_MODEL,
            1_000_000,
            {},
            "Write an app.",
            (REQUEST_OUTPUT_ALLOWANCE_CAP, REQUEST_OUTPUT_ALLOWANCE_CAP),
            id="catalog",
        ),
        pytest.param(
            "deepseek/deepseek-v4-flash",
            1_000_000,
            {},
            "Write an app.",
            (REQUEST_OUTPUT_ALLOWANCE_CAP, REQUEST_OUTPUT_ALLOWANCE_CAP),
            id="vendor-prefixed",
        ),
        pytest.param(
            CHAT_MODEL, 1_000_000, {"max_tokens": 2048}, "Short.", (2048, 2048), id="explicit"
        ),
        pytest.param(CHAT_MODEL, 384_000, {}, "x" * 8_000, (1, 383_999), id="clamped-to-context"),
    ],
)
@pytest.mark.asyncio
async def test_output_limit_uses_the_catalog_ceiling_within_the_remaining_context(
    model_id: str,
    context_window: int,
    kwargs: dict[str, Any],
    prompt: str,
    bounds: tuple[int, int],
) -> None:
    catalog = go_model(CHAT_MODEL, context_window=context_window, max_output_tokens=384_000)
    adapter = go_adapter({CHAT_MODEL: catalog}.get, defaults={"max_tokens": 4096})

    with respx.mock:
        route = respx.post(CHAT_URL).mock(return_value=success_response("chat", streaming=False))
        await adapter.send([{"role": "user", "content": prompt}], model_id=model_id, **kwargs)

    max_tokens = request_json(route.calls.last.request)["max_tokens"]
    assert bounds[0] <= max_tokens <= bounds[1]


@pytest.mark.asyncio
async def test_responses_route_budgets_output_against_the_rendered_responses_request() -> None:
    """The Responses wire estimates its own rendered items and clamps the catalog ceiling."""
    model_id = "muse-spark-1.3-contributor"
    catalog = go_model(model_id, context_window=20_000, max_output_tokens=16_000)
    adapter = go_adapter({model_id: catalog}.get)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "Keep answers concise."},
        {"role": "user", "content": "Inspect the repository. " * 2_000},
        {
            "role": "assistant",
            "content": None,
            "reasoning_meta": {
                "response_output": [{"type": "reasoning", "encrypted_content": "opaque"}]
            },
        },
        {"role": "user", "content": "Continue."},
    ]

    estimated = adapter.estimate_request_input_tokens(
        messages, model_id=model_id, tools=[CLOSED_TOOL]
    )
    with respx.mock:
        route = respx.post(RESPONSES_URL).mock(
            return_value=success_response("responses", streaming=False)
        )
        await adapter.send(messages, model_id=model_id, tools=[CLOSED_TOOL])

    assert estimated == estimate_responses_input_tokens(messages, tools=[CLOSED_TOOL])
    request = route.calls.last.request
    assert request.headers["Content-Encoding"] == "gzip"
    max_output = json.loads(gzip.decompress(request.content))["max_output_tokens"]
    assert 0 < max_output <= 20_000 - estimated < 16_000


@pytest.mark.asyncio
async def test_aclose_closes_the_shared_client_once() -> None:
    adapter = go_adapter()
    shared_client = AsyncMock()
    adapter._client = shared_client  # noqa: SLF001 - no public observable for client ownership
    adapter._messages._client = shared_client  # noqa: SLF001

    await adapter.aclose()

    shared_client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_responses_wire_sends_a_stateless_request_and_normalizes_the_reply() -> None:
    adapter = go_adapter()

    with respx.mock:
        route = respx.post(RESPONSES_URL).mock(
            return_value=success_response("responses", streaming=False)
        )
        response = await adapter.send(
            [{"role": "system", "content": "Be brief."}, *HELLO],
            model_id="gpt-5.6-luna",
            thinking_effort="high",
            session_id="vbot-session",
        )

    body = json.loads(route.calls.last.request.content)
    # Stateless shape: complete history as input items, never stored.
    assert body["store"] is False
    assert body["instructions"] == "Be brief."
    assert [item["role"] for item in body["input"]] == ["user"]
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}
    assert body["include"] == ["reasoning.encrypted_content"]
    # No sticky-conversation contract: body-level session routing never reaches the wire.
    assert "session_id" not in body
    normalized = adapter.normalize_response(response, model_id="gpt-5.6-luna")
    assert normalized["content"] == "Done"
    assert normalized["phase"] == "final_answer"
    assert normalized["reasoning_meta"]["response_output"] == RESPONSES_COMPLETED["output"]


@pytest.mark.asyncio
async def test_responses_wire_streams_content_replay_state_usage_and_finish() -> None:
    with respx.mock:
        route = respx.post(RESPONSES_URL).mock(
            return_value=success_response("responses", streaming=True)
        )
        deltas = await go_request(
            go_adapter(), "muse-spark-1.3-contributor", streaming=True, thinking_effort="low"
        )

    body = json.loads(route.calls.last.request.content)
    assert body["stream"] is True
    assert body["reasoning"] == {"effort": "low", "summary": "auto"}
    assert [delta["type"] for delta in deltas] == [
        "content_delta",
        "reasoning_meta",
        "usage",
        "finish",
    ]


@pytest.mark.asyncio
async def test_go_chat_reuses_the_exact_responses_checkpoint_across_runs() -> None:
    event = {"type": "response.completed", "response": RESPONSES_COMPLETED}
    original = FakeCodexWebSocket([[event], [event]])
    fork = FakeCodexWebSocket([[event]])
    recreated = FakeCodexWebSocket([[event]])
    alternate = FakeCodexWebSocket([[event]])
    connector = FakeCodexWebSocketConnector([original, alternate, fork, recreated])
    pool = ResponsesTransports()
    history: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "inspect"},
                {"type": "media", "media_type": "image/png", "base64": "aW1hZ2U="},
            ],
        }
    ]

    async def turn(
        session: str, generation: str, budget: int, account: str = "default"
    ) -> list[dict[str, Any]]:
        adapter = OpenCodeGoAdapter(
            go_config(),
            API_KEY if account == "default" else "alternate-key",
            responses_account=account,
            model_lookup=catalog_lookup,
            responses_transports=pool,
            responses_websocket_connect=connector,
        )
        try:
            return await go_request(
                adapter,
                RESPONSES_MODEL,
                streaming=True,
                messages=history,
                tools=[CLOSED_TOOL],
                max_tokens=budget,
                **adapter.request_context_kwargs(
                    agent_id="agent",
                    session_id=session,
                    session_generation_id=generation,
                    prompt_cache_affinity_id="shared",
                ),
            )
        finally:
            await adapter.aclose()

    try:
        first = await turn("original", "one", 200)
        meta = next(d["reasoning_meta"] for d in first if d["type"] == "reasoning_meta")
        history.extend(
            [
                {"role": "assistant", "content": "Done", "reasoning_meta": meta},
                {"role": "user", "content": "again"},
            ]
        )
        # A temporary Account uses its own socket and leaves the original
        # continuation intact, even on the same Connection and cache route.
        await turn("original", "one", 150, account="alternate")
        await turn("original", "one", 150)
        await turn("fork", "one", 150)
        await turn("original", "two", 150)
    finally:
        await pool.aclose()

    assert connector.calls[0][0] == RESPONSES_URL.replace("https:", "wss:")
    assert connector.headers("Authorization") == [
        f"Bearer {API_KEY}",
        "Bearer alternate-key",
        f"Bearer {API_KEY}",
        f"Bearer {API_KEY}",
    ]
    assert connector.headers("User-Agent") == ["vBot"] * 4
    assert connector.headers(OPENCODE_SESSION_HEADER) == ["vbot-shared"] * 4
    full, delta = original.sent_payloads
    for frame in (
        full,
        alternate.sent_payloads[0],
        fork.sent_payloads[0],
        recreated.sent_payloads[0],
    ):
        assert frame["tools"] and frame["store"] is False
        assert "input_image" in json.dumps(frame["input"])
        assert "previous_response_id" not in frame
        assert "_go_" not in json.dumps(frame)
    assert delta == {
        "type": "response.create",
        "previous_response_id": "resp_1",
        "max_output_tokens": 150,
        "input": [fork.sent_payloads[0]["input"][-1]],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("gap", "wait"), [(0.031, 0.969), (5.0, 0.0), (5.1, 1.0)])
async def test_go_concurrent_stream_losses_share_websocket_reconnects(
    gap: float, wait: float
) -> None:
    """A burst across Sessions costs one outage. Only a failed reconnect advances it."""
    clock = WebSocketClock()
    pool = ResponsesTransports(clock=clock, sleep=clock.sleep)
    partial = {"type": "response.reasoning_summary_text.delta", "delta": "Thinking"}
    sockets = [FakeCodexWebSocket([[partial, OSError("lost")]]) for _ in range(4)]
    recovered = FakeCodexWebSocket(
        [[{"type": "response.completed", "response": RESPONSES_COMPLETED}]]
    )
    connector = FakeCodexWebSocketConnector([*sockets, recovered])
    adapter = OpenCodeGoAdapter(
        go_config(),
        API_KEY,
        model_lookup=catalog_lookup,
        responses_transports=pool,
        responses_websocket_connect=connector,
    )
    try:
        with respx.mock:  # No HTTP while reconnecting.
            sessions = [
                adapter.request_context_kwargs(
                    agent_id="agent", session_id=session, session_generation_id="generation"
                )
                for session in ("first", "second")
            ]
            # Both streams drop during Reasoning. Chat retries both and that
            # first reconnect round fails concurrently too.
            for delay in (gap, 0.031):
                first, second = [
                    adapter.stream(HELLO, model_id=RESPONSES_MODEL, **context)
                    for context in sessions
                ]
                assert (await anext(first))["type"] == "reasoning_delta"
                assert (await anext(second))["type"] == "reasoning_delta"
                with pytest.raises(NetworkError):
                    await anext(first)
                clock.now += delay
                with pytest.raises(NetworkError):
                    await anext(second)

            assert len(connector.calls) == 4
            assert clock.waits == pytest.approx([wait] if wait else [])
            retry = adapter.stream(HELLO, model_id=RESPONSES_MODEL, **sessions[0])
            assert [delta["type"] async for delta in retry][-1] == "finish"
            assert len(connector.calls) == 5
            assert clock.waits[-1] == pytest.approx(3.0 - 0.031)
    finally:
        await adapter.aclose()
        await pool.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["handshake", "oversize", "disconnected", "exhausted", "started"]
)
async def test_go_responses_http_fallback_only_for_known_non_delivery(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = {"type": "error", "status": 429, "error": {"code": "GoUsageLimitError"}}
    socket = FakeCodexWebSocket([[event if failure == "exhausted" else websocket_ping_timeout()]])
    if failure == "started":
        socket = FakeCodexWebSocket(
            [
                [
                    {"type": "response.created"},
                    {
                        "type": "response.failed",
                        "response": {
                            "error": {"code": "websocket_connection_limit_reached"},
                            "usage": {"input_tokens": 900, "output_tokens": 4},
                        },
                    },
                ]
            ]
        )
    connector = FakeCodexWebSocketConnector(
        [OSError("unavailable") for _ in range(3)] if failure == "handshake" else [socket]
    )
    clock = WebSocketClock()
    pool = ResponsesTransports(clock=clock, sleep=clock.sleep)
    adapter = OpenCodeGoAdapter(
        go_config(),
        API_KEY,
        model_lookup=catalog_lookup,
        responses_transports=pool,
        responses_websocket_connect=connector,
    )
    context = adapter.request_context_kwargs(
        agent_id="agent", session_id="session", session_generation_id="generation"
    )
    try:
        with respx.mock:
            route = respx.post(RESPONSES_URL).mock(
                return_value=success_response("responses", streaming=True)
            )
            if failure == "started":
                deltas = []
                with pytest.raises(ProviderError):
                    async for delta in adapter.stream(HELLO, model_id=RESPONSES_MODEL, **context):
                        deltas.append(delta)
                assert deltas == [{"type": "usage", "input_tokens": 900, "output_tokens": 4}]
                assert not route.called and len(connector.calls) == 1
                return
            if failure == "oversize":
                monkeypatch.setattr(websocket_module, "_GO_FRAME_LIMIT", 1024)
            call = go_request(
                adapter,
                RESPONSES_MODEL,
                streaming=True,
                messages=[{"role": "user", "content": "x" * 2048}],
                **context,
            )
            if failure in ("handshake", "oversize"):
                assert (await call)[-1]["type"] == "finish"
                if failure == "oversize":
                    assert not connector.calls
                else:
                    assert len(connector.calls) == 3
                    assert clock.waits == [1.0, 3.0]
                assert route.call_count == 1
                assert (
                    route.calls.last.request.headers[OPENCODE_SESSION_HEADER]
                    == context[OPENCODE_SESSION_ID_KWARG]
                )
                assert "previous_response_id" not in request_json(route.calls.last.request)
            elif failure == "exhausted":
                with pytest.raises(ProviderError) as caught:
                    await call
                assert caught.value.status_code == 429 and not caught.value.retryable
                assert not route.called
            else:
                with pytest.raises(NetworkError):
                    await call
                assert not route.called
                assert len(connector.calls) == 1
    finally:
        await adapter.aclose()
        await pool.aclose()
