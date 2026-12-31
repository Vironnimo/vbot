"""Native Claude catalog enrollment, publication and Runtime transport lifetime."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from core.providers import _catalog_refresh, _catalog_sweeps
from core.providers.accounts import ConnectionRef
from core.runtime import Runtime
from core.sessions import SessionAddress
from core.utils.config import Config
from core.utils.errors import ConfigError

PROVIDER = "claude-agent"
CONNECTION = "claude-agent:subscription"
READY = {
    "connected": True,
    "status": "ready",
    "subscription": True,
    "models": [
        {
            "value": "opus",
            "displayName": "Subscription Opus",
            "supportedEffortLevels": ["low", "high"],
            "supportsThinkingOff": False,
            "contextWindow": 1_000_000,
        },
    ],
}
LOGIN_COMMAND = "claude auth login"
LOCAL_LOGIN = {
    "status": "logged_in",
    "subscription_source": True,
    "login_command": LOGIN_COMMAND,
}


class _NativeSessions:
    """The native process dependency; no Claude installation or network is used."""

    def __init__(self) -> None:
        self.result: dict[str, Any] = copy.deepcopy(READY)
        self.login = dict(LOCAL_LOGIN)
        self.login_checks = 0
        self.probes = 0
        self.lightweight_probes = 0
        self.usage_probes = 0
        self.usage: dict[str, Any] | None = None
        self.closed_sessions: list[set[SessionAddress]] = []
        self.closed = 0
        self.aborted = 0
        self.bindings: dict[str, Any] = {}

    async def probe(self, *, check_context: bool = True) -> dict[str, Any]:
        self.probes += 1
        if not check_context:
            self.lightweight_probes += 1
        return copy.deepcopy(self.result)

    async def probe_login(self) -> dict[str, Any]:
        self.login_checks += 1
        return dict(self.login)

    async def probe_usage(self) -> None:
        self.usage_probes += 1
        if self.usage is not None:
            self.bindings["usage_observer"]()(self.usage)

    async def close_sessions(self, sessions: set[SessionAddress]) -> None:
        self.closed_sessions.append(sessions)

    async def aclose(self) -> None:
        self.closed += 1

    def abort(self) -> None:
        self.aborted += 1


@pytest_asyncio.fixture
async def native_runtime(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Runtime, list[_NativeSessions]]]:
    registries: list[_NativeSessions] = []

    def sessions(**_kwargs: Any) -> _NativeSessions:
        registry = _NativeSessions()
        registry.bindings = _kwargs
        registries.append(registry)
        return registry

    monkeypatch.setattr("core.providers.runtime.ClaudeAgentSessions", sessions)
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        yield runtime, registries
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_native_catalog_requires_opt_in_then_publishes_only_to_the_instance(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
) -> None:
    runtime, registries = native_runtime
    native = registries[0]
    registry = runtime.models
    notifications: list[bool] = []
    runtime.add_model_catalog_changed_callback(lambda: notifications.append(True))
    other_catalog = registry.list_for_provider("openai")
    system_catalog = runtime.storage.resources_dir / "models" / f"{PROVIDER}.json"
    assert not system_catalog.exists()
    assert runtime.provider_credentials.is_connection_added(PROVIDER, CONNECTION) is False
    assert await runtime.refresh_external_connection(PROVIDER, CONNECTION) == {
        "connected": False,
        "status": "disabled",
    }
    assert native.probes == 0
    assert native.login_checks == 0

    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    native.result = {"connected": False, "status": "missing", "message": "Synthetic missing CLI"}
    assert (await runtime.refresh_external_connection(PROVIDER, CONNECTION))["status"] == "missing"
    assert registry.list_for_provider(PROVIDER) == []
    assert notifications == []
    before = native.probes
    await runtime.maybe_refresh_local_catalogs(force=True)
    assert native.probes == before
    assert runtime.connection_reachability(CONNECTION) is False

    native.result = copy.deepcopy(READY)
    status = await runtime.refresh_external_connection(PROVIDER, CONNECTION)

    assert status == {
        "connected": True,
        "status": "ready",
        "subscription": True,
        "login_command": LOGIN_COMMAND,
    }
    assert runtime.connection_reachability(CONNECTION) is True
    assert runtime.models is registry
    model = registry.get(PROVIDER, "opus")
    assert model.name == "Subscription Opus"
    assert model.context_window == 1_000_000
    assert model.connections == ("subscription",)
    assert model.capabilities.reasoning.levels == ("low", "high")
    assert registry.list_for_provider("openai") == other_catalog
    assert (runtime.storage.data_dir / "artifacts" / "models" / f"{PROVIDER}.json").is_file()
    assert not system_catalog.exists()

    assert notifications == [True]
    adapter = runtime.get_adapter(ConnectionRef(PROVIDER, CONNECTION))
    assert adapter.describe_reasoning_render("opus", "none").effort_level == "low"
    await adapter.aclose()
    with pytest.raises(ConfigError):
        runtime.get_adapter(ConnectionRef(PROVIDER, CONNECTION + ":work"))
    await runtime.refresh_external_connection(PROVIDER, CONNECTION)
    assert notifications == [True]

    before = native.probes
    with pytest.raises(ConfigError):
        await runtime.refresh_model_database(provider_id=PROVIDER, target="system")
    assert native.probes == before
    assert not system_catalog.exists()


@pytest.mark.asyncio
async def test_a_failed_native_login_check_keeps_the_last_published_catalog(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
) -> None:
    runtime, registries = native_runtime
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    await runtime.refresh_external_connection(PROVIDER, CONNECTION)
    catalog_path = runtime.storage.data_dir / "artifacts" / "models" / f"{PROVIDER}.json"
    before = catalog_path.read_bytes()
    previous = runtime.models.get(PROVIDER, "opus")

    registries[0].result = {
        "connected": False,
        "status": "logged_out",
        "subscription": False,
        "message": "Synthetic external login ended",
    }
    status = await runtime.refresh_external_connection(PROVIDER, CONNECTION)

    assert status["connected"] is False
    assert status["status"] == "logged_out"
    assert runtime.external_connection_status(PROVIDER, CONNECTION) == status
    assert catalog_path.read_bytes() == before
    assert runtime.models.get(PROVIDER, "opus") == previous


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli_source", "sdk_subscription"), [(None, True), (None, False), (False, False)]
)
async def test_every_native_login_is_ready_and_reports_its_billing_route(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    cli_source: bool | None,
    sdk_subscription: bool,
) -> None:
    runtime, registries = native_runtime
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    await runtime.refresh_external_connection(PROVIDER, CONNECTION)
    native = registries[0]
    native.login = {**LOCAL_LOGIN, "subscription_source": cli_source}
    native.result = {**native.result, "subscription": sdk_subscription}

    async def check() -> dict[str, Any]:
        return await runtime.refresh_external_connection(PROVIDER, CONNECTION, status_only=True)

    status = await check()
    assert native.probes == 2
    assert status["status"] == "ready" and status["connected"] is True
    assert status["subscription"] is sdk_subscription
    # An unchanged identified route needs no new process; an unknown one does.
    assert await check() == status
    assert native.probes == (3 if cli_source is None else 2)


@pytest.mark.asyncio
async def test_busy_native_discovery_preserves_readiness_catalog_and_reachability(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
) -> None:
    runtime, registries = native_runtime
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    await runtime.refresh_external_connection(PROVIDER, CONNECTION)
    catalog_path = runtime.storage.data_dir / "artifacts" / "models" / f"{PROVIDER}.json"
    before = catalog_path.read_bytes()
    registries[0].result = {
        "connected": False,
        "status": "busy",
        "message": "Synthetic busy",
        "subscription": False,
    }
    await runtime.refresh_external_connection(PROVIDER, CONNECTION)
    status = runtime.external_connection_status(PROVIDER, CONNECTION)
    assert status["status"] == "busy"
    assert status["connected"] is True
    assert status["subscription"] is True
    assert runtime.connection_reachability(CONNECTION) is True
    assert catalog_path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "busy_path",
    [None, "background", "manual", "enumeration", "unusable"],
    ids=["ready", "background-busy", "manual-busy", "unavailable-registry", "unusable"],
)
async def test_background_login_checks_are_separate_from_hourly_catalog_checks(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    monkeypatch: pytest.MonkeyPatch,
    busy_path: str | None,
) -> None:
    runtime, registries = native_runtime
    native = registries[0]
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    now = [1000.0]
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    wake: asyncio.Queue[None] = asyncio.Queue()

    async def controlled_sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await wake.get()

    monkeypatch.setattr(_catalog_refresh, "_external_now", lambda: now[0])
    monkeypatch.setattr(_catalog_sweeps, "_sleep", controlled_sleep)
    for _ in range(2):
        await runtime.maybe_refresh_local_catalogs(force=True)
    assert native.probes == 0

    ready = native.result
    busy_probes = int(busy_path in {"background", "manual"})
    if busy_probes:
        native.result = {"connected": False, "status": "busy", "message": "Synthetic busy"}
    if busy_path == "manual":
        with pytest.raises(ConfigError, match="Synthetic busy"):
            await runtime.refresh_model_database(provider_id=PROVIDER)
        assert native.probes == 1
        native.result = ready
    operations = runtime._provider_operations()
    if busy_path == "unusable":
        runtime.storage.set_provider_connection_enabled(CONNECTION, False)
    if busy_path == "enumeration":
        with monkeypatch.context() as retry:

            def unavailable() -> list[Any]:
                raise OSError("Catalog unavailable")

            retry.setattr(operations, "_auto_refresh_targets", unavailable)
            task = runtime.start_external_catalog_refresh()
            assert await sleeps.get() == _catalog_sweeps.EXTERNAL_CATALOG_RETRY_SECONDS
            assert native.probes == 0
        wake.put_nowait(None)
    task = runtime.start_external_catalog_refresh()
    assert task is not None
    if busy_path == "unusable":
        assert await sleeps.get() == _catalog_sweeps.EXTERNAL_CATALOG_RETRY_SECONDS
        assert native.probes == 0
        runtime.storage.set_provider_connection_enabled(CONNECTION, True)
        wake.put_nowait(None)
    if busy_path == "background":
        assert await sleeps.get() == 30
        assert native.probes == 1
        native.result = ready
        now[0] += 30
        wake.put_nowait(None)
    assert await sleeps.get() == 30
    assert native.probes == 1 + busy_probes
    assert runtime.start_external_catalog_refresh() is task
    now[0] += 30
    wake.put_nowait(None)
    assert await sleeps.get() == 30
    assert native.login_checks == 1 + busy_probes
    now[0] += 270
    wake.put_nowait(None)
    assert await sleeps.get() == 30
    assert native.login_checks == 2 + busy_probes
    assert native.probes == 1 + busy_probes
    now[0] += 3300
    wake.put_nowait(None)
    assert await sleeps.get() == 30
    assert native.probes == 2 + busy_probes
    await runtime.refresh_external_connection(PROVIDER, CONNECTION)
    assert native.probes == 3 + busy_probes
    before_logout = native.login_checks
    native.login = {"status": "logged_out"}
    signed_out = await runtime.refresh_external_connection(PROVIDER, CONNECTION, status_only=True)
    assert signed_out["status"] == "logged_out"
    native.login = dict(LOCAL_LOGIN)
    now[0] += 30
    wake.put_nowait(None)
    assert await sleeps.get() == 30
    assert native.login_checks == before_logout + 2
    assert native.probes == 4 + busy_probes
    assert runtime.external_connection_status(PROVIDER, CONNECTION)["status"] == "ready"
    await runtime.aclose()
    assert task.done()


@pytest.mark.asyncio
async def test_login_status_transitions_keep_the_catalog_and_invalidate_consumers(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
) -> None:
    runtime, registries = native_runtime
    native = registries[0]
    expired = "2000-02-01T12:00:00.000000Z"
    renewed = "3000-03-01T12:00:00.000000Z"
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    notifications: list[str] = []
    runtime.add_external_status_changed_callback(
        lambda: notifications.append(
            runtime.external_connection_status(PROVIDER, CONNECTION)["status"]
        )
    )

    async def check() -> dict[str, Any]:
        status = await runtime.refresh_external_connection(PROVIDER, CONNECTION, status_only=True)
        assert status == runtime.external_connection_status(PROVIDER, CONNECTION)
        return status

    native.login = {**LOCAL_LOGIN, "login_expires_at": expired}
    assert (await check())["login_expires_at"] == expired
    assert (await check())["status"] == "ready"
    assert native.probes == 1 and notifications == ["ready"]

    native.login = {"status": "check_failed"}
    assert (await check())["status"] == "check_failed"
    assert native.probes == 1

    native.login = {**LOCAL_LOGIN, "login_expires_at": expired}
    native.bindings["on_auth_error"](True)
    assert (await check())["status"] == "auth_rejected"
    assert native.probes == 1

    native.login = {"status": "logged_out"}
    status = await check()
    assert status["status"] == "expired"
    assert status["connected"] is False
    assert (await check())["login_expires_at"] == expired
    assert runtime.models.get(PROVIDER, "opus").name == "Subscription Opus"

    native.login = {**LOCAL_LOGIN, "login_expires_at": renewed}
    assert (await check())["login_expires_at"] == renewed
    assert (await check())["status"] == "ready"
    assert native.probes == 2
    native.login = {"status": "logged_out"}
    assert "login_expires_at" not in await check()
    assert notifications == [
        "ready",
        "check_failed",
        "auth_rejected",
        "expired",
        "ready",
        "logged_out",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["run", "timeout", "new_expiry", "deadline_removed"])
async def test_manual_check_after_rejection_leaves_confirmation_to_the_next_run(
    native_runtime: tuple[Runtime, list[_NativeSessions]], recovery: str
) -> None:
    runtime, registries = native_runtime
    native = registries[0]
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    if recovery in {"new_expiry", "deadline_removed"}:
        native.login["login_expires_at"] = "3000-02-01T12:00:00.000000Z"
    observations: list[tuple[str, bool | None]] = []

    def observe() -> None:
        status = runtime.external_connection_status(PROVIDER, CONNECTION)
        observations.append((status["status"], runtime.connection_reachability(CONNECTION)))

    runtime.add_external_status_changed_callback(observe)

    async def check(*, manual: bool = False) -> dict[str, Any]:
        return await runtime.refresh_external_connection(
            PROVIDER, CONNECTION, status_only=True, recheck_rejected=manual
        )

    assert (await check())["status"] == "ready"
    native.bindings["on_auth_error"](True)
    assert (await check())["status"] == "auth_rejected"
    assert native.probes == 1
    if recovery == "timeout":
        native.result = {"connected": False, "status": "unavailable"}
        assert (await check(manual=True))["status"] == "auth_rejected"
        assert native.lightweight_probes == 1
        return
    if recovery == "new_expiry":
        native.login["login_expires_at"] = "3000-03-01T12:00:00.000000Z"
        assert (await check())["status"] == "ready"
        assert native.probes == 2
        return

    if recovery == "deadline_removed":
        native.login.pop("login_expires_at")
    current = await check(manual=True)
    assert current["status"] == "login_unverified" and current["connected"]
    assert "login_expires_at" not in current
    assert (await check())["status"] == "login_unverified"
    assert native.probes == 2 and native.lightweight_probes == 1
    native.bindings["on_auth_success"](False)
    confirmed = runtime.external_connection_status(PROVIDER, CONNECTION)
    assert confirmed["status"] == "ready" and confirmed["subscription"] is False
    assert "login_expires_at" not in confirmed
    native.bindings["on_auth_error"](True)
    assert (await check())["status"] == "auth_rejected"
    assert observations == [
        ("ready", True),
        ("auth_rejected", False),
        ("login_unverified", True),
        ("ready", True),
        ("auth_rejected", False),
    ]


@pytest.mark.asyncio
async def test_native_initialization_does_not_hold_catalog_publication_admission(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, registries = native_runtime
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    entered, release = asyncio.Event(), asyncio.Event()
    probes = 0

    async def blocked_probe() -> dict[str, Any]:
        nonlocal probes
        probes += 1
        entered.set()
        await release.wait()
        return copy.deepcopy(READY)

    monkeypatch.setattr(registries[0], "probe", blocked_probe)
    refresh = asyncio.create_task(runtime.refresh_external_connection(PROVIDER, CONNECTION))
    manual: asyncio.Task[dict[str, Any]] | None = None
    try:
        await entered.wait()
        started = asyncio.Event()

        async def manual_refresh() -> dict[str, Any]:
            started.set()
            return await runtime.refresh_model_database(provider_id=PROVIDER)

        manual = asyncio.create_task(manual_refresh())
        await started.wait()
        assert probes == 1
        async with asyncio.timeout(1), runtime.model_database_refresh():
            pass
    finally:
        release.set()
        await refresh
        if manual is not None:
            await manual
    assert probes == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "manual_database"),
    [("disconnect", False), ("reload", False), ("reload", True)],
)
async def test_invalidated_probe_cannot_restore_readiness_or_throttle_the_next_probe(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    manual_database: bool,
) -> None:
    runtime, registries = native_runtime
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    entered, release = asyncio.Event(), asyncio.Event()
    native = registries[0]

    async def blocked_probe() -> dict[str, Any]:
        entered.set()
        await release.wait()
        return copy.deepcopy(READY)

    with monkeypatch.context() as hold:
        hold.setattr(native, "probe", blocked_probe)
        refresh = asyncio.create_task(
            runtime.refresh_model_database(provider_id=PROVIDER)
            if manual_database
            else runtime.refresh_external_connection(PROVIDER, CONNECTION)
        )
        try:
            await entered.wait()
            if change == "reload":
                await runtime.reload_custom_providers_async()
            else:
                runtime.storage.set_provider_connection_enabled(CONNECTION, False)
                await runtime.close_connection_transports(PROVIDER, "subscription")
        finally:
            release.set()
        with pytest.raises(ConfigError):
            await refresh
    assert runtime.external_connection_status(PROVIDER, CONNECTION)["connected"] is False
    assert runtime.models.list_for_provider(PROVIDER) == []

    sleeping = asyncio.Event()

    async def hold_background(_delay: float) -> None:
        sleeping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_catalog_sweeps, "_sleep", hold_background)
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    runtime.start_external_catalog_refresh()
    await sleeping.wait()
    assert registries[-1].probes == 1
    assert runtime.models.get(PROVIDER, "opus").name == "Subscription Opus"


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["reload", "cancel"])
async def test_native_database_check_remains_due_until_its_catalog_is_published(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    runtime, registries = native_runtime
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    fetched, release = asyncio.Event(), asyncio.Event()
    fetch = _catalog_refresh._fetch_providers

    async def hold_before_publication(*args: Any, **kwargs: Any) -> Any:
        result = await fetch(*args, **kwargs)
        fetched.set()
        await release.wait()
        return result

    monkeypatch.setattr(_catalog_refresh, "_fetch_providers", hold_before_publication)
    refresh = asyncio.create_task(runtime.refresh_model_database(provider_id=PROVIDER))
    try:
        await fetched.wait()
        if interruption == "reload":
            await runtime.reload_custom_providers_async()
        else:
            refresh.cancel()
    finally:
        release.set()
    with pytest.raises(ConfigError if interruption == "reload" else asyncio.CancelledError):
        await refresh
    assert runtime.models.list_for_provider(PROVIDER) == []

    await _catalog_sweeps.refresh_external_connection(
        runtime._provider_operations(), PROVIDER, CONNECTION, force=False
    )
    assert registries[0].probes == 2
    assert runtime.models.get(PROVIDER, "opus").name == "Subscription Opus"


@pytest.mark.asyncio
async def test_native_registries_follow_session_connection_and_runtime_lifetime(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
) -> None:
    runtime, registries = native_runtime
    first = registries[0]
    sessions = [SessionAddress(project, "coder", "main") for project in (None, "repo")]
    await runtime.close_session_transports(sessions)
    assert first.closed_sessions == [set(sessions)]
    assert first.closed == 0

    await runtime.close_connection_transports("openai", "subscription")
    assert registries == [first]
    assert first.closed == 0

    await runtime.close_connection_transports(PROVIDER, "subscription")
    second = registries[1]
    assert first.closed == 1
    assert second.closed == 0
    assert runtime.external_connection_status(PROVIDER, CONNECTION)["status"] == "not_checked"

    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    assert (await runtime.refresh_external_connection(PROVIDER, CONNECTION))["connected"] is True
    assert second.probes == 1
    assert first.probes == 0

    await runtime.aclose()
    assert first.closed == second.closed == 1


@pytest.mark.asyncio
async def test_usage_reports_ask_claude_code_for_missing_or_stale_windows(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.providers import runtime as provider_runtime

    runtime, registries = native_runtime
    native = registries[0]
    owner = runtime._provider_runtime
    assert owner is not None
    # Exact clock values keep the interval boundary independent of host uptime;
    # replace this module's clock without changing asyncio's process-wide clock.
    now = 0.0
    monkeypatch.setattr(provider_runtime, "time", SimpleNamespace(monotonic=lambda: now))
    wall = datetime(2026, 11, 7, tzinfo=UTC)
    owner._claude_usage = provider_runtime.ClaudeAgentUsage(
        clock=lambda: wall, monotonic=lambda: now
    )

    async def report() -> list[float | None]:
        _observed_at, windows = owner.current_claude_usage()
        if owner._claude_usage_probe is not None:
            await owner._claude_usage_probe
        return [window.used_percent for window in windows]

    # Missing windows start one background probe; a failed one is not retried
    # on every report.
    assert await report() == [] and native.usage_probes == 1
    assert await report() == [] and native.usage_probes == 1
    now += provider_runtime.CLAUDE_USAGE_REFRESH_SECONDS
    native.usage = {"status": "allowed", "rate_limit_type": "five_hour", "utilization": 0.25}
    assert await report() == [] and native.usage_probes == 2
    # A passive measurement, even after the active cooldown, ages only
    # with elapsed time. Moving UTC changes neither side of the boundary.
    now += provider_runtime.CLAUDE_USAGE_REFRESH_SECONDS
    native.bindings["usage_observer"]()(native.usage)
    wall += timedelta(hours=1)
    now += provider_runtime.CLAUDE_USAGE_REFRESH_SECONDS - 1
    assert await report() == [25.0] and native.usage_probes == 2
    wall -= timedelta(hours=2)
    now += 1
    native.usage = {**native.usage, "utilization": 0.75}
    assert await report() == [25.0] and native.usage_probes == 3
    assert await report() == [75.0] and native.usage_probes == 3


@pytest.mark.asyncio
async def test_reconnect_retires_old_native_measurements_without_repeating_a_paid_probe(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, registries = native_runtime
    runtime.storage.set_provider_connection_enabled(CONNECTION, True)
    owner = runtime._provider_runtime
    assert owner is not None
    native = registries[0]
    started, release = asyncio.Event(), asyncio.Event()
    info = {"status": "allowed", "rate_limit_type": "five_hour", "utilization": 0.25}

    async def delayed_probe() -> None:
        native.usage_probes += 1
        observe = native.bindings["usage_observer"]()
        started.set()
        try:
            await release.wait()
        finally:
            # A final native event can arrive during cleanup.
            observe({**info, "utilization": 0.9})

    monkeypatch.setattr(native, "probe_usage", delayed_probe)
    service = runtime.provider_usage
    assert not (await service.report([CONNECTION])).providers
    probe = owner._claude_usage_probe
    assert probe is not None
    await started.wait()
    old_run = native.bindings["usage_observer"]()
    old_run(info)
    runtime.account_credentials_changed("openai", "subscription", "default")
    assert (await service.report([CONNECTION])).providers[0].windows[0].used_percent == 25
    assert service.observations()

    runtime.account_credentials_changed(PROVIDER, "subscription", "default")
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await probe
    old_run(info)
    assert not service.observations()
    assert not (await service.report([CONNECTION])).providers
    assert owner._claude_usage_probe is probe and native.usage_probes == 1
    assert not native.closed
    native.bindings["usage_observer"]()({**info, "utilization": 0.5})
    assert (await service.report([CONNECTION])).providers[0].windows[0].used_percent == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["sections", "patch"])
async def test_native_path_changes_apply_on_the_loop_and_retire_stale_usage_callbacks(
    native_runtime: tuple[Runtime, list[_NativeSessions]],
    monkeypatch: pytest.MonkeyPatch,
    writer: str,
) -> None:
    from core.settings.paths import parse_patch_operations

    runtime, registries = native_runtime
    first = registries[0]
    info = {"status": "allowed", "rate_limit_type": "five_hour", "utilization": 0.25}
    first.bindings["usage_observer"]()(info)
    owner = runtime._provider_runtime
    assert owner is not None
    assert owner.claude_usage_windows()[0].used_percent == 25
    previous = runtime.storage.load_settings()
    path = "C:/synthetic/new-claude.exe"
    if writer == "patch":
        runtime.storage.patch_settings(
            parse_patch_operations(
                [{"op": "set", "path": "providers.claude_agent.executable_path", "value": path}]
            )
        )
    else:
        runtime.storage.update_settings_sections(
            {"providers": {"claude_agent": {"executable_path": path}}}
        )
    # A Settings response reads readiness from a worker after persisting. It
    # must not cancel Tasks or mutate native process ownership from that thread.
    await asyncio.to_thread(runtime.external_connection_status, PROVIDER, CONNECTION)
    assert first.closed == first.aborted == 0 and len(registries) == 1
    loop = asyncio.get_running_loop()
    closed = first.aclose

    async def close() -> None:
        assert asyncio.get_running_loop() is loop
        await closed()

    monkeypatch.setattr(first, "aclose", close)
    await runtime.apply_settings_change(previous, runtime.storage.load_settings())
    assert first.closed == 1 and len(registries) == 2
    assert owner.claude_usage_windows() == ()
    first.bindings["usage_observer"]()({**info, "utilization": 0.9})
    assert owner.claude_usage_windows() == ()
    registries[-1].bindings["usage_observer"]()({**info, "utilization": 0.5})
    assert owner.claude_usage_windows()[0].used_percent == 50
    assert registries[-1].bindings["executable_path"]() == path
