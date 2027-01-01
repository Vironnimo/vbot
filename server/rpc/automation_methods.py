"""Automation RPC handlers."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, time, timedelta, tzinfo
from typing import Any

from core.agents import AgentNotFoundError
from core.automation import CronProjection
from core.automation.cron import (
    CronDelivery,
    CronEmailTrigger,
    CronJobValidationError,
    CronService,
    CronWatch,
    cron_change_result,
    cron_run_overrides,
    job_permission_rules,
)
from core.automation.reminders import convertible_reminder, reminder_revision
from core.projects import format_agent_address
from core.sessions import AGENT_DEFAULT_PROJECT
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import BoundedWorkerPool
from server.access import ACCESS_DENIED, current_principal
from server.extension_services import is_extension_service_call
from server.rpc._session_execution import is_ssh_operator
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import (
    _optional_bool,
    _optional_positive_integer,
    _optional_string,
    _optional_working_project,
    _reject_unsupported,
    _required_agent_address,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
CRON_SCHEDULE_TYPES = frozenset(
    ("cron", "interval", "once", "event", "webhook", "email", "task", "startup")
)
CRON_JOB_STATUSES = frozenset(("active", "paused"))
_OPERATOR_TRIGGERS = {"task", "startup"}
# The Overview shows the last and next day as a timeline and a week of counts and fires.
_OVERVIEW_DAY = timedelta(days=1)
_OVERVIEW_WEEK = timedelta(days=7)
# The timeline shows each job's first fire per slot; the week counts fires
# per local day up to a cap, beyond which the count is a lower bound.
_OVERVIEW_FIRES_PER_DAY = 500
_OVERVIEW_READS = BoundedWorkerPool(name="automation-overview", max_workers=1)


def _cron_warning(uncertain: bool) -> dict[str, str]:
    if not uncertain:
        return {}
    return {
        "durability_warning": (
            "The change took effect, but a crash or power loss could undo it. "
            "Do not repeat the change. Check server storage."
        )
    }


def _mutation_actor() -> str:
    # CronService grants operator approval only to changes attributed to "rpc".
    if is_extension_service_call():
        return "extension"
    principal = current_principal()
    if principal is None:
        return "internal_rpc"
    return "agent_cli" if principal.agent_cli else "rpc"


def _require_trigger_authority(schedule_type: str) -> None:
    if schedule_type in _OPERATOR_TRIGGERS and not is_ssh_operator():
        raise RpcError(
            ACCESS_DENIED, "Only the user can configure a program or startup automation."
        )


def _check_existing_job(service: Any, job_id: str) -> None:
    if not is_ssh_operator():
        _require_trigger_authority(service.get_job(job_id).schedule_type)


async def _check_target_identity(
    state: Any, params: JsonObject, agent_id: str | None, project_id: str | None
) -> None:
    """The reference lock keeps this check and the catalog write together."""
    if "expected_incarnation" not in params:
        return
    if agent_id is None or project_id is not None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "expected_incarnation requires an Identity Agent")
    expected = _required_string(params, "expected_incarnation")
    agent = await state.runtime.chat_sessions.run_async(state.runtime.agents.find, agent_id)
    if agent is None or agent.incarnation != expected:
        raise AgentNotFoundError(f"The original Agent at {agent_id} no longer exists")


async def _cron_create(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.create"), "automation.create")

    # The target rides the outside ``agent@project`` address form, parsed once at
    # the edge into a bare ``agent_id`` plus the optional ``project_id`` stored on
    # the job — never an ``@`` string kept in ``agent_id``.
    agent_id, project_id = _required_agent_address(params, "agent_id")
    name = _optional_string(params, "name")
    schedule_type = _required_string(params, "schedule_type")
    _require_trigger_authority(schedule_type)
    if schedule_type == "task" and "prompt" in params:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "The program supplies the prompt.")
    prompt = "" if schedule_type == "task" else _required_string(params, "prompt")
    if schedule_type not in CRON_SCHEDULE_TYPES:
        options = ", ".join(sorted(CRON_SCHEDULE_TYPES))
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.schedule_type must be one of: {options}",
        )

    cron_expression = _optional_string(params, "cron_expression")
    interval_seconds = _optional_positive_integer(params, "interval_seconds")
    run_at = _optional_string(params, "run_at")
    repeat = _optional_positive_integer(params, "repeat")
    session_id = _optional_string(params, "session_id")
    # Omitted, a job delivers nowhere; the WebUI form chooses app for new jobs.
    delivery = _optional_delivery(params)
    watch = _optional_watch(params)
    email = _optional_email(params)
    event_fields: JsonObject = {}

    if schedule_type == "event":
        event_id = _optional_string(params, "event_id")
        if event_id is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.event_id is required when params.schedule_type is 'event'",
            )
        event_fields = {
            "event_id": event_id,
            **_event_time_fields(_optional_string(params, "event_time") or "start"),
        }
        cron_expression = None
        interval_seconds = None
        run_at = None
    elif schedule_type == "cron":
        if cron_expression is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.cron_expression is required when params.schedule_type is 'cron'",
            )
        run_at = None
        interval_seconds = None
    elif schedule_type == "interval":
        if interval_seconds is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.interval_seconds is required when params.schedule_type is 'interval'",
            )
        cron_expression = None
        run_at = None
    elif schedule_type in {"webhook", "email", "task", "startup"}:
        # Requests to the job's URL, or mails to its email Channel, start its Runs;
        # it keeps no time.
        if schedule_type == "email" and email is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.email is required when params.schedule_type is 'email'",
            )
        cron_expression = None
        interval_seconds = None
        run_at = None
    else:
        if run_at is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.run_at is required when params.schedule_type is 'once'",
            )
        if "repeat" in params and repeat is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.repeat cannot be null when params.schedule_type is 'once'",
            )
        cron_expression = None
        interval_seconds = None

    try:
        async with _agent_reference_lock(state):
            await _check_target_identity(state, params, agent_id, project_id)
            job, uncertain = await cron_change_result(
                state.runtime.cron_service.create_job(
                    agent_id=agent_id,
                    name=name,
                    prompt=prompt,
                    schedule_type=schedule_type,
                    cron_expression=cron_expression,
                    interval_seconds=interval_seconds,
                    run_at=run_at,
                    remaining_runs=repeat,
                    session_id=session_id,
                    project_id=project_id,
                    delivery=delivery,
                    notification_policy=params.get("notification_policy", "all"),
                    watch=watch,
                    email=email,
                    actor=_mutation_actor(),
                    allowed_ssh_directory="operator" if is_ssh_operator() else None,
                    **_execution_fields(params, creating=True),
                    **_job_permissions(params),
                    **event_fields,
                )
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {**_cron_job_response(state.runtime.cron_service, job), **_cron_warning(uncertain)}


async def _cron_list(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.list"), "automation.list")

    cron_service = state.runtime.cron_service
    try:
        await cron_service.load_projection()
        jobs = cron_service.list_jobs()
        incomplete = cron_service.catalog_incomplete
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {
        "jobs": [_cron_job_response(cron_service, job) for job in jobs],
        "system_timezone": cron_service.system_timezone_name(),
        **({"catalog_incomplete": True} if incomplete else {}),
    }


async def _cron_activity(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.activity"), "automation.activity")
    try:
        sessions = state.runtime.chat_sessions
        from server.rpc.event_bridge import session_activity_service

        work = session_activity_service(state)
        busy = [address for address, _ in work.snapshot()] if work is not None else []
        activity = await sessions.run_async(sessions.notifications.schedule_activity, busy)
        jobs = {
            job.id: job.notification_activity(activity.get(job.id, {}))
            for job in state.runtime.cron_service.list_jobs()
        }
        return {
            "jobs": jobs,
            "notification_count": sum(job["notification_count"] for job in jobs.values()),
        }
    except Exception as error:
        raise _map_expected_error(error) from error


async def _cron_recent_runs(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("automation.recent_runs"), "automation.recent_runs"
    )
    before = _optional_positive_integer(params, "before")
    limit = _optional_positive_integer(params, "limit") or 20
    if limit > 50:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "limit must be at most 50")
    failed_only = _optional_bool(params, "failed_only", default=False)
    try:
        jobs = state.runtime.cron_service.list_jobs()
        sessions = state.runtime.chat_sessions
        result: JsonObject = await sessions.run_async(
            sessions.notifications.recent_schedule_runs,
            [job.id for job in jobs],
            before=before,
            limit=limit,
            failed_only=failed_only,
        )
        return result
    except Exception as error:
        raise _map_expected_error(error) from error


async def _cron_overview(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.overview"), "automation.overview")
    try:
        cron = state.runtime.cron_service
        await state.runtime.calendar_service.load(allow_degraded=True)
        await cron.load_projection()
        projection = cron.projection()
        now = projection.now
        jobs = cron.list_jobs()
        upcoming = await _OVERVIEW_READS.run(_overview_fires, projection)
        sessions = state.runtime.chat_sessions
        history: JsonObject = await sessions.run_async(
            sessions.notifications.schedule_overview,
            [job.id for job in jobs],
            day_since=now - _OVERVIEW_DAY,
            week_since=now - _OVERVIEW_WEEK,
            now=now,
        )
    except Exception as error:
        raise _map_expected_error(error) from error
    return {
        "now": format_canonical_timestamp(now),
        "summary": history["summary"],
        "timeline": {
            "since": format_canonical_timestamp(now - _OVERVIEW_DAY),
            "until": format_canonical_timestamp(now + _OVERVIEW_DAY),
            "runs": history["runs"],
            "runs_truncated": history["next_before"] is not None,
            "next_before": history["next_before"],
            "fires": upcoming["fires"],
        },
        "upcoming": upcoming["upcoming"],
    }


def _overview_fires(projection: CronProjection) -> JsonObject:
    """Project the fires of the next day by hour slot and of the next week by local day.

    A slot keeps each job's first fire, ``more`` when it fires again in that
    slot; a day keeps each job's first fire and count, ``capped`` when the
    count reached the projection cap and is a lower bound.
    """
    now = projection.now
    fires: list[JsonObject] = []
    for slot_start, slot_end in _local_hours(now, now + _OVERVIEW_DAY, projection.timezone):
        slot: dict[str, JsonObject] = {}
        preview = projection.project_occurrences(slot_start, slot_end, max_per_job=2)
        for occurrence in preview.occurrences:
            if occurrence.job_id in slot:
                slot[occurrence.job_id]["more"] = True
                continue
            slot[occurrence.job_id] = {
                "job_id": occurrence.job_id,
                "fire_at": format_canonical_timestamp(occurrence.fire_at_utc),
                "more": False,
            }
        fires.extend(slot.values())
    days: list[JsonObject] = []
    incomplete = False
    for day_start, day_end in _local_days(now, now + _OVERVIEW_WEEK, projection):
        preview = projection.project_occurrences(
            day_start, day_end, max_per_job=_OVERVIEW_FIRES_PER_DAY
        )
        incomplete = incomplete or preview.incomplete
        date = day_start.astimezone(projection.timezone).date().isoformat()
        per_job: dict[str, JsonObject] = {}
        for occurrence in preview.occurrences:
            day = per_job.setdefault(
                occurrence.job_id,
                {
                    "date": date,
                    "job_id": occurrence.job_id,
                    "first_fire_at": format_canonical_timestamp(occurrence.fire_at_utc),
                    "count": 0,
                },
            )
            day["count"] += 1
        for day in per_job.values():
            day["capped"] = day["count"] >= _OVERVIEW_FIRES_PER_DAY
        days.extend(per_job.values())
    return {
        "fires": fires,
        "upcoming": {
            "until": format_canonical_timestamp(now + _OVERVIEW_WEEK),
            "days": days,
            "incomplete": incomplete,
        },
    }


def _local_hours(
    start: datetime, end: datetime, zone: tzinfo
) -> Iterator[tuple[datetime, datetime]]:
    """Split a UTC window at local hour boundaries, including clock changes."""
    minute = timedelta(minutes=1)
    tick = start.replace(second=0, microsecond=0) + minute
    offset = start.astimezone(zone).utcoffset()
    # A clock change can begin a partial or repeated hour, even away from :00.
    while tick < end:
        local = tick.astimezone(zone)
        if local.minute == 0 or local.utcoffset() != offset:
            yield start, tick
            start = tick
            offset = local.utcoffset()
        tick += minute
    yield start, end


def _local_days(
    start: datetime, end: datetime, projection: CronProjection
) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end)`` at local midnights of the projection's timezone."""
    windows: list[tuple[datetime, datetime]] = []
    while start < end:
        local = start.astimezone(projection.timezone)
        midnight = datetime.combine(
            local.date() + timedelta(days=1), time(), tzinfo=projection.timezone
        )
        stop = min(end, midnight)
        windows.append((start, stop))
        start = stop
    return windows


async def _cron_runs(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.runs"), "automation.runs")
    job_id = _required_string(params, "id")
    before = _optional_positive_integer(params, "before")
    limit = _optional_positive_integer(params, "limit") or 5
    if limit > 50:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "limit must be at most 50")
    try:
        state.runtime.cron_service.get_job(job_id)
        sessions = state.runtime.chat_sessions
        result: JsonObject = await sessions.run_async(
            sessions.notifications.schedule_runs, job_id, before=before, limit=limit
        )
        from core.sessions import SessionAddress
        from server.rpc.event_bridge import session_activity_service

        work = session_activity_service(state)
        if work is not None:
            for row in result["runs"]:
                address = SessionAddress(
                    row["project_id"] or None, row["agent_id"], row["session_id"]
                )
                row["unread"] = row["unread"] and work.state(address).state == "idle"
        return result
    except Exception as error:
        raise _map_expected_error(error) from error


async def _cron_mark_read(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.mark_read"), "automation.mark_read")
    job_id = _required_string(params, "id")
    through = _optional_positive_integer(params, "through")
    alert_at = _optional_string(params, "alert_at")
    if through is None and alert_at is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "through or alert_at is required")
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            state.runtime.cron_service.get_job(job_id)
            sessions = state.runtime.chat_sessions
            count = (
                await sessions.run_async(sessions.notifications.mark_schedule_read, job_id, through)
                if through is not None
                else 0
            )
            result: JsonObject = {"marked_read": count}
            if alert_at is not None:
                job, uncertain = await cron_change_result(
                    state.runtime.cron_service.acknowledge_alert(
                        job_id, actor=_mutation_actor(), expected_at=alert_at
                    )
                )
                result["unread_alert_at"] = job.unread_alert.at if job.unread_alert else None
                result.update(_cron_warning(uncertain))
            return result
    except Exception as error:
        raise _map_expected_error(error) from error


async def _cron_update(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.update"), "automation.update")

    job_id = _required_string(params, "id")
    updates: JsonObject = {}
    updates.update(_execution_fields(params, creating=False))
    updates.update(_job_permissions(params))

    if "agent_id" in params:
        # Re-targeting also re-parses the address form, so changing the project of
        # a cron target is a single ``agent@project`` update, not two fields.
        target_agent_id, target_project_id = _required_agent_address(params, "agent_id")
        updates["agent_id"] = target_agent_id
        updates["project_id"] = target_project_id
    if "name" in params:
        updates["name"] = _required_string(params, "name")
    if "prompt" in params:
        updates["prompt"] = _required_string(params, "prompt")
    if "schedule_type" in params:
        schedule_type = _required_string(params, "schedule_type")
        if schedule_type not in CRON_SCHEDULE_TYPES:
            options = ", ".join(sorted(CRON_SCHEDULE_TYPES))
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"params.schedule_type must be one of: {options}",
            )
        _require_trigger_authority(schedule_type)
        updates["schedule_type"] = schedule_type
    if "cron_expression" in params:
        updates["cron_expression"] = _required_string(params, "cron_expression")
    if "interval_seconds" in params:
        interval_seconds = _optional_positive_integer(params, "interval_seconds")
        if interval_seconds is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.interval_seconds must be a positive integer",
            )
        updates["interval_seconds"] = interval_seconds
    if "run_at" in params:
        updates["run_at"] = _required_string(params, "run_at")
    if "event_id" in params:
        updates["event_id"] = _required_string(params, "event_id")
    if "event_time" in params:
        updates.update(_event_time_fields(_required_string(params, "event_time")))
    if "repeat" in params:
        repeat = _optional_positive_integer(params, "repeat")
        if updates.get("schedule_type") == "once" and repeat is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.repeat cannot be null when params.schedule_type is 'once'",
            )
        updates["remaining_runs"] = repeat
    if "session_id" in params:
        updates["session_id"] = _optional_string(params, "session_id")
    if "notification_policy" in params:
        updates["notification_policy"] = _required_string(params, "notification_policy")
    if "delivery" in params:
        updates["delivery"] = _optional_delivery(params)
    if "watch" in params:
        updates["watch"] = _optional_watch(params)
    if "email" in params:
        updates["email"] = _optional_email(params)
    if "trigger_base" in params:
        base = params["trigger_base"]
        if not isinstance(base, dict) or not base:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "trigger_base must be a nonempty object")
        _reject_unsupported(base, {"watch", "email"} & updates.keys(), "trigger_base")
        updates["expected_triggers"] = {
            field: _optional_watch(base) if field == "watch" else _optional_email(base)
            for field in base
        }
    if "status" in params:
        status = _required_string(params, "status")
        if status not in CRON_JOB_STATUSES:
            options = ", ".join(sorted(CRON_JOB_STATUSES))
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"params.status must be one of: {options}",
            )
        updates["status"] = status
    try:
        # Any update may select another Agent, Project or Session.
        async with _agent_reference_lock(state):
            await _check_target_identity(
                state, params, updates.get("agent_id"), updates.get("project_id")
            )
            _check_existing_job(state.runtime.cron_service, job_id)
            job, uncertain = await cron_change_result(
                state.runtime.cron_service.update_job(
                    job_id,
                    actor=_mutation_actor(),
                    allowed_ssh_directory="operator" if is_ssh_operator() else None,
                    **updates,
                )
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {**_cron_job_response(state.runtime.cron_service, job), **_cron_warning(uncertain)}


async def _cron_webhook_secret(state: Any, params: JsonObject) -> JsonObject:
    """The secret a webhook job's requests prove, with the job's ``webhook``."""
    _reject_unsupported(params, {"id"}, "automation.secret")

    job_id = _required_string(params, "id")
    cron_service = state.runtime.cron_service
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            secret = await cron_service.webhook_secret(job_id)
            job = cron_service.get_job(job_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"secret": secret, "webhook": _webhook_response(cron_service, job)}


async def _cron_rotate_webhook_secret(state: Any, params: JsonObject) -> JsonObject:
    """Replace a webhook job's secret; the old one stops working at once."""
    _reject_unsupported(params, {"id"}, "automation.rotate_secret")

    job_id = _required_string(params, "id")
    cron_service = state.runtime.cron_service
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            secret = await cron_service.rotate_webhook_secret(job_id, actor=_mutation_actor())
            job = cron_service.get_job(job_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"secret": secret, "webhook": _webhook_response(cron_service, job)}


async def _cron_delete(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.delete"), "automation.delete")

    job_id = _required_string(params, "id")
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            _, uncertain = await cron_change_result(
                state.runtime.cron_service.delete_job(job_id, actor=_mutation_actor())
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"ok": True, **_cron_warning(uncertain)}


async def _cron_enable(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.enable"), "automation.enable")

    job_id = _required_string(params, "id")
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            job, uncertain = await cron_change_result(
                state.runtime.cron_service.enable_job(
                    job_id,
                    actor=_mutation_actor(),
                    allowed_ssh_directory="operator" if is_ssh_operator() else None,
                )
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {**_cron_job_response(state.runtime.cron_service, job), **_cron_warning(uncertain)}


async def _cron_retry_delivery(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("automation.retry_delivery"), "automation.retry_delivery"
    )
    job_id = _required_string(params, "id")
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            service = state.runtime.cron_service
            delivery = _optional_delivery(params) if "delivery" in params else None
            if "delivery" in params and (delivery is None or delivery.kind != "chat"):
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST, "Select a chat destination for the blocked messages"
                )
            rebound, uncertain = await cron_change_result(
                service.retry_delivery(job_id, **({"delivery": delivery} if delivery else {}))
            )
            response = _cron_job_response(service, service.get_job(job_id))
            response.update(_cron_warning(uncertain))
            if delivery is not None:
                response["rebound_notifications"] = rebound
            return response
    except Exception as error:
        raise _map_expected_error(error) from error


async def _cron_acknowledge_alert(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("automation.acknowledge_alert"), "automation.acknowledge_alert"
    )
    job_id = _required_string(params, "id")
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            job, uncertain = await cron_change_result(
                state.runtime.cron_service.acknowledge_alert(job_id, actor=_mutation_actor())
            )
    except Exception as error:
        raise _map_expected_error(error) from error
    return {**_cron_job_response(state.runtime.cron_service, job), **_cron_warning(uncertain)}


async def _cron_disable(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("automation.disable"), "automation.disable")

    job_id = _required_string(params, "id")
    try:
        async with _agent_reference_lock(state):
            _check_existing_job(state.runtime.cron_service, job_id)
            job, uncertain = await cron_change_result(
                state.runtime.cron_service.disable_job(job_id, actor=_mutation_actor())
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {**_cron_job_response(state.runtime.cron_service, job), **_cron_warning(uncertain)}


_DELIVERY_FIELDS = frozenset(("kind", "channel_id", "platform", "platform_target", "thread_id"))


def _optional_delivery(params: JsonObject) -> CronDelivery | None:
    """``params.delivery`` as a job keeps it: null and kind none deliver nowhere."""
    value = params.get("delivery")
    if value is None:
        return None
    if isinstance(value, dict):
        _reject_unsupported(value, set(_DELIVERY_FIELDS), "params.delivery")
    try:
        return CronDelivery.from_dict(value).stored()
    except CronJobValidationError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{error}") from error


def _optional_watch(params: JsonObject) -> CronWatch | None:
    """``params.watch`` as a job keeps it: ``{"command": ...}`` or ``{"url": ...}``; null: none.

    ``"always": true`` starts a Run at every due time instead of only on a change.
    """
    value = params.get("watch")
    if value is None:
        return None
    if isinstance(value, dict):
        _reject_unsupported(value, {"command", "url", "always"}, "params.watch")
    try:
        return CronWatch.from_dict(value)
    except CronJobValidationError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{error}") from error


def _optional_email(params: JsonObject) -> CronEmailTrigger | None:
    """``params.email`` as a job keeps it: ``{"channel_id", "senders"?, "subject"?}``; null: none.

    ``senders`` lists addresses or ``@domain`` suffixes; ``subject`` is text the
    subject contains. Omitted filters match every mail.
    """
    value = params.get("email")
    if value is None:
        return None
    if isinstance(value, dict):
        _reject_unsupported(value, {"channel_id", "senders", "subject"}, "params.email")
    try:
        return CronEmailTrigger.from_dict(value)
    except CronJobValidationError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{error}") from error


def _event_time_fields(event_time: str) -> JsonObject:
    """The job fields of an event time such as ``start - 30m``."""
    try:
        edge, offset = CronService.parse_event_time(event_time)
    except CronJobValidationError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.event_time: {error}") from error
    return {"event_edge": edge, "event_offset_minutes": offset}


def _cron_job_response(cron_service: Any, job: Any) -> JsonObject:
    event = cron_service.bound_event(job) if job.schedule_type == "event" else None
    next_fire = cron_service.next_fire_at(job)
    reminder = convertible_reminder(cron_service, job, next_fire)
    return {
        "id": job.id,
        "agent_id": job.agent_id,
        "project_id": job.project_id,
        # The address form keeps "builder" unambiguous across projects in
        # listings: a bare target shows ``builder``, a project target ``builder@project``.
        "target": format_agent_address(job.agent_id, job.project_id),
        "name": job.name,
        "prompt": job.prompt,
        "schedule_type": job.schedule_type,
        "schedule": cron_service.format_schedule(job),
        "cron_expression": job.cron_expression,
        "interval_seconds": job.interval_seconds,
        "interval_anchor_at": job.interval_anchor_at,
        "run_at": job.run_at,
        "event_id": job.event_id,
        "event_edge": job.event_edge,
        "event_offset_minutes": job.event_offset_minutes,
        # None for another schedule, or while the event is gone or unreadable.
        "event_title": None if event is None else event.title,
        "remaining_runs": job.remaining_runs,
        "session_id": job.session_id,
        "session_rule": job.session_rule,
        "startup_mode": job.startup_mode,
        **(
            {"working_project_id": job.working_project_id}
            if job.working_project_id is not AGENT_DEFAULT_PROJECT
            else {}
        ),
        "run_overrides": None if job.run_overrides is None else job.run_overrides.as_dict(),
        # The user's Permission Rules for the job's Runs; null keeps the Agent's.
        "permission_rules": job.permission_rules,
        "notification_policy": job.notification_policy,
        "delivery": (job.delivery or CronDelivery(kind="none")).to_dict(),
        "status": job.status,
        "last_fired_at": job.last_fired_at,
        "last_attempt_at": job.last_attempt_at,
        "last_completed_at": job.last_completed_at,
        "last_run_id": job.last_run_id,
        "last_outcome": job.last_outcome,
        # Whether the latest Run succeeded with a [SILENT] answer and delivered nothing.
        "last_run_silent": job.last_run_silent,
        # The latest answer that was not [SILENT]: text (at most 2,000 characters), at, run_id.
        "last_result": None if job.last_result is None else job.last_result.to_dict(),
        # Waiting and uncertain chat messages; ``dropped`` counts older ones dropped unsent,
        # which the next sent message names.
        "delivery_progress": {**job.delivery_progress(), "dropped": job.dropped_notifications},
        # The latest alert no Run reports, {message, at, kind} until acknowledged; null for none.
        "unread_alert": None if job.unread_alert is None else job.unread_alert.to_dict(),
        "last_error": job.reported_error,
        # What the job checks before each run, {"command": ...} or {"url": ...}; null for none.
        "watch": None if job.watch is None else job.watch.to_dict(),
        # The latest check, the latest change whose Run succeeded, and why the latest check failed.
        "last_checked_at": job.last_checked_at,
        "last_changed_at": job.last_changed_at,
        "last_check_error": job.last_check_error,
        "consecutive_failures": job.consecutive_failures,
        "next_fire_at": next_fire,
        "can_convert_to_reminder": reminder is not None,
        **(
            {"reminder_revision": reminder_revision(job.id, reminder)}
            if reminder is not None
            else {}
        ),
        **(
            {"reminder_fixed_timezone": reminder["timezone"]}
            if reminder is not None and "rrule" in reminder
            else {}
        ),
        "created_at": job.created_at,
        # A webhook job's URL and requests; null for another schedule.
        "webhook": _webhook_response(cron_service, job),
        # An email job's Channel, filters and mails; null for another schedule.
        "email": _email_response(cron_service, job),
    }


def _execution_fields(params: JsonObject, *, creating: bool) -> JsonObject:
    """Parse execution choices; updates retain a leaf patch for owner-side merging."""
    fields: JsonObject = {}
    for key in ("session_rule", "startup_mode"):
        if key in params:
            fields[key] = _required_string(params, key)
    if "working_project_id" in params:
        fields["working_project_id"] = _optional_working_project(params, None)
    if "run_overrides" in params:
        raw = params["run_overrides"]
        try:
            parsed = cron_run_overrides(raw, strict=True)
        except CronJobValidationError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
        fields["run_overrides"] = parsed if creating else raw
    return fields


def _job_permissions(params: JsonObject) -> JsonObject:
    """Parse the job's own Permission Rules, which only the user sets."""
    if "permission_rules" not in params:
        return {}
    principal = current_principal()
    if principal is None or principal.agent_cli or is_extension_service_call():
        raise RpcError(ACCESS_DENIED, "Only the user can set a job's permission rules.")
    try:
        return {"permission_rules": job_permission_rules(params["permission_rules"])}
    except CronJobValidationError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


def _webhook_response(cron_service: Any, job: Any) -> JsonObject | None:
    """``url`` is null while the server address is unknown; ``reach`` names who can call it
    (internet, network or computer); ``waiting`` requests wait for the next Run and
    ``dropped`` ones were dropped unseen since the last Run started."""
    if job.schedule_type not in {"webhook", "task"}:
        return None
    status = cron_service.webhook_status(job)
    if status is None:
        return None
    return {
        "url": status.url,
        "path": status.path,
        "reach": status.reach,
        "last_received_at": status.last_received_at,
        **({"error": status.error} if status.error else {}),
        "waiting": status.waiting,
        "dropped": status.dropped,
    }


def _email_response(cron_service: Any, job: Any) -> JsonObject | None:
    """The job's ``email`` trigger with its mails: ``waiting`` ones wait for the next Run and
    ``dropped`` ones were dropped unseen since the last Run started; ``error`` says why
    waiting mails cannot be read."""
    if job.email is None:
        return None
    status = cron_service.email_status(job)
    if status is None:
        return None
    return {
        **job.email.to_dict(),
        "last_received_at": status.last_received_at,
        **({"error": status.error} if status.error else {}),
        "waiting": status.waiting,
        "dropped": status.dropped,
    }


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return automation RPC handlers."""

    return {
        "automation.create": _cron_create,
        "automation.list": _cron_list,
        "automation.activity": _cron_activity,
        "automation.recent_runs": _cron_recent_runs,
        "automation.overview": _cron_overview,
        "automation.runs": _cron_runs,
        "automation.mark_read": _cron_mark_read,
        "automation.update": _cron_update,
        "automation.delete": _cron_delete,
        "automation.secret": _cron_webhook_secret,
        "automation.rotate_secret": _cron_rotate_webhook_secret,
        "automation.enable": _cron_enable,
        "automation.disable": _cron_disable,
        "automation.retry_delivery": _cron_retry_delivery,
        "automation.acknowledge_alert": _cron_acknowledge_alert,
    }
