"""Live provider subscription-usage probe.

This module fetches each logged-in provider's *own* current usage windows
(e.g. a 5h / weekly percentage used, with a reset time and plan) from the
provider's dedicated usage endpoint — no chat request needed. It is **live
provider state**, deliberately separate from ``core.statistics`` (which is a
read-only aggregation over persisted Sessions and never touches the network).

The probe lives inside the providers domain because it owns provider-domain
knowledge: endpoints, auth, and wire shapes. It follows the
``core.providers.task_client`` precedent — a non-chat provider HTTP client that
takes a narrow, locally-defined runtime protocol so it never imports
``core.runtime`` (import-cycle risk) and never caches raw OAuth access tokens."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from core.database import Database, DatabaseError, DatabaseUnavailableError
from core.providers._openai_constants import CODEX_EXTRA_HEADERS
from core.providers._usage_parsers import (
    _parse_copilot_usage,
    _parse_minimax_usage,
    _parse_ollama_balance,
    _parse_openai_usage,
    _parse_opencode_go_usage,
    _parse_openrouter_usage,
    clamp_percent,
)
from core.providers._usage_proof import UsageLoginProof
from core.providers._usage_types import (
    CLAUDE_AGENT_USAGE_CONNECTION,
    COPILOT_USAGE_CONNECTION,
    COPILOT_USAGE_URL,
    MINIMAX_USAGE_CONNECTION,
    MINIMAX_USAGE_PATH,
    OLLAMA_BALANCE_PATH,
    OLLAMA_USAGE_CONNECTION,
    OPENAI_USAGE_CONNECTION,
    OPENAI_USAGE_PATH,
    OPENCODE_GO_USAGE_CONNECTION,
    OPENCODE_GO_USAGE_PATH,
    OPENROUTER_CREDITS_PATH,
    OPENROUTER_KEY_PATH,
    OPENROUTER_USAGE_CONNECTION,
    ProviderUsageSnapshot,
    UsageCredits,
    UsageFetchError,
    UsageProbeRuntime,
    UsageReport,
    UsageResponse,
    UsageTransport,
    UsageWindow,
    _SupportedConnection,
)
from core.providers.account_catalogs import credential_fingerprint
from core.providers.accounts import Account
from core.providers.credentials import PROVIDER_ACCESS_WORKERS
from core.providers.errors import ProviderAuthError
from core.providers.http import classify_http_status, transport_error_cause
from core.providers.openai_subscription_auth import (
    CHATGPT_ACCOUNT_ID_EXTRA_KEY,
    extract_chatgpt_account_id,
)
from core.providers.token_getter import (
    COPILOT_EDITOR_VERSION,
    COPILOT_INTEGRATION_ID,
    GITHUB_OAUTH_TOKEN_EXTRA_KEY,
    OAuthRequestRecovery,
)
from core.providers.usage_history import (
    ProviderUsageHistoryStore,
    UsageHistoryClearResult,
    UsageHistoryError,
    UsageHistoryReport,
    UsageHistorySample,
)
from core.secrets import SecretStore
from core.utils.errors import ConfigError
from core.utils.http_status import (
    MAX_HTTP_COOLDOWN_SECONDS,
    parse_rate_limit_retry_after,
    parse_retry_after,
)
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp
from core.utils.tls import shared_ssl_context
from core.utils.workers import BoundedWorkerPool, cancel_and_wait, settle_before_cancelling

__all__ = [
    "CLAUDE_AGENT_USAGE_CONNECTION",
    "COPILOT_USAGE_CONNECTION",
    "COPILOT_USAGE_URL",
    "DEFAULT_USAGE_CACHE_TTL_SECONDS",
    "DEFAULT_USAGE_ERROR_CACHE_TTL_SECONDS",
    "DEFAULT_USAGE_HISTORY_INTERVAL_SECONDS",
    "DEFAULT_USAGE_TIMEOUT_SECONDS",
    "HttpxUsageTransport",
    "MINIMAX_USAGE_CONNECTION",
    "MINIMAX_USAGE_PATH",
    "OLLAMA_BALANCE_PATH",
    "OLLAMA_USAGE_CONNECTION",
    "OPENAI_USAGE_CONNECTION",
    "OPENAI_USAGE_PATH",
    "OPENCODE_GO_USAGE_CONNECTION",
    "OPENCODE_GO_USAGE_PATH",
    "OPENROUTER_CREDITS_PATH",
    "OPENROUTER_KEY_PATH",
    "OPENROUTER_USAGE_CONNECTION",
    "ProviderUsageService",
    "ProviderUsageSnapshot",
    "UsageCredits",
    "UsageFetchError",
    "UsageProbeRuntime",
    "UsageReport",
    "UsageResponse",
    "UsageTransport",
    "UsageWindow",
    "clamp_percent",
]

_LOGGER = get_logger("providers.usage")
_HISTORY_OPEN_WORKERS = BoundedWorkerPool(name="provider-usage-open", max_workers=1)

DEFAULT_USAGE_TIMEOUT_SECONDS = 8.0

DEFAULT_USAGE_CACHE_TTL_SECONDS = 10.0

DEFAULT_USAGE_ERROR_CACHE_TTL_SECONDS = 60.0

DEFAULT_USAGE_HISTORY_INTERVAL_SECONDS = 60 * 60

# Provider-imposed polling floors for successful snapshots. Ollama allows ten
# usage requests per minute per user across all keys and devices and asks for
# one per minute.
_MIN_CACHE_TTL_SECONDS: dict[str, float] = {OLLAMA_USAGE_CONNECTION: 60.0}


class HttpxUsageTransport:
    """Default :class:`UsageTransport` backed by a per-request ``httpx`` client."""

    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: float,
        params: Mapping[str, str] | None = None,
    ) -> UsageResponse:
        """Issue one GET, mapping transport failures to a clean fetch error."""

        async with httpx.AsyncClient(timeout=timeout, verify=shared_ssl_context()) as client:
            try:
                return await client.get(
                    url,
                    headers=dict(headers),
                    params=dict(params) if params else None,
                )
            except httpx.TransportError as exc:
                raise UsageFetchError("Network error") from transport_error_cause(exc)


_SUPPORTED_CONNECTIONS: tuple[_SupportedConnection, ...] = (
    _SupportedConnection("claude-agent", "subscription"),
    _SupportedConnection("openai", "subscription"),
    _SupportedConnection("github-copilot", "oauth"),
    _SupportedConnection("ollama-cloud", "api-key"),
    _SupportedConnection("minimax", "api-key"),
    _SupportedConnection("openrouter", "api-key"),
    _SupportedConnection("opencode-go", "api-key"),
)


@dataclass(frozen=True)
class _Measurement:
    """Keep the login that actually supplied a cached result out of the public snapshot."""

    snapshot: ProviderUsageSnapshot
    login: str | None = field(default=None, repr=False)
    retry_after: float = 0


_Fetcher = Callable[[_SupportedConnection], Awaitable[_Measurement]]


class ProviderUsageService:
    """Fetch normalized live usage windows for logged-in provider connections."""

    def __init__(
        self,
        runtime: UsageProbeRuntime,
        *,
        transport: UsageTransport | None = None,
        history_store: ProviderUsageHistoryStore | None = None,
        data_root: str | Path | None = None,
        secret_store: SecretStore | None = None,
        require_history: bool = True,
        timeout: float = DEFAULT_USAGE_TIMEOUT_SECONDS,
        cache_ttl: float = DEFAULT_USAGE_CACHE_TTL_SECONDS,
        error_cache_ttl: float = DEFAULT_USAGE_ERROR_CACHE_TTL_SECONDS,
        history_interval: float = DEFAULT_USAGE_HISTORY_INTERVAL_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        claude_usage: Callable[[], tuple[datetime | None, tuple[UsageWindow, ...]]] | None = None,
    ) -> None:
        self._runtime = runtime
        self._transport = transport or HttpxUsageTransport()
        # A store opened here from ``data_root`` is owned and closed by this
        # service; an injected store stays with its caller.
        self._history_root = data_root if history_store is None else None
        self._history = history_store
        self._proof = (
            UsageLoginProof(data_root, secret_store)
            if data_root is not None and secret_store is not None
            else None
        )
        self._history_write = asyncio.Lock()
        self._history_closed = False
        self._history_lock = threading.Lock()
        self._history_open_failures = LoggedConditions()
        if self._history_root is not None:
            try:
                self._open_owned_history()
            except DatabaseError:
                if require_history:
                    raise
        self._timeout = timeout
        self._cache_ttl = cache_ttl
        self._error_cache_ttl = error_cache_ttl
        self._history_interval = history_interval
        self._monotonic = monotonic
        self._clock = clock
        self._claude_usage = claude_usage
        self._cache: dict[str, tuple[float, float, _Measurement]] = {}
        self._key_retry_at: dict[str, float] = {}
        self._observations: dict[tuple[str, str], dict[str, Any]] = {}
        self._observation_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._fetch_locks: dict[str, asyncio.Lock] = {}
        self._credential_versions: dict[str, object] = {}
        self._history_task: asyncio.Task[None] | None = None
        self._history_started = False
        # Only connections with a registered fetcher are queried.
        self._fetchers: dict[str, _Fetcher] = {
            CLAUDE_AGENT_USAGE_CONNECTION: self._fetch_claude_agent,
            OPENAI_USAGE_CONNECTION: self._fetch_openai,
            COPILOT_USAGE_CONNECTION: self._fetch_copilot,
            OLLAMA_USAGE_CONNECTION: self._fetch_ollama,
            MINIMAX_USAGE_CONNECTION: self._fetch_minimax,
            OPENROUTER_USAGE_CONNECTION: self._fetch_openrouter,
            OPENCODE_GO_USAGE_CONNECTION: self._fetch_opencode_go,
        }

    def start(self) -> None:
        """Start the automatic history sampler on the current event loop."""

        if self._history_started or self._history_closed:
            return
        if self._history is None and self._history_root is None:
            return
        self._history_started = True
        self._history_task = asyncio.create_task(
            self._history_loop(),
            name="provider-usage-history",
        )

    def stop(self) -> None:
        """Cancel automatic sampling without awaiting task completion."""

        self._history_started = False
        task = self._history_task
        self._history_task = None
        if task is not None:
            task.cancel()

    def close(self) -> None:
        """Cancel automatic sampling and close an owned history database."""

        self.stop()
        self._close_history()

    async def astop(self) -> None:
        """Cancel and await the automatic sampler; the history database stays open."""

        task = self._history_task
        self.stop()
        if task is not None:
            await cancel_and_wait(task)

    async def aclose(self) -> None:
        """Cancel and await the automatic sampler, then close an owned history database."""

        try:
            await self.astop()
        finally:
            if self._history is None and self._history_root is not None:
                # A history RPC may still be reopening the file on this worker.
                await settle_before_cancelling(_HISTORY_OPEN_WORKERS.run(self._close_history))
            else:
                self._close_history()

    @property
    def history_database(self) -> Database | None:
        """The Provider usage database handle, for data snapshots and status."""

        return self._history.database if self._history is not None else None

    def _close_history(self) -> None:
        with self._history_lock:
            self._history_closed = True
            if self._history_root is not None and self._history is not None:
                self._history.close()

    def _open_owned_history(self) -> ProviderUsageHistoryStore:
        with self._history_lock:
            if self._history_closed:
                raise DatabaseUnavailableError("Provider usage history is closed")
            if self._history is None:
                assert self._history_root is not None
                try:
                    self._history = ProviderUsageHistoryStore.open(self._history_root)
                except (DatabaseError, OSError) as exc:
                    if self._history_open_failures.started("open", str(exc)):
                        _LOGGER.warning("Provider usage history is unavailable: %s", exc)
                    if isinstance(exc, DatabaseError):
                        raise
                    raise DatabaseUnavailableError(
                        f"Provider usage history is unavailable: {exc}"
                    ) from exc
                if self._history_open_failures.ended("open"):
                    _LOGGER.info("Provider usage history became available")
            return self._history

    async def _history_store(self) -> ProviderUsageHistoryStore | None:
        if self._history is None and self._history_root is not None:
            return await _HISTORY_OPEN_WORKERS.run(self._open_owned_history)
        return self._history

    def observations(self) -> list[dict[str, Any]]:
        """Last known limits per Connection and Account. Reading never starts a probe."""
        return deepcopy(
            [snapshot for snapshot in self._observations.values() if _has_limits(snapshot)]
        )

    def account_credentials_changed(
        self, provider_id: str, local_connection_id: str, account_id: str
    ) -> None:
        """Retire the old login's reads, cached report and passive observation together."""
        target = _SupportedConnection(provider_id, local_connection_id, account_id)
        if target.connection_id not in self._fetchers:
            return
        self._credential_versions[target.target_id] = object()
        self._cache.pop(target.target_id, None)
        self._key_retry_at.pop(target.target_id, None)
        self._fetch_locks.pop(target.target_id, None)
        # An empty observation also prevents a startup history read that was
        # already underway from restoring the previous credential's measurement.
        self._remember(
            ProviderUsageSnapshot(
                target.connection_id, account_id, self._display_name(target)
            ).to_dict(),
            format_canonical_timestamp(self._now()),
        )

    def subscribe_observations(
        self, listener: Callable[[dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Notify passive consumers of a new measurement, including an emptied window set."""
        self._observation_listeners.append(listener)
        return lambda: self._observation_listeners.remove(listener)

    def _remember(self, snapshot: dict[str, Any], observed_at: str) -> None:
        if snapshot["error"]:
            return  # A failed probe supplies no new measurement.
        key = (snapshot["connection"], snapshot["account"])
        observation = {**snapshot, "observed_at": observed_at}
        previous = self._observations.get(key)
        if observation == previous:
            return
        # Even an empty live measurement supersedes an older stored sample.
        self._observations[key] = observation
        if not _has_limits(observation) and (previous is None or not _has_limits(previous)):
            return
        for listener in tuple(self._observation_listeners):
            try:
                listener(deepcopy(observation))
            except Exception as error:
                _LOGGER.error(
                    "Provider Usage observation listener failed (connection=%s error=%s)",
                    snapshot["connection"],
                    type(error).__name__,
                )

    async def report(self, connections: list[str] | None = None) -> UsageReport:
        """Report every usable Account, optionally filtered by Connection or exact Account.

        Fetchers run concurrently; a single fetcher failure (timeout, HTTP
        error, or shape mismatch) becomes that snapshot's ``error`` and never
        breaks its siblings (fail-open). Accounts with no windows, known
        balance, enabled credits or error are dropped from the report.
        """

        report, _ = await self._collect(connections)
        return report

    async def _collect(self, connections: list[str] | None) -> tuple[UsageReport, dict[str, str]]:
        requested = set(connections) if connections is not None else None
        versions = self._credential_versions.copy()
        targets = await PROVIDER_ACCESS_WORKERS.run(self._select_targets, requested)
        measurements = await asyncio.gather(
            *(self._snapshot_for(target, versions.get(target.target_id)) for target in targets)
        )
        # A credential can change while a slower sibling is still in flight.
        meaningful = []
        logins = {}
        for target, measurement in zip(targets, measurements, strict=True):
            if (
                measurement is None
                or versions.get(target.target_id)
                is not self._credential_versions.get(target.target_id)
                or not _is_meaningful(measurement.snapshot)
            ):
                continue
            snapshot = measurement.snapshot
            meaningful.append(replace(snapshot, windows=list(snapshot.windows)))
            if measurement.login:
                logins[target.target_id] = measurement.login
        return UsageReport(generated_at=self._now_iso(), providers=meaningful), logins

    async def history_report(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> UsageHistoryReport:
        """Return durable automatic samples, never the 10-second live polls."""

        history = await self._history_store()
        if history is None:
            return UsageHistoryReport(generated_at=self._now_iso())
        samples = await history.samples(since=since, until=until)
        return UsageHistoryReport(generated_at=self._now_iso(), samples=samples)

    async def clear_history(self) -> UsageHistoryClearResult:
        """Explicitly delete all durable automatic usage samples."""

        history = await self._history_store()
        if history is None:
            return UsageHistoryClearResult(deleted_samples=0)
        async with self._history_write:
            result = await history.clear()
            if self._proof is not None:
                await settle_before_cancelling(PROVIDER_ACCESS_WORKERS.run(self._proof.clear))
            return result

    async def collect_history_sample(self) -> bool:
        """Fetch/coalesce live state and persist at most one automatic sample."""

        try:
            history = await self._history_store()
        except DatabaseError:
            # Reopening already reported the unavailable history.
            return False
        if history is None:
            return False
        try:
            report, logins = await self._collect(None)
            providers = [snapshot.to_dict() for snapshot in report.providers]
            async with self._history_write:
                stored = await history.append(report.generated_at, providers)
                if stored and self._proof is not None:
                    await settle_before_cancelling(
                        PROVIDER_ACCESS_WORKERS.run(
                            self._proof.replace, report.generated_at, providers, logins
                        )
                    )
                return stored
        except (UsageHistoryError, DatabaseError) as exc:
            _LOGGER.warning("Provider usage history sample could not be stored: %s", exc)
            return False

    async def _history_loop(self) -> None:
        try:
            delay = await self._initial_history_delay()
            if delay > 0:
                await asyncio.sleep(delay)
            while self._history_started:
                try:
                    await self.collect_history_sample()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — each background sample fails soft
                    _LOGGER.error(
                        "Provider usage history sample failed unexpectedly; "
                        "retrying at the next interval: %s",
                        exc,
                        exc_info=True,
                    )
                if self._history_started:
                    await asyncio.sleep(self._history_interval)
        finally:
            if self._history_task is asyncio.current_task():
                self._history_started = False
                self._history_task = None

    async def _initial_history_delay(self) -> float:
        if self._history is None:
            return self._history_interval
        try:
            latest = await self._history.latest_sampled_at()
        except DatabaseError as exc:
            _LOGGER.warning("Provider usage history freshness could not be read: %s", exc)
            return 0.0
        except Exception as exc:  # noqa: BLE001 — background sampling must fail soft
            _LOGGER.error(
                "Provider usage history freshness check failed unexpectedly; "
                "sampling immediately: %s",
                exc,
                exc_info=True,
            )
            return 0.0
        if latest is None:
            return 0.0
        if self._proof is not None:
            try:
                async with self._history_write:
                    samples = await self._history.samples(since=latest, until=latest)
                    if samples:
                        sample = samples[-1]
                        eligible = await PROVIDER_ACCESS_WORKERS.run(self._verified_logins, sample)
                        for snapshot in sample.providers:
                            # A live result or a credential change during startup always wins.
                            key = (snapshot["connection"], snapshot["account"])
                            if key in eligible and key not in self._observations:
                                self._remember(snapshot, sample.sampled_at)
            except Exception as exc:  # noqa: BLE001 - restoration must never trigger earlier probes
                _LOGGER.warning("Provider usage restoration unavailable (%s)", type(exc).__name__)
        elapsed = (self._now() - latest).total_seconds()
        return max(0.0, self._history_interval - max(0.0, elapsed))

    def _verified_logins(self, sample: UsageHistorySample) -> set[tuple[str, str]]:
        assert self._proof is not None
        logins = self._proof.read(sample)
        if not logins:
            return set()
        return {
            (target.connection_id, target.account_id)
            for target in self._select_targets(set(logins))
            if logins.get(target.target_id) and self._login(target) == logins[target.target_id]
        }

    def _login(
        self,
        target: _SupportedConnection,
        used_token: str | None = None,
        used_chatgpt_account_id: str | None = None,
    ) -> str | None:
        try:
            if target.connection_id == CLAUDE_AGENT_USAGE_CONNECTION:
                return None
            if target.connection_id == COPILOT_USAGE_CONNECTION:
                extra = self._runtime.get_connection_token_extra(target.ref)
                token = extra.get(GITHUB_OAUTH_TOKEN_EXTRA_KEY)
                return credential_fingerprint(token) if token else None
            account = Account(target.provider_id, target.local_connection_id, target.account_id)
            return self._runtime.provider_credentials.account_usage_fingerprint(
                account, used_token=used_token, used_chatgpt_account_id=used_chatgpt_account_id
            )
        except ConfigError, KeyError:
            return None

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=UTC)
        return now.astimezone(UTC)

    def _now_iso(self) -> str:
        return self._now().isoformat()

    def _select_targets(self, requested: set[str] | None) -> list[_SupportedConnection]:
        targets: list[_SupportedConnection] = []
        credentials = self._runtime.provider_credentials
        for supported in _SUPPORTED_CONNECTIONS:
            if supported.connection_id not in self._fetchers:
                continue
            include_all = requested is None or supported.connection_id in requested
            if (
                requested is not None
                and not include_all
                and not any(item.startswith(f"{supported.connection_id}:") for item in requested)
            ):
                continue
            try:
                if not credentials.is_usable(supported.provider_id, supported.connection_id):
                    continue
                accounts = credentials.list_accounts(
                    supported.provider_id, supported.local_connection_id
                )
            except KeyError, ConfigError:
                continue
            for account in accounts:
                if account.usable:
                    target = replace(supported, account_id=account.id)
                    if include_all or (requested is not None and target.target_id in requested):
                        targets.append(target)
        return targets

    async def _snapshot_for(
        self, connection: _SupportedConnection, version: object | None
    ) -> _Measurement | None:
        if version is not self._credential_versions.get(connection.target_id):
            return None
        if connection.connection_id == CLAUDE_AGENT_USAGE_CONNECTION:
            # This source is already in memory and changes only when native
            # streams report new facts. A polling TTL would hide fresh events.
            return await self._run_fetcher(connection)
        cached = self._cached_snapshot(connection.target_id)
        if cached is not None:
            return cached

        lock = self._fetch_locks.setdefault(connection.target_id, asyncio.Lock())
        async with lock:
            if version is not self._credential_versions.get(connection.target_id):
                return None
            cached = self._cached_snapshot(connection.target_id)
            if cached is not None:
                return cached
            measurement = await self._run_fetcher(connection)
            if version is not self._credential_versions.get(connection.target_id):
                return None
            self._store_cache(connection, measurement)
            self._remember(measurement.snapshot.to_dict(), format_canonical_timestamp(self._now()))
            return measurement

    async def _run_fetcher(self, connection: _SupportedConnection) -> _Measurement:
        fetcher = self._fetchers[connection.connection_id]
        try:
            # OpenRouter splits this deadline between a required and an optional probe.
            if connection.connection_id == OPENROUTER_USAGE_CONNECTION:
                return await fetcher(connection)
            return await asyncio.wait_for(fetcher(connection), timeout=self._timeout)
        except TimeoutError:
            return self._error_snapshot(connection, "Timeout")
        except UsageFetchError as exc:
            if not exc.retry_after:
                return self._error_snapshot(connection, str(exc))
            delay = max(self._error_cache_ttl, exc.retry_after)
            resume = self._now() + timedelta(seconds=delay)
            message = f"{exc}. Next check no earlier than {resume:%Y-%m-%d %H:%M:%S UTC}."
            return replace(self._error_snapshot(connection, message), retry_after=delay)
        except Exception as exc:  # noqa: BLE001 — fail-open: one fetcher must not break siblings
            # Resolver errors can contain Account names and credential keys.
            _LOGGER.warning(
                "Usage fetch failed for connection %s: %s",
                connection.connection_id,
                type(exc).__name__,
            )
            return self._error_snapshot(connection, "Unavailable")

    def _error_snapshot(self, connection: _SupportedConnection, message: str) -> _Measurement:
        return _Measurement(
            ProviderUsageSnapshot(
                connection=connection.connection_id,
                account=connection.account_id,
                display_name=self._display_name(connection),
                error=message,
            )
        )

    def _display_name(self, connection: _SupportedConnection) -> str:
        try:
            name = self._runtime.providers.get(connection.provider_id).name
        except KeyError, AttributeError:
            return connection.provider_id
        return name if isinstance(name, str) and name else connection.provider_id

    def _cached_snapshot(self, target_id: str) -> _Measurement | None:
        entry = self._cache.get(target_id)
        if entry is None:
            return None
        stored_at, ttl, snapshot = entry
        if self._monotonic() - stored_at >= ttl:
            return None
        return snapshot

    def _store_cache(self, connection: _SupportedConnection, measurement: _Measurement) -> None:
        if measurement.snapshot.error:
            ttl = max(self._error_cache_ttl, measurement.retry_after)
        else:
            ttl = max(self._cache_ttl, _MIN_CACHE_TTL_SECONDS.get(connection.connection_id, 0.0))
        self._cache[connection.target_id] = (self._monotonic(), ttl, measurement)

    # ------------------------------------------------------------------
    # Per-provider fetchers
    # ------------------------------------------------------------------

    async def _fetch_claude_agent(self, connection: _SupportedConnection) -> _Measurement:
        observed_at, windows = self._claude_usage() if self._claude_usage else (None, ())
        snapshot = ProviderUsageSnapshot(
            connection=connection.connection_id,
            account=connection.account_id,
            display_name=self._display_name(connection),
            windows=list(windows),
        )
        self._remember(snapshot.to_dict(), format_canonical_timestamp(observed_at or self._now()))
        return _Measurement(snapshot)

    async def _fetch_openai(self, connection: _SupportedConnection) -> _Measurement:
        provider = self._runtime.providers.get(connection.provider_id)
        connection_config = provider.get_connection(connection.local_connection_id)
        base_url = connection_config.base_url or provider.base_url

        token_getter = await PROVIDER_ACCESS_WORKERS.run(
            self._runtime.get_connection_token_getter, connection.ref
        )

        login: str | None = None

        async def headers() -> dict[str, str]:
            nonlocal login
            token = await token_getter()
            account_id = extract_chatgpt_account_id(token)
            if not account_id:
                extra = await PROVIDER_ACCESS_WORKERS.run(
                    self._runtime.get_connection_token_extra, connection.ref
                )
                account_id = extra.get(CHATGPT_ACCOUNT_ID_EXTRA_KEY) or None
            if not account_id:
                raise UsageFetchError("Reconnect required")
            if self._proof is not None:
                # Recovery can replace the token and Account before the retry.
                login = await PROVIDER_ACCESS_WORKERS.run(
                    self._login, connection, token, account_id
                )
            return {
                connection_config.auth.header: f"{connection_config.auth.prefix}{token}",
                "chatgpt-account-id": account_id,
                **CODEX_EXTRA_HEADERS,
            }

        body = await self._get_json(
            _join_url(base_url, OPENAI_USAGE_PATH),
            headers,
            auth_recovery=OAuthRequestRecovery(token_getter, connection_config.auth),
        )
        snapshot = _parse_openai_usage(
            connection.connection_id,
            self._display_name(connection),
            body,
            account=connection.account_id,
        )
        return _Measurement(snapshot, login)

    async def _fetch_copilot(self, connection: _SupportedConnection) -> _Measurement:
        # The Copilot usage endpoint authenticates with the GitHub OAuth token
        # (token-store ``extra``) under GitHub's ``token`` scheme — NOT the
        # exchanged Copilot bearer.
        extra = await PROVIDER_ACCESS_WORKERS.run(
            self._runtime.get_connection_token_extra, connection.ref
        )
        github_oauth_token = extra.get(GITHUB_OAUTH_TOKEN_EXTRA_KEY)
        if not github_oauth_token:
            raise UsageFetchError("Reconnect required")

        headers = {
            "Authorization": f"token {github_oauth_token}",
            "Accept": "application/json",
            "Copilot-Integration-Id": COPILOT_INTEGRATION_ID,
            "Editor-Version": COPILOT_EDITOR_VERSION,
        }
        body = await self._get_json(COPILOT_USAGE_URL, headers)
        snapshot = _parse_copilot_usage(
            connection.connection_id,
            self._display_name(connection),
            body,
            account=connection.account_id,
        )
        return _Measurement(snapshot, credential_fingerprint(github_oauth_token))

    async def _fetch_minimax(self, connection: _SupportedConnection) -> _Measurement:
        provider = self._runtime.providers.get(connection.provider_id)
        connection_config = provider.get_connection(connection.local_connection_id)
        base_url = connection_config.base_url or provider.base_url

        token_getter = await PROVIDER_ACCESS_WORKERS.run(
            self._runtime.get_connection_token_getter, connection.ref
        )
        token = await token_getter()
        headers = {connection_config.auth.header: f"{connection_config.auth.prefix}{token}"}
        body = await self._get_json(_join_url(base_url, MINIMAX_USAGE_PATH), headers)
        snapshot = _parse_minimax_usage(
            connection.connection_id,
            self._display_name(connection),
            body,
            account=connection.account_id,
        )
        return _Measurement(snapshot, credential_fingerprint(token))

    async def _fetch_ollama(self, connection: _SupportedConnection) -> _Measurement:
        provider = self._runtime.providers.get(connection.provider_id)
        connection_config = provider.get_connection(connection.local_connection_id)
        base_url = connection_config.base_url or provider.base_url

        token_getter = await PROVIDER_ACCESS_WORKERS.run(
            self._runtime.get_connection_token_getter, connection.ref
        )
        token = await token_getter()
        headers = {
            connection_config.auth.header: f"{connection_config.auth.prefix}{token}",
            "Accept": "application/json",
        }
        # The endpoint refuses any query parameter.
        body = await self._get_json(_join_url(base_url, OLLAMA_BALANCE_PATH), headers)
        snapshot = _parse_ollama_balance(
            connection.connection_id,
            self._display_name(connection),
            body,
            account=connection.account_id,
        )
        return _Measurement(snapshot, credential_fingerprint(token))

    async def _fetch_opencode_go(self, connection: _SupportedConnection) -> _Measurement:
        provider = self._runtime.providers.get(connection.provider_id)
        connection_config = provider.get_connection(connection.local_connection_id)
        base_url = connection_config.base_url or provider.base_url

        token_getter = await PROVIDER_ACCESS_WORKERS.run(
            self._runtime.get_connection_token_getter, connection.ref
        )
        token = await token_getter()
        headers = {
            **(provider.extra_headers or {}),
            connection_config.auth.header: f"{connection_config.auth.prefix}{token}",
            "Accept": "application/json",
        }
        body = await self._get_json(_join_url(base_url, OPENCODE_GO_USAGE_PATH), headers)
        snapshot = _parse_opencode_go_usage(
            connection.connection_id,
            self._display_name(connection),
            body,
            account=connection.account_id,
        )
        return _Measurement(snapshot, credential_fingerprint(token))

    async def _fetch_openrouter(self, connection: _SupportedConnection) -> _Measurement:
        target = connection.target_id
        version = self._credential_versions.get(target)
        provider = self._runtime.providers.get(connection.provider_id)
        connection_config = provider.get_connection(connection.local_connection_id)
        base_url = connection_config.base_url or provider.base_url

        deadline = asyncio.get_running_loop().time() + self._timeout
        async with asyncio.timeout_at(deadline):
            token_getter = await PROVIDER_ACCESS_WORKERS.run(
                self._runtime.get_connection_token_getter, connection.ref
            )
            token = await token_getter()
            headers = {
                **(provider.extra_headers or {}),
                connection_config.auth.header: f"{connection_config.auth.prefix}{token}",
            }
            credits_body = await self._get_json(
                _join_url(base_url, OPENROUTER_CREDITS_PATH), headers
            )
        # The key spending-cap endpoint is supplementary: when it fails, degrade
        # to a credits-only snapshot instead of failing the whole fetch.
        key_body: Any = None
        if self._monotonic() >= self._key_retry_at.get(target, 0):
            try:
                async with asyncio.timeout_at(deadline):
                    key_body = await self._get_json(
                        _join_url(base_url, OPENROUTER_KEY_PATH), headers
                    )
            except OSError, httpx.TransportError:
                # The optional probe may time out or a custom transport may
                # surface a network failure without wrapping it in UsageFetchError.
                pass
            except UsageFetchError as exc:
                if exc.retry_after and version is self._credential_versions.get(target):
                    self._key_retry_at[target] = self._monotonic() + exc.retry_after
        snapshot = _parse_openrouter_usage(
            connection.connection_id,
            self._display_name(connection),
            credits_body,
            key_body,
            account=connection.account_id,
        )
        return _Measurement(snapshot, credential_fingerprint(token))

    async def _get_json(
        self,
        url: str,
        headers: Mapping[str, str] | Callable[[], Awaitable[dict[str, str]]],
        *,
        auth_recovery: OAuthRequestRecovery | None = None,
    ) -> Any:
        async def request() -> Any:
            request_headers = await headers() if callable(headers) else headers
            try:
                response = await self._transport.get(
                    url, headers=request_headers, timeout=self._timeout
                )
            except httpx.DecodingError as exc:
                raise UsageFetchError("Invalid response") from exc
            if auth_recovery is not None:
                auth_recovery.record_response(
                    response.status_code,
                    request_headers,
                    response.text if response.status_code >= 400 else "",
                )
                if response.status_code == 401:
                    classify_http_status(401, idempotent=True)
            if not 200 <= response.status_code < 300:
                parse_wait = (
                    parse_rate_limit_retry_after
                    if response.status_code == 429
                    else parse_retry_after
                )
                wait = parse_wait(response.headers, now=self._now())
                raise UsageFetchError(
                    f"HTTP {response.status_code}",
                    retry_after=min(wait or 0, MAX_HTTP_COOLDOWN_SECONDS),
                )
            try:
                return response.json()
            except (ValueError, RecursionError) as exc:
                raise UsageFetchError("Invalid response") from exc

        if auth_recovery is None:
            return await request()
        try:
            return await auth_recovery.run(request)
        except ProviderAuthError as exc:
            if getattr(exc, "status_code", None) == 401:
                raise UsageFetchError("HTTP 401") from exc
            raise UsageFetchError("Reconnect required") from exc


def _is_meaningful(snapshot: ProviderUsageSnapshot) -> bool:
    credits_meaningful = snapshot.credits is not None and (
        snapshot.credits.enabled or snapshot.credits.balance is not None
    )
    return bool(snapshot.windows) or credits_meaningful or bool(snapshot.error)


def _has_limits(observation: dict[str, Any]) -> bool:
    credits = observation["credits"] or {}
    return bool(
        observation["windows"] or credits.get("enabled") or credits.get("balance") is not None
    )


def _join_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"
