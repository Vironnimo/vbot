"""Shared fixtures and fakes for image providers behavior tests."""

from __future__ import annotations

import base64
import io

from PIL import Image

from core.model_tasks.image_providers import (
    ProviderImageClient,
)
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.task_client import TaskRequestObserver

OPENROUTER_IMAGES_URL = "https://openrouter.ai/api/v1/images"
GOOGLE_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _raster(format: str, color: str = "blue") -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (3, 2), color).save(output, format=format)
    return output.getvalue()


PNG = _raster("PNG")
JPEG = _raster("JPEG")
WEBP = _raster("WEBP")


def _unified_image_response(*image_bytes: bytes, usage: dict | None = None) -> dict:
    """Build an OpenRouter unified image API response body."""

    body: dict = {
        "created": 1,
        "data": [
            {"b64_json": base64.b64encode(payload).decode("ascii")} for payload in image_bytes
        ],
    }
    if usage is not None:
        body["usage"] = usage
    return body


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _openrouter_image_client(model_id: str) -> ProviderImageClient:
    """Build a ProviderImageClient wired to a mockable OpenRouter endpoint."""

    provider = ProviderConfig(
        id="openrouter",
        name="OpenRouter",
        adapter="openrouter",
        base_url="https://openrouter.ai/api/v1",
        connections=[],
        extra_headers={"X-Title": "vBot"},
    )
    connection = ConnectionConfig(
        id="api-key",
        type="api_key",
        label="API Key",
        auth=AuthConfig(
            header="Authorization",
            prefix="Bearer ",
            credential_key="OPENROUTER_API_KEY",
        ),
    )
    return ProviderImageClient(
        provider=provider,
        connection=connection,
        credential="sk-test",
        model_id=model_id,
    )


def _openai_image_client(model_id: str) -> ProviderImageClient:
    """Build a ProviderImageClient wired to a mockable OpenAI endpoint."""

    provider = ProviderConfig(
        id="openai",
        name="OpenAI",
        adapter="openai_compatible",
        base_url="https://api.openai.com/v1",
        connections=[],
    )
    connection = ConnectionConfig(
        id="api-key",
        type="api_key",
        label="API Key",
        auth=AuthConfig(
            header="Authorization",
            prefix="Bearer ",
            credential_key="OPENAI_API_KEY",
        ),
    )
    return ProviderImageClient(
        provider=provider,
        connection=connection,
        credential="sk-test",
        model_id=model_id,
    )


def _google_image_client(
    model_id: str, *, usage_observer: TaskRequestObserver | None = None
) -> ProviderImageClient:
    """Build a ProviderImageClient wired to a mockable Google AI Studio endpoint."""

    provider = ProviderConfig(
        id="google",
        name="Google AI Studio",
        adapter="google",
        base_url=GOOGLE_BASE,
        connections=[],
    )
    connection = ConnectionConfig(
        id="api-key",
        type="api_key",
        label="API Key",
        auth=AuthConfig(header="x-goog-api-key", prefix="", credential_key="GEMINI_API_KEY"),
    )
    return ProviderImageClient(
        provider=provider,
        connection=connection,
        credential="google-test-key",
        model_id=model_id,
        usage_observer=usage_observer,
    )
