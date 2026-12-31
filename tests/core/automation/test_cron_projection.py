"""Tests for the read-only cron schedule projection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from core.automation import _cron_projection as projection_module
from core.automation import _cron_schedule as schedule_module
from core.automation._cron_jobs import ScheduleType
from core.automation.cron import CronJobValidationError, CronService
from core.calendar import CalendarProjection, CalendarService


@pytest.fixture()
def calendar(tmp_path: Any) -> CalendarService:
    return CalendarService(tmp_path, tz="UTC")


@pytest.fixture()
def service(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, calendar: CalendarService
) -> CronService:
    monkeypatch.setattr(
        "core.automation._cron_timing._utc_now", lambda: datetime(2010, 1, 1, tzinfo=UTC)
    )
    return CronService(Mock(), tmp_path, tz="UTC", calendar=calendar)


class TestProjectOccurrences:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("zone", "expression", "reference", "expected"),
        [
            (
                "Europe/Berlin",
                "30 2 * * *",
                "2027-03-28T03:10:00+02:00",
                "2027-03-28T03:30:00+02:00",
            ),
            (
                "Europe/Berlin",
                "30 2 * * *",
                "2027-03-28T03:30:00+02:00",
                "2027-03-29T02:30:00+02:00",
            ),
            (
                "Europe/Berlin",
                "15,30 2,3 * * *",
                "2027-03-28T03:10:00+02:00",
                "2027-03-28T03:15:00+02:00",
            ),
            (
                "Australia/Lord_Howe",
                "15 2 * * *",
                "2027-10-03T02:40:00+11:00",
                "2027-10-03T02:45:00+11:00",
            ),
            (
                "Pacific/Apia",
                "0 12 * * *",
                "2011-12-31T00:10:00+14:00",
                "2011-12-31T12:00:00+14:00",
            ),
        ],
    )
    async def test_a_shifted_gap_fire_is_still_upcoming_after_the_clock_jumped(
        self, service, zone, expression, reference, expected
    ):
        service.set_timezone(zone)
        job = await service.create_job(
            agent_id="joel", prompt="test", schedule_type="cron", cron_expression=expression
        )
        start = datetime.fromisoformat(reference).astimezone(UTC)
        expected_utc = datetime.fromisoformat(expected).astimezone(UTC)
        assert (
            datetime.fromisoformat(service.next_fire_at(job, reference_time=start)) == expected_utc
        )
        # Projection includes its lower bound; exclude it here to match next_fire_at.
        rows = service.project_occurrences(
            start + timedelta(microseconds=1), expected_utc + timedelta(seconds=1)
        ).occurrences
        assert rows[0].fire_at_utc == expected_utc

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remaining", [None, 2])
    @pytest.mark.parametrize(
        ("zone", "expression", "start", "end", "expected"),
        [
            (
                "Europe/Berlin",
                "*/30 * * * *",
                "2026-03-29T00:00:00+00:00",
                "2026-03-29T03:00:00+00:00",
                [
                    f"2026-03-29T{hour:02}:{minute:02}:00+00:00"
                    for hour in range(3)
                    for minute in (0, 30)
                ],
            ),
            (
                "Australia/Lord_Howe",
                "15,30 2 * * *",
                "2026-10-03T15:20:00+00:00",
                "2026-10-03T16:00:00+00:00",
                ["2026-10-03T15:30:00+00:00", "2026-10-03T15:45:00+00:00"],
            ),
            (
                "Pacific/Apia",
                "0 0,12 * * *",
                "2011-12-30T09:55:00+00:00",
                "2011-12-30T23:00:00+00:00",
                ["2011-12-30T10:00:00+00:00", "2011-12-30T22:00:00+00:00"],
            ),
        ],
    )
    async def test_spring_gap_projection_matches_successive_live_fires(
        self, service, monkeypatch, zone, expression, start, end, expected, remaining
    ):
        service.set_timezone(zone)
        job = await service.create_job(
            agent_id="joel",
            prompt="half-hour",
            schedule_type="cron",
            cron_expression=expression,
            remaining_runs=remaining,
        )
        start = datetime.fromisoformat(start)
        end = datetime.fromisoformat(end)
        monkeypatch.setattr("core.automation._cron_timing._utc_now", lambda: start)
        expected = expected[:remaining]
        preview = service.project_occurrences(start, end)
        projected = [row.fire_at_utc for row in preview.occurrences]
        assert not preview.incomplete
        assert projected == [datetime.fromisoformat(item) for item in expected]
        cursor = start - timedelta(microseconds=1)
        live = []
        for _ in expected:
            cursor = datetime.fromisoformat(service.next_fire_at(job, reference_time=cursor))
            live.append(cursor)
        assert live == projected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "day", ["2026-09-10", "2026-03-29", "2026-10-25", "3000-02-01", "9700-02-01"]
    )
    async def test_cron_midnight_includes_start_and_excludes_end(self, service, day):
        service.set_timezone("Europe/Berlin")
        await service.create_job(
            agent_id="joel",
            prompt="midnight",
            schedule_type="cron",
            cron_expression="0 0 * * *",
        )
        start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Europe/Berlin"))
        end = start + timedelta(days=1)
        rows = service.project_occurrences(start.astimezone(UTC), end.astimezone(UTC)).occurrences
        assert [row.fire_at_utc for row in rows] == [start.astimezone(UTC)]
        assert (
            service.project_occurrences(
                start.astimezone(UTC) + timedelta(microseconds=1), end.astimezone(UTC)
            ).occurrences
            == []
        )

    @pytest.mark.asyncio
    async def test_once_job_projects_within_window(self, service: CronService) -> None:
        await service.create_job(
            agent_id="joel",
            prompt="one-shot",
            schedule_type="once",
            run_at="2026-09-10T12:00:00+00:00",
            remaining_runs=1,
        )
        occurrences = service.project_occurrences(
            datetime(2026, 9, 10, tzinfo=UTC), datetime(2026, 9, 11, tzinfo=UTC)
        ).occurrences
        assert [occurrence.fire_at_utc for occurrence in occurrences] == [
            datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
        ]

    @pytest.mark.asyncio
    async def test_once_job_outside_window_is_absent(self, service: CronService) -> None:
        await service.create_job(
            agent_id="joel",
            prompt="one-shot",
            schedule_type="once",
            run_at="2026-09-10T12:00:00+00:00",
            remaining_runs=1,
        )
        occurrences = service.project_occurrences(
            datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 9, 2, tzinfo=UTC)
        ).occurrences
        assert occurrences == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "created_at",
        ["2026-09-02T08:59:59+00:00", "2026-09-02T09:00:00+00:00", "2026-09-02T09:00:01+00:00"],
    )
    async def test_cron_expression_projects_local_schedule(
        self, service: CronService, monkeypatch: pytest.MonkeyPatch, created_at: str
    ) -> None:
        created = datetime.fromisoformat(created_at)
        monkeypatch.setattr("core.automation._cron_timing._utc_now", lambda: created)
        await service.create_job(
            agent_id="joel",
            prompt="check mail",
            schedule_type="cron",
            cron_expression="0 9 * * *",
            remaining_runs=1,
        )
        start = datetime(2026, 9, 1, tzinfo=UTC)
        end = datetime(2026, 9, 4, tzinfo=UTC)
        projection = service.projection()
        preview = projection.project_occurrences(start, end)
        occurrences = preview.occurrences
        expected = [datetime(2026, 9, day, 9, tzinfo=UTC) for day in (2, 3)]
        assert [row.fire_at_utc for row in occurrences] == [
            tick for tick in expected if tick >= created
        ][:1]
        assert not preview.incomplete
        assert all(row.schedule_type == "cron" for row in occurrences)
        monkeypatch.setattr(projection_module, "MAX_PREVIEW_STEPS", 0)
        before_creation = projection.project_occurrences(start, created)
        assert before_creation.occurrences == []
        assert not before_creation.incomplete

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("period", "first_index", "hours", "expected_indices"),
        [
            (3600, 24, 3, [24, 25, 26]),
            (5000 * 365 * 86400, 1, 24, [1]),
            (5000 * 365 * 86400, 0, 24, []),
        ],
    )
    async def test_interval_projects_from_anchor(
        self,
        service: CronService,
        period: int,
        first_index: int,
        hours: int,
        expected_indices: list[int],
    ) -> None:
        anchor = datetime(2026, 9, 1, tzinfo=UTC)
        await service.create_job(
            agent_id="joel",
            prompt="interval job",
            schedule_type="interval",
            interval_seconds=period,
            interval_anchor_at=anchor.isoformat(),
        )
        start = anchor + timedelta(seconds=first_index * period)
        preview = service.project_occurrences(start, start + timedelta(hours=hours))
        assert [occurrence.fire_at_utc for occurrence in preview.occurrences] == [
            anchor + timedelta(seconds=index * period) for index in expected_indices
        ]
        assert not preview.incomplete

    @pytest.mark.asyncio
    async def test_paused_and_terminal_jobs_do_not_project(self, service: CronService) -> None:
        await service.create_job(
            agent_id="joel",
            prompt="paused",
            schedule_type="cron",
            cron_expression="0 9 * * *",
            status="paused",
        )
        await service.create_job(
            agent_id="joel",
            prompt="exhausted",
            schedule_type="cron",
            cron_expression="0 10 * * *",
            remaining_runs=0,
        )
        assert (
            service.project_occurrences(
                datetime(2026, 9, 2, tzinfo=UTC), datetime(2026, 9, 3, tzinfo=UTC)
            ).occurrences
            == []
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("schedule_type", ["interval", "cron"])
    @pytest.mark.parametrize("now_minute", [0, 30])
    @pytest.mark.parametrize("window_hour", [0, 1, 2, 3, 24])
    async def test_future_ticks_respect_remaining_runs(
        self,
        service: CronService,
        monkeypatch: pytest.MonkeyPatch,
        schedule_type: ScheduleType,
        now_minute: int,
        window_hour: int,
    ) -> None:
        origin = datetime(2026, 9, 10, tzinfo=UTC)
        monkeypatch.setattr(
            "core.automation._cron_timing._utc_now", lambda: origin + timedelta(minutes=now_minute)
        )
        await service.create_job(
            agent_id="joel",
            prompt="limited",
            schedule_type=schedule_type,
            cron_expression="0 * * * *" if schedule_type == "cron" else None,
            interval_seconds=3600 if schedule_type == "interval" else None,
            interval_anchor_at=origin.isoformat() if schedule_type == "interval" else None,
            remaining_runs=2,
        )
        start = origin + timedelta(hours=window_hour)
        preview = service.project_occurrences(start, start + timedelta(days=1))
        first = 0 if schedule_type == "cron" and now_minute == 0 else 1
        assert [occurrence.fire_at_utc for occurrence in preview.occurrences] == [
            origin + timedelta(hours=hour)
            for hour in range(first, first + 2)
            if hour >= window_hour
        ]
        assert not preview.incomplete

    @pytest.mark.asyncio
    @pytest.mark.parametrize("schedule_type", ["interval", "cron"])
    @pytest.mark.parametrize("elapsed_hours", [0, 12, 24])
    async def test_historical_ticks_do_not_consume_remaining_runs(
        self,
        service: CronService,
        monkeypatch: pytest.MonkeyPatch,
        elapsed_hours: int,
        schedule_type: ScheduleType,
    ) -> None:
        window_start = datetime(2026, 9, 10, tzinfo=UTC)
        now = window_start + timedelta(hours=elapsed_hours)
        monkeypatch.setattr(
            "core.automation._cron_timing._utc_now", lambda: window_start - timedelta(days=1)
        )
        await service.create_job(
            agent_id="joel",
            prompt="limited",
            schedule_type=schedule_type,
            cron_expression="0 * * * *" if schedule_type == "cron" else None,
            interval_seconds=3600 if schedule_type == "interval" else None,
            interval_anchor_at="2026-09-01T00:00:00+00:00" if schedule_type == "interval" else None,
            remaining_runs=2,
        )

        monkeypatch.setattr("core.automation._cron_timing._utc_now", lambda: now)
        preview = service.project_occurrences(window_start, window_start + timedelta(days=1))

        assert [occurrence.fire_at_utc for occurrence in preview.occurrences] == [
            window_start + timedelta(hours=hour) for hour in range(min(elapsed_hours + 2, 24))
        ]
        assert not preview.incomplete

        projection = service.projection()
        [job] = projection.jobs
        job.remaining_runs = 1
        upcoming = now + timedelta(hours=1)
        for start, progress in ((now, now), (upcoming, now + timedelta(minutes=20))):
            job.last_completed_at = progress.isoformat()
            preview = projection.project_occurrences(start, upcoming + timedelta(hours=1))
            assert [row.fire_at_utc for row in preview.occurrences] == [
                tick for tick in (now, upcoming) if tick >= start
            ]
            assert not preview.incomplete

    @pytest.mark.asyncio
    async def test_projection_is_sorted_and_sorted_by_fire_time(self, service: CronService) -> None:
        await service.create_job(
            agent_id="joel",
            prompt="late",
            schedule_type="once",
            run_at="2026-09-02T18:00:00+00:00",
            remaining_runs=1,
        )
        await service.create_job(
            agent_id="joel",
            prompt="early",
            schedule_type="once",
            run_at="2026-09-02T06:00:00+00:00",
            remaining_runs=1,
        )
        occurrences = service.project_occurrences(
            datetime(2026, 9, 2, tzinfo=UTC), datetime(2026, 9, 3, tzinfo=UTC)
        ).occurrences
        fire_times = [occurrence.fire_at_utc for occurrence in occurrences]
        assert fire_times == sorted(fire_times)
        assert [occurrence.name for occurrence in occurrences] == ["early", "late"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("schedule_type", ["interval", "cron", "event"])
    @pytest.mark.parametrize("count", [500, 501])
    async def test_caps_occurrences_per_job(
        self,
        service: CronService,
        calendar: CalendarService,
        schedule_type: ScheduleType,
        count: int,
    ) -> None:
        start = datetime(2026, 9, 2, tzinfo=UTC)
        event = calendar.create_event(
            title="Daily", start=start.isoformat(), rrule=f"FREQ=DAILY;COUNT={count}"
        )
        await service.create_job(
            agent_id="joel",
            prompt="daily",
            schedule_type=schedule_type,
            interval_seconds=86400 if schedule_type == "interval" else None,
            interval_anchor_at="2026-09-01T00:00:00+00:00" if schedule_type == "interval" else None,
            cron_expression="0 0 * * *" if schedule_type == "cron" else None,
            event_id=event.id if schedule_type == "event" else None,
            event_edge="start" if schedule_type == "event" else None,
        )
        preview = service.project_occurrences(start, start + timedelta(days=count))
        assert len(preview.occurrences) == 500
        assert preview.incomplete is (count > 500)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("days_ahead", [0, 730])
    @pytest.mark.parametrize("remaining", [2, 4, 1_000_000])
    async def test_counting_a_future_budget_is_bounded_and_keeps_only_proven_rows(
        self,
        service: CronService,
        monkeypatch: pytest.MonkeyPatch,
        days_ahead: int,
        remaining: int,
    ) -> None:
        now = datetime(2026, 9, 2, tzinfo=UTC)
        monkeypatch.setattr("core.automation._cron_timing._utc_now", lambda: now)
        monkeypatch.setattr(projection_module, "MAX_PREVIEW_STEPS_PER_JOB", 4)
        job = await service.create_job(
            agent_id="joel",
            prompt="limited",
            schedule_type="cron",
            cron_expression="* * * * *",
            remaining_runs=remaining,
        )
        calls = 0
        next_tick = schedule_module._next_cron_fire_local

        def counted(*args: Any) -> datetime:
            nonlocal calls
            calls += 1
            return next_tick(*args)

        monkeypatch.setattr(schedule_module, "_next_cron_fire_local", counted)
        projection = service.projection()
        # The preview uses its captured clock even after the live clock advances.
        monkeypatch.setattr(
            "core.automation._cron_timing._utc_now", lambda: now + timedelta(days=1)
        )
        start = now + timedelta(days=days_ahead)
        preview = projection.project_occurrences(start, start + timedelta(hours=1))
        assert calls == min(remaining, 4)
        # A second window still spends its own work budget on the shared ticks.
        assert projection.project_occurrences(start, start + timedelta(hours=2)) == preview
        assert calls == min(remaining, 4)
        assert preview.incomplete is (remaining > 4)
        assert [row.fire_at_utc for row in preview.occurrences] == (
            [now + timedelta(minutes=minute) for minute in range(min(remaining, 4))]
            if days_ahead == 0
            else []
        )
        assert service.get_job(job.id).remaining_runs == remaining

    @pytest.mark.asyncio
    async def test_shared_work_cap_preserves_other_jobs_and_cheap_schedules(
        self,
        service: CronService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        now = datetime(2026, 9, 2, tzinfo=UTC)
        monkeypatch.setattr("core.automation._cron_timing._utc_now", lambda: now)
        monkeypatch.setattr(projection_module, "MAX_PREVIEW_STEPS", 5)
        monkeypatch.setattr(projection_module, "MAX_PREVIEW_STEPS_PER_JOB", 3)
        jobs = [
            await service.create_job(
                agent_id="joel",
                prompt="minute",
                schedule_type="cron",
                cron_expression="* * * * *",
            )
            for _ in range(3)
        ]
        once = await service.create_job(
            agent_id="joel",
            prompt="once",
            schedule_type="once",
            run_at=(now + timedelta(minutes=30)).isoformat(),
        )
        interval = await service.create_job(
            agent_id="joel",
            prompt="hourly",
            schedule_type="interval",
            interval_seconds=3600,
        )
        calls = 0
        next_tick = schedule_module._next_cron_fire_local

        def counted(*args: Any) -> datetime:
            nonlocal calls
            calls += 1
            return next_tick(*args)

        monkeypatch.setattr(schedule_module, "_next_cron_fire_local", counted)
        preview = service.project_occurrences(now, now + timedelta(hours=2))
        assert preview.incomplete
        assert preview.incomplete_reason == "limit"
        assert calls == 5
        assert [sum(row.job_id == job.id for row in preview.occurrences) for job in jobs] == [
            3,
            2,
            0,
        ]
        assert {row.job_id for row in preview.occurrences} >= {once.id, interval.id}

    @pytest.mark.asyncio
    async def test_event_preview_limits_candidates_and_sorts_known_end_times(
        self,
        service: CronService,
        calendar: CalendarService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        start = datetime(2026, 9, 2, tzinfo=UTC)
        event = calendar.create_event(
            title="Daily", start=start.isoformat(), rrule="FREQ=DAILY;COUNT=100"
        )
        first = next(calendar.iter_occurrences(event, start))
        await calendar.update_occurrence(first.id, end=(start + timedelta(days=9)).isoformat())
        await service.create_job(
            agent_id="joel",
            prompt="event end",
            schedule_type="event",
            event_id=event.id,
            event_edge="end",
        )
        monkeypatch.setattr(projection_module, "MAX_PREVIEW_STEPS_PER_JOB", 2)
        candidates = 0
        iterate = CalendarProjection.iter_occurrences

        def counted(self: CalendarProjection, *args: Any):
            nonlocal candidates
            for occurrence in iterate(self, *args):
                candidates += 1
                yield occurrence

        monkeypatch.setattr(CalendarProjection, "iter_occurrences", counted)
        preview = service.project_occurrences(start, start + timedelta(days=30))
        assert candidates == 2
        assert preview.incomplete
        assert [row.fire_at_utc for row in preview.occurrences] == [
            start + timedelta(days=1, hours=1),
            start + timedelta(days=9),
        ]

    def test_rejects_inverted_window(self, service: CronService) -> None:
        with pytest.raises(CronJobValidationError):
            service.project_occurrences(
                datetime(2026, 9, 2, tzinfo=UTC), datetime(2026, 9, 1, tzinfo=UTC)
            )
