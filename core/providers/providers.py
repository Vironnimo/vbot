"""Provider configuration dataclass and registry.

A ``ProviderConfig`` holds the static settings that distinguish one provider
from another: base URL, auth connections, default parameters, and optional
extra headers.  Configs are frozen (immutable) and loaded from JSON files
under ``resources/providers/``.

``ProviderRegistry`` reads every ``.json`` file in that directory, parses
each into a ``ProviderConfig``, and indexes them by provider ID.  Loading
is cached — the second call with the same *resources_dir* returns the same
registry instance without re-reading disk.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from inspect import isabstract
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from core.utils.errors import ConfigError, ProviderError
from core.utils.ids import is_reserved_name, reserved_name_message
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.providers.adapter import ProviderAdapter

_LOGGER = logging.getLogger("vbot.providers")
_PROVIDER_RELOAD_WORKERS = BoundedWorkerPool(name="provider-reload", max_workers=2)
_PROVIDER_CONFIG_ERRORS = (
    ConfigError,
    KeyError,
    OSError,
    RecursionError,
    TypeError,
    UnicodeError,
    ValueError,
)

# Last-resort context-window floor, used when neither the model nor the
# provider config supplies a window (e.g. custom models and thin providers
# whose endpoint reports no window). Conservative: better to under-promise the
# budget (compaction triggers a little early, the token badge reads a little
# low) than to over-promise and let a real request blow past the model's true
# window. It must still hold a normal Session, though: vBot's own System Prompt
# and Tool definitions alone can exceed 8k tokens, so 32768, which every
# current chat model clears, keeps an unknown Model usable. This is a read-side
# FLOOR, never written into the catalog as a discovered fact (see
# ``resolve_context_window``).
GLOBAL_CONTEXT_WINDOW_FLOOR = 32768

# Default cap for the EFFECTIVE context window of flagged-local models (e.g.
# Ollama). A local endpoint reports the model's *theoretical* max (262k for an
# 8B model), which says nothing about the user's hardware — and Ollama silently
# truncates the prompt when the real window is smaller. Capping the effective
# window keeps assumption == reality: vBot budgets against this window AND
# requests exactly it from the local server (``options.num_ctx``). Per-model
# user overrides live in settings ``local_models.context_windows`` (see
# ``resolve_effective_context_window``).
LOCAL_CONTEXT_DEFAULT_CAP = 32768

# Tokenizers and Provider-side Tool framing differ from vBot's shared request
# estimator. The estimated part of a request's input carries this margin: a
# share of the estimate with a small absolute floor. Measured input carries none.
REQUEST_ESTIMATE_MARGIN_RATIO = 0.25
REQUEST_ESTIMATE_MIN_MARGIN_TOKENS = 256
REQUEST_OUTPUT_ALLOWANCE_CAP = 131_072
"""The largest output allowance vBot asks for on its own account.

An allowance reserves room in the Context window whether or not a reply uses
it, and a gateway checks ``input + allowance`` before the Model runs, so a
catalog ceiling near the window turns ordinary inputs into rejections. An
explicit caller limit and a wire profile's ``output_limit_default`` are not
bound by this.
"""


def custom_provider_credential_key(provider_id: str) -> str:
    """Return the deterministic environment key for a normalized Custom Provider id."""

    return f"VBOT_CUSTOM_{provider_id.replace('-', '_').upper()}_API_KEY"


@dataclass(frozen=True)
class RequestInput:
    """One request's input tokens and the part of them that rests on a local estimate.

    ``tokens`` is the input the request is budgeted with. When the Provider
    measured an earlier request, ``tokens`` is that measurement plus the
    estimated change since, and only the change is estimated; otherwise the
    whole value is a local estimate. Only the estimated part carries the
    estimation margin: a measured value is used as reported.
    """

    tokens: int
    estimated: bool
    estimated_tokens: int

    @classmethod
    def estimate(cls, tokens: int) -> RequestInput:
        """A request whose whole input is a local estimate."""
        tokens = max(0, int(tokens))
        return cls(tokens, True, tokens)

    @classmethod
    def measured(cls, tokens: int, *, estimated_change: int | None = None) -> RequestInput:
        """Provider-measured input, plus an estimated change since the measurement if any."""
        if estimated_change is None:
            return cls(max(0, int(tokens)), False, 0)
        return cls(max(0, int(tokens)), True, abs(int(estimated_change)))

    @property
    def margin(self) -> int:
        """Tokens the estimated part may be off by; zero for an unchanged measurement."""
        if not self.estimated:
            return 0
        return max(
            math.ceil(self.estimated_tokens * REQUEST_ESTIMATE_MARGIN_RATIO),
            REQUEST_ESTIMATE_MIN_MARGIN_TOKENS,
        )

    @property
    def upper_bound(self) -> int:
        """The largest input this request may really have."""
        return self.tokens + self.margin


def resolve_request_output_limit(
    *,
    explicit_limit: Any,
    output_limit_default: Any = None,
    model_output_limit: Any,
    provider_default: Any,
    effective_context_window: int,
    request_input: RequestInput,
    input_limit: int | None = None,
    minimum_output_tokens: int = 0,
) -> int | None:
    """Resolve and context-clamp one request's output-token allowance.

    Precedence is explicit positive caller limit, the wire profile's
    ``output_limit_default`` up to the Model ceiling, positive Model ceiling,
    then positive Provider default; the last two stay within
    :data:`REQUEST_OUTPUT_ALLOWANCE_CAP`. The input must fit the Provider's input
    limit (``input_limit``, when it reports one) and leave room in the effective
    context window; otherwise the request fails before I/O with a
    non-retryable error asking for Compaction. That check runs whether or not
    an allowance exists: Models without a known ceiling get no ``max_tokens``
    on the wire but still fail locally instead of overflowing remotely.

    An allowance is capped to the room the input leaves, minus the estimation
    margin of its estimated part (:attr:`RequestInput.margin`). The margin takes
    at most half of the remaining room, so the allowance shrinks steadily as
    the input grows and never jumps back up near the window's end. A positive
    ``minimum_output_tokens`` protects a stable thinking budget: clamping can
    consume the margin but cannot cross that floor, and insufficient room for
    it fails before I/O rather than changing thinking.
    """

    requested = _positive_int(explicit_limit) or curated_output_limit(
        output_limit_default, model_output_limit
    )
    if requested is None:
        ceiling = _positive_int(model_output_limit) or _positive_int(provider_default)
        if ceiling is not None:
            requested = min(ceiling, max(REQUEST_OUTPUT_ALLOWANCE_CAP, minimum_output_tokens))

    input_tokens = request_input.tokens
    if input_limit is not None and input_tokens > input_limit:
        raise ProviderError(
            "Request input exceeds the Model's input limit; compact the Context before "
            f"retrying (input_tokens={input_tokens}, input_limit={input_limit})",
            retryable=False,
        )
    remaining = effective_context_window - input_tokens
    if minimum_output_tokens > 0 and remaining < minimum_output_tokens:
        raise ProviderError(
            "Request input leaves insufficient capacity for the unchanged thinking budget; "
            "compact the Context before retrying "
            f"(input_tokens={input_tokens}, "
            f"minimum_output_tokens={minimum_output_tokens}, "
            f"context_window={effective_context_window})",
            retryable=False,
        )
    if remaining <= 0:
        raise ProviderError(
            "Request input leaves no output capacity in the Model context window; "
            "compact the Context before retrying "
            f"(input_tokens={input_tokens}, context_window={effective_context_window})",
            retryable=False,
        )
    if requested is None:
        # No output allowance to resolve — the capacity checks above were the job.
        return None
    available_output = max(remaining - request_input.margin, (remaining + 1) // 2)
    return min(requested, max(available_output, minimum_output_tokens))


def curated_output_limit(output_limit_default: Any, model_output_limit: Any) -> int | None:
    """Return the allowance a wire profile chose, within the Model ceiling."""

    chosen = _positive_int(output_limit_default)
    ceiling = _positive_int(model_output_limit)
    return min(chosen, ceiling) if chosen is not None and ceiling is not None else chosen


def _positive_int(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


# ---------------------------------------------------------------------------
# Nested dataclass for auth configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuthConfig:
    """Authentication configuration for a provider.

    Attributes:
        header: HTTP header name for the API key (e.g. ``"Authorization"``).
        prefix: Value prefix prepended to the key (e.g. ``"Bearer "``).
        credential_key: Credential identifier used to look up the API key.
    """

    header: str
    prefix: str
    credential_key: str = ""


VALID_CONNECTION_TYPES = frozenset({"api_key", "oauth", "none", "external"})
VALID_OAUTH_FLOWS = frozenset({"device"})
STANDARD_DEVICE_FLOW = "oauth2"
OPENAI_CODEX_DEVICE_FLOW = "openai_codex"
MINIMAX_OAUTH_DEVICE_FLOW = "minimax_oauth"
NOUS_OAUTH_DEVICE_FLOW = "nous_oauth"
OPENCODE_OAUTH_DEVICE_FLOW = "opencode_oauth"
XAI_OAUTH_DEVICE_FLOW = "xai_oauth"
VALID_DEVICE_FLOWS = frozenset(
    {
        STANDARD_DEVICE_FLOW,
        OPENAI_CODEX_DEVICE_FLOW,
        MINIMAX_OAUTH_DEVICE_FLOW,
        NOUS_OAUTH_DEVICE_FLOW,
        OPENCODE_OAUTH_DEVICE_FLOW,
        XAI_OAUTH_DEVICE_FLOW,
    }
)
UNIX_MILLISECONDS_PER_SECOND = 1000
UNIX_MILLISECONDS_DETECTION_DIVISOR = 2


def resolve_minimax_oauth_expiry(value: Any, *, now: datetime) -> datetime:
    """Resolve MiniMax's ambiguous ``expired_in`` field to a UTC instant.

    MiniMax has returned this field both as a TTL in seconds and as an absolute
    Unix timestamp in milliseconds. A genuine TTL is many orders of magnitude
    below half the current Unix-millisecond timestamp, so the two shapes can be
    distinguished without guessing a fixed calendar cutoff.
    """

    if isinstance(value, bool):
        raise ValueError("MiniMax OAuth expired_in must be an integer")
    try:
        raw_value = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("MiniMax OAuth expired_in must be an integer") from exc
    if raw_value <= 0:
        raise ValueError("MiniMax OAuth expired_in must be positive")

    normalized_now = now.astimezone(UTC)
    now_milliseconds = int(normalized_now.timestamp() * UNIX_MILLISECONDS_PER_SECOND)
    if raw_value > now_milliseconds // UNIX_MILLISECONDS_DETECTION_DIVISOR:
        return datetime.fromtimestamp(raw_value / UNIX_MILLISECONDS_PER_SECOND, tz=UTC)
    return normalized_now + timedelta(seconds=raw_value)


@dataclass(frozen=True)
class OAuthConfig:
    """OAuth flow metadata for a provider connection."""

    flow: str
    client_id: str
    device_auth_url: str
    token_url: str
    scopes: list[str]
    token_exchange_url: str | None = None
    device_flow: str = STANDARD_DEVICE_FLOW
    verification_uri: str | None = None
    redirect_uri: str | None = None
    expires_in: int | None = None


@dataclass(frozen=True)
class ConnectionConfig:
    """Authentication connection configuration for a provider.

    Attributes:
        id: Local connection identifier within the provider config.
        type: Connection kind: ``api_key``, ``oauth``, ``none`` (keyless), or
            ``external`` (the installed program owns its authentication).
        label: Human-readable display label.
        auth: Authentication configuration for this connection. Empty for
            ``none`` and ``external`` connections, which store no credential.
        base_url: Optional provider base URL override for this connection.
        mode: Optional wire-variant selector freely interpreted by the
            provider adapter (e.g. ``"codex_responses"``). Per-connection;
            provider-level has no equivalent.
        models_endpoint: Optional per-connection discovery endpoint path
            (e.g. ``"/codex/models"``). Overrides the provider-level
            ``models_endpoint`` when set.
        auto_refresh: Whether the runtime refreshes this connection's model
            catalog automatically (at startup and on picker open, throttled).
            Meant for local endpoints (e.g. Ollama) whose installed-model set
            changes outside vBot; remote catalogs stay explicit-refresh only.
        catalog_requires_credentials: Whether catalog discovery requires the
            Connection credential. Defaults to ``True``; set ``False`` only
            when the Provider documents its model-list and detail endpoints as
            public while inference on the same Connection remains authenticated.
    """

    id: str
    type: str
    label: str
    auth: AuthConfig
    base_url: str | None = None
    oauth: OAuthConfig | None = None
    mode: str | None = None
    models_endpoint: str | None = None
    auto_refresh: bool = False
    catalog_requires_credentials: bool = True
    # Guidance only: vBot never executes a setup command or collects its login.
    setup_command: str | None = None
    setup_url: str | None = None


def connection_default_enabled(connection: ConnectionConfig) -> bool:
    """Return whether *connection* is enabled when the user has not decided.

    Keyed connections (``api_key``/``oauth``) default to enabled — their
    credential requirement already gates them, so presence of a key/login is
    the opt-in. Keyless ``none`` connections (local endpoints like Ollama)
    default to disabled: they pass every credential gate, so without an
    explicit user opt-in vBot would probe and list a service the user may
    never run. Per-connection user overrides live in settings
    ``providers.connections`` and win over this default.
    """

    return connection.type not in {"none", "external"}


# ---------------------------------------------------------------------------
# Provider configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderConfig:
    """Immutable configuration for a single provider.

    Attributes:
        id: Unique provider identifier (matches the JSON ``id`` field and
            is used as the registry key).
        name: Human-readable provider name.
        adapter: Adapter class selector (e.g. ``"openai_compatible"``,
            ``"anthropic"``).
        base_url: Base URL for the provider API.
        connections: Authentication connection configurations.
        defaults: Optional default request parameters (e.g. ``max_tokens``,
            ``temperature``).
        extra_headers: Optional provider-specific HTTP headers.
        models_endpoint: Optional path to the models listing endpoint
            (e.g. ``"/models"``).  Reserved for future dynamic model refresh.
        models_dev_id: Optional models.dev provider key for this vBot provider
            (e.g. vBot ``"opencode-go"`` may map to models.dev ``"opencode"``).
            When absent, the vBot provider id is the models.dev id (the common
            case). Used by the refresh-time lift mechanism to find a provider's
            section inside the models.dev catalog; the at-load canonical join
            does *not* depend on it. Read via :meth:`effective_models_dev_id`.
        catalog_exclusions: Exact wire model ids a provider's listing endpoint
            advertises but cannot currently serve. Discovery skips them, so
            they never enter the usable projection.
        catalog_scope: Whether the catalog is shared across installations or
            belongs to this instance. Only shared catalogs may ship with vBot;
            local inventories and Custom Providers are instance-scoped.
        zdr: The Provider explicitly declares Zero Data Retention across
            all Models, Connections and Accounts.
        context_window: Optional per-provider read-side default context window,
            applied when a model on this provider has no window of its own
            (``Model.context_window is None``). This is a READ-SIDE FACT
            default, not a request-shaping default — a provider whose endpoint
            reliably reports no window (e.g. a thin gateway) can name one sane
            window here so its models resolve a usable budget instead of falling
            all the way to the global floor. Distinct from ``defaults`` (which
            holds request-shaping params like ``max_tokens``). Consumed by
            :func:`resolve_context_window`.
    """

    id: str
    name: str
    adapter: str
    base_url: str
    connections: list[ConnectionConfig] = field(default_factory=list)
    defaults: dict[str, Any] | None = None
    extra_headers: dict[str, str] | None = None
    models_endpoint: str | None = None
    models_dev_id: str | None = None
    context_window: int | None = None
    catalog_exclusions: frozenset[str] = frozenset()
    catalog_scope: str = "shared"
    custom: bool = False
    # Registration metadata is runtime-only; persisted Provider documents keep
    # the same shape. Carrying it with the config keeps discovery and inference
    # on the exact same registration without a process-wide mutable registry.
    extension_adapter: type[ProviderAdapter] | None = field(default=None, repr=False, compare=False)
    registration_active: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    zdr: bool = False

    def ensure_available(self) -> None:
        """Refuse retained configurations after their Extension registration retires."""
        if self.registration_active is not None and not self.registration_active():
            raise ConfigError(f"Provider '{self.id}' is no longer available; reload its Extension")

    def effective_models_dev_id(self) -> str:
        """Return the models.dev provider key for this provider.

        Falls back to ``self.id`` when ``models_dev_id`` is not set — the
        common case where the vBot provider id already matches models.dev.
        """

        return self.models_dev_id or self.id

    def get_connection(self, local_id: str) -> ConnectionConfig:
        """Return a connection by its local provider-scoped ID."""

        for connection in self.connections:
            if connection.id == local_id:
                return connection
        raise KeyError(
            f"No connection config found for id '{local_id}' on provider '{self.id}'. "
            f"Available: {', '.join(connection.id for connection in self.connections)}"
        )


def resolve_context_window(
    model_context_window: int | None,
    provider_config: ProviderConfig | None,
) -> int:
    """Resolve a usable context window through the read-side default chain.

    The single source of truth for "what window do we actually use" so no
    read-side caller (compaction, token budget, ``/status``, the agent payload)
    re-implements the chain. A missing fact stays missing in the data
    (``Model.context_window is None``); this fills the gap at use time only:

    1. The model's own window when it is a positive int (the discovered fact).
    2. Else the provider config's ``context_window`` default when positive
       (a per-provider read-side default for thin/window-less endpoints).
    3. Else :data:`GLOBAL_CONTEXT_WINDOW_FLOOR` — the conservative last resort
       that keeps custom and window-less models alive.

    Non-positive values at any layer (a stray ``0`` from an old catalog, a
    misconfigured provider default) are treated as "unknown" and skipped, so a
    fake ``0`` can never reach a caller as a real budget. The return is always a
    positive int, so callers never divide by zero or render a NaN.

    Args:
        model_context_window: The model's ``context_window`` (``None`` / a
            non-positive stray means "unknown").
        provider_config: The provider config of the model's provider, or
            ``None`` when it cannot be resolved (custom/unknown provider).

    Returns:
        A positive context window to use downstream.
    """

    if model_context_window is not None and model_context_window > 0:
        return model_context_window
    if provider_config is not None:
        provider_default = provider_config.context_window
        if provider_default is not None and provider_default > 0:
            return provider_default
    return GLOBAL_CONTEXT_WINDOW_FLOOR


def context_capacity(context_window: int, input_limit: int | None) -> int:
    """The input tokens one request may hold: the context window or a smaller input limit.

    ``input_limit`` is the Provider-reported maximum input of one request
    (``ProviderAdapter.input_token_limit``); ``None`` means none is reported.
    """

    if input_limit is None or input_limit <= 0:
        return context_window
    return min(context_window, input_limit)


def model_has_zdr(provider: ProviderConfig | None, model_metadata: Mapping[str, Any]) -> bool:
    """Only an explicit declaration for this Provider and Model qualifies."""
    if provider is None:
        return False
    facts = model_metadata.get(provider.id.replace("-", "_"))
    if isinstance(facts, Mapping) and "zdr" in facts:
        return facts["zdr"] is True
    return getattr(provider, "zdr", False) is True


def model_is_local(model_metadata: Mapping[str, Any] | None) -> bool:
    """Return whether a model is flagged as running on local hardware.

    Locality is a model fact stamped at refresh into the provider-scoped
    metadata blob (``metadata.<provider>.local: true`` — Ollama today, any
    future local provider the same way). The check is provider-agnostic: any
    provider blob carrying ``local: true`` flags the model.
    """

    if not model_metadata:
        return False
    for provider_blob in model_metadata.values():
        if isinstance(provider_blob, Mapping) and provider_blob.get("local") is True:
            return True
    return False


def resolve_effective_context_window(
    model_context_window: int | None,
    provider_config: ProviderConfig | None,
    *,
    model_metadata: Mapping[str, Any] | None = None,
    model_key: str = "",
    local_context_windows: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
) -> int:
    """Resolve the context window vBot actually budgets against.

    For models NOT flagged local this is exactly :func:`resolve_context_window`
    (trust the reported window — applies to remote providers, proxied ``:cloud``
    models, and the direct cloud connection alike).

    For flagged-local models (see :func:`model_is_local`) the *theoretical* max
    the endpoint reports is not trusted as a budget. The effective window is:

    1. The user-configured value from settings ``local_models.context_windows``
       (keyed ``"<provider>/<model_id>"``), when positive.
    2. Else ``min(LOCAL_CONTEXT_DEFAULT_CAP, resolved chain value)`` — the
       conservative default that fits commodity hardware.

    The same value is enforced on the wire (Ollama ``options.num_ctx``), used
    for compaction budgeting, ``/status``, and the picker suitability filter,
    so assumption and reality never drift apart.

    Args:
        model_context_window: The model's raw ``context_window`` fact.
        provider_config: The model's provider config (for the default chain).
        model_metadata: The model's ``metadata`` blob (locality flag source).
        model_key: The settings key ``"<provider>/<model_id>"``.
        local_context_windows: Live local Context windows, or a reader called for local Models only.
    """

    if not model_is_local(model_metadata):
        return resolve_context_window(model_context_window, provider_config)

    windows = local_context_windows() if callable(local_context_windows) else local_context_windows
    configured = (windows or {}).get(model_key)
    if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
        return configured
    return min(
        LOCAL_CONTEXT_DEFAULT_CAP,
        resolve_context_window(model_context_window, provider_config),
    )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

# Module-level cache keyed by the resolved resources directory path.
_registry_cache: dict[Path, ProviderRegistry] = {}


def _oauth_keys(config: ProviderConfig) -> list[str]:
    from core.providers.token_store import oauth_registration_key

    return [
        oauth_registration_key(config.id, connection.id)
        for connection in config.connections
        if connection.type == "oauth"
    ]


def _claim_oauth_keys(config: ProviderConfig, reserved: set[str]) -> None:
    keys = _oauth_keys(config)
    if len(set(keys)) != len(keys) or not reserved.isdisjoint(keys):
        raise ConfigError(f"Provider '{config.id}' conflicts with a registered OAuth Connection")
    reserved.update(keys)


def _registered_oauth_keys(configs: Mapping[str, ProviderConfig]) -> set[str]:
    keys: set[str] = set()
    for config in configs.values():
        _claim_oauth_keys(config, keys)
    return keys


class ProviderRegistry:
    """Loads, caches, and serves ``ProviderConfig`` instances by provider ID.

    Usage::

        registry = ProviderRegistry.load(Path("resources"))
        config = registry.get("openai")
        all_ids = registry.list_ids()
    """

    def __init__(self, configs: dict[str, ProviderConfig]) -> None:
        _registered_oauth_keys(configs)
        self._configs: dict[str, ProviderConfig] = configs
        self._base_configs = configs
        self._extension_configs: dict[str, tuple[object, ProviderConfig]] = {}
        self._reload_lock = Lock()
        self._reload_generation = 0

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    def load(
        cls,
        resources_dir: Path,
        *,
        custom_providers: Mapping[str, Mapping[str, Any]] | None = None,
        tolerate_invalid: bool = False,
    ) -> ProviderRegistry:
        """Read bundled Provider JSON and overlay optional Custom Providers.

        The first call for a given *resources_dir* reads and parses every
        ``resources/providers/*.json`` file.  Subsequent calls with the same
        directory return the cached bundled-only instance without touching disk
        again. A supplied Custom Provider mapping always gets an isolated
        registry because it belongs to one data directory and must never mutate
        another Runtime that uses the same bundled resources.

        Args:
            resources_dir: Path to the ``resources/`` root directory.

        Returns:
            A ``ProviderRegistry`` indexed by provider ID.

        Raises:
            KeyError: If two provider configs share the same ``id``.
        """
        if custom_providers is not None or tolerate_invalid:
            return cls(
                cls._assemble_configs(
                    resources_dir,
                    custom_providers or {},
                    tolerate_invalid=tolerate_invalid,
                )
            )

        cache_key = resources_dir.resolve()
        if cache_key in _registry_cache:
            return _registry_cache[cache_key]

        configs = cls._assemble_configs(
            resources_dir,
            {},
            tolerate_invalid=tolerate_invalid,
        )
        registry = cls(configs)
        _registry_cache[cache_key] = registry
        return registry

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get(self, provider_id: str) -> ProviderConfig:
        """Return the ``ProviderConfig`` for *provider_id*.

        Args:
            provider_id: The unique provider identifier.

        Returns:
            The matching ``ProviderConfig``.

        Raises:
            KeyError: If no provider with *provider_id* exists.
        """
        try:
            config = self._configs[provider_id]
        except KeyError:
            raise KeyError(
                f"No provider config found for id '{provider_id}'. "
                f"Available: {', '.join(sorted(self._configs))}"
            ) from None
        config.ensure_available()
        return config

    def list_ids(self) -> list[str]:
        """Return a sorted list of all registered provider IDs."""
        return sorted(
            provider_id
            for provider_id, config in self._configs.items()
            if config.registration_active is None or config.registration_active()
        )

    def register_provider(
        self,
        owner: object,
        definition: Mapping[str, Any],
        adapter_type: type[ProviderAdapter] | None = None,
        *,
        is_current: Callable[[], bool],
    ) -> None:
        """Publish one owner-bound Provider using the normal configuration contract.

        Built-in and Custom Provider ids win collisions. A definition may reuse
        a bundled Adapter or supply its own subclass of ``ProviderAdapter``.
        """
        from core.providers.adapter import ProviderAdapter
        from core.providers.adapter_types import ADAPTER_TYPES

        raw = deepcopy(dict(definition))
        parsed = self._parse_config(raw)
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", raw["id"]) is None:
            raise ConfigError(
                "Provider id must use lowercase letters and digits in hyphen-separated segments"
            )
        if is_reserved_name(raw["id"]):
            raise ConfigError(reserved_name_message("Provider id", raw["id"]))
        if not raw.get("connections"):
            raise ConfigError("Provider requires at least one Connection")
        if adapter_type is not None and (
            not isinstance(adapter_type, type)
            or not issubclass(adapter_type, ProviderAdapter)
            or isabstract(adapter_type)
        ):
            raise ConfigError("Provider adapter_type must be a concrete ProviderAdapter subclass")
        if adapter_type is None and raw["adapter"] not in ADAPTER_TYPES:
            raise ConfigError(f"Unknown Provider Adapter: {raw['adapter']}")
        config = replace(
            parsed,
            catalog_scope="instance",
            extension_adapter=adapter_type,
            registration_active=lambda: is_current() and self._configs.get(config.id) is config,
        )
        if not is_current():
            raise ConfigError("Provider Extension registration is no longer current")
        with self._reload_lock:
            if config.id in self._configs:
                raise ConfigError(f"Provider id '{config.id}' is already registered")
            _claim_oauth_keys(config, _registered_oauth_keys(self._configs))
            self._extension_configs[config.id] = owner, config
            self._configs = {**self._configs, config.id: config}

    def release_providers(self, owner: object) -> None:
        """Remove only the registrations installed by this exact owner identity."""
        with self._reload_lock:
            self._extension_configs = {
                provider_id: registration
                for provider_id, registration in self._extension_configs.items()
                if registration[0] != owner
            }
            self._configs = {
                **{key: value[1] for key, value in self._extension_configs.items()},
                **self._base_configs,
            }

    def credential_keys(self) -> frozenset[str]:
        """The base environment key of every Connection that has one.

        Each Account of such a Connection reads the key derived from it
        (``accounts.derive_credential_key``).
        """
        return frozenset(
            connection.auth.credential_key
            for config in self._configs.values()
            for connection in config.connections
            if connection.auth.credential_key
        )

    def reload(
        self,
        resources_dir: Path,
        *,
        custom_providers: Mapping[str, Mapping[str, Any]] | None = None,
        tolerate_invalid: bool = False,
    ) -> None:
        """Reload bundled and Custom Provider configs in place."""

        generation = self._begin_reload()
        configs = self._assemble_configs(
            resources_dir,
            custom_providers or {},
            tolerate_invalid=tolerate_invalid,
        )
        self._adopt(configs, generation)

    async def reload_async(
        self,
        resources_dir: Path,
        *,
        custom_providers: Mapping[str, Mapping[str, Any]] | None = None,
        tolerate_invalid: bool = False,
    ) -> None:
        """Assemble configuration off-loop and publish the complete catalog on its caller."""
        generation = self._begin_reload()
        configs = await _PROVIDER_RELOAD_WORKERS.run(
            self._assemble_configs,
            resources_dir,
            custom_providers or {},
            tolerate_invalid=tolerate_invalid,
        )
        self._adopt(configs, generation)

    def _begin_reload(self) -> int:
        with self._reload_lock:
            self._reload_generation += 1
            return self._reload_generation

    def _adopt(self, configs: dict[str, ProviderConfig], generation: int) -> None:
        with self._reload_lock:
            if generation == self._reload_generation:
                reserved = _registered_oauth_keys(configs)
                self._base_configs = configs
                # A new persisted definition wins once; removing it later must
                # not revive an Extension registration already displaced by it.
                self._extension_configs = {
                    key: value
                    for key, value in self._extension_configs.items()
                    if key not in configs and reserved.isdisjoint(_oauth_keys(value[1]))
                }
                self._configs = {
                    **{key: value[1] for key, value in self._extension_configs.items()},
                    **configs,
                }

    @classmethod
    def _assemble_configs(
        cls,
        resources_dir: Path,
        custom_providers: Mapping[str, Mapping[str, Any]],
        *,
        tolerate_invalid: bool = False,
    ) -> dict[str, ProviderConfig]:
        providers_dir = resources_dir / "providers"
        configs: dict[str, ProviderConfig] = {}
        reserved: set[str] = set()

        try:
            provider_files = sorted(
                path for path in providers_dir.iterdir() if path.match("*.json")
            )
        except FileNotFoundError:
            provider_files = []
        except OSError as exc:
            if not tolerate_invalid:
                raise
            _LOGGER.warning("Could not scan Provider configs in '%s': %s", providers_dir, exc)
            provider_files = []

        for json_file in provider_files:
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ConfigError("Provider config root must be an object")
                config = cls._parse_config(data)
                if config.id in configs:
                    raise KeyError(
                        f"Duplicate provider id '{config.id}' (from {json_file} and another file)"
                    )
                _claim_oauth_keys(config, reserved)
            except _PROVIDER_CONFIG_ERRORS as exc:
                if not tolerate_invalid:
                    raise
                _LOGGER.warning("Ignoring invalid Provider config '%s': %s", json_file, exc)
                continue
            configs[config.id] = config

        for provider_id, custom_provider in sorted(custom_providers.items()):
            try:
                if provider_id in configs:
                    raise ConfigError(
                        f"Custom Provider id '{provider_id}' conflicts with a bundled Provider"
                    )
                config = cls._parse_config(
                    cls._custom_config_data(provider_id, custom_provider),
                    custom=True,
                )
                _claim_oauth_keys(config, reserved)
            except _PROVIDER_CONFIG_ERRORS as exc:
                if not tolerate_invalid:
                    raise
                _LOGGER.warning("Ignoring invalid Custom Provider '%s': %s", provider_id, exc)
                continue
            configs[config.id] = config
        return configs

    @staticmethod
    def _custom_config_data(
        provider_id: str,
        provider: Mapping[str, Any],
    ) -> dict[str, Any]:
        auth_type = provider["auth"]
        connection: dict[str, Any] = {
            "id": "default",
            "type": auth_type,
            "label": "Default",
        }
        if auth_type == "api_key":
            credential_key = custom_provider_credential_key(provider_id)
            connection["auth"] = {
                "header": "Authorization",
                "prefix": "Bearer ",
                "credential_key": credential_key,
            }
        return {
            "id": provider_id,
            "name": provider["name"],
            "adapter": provider["adapter"],
            "base_url": provider["base_url"],
            "connections": [connection],
            "defaults": dict(provider.get("defaults", {})),
            "models_endpoint": provider.get("models_endpoint"),
        }

    # ------------------------------------------------------------------
    # Parsing helper
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_config(data: dict[str, Any], *, custom: bool = False) -> ProviderConfig:
        """Parse a raw JSON dict into a ``ProviderConfig``.

        Args:
            data: Parsed JSON object for one provider.

        Returns:
            A fully-constructed ``ProviderConfig``.
        """
        for key in ("id", "name", "adapter", "base_url"):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise ConfigError(f"Provider {key} must be a non-empty string")
        provider_id = data["id"]
        if ":" in provider_id:
            raise ConfigError(f"Provider id '{provider_id}' must not contain ':'")
        connections = ProviderRegistry._parse_connections(data)
        models_dev_id = data.get("models_dev_id")
        if models_dev_id is not None and not isinstance(models_dev_id, str):
            raise ConfigError(
                f"Provider '{provider_id}' models_dev_id must be a string when set, "
                f"got {type(models_dev_id).__name__}"
            )
        context_window = data.get("context_window")
        if context_window is not None and (
            isinstance(context_window, bool)
            or not isinstance(context_window, int)
            or context_window <= 0
        ):
            raise ConfigError(
                f"Provider '{provider_id}' context_window must be a positive integer when set"
            )
        zdr = data.get("zdr", False)
        if not isinstance(zdr, bool):
            raise ConfigError(f"Provider '{provider_id}' zdr must be a boolean")
        raw_catalog_exclusions = data.get("catalog_exclusions", [])
        if not isinstance(raw_catalog_exclusions, list) or not all(
            isinstance(model_id, str) and model_id.strip() for model_id in raw_catalog_exclusions
        ):
            raise ConfigError(
                f"Provider '{provider_id}' catalog_exclusions must be a list "
                "of non-empty model-id strings"
            )
        catalog_scope = "instance" if custom else data.get("catalog_scope", "shared")
        if catalog_scope not in ("shared", "instance"):
            raise ConfigError(
                f"Provider '{provider_id}' catalog_scope must be 'shared' or 'instance'"
            )
        return ProviderConfig(
            id=provider_id,
            name=data["name"],
            adapter=data["adapter"],
            base_url=data["base_url"],
            connections=connections,
            defaults=data.get("defaults"),
            extra_headers=data.get("extra_headers"),
            models_endpoint=data.get("models_endpoint"),
            models_dev_id=models_dev_id,
            context_window=context_window,
            catalog_exclusions=frozenset(model_id.strip() for model_id in raw_catalog_exclusions),
            catalog_scope=catalog_scope,
            custom=custom,
            zdr=zdr,
        )

    @staticmethod
    def _parse_connections(data: dict[str, Any]) -> list[ConnectionConfig]:
        provider_id = data["id"]
        connections: list[ConnectionConfig] = []
        seen_ids: set[str] = set()

        if "connections" not in data:
            raise ConfigError(f"Provider '{provider_id}' is missing required field 'connections'")
        if not isinstance(data["connections"], list):
            raise ConfigError(f"Provider '{provider_id}' connections must be a list")
        for connection_data in data["connections"]:
            if not isinstance(connection_data, Mapping):
                raise ConfigError(f"Provider '{provider_id}' connection must be an object")
            local_id = connection_data["id"]
            if not isinstance(local_id, str) or not local_id.strip():
                raise ConfigError(
                    f"Provider '{provider_id}' connection id must be a non-empty string"
                )
            if "--" in local_id or ":" in local_id:
                raise ConfigError(
                    f"Provider '{provider_id}' connection id '{local_id}' must not "
                    "contain '--' or ':'"
                )
            if local_id in seen_ids:
                raise KeyError(f"Duplicate connection id '{local_id}' for provider '{provider_id}'")
            seen_ids.add(local_id)

            connection_type = connection_data["type"]
            if connection_type not in VALID_CONNECTION_TYPES:
                raise ConfigError(
                    f"Unknown connection type '{connection_type}' for provider "
                    f"'{provider_id}' connection '{local_id}'"
                )

            auth = ProviderRegistry._parse_auth(
                provider_id, local_id, connection_type, connection_data
            )
            oauth = ProviderRegistry._parse_oauth_config(provider_id, local_id, connection_data)

            label = connection_data.get("label")
            if not isinstance(label, str) or not label.strip():
                raise ConfigError(
                    f"Provider '{provider_id}' connection '{local_id}' label "
                    "must be a non-empty string"
                )
            base_url = connection_data.get("base_url")
            if base_url is not None and not isinstance(base_url, str):
                raise ConfigError(
                    f"Provider '{provider_id}' connection '{local_id}' base_url "
                    "must be a string when set"
                )

            mode = connection_data.get("mode")
            if mode is not None and not isinstance(mode, str):
                raise ConfigError(
                    f"Provider '{provider_id}' connection '{local_id}' mode "
                    f"must be a string when set, got {type(mode).__name__}"
                )

            models_endpoint = connection_data.get("models_endpoint")
            if models_endpoint is not None and not isinstance(models_endpoint, str):
                raise ConfigError(
                    f"Provider '{provider_id}' connection '{local_id}' models_endpoint "
                    f"must be a string when set, got {type(models_endpoint).__name__}"
                )

            auto_refresh = connection_data.get("auto_refresh", False)
            if not isinstance(auto_refresh, bool):
                raise ConfigError(
                    f"Provider '{provider_id}' connection '{local_id}' auto_refresh "
                    f"must be a boolean when set, got {type(auto_refresh).__name__}"
                )

            catalog_requires_credentials = connection_data.get("catalog_requires_credentials", True)
            if not isinstance(catalog_requires_credentials, bool):
                raise ConfigError(
                    f"Provider '{provider_id}' connection '{local_id}' "
                    "catalog_requires_credentials must be a boolean when set, "
                    f"got {type(catalog_requires_credentials).__name__}"
                )

            setup: dict[str, str | None] = {}
            for setup_field in ("setup_command", "setup_url"):
                value = connection_data.get(setup_field)
                if value is not None and (
                    connection_type != "external" or not isinstance(value, str) or not value.strip()
                ):
                    raise ConfigError(
                        f"Provider '{provider_id}' connection '{local_id}' {setup_field} "
                        "must be a non-empty string on an external connection"
                    )
                setup[setup_field] = value
            if setup["setup_url"] is not None:
                try:
                    setup_url = urlsplit(setup["setup_url"])
                    valid_setup_url = setup_url.scheme in {"http", "https"} and bool(
                        setup_url.hostname
                    )
                except ValueError:
                    valid_setup_url = False
                if not valid_setup_url:
                    raise ConfigError(
                        "External connection setup_url must be an absolute HTTP(S) URL"
                    )
            if connection_type == "external" and oauth is not None:
                raise ConfigError("External connections cannot store OAuth configuration")

            connections.append(
                ConnectionConfig(
                    id=local_id,
                    type=connection_type,
                    label=label,
                    auth=auth,
                    base_url=base_url,
                    oauth=oauth,
                    mode=mode,
                    models_endpoint=models_endpoint,
                    auto_refresh=auto_refresh,
                    catalog_requires_credentials=catalog_requires_credentials,
                    setup_command=setup["setup_command"],
                    setup_url=setup["setup_url"],
                )
            )

        return connections

    @staticmethod
    def _parse_auth(
        provider_id: str,
        local_id: str,
        connection_type: str,
        connection_data: Mapping[str, Any],
    ) -> AuthConfig:
        auth_data = connection_data.get("auth")
        if auth_data is None:
            # Keyless connections need no auth block; every other type does.
            if connection_type in {"none", "external"}:
                return AuthConfig(header="", prefix="", credential_key="")
            raise ConfigError(
                f"Provider '{provider_id}' connection '{local_id}' is missing required field 'auth'"
            )

        if not isinstance(auth_data, Mapping):
            raise ConfigError(
                f"Provider '{provider_id}' connection '{local_id}' auth must be an object"
            )
        credential_key = auth_data.get("credential_key", "")
        if not isinstance(credential_key, str):
            raise ConfigError(
                f"Provider '{provider_id}' connection '{local_id}' credential_key must be a string"
            )
        if connection_type == "api_key" and not credential_key:
            raise ConfigError(
                f"Provider '{provider_id}' connection '{local_id}' api_key auth "
                "requires 'credential_key'"
            )
        if connection_type == "external":
            if auth_data:
                raise ConfigError("External connections cannot store authentication configuration")
            return AuthConfig(header="", prefix="", credential_key="")
        if connection_type == "none":
            return AuthConfig(
                header=auth_data.get("header", ""),
                prefix=auth_data.get("prefix", ""),
                credential_key=credential_key,
            )
        return AuthConfig(
            header=auth_data["header"],
            prefix=auth_data["prefix"],
            credential_key=credential_key,
        )

    @staticmethod
    def _parse_oauth_config(
        provider_id: str,
        local_id: str,
        connection_data: Mapping[str, Any],
    ) -> OAuthConfig | None:
        oauth_data = connection_data.get("oauth")
        if oauth_data is None:
            return None

        flow = oauth_data["flow"]
        if flow not in VALID_OAUTH_FLOWS:
            raise ConfigError(
                f"Unknown OAuth flow '{flow}' for provider '{provider_id}' connection '{local_id}'"
            )

        device_flow = oauth_data.get("device_flow", STANDARD_DEVICE_FLOW)
        if not isinstance(device_flow, str) or device_flow not in VALID_DEVICE_FLOWS:
            raise ConfigError(
                f"Unknown OAuth device_flow '{device_flow}' for provider "
                f"'{provider_id}' connection '{local_id}'"
            )

        expires_in = oauth_data.get("expires_in")
        if expires_in is not None and (
            isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in <= 0
        ):
            raise ConfigError(
                f"Provider '{provider_id}' connection '{local_id}' OAuth expires_in "
                "must be a positive integer"
            )

        return OAuthConfig(
            flow=flow,
            client_id=oauth_data["client_id"],
            device_auth_url=oauth_data["device_auth_url"],
            token_url=oauth_data["token_url"],
            scopes=list(oauth_data.get("scopes", [])),
            token_exchange_url=oauth_data.get("token_exchange_url"),
            device_flow=device_flow,
            verification_uri=oauth_data.get("verification_uri"),
            redirect_uri=oauth_data.get("redirect_uri"),
            expires_in=expires_in,
        )
