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
from core.automation.cron import CronOccurrence
from core.calendar import BoundJob, CalendarService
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
    )

    window = await rpc_result(
        state, "calendar.window", **{"from": "2026-09-01", "to": "2026-09-30"}
    )

    [occurrence] = window["occurrences"]
    assert occurrence == {
        "id": occurrence["event_id"],
        "event_id": occurrence["event_id"],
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
    assert window["calendar_incomplete"] is False

    # An undecided job may yield no rows; the status still belongs to the window.
    state.runtime.cron_service.project_occurrences.return_value = CronPreview([], incomplete)
    empty = await rpc_result(state, "calendar.window", **{"from": "2026-09-01", "to": "2026-09-30"})
    assert empty["cron"] == []
    assert empty["cron_incomplete"] is incomplete
    assert empty["occurrences"] == window["occurrences"]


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
