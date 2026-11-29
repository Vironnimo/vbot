"""Catalog refresh policy and publication, internal to ProviderRuntime."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from core.models import discovery
from core.models.database import (
    MODEL_DB_WORKERS,
    ModelDatabaseRefresh,
    begin_runtime_model_database_refresh,
    begin_system_model_database_refresh,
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
from core.utils.workers import OwnerWorkerPools, settle_before_cancelling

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


@dataclass(frozen=True)
class _RefreshOutcome:
    result: JsonObject
    providers: frozenset[str]
    canonical: bool
    publish: bool = True


class _NativeCatalogBusyError(ModelDiscoveryError):
    """Native discovery was deferred without evidence of lost reachability."""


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
    includes_native = target == "runtime" and any(
        connection.type == "external"
        for candidate in runtime._providers.list_ids()
        if provider_id is None or candidate == provider_id
        for connection in runtime._providers.get(candidate).connections
    )
    native_admission = runtime._external_refresh_lock if includes_native else nullcontext()
    # Native checks take this lock before Model-DB admission too. A manual
    # refresh cannot otherwise publish an older probe after a newer check.
    async with native_admission, runtime.model_database_refresh():
        begin = (
            _runtime_refresh_beginner(runtime)
            if target == "runtime"
            else lambda: begin_system_model_database_refresh(
                runtime._storage.resources_dir,
                provider_ids=_refresh_provider_ids(runtime, include_instance_catalogs=False),
            )
        )

        async def refresh(resources_dir: Path) -> _RefreshOutcome:
            if provider_id is not None:
                return await _refresh_provider_model_db(
                    runtime,
                    provider_id,
                    resources_dir,
                    include_instance_catalogs=target == "runtime",
                )
            return await _refresh_global_model_db(
                runtime, resources_dir, include_instance_catalogs=target == "runtime"
            )

        outcome, invalid_entry_count = await _publish_model_db_refresh(
            runtime, begin, refresh, notify_changed=notify_changed
        )
        if target == "runtime" and (
            provider_id is None or provider_id in WORKSPACE_CATALOG_PROVIDERS
        ):
            access_errors = await refresh_account_catalogs(
                runtime, provider_id=provider_id, force=True
            )
            if access_errors:
                outcome.result.setdefault("errors", []).extend(access_errors)
    result = outcome.result
    if provider_id is None:
        provider_count = int(result.get("refreshed_count", 0))
        model_count = int(result.get("model_count", 0))
    else:
        provider_count = 1
        model_count = _model_count(result)
    errors = result.get("errors")
    error_count = len(errors) if isinstance(errors, list) else 0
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
    runtime: ProviderRuntime, provider_id: str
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
                fingerprint = runtime._credentials.account_catalog_fingerprint(account)
                if fingerprint is not None:
                    targets.append((account, fingerprint))
    return targets


async def refresh_account_catalogs(
    runtime: ProviderRuntime, *, provider_id: str | None = None, force: bool = False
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
        if not force and lock.locked():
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
            _account_catalog_targets, runtime, candidate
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
    async with runtime.model_database_refresh():
        now = time.monotonic()
        if (
            not force
            and runtime.refresh_at is not None
            and now - runtime.refresh_at < LOCAL_CATALOG_REFRESH_TTL_SECONDS
        ):
            return
        targets = [
            target
            for target in await PROVIDER_ACCESS_WORKERS.run(runtime._auto_refresh_targets)
            if target[2].type != "external"
        ]
        if not targets:
            return

        async def refresh(resources_dir: Path) -> _RefreshOutcome:
            refreshed: set[str] = set()
            for provider_id, provider, connection in targets:
                connection_id = f"{provider_id}:{connection.id}"
                try:
                    credential_value = await PROVIDER_ACCESS_WORKERS.run(
                        runtime._credentials.get_credentials,
                        provider_id,
                        connection_id,
                    )
                except ConfigError as error:
                    runtime._logger.debug(
                        "Skipping local catalog refresh for %s: %s",
                        connection_id,
                        error,
                    )
                    continue
                try:
                    with caller_owns_retries():
                        await _refresh_connection_catalog(
                            runtime, provider, connection, credential_value, resources_dir
                        )
                except _NativeCatalogBusyError:
                    runtime._logger.debug(
                        "Native Provider catalog refresh deferred (provider=%s connection=%s)",
                        provider_id,
                        connection.id,
                    )
                    continue
                except ModelDiscoveryError as error:
                    previous = runtime._connection_reachability.get(connection_id)
                    runtime._connection_reachability[connection_id] = False
                    if previous is True:
                        runtime._logger.warning(
                            "Local provider connection became unreachable "
                            "(provider=%s connection=%s): %s",
                            provider_id,
                            connection.id,
                            error,
                        )
                    else:
                        runtime._logger.debug(
                            "Local catalog refresh failed for %s: %s",
                            connection_id,
                            error,
                        )
                    continue
                previous = runtime._connection_reachability.get(connection_id)
                runtime._connection_reachability[connection_id] = True
                if previous is False:
                    runtime._logger.info(
                        "Local provider connection recovered (provider=%s connection=%s)",
                        provider_id,
                        connection.id,
                    )
                refreshed.add(provider_id)

            return _RefreshOutcome({}, frozenset(refreshed), False, publish=bool(refreshed))

        try:
            await _publish_model_db_refresh(
                runtime,
                lambda: begin_runtime_model_database_refresh(
                    runtime._storage.resources_dir, runtime._storage.data_dir
                ),
                refresh,
                notify_changed=True,
            )
        except Exception as error:
            runtime._logger.warning("Local catalog refresh could not be published: %s", error)
        finally:
            # Failed and slow sweeps also throttle from completion.
            runtime.refresh_at = time.monotonic()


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
    while not runtime._catalog_refresh_closed:
        try:
            targets = [
                target
                for target in await PROVIDER_ACCESS_WORKERS.run(runtime._auto_refresh_targets)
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
        for provider_id, _provider, connection in targets:
            try:
                await refresh_external_connection(runtime, provider_id, connection.id, force=False)
            except ConfigError:
                # A configuration change invalidates the pending check; its
                # new Connection is picked up by explicit connect or the next pass.
                continue
            except Exception:
                runtime._logger.exception("Native Provider catalog refresh failed")
        now = _external_now()
        delay = min(
            (
                _external_refresh_delay(runtime, f"{provider_id}:{connection.id}", now)
                for provider_id, _provider, connection in targets
            ),
            default=EXTERNAL_CATALOG_REFRESH_TTL_SECONDS,
        )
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
    providers = runtime._providers
    provider = providers.get(provider_id)
    connection, _account = runtime._connection_config(provider, connection_id)
    if connection.type != "external":
        raise ConfigError("Connection does not use an external login")
    key = f"{provider_id}:{connection.id}"
    async with runtime._external_refresh_lock:
        if runtime._catalog_refresh_closed:
            raise ConfigError("Provider catalog refresh is shutting down")
        sessions = runtime._claude_sessions
        if not await PROVIDER_ACCESS_WORKERS.run(
            runtime._credentials.is_usable, provider_id, connection_id
        ):
            return {"connected": False, "status": "disabled"}
        if (
            sessions is not runtime._claude_sessions
            or runtime._providers.get(provider_id) is not provider
        ):
            raise ConfigError("External Connection changed during login check; retry the check")
        previous_check = runtime._external_refresh_at.get(key)
        if (
            not force
            and previous_check is not None
            and _external_now() - previous_check < EXTERNAL_CATALOG_REFRESH_TTL_SECONDS
        ):
            return runtime.external_connection_status(provider_id, connection_id)
        checked = False
        try:
            # Starting native code and querying every Model can take tens of
            # seconds. Ollama/LM Studio publication remains available meanwhile.
            probe = await runtime._probe_external_connection(provider_id, connection)
            status = runtime.external_connection_status(provider_id, connection_id)
            if probe.get("status") == "busy":
                return status
            checked = True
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
                return status
            async with runtime.model_database_refresh():
                if (
                    sessions is not runtime._claude_sessions
                    or runtime._providers.get(provider_id) is not provider
                ):
                    raise ConfigError(
                        "External Connection changed during login check; retry the check"
                    )

                async def refresh(resources_dir: Path) -> _RefreshOutcome:
                    result = await _refresh_connection_catalog(
                        runtime, provider, connection, "", resources_dir, native_probe=probe
                    )
                    return _RefreshOutcome(result, frozenset({provider_id}), False)

                await _publish_model_db_refresh(
                    runtime,
                    _runtime_refresh_beginner(runtime),
                    refresh,
                    notify_changed=True,
                )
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
        finally:
            if checked and sessions is runtime._claude_sessions and providers is runtime._providers:
                runtime._external_refresh_at[key] = _external_now()


def _runtime_refresh_beginner(runtime: ProviderRuntime) -> Callable[[], ModelDatabaseRefresh]:
    """Return how a runtime refresh stages its working copy of the Model DB."""

    def begin() -> ModelDatabaseRefresh:
        return begin_runtime_model_database_refresh(
            runtime._storage.resources_dir,
            Path(runtime._storage.data_dir),
            provider_ids=_existing_provider_ids(runtime),
        )

    return begin


async def _publish_model_db_refresh(
    runtime: ProviderRuntime,
    begin: Callable[[], ModelDatabaseRefresh],
    refresh: Callable[[Path], Awaitable[_RefreshOutcome]],
    *,
    notify_changed: bool = False,
) -> tuple[_RefreshOutcome, int]:
    """Stage, refresh, validate, publish, and reload one Model DB refresh.

    The caller holds the Runtime's Model DB refresh admission. Any failure
    discards the working copy and leaves the published root untouched. Returns
    the outcome and the number of entries Load ignores.
    """

    staged: list[ModelDatabaseRefresh] = []
    providers = runtime._providers
    storage = runtime._storage
    native_sessions = runtime._claude_sessions
    configurations = {
        provider_id: providers.get(provider_id) for provider_id in providers.list_ids()
    }

    def stage() -> None:
        # Retain the result inside the worker: a cancelled caller still owns
        # the staged directory after cancellation waits for staging to finish.
        staged.append(begin())

    def commit(database_refresh: ModelDatabaseRefresh, outcome: _RefreshOutcome) -> None:
        # Configurations are immutable registry records. A reload, deletion or
        # data-directory rebind supersedes every result fetched under this snapshot.
        # Check in the actual worker, after any executor/admission wait. The caller
        # holds configuration publication until commit and live reload both finish.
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
        database_refresh.commit(providers=outcome.providers, canonical=outcome.canonical)

    async def publish(database_refresh: ModelDatabaseRefresh, outcome: _RefreshOutcome) -> None:
        async with runtime.model_configuration_publication_async():
            await MODEL_DB_WORKERS.run(commit, database_refresh, outcome)
            changed = await _reload_runtime_model_registry(runtime, runtime._storage.resources_dir)
        if notify_changed and changed:
            runtime._notify_catalog_changed()

    try:
        await MODEL_DB_WORKERS.run(stage)
        database_refresh = staged[0]
        outcome = await refresh(database_refresh.resources_dir)
        if not outcome.publish:
            return outcome, 0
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

    async def refresh(resources_dir: Path) -> _RefreshOutcome:
        successes, errors = await _refresh_providers(runtime, provider_ids, resources_dir, None)
        return _RefreshOutcome(
            result={"providers": successes, "errors": errors},
            providers=_refreshed_provider_ids(successes),
            canonical=False,
        )

    try:
        async with runtime.model_database_refresh():
            outcome, _invalid_entry_count = await _publish_model_db_refresh(
                runtime,
                _runtime_refresh_beginner(runtime),
                refresh,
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


async def _refresh_global_model_db(
    runtime: ProviderRuntime,
    resources_dir: Path,
    *,
    include_instance_catalogs: bool,
) -> _RefreshOutcome:
    catalog = await _fetch_catalog_for_refresh()
    provider_ids = _refresh_provider_ids(
        runtime, include_instance_catalogs=include_instance_catalogs
    )
    refreshed_providers, refresh_errors = await _refresh_providers(
        runtime, provider_ids, resources_dir, catalog
    )
    canonical_result = await _refresh_canonical_layer_if_possible(
        catalog, resources_dir, runtime, provider_ids
    )
    provider_count, model_count = _summarize_refreshed_providers(refreshed_providers)
    result: JsonObject = {
        "providers": refreshed_providers,
        "refreshed_count": provider_count,
        "model_count": model_count,
        "canonical": canonical_result,
    }
    if refresh_errors:
        result["errors"] = refresh_errors
    return _RefreshOutcome(
        result=result,
        providers=_refreshed_provider_ids(refreshed_providers),
        canonical=canonical_result is not None,
    )


async def _refresh_providers(
    runtime: ProviderRuntime,
    provider_ids: Iterable[str],
    resources_dir: Path,
    catalog: ModelsDevCatalog | None,
) -> tuple[list[JsonObject], list[JsonObject]]:
    """Refresh every refreshable Provider of ``provider_ids``; collect successes and errors."""

    successes: list[JsonObject] = []
    errors: list[JsonObject] = []
    for provider_id in provider_ids:
        provider = runtime._providers.get(provider_id)
        if not _provider_supports_refresh(provider):
            continue
        provider_successes, provider_errors = await _refresh_provider_connections(
            runtime,
            provider_id,
            provider,
            resources_dir,
            catalog,
        )
        successes.extend(provider_successes)
        errors.extend(provider_errors)
    return successes, errors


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


async def _refresh_provider_model_db(
    runtime: ProviderRuntime,
    provider_id: str,
    resources_dir: Path,
    *,
    include_instance_catalogs: bool,
) -> _RefreshOutcome:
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

    catalog = (
        None
        if any(c.type == "external" for c in provider.connections)
        else await _fetch_catalog_for_refresh()
    )
    successes, errors = await _refresh_provider_connections(
        runtime,
        provider_id,
        provider,
        resources_dir,
        catalog,
    )
    if not successes:
        # An explicit single-provider refresh that produced nothing useful
        # still reports why: a discovery failure surfaces its message, a
        # disabled catalog Connection is named, an absent credential keeps the
        # "not found" wording.
        if errors:
            raise ConfigError(str(errors[0]["error"]))
        raise ConfigError(
            await PROVIDER_ACCESS_WORKERS.run(
                _no_refreshable_connection_message, runtime, provider_id, provider
            ),
        )
    canonical_result = await _refresh_canonical_layer_if_possible(
        catalog,
        resources_dir,
        runtime,
        _refresh_provider_ids(runtime, include_instance_catalogs=include_instance_catalogs),
    )
    result = dict(successes[0])
    if errors:
        result["errors"] = errors
    return _RefreshOutcome(
        result=result,
        providers=frozenset({provider_id}),
        canonical=canonical_result is not None,
    )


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


async def _refresh_provider_connections(
    runtime: ProviderRuntime,
    provider_id: str,
    provider: Any,
    resources_dir: Path,
    models_dev_catalog: ModelsDevCatalog | None = None,
) -> tuple[list[JsonObject], list[JsonObject]]:
    """Refresh every connection on *provider* that supports it.

    Connections without an effective ``models_endpoint`` are skipped.
    Credentialed catalogs also require a usable Connection; explicitly public
    catalogs refresh without a credential while inference usability remains
    unchanged. Successful refreshes accumulate into the shared
    ``<provider>.json`` catalog via discovery's merge logic. The
    pre-fetched ``models_dev_catalog`` is threaded into each refresh so the
    public catalog is fetched once per refresh, not once per connection.

    A connection whose discovery fails (provider unreachable, bad key, fatal
    HTTP status, malformed catalog) is logged and recorded as an error rather
    than raised: one broken connection must never abort its sibling
    connections or — in a global refresh — the remaining providers. Returns
    ``(successes, errors)``; each error carries the connection id and message.
    """

    successes: list[JsonObject] = []
    errors: list[JsonObject] = []
    for connection in getattr(provider, "connections", []):
        if not (_connection_models_endpoint(connection, provider) or connection.type == "external"):
            continue
        connection_id = f"{provider_id}:{connection.id}"
        requires_credentials = getattr(connection, "catalog_requires_credentials", True)
        if requires_credentials and not await PROVIDER_ACCESS_WORKERS.run(
            runtime._credentials.is_usable, provider_id, connection_id
        ):
            continue
        try:
            async with discovery_credential(runtime, provider_id, connection_id, connection) as (
                discovery_connection,
                credential_value,
            ):
                with _single_attempt_if(getattr(connection, "auto_refresh", False)):
                    result = await _refresh_connection_catalog(
                        runtime,
                        provider,
                        discovery_connection,
                        credential_value,
                        resources_dir,
                        models_dev_catalog,
                    )
        except (ConfigError, ModelDiscoveryError, ProviderError, NetworkError) as exc:
            _LOGGER.warning(
                "Model refresh failed for provider '%s' connection '%s': %s",
                provider_id,
                connection.id,
                exc,
            )
            errors.append(
                {
                    "provider_id": provider_id,
                    "connection_id": connection_id,
                    "error": str(exc),
                }
            )
            continue
        successes.append(result)
    return successes, errors


async def _refresh_connection_catalog(
    runtime: ProviderRuntime,
    provider: Any,
    connection: ConnectionConfig,
    credential_value: str | TokenGetter,
    resources_dir: Path,
    catalog: ModelsDevCatalog | None = None,
    *,
    native_probe: JsonObject | None = None,
) -> JsonObject:
    raw_models = None
    if connection.type == "external":
        probe = native_probe
        if probe is None:
            sessions = runtime._claude_sessions
            providers = runtime._providers
            probe = await runtime._probe_external_connection(provider.id, connection)
            if (
                probe.get("status") != "busy"
                and sessions is runtime._claude_sessions
                and providers is runtime._providers
            ):
                runtime._external_refresh_at[f"{provider.id}:{connection.id}"] = _external_now()
        if probe.get("status") == "busy":
            raise _NativeCatalogBusyError(str(probe.get("message") or "Native Provider is busy"))
        if not probe.get("connected"):
            raise ModelDiscoveryError(str(probe.get("message") or "External login is not ready"))
        raw_models = probe.get("models", [])
    return await discovery.refresh_models(
        provider,
        credential_value,
        resources_dir,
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
    workers = _ACCOUNT_IO.for_owner((id(runtime._credentials), connection_id))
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
            await PROVIDER_ACCESS_WORKERS.run(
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
