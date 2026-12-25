"""Repetition rules of calendar events: the stored RRULE text and how it expands."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from core.calendar import CalendarService, CalendarValidationError, occurrence_id
from core.calendar.recurrence import build_rule


@pytest.fixture()
def service(tmp_path: Path) -> CalendarService:
    return CalendarService(tmp_path, tz="Europe/Berlin")


def _starts(service: CalendarService, lower: str, upper: str) -> list[str]:
    window_start, window_end = service.parse_window(lower, upper)
    return [item.start for item in service.occurrences_in_window(window_start, window_end)]


@pytest.mark.parametrize(
    ("rule", "stored"),
    [
        pytest.param("rrule:freq=weekly;byday=mo,we", "FREQ=WEEKLY;BYDAY=MO,WE", id="prefix-case"),
        pytest.param(" FREQ=DAILY; COUNT=3 ;", "FREQ=DAILY;COUNT=3", id="spaces"),
        (" RRULE: FREQ = WEEKLY ; BYDAY = MO, WE ", "FREQ=WEEKLY;BYDAY=MO,WE"),
        pytest.param("BYDAY=1MO;FREQ=MONTHLY", "FREQ=MONTHLY;BYDAY=1MO", id="freq-first"),
        pytest.param("", None, id="empty"),
    ],
)
def test_rule_text_is_stored_in_one_form(
    service: CalendarService, rule: str, stored: str | None
) -> None:
    event = service.create_event(title="R", start="2030-01-07T09:00", rrule=rule)

    assert event.rrule == stored
    assert event.recurring is (stored is not None)


@pytest.mark.parametrize(
    ("start", "rule", "message"),
    [
        ("2030-01-10T09:00", "FREQ=HOURLY", "FREQ must be DAILY, WEEKLY, MONTHLY or YEARLY"),
        ("2030-01-10T09:00", "FREQ=DAILY;BYSECOND=1", "part BYSECOND is not supported"),
        ("2030-01-10T09:00", "FREQ=DAILY;FREQ=WEEKLY", "gives FREQ twice"),
        ("2030-01-10T09:00", "FREQ", "must be NAME=VALUE"),
        ("2030-01-10T09:00", "FREQ=DAILY;INTERVAL=0", "INTERVAL must be a whole number"),
        ("2030-01-10T09:00", "FREQ=DAILY;COUNT=2;UNTIL=20300120", "COUNT or UNTIL, not both"),
        ("2030-01-10T09:00", "FREQ=DAILY;UNTIL=2030-01-20", "UNTIL must be a date such as"),
        ("2030-01-10T09:00", "FREQ=DAILY;BYDAY=XX", "rrule is not valid"),
        ("2030-01-10T09:00", "FREQ=MONTHLY;BYDAY=MO(1_0)", "rrule is not valid"),
        ("2030-01-10T09:00", "FREQ=DAILY;BYHOUR=99999999999999999999", "rrule is not valid"),
        ("2030-01-10T09:00", "FREQ=WEEKLY;BYDAY=2MO", "BYDAY"),
        ("2030-01-10T09:00", "FREQ=MONTHLY;BYDAY=10MO", "produces no occurrence"),
        ("2030-01-10T09:00", "FREQ=YEARLY;BYWEEKNO=3;BYDAY=1MO", "BYDAY"),
        ("2030-01-10T09:00", "FREQ=DAILY;BYMONTHDAY=0", "BYMONTHDAY"),
        ("2030-01-10T09:00", "FREQ=DAILY;BYMONTH=1,13", "BYMONTH"),
        ("2030-01-10T09:00", "FREQ=YEARLY;BYYEARDAY=1,367", "BYYEARDAY"),
        ("2030-01-10T09:00", "FREQ=YEARLY;BYWEEKNO=1,54", "BYWEEKNO"),
        ("2030-01-10T09:00", "FREQ=DAILY;BYHOUR=1,2,3,4,5;BYMINUTE=0,10,20,30,40", "24 times"),
        ("2030-01-10", "FREQ=DAILY;BYHOUR=9", "an all-day event repeats on days"),
        # dateutil alone would look for a 30 February until the year 9999.
        ("2030-01-10T09:00", "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30", "produces no occurrence"),
        (
            "2030-01-10T09:00",
            "FREQ=DAILY;INTERVAL=997;BYMONTH=2;BYMONTHDAY=-30",
            "produces no occurrence",
        ),
        ("2030-01-10T09:00", "FREQ=DAILY;UNTIL=20300101", "before its first occurrence"),
        ("2026-03-29T02:30", "FREQ=DAILY;UNTIL=20260329T011500Z", "before its first occurrence"),
        (
            "2026-10-25T02:00+01:00",
            "FREQ=DAILY;UNTIL=20261025T003000Z",
            "before its first occurrence",
        ),
        # The only matching 02:30 is in the first fold, before the selected 02:00.
        (
            "9000-10-26T02:00+01:00",
            "FREQ=YEARLY;INTERVAL=1000;BYMINUTE=30;COUNT=1",
            "produces no occurrence",
        ),
    ],
)
def test_invalid_rule_is_refused_without_storing(
    service: CalendarService, start: str, rule: str, message: str
) -> None:
    with pytest.raises(CalendarValidationError, match=message):
        service.create_event(title="R", start=start, rrule=rule)
    assert service.list_events() == []


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=DAILY;COUNT=1 0",
        "FREQ=DAILY;BYHOUR=1 2",
        "FREQ=DAILY;BYMINUTE=3\t0",
        "FREQ=DAILY;BYHOUR=1_2",
        "FREQ=DAILY;BYMINUTE=3_0",
        "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=1_2",
        " \t ",
        "RRULE:",
        ";;;",
        "rrule: ; ;",
        "FREQ=MONTHLY;BYSETPOS=-1;COUNT=3",
    ],
)
def test_incomplete_rule_cannot_create_or_replace_a_series(
    service: CalendarService, tmp_path: Path, rule: str
) -> None:
    start = "2030-01-07T09:00"
    with pytest.raises(CalendarValidationError):
        service.create_event(title="Invalid", start=start, rrule=rule)
    event = service.create_event(
        title="Review", start=start, rrule="FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=3"
    )
    asyncio.run(
        service.update_occurrence(occurrence_id(event.id, "2030-02-28T09:00:00"), title="Special")
    )
    asyncio.run(service.delete_occurrence(occurrence_id(event.id, "2030-03-29T09:00:00")))
    before = service.list_events()
    with pytest.raises(CalendarValidationError):
        asyncio.run(service.update_event(event.id, rrule=rule, title="Invalid"))
    assert CalendarService(tmp_path, tz="Europe/Berlin").list_events() == before


def test_timed_rule_keeps_its_wall_clock_time_across_dst(service: CalendarService) -> None:
    service.create_event(title="Standup", start="2026-10-19T09:00", rrule="FREQ=WEEKLY")
    window_start, window_end = service.parse_window("2026-10-19", "2026-11-02")

    occurrences = service.occurrences_in_window(window_start, window_end)

    assert [item.start for item in occurrences] == [
        "2026-10-19T09:00:00",
        "2026-10-26T09:00:00",
        "2026-11-02T09:00:00",
    ]
    assert [item.start_utc.hour for item in occurrences] == [7, 8, 8]


def test_stored_weekly_weekday_ordinals_keep_their_previous_schedule(tmp_path: Path) -> None:
    service = CalendarService(tmp_path, tz="UTC")
    event = service.create_event(title="Weekly", start="2030-01-07", rrule="FREQ=WEEKLY;BYDAY=MO")
    path = tmp_path / "calendar" / "events.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["events"][0]["rrule"] = "FREQ=WEEKLY;BYDAY=2MO"
    path.write_text(json.dumps(document), encoding="utf-8")
    service = CalendarService(tmp_path, tz="UTC")
    asyncio.run(service.update_event(event.id, start="2030-01-14"))
    assert _starts(service, "2030-01-10", "2030-01-22") == ["2030-01-14", "2030-01-21"]


@pytest.mark.parametrize(
    ("zone", "start", "minutes", "rule", "expected"),
    [
        pytest.param(
            "Europe/Berlin",
            "2026-03-28T02:30",
            30,
            "FREQ=DAILY;COUNT=3",
            [
                ("2026-03-28T02:30:00", "2026-03-28T01:30:00+00:00"),
                ("2026-03-29T02:30:00", "2026-03-29T01:30:00+00:00"),
                ("2026-03-30T02:30:00", "2026-03-30T00:30:00+00:00"),
            ],
            id="daily",
        ),
        pytest.param(
            "Europe/Berlin",
            "2026-03-29T02:00",
            15,
            "FREQ=DAILY;BYHOUR=2,3;BYMINUTE=0,30;COUNT=4",
            [
                ("2026-03-29T02:00:00", "2026-03-29T01:00:00+00:00"),
                ("2026-03-29T03:00:00", "2026-03-29T01:00:00+00:00"),
                ("2026-03-29T02:30:00", "2026-03-29T01:30:00+00:00"),
                ("2026-03-29T03:30:00", "2026-03-29T01:30:00+00:00"),
            ],
            id="one-hour-gap",
        ),
        pytest.param(
            "Europe/Berlin",
            "2026-03-29T02:45",
            5,
            "FREQ=DAILY;BYHOUR=2,3;BYMINUTE=15,45;COUNT=3",
            [
                ("2026-03-29T02:45:00", "2026-03-29T01:45:00+00:00"),
                ("2026-03-29T03:45:00", "2026-03-29T01:45:00+00:00"),
                ("2026-03-30T02:15:00", "2026-03-30T00:15:00+00:00"),
            ],
            id="count-from-shifted-start",
        ),
        pytest.param(
            "Australia/Lord_Howe",
            "2026-10-04T02:00",
            5,
            "FREQ=DAILY;BYHOUR=2;BYMINUTE=0,15,30,45;COUNT=4",
            [
                ("2026-10-04T02:00:00", "2026-10-03T15:30:00+00:00"),
                ("2026-10-04T02:30:00", "2026-10-03T15:30:00+00:00"),
                ("2026-10-04T02:15:00", "2026-10-03T15:45:00+00:00"),
                ("2026-10-04T02:45:00", "2026-10-03T15:45:00+00:00"),
            ],
            id="half-hour-gap",
        ),
        pytest.param(
            "Pacific/Apia",
            "2011-12-30T00:00",
            15,
            "FREQ=DAILY;BYHOUR=0,12;COUNT=4",
            [
                ("2011-12-30T00:00:00", "2011-12-30T10:00:00+00:00"),
                ("2011-12-31T00:00:00", "2011-12-30T10:00:00+00:00"),
                ("2011-12-30T12:00:00", "2011-12-30T22:00:00+00:00"),
                ("2011-12-31T12:00:00", "2011-12-30T22:00:00+00:00"),
            ],
            id="skipped-date",
        ),
    ],
)
def test_start_the_clocks_skip_moves_forward_and_keeps_its_length(
    tmp_path: Path,
    zone: str,
    start: str,
    minutes: int,
    rule: str,
    expected: list[tuple[str, str]],
) -> None:
    service = CalendarService(tmp_path, tz=zone)
    duration = timedelta(minutes=minutes)
    event = service.create_event(
        title="Daily",
        start=start,
        end=(datetime.fromisoformat(start) + duration).isoformat(),
        rrule=rule,
    )
    first = datetime.fromisoformat(expected[0][1])
    last = datetime.fromisoformat(expected[-1][1])
    window = service.occurrences_in_window(first, last + duration)
    lazy = list(service.iter_occurrences(event, first))

    for occurrences in (window, lazy):
        assert [
            (item.original_start, item.start_utc.isoformat()) for item in occurrences
        ] == expected
        assert [item.id for item in occurrences] == [
            occurrence_id(event.id, original) for original, _ in expected
        ]
        assert all(item.end_utc - item.start_utc == duration for item in occurrences)


@pytest.mark.parametrize(
    ("start", "rule", "expected"),
    [
        ("2026-03-28T02:30", "FREQ=DAILY;UNTIL=20260329T011500Z", ["2026-03-28T02:30:00"]),
        (
            "2026-10-24T02:30",
            "FREQ=DAILY;UNTIL=20261025T011500Z",
            ["2026-10-24T02:30:00", "2026-10-25T02:30:00"],
        ),
        # A shifted 02:30 is too late, but the following 03:00 is still valid.
        (
            "2026-03-29T01:00",
            "FREQ=DAILY;BYHOUR=1,2,3;BYMINUTE=0,30;UNTIL=20260329T011500Z",
            [
                "2026-03-29T01:00:00",
                "2026-03-29T01:30:00",
                "2026-03-29T02:00:00",
                "2026-03-29T03:00:00",
            ],
        ),
        (
            "2026-03-28T02:30",
            "FREQ=DAILY;UNTIL=20260329T013000Z",
            ["2026-03-28T02:30:00", "2026-03-29T02:30:00"],
        ),
    ],
)
def test_utc_until_bounds_resolved_instants_across_dst(
    service: CalendarService, start: str, rule: str, expected: list[str]
) -> None:
    event = service.create_event(title="R", start=start, rrule=rule)
    lower, upper = service.parse_window(
        start[:10], (datetime.fromisoformat(start) + timedelta(days=3)).date().isoformat()
    )
    for occurrences in (
        service.occurrences_in_window(lower, upper),
        list(service.iter_occurrences(event, lower)),
    ):
        assert [item.original_start for item in occurrences] == expected
    for key in expected:
        assert service.get_occurrence(occurrence_id(event.id, key)).original_start == key


@pytest.mark.parametrize(
    ("until", "last"),
    [
        pytest.param("20300109", "2030-01-09T09:00:00", id="date-takes-the-whole-day"),
        pytest.param("20300109T085959", "2030-01-08T09:00:00", id="local-time"),
        pytest.param("20300109T080000Z", "2030-01-09T09:00:00", id="utc-time-in-event-zone"),
        pytest.param("20300109T075959Z", "2030-01-08T09:00:00", id="utc-time-before"),
    ],
)
def test_until_bounds_the_repetition_inclusively(
    service: CalendarService, until: str, last: str
) -> None:
    service.create_event(title="R", start="2030-01-07T09:00", rrule=f"FREQ=DAILY;UNTIL={until}")

    assert _starts(service, "2030-01-01", "2030-01-31")[-1] == last


@pytest.mark.parametrize(
    ("rule", "lower", "upper", "expected"),
    [
        (
            "FREQ=DAILY;BYHOUR=17,17,17,17,17;BYMINUTE=0,00,1,2,3,4;COUNT=5",
            "2030-01-01",
            "2030-01-01",
            [f"2030-01-01T17:0{minute}:00" for minute in range(5)],
        ),
        (
            "FREQ=MONTHLY;BYDAY=FR,1MO;COUNT=4",
            "2030-01-01",
            "2030-01-31",
            [
                "2030-01-04T17:00:00",
                "2030-01-07T17:00:00",
                "2030-01-11T17:00:00",
                "2030-01-18T17:00:00",
            ],
        ),
        (
            "FREQ=YEARLY;BYDAY=FR,1MO;BYSETPOS=-1;COUNT=2",
            "2030-01-01",
            "2031-12-31",
            ["2030-12-27T17:00:00", "2031-12-26T17:00:00"],
        ),
        (
            "FREQ=MONTHLY;BYDAY=10MO,1MO;COUNT=2",
            "2030-01-01",
            "2030-02-28",
            ["2030-01-07T17:00:00", "2030-02-04T17:00:00"],
        ),
        (
            "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=2",
            "2030-01-01",
            "2030-02-28",
            ["2030-01-31T17:00:00", "2030-02-28T17:00:00"],
        ),
        (
            "FREQ=DAILY;INTERVAL=365;BYMONTH=2;BYMONTHDAY=29",
            "3292-02-01",
            "3292-03-01",
            ["3292-02-29T17:00:00"],
        ),
        (
            "FREQ=WEEKLY;INTERVAL=365;BYMONTH=2;BYMONTHDAY=29",
            "3296-02-01",
            "3296-03-01",
            ["3296-02-29T17:00:00"],
        ),
        (
            "FREQ=MONTHLY;INTERVAL=497;BYMONTH=2;BYMONTHDAY=29",
            "3728-02-01",
            "3728-03-01",
            ["3728-02-29T17:00:00"],
        ),
        (
            "FREQ=YEARLY;INTERVAL=999;BYMONTH=2;BYMONTHDAY=29",
            "4028-02-01",
            "4028-03-01",
            ["4028-02-29T17:00:00"],
        ),
    ],
)
def test_rule_parts_beyond_weekdays_expand(
    service: CalendarService, rule: str, lower: str, upper: str, expected: list[str]
) -> None:
    service.create_event(
        title="Last workday",
        start="2030-01-01T17:00",
        rrule=rule,
    )

    assert _starts(service, lower, upper) == expected


def test_all_day_rule_repeats_whole_days(service: CalendarService) -> None:
    event = service.create_event(
        title="Course", start="2026-09-10", end="2026-09-12", rrule="FREQ=WEEKLY;BYDAY=TH"
    )
    asyncio.run(service.delete_occurrence(occurrence_id(event.id, "2026-09-17")))
    window_start, window_end = service.parse_window("2026-09-01", "2026-09-30")

    occurrences = service.occurrences_in_window(window_start, window_end)

    assert [(item.start, item.end) for item in occurrences] == [
        ("2026-09-10", "2026-09-12"),
        ("2026-09-24", "2026-09-26"),
    ]
    assert all(item.all_day for item in occurrences)


@pytest.mark.parametrize(
    ("start", "anchor", "rule"),
    [
        ("2012-02-29T09:00", None, "FREQ=YEARLY"),
        ("2012-01-31T09:00", None, "FREQ=MONTHLY;INTERVAL=3"),
        ("2012-01-31T09:00", None, "FREQ=WEEKLY;INTERVAL=3;WKST=SU;BYDAY=MO,WE,SA;BYSETPOS=-2"),
        (
            "2021-10-31T02:30",
            "2021-10-31T01:30+00:00",
            "FREQ=DAILY;BYHOUR=2,3;BYMINUTE=0,30;UNTIL=20261025T013000Z",
        ),
        ("2020-03-29T02:30", None, "FREQ=DAILY;INTERVAL=7;BYHOUR=2,3;BYMINUTE=0,30;COUNT=500"),
    ],
)
def test_recurrence_window_matches_expansion_from_the_original_anchor(
    start: str, anchor: str | None, rule: str
) -> None:
    local_start = datetime.fromisoformat(start)
    zone = ZoneInfo("Europe/Berlin")
    lower = datetime(2026, 10, 24, 2, 15)
    original = build_rule(rule, local_start, zone, anchor)
    window = build_rule(rule, local_start, zone, anchor, lower=lower)
    assert list(islice(window.xafter(lower, inc=True), 10)) == list(
        islice(original.xafter(lower, inc=True), 10)
    )


@pytest.mark.parametrize("ending", ["COUNT=3", "UNTIL=20261026T013000Z"])
def test_explicit_second_fold_bounds_actual_series_starts(service, ending):
    event = service.create_event(
        title="Second fold",
        start="2026-10-25T02:00+01:00",
        end="2026-10-25T03:00+01:00",
        rrule=f"FREQ=DAILY;BYHOUR=2;BYMINUTE=0,30;{ending}",
    )
    lower, upper = service.parse_window("2026-10-24", "2026-10-27")
    items = service.occurrences_in_window(lower, upper)
    assert [item.start_utc.isoformat() for item in items] == [
        "2026-10-25T01:00:00+00:00",
        "2026-10-26T01:00:00+00:00",
        "2026-10-26T01:30:00+00:00",
    ]
    assert items[0].event_id == event.id
