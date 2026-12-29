"""Provider HTTP clients for image generation task-model targets."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, override
from urllib.parse import quote

import httpx

from core.model_tasks._codex_image import (
    _OPENAI_CODEX_IMAGE_CARRIER_MODEL,
    _build_openai_codex_image_payload,
    _parse_openai_codex_image_response,
    codex_response_usage,
)
from core.model_tasks._codex_image import (
    _OPENAI_CODEX_IMAGE_INSTRUCTIONS as _OPENAI_CODEX_IMAGE_INSTRUCTIONS,
)
from core.model_tasks._codex_image import (
    ImageCarrierError as ImageCarrierError,
)
from core.model_tasks._google_image import _build_google_image_payload, _parse_google_image_response
from core.model_tasks._image_codec import (
    _decode_image_entries,
    _image_usage,
    image_data_url,
    image_options,
)
from core.model_tasks.image_profile import ImageWire, image_wire
from core.model_tasks.image_types import (
    ImageGenerationResult,
    ImageInput,
    JsonObject,
)
from core.providers._openai_constants import (
    CODEX_EXTRA_HEADERS,
    CODEX_RESPONSES_ENDPOINT,
    CODEX_RESPONSES_MODE,
)
from core.providers._opencode_catalog import opencode_api_base
from core.providers.errors import ProviderAuthError, ProviderError
from core.providers.openai_subscription_auth import extract_chatgpt_account_id
from core.providers.task_client import (
    NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
    ProviderTaskClient,
    TaskRequestRetryPolicy,
    merge_extra_options,
)
from core.utils.logging import get_logger

_OPENROUTER_IMAGES_ENDPOINT = "/images"
_OPENAI_IMAGES_GENERATIONS_ENDPOINT = "/images/generations"
_OPENAI_IMAGES_EDITS_ENDPOINT = "/images/edits"
_DEFAULT_IMAGE_TIMEOUT = 120.0
_OPENAI_CODEX_IMAGE_TIMEOUT = 300.0
_OPENROUTER_IMAGE_RETRY_POLICY = TaskRequestRetryPolicy(
    replay_safe=False,
    verified_safe_retry_status_codes=frozenset({503}),
)
# Google documents 503 UNAVAILABLE as an overloaded service to retry with
# backoff (aistudio.google.com/docs/api-errors, read 2026-11-17); it is common
# on new Models. Other ambiguous failures may already have rendered an image.
_GOOGLE_IMAGE_RETRY_POLICY = TaskRequestRetryPolicy(
    replay_safe=False,
    verified_safe_retry_status_codes=frozenset({503}),
)
# Nano Banana renders take tens of seconds and, under load, minutes.
_GOOGLE_IMAGE_TIMEOUT = 300.0
_LOGGER = get_logger("image.providers")

# OpenRouter's unified image API top-level parameters. The wire layer only
# sends a key when it is present in the merged task-model options with a
# non-empty value; absent keys are never invented, so the provider's own
# defaults stay authoritative.
_UNIFIED_IMAGE_KEYS: tuple[str, ...] = (
    "aspect_ratio",
    "resolution",
    "size",
    "quality",
    "output_format",
    "background",
    "output_compression",
    "n",
    "seed",
)

# OpenAI ``/v1/images/generations`` option keys. The wire layer sends each
# key only when the model advertises support and the user has supplied a
# value. ``model`` and ``prompt`` are always sent.
_OPENAI_IMAGE_KEYS: tuple[str, ...] = (
    "n",
    "size",
    "quality",
    "background",
    "moderation",
    "output_format",
    "output_compression",
    "style",
    "response_format",
)

# Multipart fields accepted by OpenAI's image-edit endpoint. ``input_fidelity``
# is intentionally not a curated Tool/Settings control in this iteration, but
# remains reachable through ``extra_options`` like other provider-native fields.
_OPENAI_IMAGE_EDIT_KEYS: tuple[str, ...] = (
    "n",
    "size",
    "quality",
    "background",
    "moderation",
    "output_format",
    "output_compression",
    "response_format",
)

# Option name owned by the option-schema layer that is never forwarded as a
# literal request field: it maps to the nested ``provider.options`` object.
_PROVIDER_OPTIONS_KEY = "provider_options"


class ProviderImageClient(ProviderTaskClient):
    """Small provider HTTP client bound to one image-generation target."""

    async def generate(
        self,
        prompt: str,
        *,
        options: JsonObject,
        input_images: tuple[ImageInput, ...] = (),
        wire: ImageWire | None = None,
    ) -> ImageGenerationResult:
        """Call the selected provider's image generation or edit endpoint."""

        selected = wire or image_wire(
            self._provider.id, self._provider.adapter, self._connection.mode
        )
        if self._provider.id == "opencode-zen":
            namespace = {
                "google": "google/v1beta",
                "openai_images": "openai/v1",
                "xai_images": "xai/v1",
            }.get(selected)
            if namespace is None:
                raise ProviderError(
                    "This OpenCode image Model has no supported native route.", retryable=False
                )
            self._base_url = opencode_api_base(self._base_url, namespace)
        if selected == "openrouter":
            return await self._generate_openrouter(
                prompt,
                options=options,
                input_images=input_images,
            )
        if selected == "google":
            return await self._generate_google(prompt, options=options, input_images=input_images)
        if selected == "openai_subscription":
            return await self._generate_openai_codex_responses(
                prompt, options=options, input_images=input_images
            )
        if selected == "xai_images":
            from core.model_tasks._xai_image import xai_image_request

            endpoint, payload = xai_image_request(self._model_id, prompt, options, input_images)
            return await self.post_and_parse(
                endpoint,
                timeout=_DEFAULT_IMAGE_TIMEOUT,
                json=payload,
                parse=lambda response: _parse_unified_image_response(
                    response.json(), model=self._model_id, requested_output_format="jpeg"
                ),
                retry_policy=NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
            )
        if selected == "openai_images":
            if input_images:
                return await self._edit_openai(
                    prompt,
                    options=options,
                    input_images=input_images,
                )
            return await self._generate_openai(prompt, options=options)
        raise ProviderError(
            f"Image generation not supported for provider '{self._provider.id}'",
            retryable=False,
        )

    async def _generate_openrouter(
        self,
        prompt: str,
        *,
        options: JsonObject,
        input_images: tuple[ImageInput, ...],
    ) -> ImageGenerationResult:
        payload = _build_openrouter_image_payload(
            self._model_id,
            prompt,
            options,
            input_images=input_images,
        )
        requested_output_format = payload.get("output_format")

        _LOGGER.debug(
            "Image generation request: url=%s%s model=%s",
            self._base_url,
            _OPENROUTER_IMAGES_ENDPOINT,
            self._model_id,
        )

        return await self.post_and_parse(
            _OPENROUTER_IMAGES_ENDPOINT,
            timeout=_DEFAULT_IMAGE_TIMEOUT,
            parse=lambda response: _parse_unified_image_response(
                response.json(),
                model=self._model_id,
                requested_output_format=requested_output_format,
            ),
            json=payload,
            retry_policy=_OPENROUTER_IMAGE_RETRY_POLICY,
        )

    async def _generate_google(
        self,
        prompt: str,
        *,
        options: JsonObject,
        input_images: tuple[ImageInput, ...],
    ) -> ImageGenerationResult:
        """Render through Gemini ``generateContent``; source images ride as inline parts."""

        payload = _build_google_image_payload(prompt, options, input_images=input_images)
        endpoint = f"/models/{quote(self._model_id, safe='')}:generateContent"

        _LOGGER.debug(
            "Image generation request: url=%s%s model=%s inputs=%d",
            self._base_url,
            endpoint,
            self._model_id,
            len(input_images),
        )

        return await self.post_and_parse(
            endpoint,
            timeout=_GOOGLE_IMAGE_TIMEOUT,
            parse=lambda response: _parse_google_image_response(
                response.json(), model=self._model_id
            ),
            json=payload,
            headers=self._zen_google_headers if self._provider.id == "opencode-zen" else None,
            retry_policy=_GOOGLE_IMAGE_RETRY_POLICY,
        )

    async def _zen_google_headers(self) -> dict[str, str]:
        return {**self._provider.extra_headers, "x-goog-api-key": await self._credential_value()}

    async def _edit_openai(
        self,
        prompt: str,
        *,
        options: JsonObject,
        input_images: tuple[ImageInput, ...],
    ) -> ImageGenerationResult:
        form = _build_openai_image_edit_form(self._model_id, prompt, options)
        files = _openai_image_edit_files(input_images)
        requested_output_format = form.get("output_format")

        _LOGGER.debug(
            "Image edit request: url=%s%s model=%s inputs=%d",
            self._base_url,
            _OPENAI_IMAGES_EDITS_ENDPOINT,
            self._model_id,
            len(input_images),
        )

        return await self.post_and_parse(
            _OPENAI_IMAGES_EDITS_ENDPOINT,
            timeout=_DEFAULT_IMAGE_TIMEOUT,
            parse=lambda response: _parse_unified_image_response(
                response.json(),
                model=self._model_id,
                requested_output_format=requested_output_format,
            ),
            data=form,
            files=files,
            retry_policy=NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
        )

    async def _generate_openai(
        self,
        prompt: str,
        *,
        options: JsonObject,
    ) -> ImageGenerationResult:
        payload = _build_openai_image_payload(self._model_id, prompt, options)
        requested_output_format = payload.get("output_format")

        _LOGGER.debug(
            "Image generation request: url=%s%s model=%s",
            self._base_url,
            _OPENAI_IMAGES_GENERATIONS_ENDPOINT,
            self._model_id,
        )

        return await self.post_and_parse(
            _OPENAI_IMAGES_GENERATIONS_ENDPOINT,
            timeout=_DEFAULT_IMAGE_TIMEOUT,
            parse=lambda response: _parse_unified_image_response(
                response.json(),
                model=self._model_id,
                requested_output_format=requested_output_format,
            ),
            json=payload,
            retry_policy=NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
        )

    async def _generate_openai_codex_responses(
        self,
        prompt: str,
        *,
        options: JsonObject,
        input_images: tuple[ImageInput, ...],
    ) -> ImageGenerationResult:
        payload, requested_output_format = _build_openai_codex_image_payload(
            prompt,
            options,
            input_images=input_images,
        )

        _LOGGER.debug(
            "Image generation request: url=%s%s model=%s carrier=%s",
            self._base_url,
            CODEX_RESPONSES_ENDPOINT,
            self._model_id,
            _OPENAI_CODEX_IMAGE_CARRIER_MODEL,
        )

        return await self.post_and_parse(
            CODEX_RESPONSES_ENDPOINT,
            timeout=_OPENAI_CODEX_IMAGE_TIMEOUT,
            parse=lambda response: _parse_openai_codex_image_response(
                response.text,
                model=self._model_id,
                requested_output_format=requested_output_format,
            ),
            json=payload,
            headers=self._openai_codex_headers,
            retry_policy=NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
        )

    @override
    def _observe_json_response_usage(self, payload: Any) -> Mapping[str, Any] | None:
        if self._provider.adapter == "google" or self._provider.id == "opencode-zen":
            return _image_usage(payload) if isinstance(payload, Mapping) else None
        return super()._observe_json_response_usage(payload)

    @override
    async def _observe_response_usage(self, response: httpx.Response) -> Mapping[str, Any] | None:
        if self._connection.mode != CODEX_RESPONSES_MODE:
            return await super()._observe_response_usage(response)
        usage, failure = codex_response_usage(response.text)
        carrier = usage.get("response")
        if self._usage_observer is not None and isinstance(carrier, Mapping):
            await self._usage_observer.related(
                _OPENAI_CODEX_IMAGE_CARRIER_MODEL, carrier, failure=failure
            )
        primary = usage.get("image_gen")
        return primary if isinstance(primary, Mapping) else None

    async def _openai_codex_headers(self) -> dict[str, str]:
        credential = await self._credential_value()
        account_id = extract_chatgpt_account_id(credential)
        if account_id is None:
            raise ProviderAuthError(
                "OpenAI Subscription OAuth token is missing a ChatGPT account id; please reconnect"
            )
        headers = self._headers_from_credential(credential)
        headers["chatgpt-account-id"] = account_id
        headers.update(CODEX_EXTRA_HEADERS)
        return headers


def _build_openrouter_image_payload(
    model_id: str,
    prompt: str,
    options: JsonObject,
    *,
    input_images: tuple[ImageInput, ...] = (),
) -> JsonObject:
    """Build the OpenRouter unified image API request payload.

    Top-level parameters are taken from the known unified keys that are
    actually present in *options* — no defaults are invented for absent keys,
    so the provider's own defaults apply when the user has not pinned a
    value. Keys whose value is an empty placeholder (see
    :func:`core.providers.task_client.is_omittable_option`) are dropped so unset optional fields are
    not forwarded. ``provider_options`` becomes the nested
    ``provider.options`` object (provider-specific passthrough keys), and
    ``extra_options`` adds only fields not already authored by this builder.
    """

    payload: JsonObject = {
        "model": model_id,
        "prompt": prompt,
    }
    payload.update(image_options(options, _UNIFIED_IMAGE_KEYS))

    if input_images:
        payload["input_references"] = [
            {
                "type": "image_url",
                "image_url": {"url": image_data_url(image)},
            }
            for image in input_images
        ]

    provider_options = options.get(_PROVIDER_OPTIONS_KEY)
    if isinstance(provider_options, dict) and provider_options:
        payload["provider"] = {"options": provider_options}

    merge_extra_options(payload, options)
    return payload


def _build_openai_image_edit_form(
    model_id: str,
    prompt: str,
    options: JsonObject,
) -> dict[str, str]:
    """Build scalar multipart fields for OpenAI's image-edit endpoint."""

    payload: JsonObject = {"model": model_id, "prompt": prompt}
    payload.update(image_options(options, _OPENAI_IMAGE_EDIT_KEYS))
    merge_extra_options(payload, options)
    return {key: _multipart_form_value(value) for key, value in payload.items()}


def _multipart_form_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _openai_image_edit_files(input_images: tuple[ImageInput, ...]) -> list[tuple[str, Any]]:
    """Build OpenAI multipart file parts, using bracket notation for arrays."""

    field_name = "image" if len(input_images) == 1 else "image[]"
    return [(field_name, (image.filename, image.data, image.media_type)) for image in input_images]


def _build_openai_image_payload(
    model_id: str,
    prompt: str,
    options: JsonObject,
) -> JsonObject:
    """Build the OpenAI ``/v1/images/generations`` request payload.

    Only fields that are present in *options* with a non-empty value are
    included; no defaults are invented and empty placeholders are dropped
    (see :func:`core.providers.task_client.is_omittable_option`). ``n > 1`` is honored: the response
    ``data`` array is mapped to one image per element downstream, and
    ``ImageService.generate_artifacts`` already loops over the result to
    persist one artifact per image. ``extra_options`` adds only fields not
    already authored by this builder.
    """

    payload: JsonObject = {
        "model": model_id,
        "prompt": prompt,
    }
    payload.update(image_options(options, _OPENAI_IMAGE_KEYS))
    merge_extra_options(payload, options)
    return payload


def _parse_unified_image_response(
    payload: Any,
    *,
    model: str,
    requested_output_format: Any = None,
) -> ImageGenerationResult:
    """Extract images from OpenRouter, xAI and OpenAI inline image responses.

    The response shape is ``{"created": <int>, "data": [<entry>, ...],
    "usage": {...}}`` where each entry carries ``b64_json`` and optionally a
    ``media_type`` (vector outputs). Raster images are identified by signature.
    A requested SVG can omit its type when the root element confirms the format.
    """

    if not isinstance(payload, dict):
        raise ProviderError("Image response must be a JSON object", retryable=False)
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        raise ProviderError(
            "Image generation response contains no data",
            retryable=True,
        )

    images, failures = _decode_image_entries(
        data, field="b64_json", requested_output_format=requested_output_format
    )
    if not images:
        if any(isinstance(entry, dict) and entry.get("url") for entry in data):
            raise ProviderError(
                "Image generation returned URLs instead of inline bytes; set "
                "response_format='b64_json' in the task-model options.",
                retryable=False,
            )
        raise ProviderError(
            "Image generation response images could not be decoded",
            retryable=True,
        )

    return ImageGenerationResult(
        images=images,
        model=model,
        usage=_image_usage(payload),
        raw=payload,
        failures=failures,
    )
