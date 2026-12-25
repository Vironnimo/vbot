"""Mistral: catalog, binary reasoning wire, content-chunk replay, and streaming."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from core.models.models import Capabilities, Model, ReasoningCapabilities
from core.providers.errors import CatalogEntrySkipped
from core.providers.mistral import MistralAdapter
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.opencode_zen import OpenCodeZenAdapter
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig

from .opencode_zen_test_support import CHAT_URL as ZEN_CHAT_URL
from .opencode_zen_test_support import zen_config

API_KEY = "test-mistral-key"
CHAT_URL = "https://api.mistral.ai/v1/chat/completions"
CHAT_SUCCESS = {
    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]
}
HELLO = [{"role": "user", "content": "Hello"}]
ABSENT = object()

CONFIG = ProviderConfig(
    id="mistral",
    name="Mistral AI",
    adapter="mistral",
    base_url="https://api.mistral.ai/v1",
    connections=[
        ConnectionConfig(
            id="api-key",
            type="api_key",
            label="API Key",
            auth=AuthConfig(
                header="Authorization", prefix="Bearer ", credential_key="MISTRAL_API_KEY"
            ),
        )
    ],
    defaults={"max_tokens": 8192},
)


def _catalog_model(
    model_id: str,
    *,
    reasoning: bool = True,
    levels: tuple[str, ...] = (),
) -> Model:
    return Model(
        model_id=model_id,
        name=model_id,
        capabilities=Capabilities(
            vision=False,
            tools=True,
            json_mode=True,
            reasoning=ReasoningCapabilities(
                supported=reasoning, control="levels" if levels else None, levels=levels
            ),
        ),
        context_window=128000,
        max_output_tokens=8192,
    )


CATALOG = {
    "mistral-medium-latest": _catalog_model("mistral-medium-latest", reasoning=False),
    "mistral-medium-3-5": _catalog_model("mistral-medium-3-5", levels=("none", "high")),
    "mistral-future": _catalog_model("mistral-future", levels=("low", "medium", "high")),
    "magistral-small-latest": _catalog_model("magistral-small-latest"),
}


def _adapter(*, catalog: bool = False) -> MistralAdapter:
    return MistralAdapter(CONFIG, API_KEY, model_lookup=CATALOG.get if catalog else None)


@pytest_asyncio.fixture(params=["mistral", "opencode-zen"])
async def content_wire(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[OpenAICompatibleAdapter, str, str]]:
    if request.param == "mistral":
        adapter: OpenAICompatibleAdapter = _adapter()
        url, model_id = CHAT_URL, "mistral-large-latest"
    else:
        adapter = OpenCodeZenAdapter(zen_config(), API_KEY)
        url, model_id = ZEN_CHAT_URL, "mistral-large-4"
    try:
        yield adapter, url, model_id
    finally:
        await adapter.aclose()


def _sse(*chunks: dict[str, Any]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _raw_model(
    *,
    model_id: str = "mistral-large-latest",
    completion_chat: bool = True,
    function_calling: bool = True,
    reasoning: bool | None = False,
    vision: bool = True,
    archived: bool = False,
    max_context_length: int | None = 128000,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": model_id,
        "name": "Mistral Large",
        "capabilities": {
            "completion_chat": completion_chat,
            "function_calling": function_calling,
            "reasoning": reasoning,
            "vision": vision,
        },
        "archived": archived,
    }
    if max_context_length is not None:
        raw["max_context_length"] = max_context_length
    if reasoning is None:
        raw["capabilities"].pop("reasoning")
    return raw


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def test_chat_catalog_entry_maps_capabilities() -> None:
    model = MistralAdapter.normalize_catalog_entry(_raw_model(), {"max_tokens": 8192})

    assert model == Model(
        model_id="mistral-large-latest",
        name="Mistral Large",
        capabilities=Capabilities(
            vision=True,
            tools=True,
            json_mode=True,
            reasoning=ReasoningCapabilities(supported=False),
            input_modalities=("text", "image"),
            output_modalities=("text",),
            supported_parameters=("response_format", "tools"),
            task_types=("chat", "text_output", "image_input", "image_understanding"),
        ),
        context_window=128000,
        # Unknown output limits stay unknown instead of adopting the Provider default.
        max_output_tokens=None,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            # The capability flag decides, not a magistral name prefix.
            _raw_model(model_id="mistral-small-2603", reasoning=True),
            {"reasoning": True, "parameters": ("reasoning", "response_format", "tools")},
            id="reasoning-flag",
        ),
        pytest.param(
            _raw_model(reasoning=None),
            {"reasoning": None, "parameters": ("response_format", "tools")},
            id="missing-reasoning-is-unknown",
        ),
        pytest.param(
            _raw_model(function_calling=False, vision=False),
            {"tools": False, "json_mode": True, "input": ("text",)},
            id="text-only-chat-keeps-json-mode",
        ),
        pytest.param(
            _raw_model(max_context_length=None),
            {"context_window": None},
            id="missing-context-window-stays-unknown",
        ),
    ],
)
def test_catalog_entry_reads_capability_flags(
    raw: dict[str, Any], expected: dict[str, Any]
) -> None:
    model = MistralAdapter.normalize_catalog_entry(raw, {"max_tokens": 8192})

    actual = {
        "reasoning": model.capabilities.reasoning.supported,
        "parameters": model.capabilities.supported_parameters,
        "tools": model.capabilities.tools,
        "json_mode": model.capabilities.json_mode,
        "input": model.capabilities.input_modalities,
        "context_window": model.context_window,
    }
    assert {key: actual[key] for key in expected} == expected


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(_raw_model(completion_chat=False), id="non-chat"),
        pytest.param(_raw_model(archived=True), id="archived"),
        pytest.param(
            _raw_model(model_id="mistral-embed", completion_chat=False, archived=True),
            id="archived-embedding",
        ),
    ],
)
def test_catalog_skips_non_chat_and_archived_models(raw: dict[str, Any]) -> None:
    with pytest.raises(CatalogEntrySkipped):
        MistralAdapter.normalize_catalog_entry(raw, {"max_tokens": 8192})


@pytest.mark.parametrize("model_id", ["mistral-embed", "codestral-embed-2505"])
def test_non_chat_embed_ids_become_embedding_models(model_id: str) -> None:
    # The live catalog flags nothing but ``completion_chat: false`` for these ids.
    raw = _raw_model(
        model_id=model_id,
        completion_chat=False,
        function_calling=False,
        vision=False,
        max_context_length=8192,
    )

    model = MistralAdapter.normalize_catalog_entry(raw, {"max_tokens": 8192})

    assert (model.model_id, model.context_window) == (model_id, 8192)
    assert model.capabilities.task_types == ("text_embedding",)
    assert (model.capabilities.tools, model.capabilities.supported_parameters) == (False, ())


@pytest.mark.parametrize("task", ["speech_to_text", "text_to_speech"])
def test_catalog_projects_offline_speech_capabilities_without_chat(task: str) -> None:
    flag = "audio_transcription" if task == "speech_to_text" else "audio_speech"
    raw = _raw_model(model_id="future-speech-model", completion_chat=False)
    raw["capabilities"][flag] = True
    raw[f"{flag}_capabilities"] = {
        "modes": ["offline"],
        "languages": ["en", "de"],
        "context_bias": True,
        "diarization": True,
        "timestamp_granularities": ["segment"],
        "response_formats": ["mp3", "wav"],
    }
    model = MistralAdapter.normalize_catalog_entry(raw)
    assert task in model.capabilities.task_types
    assert "chat" not in model.capabilities.task_types
    assert not model.capabilities.tools and not model.capabilities.json_mode
    parameters = model.capabilities.task_options[task]["parameters"]
    if task == "speech_to_text":
        assert parameters["language"]["values"] == ("auto", "en", "de")
        assert parameters["timestamp_granularities"]["values"] == ("segment",)
        assert parameters["diarize"]["type"] == "boolean"
        assert "prompt" not in parameters and "response_format" not in parameters
    else:
        assert parameters["response_format"]["values"] == ("mp3", "wav")
        assert "speed" not in parameters and "instructions" not in parameters
    raw[f"{flag}_capabilities"]["modes"] = ["realtime"]
    with pytest.raises(CatalogEntrySkipped):
        MistralAdapter.normalize_catalog_entry(raw)


def test_audio_chat_is_not_a_transcription_target() -> None:
    raw = _raw_model(model_id="voxtral-small-latest")
    raw["capabilities"].update(audio=True, audio_transcription=False)
    capabilities = MistralAdapter.normalize_catalog_entry(raw).capabilities
    assert "audio" in capabilities.input_modalities
    assert "audio_input" in capabilities.task_types
    assert "speech_to_text" not in capabilities.task_types


@pytest.mark.asyncio
async def test_speech_voice_discovery_paginates_public_presets_and_respects_legacy_models() -> None:
    raw = _raw_model(model_id="tts-alias", completion_chat=False)
    raw["capabilities"]["audio_speech"] = True
    raw["billing_model_name"] = "voxtral-mini-tts-2603"
    old = MistralAdapter.normalize_catalog_entry(raw)
    raw.update(id="future-tts", billing_model_name="future-tts")
    new = MistralAdapter.normalize_catalog_entry(raw)
    calls: list[str] = []

    async def fetch(endpoint: str) -> dict[str, Any]:
        calls.append(endpoint)
        if len(calls) == 1:
            return {
                "data": [{"type": "preset", "slug": "gb_jane_neutral"}],
                "next_page_token": "next/page",
            }
        return {
            "data": [
                {"type": "preset", "slug": "voice_481"},
                {"type": "custom", "slug": "private-voice"},
            ]
        }

    result = await MistralAdapter.discover_task_models({"old": old, "new": new}, fetch)
    assert calls == [
        "../v2/audio/voices?type=preset&page_size=100",
        "../v2/audio/voices?type=preset&page_size=100&page_token=next%2Fpage",
    ]
    assert result["old"].capabilities.supported_voices == ("gb_jane_neutral",)
    assert result["new"].capabilities.supported_voices == ("gb_jane_neutral", "voice_481")
    assert old.capabilities.supported_voices == ()
    assert await MistralAdapter.discover_task_models({}, fetch) == {}


# ---------------------------------------------------------------------------
# Reasoning wire
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("catalog", "model_id", "effort", "reasoning_effort"),
    [
        # Every active effort engages Mistral's single thinking mode; off is "none".
        pytest.param(False, "mistral-large-latest", "minimal", "high", id="minimal"),
        pytest.param(False, "mistral-large-latest", "medium", "high", id="medium"),
        pytest.param(False, "mistral-large-latest", "max", "high", id="max"),
        pytest.param(False, "mistral-large-latest", "none", "none", id="none"),
        pytest.param(False, "mistral-large-latest", None, ABSENT, id="no-effort"),
        pytest.param(True, "mistral-medium-3-5", "medium", "high", id="current-catalog-ladder"),
        pytest.param(True, "mistral-future", "medium", "medium", id="future-catalog-ladder-wins"),
        pytest.param(False, "mistral-large-4", "none", "low", id="large-4-lowest-effort"),
        pytest.param(False, "mistral-large-4-0", "none", "low", id="large-4-version-lowest-effort"),
        pytest.param(False, "mistral-large-4-0", "medium", "medium", id="large-4-version-medium"),
        pytest.param(False, "zai-glm-next", "max", "max", id="hosted-glm-family-effort"),
        pytest.param(False, "zai-glm-next", "none", "low", id="hosted-glm-family-lowest-effort"),
        pytest.param(True, "magistral-small-latest", "high", "high", id="catalog-reasoning"),
        pytest.param(True, "mistral-medium-latest", "high", ABSENT, id="reasoning-unsupported"),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_reasoning_uses_catalog_ladder_or_provider_family_default(
    catalog: bool,
    model_id: str,
    effort: str | None,
    reasoning_effort: Any,
) -> None:
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=CHAT_SUCCESS))
    kwargs = {} if effort is None else {"thinking_effort": effort}

    await _adapter(catalog=catalog).send(HELLO, model_id=model_id, **kwargs)

    body = json.loads(route.calls.last.request.content)
    if reasoning_effort is ABSENT:
        assert "reasoning_effort" not in body
    else:
        assert body["reasoning_effort"] == reasoning_effort


# ---------------------------------------------------------------------------
# Completed responses and replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "extra", "expected_content", "expected_reasoning", "keeps_chunks"),
    [
        pytest.param(
            "plain string",
            {"thinking": "Reasoning trace"},
            "plain string",
            "Reasoning trace",
            False,
            id="string-content-with-thinking-field",
        ),
        pytest.param(
            [{"type": "thinking", "thinking": "ThinkA"}, {"type": "text", "text": "AnswerA"}],
            {},
            "AnswerA",
            "ThinkA",
            True,
            id="typed-legacy-string-thinking",
        ),
        pytest.param(
            [
                {
                    "type": "thinking",
                    "thinking": [
                        {"type": "text", "text": "Step one. "},
                        {"type": "text", "text": "Step two."},
                    ],
                    "closed": True,
                },
                {"type": "text", "text": "39"},
                {"type": "text", "text": "1"},
            ],
            {},
            "391",
            "Step one. Step two.",
            True,
            id="typed-nested-thinking-and-multiple-texts",
        ),
    ],
)
def test_completed_response_separates_text_and_reasoning(
    content_wire: tuple[OpenAICompatibleAdapter, str, str],
    content: Any,
    extra: dict[str, Any],
    expected_content: str,
    expected_reasoning: str,
    keeps_chunks: bool,
) -> None:
    adapter, _, model_id = content_wire
    normalized = adapter.normalize_response(
        {"choices": [{"message": {"role": "assistant", "content": content, **extra}}]},
        model_id=model_id,
    )

    assert normalized["content"] == expected_content
    assert normalized["reasoning"] == expected_reasoning
    if keeps_chunks:
        assert normalized["reasoning_meta"]["content_chunks"] == content


@pytest.mark.parametrize("content", [[], [{"type": "text", "text": "First."}]])
@respx.mock
@pytest.mark.asyncio
async def test_completed_refusal_survives_typed_chunk_replay(
    content_wire: tuple[OpenAICompatibleAdapter, str, str],
    content: list[dict[str, str]],
) -> None:
    adapter, url, model_id = content_wire
    message = {"role": "assistant", "content": content, "refusal": "Cannot."}
    assistant = adapter.normalize_response({"choices": [{"message": message}]}, model_id=model_id)
    assert assistant["content"] == ("First." if content else "") + "Cannot."
    route = respx.post(url).mock(return_value=httpx.Response(200, json=CHAT_SUCCESS))
    await adapter.send(
        [{"role": "user", "content": "Q"}, assistant, {"role": "user", "content": "Next"}],
        model_id=model_id,
    )
    assert json.loads(route.calls.last.request.content)["messages"][1]["content"] == [
        *content,
        {"type": "refusal", "refusal": "Cannot."},
    ]


CAPTURED_CHUNKS = [
    {"type": "thinking", "thinking": [{"type": "text", "text": "Step one."}], "closed": True},
    {"type": "text", "text": "Answer"},
    {"type": "text", "text": "."},
]


@pytest.mark.parametrize(
    ("assistant", "wire_content"),
    [
        pytest.param(
            {"role": "assistant", "content": "391", "reasoning": "17*23 = 391"},
            "391",
            id="readable-reasoning-is-never-rebuilt-into-chunks",
        ),
        pytest.param(
            {
                "role": "assistant",
                "content": "A reconstructed answer",
                "reasoning": "A flattened trace",
                "reasoning_meta": {"content_chunks": CAPTURED_CHUNKS},
            },
            CAPTURED_CHUNKS,
            id="captured-chunks-replay-verbatim",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_history_replays_only_captured_content_chunks(
    assistant: dict[str, Any],
    wire_content: Any,
    content_wire: tuple[OpenAICompatibleAdapter, str, str],
) -> None:
    adapter, url, model_id = content_wire
    route = respx.post(url).mock(return_value=httpx.Response(200, json=CHAT_SUCCESS))

    await adapter.send(
        [{"role": "user", "content": "Q"}, assistant, {"role": "user", "content": "Next"}],
        model_id=model_id,
    )

    wire = json.loads(route.calls.last.request.content)["messages"][1]
    assert wire["content"] == wire_content
    assert "17*23" not in json.dumps(wire)


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        pytest.param(
            [{"choices": [{"delta": {"content": "Hi"}}]}],
            [{"type": "content_delta", "text": "Hi"}],
            id="string-content",
        ),
        pytest.param(
            [{"choices": [{"delta": {"thinking": "Reasoning delta"}}]}],
            [{"type": "reasoning_delta", "text": "Reasoning delta"}],
            id="string-thinking-field",
        ),
        pytest.param(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "content": [
                                    {
                                        "type": "thinking",
                                        "thinking": [{"type": "text", "text": "Think"}],
                                        "closed": True,
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {"content": "Answer"}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ],
            [
                {"type": "reasoning_delta", "text": "Think"},
                {"type": "content_delta", "text": "Answer"},
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "content_chunks": [
                            {
                                "type": "thinking",
                                "thinking": [{"type": "text", "text": "Think"}],
                                "closed": True,
                            },
                            {"type": "text", "text": "Answer"},
                        ]
                    },
                },
                {"type": "finish", "reason": "stop"},
            ],
            id="typed-thinking-then-plain-text-retains-answer-for-replay",
        ),
        pytest.param(
            [
                {
                    "choices": [{"delta": {"content": [{"type": "text", "text": "Text1"}]}}],
                    "usage": {"prompt_tokens": 21, "completion_tokens": 8},
                }
            ],
            [
                {"type": "content_delta", "text": "Text1"},
                {"type": "usage", "input_tokens": 21, "output_tokens": 8},
            ],
            id="typed-chunks-without-finish-emit-no-meta",
        ),
        pytest.param(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "content": [
                                    {"type": "thinking", "thinking": "Think1"},
                                    {"type": "text", "text": "Text1"},
                                ]
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 34, "completion_tokens": 13},
                }
            ],
            [
                {"type": "reasoning_delta", "text": "Think1"},
                {"type": "content_delta", "text": "Text1"},
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "content_chunks": [
                            {"type": "thinking", "thinking": "Think1"},
                            {"type": "text", "text": "Text1"},
                        ]
                    },
                },
                {"type": "finish", "reason": "stop"},
                {"type": "usage", "input_tokens": 34, "output_tokens": 13},
            ],
            id="typed-chunks-then-meta-finish-and-usage-in-order",
        ),
        pytest.param(
            [
                {
                    "choices": [
                        {"delta": {"content": [{"type": "thinking", "thinking": "Need a tool."}]}}
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_123",
                                        "function": {"name": "status", "arguments": "{}"},
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ],
            [
                {"type": "reasoning_delta", "text": "Need a tool."},
                {
                    "type": "tool_call_delta",
                    "slot": 0,
                    "name_delta": "status",
                    "arguments_delta": "{}",
                    "id": "call_123",
                },
                {
                    "type": "reasoning_meta",
                    "reasoning_meta": {
                        "content_chunks": [{"type": "thinking", "thinking": "Need a tool."}]
                    },
                },
                {"type": "finish", "reason": "tool_calls"},
            ],
            id="typed-thinking-keeps-following-tool-call-deltas",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_stream_normalizes_string_and_typed_deltas(
    chunks: list[dict[str, Any]],
    expected: list[dict[str, Any]],
    content_wire: tuple[OpenAICompatibleAdapter, str, str],
) -> None:
    adapter, url, model_id = content_wire
    route = respx.post(url).mock(return_value=_sse(*chunks))

    deltas = [delta async for delta in adapter.stream(HELLO, model_id=model_id)]

    assert deltas == expected
    request = json.loads(route.calls.last.request.content)
    assert request["stream"] is True
    assert request["stream_options"] == {"include_usage": True}


@respx.mock
@pytest.mark.asyncio
async def test_stream_joins_only_adjacent_unsigned_text_for_replay(
    content_wire: tuple[OpenAICompatibleAdapter, str, str],
) -> None:
    adapter, url, model_id = content_wire

    def text(fragment: str) -> dict[str, Any]:
        return {"type": "text", "text": fragment}

    def think(fragment: str) -> dict[str, Any]:
        return {"type": "thinking", "thinking": [text(fragment)]}

    signed = {**think("signed"), "signature": "opaque"}
    nested_metadata = {"type": "thinking", "thinking": [{**text("nested"), "id": "opaque"}]}
    open_thought = {**think("Open."), "closed": False}
    refusal = {"type": "refusal", "refusal": "Cannot."}
    deltas = [
        {"content": "Before\r"},
        {"content": [text("\ntyping.")]},
        {"content": [think("Check ")]},
        {"content": [think("first."), signed, think("Second."), nested_metadata, think("Third.")]},
        {"content": [{**think("Closed "), "closed": True}]},
        {
            "content": [
                {**think("step."), "closed": True},
                open_thought,
                {**think("Next."), "closed": True},
            ]
        },
        {"content": [{"type": "text", "text": "Partial "}]},
        {"content": "answer."},
        {"tool_calls": [{"index": 0, "id": "call_123", "function": {"name": "status"}}]},
        {"content": [text("After call."), refusal, text("End.")]},
    ]
    respx.post(url).mock(
        return_value=_sse(
            *({"choices": [{"delta": delta}]} for delta in deltas),
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        )
    )

    result = [delta async for delta in adapter.stream(HELLO, model_id=model_id)]

    assert [delta["text"] for delta in result if delta["type"] == "reasoning_delta"] == [
        "Check ",
        "first.",
        "signed",
        "Second.",
        "nested",
        "Third.",
        "Closed ",
        "step.",
        "Open.",
        "Next.",
    ]
    assert [delta["text"] for delta in result if delta["type"] == "content_delta"] == [
        "Before\r",
        "\ntyping.",
        "Partial ",
        "answer.",
        "After call.",
        "Cannot.",
        "End.",
    ]
    [call] = [delta for delta in result if delta["type"] == "tool_call_delta"]
    assert (call["slot"], call["id"]) == (0, "call_123")
    assert result[-2:] == [
        {
            "type": "reasoning_meta",
            "reasoning_meta": {
                "content_chunks": [
                    text("Before\r\ntyping."),
                    think("Check first."),
                    signed,
                    think("Second."),
                    nested_metadata,
                    think("Third."),
                    {**think("Closed step."), "closed": True},
                    open_thought,
                    {**think("Next."), "closed": True},
                    text("Partial answer."),
                    text("After call."),
                    refusal,
                    text("End."),
                ]
            },
        },
        {"type": "finish", "reason": "tool_calls"},
    ]
