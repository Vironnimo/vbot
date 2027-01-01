"""Wire facts learned from live traffic, on every Adapter request path.

Each case runs one request path (Adapter, wire, send or stream) against a mocked
endpoint. A rejection the request can be blamed for is learned, retried once in
the learned shape and remembered by later requests; every other error passes
through unchanged and teaches nothing. A reply that carries reasoning records
that the Model returned reasoning, and that it ignores reasoning off when the
request turned reasoning off.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any, override

import httpx
import pytest
import respx

from core.providers.adapter import request_input_budget
from core.providers.errors import (
    ProviderAuthError,
    ProviderContextOverflowError,
    ProviderError,
    ProviderImageLimitError,
    ProviderRequestTooLargeError,
)
from core.providers.providers import REQUEST_ESTIMATE_MIN_MARGIN_TOKENS, RequestInput
from core.utils.retry import caller_owns_retries

from . import anthropic_test_support as anthropic
from . import ollama_test_support as ollama
from . import openai_compatible_test_support as compatible
from . import openai_test_support as openai
from . import opencode_go_test_support as go
from . import openrouter_test_support as openrouter
from . import wire_paths_test_support as paths
from .adapter_test_support import request_json

ABSENT = object()


def _sent(request: httpx.Request, field: tuple[str | int, ...]) -> Any:
    value: Any = request_json(request)
    try:
        for segment in field:
            value = value[segment]
    except KeyError, IndexError, TypeError:
        return ABSENT
    return value


def _rejection(status: int, body: str | dict[str, Any]) -> httpx.Response:
    if isinstance(body, str):
        return httpx.Response(status, text=body)
    return httpx.Response(status, json=body)


def _error(message: str) -> dict[str, Any]:
    return {"error": {"type": "invalid_request_error", "message": message}}


_THINKING_OFF = {"type": "disabled"}


class _Within:
    """Equals an output allowance clamped into a ``window``, its reserve included."""

    def __init__(self, window: int) -> None:
        self.window = window

    @override
    def __eq__(self, value: object) -> bool:
        return (
            isinstance(value, int)
            and self.window // 2 < value <= self.window - REQUEST_ESTIMATE_MIN_MARGIN_TOKENS
        )

    @override
    def __repr__(self) -> str:
        return f"<output within {self.window}>"


_WITHIN_4096 = _Within(4096)


@pytest.mark.parametrize(
    ("path", "rejection", "tool_result"),
    [
        (paths.CHAT, "a request may include at most 2 images", False),
        (paths.CHAT.streaming(paths.chat_sse), "Too many images in request: 3 > 2", False),
        (
            paths.MESSAGES,
            "request contains 3 images, exceeding the maximum of 2 allowed per request",
            True,
        ),
        (paths.GO_RESPONSES, "Too many images: max 2 images per request, got 3", False),
        (paths.ZEN_GEMINI_STREAM, "Exceeded maximum number of images (2)", False),
        pytest.param(
            paths.PLATFORM,
            "Too many images in request: 3, maximum allowed: 2.",
            False,
            id="azure-comma-maximum",
        ),
        pytest.param(
            paths.CHAT,
            "Too many images in request. Max is 2.",
            False,
            id="azure-older-maximum",
        ),
        pytest.param(
            paths.CHAT,
            "At most 2 image(s) may be provided in one request.",
            False,
            id="vllm-request",
        ),
        pytest.param(
            paths.CHAT,
            "At most 2 image(s) may be provided in one prompt. "
            "Set `--limit-mm-per-prompt` to increase this limit.",
            False,
            id="vllm-prompt",
        ),
        pytest.param(
            paths.CHAT,
            "Too many images provided. This model supports up to 2 images",
            False,
            id="groq",
        ),
        pytest.param(
            paths.CHAT,
            "The model returned the following errors: Too many input images: 3, max allowed: 2",
            False,
            id="bedrock-llama-via-compatible-route",
        ),
        pytest.param(
            paths.ZEN_GEMINI_STREAM,
            "too many images: maximum allowed for model gemini-3.1-pro-preview is 2, got 3",
            False,
            id="gemini-model-maximum",
        ),
        pytest.param(
            paths.MESSAGES.streaming(lambda: anthropic.sse_response(anthropic.sse())),
            "Too much media: 0 document pages + 3 images > 2",
            True,
            id="anthropic-zero-pages",
        ),
        pytest.param(
            paths.COPILOT_MESSAGES,
            "too many images and documents: 3 + 0 > 2",
            True,
            id="anthropic-zero-documents-via-copilot",
        ),
        pytest.param(
            paths.OPENROUTER,
            {
                "error": {
                    "code": 400,
                    "message": "Provider returned error",
                    "metadata": {
                        "raw": json.dumps(_error("Exceeded maximum number of images (2)")),
                    },
                }
            },
            True,
            id="openrouter-nested-upstream-error-with-tool-images",
        ),
        pytest.param(
            paths.OPENROUTER.streaming(lambda: paths.responses_sse()),
            {
                "error": {
                    "code": 400,
                    "message": "Provider returned error",
                    "metadata": {"raw": "Too many images in request: 3, maximum allowed: 2."},
                }
            },
            False,
            id="openrouter-in-band-upstream-error",
        ),
        (paths.OLLAMA, "a request may include at most 2 images", False),
        (
            paths.OLLAMA.streaming(paths.OLLAMA.success),
            "a request may include at most 2 images",
            False,
        ),
    ],
)
@pytest.mark.asyncio
async def test_image_count_rejections_are_learned_and_handed_to_chat_without_replay(
    path: paths.RequestPath,
    rejection: str | dict[str, Any],
    tool_result: bool,
) -> None:
    from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD

    images = [{"type": "media", "media_type": "image/png", "base64": "aW1hZ2U="} for _ in range(3)]
    messages = [{"role": "user", "content": images}]
    if tool_result:
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "read-images", "name": "read", "arguments": {}}],
            },
            {
                "role": "tool",
                "tool_call_id": "read-images",
                "content": "images",
                TOOL_RESULT_CONTENT_BLOCKS_FIELD: images,
            },
        ]
    adapter = path.adapter()
    before = adapter.request_image_limit(path.model_id)
    with respx.mock, caller_owns_retries():
        body = _error(rejection) if isinstance(rejection, str) else rejection
        response = (
            httpx.Response(
                200,
                text=": heartbeat\n\n"
                + paths.chat_sse(
                    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 0}}, body
                ).text,
            )
            if path.stream and path.url == paths.CHAT.url
            else httpx.Response(200, text=json.dumps({"error": rejection}) + "\n")
            if path.stream and path.url == paths.OLLAMA.url
            else httpx.Response(200, text="data: " + json.dumps({"type": "error", **body}) + "\n\n")
            if path.stream and path.url in {paths.MESSAGES.url, paths.OPENROUTER.url}
            else _rejection(422 if "one prompt" in str(rejection) else 400, body)
        )
        route = respx.post(path.url).mock(return_value=response)
        with pytest.raises(ProviderImageLimitError) as failure:
            await paths.request(adapter, path, {}, messages)
        assert len(route.calls) == 1
    assert failure.value.max_images == 2
    assert failure.value.retryable is False
    assert before != 2
    assert adapter.request_image_limit(path.model_id) == 2
    assert adapter.request_image_limit("gpt-6-astra") != 2
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "detail", "status"),
    [
        ("within-limit", "a request may include at most 2 images", 400),
        ("image-size", "each image may include at most 2 megabytes", 400),
        ("auth", "a request may include at most 2 images", 401),
        ("after-output", "a request may include at most 2 images", 400),
        ("after-reasoning", "a request may include at most 2 images", 400),
        ("after-tool-call", "a request may include at most 2 images", 400),
        ("rate-limit", "Too many images provided. This model supports up to 2 images", 429),
        ("server-error", "Too many images in request: 3, maximum allowed: 2.", 503),
        ("in-band-server", "Too many images in request: 3, maximum allowed: 2.", 503),
        ("in-band-rate", "Too many images in request: 3, maximum allowed: 2.", 429),
        ("in-band-auth", "Too many images in request: 3, maximum allowed: 2.", 401),
        ("in-band-payment", "Too many images in request: 3, maximum allowed: 2.", 402),
        ("document-pages", "Too much media: 1 document pages + 3 images > 2", 400),
        ("documents", "too many images and documents: 3 + 1 > 2", 400),
        ("vague", "Too many images", 400),
        ("ambiguous", "Request rejected (too many or oversized images)", 400),
        ("per-message", "At most 2 image(s) may be provided in one message.", 400),
        (
            "per-minute",
            "Too many images provided. This model supports up to 2 images per minute",
            400,
        ),
        ("video-count", "At most 2 video(s) may be provided in one prompt.", 400),
        ("zero-limit", "At most 0 image(s) may be provided in one prompt.", 400),
        ("decimal-limit", "Too many images in request: 3 > 2.5", 400),
        ("grouped-number", "Too many images in request: 3 > 2,000", 400),
        ("pixels", "Image dimensions exceed the maximum allowed size: 3 > 2", 400),
        ("no-images", "Too many images in request: 3, maximum allowed: 2.", 400),
    ],
)
async def test_image_limit_learning_requires_an_exceeded_count_before_output(
    scenario: str, detail: str, status: int
) -> None:
    path = (
        paths.OPENROUTER.streaming(lambda: paths.responses_sse())
        if scenario.startswith("in-band-")
        else paths.CHAT
    )
    adapter = path.adapter()
    before = adapter.request_image_limit(path.model_id)
    image = {"type": "media", "media_type": "image/png", "base64": "aW1hZ2U="}
    messages = [{"role": "user", "content": [image] * (2 if scenario == "within-limit" else 3)}]
    if scenario == "no-images":
        messages = [{"role": "user", "content": json.dumps(messages)}]
    response = _rejection(status, _error(detail))
    if scenario.startswith("in-band-"):
        event = {"type": "error", "error": {"code": status, "message": detail}}
        response = httpx.Response(200, text="data: " + json.dumps(event) + "\n\n")
    elif scenario.startswith("after-"):
        path = path.streaming(paths.chat_sse)
        delta: dict[str, Any] = {"content": "Already answered"}
        if scenario == "after-reasoning":
            delta = {"reasoning_content": "Already thinking"}
        elif scenario == "after-tool-call":
            delta = {
                "tool_calls": [
                    {"index": 0, "id": "call-1", "function": {"name": "read", "arguments": "{}"}}
                ]
            }
        response = paths.chat_sse({"choices": [{"delta": delta}]}, _error(detail))
    with respx.mock, caller_owns_retries():
        route = respx.post(path.url).mock(return_value=response)
        with pytest.raises(ProviderError) as failure:
            await paths.request(adapter, path, {}, messages)
        assert route.call_count == 1
    assert not isinstance(failure.value, ProviderImageLimitError)
    assert adapter.request_image_limit(path.model_id) == before
    await adapter.aclose()


@pytest.mark.parametrize(
    ("path", "kwargs", "rejection", "field", "expected"),
    [
        pytest.param(
            paths.CHAT.streaming(paths.chat_sse),
            {},
            "Unsupported parameter: 'stream_options'",
            ("stream_options",),
            [{"include_usage": True}, ABSENT, ABSENT],
            id="usage-only-stream-options",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 87},
            "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead.",
            ("max_completion_tokens",),
            [ABSENT, 87, 87],
            id="equivalent-output-allowance",
        ),
        pytest.param(
            paths.CODEX,
            {"service_tier": "priority"},
            "Priority service tier is not available",
            ("service_tier",),
            ["priority", ABSENT, ABSENT],
            id="default-after-priority-refusal",
        ),
        pytest.param(
            replace(paths.OLLAMA, model_id="thinking-model"),
            {"thinking_effort": "none"},
            "this model does not support thinking",
            ("think",),
            [False, ABSENT, ABSENT],
            id="ollama-already-off",
        ),
        pytest.param(
            paths.CHAT,
            {"thinking_effort": "high"},
            "invalid value for 'reasoning_effort': 'high'",
            ("reasoning_effort",),
            ["high", "medium", "medium"],
            id="chat-send-effort",
        ),
        pytest.param(
            paths.CHAT,
            {},
            "Unsupported parameter: 'temperature'",
            ("temperature",),
            [0.7, ABSENT, ABSENT],
            id="chat-send-parameter",
        ),
        pytest.param(
            paths.RequestPath(
                go.go_adapter, go.CHAT_URL, "future-go-model", paths.chat_sse, stream=True
            ),
            {"tools": [go.CLOSED_TOOL]},
            _error("Unrecognized request argument supplied: tool_stream."),
            ("tool_stream",),
            [True, ABSENT, ABSENT],
            id="go-chat-stream-unsupported-tool-stream",
        ),
        pytest.param(
            paths.GO_MESSAGES.streaming(lambda: go.success_response("messages", streaming=True)),
            {"tools": [go.CLOSED_TOOL]},
            _error("tools.0.eager_input_streaming: Extra inputs are not permitted"),
            ("tools", 0, "eager_input_streaming"),
            [True, ABSENT, ABSENT],
            id="go-messages-stream-unsupported-eager-input",
        ),
        pytest.param(
            paths.CHAT.streaming(paths.chat_sse),
            {},
            "Unsupported parameter: 'temperature'",
            ("temperature",),
            [0.7, ABSENT, ABSENT],
            id="chat-stream-parameter",
        ),
        pytest.param(
            # Of a combination the wire refuses, temperature stays and top_p goes.
            paths.CHAT,
            {"top_p": 0.9},
            "`temperature` and `top_p` cannot both be specified for this model.",
            ("top_p",),
            [0.9, ABSENT, ABSENT],
            id="chat-send-combination",
        ),
        pytest.param(
            paths.MESSAGES,
            {"temperature": 0.5, "thinking_effort": "none"},
            _error("temperature is not supported for this model"),
            ("temperature",),
            [0.5, ABSENT, ABSENT],
            id="messages-send-parameter",
        ),
        pytest.param(
            paths.MESSAGES.streaming(lambda: anthropic.sse_response(anthropic.sse())),
            {"temperature": 0.5, "thinking_effort": "none"},
            _error("temperature is not supported for this model"),
            ("temperature",),
            [0.5, ABSENT, ABSENT],
            id="messages-stream-parameter",
        ),
        pytest.param(
            # Anthropic's wording for Models that removed sampling (Claude Haiku 5.5).
            paths.MESSAGES,
            {"temperature": 0.5, "thinking_effort": "none"},
            _error("`temperature` is deprecated for this model."),
            ("temperature",),
            [0.5, ABSENT, ABSENT],
            id="messages-send-deprecated-parameter",
        ),
        pytest.param(
            paths.MESSAGES,
            {"thinking_effort": "none"},
            _error("thinking.type: 'disabled' is not supported for this model"),
            ("thinking",),
            [_THINKING_OFF, ABSENT, ABSENT],
            id="messages-send-off-switch",
        ),
        pytest.param(
            paths.PLATFORM,
            {"thinking_effort": "max"},
            {"error": {"message": "Invalid value for 'reasoning.effort': 'max'"}},
            ("reasoning", "effort"),
            ["max", "xhigh", "xhigh"],
            id="platform-send-effort",
        ),
        pytest.param(
            replace(paths.PLATFORM, model_id="gpt-5.5"),
            {"top_p": 0.9},
            {"error": {"message": "Unsupported parameter: 'top_p'"}},
            ("top_p",),
            [0.9, ABSENT, ABSENT],
            id="platform-send-parameter",
        ),
        pytest.param(
            paths.PLATFORM.streaming(lambda: paths.responses_sse()),
            {"thinking_effort": "max"},
            {"error": {"message": "Invalid value for 'reasoning.effort': 'max'"}},
            ("reasoning", "effort"),
            ["max", "xhigh", "xhigh"],
            id="platform-stream-effort",
        ),
        pytest.param(
            paths.CODEX,
            {"thinking_effort": "max"},
            {"error": {"message": "Invalid value for 'reasoning.effort': 'max'"}},
            ("reasoning", "effort"),
            ["max", "xhigh", "xhigh"],
            id="codex-sse-send-effort",
        ),
        pytest.param(
            paths.OPENROUTER,
            {"thinking_effort": "high"},
            "Invalid value for 'reasoning.effort': 'high'",
            ("reasoning", "effort"),
            ["high", "medium", "medium"],
            id="openrouter-responses-send-effort",
        ),
        pytest.param(
            paths.OPENROUTER.streaming(lambda: paths.responses_sse()),
            {"thinking_effort": "low"},
            "Invalid value for 'reasoning.effort': 'low'",
            ("reasoning", "effort"),
            ["low", "minimal", "minimal"],
            id="openrouter-responses-stream-effort",
        ),
        pytest.param(
            paths.COPILOT_RESPONSES,
            {"thinking_effort": "high"},
            _error("Invalid value for 'reasoning.effort': 'high'"),
            ("reasoning", "effort"),
            ["high", "medium", "medium"],
            id="copilot-responses-send-effort",
        ),
        pytest.param(
            paths.COPILOT_MESSAGES_STREAM,
            {"temperature": 0.4},
            _error("temperature is not supported for this model"),
            ("temperature",),
            [0.4, ABSENT, ABSENT],
            id="copilot-messages-stream-parameter",
        ),
        pytest.param(
            # The bundled Model entry sends temperature; the retry still drops it,
            # but the explicit entry outranks the learned fact for later requests.
            replace(paths.COPILOT_MESSAGES, model_id="claude-sonnet-4.6"),
            {"temperature": 0.4},
            _error("temperature is not supported for this model"),
            ("temperature",),
            [0.4, ABSENT, 0.4],
            id="model-entry-outranks-the-learned-parameter",
        ),
        pytest.param(
            paths.GO_RESPONSES.streaming(lambda: go.success_response("responses", streaming=True)),
            {"thinking_effort": "none"},
            "Invalid value for 'reasoning.effort': 'none'",
            ("reasoning",),
            [{"effort": "none", "summary": "auto"}, ABSENT, ABSENT],
            id="go-responses-stream-none-rung",
        ),
        pytest.param(
            paths.GO_MESSAGES,
            {"thinking_effort": "none"},
            "thinking type 'disabled' is not supported for minimax-m3",
            ("thinking",),
            [_THINKING_OFF, ABSENT, ABSENT],
            id="go-messages-send-off-switch",
        ),
        pytest.param(
            paths.ZEN_GEMINI,
            {"top_p": 0.9},
            "generationConfig.topP is not supported for this model",
            ("generationConfig", "topP"),
            [0.9, ABSENT, ABSENT],
            id="zen-gemini-send-parameter",
        ),
        pytest.param(
            paths.ZEN_GEMINI_STREAM,
            {"thinking_effort": "low"},
            "thinking_level 'low' is not supported for this model",
            ("generationConfig", "thinkingConfig", "thinkingLevel"),
            ["low", "minimal", "minimal"],
            id="zen-gemini-stream-effort",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 9000},
            "max_tokens is too large: 9000. This model supports at most 4000 completion tokens.",
            ("max_tokens",),
            [9000, 4000, 4000],
            id="chat-send-output-maximum",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 9000},
            "Invalid max_tokens value, the valid range of max_tokens is [1, 4000]",
            ("max_tokens",),
            [9000, 4000, 4000],
            id="chat-send-output-range",
        ),
        pytest.param(
            paths.MESSAGES,
            {"max_tokens": 9000, "thinking_effort": "none"},
            _error(
                "max_tokens: 9000 > 4000, which is the maximum allowed number of output "
                "tokens for claude-test"
            ),
            ("max_tokens",),
            [9000, 4000, 4000],
            id="messages-send-output-maximum",
        ),
        pytest.param(
            paths.CHAT.streaming(paths.chat_sse),
            {"max_tokens": 9000},
            "This model's maximum context length is 4096 tokens. However, you requested 9010 "
            "tokens (10 in the messages, 9000 in the completion).",
            ("max_tokens",),
            [9000, _WITHIN_4096, _WITHIN_4096],
            id="chat-stream-context-window",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 9000},
            "Requested token count exceeds the model's maximum context length of 4096 tokens.",
            ("max_tokens",),
            [9000, _WITHIN_4096, _WITHIN_4096],
            id="chat-send-sglang-context-window",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 9000},
            {
                "error": {
                    "code": 400,
                    "message": "the request exceeds the available context size, try increasing it",
                    "n_ctx": 4096,
                    "n_prompt_tokens": 9010,
                    "type": "exceed_context_size_error",
                }
            },
            ("max_tokens",),
            [9000, _WITHIN_4096, _WITHIN_4096],
            id="chat-send-llama-cpp-context-window",
        ),
        pytest.param(
            paths.MESSAGES,
            {"max_tokens": 9000, "thinking_effort": "none"},
            _error(
                "input length and `max_tokens` exceed context limit: 10 + 9000 > 4096, "
                "decrease input length or `max_tokens` and try again"
            ),
            ("max_tokens",),
            [9000, _WITHIN_4096, _WITHIN_4096],
            id="messages-send-context-window",
        ),
        pytest.param(
            # OpenRouter reports the limit of the endpoint it routed to as a
            # retryable error; the stated number is learned all the same.
            replace(
                paths.OPENROUTER,
                url=openrouter.CHAT_URL,
                model_id="meta-llama/llama-4-scout",
                success=lambda: httpx.Response(200, json=openrouter.CHAT_SUCCESS),
            ),
            {"max_tokens": 9000},
            {
                "error": {
                    "code": 400,
                    "message": "This endpoint's maximum context length is 4096 tokens. However, "
                    "you requested about 9010 tokens (10 of text input, 9000 in the output).",
                }
            },
            ("max_tokens",),
            [9000, _WITHIN_4096, _WITHIN_4096],
            id="openrouter-chat-send-context-window",
        ),
        pytest.param(
            paths.OPENROUTER,
            {"max_tokens": 9000},
            "max_tokens is too large: 9000. This model supports at most 4000 completion tokens.",
            ("max_output_tokens",),
            [9000, 4000, 4000],
            id="openrouter-responses-send-output-maximum",
        ),
        pytest.param(
            paths.OPENROUTER.streaming(lambda: paths.responses_sse()),
            {"max_tokens": 9000},
            "This model's maximum context length is 4096 tokens. However, you requested 9010 "
            "tokens (10 in the messages, 9000 in the completion).",
            ("max_output_tokens",),
            [9000, _WITHIN_4096, _WITHIN_4096],
            id="openrouter-responses-stream-context-window",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_rejection_is_learned_retried_and_remembered_for_later_requests(
    path: paths.RequestPath,
    kwargs: dict[str, Any],
    rejection: str | dict[str, Any],
    field: tuple[str | int, ...],
    expected: list[Any],
) -> None:
    adapter = path.adapter()
    # Like Chat, the caller owns retries: a retryable rejection reaches the learner at once.
    with respx.mock, caller_owns_retries():
        route = respx.post(path.url).mock(
            side_effect=[_rejection(400, rejection), path.success(), path.success()]
        )
        for _ in range(2):
            await paths.request(adapter, path, kwargs)

    assert [_sent(call.request, field) for call in route.calls] == expected
    # A window a rejection stated is the one the Provider reports; Chat's Context
    # capacity budgets against it too.
    stated_window = next((value.window for value in expected if isinstance(value, _Within)), None)
    assert adapter.reported_context_window(path.model_id) == stated_window


_GATEWAY_REJECTION = (
    "This endpoint's maximum context length is 200000 tokens. However, you requested "
    "about 230000 tokens (105000 of text input, 5000 of tool input, 120000 in the "
    "output). Please reduce the length of either one."
)


def _near_window_ceiling_adapter() -> Any:
    return compatible.make_adapter(
        model=compatible.catalog_model(context_window=200000, max_output_tokens=120000)
    )


@pytest.mark.parametrize(
    ("path", "rejections", "budget", "expected"),
    [
        pytest.param(
            replace(paths.CHAT, adapter=_near_window_ceiling_adapter),
            (_GATEWAY_REJECTION, "Unsupported parameter: 'temperature'"),
            RequestInput.measured(79000),
            [120000, 90000, 90000],
            id="parameter-repair-keeps-gateway-room",
        ),
        pytest.param(
            replace(paths.CHAT, adapter=_near_window_ceiling_adapter).streaming(paths.chat_sse),
            (_GATEWAY_REJECTION, "Unsupported parameter: 'stream_options'"),
            RequestInput.measured(79000),
            [120000, 90000, 90000],
            id="stream-shape-repair-keeps-gateway-room",
        ),
        pytest.param(
            replace(
                paths.MESSAGES,
                adapter=lambda: anthropic.make_adapter(
                    model=anthropic.claude_model(reasoning=False, max_output_tokens=32000)
                ),
            ),
            ("input length and `max_tokens` exceed context limit: 180000 + 21000 > 200000",),
            RequestInput.measured(179000),
            [21000, 20000],
            id="messages-sum",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_rejected_output_allowance_goes_out_again_within_the_stated_room(
    path: paths.RequestPath,
    rejections: tuple[str, ...],
    budget: RequestInput,
    expected: list[int],
) -> None:
    """A gateway checks ``input + output`` with its own count; measured input stays measured."""
    async with path.adapter() as adapter:
        with respx.mock, caller_owns_retries(), request_input_budget(path.model_id, budget):
            route = respx.post(path.url).mock(
                side_effect=[
                    *(_rejection(400, reason) for reason in rejections),
                    path.success(),
                    path.success(),
                ]
            )
            await paths.request(adapter, path, {})
            await paths.request(adapter, path, {})

    # The next independent request has its own input count and allowance.
    assert [_sent(call.request, ("max_tokens",)) for call in route.calls] == [
        *expected,
        expected[0],
    ]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.asyncio
async def test_thinking_prefix_repair_is_local_to_the_rejected_request(streaming: bool) -> None:
    path = replace(paths.MESSAGES, model_id="claude-sonnet-5-6")
    if streaming:
        path = path.streaming(
            lambda: anthropic.sse_response(
                anthropic.sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
            )
        )
    rejection = _error("messages.1.content.0: The block is bound to a different conversation.")
    messages = anthropic.CANONICAL_MESSAGES_WITH_TOOL_LOOP
    kwargs = {"thinking_effort": "high", "tools": anthropic.SAMPLE_TOOLS}
    async with path.adapter() as adapter:
        with respx.mock, caller_owns_retries():
            route = respx.post(path.url).mock(
                side_effect=[_rejection(400, rejection), path.success(), path.success()]
            )
            await paths.request(adapter, path, kwargs, messages)
            await paths.request(adapter, path, kwargs, messages)

    first, retry, later = [request_json(call.request) for call in route.calls]
    assert first == later
    assert first["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert first["messages"][1]["content"][0] == anthropic.THINKING_BLOCK
    assert retry == {
        **first,
        "thinking": {
            **first["thinking"],
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        },
    }
    assert set(route.calls[1].request.headers["anthropic-beta"].split(",")) == {
        "mid-conversation-output-config-2026-07-01",
        "thinking-binding-controls-2026-08-01",
    }


@pytest.mark.asyncio
async def test_a_stated_window_without_a_count_halves_a_kept_output_allowance() -> None:
    path = replace(paths.CHAT, adapter=_near_window_ceiling_adapter)
    adapter = path.adapter()
    with respx.mock, caller_owns_retries():
        route = respx.post(path.url).mock(
            side_effect=[
                _rejection(400, "This model's maximum context length is 200000 tokens."),
                path.success(),
            ]
        )
        await paths.request(adapter, path, {})

    assert [_sent(call.request, ("max_tokens",)) for call in route.calls] == [120000, 60000]


@pytest.mark.parametrize(
    ("path", "kwargs", "status", "body", "error_type", "attempts"),
    [
        pytest.param(
            paths.CHAT,
            {},
            401,
            "Unsupported parameter: 'temperature'",
            ProviderAuthError,
            1,
            id="auth",
        ),
        pytest.param(
            paths.CHAT,
            {},
            503,
            "Unsupported parameter: 'temperature'",
            ProviderError,
            4,
            id="retryable",
        ),
        pytest.param(
            paths.OPENROUTER,
            {"thinking_effort": "high"},
            400,
            {"error": {"code": 400, "message": "Invalid value for 'reasoning.effort': 'high'"}},
            ProviderError,
            4,
            id="lenient-retryable",
        ),
        pytest.param(
            paths.CHAT,
            {},
            400,
            "Unsupported parameter: 'top_k'",
            ProviderError,
            1,
            id="parameter-not-sent",
        ),
        pytest.param(
            paths.CHAT,
            {},
            400,
            "temperature must be at most 1.0",
            ProviderError,
            1,
            id="no-rejection-marker",
        ),
        pytest.param(
            paths.CHAT,
            {"thinking_effort": "high"},
            400,
            "invalid value for 'reasoning_effort'",
            ProviderError,
            1,
            id="effort-value-not-named",
        ),
        pytest.param(
            replace(paths.MESSAGES, model_id="claude-opus-5-6"),
            {
                "thinking": {
                    "type": "adaptive",
                    "block_binding": {"prefix_mismatch_behavior": "error"},
                }
            },
            400,
            _error("The block is bound to a different conversation."),
            ProviderError,
            1,
            id="explicit-binding-policy",
        ),
        pytest.param(
            paths.MESSAGES,
            {"thinking_effort": "none"},
            400,
            _error("thinking is not supported for this model"),
            ProviderError,
            1,
            id="off-value-not-named",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 3000},
            400,
            "max_tokens is too large: 3000. This model supports at most 4000 completion tokens.",
            ProviderError,
            1,
            id="output-maximum-not-exceeded",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 9000},
            400,
            "Your input exceeds the context window of this model. Please adjust your input "
            "and try again.",
            ProviderContextOverflowError,
            1,
            id="context-window-not-stated",
        ),
        pytest.param(
            paths.CHAT,
            {"max_tokens": 100},
            400,
            "This model's maximum context length is 4096 tokens. However, you requested "
            "5000 tokens (4900 in the messages, 100 in the completion).",
            ProviderContextOverflowError,
            1,
            id="counted-input-alone-beyond-the-window",
        ),
        pytest.param(
            paths.CHAT,
            {},
            400,
            "a request may include at most 2 images",
            ProviderError,
            1,
            id="image-limit-without-images",
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_unattributable_rejection_passes_through_unchanged_and_teaches_nothing(
    path: paths.RequestPath,
    kwargs: dict[str, Any],
    status: int,
    body: str | dict[str, Any],
    error_type: type[ProviderError],
    attempts: int,
) -> None:
    adapter = path.adapter()
    with respx.mock:
        route = respx.post(path.url).mock(
            side_effect=[*(_rejection(status, body) for _ in range(attempts)), path.success()]
        )
        with pytest.raises(ProviderError) as caught:
            await paths.request(adapter, path, kwargs)
        assert route.call_count == attempts
        await paths.request(adapter, path, kwargs)

    assert type(caught.value) is error_type
    detail = body if isinstance(body, str) else body["error"]["message"]
    assert detail in str(caught.value)
    first, *_, later = route.calls
    assert json.loads(later.request.content) == json.loads(first.request.content)


def _gemini_reply(*, thought_index: int, collapsed: bool = False) -> dict[str, Any]:
    def parts(index: int) -> Any:
        part = {"text": "Checking.", "thought": index == thought_index}
        return part if collapsed else [part]

    return {
        "candidates": [
            {
                "index": index,
                "content": {"parts": parts(index)},
                "finishReason": "STOP",
            }
            for index in (1, 0)
        ]
    }


_REASONING_ITEM = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Checking."}],
    "encrypted_content": "opaque",
}


@pytest.mark.parametrize(
    ("path", "reply", "returned"),
    [
        pytest.param(
            paths.CHAT,
            lambda: httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "ok",
                                "reasoning_content": "Checking.",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                },
            ),
            True,
            id="chat-send",
        ),
        pytest.param(
            paths.CHAT,
            lambda: httpx.Response(200, json=compatible.SUCCESS_RESPONSE),
            False,
            id="chat-send-without-reasoning",
        ),
        pytest.param(
            paths.CHAT.streaming(paths.chat_sse),
            lambda: paths.chat_sse({"choices": [{"delta": {"reasoning_content": "Checking."}}]}),
            True,
            id="chat-stream",
        ),
        pytest.param(
            paths.MESSAGES,
            lambda: httpx.Response(
                200,
                json={
                    **anthropic.SUCCESS_RESPONSE,
                    "content": [anthropic.THINKING_BLOCK, {"type": "text", "text": "ok"}],
                },
            ),
            True,
            id="messages-send",
        ),
        pytest.param(
            paths.PLATFORM,
            lambda: httpx.Response(
                200, json={**openai.COMPLETED_RESPONSE, "output": [_REASONING_ITEM]}
            ),
            True,
            id="responses-send",
        ),
        pytest.param(
            paths.PLATFORM.streaming(lambda: paths.responses_sse()),
            lambda: paths.responses_sse(),
            False,
            id="responses-stream-without-reasoning",
        ),
        pytest.param(
            paths.ZEN_GEMINI,
            lambda: httpx.Response(200, json=_gemini_reply(thought_index=0)),
            True,
            id="gemini-send",
        ),
        pytest.param(
            paths.ZEN_GEMINI,
            lambda: httpx.Response(200, json=_gemini_reply(thought_index=0, collapsed=True)),
            True,
            id="gemini-single-part",
        ),
        pytest.param(
            paths.ZEN_GEMINI,
            lambda: httpx.Response(200, json=_gemini_reply(thought_index=1)),
            False,
            id="gemini-secondary-thought",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_reply_with_reasoning_records_that_the_model_returned_reasoning(
    path: paths.RequestPath, reply: Callable[[], httpx.Response], returned: bool
) -> None:
    adapter = path.adapter()
    with respx.mock:
        respx.post(path.url).mock(return_value=reply())
        await paths.request(adapter, path, {})

    wire = adapter.wire
    facts = wire.observations.facts_for(wire.provider_id, wire.connection_id, path.model_id)
    assert facts.reasoning_returned is returned


_OFF_RUNG_CHAT = replace(
    paths.CHAT,
    adapter=lambda: compatible.make_adapter(
        model=compatible.catalog_model(levels=("none", "low", "high"))
    ),
).streaming(paths.chat_sse)


@pytest.mark.parametrize(
    ("effort", "chunk", "ignored"),
    [
        pytest.param(
            "none",
            {"choices": [{"delta": {"reasoning_content": "Checking."}}]},
            True,
            id="reasoning-field",
        ),
        pytest.param(
            "none",
            {"choices": [{"delta": {"content": "Checking.</think>"}}]},
            True,
            id="inline-after-template-opened-block",
        ),
        pytest.param(
            "none",
            {"choices": [{"delta": {"content": "Wrap it in <think>tags</think>."}}]},
            False,
            id="tag-literal-in-answer",
        ),
        pytest.param(
            "none",
            {"choices": [{"delta": {"content": "The delimiter is `</think>`."}}]},
            False,
            id="closing-tag-in-code-example",
        ),
        pytest.param(
            "none", {"choices": [{"delta": {"content": "Plain."}}]}, False, id="no-reasoning"
        ),
        pytest.param(
            "low",
            {"choices": [{"delta": {"reasoning_content": "Checking."}}]},
            False,
            id="reasoning-requested",
        ),
    ],
)
@pytest.mark.asyncio
async def test_reasoning_despite_off_teaches_effort_none_to_send_the_lowest_level(
    effort: str, chunk: dict[str, Any], ignored: bool
) -> None:
    adapter = _OFF_RUNG_CHAT.adapter()
    with respx.mock:
        route = respx.post(_OFF_RUNG_CHAT.url).mock(
            side_effect=[paths.chat_sse(chunk), paths.chat_sse()]
        )
        for _ in range(2):
            await paths.request(adapter, _OFF_RUNG_CHAT, {"thinking_effort": effort})

    wire = adapter.wire
    facts = wire.observations.facts_for(wire.provider_id, wire.connection_id, paths.CHAT.model_id)
    assert facts.off_ignored is ignored
    assert [_sent(call.request, ("reasoning_effort",)) for call in route.calls] == [
        effort,
        "low" if ignored else effort,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail", "streams", "status"),
    [
        ("This model does not support streaming.", [True, False, False], 400),
        ("Streaming is not supported", [True, False, False], 400),
        ("Your organization must be verified to stream this model.", [True, False, False], 403),
        ("Streaming is not supported for audio responses.", [True, False, True], 400),
    ],
)
async def test_stream_fallback_only_remembers_unconditional_refusals(detail, streams, status):
    from core.chat.streaming import stream_model_response

    adapter = paths.CHAT.adapter()
    results = [
        _rejection(
            status,
            detail if detail == "Streaming is not supported" or status == 403 else _error(detail),
        ),
        paths.CHAT.success(),
        paths.chat_sse() if streams[-1] else paths.CHAT.success(),
    ]
    with respx.mock:
        route = respx.post(paths.CHAT.url).mock(side_effect=results)
        for _ in range(2):
            response = await stream_model_response(
                adapter, paths.HELLO, model_id=paths.CHAT.model_id
            )
            assert response["content"]
        assert [
            bool(json.loads(call.request.content).get("stream")) for call in route.calls
        ] == streams
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "carrier", "exact", "capped"),
    [
        (paths.CHAT, ("messages", 0, "content", 0, "image_url", "url"), False, False),
        (paths.PLATFORM, ("input", 0, "content", 0, "image_url"), False, False),
        (paths.ZEN_GEMINI, ("contents", 0, "parts", 0, "inlineData", "data"), False, False),
        (paths.MESSAGES, ("messages", 0, "content", 0, "source", "data"), False, False),
        (paths.CHAT, ("messages", 0, "content", 0, "image_url", "url"), True, False),
        (paths.PLATFORM, ("input", 0, "content", 0, "image_url"), True, False),
        (paths.CHAT, ("messages", 0, "content", 0, "image_url", "url"), True, True),
    ],
    ids=[
        "chat",
        "responses",
        "gemini",
        "messages",
        "exact-chat",
        "exact-responses",
        "exact-provider-cap",
    ],
)
async def test_webp_rejection_keeps_the_image_policy(monkeypatch, path, carrier, exact, capped):
    import base64
    import io
    import random

    from PIL import Image

    from core.attachments import images

    # The submitted WebP fits. Re-encoding its pixels as PNG would exceed the cap.
    image = Image.frombytes("RGB", (64, 64), random.Random(4).randbytes(64 * 64 * 3))
    if exact:
        # A small palette compresses better as lossless WebP than PNG.
        image = image.point(lambda value: value // 32 * 32)
    source = io.BytesIO()
    image.save(source, format="WEBP", quality=85, lossless=exact)
    # PNG compression varies by platform. Place both limits at the smaller
    # WebP size so the exact conversion crosses them on every build.
    limit = len(source.getvalue()) if exact else 8000
    provider_cap = limit if capped else None
    assert len(source.getvalue()) <= limit
    monkeypatch.setattr(images, "_CHAT_MAX_BYTES", limit)
    data = images.encode_image_data(source.getvalue(), exact, provider_cap)
    block = {"type": "media", "media_type": "image/webp", "base64": data}
    sibling = {"type": "text", "text": "test-owned-path"}
    messages = [{"role": "user", "content": [block, sibling]}]
    async with path.adapter() as adapter, respx.mock:
        route = respx.post(path.url).mock(
            side_effect=[
                _rejection(415, _error("Unsupported image format: image/webp")),
                path.success(),
            ]
        )
        if provider_cap:
            with pytest.raises(ProviderRequestTooLargeError) as failure:
                await paths.request(adapter, path, {}, messages)
            assert failure.value.image_digest == images.image_payload_digest("image/webp", data)
            assert route.call_count == 1
            return
        await paths.request(adapter, path, {}, messages)
        url = _sent(route.calls[-1].request, carrier)
        sent = base64.b64decode(url.split(",", 1)[-1])
        parts = _sent(route.calls[-1].request, carrier[:3])
        assert parts[-1]["text"] == sibling["text"]
        if exact:
            assert len(parts) == 2
            assert url.startswith("data:image/png;base64,") and len(sent) > limit
            with Image.open(io.BytesIO(sent)) as copy:
                assert copy.size == image.size and copy.tobytes() == image.tobytes()
        else:
            if path in (paths.CHAT, paths.PLATFORM):
                assert url.startswith("data:image/jpeg;base64,")
            with Image.open(io.BytesIO(sent)) as copy:
                assert copy.format == "JPEG" and len(sent) <= limit
            assert len(parts) == 3 and "image/jpeg" in parts[1]["text"]
            assert parts[1].get("type") == (
                None
                if path is paths.ZEN_GEMINI
                else "input_text"
                if path is paths.PLATFORM
                else "text"
            )
        assert block["base64"] == data
        assert messages[0]["content"] == [block, sibling]


@pytest.mark.asyncio
async def test_learned_image_format_preserves_pixels_animation_and_source_messages():
    import base64
    import io

    from PIL import Image

    path = paths.CHAT
    adapter = path.adapter()

    def gif(*colors):
        frames = [Image.new("RGBA", (3, 4), color) for color in colors]
        dest = io.BytesIO()
        frames[0].save(dest, format="GIF", save_all=True, append_images=frames[1:])
        return base64.b64encode(dest.getvalue()).decode()

    still = gif("red")
    animated = gif("black", "white")

    def messages(data):
        return [
            {
                "role": "user",
                "content": [{"type": "media", "media_type": "image/gif", "base64": data}],
            }
        ]

    refusal = _error("Unsupported image format: image/gif")
    original = messages(still)
    mixed = [*original, {"role": "assistant", "content": "ok"}, *messages(animated)]
    with respx.mock:
        route = respx.post(path.url).mock(
            side_effect=[
                _rejection(415, refusal),
                _rejection(415, refusal),
                path.success(),
                path.success(),
                path.success(),
                _rejection(415, refusal),
            ]
        )
        # No retry can satisfy the format rejection while the animation remains.
        with pytest.raises(ProviderError):
            await paths.request(adapter, path, {}, mixed)
        assert route.call_count == 1
        for _ in range(2):
            await paths.request(adapter, path, {}, original)
        await paths.request(adapter, path, {}, mixed)
        with pytest.raises(ProviderError):
            await paths.request(adapter, path, {}, messages(animated))
        assert original == messages(still)

        def url(call, index=0):
            return _sent(call.request, ("messages", index, "content", 0, "image_url", "url"))

        assert url(route.calls[1]) == "data:image/gif;base64," + still
        png = url(route.calls[2])
        assert png.startswith("data:image/png;base64,")
        assert png == url(route.calls[3]) == url(route.calls[4])
        with Image.open(io.BytesIO(base64.b64decode(png.split(",", 1)[1]))) as result:
            assert result.size == (3, 4) and result.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
        assert url(route.calls[4], 2) == url(route.calls[5]) == "data:image/gif;base64," + animated
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "tool_result", "carrier", "status", "rejection"),
    [
        pytest.param(
            paths.CHAT.streaming(paths.chat_sse),
            False,
            ("messages", 0, "content", 0, "image_url", "url"),
            400,
            "Unsupported input image",
            id="chat-generic-image-rejection",
        ),
        pytest.param(
            paths.RequestPath(
                ollama.cloud_adapter, ollama.CLOUD_CHAT_URL, "vision-cloud", paths.chat_sse, True
            ),
            False,
            ("messages", 0, "content", 0, "image_url", "url"),
            400,
            "invalid image input (ref: cb96fb04-5ead-42b8-ad48-6ac91b175412)",
            id="ollama-cloud-invalid-image-input",
        ),
        pytest.param(
            paths.PLATFORM,
            True,
            ("input", 1, "output", 1, "image_url"),
            415,
            'Unsupported image format: "image/webp"',
            id="responses-tool-image",
        ),
        pytest.param(
            paths.ZEN_GEMINI,
            False,
            ("contents", 0, "parts", 0, "inlineData"),
            415,
            "Unsupported image format: image/webp",
            id="gemini-inline-image",
        ),
    ],
)
async def test_lossless_webp_wire_retry_replays_the_png_without_changing_retirement(
    path: paths.RequestPath,
    tool_result: bool,
    carrier: tuple[str | int, ...],
    status: int,
    rejection: str,
) -> None:
    import base64
    import io

    from PIL import Image

    from core.chat.wire_shaping import RequestImageBudget
    from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD

    source = io.BytesIO()
    Image.new("RGB", (96, 48), "blue").save(source, format="PNG", compress_level=0)
    png = base64.b64encode(source.getvalue()).decode("ascii")
    media = [{"type": "media", "media_type": "image/png", "base64": png}]
    if tool_result:
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "read-image", "name": "read", "arguments": {}}],
            },
            {
                "role": "tool",
                "id": "tool-message",
                "tool_call_id": "read-image",
                "content": "image",
                TOOL_RESULT_CONTENT_BLOCKS_FIELD: media,
            },
        ]
    else:
        messages = [{"role": "user", "id": "user-message", "content": media}]
    original = json.dumps(messages)
    old_budget = RequestImageBudget()
    old_budget.record_delivered(messages)
    old_budget.shrink(messages, max_bytes=1)
    pins = json.dumps([old_budget.take_unsaved_pin(), old_budget.take_unsaved_delivery_pin()])
    adapter = path.adapter()
    with respx.mock, caller_owns_retries():
        route = respx.post(path.url).mock(
            side_effect=[
                _rejection(status, _error(rejection)),
                path.success(),
                path.success(),
            ]
        )
        for _ in range(2):
            await paths.request(adapter, path, {}, messages)
        first, retry, later = [_sent(call.request, carrier) for call in route.calls]

    if isinstance(first, dict):
        assert first["mimeType"] == "image/webp"
        webp = first["data"]
        assert retry == later == {"mimeType": "image/png", "data": png}
    else:
        assert first.startswith("data:image/webp;base64,")
        webp = first.split(",", 1)[1]
        assert retry == later == "data:image/png;base64," + png
    assert len(webp) < len(png)
    with (
        Image.open(io.BytesIO(base64.b64decode(webp))) as actual,
        Image.open(source) as expected,
    ):
        assert actual.size == expected.size and actual.tobytes() == expected.tobytes()
    assert json.dumps(messages) == original
    restored = RequestImageBudget()
    restored.restore(*json.loads(pins))
    result = restored.project(json.loads(original))
    retired = result[1][TOOL_RESULT_CONTENT_BLOCKS_FIELD] if tool_result else result[0]["content"]
    assert retired[0]["type"] == "text"
    await adapter.aclose()


@pytest.mark.parametrize(
    "path",
    [
        pytest.param(paths.PLATFORM, id="responses"),
        pytest.param(replace(paths.OLLAMA, model_id="vision-cloud"), id="ollama-proxy"),
    ],
)
@pytest.mark.asyncio
async def test_large_read_uses_webp_only_on_the_wire_and_can_retry_its_original(
    path: paths.RequestPath,
) -> None:
    import base64
    import io
    import random

    from PIL import Image, PngImagePlugin

    from core.chat.wire_shaping import RequestImageBudget
    from core.providers._wire_compatibility import inline_image_sizes
    from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD, request_body_recovery

    size = (640, 560)
    raw = random.Random(42).randbytes(size[0] * size[1] * 3)
    with io.BytesIO() as stream:
        metadata = PngImagePlugin.PngInfo()
        metadata.add(b"sRGB", bytes([0]))
        metadata.add(b"gAMA", (45455).to_bytes(4, "big"))
        Image.frombytes("RGB", size, raw).save(stream, "PNG", pnginfo=metadata, dpi=(96, 96))
        png = base64.b64encode(stream.getvalue()).decode("ascii")
    block = {"type": "media", "media_type": "image/png", "base64": png}
    budget = RequestImageBudget()
    messages = budget.project(
        [
            {"role": "user", "id": "upload", "content": [block]},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "t", "name": "read", "arguments": {"path": "view.png"}}],
            },
            {
                "role": "tool",
                "id": "reading",
                "tool_call_id": "t",
                "content": "image",
                TOOL_RESULT_CONTENT_BLOCKS_FIELD: [block],
            },
        ]
    )
    assert messages[2][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0] == block
    refusal = (
        _error("invalid image input")
        if path is paths.PLATFORM
        else {"error": "invalid image input"}
    )
    with respx.mock, caller_owns_retries():
        route = respx.post(path.url).mock(
            side_effect=[
                path.success(),
                _rejection(400, refusal),
                path.success(),
                path.success(),
            ]
        )
        async with path.adapter() as adapter:
            await paths.request(adapter, path, {}, budget.project(messages))
            upload = adapter.image_upload_check(path.model_id, 32 * 1024**2, lambda *_: None)
            assert upload is not None
            with request_body_recovery(path.model_id, None, upload=upload):
                for _ in range(2):
                    await paths.request(adapter, path, {}, budget.project(messages))
        standalone, first, retry, learned = [request_json(call.request) for call in route.calls]
    if path is paths.PLATFORM:
        protocol = "responses"
        parts = first["input"][-1]["output"]
        webp = parts[1]["image_url"].split(",", 1)[1]
        assert parts[2]["type"] == "input_text"
        assert retry["input"][-1]["output"][1]["image_url"] == "data:image/png;base64," + png
    else:
        protocol = "ollama_chat"
        image = first["messages"][-1]
        [webp] = image["images"]
        assert image["content"] != retry["messages"][-1]["content"]
        assert retry["messages"][-1]["images"] == [png]
    assert standalone == retry == learned
    assert inline_image_sizes(first, protocol) == (len(png), len(webp))
    assert inline_image_sizes(retry, protocol) == (len(png), len(png))
    with Image.open(io.BytesIO(base64.b64decode(webp))) as decoded:
        assert decoded.format == "WEBP" and decoded.size == size
        assert decoded.tobytes() != raw
    assert len(webp) <= len(png) * 0.8


@pytest.mark.asyncio
async def test_gateway_413_measures_the_uploaded_body_and_only_preflights_recoverable_requests():
    from core.providers.adapter import request_body_recovery
    from core.providers.errors import ProviderRequestTooLargeError

    path = paths.CHAT
    adapter = path.adapter()
    messages = [
        {
            "role": "user",
            "content": [{"type": "media", "media_type": "image/png", "base64": "aW1hZ2U="}],
        }
    ]
    with respx.mock:
        route = respx.post(path.url).mock(
            side_effect=[_rejection(413, "size exceeded"), path.success()]
        )
        with pytest.raises(ProviderRequestTooLargeError) as failure:
            await paths.request(adapter, path, {}, messages)
        size = len(route.calls[0].request.content)
        assert failure.value.size_bytes == size and failure.value.max_bytes is None
        with (
            request_body_recovery(path.model_id, size - 1),
            pytest.raises(ProviderRequestTooLargeError),
        ):
            await paths.request(adapter, path, {}, messages)
        assert route.call_count == 1
        await paths.request(adapter, path, {}, messages)
        assert route.call_count == 2
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sign", "repaired"),
    [("heartbeat", False), ("heartbeat", True), ("model_progress", True)],
)
async def test_early_signs_keep_wire_recovery_open_and_cannot_confirm_a_repaired_shape(
    sign, repaired
):
    thinking = {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "thinking", "thinking": ""},
    }
    if sign == "heartbeat":
        path, field, options = paths.CHAT.streaming(paths.chat_sse), "stream_options", {}
        wire, preamble = compatible, ": ping\n\n"
        success = path.success
    else:
        path, field, options = paths.MESSAGES, "temperature", {"temperature": 0.5}
        wire, preamble = anthropic, anthropic.sse(thinking, stop=False)

        def success():
            thought = {"type": "thinking_delta", "thinking": "Plan"}
            return anthropic.sse_response(
                anthropic.sse(
                    thinking,
                    {"type": "content_block_delta", "index": 0, "delta": thought},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                )
            )

    adapter = path.adapter()
    rejection = _error(f"Unsupported parameter: '{field}'")

    def preamble_error(body):
        return httpx.Response(200, text=preamble + wire.sse({"type": "error", **body}))

    with respx.mock:
        route = respx.post(path.url).mock(
            side_effect=[
                preamble_error(rejection),
                success() if repaired else preamble_error(_error("some other error")),
                success(),
            ]
        )
        stream = adapter.stream(paths.HELLO, model_id=path.model_id, **options)
        assert (await anext(stream))["type"] == sign
        if repaired:
            assert any(delta["type"] == "finish" for delta in [event async for event in stream])
        else:
            with pytest.raises(ProviderError, match="some other error"):
                _ = [event async for event in stream]
        _ = [
            event async for event in adapter.stream(paths.HELLO, model_id=path.model_id, **options)
        ]
        assert [(field in json.loads(call.request.content)) for call in route.calls] == [
            True,
            False,
            not repaired,
        ]
    await adapter.aclose()
