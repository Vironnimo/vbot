"""Tests for image codex provider."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
import respx

from core.model_tasks.image_providers import (
    _OPENAI_CODEX_IMAGE_CARRIER_MODEL,
    _OPENAI_CODEX_IMAGE_INSTRUCTIONS,
    ProviderImageClient,
)
from core.model_tasks.image_types import ImageInput
from core.model_tasks.model_tasks import parse_task_model_target_id
from core.model_tasks.task_execution import TaskUsage
from core.providers.errors import (
    ProviderAuthError,
    ProviderContentRefusedError,
    ProviderError,
    ProviderOutcomeUnknownError,
)
from core.providers.openai import CODEX_EXTRA_HEADERS, CODEX_RESPONSES_MODE
from core.providers.openai_subscription_auth import OPENAI_AUTH_CLAIM
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.usage import UsageRecorder
from tests.core.model_tasks.image_providers_test_support import JPEG, PNG, WEBP
from tests.core.usage.usage_test_support import read_ledger

OPENAI_CODEX_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"


def _openai_subscription_access_token(account_id: str = "account-123") -> str:
    """Build a minimal unsigned JWT with the ChatGPT account claim."""

    header = _base64url_json({"alg": "none"})
    payload = _base64url_json({OPENAI_AUTH_CLAIM: {"chatgpt_account_id": account_id}})
    return f"{header}.{payload}."


def _base64url_json(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sse_event(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _openai_codex_image_sse(
    image_bytes: bytes = PNG,
    *,
    output_format: str = "png",
    terminal: str = "completed",
    reason: str | None = None,
) -> str:
    result = base64.b64encode(image_bytes).decode("ascii")
    return (
        _sse_event({"type": "response.created", "response": {"id": "resp-1"}})
        + _sse_event(
            {
                "type": "response.image_generation_call.partial_image",
                "partial_image_b64": base64.b64encode(b"preview").decode("ascii"),
            }
        )
        + _sse_event(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "image_generation_call",
                    "status": "completed",
                    "result": result,
                    "output_format": output_format,
                    "quality": "medium",
                    "size": "1536x1024",
                    "background": "opaque",
                    "revised_prompt": "a revised image prompt",
                },
            }
        )
        + f"event: response.{terminal}\n"
        + _sse_event(
            {
                "response": {
                    "status": terminal,
                    "incomplete_details": {"reason": reason} if reason else None,
                    "tool_usage": {
                        "image_gen": {
                            "input_tokens": 12,
                            "output_tokens": 456,
                            "image_tokens": 450,
                            "total_tokens": 468,
                        }
                    },
                    "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                },
            }
        )
    )


def _openai_subscription_image_client(
    model_id: str,
    *,
    credential: str | None = None,
    usage_observer: TaskUsage | None = None,
) -> ProviderImageClient:
    """Build a ProviderImageClient wired to the OpenAI subscription endpoint."""

    provider = ProviderConfig(
        id="openai",
        name="OpenAI",
        adapter="openai",
        base_url="https://api.openai.com/v1",
        connections=[],
    )
    connection = ConnectionConfig(
        id="subscription",
        type="oauth",
        label="ChatGPT Plus/Pro",
        auth=AuthConfig(
            header="Authorization",
            prefix="Bearer ",
            credential_key="",
        ),
        base_url="https://chatgpt.com/backend-api",
        mode=CODEX_RESPONSES_MODE,
    )
    return ProviderImageClient(
        provider=provider,
        connection=connection,
        credential=credential or _openai_subscription_access_token(),
        model_id=model_id,
        usage_observer=usage_observer,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("valid_image", "terminal", "reason", "issue"),
    [
        (True, "completed", None, None),
        (False, "completed", None, None),
        (True, "failed", None, "failed"),
        (True, "incomplete", "unknown", "incomplete"),
        (True, "incomplete", "content_filter", "refused"),
        (True, "incomplete", "content_policy_violation", "refused"),
    ],
)
@respx.mock
async def test_subscription_image_records_independent_carrier_even_for_unusable_image(
    recorder: UsageRecorder,
    valid_image: bool,
    terminal: str,
    reason: str | None,
    issue: str | None,
) -> None:
    target = parse_task_model_target_id("openai/chatgpt-images::subscription")
    client = _openai_subscription_image_client(
        "chatgpt-images",
        usage_observer=TaskUsage(recorder, "image_generation", target),
    )
    body = _openai_codex_image_sse(terminal=terminal, reason=reason)
    if not valid_image:
        body = body.replace(base64.b64encode(PNG).decode("ascii"), "invalid-base64")
    route = respx.post(OPENAI_CODEX_RESPONSES_URL).respond(200, content=body.encode())
    if valid_image:
        result = await client.generate("image", options={})
        assert result.images[0].data == PNG
        assert result.carrier_issue == issue
    else:
        with pytest.raises(ProviderError):
            await client.generate("image", options={})
    assert route.call_count == 1
    _, records = read_ledger(recorder)
    by_model = {record.model: record for record in records}
    assert len(records) == 2
    image_usage = by_model["openai/chatgpt-images"]
    carrier_usage = by_model[f"openai/{_OPENAI_CODEX_IMAGE_CARRIER_MODEL}"]
    assert (image_usage.usage["input_tokens"], image_usage.usage["output_tokens"]) == (12, 456)
    assert image_usage.status == ("completed" if valid_image else "failed")
    assert (carrier_usage.usage["input_tokens"], carrier_usage.usage["output_tokens"]) == (3, 1)
    assert carrier_usage.status == ("completed" if terminal == "completed" else "failed")
    if issue == "refused":
        assert carrier_usage.failure_class == "refused"
    assert all(record.kind == "image_generation" for record in records)


def _data_url(image: ImageInput) -> str:
    return f"data:{image.media_type};base64,{base64.b64encode(image.data).decode('ascii')}"


_RED = {
    "id": "red",
    "type": "image_generation_call",
    "status": "completed",
    "result": base64.b64encode(PNG).decode(),
    "output_format": "png",
    "revised_prompt": "red \ufeffhorse",
}
_BLUE = {
    "id": "blue",
    "type": "image_generation_call",
    "status": "completed",
    "result": base64.b64encode(WEBP).decode(),
    "output_format": "webp",
    "revised_prompt": "blue horse",
}


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("framing", ["lf", "bom-crlf", "named"])
@pytest.mark.parametrize(
    ("streamed", "output", "failed_index"),
    [
        pytest.param([], [_RED, _BLUE], None, id="final"),
        pytest.param([{**_RED, "result": "invalid base64!"}, _BLUE], [], 0, id="items"),
        pytest.param(
            [_BLUE, _RED],
            [{**_RED, "result": None}, {**_BLUE, "result": "invalid base64!"}],
            1,
            id="final-order-and-results",
        ),
        pytest.param(
            [{"type": "reasoning"}, {**_RED, "id": None}, _BLUE],
            [
                {"type": "reasoning"},
                {"type": "image_generation_call", "id": "red"},
                {"type": "image_generation_call", "result": _BLUE["result"]},
            ],
            None,
            id="missing-id-and-metadata",
        ),
        pytest.param(
            [_RED, _BLUE],
            [{"type": "image_generation_call", "id": "red", "status": "failed"}, _BLUE],
            0,
            id="final-failure",
        ),
        pytest.param([_RED], [_BLUE], None, id="distinct-ids-at-same-index"),
    ],
)
async def test_subscription_image_preserves_each_returned_entry(
    streamed: list[dict[str, Any]],
    output: list[dict[str, Any]],
    failed_index: int | None,
    framing: str,
) -> None:
    body = ""
    for index, item in enumerate(streamed):
        if framing == "named" and index == 0:
            body += "event: response.output_item.done\n" + _sse_event({"item": item})
        else:
            # An explicit JSON type wins over a conflicting SSE event name.
            body += "event: ignored\n" + _sse_event(
                {"type": "response.output_item.done", "item": item}
            )
    if output:
        if framing == "named":
            body += "event: response.completed\n" + _sse_event({"response": {"output": output}})
        else:
            body += _sse_event({"type": "response.completed", "response": {"output": output}})
    if framing == "bom-crlf":
        body = "\ufeff" + body.replace("\n", "\r\n")
    route = respx.post(OPENAI_CODEX_RESPONSES_URL).mock(
        return_value=httpx.Response(
            200,
            text=body,
            headers={"content-type": "text/event-stream"},
        )
    )

    result = await _openai_subscription_image_client("chatgpt-images").generate(
        "horses", options={"output_format": "jpeg"}
    )

    assert route.call_count == 1
    assert result.carrier_issue == (None if output else "incomplete")
    expected = [index for index in range(2) if index != failed_index]
    assert [image.index for image in result.images] == expected
    assert [failure.index for failure in result.failures] == (
        [] if failed_index is None else [failed_index]
    )
    for image in result.images:
        assert image.data == (PNG, WEBP)[image.index]
        assert image.media_type == ("image/png", "image/webp")[image.index]
        assert image.revised_prompt == (_RED, _BLUE)[image.index]["revised_prompt"]


_SOURCES = (
    ImageInput(filename="square.jpg", media_type="image/jpeg", data=b"source-one"),
    ImageInput(filename="style.png", media_type="image/png", data=b"source-two"),
)


@pytest.mark.parametrize(
    ("options", "input_images", "tool", "text", "media_type"),
    [
        # Size, quality and background also reach the carrier as prompt text.
        pytest.param(
            {
                "size": "1024x1536",
                "quality": "low",
                "background": "opaque",
                "moderation": "low",
                "output_format": "webp",
                "output_compression": 50,
            },
            (),
            {
                "output_format": "webp",
                "output_compression": 50,
                "moderation": "low",
                "background": "opaque",
                "size": "1024x1536",
                "quality": "low",
            },
            "Use the image_generation tool to render "
            "(size 1024x1536, quality low, background opaque): a cat",
            "image/jpeg",
            id="every-tool-option",
        ),
        # The image tool rejects ``n`` and overrides ``model``, even from extra_options.
        pytest.param(
            {
                "n": 2,
                "model": "gpt-image-1",
                "output_format": "webp",
                "extra_options": {"n": 10, "model": "gpt-image-2", "future_option": "kept"},
            },
            (),
            {"output_format": "webp", "future_option": "kept"},
            "Use the image_generation tool to render: a cat",
            "image/jpeg",
            id="n-and-model-never-forwarded",
        ),
        # Without a requested format the final image call names it.
        pytest.param(
            {},
            _SOURCES,
            {},
            "Use the image_generation tool to edit the provided image(s): a cat",
            "image/jpeg",
            id="source-images-for-editing",
        ),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_subscription_image_asks_a_codex_carrier_to_call_the_image_tool(
    options: dict[str, Any],
    input_images: tuple[ImageInput, ...],
    tool: dict[str, Any],
    text: str,
    media_type: str,
) -> None:
    route = respx.post(OPENAI_CODEX_RESPONSES_URL).mock(
        return_value=httpx.Response(
            200,
            text=_openai_codex_image_sse(JPEG, output_format="jpeg"),
            headers={"content-type": "text/event-stream"},
        )
    )

    result = await _openai_subscription_image_client("chatgpt-images").generate(
        "a cat", options=options, input_images=input_images
    )

    request = route.calls.last.request
    assert request.headers["authorization"] == f"Bearer {_openai_subscription_access_token()}"
    assert request.headers["chatgpt-account-id"] == "account-123"
    assert all(request.headers[name] == value for name, value in CODEX_EXTRA_HEADERS.items())
    payload = json.loads(request.content)
    assert {key: payload[key] for key in ("model", "stream", "store", "instructions")} == {
        "model": _OPENAI_CODEX_IMAGE_CARRIER_MODEL,
        "stream": True,
        "store": False,
        "instructions": _OPENAI_CODEX_IMAGE_INSTRUCTIONS,
    }
    assert payload["tools"] == [{"type": "image_generation", **tool}]
    assert payload["input"][0]["content"] == [
        {"type": "input_text", "text": text},
        *({"type": "input_image", "image_url": _data_url(image)} for image in input_images),
    ]
    # Progressive previews are ignored; the final call and both usages are kept.
    assert (
        tuple(image.data for image in result.images),
        result.images[0].media_type,
        result.model,
    ) == (
        (JPEG,),
        media_type,
        "chatgpt-images",
    )
    assert result.usage == {
        "image_gen": {
            "input_tokens": 12,
            "output_tokens": 456,
            "image_tokens": 450,
            "total_tokens": 468,
        },
        "response": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
    }
    assert result.images[0].revised_prompt == "a revised image prompt"


@pytest.mark.asyncio
async def test_openai_subscription_image_generate_requires_account_header() -> None:
    client = _openai_subscription_image_client("chatgpt-images", credential="not-a-jwt")

    with pytest.raises(ProviderAuthError, match="reconnect"):
        await client.generate("a cat", options={})


_FAILED_CALL = _sse_event(
    {
        "type": "response.output_item.done",
        "item": {"type": "image_generation_call", "status": "failed"},
    }
)


def _carrier_reply(text: str, *, refusal: bool = False) -> str:
    block = (
        {"type": "refusal", "refusal": text} if refusal else {"type": "output_text", "text": text}
    )
    return _sse_event(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "message",
                "role": "assistant",
                "content": [block],
            },
        }
    )


_COMPLETED = _sse_event({"type": "response.completed", "response": {"status": "completed"}})
_SAFETY = "The image_generation tool reported: Your request was rejected by the safety system."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "refusal_reason"),
    [
        pytest.param(_FAILED_CALL + _carrier_reply(_SAFETY) + _COMPLETED, _SAFETY, id="failed"),
        pytest.param(
            _FAILED_CALL + _carrier_reply(_SAFETY, refusal=True) + _COMPLETED,
            _SAFETY,
            id="failed-refusal",
        ),
        pytest.param(_carrier_reply(_SAFETY, refusal=True) + _COMPLETED, _SAFETY, id="refusal"),
        pytest.param(_FAILED_CALL + _COMPLETED, None, id="failed-silently"),
        pytest.param(
            _carrier_reply("I can't create that.") + _COMPLETED,
            "I can't create that.",
            id="carrier-declined",
        ),
        pytest.param(_COMPLETED, "unknown", id="nothing"),
        pytest.param(_carrier_reply("Starting."), "incomplete", id="eof-after-progress"),
        pytest.param(
            _carrier_reply("Starting.")
            + _sse_event(
                {"type": "response.failed", "response": {"error": {"code": "server_error"}}}
            ),
            "server_error",
            id="failed-after-progress",
        ),
        pytest.param(
            _carrier_reply("Starting.")
            + _sse_event(
                {
                    "type": "response.incomplete",
                    "response": {"incomplete_details": {"reason": "max_output_tokens"}},
                }
            ),
            "max_output_tokens",
            id="incomplete-after-progress",
        ),
        pytest.param(
            _sse_event(
                {
                    "type": "response.failed",
                    "response": {
                        "error": {"code": "content_policy_violation", "message": "Blocked."}
                    },
                }
            ),
            "Blocked.",
            id="explicit-refusal",
        ),
        pytest.param(
            _sse_event(
                {
                    "type": "response.incomplete",
                    "response": {
                        "status": "incomplete",
                        "incomplete_details": {"reason": "content_policy_violation"},
                    },
                }
            ),
            None,
            id="filtered-without-output",
        ),
        pytest.param(
            _sse_event(
                {
                    "type": "response.image_generation_call.partial_image",
                    "partial_image_b64": "YWJj",
                }
            )
            + _COMPLETED,
            "unknown",
            id="preview-only",
        ),
    ],
)
@respx.mock
async def test_subscription_image_without_image_is_never_retried(
    body: str, refusal_reason: str | None
) -> None:
    """A refused render is a known outcome; an empty answer stays unknown."""

    route = respx.post(OPENAI_CODEX_RESPONSES_URL).mock(
        return_value=httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
    )
    client = _openai_subscription_image_client("chatgpt-images")

    if refusal_reason in {"unknown", "max_output_tokens", "server_error", "incomplete"}:
        with pytest.raises(ProviderOutcomeUnknownError) as unknown:
            await client.generate("a cat", options={})
        assert unknown.value.retryable is False
        if refusal_reason != "unknown":
            assert refusal_reason in str(unknown.value)
            assert "Starting." not in str(unknown.value)
    else:
        with pytest.raises(ProviderContentRefusedError) as refused:
            await client.generate("a cat", options={})
        assert (refused.value.reason, refused.value.retryable) == (refusal_reason, False)
    assert route.call_count == 1
