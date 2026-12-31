"""Console billing reaches Chat through each API family's final usage carrier."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from core.chat.streaming import StreamingAccumulator
from core.models.pricing import TokenPricing, price_usage, project_cost
from core.providers.opencode_go import OpenCodeGoAdapter
from core.providers.opencode_zen import OpenCodeZenAdapter

from .opencode_go_test_support import GEMINI_STREAM_URL, HELLO, WIRES, go_adapter, success_response


@pytest.mark.parametrize("adapter", [OpenCodeGoAdapter, OpenCodeZenAdapter])
@pytest.mark.parametrize("first,second", [(100, 200), (200, 100), (100, 100)])
def test_independent_context_prices_survive_catalog_round_trip(adapter, first, second):
    prices = {
        "input": {"price": 1, "overrides": [{"when": {"context": {"gt": first}}, "price": 3}]},
        "output": {"price": 2, "overrides": [{"when": {"context": {"gt": second}}, "price": 7}]},
    }
    model = adapter.normalize_catalog_entry({"id": "test", "cost": {"text": prices}}, {})
    pricing = TokenPricing.from_dict(model.pricing.to_dict())
    for tokens in (100, 101, 200, 201):
        expected = tokens * (3 if tokens > first else 1) + 20 * (7 if tokens > second else 2)
        usage = {"input_tokens": tokens, "output_tokens": 20}
        assert price_usage(usage, pricing)["amount_usd"] == pytest.approx(expected / 1_000_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", WIRES)
async def test_completed_and_streamed_requests_keep_go_allowance_separate(wire: str) -> None:
    model, url = WIRES[wire]
    adapter = go_adapter()
    complete = success_response(wire, streaming=False).json()
    # Console's Chat example reports the uncached prompt as prompt_tokens.
    # Responses and Gemini already include cached tokens in their totals.
    native = {
        "chat": {"prompt_tokens": 1200, "completion_tokens": 300},
        "messages": {"input_tokens": 1200, "cache_read_input_tokens": 8000, "output_tokens": 300},
        "responses": {"input_tokens": 9500},
        "gemini": {
            "promptTokenCount": 9500,
            "candidatesTokenCount": 180,
            "thoughtsTokenCount": 120,
        },
    }[wire]
    billed = {
        "input": 1200,
        "output": 300,
        "reasoning": 120,
        "cache_read": 8000,
        "cache_write_5m": 200,
        "cache_write_1h": 100,
    }
    extension = {"billing_source": "go", "list_cost": 0.02, "allowance": 0.006, "tokens": billed}
    usage = {**native, "cost": 0, "opencode": extension}
    complete["usageMetadata" if wire == "gemini" else "usage"] = usage
    if wire == "messages":
        start = {
            "input_tokens": 1200,
            "opencode": {"tokens": {"input": 1200, "cache_read": 8000, "cache_write_5m": 200}},
        }
        end = {
            "cost": 0,
            "opencode": {
                **extension,
                "tokens": {
                    "cache_write_1h": 100,
                    "cache_write_5m": -1,
                    "output": 300,
                    "reasoning": 120,
                },
            },
        }
        first = {"type": "message_start", "message": {"usage": start}}
        event = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": end}
        stream = (
            f"event: message_start\ndata: {json.dumps(first)}\n\n"
            f"event: message_delta\ndata: {json.dumps(event)}\n\n"
            'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )
    elif wire == "responses":
        stream = f"event: response.completed\ndata: {json.dumps({'response': complete})}\n\n"
    elif wire == "chat":
        stream = f"data: {json.dumps({'choices': [], 'usage': usage})}\n\ndata: [DONE]\n\n"
    else:
        # A final billing-only chunk must respect earlier native measurements.
        first = {"usageMetadata": native}
        last = {
            **complete,
            "usageMetadata": {
                "cost": 0,
                "opencode": {
                    **extension,
                    "tokens": {**billed, "output": 0, "reasoning": 0},
                },
            },
        }
        stream = f"data: {json.dumps(first)}\n\ndata: {json.dumps(last)}\n\n"
    with respx.mock:
        respx.post(url).respond(200, json=complete)
        result = adapter.normalize_response(
            await adapter.send(HELLO, model_id=model), model_id=model
        )
        respx.post(GEMINI_STREAM_URL if wire == "gemini" else url).respond(200, text=stream)
        accumulator = StreamingAccumulator()
        async for delta in adapter.stream(HELLO, model_id=model):
            accumulator.add_delta(delta)
    await adapter.aclose()
    observations: list[dict[str, Any] | None] = [
        result.get("usage"),
        accumulator.finalize_assistant_fields().usage,
    ]
    for observed in observations:
        assert observed and observed["reported_cost_usd"] == 0
        assert observed["input_tokens"] == 9500
        assert observed["cache_read_tokens"] == 8000
        assert observed["cache_write_tokens"] == 300
        assert observed["output_tokens"] == 300
        assert observed["reasoning_tokens"] == 120
        assert observed["cost"] == {
            "amount_usd": 0,
            "source": "provider",
            "billing_source": "go",
            "list_cost_usd": 0.02,
            "allowance_usd": 0.006,
        }


@pytest.mark.parametrize(
    ("native", "billed", "expected"),
    [
        pytest.param(
            {"prompt_tokens": 0},
            {"input": 0, "cache_read": 8000, "cache_write_5m": 0, "cache_write_1h": 0},
            {"input_tokens": 8000, "cache_read_tokens": 8000, "cache_write_tokens": 0},
            id="entire-prompt-cached",
        ),
        pytest.param(
            {
                "prompt_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "completion_tokens": 2,
                "completion_tokens_details": {"reasoning_tokens": 0},
            },
            {
                "input": 12,
                "output": 8,
                "reasoning": 4,
                "cache_read": 7,
                "cache_write_5m": 2,
                "cache_write_1h": 1,
            },
            {
                "input_tokens": 12,
                "output_tokens": 2,
                "reasoning_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
            },
            id="native-even-zero-wins",
        ),
        pytest.param(
            {"prompt_tokens": 15, "completion_tokens": 10},
            {
                "input": 3,
                "output": 8,
                "reasoning": 4,
                "cache_read": 7,
                "cache_write_5m": 0,
                "cache_write_1h": 0,
            },
            {"input_tokens": 15, "output_tokens": 10},
            id="different-billing-totals-cannot-establish-native-subsets",
        ),
        pytest.param(
            {},
            {"input": 12, "output": 3, "reasoning": 4, "cache_read": 0, "cache_write_5m": 2},
            {"output_tokens": 3, "cache_read_tokens": 0},
            id="missing-write-lifetime-is-unknown",
        ),
        pytest.param(
            {},
            {
                "input": 12,
                "output": False,
                "reasoning": -1,
                "cache_read": 1,
                "cache_write_5m": 1_000_000_000,
                "cache_write_1h": 1,
            },
            {"cache_read_tokens": 1},
            id="guard-invalid-counters-and-oversized-sums",
        ),
    ],
)
def test_console_billed_tokens_supplement_only_compatible_measurements(
    native: dict[str, Any],
    billed: dict[str, Any],
    expected: dict[str, int],
) -> None:
    complete = success_response("chat", streaming=False).json()
    complete["usage"] = {**native, "opencode": {"tokens": billed}}
    result = go_adapter().normalize_response(complete, model_id=WIRES["chat"][0])
    assert result.get("usage") == expected


@pytest.mark.parametrize(
    "billed",
    [
        {"input": 100, "cache_read": 95, "cache_write_5m": 10},
        {"input": 6, "cache_read": 95},
        {"cache_read": 95, "cache_write_5m": 6},
        {"cache_read": 95, "cache_write_1h": 6},
    ],
)
def test_responses_rejects_partial_billing_that_already_exceeds_total_input(
    billed: dict[str, int],
) -> None:
    complete = success_response("responses", streaming=False).json()
    complete["usage"] = {"input_tokens": 100, "opencode": {"tokens": billed}}
    result = go_adapter().normalize_response(complete, model_id=WIRES["responses"][0])
    assert result.get("usage") == {"input_tokens": 100}


@pytest.mark.parametrize(
    ("wire", "native"),
    [
        ("messages", {"input_tokens": 10, "cache_read_input_tokens": 1_000_000_001}),
        ("messages", {"input_tokens": 999_999_999, "cache_read_input_tokens": 50}),
        ("gemini", {"promptTokenCount": 1_000_000_001}),
    ],
)
def test_oversized_native_measurements_do_not_block_valid_console_input(
    wire: str,
    native: dict[str, int],
) -> None:
    complete = success_response(wire, streaming=False).json()
    billed = {"input": 10, "cache_read": 50, "cache_write_5m": 0, "cache_write_1h": 0}
    complete["usageMetadata" if wire == "gemini" else "usage"] = {
        **native,
        "opencode": {"tokens": billed},
    }
    result = go_adapter().normalize_response(complete, model_id=WIRES[wire][0])
    assert result.get("usage") == {
        "input_tokens": 60,
        "cache_read_tokens": 50,
        "cache_write_tokens": 0,
    }


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ({"candidatesTokenCount": 180}, {"output_tokens": 300, "reasoning_tokens": 120}),
        ({"thoughtsTokenCount": 120}, {"output_tokens": 300, "reasoning_tokens": 120}),
        ({"candidatesTokenCount": 300}, {"output_tokens": 300}),
        ({"thoughtsTokenCount": 0}, {"output_tokens": 0, "reasoning_tokens": 0}),
        (
            {"candidatesTokenCount": 1_000_000_001, "thoughtsTokenCount": 120},
            {"output_tokens": 300, "reasoning_tokens": 120},
        ),
        (
            {"candidatesTokenCount": 999_999_999, "thoughtsTokenCount": 120},
            {"output_tokens": 300, "reasoning_tokens": 120},
        ),
        (
            {"candidatesTokenCount": 999_999_999, "thoughtsTokenCount": 2},
            {"reasoning_tokens": 2},
        ),
        (
            {"candidatesTokenCount": 0, "thoughtsTokenCount": 120},
            {"output_tokens": 120, "reasoning_tokens": 120},
        ),
    ],
)
def test_gemini_fills_only_missing_output_components_that_match_console(
    native: dict[str, int], expected: dict[str, int]
) -> None:
    complete = success_response("gemini", streaming=False).json()
    complete["usageMetadata"] = {
        **native,
        "opencode": {"tokens": {"output": 300, "reasoning": 120}},
    }
    result = go_adapter().normalize_response(complete, model_id=WIRES["gemini"][0])
    assert result.get("usage") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize(
    ("first_priced", "final_priced"), [(True, True), (True, False), (False, True)]
)
async def test_repaired_request_adds_billing_once_and_retains_final_usage(
    streaming: bool,
    first_priced: bool,
    final_priced: bool,
) -> None:
    model, url = WIRES["responses"]
    adapter = go_adapter()
    failed: dict[str, Any] = {
        "status": "failed",
        "error": {
            "code": "invalid_request_error",
            "message": "Invalid max_tokens value, the valid range of max_tokens is [1, 4000]",
        },
        "usage": {
            "cost": 0,
            "opencode": {"billing_source": "go", "allowance": 0.01, "list_cost": 0.1},
        },
    }
    final = success_response("responses", streaming=False).json()
    final["usage"].update(
        {"cost": 0.25, "opencode": {"billing_source": "balance", "list_cost": 0.25}}
    )
    if not first_priced:
        failed["usage"].pop("cost")
    if not final_priced:
        final["usage"].pop("cost")
        final["usage"]["opencode"]["billing_source"] = "byok"
    with respx.mock:
        route = respx.post(url).mock(
            side_effect=[
                httpx.Response(
                    200, text=f"event: response.{name}\ndata: {json.dumps({'response': body})}\n\n"
                )
                if streaming
                else httpx.Response(200, json=body)
                for name, body in (("failed", failed), ("completed", final))
            ]
        )
        if streaming:
            accumulator = StreamingAccumulator()
            async for delta in adapter.stream(HELLO, model_id=model, max_output_tokens=8000):
                accumulator.add_delta(delta)
            observed = accumulator.finalize_assistant_fields().usage
        else:
            response = await adapter.send(HELLO, model_id=model, max_output_tokens=8000)
            observed = adapter.normalize_response(response, model_id=model).get("usage")
    await adapter.aclose()
    assert route.call_count == 2
    final_amount = (
        {"source": "provider", "amount_usd": 0.25}
        if final_priced
        else {
            "source": "unknown",
            "amount_usd": None,
            "reason": "missing_price",
        }
    )
    expected_amount = (
        final_amount
        if first_priced
        else {"source": "unknown", "amount_usd": None, "reason": "missing_price"}
    )
    assert observed and observed.get("reported_cost_usd") == expected_amount["amount_usd"]
    assert price_usage(observed, None)["source"] == expected_amount["source"]
    assert project_cost(observed["cost"]) == {
        **expected_amount,
        "allowance_usd": 0.01,
        "list_cost_usd": 0.35,
        "billing_source": "mixed",
    }
    assert project_cost(observed["last_request_usage"]["cost"]) == {
        **final_amount,
        "list_cost_usd": 0.25,
        "billing_source": "balance" if final_priced else "byok",
    }
