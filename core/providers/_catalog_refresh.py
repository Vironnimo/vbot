"""Catalog refresh policy and publication, internal to ProviderRuntime."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from core.models import discovery
from core.models.database import (
    CANONICAL_FILE_NAME,
    MODEL_DB_WORKERS,
    ModelDatabaseRefresh,
    begin_runtime_model_database_refresh,
    begin_system_model_database_refresh,
    provider_catalog_filename,
    read_model_database_manifest,
)
from core.models.discovery import ModelDiscoveryError
from core.models.models import ModelRegistry
from core.models.models_dev import (
    ModelsDevCatalog,
    ModelsDevError,
    fetch_catalog,
    refresh_canonical_layer,
)
from core.providers.account_catalogs import WORKSPACE_CATALOG_PROVIDERS
from core.providers.accounts import Account, ConnectionRef, split_connection_id
from core.providers.credentials import PROVIDER_ACCESS_WORKERS
from core.providers.errors import NetworkError, ProviderError
from core.providers.providers import ConnectionConfig
from core.providers.token_getter import (
    COPILOT_API_ENDPOINT_EXTRA_KEY,
    OAuthTokenGetter,
    TokenGetter,
)
from core.utils.errors import ConfigError, VBotError
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.retry import caller_owns_retries
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools, settle_before_cancelling

if TYPE_CHECKING:
    from core.providers.runtime import ProviderRuntime

JsonObject = dict[str, Any]
_LOGGER = get_logger("providers.catalog_refresh")
# Automatic sweeps make one attempt per Connection, then throttle from completion.
LOCAL_CATALOG_REFRESH_TTL_SECONDS = 30.0
EXTERNAL_CATALOG_REFRESH_TTL_SECONDS = 3600.0
EXTERNAL_CATALOG_RETRY_SECONDS = 30.0
_ACCOUNT_IO = OwnerWorkerPools[tuple[int, str]](name="account-catalog", max_workers=1)
_sleep = asyncio.sleep
_external_now = time.monotonic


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


@dataclass(frozen=True)
class _RefreshOutcome:
    result: JsonObject
    providers: frozenset[str]
    canonical: bool
    observations: tuple[_Observation, ...] = ()
    already_published: bool = False


async def refresh_model_database(
    runtime: ProviderRuntime,
    *,
    provider_id: str | None = None,
    target: str = "runtime",
    notify_changed: bool = False,
) -> JsonObject:
    """Refresh one Provider or the whole Model DB, then publish and reload in place."""
    if target not in {"runtime", "system"}:
        raise ConfigError("model refresh target must be 'runtime' or 'system'")
    ensure_current = _configuration_check(runtime)
    include_instance = target == "runtime"
    provider_ids = _refresh_provider_ids(runtime, include_instance_catalogs=include_instance)
    selected = provider_ids if provider_id is None else [provider_id]
    provider = (
        _requested_provider(runtime, provider_id, include_instance)
        if provider_id is not None
        else None
    )
    canonical = _source(runtime, "models.dev").observe(None)
    catalog = (
        None
        if provider and any(c.type == "external" for c in provider.connections)
        else await _fetch_catalog_for_refresh()
    )
    ensure_current()
    updates, errors = await _fetch_providers(runtime, selected, catalog)
    if provider_id is not None and not updates:
        ensure_current()
        if errors:
            raise ConfigError(str(errors[0]["error"]))
        raise ConfigError(
            await PROVIDER_ACCESS_WORKERS.run(
                _no_refreshable_connection_message, runtime, provider_id, provider
            )
        )

    async def apply(resources_dir: Path) -> _RefreshOutcome:
        successes, observations = await _write_connections(
            updates, errors, resources_dir, target=target
        )
        if provider_id is not None and not successes and errors:
            raise ConfigError(str(errors[0]["error"]))
        canonical_result = None
        if catalog is not None and canonical.current(target):
            canonical_result = await _refresh_canonical_layer_if_possible(
                catalog, resources_dir, runtime, provider_ids
            )
            observations.append(canonical)
        if provider_id is None:
            count, models = _summarize_refreshed_providers(successes)
            result = {
                "providers": successes,
                "refreshed_count": count,
                "model_count": models,
                "canonical": canonical_result,
            }
        elif successes:
            result = dict(successes[0])
        else:
            # Every observed Connection already has a newer publication in this root.
            result = await MODEL_DB_WORKERS.run(
                discovery.published_catalog_summary, resources_dir, provider_id
            )
        if errors:
            result["errors"] = errors
        return _RefreshOutcome(
            result,
            _refreshed_provider_ids(successes),
            canonical_result is not None,
            tuple(observations),
            already_published=bool(updates) and not observations and not errors,
        )

    begin = (
        _runtime_refresh_beginner(runtime)
        if include_instance
        else lambda: begin_system_model_database_refresh(
            runtime._storage.resources_dir, provider_ids=provider_ids
        )
    )
    outcome, invalid_entry_count = await _publish_model_db_refresh(
        runtime, begin, apply, ensure_current, notify_changed=notify_changed
    )
    if include_instance and (provider_id is None or provider_id in WORKSPACE_CATALOG_PROVIDERS):
        access_errors = await refresh_account_catalogs(runtime, provider_id=provider_id, force=True)
        if access_errors:
            outcome.result.setdefault("errors", []).extend(access_errors)
    result = outcome.result
    if provider_id is None:
        provider_count = int(result.get("refreshed_count", 0))
        model_count = int(result.get("model_count", 0))
    else:
        provider_count = 1
        model_count = _model_count(result)
    reported_errors = result.get("errors")
    error_count = len(reported_errors) if isinstance(reported_errors, list) else 0
    if invalid_entry_count:
        result["invalid_entry_count"] = invalid_entry_count
    _LOGGER.info(
        "Model database refreshed "
        "(scope=%s target=%s providers=%s models=%s errors=%s invalid_entries=%s)",
        provider_id if provider_id is not None else "all",
        target,
        provider_count,
        model_count,
        error_count,
        invalid_entry_count,
    )
    return result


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
            workers = _ACCOUNT_IO.for_owner((id(credentials), account.connection_id))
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
                    ) as credential,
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
        targets = await _ACCOUNT_IO.for_owner((id(credentials), candidate)).run(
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


async def maybe_refresh_local_catalogs(runtime: ProviderRuntime, *, force: bool = False) -> None:
    ensure_current = _configuration_check(runtime)
    targets = runtime._auto_refresh_targets()
    async with asyncio.TaskGroup() as group:
        for provider_id, provider, connection in targets:
            if connection.type != "external" and (
                force or _local_refresh_due(runtime, f"{provider_id}:{connection.id}")
            ):
                group.create_task(
                    _refresh_local_connection(
                        runtime, provider_id, provider, connection, force, ensure_current
                    )
                )


def _local_refresh_due(runtime: ProviderRuntime, key: str) -> bool:
    last = runtime._local_refresh_at.get(key)
    return last is None or time.monotonic() - last >= LOCAL_CATALOG_REFRESH_TTL_SECONDS


async def _refresh_local_connection(
    runtime: ProviderRuntime,
    provider_id: str,
    provider: Any,
    connection: ConnectionConfig,
    force: bool,
    ensure_current: Callable[[], None],
) -> None:
    key = f"{provider_id}:{connection.id}"
    source = _source(runtime, key, provider)
    if not force and source.lock.locked():
        return
    async with source.lock:
        if not force and not _local_refresh_due(runtime, key):
            return
        workers = connection_access_workers(runtime, key)
        attempted = False
        try:
            ensure_current()
            if not await workers.run(runtime._credentials.is_usable, provider_id, key):
                return
            attempted = True
            try:
                credential = await workers.run(
                    runtime._credentials.get_credentials, provider_id, key
                )
            except ConfigError as error:
                runtime._logger.debug("Skipping local catalog refresh for %s: %s", key, error)
                return
            observation = source.observe(provider_id)
            try:
                with caller_owns_retries():
                    prepared = await _fetch_connection_catalog(
                        runtime, provider, connection, credential
                    )
            except ModelDiscoveryError as error:
                ensure_current()
                previous = runtime._connection_reachability.get(key)
                runtime._connection_reachability[key] = False
                if previous is True:
                    runtime._logger.warning(
                        "Local provider connection became unreachable (%s): %s", key, error
                    )
                else:
                    runtime._logger.debug("Local catalog refresh failed for %s: %s", key, error)
                return
            ensure_current()
            if runtime._connection_reachability.get(key) is False:
                runtime._logger.info("Local provider connection recovered (%s)", key)
            runtime._connection_reachability[key] = True
            await _publish_connection(runtime, provider_id, prepared, observation, ensure_current)
        except Exception as error:
            runtime._logger.warning(
                "Local catalog refresh could not be published (%s): %s", key, error
            )
        finally:
            if (
                attempted
                and provider_id in runtime._providers.list_ids()
                and runtime._providers.get(provider_id) is provider
            ):
                runtime._local_refresh_at[key] = time.monotonic()


async def _publish_connection(
    runtime: ProviderRuntime,
    provider_id: str,
    prepared: discovery.PreparedModelCatalog,
    observation: _Observation,
    ensure_current: Callable[[], None],
) -> None:
    async def apply(resources_dir: Path) -> _RefreshOutcome:
        result = await MODEL_DB_WORKERS.run(prepared.write, resources_dir)
        return _RefreshOutcome(result, frozenset({provider_id}), False, (observation,))

    await _publish_model_db_refresh(
        runtime, _runtime_refresh_beginner(runtime), apply, ensure_current, notify_changed=True
    )


def start_external_catalog_refresh(runtime: ProviderRuntime) -> asyncio.Task[None] | None:
    """Start native discovery independently of the inexpensive listing sweep."""
    if runtime._catalog_refresh_closed:
        return None
    task = runtime._external_catalog_task
    if task is None or task.done():
        task = asyncio.create_task(
            _refresh_external_catalogs(runtime), name="external-catalog-refresh"
        )
        runtime._external_catalog_task = task
        runtime._track_catalog_refresh(task)
    return task


async def _refresh_external_catalogs(runtime: ProviderRuntime) -> None:
    failures = LoggedConditions()
    pending: dict[str, asyncio.Task[bool]] = {}

    async def check(provider_id: str, connection_id: str) -> bool:
        try:
            result = await refresh_external_connection(
                runtime, provider_id, connection_id, force=False
            )
            return result.get("status") != "disabled"
        except ConfigError:
            # Reconfiguration invalidates that probe; the next pass uses the replacement.
            pass
        except Exception:
            runtime._logger.exception("Native Provider catalog refresh failed")
        return True

    async with asyncio.TaskGroup() as group:
        while not runtime._catalog_refresh_closed:
            try:
                targets = [
                    target
                    for target in runtime._auto_refresh_targets()
                    if target[2].type == "external"
                ]
            except Exception as error:
                error_name = type(error).__name__
                if failures.started("enumeration", error_name):
                    runtime._logger.warning(
                        "Could not enumerate native Provider Connections (%s), retrying",
                        error_name,
                        exc_info=not isinstance(error, (OSError, VBotError)),
                    )
                await _sleep(EXTERNAL_CATALOG_RETRY_SECONDS)
                continue
            if failures.ended("enumeration"):
                runtime._logger.info("Native Provider Connection enumeration recovered")
            keys = {f"{pid}:{conn.id}" for pid, _, conn in targets}
            for key in pending.keys() - keys:
                pending.pop(key).cancel()
            for provider_id, _, connection in targets:
                key = f"{provider_id}:{connection.id}"
                if key not in pending:
                    pending[key] = group.create_task(check(provider_id, connection.id))
            completed: dict[str, bool] = {}
            if pending:
                await asyncio.wait(pending.values(), return_when=asyncio.FIRST_COMPLETED)
                completed = {key: task.result() for key, task in pending.items() if task.done()}
                pending = {key: task for key, task in pending.items() if not task.done()}
            now = _external_now()
            delay = min(
                (
                    _external_refresh_delay(runtime, key, now)
                    if usable
                    else EXTERNAL_CATALOG_RETRY_SECONDS
                    for key, usable in completed.items()
                ),
                default=EXTERNAL_CATALOG_REFRESH_TTL_SECONDS,
            )
            if pending:
                # A later busy result can move the next due time forward.
                timer = group.create_task(_sleep(delay))
                try:
                    await asyncio.wait(
                        (timer, *pending.values()), return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    timer.cancel()
            else:
                await _sleep(delay)


def _external_refresh_delay(runtime: ProviderRuntime, key: str, now: float) -> float:
    checked_at = runtime._external_refresh_at.get(key)
    if checked_at is None:
        return EXTERNAL_CATALOG_RETRY_SECONDS
    due_in = checked_at + EXTERNAL_CATALOG_REFRESH_TTL_SECONDS - now
    if due_in <= 0:
        return EXTERNAL_CATALOG_RETRY_SECONDS
    return max(1.0, due_in)


async def refresh_external_connection(
    runtime: ProviderRuntime, provider_id: str, connection_id: str, *, force: bool = True
) -> JsonObject:
    """Probe before taking Model-DB admission, then publish the completed catalog."""
    if ":" not in connection_id:
        connection_id = f"{provider_id}:{connection_id}"
    provider = runtime._providers.get(provider_id)
    connection, _account = runtime._connection_config(provider, connection_id)
    if connection.type != "external":
        raise ConfigError("Connection does not use an external login")
    key = f"{provider_id}:{connection.id}"
    source = _source(runtime, key, provider)
    ensure_current = _configuration_check(runtime)
    async with source.lock:
        if runtime._catalog_refresh_closed:
            raise ConfigError("Provider catalog refresh is shutting down")
        if not await connection_access_workers(runtime, key).run(
            runtime._credentials.is_usable, provider_id, connection_id
        ):
            return {"connected": False, "status": "disabled"}
        ensure_current()
        previous_check = runtime._external_refresh_at.get(key)
        if (
            not force
            and previous_check is not None
            and _external_now() - previous_check < EXTERNAL_CATALOG_REFRESH_TTL_SECONDS
        ):
            return runtime.external_connection_status(provider_id, connection_id)
        # Starting native code and querying every Model can take tens of
        # seconds. Ollama/LM Studio publication remains available meanwhile.
        probe = await runtime._probe_external_connection(provider, connection)
        status = runtime.external_connection_status(provider_id, connection_id)
        if probe.get("status") == "busy":
            return status
        ensure_current()
        if not probe.get("connected"):
            previous = runtime._connection_reachability.get(key)
            runtime._connection_reachability[key] = False
            if previous is True:
                _LOGGER.warning(
                    "Native Provider connection became unavailable "
                    "(provider=%s connection=%s status=%s)",
                    provider_id,
                    connection.id,
                    status.get("status"),
                )
            runtime._external_refresh_at[key] = _external_now()
            return status
        prepared = await _fetch_connection_catalog(
            runtime, provider, connection, "", native_probe=probe
        )
        await _publish_connection(
            runtime,
            provider_id,
            prepared,
            source.observe(provider_id, external_connection=key),
            ensure_current,
        )
        ensure_current()
        # A concurrent Run may reject the login while catalog files are
        # publishing. Its newer auth evidence must not become ready again.
        status = runtime.external_connection_status(provider_id, connection_id)
        if not status.get("connected"):
            return status
        previous = runtime._connection_reachability.get(key)
        runtime._connection_reachability[key] = True
        if previous is False:
            _LOGGER.info(
                "Native Provider connection recovered (provider=%s connection=%s)",
                provider_id,
                connection.id,
            )
        return status


def _runtime_refresh_beginner(runtime: ProviderRuntime) -> Callable[[], ModelDatabaseRefresh]:
    """Return how a runtime refresh stages its working copy of the Model DB."""

    def begin() -> ModelDatabaseRefresh:
        return begin_runtime_model_database_refresh(
            runtime._storage.resources_dir,
            Path(runtime._storage.data_dir),
            provider_ids=_existing_provider_ids(runtime),
        )

    return begin


def _configuration_check(runtime: ProviderRuntime) -> Callable[[], None]:
    """Keep fetched facts bound to the Provider configuration that requested them."""
    providers = runtime._providers
    storage = runtime._storage
    native_sessions = runtime._claude_sessions
    configurations = {
        provider_id: providers.get(provider_id) for provider_id in providers.list_ids()
    }

    def ensure_current() -> None:
        if (
            runtime._providers is not providers
            or runtime._storage is not storage
            or runtime._claude_sessions is not native_sessions
            or set(providers.list_ids()) != configurations.keys()
            or any(providers.get(key) is not config for key, config in configurations.items())
        ):
            raise ConfigError(
                "Provider configuration changed during Model refresh; retry the refresh"
            )

    return ensure_current


async def _publish_model_db_refresh(
    runtime: ProviderRuntime,
    begin: Callable[[], ModelDatabaseRefresh],
    refresh: Callable[[Path], Awaitable[_RefreshOutcome]],
    ensure_current: Callable[[], None],
    *,
    notify_changed: bool = False,
) -> tuple[_RefreshOutcome, int]:
    """Apply fetched observations to the latest effective root under publication admission."""
    staged: list[ModelDatabaseRefresh] = []

    def stage() -> None:
        # Retain the result inside the worker: a cancelled caller still owns
        # the staged directory after cancellation waits for staging to finish.
        staged.append(begin())

    def commit(database_refresh: ModelDatabaseRefresh, outcome: _RefreshOutcome) -> None:
        ensure_current()
        times: dict[str, datetime] = {}
        for observation in outcome.observations:
            name, observed = observation.catalog_file, observation.fetched_at
            times[name] = max(times.get(name, observed), observed)
        database_refresh.commit(
            providers=outcome.providers, canonical=outcome.canonical, catalog_times=times
        )

    async def publish(database_refresh: ModelDatabaseRefresh, outcome: _RefreshOutcome) -> None:
        async with runtime.model_configuration_publication_async():
            sessions = runtime._claude_sessions
            if outcome.already_published:
                ensure_current()
            else:
                await MODEL_DB_WORKERS.run(commit, database_refresh, outcome)
                for observation in outcome.observations:
                    observation.source.published[database_refresh.source] = observation.number
            # A newer commit can supersede this one even when its live reload failed.
            changed = await _reload_runtime_model_registry(runtime, runtime._storage.resources_dir)
            if sessions is runtime._claude_sessions:
                for observation in outcome.observations:
                    key = observation.external_connection
                    if key is not None and runtime._external_status.get(key, {}).get("connected"):
                        runtime._external_refresh_at[key] = _external_now()
        if notify_changed and changed:
            runtime._notify_catalog_changed()

    async with runtime.model_database_refresh():
        ensure_current()
        try:
            await MODEL_DB_WORKERS.run(stage)
            database_refresh = staged[0]
            outcome = await refresh(database_refresh.resources_dir)
            # Validation collects instead of logging: the live reload below logs
            # each entry Load ignores, so the refresh reports it once.
            invalid_entry_count = len(
                await MODEL_DB_WORKERS.run(ModelRegistry.validate, database_refresh.resources_dir)
            )
            # Publication and the in-memory swap are one admitted operation. Once
            # publication starts, cancellation may not leave the registry stale.
            await settle_before_cancelling(publish(database_refresh, outcome))
        finally:
            for database_refresh in staged:
                ModelRegistry.invalidate(database_refresh.resources_dir)
                await MODEL_DB_WORKERS.run(database_refresh.discard)
        return outcome, invalid_entry_count


def start_installation_catalog_restore(runtime: ProviderRuntime) -> asyncio.Task[None] | None:
    """Rebuild a missing or incompatible runtime Model DB once, in the background.

    Without a usable runtime Model DB, Load serves every catalog from the bundled
    Model DB, so the catalogs only this installation produces are gone. Call this
    once after startup, before any refresh can publish a new runtime root. It
    refreshes each Custom Provider with a catalog endpoint through the same
    admission and publication as ``model.refresh_db``; the published root also
    replaces an incompatible one, so this happens once. Local catalogs return
    with their automatic refresh; built-in Providers use the bundled catalogs
    until the next manual refresh. Returns the started background refresh, if
    any; Runtime shutdown drains it.
    """

    runtime_models_dir = runtime._storage.layout.models
    try:
        if read_model_database_manifest(runtime_models_dir) is not None:
            return None
        condition = "incompatible" if any(runtime_models_dir.iterdir()) else "missing"
    except FileNotFoundError:
        condition = "missing"
    except OSError as exc:
        _LOGGER.warning("Installation catalog restore deferred: %s", exc)
        return None
    provider_ids = [
        provider_id
        for provider_id in runtime._providers.list_ids()
        if _is_custom_provider(provider := runtime._providers.get(provider_id))
        and _provider_supports_refresh(provider)
    ]
    if condition == "missing" and not provider_ids:
        return None
    task = asyncio.create_task(
        _restore_installation_catalogs(runtime, provider_ids, condition),
        name="model-db-restore",
    )
    runtime._track_catalog_refresh(task)
    return task


async def _restore_installation_catalogs(
    runtime: ProviderRuntime,
    provider_ids: list[str],
    condition: str,
) -> None:

    ensure_current = _configuration_check(runtime)
    try:
        updates, errors = await _fetch_providers(runtime, provider_ids, None)

        async def apply(resources_dir: Path) -> _RefreshOutcome:
            successes, observations = await _write_connections(
                updates, errors, resources_dir, target="runtime"
            )
            return _RefreshOutcome(
                {"providers": successes, "errors": errors},
                _refreshed_provider_ids(successes),
                False,
                tuple(observations),
            )

        outcome, _invalid_entry_count = await _publish_model_db_refresh(
            runtime, _runtime_refresh_beginner(runtime), apply, ensure_current
        )
    except Exception as error:
        _LOGGER.warning("Could not rebuild the %s runtime Model DB: %s", condition, error)
        return
    runtime._notify_catalog_changed()
    provider_count, model_count = _summarize_refreshed_providers(outcome.result["providers"])
    _LOGGER.info(
        "Rebuilt the %s runtime Model DB "
        "(custom_providers=%s refreshed=%s models=%s errors=%s); built-in Providers use "
        "the bundled catalogs and local catalogs return with their automatic refresh",
        condition,
        len(provider_ids),
        provider_count,
        model_count,
        len(outcome.result["errors"]),
    )


async def _fetch_catalog_for_refresh() -> ModelsDevCatalog | None:
    """Fetch the models.dev catalog once for a refresh — best-effort.

    Shared by both refresh entry points so the public catalog is fetched a
    single time and threaded to every per-provider refresh + the canonical
    projection. A fetch failure logs and returns ``None``: the canonical join is
    enrichment, not a dependency, so refresh still writes pure provider wire
    facts without it.
    """

    try:
        return await fetch_catalog()
    except (ModelsDevError, ProviderError, NetworkError, httpx.HTTPError) as exc:
        _LOGGER.warning(
            "models.dev catalog unavailable for this refresh; "
            "writing provider catalogs without canonical enrichment: %s",
            exc,
        )
        return None


async def _fetch_providers(
    runtime: ProviderRuntime, provider_ids: Iterable[str], catalog: ModelsDevCatalog | None
) -> tuple[list[_ConnectionCatalog], list[JsonObject]]:
    tasks = []
    async with asyncio.TaskGroup() as group:
        for provider_id in provider_ids:
            provider = runtime._providers.get(provider_id)
            for connection in provider.connections:
                if (
                    _connection_models_endpoint(connection, provider)
                    or connection.type == "external"
                ):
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


async def _write_connections(
    updates: Iterable[_ConnectionCatalog],
    errors: list[JsonObject],
    resources_dir: Path,
    *,
    target: str,
) -> tuple[list[JsonObject], list[_Observation]]:
    successes, observations = [], []
    for update in updates:
        if not update.observation.current(target):
            continue
        try:
            result = await MODEL_DB_WORKERS.run(update.catalog.write, resources_dir)
        except ModelDiscoveryError as error:
            errors.append(_connection_error(update.provider_id, update.connection_id, error))
        else:
            successes.append(result)
            observations.append(update.observation)
    return successes, observations


def _refreshed_provider_ids(successes: list[JsonObject]) -> frozenset[str]:
    """Return the Providers whose catalog at least one Connection refreshed."""

    return frozenset(
        entry["provider_id"] for entry in successes if isinstance(entry.get("provider_id"), str)
    )


async def _refresh_canonical_layer_if_possible(
    catalog: ModelsDevCatalog | None,
    resources_dir: Path,
    runtime: ProviderRuntime,
    provider_ids: list[str],
) -> JsonObject | None:
    """Project the canonical layer when a catalog is available; else ``None``.

    Writes ``models.json``, seeds ``models.overrides.json`` and reprices the
    existing catalogs of ``provider_ids``. Skipped (returns ``None``) when the
    catalog could not be fetched.
    """

    if catalog is None:
        return None
    return await refresh_canonical_layer(
        resources_dir,
        catalog=catalog,
        provider_catalog_ids={
            provider_id: runtime._providers.get(provider_id).effective_models_dev_id()
            for provider_id in provider_ids
        },
    )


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


def _existing_provider_ids(runtime: ProviderRuntime) -> set[str]:
    """Return every Provider that currently exists, Custom Providers included.

    Settings may hold a Custom Provider the registry skipped as invalid; its
    catalog still belongs to an existing Provider.
    """

    return set(runtime._providers.list_ids()) | set(
        runtime._storage.load_custom_providers_settings()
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
    """Return whether *provider* exposes a refreshable ``models_endpoint``.

    A provider counts as refreshable when it has a provider-level
    ``models_endpoint`` or at least one connection-level one. This guard is
    separate from credential presence so the RPC layer can distinguish
    "no refresh endpoint" from "no credentials".
    """

    if getattr(provider, "models_endpoint", None):
        return True
    return any(
        (
            getattr(connection, "models_endpoint", None)
            or getattr(connection, "type", None) == "external"
        )
        for connection in getattr(provider, "connections", [])
    )


def _no_refreshable_connection_message(
    runtime: ProviderRuntime, provider_id: str, provider: Any
) -> str:
    """Explain why no catalog Connection of *provider* could be refreshed."""

    disabled = [
        f"{provider_id}:{connection.id}"
        for connection in getattr(provider, "connections", [])
        if (_connection_models_endpoint(connection, provider) or connection.type == "external")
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
            runtime._external_refresh_at[f"{provider.id}:{connection.id}"] = _external_now()
            raise ModelDiscoveryError(str(probe.get("message") or "External login is not ready"))
        raw_models = probe.get("models", [])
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


async def _reload_runtime_model_registry(
    runtime: ProviderRuntime, system_resources_dir: Path
) -> bool:
    # Reload in place rather than rebinding ``runtime._models``: services that
    # captured the registry at construction (task-model targets for
    # speech/image/embeddings, the status display, the recall backend) hold the
    # same instance, so an in-place swap reaches all of them without re-wiring.
    # The catalog files are read and assembled off the Event Loop.
    return await runtime._models.reload_async(
        system_resources_dir,
        runtime_models_dir=runtime._storage.layout.models,
        custom_providers=await PROVIDER_ACCESS_WORKERS.run(
            runtime._storage.load_custom_providers_settings
        ),
    )


def _model_count(result: JsonObject) -> int:
    model_count = result.get("model_count", 0)
    if isinstance(model_count, bool) or not isinstance(model_count, int):
        return 0
    return int(model_count)


def _summarize_refreshed_providers(successes: list[JsonObject]) -> tuple[int, int]:
    """Collapse per-connection refresh results to ``(providers, models)``.

    ``_refresh_provider_connections`` emits one entry per refreshed *connection*,
    and each entry's ``model_count`` is the size of the provider's full catalog
    after that connection merged into it — not just the models that connection
    contributed. Counting entries would overstate the provider total for a
    provider with several connections, and summing every ``model_count`` would
    count the shared catalog once per connection. Both collapse to one value per
    provider: the provider total is the number of distinct providers, and a
    provider's model total is the size it reported on its last (so most
    complete) write, which is what the catalog file actually holds.
    """

    per_provider: dict[str, int] = {}
    for entry in successes:
        provider_id = entry.get("provider_id")
        if not isinstance(provider_id, str):
            continue
        per_provider[provider_id] = _model_count(entry)
    return len(per_provider), sum(per_provider.values())


@asynccontextmanager
async def _runtime_provider_credential(
    runtime: ProviderRuntime,
    provider_id: str,
    connection_id: str,
    connection: ConnectionConfig,
) -> AsyncIterator[str | TokenGetter]:
    workers = connection_access_workers(runtime, connection_id)
    if connection.type != "oauth" or connection.oauth is None:
        yield str(
            await workers.run(runtime._credentials.get_credentials, provider_id, connection_id)
        )
        return

    token_store = runtime._token_store
    _local_connection_id, requested_account_id = split_connection_id(provider_id, connection_id)
    account_id = await workers.run(
        runtime._credentials.resolve_account_id,
        provider_id,
        connection.id,
        account_id=requested_account_id,
    )
    getter = OAuthTokenGetter(
        token_store, Account(provider_id, connection.id, account_id), connection.oauth
    )
    # Resolve expiring tokens before callers read token-derived endpoint metadata,
    # but keep recovery and per-attempt credential access alive through discovery.
    await getter()
    yield getter


def _connection_models_endpoint(connection: Any, provider: Any) -> str | None:
    """Return the Connection's effective catalog endpoint, or ``None`` when absent."""

    return getattr(connection, "models_endpoint", None) or getattr(
        provider, "models_endpoint", None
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
        else nullcontext("")
    )
    async with credential_context as credential_value:
        yield (
            await connection_access_workers(runtime, connection_id).run(
                _copilot_discovery_connection, runtime, provider_id, connection_id, connection
            ),
            credential_value,
        )


def _copilot_discovery_connection(
    runtime: ProviderRuntime,
    provider_id: str,
    connection_id: str,
    connection: ConnectionConfig,
) -> ConnectionConfig:
    if provider_id != "github-copilot":
        return connection
    token_extra = runtime.get_connection_token_extra(ConnectionRef(provider_id, connection_id))
    copilot_endpoint = token_extra.get(COPILOT_API_ENDPOINT_EXTRA_KEY)
    return replace(connection, base_url=copilot_endpoint) if copilot_endpoint else connection
