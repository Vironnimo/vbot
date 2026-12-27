"""Select catalog sources and fetch Connection observations and Account membership."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from core.models import discovery
from core.models.database import (
    CANONICAL_FILE_NAME,
    provider_catalog_filename,
)
from core.models.discovery import ModelDiscoveryError
from core.models.models_dev import ModelsDevCatalog
from core.providers.account_catalogs import WORKSPACE_CATALOG_PROVIDERS
from core.providers.accounts import Account, ConnectionRef, split_connection_id
from core.providers.errors import NetworkError, ProviderError
from core.providers.providers import ConnectionConfig
from core.providers.token_getter import (
    COPILOT_API_ENDPOINT_EXTRA_KEY,
    OAuthTokenGetter,
    TokenGetter,
)
from core.utils.errors import ConfigError
from core.utils.logging import get_logger
from core.utils.retry import caller_owns_retries
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools

if TYPE_CHECKING:
    from core.providers.runtime import ProviderRuntime

JsonObject = dict[str, Any]
_LOGGER = get_logger("providers.catalog_refresh")
_ACCOUNT_IO = OwnerWorkerPools[tuple[int, str]](name="account-catalog", max_workers=1)


@dataclass
class CatalogSource:
    """One live source of observations; overlapping refreshes share its publication order."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    issued: int = 0
    published: dict[str, int] = field(default_factory=dict)

    def observe(
        self, provider_id: str | None, *, external_connection: str | None = None
    ) -> _Observation:
        self.issued += 1
        catalog = (
            CANONICAL_FILE_NAME if provider_id is None else provider_catalog_filename(provider_id)
        )
        return _Observation(self, self.issued, catalog, datetime.now(UTC), external_connection)


@dataclass(frozen=True)
class _Observation:
    source: CatalogSource
    number: int
    catalog_file: str
    fetched_at: datetime
    external_connection: str | None

    def current(self, target: str) -> bool:
        return self.number >= self.source.published.get(target, 0)


@dataclass(frozen=True)
class _ConnectionCatalog:
    provider_id: str
    connection_id: str
    observation: _Observation
    catalog: discovery.PreparedModelCatalog


def connection_access_workers(runtime: ProviderRuntime, connection_id: str) -> BoundedWorkerPool:
    """Credential and token metadata reads for one catalog Connection."""
    return _ACCOUNT_IO.for_owner((id(runtime._credentials), connection_id))


def _source(runtime: ProviderRuntime, key: str, provider: object | None = None) -> CatalogSource:
    # Replacing an endpoint or native session retires its in-flight probes. The
    # replacement can start immediately even if an old call has not returned.
    owner = (id(runtime._providers), id(runtime._claude_sessions), id(provider), key)
    source = runtime._catalog_sources.get(owner)
    if source is None:
        source = CatalogSource()
        runtime._catalog_sources[owner] = source
    return source


def _account_catalog_targets(
    runtime: ProviderRuntime, provider_id: str, changed_accounts: set[Account] | None
) -> list[tuple[Account, str]]:
    targets: list[tuple[Account, str]] = []
    for connection in runtime._providers.get(provider_id).connections:
        if not runtime._credentials.is_connection_enabled(
            provider_id, f"{provider_id}:{connection.id}"
        ):
            continue
        for slot in runtime._credentials.list_accounts(provider_id, connection.id):
            if slot.usable:
                account = Account(provider_id, connection.id, slot.id)
                if changed_accounts is not None and account not in changed_accounts:
                    continue
                fingerprint = runtime._credentials.account_catalog_fingerprint(account)
                if fingerprint is not None:
                    targets.append((account, fingerprint))
    return targets


async def refresh_account_catalogs(
    runtime: ProviderRuntime,
    *,
    provider_id: str | None = None,
    force: bool = False,
    changed_accounts: set[Account] | None = None,
) -> list[JsonObject]:
    """Refresh private memberships independently of the published Model database."""
    credentials = runtime._credentials
    catalogs = getattr(credentials, "account_catalogs", None)
    if catalogs is None or runtime._catalog_refresh_closed:
        return []
    errors: list[JsonObject] = []

    async def refresh(account: Account, fingerprint: str) -> None:
        # Calls for one Account publish in order. A stuck endpoint retains only
        # its own Connection's network slots, including across simultaneous sweeps.
        lock = runtime._account_catalog_locks.setdefault(account, asyncio.Lock())
        # A picker sweep skips a busy Account. A key change must follow its old request.
        if not force and changed_accounts is None and lock.locked():
            return
        async with lock:
            if runtime._catalog_refresh_closed or runtime._credentials is not credentials:
                return
            previous = runtime._account_catalog_at.get(account)
            if (
                not force
                and previous
                and previous[0] == fingerprint
                and time.monotonic() - previous[1] < 300
            ):
                return
            workers = connection_access_workers(runtime, account.connection_id)
            try:
                provider = runtime._providers.get(account.provider_id)
                connection = provider.get_connection(account.local_connection_id)
                slots = runtime._account_catalog_slots.setdefault(
                    (account.provider_id, account.local_connection_id), asyncio.Semaphore(4)
                )
                async with (
                    slots,
                    _runtime_provider_credential(
                        runtime, account.provider_id, account.connection_id, connection
                    ) as (_, credential),
                ):
                    with caller_owns_retries():
                        token, ids = await discovery.fetch_account_model_ids(
                            provider, connection, credential
                        )
                observed = await workers.run(
                    credentials.account_catalog_fingerprint, account, used_token=token
                )
                if (
                    runtime._catalog_refresh_closed
                    or observed != fingerprint
                    or runtime._credentials is not credentials
                    or runtime._providers.get(account.provider_id) is not provider
                ):
                    return
                if (
                    await workers.run(catalogs.replace, account, fingerprint, ids)
                    and runtime._credentials is credentials
                    and not runtime._catalog_refresh_closed
                ):
                    runtime._notify_catalog_changed()
            except (
                ConfigError,
                KeyError,
                ModelDiscoveryError,
                ProviderError,
                NetworkError,
                httpx.HTTPError,
                ValueError,
                OSError,
            ) as exc:
                _LOGGER.warning(
                    "Account catalog refresh failed (connection=%s:%s error=%s)",
                    account.provider_id,
                    account.local_connection_id,
                    type(exc).__name__,
                )
                errors.append(
                    {
                        "provider_id": account.provider_id,
                        "connection_id": account.connection_id,
                        "error": str(exc),
                    }
                )
            if runtime._credentials is credentials:
                runtime._account_catalog_at[account] = (fingerprint, time.monotonic())

    async def refresh_provider(candidate: str) -> None:
        targets = await connection_access_workers(runtime, candidate).run(
            _account_catalog_targets, runtime, candidate, changed_accounts
        )
        await asyncio.gather(*(refresh(account, fingerprint) for account, fingerprint in targets))

    await asyncio.gather(
        *(
            refresh_provider(candidate)
            for candidate in runtime._providers.list_ids()
            if candidate in WORKSPACE_CATALOG_PROVIDERS
            and (not provider_id or candidate == provider_id)
        )
    )
    return errors


async def _fetch_providers(
    runtime: ProviderRuntime, provider_ids: Iterable[str], catalog: ModelsDevCatalog | None
) -> tuple[list[_ConnectionCatalog], list[JsonObject]]:
    tasks = []
    async with asyncio.TaskGroup() as group:
        for provider_id in provider_ids:
            provider = runtime._providers.get(provider_id)
            for connection in provider.connections:
                if supports_catalog(connection, provider):
                    tasks.append(
                        group.create_task(
                            _fetch_connection(runtime, provider_id, provider, connection, catalog)
                        )
                    )
    updates: list[_ConnectionCatalog] = []
    errors: list[JsonObject] = []
    for task in tasks:
        observation = task.result()
        if isinstance(observation, _ConnectionCatalog):
            updates.append(observation)
        elif observation is not None:
            errors.append(observation)
    return updates, errors


def _refresh_provider_ids(
    runtime: ProviderRuntime, *, include_instance_catalogs: bool
) -> list[str]:
    """Return the Providers one refresh covers.

    The shipped Model DB excludes instance inventories, including local
    servers and Custom Providers, independently of credentials or reachability.
    """

    return [
        provider_id
        for provider_id in runtime._providers.list_ids()
        if include_instance_catalogs
        or not _is_instance_catalog(runtime._providers.get(provider_id))
    ]


def _is_custom_provider(provider: Any) -> bool:
    return bool(getattr(provider, "custom", False))


def _is_instance_catalog(provider: Any) -> bool:
    return (
        _is_custom_provider(provider) or getattr(provider, "catalog_scope", "shared") == "instance"
    )


def _requested_provider(
    runtime: ProviderRuntime, provider_id: str, include_instance_catalogs: bool
) -> Any:
    try:
        provider = runtime._providers.get(provider_id)
    except KeyError as exc:
        raise ConfigError(f"unknown provider: {provider_id}") from exc
    if not include_instance_catalogs and _is_instance_catalog(provider):
        raise ConfigError(
            f"Provider '{provider_id}' has an instance-specific catalog; "
            "refresh it into the runtime Model DB",
        )
    if not _provider_supports_refresh(provider):
        raise ConfigError(
            f"provider '{provider_id}' does not support model refresh",
        )

    return provider


def _provider_supports_refresh(provider: Any) -> bool:
    """Return whether *provider* exposes an HTTP or native catalog.

    This guard is independent of credentials so the RPC layer can distinguish
    "no refresh endpoint" from "no credentials".
    """

    if getattr(provider, "models_endpoint", None):
        return True
    return any(
        supports_catalog(connection, provider)
        for connection in getattr(provider, "connections", [])
    )


def _no_refreshable_connection_message(
    runtime: ProviderRuntime, provider_id: str, provider: Any
) -> str:
    """Explain why no catalog Connection of *provider* could be refreshed."""

    disabled = [
        f"{provider_id}:{connection.id}"
        for connection in getattr(provider, "connections", [])
        if supports_catalog(connection, provider)
        and not runtime._credentials.is_connection_enabled(
            provider_id, f"{provider_id}:{connection.id}"
        )
    ]
    if not disabled:
        return f"Provider credentials not found for provider '{provider_id}'"
    verb = "is" if len(disabled) == 1 else "are"
    return (
        f"Provider '{provider_id}' has no enabled Connection to refresh: "
        f"{', '.join(disabled)} {verb} disabled; enable it to refresh its Models"
    )


def _connection_error(provider_id: str, key: str, error: Exception) -> JsonObject:
    _LOGGER.warning("Model refresh failed for Connection %s: %s", key, error)
    return {"provider_id": provider_id, "connection_id": key, "error": str(error)}


async def _fetch_connection(
    runtime: ProviderRuntime,
    provider_id: str,
    provider: Any,
    connection: ConnectionConfig,
    catalog: ModelsDevCatalog | None,
) -> _ConnectionCatalog | JsonObject | None:
    key = f"{provider_id}:{connection.id}"
    source = _source(runtime, key, provider)
    try:
        async with source.lock:
            if getattr(
                connection, "catalog_requires_credentials", True
            ) and not await connection_access_workers(runtime, key).run(
                runtime._credentials.is_usable, provider_id, key
            ):
                return None
            observation = source.observe(
                provider_id, external_connection=key if connection.type == "external" else None
            )
            async with discovery_credential(runtime, provider_id, key, connection) as (
                discovery_connection,
                credential,
            ):
                with _single_attempt_if(getattr(connection, "auto_refresh", False)):
                    prepared = await _fetch_connection_catalog(
                        runtime, provider, discovery_connection, credential, catalog
                    )
        return _ConnectionCatalog(provider_id, key, observation, prepared)
    except (ConfigError, ModelDiscoveryError, ProviderError, NetworkError) as exc:
        return _connection_error(provider_id, key, exc)


async def _fetch_connection_catalog(
    runtime: ProviderRuntime,
    provider: Any,
    connection: ConnectionConfig,
    credential_value: str | TokenGetter,
    catalog: ModelsDevCatalog | None = None,
    *,
    native_probe: JsonObject | None = None,
) -> discovery.PreparedModelCatalog:
    raw_models = None
    if connection.type == "external":
        probe = native_probe
        if probe is None:
            probe = await runtime._probe_external_connection(provider, connection)
        if probe.get("status") == "busy":
            raise ModelDiscoveryError(str(probe.get("message") or "Native Provider is busy"))
        if not probe.get("connected"):
            raise ModelDiscoveryError(str(probe.get("message") or "External login is not ready"))
        raw_models = probe.get("models")
        if not isinstance(raw_models, list):
            raise ModelDiscoveryError(str(probe.get("message") or "Native catalog unavailable"))
    return await discovery.fetch_model_catalog(
        provider,
        credential_value,
        credential_connection=connection,
        models_dev_catalog=catalog,
        wire_files=runtime.wire_profile_files,
        raw_models=raw_models,
    )


def _single_attempt_if(auto_refresh: bool) -> AbstractContextManager[None]:
    """Probe an auto-refresh (local) Connection once instead of with backoff.

    Such a Connection is usually a local server that is simply not running;
    retrying only delays the refresh, and the automatic sweep re-probes it.
    """

    return caller_owns_retries() if auto_refresh else nullcontext()


@asynccontextmanager
async def _runtime_provider_credential(
    runtime: ProviderRuntime,
    provider_id: str,
    connection_id: str,
    connection: ConnectionConfig,
) -> AsyncIterator[tuple[ConnectionRef, str | TokenGetter]]:
    workers = connection_access_workers(runtime, connection_id)
    if connection.type != "oauth" or connection.oauth is None:
        value = str(
            await workers.run(runtime._credentials.get_credentials, provider_id, connection_id)
        )
        yield ConnectionRef(provider_id, connection_id), value
        return

    token_store = runtime._token_store
    _local_connection_id, requested_account_id = split_connection_id(provider_id, connection_id)
    account_id = await workers.run(
        runtime._credentials.resolve_account_id,
        provider_id,
        connection.id,
        account_id=requested_account_id,
    )
    account = Account(provider_id, connection.id, account_id)
    getter = OAuthTokenGetter(token_store, account, connection.oauth)
    # Resolve expiring tokens before callers read token-derived endpoint metadata,
    # but keep recovery and per-attempt credential access alive through discovery.
    await getter()
    yield ConnectionRef(provider_id, account.connection_id), getter


def supports_catalog(connection: Any, provider: Any) -> bool:
    """Is there a source for this Connection, independently of credential availability?"""
    return bool(
        getattr(connection, "models_endpoint", None)
        or getattr(provider, "models_endpoint", None)
        or getattr(connection, "type", None) == "external"
    )


@asynccontextmanager
async def discovery_credential(
    runtime: ProviderRuntime,
    provider_id: str,
    connection_id: str,
    connection: ConnectionConfig,
) -> AsyncIterator[tuple[ConnectionConfig, str | TokenGetter]]:
    """Yield the Connection and credential that Model catalog requests use.

    A public catalog (``catalog_requires_credentials: false``) uses an empty
    credential. Otherwise the credential resolves through
    :func:`_runtime_provider_credential`, and GitHub Copilot discovery then
    targets the Account's exchanged API endpoint read from current token data.
    """

    credential_context = (
        _runtime_provider_credential(runtime, provider_id, connection_id, connection)
        if getattr(connection, "catalog_requires_credentials", True)
        else nullcontext((ConnectionRef(provider_id, connection_id), ""))
    )
    async with credential_context as (selected, credential_value):
        if provider_id == "github-copilot":
            token_extra = await connection_access_workers(runtime, connection_id).run(
                runtime.get_connection_token_extra, selected
            )
            if endpoint := token_extra.get(COPILOT_API_ENDPOINT_EXTRA_KEY):
                connection = replace(connection, base_url=endpoint)
        yield connection, credential_value
