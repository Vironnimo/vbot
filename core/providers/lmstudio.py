"""LM Studio provider adapter with native discovery and lazy model loading."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, cast, override

import httpx

from core.models.models import (
    REASONING_CONTROL_ON_OFF,
    Capabilities,
    Model,
    ReasoningCapabilities,
    text_embedding_capabilities,
)
from core.providers._local_load import learned_window, load_oom, request_floor
from core.providers.adapter import ModelLookup
from core.providers.credentials import PROVIDER_ACCESS_WORKERS
from core.providers.errors import CatalogEntrySkipped, NetworkError, ProviderError
from core.providers.http import (
    classify_http_status,
    decode_response_json,
    estimate_local_request_floor,
    transport_error_cause,
    wrap_network_error,
)
from core.providers.openai_compatible import OpenAICompatibleAdapter
from core.providers.providers import AuthConfig, ProviderConfig
from core.providers.token_getter import TokenGetter
from core.utils.retry import retry_async

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder
    from core.providers.http import ProviderHTTPTransportScope


NATIVE_MODELS_ENDPOINT = "/api/v1/models"
NATIVE_MODEL_LOAD_ENDPOINT = "/api/v1/models/load"
LMSTUDIO_METADATA_KEY = "lmstudio"
# Native ``GET /api/v1/models`` entry types: chat Models and embedding Models.
_LLM_TYPE = "llm"
_EMBEDDING_TYPE = "embedding"


class LMStudioAdapter(OpenAICompatibleAdapter):
    """Use LM Studio's OpenAI-compatible Chat wire and native model lifecycle API."""

    def __init__(
        self,
        config: ProviderConfig,
        token_getter: TokenGetter | str,
        base_url: str | None = None,
        auth_config: AuthConfig | None = None,
        model_lookup: ModelLookup | None = None,
        debug_recorder: ProviderDebugRecorder | None = None,
        *,
        connection_mode: str | None = None,
        http_transport: ProviderHTTPTransportScope | None = None,
        local_context_resolver: Callable[[str], int | None] | None = None,
        loaded_context_reporter: Callable[[str, int | None], None] | None = None,
        has_loaded_context: Callable[[str], bool] | None = None,
    ) -> None:
        """Bind the Connection; ``local_context_resolver`` and ``loaded_context_reporter`` are DI.

        ``local_context_resolver`` maps a Model id to the window vBot loads an
        unloaded Model with (the user's local setting or the local cap).
        ``loaded_context_reporter`` receives the window LM Studio reports for a
        Model's loaded instance, or ``None`` when no loaded instance reports
        one, each time the Adapter reads it before a request.
        """
        resolved_base_url = base_url or config.base_url
        self._native_base_url = _native_base_url(resolved_base_url)
        self._local_context_resolver = local_context_resolver
        self._loaded_context_reporter = loaded_context_reporter
        self._has_loaded_context = has_loaded_context
        self._loaded_context_windows: dict[str, int] = {}
        self._model_load_lock = asyncio.Lock()
        super().__init__(
            config,
            token_getter,
            _chat_base_url(resolved_base_url),
            auth_config,
            model_lookup,
            debug_recorder,
            connection_mode=connection_mode,
            http_transport=http_transport,
        )

    @classmethod
    @override
    def openai_compatible_base_url(cls, base_url: str) -> str:
        """LM Studio serves its OpenAI-compatible API under ``/v1``."""

        return _chat_base_url(base_url)

    @classmethod
    @override
    def normalize_catalog_entry(
        cls,
        raw: Mapping[str, Any],
        defaults: Mapping[str, Any] | None = None,
    ) -> Model:
        """Normalize one native ``GET /api/v1/models`` LLM or embedding entry."""

        del defaults
        model_type = raw.get("type")
        if model_type not in (_LLM_TYPE, _EMBEDDING_TYPE):
            raise CatalogEntrySkipped("LM Studio entry is neither a chat nor an embedding model")

        model_id = raw.get("key")
        if not isinstance(model_id, str) or not model_id:
            raise ProviderError("LM Studio model entry has no key", retryable=False)

        display_name = raw.get("display_name")
        name = display_name if isinstance(display_name, str) and display_name else model_id
        architecture = raw.get("architecture")
        family = architecture if isinstance(architecture, str) else ""
        context_window = _positive_int(raw.get("max_context_length"))
        metadata = {LMSTUDIO_METADATA_KEY: {"local": True}}
        if model_type == _EMBEDDING_TYPE:
            return Model(
                model_id=model_id,
                name=name,
                capabilities=text_embedding_capabilities(),
                context_window=context_window,
                max_output_tokens=None,
                family=family,
                metadata=metadata,
            )

        raw_capabilities = raw.get("capabilities")
        capabilities = raw_capabilities if isinstance(raw_capabilities, Mapping) else {}
        raw_reasoning = capabilities.get("reasoning")
        reasoning = raw_reasoning if isinstance(raw_reasoning, Mapping) else {}
        allowed_options = reasoning.get("allowed_options")
        reasoning_options = (
            {option for option in allowed_options if isinstance(option, str)}
            if isinstance(allowed_options, list)
            else set()
        )
        supports_reasoning = "on" in reasoning_options
        supports_vision = capabilities.get("vision") is True

        return Model(
            model_id=model_id,
            name=name,
            capabilities=Capabilities(
                vision=supports_vision,
                tools=capabilities.get("trained_for_tool_use") is True,
                json_mode=False,
                reasoning=ReasoningCapabilities(
                    supported=supports_reasoning,
                    control=REASONING_CONTROL_ON_OFF if supports_reasoning else None,
                ),
                input_modalities=("text", "image") if supports_vision else ("text",),
                output_modalities=("text",),
            ),
            context_window=context_window,
            max_output_tokens=None,
            family=family,
            metadata=metadata,
        )

    @override
    async def send(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        await self._ensure_model_loaded(model_id, messages, kwargs)
        return await super().send(messages, model_id=model_id, **kwargs)

    @override
    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> AsyncGenerator[dict[str, Any]]:
        await self._ensure_model_loaded(model_id, messages, kwargs)
        async with aclosing(
            cast(
                AsyncGenerator[dict[str, Any]],
                super().stream(messages, model_id=model_id, **kwargs),
            )
        ) as events:
            async for event in events:
                yield event

    @override
    def reported_context_window(self, model_id: str) -> int | None:
        """The served window, else the cold-load recommendation or the stated hard limit."""

        loaded = self._loaded_context_windows.get(model_id.split("::", 1)[0])
        if loaded is not None:
            return loaded
        configured = (
            self._local_context_resolver(model_id.split("::", 1)[0])
            if self._local_context_resolver
            else None
        )
        learned = learned_window(self.wire, model_id.split("::", 1)[0], configured)
        stated = super().reported_context_window(model_id)
        return min(learned, stated) if learned and stated else learned or stated

    @override
    async def refresh_admission_context(self, model_id: str) -> None:
        """Verify a previous native reading before it can compact a new Chat request."""
        bare = model_id.split("::", 1)[0]
        if bare not in self._loaded_context_windows and not (
            self._has_loaded_context and self._has_loaded_context(bare)
        ):
            return
        async with self._model_load_lock:
            try:
                instances = await self._loaded_instances(bare)
            except ProviderError, NetworkError:
                # Keep the last confirmed value. The normal request handles an
                # unavailable server through the Model-step error/fallback path.
                return
            self._record_loaded_context_window(bare, _loaded_context_length(instances))

    @override
    def admission_context_window(self, model_id: str) -> int | None:
        loaded = self._loaded_context_windows.get(model_id.split("::", 1)[0])
        return loaded if loaded is not None else super().reported_context_window(model_id)

    @override
    def _request_context_window(self, model_id: str) -> int:
        """The reported window, else the one vBot loads the Model with."""

        reported = self.admission_context_window(model_id)
        if reported is not None:
            return reported
        if self._local_context_resolver is not None:
            configured = self._local_context_resolver(model_id.split("::", 1)[0])
            if configured is not None:
                return configured
        return super()._request_context_window(model_id)

    async def _ensure_model_loaded(
        self, model_id: str, messages: list[dict[str, Any]], options: Mapping[str, Any]
    ) -> None:
        """Reuse a loaded instance, or load one; then record the window it reports.

        A loaded instance is used as it is, whatever the local setting says:
        its reported ``context_length`` is the window LM Studio serves. Only a
        Model that is not loaded is loaded with the resolved local window, and
        the new instance is read back for the window LM Studio applied.
        """
        bare_model_id = model_id.split("::", 1)[0]

        def estimate_floor() -> int | None:
            payload = self._build_payload(messages, model_id, **options)
            return request_floor(self, model_id, messages, options, payload)

        async with self._model_load_lock:
            instances = await self._loaded_instances(bare_model_id)
            if not instances:
                # Forget the window of an instance that is gone before resolving
                # the one to load with, so the local setting decides again.
                self._record_loaded_context_window(bare_model_id, None)
                payload: dict[str, Any] = {"model": bare_model_id}
                configured = (
                    await PROVIDER_ACCESS_WORKERS.run(self._local_context_resolver, bare_model_id)
                    if self._local_context_resolver
                    else None
                )
                learned = learned_window(self.wire, bare_model_id, configured)
                floor = None
                if configured:
                    payload["context_length"] = configured
                if configured and learned and learned < configured:
                    floor = await estimate_local_request_floor(estimate_floor)
                    if floor is not None and learned >= floor:
                        payload["context_length"] = learned
                for attempt in range(3):
                    try:
                        await self._load_native_model(payload)
                        break
                    except ProviderError as error:
                        if (
                            not configured
                            or attempt == 2
                            or not load_oom(error, load_endpoint=True)
                        ):
                            raise
                        if floor is None:
                            floor = await estimate_local_request_floor(estimate_floor)
                        if floor is None:
                            raise
                        current = payload["context_length"]
                        candidate = max(current // 2, floor)
                        if candidate >= current:
                            raise
                        payload["context_length"] = candidate
                instances = await self._loaded_instances(bare_model_id)
                if not instances:
                    raise ProviderError(
                        f"LM Studio reported no loaded instance of '{bare_model_id}' after loading",
                        retryable=False,
                    )
                served = _loaded_context_length(instances)
                if floor is not None and (served is None or served < floor):
                    self._record_loaded_context_window(bare_model_id, served)
                    raise ProviderError(
                        f"LM Studio's loaded instance of '{bare_model_id}' "
                        f"reports {served!r} tokens for a request needing {floor}",
                        retryable=False,
                    )
                if configured and attempt and served and served < configured:
                    self.wire.remember_route(
                        bare_model_id, "load_window", served, setting=configured
                    )
            else:
                served = _loaded_context_length(instances)
            self._record_loaded_context_window(bare_model_id, served)

    def _record_loaded_context_window(self, model_id: str, window: int | None) -> None:
        if window is None:
            self._loaded_context_windows.pop(model_id, None)
        else:
            self._loaded_context_windows[model_id] = window
        if self._loaded_context_reporter is not None:
            self._loaded_context_reporter(model_id, window)

    async def _loaded_instances(self, model_id: str) -> list[Mapping[str, Any]]:
        """Only a valid empty list confirms that a cold load is needed."""

        async def _request() -> list[Mapping[str, Any]]:
            try:
                response = await self._client.get(
                    f"{self._native_base_url}{NATIVE_MODELS_ENDPOINT}"
                )
            except httpx.TransportError as exc:
                raise wrap_network_error(exc) from transport_error_cause(exc)
            _classify_lmstudio_response(response, idempotent=True)
            payload = decode_response_json(response, "LM Studio")
            models = payload.get("models")
            if not isinstance(models, list):
                raise ProviderError("LM Studio models response has no models list", retryable=False)
            for model in models:
                if isinstance(model, Mapping) and model.get("key") == model_id:
                    instances = model.get("loaded_instances")
                    if not isinstance(instances, list) or not all(
                        isinstance(instance, Mapping) for instance in instances
                    ):
                        raise ProviderError(
                            "LM Studio returned an invalid loaded_instances list",
                            retryable=False,
                        )
                    return instances
            # A complete listing can confirm removal. An unidentifiable
            # record might be the requested Model, so keep the last reading.
            if not all(
                isinstance(entry, Mapping)
                and isinstance(entry.get("key"), str)
                and entry["key"].strip()
                for entry in models
            ):
                raise ProviderError(
                    f"LM Studio returned an incomplete Model list. "
                    f"Refresh it to check whether '{model_id}' is installed.",
                    retryable=False,
                )
            self._record_loaded_context_window(model_id, None)
            raise ProviderError(
                f"LM Studio model '{model_id}' is not installed",
                retryable=False,
            )

        return await retry_async(_request)

    async def _load_native_model(self, payload: Mapping[str, Any]) -> None:
        try:
            response = await self._client.post(
                f"{self._native_base_url}{NATIVE_MODEL_LOAD_ENDPOINT}",
                json=dict(payload),
            )
        except httpx.TransportError as exc:
            raise wrap_network_error(exc) from transport_error_cause(exc)
        _classify_lmstudio_response(response, idempotent=False)
        decode_response_json(response, "LM Studio")


def _classify_lmstudio_response(response: httpx.Response, *, idempotent: bool) -> None:
    if response.status_code < 400:
        return
    detail = f"{response.status_code} {response.text}".strip()
    classify_http_status(
        response.status_code,
        idempotent=idempotent,
        detail=detail,
        response_headers=response.headers,
    )


def _positive_int(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


def _loaded_context_length(instances: list[Mapping[str, Any]]) -> int | None:
    """The ``context_length`` LM Studio reports for the Model's loaded instances.

    Each entry of ``loaded_instances`` carries the window it was loaded with in
    ``config.context_length``. With several instances any of them may serve a
    request, so the smallest reported window holds; ``None`` when none reports one.
    """
    windows = [
        window
        for instance in instances
        if isinstance(config := instance.get("config"), Mapping)
        and (window := _positive_int(config.get("context_length"))) is not None
    ]
    return min(windows) if windows else None


def _chat_base_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def _native_base_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base.removesuffix("/v1")
