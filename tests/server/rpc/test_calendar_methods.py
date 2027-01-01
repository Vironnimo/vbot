"""Calendar RPCs: the window projection and event mutations."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.automation import CronPreview
from core.automation.cron import CronOccurrence, CronStorageError
from core.calendar import BoundJob, CalendarService, CalendarStorageError, CalendarSyncError
from server._app_lifecycle import _register_calendar_change_bridge
from server.events import ServerEventBus
from tests.server.rpc_test_support import resource_changes, rpc_error, rpc_result

JsonObject = dict[str, Any]
_CALENDAR_CHANGED = {"kind": "calendar"}
_WEEKLY_STANDUP = {
    "title": "Standup",
    "start": "2026-08-31T09:00:00",
    "end": "2026-08-31T09:30:00",
    "description": "Status round.",
    "location": "Hall",
    "rrule": "FREQ=WEEKLY;BYDAY=MO",
}


@pytest.fixture()
def state(tmp_path: Path) -> SimpleNamespace:
    cron_service = Mock()
    cron_service.project_occurrences.return_value = CronPreview([], False)
    cron_service.load_projection = AsyncMock()
    cron_service.projection.return_value = cron_service
    state = SimpleNamespace(
        runtime=SimpleNamespace(
            calendar_service=CalendarService(tmp_path, tz="Europe/Berlin"),
            cron_service=cron_service,
        ),
        event_bus=ServerEventBus(),
        agent_delete_lock=asyncio.Lock(),
    )
    _register_calendar_change_bridge(state)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("incomplete", [False, True])
async def test_calendar_window_returns_event_and_cron_layers(
    state: SimpleNamespace, incomplete: bool
) -> None:
    service = state.runtime.calendar_service
    service.create_event(title="Zahnarzt", start="2026-09-03T15:00:00+02:00")
    state.runtime.cron_service.project_occurrences.return_value = CronPreview(
        [
            CronOccurrence(
                job_id="job-1",
                name="Check mail",
                fire_at_utc=datetime(2026, 9, 3, 9, 0, tzinfo=UTC),
                schedule_type="cron",
            ),
            CronOccurrence(
                job_id="job-2",
                name="Prepare",
                fire_at_utc=datetime(2026, 9, 7, 6, 30, tzinfo=UTC),
                schedule_type="event",
                event_id="evt_x",
                occurrence_id="evt_x_20260907T0900",
            ),
        ],
        incomplete,
        "storage" if incomplete else None,
    )

    window = await rpc_result(
        state, "calendar.window", **{"from": "2026-09-01", "to": "2026-09-30"}
    )

    [occurrence] = window["occurrences"]
    assert occurrence == {
        "id": occurrence["event_id"],
        "event_id": occurrence["event_id"],
        "kind": "event",
        "title": "Zahnarzt",
        "description": None,
        "location": None,
        "all_day": False,
        "recurring": False,
        "start": "2026-09-03T15:00:00",
        "end": "2026-09-03T16:00:00",
        "start_utc": "2026-09-03T13:00:00+00:00",
        "end_utc": "2026-09-03T14:00:00+00:00",
        "original_start": None,
        "overridden": False,
        "timezone": "Europe/Berlin",
    }
    assert len(window["events"]) == 1
    assert window["cron"] == [
        {
            "job_id": "job-1",
            "name": "Check mail",
            "fire_at": "2026-09-03T09:00:00+00:00",
            "schedule_type": "cron",
            "event_id": None,
            "occurrence_id": None,
        },
        # A job bound to an event names the occurrence it is due for.
        {
            "job_id": "job-2",
            "name": "Prepare",
            "fire_at": "2026-09-07T06:30:00+00:00",
            "schedule_type": "event",
            "event_id": "evt_x",
            "occurrence_id": "evt_x_20260907T0900",
        },
    ]
    assert window["system_timezone"] == service.system_timezone_name()
    assert window["cron_incomplete"] is incomplete
    assert window.get("cron_incomplete_reason") == ("storage" if incomplete else None)
    assert window["calendar_incomplete"] is False

    # An undecided job may yield no rows; the status still belongs to the window.
    state.runtime.cron_service.project_occurrences.return_value = CronPreview(
        [], incomplete, "limit" if incomplete else None
    )
    empty = await rpc_result(state, "calendar.window", **{"from": "2026-09-01", "to": "2026-09-30"})
    assert empty["cron"] == []
    assert empty["cron_incomplete"] is incomplete
    assert empty.get("cron_incomplete_reason") == ("limit" if incomplete else None)
    assert empty["occurrences"] == window["occurrences"]


@pytest.mark.asyncio
async def test_calendar_window_keeps_both_parts_of_a_day_across_midnight_rollback(
    state: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.automation import _cron_timing
    from tests.core.automation.cron_test_support import make_service

    zone = "Antarctica/Casey"
    service = state.runtime.calendar_service
    service.set_timezone(zone)
    monkeypatch.setattr(_cron_timing, "_utc_now", lambda: datetime(2010, 3, 2, tzinfo=UTC))
    cron, _ = make_service(tmp_path, calendar=service, tz=zone)
    state.runtime.cron_service = cron
    # At 15:00 UTC the clock went from March 5 01:59:59 to March 4 23:00.
    for hour in (12, 13, 15, 16):
        at = f"2010-03-04T{hour}:00Z"
        service.create_event(title=str(hour), start=at, kind="reminder", timezone="UTC")
        await cron.create_job(
            agent_id="agent-one", name=str(hour), prompt="Check", schedule_type="once", run_at=at
        )
    for name, start, end in (
        ("late", "15:15", "15:45"),
        ("early", "13:30", "15:00"),
        ("both", "12:55", "15:05"),
    ):
        service.create_event(
            title=name, start=f"2010-03-04T{start}Z", end=f"2010-03-04T{end}Z", timezone="UTC"
        )
    service.create_event(title="all day", start="2010-03-05")
    for lower, upper, spans, points in (
        ("2010-03-04", "2010-03-04", ["both", "late"], ["12", "15"]),
        ("2010-03-05", "2010-03-05", ["both", "early", "all day"], ["13", "16"]),
        ("2010-03-04T13:00Z", "2010-03-04T15:00Z", ["both", "early", "all day"], ["13"]),
    ):
        window = await rpc_result(state, "calendar.window", **{"from": lower, "to": upper})
        assert sorted(row["title"] for row in window["occurrences"]) == sorted(spans + points)
        assert [row["name"] for row in window["cron"]] == points
        assert not window["calendar_incomplete"] and not window["cron_incomplete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [500, 501])
async def test_calendar_window_reports_an_event_cut_off(state: SimpleNamespace, count: int) -> None:
    state.runtime.calendar_service.create_event(
        title="Hourly",
        start="2026-11-01T00:00:00",
        end="2026-11-01T00:30:00",
        rrule=f"FREQ=DAILY;COUNT={count};BYHOUR={','.join(map(str, range(24)))}",
    )
    window = await rpc_result(
        state, "calendar.window", **{"from": "2026-11-01", "to": "2026-12-12"}
    )
    assert len(window["occurrences"]) == 500
    assert window["calendar_incomplete"] is (count > 500)
    assert window.get("calendar_incomplete_reason") == ("limit" if count > 500 else None)
    assert window["cron_incomplete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("document", ["broken", '{"format_version":2,"events":[null]}'])
async def test_calendar_window_identifies_unavailable_storage(
    state: SimpleNamespace, tmp_path: Path, document: str
) -> None:
    directory = tmp_path / "calendar"
    directory.mkdir()
    (directory / "events.json").write_bytes(document.encode())
    window = await rpc_result(
        state, "calendar.window", **{"from": "2026-11-01", "to": "2026-11-02"}
    )
    assert window["calendar_incomplete"] and window["calendar_incomplete_reason"] == "storage"
    assert window["cron_incomplete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("timezone", [None, "America/New_York"])
async def test_calendar_event_create_update_delete_roundtrip(
    state: SimpleNamespace, timezone: str | None
) -> None:
    # Deleting an event deletes the cron jobs bound to it and reports them.
    event_jobs = SimpleNamespace(
        check_event_change=AsyncMock(),
        event_deleted=AsyncMock(return_value=(BoundJob("cron_1", "Prepare"),)),
    )
    state.runtime.calendar_service.bind_event_jobs(event_jobs)
    fields = {**_WEEKLY_STANDUP, **({"timezone": timezone} if timezone else {})}
    created = await rpc_result(state, "calendar.create", **fields)
    event_id = created["event"]["id"]
    updated = await rpc_result(
        state,
        "calendar.update",
        id=event_id,
        title="Daily",
        location=None,
        rrule="FREQ=DAILY",
        timezone="Asia/Tokyo",
    )
    await rpc_result(state, "calendar.update", id=event_id, title="Daily")
    deleted = await rpc_result(state, "calendar.delete", id=event_id)

    event = created["event"]
    assert (event["start"], event["end"], event["tz_name"]) == (
        "2026-08-31T09:00:00",
        "2026-08-31T09:30:00",
        timezone or "Europe/Berlin",
    )
    assert (event["description"], event["location"], event["rrule"]) == (
        "Status round.",
        "Hall",
        "FREQ=WEEKLY;BYDAY=MO",
    )
    assert (event["recurring"], event["all_day"], event["exdates"], event["overrides"]) == (
        True,
        False,
        [],
        {},
    )
    changed = updated["event"]
    assert (changed["start"], changed["tz_name"]) == (event["start"], "Asia/Tokyo")
    assert (changed["title"], changed["location"], changed["rrule"]) == (
        "Daily",
        None,
        "FREQ=DAILY",
    )
    assert deleted == {
        "id": event_id,
        "deleted": True,
        "cron_jobs": [{"id": "cron_1", "name": "Prepare"}],
    }
    assert state.runtime.calendar_service.list_events() == []
    assert resource_changes(state) == [_CALENDAR_CHANGED] * 3


@pytest.mark.asyncio
async def test_unavailable_jobs_block_occurrence_changes_but_not_event_deletion(
    state: SimpleNamespace,
) -> None:
    service = state.runtime.calendar_service
    service.bind_event_jobs(
        SimpleNamespace(
            check_event_change=AsyncMock(side_effect=CronStorageError("private-path")),
            event_deleted=AsyncMock(side_effect=CronStorageError("private-path")),
        )
    )
    event = service.create_event(**_WEEKLY_STANDUP)
    item_id = f"{event.id}_20260914T0900"
    refused = await rpc_error(state, "calendar.delete", id=item_id)
    assert "data" not in refused and "private-path" not in refused["message"]
    assert service.get_occurrence(item_id).event_id == event.id
    partial = await rpc_error(state, "calendar.delete", id=event.id)
    assert partial["data"] == {"id": event.id, "deleted": True}
    assert service.list_events() == [] and "private-path" not in partial["message"]


@pytest.mark.asyncio
async def test_occurrence_id_changes_or_removes_one_occurrence(state: SimpleNamespace) -> None:
    created = await rpc_result(state, "calendar.create", **_WEEKLY_STANDUP)
    event_id = created["event"]["id"]

    moved = await rpc_result(
        state,
        "calendar.update",
        id=f"{event_id}_20260907T0900",
        title="Planning",
        start="2026-09-08T14:00:00",
    )
    removed = await rpc_result(state, "calendar.delete", id=f"{event_id}_20260914T0900")

    occurrence = moved["occurrence"]
    assert (occurrence["id"], occurrence["title"], occurrence["start"], occurrence["end"]) == (
        f"{event_id}_20260907T0900",
        "Planning",
        "2026-09-08T14:00:00",
        "2026-09-08T14:30:00",
    )
    assert (occurrence["original_start"], occurrence["overridden"]) == (
        "2026-09-07T09:00:00",
        True,
    )
    assert moved["event"]["overrides"] == {
        "2026-09-07T09:00:00": {
            "title": "Planning",
            "start": "2026-09-08T14:00:00",
            "end": "2026-09-08T14:30:00",
            "start_utc": "2026-09-08T12:00:00+00:00",
            "end_utc": "2026-09-08T12:30:00+00:00",
        }
    }
    assert removed["deleted"] is True
    assert removed["event"]["exdates"] == ["2026-09-14T09:00:00"]
    window = await rpc_result(
        state, "calendar.window", **{"from": "2026-08-31", "to": "2026-09-21"}
    )
    assert [item["start"] for item in window["occurrences"]] == [
        "2026-08-31T09:00:00",
        "2026-09-08T14:00:00",
        "2026-09-21T09:00:00",
    ]
    assert resource_changes(state) == [_CALENDAR_CHANGED] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "code", "named"),
    [
        (
            "calendar.create",
            {"title": "X", "start": "2026-09-03", "rrule": "FREQ=HOURLY"},
            "domain_error",
            "FREQ must be",
        ),
        (
            "calendar.create",
            {"title": "X", "start": "2026-09-03", "description": 5},
            "invalid_request",
            "params.description",
        ),
        ("calendar.window", {}, "invalid_request", "from"),
        (
            "calendar.window",
            {"from": "2026-09-01", "to": "2026-09-02", "bogus": 1},
            "invalid_request",
            "bogus",
        ),
        ("calendar.update", {"id": "missing", "title": "X"}, "domain_error", "not found"),
        (
            "calendar.update",
            {"id": "{series}_20260914T0900", "rrule": "FREQ=DAILY"},
            "invalid_request",
            "params.rrule",
        ),
        (
            "calendar.update",
            {"id": "{series}_20260915T0900", "title": "Y"},
            "domain_error",
            "not found",
        ),
        ("calendar.delete", {"id": "{series}", "title": "Y"}, "invalid_request", "title"),
        ("calendar.delete", {"id": "{series}_20260915T0900"}, "domain_error", "not found"),
        (
            "calendar.add_exdate",
            {"id": "{series}", "occurrence_start": "2026-09-14T09:00:00"},
            "method_not_found",
            "",
        ),
    ],
)
async def test_calendar_refusals_change_nothing(
    state: SimpleNamespace, method: str, params: JsonObject, code: str, named: str
) -> None:
    service: CalendarService = state.runtime.calendar_service
    series = service.create_event(title="X", start="2026-09-07T09:00:00", rrule="FREQ=WEEKLY")
    before = [event.to_dict() for event in service.list_events()]
    notices_before = resource_changes(state)
    params = {
        key: value.replace("{series}", series.id) if isinstance(value, str) else value
        for key, value in params.items()
    }

    error = await rpc_error(state, method, **params)

    assert error["code"] == code
    assert named in error["message"]
    assert [event.to_dict() for event in service.list_events()] == before
    assert resource_changes(state) == notices_before


@pytest.mark.asyncio
async def test_reminder_creation_and_conversion_preserve_the_job(
    state: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.core.automation.cron_test_support import fail_cron_sync, make_service

    service = state.runtime.calendar_service
    cron, _ = make_service(tmp_path, calendar=service, tz="Europe/Berlin")
    state.runtime.cron_service = cron
    params = {"title": "Call", "start": "2032-01-15", "kind": "reminder", "target": "main"}
    with monkeypatch.context() as patch:
        fail_cron_sync(patch, tmp_path)
        created = await rpc_result(state, "calendar.create", **params)
    assert created["durability_warning"] and "private-path" not in str(created)
    event = created["event"]
    assert event["start"] == event["end"] and event["kind"] == "reminder"
    [notification] = cron.list_jobs(event_id=event["id"])
    assert notification.event_offset_minutes == 0
    job = await cron.create_job(
        agent_id="main",
        name="Invoice",
        prompt="Send the invoice reminder.",
        schedule_type="cron",
        cron_expression="0 10 15 * *",
    )
    jobs = (await rpc_result(state, "automation.list"))["jobs"]
    offered = next(item for item in jobs if item["id"] == job.id)
    assert offered["reminder_fixed_timezone"] == "Europe/Berlin"
    confirmation = {"id": job.id, "expected_reminder_revision": offered["reminder_revision"]}
    for expression, zone in [
        ("0 10 * * *", "Europe/Berlin"),
        (job.cron_expression, "Europe/Paris"),  # Same UTC instant, different fixed zone.
    ]:
        current = await cron.update_job(job.id, cron_expression=expression)
        service.set_timezone(zone)
        cron.set_timezone(zone)
        stale = await rpc_error(state, "automation.convert_to_reminder", **confirmation)
        assert stale["code"] == "settings_conflict"
        assert cron.get_job(job.id) == current and len(service.list_events()) == 1
    service.set_timezone("Europe/Berlin")
    cron.set_timezone("Europe/Berlin")
    result = await rpc_result(state, "automation.convert_to_reminder", **confirmation)
    assert result["event"]["tz_name"] == offered["reminder_fixed_timezone"]
    assert result["event"]["rrule"] == "FREQ=MONTHLY;BYMONTHDAY=15"
    assert result["event"]["kind"] == "reminder"
    assert result["job"]["id"] == job.id and result["job"]["prompt"] == job.prompt
    assert (await rpc_result(state, "automation.convert_to_reminder", id=job.id)) == result
    assert len(service.list_events()) == 2
    paused = await cron.create_job(
        agent_id="main",
        prompt="Weekdays",
        schedule_type="cron",
        cron_expression="15 8 * * MON-FRI",
        status="paused",
    )
    with monkeypatch.context() as patch:
        fail_cron_sync(patch, tmp_path)
        converted = await rpc_result(state, "automation.convert_to_reminder", id=paused.id)
    assert converted["durability_warning"] and converted["job"]["id"] == paused.id
    assert converted["job"]["status"] == "paused"
    assert converted["event"]["rrule"] == "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
    for extra in (
        {"cron_expression": "*/5 * * * *"},
        {"cron_expression": "0 10 * * *", "remaining_runs": 2},
        {"cron_expression": "0 10 1 * 1"},
    ):
        skipped = await cron.create_job(
            agent_id="main", prompt="Review.", schedule_type="cron", **extra
        )
        await rpc_error(state, "automation.convert_to_reminder", id=skipped.id)
        assert cron.get_job(skipped.id) == skipped
    assert len(service.list_events()) == 3
    service.set_timezone("America/New_York")
    cron.set_timezone("America/New_York")
    assert service.get_event(result["event"]["id"]).tz_name == offered["reminder_fixed_timezone"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "eligible"),
    [
        ("9000-12-31T22:59:00Z", True),
        ("9000-12-31T23:00:00Z", False),  # Already January in the event zone.
        ("9999-12-31T23:00:00Z", False),
    ],
)
async def test_reminder_conversion_checks_calendar_year_in_the_event_zone(
    state: SimpleNamespace, tmp_path: Path, start: str, eligible: bool
) -> None:
    from tests.core.automation.cron_test_support import make_service

    service = state.runtime.calendar_service
    cron, _ = make_service(tmp_path, calendar=service, tz="Europe/Berlin")
    state.runtime.cron_service = cron
    job = await cron.create_job(agent_id="main", prompt="Call", schedule_type="once", run_at=start)
    [offered] = (await rpc_result(state, "automation.list"))["jobs"]
    assert offered["can_convert_to_reminder"] is eligible
    assert "reminder_fixed_timezone" not in offered
    if eligible:
        converted = await rpc_result(state, "automation.convert_to_reminder", id=job.id)
        assert converted["event"]["start"] == "9000-12-31T23:59:00"
    else:
        await rpc_error(state, "automation.convert_to_reminder", id=job.id)
        assert cron.get_job(job.id) == job
        assert not service.list_events()


@pytest.mark.asyncio
async def test_invalid_reminder_leaves_both_catalogs_unchanged(
    state: SimpleNamespace, tmp_path: Path
) -> None:
    from tests.core.automation.cron_test_support import make_service

    service = state.runtime.calendar_service
    cron, _ = make_service(tmp_path, calendar=service)
    state.runtime.cron_service = cron
    await rpc_error(
        state,
        "calendar.create",
        title="Past",
        start="2000-01-01",
        reminder_minutes=[60, 0],
        target="main",
    )
    assert service.list_events() == [] and cron.list_jobs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failures", "after_replace"),
    [(1, False), (2, False), (2, True)],
    ids=["immediate", "later", "recovery-flush"],
)
async def test_reminder_final_write_recovery_reports_the_saved_id_and_wakes_consumers(
    state: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
    after_replace: bool,
) -> None:
    from tests.core.automation.cron_test_support import make_service

    service = state.runtime.calendar_service
    cron, _ = make_service(tmp_path, calendar=service)
    state.runtime.cron_service = cron
    write = service._write_events
    remaining_failures = failures

    def fail_promotion(*args: Any, **kwargs: Any) -> None:
        nonlocal remaining_failures
        if "pending_event" not in kwargs and remaining_failures:
            remaining_failures -= 1
            if after_replace and not remaining_failures:
                write(*args, **kwargs)
                raise CalendarSyncError("Directory sync failed")
            raise CalendarStorageError("temporarily unavailable")
        write(*args, **kwargs)

    monkeypatch.setattr(service, "_write_events", fail_promotion)
    params = {"title": "Call", "start": "2032-01-15", "kind": "reminder", "target": "main"}
    await cron.start()
    try:
        if failures == 1:
            event_id = (await rpc_result(state, "calendar.create", **params))["event"]["id"]
        else:
            error = await rpc_error(state, "calendar.create", **params)
            [bound] = cron.list_jobs()
            event_id = bound.event_id
            assert (
                event_id and event_id in error["message"] and "Cannot confirm" in error["message"]
            )
            assert service.list_events() == []
            monkeypatch.setattr("core.calendar.service.monotonic", lambda: float("inf"))
        changes = len(resource_changes(state, "calendar"))
        window = await rpc_result(
            state, "calendar.window", **{"from": "2032-01-15", "to": "2032-01-16"}
        )
        assert [item["id"] for item in window["events"]] == [event_id]
        assert len(resource_changes(state, "calendar")) == (1 if failures == 1 else changes + 1)
        [job] = cron.list_jobs()
        assert job.event_id == event_id and not cron._job_tasks[job.id].done()
    finally:
        await cron.aclose()
