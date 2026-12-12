"""Native Anthropic provider policy layered over the reusable Messages wire.

Request shaping (sampling parameters, reasoning, media, prompt caching) lives in
``resources/wire/anthropic.json``; this Adapter owns discovery and the catalog."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, override

import httpx

from core.models.models import (
    REASONING_CONTROL_BUDGET,
    REASONING_CONTROL_LEVELS,
    Capabilities,
    Model,
    ReasoningCapabilities,
)
from core.providers.adapter import ModelLookup
from core.providers.anthropic_compatible import (
    ANTHROPIC_OVERLOADED_STATUS,
    ANTHROPIC_VERSION,
    AnthropicCompatibleAdapter,
)
from core.providers.errors import ProviderError
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.token_getter import TokenGetter
from core.utils.http_status import parse_retry_after

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder
    from core.providers.http import ProviderHTTPTransportScope


MODELS_DISCOVERY_PAGE_SIZE = "1000"
ANTHROPIC_METADATA_KEY = "anthropic"
SUPPORTS_TEMPERATURE_METADATA_FIELD = "supports_temperature"
ANTHROPIC_EFFORT_LEVEL_ORDER = ("low", "medium", "high", "xhigh", "max")
ANTHROPIC_SMALL_CONTEXT_MAX_IMAGES = 100
ANTHROPIC_SMALL_CONTEXT_WINDOW = 200_000


class AnthropicAdapter(AnthropicCompatibleAdapter):
    """Concrete Anthropic provider with native discovery and model policy."""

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
        super().__init__(
            config,
            token_getter,
            base_url,
            auth_config,
            model_lookup,
            debug_recorder,
            connection_mode=connection_mode,
            http_transport=http_transport,
            client=client,
            api_version=ANTHROPIC_VERSION,
            extra_retryable_statuses=frozenset({ANTHROPIC_OVERLOADED_STATUS}),
        )

    @override
    def _classify_http_status(
        self,
        status_code: int,
        *,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None:
        """Honor Anthropic's retry directive on transient Messages failures."""
        try:
            super()._classify_http_status(
                status_code, detail=detail, response_headers=response_headers
            )
        except ProviderError as error:
            # https://platform.claude.com/docs/en/api/errors#retries
            # Preserve auth, spend caps, size and validation refusals. An
            # explicit yes can opt even a non-idempotent POST into recovery.
            hint = response_headers.get("x-should-retry", "").strip().lower()
            if (
                hint == "true"
                and not error.retryable
                and (status_code in (408, 409) or 500 <= status_code < 600)
            ):
                failure = ProviderError(str(error), retryable=True)
                failure.retry_after = parse_retry_after(response_headers)
            elif hint == "false" and error.retryable:
                # Do not retry the same request. A configured fallback can
                # still use a different route, as for the original failure.
                failure = ProviderError(str(error), retryable=False)
                failure.fallback_scope = "route"
                failure.public_error_kind = (
                    "rate_limit" if status_code == 429 else "provider_overloaded"
                )
            else:
                raise
            failure.status_code = status_code
            raise failure from error

    @override
    def request_image_limit(self, model_id: str) -> int | None:
        # The wire file declares the documented 600 images per request; Anthropic
        # documents 100 for Models with a context window up to 200k.
        limit = super().request_image_limit(model_id)
        context_window = self._model_context_window(model_id)
        if context_window is not None and context_window <= ANTHROPIC_SMALL_CONTEXT_WINDOW:
            return min(limit, ANTHROPIC_SMALL_CONTEXT_MAX_IMAGES) if limit is not None else None
        return limit

    @classmethod
    def discovery_headers(
        cls,
        _provider_config: ProviderConfig,
        credential_value: str,
        headers: Mapping[str, str],
        *,
        connection: ConnectionConfig | None = None,
    ) -> dict[str, str]:
        """Add the native version header required by Anthropic discovery."""

        del credential_value, connection
        return {**headers, "anthropic-version": ANTHROPIC_VERSION}

    @classmethod
    def discovery_params(cls, *, connection: ConnectionConfig | None = None) -> dict[str, str]:
        """Request the full native Anthropic model lineup."""

        del connection
        return {"limit": MODELS_DISCOVERY_PAGE_SIZE}

    @classmethod
    def normalize_catalog_entry(
        cls,
        raw: Mapping[str, Any],
        defaults: Mapping[str, Any] | None = None,
    ) -> Model:
        """Normalize one rich native Anthropic catalog entry."""

        del defaults
        model_id = _read_catalog_string(raw, "id")
        name = _read_catalog_string(raw, "display_name") or model_id
        caps = _catalog_mapping(raw, "capabilities")
        thinking = _catalog_mapping(caps, "thinking")
        thinking_types = _catalog_mapping(thinking, "types")
        reported_reasoning = thinking.get("supported")
        reasoning_supported = reported_reasoning if isinstance(reported_reasoning, bool) else None
        adaptive = _catalog_supported(thinking_types, "adaptive")
        enabled = _catalog_supported(thinking_types, "enabled")
        effort_levels = tuple(
            level
            for level in ANTHROPIC_EFFORT_LEVEL_ORDER
            if _catalog_supported(_catalog_mapping(caps, "effort"), level)
        )
        control, levels = _anthropic_reasoning_control(
            reasoning_supported is True,
            adaptive=adaptive,
            enabled=enabled,
            effort_levels=effort_levels,
        )

        image = _catalog_supported(caps, "image_input")
        pdf = _catalog_supported(caps, "pdf_input")
        input_modalities = ("text", *(("image",) if image else ()), *(("pdf",) if pdf else ()))

        return Model(
            model_id=model_id,
            name=name,
            capabilities=Capabilities(
                vision=image,
                tools=True,
                json_mode=_catalog_supported(caps, "structured_outputs"),
                reasoning=ReasoningCapabilities(
                    supported=reasoning_supported,
                    control=control,
                    levels=levels,
                ),
                input_modalities=input_modalities,
                output_modalities=("text",),
            ),
            context_window=_read_catalog_int(raw, "max_input_tokens"),
            max_output_tokens=_read_catalog_int(raw, "max_tokens"),
            metadata={
                ANTHROPIC_METADATA_KEY: {
                    SUPPORTS_TEMPERATURE_METADATA_FIELD: _anthropic_supports_temperature(
                        reasoning_supported is True,
                        adaptive=adaptive,
                        enabled=enabled,
                    )
                }
            },
        )


def _anthropic_reasoning_control(
    supported: bool,
    *,
    adaptive: bool,
    enabled: bool,
    effort_levels: tuple[str, ...],
) -> tuple[str | None, tuple[str, ...]]:
    if not supported:
        return None, ()
    if adaptive:
        return REASONING_CONTROL_LEVELS, effort_levels
    if enabled:
        return REASONING_CONTROL_BUDGET, ()
    return None, ()


def _anthropic_supports_temperature(
    supported: bool,
    *,
    adaptive: bool,
    enabled: bool,
) -> bool:
    return not (supported and adaptive and not enabled)


def _read_catalog_string(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    return value if isinstance(value, str) else ""


def _read_catalog_int(raw: Mapping[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _catalog_mapping(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = raw.get(key)
    return value if isinstance(value, Mapping) else {}


def _catalog_supported(raw: Mapping[str, Any], key: str) -> bool:
    node = raw.get(key)
    return isinstance(node, Mapping) and node.get("supported") is True
