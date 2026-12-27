"""Tests for LM Studio native discovery and lazy model loading."""

from __future__ import annotations

import base64
import io
import json

import httpx
import pytest
import respx
from PIL import Image

from core.attachments.images import ImageConverter
from core.chat.block_resolver import ContentBlockResolver
from core.models.models import REASONING_CONTROL_ON_OFF
from core.providers.errors import CatalogEntrySkipped, ProviderError
from core.providers.lmstudio import LMStudioAdapter
from core.providers.providers import (
    REQUEST_ESTIMATE_MIN_MARGIN_TOKENS,
    AuthConfig,
    ConnectionConfig,
    ProviderConfig,
)

LMSTUDIO_CONFIG = ProviderConfig(
    id="lmstudio",
    name="LM Studio",
    adapter="lmstudio",
    base_url="http://localhost:1234",
    models_endpoint="/api/v1/models",
    connections=[
        ConnectionConfig(
            id="local",
            type="none",
            label="Local",
            auth=AuthConfig(header="", prefix="", credential_key=""),
        )
    ],
)
MODEL_ID = "gemma-4-12b-heretic-abliterated"
NATIVE_MODEL = {
    "type": "llm",
    "key": MODEL_ID,
    "display_name": "Gemma 4 12B Heretic",
    "architecture": "gemma4",
    "loaded_instances": [],
    "max_context_length": 262144,
    "capabilities": {
        "vision": True,
        "trained_for_tool_use": True,
        "reasoning": {"allowed_options": ["off", "on"], "default": "on"},
    },
}
CHAT_RESPONSE = {
    "id": "chatcmpl-test",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello."},
            "finish_reason": "stop",
        }
    ],
}


def test_native_llm_entry_preserves_local_capabilities() -> None:
    model = LMStudioAdapter.normalize_catalog_entry(NATIVE_MODEL)

    assert model.model_id == MODEL_ID
    assert model.name == "Gemma 4 12B Heretic"
    assert model.family == "gemma4"
    assert model.context_window == 262144
    assert model.metadata["lmstudio"] == {"local": True}
    assert model.capabilities.vision is True
    assert model.capabilities.tools is True
    assert model.capabilities.reasoning.supported is True
    assert model.capabilities.reasoning.control == REASONING_CONTROL_ON_OFF


def test_native_embedding_entry_becomes_a_local_embedding_model() -> None:
    # Native /api/v1/models embedding entry (trimmed); it carries no capabilities.
    model = LMStudioAdapter.normalize_catalog_entry(
        {
            "type": "embedding",
            "key": "text-embedding-nomic-embed-text-v1.5",
            "display_name": "Nomic Embed Text v1.5",
            "publisher": "nomic-ai",
            "architecture": "nomic-bert",
            "max_context_length": 2048,
        }
    )

    assert (model.model_id, model.name, model.context_window) == (
        "text-embedding-nomic-embed-text-v1.5",
        "Nomic Embed Text v1.5",
        2048,
    )
    assert model.capabilities.task_types == ("text_embedding",)
    assert model.metadata["lmstudio"] == {"local": True}


@pytest.mark.parametrize("kind", ["tts", {}])
def test_entry_of_another_type_is_skipped(kind: object) -> None:
    with pytest.raises(CatalogEntrySkipped):
        LMStudioAdapter.normalize_catalog_entry({"type": kind, "key": "kokoro"})


@pytest.mark.parametrize(
    ("listings", "load_payload", "served_window"),
    [
        pytest.param(
            [[], [{"id": "loaded-instance", "config": {"context_length": 16384}}]],
            {"model": MODEL_ID, "context_length": 32768},
            16384,
            id="unloaded-is-loaded-and-read-back",
        ),
        pytest.param(
            [[], []],
            {"model": MODEL_ID, "context_length": 32768},
            None,
            id="no-inference-if-load-left-the-model-unloaded",
        ),
        pytest.param(
            [
                [
                    {"id": "small-instance", "config": {"context_length": 8192}},
                    {"id": "large-instance", "config": {"context_length": 65536}},
                ]
            ],
            None,
            8192,
            id="loaded-is-reused-at-its-smallest-window",
        ),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_chat_runs_against_the_window_of_the_loaded_instance(
    listings: list[list[dict[str, object]]],
    load_payload: dict[str, object] | None,
    served_window: int | None,
) -> None:
    reported: list[tuple[str, int | None]] = []
    adapter = LMStudioAdapter(
        LMSTUDIO_CONFIG,
        "",
        local_context_resolver=lambda model_id: 32768,
        loaded_context_reporter=lambda model_id, window: reported.append((model_id, window)),
    )
    respx.get("http://localhost:1234/api/v1/models").mock(
        side_effect=[
            httpx.Response(200, json={"models": [{**NATIVE_MODEL, "loaded_instances": instances}]})
            for instances in listings
        ]
    )
    load_route = respx.post("http://localhost:1234/api/v1/models/load").mock(
        return_value=httpx.Response(200, json={"instance_id": "loaded-instance"})
    )
    chat_route = respx.post("http://localhost:1234/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=CHAT_RESPONSE)
    )

    try:
        assert adapter.reported_context_window(MODEL_ID) is None
        if served_window is None:
            with pytest.raises(ProviderError):
                await adapter.send([{"role": "user", "content": "Hello"}], model_id=MODEL_ID)
            assert json.loads(load_route.calls.last.request.content) == load_payload
            assert chat_route.call_count == 0
            return
        response = await adapter.send(
            [{"role": "user", "content": "Hello"}], model_id=MODEL_ID, max_tokens=60000
        )
    finally:
        await adapter.aclose()

    assert response == CHAT_RESPONSE
    # Chat budgets the Context against the window the Provider reports serving.
    assert adapter.reported_context_window(MODEL_ID) == served_window
    requested = [call.request.url.path for call in respx.calls]
    if load_payload is None:
        assert requested == ["/api/v1/models", "/v1/chat/completions"]
        assert reported == [(MODEL_ID, served_window)]
    else:
        assert requested == [
            "/api/v1/models",
            "/api/v1/models/load",
            "/api/v1/models",
            "/v1/chat/completions",
        ]
        assert json.loads(load_route.calls.last.request.content) == load_payload
        assert reported == [(MODEL_ID, None), (MODEL_ID, served_window)]
    chat_request = chat_route.calls.last.request
    assert "authorization" not in chat_request.headers
    # The output allowance is clamped to the window the instance serves, not
    # to the catalog maximum or the window vBot would load the Model with.
    max_tokens = json.loads(chat_request.content)["max_tokens"]
    assert served_window // 2 < max_tokens < served_window - REQUEST_ESTIMATE_MIN_MARGIN_TOKENS


@pytest.mark.parametrize(
    ("models", "failure"),
    [
        ([], httpx.ConnectError),
        ([{"key": "other"}], httpx.ReadError),
        ([NATIVE_MODEL], httpx.RemoteProtocolError),
    ],
)
@respx.mock
@pytest.mark.asyncio
async def test_admission_forgets_a_missing_instance_only_after_a_valid_listing(models, failure):
    reported = []
    adapter = LMStudioAdapter(
        LMSTUDIO_CONFIG,
        "",
        has_loaded_context=lambda _: True,
        loaded_context_reporter=lambda model_id, window: reported.append((model_id, window)),
    )
    loaded = {**NATIVE_MODEL, "loaded_instances": [{"config": {"context_length": 4096}}]}
    partial = [{"key": MODEL_ID}]
    listings = ([loaded], None, [{}], [{"key": MODEL_ID, "loaded_instances": [None]}], partial)
    listing = respx.get("http://localhost:1234/api/v1/models").mock(
        side_effect=[
            httpx.Response(200, json={"models": entries}) for entries in (*listings, partial, [{}])
        ]
    )
    try:
        for _ in listings:
            await adapter.refresh_admission_context(MODEL_ID)
            assert adapter.admission_context_window(MODEL_ID) == 4096
        # An incomplete listing must not trigger a duplicate native load.
        with pytest.raises(ProviderError):
            await adapter.send([{"role": "user", "content": "Hello"}], model_id=MODEL_ID)
        with pytest.raises(ProviderError) as incomplete:
            await adapter.send([{"role": "user", "content": "Hello"}], model_id=MODEL_ID)
        assert adapter.admission_context_window(MODEL_ID) == 4096
        assert all(call.request.method == "GET" for call in respx.calls)
        listing.mock(side_effect=failure("offline"))
        await adapter.refresh_admission_context(MODEL_ID)
        assert adapter.admission_context_window(MODEL_ID) == 4096
        listing.mock(side_effect=None, return_value=httpx.Response(200, json={"models": models}))
        await adapter.refresh_admission_context(MODEL_ID)
        assert adapter.admission_context_window(MODEL_ID) is None
        assert reported == [(MODEL_ID, 4096), (MODEL_ID, None)]
        if models != [NATIVE_MODEL]:
            with pytest.raises(ProviderError) as absent:
                await adapter.send([{"role": "user", "content": "Hello"}], model_id=MODEL_ID)
            assert str(incomplete.value) != str(absent.value)
    finally:
        await adapter.aclose()


@pytest.mark.parametrize("source_format", ["WEBP", "GIF"])
@pytest.mark.asyncio
async def test_images_the_endpoint_rejects_are_converted_before_the_request(
    source_format: str,
) -> None:
    adapter = LMStudioAdapter(LMSTUDIO_CONFIG, "")
    source = io.BytesIO()
    Image.new("RGB", (12, 8), "red").save(source, format=source_format)
    media_type = f"image/{source_format.lower()}"
    original = {
        "path": f"fixture.{source_format.lower()}",
        "filename": f"fixture.{source_format.lower()}",
        "media_type": media_type,
        "base64": base64.b64encode(source.getvalue()).decode("ascii"),
    }
    try:
        # LM Studio's endpoint rejects WebP although its docs list it.
        supported = adapter.wire_media_support(MODEL_ID)
        assert supported == frozenset({"image/jpeg", "image/png"})
        parts = await ContentBlockResolver.resolve_tool_media(
            original, frozenset({"text", "image"}), supported, ImageConverter()
        )
    finally:
        await adapter.aclose()

    assert parts[0]["media_type"] == "image/png"
    with Image.open(io.BytesIO(base64.b64decode(parts[0]["base64"]))) as converted:
        assert converted.size == (12, 8)
