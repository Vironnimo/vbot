"""Resolve the Account, credentials and live resources for one Adapter."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, tzinfo
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from core.providers.accounts import (
    DEFAULT_ACCOUNT_ID,
    Account,
    ConnectionRef,
    compose_connection_id,
)
from core.providers.adapter import ProviderAdapter, is_local_provider_base_url
from core.providers.adapter_types import adapter_type_for_config
from core.providers.http import ProviderHTTPTransportScope
from core.providers.providers import (
    ConnectionConfig,
    ProviderConfig,
)
from core.providers.token_getter import (
    COPILOT_API_ENDPOINT_EXTRA_KEY,
    OAuthTokenGetter,
    StaticTokenGetter,
    TokenGetter,
)
from core.settings.settings import effective_timezone_name
from core.utils.errors import ConfigError
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone

if TYPE_CHECKING:
    from core.providers.runtime import ProviderRuntime

_LOGGER = get_logger("providers.runtime")


@dataclass(frozen=True)
class AccountHTTP:
    """Credentials and transport scope for the same resolved Account."""

    account_id: str
    token: TokenGetter
    transport: ProviderHTTPTransportScope


def prepare_http(
    runtime: ProviderRuntime,
    connection: ConnectionRef,
    config: ConnectionConfig,
    account_id: str | None,
) -> AccountHTTP:
    selected = _http_account_id(runtime, connection.provider_id, config, account_id)
    return AccountHTTP(
        selected,
        token_getter(runtime, connection, config, selected),
        runtime._http_transports.scope(connection.provider_id, config.id, selected),
    )


def _http_account_id(
    runtime: ProviderRuntime, provider_id: str, config: ConnectionConfig, account_id: str | None
) -> str:
    if config.type == "external":
        return runtime._credentials.resolve_account_id(
            provider_id, config.id, account_id=account_id
        )
    if account_id is not None:
        return account_id
    if config.type != "none":
        return runtime._credentials.resolve_account_id(provider_id, config.id)
    return DEFAULT_ACCOUNT_ID


def build_adapter(
    runtime: ProviderRuntime,
    provider_config: ProviderConfig,
    connection_config: ConnectionConfig,
    http: AccountHTTP,
) -> ProviderAdapter:
    """Bind Adapter-specific dependencies, endpoint metadata and the same Account's wire route."""
    provider_id = provider_config.id
    account_id = http.account_id
    adapter_class = adapter_type_for_config(provider_config)
    if adapter_class is None:
        raise ConfigError(
            f"Unknown adapter type '{provider_config.adapter}' for provider '{provider_id}'"
        )

    from core.providers.claude_agent import ClaudeAgentAdapter
    from core.providers.github_copilot import GitHubCopilotAdapter
    from core.providers.lmstudio import LMStudioAdapter
    from core.providers.ollama import OllamaAdapter
    from core.providers.openai import OpenAIAdapter
    from core.providers.opencode_go import OpenCodeGoAdapter
    from core.providers.openrouter import OpenRouterAdapter

    extra_kwargs: dict[str, Any] = {"http_transport": http.transport}
    if adapter_class is ClaudeAgentAdapter:
        extra_kwargs["sessions"] = runtime._claude_sessions
        extra_kwargs["connection_id"] = connection_config.id
    if adapter_class in (OllamaAdapter, LMStudioAdapter):
        extra_kwargs["local_context_resolver"] = runtime._local_context_resolver(provider_id)
    if adapter_class is LMStudioAdapter:
        extra_kwargs["loaded_context_reporter"] = runtime._loaded_context_reporter(provider_id)
        extra_kwargs["has_loaded_context"] = lambda model: runtime._has_loaded_context(
            provider_id, model
        )
    if adapter_class is OpenRouterAdapter:
        extra_kwargs["routing"] = runtime._storage.load_openrouter_routing_settings()
    if adapter_class in (OpenAIAdapter, OpenCodeGoAdapter):
        # A Session's Responses socket and continuation outlive the Run's Adapter.
        extra_kwargs["responses_transports"] = runtime._responses_transports
        extra_kwargs["responses_connection"] = (provider_id, connection_config.id)
        extra_kwargs["responses_account"] = account_id

    base_url = connection_config.base_url
    if adapter_class is GitHubCopilotAdapter:
        selected = ConnectionRef(
            provider_id, compose_connection_id(provider_id, connection_config.id, account_id)
        )
        copilot_endpoint = runtime.get_connection_token_extra(selected).get(
            COPILOT_API_ENDPOINT_EXTRA_KEY
        )
        if copilot_endpoint:
            base_url = copilot_endpoint

    # Resolve fallible Settings/profile reads before constructing an owned client.
    from hashlib import sha256

    wire_profiles = runtime._wire_profiles.bind(provider_id, connection_config.id).for_route(
        endpoint=sha256((base_url or provider_config.base_url or "").encode()).hexdigest(),
        account_id=account_id,
    )
    display_timezone = _display_timezone(runtime)
    adapter = cast(Any, adapter_class)(
        provider_config,
        http.token,
        base_url,
        connection_config.auth,
        model_lookup=partial(runtime._resolve_model, provider_id),
        debug_recorder=runtime.debug_recorder(),
        connection_mode=connection_config.mode,
        **extra_kwargs,
    )
    adapter.bind_wire_profiles(wire_profiles)
    adapter.bind_availability(provider_config.ensure_available)
    adapter.local_endpoint = is_local_provider_base_url(base_url or provider_config.base_url)
    adapter.display_timezone = display_timezone
    return cast(ProviderAdapter, adapter)


def _display_timezone(runtime: ProviderRuntime) -> tzinfo:
    """The Settings timezone, in which Adapters name Provider-reported times."""

    try:
        return named_timezone(effective_timezone_name(runtime._storage.load_settings()))
    except OSError, ValueError:
        _LOGGER.warning("Failed to load application timezone", exc_info=True)
        return UTC


def token_getter(
    runtime: ProviderRuntime,
    connection: ConnectionRef,
    connection_config: ConnectionConfig,
    account_id: str | None,
) -> TokenGetter:
    provider_id = connection.provider_id
    if connection_config.type == "external":
        return StaticTokenGetter("")
    resolved_connection_id = (
        f"{provider_id}:{connection_config.id}:{account_id}"
        if account_id is not None
        else connection.connection_id
    )
    if connection_config.type in {"none", "api_key"} or (
        connection_config.type == "oauth" and connection_config.oauth is None
    ):
        return StaticTokenGetter(
            runtime._credentials.get_credentials(provider_id, resolved_connection_id)
        )
    if connection_config.type == "oauth" and connection_config.oauth is not None:
        resolved_account_id = account_id
        if resolved_account_id is None:
            resolved_account_id = runtime._credentials.resolve_account_id(
                provider_id,
                connection_config.id,
            )
        return OAuthTokenGetter(
            runtime._token_store,
            Account(provider_id, connection_config.id, resolved_account_id),
            connection_config.oauth,
        )
    raise ConfigError(
        f"Unknown connection type '{connection_config.type}' for provider '{provider_id}' "
        f"connection '{connection_config.id}'"
    )
