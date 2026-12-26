"""Configuration records and validation of bundled, Custom and Extension Providers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from core.utils.errors import ConfigError

if TYPE_CHECKING:
    from core.providers.adapter import ProviderAdapter


def custom_provider_credential_key(provider_id: str) -> str:
    """Return the deterministic environment key for a normalized Custom Provider id."""

    return f"VBOT_CUSTOM_{provider_id.replace('-', '_').upper()}_API_KEY"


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
            (e.g. ``"/models"``).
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


def model_has_zdr(provider: ProviderConfig | None, model_metadata: Mapping[str, Any]) -> bool:
    """Only an explicit declaration for this Provider and Model qualifies."""
    if provider is None:
        return False
    facts = model_metadata.get(provider.id.replace("-", "_"))
    if isinstance(facts, Mapping) and "zdr" in facts:
        return facts["zdr"] is True
    return getattr(provider, "zdr", False) is True


def custom_config_data(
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


def parse_config(data: dict[str, Any], *, custom: bool = False) -> ProviderConfig:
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
    connections = _parse_connections(data)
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
        raise ConfigError(f"Provider '{provider_id}' catalog_scope must be 'shared' or 'instance'")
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
            raise ConfigError(f"Provider '{provider_id}' connection id must be a non-empty string")
        if "--" in local_id or ":" in local_id:
            raise ConfigError(
                f"Provider '{provider_id}' connection id '{local_id}' must not contain '--' or ':'"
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

        auth = _parse_auth(provider_id, local_id, connection_type, connection_data)
        oauth = _parse_oauth_config(provider_id, local_id, connection_data)

        label = connection_data.get("label")
        if not isinstance(label, str) or not label.strip():
            raise ConfigError(
                f"Provider '{provider_id}' connection '{local_id}' label must be a non-empty string"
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
                valid_setup_url = setup_url.scheme in {"http", "https"} and bool(setup_url.hostname)
            except ValueError:
                valid_setup_url = False
            if not valid_setup_url:
                raise ConfigError("External connection setup_url must be an absolute HTTP(S) URL")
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
