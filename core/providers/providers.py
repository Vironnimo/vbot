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
import re
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from inspect import isabstract
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from core.providers._context_limits import (
    GLOBAL_CONTEXT_WINDOW_FLOOR as GLOBAL_CONTEXT_WINDOW_FLOOR,
)
from core.providers._context_limits import LOCAL_CONTEXT_DEFAULT_CAP as LOCAL_CONTEXT_DEFAULT_CAP
from core.providers._context_limits import (
    REQUEST_ESTIMATE_MARGIN_RATIO as REQUEST_ESTIMATE_MARGIN_RATIO,
)
from core.providers._context_limits import (
    REQUEST_ESTIMATE_MIN_MARGIN_TOKENS as REQUEST_ESTIMATE_MIN_MARGIN_TOKENS,
)
from core.providers._context_limits import (
    REQUEST_OUTPUT_ALLOWANCE_CAP as REQUEST_OUTPUT_ALLOWANCE_CAP,
)
from core.providers._context_limits import RequestInput as RequestInput
from core.providers._context_limits import context_capacity as context_capacity
from core.providers._context_limits import curated_output_limit as curated_output_limit
from core.providers._context_limits import model_is_local as model_is_local
from core.providers._context_limits import resolve_context_window as resolve_context_window
from core.providers._context_limits import (
    resolve_effective_context_window as resolve_effective_context_window,
)
from core.providers._context_limits import (
    resolve_request_output_limit as resolve_request_output_limit,
)
from core.providers._provider_config import MINIMAX_OAUTH_DEVICE_FLOW as MINIMAX_OAUTH_DEVICE_FLOW
from core.providers._provider_config import NOUS_OAUTH_DEVICE_FLOW as NOUS_OAUTH_DEVICE_FLOW
from core.providers._provider_config import OPENAI_CODEX_DEVICE_FLOW as OPENAI_CODEX_DEVICE_FLOW
from core.providers._provider_config import OPENCODE_OAUTH_DEVICE_FLOW as OPENCODE_OAUTH_DEVICE_FLOW
from core.providers._provider_config import STANDARD_DEVICE_FLOW as STANDARD_DEVICE_FLOW
from core.providers._provider_config import (
    UNIX_MILLISECONDS_DETECTION_DIVISOR as UNIX_MILLISECONDS_DETECTION_DIVISOR,
)
from core.providers._provider_config import (
    UNIX_MILLISECONDS_PER_SECOND as UNIX_MILLISECONDS_PER_SECOND,
)
from core.providers._provider_config import VALID_CONNECTION_TYPES as VALID_CONNECTION_TYPES
from core.providers._provider_config import VALID_DEVICE_FLOWS as VALID_DEVICE_FLOWS
from core.providers._provider_config import VALID_OAUTH_FLOWS as VALID_OAUTH_FLOWS
from core.providers._provider_config import XAI_OAUTH_DEVICE_FLOW as XAI_OAUTH_DEVICE_FLOW
from core.providers._provider_config import AuthConfig as AuthConfig
from core.providers._provider_config import ConnectionConfig as ConnectionConfig
from core.providers._provider_config import OAuthConfig as OAuthConfig
from core.providers._provider_config import ProviderConfig as ProviderConfig
from core.providers._provider_config import connection_default_enabled as connection_default_enabled
from core.providers._provider_config import custom_config_data as _custom_config_data
from core.providers._provider_config import (
    custom_provider_credential_key as custom_provider_credential_key,
)
from core.providers._provider_config import model_has_zdr as model_has_zdr
from core.providers._provider_config import parse_config as _parse_config
from core.providers._provider_config import (
    resolve_minimax_oauth_expiry as resolve_minimax_oauth_expiry,
)
from core.utils.errors import ConfigError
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
        parsed = _parse_config(raw)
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

    @staticmethod
    def _assemble_configs(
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
                config = _parse_config(data)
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
                config = _parse_config(
                    _custom_config_data(provider_id, custom_provider),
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
