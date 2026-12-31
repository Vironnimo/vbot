"""Local Ollama native ``/api/chat`` wire: request shaping, the ``think`` control,
completed-response and NDJSON stream normalization, and transport errors."""

from __future__ import annotations

import base64
import io
import json
from typing import Any

import httpx
import pytest
import respx
from PIL import Image, ImageDraw, PngImagePlugin

from core.chat.streaming import StreamingAccumulator
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD
from core.providers.errors import NetworkError, ProviderContextOverflowError, ProviderError
from core.tools import tool_success
from core.utils.retry import caller_owns_retries
from tests.core.providers.ollama_test_support import (
    CLOUD_CHAT_URL,
    CLOUD_CONFIG,
    LOCAL_CHAT_URL,
    SAMPLE_MESSAGES,
    TEXT_RESPONSE,
    TOOL_CALL_RESPONSE,
    cloud_adapter,
    local_adapter,
    ndjson,
    sent_body,
)

NETWORK_OLLAMA_URL = "http://192.0.2.10:11434"

WEATHER_TOOL = {
    "name": "get_weather",
    "description": "Get the weather.",
    "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def _native_png_request(*, metadata: bool = False) -> tuple[list[dict[str, Any]], str]:
    image = Image.new("RGBA", (192, 96), (23, 45, 67, 0))
    draw = ImageDraw.Draw(image)
    for row in range(10):
        draw.rectangle((7, 9 * row, 135, 9 * row + 3), fill="white")
    info = PngImagePlugin.PngInfo()
    if metadata:
        info.add_text("source", "fixture profile")
    with io.BytesIO() as data:
        image.save(data, format="PNG", compress_level=0, pnginfo=info)
        encoded = base64.b64encode(data.getvalue()).decode("ascii")
    return [
        {
            "role": "user",
            "content": [{"type": "media", "base64": encoded, "media_type": "image/png"}],
        }
    ], encoded


@respx.mock
@pytest.mark.asyncio
async def test_native_request_uses_ollama_message_tool_and_option_shapes() -> None:
    route = respx.post(LOCAL_CHAT_URL).mock(return_value=httpx.Response(200, json=TEXT_RESPONSE))
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is in this image?"},
                {"type": "media", "base64": "aW1hZ2U=", "media_type": "image/png"},
            ],
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_dmop6zf4", "name": "get_weather", "arguments": {"city": "Berlin"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_dmop6zf4",
            "name": "get_weather",
            "content": "Sunny, 25°C",
        },
        {"role": "assistant", "content": "Sunny.", "reasoning": "The user wants the weather."},
    ]

    adapter = local_adapter()
    await adapter.send(
        messages,
        model_id="thinking-model",
        thinking_effort="none",
        tools=[WEATHER_TOOL],
        temperature=0.2,
        top_p=0.95,
    )

    payload = sent_body(route)
    # The keyless local Connection sends no auth header.
    assert "Authorization" not in route.calls.last.request.headers
    assert payload["stream"] is False
    assert payload["tools"] == [{"type": "function", "function": WEATHER_TOOL}]
    assert payload["options"] == {"temperature": 0.2, "top_p": 0.95}
    user, tool_call_turn, tool, answer = payload["messages"]
    # Canonical media blocks become the per-message bare-base64 images array.
    assert user == {"role": "user", "content": "What is in this image?", "images": ["aW1hZ2U="]}
    # Arguments replay as JSON objects.
    assert tool_call_turn == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_dmop6zf4",
                "function": {"name": "get_weather", "arguments": {"city": "Berlin"}},
            }
        ],
    }
    assert tool == {
        "role": "tool",
        "content": "Sunny, 25°C",
        "tool_call_id": "call_dmop6zf4",
        "tool_name": "get_weather",
    }
    # Readable reasoning replays via ``thinking``.
    assert payload["think"] is False
    assert adapter.supports_readable_reasoning_replay("thinking-model", thinking_effort="none")
    assert not adapter.supports_readable_reasoning_replay("plain-model")
    assert answer == {
        "role": "assistant",
        "content": "Sunny.",
        "thinking": "The user wants the weather.",
    }


@pytest.mark.parametrize(
    ("resolver_window", "request_kwargs", "expected_payload_fields"),
    [
        pytest.param(
            None, {"temperature": None, "tools": None}, {}, id="none-kwargs-never-reach-the-wire"
        ),
        pytest.param(16384, {}, {"options": {"num_ctx": 16384}}, id="flagged-local-window"),
        pytest.param(None, {}, {}, id="non-local-model-gets-no-num-ctx"),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_options_carry_only_set_values_and_the_enforced_local_window(
    resolver_window: int | None,
    request_kwargs: dict[str, Any],
    expected_payload_fields: dict[str, Any],
) -> None:
    route = respx.post(LOCAL_CHAT_URL).mock(return_value=httpx.Response(200, json=TEXT_RESPONSE))
    adapter = local_adapter(local_context_resolver=lambda _model_id: resolver_window)

    await adapter.send(SAMPLE_MESSAGES, model_id="ministral-3:8b", **request_kwargs)

    payload = sent_body(route)
    assert {key: payload[key] for key in ("options", "tools") if key in payload} == (
        expected_payload_fields
    )


@pytest.mark.parametrize(
    ("model_id", "effort", "think"),
    [
        pytest.param("thinking-model", "high", True, id="on-off-on"),
        pytest.param("thinking-model", "none", False, id="on-off-off"),
        pytest.param("unknown-control", "high", True, id="unknown-control-on"),
        pytest.param("unknown-control", "none", False, id="unknown-control-off"),
        pytest.param("thinking-model", None, None, id="no-effort-keeps-provider-default"),
        pytest.param("plain-model", "high", None, id="non-thinking-model-rejects-think"),
        pytest.param("unknown-model", "high", None, id="unknown-support-omits-think"),
        pytest.param("gpt-oss:20b", "xhigh", "high", id="levels-send-snapped-level-string"),
        pytest.param("gpt-oss:20b", "none", "low", id="gpt-oss-off-uses-lowest-level"),
        pytest.param("deepseek-v4-flash", "none", False, id="levels-off-uses-boolean-switch"),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_think_control_follows_catalog_reasoning_facts(
    model_id: str, effort: str | None, think: bool | str | None
) -> None:
    route = respx.post(LOCAL_CHAT_URL).mock(return_value=httpx.Response(200, json=TEXT_RESPONSE))

    await local_adapter().send(SAMPLE_MESSAGES, model_id=model_id, thinking_effort=effort)

    payload = sent_body(route)
    assert payload.get("think") == think
    assert ("think" in payload) is (think is not None)


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_native_images_stay_with_their_text_in_block_order(streaming: bool) -> None:
    route = respx.post(LOCAL_CHAT_URL).mock(
        return_value=ndjson(TEXT_RESPONSE) if streaming else httpx.Response(200, json=TEXT_RESPONSE)
    )
    blocks = [
        {"type": "text", "text": "North"},
        {"type": "media", "base64": "YQ==", "media_type": "image/png"},
        {"type": "media", "base64": "Yg==", "media_type": "image/png"},
        {"type": "text", "text": "South"},
        {"type": "media", "base64": "Yw==", "media_type": "image/png"},
        {"type": "text", "text": "Which cards belong to South?"},
    ]
    messages: list[dict[str, Any]] = [{"role": "user", "content": blocks}]
    before = json.dumps(messages)
    async with local_adapter() as adapter:
        if streaming:
            async for _ in adapter.stream(messages, model_id="thinking-model"):
                pass
        else:
            await adapter.send(messages, model_id="thinking-model")
    assert sent_body(route)["messages"] == [
        {"role": "user", "content": "North", "images": ["YQ==", "Yg=="]},
        {"role": "user", "content": "South", "images": ["Yw=="]},
        {"role": "user", "content": "Which cards belong to South?"},
    ]
    assert json.dumps(messages) == before


@respx.mock
@pytest.mark.asyncio
async def test_rich_tool_result_images_use_a_request_only_user_fallback() -> None:
    route = respx.post(LOCAL_CHAT_URL).mock(return_value=httpx.Response(200, json=TEXT_RESPONSE))

    await local_adapter().send(
        [
            {
                "role": "tool",
                "tool_call_id": "call_image",
                "content": json.dumps(tool_success({"content": "image result"})),
                TOOL_RESULT_CONTENT_BLOCKS_FIELD: [
                    {"type": "media", "base64": "aW1hZ2U=", "media_type": "image/png"},
                    {"type": "text", "text": "[Image path: C:/diagram.png]"},
                ],
            }
        ],
        model_id="ministral-3:8b",
    )

    assert sent_body(route)["messages"] == [
        {
            "role": "tool",
            "content": "image result\n\n[Image path: C:/diagram.png]",
            "tool_call_id": "call_image",
        },
        {"role": "user", "content": "", "images": ["aW1hZ2U="]},
    ]


@respx.mock
@pytest.mark.asyncio
async def test_non_image_media_is_rejected_before_the_request() -> None:
    route = respx.post(LOCAL_CHAT_URL)

    with pytest.raises(ProviderError) as caught:
        await local_adapter().send(
            [
                {
                    "role": "user",
                    "content": [{"type": "media", "base64": "d2F2", "media_type": "audio/wav"}],
                }
            ],
            model_id="ministral-3:8b",
        )

    assert caught.value.retryable is False
    assert not route.called


def test_completed_response_maps_content_reasoning_and_usage() -> None:
    normalized = local_adapter().normalize_response(
        {
            "message": {"role": "assistant", "content": "Answer.", "thinking": "Pondering."},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 558,
            "eval_count": 4,
        }
    )

    assert normalized["role"] == "assistant"
    assert normalized["content"] == "Answer."
    assert normalized["reasoning"] == "Pondering."
    assert normalized["tool_calls"] is None
    assert normalized["usage"] == {"input_tokens": 558, "output_tokens": 4}


@pytest.mark.parametrize(
    ("raw_tool_calls", "expected"),
    [
        pytest.param(
            TOOL_CALL_RESPONSE["message"]["tool_calls"],
            [{"id": "call_dmop6zf4", "name": "get_weather", "arguments": {"city": "Berlin"}}],
            id="object-arguments",
        ),
        pytest.param(
            [{"function": {"name": "get_weather", "arguments": {}}}],
            [{"id": "tool_call_0", "name": "get_weather", "arguments": {}}],
            id="missing-id-gets-positional-fallback",
        ),
        pytest.param(
            {
                "id": "call_one",
                "function": {"name": "get_weather", "arguments": {"city": "Berlin"}},
            },
            [{"id": "call_one", "name": "get_weather", "arguments": {"city": "Berlin"}}],
            id="collapsed-single-call-object",
        ),
    ],
)
def test_completed_response_normalizes_tool_calls(raw_tool_calls: Any, expected: list) -> None:
    normalized = local_adapter().normalize_response(
        {
            "message": {"role": "assistant", "content": "", "tool_calls": raw_tool_calls},
            "done": True,
        }
    )

    assert normalized["content"] is None
    assert normalized["tool_calls"] == expected


def test_malformed_tool_arguments_become_a_rejected_call() -> None:
    normalized = local_adapter().normalize_response(
        {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call_bad", "function": {"name": "get_weather", "arguments": "{broken"}}
                ],
            },
            "done": True,
        }
    )

    assert normalized["tool_calls"][0]["arguments"] == {}
    assert normalized["tool_calls"][0]["rejection"]["code"] == "malformed_tool_arguments"


@pytest.mark.parametrize(
    ("counters", "expected_usage"),
    [
        pytest.param(
            {"prompt_eval_count": 611, "prompt_eval_cached_count": 512, "eval_count": 12},
            {"input_tokens": 611, "cache_read_tokens": 512, "output_tokens": 12},
            id="prompt-total-includes-cache-reads",
        ),
        pytest.param(
            {"prompt_eval_count": 10, "prompt_eval_cached_count": 11},
            {"input_tokens": 10},
            id="cache-exceeds-prompt",
        ),
        pytest.param(
            {"prompt_eval_cached_count": 0},
            {"cache_read_tokens": 0},
            id="explicit-cache-miss-without-totals",
        ),
        pytest.param(
            {"prompt_eval_count": 42, "prompt_eval_cached_count": False},
            {"input_tokens": 42},
            id="invalid-cache-count-is-unknown",
        ),
        pytest.param({"eval_count": 2572}, {"output_tokens": 2572}, id="cloud-omits-prompt-count"),
        pytest.param(
            {"eval_count": 50, "eval_duration": 1_250_000_000},
            {
                "output_tokens": 50,
                "reported_output_tokens_per_second": 40.0,
                "reported_output_duration_ms": 1250.0,
            },
            id="measured-decode-speed",
        ),
        pytest.param(
            {"prompt_eval_count": 1_000_000_000, "eval_count": 1_000_000_001, "eval_duration": 200},
            {"input_tokens": 1_000_000_000},
            id="oversized-output-has-no-derived-speed",
        ),
        pytest.param(
            {"eval_count": 10, "eval_duration": 10**320},
            {"output_tokens": 10},
            id="invalid-duration-preserves-output",
        ),
        pytest.param({}, None, id="no-counters-no-usage"),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_usage_counters_map_on_completed_responses_and_streams(
    counters: dict[str, int], expected_usage: dict[str, float] | None
) -> None:
    final = {"message": {"content": "x"}, "done": True, "done_reason": "stop", **counters}
    adapter = local_adapter()
    respx.post(LOCAL_CHAT_URL).mock(return_value=ndjson(final))

    completed = adapter.normalize_response(final)
    deltas = [d async for d in adapter.stream(SAMPLE_MESSAGES, model_id="ministral-3:8b")]

    assert completed.get("usage") == expected_usage
    assert [
        {k: v for k, v in d.items() if k != "type"} for d in deltas if d["type"] == "usage"
    ] == ([expected_usage] if expected_usage else [])


@respx.mock
@pytest.mark.asyncio
async def test_ndjson_stream_yields_reasoning_content_usage_and_finish() -> None:
    # Chunk shapes from the live probe.
    route = respx.post(LOCAL_CHAT_URL).mock(
        return_value=ndjson(
            {"model": "m", "message": {"role": "assistant", "thinking": "Hmm"}, "done": False},
            {"model": "m", "message": {"role": "assistant", "content": "Hel"}, "done": False},
            {"model": "m", "message": {"role": "assistant", "content": "lo"}, "done": False},
            {
                "model": "m",
                "message": {"role": "assistant", "content": ""},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 558,
                "eval_count": 4,
            },
        )
    )

    deltas = [d async for d in local_adapter().stream(SAMPLE_MESSAGES, model_id="thinking-model")]

    assert sent_body(route)["stream"] is True
    assert deltas == [
        {"type": "reasoning_delta", "text": "Hmm"},
        {"type": "content_delta", "text": "Hel"},
        {"type": "content_delta", "text": "lo"},
        {"type": "usage", "input_tokens": 558, "output_tokens": 4},
        {"type": "finish", "reason": "stop"},
    ]


@pytest.mark.parametrize(
    ("arguments", "arguments_delta"),
    [
        pytest.param({"city": "Berlin"}, '{"city":"Berlin"}', id="whole-object-serialized"),
        pytest.param('{"city":"Berlin"}', '{"city":"Berlin"}', id="already-encoded-object"),
        pytest.param("{broken", "{broken", id="malformed-preserved-for-chat-rejection"),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_streamed_tool_call_arrives_whole_with_tool_finish(
    arguments: Any, arguments_delta: str
) -> None:
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call_1", "function": {"name": "get_weather", "arguments": arguments}}
        ],
    }
    respx.post(LOCAL_CHAT_URL).mock(
        return_value=ndjson(
            {"message": message, "done": False},
            {"message": {"content": ""}, "done": True, "done_reason": "stop"},
        )
    )

    async with local_adapter() as adapter:
        deltas = [d async for d in adapter.stream(SAMPLE_MESSAGES, model_id="ministral-3:8b")]
        completed = adapter.normalize_response(
            {"message": message, "done": True, "done_reason": "stop"}
        )
    assert deltas[0] == {
        "type": "tool_call_delta",
        "id": "call_1",
        "name_delta": "get_weather",
        "arguments_delta": arguments_delta,
    }
    assert deltas[-1] == {"type": "finish", "reason": "tool_calls"}
    accumulator = StreamingAccumulator()
    for delta in deltas:
        accumulator.add_delta(delta)
    assert accumulator.finalize_assistant_fields().tool_calls == completed["tool_calls"]


@pytest.mark.parametrize(
    ("done_reason", "has_tool_calls", "expected"),
    [
        ("stop", False, "stop"),
        pytest.param("stop", True, "tool_calls", id="stop-with-calls"),
        ("tool_calls", True, "tool_calls"),
        pytest.param("length", False, "output_truncated", id="length-is-output-truncation"),
        pytest.param("length", True, "output_truncated", id="length-never-authorizes-dispatch"),
        pytest.param("unrecognized", True, "unknown", id="unrecognized-cannot-authorize-dispatch"),
        pytest.param(None, True, "unknown", id="missing-cannot-authorize-dispatch"),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_completed_response_and_stream_share_fail_closed_terminal_outcome(
    done_reason: object, has_tool_calls: bool, expected: str
) -> None:
    message: dict[str, Any] = {"role": "assistant", "content": "answer"}
    if has_tool_calls:
        message["tool_calls"] = [
            {"id": f"call_{n}", "function": {"name": "status", "arguments": {}}} for n in range(2)
        ]
    response = {"message": message, "done": True, "done_reason": done_reason}
    respx.post(LOCAL_CHAT_URL).mock(return_value=ndjson(response))
    accumulator = StreamingAccumulator()
    async with local_adapter() as adapter:
        normalized = adapter.normalize_response(response)
        incomplete = adapter.normalize_response({**response, "done": False})
        async for delta in adapter.stream(SAMPLE_MESSAGES, model_id="ministral-3:8b"):
            accumulator.add_delta(delta)
            if delta["type"] != "finish":
                assert accumulator.take_completed_tool_calls() == []
    streamed = accumulator.finalize_assistant_fields()

    assert normalized["terminal_outcome"] == expected
    assert streamed.finish_reason == expected
    assert streamed.tool_calls == normalized["tool_calls"]
    assert accumulator.take_completed_tool_calls() == (
        streamed.tool_calls if expected == "tool_calls" else []
    )
    assert incomplete["terminal_outcome"] == "unknown"


@pytest.mark.parametrize("batched", [False, True])
@respx.mock
@pytest.mark.asyncio
async def test_native_stream_idless_calls_survive_chat_accumulation(batched: bool) -> None:
    calls = [
        {"function": {"name": "read", "arguments": {"path": "a"}}},
        {"id": "tool_call_0", "function": {"name": "search", "arguments": {"q": "b"}}},
        {"id": "tool_call_3", "function": {"name": "read", "arguments": {"path": "d"}}},
        {"function": {"name": "search", "arguments": {"q": "e"}}},
        {"id": "real_call", "function": {"name": "read", "arguments": {"path": "c"}}},
    ]
    chunks = [
        {"message": {"tool_calls": group}, "done": False}
        for group in ([calls] if batched else [[call] for call in calls])
    ]
    respx.post(LOCAL_CHAT_URL).mock(
        return_value=ndjson(*chunks, {"message": {}, "done": True, "done_reason": "stop"})
    )
    accumulator = StreamingAccumulator()

    early = []
    async with local_adapter() as adapter:
        async for delta in adapter.stream(SAMPLE_MESSAGES, model_id="ministral-3:8b"):
            accumulator.add_delta(delta)
            if delta["type"] != "finish":
                early.extend(accumulator.take_completed_tool_calls())
        completed = adapter.normalize_response({"message": {"tool_calls": calls}})

    fields = accumulator.finalize_assistant_fields()
    normalized = fields.tool_calls
    assert normalized is not None
    assert early == normalized[:-1]
    # Explicit ids can collide with a previous or future positional fallback.
    assert len({call["id"] for call in normalized}) == len(calls)
    assert normalized == completed["tool_calls"]
    assert [(call["name"], call["arguments"]) for call in normalized] == [
        ("read", {"path": "a"}),
        ("search", {"q": "b"}),
        ("read", {"path": "d"}),
        ("search", {"q": "e"}),
        ("read", {"path": "c"}),
    ]
    assert normalized[-1]["id"] == "real_call"
    assert fields.finish_reason == "tool_calls"


@pytest.mark.parametrize(
    ("chunk", "error_class", "retryable"),
    [
        pytest.param(
            {"error": "model not found"}, ProviderError, False, id="in-band-error-is-fatal"
        ),
        pytest.param(
            {
                "error": (
                    "the prompt is longer than the context length currently available to the model"
                )
            },
            ProviderContextOverflowError,
            False,
            id="native-prompt-too-long",
        ),
        pytest.param(
            {"message": {"content": "partial"}, "done": False},
            NetworkError,
            True,
            id="missing-done-chunk",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_stream_failures(
    chunk: dict[str, Any], error_class: type[ProviderError], retryable: bool
) -> None:
    respx.post(LOCAL_CHAT_URL).mock(return_value=ndjson(chunk))

    with pytest.raises(error_class) as caught:
        async for _ in local_adapter().stream(SAMPLE_MESSAGES, model_id="ministral-3:8b"):
            pass

    assert caught.value.retryable is retryable


@pytest.mark.parametrize("cloud", [False, True])
@respx.mock
@pytest.mark.asyncio
async def test_refused_connection_names_the_mode_specific_cause(cloud: bool) -> None:
    if cloud:
        connection = CLOUD_CONFIG.get_connection("api-key")
        adapter: Any = cloud_adapter(CLOUD_CONFIG, connection.base_url, connection.auth)
        url, cause = CLOUD_CHAT_URL, "Ollama Cloud is not reachable"
    else:
        adapter, url, cause = local_adapter(), LOCAL_CHAT_URL, "is the Ollama service running?"
    respx.post(url).mock(side_effect=httpx.ConnectError("connection refused"))

    with caller_owns_retries(), pytest.raises(NetworkError) as caught:
        await adapter.send(SAMPLE_MESSAGES, model_id="ministral-3:8b")

    assert caught.value.retryable is True
    assert cause in str(caught.value)
    # Cloud failures never suggest starting a local daemon.
    assert ("service running" in str(caught.value)) is not cloud
    await adapter.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_thinking_failure_keeps_subsequent_explicit_reasoning_intent():
    adapter = local_adapter()
    detail = {"error": "this model does not support thinking"}
    route = respx.post(LOCAL_CHAT_URL).mock(
        side_effect=[
            httpx.Response(400, json=detail),
            httpx.Response(200, json=TEXT_RESPONSE),
            httpx.Response(400, json=detail),
        ]
    )
    await adapter.send(SAMPLE_MESSAGES, model_id="thinking-model", thinking_effort="none")
    with pytest.raises(ProviderError):
        await adapter.send(SAMPLE_MESSAGES, model_id="thinking-model", thinking_effort="high")
    assert [json.loads(call.request.content).get("think") for call in route.calls] == [
        False,
        None,
        True,
    ]
    await adapter.aclose()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.asyncio
@respx.mock
async def test_native_in_band_refusal_preserves_its_transport_status(streaming):
    adapter = local_adapter()
    route = respx.post(LOCAL_CHAT_URL).mock(
        return_value=httpx.Response(200, json={"error": "this model does not support thinking"})
    )
    with pytest.raises(ProviderError) as failure:
        if streaming:
            _ = [
                d
                async for d in adapter.stream(
                    SAMPLE_MESSAGES, model_id="thinking-model", thinking_effort="high"
                )
            ]
        else:
            await adapter.send(SAMPLE_MESSAGES, model_id="thinking-model", thinking_effort="high")
    assert failure.value.status_code is None and route.call_count == 1
    await adapter.aclose()


@pytest.mark.parametrize(
    ("base_url", "model_id", "metadata"),
    [
        pytest.param(NETWORK_OLLAMA_URL, "vision-model", False, id="remote-palette"),
        pytest.param("http://3221225994:11434", "vision-model", False, id="numeric-remote"),
        pytest.param(NETWORK_OLLAMA_URL, "vision-model", True, id="remote-metadata"),
        pytest.param("http://localhost:11434", "vision-cloud", False, id="local-cloud-proxy"),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_native_png_repacking_preserves_pixels_and_metadata(
    base_url: str, model_id: str, metadata: bool
) -> None:
    messages, original = _native_png_request(metadata=metadata)
    route = respx.post(f"{base_url}/api/chat").mock(
        return_value=httpx.Response(200, json=TEXT_RESPONSE)
    )
    async with local_adapter(base_url=base_url) as adapter:
        assert ("image/webp" in adapter.wire_media_support(model_id)) == (
            model_id == "vision-cloud"
        )
        await adapter.send(messages, model_id=model_id)

    [sent] = sent_body(route)["messages"][0]["images"]
    assert len(sent) < len(original)
    assert messages[0]["content"][0]["base64"] == original
    with (
        Image.open(io.BytesIO(base64.b64decode(sent))) as compact,
        Image.open(io.BytesIO(base64.b64decode(original))) as source,
    ):
        assert compact.format == "PNG"
        assert compact.size == source.size
        assert compact.mode == ("RGBA" if metadata else "P")
        assert compact.info.get("source") == source.info.get("source")
        assert compact.convert("RGBA").tobytes() == source.tobytes()


@pytest.mark.parametrize(
    "host", ["localhost", "127.0.0.1", "[::1]", "127.1", "127.0.1", "2130706433"]
)
@pytest.mark.asyncio
@respx.mock
async def test_native_loopback_uses_the_prepared_png(host: str) -> None:
    messages, original = _native_png_request()
    base_url = f"http://{host}:11434"
    route = respx.post(f"{base_url}/api/chat").mock(
        return_value=httpx.Response(200, json=TEXT_RESPONSE)
    )
    async with local_adapter(base_url=base_url) as adapter:
        await adapter.send(messages, model_id="vision-model")

    assert sent_body(route)["messages"][0]["images"] == [original]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.asyncio
@respx.mock
async def test_native_png_decoder_refusal_retries_and_remembers_accepted_original(
    streaming: bool,
) -> None:
    messages, original = _native_png_request()
    refusal = {"error": "Failed to load image or audio file"}

    def success() -> httpx.Response:
        return ndjson(TEXT_RESPONSE) if streaming else httpx.Response(200, json=TEXT_RESPONSE)

    route = respx.post(f"{NETWORK_OLLAMA_URL}/api/chat").mock(
        side_effect=[
            ndjson(refusal) if streaming else httpx.Response(500, json=refusal),
            success(),
            success(),
        ]
    )
    async with local_adapter(base_url=NETWORK_OLLAMA_URL) as adapter:
        for _ in range(2):
            if streaming:
                result = [
                    delta async for delta in adapter.stream(messages, model_id="vision-model")
                ]
                assert [delta["text"] for delta in result if delta["type"] == "content_delta"] == [
                    TEXT_RESPONSE["message"]["content"]
                ]
            else:
                assert await adapter.send(messages, model_id="vision-model") == TEXT_RESPONSE

    first, fallback, learned = [
        json.loads(call.request.content)["messages"][0]["images"][0] for call in route.calls
    ]
    assert len(first) < len(original)
    assert fallback == learned == original


@pytest.mark.asyncio
@respx.mock
async def test_native_png_decoder_refusal_after_output_does_not_repeat_stream() -> None:
    messages, _ = _native_png_request()
    route = respx.post(f"{NETWORK_OLLAMA_URL}/api/chat").mock(
        return_value=ndjson(
            {"message": {"content": "partial"}},
            {"error": "Failed to load image or audio file"},
        )
    )
    async with local_adapter(base_url=NETWORK_OLLAMA_URL) as adapter:
        events = adapter.stream(messages, model_id="vision-model")
        assert await anext(events) == {"type": "content_delta", "text": "partial"}
        with pytest.raises(ProviderError):
            await anext(events)

    assert route.call_count == 1
