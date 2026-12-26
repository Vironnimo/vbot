"""Automatic local and native catalog checks, deadlines and reachability transitions."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from core.models.discovery import ModelDiscoveryError
from core.providers import _catalog_refresh
from core.providers._catalog_sources import (
    JsonObject,
    _fetch_connection_catalog,
    _source,
    connection_access_workers,
)
from core.providers.providers import ConnectionConfig
from core.utils.errors import ConfigError, VBotError
from core.utils.log_conditions import LoggedConditions
from core.utils.retry import caller_owns_retries

if TYPE_CHECKING:
    from core.providers.runtime import ProviderRuntime

# Automatic sweeps make one attempt per Connection, then throttle from completion.
LOCAL_CATALOG_REFRESH_TTL_SECONDS = 30.0
EXTERNAL_CATALOG_REFRESH_TTL_SECONDS = 3600.0
EXTERNAL_LOGIN_REFRESH_TTL_SECONDS = 300.0
EXTERNAL_CATALOG_RETRY_SECONDS = 30.0
_sleep = asyncio.sleep


async def maybe_refresh_local_catalogs(runtime: ProviderRuntime, *, force: bool = False) -> None:
    ensure_current = _catalog_refresh._configuration_check(runtime)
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
            await _catalog_refresh._publish_connection(
                runtime, provider_id, prepared, observation, ensure_current
            )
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
            now = _catalog_refresh._external_now()
            delay = min(
                (
                    max(1.0, _external_refresh_delay(runtime, key, now))
                    if usable
                    else EXTERNAL_CATALOG_RETRY_SECONDS
                    for key, usable in completed.items()
                ),
                default=EXTERNAL_CATALOG_REFRESH_TTL_SECONDS,
            )
            # Login evidence and enrollment can change while the scheduler sleeps.
            # Reconsider the per-Connection deadlines without re-running due checks early.
            delay = min(delay, EXTERNAL_CATALOG_RETRY_SECONDS)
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
    checked_at = runtime._external_login_checked_at.get(key)
    if checked_at is None:
        return EXTERNAL_CATALOG_RETRY_SECONDS
    projected = runtime._external_status.get(key, {})
    interval = (
        EXTERNAL_LOGIN_REFRESH_TTL_SECONDS
        if projected.get("status") == "ready"
        else EXTERNAL_CATALOG_RETRY_SECONDS
    )
    return checked_at + interval - now


async def refresh_external_connection(
    runtime: ProviderRuntime,
    provider_id: str,
    connection_id: str,
    *,
    force: bool = True,
    recheck: bool = False,
    recheck_rejected: bool = False,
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
    ensure_current = _catalog_refresh._configuration_check(runtime)
    async with source.lock:
        if runtime._catalog_refresh_closed:
            raise ConfigError("Provider catalog refresh is shutting down")
        if not await connection_access_workers(runtime, key).run(
            runtime._credentials.is_usable, provider_id, connection_id
        ):
            return {"connected": False, "status": "disabled"}
        ensure_current()
        now = _catalog_refresh._external_now()
        previous_login_check = runtime._external_login_checked_at.get(key)
        previous_check = runtime._external_refresh_at.get(key)
        catalog_due = (
            previous_check is None or now - previous_check >= EXTERNAL_CATALOG_REFRESH_TTL_SECONDS
        )
        if (
            not force
            and not recheck
            and not recheck_rejected
            and not catalog_due
            and previous_login_check is not None
            and _external_refresh_delay(runtime, key, now) > 0
        ):
            return runtime.external_connection_status(provider_id, connection_id)
        # Starting native code and querying every Model can take tens of
        # seconds. Ollama/LM Studio publication remains available meanwhile.
        probe = await runtime._probe_external_connection(
            provider,
            connection,
            catalog=force or catalog_due,
            recheck_rejected=recheck_rejected,
        )
        status = runtime.external_connection_status(provider_id, connection_id)
        runtime._external_login_checked_at[key] = _catalog_refresh._external_now()
        if probe.get("status") == "busy":
            return status
        ensure_current()
        if probe.get("connected") and "models" in probe:
            prepared = await _fetch_connection_catalog(
                runtime, provider, connection, "", native_probe=probe
            )
            await _catalog_refresh._publish_connection(
                runtime,
                provider_id,
                prepared,
                source.observe(provider_id, external_connection=key),
                ensure_current,
            )
            ensure_current()
        # A concurrent Run may reject the login while catalog files are
        # publishing. Its newer auth evidence must not become ready again.
        return runtime.external_connection_status(provider_id, connection_id)
