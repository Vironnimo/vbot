"""Parse cron schedule changes and explain rejected job edits."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.automation.cron import (
    CronJobInPastError,
    CronJobValidationError,
)
from core.settings import ALLOWED_THINKING_EFFORTS
from core.tools._cron_arguments import (
    _CHANGE_FIELDS,
    EMAIL_FIELDS,
    EVENT_REPEAT_REFUSAL,
    EVENT_TIME_STAND_IN,
    NO_WATCH,
    OMIT,
    REFUSAL_PREFIX,
    WATCH_RUNS_FIELD,
    CronCallRefusedError,
    ambiguous_event_time,
    event_time_readings,
    refusal,
    render_call,
)
from core.tools.tools import JsonObject

if TYPE_CHECKING:
    from core.automation.cron import CronJob, CronService, ParsedSchedule

_SCHEDULE_FORMS = (
    'Use five cron fields in local time such as "0 9 * * 1-5" (weekdays at 09:00), '
    '"every 2h", "in 30m", a local time such as "2030-01-01T09:00", "webhook" or "email".'
)
# Values only the Agent can choose; a call that sends one back unchanged changes nothing.
_SCHEDULE_STAND_IN = "<when>"
_FUTURE_STAND_IN = "<future time>"
_REPEATING_STAND_IN = "<repeating schedule>"


def _parse_schedule(
    cron_service: CronService, arguments: JsonObject, job: CronJob | None = None
) -> ParsedSchedule:
    """The schedule a call sets; with an event_id, or for an event job, an event time."""
    schedule = arguments.get("schedule")
    event_id = arguments.get("event_id")
    on_event = job is not None and job.schedule_type == "event"
    if event_id is None and on_event and (schedule is None or event_time_readings(schedule)):
        # The job stays at its event unless the new schedule is of another kind.
        assert job is not None
        event_id = job.event_id
    if event_id is not None:
        return _parse_event_time(cron_service, arguments, event_id, schedule, job)
    # Without an event the call sent a schedule: create requires one, and update
    # parses only when the call sends a schedule or an event_id.
    text: str = arguments["schedule"]
    try:
        return cron_service.parse_schedule(text)
    except CronJobInPastError:
        raise
    except CronJobValidationError as error:
        if event_time_readings(text) == [" ".join(text.split())]:
            # An event time such as "start - 30m" without the event it counts from.
            raise CronCallRefusedError(
                refusal(
                    f'schedule "{schedule}" is a time at a calendar event; send its event_id.',
                    arguments,
                    event_id="<calendar event id>",
                )
            ) from error
        detail = str(error).rstrip(". ")
        if detail.startswith("schedule must be an ISO 8601 timestamp"):
            detail = ""
        elif detail.startswith("duration must be"):
            detail = "Durations use whole minutes (m), hours (h) or days (d); the minimum is 1m"
        explanation = f" {detail}." if detail else ""
        raise CronCallRefusedError(
            f'cron was not run: schedule "{schedule}" is not valid.{explanation} {_SCHEDULE_FORMS}'
        ) from error


def _parse_event_time(
    cron_service: CronService,
    arguments: JsonObject,
    event_id: str,
    schedule: str | None,
    job: CronJob | None,
) -> ParsedSchedule:
    if schedule is None:
        # A job moved to another event keeps its event time; another job runs at the start.
        schedule = (
            cron_service.format_schedule(job)
            if job is not None and job.schedule_type == "event"
            else "start"
        )
    readings = event_time_readings(schedule)
    if len(readings) > 1:
        choices = " or ".join(render_call(arguments, schedule=reading) for reading in readings)
        text = ambiguous_event_time("schedule", schedule, readings)
        raise CronCallRefusedError(f"{REFUSAL_PREFIX}{text} {choices}")
    try:
        return cron_service.parse_event_schedule(
            event_id, readings[0] if len(readings) == 1 else schedule
        )
    except CronJobValidationError as error:
        detail = str(error).rstrip(". ")
        raise CronCallRefusedError(
            refusal(
                f'schedule "{schedule}" is not an event time: {detail}.',
                arguments,
                schedule=EVENT_TIME_STAND_IN,
            )
        ) from error


def _missing_create_fields(missing: list[str], arguments: JsonObject) -> str:
    event = "event_id" in arguments
    stand_ins = {
        "prompt": "<instruction>",
        "schedule": EVENT_TIME_STAND_IN if event else _SCHEDULE_STAND_IN,
    }
    texts = []
    if "prompt" in missing:
        texts.append('"prompt", the complete instruction for each run')
    if "schedule" in missing and event:
        texts.append('"schedule", start or end of the event, optionally +/- a duration')
    elif "schedule" in missing:
        texts.append(f'"schedule". {_SCHEDULE_FORMS}')
    return refusal(
        "create needs " + " and ".join(texts).rstrip(".") + ".",
        arguments,
        **{name: stand_ins[name] for name in missing},
    )


def _past_message(action: str, arguments: JsonObject, error: CronJobInPastError) -> str:
    detail = str(error).rstrip(". ")
    if action == "enable":
        return refusal(
            f"{detail}. Give the job a future time first, then enable it.",
            {"action": "update", "id": arguments.get("id")},
            schedule=_FUTURE_STAND_IN,
        )
    return refusal(f"{detail}.", arguments, schedule=_FUTURE_STAND_IN)


def _validation_message(
    action: str, arguments: JsonObject, error: CronJobValidationError, calendar_offered: bool
) -> str:
    detail = str(error).rstrip(". ")
    if detail.startswith("run_overrides: "):
        detail = detail.removeprefix("run_overrides: ")
    detail = detail.replace("working_project_id", "working_project")
    if detail.startswith("thinking_effort must be one of"):
        choices = sorted(ALLOWED_THINKING_EFFORTS)
        if action == "update":
            choices.append("inherit")
        return refusal(
            f'thinking_effort "{arguments.get("thinking_effort")}" is not valid. '
            f"Choose a level supported by the job's Model: {', '.join(choices)}.",
            arguments,
            thinking_effort="<supported level or inherit>"
            if action == "update"
            else "<supported level>",
        )
    if detail.startswith("Calendar event not found"):
        listing = " The calendar list shows events and their ids." if calendar_offered else ""
        return f'cron was not run: no calendar event has id "{arguments.get("event_id")}".{listing}'
    if detail.startswith("repeat is not available"):
        # Only an update of a job bound to an event sends repeat without event_id.
        others = [name for name in _CHANGE_FIELDS if name in arguments and name != "repeat"]
        if others:
            return refusal(EVENT_REPEAT_REFUSAL, arguments, repeat=OMIT)
        return f"{REFUSAL_PREFIX}{EVENT_REPEAT_REFUSAL}"
    if detail.startswith(
        ("repeat cannot be null for a one-time schedule", "once jobs require repeat")
    ):
        return refusal(
            f"The job runs once, so repeat cannot be {_json(arguments.get('repeat'))}.",
            arguments,
            repeat=1,
        )
    if detail.startswith("Session does not exist"):
        return (
            f"{REFUSAL_PREFIX}{detail}. Pass a Session id owned by the job's target, "
            'or "new" for a new Session per run.'
        )
    if detail.startswith(("delivery", "a job of a Project Agent cannot deliver")):
        # The chat cannot take the job's answers; vBot always can.
        return refusal(f"{detail}.", arguments, deliver="app")
    if detail.startswith("watch applies only"):
        text = 'watch needs a repeating schedule (five cron fields or "every <duration>")'
        alternatives: list[dict[str, Any]] = [
            {"schedule": _REPEATING_STAND_IN, "event_id": OMIT, **dict.fromkeys(EMAIL_FIELDS, OMIT)}
        ]
        if action == "create":
            text += "; to keep this schedule, leave watch out"
            alternatives.append({"watch": OMIT, WATCH_RUNS_FIELD: OMIT})
        elif "watch" not in arguments and WATCH_RUNS_FIELD not in arguments:
            text += ". To keep this schedule, stop watching with watch: none"
            alternatives.insert(0, {"watch": NO_WATCH})
        calls = " or ".join(render_call(arguments, **fields) for fields in alternatives)
        return f"{REFUSAL_PREFIX}{text}: {calls}"
    if detail.startswith(("email Channel", "Channel ", "an email schedule")):
        return refusal(
            f"{detail}. email_channel names an email Channel of the Agent that runs the job.",
            arguments,
            email_channel="<email Channel id>",
        )
    if "Completed or missed jobs" in detail:
        return (
            f"cron was not run: {detail}. The job has finished; create a new job instead, or "
            f'delete this one with {{"action":"delete","id":"{arguments.get("id")}"}}.'
        )
    if detail.startswith("At most ") and "cron jobs may be active" in detail:
        return (
            f'{REFUSAL_PREFIX}{detail}. Use {{"action":"list","status":"active"}} '
            "to find a job the user wants to pause."
        )
    if detail.startswith("Cron stores at most "):
        return (
            f'{REFUSAL_PREFIX}{detail}. Use {{"action":"list"}} '
            "to find jobs the user no longer needs."
        )
    if detail.startswith("A pinned Session keeps its own Working Project"):
        return (
            f'{REFUSAL_PREFIX}{detail}. Use session "new" to select a different Working Project, '
            "or keep the pinned Session and its Project."
        )
    if detail.startswith("watch is unavailable"):
        return f"{REFUSAL_PREFIX}{detail}. Tell the user the requested check is unavailable."
    if detail.startswith("Calendar events are not available"):
        return (
            f"{REFUSAL_PREFIX}{detail}. Tell the user the event cannot start this job, "
            "or use a time schedule if they want a fixed time."
        )
    return f"cron was not run: {detail}."


def _json(value: object) -> str:
    return "null" if value is None else str(value)
