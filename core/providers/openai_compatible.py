"""OpenAI-compatible provider adapter.

Handles the ``/chat/completions`` endpoint format used by OpenAI, Groq,
Together, and other providers that follow the OpenAI API convention.
Differences in base URL, auth headers, and default parameters are expressed
through ``ProviderConfig``. Providers that are mostly OpenAI-compatible but need
provider-specific behavior can subclass this adapter."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import aclosing
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any, Self, override

import httpx

from core.models.models import Capabilities, Model, ReasoningCapabilities
from core.providers._chat_completions_catalog import (
    INPUT_MODALITY_KEYS,
    OUTPUT_MODALITY_KEYS,
    _has_image_modality,
    _positive_int,
    _read_first_optional_int,
    _read_first_optional_string_tuple,
    _read_json_flag,
    _read_non_empty_string,
    _read_optional_mapping,
    _read_optional_non_empty_string,
    _read_optional_string_set,
    _read_tools_flag,
    _supports_reasoning,
)
from core.providers._chat_completions_constants import (
    _OPENAI_STREAM_REASONING_FIELD_SEEN_STATE_KEY,
    _OPENAI_STREAM_REASONING_FIELDS_STATE_KEY,
    CHAT_COMPLETIONS_ENDPOINT,
    CONTEXT_WINDOW_KEYS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    JSON_MODE_PARAMETER_NAMES,
    MAX_OUTPUT_TOKEN_KEYS,
    OPENAI_CONTENT_FILTER_FINISH_REASONS,
    OPENAI_ERROR_FINISH_REASONS,
    OPENAI_NATIVE_TRANSPORT_FINISH_REASONS,
    OPENAI_REASONING_EFFORTS,
    OPENAI_REASONING_KEYS,
    OPENAI_REASONING_META_KEYS,
    OPENAI_TOOL_FINISH_REASONS,
    OUTPUT_LIMIT_PARAMETER_NAMES,
    REASONING_PARAMETER_NAMES,
    SSE_DONE_MARKER,
)
from core.providers._chat_completions_stream import (
    _normalize_openai_stream_chunk,
    flush_reasoning_details,
)
from core.providers._chat_completions_wire import (
    _apply_openai_tools,
    _chat_content_chunk_text,
    _extract_openai_reasoning,
    _extract_openai_reasoning_meta,
    _extract_openai_terminal_outcome,
    _extract_openai_tool_calls,
    _extract_openai_usage,
    _find_openai_reasoning,
    _merge_stream_usage_options,
    _openai_response_carries_reasoning,
    _openai_response_message,
    _selected_thinking_effort,
    _to_openai_assistant_message,
    _to_openai_message,
    _to_openai_user_content_part,
)
from core.providers._tool_calls import WIRE_TOOL_CALL_ID_PROFILES, normalize_tool_call_ids
from core.providers._wire_learning import (
    execute_learning_from_rejections,
    stream_learning_from_rejections,
)
from core.providers.adapter import (
    ModelLookup,
    ProviderAdapter,
    neutralize_system_reminder_tags,
    project_tool_result_content_fallbacks,
    resolve_request_input_budget,
)
from core.providers.errors import (
    NetworkError,
    ProviderError,
)
from core.providers.http import (
    PreparedRequest,
    RequestPlan,
    build_async_client,
    classify_http_status,
    connect_streaming_with_retry,
    format_http_error_detail,
    is_network_host,
    iter_sse_events,
    parse_sse_json_data,
    post_json_with_retry,
    raise_stream_read_error,
    wrap_network_error,
)
from core.providers.providers import (
    AuthConfig,
    ProviderConfig,
    resolve_request_output_limit,
)
from core.providers.reasoning import (
    REASONING_INTENT_OFF,
    REASONING_REPLAY_FIDELITY_META_ONLY,
    REASONING_REPLAY_FIDELITY_READABLE_ONLY,
    ReasoningIntent,
    ReasoningReplayFidelity,
    remove_reasoning_kwargs,
    warn_effort_swallowed,
    warn_rejected_effort,
)
from core.providers.reasoning_dialects import (
    dialect_request_fields,
    render_reasoning,
)
from core.providers.token_getter import OAuthRequestRecovery, StaticTokenGetter, TokenGetter
from core.providers.tool_schema import render_tool_definitions
from core.providers.wire_profile import ReasoningWire, WireProfile
from core.utils.logging import get_logger
from core.utils.tokens import (
    estimate_structured_tokens,
)

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder
    from core.providers.http import ProviderHTTPTransportScope

__all__ = [
    "CHAT_COMPLETIONS_ENDPOINT",
    "CONTEXT_WINDOW_KEYS",
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "JSON_MODE_PARAMETER_NAMES",
    "MAX_OUTPUT_TOKEN_KEYS",
    "OPENAI_CONTENT_FILTER_FINISH_REASONS",
    "OPENAI_ERROR_FINISH_REASONS",
    "OPENAI_NATIVE_TRANSPORT_FINISH_REASONS",
    "OPENAI_REASONING_EFFORTS",
    "OPENAI_REASONING_KEYS",
    "OPENAI_REASONING_META_KEYS",
    "OPENAI_TOOL_FINISH_REASONS",
    "OUTPUT_LIMIT_PARAMETER_NAMES",
    "OpenAICompatibleAdapter",
    "REASONING_PARAMETER_NAMES",
    "SSE_DONE_MARKER",
]

_LOGGER = get_logger("providers.openai_compatible")


# A multi-wire Adapter may route estimation through its own override. Lend the
# Chat wire only when that override delegates this same request back here.
_BUDGET_CHAT_WIRE: ContextVar[
    tuple[OpenAICompatibleAdapter, object, str, list[dict[str, Any]]] | None
] = ContextVar("budget_chat_wire", default=None)


def _strips_readable_reasoning(profile: WireProfile, described: ReasoningIntent) -> bool:
    return profile.replay.strip_when_off and (
        profile.reasoning.supported is False or described.kind == REASONING_INTENT_OFF
    )


class OpenAICompatibleAdapter(ProviderAdapter):
    """Adapter for OpenAI-compatible API providers.

    Uses the ``/chat/completions`` endpoint with the standard OpenAI request
    and response format.  Provider-specific differences (base URL, auth header,
    extra headers, default parameters) come from ``ProviderConfig`` — no
    subclassing required.

    Args:
        config: Immutable provider configuration.
        token_getter: Async callable that returns the current auth token.
    """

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
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._token_getter = (
            StaticTokenGetter(token_getter) if isinstance(token_getter, str) else token_getter
        )
        self._auth_config = auth_config or config.connections[0].auth
        self._connection_mode = connection_mode
        super().__init__(model_lookup=model_lookup, debug_recorder=debug_recorder)
        self._http_compression_scope = http_transport
        self._owns_client = client is None
        self._client = client or build_async_client(
            base_url=base_url or config.base_url,
            debug_recorder=debug_recorder,
            http_transport=http_transport,
        )
        self._networked_endpoint = is_network_host(self._client.base_url.host)
        # A composed Gemini wire can borrow a client based at a different API.
        self._api_base = base_url.rstrip("/") if client is not None and base_url else ""

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @override
    async def aclose(self) -> None:
        """Close the HTTP client and release resources."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Header / payload helpers
    # ------------------------------------------------------------------

    @classmethod
    def normalize_catalog_entry(
        cls,
        raw: Mapping[str, Any],
        defaults: Mapping[str, Any] | None = None,
    ) -> Model:
        """Normalize a standard OpenAI-compatible ``/models`` entry."""

        architecture = _read_optional_mapping(raw, "architecture")
        top_provider = _read_optional_mapping(raw, "top_provider")
        supported_parameters = _read_optional_string_set(raw, "supported_parameters")
        input_modalities = _read_first_optional_string_tuple(
            (architecture, raw), INPUT_MODALITY_KEYS
        )
        output_modalities = _read_first_optional_string_tuple(
            (architecture, raw), OUTPUT_MODALITY_KEYS
        )
        json_mode = _read_json_flag(raw, top_provider, architecture, supported_parameters)

        model_id = _read_non_empty_string(raw, "id")
        name = _read_optional_non_empty_string(raw, "name") or model_id

        return Model(
            model_id=model_id,
            name=name,
            capabilities=Capabilities(
                vision=_has_image_modality(raw, architecture),
                tools=_read_tools_flag(raw, top_provider, architecture) is not False,
                json_mode=json_mode is True,
                reasoning=ReasoningCapabilities(
                    supported=_supports_reasoning(
                        raw,
                        top_provider,
                        architecture,
                        supported_parameters,
                    ),
                ),
                input_modalities=input_modalities,
                output_modalities=output_modalities or ("text",),
                supported_parameters=tuple(supported_parameters),
            ),
            # A window-less endpoint leaves this ``None`` (honest "unknown") —
            # never a fake ``0`` masquerading as a discovered fact. The read-side
            # default chain (``resolve_context_window``) fills the gap at use time.
            context_window=_read_first_optional_int(raw, CONTEXT_WINDOW_KEYS)
            or _read_first_optional_int(architecture, CONTEXT_WINDOW_KEYS),
            max_output_tokens=_read_first_optional_int(top_provider, MAX_OUTPUT_TOKEN_KEYS)
            or _read_first_optional_int(raw, MAX_OUTPUT_TOKEN_KEYS)
            or _read_first_optional_int(architecture, MAX_OUTPUT_TOKEN_KEYS),
        )

    async def _build_headers(self) -> dict[str, str]:
        """Build request headers; keyless connections contribute no auth header."""
        token = await self._token_getter()
        headers: dict[str, str] = {}
        if self._auth_config.header and token:
            headers[self._auth_config.header] = f"{self._auth_config.prefix}{token}"
        if self._config.extra_headers:
            headers.update(self._config.extra_headers)
        return headers

    def _payload_request_headers(
        self,
        messages: list[dict[str, Any]],
        payload: Mapping[str, Any],
    ) -> dict[str, str]:
        """Return the headers that depend on one concrete request; none by default.

        Runs once per built payload, off the Event Loop with the build, and may
        refuse the request with a ``ProviderError``. Every attempt adds these
        headers over its rebuilt auth headers.
        """

        del messages, payload
        return {}

    def _request_plan(
        self,
        messages: list[dict[str, Any]],
        model_id: str,
        build: Callable[[], dict[str, Any]],
    ) -> RequestPlan:
        """Plan one request on this wire: ``build`` with its body limit and payload headers."""

        return RequestPlan(
            build=build,
            body_limit=self.request_body_limit(model_id),
            payload_headers=partial(self._payload_request_headers, messages),
            compression=self._request_body_compression(model_id),
        )

    @override
    def normalize_response(
        self, response: dict[str, Any], *, model_id: str | None = None
    ) -> dict[str, Any]:
        """Normalize an OpenAI-compatible response to canonical assistant fields.

        Readable reasoning is read from the wire profile's
        ``response.reasoning_fields`` in priority order.
        """
        message = _openai_response_message(response) or {}
        content = message.get("content")
        refusal = message.get("refusal")
        if isinstance(refusal, str) and refusal:
            if isinstance(content, list):
                # Replay uses the captured chunks in place of the visible text.
                content = [*content, {"type": "refusal", "refusal": refusal}]
                message = {**message, "content": content}
            else:
                content = (content or "") + refusal
        if isinstance(content, list):
            content = (
                "".join(
                    _chat_content_chunk_text(item)
                    for item in content
                    if isinstance(item, dict) and item.get("type") in {"text", "refusal"}
                )
                or None
            )
        normalized: dict[str, Any] = {
            "role": "assistant",
            "content": content if isinstance(content, str) or content is None else str(content),
            "reasoning": _extract_openai_reasoning(
                message, fields=self._reasoning_fields(model_id)
            ),
            "reasoning_meta": _extract_openai_reasoning_meta(message),
            "tool_calls": _extract_openai_tool_calls(message),
        }
        normalized["terminal_outcome"] = _extract_openai_terminal_outcome(
            response,
            has_tool_calls=bool(normalized["tool_calls"]),
        )
        usage = _extract_openai_usage(response)
        if usage is not None:
            normalized["usage"] = usage
        return normalized

    def _reasoning_fields(self, model_id: str | None) -> tuple[str, ...]:
        """The readable reasoning fields of ``model_id``'s wire, in priority order."""

        if not model_id:
            return OPENAI_REASONING_KEYS
        return self.wire_profile(model_id).response.reasoning_fields

    @override
    def supports_readable_reasoning_replay(
        self, model_id: str, *, thinking_effort: str | None = None
    ) -> bool:
        profile = self.wire_profile(model_id)
        if profile.protocol == "responses":
            from core.providers._responses_profile import responses_readable_replay

            return responses_readable_replay(profile)
        # Multi-protocol Adapters use this serializer only on Chat Completions.
        return (
            profile.protocol == "chat_completions"
            and profile.reasoning.supported is not False
            and profile.replay.history_field is not None
            and self.reasoning_replay_fidelity(model_id) != REASONING_REPLAY_FIDELITY_META_ONLY
            and not _strips_readable_reasoning(
                profile, self.describe_reasoning_render(model_id, thinking_effort)
            )
        )

    def _format_assistant_message(
        self,
        message: dict[str, Any],
        *,
        profile: WireProfile,
        fidelity: ReasoningReplayFidelity,
    ) -> dict[str, Any]:
        """Convert an internal assistant message to its wire representation.

        Serialization carries exactly one reasoning class per the adapter's
        declared :meth:`reasoning_replay_fidelity`: opaque meta when the turn
        captured it and the declaration allows meta, otherwise the readable
        text — never both. The readable text rides in the wire profile's
        ``replay.history_field``; a wire without one never receives readable
        reasoning. With ``replay.echo_empty_on_tool_calls`` a Tool-call turn
        that carries no readable reasoning gets an empty carrier.
        """
        wire = _to_openai_assistant_message(
            message,
            escape_rfl_parameter_end=(
                profile.request.options.get("escape_rfl_parameter_end") is True
            ),
        )
        reasoning_meta = message.get("reasoning_meta")
        if fidelity != REASONING_REPLAY_FIDELITY_READABLE_ONLY and isinstance(
            reasoning_meta, Mapping
        ):
            chunks = reasoning_meta.get("content_chunks")
            if isinstance(chunks, list) and all(isinstance(item, Mapping) for item in chunks):
                wire["content"] = [
                    {
                        **item,
                        "refusal": neutralize_system_reminder_tags(item["refusal"]),
                    }
                    if item.get("type") == "refusal" and isinstance(item.get("refusal"), str)
                    else dict(item)
                    for item in chunks
                ]
                return wire
        replay = profile.replay
        carrier = replay.history_field
        if fidelity == REASONING_REPLAY_FIDELITY_META_ONLY or carrier is None:
            # Strict/block-shaped wires never take a top-level readable field.
            return wire

        reasoning = message.get("reasoning")
        readable = isinstance(reasoning, str) and bool(reasoning)
        if fidelity == REASONING_REPLAY_FIDELITY_READABLE_ONLY:
            # Wires with no meta class; stray meta keys are stripped defensively.
            for key in OPENAI_REASONING_META_KEYS:
                wire.pop(key, None)
            if readable:
                wire[carrier] = reasoning
        elif readable and not any(key in wire for key in OPENAI_REASONING_META_KEYS):
            # ``meta_preferred``: meta supersedes duplicated plaintext
            # (OpenRouter's documented contract); readable text stays the
            # lossless fallback only when no meta was captured.
            wire[carrier] = reasoning
        if replay.echo_empty_on_tool_calls and wire.get("tool_calls"):
            # Some backends reject a historical Tool Call without the carrier,
            # also when the Model produced no reasoning for it.
            wire.setdefault(carrier, "")
        return wire

    def _format_messages(
        self, messages: Sequence[Mapping[str, Any]], model_id: str, profile: WireProfile
    ) -> list[dict[str, Any]]:
        """Render request history with the same replay policy for each Assistant turn."""
        fidelity = self.reasoning_replay_fidelity(model_id)
        wire = []
        for message in project_tool_result_content_fallbacks(messages):
            if message.get("role") == "assistant":
                wire.append(
                    self._format_assistant_message(message, profile=profile, fidelity=fidelity)
                )
            elif message.get("role") == "user" and isinstance(message.get("content"), list):
                wire.append(
                    {
                        "role": "user",
                        "content": [
                            self._format_user_content_part(part) for part in message["content"]
                        ],
                    }
                )
            else:
                wire.append(_to_openai_message(message))
        return wire

    def _format_user_content_part(self, part: Any) -> dict[str, Any]:
        """Encode one canonical user content part for this provider's wire."""
        return _to_openai_user_content_part(part)

    @override
    def request_estimate_step_overlap(self) -> int | None:
        # The Chat Completions renderer keeps each complete Tool batch together.
        # Joining two nonempty wire arrays replaces two brackets with one comma.
        estimate = getattr(self.estimate_request_input_tokens, "__func__", None)
        render = getattr(self._format_messages, "__func__", None)
        if (
            estimate is OpenAICompatibleAdapter.estimate_request_input_tokens
            and render is OpenAICompatibleAdapter._format_messages
        ):
            return 1
        return None

    @override
    def estimate_request_input_tokens(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model_id: str,
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> int:
        """Count the rendered Chat request, including only its selected reasoning class."""
        profile = self.wire_profile(model_id)
        budget_wire = _BUDGET_CHAT_WIRE.get()
        if (
            budget_wire is not None
            and budget_wire[0] is self
            and budget_wire[1] is messages
            and budget_wire[2] == model_id
        ):
            wire = budget_wire[3]
        else:
            wire = self._format_messages(messages, model_id, profile)
        tokens, _ = estimate_structured_tokens(wire, model_id=model_id)
        if tools and profile.request.forwards_tools:
            tool_tokens, _ = estimate_structured_tokens(
                render_tool_definitions(
                    tools, profile=profile.request.tool_schema, copy_parameters=False
                ),
                model_id=model_id,
            )
            tokens += tool_tokens
        return tokens

    def _build_payload(
        self,
        messages: list[dict[str, Any]],
        model_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Build the request payload with model, messages, defaults, and overrides."""
        # ``None``-valued caller kwargs mean "not specified" — drop them so they
        # do not clobber provider defaults below. Falsy-but-non-None values
        # (e.g. ``temperature=0.0``) must survive.
        self._refuse_unadmitted_model(model_id)
        request_kwargs = {key: value for key, value in kwargs.items() if value is not None}
        profile = self.wire_profile(model_id)
        rules = profile.request
        if not rules.forwards_tools:
            request_kwargs.pop("tools", None)
        id_profile = WIRE_TOOL_CALL_ID_PROFILES.get(rules.tool_call_ids)
        if id_profile is not None:
            messages = normalize_tool_call_ids(messages, id_profile)
        selected_effort = _selected_thinking_effort(request_kwargs)
        formatted = self._format_messages(messages, model_id, profile)
        token = _BUDGET_CHAT_WIRE.set((self, messages, model_id, formatted))
        try:
            self._apply_model_output_limit(request_kwargs, model_id, messages)
        finally:
            _BUDGET_CHAT_WIRE.reset(token)
        payload: dict[str, Any] = {"model": model_id, "messages": formatted}
        _apply_openai_tools(payload, request_kwargs, profile=rules.tool_schema)
        unrendered = set(payload)
        self._apply_reasoning(payload, request_kwargs, model_id)
        rendered = set(payload) - unrendered
        # Shape caller values first so a dropped caller value never
        # displaces a field the reasoning dialect rendered.
        rules.shape_parameters(
            request_kwargs, reasoning_active=False, provider_label=self._config.name
        )
        # Apply provider defaults (lower priority — caller kwargs win)
        if self._config.defaults:
            for key, value in self._config.defaults.items():
                if key in OUTPUT_LIMIT_PARAMETER_NAMES and rules.output_limit_field is None:
                    continue
                if key == "max_tokens" and any(
                    alias in request_kwargs
                    for alias in ("max_completion_tokens", "max_output_tokens")
                ):
                    continue
                payload.setdefault(key, value)
        # Apply caller overrides (highest priority)
        payload.update(request_kwargs)
        rules.apply_body(payload)
        if rules.output_limit_collapse and rules.output_limit_field is not None:
            _collapse_output_limit(payload, rules.output_limit_field)
        described = self.describe_reasoning_render(model_id, selected_effort or None)
        rules.shape_parameters(
            payload,
            reasoning_active=described.requests_reasoning,
            protected=rendered - set(request_kwargs),
            provider_label=self._config.name,
        )
        replay = profile.replay
        if replay.history_field is not None and _strips_readable_reasoning(profile, described):
            # Reasoning is off for this request: earlier turns' readable
            # reasoning must not reach the wire either.
            for message in payload["messages"]:
                if isinstance(message, dict):
                    message.pop(replay.history_field, None)
        return payload

    def _request_kwargs_with_defaults(self, kwargs: Mapping[str, Any]) -> dict[str, Any]:
        """Caller kwargs over the Provider-config ``defaults``, for the Responses routes.

        ``None``-valued caller kwargs mean unspecified and give way to a
        default, as in :meth:`_build_payload`. Output-limit defaults stay out:
        :meth:`_apply_model_output_limit` applies ``defaults.max_tokens`` as the
        Provider default after the catalog ceiling, so a flat default never
        poses as an explicit caller limit.
        """

        request_kwargs = {key: value for key, value in kwargs.items() if value is not None}
        for key, value in (self._config.defaults or {}).items():
            if key not in OUTPUT_LIMIT_PARAMETER_NAMES:
                request_kwargs.setdefault(key, value)
        return request_kwargs

    def _apply_model_output_limit(
        self,
        request_kwargs: dict[str, Any],
        model_id: str,
        messages: list[dict[str, Any]],
    ) -> None:
        """Resolve the output allowance and clamp it to remaining context.

        The provider-config ``max_tokens`` default is a flat fallback (commonly
        8192) applied to every model regardless of its real ceiling, so a model
        whose output ceiling is higher gets truncated — reasoning models most of
        all, since their thinking trace counts toward the same allowance. When
        the caller set no explicit output limit and the catalog knows this
        model's ``max_output_tokens``, inject it as ``max_tokens`` so it rides in
        ``request_kwargs`` and wins over the flat config default (applied last in
        :meth:`_build_payload`). The selected allowance is then capped against
        the current messages, Tool definitions, and effective context window so
        a ceiling equal to the whole context cannot produce an invalid request.
        Mirrors the Anthropic adapter's context-aware ``max_tokens``. A wire
        whose ``output_limit_field`` is empty sends only an explicit caller
        limit and leaves the allowance to the Provider.

        This is the output-limit step of every Chat Completions and Responses
        request (the shared Responses codec requires it). The input estimate is
        :meth:`estimate_request_input_tokens`, which a multi-wire Adapter renders
        for the Model's selected wire, unless a matching scoped budget replaces it.
        """

        explicit_values: list[int] = []
        for key in OUTPUT_LIMIT_PARAMETER_NAMES:
            explicit_value = _positive_int(request_kwargs.get(key))
            if explicit_value is not None:
                explicit_values.append(explicit_value)
        explicit_limit = min(explicit_values) if explicit_values else None
        for key in OUTPUT_LIMIT_PARAMETER_NAMES:
            if key in request_kwargs and _positive_int(request_kwargs[key]) is None:
                request_kwargs.pop(key)

        tools = request_kwargs.get("tools")
        tool_definitions = tools if isinstance(tools, list) else None

        def estimate_input() -> int:
            return self.estimate_request_input_tokens(
                messages, model_id=model_id, tools=tool_definitions
            )

        rules = self.wire_profile(model_id).request
        resolved = resolve_request_output_limit(
            explicit_limit=explicit_limit,
            output_limit_default=rules.output_limit_default,
            model_output_limit=self._model_max_output_tokens(model_id),
            provider_default=self._config.defaults.get("max_tokens")
            if self._config.defaults
            else None,
            effective_context_window=self._request_context_window(model_id),
            request_input=resolve_request_input_budget(model_id, estimate_input),
            input_limit=self.input_token_limit(model_id),
            minimum_output_tokens=self.minimum_output_tokens(
                model_id, request_kwargs.get("thinking_effort"), explicit_limit=explicit_limit
            ),
        )
        if resolved is None:
            return
        if rules.output_limit_cap is not None:
            resolved = min(resolved, rules.output_limit_cap)
        if explicit_values:
            for key in OUTPUT_LIMIT_PARAMETER_NAMES:
                if _positive_int(request_kwargs.get(key)) is not None:
                    request_kwargs[key] = min(int(request_kwargs[key]), resolved)
            return
        if rules.output_limit_field is not None:
            request_kwargs[rules.output_limit_field] = resolved

    def _apply_reasoning(
        self,
        payload: dict[str, Any],
        request_kwargs: dict[str, Any],
        model_id: str,
    ) -> None:
        """Plan the Agent's reasoning effort and render it onto the payload.

        Consumes ``thinking_effort``/``reasoning_effort`` from ``request_kwargs``;
        :meth:`ReasoningWire.plan` decides, :meth:`_render_reasoning` spells the
        decision in the profile's dialect. A Model known not to reason has the
        raw reasoning controls (including the dialect's own fields) stripped
        and gets nothing.
        """

        thinking_effort = request_kwargs.pop("thinking_effort", "")
        reasoning_effort = request_kwargs.pop("reasoning_effort", "")
        wire = self.wire_profile(model_id).reasoning
        if wire.supported is False:
            remove_reasoning_kwargs(
                request_kwargs,
                *REASONING_PARAMETER_NAMES,
                *dialect_request_fields(wire.dialect),
            )
            return
        self._render_reasoning(payload, wire.plan(thinking_effort or reasoning_effort), wire=wire)

    def _render_reasoning(
        self,
        payload: dict[str, Any],
        intent: ReasoningIntent,
        *,
        wire: ReasoningWire,
    ) -> None:
        """Spell a planned reasoning intent in the profile's reasoning dialect."""

        render_reasoning(wire, intent, payload)

    def _check_buffered_response(self, response: Mapping[str, Any]) -> None:
        """Allow gateways to reject an HTTP 200 envelope before accepting a wire shape."""

    def _classify_http_status(
        self,
        status_code: int,
        *,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None:
        """Classify one response status, allowing concrete gateways to refine it."""

        classify_http_status(
            status_code,
            idempotent=False,
            detail=detail,
            response_headers=response_headers,
        )

    def _wrap_transport_error(self, exc: httpx.TransportError) -> Exception:
        """Wrap a transport failure, allowing concrete gateways to add context."""

        return wrap_network_error(exc)

    def _classify_stream_http_status(
        self,
        status_code: int,
        *,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None:
        """Classify failure while establishing a stream, before any output."""
        self._classify_http_status(status_code, detail=detail, response_headers=response_headers)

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
        """Send a non-streaming chat completion request.

        Retries on retryable errors (429, 502, 503) via ``retry_async``.
        Fails immediately on auth errors (401/403).

        Args:
            messages: Conversation messages in OpenAI format.
            model_id: Exact model identifier sent to the API.
            **kwargs: Additional parameters (temperature, max_tokens, …).

        Returns:
            Parsed response dict from the provider.

        Raises:
            ProviderAuthError: 401 / 403 responses.
            ProviderRateLimitError: 429 responses (retried, then raised).
            NetworkError: Connection errors (retried, then raised).
            ProviderTimeoutError: Timeout errors (retried, then raised).
            ProviderError: Other HTTP errors.
        """

        request_headers = self._stable_request_headers(model_id, kwargs)
        # Capture the agent-selected effort before ``_build_payload`` consumes the
        # reasoning kwargs, so the observability signals below can name it.
        selected_effort = _selected_thinking_effort(kwargs)
        reasoning_fields = self._reasoning_fields(model_id)

        def describe() -> ReasoningIntent:
            # The swallowed-effort signal judges what this request actually
            # renders (catalog support, ladder snapping, dialect), not the raw
            # selection: a catalog non-reasoning Model has its effort stripped.
            return self.describe_reasoning_render(model_id, selected_effort or None)

        auth_recovery = OAuthRequestRecovery(self._token_getter, self._auth_config)

        def _handle_error_status(
            status_code: int,
            error_body: str,
            response_headers: httpx.Headers,
        ) -> None:
            detail = format_http_error_detail(status_code, error_body)
            warn_rejected_effort(
                status_code=status_code,
                detail=detail,
                model_id=model_id,
                selected_effort=selected_effort,
                provider_logger=_LOGGER,
            )
            self._classify_http_status(
                status_code,
                detail=detail,
                response_headers=response_headers,
            )

        async def _execute(request: PreparedRequest) -> dict[str, Any]:
            async def _attempt_headers() -> httpx.Headers:
                headers = httpx.Headers({**await self._build_headers(), **request.headers})
                headers.update(request_headers)
                return headers

            response = await post_json_with_retry(
                self._client,
                CHAT_COMPLETIONS_ENDPOINT,
                request,
                build_headers=_attempt_headers,
                handle_error_status=_handle_error_status,
                provider_context="OpenAI-compatible provider",
                auth_recovery=auth_recovery,
                wrap_transport_error=self._wrap_transport_error,
            )
            self._check_buffered_response(response)
            return response

        parsed = await execute_learning_from_rejections(
            _execute,
            self._request_plan(
                messages, model_id, partial(self._build_payload, messages, model_id, **kwargs)
            ),
            wire=self.wire,
            model_id=model_id,
            provider_label=self._config.id,
        )
        returned_reasoning = _openai_response_carries_reasoning(parsed, fields=reasoning_fields)
        message = _openai_response_message(parsed)
        found = _find_openai_reasoning(message, reasoning_fields) if message else None
        if found is not None:
            self.wire.observe_reasoning_field(model_id, found[0])
        elif returned_reasoning:
            self.wire.observe_reasoning_returned(model_id)
        warn_effort_swallowed(
            rendered=describe(),
            usage=parsed.get("usage"),
            returned_reasoning=returned_reasoning,
            model_id=model_id,
            provider_logger=_LOGGER,
        )
        return parsed

    # ------------------------------------------------------------------
    # stream() — SSE streaming
    # ------------------------------------------------------------------

    def _prepare_stream_payload(self, payload: dict[str, Any]) -> None:
        """Apply the generic OpenAI streaming request extensions.

        Concrete compatible providers can override this when their documented
        wire supports SSE but not OpenAI's optional ``stream_options`` field.
        """

        payload["stream"] = True
        _merge_stream_usage_options(payload)

    def _build_stream_payload(
        self,
        messages: list[dict[str, Any]],
        model_id: str,
        kwargs: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Build the streaming variant of the Chat Completions payload."""

        if (
            kwargs.get("tools")
            and self.wire_profile(model_id).request.options.get("tool_stream") is True
        ):
            kwargs = {"tool_stream": True, **kwargs}
        payload = self._build_payload(messages, model_id, **kwargs)
        if not payload.get("tools"):
            payload.pop("tool_stream", None)
        self._prepare_stream_payload(payload)
        return payload

    @override
    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        """Send a streaming request and yield normalized provider-agnostic deltas.

        Retries the initial connection on retryable errors (429, 502, 503).
        Once the stream is established, parses OpenAI-compatible SSE chunks
        into ``content_delta``, ``reasoning_delta``, ``reasoning_meta``,
        ``tool_call_delta``, and ``finish`` dictionaries until the ``[DONE]``
        marker is received.

        Args:
            messages: Conversation messages in OpenAI format.
            model_id: Exact model identifier sent to the API.
            **kwargs: Additional parameters (temperature, max_tokens, …).

        Yields:
            Normalized delta dictionaries consumed by the chat layer.

        Raises:
            ProviderAuthError: 401 / 403 responses.
            ProviderRateLimitError: 429 responses (retried, then raised).
            NetworkError: Connection and mid-stream read errors.
            ProviderTimeoutError: Timeout errors (initial connection retried;
                mid-stream timeouts raised).
            ProviderError: Other HTTP errors and in-band stream/provider
                error payloads.
        """
        request_headers = self._stable_request_headers(model_id, kwargs)
        plan = self._request_plan(
            messages, model_id, partial(self._build_stream_payload, messages, model_id, kwargs)
        )
        auth_recovery = OAuthRequestRecovery(self._token_getter, self._auth_config)

        def _handle_error_status(
            status_code: int,
            error_body: str,
            response_headers: httpx.Headers,
        ) -> None:
            self._classify_stream_http_status(
                status_code,
                detail=format_http_error_detail(status_code, error_body),
                response_headers=response_headers,
            )

        async def _stream_request(request: PreparedRequest) -> AsyncGenerator[dict[str, Any]]:
            async def _attempt_headers() -> dict[str, str]:
                headers = await self._build_headers()
                headers.update(request.headers)
                headers.update(request_headers)
                return headers

            response = await connect_streaming_with_retry(
                self._client,
                CHAT_COMPLETIONS_ENDPOINT,
                request,
                build_headers=_attempt_headers,
                handle_error_status=_handle_error_status,
                auth_recovery=auth_recovery,
                wrap_transport_error=self._wrap_transport_error,
            )
            async with aclosing(self._stream_response_deltas(response, model_id)) as deltas:
                async for delta in deltas:
                    yield delta

        async with aclosing(
            stream_learning_from_rejections(
                _stream_request,
                plan,
                wire=self.wire,
                model_id=model_id,
                provider_label=self._config.id,
            )
        ) as deltas:
            async for delta in deltas:
                yield delta

    async def _stream_response_deltas(
        self, response: httpx.Response, model_id: str
    ) -> AsyncGenerator[dict[str, Any]]:
        """Yield the normalized deltas of an established SSE stream, then close it."""

        tool_call_slots: set[int] = set()
        normalization_state: dict[str, Any] = {
            _OPENAI_STREAM_REASONING_FIELDS_STATE_KEY: self._reasoning_fields(model_id)
        }
        observed_reasoning_field = False
        seen_done_marker = False

        try:
            async for event in iter_sse_events(response):
                data = event.data
                if data is None:
                    # Every event without data is a transport comment.
                    yield {"type": "heartbeat"}
                    continue
                if data.strip() == SSE_DONE_MARKER:
                    seen_done_marker = True
                    break
                raw_chunk = parse_sse_json_data(
                    data,
                    context="OpenAI-compatible provider",
                )
                if not isinstance(raw_chunk, dict):
                    raise ProviderError(
                        "OpenAI-compatible provider sent non-object JSON in stream",
                        retryable=False,
                    )
                for normalized_delta in self._normalize_stream_chunk(
                    raw_chunk,
                    tool_call_slots,
                    normalization_state,
                ):
                    yield normalized_delta
                if not observed_reasoning_field:
                    field = normalization_state.get(_OPENAI_STREAM_REASONING_FIELD_SEEN_STATE_KEY)
                    if isinstance(field, str):
                        self.wire.observe_reasoning_field(model_id, field)
                        observed_reasoning_field = True
            for delta in flush_reasoning_details(normalization_state):
                yield delta
            if not seen_done_marker:
                raise NetworkError("Stream ended without [DONE] marker")
        except httpx.TimeoutException as exc:
            raise self._wrap_transport_error(exc) from exc
        except httpx.TransportError as exc:
            raise_stream_read_error(exc)
        finally:
            await response.aclose()

    def _normalize_stream_chunk(
        self,
        raw_chunk: dict[str, Any],
        tool_call_slots: set[int],
        normalization_state: dict[str, Any] | None = None,
    ) -> Iterable[dict[str, Any]]:
        return _normalize_openai_stream_chunk(
            raw_chunk,
            tool_call_slots,
            normalization_state=normalization_state,
        )


def _collapse_output_limit(payload: dict[str, Any], field: str) -> None:
    """Send exactly one output-limit field: the smallest positive alias value."""

    limits = [
        value
        for key in OUTPUT_LIMIT_PARAMETER_NAMES
        if (value := _positive_int(payload.pop(key, None))) is not None
    ]
    if limits:
        payload[field] = min(limits)
