"""Tests for the local calendar service: events, occurrences, expansion and storage."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any, TypedDict
from unittest.mock import Mock
from zoneinfo import ZoneInfoNotFoundError

import pytest

from core.calendar import (
    CalendarEventNotFoundError,
    CalendarService,
    CalendarStorageError,
    CalendarValidationError,
    _expansion,
    occurrence_id,
    parse_occurrence_id,
    validate_calendar_events_file,
)


class _OccurrenceMove(TypedDict, total=False):
    start: str


@pytest.fixture()
def service(tmp_path: Path) -> CalendarService:
    return CalendarService(tmp_path, tz="Europe/Berlin")


def _window(service: CalendarService, lower: str, upper: str) -> list[Any]:
    window_start, window_end = service.parse_window(lower, upper)
    return service.occurrences_in_window(window_start, window_end)


@pytest.mark.parametrize("start", ["2026-09-03", "2026-09-03T09:00:00"])
def test_occurrence_limit_applies_to_each_event(service, start, monkeypatch):
    events = [
        service.create_event(title=title, start=start, rrule="FREQ=DAILY")
        for title in ("First", "Second")
    ]
    resolved = 0
    occurrence = _expansion._occurrence

    def resolve(*args):
        nonlocal resolved
        resolved += 1
        return occurrence(*args)

    monkeypatch.setattr(_expansion, "_occurrence", resolve)
    occurrences = service.occurrences_in_window(
        datetime(2026, 9, 3, tzinfo=UTC), datetime(2050, 9, 10, tzinfo=UTC), max_per_event=2
    )
    assert len(occurrences) == 4
    assert resolved < 20
    for event in events:
        assert sum(item.event_id == event.id for item in occurrences) == 2


@pytest.mark.parametrize("limit", [0, True, 1.5])
def test_invalid_occurrence_limit_is_rejected(service, limit):
    with pytest.raises(CalendarValidationError):
        service.occurrences_in_window(
            datetime(2026, 9, 3, tzinfo=UTC), datetime(2026, 9, 10, tzinfo=UTC), max_per_event=limit
        )


class TestCreateEvent:
    @pytest.mark.parametrize(
        "start", ["2026-09-03T15:00", "2026-09-03T15:00:00+02:00", "2026-09-03T13:00:00Z"]
    )
    def test_timed_event_keeps_local_times_in_the_server_zone(
        self, service: CalendarService, start: str
    ) -> None:
        event = service.create_event(title="Dentist", start=start)

        assert (event.start, event.end, event.tz_name) == (
            "2026-09-03T15:00:00",
            "2026-09-03T16:00:00",
            "Europe/Berlin",
        )
        assert (event.all_day, event.recurring, event.description, event.location) == (
            False,
            False,
            None,
            None,
        )

    def test_end_description_and_location_are_kept(self, service: CalendarService) -> None:
        event = service.create_event(
            title=" Review ",
            start="2026-09-03T15:00",
            end=" 2026-09-03T17:30+02:00 ",
            description="Bring the draft.\nPrint it.",
            location="  Room 4 ",
        )

        assert (event.title, event.end, event.description, event.location) == (
            "Review",
            "2026-09-03T17:30:00",
            "Bring the draft.\nPrint it.",
            "Room 4",
        )

    @pytest.mark.parametrize(
        ("end", "stored_end"),
        [
            pytest.param(None, "2026-09-15", id="default-one-day"),
            pytest.param("2026-09-14", "2026-09-15", id="end-on-start-day-is-one-day"),
            pytest.param("2026-09-17", "2026-09-17", id="exclusive-end"),
        ],
    )
    def test_all_day_event_has_an_exclusive_end_date(
        self, service: CalendarService, end: str | None, stored_end: str
    ) -> None:
        event = service.create_event(title="Holiday", start="2026-09-14", end=end)

        assert (event.all_day, event.tz_name, event.start, event.end) == (
            True,
            None,
            "2026-09-14",
            stored_end,
        )

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            pytest.param({"title": "  "}, "title", id="empty-title"),
            pytest.param({"start": "next tuesday"}, "start", id="invalid-start"),
            pytest.param({"end": "2026-09-14T08:00"}, "end must be after start", id="end-first"),
            pytest.param({"end": "2026-09-15"}, "end", id="end-kind"),
            pytest.param({"end": "2026-10-20T09:00"}, "at most 30 days", id="too-long"),
            pytest.param({"start": "0999-01-01T09:00"}, "between the years", id="year"),
            pytest.param(
                {"start": "0001-01-01T00:00+23:59"}, "between the years", id="zone-overflow"
            ),
            pytest.param({"location": "x" * 501}, "location must not exceed", id="location"),
        ],
    )
    def test_rejects_invalid_fields(
        self, service: CalendarService, fields: dict[str, Any], message: str
    ) -> None:
        with pytest.raises(CalendarValidationError, match=message):
            service.create_event(**{"title": "X", "start": "2026-09-14T09:00", **fields})
        assert service.list_events() == []

    def test_rejects_unknown_constructor_timezone(self, tmp_path: Path) -> None:
        with pytest.raises(CalendarValidationError, match="IANA"):
            CalendarService(tmp_path, tz="Mars/Olympus")

    def test_events_keep_the_zone_of_their_creation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = CalendarService(tmp_path, tz="UTC")
        input_time = service._input_time

        def change_timezone_after_start(value, field_name, *args, **kwargs):
            result = input_time(value, field_name, *args, **kwargs)
            if field_name == "start":
                service.set_timezone("Europe/Berlin")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(service, "_input_time", change_timezone_after_start)
            before = service.create_event(
                title="Before", start="2026-01-15T09:00:00", end="2026-01-15T10:00:00Z"
            )
        assert before.end_utc == "2026-01-15T10:00:00+00:00"

        after = service.create_event(title="After", start="2026-01-15T09:00:00")

        assert service.system_timezone_name() == "Europe/Berlin"
        assert service.get_event(before.id).tz_name == "UTC"
        assert after.tz_name == "Europe/Berlin"
        starts = {
            item.title: item.start_utc for item in _window(service, "2026-01-15", "2026-01-15")
        }
        assert starts == {
            "Before": datetime(2026, 1, 15, 9, tzinfo=UTC),
            "After": datetime(2026, 1, 15, 8, tzinfo=UTC),
        }

    def test_capacity_limit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = CalendarService(tmp_path)
        from core.calendar.service import MAX_CALENDAR_EVENTS

        monkeypatch.setattr(service, "_save_events", lambda: None)
        for index in range(MAX_CALENDAR_EVENTS):
            service.create_event(title=f"e{index}", start="2026-09-14")
        with pytest.raises(CalendarValidationError, match="at most"):
            service.create_event(title="overflow", start="2026-09-14")


class TestUpdateEvent:
    def test_update_changes_only_provided_fields(
        self, service: CalendarService, caplog: pytest.LogCaptureFixture
    ) -> None:
        event = service.create_event(
            title="Standup", start="2026-08-31T09:00:00", location="Hall", rrule="FREQ=WEEKLY"
        )
        with caplog.at_level(logging.INFO, logger="vbot.calendar.service"):
            updated = asyncio.run(
                service.update_event(event.id, title="Daily", end="2026-08-31T09:15")
            )
        assert (updated.title, updated.start, updated.end) == (
            "Daily",
            "2026-08-31T09:00:00",
            "2026-08-31T09:15:00",
        )
        assert (updated.location, updated.rrule) == ("Hall", "FREQ=WEEKLY")
        # The log names the changed fields, never the title itself.
        [message] = [r.getMessage() for r in caplog.records if r.name == "vbot.calendar.service"]
        assert "title" in message
        assert "Daily" not in message

    @pytest.mark.parametrize(
        ("created", "start", "expected"),
        [
            pytest.param(
                ("2026-09-03T15:00", "2026-09-03T17:30"),
                "2026-09-04T08:00",
                ("2026-09-04T08:00:00", "2026-09-04T10:30:00"),
                id="timed-keeps-length",
            ),
            pytest.param(
                ("2026-09-14", "2026-09-17"),
                "2026-09-20",
                ("2026-09-20", "2026-09-23"),
                id="all-day-keeps-length",
            ),
            pytest.param(
                ("2026-09-14", "2026-09-17"),
                "2026-09-20T10:00",
                ("2026-09-20T10:00:00", "2026-09-20T11:00:00"),
                id="kind-switch-takes-the-default",
            ),
            pytest.param(
                ("2030-01-01T09:00", "2030-01-01T09:15"),
                "2030-10-27T02:10+01:00",
                ("2030-10-27T02:10:00", "2030-10-27T02:25:00"),
                id="chosen-second-overlap-keeps-length",
            ),
        ],
    )
    def test_new_start_alone_moves_the_end(
        self,
        service: CalendarService,
        created: tuple[str, str],
        start: str,
        expected: tuple[str, str],
    ) -> None:
        event = service.create_event(title="X", start=created[0], end=created[1])

        updated = asyncio.run(service.update_event(event.id, start=start))

        assert (updated.start, updated.end) == expected
        if start.endswith("+01:00"):
            assert service.get_occurrence(updated.id).end_utc == datetime(
                2030, 10, 27, 1, 25, tzinfo=UTC
            )

    @pytest.mark.parametrize(
        ("created", "change", "fields", "exdates", "overrides"),
        [
            pytest.param(
                ("2030-01-07T09:00", "FREQ=WEEKLY"),
                {},
                {"start": "2030-01-08T10:00"},
                ["2030-01-15T10:00:00"],
                {"2030-01-22T10:00:00": {}},
                id="moved-with-the-start",
            ),
            pytest.param(
                ("2030-01-07T09:00", "FREQ=WEEKLY;BYDAY=MO"),
                {},
                {"start": "2030-01-08T09:00"},
                ["2030-01-14T09:00:00"],
                {"2030-01-21T09:00:00": {}},
                id="kept-where-the-rule-still-has-them",
            ),
            pytest.param(
                ("2030-01-07T09:00", "FREQ=WEEKLY"),
                {},
                {"rrule": "FREQ=WEEKLY;INTERVAL=2"},
                [],
                {"2030-01-21T09:00:00": {}},
                id="dropped-where-the-rule-lost-them",
            ),
            pytest.param(
                ("2030-01-07T09:00", "FREQ=WEEKLY"),
                {"start": "2030-01-23T14:00"},
                {"start": "2030-01-07"},
                ["2030-01-14"],
                {"2030-01-21": {"start": "2030-01-23", "end": "2030-01-24"}},
                id="timed-to-all-day-by-date",
            ),
            pytest.param(
                ("2030-01-07", "FREQ=WEEKLY"),
                {"start": "2030-01-23"},
                {"start": "2030-01-08T10:00"},
                ["2030-01-15T10:00:00"],
                {
                    "2030-01-22T10:00:00": {
                        "start": "2030-01-23T10:00:00",
                        "end": "2030-01-23T11:00:00",
                    }
                },
                id="all-day-to-timed-moved",
            ),
            pytest.param(
                ("2030-01-07T09:00", "FREQ=DAILY"),
                {},
                {"start": "2030-01-14T09:00"},
                ["2030-01-21T09:00:00"],
                {"2030-01-28T09:00:00": {}},
                id="moved-target-overlaps-another-original-key",
            ),
            pytest.param(
                ("2030-01-07T09:00", "FREQ=DAILY;UNTIL=20300121T090000"),
                {},
                {"start": "2030-01-08T09:00"},
                ["2030-01-15T09:00:00"],
                {"2030-01-21T09:00:00": {}},
                id="last-exception-stays-within-until",
            ),
        ],
    )
    def test_series_change_carries_its_removed_and_changed_occurrences(
        self,
        service: CalendarService,
        created: tuple[str, str],
        change: _OccurrenceMove,
        fields: dict[str, str],
        exdates: list[str],
        overrides: dict[str, dict[str, str]],
    ) -> None:
        event = service.create_event(title="Weekly", start=created[0], rrule=created[1])
        second, third = [
            occurrence_id(event.id, day + event.start[10:]) for day in ("2030-01-14", "2030-01-21")
        ]
        asyncio.run(service.delete_occurrence(second))
        asyncio.run(service.update_occurrence(third, title="Kept", **change))

        changed = asyncio.run(service.update_event(event.id, **fields))

        assert changed.exdates == exdates
        expected_overrides = {key: {"title": "Kept", **value} for key, value in overrides.items()}
        for value in expected_overrides.values():
            if "T" in value.get("start", ""):
                from zoneinfo import ZoneInfo

                for name in ("start", "end"):
                    value[name + "_utc"] = (
                        datetime.fromisoformat(value[name])
                        .replace(tzinfo=ZoneInfo("Europe/Berlin"))
                        .astimezone(UTC)
                        .isoformat()
                    )
        assert changed.overrides == expected_overrides
        for key in exdates:
            with pytest.raises(CalendarEventNotFoundError):
                service.get_occurrence(occurrence_id(event.id, key))
        for key in overrides:
            assert service.get_occurrence(occurrence_id(event.id, key)).title == "Kept"

    def test_unrepresentable_exception_shift_falls_back_to_its_original_key(self, service):
        event = service.create_event(
            title="Long series", start="8500-01-01", rrule="FREQ=YEARLY;INTERVAL=100"
        )
        asyncio.run(service.delete_occurrence(occurrence_id(event.id, "9900-01-01")))
        changed = asyncio.run(service.update_event(event.id, start="9000-01-01"))
        assert changed.exdates == ["9900-01-01"]

    @pytest.mark.parametrize("rrule", [None, ""])
    def test_stopping_repetition_drops_occurrence_changes(
        self, service: CalendarService, rrule: str | None
    ) -> None:
        event = service.create_event(title="Standup", start="2026-08-31T09:00", rrule="FREQ=WEEKLY")
        asyncio.run(service.delete_occurrence(occurrence_id(event.id, "2026-09-14T09:00:00")))

        updated = asyncio.run(service.update_event(event.id, rrule=rrule))

        assert (updated.rrule, updated.exdates, updated.overrides) == (None, [], {})
        assert updated.start == "2026-08-31T09:00:00"

    def test_update_rejects_unknown_fields(self, service: CalendarService) -> None:
        event = service.create_event(title="X", start="2026-09-14")
        with pytest.raises(CalendarValidationError, match="Unsupported"):
            asyncio.run(service.update_event(event.id, bogus=1))

    def test_update_missing_event(self, service: CalendarService) -> None:
        with pytest.raises(CalendarEventNotFoundError):
            asyncio.run(service.update_event("missing", title="X"))


class TestDeleteEvent:
    def test_delete_removes_event(self, service: CalendarService) -> None:
        event = service.create_event(title="X", start="2026-09-14")
        asyncio.run(service.delete_event(event.id))
        assert service.list_events() == []

    def test_delete_missing_event(self, service: CalendarService) -> None:
        with pytest.raises(CalendarEventNotFoundError):
            asyncio.run(service.delete_event("nope"))


class TestOccurrences:
    def test_occurrence_ids_name_the_original_start(self, service: CalendarService) -> None:
        weekly = service.create_event(title="W", start="2030-01-07T09:00", rrule="FREQ=WEEKLY")
        daily = service.create_event(title="D", start="2030-01-07", rrule="FREQ=DAILY;COUNT=2")
        single = service.create_event(title="S", start="2030-01-08T12:00")

        ids = [item.id for item in _window(service, "2030-01-07", "2030-01-08")]

        assert ids == [
            f"{daily.id}_20300107",
            f"{weekly.id}_20300107T0900",
            f"{daily.id}_20300108",
            single.id,
        ]
        assert parse_occurrence_id(f"{weekly.id}_20300107T0900") == (
            weekly.id,
            "2030-01-07T09:00:00",
        )
        assert parse_occurrence_id(single.id) is None
        occurrence = service.get_occurrence(f"{weekly.id}_20300107T0900")
        assert (occurrence.event_id, occurrence.original_start, occurrence.overridden) == (
            weekly.id,
            "2030-01-07T09:00:00",
            False,
        )
        assert service.get_occurrence(single.id).original_start is None

    def test_update_occurrence_changes_only_that_occurrence(self, service: CalendarService) -> None:
        event = service.create_event(
            title="Standup", start="2030-01-07T09:00", end="2030-01-07T09:30", rrule="FREQ=WEEKLY"
        )
        second = occurrence_id(event.id, "2030-01-14T09:00:00")

        changed = asyncio.run(
            service.update_occurrence(
                second, title="Planning", location="Hall", start="2030-01-15T14:00"
            )
        )

        assert (changed.id, changed.title, changed.location) == (second, "Planning", "Hall")
        assert (changed.start, changed.end, changed.overridden) == (
            "2030-01-15T14:00:00",
            "2030-01-15T14:30:00",
            True,
        )
        assert service.get_event(event.id).overrides == {
            "2030-01-14T09:00:00": {
                "title": "Planning",
                "location": "Hall",
                "start": "2030-01-15T14:00:00",
                "end": "2030-01-15T14:30:00",
                "start_utc": "2030-01-15T13:00:00+00:00",
                "end_utc": "2030-01-15T13:30:00+00:00",
            }
        }
        assert [
            (item.start, item.title) for item in _window(service, "2030-01-07", "2030-01-21")
        ] == [
            ("2030-01-07T09:00:00", "Standup"),
            ("2030-01-15T14:00:00", "Planning"),
            ("2030-01-21T09:00:00", "Standup"),
        ]

    @pytest.mark.parametrize(
        ("start", "key"),
        [
            ("2030-01-07T09:00", "2030-01-14T09:00:00"),
            ("2026-03-22T02:30", "2026-03-29T02:30:00"),
            ("2026-03-22T01:30", "2026-03-29T01:30:00"),
        ],
    )
    def test_changing_an_occurrence_back_drops_its_change(
        self, service: CalendarService, start: str, key: str
    ) -> None:
        event = service.create_event(title="Standup", start=start, rrule="FREQ=WEEKLY")
        second = occurrence_id(event.id, key)
        original = service.get_occurrence(second)
        moved = asyncio.run(
            service.update_occurrence(second, title="Other", start="2030-01-14T10:00")
        )
        assert moved.end == "2030-01-14T11:00:00"

        asyncio.run(
            service.update_occurrence(second, title="Standup", start=original.start_utc.isoformat())
        )

        assert service.get_event(event.id).overrides == {}
        assert service.get_occurrence(second).overridden is False

    def test_occurrence_keeps_the_event_kind(self, service: CalendarService) -> None:
        event = service.create_event(title="Standup", start="2030-01-07T09:00", rrule="FREQ=WEEKLY")

        with pytest.raises(CalendarValidationError, match="keeps the event's kind"):
            asyncio.run(
                service.update_occurrence(
                    occurrence_id(event.id, "2030-01-14T09:00:00"), start="2030-01-14"
                )
            )

    def test_delete_occurrence_removes_it_with_its_change(self, service: CalendarService) -> None:
        event = service.create_event(title="Standup", start="2030-01-07T09:00", rrule="FREQ=WEEKLY")
        second = occurrence_id(event.id, "2030-01-14T09:00:00")
        asyncio.run(service.update_occurrence(second, title="Other"))

        removed = asyncio.run(service.delete_occurrence(second))

        stored = service.get_event(event.id)
        assert (removed.id, removed.title) == (second, "Other")
        assert (stored.exdates, stored.overrides) == (["2030-01-14T09:00:00"], {})
        assert [item.start for item in _window(service, "2030-01-07", "2030-01-21")] == [
            "2030-01-07T09:00:00",
            "2030-01-21T09:00:00",
        ]
        with pytest.raises(CalendarEventNotFoundError):
            service.get_occurrence(second)

    def test_ids_that_name_no_occurrence_are_not_found(self, service: CalendarService) -> None:
        weekly = service.create_event(title="W", start="2030-01-07T09:00", rrule="FREQ=WEEKLY")
        single = service.create_event(title="S", start="2030-01-08T12:00")

        for missing in (
            weekly.id,
            f"{weekly.id}_20300108T0900",
            f"{single.id}_20300108T1200",
            "evt_missing_20300107",
        ):
            with pytest.raises(CalendarEventNotFoundError):
                service.get_occurrence(missing)
            with pytest.raises(CalendarEventNotFoundError):
                asyncio.run(service.delete_occurrence(missing))
        with pytest.raises(CalendarEventNotFoundError):
            asyncio.run(service.update_occurrence(single.id, title="X"))

    def test_iter_occurrences_runs_lazily_in_start_order(self, service: CalendarService) -> None:
        event = service.create_event(title="Daily", start="2030-01-07T09:00", rrule="FREQ=DAILY")
        asyncio.run(
            service.update_occurrence(
                occurrence_id(event.id, "2030-01-08T09:00:00"), start="2030-01-09T12:00"
            )
        )
        asyncio.run(service.delete_occurrence(occurrence_id(event.id, "2030-01-10T09:00:00")))
        stored = service.get_event(event.id)

        after = datetime(2030, 1, 7, 12, tzinfo=UTC)
        first = list(islice(service.iter_occurrences(stored, after), 3))

        assert [(item.original_start, item.start) for item in first] == [
            ("2030-01-09T09:00:00", "2030-01-09T09:00:00"),
            ("2030-01-08T09:00:00", "2030-01-09T12:00:00"),
            ("2030-01-11T09:00:00", "2030-01-11T09:00:00"),
        ]


class TestOccurrencesInWindow:
    @pytest.mark.parametrize("recurring", [False, True])
    @pytest.mark.parametrize("day", ["2026-09-03", "2026-03-29", "2026-10-25"])
    def test_allday_blocks_intraday_window(self, service, recurring, day):
        event = service.create_event(
            title="Busy", start=day, rrule="FREQ=DAILY;COUNT=1" if recurring else None
        )
        start, end = service.parse_window(f"{day}T09:00:00", f"{day}T17:00:00")
        assert [item.event_id for item in service.occurrences_in_window(start, end)] == [event.id]
        assert service.find_free_slots(start, end, 30, now_utc=start) == []
        midnight, next_midnight = service.parse_window(day, day)
        assert service.occurrences_in_window(midnight - timedelta(hours=1), midnight) == []
        assert (
            service.occurrences_in_window(next_midnight, next_midnight + timedelta(hours=1)) == []
        )

    def test_shifted_dst_occurrence_can_be_excluded(self, service):
        service.create_event(
            title="Daily",
            start="2026-03-28T02:30:00",
            end="2026-03-28T03:00:00",
            rrule="FREQ=DAILY;COUNT=3",
        )
        start, end = service.parse_window("2026-03-29T03:35:00", "2026-03-29T03:45:00")
        (occurrence,) = service.occurrences_in_window(start, end)
        assert occurrence.start_utc == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
        assert occurrence.end_utc == datetime(2026, 3, 29, 2, 0, tzinfo=UTC)
        assert service.find_free_slots(start, end, 5, now_utc=start) == []
        asyncio.run(service.delete_occurrence(occurrence.id))
        assert service.occurrences_in_window(start, end) == []

    def test_single_and_recurring_and_allday_expand(self, service: CalendarService) -> None:
        service.create_event(title="Single", start="2026-09-03T15:00:00+02:00")
        service.create_event(title="Weekly", start="2026-09-07T09:00:00", rrule="FREQ=WEEKLY")
        service.create_event(title="Urlaub", start="2026-09-14", end="2026-09-17")

        occurrences = _window(service, "2026-09-01", "2026-09-30")

        titles = [occurrence.title for occurrence in occurrences]
        assert (titles.count("Weekly"), titles.count("Single"), titles.count("Urlaub")) == (4, 1, 1)
        weekly = next(item for item in occurrences if item.title == "Weekly")
        assert (weekly.start, weekly.end, weekly.recurring) == (
            "2026-09-07T09:00:00",
            "2026-09-07T10:00:00",
            True,
        )
        urlaub = next(item for item in occurrences if item.title == "Urlaub")
        assert (urlaub.start, urlaub.end, urlaub.all_day) == ("2026-09-14", "2026-09-17", True)
        assert urlaub.start_utc == datetime(2026, 9, 13, 22, tzinfo=UTC)

    def test_rejects_inverted_window(self, service: CalendarService) -> None:
        with pytest.raises(CalendarValidationError, match="after"):
            service.occurrences_in_window(
                datetime(2026, 9, 2, tzinfo=UTC), datetime(2026, 9, 1, tzinfo=UTC)
            )

    def test_accepts_arbitrary_window_lengths(self, service: CalendarService) -> None:
        event = service.create_event(title="Yearly", start="2030-01-01", rrule="FREQ=YEARLY")
        start = datetime(2029, 1, 1, tzinfo=UTC)
        end = datetime(2035, 1, 1, tzinfo=UTC)
        assert len(service.occurrences_in_window(start, end)) == 6
        assert {item.event_id for item in service.iter_window_occurrences(start, end)} == {event.id}


class TestFindFreeSlots:
    @pytest.mark.parametrize("end_minute,second,expected", [(2, 0, 5), (5, 0, 5), (5, 1, 10)])
    def test_rounds_cursor_after_busy_interval(self, service, end_minute, second, expected):
        service.create_event(title="Busy", start=f"2026-09-03T09:{end_minute:02}:{second:02}+00:00")
        start = datetime(2026, 9, 3, 9, 30, tzinfo=UTC)
        end = datetime(2026, 9, 3, 11, tzinfo=UTC)
        slots = service.find_free_slots(start, end, 30, now_utc=start)
        assert slots[0].start_utc == datetime(2026, 9, 3, 10, expected, tzinfo=UTC)

    def test_first_read_after_restart_uses_persisted_events(self, tmp_path: Path) -> None:
        original = CalendarService(tmp_path, tz="Europe/Berlin")
        original.create_event(title="All day", start="2026-09-03")
        restarted = CalendarService(tmp_path, tz="Europe/Berlin")
        start, end = restarted.parse_window("2026-09-03", "2026-09-03")

        assert restarted.find_free_slots(start, end, 60, now_utc=start) == []

    def test_slots_are_whole_gaps_around_events(self, service: CalendarService) -> None:
        service.create_event(title="Block", start="2026-09-03T15:00:00+02:00")
        service.create_event(title="Call", start="2026-09-03T09:37", kind="reminder")
        window_start, window_end = service.parse_window("2026-09-03", "2026-09-03")

        slots = service.find_free_slots(window_start, window_end, 60, now_utc=window_start)

        # Local midnight to 15:00 and 16:00 to midnight, not one-hour pieces.
        assert [(slot.start_utc, slot.end_utc) for slot in slots] == [
            (datetime(2026, 9, 2, 22, 0, tzinfo=UTC), datetime(2026, 9, 3, 13, 0, tzinfo=UTC)),
            (datetime(2026, 9, 3, 14, 0, tzinfo=UTC), datetime(2026, 9, 3, 22, 0, tzinfo=UTC)),
        ]

    def test_gaps_shorter_than_the_duration_are_skipped(self, service: CalendarService) -> None:
        service.create_event(title="A", start="2026-09-03T09:00:00+00:00")
        service.create_event(title="B", start="2026-09-03T10:30:00+00:00")
        window_start = datetime(2026, 9, 3, 9, 0, tzinfo=UTC)
        window_end = datetime(2026, 9, 3, 13, 0, tzinfo=UTC)

        slots = service.find_free_slots(window_start, window_end, 45, now_utc=window_start)

        assert [(slot.start_utc, slot.end_utc) for slot in slots] == [
            (datetime(2026, 9, 3, 11, 30, tzinfo=UTC), window_end)
        ]

    def test_free_time_search_checks_occurrences_beyond_the_list_limit(
        self, service: CalendarService
    ) -> None:
        service.create_event(
            title="Occupied every hour",
            start="2030-01-01T00:00",
            rrule="FREQ=DAILY;BYHOUR=" + ",".join(str(hour) for hour in range(24)),
        )
        start, end = service.parse_window("2030-01-01", "2030-01-31")

        assert len(service.occurrences_in_window(start, end)) == 500
        assert service.find_free_slots(start, end, 60, now_utc=start) == []

    @pytest.mark.parametrize(
        ("reference_now", "first_start"),
        [
            pytest.param(
                datetime(2026, 9, 3, 10, 0, tzinfo=UTC),
                datetime(2026, 9, 3, 10, 0, tzinfo=UTC),
                id="exact-boundary",
            ),
            pytest.param(
                datetime(2026, 9, 3, 10, 0, 1, tzinfo=UTC),
                datetime(2026, 9, 3, 10, 5, tzinfo=UTC),
                id="rounds-up-to-next-five-minutes",
            ),
        ],
    )
    def test_first_slot_starts_at_reference_now_rounded_up(
        self, service: CalendarService, reference_now: datetime, first_start: datetime
    ) -> None:
        window_start = datetime(2026, 9, 3, 0, 0, tzinfo=UTC)
        window_end = datetime(2026, 9, 4, 0, 0, tzinfo=UTC)
        slots = service.find_free_slots(window_start, window_end, 60, now_utc=reference_now)
        assert slots[0].start_utc == first_start

    def test_rejects_bad_duration(self, service: CalendarService) -> None:
        window_start, window_end = service.parse_window("2026-09-03", "2026-09-04")
        with pytest.raises(CalendarValidationError, match="duration_minutes"):
            service.find_free_slots(window_start, window_end, 0)


class TestParseWindow:
    def test_date_bounds_span_local_days(self, service: CalendarService) -> None:
        """A date bound selects its whole local day, so to is inclusive."""
        window_start, window_end = service.parse_window("2026-09-03", "2026-09-03")
        assert window_end - window_start == timedelta(days=1)
        window_start, window_end = service.parse_window("2026-09-03", "2026-09-04")
        assert window_end - window_start == timedelta(days=2)

    def test_datetime_bounds_are_absolute(self, service: CalendarService) -> None:
        window_start, window_end = service.parse_window(
            "2026-09-03T08:00:00+00:00", "2026-09-03T10:00:00+00:00"
        )
        assert window_start == datetime(2026, 9, 3, 8, 0, tzinfo=UTC)
        assert window_end == datetime(2026, 9, 3, 10, 0, tzinfo=UTC)

    def test_rejects_end_before_start(self, service: CalendarService) -> None:
        with pytest.raises(CalendarValidationError, match="after"):
            service.parse_window("2026-09-04", "2026-09-03")
        # The outer UTC bounds of reversed dates can still be in order.
        service.set_timezone("Antarctica/Casey")
        with pytest.raises(CalendarValidationError, match="after"):
            service.parse_window("2010-03-05", "2010-03-04")

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            ("2026-09-03", "9999-12-31"),
            ("0001-01-01T00:00:00+01:00", "2026-09-03"),
        ],
    )
    def test_rejects_unrepresentable_bounds(
        self, service: CalendarService, start: str, end: str
    ) -> None:
        with pytest.raises(CalendarValidationError):
            service.parse_window(start, end)


def test_skipped_local_day_does_not_split_free_time(tmp_path: Path) -> None:
    service = CalendarService(tmp_path, tz="Pacific/Apia")
    event = service.create_event(title="Skipped local day", start="2011-12-30")
    start, end = service.parse_window("2011-12-29", "2011-12-31")

    assert service.get_event(event.id).start == "2011-12-30"
    assert service.occurrences_in_window(start, end) == []
    assert list(service.iter_occurrences(event, start)) == []
    (slot,) = service.find_free_slots(start, end, 36 * 60, now_utc=start)
    assert (slot.start_utc, slot.end_utc) == (start, end)

    series = service.create_event(
        title="Across skipped local day", start="2011-12-29", rrule="FREQ=DAILY;COUNT=3"
    )
    assert [item.original_start for item in service.iter_occurrences(series, start)] == [
        "2011-12-29",
        "2011-12-31",
    ]


def test_extreme_windows_remain_readable_with_a_repeating_event(service: CalendarService) -> None:
    event = service.create_event(
        title="Year end",
        start="8999-12-31T23:00",
        end="9000-01-01T01:00",
        timezone="UTC",
        rrule="FREQ=YEARLY",
    )

    early = datetime.min.replace(tzinfo=UTC)
    assert service.occurrences_in_window(early, early + timedelta(hours=1)) == []
    (early_slot,) = service.find_free_slots(early, early + timedelta(hours=1), 60, now_utc=early)
    assert (early_slot.start_utc, early_slot.end_utc) == (early, early + timedelta(hours=1))
    late = datetime.max.replace(tzinfo=UTC)
    assert service.occurrences_in_window(late - timedelta(hours=1), late) == []
    aligned = datetime(9999, 12, 31, 23, 45, tzinfo=UTC)
    (late_slot,) = service.find_free_slots(
        aligned - timedelta(microseconds=1), late, 10, now_utc=aligned
    )
    assert (late_slot.start_utc, late_slot.end_utc) == (aligned, late)
    assert service.find_free_slots(aligned, late, 15, now_utc=aligned) == []
    assert service.find_free_slots(aligned, late, 1, now_utc=late - timedelta(minutes=2)) == []
    with pytest.raises(CalendarEventNotFoundError):
        service.get_occurrence(occurrence_id(event.id, "9999-12-31T23:00:00"))

    # dateutil must consider the Saturday in year 10000 to select the Friday before it.
    service.create_event(
        title="Saturdays", start="2026-01-03T10:00", timezone="UTC", rrule="FREQ=WEEKLY;WKST=MO"
    )
    service.create_event(
        title="Final Friday",
        start="2026-01-02T10:00",
        timezone="UTC",
        rrule="FREQ=WEEKLY;WKST=MO;BYDAY=FR,SA;BYSETPOS=-2,-1;UNTIL=99991231T100000Z",
    )
    assert [
        item.start for item in service.occurrences_in_window(late - timedelta(days=1), late)
    ] == ["9999-12-31T10:00:00"]


def _events_path(root: Path) -> Path:
    return root / "calendar" / "events.json"


class TestPersistence:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("start", "moved"),
        [("2030-01-15", "2030-02-17"), ("2030-01-15T10:00", "2030-02-17T13:30")],
    )
    async def test_recurring_point_reminder_keeps_its_instant_on_edits_and_restart(
        self, tmp_path: Path, start: str, moved: str
    ) -> None:
        calendar = CalendarService(tmp_path, tz="Europe/Berlin")
        series = await calendar.create_event_async(
            title="Call the doctor", kind="reminder", start=start, rrule="FREQ=MONTHLY;COUNT=3"
        )
        january, february, march = _window(calendar, "2030-01-01", "2030-03-31")
        await calendar.update_occurrence(february.id, start=moved)
        await calendar.delete_occurrence(march.id)
        calendar = CalendarService(tmp_path, tz="Europe/Berlin")
        reminder = calendar.get_occurrence(february.id)
        assert reminder.kind == calendar.get_event(series.id).kind == "reminder"
        assert reminder.id == february.id
        assert reminder.start == reminder.end == (moved if series.all_day else moved + ":00")
        assert reminder.start_utc == reminder.end_utc
        # The window includes its left endpoint and excludes its right endpoint.
        assert calendar.occurrences_in_window(january.start_utc, reminder.start_utc) == [january]
        assert _window(calendar, moved, "2030-03-31") == [reminder]
        with pytest.raises(CalendarValidationError):
            await calendar.update_occurrence(february.id, end=march.end)

    @pytest.mark.parametrize("job_saved", [False, True])
    def test_duplicate_ids_keep_both_records_until_the_conflict_is_repaired(
        self, tmp_path: Path, job_saved: bool
    ) -> None:
        service = CalendarService(tmp_path, tz="UTC")
        event = service.create_event(title="Original", start="2030-01-01")
        path = _events_path(tmp_path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        first = raw["events"][0]
        first["color"] = "blue"
        second = {**first, "title": "Duplicate", "color": "red"}
        raw["events"].append(second)
        path.write_text(json.dumps(raw), encoding="utf-8")

        report = validate_calendar_events_file(path)
        assert [item.path for item in report.diagnostics if item.severity == "error"] == [
            "$.events[1].id"
        ]
        service = CalendarService(tmp_path, tz="UTC")
        assert service.get_event(event.id).title == first["title"]
        service.create_event(title="Independent", start="2030-01-02")
        asyncio.run(service.update_event(event.id, description="New description"))
        with pytest.raises(CalendarStorageError):
            asyncio.run(service.delete_event(event.id))

        # A joint edit of the effective event and its notifications was interrupted.
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["pending_event"] = {**service.get_event(event.id).to_dict(), "title": "Edited"}
        raw["pending_job_change"] = {"id": "job_1", "present": True}
        path.write_text(json.dumps(raw), encoding="utf-8")
        jobs = Mock()
        jobs.has_persisted_event_binding.return_value = job_saved
        service = CalendarService(tmp_path, tz="UTC")
        service.bind_event_jobs(jobs)
        expected = "Edited" if job_saved else "Original"
        assert service.get_event(event.id).title == expected
        assert CalendarService(tmp_path, tz="UTC").get_event(event.id).title == expected
        kept = [
            item
            for item in json.loads(path.read_text(encoding="utf-8"))["events"]
            if item["id"] == event.id
        ]
        assert (kept[0]["color"], kept[0]["description"], kept[1]) == (
            "blue",
            "New description",
            second,
        )

    @pytest.mark.asyncio
    async def test_unaddressable_series_cannot_redirect_edits_to_a_single_event(
        self, tmp_path: Path
    ) -> None:
        path = _events_path(tmp_path)
        path.parent.mkdir()
        single = {
            "id": "holiday_20260304",
            "title": "Day",
            "start": "2026-03-04",
            "end": "2026-03-05",
        }
        series = {**single, "id": "holiday", "rrule": "FREQ=DAILY"}
        document = {"format_version": 2, "events": [single, series]}
        path.write_text(json.dumps(document), encoding="utf-8")
        report = validate_calendar_events_file(path)
        assert [item.path for item in report.diagnostics if item.severity == "error"] == [
            "$.events[0].id",
            "$.events[1].id",
        ]
        calendar = CalendarService(tmp_path, tz="UTC")
        assert calendar.list_events() == []
        with pytest.raises(CalendarEventNotFoundError):
            await calendar.update_event(single["id"], title="Wrong")
        with pytest.raises(CalendarEventNotFoundError):
            await calendar.delete_event(single["id"])
        assert json.loads(path.read_text(encoding="utf-8")) == document

        # Both IDs work as single events. Turning the second into a series must
        # not reintroduce the conflict through an edit.
        del series["rrule"]
        path.write_text(json.dumps(document), encoding="utf-8")
        calendar = CalendarService(tmp_path, tz="UTC")
        assert len(calendar.list_events()) == 2
        with pytest.raises(CalendarStorageError):
            await calendar.update_event("holiday", rrule="FREQ=DAILY")
        assert json.loads(path.read_text(encoding="utf-8")) == document

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("start", "suffix"),
        [("2026-03-04", "20260304"), ("2026-03-04T10:00", "20260304T100000")],
    )
    async def test_stored_event_cannot_claim_an_occurrence_id(
        self, tmp_path: Path, start: str, suffix: str
    ) -> None:
        calendar = CalendarService(tmp_path, tz="UTC")
        series = calendar.create_event(title="Series", start=start, rrule="FREQ=DAILY")
        claimed_id = f"{series.id}_{suffix}"
        conflict = {**series.to_dict(), "id": claimed_id, "rrule": None, "color": "red"}
        path = _events_path(tmp_path)
        document = json.loads(path.read_text(encoding="utf-8"))
        document["events"].append(conflict)
        path.write_text(json.dumps(document), encoding="utf-8")
        before = path.read_bytes()

        report = validate_calendar_events_file(path)
        assert [item.path for item in report.diagnostics if item.severity == "error"] == [
            "$.events[1].id"
        ]
        calendar = CalendarService(tmp_path, tz="UTC")
        first, second = _window(calendar, "2026-03-04", "2026-03-05")
        assert first.event_id == series.id
        with pytest.raises(CalendarStorageError):
            await calendar.update_occurrence(first.id, title="Wrong")
        with pytest.raises(CalendarStorageError):
            await calendar.delete_occurrence(claimed_id)
        assert path.read_bytes() == before

        await calendar.update_occurrence(second.id, title="Updated")
        assert conflict in json.loads(path.read_text(encoding="utf-8"))["events"]
        restarted = CalendarService(tmp_path, tz="UTC")
        assert restarted.get_occurrence(second.id).title == "Updated"
        with pytest.raises(CalendarStorageError):
            await restarted.delete_occurrence(first.id)

    def test_a_stored_move_requires_a_real_occurrence_key(self, tmp_path: Path) -> None:
        service = CalendarService(tmp_path, tz="UTC")
        series = service.create_event(title="Weekly", start="2026-11-02T09:00", rrule="FREQ=WEEKLY")
        path = _events_path(tmp_path)
        document = json.loads(path.read_text(encoding="utf-8"))
        document["events"][0]["overrides"] = {
            "2026-11-02T09:00:00.500": {
                "start": "2026-11-08T15:00:00",
                "end": "2026-11-08T16:00:00",
            },
            "2026-11-05T09:00:00": {
                "start": "2026-11-08T20:00:00",
                "end": "2026-11-08T21:00:00",
            },
            "2026-11-09T09:00:00": {
                "start": "2026-11-08T23:00:00",
                "end": "2026-11-09T01:00:00",
            },
        }
        document["events"][0]["exdates"] = ["2026-11-09T09:00:00.000"]
        path.write_text(json.dumps(document), encoding="utf-8")
        report = validate_calendar_events_file(path)
        assert report.ok
        assert {diagnostic.path for diagnostic in report.diagnostics} == {
            "$.events[0].overrides",
            "$.events[0].exdates",
        }

        restarted = CalendarService(tmp_path, tz="UTC")
        (moved,) = _window(restarted, "2026-11-08", "2026-11-09")
        assert moved.id == occurrence_id(series.id, "2026-11-09T09:00:00")
        assert moved == restarted.get_occurrence(moved.id)
        reedited = asyncio.run(restarted.update_event(series.id, rrule="FREQ=DAILY"))
        assert list(reedited.overrides) == ["2026-11-09T09:00:00"]

    @pytest.mark.parametrize(
        ("field", "value", "path"),
        [
            pytest.param("rrule", {"freq": "daily"}, "$.events[0].rrule", id="rule-object"),
            pytest.param("rrule", "FREQ=HOURLY", "$.events[0]", id="rule-text"),
            pytest.param(
                "rrule", "FREQ=DAILY;BYMONTHDAY=0", "$.events[0]", id="ignored-calendar-selector"
            ),
            pytest.param("start", "soon", "$.events[0]", id="start"),
            pytest.param(
                None,
                {
                    "start": "0001-01-01T00:00:00",
                    "end": "0001-01-01T01:00:00",
                    "rrule": None,
                    "tz_name": "Europe/Berlin",
                },
                "$.events[0]",
                id="unrepresentable-single",
            ),
            pytest.param(
                "rrule",
                "FREQ=MONTHLY;BYDAY=MO(+10)",
                "$.events[0]",
                id="impossible-monthly-weekday",
            ),
            pytest.param("tz_name", "Mars/Olympus", "$.events[0]", id="zone"),
            pytest.param(
                "overrides",
                {"2026-09-15T09:00:00": {"title": 5}},
                "$.events[0].overrides",
                id="change",
            ),
        ],
    )
    def test_invalid_stored_event_is_reported_isolated_and_kept(
        self, tmp_path: Path, field: str | None, value: Any, path: str
    ) -> None:
        service = CalendarService(tmp_path, tz="UTC")
        broken = service.create_event(title="Broken", start="2026-09-14T09:00", rrule="FREQ=DAILY")
        valid = service.create_event(title="Valid", start="2026-09-14")
        payload = json.loads(_events_path(tmp_path).read_text(encoding="utf-8"))
        invalid_entry = next(entry for entry in payload["events"] if entry["id"] == broken.id)
        invalid_entry.update(value if field is None else {field: value})
        invalid_entry["future_field"] = {"retained": True}
        _events_path(tmp_path).write_text(json.dumps(payload), encoding="utf-8")

        report = validate_calendar_events_file(_events_path(tmp_path))
        errors = [item.path for item in report.diagnostics if item.severity == "error"]
        assert errors and all(item.startswith(path) for item in errors)
        restarted = CalendarService(tmp_path, tz="UTC")
        assert [event.id for event in restarted.list_events()] == [valid.id]
        assert [item.event_id for item in _window(restarted, "2026-09-14", "2026-09-14")] == [
            valid.id
        ]

        asyncio.run(restarted.update_event(valid.id, title="Updated"))
        rewritten = json.loads(_events_path(tmp_path).read_text(encoding="utf-8"))
        assert next(entry for entry in rewritten["events"] if entry["id"] == broken.id) == (
            invalid_entry
        )

    def test_events_survive_restart_and_saves_keep_unknown_fields(self, tmp_path: Path) -> None:
        service = CalendarService(tmp_path, tz="Europe/Berlin")
        event = service.create_event(
            title="Standup", start="2026-08-31T09:00:00", rrule="FREQ=WEEKLY;BYDAY=MO"
        )
        asyncio.run(
            service.update_occurrence(occurrence_id(event.id, "2026-09-07T09:00:00"), title="Demo")
        )
        raw = json.loads(_events_path(tmp_path).read_text(encoding="utf-8"))
        raw["future_setting"] = "kept"
        raw["events"][0]["color"] = "blue"
        raw["events"][0]["rrule"] = "rrule:freq=weekly; byday=mo"
        _events_path(tmp_path).write_text(json.dumps(raw), encoding="utf-8")

        reloaded = CalendarService(tmp_path, tz="Europe/Berlin")
        assert reloaded.get_event(event.id) == service.get_event(event.id)
        assert [item.title for item in _window(reloaded, "2026-09-01", "2026-09-14")] == [
            "Demo",
            "Standup",
        ]
        asyncio.run(reloaded.update_event(event.id, title="Weekly standup"))

        rewritten = json.loads(_events_path(tmp_path).read_text(encoding="utf-8"))
        assert rewritten["format_version"] == 2
        assert rewritten["future_setting"] == "kept"
        stored = rewritten["events"][0]
        assert (stored["title"], stored["color"], stored["rrule"]) == (
            "Weekly standup",
            "blue",
            "FREQ=WEEKLY;BYDAY=MO",
        )
        assert stored["overrides"] == {"2026-09-07T09:00:00": {"title": "Demo"}}

    def test_events_of_an_earlier_version_are_ignored_and_replaced(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        old_event = {"id": "evt_old", "title": "Old", "start_utc": "2026-09-14T10:00:00+00:00"}
        _events_path(tmp_path).parent.mkdir(parents=True)
        _events_path(tmp_path).write_text(
            json.dumps({"format_version": 1, "events": [old_event]}), encoding="utf-8"
        )

        report = validate_calendar_events_file(_events_path(tmp_path))
        assert [(item.severity, item.path) for item in report.diagnostics] == [
            ("warning", "$.format_version")
        ]
        service = CalendarService(tmp_path)
        with caplog.at_level(logging.WARNING, logger="vbot.calendar.service"):
            assert service.list_events() == []
        assert "earlier vBot version" in caplog.text
        legacy = _events_path(tmp_path).read_bytes()
        ambiguous = b'{"format_version":1,"events":[],"events":[]}'
        _events_path(tmp_path).write_bytes(ambiguous)
        with pytest.raises(CalendarStorageError, match="Duplicate JSON key"):
            service.create_event(title="Blocked", start="2026-09-15")
        assert _events_path(tmp_path).read_bytes() == ambiguous
        _events_path(tmp_path).write_bytes(legacy)
        new = service.create_event(title="New", start="2026-09-15")

        rewritten = json.loads(_events_path(tmp_path).read_text(encoding="utf-8"))
        assert rewritten["format_version"] == 2
        assert [entry["id"] for entry in rewritten["events"]] == [new.id]

    @pytest.mark.parametrize(
        ("content", "message", "denied"),
        [
            pytest.param(
                json.dumps({"format_version": 3, "events": []}),
                "written by a newer vBot",
                False,
                id="newer-format",
            ),
            pytest.param("{not an array", "Invalid JSON", False, id="malformed"),
            # A file that cannot be checked is not missing: it is never seeded over.
            pytest.param(
                json.dumps({"format_version": 2, "events": []}),
                "Cannot initialize calendar storage",
                True,
                id="access-denied",
            ),
        ],
    )
    def test_unreadable_storage_reads_empty_and_is_never_overwritten(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        deny_access: Callable[[Path], None],
        content: str,
        message: str,
        denied: bool,
    ) -> None:
        events_path = _events_path(tmp_path)
        events_path.parent.mkdir(parents=True)
        events_path.write_text(content, encoding="utf-8")
        if denied:
            deny_access(events_path.parent)
        service = CalendarService(tmp_path)

        assert service.list_events() == []
        start, end = service.parse_window("2030-03-01", "2030-03-02")
        for calendar in (service, service.projection()):
            assert calendar.preview_occurrences(start, end) == ([], True)
            with pytest.raises(CalendarStorageError):
                calendar.find_free_slots(start, end, 30, now_utc=start)
        with pytest.raises(CalendarStorageError, match=message):
            service.create_event(title="X", start="2026-09-14")
        monkeypatch.undo()
        assert events_path.read_text(encoding="utf-8") == content

    @pytest.mark.parametrize("missing", ["recurrence", "timezone"])
    def test_calendar_with_missing_dependency_cannot_report_free_slots(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
    ) -> None:
        service = CalendarService(tmp_path, tz="UTC")
        event = service.create_event(
            title="Meeting", start="2026-09-14T09:00", timezone="Europe/Berlin", rrule="FREQ=WEEKLY"
        )
        document = _events_path(tmp_path).read_bytes()
        with monkeypatch.context() as outage:
            if missing == "recurrence":
                outage.setitem(sys.modules, "dateutil.rrule", None)
            else:
                unavailable = Mock(side_effect=ZoneInfoNotFoundError("timezone data unavailable"))
                outage.setattr("core.calendar._time.ZoneInfo", unavailable)
                outage.setattr("core.utils.timestamps.ZoneInfo", unavailable)
            restarted = CalendarService(tmp_path, tz="UTC")
            assert restarted.list_events() == []
            assert not validate_calendar_events_file(_events_path(tmp_path)).ok
            start, end = restarted.parse_window("2026-09-14", "2026-09-15")
            with pytest.raises(CalendarStorageError):
                restarted.find_free_slots(start, end, 30, now_utc=start)
            with pytest.raises(CalendarStorageError):
                restarted.create_event(title="Conflicting meeting", start="2026-09-14")
            assert _events_path(tmp_path).read_bytes() == document
        assert CalendarService(tmp_path, tz="UTC").get_event(event.id).rrule == "FREQ=WEEKLY"

    def test_changed_callback_fires_on_mutation(self, tmp_path: Path) -> None:
        service = CalendarService(tmp_path)
        calls: list[int] = []
        unsubscribe = service.add_changed_callback(lambda: calls.append(1))
        event = service.create_event(title="X", start="2026-09-14", rrule="FREQ=DAILY")
        asyncio.run(service.update_event(event.id, title="Y"))
        asyncio.run(service.update_occurrence(occurrence_id(event.id, "2026-09-15"), title="Z"))
        asyncio.run(service.delete_occurrence(occurrence_id(event.id, "2026-09-16")))
        asyncio.run(service.delete_event(event.id))
        assert len(calls) == 5
        unsubscribe()
        service.create_event(title="Y", start="2026-09-15")
        assert len(calls) == 5


def test_short_event_ids_skip_collisions_after_reload(tmp_path, monkeypatch):
    from core.utils import ids

    values = iter((1, 1, 2))
    monkeypatch.setattr(ids.secrets, "randbits", lambda _bits: next(values))
    service = CalendarService(tmp_path, tz="Europe/Berlin")
    first = service.create_event(title="first", start="2026-09-07")
    reloaded = CalendarService(tmp_path, tz="Europe/Berlin")
    second = reloaded.create_event(title="second", start="2026-09-07")
    assert first.id == "evt_000000000001"
    assert second.id == "evt_000000000002"
    assert reloaded.get_event(first.id).title == "first"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update", "delete"])
async def test_async_changes_publish_after_storage_settles_even_if_cancelled(
    service: CalendarService, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    event = service.create_event(title="Before", start="2030-01-02T12:00")
    before = service.projection()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    loop_thread = threading.get_ident()
    callback_threads: list[int] = []
    service.add_changed_callback(lambda: callback_threads.append(threading.get_ident()))
    write = service._write_events

    def held_write(events: list[Any], legacy: bool) -> None:
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        write(events, legacy)

    monkeypatch.setattr(service, "_write_events", held_write)
    work: Coroutine[Any, Any, Any]
    if operation == "create":
        work = service.create_event_async(title="After", start="2030-01-03T12:00")
    elif operation == "update":
        work = service.update_event(event.id, title="After")
    else:
        work = service.delete_event(event.id)
    task = asyncio.create_task(work)
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert service.list_events() == before.list_events()
        assert callback_threads == []
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert callback_threads == [loop_thread]
    assert before.get_event(event.id).title == "Before"
    persisted = CalendarService(service._data_root, tz="Europe/Berlin")
    assert persisted.list_events() == service.list_events()
    assert [item.title for item in service.list_events()] == {
        "create": ["Before", "After"],
        "update": ["After"],
        "delete": [],
    }[operation]


@pytest.mark.parametrize("rrule", [None, "FREQ=YEARLY"])
@pytest.mark.parametrize(
    ("start", "end", "first", "last"),
    [
        (
            "2026-10-25T02:30+01:00",
            "2026-10-25T03:30+01:00",
            "2026-10-25T01:30+00:00",
            "2026-10-25T02:30+00:00",
        ),
        (
            "2026-10-25T02:45+02:00",
            "2026-10-25T02:15+01:00",
            "2026-10-25T00:45+00:00",
            "2026-10-25T01:15+00:00",
        ),
        (
            "2026-10-25T02:30+02:00",
            "2026-10-25T02:45+01:00",
            "2026-10-25T00:30+00:00",
            "2026-10-25T01:45+00:00",
        ),
    ],
)
def test_exact_overlap_endpoints_survive_persistence_and_edits(
    tmp_path, rrule, start, end, first, last
):
    service = CalendarService(tmp_path, tz="Europe/Berlin")
    event = service.create_event(title="Overlap", start=start, end=end, rrule=rrule)
    target = occurrence_id(event.id, event.start) if rrule else event.id
    reloaded = CalendarService(tmp_path, tz="Europe/Berlin")
    item = reloaded.get_occurrence(target)
    assert (item.start_utc, item.end_utc) == (
        datetime.fromisoformat(first),
        datetime.fromisoformat(last),
    )
    # Known local fields stay readable by older Calendar implementations too.
    assert datetime.fromisoformat(event.end) > datetime.fromisoformat(event.start)
    asyncio.run(reloaded.update_event(event.id, title="Renamed"))
    assert reloaded.get_occurrence(target).start_utc == item.start_utc
    # Echoing the start alone must keep an explicitly selected end across
    # the overlap, including when its local clock appears to run backwards.
    before = reloaded.get_occurrence(target)
    asyncio.run(reloaded.update_event(event.id, start=first))
    assert reloaded.get_occurrence(target) == before
    if rrule:
        assert asyncio.run(reloaded.update_occurrence(target, start=first)) == before
    for fields in ({"timezone": "Europe/Vienna", "start": first}, {"timezone": "Europe/Berlin"}):
        asyncio.run(reloaded.update_event(event.id, **fields))
        unchanged = reloaded.get_occurrence(target)
        assert (unchanged.start_utc, unchanged.end_utc) == (item.start_utc, item.end_utc)
    asyncio.run(
        reloaded.update_event(event.id, end="2026-10-25T04:00+01:00", timezone="Europe/Berlin")
    )
    changed = reloaded.get_occurrence(target)
    assert changed.start_utc == item.start_utc
    assert changed.end_utc == datetime(2026, 10, 25, 3, tzinfo=UTC)
    if rrule:
        asyncio.run(
            reloaded.update_occurrence(
                target, start="2026-10-25T02:10+01:00", end="2026-10-25T02:25+01:00"
            )
        )
        moved = CalendarService(tmp_path, tz="Europe/Berlin").get_occurrence(target)
        assert (
            moved.start_utc.hour,
            moved.start_utc.minute,
            moved.end_utc.hour,
            moved.end_utc.minute,
        ) == (1, 10, 1, 25)
        asyncio.run(reloaded.update_event(event.id, timezone="Europe/Vienna"))
        moved_in_vienna = CalendarService(tmp_path, tz="UTC").get_occurrence(target)
        assert (moved_in_vienna.start_utc, moved_in_vienna.end_utc) == (
            moved.start_utc,
            moved.end_utc,
        )
        # A different instant with the same wall clock is still a real move.
        earlier = asyncio.run(reloaded.update_occurrence(target, start="2026-10-25T02:10+02:00"))
        assert earlier.start_utc == moved.start_utc - timedelta(hours=1)
        assert earlier.end_utc == moved.end_utc - timedelta(hours=1)


def test_endpoint_metadata_survives_old_text_edits_and_invalidates_after_old_time_edits(tmp_path):
    import json

    service = CalendarService(tmp_path, tz="Europe/Berlin")
    event = service.create_event(
        title="Overlap", start="2026-10-25T02:30+01:00", end="2026-10-25T03:30+01:00"
    )
    path = tmp_path / "calendar" / "events.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["events"][0]["title"] = "Older writer changed the title"
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert (
        CalendarService(tmp_path, tz="Europe/Berlin").get_occurrence(event.id).start_utc.hour == 1
    )
    raw["events"][0].update(start="2026-10-25T10:00:00", end="2026-10-25T11:00:00")
    path.write_text(json.dumps(raw), encoding="utf-8")
    current = CalendarService(tmp_path, tz="Europe/Berlin")
    assert len(current.list_events()) == 1
    assert current.get_occurrence(event.id).start_utc.hour == 9
    asyncio.run(current.update_event(event.id, description="Still editable"))
    assert "endpoints" not in json.loads(path.read_text(encoding="utf-8"))["events"][0]


def test_named_event_zone_keeps_weekly_clock_across_different_dst_dates(tmp_path):
    service = CalendarService(tmp_path, tz="Europe/Berlin")
    event = service.create_event(
        title="New York",
        start="2030-03-03T09:00",
        timezone="America/New_York",
        rrule="FREQ=WEEKLY;COUNT=6",
    )
    restarted = CalendarService(tmp_path, tz="Asia/Tokyo")
    starts = list(
        restarted.iter_occurrences(restarted.get_event(event.id), datetime(2030, 3, 1, tzinfo=UTC))
    )
    assert [item.start[11:16] for item in starts] == ["09:00"] * 6
    assert [item.start_utc.hour for item in starts] == [14, 13, 13, 13, 13, 13]
    changed = asyncio.run(restarted.update_event(event.id, timezone="Europe/Berlin"))
    assert (changed.start, changed.tz_name) == ("2030-03-03T09:00:00", "Europe/Berlin")
