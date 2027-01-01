"""The Statistics report sections and Run activity, at the service interface.

Usage figures come from the durable ledger; Runs, Tools, errors and Compactions
from the Session read model. Money is exact in nano-USD and ``null`` when no
request of a figure is priced.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from core.chat.messages import ChatMessage, ToolCall
from core.models.pricing import TokenPricing, price_usage
from core.sessions import ChatSessionManager, SessionAddress, ToolResultFacts
from core.statistics import REPORT_SECTIONS, StatisticsWindowBoundsError
from core.statistics.index import StatisticsIndex
from core.tools import tool_failure, tool_success
from core.usage import UsageRecorder
from core.utils.errors import ProviderError
from core.utils.timestamps import format_canonical_timestamp
from tests.core.sessions.history_fixtures import complete_run, seed_history
from tests.core.statistics.statistics_test_support import (
    BASE,
    StatisticsFactory,
    _admit,
    _assistant,
    _call,
    _compaction,
    _run_summary,
    _timing,
    _tool,
    _write_session,
)

SONNET = "openrouter/anthropic/claude-sonnet-4"
NOW = datetime(2026, 6, 2, 0, 30, tzinfo=UTC)
Report = dict[str, Any]


def _clock() -> datetime:
    return NOW


def _priced(usage: dict[str, Any]) -> dict[str, Any]:
    """``usage`` with a catalog cost snapshot at $1 per million tokens."""
    return {**usage, "cost": price_usage(usage, _PRICING)}


_PRICING = TokenPricing.from_cost({"input": 1, "output": 1}, source="test")


def _summary(
    run_id: str,
    *,
    status: str = "completed",
    start: datetime = BASE,
    duration_ms: int = 1000,
    iterations: int = 1,
) -> ChatMessage:
    return ChatMessage.run_summary(
        run_id=run_id,
        status=status,
        timing=_timing(start, duration_ms),
        iteration_count=iterations,
        timestamp=start + timedelta(milliseconds=duration_ms),
    )


def _runs(
    manager: ChatSessionManager,
    runs: list[tuple[str, str, int, int]],
    *,
    agent_id: str = "main",
    session_id: str = "work",
    kind: str = "user",
) -> SessionAddress:
    """Write finished Runs ``(run_id, status, duration_ms, iterations)`` started at BASE."""
    session = manager.create(agent_id, session_id=session_id)
    for run_id, status, duration_ms, iterations in runs:
        _admit(manager, session.address, run_id, kind)
        seed_history(
            manager.get(session.address),
            [_summary(run_id, status=status, duration_ms=duration_ms, iterations=iterations)],
        )
    return session.address


# -- Report shape -------------------------------------------------------------


def test_a_report_without_activity_has_every_section_in_its_zero_form(
    statistics: StatisticsFactory,
) -> None:
    service = statistics(["main"], clock=_clock)

    report = service.report()

    assert set(report) == {"generated_at", "window", *REPORT_SECTIONS}
    assert report["generated_at"] == "2026-06-02T00:30:00.000000Z"
    assert report["window"] == {"since": None, "until": None, "timezone": "UTC", "bucket": "day"}
    overview = report["overview"]
    # Zero requests cost nothing; a split without requests is unknown.
    assert (overview["totals"]["calls"], overview["totals"]["cost_usd"]) == (0, 0.0)
    assert overview["totals"]["reported_cost_usd"] is None
    assert overview["previous"] is None
    assert overview["user_runs"] == {
        "count": 0,
        "duration_p50_ms": None,
        "duration_p90_ms": None,
        "cost_p50_usd": None,
        "cost_p90_usd": None,
        "first_visible_p50_ms": None,
    }
    assert overview["series"] == overview["insights"] == overview["top_models"] == []
    assert report["runs"]["totals"]["total"] == 0
    assert [row["count"] for row in report["runs"]["errors"]["by_hour"]] == [0] * 24
    assert report["tools"]["totals"]["calls"] == 0
    assert report["extensions"] == {"extensions": []}
    activity = report["activity"]
    assert activity["days"] == []
    assert activity["streaks"]["current"] == activity["totals"]["active_days"] == 0
    assert activity["by_hour"] == [0] * 24
    assert activity["favorite_model"] is activity["records"]["longest_run"] is None
    diagnostics = report["diagnostics"]
    assert diagnostics["roles"]["chat_messages_by_role"] == {"user": 0, "assistant": 0}
    assert diagnostics["roles"]["session_records_by_role"]["agent_takeover"] == 0
    assert diagnostics["compactions"]["total_compactions"] == 0
    assert json.loads(json.dumps(report)) == report


def test_a_report_builds_only_the_requested_sections_and_rejects_bad_requests(
    statistics: StatisticsFactory,
) -> None:
    service = statistics(["main"], clock=_clock)

    report = service.report(sections=["tools", "runs", "tools"])

    assert set(report) == {"generated_at", "window", "runs", "tools"}
    requests: list[tuple[dict[str, Any], str]] = [
        ({"sections": ["bogus"]}, "unknown statistics sections: bogus"),
        ({"sections": []}, "at least one statistics section"),
        ({"timezone": "Mars/Olympus"}, "timezone"),
        ({"since": BASE, "until": BASE - timedelta(hours=2)}, "since"),
    ]
    for request, message in requests:
        with pytest.raises(ValueError, match=message):
            service.report(**request)
    # Both bounds must remain displayable, even in a section without a series.
    with pytest.raises(StatisticsWindowBoundsError):
        service.report(
            since=datetime(1, 1, 1, tzinfo=UTC),
            until=datetime(1, 1, 2, tzinfo=UTC),
            timezone="America/New_York",
            sections=["usage"],
        )
    with pytest.raises(StatisticsWindowBoundsError):
        service.report(
            until=datetime(9999, 12, 31, 14, 30, tzinfo=UTC),
            timezone="Asia/Tokyo",
            sections=["tools"],
        )


# -- Activity -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_counts_local_days_streaks_habits_and_records(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    # The user's Runs at Berlin local 12:00 May 28, 23:30 May 29, 00:30 and
    # 12:00 Jun 1; an automation Run on May 30 makes no day active.
    session = manager.create("main", session_id="work")
    starts = {
        "a": (datetime(2026, 5, 28, 10, 0, tzinfo=UTC), 1_000, "user"),
        "b": (datetime(2026, 5, 29, 21, 30, tzinfo=UTC), 60_000, "user"),
        "cron": (datetime(2026, 5, 30, 10, 0, tzinfo=UTC), 1_000, "cron"),
        "c": (datetime(2026, 5, 31, 22, 30, tzinfo=UTC), 1_000, "user"),
        "d": (datetime(2026, 6, 1, 10, 0, tzinfo=UTC), 1_000, "user"),
    }
    for run_id, (start, duration_ms, kind) in starts.items():
        _admit(manager, session.address, run_id, kind, at=start)
        seed_history(
            manager.get(session.address),
            [_summary(run_id, start=start, duration_ms=duration_ms)],
        )
    await _call(
        ledger,
        {"input_tokens": 300, "output_tokens": 20},
        model="p/big",
        address=session.address,
        run_id="d",
        at=starts["d"][0],
    )
    await _call(ledger, {"input_tokens": 10, "output_tokens": 5}, model="p/small", at=BASE)
    service = statistics(usage_recorder=ledger, clock=_clock)

    activity = service.report(timezone="Europe/Berlin", sections=["activity"])["activity"]

    assert [(day["date"], day["runs"], day["your_runs"]) for day in activity["days"]] == [
        ("2026-05-28", 1, 1),
        ("2026-05-29", 1, 1),
        ("2026-05-30", 1, 0),
        ("2026-06-01", 2, 2),
    ]
    assert activity["days"][-1]["tokens"] == 335
    assert activity["totals"]["active_days"] == 3
    assert activity["totals"]["first_active"] == "2026-05-28"
    assert (activity["totals"]["runs"], activity["totals"]["your_runs"]) == (5, 4)
    # Today (Jun 2, 02:30 local) has no Run yet, so yesterday keeps the streak.
    assert activity["streaks"] == {
        "current": 1,
        "current_start": "2026-06-01",
        "longest": 2,
        "longest_start": "2026-05-28",
        "longest_end": "2026-05-29",
    }
    assert [hour for hour, runs in enumerate(activity["by_hour"]) if runs] == [0, 12, 23]
    assert activity["by_hour"][12] == 2
    assert activity["by_weekday"] == [2, 0, 0, 1, 1, 0, 0]
    assert activity["favorite_model"] == {
        "model": "p/big",
        "tokens": 320,
        "calls": 1,
        "share": 320 / 335,
    }
    assert activity["favorite_agent"] == {"agent_id": "main", "runs": 4, "share": 1.0}
    records = activity["records"]
    assert records["busiest_day"] == {"date": "2026-06-01", "your_runs": 2, "tokens": 335}
    assert records["top_session"]["your_runs"] == 4
    assert (records["longest_run"]["run_id"], records["longest_run"]["duration_ms"]) == (
        "b",
        60_000,
    )
    # A later clock correction can leave a recorded Run ahead of today.
    future = NOW + timedelta(days=4)
    _admit(manager, session.address, "future", at=future)
    seed_history(session, [_summary("future", start=future)])
    updated = service.report(timezone="Europe/Berlin", sections=["activity"])["activity"]
    assert updated["days"][-1]["your_runs"] == 1
    assert updated["streaks"] == activity["streaks"]


def test_activity_streak_and_daily_series_skip_dates_that_never_occurred(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    zone = ZoneInfo("Pacific/Apia")
    session = manager.create("main")
    now = datetime(2011, 12, 31, 12, tzinfo=zone).astimezone(UTC)
    service = statistics(clock=lambda: now)

    def start(day: int) -> None:
        instant = datetime(2011, 12, day, 10, tzinfo=zone).astimezone(UTC)
        _admit(manager, session.address, str(day), at=instant)
        seed_history(session, [_summary(str(day), start=instant)])

    def streaks() -> tuple[int, int]:
        activity = service.report(timezone=zone.key, sections=["activity"])["activity"]
        return activity["streaks"]["current"], activity["streaks"]["longest"]

    start(28)
    start(29)
    assert streaks() == (2, 2)
    start(31)
    assert streaks() == (3, 3)
    now += timedelta(days=2)
    assert streaks() == (0, 3)
    report = service.report(timezone=zone.key, sections=["overview", "usage", "runs"])
    for series in (
        report["overview"]["series"],
        report["usage"]["series"],
        report["runs"]["daily"],
    ):
        assert [(row["date"], row["runs"]) for row in series] == [
            ("2011-12-28", 1),
            ("2011-12-29", 1),
            ("2011-12-31", 1),
            ("2012-01-01", 0),
            ("2012-01-02", 0),
        ]
    compact = service.report(timezone=zone.key, sections=["usage"], sparse_usage_series=True)
    extent = compact["usage"]["series_range"]
    assert (extent["first"], extent["count"], extent["skipped_dates"]) == (
        "2011-12-28",
        5,
        ["2011-12-30"],
    )


# -- Windows and time ---------------------------------------------------------


def test_runs_and_errors_straddling_local_midnight_in_one_utc_hour(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    zone = ZoneInfo("Asia/Kathmandu")
    midnight = datetime(2026, 6, 2, tzinfo=zone).astimezone(UTC)
    session = manager.create("main")
    for run_id, seconds in [("before", -1), ("after", 1)]:
        start = midnight + timedelta(seconds=seconds)
        _admit(manager, session.address, run_id, at=start)
        seed_history(
            session,
            [
                ChatMessage.error("timeout", "slow", timestamp=start),
                _summary(run_id, start=start, status="failed"),
            ],
        )
    now = midnight + timedelta(seconds=10)
    service = statistics(clock=lambda: now)
    report = service.report(timezone=zone.key, sections=["activity", "runs", "usage", "overview"])
    activity, runs = report["activity"], report["runs"]
    errors = runs["errors"]
    assert activity["totals"]["active_days"] == 2
    for series in (
        activity["days"],
        runs["daily"],
        report["usage"]["series"],
        report["overview"]["series"],
    ):
        assert [(row["date"], row["runs"]) for row in series] == [
            ("2026-06-01", 1),
            ("2026-06-02", 1),
        ]
    assert [row["count"] for row in errors["daily"]] == [1, 1]
    assert [row["count"] for row in errors["by_hour"]] == activity["by_hour"] == [1, *[0] * 22, 1]
    short = service.report(since=midnight, timezone=zone.key, sections=["runs"])
    assert short["runs"]["errors"]["daily"] == [
        {"hour_start": "2026-06-01T18:00:00.000000Z", "count": 2}
    ]
    assert short["runs"]["errors"]["by_hour"] == errors["by_hour"]

    # Include a local day with no errors even if only its first minutes are in scope.
    now += timedelta(days=2)
    for until in (None, now):
        recent = service.report(since=midnight, until=until, timezone=zone.key, sections=["runs"])[
            "runs"
        ]
        assert recent["daily"][-1]["date"] == "2026-06-04"
        assert recent["errors"]["daily"][-1] == {"date": "2026-06-04", "count": 0}


@pytest.mark.asyncio
async def test_window_is_hour_aligned_half_open_and_compared_with_the_span_before(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    def at(hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 6, 1, hour, minute, tzinfo=UTC)

    session = manager.create("main")
    _admit(manager, session.address, "stop", at=at(6))
    seed_history(
        session, [_summary("stop", status="cancelled", start=at(6), duration_ms=8 * 3_600_000)]
    )
    # The window [10:00, 13:00) and its previous span [07:00, 10:00).
    for moment, cost in [
        (at(6, 59), 9.0),
        (at(7), 1.0),
        (at(9, 59), 2.0),
        (at(10), 4.0),
        (at(12, 59), 8.0),
        (at(13), 16.0),
    ]:
        # Only the 10:00 request is independent of the cancelled Run.
        await _call(
            ledger,
            {"reported_cost_usd": cost},
            at=moment,
            address=session.address if moment != at(10) else None,
            run_id="stop" if moment != at(10) else None,
        )
    service = statistics(usage_recorder=ledger, clock=_clock)

    report = service.report(since=at(10, 30), until=at(12, 10), sections=["overview"])
    open_ended = service.report(since=at(10, 30), sections=["overview"])

    assert report["window"] == {
        "since": "2026-06-01T10:00:00.000000Z",
        "until": "2026-06-01T13:00:00.000000Z",
        "timezone": "UTC",
        "bucket": "hour",
    }
    overview = report["overview"]
    assert (overview["totals"]["calls"], overview["totals"]["cost_usd"]) == (2, 12.0)
    assert overview["insights"] == [
        {
            "id": "cancelled_cost",
            "severity": "warn",
            "values": {"share": 8 / 12, "cost_usd": 8.0, "runs": 1},
        }
    ]
    assert (overview["previous"]["calls"], overview["previous"]["cost_usd"]) == (2, 3.0)
    assert overview["previous_runs"]["total"] == 0
    # Without ``until`` the window ends at the hour after now: [10:00, 01:00 next day)
    # and its previous span is the 15 hours before 10:00.
    assert open_ended["window"]["until"] is None
    assert open_ended["overview"]["totals"]["cost_usd"] == 28.0
    assert open_ended["overview"]["previous"]["cost_usd"] == 12.0
    # At exactly 13:00 the series already includes that hour. The matching
    # comparison [06:00, 10:00) must include the 06:59 request.
    on_hour = statistics(usage_recorder=ledger, clock=lambda: at(13))
    current = on_hour.report(since=at(10), sections=["overview"])["overview"]
    assert len(current["series"]) == 4
    assert current["previous"]["cost_usd"] == 12.0


@pytest.mark.asyncio
async def test_report_window_uses_actual_instants_in_the_repeated_hour(
    statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    # The second 02:00 follows the first 02:30 despite the wall-clock order.
    since = datetime(2026, 10, 25, 2, 30, tzinfo=berlin, fold=0)
    until = datetime(2026, 10, 25, 2, 0, tzinfo=berlin, fold=1)
    await _call(ledger, {"reported_cost_usd": 1.0}, at=since)
    await _call(ledger, {"reported_cost_usd": 2.0}, at=until)
    service = statistics(usage_recorder=ledger)

    report = service.report(since=since, until=until, sections=["overview"])

    assert report["window"]["since"] == "2026-10-25T00:00:00.000000Z"
    assert report["window"]["until"] == "2026-10-25T01:00:00.000000Z"
    assert report["overview"]["totals"]["cost_usd"] == 1.0
    with pytest.raises(ValueError, match="since must not be after until"):
        service.report(since=until, until=since, sections=["overview"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timezone", "calls_by_day"),
    [
        # 2026-03-29 has 23 hours in Berlin: clocks jump from 02:00 to 03:00 local.
        (
            "Europe/Berlin",
            {"2026-03-28": 0, "2026-03-29": 2, "2026-03-30": 1, "2026-03-31": 0},
        ),
        ("UTC", {"2026-03-28": 1, "2026-03-29": 2, "2026-03-30": 0}),
    ],
)
async def test_day_series_group_hours_into_local_calendar_days(
    statistics: StatisticsFactory,
    ledger: UsageRecorder,
    timezone: str,
    calls_by_day: dict[str, int],
) -> None:
    for moment in ("2026-03-28T23:30:00", "2026-03-29T21:30:00", "2026-03-29T22:30:00"):
        await _call(
            ledger, {"reported_cost_usd": 0.5}, at=datetime.fromisoformat(moment + "+00:00")
        )
    service = statistics(usage_recorder=ledger, clock=_clock)

    report = service.report(
        since=datetime(2026, 3, 28, tzinfo=UTC),
        until=datetime(2026, 3, 31, tzinfo=UTC),
        timezone=timezone,
        sections=["overview", "usage"],
    )

    overview_series = report["overview"]["series"]
    assert {point["date"]: point["calls"] for point in overview_series} == calls_by_day
    assert [point["date"] for point in report["usage"]["series"]] == list(calls_by_day)
    assert sum(point["cost_usd"] for point in report["usage"]["series"]) == 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hour", [BASE, datetime(1969, 12, 31, 23, tzinfo=UTC)], ids=["after-epoch", "before-epoch"]
)
async def test_a_window_of_at_most_two_days_has_hour_buckets_in_every_series(
    manager: ChatSessionManager,
    statistics: StatisticsFactory,
    ledger: UsageRecorder,
    hour: datetime,
) -> None:
    # Non-boundary instants belong to the containing hour on both sides of 1970.
    instant = hour + timedelta(minutes=15)
    address = manager.create("main").address
    _admit(manager, address, "r1", at=instant)
    seed_history(
        manager.get(address),
        [
            ChatMessage.error("timeout", "slow", timestamp=instant + timedelta(seconds=2)),
            _summary("r1", status="failed", start=instant, duration_ms=5000),
        ],
    )
    await _call(ledger, {"reported_cost_usd": 0.5}, address=address, run_id="r1", at=instant)
    service = statistics(usage_recorder=ledger, clock=_clock)
    until = hour + timedelta(minutes=30)

    report = service.report(since=hour - timedelta(hours=2), until=until)

    hours = [format_canonical_timestamp(hour - timedelta(hours=offset)) for offset in (2, 1, 0)]
    assert report["window"]["bucket"] == "hour"
    overview, usage = report["overview"]["series"], report["usage"]["series"]
    runs = report["runs"]
    assert [(p["hour_start"], p["calls"], p["runs"], p["failed_runs"]) for p in overview] == [
        (hours[0], 0, 0, 0),
        (hours[1], 0, 0, 0),
        (hours[2], 1, 1, 1),
    ]
    # The usage series counts the Runs that started in each bucket too.
    assert [(p["hour_start"], p["calls"], p["runs"]) for p in usage] == [
        (hours[0], 0, 0),
        (hours[1], 0, 0),
        (hours[2], 1, 1),
    ]
    assert [(p["hour_start"], p["runs"], p["failed"]) for p in runs["daily"]] == [
        (hours[0], 0, 0),
        (hours[1], 0, 0),
        (hours[2], 1, 1),
    ]
    assert runs["errors"]["daily"] == [
        {"hour_start": hour, "count": count} for hour, count in zip(hours, [0, 0, 1], strict=True)
    ]
    assert not any("date" in point for point in [*overview, *usage, *runs["daily"]])
    # 48 hours still count by the hour, 49 by the local day; an open end runs
    # to the current hour.
    two_days = service.report(since=hour - timedelta(hours=47), until=until, sections=["usage"])
    assert (two_days["window"]["bucket"], len(two_days["usage"]["series"])) == ("hour", 48)
    longer = service.report(since=hour - timedelta(hours=48), until=until, sections=["usage"])
    assert longer["window"]["bucket"] == "day"
    assert [p["date"] for p in longer["usage"]["series"]] == [
        (hour.date() - timedelta(days=offset)).isoformat() for offset in (2, 1, 0)
    ]
    open_end = service.report(since=NOW - timedelta(hours=24), sections=["usage"])["usage"]
    assert open_end["series"][-1]["hour_start"] == "2026-06-02T00:00:00.000000Z"
    assert len(open_end["series"]) == 25


# -- Runs ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runs_report_origins_nearest_rank_percentiles_and_run_rows(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    # Ten user Runs of 100..1000 ms costing 0.1..1.0, one automation Run, one running.
    address = _runs(manager, [(f"u{i}", "completed", (i + 1) * 100, 1) for i in range(10)])
    for i in range(10):
        await _call(ledger, {"reported_cost_usd": (i + 1) / 10}, address=address, run_id=f"u{i}")
    _admit(manager, address, "cron", "cron")
    session = manager.get(address)
    seed_history(
        session,
        [
            # Saved Usage without a ledger id is imported into the ledger once.
            _assistant(
                model=SONNET,
                at=BASE,
                usage={"input_tokens": 10, "output_tokens": 2, "reported_cost_usd": 0.25},
            ),
            _tool(name="read", at=BASE, envelope=tool_success({}), duration_ms=5),
            _summary("cron", duration_ms=45_000, iterations=3),
        ],
    )
    manager.set_title(address, "Parser refactor")
    _admit(manager, address, "open")
    service = statistics(usage_recorder=ledger, clock=_clock)

    report = service.report(sections=["overview", "runs"])

    runs = report["runs"]
    assert runs["totals"] == {
        "total": 12,
        "completed": 11,
        "failed": 0,
        "cancelled": 0,
        "interrupted": 0,
        "running": 1,
    }
    automation, user = runs["by_origin"]
    assert (automation["origin"], automation["runs"], automation["cost_usd"]) == (
        "automation",
        1,
        0.25,
    )
    # Nearest rank over finished Runs; the running Run has no duration or cost yet.
    assert user["runs"] == 11
    assert (user["duration_p50_ms"], user["duration_p90_ms"]) == (500, 900)
    assert (user["cost_p50_usd"], user["cost_p90_usd"], user["cost_usd"]) == (0.5, 0.9, 5.5)
    assert report["overview"]["user_runs"]["count"] == 11
    assert report["overview"]["user_runs"]["duration_p90_ms"] == 900
    assert runs["duration_buckets"][0] == {
        "upper_ms": 10_000,
        "by_origin": {"automation": 0, "user": 10},
    }
    assert runs["duration_buckets"][2]["by_origin"] == {"automation": 1, "user": 0}
    assert runs["agents"][0]["agent_id"] == "main"
    assert runs["agents"][0]["runs"] == 12
    assert runs["longest"][0] == {
        "agent_id": "main",
        "session_id": "work",
        "session_title": "Parser refactor",
        "run_id": "cron",
        "origin": "automation",
        "status": "completed",
        "started_at": "2026-06-01T12:00:00.000000Z",
        "duration_ms": 45_000,
        "cost_usd": 0.25,
        "reported_cost_usd": 0.25,
        "estimated_cost_usd": None,
        "list_cost_usd": None,
        "allowance_usd": None,
        "input_tokens": 10,
        "output_tokens": 2,
        "calls": 1,
        "model_steps": 1,
        "tool_calls": 1,
        "iterations": 3,
        "primary_model": SONNET,
        "models": [SONNET],
    }
    assert [row["run_id"] for row in runs["costliest"][:3]] == ["u9", "u8", "u7"]
    assert runs["most_steps"][0]["run_id"] == "cron"
    # An all-time report has nothing before it; a window starting an hour after
    # these Runs compares with the span of equal length that holds them.
    assert runs["previous"] is None
    later = service.report(since=BASE + timedelta(hours=1), sections=["runs"])["runs"]
    assert later["totals"]["total"] == 0
    assert later["previous"] == {
        "totals": runs["totals"],
        "user": {"duration_p50_ms": 500, "duration_p90_ms": 900},
    }


@pytest.mark.asyncio
async def test_errors_attribute_the_preceding_model_and_count_failed_attempts(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    _write_session(
        manager,
        "main",
        [
            _assistant(model=SONNET, at=BASE),
            ChatMessage.error("rate_limit", "slow down", timestamp=BASE + timedelta(seconds=1)),
            ChatMessage.error("timeout", "too slow", timestamp=BASE + timedelta(seconds=2)),
            _run_summary(
                status="failed", at=BASE + timedelta(seconds=3), duration_ms=100, run_id="r1"
            ),
        ],
    )
    # An error before any Model call has no Model to attribute it to.
    _write_session(
        manager,
        "main",
        [ChatMessage.error("config_error", "bad", timestamp=BASE + timedelta(days=1))],
    )
    await _call(ledger, None, status="failed")
    service = statistics(usage_recorder=ledger, clock=lambda: BASE + timedelta(days=2))

    errors = service.report(timezone="Europe/Berlin", sections=["runs"])["runs"]["errors"]

    assert errors["total"] == 3
    assert errors["failed_attempts"] == 1
    assert errors["by_kind"] == [
        {"key": "config_error", "count": 1},
        {"key": "rate_limit", "count": 1},
        {"key": "timeout", "count": 1},
    ]
    assert errors["by_provider"] == [
        {"key": "openrouter", "count": 2},
        {"key": "unknown", "count": 1},
    ]
    assert errors["by_model"] == [{"key": SONNET, "count": 2}, {"key": "unknown", "count": 1}]
    assert errors["by_agent"] == [{"key": "main", "count": 3}]
    # 12:00 UTC is 14:00 in Berlin summer time; days are gap-filled to today.
    assert errors["by_hour"][14] == {"hour": 14, "count": 3}
    assert errors["daily"] == [
        {"date": "2026-06-01", "count": 2},
        {"date": "2026-06-02", "count": 1},
        {"date": "2026-06-03", "count": 0},
    ]


# -- Money and insights -------------------------------------------------------


@pytest.mark.asyncio
async def test_totals_sum_money_exactly_and_keep_unknown_cost_null(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    for _ in range(3):
        await _call(ledger, {"input_tokens": 1, "output_tokens": 1, "reported_cost_usd": 0.1})
    # A catalog price snapshot estimates the cost; a call without a price stays unpriced.
    await _call(ledger, _priced({"input_tokens": 1000, "output_tokens": 0}), model="priced/m")
    address = _runs(manager, [("empty", "cancelled", 100, 1), ("unpriced", "cancelled", 100, 1)])
    await _call(
        ledger,
        {"input_tokens": 5, "output_tokens": 1},
        model="free/m",
        address=address,
        run_id="unpriced",
    )
    service = statistics(usage_recorder=ledger, clock=_clock)

    report = service.report(sections=["usage", "runs"])
    usage = report["usage"]
    assert report["runs"]["cancelled"]["cost_usd"] is None

    totals = usage["totals"]
    # Three times 0.1 is exactly 0.3; the unpriced call adds nothing and is counted.
    assert totals["reported_cost_usd"] == 0.3
    assert totals["estimated_cost_usd"] == 0.001
    assert totals["cost_usd"] == 0.301
    assert (totals["reported_calls"], totals["estimated_calls"], totals["unpriced_calls"]) == (
        3,
        1,
        1,
    )
    assert totals["retrospective_calls"] == 0
    # A Model none of whose requests is priced has an unknown cost and ranks last.
    models = usage["breakdowns"]["model"]
    assert [(row["key"], row["cost_usd"]) for row in models] == [
        ("chat/m", 0.3),
        ("priced/m", 0.001),
        ("free/m", None),
    ]


async def _uncached_value(
    manager: ChatSessionManager, ledger: UsageRecorder, at: bool
) -> dict[str, Any]:
    # Catalog-priced input without cache counters is a quarter of the estimated cost.
    await _call(ledger, _priced({"input_tokens": 1000, "output_tokens": 0}), model="est/m")
    cached = {"input_tokens": 3000 if at else 3001, "output_tokens": 0, "cache_read_tokens": 0}
    await _call(ledger, _priced(cached), model="est/m")
    return {"share": 0.25, "cost_usd": 0.001, "top_model": "est/m"}


async def _cancelled_cost(
    manager: ChatSessionManager, ledger: UsageRecorder, at: bool
) -> dict[str, Any]:
    address = _runs(manager, [("done", "completed", 100, 1), ("stop", "cancelled", 100, 1)])
    await _call(ledger, {"reported_cost_usd": 1.9 if at else 1.91}, address=address, run_id="done")
    await _call(ledger, {"reported_cost_usd": 0.1}, address=address, run_id="stop")
    return {"share": 0.05, "cost_usd": 0.1, "runs": 1}


async def _top_runs_share(
    manager: ChatSessionManager, ledger: UsageRecorder, at: bool
) -> dict[str, Any]:
    address = _runs(manager, [(f"r{i}", "completed", 100, 1) for i in range(11)])
    for i in range(10):
        cost = (1.35 if at else 1.34) if i == 0 else 0.1
        await _call(ledger, {"reported_cost_usd": cost}, address=address, run_id=f"r{i}")
    # A partial Run contributes its known amount. A fully unpriced Run
    # belongs to the report but stays out of the ranked population.
    for run_id in ("r0", "r10"):
        await _call(ledger, {"input_tokens": 1}, address=address, run_id=run_id)
    return {"share": 0.6, "runs": 1, "priced_runs": 10, "total_runs": 11}


async def _failed_attempt_burst(
    manager: ChatSessionManager, ledger: UsageRecorder, at: bool
) -> dict[str, Any]:
    for i in range(20 if at else 19):
        await _call(ledger, None, model="chat/m" if i < 13 else "other/m", status="failed")
    return {
        "hour_start": "2026-06-01T12:00:00.000000Z",
        "failed": 20,
        "model": "chat/m",
        "model_failed": 13,
        "top_models": 1,
    }


async def _runaway_runs(
    manager: ChatSessionManager, ledger: UsageRecorder, at: bool
) -> dict[str, Any]:
    _runs(manager, [("long", "completed", 100, 100 if at else 99)])
    return {"runs": 1}


async def _tool_failure(
    manager: ChatSessionManager, ledger: UsageRecorder, at: bool
) -> dict[str, Any]:
    rejected = 5 if at else 4
    _write_session(
        manager,
        "main",
        [
            _tool(
                name="edit",
                at=BASE + timedelta(minutes=5 * index),
                envelope=tool_failure("ambiguous_match", "choose")
                if index < rejected
                else tool_success({}),
                duration_ms=5,
            )
            for index in range(20)
        ],
    )
    return {"tool": "edit", "rate": 0.25, "calls": 20}


Scenario = Callable[[ChatSessionManager, UsageRecorder, bool], Awaitable[dict[str, Any]]]


@pytest.mark.asyncio
@pytest.mark.parametrize("at_threshold", [True, False], ids=["at", "below"])
@pytest.mark.parametrize(
    ("insight", "scenario"),
    [
        ("uncached_value", _uncached_value),
        ("cancelled_cost", _cancelled_cost),
        ("top_runs_share", _top_runs_share),
        ("failed_attempt_burst", _failed_attempt_burst),
        ("runaway_runs", _runaway_runs),
        ("tool_failure", _tool_failure),
    ],
)
async def test_insights_appear_from_their_threshold_on(
    manager: ChatSessionManager,
    statistics: StatisticsFactory,
    ledger: UsageRecorder,
    insight: str,
    scenario: Scenario,
    at_threshold: bool,
) -> None:
    values = await scenario(manager, ledger, at_threshold)
    service = statistics(usage_recorder=ledger, clock=_clock)

    insights = service.report(sections=["overview"])["overview"]["insights"]

    if not at_threshold:
        assert insights == []
        return
    [emitted] = insights
    assert emitted["id"] == insight
    assert emitted["severity"] == ("info" if insight == "top_runs_share" else "warn")
    assert emitted["values"] == pytest.approx(values)
    if insight == "failed_attempt_burst":
        for _ in range(6):
            await _call(ledger, None, model="other/m", status="failed")
        [tied] = service.report(sections=["overview"])["overview"]["insights"]
        assert tied["values"] == {**values, "failed": 26, "model": None, "top_models": 2}


# -- Tools ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["cancelled", "interrupted"])
async def test_tools_report_started_calls_outcomes_codes_and_approximate_latency(
    tmp_path: Path,
    manager: ChatSessionManager,
    statistics: StatisticsFactory,
    terminal_status: str,
) -> None:
    # Nine fast acceptances and one slow rejection with an error code.
    messages = [
        _tool(
            name="read",
            at=BASE + timedelta(seconds=index),
            envelope=tool_success({"text": "x"}),
            duration_ms=10,
        )
        for index in range(9)
    ]
    messages.append(
        _tool(
            name="read",
            at=BASE + timedelta(seconds=9),
            envelope=tool_failure("not_found", "missing"),
            duration_ms=1000,
        )
    )
    session_id = _write_session(manager, "main", messages)
    address = SessionAddress(None, "main", session_id)
    service = statistics(clock=_clock)

    tools = service.report(sections=["tools"])["tools"]

    assert tools["totals"] == {
        "calls": 10,
        "accepted": 9,
        "rejected": 1,
        "unknown": 0,
        "tool_ms": 1090,
        "tools": 1,
    }
    [read] = tools["tools"]
    # Percentiles are interpolated inside the histogram bucket of the
    # nearest-rank sample: 10 ms lies in [9, 10], 1000 ms in [861, 1022].
    assert (read["p50_ms"], read["p95_ms"], read["max_ms"]) == (9, 938, 1000)
    assert read["rejection_rate"] == 0.1
    assert read["time_share"] == 1.0
    assert read["top_codes"] == [{"code": "not_found", "count": 1}]
    assert tools["rejection_codes"] == [{"code": "not_found", "count": 1, "tools": ["read"]}]
    assert tools["by_agent"] == [{"agent_id": "main", "calls": 10, "rejected": 1, "tool_ms": 1090}]

    # A declaration alone is not a started invocation. Each actual start is
    # visible before its Result exists, without rereading earlier Tool history.
    run_at = BASE + timedelta(hours=1, seconds=-2)
    _admit(manager, address, "running-tools", at=run_at)
    writer = manager.get(address).for_run("running-tools")
    finished = ToolCall(id="finished", name="write", arguments={})
    stopped = ToolCall(id="stopped", name="write", arguments={})
    declaration = ToolCall(id="declaration", name="read", arguments={})
    writer.append(
        _assistant(
            model=SONNET,
            at=run_at,
            tool_calls=[finished, stopped, declaration],
        )
    )
    assert service.report(sections=["tools"])["tools"]["totals"]["calls"] == 10
    started_at = run_at + timedelta(seconds=1)
    invocation = await writer.start_tool_invocation_async(
        call_id=finished.id,
        name=finished.name,
        started_at=format_canonical_timestamp(started_at),
    )
    await writer.start_tool_invocation_async(
        call_id=stopped.id,
        name=stopped.name,
        started_at=format_canonical_timestamp(started_at),
    )
    pending = service.report(sections=["tools", "runs"])
    assert pending["tools"]["totals"] == {
        "calls": 12,
        "accepted": 9,
        "rejected": 1,
        "unknown": 2,
        "tool_ms": 1090,
        "tools": 2,
    }
    pending_run = next(
        row for row in pending["runs"]["most_steps"] if row["run_id"] == "running-tools"
    )
    assert pending_run["tool_calls"] == 2
    result = ChatMessage.tool(
        tool_call_id=finished.id,
        name=finished.name,
        content=json.dumps(tool_success({})),
        timing=_timing(started_at, 1000),
        timestamp=started_at + timedelta(seconds=1),
    )
    writer.append_many(
        [result],
        tool_results={
            finished.id: ToolResultFacts("completed", ok=True, invocation_key=invocation)
        },
    )
    complete_run(
        writer,
        _summary(
            "running-tools",
            status=terminal_status,
            start=run_at,
            duration_ms=2000,
        ),
    )
    final = service.report(sections=["tools", "runs"])
    assert {
        key: final["tools"]["totals"][key]
        for key in ("calls", "accepted", "rejected", "unknown", "tool_ms")
    } == {
        "calls": 12,
        "accepted": 10,
        "rejected": 1,
        "unknown": 1,
        "tool_ms": 2090,
    }
    assert (
        next(row for row in final["runs"]["most_steps"] if row["run_id"] == "running-tools")[
            "tool_calls"
        ]
        == 2
    )
    rebuilt = statistics(index=StatisticsIndex(tmp_path / "rebuilt"), clock=_clock)
    assert final == rebuilt.report(sections=["tools", "runs"])
    # The Result crosses the hour boundary; the invocation belongs to its
    # start's report window, even after its outcome and duration settle.
    assert (
        service.report(since=BASE + timedelta(hours=1), sections=["tools"])["tools"]["totals"][
            "calls"
        ]
        == 0
    )


# -- Diagnostics ----------------------------------------------------------------


def test_chat_messages_count_only_visible_steps_while_records_count_every_role(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    tool_call = ToolCall(id="call-read", name="read", arguments={"path": "README.md"})
    _write_session(
        manager,
        "main",
        [
            ChatMessage.user("inspect", timestamp=BASE),
            _assistant(
                model=SONNET,
                at=BASE + timedelta(seconds=1),
                content=None,
                reasoning="I should inspect the file.",
                tool_calls=[tool_call],
            ),
            _assistant(model=SONNET, at=BASE + timedelta(seconds=2), content="   "),
            _assistant(
                model=SONNET,
                at=BASE + timedelta(seconds=3),
                content="I found the cause.",
                tool_calls=[tool_call],
            ),
            ChatMessage.note("background", timestamp=BASE + timedelta(seconds=4)),
            _run_summary(
                status="completed", at=BASE + timedelta(seconds=5), duration_ms=5000, run_id="r1"
            ),
        ],
    )

    roles = statistics(clock=_clock).report(sections=["diagnostics"])["diagnostics"]["roles"]

    assert roles["chat_messages_by_role"] == {"user": 1, "assistant": 1}
    records = roles["session_records_by_role"]
    assert (records["user"], records["assistant"], records["note"], records["run_summary"]) == (
        1,
        3,
        1,
        1,
    )
    assert records["history_edit"] == 0


@pytest.mark.asyncio
async def test_diagnostics_list_data_quality_failed_hours_runaway_and_open_runs(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    address = _runs(
        manager,
        [("loop", "completed", 100, 150)] + [(f"r{i}", "completed", 100, 1) for i in range(3)],
    )
    for run_id in ("r0", "r1", "r2"):
        await _call(ledger, {"reported_cost_usd": 0.01}, address=address, run_id=run_id)
    # Twenty times the median Run cost makes a Run a runaway even with few iterations.
    await _call(ledger, {"reported_cost_usd": 0.2}, address=address, run_id="loop")
    _admit(manager, address, "open")
    await _call(ledger, {"input_tokens": 9, "input_tokens_estimated": True}, model="partial/m")
    overloaded = ProviderError("Provider error: 529", retryable=True)
    overloaded.status_code = 529
    for duration_ms in (1000, 3000):
        await _call(
            ledger,
            None,
            model="flaky/m",
            status="failed",
            failure=overloaded,
            duration_ms=duration_ms,
        )
    await _call(ledger, None, model="other/m", status="cancelled", duration_ms=500)
    service = statistics(usage_recorder=ledger, clock=_clock)

    report = service.report(sections=["usage", "diagnostics"])
    diagnostics = report["diagnostics"]

    # Every request this process recorded has a duration, failed ones included.
    totals = report["usage"]["totals"]
    assert (totals["duration_calls"], totals["avg_duration_ms"]) == (8, round(4500 / 8))
    assert diagnostics["open_runs"] == 1
    assert [row["run_id"] for row in diagnostics["runaway_runs"]] == ["loop"]
    quality = {row["model"]: row for row in diagnostics["data_quality"]}
    assert quality["partial/m"]["unreported_calls"] == 1
    assert quality["partial/m"]["estimated_token_calls"] == 1
    assert quality["partial/m"]["unpriced_calls"] == 1
    assert diagnostics["failed_attempts"] == {
        "total": 3,
        "hours": [
            {
                "hour_start": "2026-06-01T12:00:00.000000Z",
                "calls": 8,
                "failed": 3,
                "models": [{"key": "flaky/m", "count": 2}, {"key": "other/m", "count": 1}],
                "agents": [{"key": "", "count": 3}],
                "classes": [{"key": "server", "count": 2}, {"key": "cancelled", "count": 1}],
            }
        ],
        "by_class": [
            {
                "key": "server",
                "count": 2,
                "duration_calls": 2,
                "avg_duration_ms": 2000,
                "providers": [{"key": "flaky", "count": 2}],
                "models": [{"key": "flaky/m", "count": 2}],
                "http_statuses": [{"key": "529", "count": 2}],
            },
            {
                "key": "cancelled",
                "count": 1,
                "duration_calls": 1,
                "avg_duration_ms": 500,
                "providers": [{"key": "other", "count": 1}],
                "models": [{"key": "other/m", "count": 1}],
                "http_statuses": [],
            },
        ],
    }


def test_compactions_report_distribution_reclaim_strategy_window_and_forks(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    day_one = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
    day_two = datetime(2026, 6, 2, 9, 0, tzinfo=UTC)
    day_three = datetime(2026, 6, 3, 9, 0, tzinfo=UTC)

    source = manager.create("main")
    source.append(_compaction(at=day_one, before=100_000, after=70_000))
    source.append(_compaction(at=day_two, before=90_000, after=30_000))

    fork = asyncio.run(
        manager.fork(SessionAddress(project_id=None, agent_id="main", session_id=source.id))
    )
    fork.append(_compaction(at=day_three, before=95_000, after=25_000))

    second_session_id = _write_session(
        manager,
        "main",
        [
            _compaction(
                at=day_two + timedelta(hours=1),
                before=80_000,
                after=40_000,
                strategy="continuation",
            ),
            _compaction(at=day_three + timedelta(hours=1), before=75_000, after=25_000),
        ],
    )

    report = statistics(clock=_clock).report(
        since=day_two, until=day_three + timedelta(hours=2), sections=["diagnostics"]
    )
    compactions = report["diagnostics"]["compactions"]

    # The fork's inherited source checkpoints are history, not the fork's own activity.
    assert compactions["total_compactions"] == 4
    assert compactions["sessions_with_compactions"] == 3
    assert compactions["average_per_compacted_session"] == pytest.approx(4 / 3)
    assert compactions["p50_per_compacted_session"] == 1.0
    assert compactions["p95_per_compacted_session"] == 2.0
    assert compactions["max_per_session"] == 2
    assert [(row["strategy"], row["compactions"]) for row in compactions["by_strategy"]] == [
        ("summary_tail", 3),
        ("continuation", 1),
    ]
    reclaim = compactions["reclaim"]
    assert (reclaim["observations"], reclaim["total_tokens"]) == (4, 220_000)
    assert (reclaim["average_tokens"], reclaim["p50_tokens"], reclaim["p95_tokens"]) == (
        55_000,
        50_000,
        70_000,
    )
    top = compactions["top_sessions"]
    assert (top[0]["session_id"], top[0]["compactions"]) == (second_session_id, 2)
    assert top[0]["estimated_reclaimed_tokens"] == 90_000
    assert {row["session_id"] for row in top[1:]} == {source.id, fork.id}

    # A missing pair is not a measured zero, even after it leaves the recent list.
    unknown = manager.create("main")
    for session in (unknown, fork):
        session.append(
            ChatMessage.compaction_checkpoint(
                summary="compacted",
                projection=[ChatMessage.user("tail")],
                compacted_token_count=0,
                timestamp=day_three,
            )
        )
    source.append_many(
        [
            _compaction(at=day_three + timedelta(minutes=i), before=200, after=200)
            for i in range(1, 52)
        ]
    )
    report = statistics(clock=_clock).report(since=day_three, sections=["diagnostics"])
    compactions = report["diagnostics"]["compactions"]
    assert all(row["before_tokens"] is not None for row in compactions["recent"])
    assert {
        row["session_id"]: (
            row["reclaim_observations"],
            row["compactions"],
            row["estimated_reclaimed_tokens"],
        )
        for row in compactions["top_sessions"]
    } == {
        unknown.id: (0, 1, 0),
        source.id: (51, 51, 0),
        fork.id: (1, 2, 70_000),
        second_session_id: (1, 1, 50_000),
    }


def test_participant_sessions_with_identical_display_ids_stay_distinct_after_rebuild(
    manager: ChatSessionManager, statistics: StatisticsFactory, index: StatisticsIndex
) -> None:
    service = statistics(index=index, clock=_clock)
    until = BASE + timedelta(hours=1)
    for participant in ("p2", "p1"):
        binding = manager.create_bound_temporary_session(
            SessionAddress(None, f"tmp_{participant}", "ses_shared"),
            owner_name="swarm",
            group_id="swr_a",
            participant_id=participant,
            config={"name": participant, "model": "chat/m"},
        )
        seed_history(
            manager.get(binding.address),
            [
                _assistant(
                    model="chat/m", at=BASE, usage={"input_tokens": 3000, "cache_read_tokens": 2500}
                ),
                _assistant(
                    model="chat/m", at=BASE, usage={"input_tokens": 3000, "cache_read_tokens": 0}
                ),
                _compaction(at=BASE, before=500, after=200),
                _run_summary(status="completed", at=BASE, duration_ms=10, run_id="shared"),
            ],
        )
        # Index p2 first, before p1 enters the participant listing.
        if participant == "p2":
            service.report(since=BASE, until=until)

    report = service.report(since=BASE, until=until)
    compactions = report["diagnostics"]["compactions"]
    assert compactions["sessions_with_compactions"] == 2
    assert compactions["max_per_session"] == 1
    assert [row["compactions"] for row in compactions["top_sessions"]] == [1, 1]
    first = service.run_activity(since=BASE, until=until, limit=1)
    index.discard()
    second = service.run_activity(since=BASE, until=until, limit=1, offset=1)
    assert {run.session_title for run in first.runs + second.runs} == {"p1", "p2"}
    assert service.report(since=BASE, until=until) == report


# -- Session scopes -------------------------------------------------------------


@pytest.mark.asyncio
async def test_fork_counts_only_its_own_activity_never_inherited_history(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    source = manager.create("main")
    source_messages = [
        ChatMessage.user("source work", timestamp=BASE),
        _assistant(
            model=SONNET,
            at=BASE + timedelta(seconds=1),
            usage={"input_tokens": 100, "output_tokens": 20},
        ),
        _tool(
            name="edit",
            at=BASE + timedelta(seconds=2),
            envelope=tool_success({"changed": True}),
            duration_ms=4,
        ),
        ChatMessage.error("source_error", "source failure", timestamp=BASE + timedelta(seconds=3)),
        _run_summary(
            status="completed",
            at=BASE + timedelta(seconds=4),
            duration_ms=1000,
            run_id="source-run",
        ),
    ]
    seed_history(source, source_messages)

    fork = await manager.fork(SessionAddress(None, "main", source.id))
    # The fork inherits the source's history into its current view without
    # writing any of it into its own audit.
    assert fork.load() == []
    fork_messages = [
        ChatMessage.user("fork work", timestamp=BASE + timedelta(minutes=1)),
        _assistant(
            model=SONNET,
            at=BASE + timedelta(minutes=1, seconds=1),
            usage={"input_tokens": 50, "output_tokens": 10},
        ),
        _tool(
            name="edit",
            at=BASE + timedelta(minutes=1, seconds=2),
            envelope=tool_failure("ambiguous_match", "choose one"),
            duration_ms=2,
        ),
        ChatMessage.error(
            "fork_error", "fork failure", timestamp=BASE + timedelta(minutes=1, seconds=3)
        ),
        _run_summary(
            status="failed",
            at=BASE + timedelta(minutes=1, seconds=4),
            duration_ms=500,
            run_id="fork-run",
        ),
    ]
    seed_history(fork, fork_messages)

    report = statistics(usage_recorder=ledger, clock=_clock).report()

    assert report["overview"]["active_sessions"] == 2
    assert report["runs"]["totals"]["completed"] == 1
    assert report["runs"]["totals"]["failed"] == 1
    assert report["usage"]["totals"]["input_tokens"] == 150
    assert report["usage"]["totals"]["output_tokens"] == 30
    assert report["runs"]["errors"]["total"] == 2
    assert report["tools"]["tools"] == [
        {
            "name": "edit",
            "calls": 2,
            "accepted": 1,
            "rejected": 1,
            "rejection_rate": 0.5,
            "p50_ms": 2,
            "p95_ms": 4,
            "max_ms": 4,
            "total_ms": 6,
            "time_share": 1.0,
            "top_codes": [{"code": "ambiguous_match", "count": 1}],
        }
    ]
    assert report["diagnostics"]["roles"]["session_records_by_role"]["user"] == 2


def test_identity_and_project_sessions_count_once_under_distinct_agent_keys(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    # The same bare Agent id and Session id exist as an identity Session and
    # inside a project; they are different Sessions and each counts once.
    for project_id, run_id in ((None, "identity-run"), ("vbot", "project-run")):
        _write_session(
            manager,
            "builder",
            [
                _assistant(model="openai/gpt-5", at=BASE),
                _run_summary(status="completed", at=BASE, duration_ms=100, run_id=run_id),
            ],
            project_id=project_id,
            session_id="shared-session",
        )

    report = statistics(["builder"], projects={"vbot": ["builder"]}, clock=_clock).report()

    assert report["overview"]["active_agents"] == 2
    assert report["overview"]["active_sessions"] == 2
    assert {row["agent_id"]: row["runs"] for row in report["runs"]["agents"]} == {
        "builder": 1,
        "builder@vbot": 1,
    }


def test_an_empty_project_directory_changes_no_figure(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    _write_session(
        manager,
        "main",
        [
            _assistant(
                model="openai/gpt-5", at=BASE, usage={"input_tokens": 10, "output_tokens": 2}
            ),
            _run_summary(
                status="completed", at=BASE + timedelta(seconds=1), duration_ms=300, run_id="r1"
            ),
        ],
    )

    identity_only = statistics(["main"], clock=_clock).report()
    with_projects = statistics(["main"], projects={}, clock=_clock).report()

    assert with_projects == identity_only


# -- Run activity ---------------------------------------------------------------


def test_run_activity_returns_overlapping_runs_with_local_usage(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    checkpoint = _compaction(at=BASE + timedelta(minutes=3), before=2000, after=400)
    checkpoint = replace(
        checkpoint,
        usage={
            **(checkpoint.usage or {}),
            "model_call": {
                "model": "summary/m",
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 30,
                    "output_tokens_estimated": True,
                    "estimated": True,
                },
            },
        },
    )
    session_id = _write_session(
        manager,
        "main",
        [
            _assistant(
                model="openai/gpt-5", at=BASE, usage={"input_tokens": 100, "output_tokens": 20}
            ),
            _assistant(
                model="openai/gpt-5",
                at=BASE + timedelta(minutes=1),
                usage={
                    "input_tokens": 10,
                    "output_tokens": 3,
                    "input_tokens_estimated": True,
                    "output_tokens_estimated": True,
                    "estimated": True,
                },
            ),
            _tool(
                name="read",
                at=BASE + timedelta(minutes=2),
                envelope=tool_success({"text": "ok"}),
                duration_ms=20,
            ),
            checkpoint,
            _run_summary(status="completed", at=BASE, duration_ms=10 * 60 * 1000, run_id="r1"),
            _assistant(
                model="openai/gpt-5",
                at=BASE + timedelta(hours=2),
                usage={"input_tokens": 200, "output_tokens": 30},
            ),
            _run_summary(
                status="completed", at=BASE + timedelta(hours=2), duration_ms=100, run_id="r2"
            ),
        ],
    )

    since, until = BASE + timedelta(minutes=5), BASE + timedelta(minutes=6)
    _write_session(
        manager,
        "main",
        [
            _run_summary(status="completed", at=BASE, duration_ms=300_000, run_id="ends-at-start"),
            _run_summary(status="completed", at=since, duration_ms=0, run_id="instant"),
            _run_summary(status="completed", at=until, duration_ms=1_000, run_id="starts-at-end"),
        ],
    )
    service = statistics()
    report = service.run_activity(since=since, until=until)

    assert report.total_runs == 2
    assert report.truncated is False
    assert [row.run_id for row in report.runs] == ["instant", "r1"]
    assert service.run_activity(since=since, until=since).total_runs == 0
    run = report.runs[1]
    assert run.session_id == session_id
    assert run.run_id == "r1"
    assert run.models == ["openai/gpt-5", "summary/m"]
    assert run.tool_calls == 1
    assert run.measured_input_tokens == 1100
    assert run.measured_output_tokens == 20
    assert run.estimated_input_tokens == 10
    assert run.estimated_output_tokens == 33


@pytest.mark.asyncio
async def test_run_activity_counts_compaction_without_chat_steps(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    checkpoint = _compaction(at=BASE, before=1000, after=200)
    checkpoint = replace(
        checkpoint,
        usage={
            **(checkpoint.usage or {}),
            "model_call": {
                "model": "summary/m",
                "usage": {"input_tokens": 900, "output_tokens": 100},
            },
        },
    )
    _write_session(
        manager,
        "main",
        [
            checkpoint,
            _run_summary(status="completed", at=BASE, duration_ms=1000, run_id="compact"),
        ],
    )
    service = statistics(usage_recorder=ledger, clock=_clock)

    activity = service.run_activity(since=BASE, until=BASE + timedelta(seconds=1))
    [run] = activity.runs
    usage = service.report(sections=["usage"])["usage"]
    assert activity.total_runs == 1
    assert run.models == ["summary/m"]
    assert run.measured_input_tokens == usage["totals"]["input_tokens"] == 900
    assert run.measured_output_tokens == usage["totals"]["output_tokens"] == 100
    assert run.tool_calls == 0
    assert [(row["key"], row["calls"]) for row in usage["breakdowns"]["kind"]] == [
        ("compaction", 1)
    ]


@pytest.mark.parametrize(("runs", "truncated"), [(3, False), (4, True)])
def test_run_activity_returns_the_newest_bounded_runs_with_the_total(
    manager: ChatSessionManager,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
    runs: int,
    truncated: bool,
) -> None:
    monkeypatch.setattr("core.statistics.statistics.MAX_RUN_ACTIVITY", 3)
    _write_session(
        manager,
        "main",
        [
            _run_summary(
                status="completed",
                at=BASE + timedelta(minutes=index),
                duration_ms=1000,
                run_id=f"run-{index}",
            )
            for index in range(runs)
        ],
    )

    service = statistics()
    activity = service.run_activity(since=BASE, until=BASE + timedelta(days=1))
    page = service.run_activity(since=BASE, until=BASE + timedelta(days=1), limit=2, offset=2)
    assert [row.run_id for row in page.runs] == [
        f"run-{index}" for index in range(runs - 3, max(-1, runs - 5), -1)
    ]
    assert page.total_runs == runs and page.truncated == (runs > 4)

    assert activity.total_runs == runs
    assert activity.truncated is truncated
    assert [run.run_id for run in activity.runs] == [
        f"run-{index}" for index in range(runs - 1, runs - 4, -1)
    ]
