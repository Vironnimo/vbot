"""Built-in cron tool for managing scheduled automation jobs."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Any

from core.automation._cron_jobs import OperatorAutomationError
from core.automation._cron_values import WATCH_COMMAND_MAX_CHARS, WATCH_URL_MAX_CHARS
from core.automation.cron import (
    MAX_CONSECUTIVE_CRON_FAILURES,
    CronConversionRequiredError,
    CronEmailTrigger,
    CronJobInPastError,
    CronJobNotFoundError,
    CronJobValidationError,
    CronServiceError,
    CronStorageError,
    CronTargetError,
    CronWatch,
    cron_change_result,
    watch_check_changed,
)
from core.permissions import PermissionDenied, join_ceilings
from core.projects import InvalidAgentAddressError
from core.sessions import AGENT_DEFAULT_PROJECT, WorkingProjectChoice
from core.tools._cron_arguments import (
    _CHANGE_FIELDS,
    DEDICATED_SESSION,
    EMAIL_FIELDS,
    ENABLED_FIELD,
    JOB_STATUSES,
    NO_WATCH,
    REFUSAL_PREFIX,
    SELF_TARGET,
    UNADVERTISED_PARAMETERS,
    WATCH_RUNS_ALWAYS,
    WATCH_RUNS_FIELD,
    WATCH_RUNS_ON_CHANGE,
    WATCH_STAND_IN,
    WEBHOOK_SECRET_FIELD,
    CronCallRefusedError,
    normalize_cron_arguments,
    refusal,
    take_empty_email_filters,
)
from core.tools._cron_results import _email_detail, _handle_list, _job_success, cron_warning
from core.tools._cron_run_options import execution_changes
from core.tools._cron_targets import (
    _TARGET_ADDRESS_RECOMMENDATION as _TARGET_ADDRESS_RECOMMENDATION,
)
from core.tools._cron_targets import (
    _TARGET_UNAVAILABLE_RECOMMENDATION as _TARGET_UNAVAILABLE_RECOMMENDATION,
)
from core.tools._cron_targets import (
    SessionAncestors,
    _check_pinned_session,
    _delivery,
    _PinRefusedError,
    _session_id,
    _target_agent,
    _target_failure,
)
from core.tools._cron_targets import default_job_delivery as default_job_delivery
from core.tools._cron_timezone import zoned_schedule
from core.tools._cron_validation import (
    _SCHEDULE_STAND_IN,
    _json,
    _missing_create_fields,
    _parse_schedule,
    _past_message,
    _validation_message,
)
from core.tools._durations import LATE_LIMITS_FIELD, late_limit_refusal, with_late_limits_note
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

    from core.automation.cron import CronJob, CronService


CRON_TOOL_NAME = "cron"
CRON_TOOL_DESCRIPTION = (
    "Schedule work you will carry out for the user, even a single task on a given date. "
    "Jobs can repeat or run around calendar events, on webhook requests or on incoming email. "
    "Use calendar when the user asks to be reminded to act themselves."
)

CRON_ACTIONS = frozenset(("create", "list", "update", "delete", "enable", "disable"))

_ID_ACTIONS = frozenset({"update", "delete", "enable", "disable"})

_URL = re.compile(r"https?://\S+", re.IGNORECASE)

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
                "With 'webhook', each run gets selected request headers and the body. "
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
            change = cron_service.enable_job(
                arguments["id"],
                actor="tool",
                allowed_ssh_directory=None
                if context.permissions.restricted
                else context.ssh_directory,
            )
        else:
            change = cron_service.disable_job(arguments["id"], actor="tool")
        job, uncertain = await cron_change_result(change)
        return _job_success(cron_service, job, uncertain=uncertain)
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
        if cron_service.catalog_incomplete:
            return tool_failure(
                "cron_service_error",
                "No jobs were changed. The saved jobs could not be read in full, "
                f'so job "{arguments.get("id")}" could not be verified. '
                "Ask the user to check Automation storage.",
            )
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
    job, uncertain = await cron_change_result(
        cron_service.create_job(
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
    return _job_success(cron_service, job, notes, secret=secret, uncertain=uncertain)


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
    if not any(name in arguments for name in _CHANGE_FIELDS):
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
    job, uncertain = await cron_change_result(
        cron_service.update_job(
            job_id,
            actor="tool",
            allowed_ssh_directory=None if context.permissions.restricted else context.ssh_directory,
            **updates,
        )
    )
    # A job that just became a webhook job got its secret with this call.
    secret = None if was_webhook else await _new_webhook_secret(cron_service, job, notes)
    if secret_name:
        notes.append(_sent_secret_note(secret_name, shown=secret is not None))
    return _job_success(cron_service, job, notes, secret=secret, uncertain=uncertain)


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
            verb = "applies" if len(sent) == 1 else "apply"
            if arguments.get("watch", NO_WATCH) != NO_WATCH or WATCH_RUNS_FIELD in arguments:
                raise CronCallRefusedError(
                    f'{REFUSAL_PREFIX}{", ".join(sent)} {verb} only to schedule "email". '
                    'For incoming mail, use schedule "email" with email_channel and no watch '
                    "or watch_runs. For a repeating check, omit the email fields."
                )
            channel = arguments.get(
                "email_channel", stored.channel_id if stored else "<email Channel id>"
            )
            raise CronCallRefusedError(
                refusal(
                    f'{", ".join(sent)} {verb} only to schedule "email". '
                    "Set email_channel to the email Channel id.",
                    arguments,
                    schedule="email",
                    email_channel=channel,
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


def _sent_secret_note(name: str, *, shown: bool) -> str:
    if shown:
        return f'"{name}" had no effect: vBot made the job\'s secret, shown as secret.'
    return f'"{name}" had no effect: vBot makes a webhook job\'s secret itself.'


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
        if kind == "command":
            problem = (
                f"watch is a command of {len(text)} characters, and a command can have at "
                f"most {WATCH_COMMAND_MAX_CHARS}. Save the check as a script file and watch "
                "the command that runs it."
            )
        elif len(text) > WATCH_URL_MAX_CHARS:
            problem = (
                f"The watch URL has {len(text)} characters. "
                f"Use a shorter URL of at most {WATCH_URL_MAX_CHARS} characters."
            )
        else:
            problem = f'watch "{text}" is not a valid http or https URL.'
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
    return _job_success(cron_service, job, notes, uncertain="durability_warning" in data)


async def _handle_delete(cron_service: CronService, arguments: JsonObject) -> JsonObject:
    job = cron_service.get_job(arguments["id"])
    _, uncertain = await cron_change_result(cron_service.delete_job(job.id, actor="tool"))
    return tool_success(
        {"id": job.id, "name": job.name, "status": "deleted", **cron_warning(uncertain)}
    )


def _server_time(cron_service: CronService, arguments: JsonObject) -> tuple[JsonObject, str | None]:
    server = named_timezone(cron_service.system_timezone_name())
    return zoned_schedule(dict(arguments), server, datetime.now(UTC))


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
