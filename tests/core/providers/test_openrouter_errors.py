"""OpenRouter error classification: router leniency on both Chat Completions and Responses."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderImageLimitError,
    ProviderPartialResponseError,
    ProviderRateLimitError,
    ProviderRequestTooLargeError,
    ProviderUsageLimitError,
)
from core.utils.retry import caller_owns_retries
from tests.core.providers.openrouter_test_support import (
    CHAT_URL,
    HELLO,
    RESPONSES_MODEL,
    RESPONSES_URL,
    chat_sse,
    openrouter_adapter,
)


@pytest.mark.parametrize(
    ("error", "error_class", "retryable"),
    [
        pytest.param(
            {
                "code": 400,
                "message": "assistant messages require content, reasoning, "
                "reasoning_meta, or tool_calls",
            },
            ProviderError,
            True,
            id="unclassified-becomes-retryable-for-re-routing",
        ),
        pytest.param(
            {"code": 400, "error_type": "context_length_exceeded", "message": "too long"},
            ProviderError,
            False,
            id="known-fatal-class-stays-fatal",
        ),
        pytest.param(
            {"code": 413, "message": "Request payload too large"},
            ProviderRequestTooLargeError,
            False,
            id="in-band-413-keeps-image-recovery",
        ),
        pytest.param(
            {"code": 400, "metadata": {"error_type": "invalid_image"}},
            ProviderError,
            False,
            id="invalid-image-does-not-retry",
        ),
        pytest.param(
            {
                "code": 429,
                "message": "Rate limit exceeded",
                "metadata": {"error_type": "rate_limit_exceeded"},
            },
            ProviderRateLimitError,
            True,
            id="rate-limit",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_chat_stream_in_band_error_uses_router_leniency(
    error: dict[str, Any], error_class: type[ProviderError], retryable: bool
) -> None:
    route = respx.post(CHAT_URL).mock(
        return_value=chat_sse(
            {"id": "chatcmpl-1", "choices": [{"delta": {"content": "Hi"}}]},
            {"error": error, "choices": [{"finish_reason": "error"}], "usage": {"cost": 0.02}},
        )
    )

    deltas = []
    with pytest.raises(error_class) as caught:
        async for delta in openrouter_adapter().stream(HELLO, model_id="anthropic/claude-haiku"):
            deltas.append(delta)

    assert deltas == [
        {"type": "content_delta", "text": "Hi"},
        {"type": "usage", "reported_cost_usd": 0.02},
    ]
    assert caught.value.retryable is retryable
    assert route.call_count == 1


@pytest.mark.parametrize("native", [False, True])
@respx.mock
@pytest.mark.asyncio
async def test_chat_error_with_first_answer_delta_preserves_the_partial_only(native: bool) -> None:
    choice: dict[str, Any] = {
        "delta": {
            "content": "partial answer",
            "tool_calls": [{"id": "t1", "function": {"name": "lookup", "arguments": "{}"}}],
        },
    }
    frame: dict[str, Any] = {"choices": [choice]}
    if native:
        choice.update(finish_reason="stop", native_finish_reason="network_error")
    else:
        choice.update(finish_reason="error", error={"code": 502, "message": "upstream unavailable"})
        frame["usage"] = {"cost": 0.02}
    route = respx.post(CHAT_URL).mock(return_value=chat_sse(frame))
    deltas = []
    with pytest.raises(NetworkError if native else ProviderError) as caught:
        async for delta in openrouter_adapter().stream(HELLO, model_id="anthropic/claude-haiku"):
            deltas.append(delta)
    expected: list[dict[str, Any]] = [{"type": "content_delta", "text": "partial answer"}]
    if not native:
        expected.append({"type": "usage", "reported_cost_usd": 0.02})
    assert deltas == expected
    assert isinstance(caught.value, NetworkError | ProviderError) and caught.value.retryable
    assert "partial answer" not in str(caught.value)
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("response", "error_class", "retryable", "retry_after"),
    [
        pytest.param(
            httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": "Reasoning is mandatory for this endpoint "
                        "and cannot be disabled.",
                        "metadata": {"provider_name": None},
                    }
                },
            ),
            ProviderError,
            True,
            None,
            id="structured-body-classifies-leniently",
        ),
        pytest.param(
            httpx.Response(400, text="plain bad request"),
            ProviderError,
            False,
            None,
            id="unstructured-body-keeps-shared-policy",
        ),
        pytest.param(
            httpx.Response(
                413, json={"error": {"code": 413, "message": "Request payload too large"}}
            ),
            ProviderRequestTooLargeError,
            False,
            None,
            id="structured-413-keeps-image-recovery",
        ),
        pytest.param(
            httpx.Response(
                403,
                json={
                    "error": {
                        "code": 403,
                        "metadata": {"limit_source": "openrouter_workspace_budget"},
                    }
                },
            ),
            ProviderUsageLimitError,
            False,
            None,
            id="spent-workspace-budget",
        ),
        pytest.param(
            httpx.Response(403, json={"error": {"code": 403, "message": "Access denied"}}),
            ProviderAuthError,
            False,
            None,
            id="non-budget-403-keeps-auth-policy",
        ),
        pytest.param(
            httpx.Response(
                402,
                json={
                    "error": {
                        "code": 402,
                        "metadata": {"limit_source": "openrouter_in_flight_budget"},
                    }
                },
            ),
            ProviderError,
            False,
            None,
            id="402-without-retry-after",
        ),
        pytest.param(
            httpx.Response(429, text="Rate limited", headers={"Retry-After": "7"}),
            ProviderRateLimitError,
            True,
            7,
            id="429-keeps-shared-policy-and-retry-after",
        ),
        pytest.param(
            httpx.Response(
                402,
                json={
                    "error": {
                        "code": 402,
                        "message": "Insufficient credits.",
                        "metadata": {"limit_source": "openrouter_credits"},
                    }
                },
            ),
            ProviderError,
            False,
            None,
            id="402-credits-need-the-user",
        ),
        pytest.param(
            httpx.Response(
                402,
                headers={"Retry-After": "3"},
                json={
                    "error": {
                        "code": 402,
                        "message": "In-flight budget exhausted.",
                        "metadata": {
                            "limit_source": "openrouter_in_flight_budget",
                            "reason": "in_flight_budget_exhausted",
                        },
                    }
                },
            ),
            ProviderRateLimitError,
            True,
            3,
            id="402-in-flight-budget-waits",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_chat_http_error_status_classification(
    response: httpx.Response,
    error_class: type[ProviderError],
    retryable: bool,
    retry_after: int | None,
) -> None:
    respx.post(CHAT_URL).mock(return_value=response)

    with caller_owns_retries(), pytest.raises(error_class) as caught:
        await openrouter_adapter().send(HELLO, model_id="stealth/ox-alpha")

    assert caught.value.retryable is retryable
    assert getattr(caught.value, "retry_after", None) == retry_after


@pytest.mark.parametrize(
    ("streaming", "payload", "retryable"),
    [
        (False, {"error": {"code": 400, "message": "test upstream failure"}}, True),
        (True, {"error": {"code": 400, "message": "test upstream failure"}}, True),
        (True, {"error": {"code": "context_length_exceeded", "message": "test limit"}}, False),
        (
            True,
            {
                "error_type": "invalid_prompt",
                "error": {"code": "server_error", "metadata": {"error_type": "server"}},
            },
            False,
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_responses_http_uses_router_error_policy(
    streaming: bool, payload: dict[str, Any], retryable: bool
) -> None:
    route = respx.post(RESPONSES_URL).mock(return_value=httpx.Response(400, json=payload))
    adapter = openrouter_adapter()

    with (
        pytest.raises(ProviderError) as caught,
    ):
        if streaming:
            async for _ in adapter.stream(HELLO, model_id=RESPONSES_MODEL):
                pass
        else:
            await adapter.send(HELLO, model_id=RESPONSES_MODEL)

    assert caught.value.retryable is retryable
    # A shared-policy 400 would be fatal; retries prove the router override ran.
    assert (route.call_count > 1) is retryable


@pytest.mark.parametrize(
    ("event_type", "error", "retryable", "retry_after"),
    [
        pytest.param(
            "error",
            {"error": {"code": "unrecognized", "message": "test unknown"}},
            True,
            None,
            id="unclassified-retryable",
        ),
        pytest.param(
            "error",
            {"status": 400, "error": {"code": "unrecognized", "message": "test unknown"}},
            True,
            None,
            id="unclassified-client-status-still-re-routes",
        ),
        pytest.param(
            "response.failed",
            {"error": {"code": "context_length_exceeded"}, "availability": {"retryable": True}},
            False,
            None,
            id="fatal-class-beats-availability-hint",
        ),
        pytest.param(
            "response.failed",
            {"error_type": "image_not_found", "error": {"code": "server_error"}},
            False,
            None,
            id="deterministic-image-rejection",
        ),
        pytest.param(
            "response.failed",
            {
                "error": {"code": "unrecognized"},
                "availability": {"retryable": True, "retry_after": 7},
            },
            True,
            7,
            id="availability-retry-after-on-failed-envelope",
        ),
        pytest.param(
            "error",
            {"error_type": "provider_unavailable", "error": {"code": "context_length_exceeded"}},
            True,
            None,
            id="top-level-error-type-beats-nested-fatal-code",
        ),
        pytest.param(
            "response.error",
            {"error_type": "permission_denied", "error": {"code": "server_error"}},
            False,
            None,
            id="top-level-error-type-beats-nested-transient-code",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_responses_stream_uses_router_error_policy(
    event_type: str, error: dict[str, Any], retryable: bool, retry_after: int | None
) -> None:
    event = {
        "type": event_type,
        **({"response": error} if event_type == "response.failed" else error),
    }
    respx.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")
    )

    with pytest.raises(ProviderError) as caught:
        async for _ in openrouter_adapter().stream(HELLO, model_id=RESPONSES_MODEL):
            pass

    assert caught.value.retryable is retryable
    assert getattr(caught.value, "retry_after", None) == retry_after
    # The raw upstream payload stays visible in the error message.
    assert error["error"]["code"] in str(caught.value)


@pytest.mark.parametrize(
    ("url", "payload", "retryable"),
    [
        (CHAT_URL, {"error": {"code": 502, "message": "failed"}}, True),
        (
            CHAT_URL,
            {
                "error_type": "invalid_request",
                "choices": [{"error": {"code": 413, "message": "failed"}}],
            },
            False,
        ),
        (
            CHAT_URL,
            {
                "choices": [
                    {
                        "message": {"content": "partial output"},
                        "finish_reason": "error",
                        "error": {"code": 502, "message": "failed"},
                    }
                ]
            },
            False,
        ),
        (
            RESPONSES_URL,
            {
                "status": "failed",
                "error_type": "not_found",
                "error": {"code": "server_error", "message": "failed"},
            },
            False,
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_completed_http_200_can_carry_a_generation_failure(
    url: str, payload: dict[str, Any], retryable: bool
) -> None:
    route = respx.post(url).mock(return_value=httpx.Response(200, json=payload))
    model = RESPONSES_MODEL if url == RESPONSES_URL else "anthropic/claude-haiku"
    with pytest.raises(ProviderError, match="failed") as caught:
        await openrouter_adapter().send(HELLO, model_id=model)
    assert caught.value.retryable is retryable
    assert "partial output" not in str(caught.value)
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("error", "message", "partial_first"),
    [
        (
            {
                "code": 400,
                "type": "invalid_request_error",
                "message": "Unsupported parameter: 'temperature'",
            },
            {"content": "partial output"},
            True,
        ),
        ({"code": 503, "message": "unavailable"}, {"reasoning": "partial output"}, False),
        ({"code": 503, "message": "unavailable"}, {"tool_calls": [{"id": "one"}]}, True),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_unselected_choice_output_blocks_buffered_retries(
    error: dict[str, Any], message: dict[str, Any], partial_first: bool
) -> None:
    choices = [{"index": 0, "finish_reason": "error"}, {"index": 1, "message": message}]
    if partial_first:
        choices.reverse()
    route = respx.post(CHAT_URL).respond(200, json={"error": error, "choices": choices})
    with caller_owns_retries(), pytest.raises(ProviderPartialResponseError) as caught:
        await openrouter_adapter().send(HELLO, model_id="stealth/ox-alpha", n=2, temperature=0.4)
    assert not caught.value.retryable
    assert "partial output" not in str(caught.value)
    assert route.call_count == 1


@pytest.mark.parametrize("url", [CHAT_URL, RESPONSES_URL])
@pytest.mark.parametrize("partial", [False, True])
@respx.mock
@pytest.mark.asyncio
async def test_buffered_rejection_learning_stops_at_first_output(url: str, partial: bool) -> None:
    error = {"code": 400, "message": "Exceeded maximum number of images (2)"}
    payload: dict[str, Any] = {"error": error}
    if url == RESPONSES_URL:
        payload.update(status="failed", output=[{"type": "function_call"}] if partial else [])
    elif partial:
        payload = {"choices": [{"error": error, "message": {"content": "partial"}}]}
    route = respx.post(url).mock(return_value=httpx.Response(200, json=payload))
    adapter = openrouter_adapter()
    model = RESPONSES_MODEL if url == RESPONSES_URL else "anthropic/claude-haiku"
    image = {"type": "media", "media_type": "image/png", "base64": "aW1hZ2U="}
    before = adapter.request_image_limit(model)
    with pytest.raises(ProviderPartialResponseError if partial else ProviderImageLimitError):
        await adapter.send([{"role": "user", "content": [image] * 3}], model_id=model)
    assert adapter.request_image_limit(model) == (before if partial else 2)
    assert route.call_count == 1
