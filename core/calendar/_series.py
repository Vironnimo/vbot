"""Calendar series edits and the mapping of exceptions to the new rule."""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

from core.calendar._event_times import EventTimeResolver
from core.calendar._events import (
    MAX_DESCRIPTION_LENGTH,
    MAX_LOCATION_LENGTH,
    MAX_TITLE_LENGTH,
    CalendarEvent,
    _can_name_occurrences,
    _clone_event,
    _optional_text,
    _required_text,
    occurrence_key,
)
from core.calendar._expansion import (
    local_time,
    occurrence_keys,
)
from core.calendar._time import (
    _resolve_zone,
    input_span,
    span_in_new_zone,
    span_length,
)
from core.calendar.errors import (
    CalendarStorageError,
    CalendarValidationError,
)
from core.calendar.recurrence import normalize_rrule


def text_changes(fields: dict[str, Any]) -> dict[str, Any]:
    """Validate the text fields shared by series and occurrence patches."""
    changes: dict[str, Any] = {}
    if "title" in fields:
        changes["title"] = _required_text(fields["title"], "title", MAX_TITLE_LENGTH)
    if "description" in fields:
        changes["description"] = _optional_text(
            fields["description"], "description", MAX_DESCRIPTION_LENGTH
        )
    if "location" in fields:
        changes["location"] = _optional_text(fields["location"], "location", MAX_LOCATION_LENGTH)
    return changes


def updated_event(
    times: EventTimeResolver, event: CalendarEvent, fields: dict[str, Any]
) -> CalendarEvent:
    """The event with ``fields`` applied, validated; occurrence keys follow its start."""
    candidate = _clone_event(event)
    changes = text_changes(fields)
    candidate.title = changes.get("title", candidate.title)
    candidate.description = changes.get("description", candidate.description)
    candidate.location = changes.get("location", candidate.location)
    if any(name in fields for name in ("start", "end", "timezone")):
        (
            candidate.start,
            candidate.end,
            candidate.tz_name,
            candidate.start_utc,
            candidate.end_utc,
        ) = times._event_times(fields, event, point=event.kind == "reminder")
    if "rrule" in fields:
        candidate.rrule = event_rule(
            fields["rrule"],
            candidate.start,
            candidate.tz_name,
            candidate.start_utc,
            new_rule=fields["rrule"] != event.rrule,
        )
    elif candidate.rrule is not None and (
        candidate.start != event.start
        or candidate.tz_name != event.tz_name
        or candidate.start_utc != event.start_utc
    ):
        # The rule's meaning depends on the start (its weekday, UNTIL, BYHOUR).
        candidate.rrule = event_rule(
            candidate.rrule,
            candidate.start,
            candidate.tz_name,
            candidate.start_utc,
            new_rule=False,
        )
    if candidate.rrule is None:
        candidate.exdates, candidate.overrides = [], {}
    elif not _can_name_occurrences(candidate.id):
        raise CalendarStorageError(
            f"Calendar event {candidate.id} cannot repeat because its ID lacks an underscore."
        )
    elif (candidate.start, candidate.rrule, candidate.tz_name, candidate.start_utc) != (
        event.start,
        event.rrule,
        event.tz_name,
        event.start_utc,
    ):
        _carry_occurrence_changes(candidate, event)
    return candidate


def event_rule(
    value: object,
    start: str,
    tz_name: str | None,
    anchor_utc: str | None = None,
    *,
    new_rule: bool = True,
) -> str | None:
    zone = None if tz_name is None else _resolve_zone(tz_name)
    return normalize_rrule(
        value, start=local_time(start), zone=zone, anchor_utc=anchor_utc, new_rule=new_rule
    )


def _carry_occurrence_changes(candidate: CalendarEvent, event: CalendarEvent) -> None:
    """Carry the removed and changed occurrences of ``event`` over to its changed series.

    An occurrence follows the start's move when the new rule produces the
    moved key, else keeps its own key when the new rule still produces that,
    and is dropped otherwise. Where two meet on one key, refuse the update
    before storing any changes. A change between timed and all-day
    maps each key by its local date: to that date, or to that date at the new
    start time; a changed occurrence's own start goes the same way and takes
    the series' new length.
    """
    previous_keys = {*event.exdates, *event.overrides}
    if not previous_keys:
        return
    keys = sorted(occurrence_keys(event, previous_keys))
    all_day = candidate.all_day
    new_start = local_time(candidate.start)

    def own_slot(text: str) -> datetime:
        """A stored time of ``event`` in the form of ``candidate``, on its local date."""
        moment = local_time(text)
        if all_day == event.all_day:
            return moment
        return datetime.combine(moment.date(), time.min if all_day else new_start.time())

    shift = new_start - own_slot(event.start)
    moved = {}
    for key in keys:
        try:
            moved[key] = occurrence_key(own_slot(key) + shift, all_day=all_day)
        except OverflowError:
            # This shifted key cannot occur. Its original slot may still exist.
            continue
    kept = {key: occurrence_key(own_slot(key), all_day=all_day) for key in keys}
    produced = occurrence_keys(candidate, [*moved.values(), *kept.values()])
    targets: dict[str, str] = {}
    sources: dict[str, str] = {}
    for key in keys:
        if key in moved and moved[key] in produced:
            target = moved[key]
        elif kept[key] in produced:
            target = kept[key]
        else:
            continue
        if target in sources:
            raise CalendarValidationError(
                f"Nothing was changed. Exceptions for {sources[target]} and {key} "
                f"would both apply to {target}. "
                "Choose a start or rrule that keeps these occurrences distinct."
            )
        targets[key] = target
        sources[target] = key
    candidate.exdates = sorted(targets[key] for key in event.exdates if key in targets)
    length = span_length(candidate.start, candidate.end, candidate.start_utc, candidate.end_utc)
    overrides: dict[str, dict[str, Any]] = {}
    for key, changes in event.overrides.items():
        if key not in targets:
            continue
        value = dict(changes)
        if all_day != event.all_day and "start" in value:
            start = own_slot(value.pop("start"))
            del value["end"]
            value |= without_series_values(
                candidate,
                targets[key],
                {
                    "start": occurrence_key(start, all_day=all_day),
                    "end": occurrence_key(start + length, all_day=all_day),
                },
            )
        if all_day:
            value.pop("start_utc", None)
            value.pop("end_utc", None)
        elif candidate.tz_name != event.tz_name and "start" in value:
            first, last = span_in_new_zone(
                local_time(value["start"]),
                local_time(value["end"]),
                value.get("start_utc"),
                value.get("end_utc"),
                _resolve_zone(candidate.tz_name or "UTC"),
            )
            value.update(start_utc=first, end_utc=last)
        if value:
            overrides[targets[key]] = value
    candidate.overrides = overrides


def without_series_values(
    event: CalendarEvent, key: str, override: dict[str, Any]
) -> dict[str, Any]:
    """Drop the changes of one occurrence that equal what the series gives it."""
    result = dict(override)
    for name in ("title", "description", "location"):
        if name in result and result[name] == getattr(event, name):
            del result[name]
    if "start" in result:
        own_start = local_time(key)
        own_end = own_start + span_length(event.start, event.end, event.start_utc, event.end_utc)
        if event.tz_name is not None and "start_utc" in result:
            # Resolved wall times can differ from the key inside a gap, and
            # equal wall times can denote distinct instants during an overlap.
            first, last = event.start_utc, event.end_utc
            if key != event.start or first is None or last is None:
                first, last = input_span(own_start, own_end, _resolve_zone(event.tz_name))
            same_span = datetime.fromisoformat(result["start_utc"]) == datetime.fromisoformat(
                first
            ) and datetime.fromisoformat(result["end_utc"]) == datetime.fromisoformat(last)
        else:
            same_span = (result["start"], result["end"]) == (
                occurrence_key(own_start, all_day=event.all_day),
                occurrence_key(own_end, all_day=event.all_day),
            )
        if same_span:
            del result["start"], result["end"]
            result.pop("start_utc", None)
            result.pop("end_utc", None)
    return result


def changed_fields(before: CalendarEvent, after: CalendarEvent) -> list[str]:
    old, new = before.to_dict(), after.to_dict()
    return sorted(
        name
        for name in new.keys() | old.keys()
        if name != "updated_at" and new.get(name) != old.get(name)
    )
