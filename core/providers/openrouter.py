"""OpenRouter provider adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import replace
from typing import Any, ClassVar, Literal, cast, override
from urllib.parse import quote

import httpx

from core.models.models import (
    Capabilities,
    Model,
)
from core.providers._chat_completions_catalog import (
    _parse_optional_int,
    _read_mapping,
    _read_string,
    _read_string_list,
)
from core.providers._openrouter_catalog import (
    _image_catalog_model,
    _normalize_task_parameters,
    _normalize_video_options,
    _openrouter_reasoning,
    _openrouter_runtime_metadata,
    _openrouter_task_types,
    _passthrough_from_detail,
    _read_optional_string_list,
    _speech_catalog_model,
    _task_catalog_pricing,
    _video_catalog_model,
)
from core.providers._openrouter_constants import (
    _IMAGE_DETAIL_CONCURRENCY,
    _LOGGER,
    _OPENROUTER_SHARED_POLICY_STATUSES,
    IMAGE_MODELS_ENDPOINT,
    MAX_REASONING_PARAGRAPH_NEWLINES,
    OPENROUTER_CACHE_BREAKPOINT_LIMIT,
    OPENROUTER_CACHE_CONTROL_EPHEMERAL,
    OPENROUTER_MAX_HISTORY_CACHE_BREAKPOINTS,
    OPENROUTER_RESPONSES_ENDPOINT,
    REASONING_NEWLINE_RUN_PATTERN,
    VIDEO_MODELS_ENDPOINT,
)
from core.providers._openrouter_policy import (
    _apply_openrouter_prompt_caching,
    _collapse_reasoning_delta_texts,
    _collapse_reasoning_newline_runs,
    _openrouter_accounting_chunk,
    _openrouter_error,
    _openrouter_provider_preferences,
    _openrouter_rejection,
    _openrouter_routing_options,
    _openrouter_status_error_payload,
    openrouter_budget_error,
)
from core.providers._responses_output import _extract_responses_usage
from core.providers._responses_profile import (
    RESPONSES_DOCUMENT_TYPES,
    RESPONSES_REASONING_FIELDS,
    profile_responses_policy,
    take_reasoning_renderer,
)
from core.providers._responses_wire import (
    ResponsesStreamState,
    build_responses_payload,
    estimate_responses_input_tokens,
    normalize_responses_response,
    responses_returned_reasoning,
    stream_responses_sse,
)
from core.providers._wire_learning import (
    FailureUsageDelta,
    RepairedResponse,
    buffered_usage,
    execute_learning_from_rejections,
    stream_learning_from_rejections,
)
from core.providers.errors import CatalogEntrySkipped, NetworkError, ProviderPartialResponseError
from core.providers.http import (
    PreparedRequest,
    classify_http_status,
    connect_streaming_with_retry,
    decode_response_json,
    format_http_error_detail,
    post_json_with_retry,
    wrap_network_error,
)
from core.providers.openai_compatible import (
    OpenAICompatibleAdapter,
)
from core.providers.providers import ConnectionConfig
from core.providers.wire_profile import Protocol
from core.settings.settings import parse_openrouter_routing
from core.usage import request_token_count
from core.utils.retry import retry_async

__all__ = [
    "IMAGE_MODELS_ENDPOINT",
    "MAX_REASONING_PARAGRAPH_NEWLINES",
    "OPENROUTER_CACHE_BREAKPOINT_LIMIT",
    "OPENROUTER_CACHE_CONTROL_EPHEMERAL",
    "OPENROUTER_MAX_HISTORY_CACHE_BREAKPOINTS",
    "OPENROUTER_RESPONSES_ENDPOINT",
    "OpenRouterAdapter",
    "REASONING_NEWLINE_RUN_PATTERN",
    "VIDEO_MODELS_ENDPOINT",
]


def _openrouter_usage_extras(raw: Any) -> dict[str, Any]:
    """Report what the user pays for one request, in USD (OpenRouter credits).

    ``cost`` is OpenRouter's charge. For a BYOK request (``is_byok: true``) that
    is only OpenRouter's fee, while the upstream Provider bills
    ``cost_details.upstream_inference_cost`` to the user's own key, so the two
    are added. Otherwise ``cost`` already includes upstream inference and the
    upstream amount is never added. A missing or invalid upstream amount leaves
    ``cost`` alone.
    """
    from core.models.pricing import nonnegative_amount

    if not isinstance(raw, Mapping):
        return {}
    extras: dict[str, Any] = {}
    cost = nonnegative_amount(raw.get("cost"))
    if cost is not None:
        details = raw.get("cost_details")
        if raw.get("is_byok") is True and isinstance(details, Mapping):
            upstream = nonnegative_amount(details.get("upstream_inference_cost"))
            if upstream is not None:
                cost += upstream
        extras["reported_cost_usd"] = cost
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = raw.get(key)
        if (
            isinstance(details, Mapping)
            and (write := request_token_count(details.get("cache_write_tokens"))) is not None
        ):
            extras["cache_write_tokens"] = write
            break
    return extras


class OpenRouterAdapter(OpenAICompatibleAdapter):
    """OpenAI-compatible adapter with OpenRouter-specific behavior."""

    WIRE_PROTOCOLS: ClassVar[tuple[Protocol, ...]] = ("chat_completions", "responses")

    def __init__(
        self,
        *args: Any,
        routing: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._routing = parse_openrouter_routing(routing or {})

    @override
    async def send(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Send through the Model's wire: Chat Completions or stateless Responses."""

        if not self._uses_responses(model_id):
            return await super().send(messages, model_id=model_id, **kwargs)
        request_headers = self._stable_request_headers(model_id, kwargs)

        def build() -> dict[str, Any]:
            return self._build_openrouter_responses_payload(
                messages,
                model_id=model_id,
                **self._request_kwargs_with_defaults(kwargs),
            )

        response = await execute_learning_from_rejections(
            lambda request: self._post_responses_json(request, request_headers=request_headers),
            self._request_plan(messages, model_id, build),
            wire=self.wire,
            model_id=model_id,
            provider_label=self._config.id,
        )
        if responses_returned_reasoning(response):
            self.wire.observe_reasoning_returned(model_id)
        return response

    @override
    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> AsyncGenerator[dict[str, Any]]:
        """Stream through the Model's wire: Chat Completions or stateless Responses."""

        if not self._uses_responses(model_id):
            async with aclosing(
                cast(
                    AsyncGenerator[dict[str, Any]],
                    super().stream(messages, model_id=model_id, **kwargs),
                )
            ) as deltas:
                async for delta in deltas:
                    yield delta
            return
        request_headers = self._stable_request_headers(model_id, kwargs)

        def build() -> dict[str, Any]:
            return self._build_openrouter_responses_payload(
                messages,
                model_id=model_id,
                stream=True,
                **self._request_kwargs_with_defaults(kwargs),
            )

        async with aclosing(
            stream_learning_from_rejections(
                lambda request: self._stream_responses(request, request_headers=request_headers),
                self._request_plan(messages, model_id, build),
                wire=self.wire,
                model_id=model_id,
                provider_label=self._config.id,
            )
        ) as deltas:
            async for delta in deltas:
                yield delta

    @override
    def _check_buffered_response(self, response: Mapping[str, Any]) -> None:
        if error := _openrouter_error(response):
            # The Responses decoder accepts Chat token aliases on gateway wires.
            usage = _extract_responses_usage(response.get("usage"), _openrouter_usage_extras)
            if usage and (usage.get("output_tokens") or usage.get("reasoning_tokens")):
                # Generation started even if the gateway omitted its partial text.
                error = ProviderPartialResponseError(str(error))
            error.failure_usage = usage
            raise error

    @override
    def normalize_response(
        self,
        response: dict[str, Any],
        *,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        """Normalize either OpenRouter endpoint family."""

        self._check_buffered_response(response)
        if isinstance(response.get("output"), list):
            normalized = normalize_responses_response(
                response, usage_extras=_openrouter_usage_extras
            )
        else:
            normalized = super().normalize_response(response, model_id=model_id)
            if extras := _openrouter_usage_extras(response.get("usage")):
                normalized.setdefault("usage", {}).update(extras)
        if isinstance(response, RepairedResponse):
            normalized["usage"] = buffered_usage(response.failed_usage, normalized.get("usage"))
        reasoning = normalized.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            # Non-streaming counterpart of the streamed newline-run collapse:
            # a complete response has no delta boundaries, so one pass suffices.
            normalized["reasoning"] = _collapse_reasoning_newline_runs(reasoning, None)
        return normalized

    def _uses_responses(self, model_id: str) -> bool:
        """Whether the wire profile routes ``model_id`` to stateless Responses."""

        return self.wire_profile(model_id).protocol == "responses"

    @override
    def _normalize_stream_chunk(
        self,
        raw_chunk: dict[str, Any],
        tool_call_slots: set[int],
        normalization_state: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        error = _openrouter_error(raw_chunk)
        if error is not None and not raw_chunk.get("usage"):
            raise error
        # A failed frame may still report a charge. Its empty choice is
        # not a terminal success, even when it carries a finish reason.
        chunk = (
            {"usage": raw_chunk["usage"]}
            if error is not None
            else _openrouter_accounting_chunk(raw_chunk, normalization_state)
        )
        normalized = super()._normalize_stream_chunk(
            chunk,
            tool_call_slots,
            normalization_state=normalization_state,
        )
        deltas = _collapse_reasoning_delta_texts(normalized, normalization_state)
        if raw_chunk.get("usage") is not None and (
            extras := _openrouter_usage_extras(raw_chunk["usage"])
        ):
            for delta in deltas:
                if delta.get("type") == "usage":
                    delta.update(extras)
                    break
            else:
                deltas.append({"type": "usage", **extras})
        if error is not None:
            for delta in deltas:
                # Only Provider errors can be intercepted by rejection learning.
                yield delta if isinstance(error, NetworkError) else FailureUsageDelta(delta)
            raise error
        yield from deltas

    @override
    def _classify_http_status(
        self,
        status_code: int,
        *,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None:
        if status_code >= 400 and status_code not in _OPENROUTER_SHARED_POLICY_STATUSES:
            payload = _openrouter_status_error_payload(detail)
            if payload is not None:
                if status_code in {402, 403}:
                    budget_error = openrouter_budget_error(
                        status_code, payload["error"], detail, response_headers
                    )
                    if budget_error is not None:
                        raise budget_error
                elif classified := _openrouter_error(payload):
                    if not isinstance(classified, NetworkError):
                        classified.status_code = status_code
                    raise classified
        super()._classify_http_status(status_code, detail=detail, response_headers=response_headers)

    @override
    def estimate_request_input_tokens(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model_id: str,
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> int:
        profile = self.wire_profile(model_id)
        if profile.protocol == "responses":
            return estimate_responses_input_tokens(
                [dict(message) for message in messages],
                model_id=model_id,
                tools=tools,
                policy=profile_responses_policy(profile, self._catalog_model(model_id)),
            )
        return super().estimate_request_input_tokens(messages, model_id=model_id, tools=tools)

    def _build_openrouter_responses_payload(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        session_id = kwargs.pop("session_id", None)
        profile = self.wire_profile(model_id)
        reasoning_renderer = take_reasoning_renderer(profile, kwargs)
        payload = build_responses_payload(
            messages,
            model_id=model_id,
            policy=profile_responses_policy(profile, self._catalog_model(model_id)),
            stream=stream,
            document_media_types=profile.media.types & RESPONSES_DOCUMENT_TYPES,
            reasoning_renderer=reasoning_renderer,
            output_limit=lambda request_kwargs: self._apply_model_output_limit(
                request_kwargs, model_id, messages
            ),
            **kwargs,
        )
        payload["store"] = False
        if isinstance(session_id, str) and session_id:
            payload["session_id"] = session_id
        rules = profile.request
        rules.apply_body(payload)
        # Configured or learned parameter rules; the reasoning fields are
        # the dialect's own output.
        rules.shape_parameters(
            payload,
            reasoning_active="reasoning" in payload,
            protected=RESPONSES_REASONING_FIELDS,
            provider_label=self._config.name,
        )
        provider_preferences = _openrouter_provider_preferences(self._routing, model_id)
        if provider_preferences:
            payload["provider"] = provider_preferences
        return payload

    def _catalog_model(self, model_id: str) -> Model | None:
        if self._model_lookup is None:
            return None
        return self._model_lookup(model_id.split("::", 1)[0])

    async def _post_responses_json(
        self,
        request: PreparedRequest,
        *,
        request_headers: Mapping[str, str],
    ) -> dict[str, Any]:
        response = await post_json_with_retry(
            self._client,
            OPENROUTER_RESPONSES_ENDPOINT,
            request,
            build_headers=lambda: self._responses_attempt_headers(request, request_headers),
            handle_error_status=self._handle_responses_error_status,
            provider_context="OpenRouter Responses",
        )
        self._check_buffered_response(response)
        return response

    async def _stream_responses(
        self,
        request: PreparedRequest,
        *,
        request_headers: Mapping[str, str],
    ) -> AsyncGenerator[dict[str, Any]]:
        response = await self._connect_responses_stream(request, request_headers=request_headers)
        state = ResponsesStreamState(
            lenient_unknown_errors=True,
            usage_extras=_openrouter_usage_extras,
            classify_rejection=_openrouter_rejection,
        )
        newline_state: dict[str, Any] = {}
        async with aclosing(stream_responses_sse(response, state)) as deltas:
            async for delta in deltas:
                for normalized in _collapse_reasoning_delta_texts((delta,), newline_state):
                    yield normalized

    async def _connect_responses_stream(
        self,
        request: PreparedRequest,
        *,
        request_headers: Mapping[str, str],
    ) -> httpx.Response:
        return await connect_streaming_with_retry(
            self._client,
            OPENROUTER_RESPONSES_ENDPOINT,
            request,
            build_headers=lambda: self._responses_attempt_headers(request, request_headers),
            handle_error_status=self._handle_responses_error_status,
        )

    async def _responses_attempt_headers(
        self, request: PreparedRequest, request_headers: Mapping[str, str]
    ) -> dict[str, str]:
        headers = await self._build_headers()
        headers.update(request.headers)
        headers.update(request_headers)
        return headers

    def _handle_responses_error_status(
        self, status_code: int, error_body: str, response_headers: httpx.Headers
    ) -> None:
        self._classify_http_status(
            status_code,
            detail=format_http_error_detail(status_code, error_body),
            response_headers=response_headers,
        )

    @override
    def request_context_kwargs(
        self,
        *,
        agent_id: str,
        session_id: str,
        project_id: str | None = None,
        prompt_cache_affinity_id: str | None = None,
        session_generation_id: str | None = None,
        request_kind: Literal["chat", "compaction", "utility"] = "chat",
    ) -> dict[str, Any]:
        """Pin OpenRouter routing to one cache lineage without leaking its address."""

        del session_generation_id, request_kind
        scope: list[str | None] = (
            ["prompt-cache-affinity", prompt_cache_affinity_id]
            if prompt_cache_affinity_id is not None
            else ["session", project_id, agent_id, session_id]
        )
        address = json.dumps(scope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(address).hexdigest()
        return {"session_id": f"vbot-{digest}"}

    async def routing_provider_options(self, model_id: str | None = None) -> list[dict[str, str]]:
        """Return selectable OpenRouter base providers or one Model's endpoints."""

        endpoint = f"/models/{quote(model_id, safe='/')}/endpoints" if model_id else "/providers"

        async def _fetch() -> dict[str, Any]:
            try:
                response = await self._client.get(endpoint, headers=await self._build_headers())
            except httpx.TransportError as exc:
                raise wrap_network_error(exc) from exc
            detail = f"{response.status_code} {response.text}".strip()
            classify_http_status(
                response.status_code,
                idempotent=True,
                detail=detail,
                response_headers=response.headers,
            )
            return decode_response_json(response, "OpenRouter routing catalog")

        payload = await retry_async(_fetch)
        return _openrouter_routing_options(payload, model_specific=bool(model_id))

    @classmethod
    def discovery_params(cls, *, connection: ConnectionConfig | None = None) -> dict[str, str]:
        """Fetch all supported outputs together. The default listing is text only."""
        return {
            "output_modalities": "text,transcription,speech,image,audio,video,embeddings,decisions"
        }

    @classmethod
    async def discover_task_models(
        cls,
        normalized_models: Mapping[str, Model],
        fetch_json: Callable[[str], Awaitable[Any]],
    ) -> dict[str, Model]:
        """Discover media models and their typed option schemas.

        Fetches the dedicated image API catalog plus the per-model endpoint
        details and projects them into ``capabilities.task_options`` under the
        ``image_generation`` key: the typed ``parameters`` schema from the
        list entry and the per-provider ``passthrough`` key lists from the
        endpoint records. Models already discovered through ``/models`` are
        returned enriched; image-API-only entries become new minimal models
        (no context window, no chat capabilities) so they still appear as
        image-generation targets.
        """

        task_payloads = await asyncio.gather(
            fetch_json(IMAGE_MODELS_ENDPOINT),
            fetch_json(VIDEO_MODELS_ENDPOINT),
            fetch_json("/audio/speech/models"),
            return_exceptions=True,
        )
        catalogs: list[list[Any]] = []
        available = False
        for name, payload in zip(("Image", "Video", "Speech"), task_payloads, strict=True):
            if isinstance(payload, BaseException) and not isinstance(payload, Exception):
                raise payload
            data = payload.get("data") if isinstance(payload, Mapping) else None
            if isinstance(data, list):
                catalogs.append(data)
                available = True
            else:
                _LOGGER.warning(
                    "%s model catalog unavailable: %s",
                    name,
                    payload if isinstance(payload, Exception) else "missing data list",
                )
                catalogs.append([])
        if not available:
            raise ValueError("No OpenRouter media model catalog returned a data list")
        entries, video_entries, speech_entries = catalogs

        valid_entries = [
            entry
            for entry in entries
            if isinstance(entry, Mapping) and isinstance(entry.get("id"), str) and entry.get("id")
        ]

        semaphore = asyncio.Semaphore(_IMAGE_DETAIL_CONCURRENCY)

        async def _fetch_detail(model_id: str) -> Any:
            async with semaphore:
                return await fetch_json(f"{IMAGE_MODELS_ENDPOINT}/{model_id}/endpoints")

        details = await asyncio.gather(
            *(_fetch_detail(entry["id"]) for entry in valid_entries),
            return_exceptions=True,
        )

        discovered: dict[str, Model] = {}
        for entry, detail in zip(valid_entries, details, strict=True):
            model_id = entry["id"]
            if isinstance(detail, BaseException) and not isinstance(detail, Exception):
                raise detail
            if isinstance(detail, Exception):
                _LOGGER.warning("Image endpoint detail fetch failed for '%s': %s", model_id, detail)
                detail = None

            image_options: dict[str, Any] = {}
            parameters = _normalize_task_parameters(entry.get("supported_parameters"))
            if parameters:
                image_options["parameters"] = parameters
            passthrough = _passthrough_from_detail(detail)
            if passthrough:
                image_options["passthrough"] = passthrough

            existing = normalized_models.get(model_id)
            if existing is not None:
                if not image_options:
                    continue
                merged_task_options = dict(existing.capabilities.task_options)
                merged_task_options["image_generation"] = image_options
                discovered[model_id] = replace(
                    existing,
                    capabilities=replace(
                        existing.capabilities,
                        task_options=merged_task_options,
                    ),
                )
                continue
            discovered[model_id] = _image_catalog_model(entry, image_options)

        for entry in video_entries:
            if (
                not isinstance(entry, Mapping)
                or not isinstance(entry.get("id"), str)
                or not entry.get("id")
            ):
                continue
            model_id = entry["id"]
            video_options = _normalize_video_options(entry)
            existing = discovered.get(model_id) or normalized_models.get(model_id)
            if existing is not None:
                merged_task_options = dict(existing.capabilities.task_options)
                if video_options:
                    merged_task_options["video_generation"] = video_options
                discovered[model_id] = replace(
                    existing,
                    capabilities=replace(
                        existing.capabilities,
                        task_options=merged_task_options,
                    ),
                )
                continue
            discovered[model_id] = _video_catalog_model(entry, video_options)
        for entry in speech_entries:
            if not isinstance(entry, Mapping) or not isinstance(model_id := entry.get("id"), str):
                continue
            existing = discovered.get(model_id) or normalized_models.get(model_id)
            if existing is not None and "text_to_speech" in existing.capabilities.task_types:
                discovered[model_id] = _speech_catalog_model(entry, existing)
        return discovered

    @classmethod
    @override
    def normalize_catalog_entry(
        cls,
        raw: Mapping[str, Any],
        defaults: Mapping[str, Any] | None = None,
    ) -> Model:
        """Normalize one OpenRouter ``/models`` entry into a vBot ``Model``."""

        # Authenticated listings can include private account configurations.
        # They must not be published as Models in the shared catalog.
        model_id = _read_string(raw, "id")
        if "@preset/" in model_id:
            raise CatalogEntrySkipped("OpenRouter Presets belong to the Account")
        endpoints = raw.get("endpoints")
        if endpoints == ["/api/v1/batches"]:
            raise CatalogEntrySkipped("OpenRouter exposes this Model only through its Batch API")
        if endpoints == ["/api/alpha/extractions"]:
            # The catalog also labels extraction-only Models as Decisions.
            raise CatalogEntrySkipped("This Model only supports OpenRouter's Extractions API")
        architecture = _read_mapping(raw, "architecture")
        top_provider = _read_mapping(raw, "top_provider")
        supported_parameters = _read_string_list(raw, "supported_parameters")
        input_modalities = _read_string_list(architecture, "input_modalities")
        output_modalities = (
            _read_string_list(architecture, "output_modalities")
            if "output_modalities" in architecture
            else ["text"]
        )
        # OpenRouter publishes ``supported_voices`` as a top-level array of
        # plain voice-id strings on TTS-capable models (and empty/present on
        # other models). Defensive default keeps the field safe to read for
        # every model entry — providers omit it, not raise, when irrelevant.
        supported_voices = _read_optional_string_list(raw, "supported_voices")
        task_types = _openrouter_task_types(raw, input_modalities, output_modalities)

        return Model(
            model_id=model_id,
            name=_read_string(raw, "name"),
            capabilities=Capabilities(
                vision="image" in input_modalities,
                tools="tools" in supported_parameters,
                json_mode=(
                    "response_format" in supported_parameters
                    or "structured_outputs" in supported_parameters
                ),
                reasoning=_openrouter_reasoning(supported_parameters, raw.get("reasoning")),
                input_modalities=tuple(input_modalities),
                output_modalities=tuple(output_modalities),
                supported_parameters=tuple(supported_parameters),
                supported_voices=tuple(supported_voices),
                task_types=task_types,
            ),
            # OpenRouter reports ``context_length: 0`` for non-chat models
            # (transcription, image/video generation). A ``0`` is no usable
            # window, so it normalizes to ``None`` (honest "unknown") rather than
            # a fake fact; the read-side default chain fills it at use time.
            context_window=_parse_optional_int(raw.get("context_length")) or None,
            max_output_tokens=_parse_optional_int(top_provider.get("max_completion_tokens")),
            metadata=_openrouter_runtime_metadata(architecture),
            pricing=_task_catalog_pricing(model_id, raw, output_modalities),
        )

    @override
    def _prepare_stream_payload(self, payload: dict[str, Any]) -> None:
        """OpenRouter always includes Usage and deprecates the opt-in flag."""
        payload["stream"] = True

    @override
    def _build_payload(
        self,
        messages: list[dict[str, Any]],
        model_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Build a Chat Completions payload plus cache markers and routing preferences."""

        payload = super()._build_payload(messages, model_id, **kwargs)
        # Cache stable prefixes last, after every other payload mutation, so the
        # markers land on the final messages that go on the wire.
        if self.wire_profile(model_id).request.prompt_cache == "anthropic_breakpoints":
            _apply_openrouter_prompt_caching(payload)
        provider_preferences = _openrouter_provider_preferences(self._routing, model_id)
        if provider_preferences:
            payload["provider"] = provider_preferences
        return payload
