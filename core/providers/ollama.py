"""Ollama provider adapters.

Local ``ollama`` speaks the native ``/api/chat`` wire. Direct ``ollama-cloud``
chat uses Ollama's OpenAI-compatible ``/v1/chat/completions`` wire because that
route reliably returns model reasoning and accepts the documented
``reasoning_effort`` control. Both Providers still share Ollama's native
``/api/tags`` and ``/api/show`` discovery contract, and account usage remains a
separate native ``/api/balance`` concern.

Key wire facts (verified live against Ollama 0.24.0 on 2026-07-07):

- Non-streaming: ``POST /api/chat`` with ``"stream": false`` returns one JSON
  object with ``message`` (``content``, optional ``thinking``, optional
  ``tool_calls``), ``done_reason``, and usage counters
  ``prompt_eval_count``/``eval_count``. When present, ``prompt_eval_cached_count``
  is the cached subset of the input.
- Streaming: ``"stream": true`` returns **NDJSON lines** (one JSON object per
  line, not SSE); the final line has ``"done": true`` plus usage counters.
- Tool-call ``function.arguments`` is a JSON **object**, not a string (unlike
  OpenAI). vBot's canonical arguments are also a dict, so the mapping is direct.
- Sampling/runtime parameters ride under ``options`` (``temperature``,
  ``num_predict``, ``num_ctx``, …).
- Reasoning uses Ollama's ``think`` Boolean/level control; ``capabilities``
  containing ``"thinking"`` (from ``POST /api/show``) marks support and the
  Model DB supplies any Provider-specific effort ladder.
- Catalog discovery: ``GET /api/tags`` lists available Models; a local proxy's
  Cloud Models are recognized by ``remote_host`` (the ``:cloud`` suffix is
  convention, ``remote_host`` is the fact), while direct Cloud scope is known
  from its Connection. Capabilities and theoretical context come from
  ``POST /api/show`` per Model (the discovery enrichment hook)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar, Self, override

import httpx

from core.models.models import Model
from core.providers._chat_completions_constants import OUTPUT_LIMIT_PARAMETER_NAMES
from core.providers._local_load import learned_window, request_floor
from core.providers._ollama_catalog import (
    _capability_names,
    _enrich_from_show,
    _ollama_capabilities,
    _positive_int,
)
from core.providers._ollama_cloud import (
    OllamaCloudAdapter,
)
from core.providers._ollama_constants import (
    _LOGGER,
    _OPTION_KWARG_MAP,
    _SHOW_DETAIL_CONCURRENCY,
    CHAT_ENDPOINT,
    LOCAL_METADATA_FIELD,
    OLLAMA_CLOUD_MODE,
    OLLAMA_GPT_OSS_EFFORTS,
    OLLAMA_LOCAL_MODE,
    OLLAMA_METADATA_KEY,
    REMOTE_METADATA_FIELD,
    SHOW_ENDPOINT,
)
from core.providers._ollama_wire import (
    _build_error_detail,
    _extract_ollama_tool_calls,
    _extract_ollama_usage,
    _find_ollama_reasoning,
    _normalize_ollama_done_reason,
    _ollama_openai_base_url,
    _ollama_tool_calls,
    _to_ollama_messages,
)
from core.providers._wire_learning import (
    execute_learning_from_rejections,
    stream_learning_from_rejections,
)
from core.providers.adapter import (
    ModelLookup,
    ProviderAdapter,
)
from core.providers.errors import (
    NetworkError,
    ProviderError,
    ProviderInBandError,
    context_overflow_error,
)
from core.providers.http import (
    PreparedRequest,
    RequestPlan,
    build_async_client,
    classify_http_status,
    connect_streaming_with_retry,
    is_network_host,
    iter_stream_lines,
    parse_sse_json_data,
    post_json_with_retry,
    raise_stream_read_error,
    wrap_network_error,
)
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.reasoning import (
    REASONING_REPLAY_FIDELITY_META_ONLY,
)
from core.providers.reasoning_dialects import render_reasoning
from core.providers.token_getter import StaticTokenGetter, TokenGetter
from core.providers.tool_schema import render_tool_definitions
from core.providers.wire_profile import Protocol, WireProfile

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder
    from core.providers.http import ProviderHTTPTransportScope

__all__ = [
    "CHAT_ENDPOINT",
    "LOCAL_METADATA_FIELD",
    "OLLAMA_CLOUD_MODE",
    "OLLAMA_GPT_OSS_EFFORTS",
    "OLLAMA_LOCAL_MODE",
    "OLLAMA_METADATA_KEY",
    "OllamaAdapter",
    "OllamaCloudAdapter",
    "REMOTE_METADATA_FIELD",
    "SHOW_ENDPOINT",
    "catalog_model_id",
]


def catalog_model_id(raw: Mapping[str, Any]) -> str | None:
    """Read a local or Cloud tags entry's identity without /api/show enrichment."""
    value = raw.get("model") or raw.get("name")
    return value if isinstance(value, str) and value else None


def _native_reply_error(error: Any) -> ProviderError:
    """Ollama can report the same prompt rejection in JSON, NDJSON or HTTP 400."""
    detail = str(error)
    if isinstance(error, str) and (overflow := context_overflow_error(detail)):
        return overflow
    return ProviderInBandError(detail, retryable=False)


class OllamaAdapter(ProviderAdapter):
    """Native ``/api/chat`` adapter for local and locally proxied Cloud Models.

    Args:
        config: Immutable provider configuration.
        token_getter: Async callable returning the current auth token. Empty
            for the keyless local connection; the auth header is skipped when
            either the header name or the token is empty.
        base_url: Per-connection base URL override.
        auth_config: Per-connection auth configuration.
        local_context_resolver: Optional callable mapping a model id to the
            enforced effective context window for flagged-local models
            (``None`` for everything else). When it returns a window, the
            request carries ``options.num_ctx`` so Ollama loads the model
            with exactly that window instead of silently truncating.
    """

    WIRE_PROTOCOLS: ClassVar[tuple[Protocol, ...]] = ("ollama_chat",)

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
    ) -> None:
        self._config = config
        self._token_getter = (
            StaticTokenGetter(token_getter) if isinstance(token_getter, str) else token_getter
        )
        self._auth_config = auth_config or config.connections[0].auth
        self._local_context_resolver = local_context_resolver
        self._connection_mode = connection_mode or OLLAMA_LOCAL_MODE
        super().__init__(model_lookup=model_lookup, debug_recorder=debug_recorder)
        self._http_compression_scope = http_transport
        self._base_url = base_url or config.base_url
        self._client = build_async_client(
            base_url=self._base_url,
            debug_recorder=debug_recorder,
            http_transport=http_transport,
        )
        self._networked_endpoint = is_network_host(self._client.base_url.host)

    @classmethod
    @override
    def openai_compatible_base_url(cls, base_url: str) -> str:
        """Ollama serves its OpenAI-compatible API under ``/v1`` beside ``/api``."""

        return _ollama_openai_base_url(base_url)

    def _wrap_transport_error(self, exc: httpx.TransportError) -> Exception:
        """Classify a transport failure, naming the likely cause for connect errors.

        A refused/failed connection to an Ollama endpoint almost always means
        the service is simply not running — say so instead of surfacing a bare
        socket error. Stays a retryable ``NetworkError`` so the shared retry
        and chat-loop error handling are unchanged.
        """

        if isinstance(exc, httpx.ConnectError):
            if self._connection_mode == OLLAMA_CLOUD_MODE:
                return NetworkError(f"Ollama Cloud is not reachable at {self._base_url} ({exc})")
            return NetworkError(
                f"Ollama is not reachable at {self._base_url} — "
                f"is the Ollama service running? ({exc})"
            )
        return wrap_network_error(exc)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @override
    async def aclose(self) -> None:
        """Close the HTTP client and release resources."""
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Catalog discovery
    # ------------------------------------------------------------------

    @classmethod
    def normalize_catalog_entry(
        cls,
        raw: Mapping[str, Any],
        defaults: Mapping[str, Any] | None = None,
    ) -> Model:
        """Normalize one ``/api/tags`` entry into a vBot :class:`Model`.

        Current Ollama versions expose capabilities and context length here;
        older versions omit them. Missing facts stay conservative until the
        ``/api/show`` enrichment hook fills them in. Locality is stamped here:
        an entry with ``remote_host`` is proxied, while one without runs on the
        local Ollama host.
        """

        del defaults
        model_id = catalog_model_id(raw)
        if model_id is None:
            raise ProviderError("Ollama /api/tags entry has no model id", retryable=False)

        details = raw.get("details")
        family = ""
        if isinstance(details, Mapping):
            family_value = details.get("family")
            if isinstance(family_value, str):
                family = family_value

        is_remote = bool(raw.get("remote_host"))
        locality_field = REMOTE_METADATA_FIELD if is_remote else LOCAL_METADATA_FIELD

        return Model(
            model_id=model_id,
            name=model_id,
            capabilities=_ollama_capabilities(
                model_id, _capability_names(raw.get("capabilities")), raw.get("thinking")
            ),
            context_window=(
                _positive_int(details.get("context_length"))
                if isinstance(details, Mapping)
                else None
            ),
            max_output_tokens=None,
            family=family,
            metadata={OLLAMA_METADATA_KEY: {locality_field: True}},
        )

    @classmethod
    @override
    def finalize_discovered_model(
        cls,
        model: Model,
        connection: ConnectionConfig | None,
    ) -> Model:
        """Stamp direct Ollama Cloud catalog entries as remote.

        A local Ollama proxy identifies offloaded Models with ``remote_host``.
        The direct ``ollama.com/api/tags`` response has no such field because
        every entry is already remote, so Connection context supplies the
        missing fact.
        """

        if connection is None or connection.mode != OLLAMA_CLOUD_MODE:
            return model
        metadata = {
            key: dict(value) if isinstance(value, Mapping) else value
            for key, value in model.metadata.items()
        }
        ollama_metadata = metadata.get(OLLAMA_METADATA_KEY)
        provider_metadata = dict(ollama_metadata) if isinstance(ollama_metadata, Mapping) else {}
        provider_metadata.pop(LOCAL_METADATA_FIELD, None)
        provider_metadata[REMOTE_METADATA_FIELD] = True
        metadata[OLLAMA_METADATA_KEY] = provider_metadata
        return replace(model, metadata=metadata)

    @classmethod
    async def enrich_discovered_models(
        cls,
        normalized_models: Mapping[str, Model],
        post_json: Callable[[str, dict[str, Any]], Awaitable[Any]],
    ) -> dict[str, Model]:
        """Enrich each discovered model from ``POST /api/show``.

        Fills typed capabilities (tools / vision / thinking) from the
        ``capabilities`` list and the model's theoretical context window from
        ``model_info["<architecture>.context_length"]``. A failed or malformed
        per-model response leaves that model at its conservative baseline —
        enrichment is fail-soft per model, never a failed refresh.
        """

        semaphore = asyncio.Semaphore(_SHOW_DETAIL_CONCURRENCY)
        model_ids = list(normalized_models.keys())

        async def _fetch_show(model_id: str) -> Any:
            async with semaphore:
                return await post_json(SHOW_ENDPOINT, {"model": model_id})

        details = await asyncio.gather(
            *(_fetch_show(model_id) for model_id in model_ids),
            return_exceptions=True,
        )

        enriched: dict[str, Model] = {}
        for model_id, detail in zip(model_ids, details, strict=True):
            if isinstance(detail, BaseException) and not isinstance(detail, Exception):
                raise detail
            if isinstance(detail, Exception):
                _LOGGER.warning("Ollama /api/show failed for '%s': %s", model_id, detail)
                continue
            if not isinstance(detail, Mapping):
                _LOGGER.warning("Ollama /api/show returned a non-object for '%s'", model_id)
                continue
            enriched[model_id] = _enrich_from_show(normalized_models[model_id], detail)
        return enriched

    # ------------------------------------------------------------------
    # Header / payload helpers
    # ------------------------------------------------------------------

    async def _build_headers(self) -> dict[str, str]:
        """Build request headers; the auth header is skipped when keyless."""
        headers: dict[str, str] = {}
        token = await self._token_getter()
        if self._auth_config.header and token:
            headers[self._auth_config.header] = f"{self._auth_config.prefix}{token}"
        if self._config.extra_headers:
            headers.update(self._config.extra_headers)
        return headers

    @staticmethod
    def _history_field(profile: WireProfile) -> str | None:
        if profile.replay.fidelity == REASONING_REPLAY_FIDELITY_META_ONLY:
            return None
        return profile.replay.history_field

    @override
    def supports_readable_reasoning_replay(
        self, model_id: str, *, thinking_effort: str | None = None
    ) -> bool:
        # Native Ollama's think setting affects generation only.
        profile = self.wire_profile(model_id)
        return profile.reasoning.supported is not False and self._history_field(profile) is not None

    def _build_payload(
        self,
        messages: list[dict[str, Any]],
        model_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Build the native ``/api/chat`` request payload from the Model's wire profile.

        Readable reasoning replays under the profile's ``replay.history_field``
        (never on a ``meta_only`` wire), the planned reasoning decision is
        spelled in the profile's dialect, and sampling plus the output limit
        ride under ``options`` shaped by the profile's request rules. The
        profile's body rules name top-level keys, so an ``options`` entry in
        them replaces or fills the whole object.
        """

        request_kwargs = {key: value for key, value in kwargs.items() if value is not None}
        profile = self.wire_profile(model_id)
        rules = profile.request
        payload: dict[str, Any] = {
            "model": model_id,
            "messages": _to_ollama_messages(messages, history_field=self._history_field(profile)),
        }

        tools = request_kwargs.pop("tools", None)
        if tools:
            rendered_tools = render_tool_definitions(tools, profile=rules.tool_schema)
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": tool["parameters"],
                    },
                }
                for tool in rendered_tools
            ]

        wire = profile.reasoning
        intent = wire.plan(request_kwargs.pop("thinking_effort", ""))
        render_reasoning(wire, intent, payload)

        options: dict[str, Any] = {}
        merged_defaults = dict(self._config.defaults or {})
        merged_defaults.update(request_kwargs)
        explicit_limits = [
            request_kwargs[key]
            for key in OUTPUT_LIMIT_PARAMETER_NAMES
            if type(request_kwargs.get(key)) is int
        ]
        if explicit_limits:
            merged_defaults["max_tokens"] = min(explicit_limits)
        elif rules.output_limit_default is not None:
            merged_defaults["max_tokens"] = rules.output_limit_default
        for kwarg_name, option_name in _OPTION_KWARG_MAP.items():
            value = merged_defaults.get(kwarg_name)
            if value is not None:
                options[option_name] = value
        num_predict = options.get("num_predict")
        if (
            rules.output_limit_cap is not None
            and isinstance(num_predict, int)
            and not isinstance(num_predict, bool)
        ):
            options["num_predict"] = min(num_predict, rules.output_limit_cap)
        rules.shape_parameters(options, reasoning_active=intent.requests_reasoning)

        enforced_context = self._resolve_enforced_context(model_id)
        if enforced_context is not None:
            options["num_ctx"] = enforced_context

        if options:
            payload["options"] = options
        rules.apply_body(payload)
        return payload

    def _request_plan(
        self,
        messages: list[dict[str, Any]],
        model_id: str,
        kwargs: Mapping[str, Any],
        *,
        stream: bool,
    ) -> RequestPlan:
        """Plan one ``/api/chat`` request, built off the Event Loop."""

        def build() -> dict[str, Any]:
            payload = self._build_payload(messages, model_id, **kwargs)
            payload["stream"] = stream
            return payload

        return RequestPlan(
            build=build,
            body_limit=self.request_body_limit(model_id),
            compression=self._request_body_compression(model_id),
            local_load_floor=lambda rendered: request_floor(
                self, model_id, messages, kwargs, rendered
            ),
            repack_png=self.network_image_upload(model_id),
        )

    @override
    def network_image_upload(self, model_id: str) -> bool:
        model = self._model_lookup(model_id) if self._model_lookup is not None else None
        if model is None:
            return self._networked_endpoint
        if "image" not in model.capabilities.input_modalities:
            return False
        if self._networked_endpoint:
            return True
        # Ollama forwards these Models' native requests beyond the local daemon.
        metadata = model.metadata.get(OLLAMA_METADATA_KEY)
        return isinstance(metadata, Mapping) and metadata.get(REMOTE_METADATA_FIELD) is True

    @override
    def reported_context_window(self, model_id: str) -> int | None:
        known = learned_window(self.wire, model_id, self._resolve_enforced_context(model_id))
        stated = super().reported_context_window(model_id)
        return min(known, stated) if known and stated else known or stated

    @override
    def admission_context_window(self, model_id: str) -> int | None:
        # Ollama can renegotiate num_ctx with the next request.
        return super().reported_context_window(model_id)

    def _resolve_enforced_context(self, model_id: str) -> int | None:
        """Return the enforced ``num_ctx`` for flagged-local models, else ``None``."""

        if self._local_context_resolver is None:
            return None
        return self._local_context_resolver(model_id)

    # ------------------------------------------------------------------
    # Response normalization
    # ------------------------------------------------------------------

    @override
    def normalize_response(
        self, response: dict[str, Any], *, model_id: str | None = None
    ) -> dict[str, Any]:
        """Normalize an Ollama ``/api/chat`` response to canonical assistant fields.

        Readable reasoning is read from the wire profile's
        ``response.reasoning_fields`` in priority order.
        """

        message = response.get("message")
        if not isinstance(message, dict):
            message = {}
        content = message.get("content")
        found = _find_ollama_reasoning(message, self._reasoning_fields(model_id))
        normalized: dict[str, Any] = {
            "role": "assistant",
            "content": content if isinstance(content, str) and content else None,
            "reasoning": found[1] if found is not None else None,
            "reasoning_meta": None,
            "tool_calls": _extract_ollama_tool_calls(message.get("tool_calls")),
        }
        normalized["terminal_outcome"] = _normalize_ollama_done_reason(
            response.get("done_reason") if response.get("done", True) is True else None,
            has_tool_calls=bool(normalized["tool_calls"]),
        )
        usage = _extract_ollama_usage(response)
        if usage is not None:
            normalized["usage"] = usage
        return normalized

    def _reasoning_fields(self, model_id: str | None) -> tuple[str, ...]:
        """The readable reasoning fields of ``model_id``'s wire, in priority order."""

        return self.wire_profile(model_id or "").response.reasoning_fields

    @staticmethod
    def _handle_chat_error_status(
        status_code: int, error_body: str, response_headers: httpx.Headers
    ) -> None:
        classify_http_status(
            status_code,
            idempotent=False,
            detail=_build_error_detail(status_code, error_body),
            response_headers=response_headers,
        )

    # ------------------------------------------------------------------
    # send() — non-streaming
    # ------------------------------------------------------------------

    @override
    async def send(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Send a non-streaming ``/api/chat`` request.

        Retries on retryable errors (transport failures, 429/502/503/504) via
        ``retry_async``; fails immediately on fatal statuses.
        """

        request_headers = self._stable_request_headers(model_id, kwargs)
        reasoning_fields = self._reasoning_fields(model_id)

        async def _attempt_headers() -> dict[str, str]:
            headers = await self._build_headers()
            headers.update(request_headers)
            return headers

        async def _do_request(request: PreparedRequest) -> dict[str, Any]:
            parsed = await post_json_with_retry(
                self._client,
                CHAT_ENDPOINT,
                request,
                build_headers=_attempt_headers,
                handle_error_status=self._handle_chat_error_status,
                provider_context="Ollama provider",
                wrap_transport_error=self._wrap_transport_error,
            )
            if error := parsed.get("error"):
                raise _native_reply_error(error)
            message = parsed.get("message")
            found = (
                _find_ollama_reasoning(message, reasoning_fields)
                if isinstance(message, Mapping)
                else None
            )
            if found is not None:
                self.wire.observe_reasoning_field(model_id, found[0])
            return parsed

        return await execute_learning_from_rejections(
            _do_request,
            self._request_plan(messages, model_id, kwargs, stream=False),
            wire=self.wire,
            model_id=model_id,
            provider_label="Ollama",
        )

    # ------------------------------------------------------------------
    # stream() — NDJSON streaming
    # ------------------------------------------------------------------

    @override
    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        """Send a streaming ``/api/chat`` request and yield normalized deltas.

        Ollama streams NDJSON — one complete JSON object per line, no SSE
        framing. The final line carries ``"done": true`` plus the usage
        counters; the stream ending without it is a mid-stream failure.
        """

        request_headers = self._stable_request_headers(model_id, kwargs)
        plan = self._request_plan(messages, model_id, kwargs, stream=True)
        async with aclosing(
            stream_learning_from_rejections(
                lambda request: self._stream_request(request, model_id, request_headers),
                plan,
                wire=self.wire,
                model_id=model_id,
                provider_label="Ollama",
            )
        ) as events:
            async for event in events:
                yield event

    async def _stream_request(
        self, request: PreparedRequest, model_id: str, request_headers: Mapping[str, str]
    ) -> AsyncGenerator[dict[str, Any]]:

        async def _build_headers() -> dict[str, str]:
            headers = await self._build_headers()
            headers.update(request_headers)
            return headers

        response = await connect_streaming_with_retry(
            self._client,
            CHAT_ENDPOINT,
            request,
            build_headers=_build_headers,
            handle_error_status=self._handle_chat_error_status,
            wrap_transport_error=self._wrap_transport_error,
        )
        reasoning_fields = self._reasoning_fields(model_id)
        observed_reasoning_field = False
        tool_call_ids: set[str] = set()
        try:
            async for line in iter_stream_lines(response):
                if not line.strip():
                    continue
                parsed = parse_sse_json_data(line, context="Ollama provider")
                if not isinstance(parsed, dict):
                    continue
                error_message = parsed.get("error")
                if error_message:
                    raise _native_reply_error(error_message)

                # All fragments of the final line arrive with its outcome. Moving
                # past a pending Call here cannot authorize it before the finish.
                done = parsed.get("done") is True
                terminal = {"defer_tool_calls": True} if done else {}
                message = parsed.get("message")
                if isinstance(message, dict):
                    found = _find_ollama_reasoning(message, reasoning_fields)
                    if found is not None:
                        if not observed_reasoning_field:
                            self.wire.observe_reasoning_field(model_id, found[0])
                            observed_reasoning_field = True
                        yield {"type": "reasoning_delta", "text": found[1], **terminal}
                    content = message.get("content")
                    if isinstance(content, str) and content:
                        yield {"type": "content_delta", "text": content, **terminal}
                    for call_id, function in _ollama_tool_calls(
                        message.get("tool_calls"), tool_call_ids
                    ):
                        name = function.get("name")
                        arguments = function.get("arguments")
                        if not isinstance(arguments, str):
                            arguments = json.dumps(
                                arguments if arguments is not None else {}, separators=(",", ":")
                            )
                        yield {
                            "type": "tool_call_delta",
                            "id": call_id,
                            "name_delta": name if isinstance(name, str) else "",
                            "arguments_delta": arguments,
                            **terminal,
                        }

                if done:
                    usage = _extract_ollama_usage(parsed)
                    if usage is not None:
                        yield {"type": "usage", **usage}
                    yield {
                        "type": "finish",
                        "reason": _normalize_ollama_done_reason(
                            parsed.get("done_reason"), has_tool_calls=bool(tool_call_ids)
                        ),
                    }
                    return
            raise NetworkError("Stream ended without a done chunk")
        except httpx.TimeoutException as exc:
            raise wrap_network_error(exc) from exc
        except httpx.TransportError as exc:
            raise_stream_read_error(exc)
        finally:
            await response.aclose()
