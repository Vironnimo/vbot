"""The calendar Tool accepts familiar calendar dialects and creates reminders.

Calls go through production dispatch; each accepted dialect must reach the same state as the
canonical call, and each refusal names the corrected call.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.calendar import CalendarEvent, parse_occurrence_id
from tests.core.tools.scheduling_tool_support import (
    CalendarTool,
    calendar_tool,
    clock_at,
    scheduling_tools,
)


@pytest.fixture
def tool(tmp_path: Path) -> CalendarTool:
    return calendar_tool(tmp_path)


def _fields(event: CalendarEvent) -> dict[str, Any]:
    return {
        "title": event.title,
        "start": event.start,
        "end": event.end,
        "description": event.description,
        "rrule": event.rrule,
    }


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (
            {
                "action": "create",
                "summary": "Dentist",
                "start": "2030-01-10T15:00",
                "notes": "Card",
            },
            {"title": "Dentist", "description": "Card"},
        ),
        (
            {
                "action": "create",
                "subject": "Dentist",
                "start": "2030-01-10T15:00",
                "details": "Card",
            },
            {"title": "Dentist", "description": "Card"},
        ),
        (
            {"action": "create", "name": "Dentist", "start": "2030-01-10T15:00", "body": "Card"},
            {"title": "Dentist", "description": "Card"},
        ),
        (
            {
                "action": "create",
                "summary": "Dentist",
                "start": {"dateTime": "2030-01-10T15:00:00", "timeZone": "Europe/Berlin"},
                "end": {"dateTime": "2030-01-10T16:30:00", "timeZone": "Europe/Berlin"},
            },
            {"title": "Dentist", "end": "2030-01-10T16:30:00"},
        ),
        (
            # A named event zone retains its own local clock.
            {
                "action": "create",
                "summary": "Dentist",
                "start": {"dateTime": "2030-01-10T09:00:00", "timeZone": "America/New_York"},
            },
            {"title": "Dentist", "start": "2030-01-10T09:00:00", "end": "2030-01-10T10:00:00"},
        ),
        (
            {
                "action": "create",
                "summary": "Holiday",
                "start": {"date": "2030-01-10", "timeZone": "Europe/Berlin"},
                "end": {"date": "2030-01-13"},
            },
            {"title": "Holiday", "start": "2030-01-10", "end": "2030-01-13"},
        ),
        (
            {
                "action": "create",
                "title": "Dentist",
                "start": "2030-01-10T15:00",
                "duration": "1.5h",
            },
            {"end": "2030-01-10T16:30:00"},
        ),
        (
            {"action": "create", "title": "Dentist", "start": "2030-01-10T15:00", "duration": 90},
            {"end": "2030-01-10T16:30:00"},
        ),
        (
            {
                "action": "create",
                "title": "Standup",
                "start": "2030-01-07T09:00",
                "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"],
            },
            {
                "title": "Standup",
                "start": "2030-01-07T09:00:00",
                "end": "2030-01-07T10:00:00",
                "rrule": "FREQ=WEEKLY;BYDAY=MO",
            },
        ),
        (
            {
                "action": "create",
                "title": "Standup",
                "start": "2030-01-07T09:00",
                "rrule": {"freq": "weekly", "by_weekday": ["MO"]},
            },
            {
                "title": "Standup",
                "start": "2030-01-07T09:00:00",
                "end": "2030-01-07T10:00:00",
                "rrule": "FREQ=WEEKLY;BYDAY=MO",
            },
        ),
        (
            # Fields that ask for nothing this calendar lacks are dropped.
            {
                "action": "create",
                "calendarId": "primary",
                "title": "Dentist",
                "start": "2030-01-10T15:00",
                "sendUpdates": "none",
                "colorId": "5",
            },
            {"title": "Dentist"},
        ),
    ],
)
def test_create_dialects_reach_the_canonical_event(
    tool: CalendarTool, call: dict[str, Any], expected: dict[str, Any]
) -> None:
    tool.succeeded(call)

    canonical = {
        "title": "Dentist",
        "start": "2030-01-10T15:00:00",
        "end": "2030-01-10T16:00:00",
        "description": None,
        "rrule": None,
    }
    assert _fields(tool.only_event()) == {**canonical, **expected}


@pytest.mark.parametrize(
    "call",
    [
        {
            "action": "update",
            "event_id": "{series}",
            "originalStartTime": {"dateTime": "2030-01-09T09:00:00+01:00"},
            "summary": "Moved",
        },
        {
            "action": "update",
            "id": "{series}",
            "original_start": "2030-01-09T09:00",
            "title": "Moved",
        },
        {"action": "update", "id": "{series}_20300109T0900", "title": "Moved"},
    ],
)
def test_original_start_with_the_series_id_names_the_occurrence(
    tool: CalendarTool, call: dict[str, Any]
) -> None:
    series = tool.service.create_event(
        title="Standup", start="2030-01-07T09:00", rrule="FREQ=WEEKLY;BYDAY=MO,WE"
    ).id
    filled = {
        key: value.replace("{series}", series) if isinstance(value, str) else value
        for key, value in call.items()
    }

    tool.succeeded(filled)

    event = tool.only_event()
    assert (event.title, event.overrides) == (
        "Standup",
        {"2030-01-09T09:00:00": {"title": "Moved"}},
    )


@pytest.mark.parametrize(
    ("call", "window"),
    [
        (
            {"action": "list", "timeMin": "2030-01-06", "timeMax": "2030-01-13"},
            "2030-01-06 to 2030-01-12",
        ),
        ({"action": "list", "from": "2030-01-06", "to": "2030-01-13"}, "2030-01-06 to 2030-01-12"),
        ({"action": "list", "when": "2030-01"}, "2030-01-01 to 2030-01-31"),
        ({"action": "list", "when": "2030-01-06..2030-01-12"}, "2030-01-06 to 2030-01-12"),
        ({"action": "list", "when": "this week"}, "2030-01-07 to 2030-01-13"),
        ({"action": "list", "when": "today"}, "2030-01-08"),
        ({"action": "list", "when": "next month"}, "2030-02-01 to 2030-02-28"),
    ],
)
def test_window_dialects_set_the_window(
    tool: CalendarTool, monkeypatch: pytest.MonkeyPatch, call: dict[str, Any], window: str
) -> None:
    now = datetime(2030, 1, 8, 12, tzinfo=UTC)
    monkeypatch.setattr("core.tools.calendar.datetime", clock_at(now))

    assert f"window: {window}" in tool.succeeded(call)


@pytest.mark.parametrize(
    "call",
    [
        {"action": "list", "q": "dentist", "time_min": "2030-01-01"},
        {"action": "list", "search": "dentist", "time_min": "2030-01-01"},
        {"action": "search_events", "query": "dentist", "timeMin": "2030-01-01"},
    ],
)
def test_query_dialects_search(tool: CalendarTool, call: dict[str, Any]) -> None:
    tool.service.create_event(title="Dentist", start="2030-01-10T15:00")
    tool.service.create_event(title="Piano", start="2030-01-10T17:00")

    text = tool.succeeded(call)

    assert "occurrences: 1" in text and "title: Dentist" in text


def test_listing_flags_must_match_the_requested_view(tool: CalendarTool) -> None:
    series = tool.service.create_event(
        title="Visit", start="2030-01-01", rrule="FREQ=DAILY;COUNT=3"
    )
    tool.succeeded({"action": "delete", "id": f"{series.id}_20300102"})
    window = {"action": "list", "time_min": "2030-01-01"}
    expected = tool.call(window)[0]
    assert expected["data"]["occurrences"] == 2
    assert tool.call({**window, "singleEvents": "true", "show_deleted": False})[0] == expected
    for options in ({"showDeleted": True}, {"single_events": "false"}, {"showDeleted": "maybe"}):
        tool.refused({**window, **options})
    search = {"action": "search"}
    tool.refused({**search, "singleEvents": True})
    grouped, _ = tool.call({**search, "singleEvents": False})
    assert grouped["data"]["events"] == 1
    visit = f"{series.id}_20300103"
    for action in ("list", "search"):
        by_id = {"action": action, "id": series.id}
        tool.refused({**by_id, "singleEvents": True})
        tool.refused({**by_id, "id": visit, "single_events": False})
        tool.refused({**by_id, "original_start": "2030-01-03", "singleEvents": False})
        assert visit in tool.succeeded(
            {**by_id, "original_start": "2030-01-03", "singleEvents": True}
        )
        assert series.id in tool.succeeded({**by_id, "single_events": False})
    one = tool.service.create_event(title="One", start="2030-02-01")
    assert one.id in tool.succeeded({"action": "list", "id": one.id, "singleEvents": True})


@pytest.mark.parametrize(("action", "duration"), [("find_free", 246), ("freebusy", "4.1h")])
def test_free_time_dialects_find_free_time(
    tool: CalendarTool, action: str, duration: str | int
) -> None:
    call = {
        "action": action,
        "timeMin": "2030-01-07T08:00",
        "timeMax": "2030-01-07T12:06",
        "duration": duration,
        "attendees": "[]",
    }
    assert tool.succeeded(call).splitlines()[0] == "free: 1"
    assert tool.succeeded({**call, "timeMax": "2030-01-07T12:05"}).splitlines()[0] == "free: 0"
    tool.refused({**call, "duration": "4.500000000000000001h"})


@pytest.mark.parametrize(
    "call",
    [
        {"action": "find_free_time", "attendees": [{"email": "ann@example.com"}]},
        {"action": "freebusy", "guests": [], "participants": '["Ann"]'},
        {"duration": 30, "invitees": "Ann"},
    ],
)
def test_free_time_never_answers_for_attendees(tool: CalendarTool, call: dict[str, Any]) -> None:
    tool.refused(call)


@pytest.mark.parametrize(
    ("call", "offsets", "kind"),
    [
        ({"reminders": {"overrides": [{"method": "popup", "minutes": 30}]}}, [-30], "event"),
        ({"minutes_before": 15}, [-15], "event"),
        ({"minutes_before": "15", "reminder_minutes": [15]}, [-15], "event"),
        ({"action": "Create", "reminder_minutes": [60, 0, 60]}, [-60, 0], "event"),
        ({"reminder_minutes": '["15", 0.0]'}, [-15, 0], "event"),
        ({"reminders": {"useDefault": False}}, [], "event"),
        (
            {"start": {"date": "2030-01-10", "timeZone": "Europe/Berlin"}, "minutes_before": 15},
            [-15],
            "event",
        ),
        ({"kind": "reminder", "rrule": "FREQ=WEEKLY"}, [0], "reminder"),
        ({"action": "create_reminder"}, [0], "reminder"),
        (
            {
                "kind": "reminder",
                "start": "2030-01-07",
                "timezone": "Europe/Berlin",
                "rrule": "FREQ=WEEKLY;BYDAY=MO",
            },
            [0],
            "reminder",
        ),
    ],
)
def test_create_reminders_with_their_delivery_in_one_call(
    tool: CalendarTool, call: dict[str, Any], offsets: list[int], kind: str
) -> None:
    text = tool.succeeded(
        {"action": "create", "title": "Call mom", "start": "2030-01-11T18:00", **call}
    )
    event = tool.only_event()
    assert event.kind == kind
    if "timezone" in call:
        assert event.all_day and event.start == event.end == call["start"]
    jobs = tool.cron.list_jobs(event_id=event.id)
    assert sorted(
        job.event_offset_minutes for job in jobs if job.event_offset_minutes is not None
    ) == sorted(offsets)
    assert all(job.delivery and job.delivery.kind == "app" and job.id in text for job in jobs)


@pytest.mark.parametrize(
    "offsets", [[60, 10, 60], {"overrides": [{"minutes": 10}, {"minutes": 60}]}]
)
def test_instruction_recovery_binds_every_distinct_time_to_one_event(
    tmp_path: Path, offsets: object
) -> None:
    calendar, cron = scheduling_tools(tmp_path)
    create = {"action": "CREATE", "title": "Delivery", "when": "2032-01-14T12:00"}
    message = calendar.refused({**create, "prompt": "Check", "reminders": offsets})
    assert not cron.jobs()
    event, *jobs = message.split("Send: ", 1)[1].split(" Then send to cron: ")
    calendar.succeeded(json.loads(event))
    assert calendar.only_event().start == "2032-01-14T12:00:00"
    event_id = calendar.only_event().id
    for job in jobs:
        cron.succeeded(json.loads(job.replace("<event id from the result>", event_id)))
    assert sorted((j.event_id, j.prompt, j.event_offset_minutes) for j in cron.jobs()) == [
        (event_id, "Check", -60),
        (event_id, "Check", -10),
    ]
    for extra in (
        {"reminders": [10, -1]},
        {"reminders": [0, 50000]},
        {"instruction": "Other"},
        {"start": "2032-01-14T14:00"},
    ):
        assert '{"action"' not in calendar.refused({**create, "prompt": "Check", **extra})

    update = {"action": "Update", "id": event_id, "prompt": "Inspect"}
    moved = calendar.refused({**update, "when": "2032-01-16T12:00", "reminders": offsets})
    change, *moved_jobs = moved.split("Send: ", 1)[1].split(" Then send to cron: ")
    calendar.succeeded(json.loads(change))
    assert calendar.only_event().start == "2032-01-16T12:00:00"
    assert {json.loads(job)["schedule"] for job in moved_jobs} == {"start - 1h", "start - 10m"}
    relative = calendar.refused({**update, "when": "end - 5m"})
    assert json.loads(relative.split("Send to cron: ", 1)[1])["schedule"] == "end - 5m"


@pytest.mark.parametrize(
    "offset", [{"action": "update", "minutes_before": 10}, {"reminder_minutes": [10]}]
)
def test_a_reminder_on_an_occurrence_does_not_suggest_a_series_job(
    tool: CalendarTool, offset: dict[str, Any]
) -> None:
    series = tool.service.create_event(
        title="Standup", start="2030-01-07T09:00", rrule="FREQ=WEEKLY;BYDAY=MO"
    ).id

    message = tool.refused({"id": f"{series}_20300114T0900", **offset})

    assert "event_id" not in message
    assert "one-time" in message
    assert tool.cron.list_jobs() == []


@pytest.mark.parametrize(
    "start",
    [
        {"start": "2030-01-07", "timezone": "America/New_York"},
        {"start": {"date": "2030-01-07", "timeZone": "America/New_York"}},
    ],
)
def test_date_only_reminder_with_another_timezone_keeps_intent_in_both_choices(
    tool: CalendarTool,
    start: dict[str, Any],
) -> None:
    call = {
        "action": "create",
        "title": "Call",
        "kind": "reminder",
        **start,
        "rrule": "FREQ=WEEKLY;BYDAY=MO",
    }
    message = tool.refused(call)
    assert message.count('"kind":"reminder"') == 2
    assert '"start":"2030-01-07T00:00"' in message


@pytest.mark.parametrize("occurrence", [False, True], ids=["series", "occurrence"])
def test_all_day_updates_keep_the_calendar_date_in_the_application_zone(
    tool: CalendarTool, occurrence: bool
) -> None:
    series = tool.service.create_event(title="Away", start="2030-01-07", rrule="FREQ=WEEKLY")
    item_id = f"{series.id}_20300114" if occurrence else series.id
    call = {"action": "update", "id": item_id, "start": {"date": "2030-01-15"}}

    rename = {"action": "update", "id": item_id, "title": "Holiday"}
    message = tool.refused({**rename, "timezone": "America/New_York"})
    assert "Europe/Berlin" in message and "America/New_York" in message
    tool.succeeded({**rename, "timezone": "Europe/Berlin"})
    if occurrence:
        assert tool.service.get_occurrence(item_id).title == "Holiday"
        assert tool.only_event().title == "Away"
    else:
        assert tool.only_event().title == "Holiday"

    foreign = tool.refused({**call, "end": {"date": "2030-01-16", "timeZone": "America/New_York"}})
    assert "Europe/Berlin" in foreign and "America/New_York" in foreign
    tool.succeeded({**call, "start": {"date": "2030-01-15", "timeZone": "Europe/Berlin"}})
    if occurrence:
        assert tool.service.get_occurrence(item_id).start == "2030-01-15"
        assert tool.only_event().start == "2030-01-07"
    else:
        assert tool.only_event().start == "2030-01-15"


@pytest.mark.parametrize("action", ["update", "delete"])
@pytest.mark.parametrize("selector", ["tomorrow", "2030-02-30", "2030-01-01T09:00:00.5", {}])
def test_invalid_occurrence_selector_never_targets_the_whole_series(
    tool: CalendarTool, action: str, selector: Any
) -> None:
    event = tool.service.create_event(title="Daily", start="2030-01-01T09:00", rrule="FREQ=DAILY")
    call = {"action": action, "id": event.id, "original_start": selector}
    if action == "update":
        call["title"] = "Changed"
    tool.refused(call)
    assert tool.only_event().title == "Daily"


def test_occurrence_selector_preserves_offset_seconds_and_explicit_target(
    tool: CalendarTool,
) -> None:
    event = tool.service.create_event(
        title="Daily", start="2030-01-01T09:00:30", rrule="FREQ=DAILY"
    )
    tool.succeeded(
        {
            "action": "update",
            "id": event.id,
            "original_start": "2030-01-02T08:00:30Z",
            "title": "Changed",
        }
    )
    assert tool.only_event().overrides == {"2030-01-02T09:00:30": {"title": "Changed"}}
    selector = {"id": event.id, "original_start": "2030-01-02T08:00:30Z"}
    expected = tool.succeeded({"action": "get", "id": f"{event.id}_20300102T090030"})
    for action in ("get", "list", "search"):
        assert tool.succeeded({"action": action, **selector}) == expected
    bounded, _ = tool.call(
        {"action": "search", **selector, "time_min": "2030-01-01", "time_max": "2030-01-04"}
    )
    assert bounded["data"]["occurrences"] == 1
    window = {
        **selector,
        "time_min": "2030-01-02T02:30",
        "time_max": "2030-01-02T03:30",
        "timezone": "America/New_York",
    }
    found = tool.succeeded({"action": "search", **window})
    assert found == tool.succeeded({"action": "list", **window})
    assert "Changed" in found
    tool.refused(
        {
            "action": "delete",
            "id": f"{event.id}_20300102T090030",
            "original_start": "2030-01-03T09:00:30",
        }
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"reminder_minutes": [15]},
        {"reminder_minutes": []},
        {"reminder": 0},
        {"minutes_before": 30},
        {"prompt": "Prepare the agenda"},
    ],
)
def test_delete_with_a_reminder_preserves_event_and_jobs(
    tool: CalendarTool, extra: dict[str, Any]
) -> None:
    tool.succeeded(
        {"action": "create", "title": "Call", "start": "2032-01-10", "reminder_minutes": [10]}
    )
    [job] = tool.cron.list_jobs()
    delete = {"action": "delete", "id": tool.only_event().id}
    tool.refused({**delete, **extra})
    assert [item.id for item in tool.cron.list_jobs()] == [job.id]
    tool.succeeded(delete)
    assert not tool.events() and not tool.cron.list_jobs()


def test_without_cron_a_reminder_is_refused_without_naming_it(tmp_path: Path) -> None:
    tool = calendar_tool(tmp_path, cron_offered=False)

    message = tool.refused(
        {"action": "create", "title": "Call mom", "start": "2030-01-11T18:00", "minutes_before": 30}
    )

    assert "cannot schedule notifications" in message
    assert tool.cron.list_jobs() == []


@pytest.mark.parametrize(
    ("call", "description"),
    [
        # The line joins the stored description instead of replacing it.
        (
            {"action": "update", "id": "{event}", "attendees": '["tom@example.com"]'},
            "Room 4, bring slides\nAttendees: tom@example.com",
        ),
        (
            {"action": "update", "id": "{event}", "attendees": '{"email":"tom@example.com"}'},
            "Room 4, bring slides\nAttendees: tom@example.com",
        ),
        (
            {"action": "update", "id": "{event}", "attendees": '[{"displayName":"Tom"}]'},
            "Room 4, bring slides\nAttendees: Tom",
        ),
        (
            {"action": "update", "id": "{event}", "guests": ["tom@example.com", "Ann"]},
            "Room 4, bring slides\nAttendees: tom@example.com, Ann",
        ),
        # A description the call sends replaces the stored one, so the line joins it.
        (
            {"action": "update", "id": "{event}", "description": "Room 5", "attendees": ["tom"]},
            "Room 5\nAttendees: tom",
        ),
        (
            {"action": "update", "id": "{series}_20300114T0900", "attendees": [{"email": "tom"}]},
            "Daily sync\nAttendees: tom",
        ),
    ],
)
def test_attendees_are_refused_with_a_call_that_records_them_in_the_description(
    tool: CalendarTool, call: dict[str, Any], description: str
) -> None:
    event = tool.service.create_event(
        title="Review", start="2030-01-10T15:00", description="Room 4, bring slides"
    ).id
    series = tool.service.create_event(
        title="Standup",
        start="2030-01-07T09:00",
        rrule="FREQ=WEEKLY;BYDAY=MO",
        description="Daily sync",
    ).id
    filled = {
        key: value.replace("{event}", event).replace("{series}", series)
        if isinstance(value, str)
        else value
        for key, value in call.items()
    }

    message = tool.refused(filled)

    corrected = json.loads(message.split(" Send: ", 1)[1])
    assert corrected == {"action": "update", "id": filled["id"], "description": description}
    tool.succeeded(corrected)
    if parse_occurrence_id(filled["id"]):
        assert tool.service.get_occurrence(filled["id"]).description == description
    else:
        assert tool.service.get_event(event).description == description


def test_attendees_of_an_update_without_id_name_the_list_call_instead_of_a_call(
    tool: CalendarTool,
) -> None:
    tool.service.create_event(title="Review", start="2030-01-10T15:00", description="Room 4")

    message = tool.refused({"action": "update", "title": "Review", "attendees": ["tom"]})

    assert "Send:" not in message
    assert '{"action":"search","query":"Review"}' in message


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (
            {
                "action": "create",
                "title": "X",
                "start": "2030-01-10T15:00",
                "attendees": [{"email": "ann@example.com"}],
            },
            "calendar was not run: the calendar cannot invite attendees. To record them, put them "
            'in description. Send: {"action":"create","title":"X","start":"2030-01-10T15:00",'
            '"description":"Attendees: ann@example.com"}',
        ),
        (
            {"action": "update", "id": "evt_1", "rrule": ["FREQ=DAILY", "FREQ=WEEKLY"]},
            "calendar was not run: rrule takes one rule such as FREQ=WEEKLY;BYDAY=MO. Send: "
            '{"action":"update","id":"evt_1","rrule":["FREQ=DAILY","FREQ=WEEKLY"]}',
        ),
        (
            {
                "action": "create",
                "title": "X",
                "start": "2030-01-10T15:00",
                "end": "2030-01-10T16:00",
                "duration": 30,
            },
            'calendar was not run: "end" and "duration" give different ends: {"action":"create",'
            '"title":"X","start":"2030-01-10T15:00","end":"2030-01-10T16:00"} or '
            '{"action":"create","title":"X","start":"2030-01-10T15:00","end":"2030-01-10T15:30:00"}',
        ),
        (
            {"action": "create", "id": "evt_1", "title": "X", "start": "2030-01-10T15:00"},
            'calendar was not run: create makes a new event and takes no id; to change "evt_1" use '
            'update: {"action":"update","id":"evt_1","title":"X","start":"2030-01-10T15:00"} or '
            '{"action":"create","title":"X","start":"2030-01-10T15:00"}',
        ),
        (
            {"action": "delete", "id": "evt_1", "title": "X"},
            "calendar was not run: delete removes the event, but the call also sends changes: "
            '{"action":"delete","id":"evt_1"} or {"action":"update","id":"evt_1","title":"X"}',
        ),
    ],
)
def test_calls_with_different_readings_are_refused_with_the_corrected_call(
    tool: CalendarTool, call: dict[str, Any], message: str
) -> None:
    assert tool.refused(call) == message


def test_duration_recovery_distinguishes_a_reminder_from_an_appointment(tool: CalendarTool) -> None:
    create = {"action": "create", "kind": "reminder", "title": "Call"}
    when = {"start": "2030-01-10T15:00"}
    for fields in ({}, when):
        message = tool.refused({**create, **fields, "duration": "1h"})
        assert "duration" in message and "reminder" in message and "Send:" not in message
    tool.succeeded({**create, **when})
    jobs = tool.cron.list_jobs()
    update = {
        "action": "update",
        "id": tool.only_event().id,
        "duration": 30,
        "reminder_minutes": [5],
    }
    for fields in ({}, {"kind": "reminder", **when}, {"start": "2030-01-11"}):
        message = tool.refused({**update, **fields})
        assert "duration" in message and "reminder" in message and "Send:" not in message
        assert tool.cron.list_jobs() == jobs
    event = tool.service.create_event(title="Visit", start="2030-01-10T15:00")
    message = tool.refused({"action": "update", "id": event.id, "duration": 30})
    corrected = json.loads(message.split(" Send: ", 1)[1])
    assert corrected["id"] == event.id and "end" in corrected and "duration" not in corrected
    tool.succeeded({**corrected, "end": "2030-01-10T15:30"})


def test_when_and_start_must_describe_the_same_time_before_writing(tool: CalendarTool) -> None:
    create = {"action": "create", "title": "Call", "when": "2030-01-03T11:00"}
    tool.refused({**create, "start": "2030-01-04T11:00"})
    tool.refused({**create, "when": "2030-01-03T11:00+05:75", "start": "2030-01-03T11:00+06:15"})
    tool.refused({**create, "when": "2030-01-03T11:00+05:75"})
    tool.succeeded(create)
    event = tool.only_event()
    assert event.start == "2030-01-03T11:00:00"
    update = {"action": "update", "id": event.id, "start": "2030-01-04T00:00"}
    tool.refused({**update, "when": "2030-01-03T11:00"})
    tool.refused({**update, "when": "2030-01-04"})
    tool.refused({"action": "update", "id": event.id, "title": "Moved", "when": "next week"})
    tool.refused({**create, "when": "next week", "start": "2030-01-04T11:00"})
    tool.refused({"action": "delete", "id": event.id, "when": "next week"})
    tool.succeeded({**update, "when": "2030-01-04T00:00:00"})
    assert tool.only_event().start == "2030-01-04T00:00:00"


@pytest.mark.parametrize(
    ("start", "instant", "end"),
    [
        ("2026-03-29T01:00", "2026-03-29T01:00+01:00", "2026-03-29T04:00+02:00"),
        ("2026-10-25T01:00", "2026-10-24T23:00Z", "2026-10-25T04:00+01:00"),
    ],
)
def test_duration_uses_event_clock_for_local_and_exact_starts(
    tool: CalendarTool, start: str, instant: str, end: str
) -> None:
    create = {"action": "create", "title": "Window", "start": start, "duration": 180}
    local, _ = tool.call(create)
    assert local["data"]["end"] == end
    update = {"action": "update", "id": tool.only_event().id, "start": instant, "duration": 180}
    exact, _ = tool.call(update)
    assert exact["data"]["end"] == end
    tool.succeeded({**update, "end": end})
    tool.refused({**update, "end": start})


def test_duration_uses_the_stored_series_zone_and_preserves_a_selected_fold(
    tool: CalendarTool,
) -> None:
    create = {
        "action": "create",
        "title": "Window",
        "start": "2026-03-08T06:00Z",
        "duration": 180,
        "timezone": "America/New_York",
        "rrule": "FREQ=DAILY",
    }
    tool.refused({**create, "timezone": "+02:00"})
    event, _ = tool.call(create)
    assert event["data"]["end"] == "2026-03-08T04:00-04:00"
    update = {
        "action": "update",
        "id": tool.only_event().id + "_20261101T0100",
        "start": "2026-11-01T01:10-05:00",
        "duration": 30,
    }
    changed, _ = tool.call(update)
    assert changed["data"]["end"] == "2026-11-01T01:40-05:00"


def test_duration_checks_explicit_end_after_resolving_a_gap_start(tool: CalendarTool) -> None:
    create = {"action": "create", "title": "Gap", "start": "2026-03-29T02:30", "duration": 60}
    tool.refused({**create, "end": "2026-03-29T03:30+02:00"})
    result, _ = tool.call({**create, "end": "2026-03-29T04:30+02:00"})
    assert result["data"]["end"] == "2026-03-29T04:30+02:00"


def test_conflicting_zone_aliases_do_not_choose_one_for_a_mutation(tool: CalendarTool) -> None:
    tool.refused(
        {
            "action": "create",
            "title": "Call",
            "start": "2030-01-01T09:00",
            "timezone": "Europe/Berlin",
            "tz": "America/New_York",
        }
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"status": "cancelled"},
        {"transparency": "transparent"},
        {"visibility": "private"},
        {"reminders": {"useDefault": True}},
        {"reminders": {"overrides": [{"method": "email", "minutes": 15}]}},
        {"reminders": {"overrides": [{"minutes": 0.5}, {"method": "email", "minutes": 0}]}},
        {
            "reminder_minutes": [-1],
            "reminders": {"overrides": [{"method": "email", "minutes": 10}]},
        },
        {"reminders": {"useDefault": True, "overrides": [{"method": "email", "minutes": 10}]}},
        {"reminder_minutes": [10, -1]},
        {"reminder_minutes": [60], "minutes_before": 10},
        {"action": "create_reminder", "kind": "event"},
        {"start": {"date": "2030-01-03", "dateTime": "2030-01-01T09:00"}},
        {"start": {"dateTime": "2030-01-01T09:00", "datetime": "2030-01-01T10:00"}},
        {"end": {"datetime": "2030-01-01T11:00", "dateTime": "2030-01-01T10:00"}},
        {"start": {"dateTime": "2030-01-01T09:00", "timeZone": "UTC", "timezone": "Asia/Tokyo"}},
        {"start": {"date": "2030-01-03", "timeZone": "America/New_York"}},
        {
            "start": {"date": "2030-01-03", "timeZone": "Europe/Berlin"},
            "end": {"date": "2030-01-04", "timeZone": "America/New_York"},
        },
        {"calendarId": "work"},
        {"calendarId": ["work"]},
        {"attendees": [{"email": "a@example.com"}, {"id": "other"}]},
    ],
)
def test_unsupported_effects_are_refused_before_creating_an_event(
    tool: CalendarTool, extra: dict[str, Any]
) -> None:
    message = tool.refused(
        {"action": "create", "title": "Note", "start": "2030-01-01T09:00", **extra}
    )
    if "overrides" in extra.get("reminders", {}):
        assert '"email"' in message and "reminder_minutes" in message
    assert "Send:" not in message
    assert tool.cron.list_jobs() == []


def test_text_payloads_are_preserved_and_equivalent_end_formats_are_accepted(
    tool: CalendarTool,
) -> None:
    tool.refused({"action": "create", "title": "Trip", "start": "2030-01-01", "duration": "P1DT"})
    overflow = tool.refused(
        {"action": "create", "title": "Trip", "start": "9999-12-31T23:00", "duration": "3h"}
    )
    assert "3h" in overflow
    tool.succeeded(
        {
            "action": "create",
            "title": "None",
            "description": "TBD",
            "location": "???",
            "start": {"dateTime": "2030-01-01T09:00", "datetime": "2030-01-01T09:00:00"},
            "end": "2030-01-01T10:00:00",
            "duration": 60,
        }
    )
    event = tool.only_event()
    assert (event.title, event.description, event.location) == ("None", "TBD", "???")
    assert event.end == "2030-01-01T10:00:00"
