"""Built-in calendar tool for managing the user's local calendar."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Any

from core.automation.cron import (
    CronConversionRequiredError,
    CronServiceError,
    CronStorageError,
    cron_change_result,
)
from core.automation.reminders import create_with_reminders, reminder_offsets
from core.calendar import (
    CalendarEventNotFoundError,
    CalendarPendingRecoveryError,
    CalendarReadError,
    CalendarServiceError,
    CalendarStorageError,
    CalendarSyncError,
    CalendarValidationError,
    occurrence_id,
    parse_occurrence_id,
)
from core.projects import format_agent_address
from core.tools._calendar_arguments import (
    ATTENDEES_FIELD,
    CHANGE_FIELDS,
    DEFAULT_FREE_TIME_MINUTES,
    LONG_TEXT,
    OMIT,
    READ_ACTIONS,
    REFUSAL_PREFIX,
    REMINDER_FIELD,
    STAND_INS,
    UNADVERTISED_PARAMETERS,
    WHEN_FIELD,
    CalendarCallRefusedError,
    normalize_calendar_arguments,
    refusal,
    render_call,
    resolve_event_length,
)
from core.tools._calendar_pages import CalendarResultTooLargeError
from core.tools._calendar_read import _CalendarRead, _not_a_time
from core.tools._cron_arguments import render_call as render_cron_call
from core.tools._cron_results import cron_warning
from core.tools._durations import length_text
from core.tools._programmatic_results import result_too_large
from core.tools.contracts import ToolContract, compile_tool_contract
from core.tools.cron import default_job_delivery
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolRegistry,
    result_count_fact_builder,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone, parse_schedule_datetime
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    import asyncio

    from core.automation.cron import CronService
    from core.calendar import CalendarEvent, CalendarProjection, CalendarService, EventOccurrence
    from core.calendar.service import PrepareJobChange

CALENDAR_TOOL_NAME = "calendar"
CALENDAR_TOOL_DESCRIPTION = (
    "Manage the user's appointments and personal reminders, and find free time. "
    "A reminder asks the user to act. When the user asks you to do the work later, use cron."
)

CALENDAR_ACTIONS = frozenset(
    ("list", "get", "search", "create", "update", "delete", "find_free_time")
)

CALENDAR_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["list", "get", "search", "create", "update", "delete", "find_free_time"],
            "description": (
                "list shows occurrences in a time window; search finds stored "
                "events across all dates; get reads one exact id. update changes "
                "only the fields you send."
            ),
        },
        "id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Event or occurrence id from list or search. Required for get, update and delete. "
                "An event id targets the whole series; "
                "an occurrence id targets only that occurrence."
            ),
        },
        "kind": {
            "type": "string",
            "enum": ["event", "reminder"],
            "description": (
                "On create, use reminder for 'remind me to check it'. It notifies the user at "
                "start and leaves the time free. Omit for an appointment."
            ),
        },
        "reminder_minutes": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
            "description": (
                "Minutes before start to notify the user, e.g. [60, 10] or [0] at start. "
                "On update, replace calendar notifications for the event or whole series. "
                "[] clears them. A reminder keeps its at-start notification. Other cron jobs stay."
            ),
        },
        "title": {"type": "string", "minLength": 1, "description": "Required for create."},
        "start": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Local date-time such as 2030-01-10T15:00, or a date such as 2030-01-10 for an "
                "all-day event. With no requested clock time, pass only the date, including for "
                "recurring reminders. Date-only reminders notify at local midnight. "
                "Required for create."
            ),
        },
        "end": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Same form as start, exclusive: for an all-day event the day after the last day. "
                "Omit for a reminder. Appointments default to 1 hour or 1 day; "
                "an update keeps the length."
            ),
        },
        "description": {
            "type": "string",
            "description": 'On update, "" clears the description.',
        },
        "location": {"type": "string", "description": 'On update, "" clears the location.'},
        "timezone": {
            "type": "string",
            "description": (
                "IANA zone for timed create/update, such as America/New_York. Omit"
                " on create for the application zone; on update to keep the stored"
                " zone. Changing it keeps local clock times. An occurrence keeps "
                "its series zone."
            ),
        },
        "rrule": {
            "type": "string",
            "description": (
                'RFC 5545 rule such as FREQ=WEEKLY;BYDAY=MO,WE. On update, "" stops repeating.'
            ),
        },
        "time_min": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Start of the window for list and find_free_time: a date or local date-time. "
                "Omit to start now."
            ),
        },
        "time_max": {
            "type": "string",
            "minLength": 1,
            "description": (
                "End of the window, exclusive. Omit for 30 days after time_min, or 7 days for "
                "find_free_time."
            ),
        },
        "query": {
            "type": "string",
            "minLength": 1,
            "description": (
                "For search or list: text to find in title, description and "
                "location, ignoring case. Omit for all results."
            ),
        },
        "duration": {
            "type": "integer",
            "minimum": 1,
            "default": DEFAULT_FREE_TIME_MINUTES,
            "description": "Minimum free time in minutes for find_free_time.",
        },
        "cursor": {
            "type": "string",
            "minLength": 1,
            "description": (
                "For reads: continuation from next_cursor. "
                "Omit for the first page; to continue, send only action and cursor."
            ),
        },
    },
    "required": ["action"],
}

# Actions that can let a Cron job bound to the event run again.
_REFERENCE_ACTIONS = frozenset({"update", "delete"})

_LOGGER = get_logger("tools.calendar")
_CALENDAR_READS = BoundedWorkerPool(name="calendar-tool", max_workers=2)


@cache
def _repair_contract() -> ToolContract:
    return compile_tool_contract(
        name=CALENDAR_TOOL_NAME,
        input_schema={
            **CALENDAR_TOOL_PARAMETERS,
            "properties": {
                **CALENDAR_TOOL_PARAMETERS["properties"],
                **UNADVERTISED_PARAMETERS,
                # Read Google objects and JSON text before validating the resulting names.
                ATTENDEES_FIELD: {},
            },
        },
        require_closed_input=False,
    )


def _normalize_calendar_arguments(arguments: Any) -> Any:
    return normalize_calendar_arguments(_repair_contract(), arguments)


def register_calendar_tool(
    registry: ToolRegistry,
    calendar_service: CalendarService,
    *,
    reference_lock: asyncio.Lock,
    cron_service: CronService | None = None,
) -> None:
    """Register the calendar tool with a vBot tool registry.

    ``reference_lock`` is the Agent reference lock (``AutomationReferences.lock``).
    update and delete hold it like the calendar RPCs, so an event change cannot
    revive a Cron job bound to the event between a removal's reference check and
    the removal. ``cron_service`` names the jobs bound to each event in results.
    """

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        tool = _CalendarTool(calendar_service, cron_service)
        if arguments.get("action") in {*_REFERENCE_ACTIONS, "create"}:
            async with reference_lock:
                return await tool.run(context, arguments)
        return await tool.run(context, arguments)

    registry.register(
        CALENDAR_TOOL_NAME,
        CALENDAR_TOOL_DESCRIPTION,
        CALENDAR_TOOL_PARAMETERS,
        handler,
        summary="Manage appointments and reminders for the user to act.",
        open_input_schema=True,
        argument_normalizer=_normalize_calendar_arguments,
        unadvertised_parameters=UNADVERTISED_PARAMETERS,
        announce_changes=("description", "parameters"),
        result_schema={"type": "object"},
        display=ToolDisplay(
            parts_builder=_calendar_display_parts,
            # Lists count concrete occurrences; searches count stored events.
            fact_builder=lambda arguments, result: (
                result_count_fact_builder("occurrences")(arguments, result)
                or result_count_fact_builder("events")(arguments, result)
            ),
        ),
        family="planning",
    )


class _CalendarTool(_CalendarRead):
    """The calendar Tool's actions over the calendar and the cron jobs bound to its events."""

    def __init__(self, calendar: CalendarService, cron: CronService | None) -> None:
        self._calendar: CalendarService = calendar
        self._cron = cron
        self._jobs: dict[str, str] = {}
        self._now = datetime.now(UTC)

    async def run(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        action = arguments["action"]
        catalog: CalendarProjection = self._calendar
        try:
            await self._calendar.load()
            if (
                action in {"update", "delete", "get", "list"}
                and "original_start" in arguments
                and "id" in arguments
            ):
                arguments = dict(arguments)
                parsed = parse_occurrence_id(arguments["id"])
                event = self._calendar.get_event(parsed[0] if parsed else arguments["id"])
                original = arguments.pop("original_start")
                moment = datetime.fromisoformat(original)
                if moment.tzinfo is not None:
                    moment = moment.astimezone(
                        named_timezone(event.tz_name or self._calendar.system_timezone_name())
                    )
                key = (
                    moment.date().isoformat()
                    if event.all_day
                    else moment.replace(tzinfo=None).isoformat(timespec="seconds")
                )
                if parsed is not None and parsed[1] != key:
                    raise CalendarCallRefusedError(
                        "calendar was not run: id and original_start name different occurrences. "
                        "Send the intended occurrence id from list."
                    )
                arguments["id"] = occurrence_id(event.id, key)
            if self._cron is not None:
                await self._cron.load_projection()
                self._read_jobs()
            if action == "update" and "kind" in arguments and "id" in arguments:
                stored_kind = self._stored_entry(arguments["id"]).kind
                arguments = dict(arguments)
                requested = arguments.pop("kind")
                if requested != stored_kind:
                    raise CalendarCallRefusedError(
                        f'{REFUSAL_PREFIX}update cannot change kind from "{stored_kind}" to '
                        f'"{requested}". Omit kind to edit this entry, or use create for a '
                        "separate entry."
                    )
            if "duration" in arguments and (
                (action == "create" and "start" in arguments) or action == "update"
            ):
                zone_name = arguments.get("timezone")
                if action == "update" and "id" in arguments:
                    parsed = parse_occurrence_id(arguments["id"])
                    stored = self._calendar.get_event(parsed[0] if parsed else arguments["id"])
                    if stored.kind == "reminder":
                        raise CalendarCallRefusedError(
                            f"{REFUSAL_PREFIX}a reminder has no duration. Omit duration and end "
                            "to edit this reminder. For an appointment, create a separate event."
                        )
                    zone_name = zone_name or stored.tz_name
                arguments = resolve_event_length(
                    arguments, named_timezone(zone_name or self._calendar.system_timezone_name())
                )
            if REMINDER_FIELD in arguments or ATTENDEES_FIELD in arguments:
                raise CalendarCallRefusedError(
                    self._unsupported_refusal(arguments, context.offers("cron"))
                )
            if action in _REFERENCE_ACTIONS and "id" not in arguments:
                raise CalendarCallRefusedError(_missing_id(action, arguments))
            if action in READ_ACTIONS:
                catalog = self._calendar.projection()
                reader = _CalendarRead(
                    catalog,
                    self._jobs,
                    self._now,
                    jobs_incomplete=self._cron is not None and self._cron.catalog_incomplete,
                    programmatic=context.programmatic,
                )
                return await _CALENDAR_READS.run(getattr(reader, "_" + action), arguments)
            if action == "create":
                return await self._create(context, arguments)
            if action == "update":
                return await self._update(context, arguments)
            return await self._delete(arguments)
        except CalendarResultTooLargeError:
            return result_too_large()
        except CalendarCallRefusedError as error:
            return tool_failure("invalid_arguments", str(error))
        except CalendarEventNotFoundError:
            return _not_found(arguments.get("id"), catalog)
        except CalendarValidationError as error:
            return tool_failure("invalid_arguments", _validation_message(arguments, error))
        except CalendarPendingRecoveryError as error:
            return tool_failure("calendar_storage_error", str(error))
        except CalendarStorageError as error:
            _LOGGER.warning("Calendar storage error for action=%s: %s", action, error)
            if isinstance(error, CalendarSyncError):
                text = f"{error} Do not repeat the change. Ask the user to check server storage."
            elif action in READ_ACTIONS and isinstance(error, CalendarReadError):
                return tool_failure(
                    "calendar_storage_error",
                    "vBot could not read the calendar on the server. Retry this read once after "
                    "30 seconds. If it still fails, ask the user to check calendar storage.",
                    retryable=True,
                )
            elif action in READ_ACTIONS:
                text = (
                    "vBot cannot read all calendar entries. Ask the user to check the calendar "
                    "data on the server before relying on availability."
                )
            else:
                text = (
                    "Nothing was changed. vBot cannot read or write the calendar. "
                    "Ask the user to check calendar storage on the server."
                )
            return tool_failure("calendar_storage_error", text)
        except CronStorageError as error:
            outcome = (
                "No calendar entry was created." if action == "create" else "Nothing was changed."
            )
            recovery = (
                error.recovery
                if isinstance(error, CronConversionRequiredError)
                else "vBot could not check or save the jobs for this event. "
                "Ask the user to check Automation storage."
            )
            return tool_failure("cron_storage_error", f"{outcome} {recovery}")
        except CronServiceError as error:
            return tool_failure(
                "cron_service_error",
                f"No calendar entry was created. The reminder could not be scheduled: {error}"
                if action == "create"
                else f"The requested notifications could not be scheduled: {error}"
                if "reminder_minutes" in arguments
                else f"The calendar could not check the event's notification jobs: {error}",
            )
        except CalendarServiceError as error:
            _LOGGER.warning("Calendar service error for action=%s: %s", action, error)
            text = f"The calendar could not complete the call: {str(error).rstrip('. ')}."
            if action not in READ_ACTIONS:
                check = (
                    {"action": "get", "id": arguments["id"]}
                    if "id" in arguments
                    else {"action": "search", "query": arguments.get("title", "")}
                )
                text += f" {render_call(check)} shows whether it changed anything."
            return tool_failure("calendar_service_error", text)

    # -- changing -------------------------------------------------------------------------

    def _read_jobs(self) -> None:
        assert self._cron is not None
        jobs: dict[str, list[str]] = {}
        for job in self._cron.list_jobs():
            if job.event_id is None:
                continue
            text = (
                f"{job.id} at {self._cron.format_schedule(job)}, target "
                f"{format_agent_address(job.agent_id, job.project_id)}"
            )
            if job.is_calendar_reminder:
                text += ", calendar notification"
            jobs.setdefault(job.event_id, []).append(
                text if job.status == "active" else f"{text}, {job.status}"
            )
        self._jobs = {key: "; ".join(values) for key, values in jobs.items()}

    def _notification_fields(self, context: ToolContext) -> tuple[JsonObject, str | None]:
        if self._cron is None or not context.can_call("cron"):
            raise CalendarCallRefusedError(
                "calendar was not run: this Agent cannot schedule notifications. "
                "No entry was created or changed."
            )
        delivery, note = default_job_delivery(context)
        return {
            "agent_id": context.agent_id,
            "project_id": context.project_id,
            "delivery": delivery.stored(),
            "permission_ceiling": context.permissions.to_ceiling_dict(source="cron"),
            "allowed_ssh_directory": None
            if context.permissions.restricted
            else context.ssh_directory,
        }, note

    async def _create(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        missing = [name for name in ("title", "start") if name not in arguments]
        if missing:
            stand_ins = {name: STAND_INS[name] for name in missing}
            if "start" in missing and arguments.get("duration", 0) % 1440:
                stand_ins["start"] = "<date-time such as 2030-01-10T15:00>"
            raise CalendarCallRefusedError(
                refusal(f"create needs {' and '.join(missing)}.", arguments, **stand_ins)
            )
        kind = arguments.get("kind", "event")
        minutes = reminder_offsets(kind, arguments.get("reminder_minutes", []))
        fields = self._change_fields(arguments)
        uncertain = False
        if minutes:
            job_fields, note = self._notification_fields(context)
            assert self._cron is not None
            (event, jobs), uncertain = await cron_change_result(
                create_with_reminders(
                    self._calendar,
                    self._cron,
                    {**fields, "kind": kind},
                    minutes,
                    actor="tool",
                    job_fields=job_fields,
                )
            )
            self._jobs[event.id] = "; ".join(
                f"{job.id} at {self._cron.format_schedule(job)}" for job in jobs
            )
            if note:
                self._jobs[event.id] += f". {note}"
        else:
            event = await self._calendar.create_event_async(actor="tool", **fields)
        reader = _CalendarRead(self._calendar.projection(), self._jobs, self._now)
        result = await _CALENDAR_READS.run(reader._event_result, event)
        return tool_success({**result, **cron_warning(uncertain)})

    def _stored_entry(self, item_id: str) -> CalendarEvent | EventOccurrence:
        if parse_occurrence_id(item_id):
            return self._calendar.get_occurrence(item_id)
        return self._calendar.get_event(item_id)

    def _change_fields(self, arguments: JsonObject) -> JsonObject:
        _check_event_times(arguments)
        fields = {name: arguments[name] for name in CHANGE_FIELDS if name in arguments}
        if "timezone" not in fields:
            return fields
        endpoint = fields.get("start", fields.get("end"))
        if endpoint is None:
            # A patch without dates keeps the target's stored date or date-time.
            all_day = self._stored_entry(arguments["id"]).all_day
        else:
            all_day = len(endpoint) == 10
        if all_day:
            zone = self._calendar.system_timezone_name()
            requested = fields.pop("timezone")
            if requested != zone:
                if arguments.get("kind") == "reminder" and "end" not in fields:
                    raise CalendarCallRefusedError(
                        f"{REFUSAL_PREFIX}date-only reminders use {zone}. "
                        f"For midnight in {requested}, send "
                        f"{render_call(arguments, start=fields['start'] + 'T00:00')}. "
                        f"For the calendar date in {zone}, send "
                        f"{render_call(arguments, timezone=OMIT)}."
                    )
                raise CalendarCallRefusedError(
                    f"{REFUSAL_PREFIX}calendar dates use {zone}. "
                    f"Omit timezone if the date in {zone} is intended. "
                    f"To specify a time in {requested}, use a timed entry."
                )
        return fields

    async def _update(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        item_id = arguments["id"]
        fields = self._change_fields(arguments)
        notifications = "reminder_minutes" in arguments
        if not fields and not notifications:
            raise CalendarCallRefusedError(
                refusal(
                    "update needs a field to change: title, start, end, description, location, "
                    "rrule, timezone or reminder_minutes.",
                    arguments,
                    start=STAND_INS["start"],
                )
            )
        parsed = parse_occurrence_id(item_id)
        if parsed is None:
            if "timezone" not in fields and any(name in fields for name in ("start", "end")):
                stored = self._calendar.get_event(item_id)
                if stored.tz_name is not None and not (
                    "start" in fields and len(fields["start"]) == 10
                ):
                    fields["timezone"] = stored.tz_name
            if notifications:
                job_fields, note = self._notification_fields(context)
                cron = self._cron
                assert cron is not None
                await cron.load_projection(allow_degraded=False)
                previous_ids = (
                    {job.id for job in cron.list_jobs(event_id=item_id)} if note else set()
                )
                uncertain = False

                async def replace_notifications(
                    target: CalendarEvent, prepare: PrepareJobChange
                ) -> None:
                    nonlocal uncertain
                    minutes = reminder_offsets(target.kind, arguments["reminder_minutes"])
                    # Published jobs let Calendar commit the entry directly. A
                    # failed flush does not require rereading the job catalog.
                    _, uncertain = await cron_change_result(
                        cron.set_calendar_reminders(
                            target, minutes, actor="tool", prepare=prepare, **job_fields
                        )
                    )

                event = await self._calendar.update_event_fields(
                    item_id, fields, actor="tool", change_reminders=replace_notifications
                )
                self._read_jobs()
            else:
                event = await self._calendar.update_event(item_id, actor="tool", **fields)
            reader = _CalendarRead(self._calendar.projection(), self._jobs, self._now)
            result = await _CALENDAR_READS.run(reader._event_result, event)
            if notifications:
                assert self._cron is not None
                result.update(cron_warning(uncertain))
                bound = self._cron.list_jobs(event_id=event.id)
                result["reminder_minutes"] = sorted(
                    -(job.event_offset_minutes or 0) for job in bound if job.is_calendar_reminder
                )
                if any(not job.is_calendar_reminder for job in bound):
                    result["note"] = (
                        "Other cron jobs listed for this event keep their own schedules."
                    )
                if note and any(job.id not in previous_ids for job in bound):
                    result["delivery_note"] = note
            return tool_success(result)
        if notifications:
            message = "calendar was not run: reminder_minutes applies to a whole event or series."
            if context.offers("cron"):
                message += " Use a one-time cron job for just this occurrence."
            raise CalendarCallRefusedError(message)
        if "rrule" in fields:
            raise CalendarCallRefusedError(
                f"{REFUSAL_PREFIX}rrule applies to the whole series {parsed[0]}. "
                "To change only this occurrence, keep its id and omit rrule. "
                "Use the series id only for changes intended for every occurrence."
            )
        if "timezone" in fields:
            event = self._calendar.get_event(parsed[0])
            if fields.pop("timezone") != event.tz_name:
                raise CalendarCallRefusedError(
                    "calendar was not run: an occurrence keeps its series timezone. "
                    "Use an offset in start/end to name an instant in another zone, or"
                    " update the series id to change its timezone."
                )
        occurrence = await self._calendar.update_occurrence(
            item_id, times_in_event_zone=True, actor="tool", **fields
        )
        return tool_success(
            self._occurrence_fields(occurrence, self._calendar.get_event(occurrence.event_id))
        )

    async def _delete(self, arguments: JsonObject) -> JsonObject:
        item_id = arguments["id"]
        if parse_occurrence_id(item_id) is not None:
            occurrence = await self._calendar.delete_occurrence(item_id, actor="tool")
            series = self._calendar.get_event(occurrence.event_id)
            reader = _CalendarRead(self._calendar.projection(), self._jobs, self._now)
            return tool_success(
                {
                    "id": occurrence.id,
                    "title": occurrence.title,
                    "start": self._occurrence_fields(occurrence, series)["start"],
                    "status": "deleted; the rest of the series stays",
                    "next": await _CALENDAR_READS.run(reader._next_text, series),
                }
            )
        event = self._calendar.get_event(item_id)
        try:
            jobs, uncertain = await cron_change_result(
                self._calendar.delete_event(item_id, actor="tool")
            )
        except CronServiceError as error:
            # The event stays deleted; its jobs wait without it and no longer run.
            _LOGGER.warning("Cron jobs of deleted event %s were not deleted: %s", item_id, error)
            recovery = (
                error.recovery
                if isinstance(error, CronConversionRequiredError)
                else "Tell the user to check the automation storage."
            )
            return tool_failure(
                "cron_storage_error",
                f'Event {event.id} "{event.title}" was deleted. vBot could not finish checking '
                "or removing its bound cron jobs. Jobs bound to the deleted event no longer run. "
                f"{recovery}",
            )
        data: JsonObject = {
            "id": event.id,
            "title": event.title,
            "status": "deleted with all its occurrences" if event.recurring else "deleted",
            **cron_warning(uncertain),
        }
        if jobs:
            data["deleted_cron_jobs"] = ", ".join(f'{job.id} "{job.name}"' for job in jobs)
        return tool_success(data)

    # -- refusals -------------------------------------------------------------------------

    def _unsupported_refusal(self, arguments: JsonObject, cron_offered: bool) -> str:
        """Refuse attendees and reminders, which the calendar does not keep.

        Attendees can be recorded as a description line; reminders are cron jobs
        bound to the event. A corrected update carries the stored description the
        line joins; when that text is unknown or too long to show, the refusal
        names the next step instead of a call.
        """
        call = {
            key: value
            for key, value in arguments.items()
            if key not in (REMINDER_FIELD, ATTENDEES_FIELD)
        }
        texts: list[str] = []
        steps: list[str] = []
        event_call = None
        if ATTENDEES_FIELD in arguments:
            texts.append("the calendar cannot invite attendees.")
            line = "Attendees: " + ", ".join(arguments[ATTENDEES_FIELD])
            description = self._description_with(call, line)
            if description is None:
                steps.append(_attendee_step(call, line))
            else:
                texts.append("To record them, put them in description.")
                event_call = render_call(call, description=description)
        reminder = arguments.get(REMINDER_FIELD)
        if reminder is not None:
            texts.append("The requested instruction needs an event job.")
            if cron_offered:
                texts.append("cron runs an instruction before, at or after an event.")
            changes = call["action"] == "create" or any(name in call for name in CHANGE_FIELDS)
            if changes and not steps and event_call is None:
                event_call = render_call(call)
        if event_call is not None:
            steps.append(f"Send: {event_call}")
        if reminder is not None and cron_offered:
            item_id = call.get("id")
            parsed = parse_occurrence_id(item_id) if isinstance(item_id, str) else None
            if parsed is not None:
                steps.append(
                    "Use a one-time cron job for this occurrence; an event-bound job would "
                    "cover the whole series."
                )
                return REFUSAL_PREFIX + " ".join([*texts, *steps])
            offsets = reminder_offsets("event", reminder["minutes"])
            schedules = [f"start - {length_text(n)}" if n else "start" for n in offsets]
            for schedule in schedules or [reminder["schedule"]]:
                cron_call = render_cron_call(
                    {
                        "action": "create",
                        "event_id": item_id or "<event id from the result>",
                        "prompt": reminder["prompt"],
                        "schedule": schedule,
                    }
                )
                steps.append(f"{'Then send' if steps else 'Send'} to cron: {cron_call}")
        return REFUSAL_PREFIX + " ".join([*texts, *steps])

    def _description_with(self, call: JsonObject, line: str) -> str | None:
        """The description the call leaves, with ``line`` added; None when it cannot be shown.

        A description the call sends replaces the stored one, so the line joins
        it; otherwise the line joins the stored description of the event or
        occurrence the update names.
        """
        if call["action"] == "update" and not isinstance(call.get("id"), str):
            return None
        if "description" in call or call["action"] == "create":
            current = call.get("description")
        else:
            current = self._stored_entry(call["id"]).description
        text = f"{current}\n{line}" if current else line
        return text if len(text) <= LONG_TEXT else None

    # -- rendering ------------------------------------------------------------------------


def _attendee_step(call: JsonObject, line: str) -> str:
    """The way to record attendees when no corrected call can carry the description."""
    if call["action"] == "create" or "description" in call:
        return (
            f'To record them, send the call again without attendees and with the line "{line}" '
            "at the end of description."
        )
    item_id = call.get("id")
    if isinstance(item_id, str):
        listing = render_call({"action": "get", "id": item_id})
    else:
        listing = _listing(call)
    return (
        f'To record them, add the line "{line}" to the end of the event\'s description, after '
        f"its current text; {listing} shows the event with its description."
    )


def _listing(arguments: JsonObject) -> str:
    """The list call that shows the event a call names by its title, or all events."""
    title = arguments.get("title")
    return render_call({"action": "search", "query": title}) if title else '{"action":"search"}'


def _missing_id(action: str, arguments: JsonObject) -> str:
    return refusal(
        f'{action} needs the event "id"; {_listing(arguments)} shows events and their ids.',
        arguments,
        id=STAND_INS["id"],
        **({"title": OMIT} if action == "delete" else {}),
    )


def _not_found(item_id: Any, catalog: CalendarProjection) -> JsonObject:
    """Only a readable series can rule out an occurrence in a partial catalog."""
    parsed = parse_occurrence_id(item_id) if isinstance(item_id, str) else None
    if parsed and any(event.id == parsed[0] for event in catalog.list_events()):
        listing = render_call({"action": "get", "id": parsed[0]})
        detail = f'no occurrence has id "{item_id}"; {listing} shows the series.'
    elif catalog.catalog_incomplete:
        return tool_failure(
            "calendar_storage_error",
            f"{REFUSAL_PREFIX}some calendar entries could not be read, so vBot cannot verify "
            f'id "{item_id}". Ask the user to check calendar storage on the server, then '
            "retry this lookup.",
        )
    else:
        kind = "occurrence" if parsed else "event"
        detail = f'no {kind} has id "{item_id}"; {{"action":"search"}} shows events and their ids.'
    return tool_failure("event_not_found", REFUSAL_PREFIX + detail)


def _validation_message(arguments: JsonObject, error: CalendarValidationError) -> str:
    detail = str(error).rstrip(". ").replace("duration_minutes", "duration")
    field = WHEN_FIELD if detail.startswith("cannot parse when") else detail.split(" ", 1)[0]
    if field in STAND_INS and field in arguments:
        return refusal(f"{detail}.", arguments, **{field: STAND_INS[field]})
    return f"{REFUSAL_PREFIX}{detail}."


def _check_event_times(arguments: JsonObject) -> None:
    """Refuse a start or end that is neither a date nor a date-time, naming the value."""
    for name in ("start", "end"):
        value = arguments.get(name)
        if not isinstance(value, str):
            continue
        try:
            parse_schedule_datetime(value.strip())
        except ValueError:
            raise _not_a_time(arguments, name) from None


def _calendar_display_parts(raw_arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    # Persisted calls keep the Model's own spelling; label what the call meant.
    try:
        arguments = _normalize_calendar_arguments(raw_arguments)
    except ValueError:
        arguments = raw_arguments
    if not isinstance(arguments, dict):
        return ()
    action = arguments.get("action")
    if not isinstance(action, str) or action not in CALENDAR_ACTIONS:
        return ()
    parts = [ToolDisplayPart(action, truncate="never", tooltip="none")]
    for field_name in ("title", "id", "query", "time_min", WHEN_FIELD):
        value = arguments.get(field_name)
        if isinstance(value, str) and value.strip():
            kind = "identifier" if field_name == "id" else "text"
            truncate = "middle" if kind == "identifier" else "end"
            parts.append(ToolDisplayPart(value.strip(), kind=kind, truncate=truncate))
            break
    return tuple(parts)


__all__ = [
    "CALENDAR_ACTIONS",
    "CALENDAR_TOOL_DESCRIPTION",
    "CALENDAR_TOOL_NAME",
    "CALENDAR_TOOL_PARAMETERS",
    "register_calendar_tool",
]
