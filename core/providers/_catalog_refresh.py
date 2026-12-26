"""Catalog refresh policy and publication, internal to ProviderRuntime."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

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
from core.providers._catalog_sources import (
    JsonObject,
    _connection_error,
    _ConnectionCatalog,
    _fetch_providers,
    _is_custom_provider,
    _no_refreshable_connection_message,
    _Observation,
    _provider_supports_refresh,
    _refresh_provider_ids,
    _requested_provider,
    _source,
    refresh_account_catalogs,
)
from core.providers.account_catalogs import WORKSPACE_CATALOG_PROVIDERS
from core.providers.credentials import PROVIDER_ACCESS_WORKERS
from core.providers.errors import NetworkError, ProviderError
from core.utils.errors import ConfigError
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.providers.runtime import ProviderRuntime

_LOGGER = get_logger("providers.catalog_refresh")
_external_now = time.monotonic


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
        catalogs, total = _summarize_refreshed_providers(successes)
        if provider_id is None:
            result = {
                "providers": successes,
                "refreshed_count": len(catalogs),
                "model_count": total,
                "canonical": canonical_result,
            }
        elif provider_id in catalogs:
            result = dict(catalogs[provider_id])
        else:
            # Every observed Connection already has a newer publication in this root.
            result = await MODEL_DB_WORKERS.run(
                discovery.published_catalog_summary, resources_dir, provider_id
            )
        if errors:
            result["errors"] = errors
        return _RefreshOutcome(
            result,
            frozenset(catalogs),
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
            catalogs, total = _summarize_refreshed_providers(successes)
            return _RefreshOutcome(
                {"model_count": total, "errors": errors},
                frozenset(catalogs),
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
    _LOGGER.info(
        "Rebuilt the %s runtime Model DB "
        "(custom_providers=%s refreshed=%s models=%s errors=%s); built-in Providers use "
        "the bundled catalogs and local catalogs return with their automatic refresh",
        condition,
        len(provider_ids),
        len(outcome.providers),
        outcome.result["model_count"],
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


def _summarize_refreshed_providers(
    successes: list[JsonObject],
) -> tuple[dict[str, JsonObject], int]:
    """Each Connection reports the entire merged catalog. The last write wins."""
    catalogs = {entry["provider_id"]: entry for entry in successes}
    return catalogs, sum(map(_model_count, catalogs.values()))


async def _refresh_canonical_layer_if_possible(
    catalog: ModelsDevCatalog,
    resources_dir: Path,
    runtime: ProviderRuntime,
    provider_ids: list[str],
) -> JsonObject:
    """Project a fetched canonical layer and reprice the selected Provider catalogs."""
    return await refresh_canonical_layer(
        resources_dir,
        catalog=catalog,
        provider_catalog_ids={
            provider_id: runtime._providers.get(provider_id).effective_models_dev_id()
            for provider_id in provider_ids
        },
    )


def _existing_provider_ids(runtime: ProviderRuntime) -> set[str]:
    """Return every Provider that currently exists, Custom Providers included.

    Settings may hold a Custom Provider the registry skipped as invalid; its
    catalog still belongs to an existing Provider.
    """

    return set(runtime._providers.list_ids()) | set(
        runtime._storage.load_custom_providers_settings()
    )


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
