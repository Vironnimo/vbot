"""The calendar Tool through production dispatch: canonical calls, state, and result text."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.automation.conversion import convert_automation_documents
from core.automation.cron import CronStorageError
from core.calendar import CalendarService, CalendarStorageError, occurrence_id
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.tools._calendar_arguments import STAND_INS
from core.tools.calendar import CALENDAR_TOOL_NAME, CALENDAR_TOOL_PARAMETERS
from tests.core.automation.cron_test_support import fail_cron_sync
from tests.core.tools.scheduling_tool_support import CalendarTool, calendar_tool, clock_at

WEEKLY = "FREQ=WEEKLY;BYDAY=MO,WE"


@pytest.fixture
def tool(tmp_path: Path) -> CalendarTool:
    return calendar_tool(tmp_path)


def _standup(tool: CalendarTool) -> str:
    """Mondays and Wednesdays 09:00-09:15 from 2030-01-07, in Room 4; return its id."""
    return tool.service.create_event(
        title="Standup",
        start="2030-01-07T09:00",
        end="2030-01-07T09:15",
        rrule=WEEKLY,
        location="Room 4",
    ).id


def _bind_job(tool: CalendarTool, event_id: str, schedule: str = "start - 30m") -> str:
    parsed = tool.cron.parse_event_schedule(event_id, schedule)
    job = asyncio.run(
        tool.cron.create_job(
            agent_id="agent-one",
            name="Agenda",
            prompt="Post the agenda.",
            schedule_type="event",
            event_id=parsed.event_id,
            event_edge=parsed.event_edge,
            event_offset_minutes=parsed.event_offset_minutes,
        )
    )
    return job.id


def _now(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr("core.tools.calendar.datetime", clock_at(moment))


def test_definition_has_the_canonical_parameters() -> None:
    properties = CALENDAR_TOOL_PARAMETERS["properties"]
    assert list(properties) == [
        "action",
        "id",
        "kind",
        "reminder_minutes",
        "title",
        "start",
        "end",
        "description",
        "location",
        "timezone",
        "rrule",
        "time_min",
        "time_max",
        "query",
        "duration",
        "cursor",
    ]
    assert properties["action"]["enum"] == [
        "list",
        "get",
        "search",
        "create",
        "update",
        "delete",
        "find_free_time",
    ]
    assert (properties["duration"]["type"], properties["duration"]["default"]) == ("integer", 60)
    assert CALENDAR_TOOL_PARAMETERS["required"] == ["action"]


class TestCreate:
    def test_timed_event_is_local_time_and_lasts_an_hour_without_end(
        self, tool: CalendarTool
    ) -> None:
        result, text = tool.call(
            {
                "action": "create",
                "title": "Dentist",
                "start": "2030-01-10T15:00",
                "location": "Dr. Weiss",
                "description": "Bring the card.",
            }
        )
        assert result["ok"], text
        event = tool.only_event()
        assert (event.start, event.end, event.tz_name) == (
            "2030-01-10T15:00:00",
            "2030-01-10T16:00:00",
            "Europe/Berlin",
        )
        assert result["data"] == {
            "id": event.id,
            "title": "Dentist",
            "start": "2030-01-10T15:00+01:00",
            "end": "2030-01-10T16:00+01:00",
            "timezone": "Europe/Berlin",
            "location": "Dr. Weiss",
            "description": "Bring the card.",
        }

    @pytest.mark.parametrize(
        ("end", "stored", "shown"),
        [
            (None, "2030-01-11", "2030-01-11 (last day 2030-01-10)"),
            ("2030-01-13", "2030-01-13", "2030-01-13 (last day 2030-01-12)"),
            # An end on the start day means that one day.
            ("2030-01-10", "2030-01-11", "2030-01-11 (last day 2030-01-10)"),
        ],
    )
    def test_all_day_end_is_exclusive_and_the_result_names_the_last_day(
        self, tool: CalendarTool, end: str | None, stored: str, shown: str
    ) -> None:
        call = {"action": "create", "title": "Holiday", "start": "2030-01-10"}
        text = tool.succeeded(call if end is None else {**call, "end": end})

        event = tool.only_event()
        assert (event.start, event.end, event.all_day) == ("2030-01-10", stored, True)
        assert f"end: {shown}" in text

    def test_repeating_event_shows_its_rule_and_next_starts(
        self, tool: CalendarTool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _now(monkeypatch, datetime(2030, 1, 8, 12, tzinfo=UTC))

        text = tool.succeeded(
            {"action": "create", "title": "Standup", "start": "2030-01-07T09:00", "rrule": WEEKLY}
        )

        assert tool.only_event().rrule == WEEKLY
        assert f"rrule: {WEEKLY}" in text
        event = tool.only_event()
        assert f"{event.id}_20300109T0900 2030-01-09T09:00+01:00" in text
        assert f"{event.id}_20300116T0900 2030-01-16T09:00+01:00" in text

    def test_create_needs_title_and_start(self, tool: CalendarTool) -> None:
        call = {"action": "create", "location": "Home"}
        message = tool.refused(call)
        corrected = json.loads(message.split(" Send: ", 1)[1])
        assert corrected.keys() == {*call, "title", "start"}
        assert corrected["location"] == "Home"

        message = tool.refused({**call, "title": "Call Bob", "duration": "1.5h"})
        corrected = json.loads(message.split(" Send: ", 1)[1])
        assert "start" in corrected and "end" not in corrected
        assert corrected["duration"] == 90
        tool.refused(corrected)
        tool.succeeded({**corrected, "start": "2030-01-10T15:00"})
        event = tool.only_event()
        assert (event.title, event.location, event.end) == (
            "Call Bob",
            "Home",
            "2030-01-10T16:30:00",
        )

    @pytest.mark.parametrize(
        ("call", "field", "value"),
        [
            (
                {"action": "create", "title": "X", "start": "next tuesday 2pm"},
                "start",
                "next tuesday 2pm",
            ),
            (
                {"action": "create", "title": "X", "start": "2030-01-10", "end": "2030-02-30"},
                "end",
                "2030-02-30",
            ),
            ({"action": "update", "id": "{standup}", "start": "9am"}, "start", "9am"),
            (
                {"action": "update", "id": "{standup}_20300109T0900", "end": "half past ten"},
                "end",
                "half past ten",
            ),
        ],
    )
    def test_an_unreadable_time_is_refused_with_the_value_received(
        self, tool: CalendarTool, call: dict[str, str], field: str, value: str
    ) -> None:
        standup = _standup(tool)

        message = tool.refused(
            {key: text.replace("{standup}", standup) for key, text in call.items()}
        )

        corrected = json.loads(message.split(" Send: ", 1)[1])
        assert f'"{value}"' in message.split(" Send: ", 1)[0]
        assert corrected[field] == STAND_INS[field]

    @pytest.mark.parametrize("rrule", ["FREQ=SOMETIMES", "FREQ=DAILY;BYMONTHDAY=0"])
    def test_invalid_rule_is_refused(self, tool: CalendarTool, rrule: str) -> None:
        message = tool.refused(
            {
                "action": "create",
                "title": "X",
                "start": "2030-01-07T09:00",
                "rrule": rrule,
            }
        )

        assert message.startswith("calendar was not run: ")
        assert '"rrule":"<rule such as FREQ=WEEKLY;BYDAY=MO>"' in message
        assert tool.service.list_events() == []


class TestList:
    def test_list_shows_chronological_occurrences_with_exact_ids(self, tool: CalendarTool) -> None:
        standup = _standup(tool)
        job = _bind_job(tool, standup)
        asyncio.run(
            tool.service.update_occurrence(f"{standup}_20300109T0900", start="2030-01-09T10:00")
        )
        trip = tool.service.create_event(title="Trip", start="2030-01-14", end="2030-01-17").id
        result, text = tool.call(
            {"action": "list", "time_min": "2030-01-06", "time_max": "2030-01-20"}
        )
        assert result["ok"], text
        data = result["data"]
        assert (data["occurrences"], data["complete"], data["window_timezone"]) == (
            5,
            True,
            "Europe/Berlin",
        )
        blocks = [
            dict(line.split(": ", 1) for line in block.splitlines())
            for block in data["content"].split("\n\n")
        ]
        assert [block["id"] for block in blocks] == [
            f"{standup}_20300107T0900",
            f"{standup}_20300109T0900",
            trip,
            f"{standup}_20300114T0900",
            f"{standup}_20300116T0900",
        ]
        assert blocks[1]["start"] == "2030-01-09T10:00+01:00"
        assert blocks[1]["end"] == "2030-01-09T10:15+01:00"
        assert blocks[2]["end"] == "2030-01-17 (last day 2030-01-16)"
        assert all(
            block["series"] == standup and job in block["cron_jobs"]
            for block in blocks
            if block["id"] != trip
        )

    @pytest.mark.parametrize(
        ("action", "field", "count"), [("list", "occurrences", 0), ("find_free_time", "free", 1)]
    )
    def test_window_near_year_limit_needs_an_explicit_end(
        self, tool: CalendarTool, action: str, field: str, count: int
    ) -> None:
        call = {"action": action, "time_min": "9999-12-29T09:00"}
        tool.refused(call)
        result, _ = tool.call({**call, "time_max": "9999-12-29T10:00"})
        assert result["ok"] and result["data"][field] == count

    def test_window_starts_now_and_spans_30_days_by_default(
        self, tool: CalendarTool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _now(monkeypatch, datetime(2030, 1, 1, 11, tzinfo=UTC))  # 12:00 in Berlin
        for title, start in [
            ("Over", "2030-01-01T11:00"),
            ("Last inside", "2030-01-31T11:00"),
            ("After", "2030-01-31T12:00"),
        ]:
            tool.service.create_event(title=title, start=start)

        text = tool.succeeded({"action": "list"})

        assert "window: 2030-01-01T12:00+01:00 to 2030-01-31T12:00+01:00" in text
        assert "title: Last inside" in text
        assert "Over" not in text and "After" not in text

    @pytest.mark.parametrize(
        ("time_min", "time_max", "titles"),
        [
            ("2030-01-10", "2030-01-11", ["Morning", "Evening"]),
            ("2030-01-10T09:00", "2030-01-10T18:00", ["Morning"]),
        ],
    )
    def test_time_max_is_exclusive(
        self, tool: CalendarTool, time_min: str, time_max: str, titles: list[str]
    ) -> None:
        tool.service.create_event(title="Morning", start="2030-01-10T09:00")
        tool.service.create_event(title="Evening", start="2030-01-10T18:00")
        tool.service.create_event(title="Next day", start="2030-01-11")

        text = tool.succeeded({"action": "list", "time_min": time_min, "time_max": time_max})

        assert [line[7:] for line in text.splitlines() if line.startswith("title: ")] == titles

    def test_query_finds_text_in_title_description_and_location(self, tool: CalendarTool) -> None:
        for fields in [
            {"title": "Café lesson"},
            {"title": "Lesson", "description": "At the CAFE\u0301."},
            {"title": "Concert", "location": "Café hall"},
            {"title": "Cafe"},
            {"title": "Dentist"},
        ]:
            tool.service.create_event(start="2030-01-10T15:00", **fields)

        for call, count in [
            ({"action": "list", "time_min": "2030-01-10", "query": "café"}, "occurrences"),
            ({"action": "search", "query": "cafe\u0301"}, "events"),
        ]:
            envelope, text = tool.call(call)
            assert envelope["data"][count] == 3
            assert "CAFE\u0301" in text and "Café" in text
            assert "query" not in text
            assert "Dentist" not in text

    def test_a_long_series_lists_all_occurrences(self, tool: CalendarTool) -> None:
        event = tool.service.create_event(
            title="Daily", start="2030-01-01T08:00", rrule="FREQ=DAILY"
        )
        result, _ = tool.call(
            {"action": "list", "time_min": "2030-01-01", "time_max": "2030-01-31"}
        )
        data = result["data"]
        assert data["occurrences"] == 30
        ids = [line[4:] for line in data["content"].splitlines() if line.startswith("id: ")]
        assert ids[0] == f"{event.id}_20300101T0800"
        assert ids[-1] == f"{event.id}_20300130T0800"
        assert len(set(ids)) == 30

    @pytest.mark.parametrize(
        ("window", "message"),
        [
            (
                {"time_min": "2030-01-10", "time_max": "2030-01-10"},
                'calendar was not run: time_max must come after time_min. Send: {"action":"list",'
                '"time_min":"2030-01-10","time_max":"<2030-01-10 or 2030-01-10T15:00>"}',
            ),
            (
                {"time_min": "next tuesday"},
                'calendar was not run: time_min "next tuesday" is not a date or local date-time. '
                'Send: {"action":"list","time_min":"<2030-01-10 or 2030-01-10T15:00>"}',
            ),
            (
                {"time_min": "2030-01-10", "time_max": "friday"},
                'calendar was not run: time_max "friday" is not a date or local date-time. '
                'Send: {"action":"list","time_min":"2030-01-10",'
                '"time_max":"<2030-01-10 or 2030-01-10T15:00>"}',
            ),
        ],
    )
    def test_invalid_window_is_refused(
        self, tool: CalendarTool, window: dict[str, str], message: str
    ) -> None:
        assert tool.refused({"action": "list", **window}) == message

    @pytest.mark.parametrize("when", ["0000-01", "9999-12", "9999-12-31"])
    def test_unrepresentable_when_is_refused(self, tool: CalendarTool, when: str) -> None:
        tool.refused({"action": "list", "when": when})


class TestFindFreeTime:
    def test_lists_free_spans_of_at_least_duration_minutes(self, tool: CalendarTool) -> None:
        tool.service.create_event(title="A", start="2030-01-07T09:00", end="2030-01-07T10:00")
        tool.service.create_event(title="B", start="2030-01-07T10:30", end="2030-01-07T11:00")

        text = tool.succeeded(
            {
                "action": "find_free_time",
                "time_min": "2030-01-07T08:00",
                "time_max": "2030-01-07T18:00",
                "duration": 60,
            }
        )

        assert text == (
            "free: 2\nwindow: 2030-01-07T08:00+01:00 to 2030-01-07T18:00+01:00\n"
            "timezone: Europe/Berlin\n"
            "complete: true\n\n"
            "2030-01-07T08:00+01:00 to 2030-01-07T09:00+01:00 (1h)\n"
            "2030-01-07T11:00+01:00 to 2030-01-07T18:00+01:00 (7h)"
        )

    def test_defaults_to_seven_days_and_an_hour(
        self, tool: CalendarTool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _now(monkeypatch, datetime(2030, 1, 1, 11, tzinfo=UTC))
        # Busy all week but for 60 minutes on the 3rd and 59 on the 5th.
        tool.service.create_event(title="Busy", start="2030-01-01T12:00", end="2030-01-03T10:00")
        tool.service.create_event(title="Busy", start="2030-01-03T11:00", end="2030-01-05T10:00")
        tool.service.create_event(title="Busy", start="2030-01-05T10:59", end="2030-01-09T00:00")

        text = tool.succeeded({"action": "find_free_time"})

        assert text == (
            "free: 1\nwindow: 2030-01-01T12:00+01:00 to 2030-01-08T12:00+01:00\n"
            "timezone: Europe/Berlin\n"
            "complete: true\n\n"
            "2030-01-03T10:00+01:00 to 2030-01-03T11:00+01:00 (1h)"
        )

    def test_no_free_span_is_named(self, tool: CalendarTool) -> None:
        tool.service.create_event(title="Busy", start="2030-01-07")

        text = tool.succeeded(
            {"action": "find_free_time", "time_min": "2030-01-07", "time_max": "2030-01-08"}
        )

        assert "free: 0" in text
        assert "note: No free span of 1h or more in this window." in text


class TestUpdate:
    @pytest.mark.parametrize("clear_field", [None, "description", "location"])
    @pytest.mark.parametrize("explicit_action", [True, False])
    def test_update_changes_only_the_fields_sent(
        self, tool: CalendarTool, clear_field: str | None, explicit_action: bool
    ) -> None:
        event = tool.service.create_event(
            title="Dentist", start="2030-01-10T15:00", location="Dr. Weiss", description="Card."
        )

        arguments = {"id": event.id, "title": "Dentist checkup"}
        if explicit_action:
            arguments["action"] = "update"
        if clear_field:
            arguments[clear_field] = ""
        text = tool.succeeded(arguments)

        updated = tool.only_event()
        assert updated.title == "Dentist checkup"
        assert (updated.start, updated.end, updated.location, updated.description) == (
            event.start,
            event.end,
            None if clear_field == "location" else event.location,
            None if clear_field == "description" else event.description,
        )
        assert "title: Dentist checkup" in text

    def test_a_new_start_alone_keeps_the_length(self, tool: CalendarTool) -> None:
        event = tool.service.create_event(
            title="Workshop", start="2030-01-10T15:00", end="2030-01-10T17:30"
        )

        tool.succeeded({"action": "update", "id": event.id, "start": "2030-01-11T09:00"})

        assert (tool.only_event().start, tool.only_event().end) == (
            "2030-01-11T09:00:00",
            "2030-01-11T11:30:00",
        )

    def test_empty_rrule_stops_repeating(self, tool: CalendarTool) -> None:
        standup = _standup(tool)

        tool.refused({"action": "update", "id": standup, "recurrence": ["RRULE:"]})
        text = tool.succeeded({"action": "update", "id": standup, "rrule": ""})

        assert tool.only_event().rrule is None
        assert "rrule" not in text and "next" not in text

    @pytest.mark.parametrize(
        ("start", "rrule", "keys", "changes", "actions"),
        [
            pytest.param(
                "2030-01-07",
                "FREQ=WEEKLY;BYDAY=MO,TU",
                ("2030-01-14", "2030-01-15"),
                {"start": "2030-01-08"},
                ("delete", "delete"),
                id="removed-occurrences",
            ),
            pytest.param(
                "2030-01-07T09:00",
                "FREQ=DAILY;UNTIL=20300109T090000",
                ("2030-01-08T09:00:00", "2030-01-09T09:00:00"),
                {"start": "2030-01-08T09:00"},
                ("update", "update"),
                id="changed-occurrences-at-until",
            ),
            pytest.param(
                "2030-01-07",
                "FREQ=WEEKLY;BYDAY=MO,TU",
                ("2030-01-14", "2030-01-15"),
                {"start": "2030-01-08"},
                ("delete", "update"),
                id="removed-and-changed-occurrences",
            ),
            pytest.param(
                "2030-01-08T09:00",
                "FREQ=WEEKLY;BYDAY=MO,TU",
                ("2030-01-14T09:00:00", "2030-01-15T09:00:00"),
                {"start": "2030-01-07T09:00"},
                ("update", "delete"),
                id="backward-move-collides-with-earlier-kept-key",
            ),
            pytest.param(
                "2030-01-07T09:00",
                "FREQ=DAILY;BYHOUR=9,17",
                ("2030-01-08T09:00:00", "2030-01-08T17:00:00"),
                {"start": "2030-01-07", "rrule": "FREQ=DAILY"},
                ("delete", "update"),
                id="timed-to-all-day-merges-two-times",
            ),
        ],
    )
    def test_series_change_refuses_colliding_exceptions(
        self,
        tool: CalendarTool,
        tmp_path: Path,
        start: str,
        rrule: str,
        keys: tuple[str, str],
        changes: dict[str, str],
        actions: tuple[str, str],
    ) -> None:
        event = tool.service.create_event(title="Series", start=start, rrule=rrule)
        for key, action in zip(keys, actions, strict=True):
            item_id = occurrence_id(event.id, key)
            if action == "delete":
                asyncio.run(tool.service.delete_occurrence(item_id))
            else:
                asyncio.run(tool.service.update_occurrence(item_id, title=key))
        stored = tmp_path / "calendar" / "events.json"
        before = stored.read_bytes()
        notifications: list[None] = []
        tool.service.add_changed_callback(lambda: notifications.append(None))

        message = tool.refused(
            {"action": "update", "id": event.id, "title": "Must not change", **changes}
        )

        assert all(key in message for key in keys)
        assert stored.read_bytes() == before
        assert notifications == []

    @pytest.mark.parametrize("action", ["update", "delete"])
    def test_an_occurrence_id_changes_or_deletes_only_that_occurrence(
        self, tool: CalendarTool, monkeypatch: pytest.MonkeyPatch, action: str
    ) -> None:
        _now(monkeypatch, datetime(2030, 1, 8, 12, tzinfo=UTC))
        standup = _standup(tool)
        target = f"{standup}_20300109T0900"
        changes = (
            {"kind": "event", "title": "Long standup", "end": "2030-01-09T10:00"}
            if action == "update"
            else {}
        )
        result, text = tool.call({"action": action, "id": target, **changes})
        assert result["ok"], text
        listing = tool.succeeded(
            {"action": "list", "time_min": "2030-01-07", "time_max": "2030-01-15"}
        )
        if action == "update":
            assert result["data"]["id"] == target
            assert result["data"]["end"] == "2030-01-09T10:00+01:00"
            assert f"id: {target}\nseries: {standup}\ntitle: Long standup" in listing
        else:
            assert target not in listing
            assert f"{standup}_20300114T0900" in result["data"]["next"]
        assert f"id: {standup}_20300107T0900" in listing
        assert f"id: {standup}_20300114T0900" in listing
        assert tool.only_event().title == "Standup"

    def test_rule_of_an_occurrence_does_not_redirect_other_edits_to_the_series(
        self, tool: CalendarTool
    ) -> None:
        standup = _standup(tool)

        message = tool.refused(
            {
                "action": "update",
                "id": f"{standup}_20300109T0900",
                "title": "One day only",
                "rrule": "FREQ=DAILY",
            }
        )

        assert standup in message and "rrule" in message
        assert "Send:" not in message

    def test_a_date_does_not_move_a_timed_occurrence(self, tool: CalendarTool) -> None:
        standup = _standup(tool)

        message = tool.refused(
            {"action": "update", "id": f"{standup}_20300109T0900", "start": "2030-01-12"}
        )

        assert "start must be a date-time: an occurrence keeps the event's kind" in message
        assert tool.only_event().overrides == {}

    def test_update_needs_a_change(self, tool: CalendarTool) -> None:
        event_id = tool.service.create_event(title="Dentist", start="2030-01-10T15:00").id

        message = tool.refused({"action": "update", "id": event_id})

        assert message == (
            "calendar was not run: update needs a field to change: title, start, end, "
            'description, location, rrule, timezone or reminder_minutes. Send: {"action":"update",'
            f'"id":"{event_id}",'
            '"start":"<2030-01-10T15:00 or 2030-01-10>"}'
        )


class TestIds:
    @pytest.mark.parametrize(
        ("call", "message"),
        [
            (
                {"action": "update", "title": "Dentist", "start": "2030-01-10T16:00"},
                'calendar was not run: update needs the event "id"; {"action":"list",'
                '"query":"Dentist"} shows events and their ids. Send: {"action":"update",'
                '"id":"<event id from list>","title":"Dentist","start":"2030-01-10T16:00"}',
            ),
            (
                {"action": "delete"},
                'calendar was not run: delete needs the event "id"; {"action":"list"} shows '
                'events and their ids. Send: {"action":"delete","id":"<event id from list>"}',
            ),
        ],
    )
    def test_update_and_delete_need_an_id(
        self, tool: CalendarTool, call: dict[str, Any], message: str
    ) -> None:
        received = tool.refused(call)
        corrected = json.loads(received.split(" Send: ", 1)[1])
        assert corrected["action"] == call["action"]
        assert corrected["id"] == STAND_INS["id"]
        assert '"action":"search"' in received

    @pytest.mark.parametrize(
        ("item_id", "listing"),
        [
            ("evt_missing", '{"action":"search"}'),
            # An occurrence of an unknown event names the list of all events.
            ("evt_missing_20300108T0900", '{"action":"search"}'),
        ],
    )
    @pytest.mark.parametrize("action", ["update", "delete"])
    def test_unknown_event_names_the_list_call(
        self, tool: CalendarTool, action: str, item_id: str, listing: str
    ) -> None:
        _standup(tool)
        before = [event.to_dict() for event in tool.events()]

        changes = {"title": "Moved"} if action == "update" else {}

        envelope, _text = tool.call({"action": action, "id": item_id, **changes})

        message = envelope["error"]["message"]
        assert envelope["error"]["code"] == "event_not_found"
        assert message.startswith("calendar was not run: ") and listing in message
        assert [event.to_dict() for event in tool.events()] == before

    def test_unknown_occurrence_names_the_list_call_that_shows_the_series(
        self, tool: CalendarTool
    ) -> None:
        standup = _standup(tool)

        envelope, _text = tool.call({"action": "delete", "id": f"{standup}_20300108T0900"})

        message = envelope["error"]["message"]
        assert message.startswith("calendar was not run: ")
        assert f'{{"action":"get","id":"{standup}"}}' in message
        assert f"{standup}_20300107T0900" in tool.succeeded(
            {"action": "list", "id": standup, "time_min": "2030-01-01"}
        )


@pytest.mark.parametrize("sync_failed", [False, True])
def test_delete_reports_the_cron_jobs_it_removed(
    tool: CalendarTool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_failed: bool
) -> None:
    standup = _standup(tool)
    job = _bind_job(tool, standup)

    if sync_failed:
        fail_cron_sync(monkeypatch, tmp_path)
    result, text = tool.call({"action": "delete", "id": standup})

    assert tool.events() == [] and tool.cron.list_jobs() == []
    assert result["ok"] and job in result["data"]["deleted_cron_jobs"]
    if sync_failed:
        assert result["data"]["durability_warning"] in text
        return
    assert text == (
        f"id: {standup}\ntitle: Standup\nstatus: deleted with all its occurrences\n"
        f'deleted_cron_jobs: {job} "Agenda"'
    )


def _fail_writes(monkeypatch: pytest.MonkeyPatch, module: str) -> None:
    def refuse(path: Path, *_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(13, "Zugriff verweigert", str(path))

    monkeypatch.setattr(f"{module}.write_json_document", refuse)


@pytest.mark.parametrize(
    "call",
    [
        {"action": "create", "title": "Dentist", "start": "2030-01-10T15:00"},
        {"action": "update", "id": "{standup}", "title": "Moved"},
        {"action": "update", "id": "{standup}_20300109T0900", "title": "Moved"},
        {"action": "delete", "id": "{standup}"},
        {"action": "delete", "id": "{standup}_20300109T0900"},
    ],
)
def test_a_calendar_that_cannot_be_saved_changes_nothing(
    tool: CalendarTool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, call: dict[str, str]
) -> None:
    standup = _standup(tool)
    before = [event.to_dict() for event in tool.events()]
    _fail_writes(monkeypatch, "core.calendar.service")

    envelope, text = tool.call(
        {key: value.replace("{standup}", standup) for key, value in call.items()}
    )

    assert envelope["error"]["code"] == "calendar_storage_error"
    assert str(tmp_path) not in text and "Zugriff" not in text
    assert [event.to_dict() for event in tool.events()] == before
    monkeypatch.undo()
    reloaded = CalendarService(tmp_path, tz="Europe/Berlin").list_events()
    assert [event.to_dict() for event in reloaded] == before


@pytest.mark.parametrize("action", ["update", "delete"])
def test_calendar_keeps_published_changes_when_directory_sync_fails(
    tool: CalendarTool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    event_id = _standup(tool)
    _bind_job(tool, event_id)
    observed: list[list[str]] = []
    tool.service.add_changed_callback(lambda: observed.append([e.title for e in tool.events()]))

    def fail_sync(_temp: Path, target: Path) -> None:
        if target == tmp_path / "calendar" / "events.json":
            raise OSError("directory flush failed")

    with monkeypatch.context() as patch:
        patch.setattr("core.utils.atomic._fsync_replace_directories", fail_sync)
        change = {"title": "Moved"} if action == "update" else {}
        result, text = tool.call({"action": action, "id": event_id, **change})

    assert result["error"]["code"] == "calendar_storage_error"
    assert not result["error"].get("retryable") and str(tmp_path) not in text
    expected = ["Moved"] if action == "update" else []
    assert observed == [expected]
    assert bool(tool.cron.list_jobs()) == (action == "update")
    assert [event.title for event in calendar_tool(tmp_path).events()] == expected
    tool.succeeded({"action": "create", "title": "Other", "start": "2032-01-10"})
    assert sorted(event.title for event in calendar_tool(tmp_path).events()) == [*expected, "Other"]


@pytest.mark.parametrize("failure", ["write", "older-catalog", "newer-catalog"])
def test_failed_notification_storage_does_not_leave_the_requested_reminder(
    tool: CalendarTool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    if failure == "write":
        _fail_writes(monkeypatch, "core.automation.cron")
    else:
        catalog = tmp_path / "cron" / "jobs.json"
        catalog.parent.mkdir(exist_ok=True)
        version = 1 if failure == "older-catalog" else 3
        catalog.write_text(json.dumps({"format_version": version, "jobs": []}), encoding="utf-8")
        tool = calendar_tool(tmp_path)
    envelope, text = tool.call(
        {"action": "create", "title": "Call", "start": "2030-01-10", "kind": "reminder"}
    )

    assert envelope["error"]["code"] == "cron_storage_error"
    assert str(tmp_path) not in text and "Zugriff" not in text
    assert ("vbot data-store convert --yes" in text) == (failure == "older-catalog")
    assert tool.events() == [] and tool.cron.list_jobs() == []
    existing = tool.service.create_event(title="Original", start="2032-01-10")
    failed, text = tool.call(
        {"action": "update", "id": existing.id, "title": "Changed", "reminder_minutes": [10]}
    )
    assert failed["error"]["code"] == "cron_storage_error"
    assert ("vbot data-store convert --yes" in text) == (failure == "older-catalog")
    assert tool.only_event() == existing and tool.cron.list_jobs() == []
    assert calendar_tool(tmp_path).only_event() == existing


@pytest.mark.parametrize("kind", ["event", "reminder"])
def test_update_replaces_only_calendar_notifications(
    tool: CalendarTool, kind: str, tmp_path: Path
) -> None:
    tool.succeeded(
        {
            "action": "create",
            "kind": kind,
            "title": "Call",
            "start": "2032-01-10",
            "reminder_minutes": [60, 15, 10, 8],
        }
    )
    event = tool.only_event()
    original = {job.event_offset_minutes: job for job in tool.cron.list_jobs()}
    # A manually edited job, an older unmarked job and an independently scheduled job all survive.
    edit = original[-60]
    asyncio.run(tool.cron.update_job(edit.id, prompt="Send the agenda"))
    manual = _bind_job(tool, event.id)
    jobs_path = tmp_path / "cron" / "jobs.json"
    payload = json.loads(jobs_path.read_text("utf-8"))
    for row in payload["jobs"]:
        if row["id"] == original[-8].id:
            row["name"] = "Renamed by an older Cron writer"
        if row["id"] == original[-10].id or (
            kind == "reminder" and row["event_offset_minutes"] == 0
        ):
            row.pop("calendar_reminder", None)
    jobs_path.write_text(json.dumps(payload), encoding="utf-8")
    tool = calendar_tool(tmp_path)
    prior = {job.id: job for job in tool.cron.list_jobs()}
    preserved = {edit.id, manual, original[-8].id, original[-10].id} | (
        {original[0].id} if kind == "reminder" else set()
    )
    call = {
        "action": "update",
        "id": event.id,
        "kind": kind,
        "title": "New title",
        "reminder_minutes": [15, 5, 15],
    }
    other_kind = "reminder" if kind == "event" else "event"
    message = tool.refused({**call, "kind": other_kind})
    assert kind in message and other_kind in message
    assert {job.id: job for job in tool.cron.list_jobs()} == prior
    result, text = tool.call(call)
    assert result["ok"], text
    assert result["data"]["reminder_minutes"] == [5, 15]
    assert "Other cron jobs" in text
    jobs = {job.id: job for job in tool.cron.list_jobs()}
    assert original[-15].id in jobs and len(jobs) == len(preserved) + 2
    assert all(jobs[key] == prior[key] for key in preserved)
    assert tool.only_event().title == "New title"
    assert tool.only_event().kind == kind
    tool.succeeded(call)
    tool.succeeded({"action": "update", "id": event.id, "location": "Office"})
    assert {job.id: job for job in tool.cron.list_jobs()} == jobs
    cleared, text = tool.call({"id": event.id, "reminder_minutes": []})
    assert cleared["ok"], text
    assert cleared["data"]["reminder_minutes"] == []
    assert {job.id: job for job in tool.cron.list_jobs()} == {key: prior[key] for key in preserved}


def test_update_preserves_the_at_start_point_reminder_and_checks_scheduling_access(
    tool: CalendarTool, tmp_path: Path
) -> None:
    tool.succeeded({"action": "create", "title": "Call", "kind": "reminder", "start": "2032-01-10"})
    event = tool.only_event()
    [point] = tool.cron.list_jobs()
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    response, text = tool.call(
        {"action": "update", "id": event.id, "reminder_minutes": [5]}, permissions=boundary
    )
    assert response["ok"], text
    jobs = tool.cron.list_jobs()
    advance = next(job for job in jobs if job.id != point.id)
    assert advance.ceiling() == boundary.ceiling(source="cron")
    unavailable = calendar_tool(tmp_path, cron_offered=False)
    message = unavailable.refused(
        {"action": "update", "id": event.id, "title": "Changed", "reminder_minutes": [15]}
    )
    assert "cannot schedule" in message and unavailable.cron.list_jobs() == jobs
    tool.succeeded({"action": "update", "id": event.id, "reminder_minutes": []})
    assert tool.cron.list_jobs() == [point]
    asyncio.run(tool.cron.delete_job(point.id))
    tool.succeeded({"action": "update", "id": event.id, "reminder_minutes": [5]})
    assert sorted(
        job.event_offset_minutes
        for job in tool.cron.list_jobs()
        if job.is_calendar_reminder and job.event_offset_minutes is not None
    ) == [-5, 0]


@pytest.mark.asyncio
async def test_concurrent_calendar_updates_keep_each_patch_together(tool: CalendarTool) -> None:
    event = tool.service.create_event(title="Call", start="2032-01-10")
    calls = [
        tool.call_async(
            {"action": "update", "id": event.id, "title": f"Notice {n}", "reminder_minutes": [n]}
        )
        for n in (10, 20)
    ]
    for response, text in await asyncio.gather(*calls):
        assert response["ok"], text
    [job] = tool.cron.list_jobs()
    assert tool.only_event().title == f"Notice {-int(job.event_offset_minutes or 0)}"


@pytest.mark.parametrize("replacement", [[30], []], ids=["add", "remove"])
def test_mixed_reminder_update_restores_the_matching_event_and_jobs(
    tool: CalendarTool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: list[int]
) -> None:
    tool.succeeded(
        {"action": "create", "title": "Before", "start": "2032-01-10", "reminder_minutes": [15]}
    )
    event = tool.only_event()
    calendar_path = tmp_path / "calendar" / "events.json"
    cron_path = tmp_path / "cron" / "jobs.json"
    before = cron_path.read_bytes()
    staged = b""
    write = tool.cron._write_jobs

    def capture(rows: list[Any]) -> None:
        nonlocal staged
        staged = calendar_path.read_bytes()
        assert json.loads(staged)["events"][0]["title"] == "Before"
        write(rows)

    def unreadable(**_kwargs: Any) -> None:
        raise CronStorageError("Cannot reread the published jobs")

    monkeypatch.setattr(tool.cron, "_write_jobs", capture)
    monkeypatch.setattr(tool.cron, "_load_jobs", unreadable)
    fail_cron_sync(monkeypatch, tmp_path)
    envelope, text = tool.call(
        {"action": "update", "id": event.id, "title": "After", "reminder_minutes": replacement}
    )
    assert envelope["ok"] and envelope["data"]["id"] == event.id
    assert envelope["data"]["reminder_minutes"] == replacement
    assert envelope["data"]["durability_warning"] in text and "private-path" not in text
    assert tool.only_event().title == "After"
    assert [-(job.event_offset_minutes or 0) for job in tool.cron.list_jobs()] == replacement
    after = cron_path.read_bytes()
    for durable, title in ((before, "Before"), (after, "After")):
        calendar_path.write_bytes(staged)
        cron_path.write_bytes(durable)
        reopened = calendar_tool(tmp_path)
        assert reopened.only_event().title == title
        assert "pending_event" not in json.loads(calendar_path.read_bytes())
        assert [-(job.event_offset_minutes or 0) for job in reopened.cron.list_jobs()] == (
            [15] if durable == before else replacement
        )


def test_automation_edit_preserves_evidence_for_unconfirmed_calendar_change(
    tool: CalendarTool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = tool.service.create_event(title="Before", start="2032-01-10")
    write = tool.service._write_events

    def fail_promotion(*args: Any, **kwargs: Any) -> None:
        if "pending_event" not in kwargs:
            raise CalendarStorageError("Calendar unavailable")
        write(*args, **kwargs)

    monkeypatch.setattr(tool.service, "_write_events", fail_promotion)
    failed, text = tool.call(
        {"action": "update", "id": event.id, "title": "After", "reminder_minutes": [15]}
    )
    assert not failed["ok"] and "Cannot confirm" in text
    [job] = tool.cron.list_jobs()
    with pytest.raises(CronStorageError, match="pending notification"):
        asyncio.run(tool.cron.delete_job(job.id))
    recovered = calendar_tool(tmp_path)
    assert recovered.only_event().title == "After"
    asyncio.run(recovered.cron.delete_job(job.id))
    assert recovered.cron.list_jobs() == []


def test_pending_reminder_names_its_entry_until_the_automation_catalog_is_converted(
    tool: CalendarTool, tmp_path: Path
) -> None:
    tool.succeeded({"action": "list"})
    cron_path = tmp_path / "cron" / "jobs.json"
    cron_path.write_text('{"format_version": 1, "jobs": []}', encoding="utf-8")
    call = {"action": "create", "kind": "reminder", "title": "Call", "start": "2030-01-10"}
    envelope, text = tool.call(call)
    calendar_path = tmp_path / "calendar" / "events.json"
    staged = calendar_path.read_bytes()
    pending_id = json.loads(staged)["pending_event"]["id"]
    assert not envelope["ok"] and pending_id in text and "Cannot confirm" in text
    assert "vbot data-store convert --yes" in text
    assert tool.call(call)[1] == text
    assert calendar_path.read_bytes() == staged
    assert convert_automation_documents(tmp_path)
    assert calendar_tool(tmp_path).events() == []
    assert "pending_event" not in json.loads(calendar_path.read_bytes())


@pytest.mark.parametrize("failure", ["write", "older-catalog"])
def test_a_deleted_event_whose_cron_jobs_cannot_be_deleted_says_so(
    tool: CalendarTool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    standup = _standup(tool)
    job = _bind_job(tool, standup)
    if failure == "older-catalog":
        path = tmp_path / "cron" / "jobs.json"
        catalog = json.loads(path.read_bytes())
        catalog["format_version"] = 1
        path.write_text(json.dumps(catalog), encoding="utf-8")
    else:
        _fail_writes(monkeypatch, "core.automation.cron")

    envelope, text = tool.call({"action": "delete", "id": standup})

    assert envelope["error"]["code"] == "cron_storage_error"
    assert standup in text and str(tmp_path) not in text
    assert ("vbot data-store convert --yes" in text) == (failure == "older-catalog")
    assert tool.events() == []
    assert [item.id for item in tool.cron.list_jobs()] == [job]


@pytest.mark.parametrize("action", ["update", "delete"])
def test_changes_wait_for_the_reference_lock(tool: CalendarTool, action: str) -> None:
    event_id = tool.service.create_event(title="Dentist", start="2030-01-10T15:00").id
    call = (
        {"action": action, "id": event_id, "title": "Moved"}
        if action == "update"
        else {
            "action": action,
            "id": event_id,
        }
    )

    async def scenario() -> None:
        async with tool.reference_lock:
            task = asyncio.create_task(tool.call_async(call))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not task.done()
            assert tool.only_event().title == "Dentist"
        envelope, _text = await task
        assert envelope["ok"] is True

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("arguments", "labels"),
    [
        ({"summary": "Dentist", "start": "2030-01-10T15:00"}, ["create", "Dentist"]),
        ({"action": "list", "q": "piano"}, ["list", "piano"]),
        # Calls persisted before the calendar lost its actions still render.
        ({"action": "add_action", "id": "evt_1", "prompt": "Remind me."}, ["update", "evt_1"]),
        ({"action": "update_action", "id": "evt_1", "action_id": "act_1"}, []),
        (
            {"action": "find_free", "when": "this week", "duration": 30},
            ["find_free_time", "this week"],
        ),
    ],
)
def test_display_labels_the_meant_action(
    tool: CalendarTool, arguments: dict[str, Any], labels: list[str]
) -> None:
    display = tool.registry.display_for_call(CALENDAR_TOOL_NAME, arguments)

    assert [part["value"] for part in display.get("primary", [])] == labels


@pytest.mark.parametrize("kind", ["event", "occurrence"])
def test_get_reads_exact_identity_and_full_details(tool: CalendarTool, kind: str) -> None:
    series = _standup(tool)
    changed = f"{series}_20300109T0900"
    removed = f"{series}_20300107T0900"
    description = "Full changed detail " * 100
    asyncio.run(tool.service.update_occurrence(changed, title="Changed", description=description))
    asyncio.run(tool.service.delete_occurrence(removed))
    target = series if kind == "event" else changed
    result, text = tool.call({"action": "get", "id": target})
    assert result["ok"], text
    assert tool.call({"action": "get", "id": target, "title": "Old title"})[0] == result
    assert result["data"]["complete"] is True
    content = result["data"]["content"]
    assert content.startswith(f"id: {target}\n")
    if kind == "event":
        assert f"removed_occurrences: {removed}" in content
        assert f"changed_occurrences: {changed}" in content
    else:
        assert f"series: {series}" in content
        assert description.strip() in content
        assert f"{series}_20300114T0900" not in content
        # The tolerated original-start form has the same exact read target.
        assert (
            tool.call({"action": "list", "id": series, "original_start": "2030-01-09T09:00"})[0]
            == result
        )


def test_search_is_global_and_preserves_literal_query_text(tool: CalendarTool) -> None:
    old = tool.service.create_event(title="TBD", start="2000-01-01")
    future = tool.service.create_event(title="Future", start="2050-01-01", rrule="FREQ=YEARLY")
    asyncio.run(tool.service.update_occurrence(occurrence_id(future.id, "2051-01-01"), title="TBD"))
    result, text = tool.call({"action": "search", "query": "TBD"})
    assert result["ok"], text
    assert result["data"]["events"] == 2
    assert f"id: {old.id}" in text and f"id: {future.id}" in text
    assert f"matching_occurrences: {future.id}_20510101" in text
    bounded, _ = tool.call(
        {"action": "list", "query": "TBD", "time_min": "2030-01-01", "time_max": "2031-01-01"}
    )
    assert bounded["data"]["occurrences"] == 0
    target = occurrence_id(future.id, "2051-01-01")
    for action in ("list", "search"):
        by_id = {"action": action, "id": target}
        for query in ("Future", "Absent"):
            no_match, _ = tool.call({**by_id, "query": query})
            assert no_match["data"]["occurrences"] == 0 and "content" not in no_match["data"]
        matched, _ = tool.call({**by_id, "query": "tbd"})
        assert matched["data"]["occurrences"] == 1 and target in matched["data"]["content"]
    by_series, _ = tool.call({"action": "search", "id": future.id, "query": "TBD"})
    assert by_series["data"]["events"] == 1 and target in by_series["data"]["content"]


@pytest.mark.parametrize("bound_names", [("start", "end"), ("time_min", "time_max")])
def test_search_date_aliases_retain_the_window(
    tool: CalendarTool, bound_names: tuple[str, str]
) -> None:
    old = tool.service.create_event(title="Needle", start="2000-01-01")
    current = tool.service.create_event(title="Needle", start="2030-01-01")
    result, text = tool.call(
        {
            "action": "search",
            "query": "Needle",
            bound_names[0]: "2030-01-01",
            bound_names[1]: "2031-01-01",
        }
    )
    assert result["ok"], text
    assert result["data"]["occurrences"] == 1
    assert current.id in text and old.id not in text


def test_named_zone_mutations_and_results_keep_local_intent(tool: CalendarTool) -> None:
    result, text = tool.call(
        {
            "action": "create",
            "title": "New York",
            "start": "2030-03-03T09:00",
            "timezone": "America/New_York",
            "rrule": "FREQ=WEEKLY;COUNT=6",
        }
    )
    assert result["ok"], text
    event = tool.only_event()
    assert (event.start, event.tz_name) == ("2030-03-03T09:00:00", "America/New_York")
    listed, text = tool.call({"action": "list", "time_min": "2030-03-01", "time_max": "2030-04-10"})
    assert listed["data"]["occurrences"] == 6
    assert text.count("timezone: America/New_York") == 6
    assert "2030-03-03T09:00-05:00" in text and "2030-03-10T09:00-04:00" in text
    moved, text = tool.call(
        {
            "action": "update",
            "id": occurrence_id(event.id, "2030-03-10T09:00:00"),
            "start": "2030-03-10T02:30",
            "end": "2030-03-10T03:30",
        }
    )
    assert moved["ok"], text
    assert (moved["data"]["start"], moved["data"]["end"]) == (
        "2030-03-10T03:30-04:00",
        "2030-03-10T04:30-04:00",
    )
    tool.succeeded({"action": "update", "id": event.id, "start": "2030-03-03T10:00"})
    assert tool.only_event().start == "2030-03-03T10:00:00"
    assert tool.only_event().tz_name == "America/New_York"
