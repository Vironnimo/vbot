"""Durable Provider usage history: the ``provider-usage.db`` store and the hourly sampler."""

from __future__ import annotations

import asyncio
import copy
import logging
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from core.database import DatabaseUnavailableError, read_marker, write_bootstrap_marker
from core.providers.accounts import ProviderAccount
from core.providers.usage import ProviderUsageService, UsageWindow
from core.providers.usage_history import (
    DATABASE_NAME,
    ProviderUsageHistoryStore,
    UsageHistoryError,
    usage_history_sample,
)
from core.secrets import CREDENTIALS, SecretStore
from tests.core.providers.usage_test_support import (
    OLLAMA_BODY,
    OPENAI_BODY,
    FakeResponse,
    FakeTransport,
    usage_runtime,
)


def _window(**overrides: Any) -> dict[str, Any]:
    return {
        "label": "5h",
        "used_percent": 25.0,
        "reset_at": "2026-07-01T05:00:00+00:00",
        "window_seconds": 18_000,
        "used_units": None,
        "remaining_units": None,
        "total_units": None,
        "unit": None,
        "unlimited": None,
        **overrides,
    }


def _snapshot(**overrides: Any) -> dict[str, Any]:
    return {
        "connection": "openai:subscription",
        "account": "default",
        "display_name": "OpenAI",
        "plan": "pro",
        "windows": [_window()],
        "credits": {"enabled": True, "balance": 12.0, "unit": "USD"},
        "error": None,
        **overrides,
    }


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ProviderUsageHistoryStore]:
    write_bootstrap_marker(tmp_path)
    history = ProviderUsageHistoryStore.open(tmp_path)
    try:
        yield history
    finally:
        history.close()


def _row_counts(store: ProviderUsageHistoryStore) -> tuple[int, int, int]:
    with store.database.read() as connection:
        return tuple(  # type: ignore[return-value]
            int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("usage_samples", "usage_snapshots", "usage_windows")
        )


def test_the_history_is_a_registered_canonical_database(tmp_path: Path) -> None:
    write_bootstrap_marker(tmp_path)

    history = ProviderUsageHistoryStore.open(tmp_path)
    try:
        marker = read_marker(tmp_path)
        assert history.database.path == tmp_path / "provider-usage.db"
        assert marker is not None
        assert marker.databases[DATABASE_NAME].database_id == history.database.database_id
    finally:
        history.close()


@pytest.mark.asyncio
async def test_samples_read_an_inclusive_window_oldest_first(
    store: ProviderUsageHistoryStore,
) -> None:
    for sampled_at in (
        "2026-07-01T01:00:00+00:00",
        "2026-06-30T23:00:00+00:00",
        "2026-07-31T23:59:59.999999+00:00",
        "2026-08-01T00:00:00+00:00",
        "2026-07-01T00:00:00+00:00",
    ):
        assert await store.append(sampled_at, [_snapshot()]) is True

    window = await store.samples(
        since=datetime(2026, 7, 1, tzinfo=UTC),
        until=datetime(2026, 7, 31, 23, 59, 59, 999_999, tzinfo=UTC),
    )
    since_only = await store.samples(since=datetime(2026, 7, 31, tzinfo=UTC))
    until_only = await store.samples(until=datetime(2026, 6, 30, 23, tzinfo=UTC))
    everything = await store.samples()

    assert [sample.sampled_at for sample in window] == [
        "2026-07-01T00:00:00.000000Z",
        "2026-07-01T01:00:00.000000Z",
        "2026-07-31T23:59:59.999999Z",
    ]
    assert [sample.sampled_at for sample in since_only] == [
        "2026-07-31T23:59:59.999999Z",
        "2026-08-01T00:00:00.000000Z",
    ]
    assert [sample.sampled_at for sample in until_only] == ["2026-06-30T23:00:00.000000Z"]
    assert [sample.sampled_at for sample in everything] == sorted(
        sample.sampled_at for sample in everything
    )
    assert len(everything) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["samples", "latest_sampled_at"])
async def test_async_reads_run_off_the_event_loop(
    store: ProviderUsageHistoryStore, read: str
) -> None:
    assert await store.append("2026-07-01T00:00:00+00:00", [_snapshot()]) is True
    reader_threads: list[int] = []

    def record_query(statement: str) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            reader_threads.append(threading.get_ident())

    # Observe SQL on the sole pooled reader, independent of whether the store
    # uses a synchronous read in its worker or the kernel's retrying read_async.
    with store.database.read() as connection:
        connection.set_trace_callback(record_query)

    try:
        if read == "samples":
            assert len(await store.samples()) == 1
        else:
            assert await store.latest_sampled_at() is not None
    finally:
        with store.database.read() as connection:
            connection.set_trace_callback(None)

    assert reader_threads
    assert threading.get_ident() not in reader_threads


@pytest.mark.asyncio
async def test_samples_reassemble_the_public_snapshot_projection(
    store: ProviderUsageHistoryStore,
) -> None:
    complete = _snapshot(
        warning="Partial reading",
        windows=[
            _window(label="5h", unlimited=False, used_units=3, total_units=10, unit="requests"),
            _window(
                label="Chat", unlimited=True, used_percent=None, reset_at=None, window_seconds=None
            ),
            _window(
                label="Week",
                used_percent=40.5,
                reset_at=None,
                window_seconds=None,
                remaining_units=7.5,
                unlimited=True,
            ),
        ],
    )
    credits_only = _snapshot(
        connection="openrouter:api-key",
        display_name="OpenRouter",
        plan=None,
        windows=[],
        credits={"enabled": True, "balance": None, "unit": None},
    )
    failed = _snapshot(
        connection="github-copilot:oauth",
        account="work",
        display_name="GitHub Copilot",
        plan=None,
        windows=[],
        credits=None,
        error="Timeout",
    )

    await store.append("2026-07-01T01:00:00+00:00", [complete, credits_only, failed])
    [sample] = await store.samples()

    assert sample.to_dict() == {
        "sampled_at": "2026-07-01T01:00:00.000000Z",
        "providers": [
            {
                **complete,
                "windows": [
                    {
                        **complete["windows"][0],
                        "reset_at": "2026-07-01T05:00:00.000000Z",
                        "used_units": 3.0,
                        "total_units": 10.0,
                    },
                    complete["windows"][1],
                    complete["windows"][2],
                ],
            },
            credits_only,
            failed,
        ],
    }


@pytest.mark.asyncio
async def test_append_normalizes_timestamps_and_clamps_percentages(
    store: ProviderUsageHistoryStore,
) -> None:
    offset = timezone(timedelta(hours=2))
    await store.append(
        datetime(2026, 7, 1, 3, 0, tzinfo=offset).isoformat(),
        [
            _snapshot(
                windows=[
                    _window(used_percent=150, reset_at="2026-07-01T07:00:00Z"),
                    _window(label="Week", used_percent=-5.0, reset_at="2026-07-02T10:00:00+05:30"),
                ]
            )
        ],
    )

    [sample] = await store.samples()
    windows = sample.providers[0]["windows"]

    assert sample.sampled_at == "2026-07-01T01:00:00.000000Z"
    assert [window["used_percent"] for window in windows] == [100.0, 0.0]
    assert [window["reset_at"] for window in windows] == [
        "2026-07-01T07:00:00.000000Z",
        "2026-07-02T04:30:00.000000Z",
    ]


@pytest.mark.parametrize(
    ("sampled_at", "snapshot"),
    [
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(used_percent=float("nan"))])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(used_percent=True)])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(used_percent=None)])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(window_seconds=0)])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(reset_at="2026-07-01")])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(unlimited="yes")])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(role="tertiary")])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(role=None)])),
        ("2026-07-01T01:00:00+00:00", _snapshot(windows=[_window(role="primary", raw={})])),
        (
            "2026-07-01T01:00:00+00:00",
            _snapshot(credits={"enabled": 1, "balance": None, "unit": None}),
        ),
        ("2026-07-01T01:00:00+00:00", _snapshot(account="")),
        ("2026-07-01T01:00:00+00:00", _snapshot(warning=1)),
        ("2026-07-01T01:00:00+00:00", {**_snapshot(), "raw": {}}),
        ("2026-07-01T01:00:00", _snapshot()),
    ],
)
@pytest.mark.asyncio
async def test_append_rejects_an_invalid_sample_and_writes_nothing(
    store: ProviderUsageHistoryStore, sampled_at: str, snapshot: dict[str, Any]
) -> None:
    with pytest.raises(UsageHistoryError):
        await store.append(sampled_at, [_snapshot(), copy.deepcopy(snapshot)])

    assert _row_counts(store) == (0, 0, 0)


@pytest.mark.asyncio
async def test_an_empty_report_is_not_a_sample(store: ProviderUsageHistoryStore) -> None:
    assert await store.append("2026-07-01T01:00:00+00:00", []) is False
    assert await store.samples() == []


def test_sample_validation_needs_at_least_one_provider() -> None:
    with pytest.raises(UsageHistoryError):
        usage_history_sample("2026-07-01T01:00:00+00:00", [])


@pytest.mark.asyncio
async def test_latest_sampled_at_is_the_newest_sample(store: ProviderUsageHistoryStore) -> None:
    assert await store.latest_sampled_at() is None

    await store.append("2026-07-01T02:00:00+00:00", [_snapshot()])
    await store.append("2026-07-01T01:00:00+00:00", [_snapshot()])

    assert await store.latest_sampled_at() == datetime(2026, 7, 1, 2, tzinfo=UTC)


@pytest.mark.asyncio
async def test_clear_deletes_every_sample_and_reports_the_counts(
    store: ProviderUsageHistoryStore,
) -> None:
    await store.append("2026-06-30T23:00:00+00:00", [_snapshot(), _snapshot(account="work")])
    await store.append("2026-07-01T01:00:00+00:00", [_snapshot()])

    cleared = await store.clear()
    cleared_again = await store.clear()

    assert cleared.to_dict() == {"deleted_samples": 2}
    assert cleared_again.to_dict() == {"deleted_samples": 0}
    assert _row_counts(store) == (0, 0, 0)
    assert await store.samples() == []
    assert await store.latest_sampled_at() is None


@pytest.mark.asyncio
async def test_a_failed_clear_deletes_nothing(store: ProviderUsageHistoryStore) -> None:
    await store.append("2026-07-01T01:00:00+00:00", [_snapshot()])
    # The sample rows are deleted last; failing there must roll back the
    # already-deleted snapshot and window rows as well.
    store.database.writer.execute(
        "CREATE TEMP TRIGGER refuse_sample_delete BEFORE DELETE ON main.usage_samples "
        "BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        await store.clear()

    assert _row_counts(store) == (1, 1, 1)


def test_import_samples_writes_normalized_samples_in_one_call(
    store: ProviderUsageHistoryStore,
) -> None:
    samples = [
        usage_history_sample("2026-07-01T01:00:00+00:00", [_snapshot()]),
        usage_history_sample("2026-07-01T02:00:00Z", [_snapshot(), _snapshot(account="work")]),
    ]

    assert store.import_samples(samples) == 2
    assert _row_counts(store) == (2, 3, 3)


@pytest.mark.parametrize(
    "query",
    [
        # ProviderUsageHistoryStore.samples: the inclusive time range, oldest first.
        "SELECT s.sample_key, s.sampled_at FROM usage_samples AS s "
        "WHERE s.sampled_at >= ? AND s.sampled_at <= ? ORDER BY s.sampled_at, s.sample_key",
        # ProviderUsageHistoryStore.latest_sampled_at.
        "SELECT MAX(sampled_at) FROM usage_samples",
    ],
)
def test_time_reads_use_the_sampled_at_index(store: ProviderUsageHistoryStore, query: str) -> None:
    parameters = ("2026-07-01T00:00:00.000000Z",) * query.count("?")
    with store.database.read() as connection:
        plan = " ".join(
            str(row[-1]) for row in connection.execute(f"EXPLAIN QUERY PLAN {query}", parameters)
        )

    assert "usage_samples_by_time" in plan


# ---------------------------------------------------------------------------
# The service's hourly sampler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_collect_history_sample_reuses_live_cache_and_persists_structured_data(
    tmp_path: Path,
) -> None:
    observed_at = datetime(2026, 7, 25, 12, tzinfo=UTC)
    transport = FakeTransport(FakeResponse(payload=OPENAI_BODY))
    write_bootstrap_marker(tmp_path)
    secrets = SecretStore(tmp_path)
    service = ProviderUsageService(
        usage_runtime("openai"),
        transport=transport,
        data_root=tmp_path,
        secret_store=secrets,
        clock=lambda: observed_at,
    )

    try:
        observed: list[dict[str, Any]] = []
        unsubscribe = service.subscribe_observations(observed.append)
        assert service.observations() == []
        live = await service.report()
        stored = await service.collect_history_sample()
        history = await service.history_report()
        assert (
            service.observations()
            == observed
            == [{**live.providers[0].to_dict(), "observed_at": "2026-07-25T12:00:00.000000Z"}]
        )
        unsubscribe()
    finally:
        await service.aclose()

    assert stored is True
    assert secrets.status().state == "absent"
    assert len(transport.calls) == 1
    assert history.generated_at == observed_at.isoformat()
    assert len(history.samples) == 1
    sample = history.samples[0]
    assert sample.sampled_at == "2026-07-25T12:00:00.000000Z"
    assert sample.providers[0]["account"] == "default"
    assert sample.providers[0]["windows"][0]["window_seconds"] == 18_000
    assert [window["role"] for window in sample.providers[0]["windows"]] == ["primary", "secondary"]
    assert sample.providers[0]["plan"] == live.providers[0].plan
    assert service.history_database is not None
    assert service.history_database.is_closed()


@pytest.mark.asyncio
async def test_account_replacement_retires_only_its_observation_and_pending_reports(
    store: ProviderUsageHistoryStore,
) -> None:
    runtime = usage_runtime("ollama-cloud")
    runtime.provider_credentials.accounts.append(ProviderAccount("work", True, "data_dir"))
    started = asyncio.Event()
    release = asyncio.Event()
    now = 0.0
    work_calls = 0

    class Transport:
        async def get(
            self, url: str, *, headers: Any, timeout: float, params: Any = None
        ) -> FakeResponse:
            nonlocal work_calls
            if headers["Authorization"] == "Bearer ollama-secret":
                return FakeResponse(payload=OLLAMA_BODY)
            work_calls += 1
            balance = work_calls
            if balance == 2:
                started.set()
                await release.wait()
            return FakeResponse(payload={**OLLAMA_BODY, "purchased": {"balance_usd": balance}})

    service = ProviderUsageService(
        runtime, history_store=store, transport=Transport(), monotonic=lambda: now
    )
    events: list[dict[str, Any]] = []
    service.subscribe_observations(events.append)
    assert await service.collect_history_sample()
    now += 60
    pending = asyncio.create_task(service.collect_history_sample())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        service.account_credentials_changed("ollama-cloud", "api-key", "work")
        assert [row["account"] for row in service.observations()] == ["default"]
        assert events[-1]["account"] == "work"
        assert events[-1]["windows"] == [] and events[-1]["credits"] is None
        # A fresh probe must not wait behind the previous login's request.
        await asyncio.wait_for(service.report(["ollama-cloud:api-key:work"]), timeout=1)
    finally:
        release.set()
        await pending
        await service.aclose()
    assert work_calls == 3
    # Passive observations arrive as probes finish. History keeps the report order.
    assert sorted(
        (row["account"], row["credits"]["balance"]) for row in service.observations()
    ) == [("default", 0), ("work", 3)]
    samples = await store.samples()
    assert [[row["account"] for row in sample.providers] for sample in samples] == [
        ["default", "work"],
        ["default"],
    ]


@pytest.mark.asyncio
async def test_an_injected_history_store_stays_open_with_its_owner(tmp_path: Path) -> None:
    write_bootstrap_marker(tmp_path)
    store = ProviderUsageHistoryStore.open(tmp_path)
    service = ProviderUsageService(usage_runtime("openai"), history_store=store)

    try:
        await service.aclose()

        assert service.history_database is store.database
        assert not store.database.is_closed()
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", ["same", "live-empty", "login", "damaged", "legacy"])
async def test_history_sampler_delays_until_one_hour_after_latest_sample(
    tmp_path: Path, store: ProviderUsageHistoryStore, startup: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed_at = datetime(2026, 7, 25, 12, tzinfo=UTC)
    secrets = SecretStore(tmp_path)
    secrets.set_entry(CREDENTIALS, "OTHER", "test")
    runtime = usage_runtime("openai", "claude-agent")
    transport = FakeTransport(FakeResponse(payload={"plan_type": "Plus"}))
    service = ProviderUsageService(
        runtime,
        history_store=store,
        data_root=tmp_path,
        secret_store=secrets,
        clock=lambda: observed_at,
        transport=transport,
    )

    empty_delay = await service._initial_history_delay()  # noqa: SLF001
    measured = {**OPENAI_BODY, "credits": {"has_credits": True, "balance": "-0.00"}}
    writer = ProviderUsageService(
        runtime,
        history_store=store,
        data_root=tmp_path,
        secret_store=secrets,
        clock=lambda: observed_at - timedelta(minutes=15),
        transport=FakeTransport(FakeResponse(payload=measured)),
        claude_usage=lambda: (observed_at, (UsageWindow("5h", 37),)),
    )
    await writer.collect_history_sample()
    await writer.aclose()
    assert len((await store.samples())[0].providers) == 2
    proof = tmp_path / "artifacts" / "provider-usage-logins"
    if startup == "damaged":
        proof.write_text("invalid", encoding="ascii")
    if startup == "legacy":
        # A different sample even at the same timestamp has no matching proof.
        await store.append((observed_at - timedelta(minutes=15)).isoformat(), [_snapshot()])
    original_samples = store.samples

    async def samples_after_live_report(**kwargs: Any) -> Any:
        samples = await original_samples(**kwargs)
        if startup == "login":
            service.account_credentials_changed("openai", "subscription", "default")
        else:
            report = await service.report()
            assert report.providers == []
        return samples

    with monkeypatch.context() as patch:
        if startup in {"live-empty", "login"}:
            patch.setattr(store, "samples", samples_after_live_report)
        delay = await service._initial_history_delay()  # noqa: SLF001

    assert empty_delay == 0.0
    assert delay == 45 * 60
    assert len(transport.calls) == int(startup == "live-empty")
    if startup != "same":
        assert service.observations() == []
    else:
        [restored] = service.observations()
        assert restored["observed_at"] == "2026-07-25T11:45:00.000000Z"
        assert restored["windows"][0]["used_percent"] == 42.5
        assert restored["credits"]["balance"] == 0.0
    await service.clear_history()
    assert not proof.exists()


@pytest.mark.asyncio
async def test_history_sampler_continues_after_unexpected_sample_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    continued = asyncio.Event()
    attempts = 0
    write_bootstrap_marker(tmp_path)
    service = ProviderUsageService(
        usage_runtime("openai"),
        data_root=tmp_path,
        history_interval=0,
    )

    async def collect_with_one_failure() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("boom")
        continued.set()
        return True

    monkeypatch.setattr(service, "collect_history_sample", collect_with_one_failure)

    with caplog.at_level(logging.ERROR, logger="vbot.providers.usage"):
        service.start()
        await asyncio.wait_for(continued.wait(), timeout=1)
        await service.aclose()

    assert attempts >= 2
    assert service._history_started is False  # noqa: SLF001
    assert caplog.records


@pytest.mark.asyncio
async def test_a_stopped_sampler_cannot_clear_its_replacement(
    store: ProviderUsageHistoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ProviderUsageService(usage_runtime("openai"), history_store=store)
    first_started = asyncio.Event()
    replacement_started = asyncio.Event()
    release = asyncio.Event()

    async def sample() -> bool:
        if first_started.is_set():
            replacement_started.set()
        else:
            first_started.set()
        await release.wait()
        return True

    monkeypatch.setattr(service, "collect_history_sample", sample)
    try:
        service.start()
        await first_started.wait()
        service.stop()
        service.start()
        await asyncio.wait_for(replacement_started.wait(), timeout=1)
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_an_unavailable_history_database_fails_soft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_bootstrap_marker(tmp_path)
    service = ProviderUsageService(
        usage_runtime("openai"),
        transport=FakeTransport(FakeResponse(payload=OPENAI_BODY)),
        data_root=tmp_path,
    )
    database = service.history_database
    assert database is not None

    async def unavailable(*_arguments: Any, **_keywords: Any) -> Any:
        raise DatabaseUnavailableError("provider_usage: database is locked")

    monkeypatch.setattr(database, "write_async", unavailable)
    monkeypatch.setattr(database, "read_async", unavailable)

    try:
        with caplog.at_level(logging.WARNING, logger="vbot.providers.usage"):
            stored = await service.collect_history_sample()
            delay = await service._initial_history_delay()  # noqa: SLF001
    finally:
        await service.aclose()

    assert stored is False
    assert delay == 0.0
    assert [record.levelno for record in caplog.records] == [logging.WARNING] * 2


@pytest.mark.asyncio
async def test_unavailable_history_at_start_preserves_live_usage_and_recovers(
    tmp_path: Path, deny_access: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_bootstrap_marker(tmp_path)
    history = ProviderUsageHistoryStore.open(tmp_path)
    identity = history.database.database_id
    path = history.database.path
    try:
        await history.append("2026-07-01T12:00:00+00:00", [_snapshot()])
    finally:
        history.close()
    deny_access(path)

    with pytest.raises(DatabaseUnavailableError):
        ProviderUsageService(usage_runtime("openai"), data_root=tmp_path)
    service = ProviderUsageService(
        usage_runtime("openai"),
        transport=FakeTransport(FakeResponse(payload=OPENAI_BODY)),
        data_root=tmp_path,
        require_history=False,
    )
    try:
        assert service.history_database is None
        assert (await service.report()).providers[0].error is None
        assert not await service.collect_history_sample()
        with pytest.raises(DatabaseUnavailableError):
            await service.clear_history()
        with pytest.raises(DatabaseUnavailableError):
            await service.history_report()
        monkeypatch.undo()
        assert len((await service.history_report()).samples) == 1
        reopened = service.history_database
        assert reopened is not None and reopened.database_id == identity
        assert await service.collect_history_sample()
        assert len((await service.history_report()).samples) == 2
    finally:
        await service.aclose()
