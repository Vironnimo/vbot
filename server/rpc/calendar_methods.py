"""Calendar RPC handlers."""

from __future__ import annotations

from typing import Any

from core.automation import CronProjection
from core.automation.cron import (
    CronConversionRequiredError,
    CronDelivery,
    CronStorageError,
    cron_change_result,
)
from core.automation.reminders import convert_to_reminder, create_with_reminders, reminder_offsets
from core.calendar import CalendarProjection, CalendarService, parse_occurrence_id
from core.utils.workers import BoundedWorkerPool
from server.rpc._session_execution import is_ssh_operator
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.automation_methods import _cron_job_response, _cron_warning, _mutation_actor
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_DOMAIN, RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import (
    _reject_unsupported,
    _required_agent_address,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_CALENDAR_READS = BoundedWorkerPool(name="calendar-rpc", max_workers=2)

# Texts a call may clear with null or "".
_TEXT_FIELDS = ("description", "location", "rrule")


def _job_storage_error(error: CronStorageError, *, deleted_id: str | None = None) -> RpcError:
    recovery = (
        error.recovery
        if isinstance(error, CronConversionRequiredError)
        else "Check Automation storage on the server."
    )
    if deleted_id is not None:
        return RpcError(
            RPC_ERROR_DOMAIN,
            f"Event {deleted_id} was deleted. Its jobs could not be checked or removed. "
            f"They can no longer run. {recovery}",
            data={"deleted": True, "id": deleted_id},
        )
    return RpcError(
        RPC_ERROR_DOMAIN,
        f"Nothing was changed. vBot could not check or save the jobs for this event. {recovery}",
    )


def _calendar_service(state: Any) -> CalendarService:
    service: CalendarService = state.runtime.calendar_service
    return service


async def _calendar_window(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("calendar.window"), "calendar.window")
    service = _calendar_service(state)
    window_start_value = _required_string(params, "from")
    window_end_value = _required_string(params, "to")
    try:
        await service.load(allow_degraded=True)
        cron = state.runtime.cron_service
        await cron.load_projection()
        calendar_snapshot = service.projection()
        cron_snapshot = cron.projection()
        return await _CALENDAR_READS.run(
            _window_response,
            calendar_snapshot,
            cron_snapshot,
            window_start_value,
            window_end_value,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _window_response(
    calendar: CalendarProjection, cron: CronProjection, start: str, end: str
) -> JsonObject:
    window_start, window_end, excluded = calendar.parse_preview_window(start, end)
    cron_preview = cron.project_occurrences(window_start, window_end, excluded_times=excluded)
    occurrences, calendar_incomplete = calendar.preview_occurrences(
        window_start, window_end, excluded_times=excluded
    )
    return {
        "occurrences": [_occurrence_payload(item) for item in occurrences],
        "calendar_incomplete": calendar_incomplete,
        **(
            {"calendar_incomplete_reason": "storage" if calendar.catalog_incomplete else "limit"}
            if calendar_incomplete
            else {}
        ),
        "events": [_event_payload(event) for event in calendar.list_events()],
        "cron": [_cron_occurrence_payload(item) for item in cron_preview.occurrences],
        "cron_incomplete": cron_preview.incomplete,
        **(
            {"cron_incomplete_reason": cron_preview.incomplete_reason}
            if cron_preview.incomplete_reason is not None
            else {}
        ),
        "system_timezone": calendar.system_timezone_name(),
    }


async def _calendar_create(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("calendar.create"), "calendar.create")
    service = _calendar_service(state)
    fields = _event_fields(params)
    _required_string(params, "title")
    _required_string(params, "start")
    kind = _required_string(params, "kind") if "kind" in params else "event"
    try:
        minutes = reminder_offsets(kind, params.get("reminder_minutes", []))
        uncertain = False
        if minutes:
            agent_id, project_id = _required_agent_address(params, "target")
            async with _agent_reference_lock(state):
                (event, _), uncertain = await cron_change_result(
                    create_with_reminders(
                        service,
                        state.runtime.cron_service,
                        {**fields, "kind": kind},
                        minutes,
                        actor=_mutation_actor(),
                        job_fields={
                            "agent_id": agent_id,
                            "project_id": project_id,
                            "delivery": CronDelivery(kind="app"),
                            "allowed_ssh_directory": "operator" if is_ssh_operator() else None,
                        },
                    )
                )
        else:
            if "target" in params:
                raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.target requires a reminder")
            event = await service.create_event_async(**fields, actor="rpc")
    except CronStorageError as exc:
        raise _job_storage_error(exc) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"event": _event_payload(event), **_cron_warning(uncertain)}


async def _calendar_update(state: Any, params: JsonObject) -> JsonObject:
    """Change a whole event, or with an occurrence id one occurrence of a repeating event."""
    _reject_unsupported(params, rpc_request_fields("calendar.update"), "calendar.update")
    service = _calendar_service(state)
    item_id = _required_string(params, "id")
    fields = _event_fields(params)
    occurrence = parse_occurrence_id(item_id) is not None
    if occurrence and "timezone" in fields:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.timezone changes the series; send its event id instead of an occurrence id",
        )
    if occurrence and "rrule" in fields:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.rrule changes a whole event; send the event id, not an occurrence id",
        )
    try:
        # A moved event can let a Cron job that no longer fires run again; its target
        # check and the change must not interleave with a reference removal.
        async with _agent_reference_lock(state):
            if occurrence:
                changed = await service.update_occurrence(item_id, actor="rpc", **fields)
                result: JsonObject = {
                    "occurrence": _occurrence_payload(changed),
                    "event": _event_payload(service.get_event(changed.event_id)),
                }
            else:
                event = await service.update_event(item_id, actor="rpc", **fields)
                result = {"event": _event_payload(event)}
    except CronStorageError as exc:
        raise _job_storage_error(exc) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return result


async def _calendar_delete(state: Any, params: JsonObject) -> JsonObject:
    """Delete a whole event with its Cron jobs, or with an occurrence id one occurrence."""
    _reject_unsupported(params, rpc_request_fields("calendar.delete"), "calendar.delete")
    service = _calendar_service(state)
    item_id = _required_string(params, "id")
    occurrence = parse_occurrence_id(item_id) is not None
    try:
        if occurrence:
            # Without the occurrence, an earlier one's Cron job may catch up again.
            async with _agent_reference_lock(state):
                removed = await service.delete_occurrence(item_id, actor="rpc")
            result: JsonObject = {
                "id": item_id,
                "deleted": True,
                "event": _event_payload(service.get_event(removed.event_id)),
            }
        else:
            async with _agent_reference_lock(state):
                jobs, uncertain = await cron_change_result(
                    service.delete_event(item_id, actor="rpc")
                )
            result = {
                "id": item_id,
                "deleted": True,
                "cron_jobs": [{"id": job.id, "name": job.name} for job in jobs],
                **_cron_warning(uncertain),
            }
    except CronStorageError as exc:
        raise _job_storage_error(exc, deleted_id=None if occurrence else item_id) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return result


def _event_fields(params: JsonObject) -> JsonObject:
    """The event fields of a call; null or "" clears a text field."""
    fields: JsonObject = {}
    for key in ("title", "start", "end", "timezone"):
        if key in params:
            fields[key] = _required_string(params, key)
    for key in _TEXT_FIELDS:
        if key in params:
            value = params[key]
            if value is not None and not isinstance(value, str):
                raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{key} must be a string or null")
            fields[key] = value or None
    return fields


def _event_payload(event: Any) -> JsonObject:
    payload: JsonObject = event.to_dict()
    payload.pop("endpoints", None)
    payload["overrides"] = {key: dict(value) for key, value in event.overrides.items()}
    if event.start_utc is not None:
        payload.update(start_utc=event.start_utc, end_utc=event.end_utc)
    payload["kind"] = event.kind
    payload["all_day"] = event.all_day
    payload["recurring"] = event.recurring
    return payload


def _occurrence_payload(occurrence: Any) -> JsonObject:
    return {
        "id": occurrence.id,
        "event_id": occurrence.event_id,
        "kind": occurrence.kind,
        "title": occurrence.title,
        "description": occurrence.description,
        "location": occurrence.location,
        "all_day": occurrence.all_day,
        "recurring": occurrence.recurring,
        "start": occurrence.start,
        "end": occurrence.end,
        "start_utc": occurrence.start_utc.isoformat(),
        "end_utc": occurrence.end_utc.isoformat(),
        "original_start": occurrence.original_start,
        "overridden": occurrence.overridden,
        "timezone": occurrence.timezone,
    }


def _cron_occurrence_payload(occurrence: Any) -> JsonObject:
    return {
        "job_id": occurrence.job_id,
        "name": occurrence.name,
        "fire_at": occurrence.fire_at_utc.isoformat(),
        "schedule_type": occurrence.schedule_type,
        "event_id": occurrence.event_id,
        "occurrence_id": occurrence.occurrence_id,
    }


async def _convert_to_reminder(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        rpc_request_fields("automation.convert_to_reminder"),
        "automation.convert_to_reminder",
    )
    job_id = _required_string(params, "id")
    expected_revision = (
        _required_string(params, "expected_reminder_revision")
        if "expected_reminder_revision" in params
        else None
    )
    service = _calendar_service(state)
    cron = state.runtime.cron_service
    try:
        async with _agent_reference_lock(state):
            await service.load()
            (event, job), uncertain = await cron_change_result(
                convert_to_reminder(
                    service,
                    cron,
                    job_id,
                    actor=_mutation_actor(),
                    operator=is_ssh_operator(),
                    expected_revision=expected_revision,
                )
            )
    except CronStorageError as exc:
        raise _job_storage_error(exc) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {
        "event": _event_payload(event),
        "job": _cron_job_response(cron, job),
        **_cron_warning(uncertain),
    }


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return calendar RPC handlers."""

    return {
        "automation.convert_to_reminder": _convert_to_reminder,
        "calendar.window": _calendar_window,
        "calendar.create": _calendar_create,
        "calendar.update": _calendar_update,
        "calendar.delete": _calendar_delete,
    }
