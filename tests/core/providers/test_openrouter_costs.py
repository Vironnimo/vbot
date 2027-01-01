"""Costs on both live-verified OpenRouter wires, including streaming persistence."""

import json

import httpx
import pytest
import respx

from core.chat.streaming import StreamingAccumulator
from core.providers.errors import (
    NetworkError,
    ProviderImageLimitError,
    ProviderPartialResponseError,
)
from core.utils.retry import caller_owns_retries
from tests.core.providers.openrouter_test_support import (
    CHAT_SUCCESS,
    CHAT_URL,
    HELLO,
    RESPONSES_MODEL,
    RESPONSES_URL,
    chat_sse,
    openrouter_adapter,
    responses_sse,
)

UPSTREAM_COST = 0.000168


@pytest.mark.asyncio
@pytest.mark.parametrize("responses", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("cost,uncounted", [(0, True), (0.0000084, False)])
@pytest.mark.parametrize("byok", [False, True])
@respx.mock
async def test_cost_survives_both_endpoint_families(responses, streaming, cost, uncounted, byok):
    adapter = openrouter_adapter()
    details_key = "input_tokens_details" if responses else "prompt_tokens_details"
    usage = {
        ("input_tokens" if responses else "prompt_tokens"): 1_000_000_001 if uncounted else 12,
        ("output_tokens" if responses else "completion_tokens"): 1_000_000_001 if uncounted else 5,
        "cost": cost,
        "is_byok": byok,
        # BYOK: ``cost`` is OpenRouter's fee and the upstream Provider bills
        # this amount to the user's own key. Otherwise ``cost`` includes it.
        "cost_details": {"upstream_inference_cost": UPSTREAM_COST},
    }
    if not uncounted:
        usage[details_key] = {"cached_tokens": 2, "cache_write_tokens": 0}
    response = (
        {
            "id": "resp_cost",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "OK"}],
                }
            ],
            "usage": usage,
        }
        if responses
        else {
            "choices": [
                {"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
            ],
            "usage": usage,
        }
    )
    model = "openai/gpt-5.6-luna" if responses else "google/gemini-2.5-flash-lite"
    url = RESPONSES_URL if responses else CHAT_URL
    if streaming:
        route = respx.post(url).mock(
            return_value=(
                responses_sse(
                    ("response.output_text.delta", {"delta": "OK"}),
                    ("response.completed", {"response": response}),
                )
                if responses
                else chat_sse(
                    {
                        "choices": [
                            {
                                "delta": {"content": "OK"},
                                "finish_reason": "stop",
                                "native_finish_reason": "stop",
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "delta": None if byok else {"role": "assistant", "content": ""},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": usage,
                    },
                )
            )
        )
        accumulator = StreamingAccumulator()
        finishes = 0
        async for delta in adapter.stream(HELLO, model_id=model):
            accumulator.add_delta(delta)
            if delta["type"] == "finish":
                finishes += 1
        assert finishes == 1
        normalized_usage = accumulator.finalize_assistant_fields().usage
        if not responses:
            body = json.loads(route.calls.last.request.content)
            assert "stream_options" not in body
    else:
        respx.post(url).mock(return_value=httpx.Response(200, json=response))
        raw = await adapter.send(HELLO, model_id=model)
        normalized_usage = adapter.normalize_response(raw, model_id=model)["usage"]
    expected_cost = cost + UPSTREAM_COST if byok else cost
    assert normalized_usage["reported_cost_usd"] == pytest.approx(expected_cost)
    if uncounted:
        assert set(normalized_usage) == {"reported_cost_usd"}
    else:
        assert normalized_usage["cache_read_tokens"] == 2
        assert normalized_usage["cache_write_tokens"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["responses", "chat", "chat-stream", "native-network-error", "after-reasoning"]
)
@respx.mock
async def test_generation_cost_stops_replay_even_without_text(mode):
    responses = mode == "responses"
    streaming = mode in {"chat-stream", "native-network-error", "after-reasoning"}
    usage = {
        ("input_tokens" if responses else "prompt_tokens"): 14,
        ("output_tokens" if responses else "completion_tokens"): 2,
        "cost": 0.0000084,
        "is_byok": True,
        "cost_details": {"upstream_inference_cost": UPSTREAM_COST},
    }
    reply = (
        {
            "choices": [
                {"finish_reason": "stop", "native_finish_reason": "network_error", "delta": {}}
            ],
            "usage": usage,
        }
        if mode in {"native-network-error", "after-reasoning"}
        else {"error": {"code": 502}, "usage": usage}
    )
    prefix = (
        [{"choices": [{"delta": {"reasoning": "Thinking"}}]}] if mode == "after-reasoning" else []
    )
    route = respx.post(RESPONSES_URL if responses else CHAT_URL).mock(
        return_value=chat_sse(*prefix, reply) if streaming else httpx.Response(200, json=reply)
    )
    model = RESPONSES_MODEL if responses else "anthropic/claude-haiku"
    accumulator = StreamingAccumulator()
    with pytest.raises(ProviderPartialResponseError) as caught:
        if streaming:
            async for delta in openrouter_adapter().stream(HELLO, model_id=model):
                accumulator.add_delta(delta)
        else:
            await openrouter_adapter().send(HELLO, model_id=model)
    assert (accumulator.usage if streaming else caught.value.failure_usage) == {
        "input_tokens": 14,
        "output_tokens": 2,
        "reported_cost_usd": pytest.approx(0.0000084 + UPSTREAM_COST),
    }
    assert "cost_details" not in str(caught.value)
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, ProviderImageLimitError, NetworkError, ProviderPartialResponseError]
)
@respx.mock
async def test_buffered_repair_preserves_each_reported_charge_once(failure):
    first = {
        "error": {"code": 400, "message": "This model supports at most 4000 completion tokens."},
        "usage": {"prompt_tokens": 8, "cost": 0.01},
    }
    last = CHAT_SUCCESS
    if failure is ProviderImageLimitError:
        last = {"error": {"code": 400, "message": "Exceeded maximum number of images (2)"}}
    elif failure is ProviderPartialResponseError:
        last = {
            "choices": [
                {
                    "message": {"content": "partial"},
                    "finish_reason": "stop",
                    "native_finish_reason": "network_error",
                }
            ]
        }
    route = respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(200, json=first),
            httpx.ReadError("transport lost")
            if failure is NetworkError
            else httpx.Response(200, json={**last, "usage": {"prompt_tokens": 9, "cost": 0.03}}),
        ]
    )
    adapter = openrouter_adapter()
    model = "meta-llama/llama-4-scout"
    image = {"type": "media", "media_type": "image/png", "base64": "aW1hZ2U="}
    request = adapter.send(
        [{"role": "user", "content": [image] * 3}], model_id=model, max_tokens=9000
    )
    if failure:
        with caller_owns_retries(), pytest.raises(failure) as caught:
            await request
        usage = caught.value.failure_usage
    else:
        usage = adapter.normalize_response(await request, model_id=model)["usage"]
    if failure is NetworkError:
        assert usage == {"input_tokens": 8, "reported_cost_usd": 0.01, "last_request_usage": {}}
    else:
        assert usage == {
            "input_tokens": 17,
            "reported_cost_usd": pytest.approx(0.04),
            "last_request_usage": {"input_tokens": 9, "reported_cost_usd": 0.03},
        }
    assert route.call_count == 2


# The full invalid-money vocabulary is owned by test_pricing.py.
@pytest.mark.parametrize("cost", [None, -1, True])
def test_invalid_provider_cost_is_omitted(cost):
    normalized = openrouter_adapter().normalize_response(
        {
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "cost": cost},
        }
    )
    assert "reported_cost_usd" not in normalized["usage"]


@pytest.mark.parametrize(
    "cost_details",
    [{"upstream_inference_cost": None}, {"upstream_inference_cost": -1}, {}, None],
)
def test_byok_without_a_valid_upstream_cost_keeps_the_openrouter_cost(cost_details):
    normalized = openrouter_adapter().normalize_response(
        {
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 2,
                "completion_tokens": 1,
                "cost": 0.0000084,
                "is_byok": True,
                "cost_details": cost_details,
            },
        }
    )
    assert normalized["usage"]["reported_cost_usd"] == 0.0000084
