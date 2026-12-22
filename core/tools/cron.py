"""Built-in cron tool for managing scheduled automation jobs."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, tzinfo
from functools import cache
from typing import TYPE_CHECKING, Any

from core.automation._cron_jobs import OperatorAutomationError
from core.automation.cron import (
    MAX_CONSECUTIVE_CRON_FAILURES,
    CronConversionRequiredError,
    CronDelivery,
    CronEmailTrigger,
    CronJobInPastError,
    CronJobNotFoundError,
    CronJobValidationError,
    CronServiceError,
    CronStorageError,
    CronTargetAgentNotFoundError,
    CronTargetError,
    CronTargetProjectNotFoundError,
    CronTargetUnavailableError,
    CronWatch,
    watch_check_changed,
)
from core.permissions import PermissionDenied, join_ceilings
from core.projects import InvalidAgentAddressError, format_agent_address, parse_agent_address
from core.sessions import AGENT_DEFAULT_PROJECT, SessionAddress, WorkingProjectChoice
from core.settings import ALLOWED_THINKING_EFFORTS
from core.tools._cron_arguments import (
    CURRENT_SESSION,
    DEDICATED_SESSION,
    DELIVER_PLATFORM_FIELD,
    ENABLED_FIELD,
    EVENT_REPEAT_REFUSAL,
    EVENT_TIME_STAND_IN,
    HERE,
    JOB_STATUSES,
    NEW_SESSION,
    NO_WATCH,
    OMIT,
    REFUSAL_PREFIX,
    SELF_TARGET,
    UNADVERTISED_PARAMETERS,
    WATCH_RUNS_ALWAYS,
    WATCH_RUNS_FIELD,
    WATCH_RUNS_ON_CHANGE,
    WATCH_STAND_IN,
    WEBHOOK_SECRET_FIELD,
    CronCallRefusedError,
    ambiguous_event_time,
    event_time_readings,
    normalize_cron_arguments,
    pinned_session_choice,
    refusal,
    render_call,
    take_empty_email_filters,
)
from core.tools._cron_run_options import EXECUTION_FIELDS, execution_changes, execution_fields
from core.tools._cron_timezone import zoned_schedule
from core.tools._durations import LATE_LIMITS_FIELD, late_limit_refusal, with_late_limits_note
from core.tools._programmatic_results import MAX_RESPONSE_BYTES, result_too_large
from core.tools.call_syntax import spelling
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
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
from core.utils.timestamps import named_timezone

if TYPE_CHECKING:
    import asyncio

    from core.automation.cron import CronJob, CronService, ParsedSchedule

# session_ancestors(address) -> the Parent Sessions of a Sub-Agent Session, nearest first.
SessionAncestors = Callable[[SessionAddress], Awaitable[list[SessionAddress]]]

CRON_TOOL_NAME = "cron"
CRON_TOOL_DESCRIPTION = (
    "Schedule work you will carry out for the user, even a single task on a given date. "
    "Jobs can repeat or run around calendar events, on webhook requests or on incoming email. "
    "Use calendar when the user asks to be reminded to act themselves."
)

CRON_ACTIONS = frozenset(("create", "list", "update", "delete", "enable", "disable"))
# Which mails start the runs of a job on schedule email.
EMAIL_FIELDS = ("email_channel", "email_from", "email_subject")

_ID_ACTIONS = frozenset({"update", "delete", "enable", "disable"})
_UPDATE_FIELDS = (
    "target",
    "name",
    "prompt",
    "schedule",
    "event_id",
    "repeat",
    "session",
    *EXECUTION_FIELDS,
    "deliver",
    "notification_policy",
    "watch",
    WATCH_RUNS_FIELD,
    *EMAIL_FIELDS,
    ENABLED_FIELD,
)
_SCHEDULE_FORMS = (
    'Use five cron fields in local time such as "0 9 * * 1-5" (weekdays at 09:00), '
    '"every 2h", "in 30m", a local time such as "2030-01-01T09:00", "webhook" or "email".'
)
# Values only the Agent can choose; a call that sends one back unchanged changes nothing.
_SCHEDULE_STAND_IN = "<when>"
_FUTURE_STAND_IN = "<future time>"
_REPEATING_STAND_IN = "<repeating schedule>"
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_TARGET_ADDRESS_RECOMMENDATION = (
    'Set "target" to an existing Agent id, or to agent@project for a member of a Project Team'
)
_TARGET_UNAVAILABLE_RECOMMENDATION = (
    'Choose another "target", or tell the user that the target Agent cannot run and why'
)
# Who can send requests to a webhook job's URL, by the reach Cron reports.
_WEBHOOK_REACH = {
    "internet": "the internet",
    "network": "this computer and the home network",
    "computer": "this computer only",
}

CRON_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["create", "list", "update", "delete", "enable", "disable"],
            "description": (
                "update changes only the fields you send. "
                "disable pauses a job and enable resumes it."
            ),
        },
        "id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Job id from list. Required for update, delete, enable and disable. "
                "With list, shows the full job."
            ),
        },
        "status": {
            "type": "string",
            "enum": list(JOB_STATUSES),
            "description": "For list, filter by state. Omit for all states.",
        },
        "target": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Agent that runs the job: agent or agent@project. Omit on create to use yourself."
            ),
        },
        "name": {
            "type": "string",
            "minLength": 1,
            "description": "Short label. Omit on create to derive it from prompt.",
        },
        "prompt": {
            "type": "string",
            "minLength": 1,
            "description": "Self-contained instruction for each run. Required for create.",
        },
        "schedule": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Required for create. Local times use five cron fields ('0 9 * * 1-5'), "
                "'every 30m' (m/h/d), or once with 'in 45m' or '2030-08-07T09:00'. "
                "With 'webhook', each run gets the request headers and body. "
                "With 'email', each run gets the matching mail from email_channel."
            ),
        },
        "event_id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Calendar event to run the job at, for every occurrence. schedule is then start "
                "or end, optionally +/- a duration, e.g. 'start - 30m'."
            ),
        },
        "repeat": {
            "type": "integer",
            "minimum": 0,
            "description": (
                "Remaining runs. Omit on create for unlimited runs (one for a one-time job). "
                "0 removes a limit."
            ),
        },
        "session": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Use current for this conversation, dedicated to reuse a separate Session, "
                "or a Session id (id:current for a Session named current). "
                "Omit on create for new (a new Session per run)."
            ),
        },
        "deliver": {
            "type": "string",
            "enum": ["here", "app", "none"],
            "description": (
                "Where each run's final answer goes: here (this Channel chat, otherwise app), "
                "app (the run's Session in vBot) or none. Omit on create for here."
            ),
        },
        "working_project": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Project id for an Identity Agent's new Sessions, or none for its Workspace. "
                "Omit on create to fix the Agent's current Default Project for this job. "
                "Pinned Sessions and Project Agents keep their own Project."
            ),
        },
        "model": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Job's Model as provider/model. Omit on create to inherit the Session or "
                "Agent setting. On update, inherit clears the override."
            ),
        },
        "thinking_effort": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Reasoning level for this job's Model. "
                "Omit on create to inherit the Session or Agent setting. "
                "On update, inherit clears the override."
            ),
        },
        "notification_policy": {
            "type": "string",
            "enum": ["all", "errors", "muted"],
            "description": (
                "Controls vBot badges and desktop notifications independently of deliver. "
                "Omit on create for all."
            ),
        },
        "watch": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Command or http(s) URL to check before each run; the run gets its output and "
                "the diff. A command's non-zero exit counts as a failed run. Omit on create for "
                "no check. On update, none stops watching."
            ),
        },
        WATCH_RUNS_FIELD: {
            "type": "string",
            "enum": [WATCH_RUNS_ON_CHANGE, WATCH_RUNS_ALWAYS],
            "description": (
                "With watch, on_change runs only when output changes. "
                "always runs every time and reports whether output changed. "
                "Omit on create for on_change."
            ),
        },
        "email_channel": {
            "type": "string",
            "minLength": 1,
            "description": "Email Channel id. Required when first setting schedule to email.",
        },
        "email_from": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "description": (
                "For schedule email, From addresses or domains such as @example.com. "
                "With trusted authentication servers, only verified From domains match. "
                "Without them, the header can be forged. "
                "Omit on create for any sender. On update, [] clears the filter."
            ),
        },
        "email_subject": {
            "type": "string",
            "description": (
                "For schedule email, a case-insensitive subject substring. "
                'Omit on create for any subject. On update, "" clears the filter.'
            ),
        },
    },
    "required": ["action"],
}

_LOGGER = get_logger("tools.cron")


@cache
def _call_contract(*, for_repair: bool = False) -> ToolContract:
    schema = CRON_TOOL_PARAMETERS
    if for_repair:
        schema = {**schema, "properties": {**schema["properties"], **UNADVERTISED_PARAMETERS}}
    return compile_tool_contract(
        name=CRON_TOOL_NAME,
        input_schema=schema,
        require_closed_input=False,
    )


def _normalize_cron_arguments(arguments: Any) -> Any:
    normalized = normalize_cron_arguments(_call_contract(for_repair=True), arguments)
    if isinstance(normalized, dict) and isinstance(note := normalized.get(LATE_LIMITS_FIELD), str):
        # Preserve the missed-start explanation on schema refusals too. Dispatch
        # still receives all fields so its success result can name ignored ones.
        try:
            _call_contract().validate_with_inert_fields(
                normalized, unadvertised=UNADVERTISED_PARAMETERS
            )
        except ToolContractError as error:
            raise ToolContractError(late_limit_refusal(str(error), note, REFUSAL_PREFIX)) from error
    return normalized


# Actions that choose a job's target Agent and Project.
_REFERENCE_ACTIONS = frozenset({"create", "update"})


def register_cron_tool(
    registry: ToolRegistry,
    cron_service: CronService,
    *,
    reference_lock: asyncio.Lock,
    session_ancestors: SessionAncestors | None = None,
) -> None:
    """Register the cron tool with a vBot tool registry.

    ``reference_lock`` is the Agent reference lock (``AutomationReferences.lock``).
    create and update hold it like the cron RPCs, so a job cannot select an Agent
    or Project between a removal's reference check and the removal.

    ``session_ancestors(address)`` returns the Parent Sessions of a Sub-Agent
    Session, nearest first. A restricted Session pins a job only to itself or to
    a Session below it; without the callable, only to itself.
    """

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        try:
            await cron_service.load_projection(allow_degraded=False)
        except (CronStorageError, OSError) as error:
            recovery = (
                error.recovery
                if isinstance(error, CronConversionRequiredError)
                else "Ask the user to check Automation storage before retrying."
            )
            return tool_failure(
                "cron_service_error",
                f"No jobs were changed. The saved jobs could not be read. {recovery}",
            )
        if arguments.get("action") in _REFERENCE_ACTIONS:
            check_requested = bool(
                arguments.keys() & {"watch", "target", "working_project", "session"}
            )
            async with reference_lock:
                before = _job_before_check(cron_service, arguments) if check_requested else None
                result = await _handle_cron_tool(
                    cron_service, context, arguments, session_ancestors
                )
            # A check can take a minute; other Agent and Project changes need not wait for it.
            if check_requested:
                return await _with_first_check(cron_service, result, before)
            return result
        return await _handle_cron_tool(cron_service, context, arguments, session_ancestors)

    registry.register(
        CRON_TOOL_NAME,
        CRON_TOOL_DESCRIPTION,
        CRON_TOOL_PARAMETERS,
        handler,
        summary=(
            "Schedule work you will carry out later, around a calendar event, or on a webhook "
            "request or an incoming email."
        ),
        open_input_schema=True,
        argument_normalizer=_normalize_cron_arguments,
        unadvertised_parameters=UNADVERTISED_PARAMETERS,
        announce_changes=(
            "description",
            "parameters.repeat",
            "parameters.session",
            "parameters.status",
        ),
        result_schema={"type": "object"},
        display=ToolDisplay(
            parts_builder=_cron_display_parts,
            fact_builder=result_count_fact_builder("jobs"),
        ),
        family="planning",
    )


async def _handle_cron_tool(
    cron_service: CronService,
    context: ToolContext,
    arguments: JsonObject,
    session_ancestors: SessionAncestors | None = None,
) -> JsonObject:
    arguments = dict(arguments)
    late_limits = arguments.pop(LATE_LIMITS_FIELD, None)
    result = await _run_cron_action(cron_service, context, arguments, session_ancestors)
    if late_limits:
        return with_late_limits_note(result, late_limits, REFUSAL_PREFIX)
    return result


async def _run_cron_action(
    cron_service: CronService,
    context: ToolContext,
    arguments: JsonObject,
    session_ancestors: SessionAncestors | None = None,
) -> JsonObject:
    action = arguments.get("action")
    if action not in CRON_ACTIONS:
        options = ", ".join(sorted(CRON_ACTIONS))
        return tool_failure(
            "invalid_arguments",
            f"{REFUSAL_PREFIX}unknown action {action!r}. Choose one of: {options}.",
        )
    try:
        if action in _ID_ACTIONS and "id" not in arguments:
            raise CronCallRefusedError(
                refusal(
                    f'{action} needs the job "id"; {{"action":"list"}} shows the ids.',
                    arguments,
                    id="<job id from list>",
                )
            )
        if action == "create":
            return await _handle_create(cron_service, context, arguments, session_ancestors)
        if action == "list":
            return _handle_list(cron_service, arguments, programmatic=context.programmatic)
        if action == "update":
            return await _handle_update(cron_service, context, arguments, session_ancestors)
        if action == "delete":
            return await _handle_delete(cron_service, arguments)
        if action == "enable":
            return _job_success(
                cron_service,
                await cron_service.enable_job(
                    arguments["id"],
                    actor="tool",
                    allowed_ssh_directory=None
                    if context.permissions.restricted
                    else context.ssh_directory,
                ),
            )
        return _job_success(
            cron_service, await cron_service.disable_job(arguments["id"], actor="tool")
        )
    except CronCallRefusedError as error:
        return tool_failure("invalid_arguments", str(error))
    except _PinRefusedError as error:
        return tool_failure("permission_denied", str(error), retryable=False)
    except OperatorAutomationError:
        return tool_failure(
            "permission_denied",
            f'{REFUSAL_PREFIX}only the user can change automation "{arguments.get("id")}". '
            "Ask the user to change it in Automations.",
            retryable=False,
        )
    except (CronTargetError, InvalidAgentAddressError) as error:
        # Checked before ValueError: missing-target errors are also resolver
        # ValueErrors, and a malformed target address is one too.
        return _target_failure(error)
    except CronJobNotFoundError:
        return tool_failure(
            "job_not_found",
            f'{REFUSAL_PREFIX}no job has id "{arguments.get("id")}". '
            '{"action":"list"} shows the current jobs and their ids.',
        )
    except CronJobInPastError as error:
        return tool_failure("invalid_arguments", _past_message(action, arguments, error))
    except CronJobValidationError as error:
        return tool_failure(
            "invalid_arguments",
            _validation_message(action, arguments, error, context.offers("calendar")),
        )
    except (CronServiceError, OSError) as error:
        _LOGGER.warning("Cron service error for action=%s: %s", action, error)
        if action == "list":
            return tool_failure(
                "cron_service_error",
                "The jobs could not be listed. Ask the user to check Automation storage.",
            )
        return tool_failure(
            "cron_service_error",
            "The saved job state could not be confirmed. Check the saved state with "
            'cron {"action":"list"} before repeating this change.',
        )


def _target_failure(error: CronTargetError | InvalidAgentAddressError) -> JsonObject:
    """Report a target failure with its precise code and target guidance."""
    recommendation = _TARGET_ADDRESS_RECOMMENDATION
    if isinstance(error, CronTargetAgentNotFoundError):
        code = "agent_not_found"
    elif isinstance(error, CronTargetProjectNotFoundError):
        code = "project_not_found"
    elif isinstance(error, CronTargetUnavailableError):
        code = "agent_unavailable"
        recommendation = _TARGET_UNAVAILABLE_RECOMMENDATION
    else:
        # A malformed address names no target that could be looked up.
        code = "invalid_arguments"
    return tool_failure(code, f"{REFUSAL_PREFIX}{str(error).rstrip('. ')}. {recommendation}.")


async def _handle_create(
    cron_service: CronService,
    context: ToolContext,
    arguments: JsonObject,
    session_ancestors: SessionAncestors | None = None,
) -> JsonObject:
    missing = [name for name in ("prompt", "schedule") if name not in arguments]
    if missing:
        if "schedule" not in missing and "event_id" not in arguments:
            # Show the schedule the job would get: a server time zone drops out.
            with suppress(CronCallRefusedError):
                arguments, _note = _server_time(cron_service, arguments)
        raise CronCallRefusedError(_missing_create_fields(missing, arguments))
    arguments, note = _server_time(cron_service, arguments)
    secret_name = arguments.pop(WEBHOOK_SECRET_FIELD, None)
    agent_id, project_id = _target_agent(context, arguments.get("target", SELF_TARGET))
    parsed = _parse_schedule(cron_service, arguments)
    repeat = arguments.get("repeat")
    if parsed.schedule_type == "once" and "repeat" in arguments and repeat != 1:
        raise CronCallRefusedError(
            refusal(
                f'"{arguments["schedule"]}" runs once, so repeat cannot be {_json(repeat)}. For '
                'several runs use "every <duration>" or five cron fields.',
                arguments,
                repeat=1,
            )
        )
    paused = arguments.get(ENABLED_FIELD) is False
    session_id = (
        _session_id(context, arguments, agent_id, project_id) if "session" in arguments else None
    )
    await _check_pinned_session(
        session_ancestors, context, arguments, (project_id, agent_id, session_id)
    )
    delivery, delivery_note = _delivery(context, arguments, agent_id, project_id)
    email = _email_trigger(arguments, parsed.schedule_type, None)
    watch = _watch(arguments)
    if watch is None and WATCH_RUNS_FIELD in arguments:
        raise CronCallRefusedError(_watch_runs_without_watch(arguments))
    # A restricted Session's job never runs with more access than it has.
    ceiling = context.permissions.to_ceiling_dict(source="cron")
    execution, execution_note = execution_changes(arguments, creating=True)
    await _check_watch(
        cron_service,
        watch,
        agent_id,
        project_id,
        ceiling,
        session_id=session_id,
        working_project_id=execution.get("working_project_id", AGENT_DEFAULT_PROJECT),
    )
    job = await cron_service.create_job(
        agent_id=agent_id,
        name=arguments.get("name"),
        prompt=arguments["prompt"],
        schedule_type=parsed.schedule_type,
        cron_expression=parsed.cron_expression,
        interval_seconds=parsed.interval_seconds,
        interval_anchor_at=parsed.interval_anchor_at,
        run_at=parsed.run_at,
        event_id=parsed.event_id,
        event_edge=parsed.event_edge,
        event_offset_minutes=parsed.event_offset_minutes,
        remaining_runs=repeat or None,
        session_id=session_id,
        session_rule="same" if arguments.get("session") == DEDICATED_SESSION else None,
        status="paused" if paused else "active",
        project_id=project_id,
        delivery=delivery.stored(),
        **(
            {"notification_policy": arguments["notification_policy"]}
            if "notification_policy" in arguments
            else {}
        ),
        watch=watch,
        email=email,
        permission_ceiling=ceiling,
        allowed_ssh_directory=None if context.permissions.restricted else context.ssh_directory,
        **execution,
        actor="tool",
    )
    notes = [note] if note else []
    if execution_note:
        notes.append(execution_note)
    if delivery_note:
        notes.append(delivery_note)
    if paused:
        notes.append(f'The job is paused; {{"action":"enable","id":"{job.id}"}} starts it.')
    secret = await _new_webhook_secret(cron_service, job, notes)
    if secret_name:
        notes.append(_sent_secret_note(secret_name, shown=secret is not None))
    return _job_success(cron_service, job, notes, secret=secret)


def _handle_list(
    cron_service: CronService, arguments: JsonObject, *, programmatic: bool
) -> JsonObject:
    if "id" in arguments:
        job = cron_service.get_job(arguments["id"])
        if "event_id" in arguments and job.event_id != arguments["event_id"]:
            raise CronCallRefusedError(
                f'{REFUSAL_PREFIX}job "{job.id}" does not belong to event '
                f'"{arguments["event_id"]}". Use id to inspect the job or event_id to list '
                "the event's jobs."
            )
        jobs = [job]
    else:
        jobs = cron_service.list_jobs(event_id=arguments.get("event_id"))
    if "status" in arguments:
        jobs = [job for job in jobs if job.status == arguments["status"]]
    zone = named_timezone(cron_service.system_timezone_name())
    data: JsonObject = {"jobs": len(jobs), "timezone": cron_service.system_timezone_name()}
    if jobs:
        blocks = []
        remaining = MAX_RESPONSE_BYTES
        for job in jobs:
            block = _job_block(
                cron_service, job, zone, full_prompt=programmatic or "id" in arguments
            )
            if programmatic:
                remaining -= len(block.encode("utf-8"))
                if remaining < 0:
                    return result_too_large()
            blocks.append(block)
        data["content"] = "\n\n".join(blocks)
    return tool_success(data)


async def _handle_update(
    cron_service: CronService,
    context: ToolContext,
    arguments: JsonObject,
    session_ancestors: SessionAncestors | None = None,
) -> JsonObject:
    job_id = arguments["id"]
    # A time zone alone cannot change a job: another zone is refused here, the server's drops.
    arguments, note = _server_time(cron_service, arguments)
    stored = cron_service.get_job(job_id)
    if arguments.get("schedule", stored.schedule_type) != "email" or "event_id" in arguments:
        take_empty_email_filters(arguments)
    if not any(name in arguments for name in _UPDATE_FIELDS):
        raise CronCallRefusedError(
            refusal(
                "update needs a field to change: name, prompt, schedule, event_id, repeat, "
                "target, session, working_project, model, thinking_effort, deliver, "
                "notification_policy, watch, watch_runs, email_channel, email_from or "
                "email_subject. "
                "To pause or resume the job, use "
                "disable or "
                "enable.",
                arguments,
                schedule=_SCHEDULE_STAND_IN,
            )
        )
    secret_name = arguments.pop(WEBHOOK_SECRET_FIELD, None)
    was_webhook = stored.schedule_type == "webhook"
    notes = [note] if note else []
    updates: dict[str, Any] = {}
    execution, execution_note = execution_changes(arguments, creating=False)
    updates.update(execution)
    if execution_note:
        notes.append(execution_note)
    if "target" in arguments:
        updates["agent_id"], updates["project_id"] = _target_agent(context, arguments["target"])
    for name in ("name", "prompt", "notification_policy"):
        if name in arguments:
            updates[name] = arguments[name]
    if "schedule" in arguments or "event_id" in arguments:
        parsed = _parse_schedule(cron_service, arguments, stored)
        updates.update(parsed.as_job_fields())
        if parsed.schedule_type == "once":
            # A one-time schedule fires once; an old repeat count does not carry over.
            repeat = arguments.get("repeat", 1)
            if repeat != 1:
                raise CronCallRefusedError(
                    refusal(
                        f'"{arguments["schedule"]}" runs once, so repeat cannot be '
                        f"{_json(repeat)}.",
                        arguments,
                        repeat=1,
                    )
                )
            updates["remaining_runs"] = 1
    if "repeat" in arguments:
        updates["remaining_runs"] = arguments["repeat"] or None
    email = _email_trigger(
        arguments, updates.get("schedule_type", stored.schedule_type), stored.email
    )
    if email is not None and email != stored.email:
        updates["email"] = email
    if "session" in arguments or "deliver" in arguments:
        # Both are read against the Agent that runs the job after this update.
        current = cron_service.get_job(job_id)
        agent_id, project_id = (
            (updates["agent_id"], updates["project_id"])
            if "agent_id" in updates
            else (current.agent_id, current.project_id)
        )
        if "session" in arguments:
            updates["session_id"] = _session_id(context, arguments, agent_id, project_id)
            if arguments["session"] == DEDICATED_SESSION:
                updates["session_rule"] = "same"
        if "deliver" in arguments:
            delivery, delivery_note = _delivery(context, arguments, agent_id, project_id)
            updates["delivery"] = delivery.stored()
            if delivery_note:
                notes.append(delivery_note)
    if "watch" in arguments:
        updates["watch"] = _watch(arguments, cron_service.get_job(job_id).watch)
        # As on create: a mode for a job that stops watching is refused, not dropped.
        if updates["watch"] is None and WATCH_RUNS_FIELD in arguments:
            raise CronCallRefusedError(_watch_runs_without_watch(arguments))
    elif WATCH_RUNS_FIELD in arguments:
        watching = cron_service.get_job(job_id).watch
        if watching is None:
            raise CronCallRefusedError(_watch_runs_without_watch(arguments))
        updates["watch"] = replace(
            watching, always=arguments[WATCH_RUNS_FIELD] == WATCH_RUNS_ALWAYS
        )
    if ENABLED_FIELD in arguments:
        updates["status"] = "active" if arguments[ENABLED_FIELD] else "paused"
    current = cron_service.get_job(job_id)
    ceiling = current.permission_ceiling
    if context.permissions.restricted and set(updates) != {"notification_policy"}:
        moved = "agent_id" in updates
        await _check_pinned_session(
            session_ancestors,
            context,
            arguments,
            (
                updates["project_id"] if moved else current.project_id,
                updates["agent_id"] if moved else current.agent_id,
                updates.get("session_id", current.session_id),
            ),
        )
        # The job now also runs under the boundary of the restricted Session
        # that changed it, never wider than before.
        joined = join_ceilings(current.ceiling(), context.permissions.ceiling(source="cron"))
        ceiling = joined.to_ceiling_dict() if joined is not None else None
        updates["permission_ceiling"] = ceiling
    if set(updates) != {"notification_policy"}:
        await _check_watch(
            cron_service,
            updates.get("watch", current.watch),
            updates.get("agent_id", current.agent_id),
            updates["project_id"] if "agent_id" in updates else current.project_id,
            ceiling,
            session_id=updates.get("session_id", current.session_id),
            working_project_id=updates.get("working_project_id", current.working_project_id),
        )
    job = await cron_service.update_job(
        job_id,
        actor="tool",
        allowed_ssh_directory=None if context.permissions.restricted else context.ssh_directory,
        **updates,
    )
    # A job that just became a webhook job got its secret with this call.
    secret = None if was_webhook else await _new_webhook_secret(cron_service, job, notes)
    if secret_name:
        notes.append(_sent_secret_note(secret_name, shown=secret is not None))
    return _job_success(cron_service, job, notes, secret=secret)


async def _new_webhook_secret(
    cron_service: CronService, job: CronJob, notes: list[str]
) -> str | None:
    """The secret of a webhook job this call made; None for any other job."""
    if job.schedule_type != "webhook":
        return None
    try:
        return await cron_service.webhook_secret(job.id)
    except CronStorageError, OSError:
        notes.append(
            "The job was saved. Its webhook secret could not be read. "
            "Ask the user to show the secret in Automations."
        )
        return None
    except CronJobValidationError, CronJobNotFoundError:
        notes.append(
            "The job was saved and then changed before its webhook secret could be read. "
            f'Check its current state with {{"action":"list","id":"{job.id}"}}.'
        )
        return None


def _email_trigger(
    arguments: JsonObject, schedule_type: str, stored: CronEmailTrigger | None
) -> CronEmailTrigger | None:
    """Which mails start the runs of the job a call leaves on schedule email; else None.

    An update keeps the stored Channel and filters the call does not send.
    """
    sent = [name for name in EMAIL_FIELDS if name in arguments]
    if schedule_type != "email":
        if sent:
            raise CronCallRefusedError(
                refusal(
                    f'{", ".join(sent)} apply only to a job that runs on mails, schedule "email".',
                    arguments,
                    schedule="email",
                )
            )
        return None
    channel_id = arguments.get("email_channel", stored.channel_id if stored else None)
    if channel_id is None:
        raise CronCallRefusedError(
            refusal(
                'schedule "email" needs email_channel, the id of the email Channel whose mails '
                "start the runs.",
                arguments,
                email_channel="<email Channel id>",
            )
        )
    senders = arguments.get("email_from", list(stored.senders) if stored else None)
    subject = arguments.get("email_subject", stored.subject if stored else None)
    try:
        return CronEmailTrigger.parse(channel_id, senders, subject)
    except CronJobValidationError as error:
        detail = _email_detail(str(error).rstrip(". "))
        raise CronCallRefusedError(
            f"{REFUSAL_PREFIX}{detail}. Correct the email filter and try again."
        ) from error


def _email_detail(detail: str) -> str:
    """A CronService email message in the Tool's parameter names."""
    for stored, name in (
        ("email.channel_id", "email_channel"),
        ("email.senders", "email_from"),
        ("email.subject", "email_subject"),
    ):
        detail = detail.replace(stored, name)
    return detail


def _sent_secret_note(name: str, *, shown: bool) -> str:
    if shown:
        return f'"{name}" had no effect: vBot made the job\'s secret, shown as secret.'
    return f'"{name}" had no effect: vBot makes a webhook job\'s secret itself.'


class _PinRefusedError(Exception):
    """A restricted Session's job would keep another Session under its rules."""


async def _check_pinned_session(
    session_ancestors: SessionAncestors | None,
    context: ToolContext,
    arguments: JsonObject,
    job: tuple[str | None, str, str | None],
) -> None:
    """Refuse a restricted Session's job that runs in a Session outside its own tree.

    The job runs under the scheduling Session's rules, and a Session a job runs
    in keeps that ceiling for all later Runs, so the job may continue only the
    calling Session or a Session of one of its Sub-Agents. ``job`` is the
    Project, Agent and Session the job runs in.
    """
    project_id, agent_id, session_id = job
    if not context.permissions.restricted or session_id is None:
        return
    pinned = SessionAddress(project_id, agent_id, session_id)
    if (project_id, agent_id, session_id) == (
        context.project_id,
        context.agent_id,
        context.session_id,
    ):
        return
    own = (
        SessionAddress(context.project_id, context.agent_id, context.session_id)
        if context.session_id is not None
        else None
    )
    if own is not None and session_ancestors is not None and own in await session_ancestors(pinned):
        return
    reason = (
        f'Session "{pinned.session_id}": the job runs under your permission rules, and that '
        "Session would keep them for all its later Runs."
    )
    if "session" in arguments:
        raise _PinRefusedError(
            refusal(
                f"the permission rules refuse running a job in {reason} Pin a job only to "
                'this conversation ("current") or a Session of your Sub-Agents.',
                arguments,
                session=NEW_SESSION,
            )
        )
    raise _PinRefusedError(
        f"{REFUSAL_PREFIX}the permission rules refuse changing a job that runs in {reason} "
        "If the task needs this change, tell the user."
    )


def _target_agent(context: ToolContext, target: str) -> tuple[str, str | None]:
    """The Agent and Project a target names; "self" is the calling Agent."""
    if target == SELF_TARGET:
        return context.agent_id, context.project_id
    return parse_agent_address(target)


def _session_id(
    context: ToolContext, arguments: JsonObject, agent_id: str, project_id: str | None
) -> str | None:
    """The Session a call pins the job to; new and dedicated have no pinned id."""
    session: str = arguments["session"]
    if session in (NEW_SESSION, DEDICATED_SESSION):
        return None
    if session != CURRENT_SESSION:
        return session.removeprefix("id:")
    if (agent_id, project_id) != (context.agent_id, context.project_id):
        raise CronCallRefusedError(
            refusal(
                'session "current" is your conversation, so a job of '
                f"{format_agent_address(agent_id, project_id)} cannot continue it.",
                arguments,
                session=NEW_SESSION,
            )
        )
    if context.session_id is None:
        raise CronCallRefusedError(
            f"{REFUSAL_PREFIX}this call has no current Session. Pass a Session id to continue "
            'that Session, or "new" for a new Session per run.'
        )
    return context.session_id


def default_job_delivery(context: ToolContext) -> tuple[CronDelivery, str | None]:
    """Deliver personal reminders to the same surface as a job created here."""
    return _delivery(context, {}, context.agent_id, context.project_id)


def _delivery(
    context: ToolContext, arguments: JsonObject, agent_id: str, project_id: str | None
) -> tuple[CronDelivery, str | None]:
    """Where a call sends the job's answers, with a note when here is not this chat.

    here is the chat this Run answers, when the job runs as the Agent whose Channel
    it is; outside a chat it is vBot.
    """
    choice = arguments.get("deliver", HERE)
    if choice != HERE:
        return CronDelivery(kind=choice), None
    surface = context.reply_surface
    chat = (
        surface
        if surface is not None
        and surface.kind == "channel"
        and surface.channel_id
        and surface.platform_target
        else None
    )
    platform = arguments.get(DELIVER_PLATFORM_FIELD)
    if platform is not None and (chat is None or spelling(chat.platform or "") != platform):
        raise CronCallRefusedError(
            refusal(
                f"this conversation is not a {platform} chat, and a job delivers each run's "
                "answer only to this conversation (here), to vBot (app) or nowhere (none).",
                arguments,
                deliver="app",
            )
        )
    if chat is None:
        note = (
            "Outside a Channel chat, here uses app. "
            "Each run's answer appears in its Session in vBot."
            if "deliver" in arguments
            else None
        )
        return CronDelivery(kind="app"), note
    assert chat.channel_id is not None and chat.platform_target is not None
    if (agent_id, project_id) != (context.agent_id, None):
        target = format_agent_address(agent_id, project_id)
        if "deliver" in arguments:
            raise CronCallRefusedError(
                refusal(
                    f"this chat belongs to your Channel, so a job of {target} cannot deliver here.",
                    arguments,
                    deliver="app",
                )
            )
        return (
            CronDelivery(kind="app"),
            f"Each run's answer goes to vBot: this chat belongs to your Channel, not to {target}.",
        )
    return (
        CronDelivery(
            kind="chat",
            channel_id=chat.channel_id,
            platform=chat.platform,
            platform_target="self" if chat.platform == "whatsapp" else chat.platform_target,
            whatsapp_route=chat.platform_target if chat.platform == "whatsapp" else None,
            thread_id=chat.thread_id,
        ),
        None,
    )


def _watch(arguments: JsonObject, stored: CronWatch | None = None) -> CronWatch | None:
    """What a call has the job check before each run: an http(s) URL, else a command.

    Without ``watch_runs``, an update keeps when the *stored* watch runs.
    """
    text = arguments.get("watch", NO_WATCH)
    if text == NO_WATCH:
        return None
    kind = "url" if _URL.fullmatch(text) else "command"
    runs = arguments.get(WATCH_RUNS_FIELD)
    always = runs == WATCH_RUNS_ALWAYS if runs is not None else bool(stored and stored.always)
    try:
        return CronWatch.parse(kind, text, always=always)
    except CronJobValidationError as error:
        problem = (
            f'watch "{text}" is not a valid http or https URL.'
            if kind == "url"
            else f"watch is a command of {len(text)} characters, and a command can have at "
            "most 4000. Save the check as a script file and watch the command that runs it."
        )
        raise CronCallRefusedError(refusal(problem, arguments, watch=WATCH_STAND_IN)) from error


def _watch_runs_without_watch(arguments: JsonObject) -> str:
    return refusal(
        "watch_runs needs watch, the command or http(s) URL to check before each run. "
        "Without watch, the job runs at every due time.",
        arguments,
        watch=WATCH_STAND_IN,
    )


async def _check_watch(
    cron_service: CronService,
    watch: CronWatch | None,
    agent_id: str,
    project_id: str | None,
    ceiling: dict[str, Any] | None,
    *,
    session_id: str | None,
    working_project_id: WorkingProjectChoice,
) -> None:
    """Refuse a watch the job's permission ceiling would refuse at every check."""
    if watch is None:
        return
    refused = await cron_service.watch_refusal(
        watch,
        agent_id=agent_id,
        project_id=project_id,
        permission_ceiling=ceiling,
        session_id=session_id,
        working_project_id=working_project_id,
    )
    if refused is not None:
        raise PermissionDenied(refused)


def _job_before_check(cron_service: CronService, arguments: JsonObject) -> CronJob | None:
    """The check and its execution context before the requested edit."""
    if arguments.get("action") != "update" or not isinstance(arguments.get("id"), str):
        return None
    try:
        return cron_service.get_job(arguments["id"])
    except CronJobNotFoundError:
        return None


async def _with_first_check(
    cron_service: CronService, result: JsonObject, before: CronJob | None
) -> JsonObject:
    """Wait for the first check of a watch the call set or changed, and show its outcome."""
    data = result.get("data")
    if not result.get("ok") or not isinstance(data, dict) or "watch" not in data:
        return result
    try:
        saved = cron_service.get_job(data["id"])
        if before is not None and not watch_check_changed(before, saved):
            return result
        finished = await cron_service.await_first_check(data["id"])
        job = cron_service.get_job(data["id"])
    except CronJobNotFoundError:
        return result
    except CronServiceError, OSError:
        notes = [data["note"]] if data.get("note") else []
        notes.append(
            "The job was saved. Check its first watch result with "
            f'{{"action":"list","id":"{data["id"]}"}}.'
        )
        data["note"] = " ".join(notes)
        return result
    if job.watch is None or watch_check_changed(saved, job):
        return result
    notes = [data["note"]] if data.get("note") else []
    if not finished:
        notes.append("The first check is still running; list shows its outcome as last_check.")
    elif job.last_checked_at is not None and job.last_check_error is not None:
        notes.append(
            "The first check failed (last_check_error). Fix watch with update, or the job stops "
            f"after {MAX_CONSECUTIVE_CRON_FAILURES} failed checks in a row."
        )
    elif job.last_checked_at is not None and job.watch.always:
        notes.append("The first check worked; each run gets the current output.")
    elif job.last_checked_at is not None:
        notes.append("The first check recorded the current output; runs start when it changes.")
    return _job_success(cron_service, job, notes)


async def _handle_delete(cron_service: CronService, arguments: JsonObject) -> JsonObject:
    job = cron_service.get_job(arguments["id"])
    await cron_service.delete_job(job.id, actor="tool")
    return tool_success({"id": job.id, "name": job.name, "status": "deleted"})


def _server_time(cron_service: CronService, arguments: JsonObject) -> tuple[JsonObject, str | None]:
    server = named_timezone(cron_service.system_timezone_name())
    return zoned_schedule(dict(arguments), server, datetime.now(UTC))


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
        others = [name for name in _UPDATE_FIELDS if name in arguments and name != "repeat"]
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


def _job_success(
    cron_service: CronService,
    job: CronJob,
    notes: list[str] | None = None,
    *,
    secret: str | None = None,
) -> JsonObject:
    data = _job_fields(cron_service, job, named_timezone(cron_service.system_timezone_name()))
    if secret is not None:
        data["secret"] = secret
        data["authenticate"] = (
            f'Send each request as POST to url with the header "Authorization: Bearer {secret}", '
            "or enter secret as the secret of a GitHub webhook (X-Hub-Signature-256)."
        )
    if notes:
        data["note"] = " ".join(notes)
    return tool_success(data)


def _job_fields(cron_service: CronService, job: CronJob, zone: tzinfo) -> JsonObject:
    data: JsonObject = {
        "id": job.id,
        "name": job.name,
        "status": job.status,
        "schedule": _schedule_text(cron_service, job, zone),
    }
    if job.schedule_type == "event":
        event = cron_service.bound_event(job)
        data["event"] = job.event_id if event is None else f"{event.title} ({job.event_id})"
    webhook = cron_service.webhook_status(job)
    if webhook is not None:
        if webhook.error is not None:
            data["webhook_error"] = webhook.error
        data["url"] = webhook.url or f"{webhook.path} on vBot's server address"
        if webhook.reach is not None:
            data["reachable_from"] = _WEBHOOK_REACH[webhook.reach]
    if job.email is not None:
        data["email_channel"] = job.email.channel_id
        if job.email.senders:
            data["email_from"] = ", ".join(job.email.senders)
        if job.email.subject is not None:
            data["email_subject"] = job.email.subject
    # A one-time schedule is its own next run; webhook and email jobs have none.
    if job.schedule_type not in {"once", "webhook", "email", "task", "startup"}:
        data["next_run"] = _local_time(cron_service.next_fire_at(job), zone)
    if job.schedule_type == "event" and job.status == "active" and data["next_run"] is None:
        data["next_run"] = "none; no occurrence of the event lies ahead"
    data["target"] = format_agent_address(job.agent_id, job.project_id)
    if job.session_rule == "same":
        data["session"] = DEDICATED_SESSION
    if job.session_id:
        data["session"] = pinned_session_choice(job.session_id)
    data.update(execution_fields(job))
    data["deliver"] = _delivery_text(job.delivery)
    data["notification_policy"] = job.notification_policy
    if job.notifications:
        progress = job.delivery_progress()
        parts = [f"{progress['waiting']} waiting"]
        if progress["uncertain"]:
            parts.append(f"{progress['uncertain']} uncertain")
        if progress["platform_blocked"]:
            parts.append(f"{progress['platform_blocked']} blocked by the platform")
        if progress["last_delivered_at"]:
            parts.append(f"last delivered {_local_time(progress['last_delivered_at'], zone)}")
        if progress["error"]:
            parts.append(progress["error"])
        data["delivery_progress"] = ", ".join(parts)
    if job.schedule_type != "once" and job.remaining_runs is not None:
        data["repeat"] = job.remaining_runs
    if job.watch is not None:
        data["watch"] = job.watch.target
        if job.watch.always:
            data[WATCH_RUNS_FIELD] = WATCH_RUNS_ALWAYS
    if webhook is not None and webhook.last_received_at:
        data["last_request"] = _local_time(webhook.last_received_at, zone)
    if webhook is not None and webhook.waiting:
        data["requests_waiting"] = webhook.waiting
    mails = cron_service.email_status(job)
    if mails is not None and mails.last_received_at:
        data["last_mail"] = _local_time(mails.last_received_at, zone)
    if mails is not None and mails.waiting:
        data["mails_waiting"] = mails.waiting
    last_run = job.last_fired_at or job.last_attempt_at
    if last_run:
        data["last_run"] = _local_time(last_run, zone)
    if job.last_outcome:
        silent = job.last_outcome == "success" and job.last_run_silent
        data["last_outcome"] = "success (answered [SILENT])" if silent else job.last_outcome
    if error := job.reported_error:
        data["last_error"] = error
    if job.watch is not None and job.last_checked_at:
        data["last_check"] = _local_time(job.last_checked_at, zone)
    if job.watch is not None and job.last_check_error:
        data["last_check_error"] = job.last_check_error
    if job.consecutive_failures:
        data["failures_in_a_row"] = job.consecutive_failures
    return data


def _delivery_text(delivery: CronDelivery | None) -> str:
    if delivery is None or delivery.kind != "chat":
        return "none" if delivery is None else delivery.kind
    thread = f", thread {delivery.thread_id}," if delivery.thread_id else ""
    return f"chat {delivery.platform_target}{thread} of Channel {delivery.channel_id}"


def _job_block(cron_service: CronService, job: CronJob, zone: tzinfo, *, full_prompt: bool) -> str:
    fields = {
        key: value
        for key, value in _job_fields(cron_service, job, zone).items()
        if value is not None
    }
    if fields.get("notification_policy") == "all":
        del fields["notification_policy"]
    lines = [f"{key}: {value}" for key, value in fields.items()]
    if job.schedule_type in {"task", "startup"}:
        lines.append("Only the user can change this automation.")
        if job.schedule_type == "task":
            return "\n".join(lines)
    prompt_lines = job.prompt.splitlines() or [""]
    truncated = not full_prompt and (len(prompt_lines) > 1 or len(prompt_lines[0]) > 200)
    if not full_prompt:
        prompt_lines = [prompt_lines[0][:200]]
    lines.append("prompt: " + "\n  ".join(prompt_lines))
    if truncated:
        lines.append(
            f'note: prompt shortened; {{"action":"list","id":"{job.id}"}} shows it in full.'
        )
    if job.status == "failed" and job.schedule_type != "startup":
        lines.append(
            f"note: stopped after {'failed checks or runs' if job.watch else 'failed runs'}; "
            f'{{"action":"enable","id":"{job.id}"}} restarts it.'
        )
    return "\n".join(lines)


def _schedule_text(cron_service: CronService, job: CronJob, zone: tzinfo) -> str:
    if job.schedule_type == "once":
        return _local_time(job.run_at, zone) or ""
    return cron_service.format_schedule(job)


def _local_time(value: str | None, zone: tzinfo) -> str | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(zone).replace(microsecond=0).isoformat()


def _json(value: object) -> str:
    return "null" if value is None else str(value)


def _cron_display_parts(raw_arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    # Persisted calls keep the Model's own spelling; label what the call meant.
    try:
        arguments = _normalize_cron_arguments(raw_arguments)
    except ValueError:
        arguments = raw_arguments
    if not isinstance(arguments, dict):
        return ()
    action = arguments.get("action")
    if not isinstance(action, str) or action not in CRON_ACTIONS:
        return ()
    parts = [ToolDisplayPart(action, truncate="never", tooltip="none")]
    for field_name in ("name", "id", "target", "schedule", "event_id", "status"):
        value = arguments.get(field_name)
        if isinstance(value, str) and value.strip():
            kind = "identifier" if field_name in {"id", "target", "event_id"} else "text"
            truncate = "middle" if kind == "identifier" else "end"
            parts.append(ToolDisplayPart(value.strip(), kind=kind, truncate=truncate))
            break
    return tuple(parts)


__all__ = [
    "CRON_ACTIONS",
    "CRON_TOOL_DESCRIPTION",
    "CRON_TOOL_NAME",
    "CRON_TOOL_PARAMETERS",
    "register_cron_tool",
]
