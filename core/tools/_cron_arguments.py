"""Read ``cron`` calls written in vBot's schema, its earlier schemas, or another harness's dialect.

Models schedule with the same intent under other names: vBot's earlier flat
schema (``agent_id``, ``schedule_type``, ``cron_expression``, ``run_at``,
``status``, ``timezone``, ``session_id``) and operation objects
(``{"create": {...}}``), Claude Code ``CronCreate``/``CronList``/``CronDelete``
(``cron``, ``recurring``, ``durable``), Hermes ``cronjob`` (``job_id``,
``pause``/``resume``/``remove``, ``deliver``), OpenClaw ``cron`` (a ``job``
with ``schedule`` and ``payload`` objects, ``jobId``), and scheduled-task Tools
(``cronExpression``, ``fireAt``, ``description``), Hermes monitor gates
(``monitor_url``) as ``watch``, and webhook triggers (``type: webhook``, a
Hermes webhook route's ``secret``). With an ``event_id``, the
schedule is an event time, which Models also write as reminder offsets
(``minutes_before: 30``, ``-PT30M``, ``30 minutes before``, ``before_start``).
This owner maps them onto the canonical fields so a call whose intent is clear
executes. What vBot cannot honor as written (delivering to another chat, firing
on demand, a script before the run, several actions in one call, readings with
different effects) fails before any side effect with the corrected call.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any, get_args

from core.automation.cron import CronJobStatus
from core.tools._argument_repair import coerce_boolean
from core.tools._cron_call import (
    ENABLED_FIELD,
    OMIT,
    REFUSAL_PREFIX,
    TIMEZONE_FIELD,
    CronCallRefusedError,
    _Problems,
    refusal,
    render_call,
)
from core.tools._cron_delivery_arguments import (
    CURRENT_SESSION,
    DEDICATED_SESSION,
    DELIVER_PLATFORM_FIELD,
    DELIVERY_CHOICES,
    HERE,
    NEW_SESSION,
    _read_delivery,
    _read_session,
    pinned_session_choice,
)
from core.tools._cron_run_options import EXECUTION_FIELDS
from core.tools._cron_schedule_arguments import (
    _AGENT_TURN_KINDS,
    CLOCK_SCHEDULE,
    EVENT_REPEAT_REFUSAL,
    EVENT_TIME_STAND_IN,
    WEBHOOK_SCHEDULE,
    _names_event_offset,
    _read_event_schedule,
    _read_schedule,
    ambiguous_event_time,
    event_time_readings,
    schedule_kind,
)
from core.tools._cron_trigger_arguments import (
    EMAIL_FIELDS,
    NO_WATCH,
    WATCH_RUNS_FIELD,
    WATCH_STAND_IN,
    WEBHOOK_SECRET_FIELD,
    _email_senders,
    _read_email,
    _read_watch,
    _read_webhook,
    _watch_runs_word,
    take_empty_email_filters,
)
from core.tools._cron_trigger_arguments import WATCH_RUNS_ALWAYS as WATCH_RUNS_ALWAYS
from core.tools._cron_trigger_arguments import WATCH_RUNS_ON_CHANGE as WATCH_RUNS_ON_CHANGE
from core.tools._durations import (
    LATE_LIMITS_FIELD,
    LATE_LIMITS_PARAMETER,
    late_limit_refusal,
    take_late_limits,
)
from core.tools._scheduling_call import _TEMPLATE, _json_object
from core.tools.call_syntax import (
    PLACEHOLDER_WORDS,
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, ToolContractError

JOB_STATUSES = get_args(CronJobStatus)

# Accepted so a requested time zone, paused state or delivery platform reaches
# the handler, which converts, applies or refuses it, and so the handler reports
# ignored late-start limits and webhook secrets. Never advertised.
UNADVERTISED_PARAMETERS: dict[str, Any] = {
    TIMEZONE_FIELD: {"type": "string", "minLength": 1},
    ENABLED_FIELD: {"type": "boolean"},
    LATE_LIMITS_FIELD: LATE_LIMITS_PARAMETER,
    DELIVER_PLATFORM_FIELD: {"type": "string", "minLength": 1},
    WEBHOOK_SECRET_FIELD: {"type": "string", "minLength": 1},
}

_CHANGE_FIELDS = (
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

_LATE_START = (
    "A run that vBot missed, for example while the server was off, starts once, late, and "
    "its Run is told how late it is. To have a late Run skip the instruction, say so in "
    'prompt, for example "Skip this if it starts more than 30 minutes late."'
)


_FIELD_ALIASES = SpellingAliases(
    {
        "id": ("job_id", "cron_id", "task_id", "schedule_id"),
        "event_id": ("event", "calendar_event_id", "calendar_event"),
        "target": (
            "agent_id",
            "agent",
            "agent_name",
            "agent_address",
            "target_agent",
            "target_agent_id",
        ),
        "notification_policy": ("notifications",),
        "working_project": ("working_project_id",),
        "thinking_effort": ("reasoning_effort",),
        "name": ("title", "label", "job_name", "display_name", "task_name"),
        "prompt": ("message", "instruction", "instructions", "task", "text", "content", "goal"),
        "repeat": (
            "repeats",
            "remaining_runs",
            "count",
            "times",
            "runs",
            "max_runs",
            "repeat_count",
            "run_count",
        ),
        TIMEZONE_FIELD: ("tz", "zone", "timezone_name", "iana_timezone"),
    }
)
_ACTION_SYNONYMS = SpellingAliases(
    {
        "create": (
            "add",
            "new",
            "schedule",
            "make",
            "register",
            "create_job",
            "add_job",
            "cron_create",
            "schedule_task",
            "create_task",
            "create_scheduled_task",
        ),
        "list": (
            "get",
            "show",
            "view",
            "ls",
            "read",
            "status",
            "info",
            "details",
            "inspect",
            "runs",
            "history",
            "cron_list",
            "list_jobs",
            "get_job",
            "list_scheduled_tasks",
        ),
        "update": (
            "edit",
            "modify",
            "change",
            "patch",
            "set",
            "reschedule",
            "update_job",
            "update_task",
            "update_scheduled_task",
        ),
        "delete": (
            "remove",
            "rm",
            "del",
            "destroy",
            "drop",
            "unschedule",
            "cron_delete",
            "delete_job",
            "remove_job",
            "delete_task",
            "delete_scheduled_task",
        ),
        "enable": ("resume", "unpause", "activate", "reactivate", "turn_on", "enable_job"),
        "disable": ("pause", "suspend", "deactivate", "turn_off", "disable_job", "pause_job"),
    }
)
# Firing on demand does not exist; "stop" and its kin can mean pausing or deleting.
_RUN_WORDS = frozenset(
    {"run", "runnow", "trigger", "fire", "execute", "invoke", "runjob", "runscheduledtask"}
)
_STOP_WORDS = frozenset({"cancel", "stop", "kill", "end", "halt", "abort", "terminate"})

_WRAPPER_KEYS = frozenset({"job", "data", "cronjob"})
_PAYLOAD_KEYS = frozenset({"payload"})
_ENABLED_KEYS = frozenset({"enabled", "isenabled", "active", "isactive"})
_PAUSED_KEYS = frozenset({"paused", "ispaused", "disabled", "isdisabled", "inactive"})
_STATUS_KEYS = frozenset({"status", "state", "jobstatus"})
_ACTIVE_WORDS = frozenset({"active", "enabled", "enable", "on", "running", "scheduled", "live"})
_PAUSED_WORDS = frozenset(
    {"paused", "pause", "disabled", "disable", "inactive", "off", "stopped", "suspended"}
)
_RECURRING_KEYS = frozenset({"recurring", "isrecurring", "repeating", "recurrent"})
_ONE_SHOT_KEYS = frozenset(
    {"onetime", "oneshot", "once", "runonce", "deleteafterrun", "deleteafterfire"}
)

_DESCRIPTION_KEYS = frozenset({"description", "desc", "summary", "details"})
_PERSISTENCE_KEYS = frozenset({"durable", "persist", "persistent"})
_LIST_ONLY_KEYS = frozenset({"all", "showall"})
SELF_TARGET = "self"
"""The target that names the calling Agent; the handler resolves it."""
_SELF_WORDS = frozenset({"self", "current", "default", "this", "me", "myself", "currentagent"})
_REPEAT_UNLIMITED_WORDS = frozenset({"unlimited", "infinite", "infinity", "forever", "always"})


def _notification_policy_word(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return {
        "all": "all",
        "errors": "errors",
        "errorsonly": "errors",
        "onlyerrors": "errors",
        "muted": "muted",
        "mute": "muted",
        "off": "muted",
        "none": "muted",
    }.get(spelling(value), value)


def normalize_cron_arguments(contract: ToolContract, arguments: Any) -> Any:
    """Return the canonical ``cron`` arguments for one Model call."""
    actions = tuple(contract.input_schema["properties"]["action"]["enum"])
    value = _json_object(arguments)
    if value is None:
        return normalize_call_arguments(contract, arguments)
    try:
        return _normalized_job_call(contract, value, actions)
    except ToolContractError as exc:
        # A conflict can refuse the call before its operation wrappers are flattened.
        wrappers = {"request", "arguments", *_WRAPPER_KEYS, *_PAYLOAD_KEYS, *actions}
        fields = dict(_refused_call_fields(value, wrappers))
        if note := take_late_limits(fields, _LATE_START):
            raise ToolContractError(late_limit_refusal(str(exc), note, REFUSAL_PREFIX)) from exc
        raise


def _refused_call_fields(
    arguments: dict[str, Any], wrappers: set[str], depth: int = 0
) -> Iterator[tuple[str, Any]]:
    for key, item in arguments.items():
        if depth < 8 and spelling(key) in wrappers and (inner := _json_object(item)) is not None:
            yield from _refused_call_fields(inner, wrappers, depth + 1)
        elif not is_placeholder(item):
            yield key, item


def _normalized_job_call(
    contract: ToolContract, value: dict[str, Any], actions: tuple[str, ...]
) -> dict[str, Any]:
    problems = _Problems(REFUSAL_PREFIX, render_call)
    value = _single_operation(contract, value, actions)
    value = _unwrap_job(value, problems)
    normalized = normalize_call_arguments(
        contract,
        value,
        enum_fields=("action", WATCH_RUNS_FIELD, "notification_policy"),
        field_aliases=_FIELD_ALIASES,
        field_normalizers={
            "action": _action_word,
            WATCH_RUNS_FIELD: _watch_runs_word,
            "notification_policy": _notification_policy_word,
            "repeat": _repeat_value,
            "email_from": _email_senders,
        },
        empty_as_omitted=(
            "id",
            "target",
            "name",
            "prompt",
            "schedule",
            TIMEZONE_FIELD,
            WATCH_RUNS_FIELD,
        ),
    )
    if not isinstance(normalized, dict):
        raise ToolContractError("Provide one JSON argument object.")
    late_limits = take_late_limits(normalized, _LATE_START)
    _read_job_fields(normalized, problems, actions)
    if problems.texts or problems.choice:
        # A corrected call must not silently drop what the call also asked for.
        known = set(contract.input_schema["properties"])
        for key in normalized:
            if key not in known:
                problems.add(f'"{key}" is not a parameter.')
    problems.raise_if_any(normalized)
    if late_limits:
        normalized[LATE_LIMITS_FIELD] = late_limits
    return normalized


def _read_job_fields(
    normalized: dict[str, Any], problems: _Problems, actions: tuple[str, ...]
) -> None:
    action = normalized.get("action")
    if "action" in normalized and (
        action is None or isinstance(action, str) and not action.strip()
    ):
        raise ToolContractError(
            f"{REFUSAL_PREFIX}action is {json.dumps(action)}. Choose one of: {', '.join(actions)}."
        )
    if is_placeholder(normalized.get("event_id")):
        normalized.pop("event_id", None)
    if _is_stand_in(normalized.get(WATCH_RUNS_FIELD), PLACEHOLDER_WORDS):
        normalized.pop(WATCH_RUNS_FIELD, None)
    # Before the schedule: an OpenClaw trigger object is no event time.
    _read_watch(normalized, problems)
    if "event_id" in normalized:
        _read_event_schedule(normalized, problems)
    elif normalized.get("action") == "update" and _names_event_offset(normalized):
        # An update of a job at an event may send the new offset alone.
        _read_event_schedule(normalized, problems, bound=False)
    else:
        _read_schedule(normalized, problems)
    status = _read_status(normalized)
    _read_recurrence(normalized, problems)
    _read_session(normalized, problems)
    _read_delivery(normalized, problems)
    _read_webhook(normalized, problems)
    _read_email(normalized)
    include_disabled = _read_extras(normalized)
    _omit_placeholders(normalized, problems)
    _read_action(normalized, problems, status, include_disabled)
    _read_persistence(normalized, problems)
    if normalized.get("action") == "list" and include_disabled is False:
        if normalized.get("status", "active") != "active":
            raise ToolContractError(
                f"{REFUSAL_PREFIX}includeDisabled is false but status requests "
                f'"{normalized["status"]}". Send just the status you want to list.'
            )
        normalized["status"] = "active"


# -- operations and wrappers -------------------------------------------------------------


def _single_operation(
    contract: ToolContract, arguments: dict[str, Any], actions: tuple[str, ...]
) -> dict[str, Any]:
    """Keep one operation: drop inert extra ones, refuse several real ones."""
    operations: list[tuple[str | None, str, dict[str, Any]]] = []
    for name, item in arguments.items():
        found = next((action for action in actions if spelling(action) == spelling(name)), None)
        if found is None:
            continue
        if item is True:
            operations.append((name, found, {}))
            continue
        payload = _json_object(item)
        if payload is not None:
            operations.append((name, found, payload))
    if not operations:
        return arguments
    top_action = arguments.get("action")
    if isinstance(top_action, str) and top_action.strip():
        word = _action_word(top_action)
        same = [operation for operation in operations if spelling(operation[1]) == spelling(word)]
        if not same:
            rest = {
                k: v for k, v in arguments.items() if k not in {key for key, _, _ in operations}
            }
            operations.insert(0, (None, top_action, rest))
    if len(operations) < 2:
        key, action, _payload = operations[0]
        if key is not None and arguments.get(key) is True:
            result = {k: v for k, v in arguments.items() if k != key}
            result.setdefault("action", action)
            return result
        return arguments
    real = [operation for operation in operations if not _inert(operation)]
    if len(real) > 1:
        names = " and ".join(action for _key, action, _payload in real)
        calls = " ".join(_operation_call(contract, operation) for operation in real)
        raise ToolContractError(
            f"{REFUSAL_PREFIX}one call performs one action, but this call asks for {names}. "
            f"Send them as separate calls: {calls}"
        )
    kept = {k: v for k, v in arguments.items() if k not in {key for key, _, _ in operations}}
    key, action, payload = real[0] if real else operations[0]
    if key is None:
        return kept
    kept[key] = payload
    return kept


def _inert(operation: tuple[str | None, str, dict[str, Any]]) -> bool:
    key, action, payload = operation
    if key is None or action == "list":
        return False
    return all(is_placeholder(item) or item in ({}, []) for item in payload.values())


def _operation_call(
    contract: ToolContract, operation: tuple[str | None, str, dict[str, Any]]
) -> str:
    _key, action, payload = operation
    call = {**payload, "action": action}
    try:
        normalized = normalize_cron_arguments(contract, call)
    except ValueError:
        return json.dumps(call, ensure_ascii=False, separators=(",", ":"))
    return render_call(normalized)


def _unwrap_job(arguments: dict[str, Any], problems: _Problems) -> dict[str, Any]:
    """Lift OpenClaw's ``job`` and ``payload`` objects into the call."""
    result = dict(arguments)
    for key in list(result):
        if spelling(key) in _WRAPPER_KEYS:
            inner = _json_object(result[key])
            if inner is not None:
                del result[key]
                _merge(result, inner)
    for key in list(result):
        if spelling(key) in _PAYLOAD_KEYS:
            inner = _json_object(result[key])
            if inner is None:
                continue
            del result[key]
            kind = next(
                (inner.pop(k) for k in list(inner) if spelling(k) in {"kind", "type"}), None
            )
            if kind is not None and spelling(str(kind)) not in _AGENT_TURN_KINDS:
                problems.add(
                    f'a job always runs its prompt as a new Agent Run; payload kind "{kind}" is '
                    "not available, so send the instruction as prompt."
                )
            _merge(result, inner)
    return result


def _merge(outer: dict[str, Any], inner: Mapping[str, Any]) -> None:
    for key, item in inner.items():
        if key in outer and outer[key] != item:
            raise ToolContractError(
                f"{REFUSAL_PREFIX}it gives two different values for {key}; provide one."
            )
        outer[key] = item


def _action_word(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _ACTION_SYNONYMS.get(value, value)


# -- schedule ----------------------------------------------------------------------------


def _read_status(arguments: dict[str, Any]) -> str | None:
    """Read one requested state from the status names and legacy boolean flags."""
    requested: set[str] = set()
    for key in list(arguments):
        word = spelling(key)
        if word not in _ENABLED_KEYS | _PAUSED_KEYS | _STATUS_KEYS:
            continue
        item = arguments.pop(key)
        if is_placeholder(item):
            continue
        if word in _STATUS_KEYS:
            if not isinstance(item, str):
                raise ToolContractError(
                    f"{REFUSAL_PREFIX}status takes one job state: {', '.join(JOB_STATUSES)}."
                )
            state = item.strip().casefold()
            if spelling(state) in _ACTIVE_WORDS:
                state = "active"
            elif spelling(state) in _PAUSED_WORDS:
                state = "paused"
            requested.add(state)
            continue
        flag = coerce_boolean(item)
        if not isinstance(flag, bool):
            raise ToolContractError(f'{REFUSAL_PREFIX}"{key}" must be true or false.')
        enabled = flag if word in _ENABLED_KEYS else not flag
        requested.add("active" if enabled else "paused")
    if len(requested) > 1:
        raise ToolContractError(
            f"{REFUSAL_PREFIX}it gives conflicting job statuses ({', '.join(sorted(requested))}). "
            "Send only the intended status."
        )
    return next(iter(requested), None)


def _read_recurrence(arguments: dict[str, Any], problems: _Problems) -> None:
    """Read ``recurring: false`` and one-shot flags as a single remaining fire."""
    one_shot: list[bool] = []
    for key in list(arguments):
        word = spelling(key)
        if word not in _RECURRING_KEYS | _ONE_SHOT_KEYS:
            continue
        item = arguments.pop(key)
        if is_placeholder(item):
            continue
        flag = coerce_boolean(item)
        if isinstance(flag, bool):
            one_shot.append(flag if word in _ONE_SHOT_KEYS else not flag)
        else:
            raise ToolContractError(
                f"{REFUSAL_PREFIX}{key} must be true or false. Pass schedule and repeat "
                "to specify when the job runs and how many times."
            )
    if len(set(one_shot)) > 1:
        problems.add("it asks for the job to repeat and not to repeat; choose one.")
        return
    if not one_shot:
        return
    schedule = arguments.get("schedule")
    kind = schedule_kind(schedule) if isinstance(schedule, str) else None
    if one_shot[0]:
        if kind == "interval" and isinstance(schedule, str):
            if arguments.get("watch", NO_WATCH) != NO_WATCH or WATCH_RUNS_FIELD in arguments:
                raise ToolContractError(
                    f'{REFUSAL_PREFIX}watch needs a repeating schedule. Keep "{schedule}" '
                    f'with repeat 1 for one watched run, or use "in {schedule.split(" ", 1)[1]}" '
                    "without watch, watch_runs or repeat for one run at that time."
                )
            problems.choose(
                f'the schedule "{schedule}" repeats, but the call asks for a single run:',
                [
                    {"schedule": schedule},
                    {"schedule": "in " + schedule.split(" ", 1)[1], "repeat": OMIT},
                ],
            )
        elif kind != "once":
            if "repeat" in arguments and arguments["repeat"] != 1:
                problems.add("it asks for a single run and for repeat; choose one.")
            arguments["repeat"] = 1
    elif kind == "once":
        problems.add(
            f'the schedule "{schedule}" runs once, but the call asks for a repeating job; '
            'use "every <duration>" or five cron fields.'
        )


def _read_extras(arguments: dict[str, Any]) -> bool | None:
    """Read extra fields, retaining the list dialect's explicit includeDisabled choice."""
    include_disabled = None
    for key in list(arguments):
        word = spelling(key)
        if word in _DESCRIPTION_KEYS:
            item = arguments.pop(key)
            if "name" not in arguments and isinstance(item, str):
                label = item.strip()
                if 0 < len(label) <= 80 and len(label.splitlines()) == 1:
                    arguments["name"] = label
        elif word in {"skill", "skills"}:
            # Hermes can attach Skills to a job independently of its prompt.
            item = arguments.pop(key)
            names = item if isinstance(item, list) else [item]
            if any(name is not None and str(name).strip() for name in names):
                raise ToolContractError(
                    f'{REFUSAL_PREFIX}"{key}" cannot assign Skills to a job. To request a '
                    "Skill available to the target Agent, include $skill-name in the job's prompt."
                )
        elif word == "includedisabled":
            item = arguments.pop(key)
            if is_placeholder(item):
                continue
            flag = coerce_boolean(item)
            if not isinstance(flag, bool):
                raise ToolContractError(f'{REFUSAL_PREFIX}"{key}" must be true or false.')
            if include_disabled is not None and flag != include_disabled:
                raise ToolContractError(
                    f"{REFUSAL_PREFIX}includeDisabled has conflicting values. Send true "
                    "to include all states or false for active jobs only."
                )
            include_disabled = flag
        elif word == "reason" or (
            word in _LIST_ONLY_KEYS and arguments.get("action") in {None, "list"}
        ):
            del arguments[key]
    return include_disabled


def _read_persistence(arguments: dict[str, Any], problems: _Problems) -> None:
    """A job lifetime matters only to an operation that writes job settings."""
    action = arguments.get("action")
    choices = problems.choice[1] if problems.choice else [{}]
    lifetime_irrelevant = all(
        choice.get("action", action) in ("list", "delete", "enable", "disable")
        for choice in choices
    )
    for key in list(arguments):
        if spelling(key) in _PERSISTENCE_KEYS:
            item = arguments.pop(key)
            if (
                not lifetime_irrelevant
                and not is_placeholder(item)
                and coerce_boolean(item) is not True
            ):
                raise ToolContractError(
                    f"{REFUSAL_PREFIX}jobs persist across restarts. Omit {key} only if a "
                    "persistent job is intended."
                )


def _repeat_value(value: Any) -> Any:
    """Keep unlimited dialects inside the advertised integer schema."""
    if value is None or (isinstance(value, str) and spelling(value) in _REPEAT_UNLIMITED_WORDS):
        return 0
    return value


def _omit_placeholders(arguments: dict[str, Any], problems: _Problems) -> None:
    prompt = arguments.get("prompt")
    if prompt is not None and _is_stand_in(prompt, PLACEHOLDER_WORDS) and "id" not in arguments:
        # A job would run the placeholder itself; a corrected call cannot supply the text.
        raise ToolContractError(
            f'{REFUSAL_PREFIX}prompt "{prompt}" is a placeholder. Send the complete '
            "instruction for each run."
        )
    if isinstance(prompt, str) and _TEMPLATE.match(prompt):
        # Dropped, the new instruction the update was meant to set would be lost.
        raise ToolContractError(
            f'{REFUSAL_PREFIX}prompt "{prompt.strip()}" is a stand-in. Send the complete '
            "instruction for each run in its place, or leave prompt out "
            "to keep the job's current one."
        )
    target = arguments.get("target")
    if isinstance(target, str) and _TEMPLATE.match(target):
        # Dropped, the job would run as the calling Agent instead of the one meant.
        default = (
            "keep the job's current target" if "id" in arguments else "run the job as yourself"
        )
        raise ToolContractError(
            f'{REFUSAL_PREFIX}target "{target.strip()}" is a stand-in. Send an existing Agent '
            f"id, or agent@project for a Project member, in its place, or leave target out to "
            f"{default}."
        )
    schedule = arguments.get("schedule")
    if isinstance(schedule, str) and _TEMPLATE.match(schedule) and "id" in arguments:
        raise ToolContractError(
            f'{REFUSAL_PREFIX}schedule "{schedule}" is a stand-in. '
            "Send the schedule as one string or omit it to keep the current schedule."
        )
    for name in ("id", "name", "prompt", "schedule"):
        if name in arguments and _is_stand_in(arguments[name], PLACEHOLDER_WORDS):
            del arguments[name]
    target = arguments.get("target")
    if isinstance(target, str) and spelling(target) in _SELF_WORDS:
        # On update this moves the job to the calling Agent, so it is kept, not dropped.
        arguments["target"] = SELF_TARGET
    elif "target" in arguments and _is_stand_in(target, PLACEHOLDER_WORDS):
        del arguments["target"]
    if TIMEZONE_FIELD in arguments and _is_stand_in(arguments[TIMEZONE_FIELD], PLACEHOLDER_WORDS):
        del arguments[TIMEZONE_FIELD]
    # Project ids are user-chosen. "none" is also an actual Project choice and
    # reasoning level, and notification_policy uses it as a spelling of muted.
    for name in ("working_project", "model", "thinking_effort", "notification_policy"):
        item = arguments.get(name)
        if item is None or isinstance(item, str) and not item.strip():
            arguments.pop(name, None)
        elif name in {"thinking_effort", "notification_policy"} and is_placeholder(
            item, PLACEHOLDER_WORDS - {"none"}
        ):
            del arguments[name]
    repeat = arguments.get("repeat")
    if isinstance(repeat, int) and not isinstance(repeat, bool) and repeat < 0:
        problems.add(
            f"repeat {repeat} is not valid. Choose a positive run count, or 0 for no limit.",
            repeat="<run count, or 0 for no limit>",
        )


def _is_stand_in(value: Any, words: frozenset[str]) -> bool:
    return is_placeholder(value, words) or (isinstance(value, str) and bool(_TEMPLATE.match(value)))


# -- action --------------------------------------------------------------------------------


def _read_action(
    arguments: dict[str, Any],
    problems: _Problems,
    status: str | None,
    include_disabled: bool | None,
) -> None:
    """Infer a missing action and settle calls whose fields do not fit their action."""
    action = arguments.get("action")
    job_id = arguments.get("id")
    clears = take_empty_email_filters(arguments)
    changes = [name for name in _CHANGE_FIELDS if name in arguments]
    if action is None:
        if "prompt" in arguments or "schedule" in arguments:
            action = "update" if job_id is not None else "create"
        elif not (set(changes) - {"event_id"}) and (
            include_disabled is not None or (job_id is not None and status is not None)
        ):
            action = "list"
            if job_id is not None and status in ("active", "paused") and include_disabled is None:
                problems.choose(
                    "with a job id, status can filter the list or change the job. Choose one:",
                    [{"action": "list"}, {"action": "update", **clears}],
                )
        elif job_id is not None and changes:
            action = "update"
        elif job_id is not None and clears:
            problems.choose(
                "empty email filters could be unused fields or a request to clear them. "
                "Choose one:",
                [{"action": "list"}, {"action": "update", **clears}],
            )
            return
        elif job_id is not None:
            _refuse_bare_id(job_id, problems)
            return
        else:
            action = "list"
        arguments["action"] = action
    if action == "update":
        arguments.update(clears)
    if not isinstance(action, str):
        return
    if include_disabled is not None and action != "list":
        raise ToolContractError(
            f"{REFUSAL_PREFIX}includeDisabled filters list results. {action} cannot use it as "
            "a condition. Use list to check the matching jobs first."
        )
    if status is not None:
        if action in ("list", "delete"):
            if status not in JOB_STATUSES:
                raise ToolContractError(
                    f'{REFUSAL_PREFIX}unknown job status "{status}". Choose one of '
                    f"{', '.join(JOB_STATUSES)}, or omit status to list all."
                )
            arguments["status"] = status
            if action == "delete":
                inspect = render_call(
                    {
                        key: arguments[key]
                        for key in ("id", "event_id", "status")
                        if key in arguments
                    },
                    action="list",
                )
                raise ToolContractError(
                    f"{REFUSAL_PREFIX}delete cannot test a job's status. Check the job with "
                    f"{inspect} before deciding whether to delete it."
                )
        elif status in ("active", "paused"):
            arguments[ENABLED_FIELD] = status == "active"
            changes.append(ENABLED_FIELD)
        else:
            problems.add(
                f'status "{status}" cannot be set: a job is enabled or paused, and delete '
                "removes it."
            )
    word = spelling(action)
    if word in _RUN_WORDS:
        problems.choose(
            "a saved job cannot run on demand. To run an instruction once right away, create a "
            "one-time job:",
            [
                {
                    "action": "create",
                    "id": OMIT,
                    "prompt": arguments.get("prompt", "<the job's prompt from list>"),
                    "schedule": "in 1m",
                    "repeat": OMIT,
                }
            ],
        )
        return
    if word in _STOP_WORDS:
        _refuse_stop(job_id, problems)
        return
    if action in {"enable", "disable"} and [name for name in changes if name != ENABLED_FIELD]:
        # Resume or pause while changing the job: one update does both.
        enabled = action == "enable"
        if arguments.get(ENABLED_FIELD, enabled) != enabled:
            problems.add(f"it asks to {action} the job and sets the opposite state; choose one.")
        arguments["action"] = "update"
        arguments[ENABLED_FIELD] = enabled
    elif action in {"enable", "disable"} and ENABLED_FIELD in arguments:
        if arguments.pop(ENABLED_FIELD) != (action == "enable"):
            problems.add(f"it asks to {action} the job and sets the opposite state; choose one.")
    elif action == "create" and arguments.get(ENABLED_FIELD) is True:
        # New jobs start enabled.
        del arguments[ENABLED_FIELD]
    if action == "create" and job_id is not None:
        problems.choose(
            "create makes a new job and assigns its id, so it takes no id. To change job "
            f'"{job_id}", use update; to make a new job, omit id:',
            [{"action": "update"}, {"id": OMIT}],
        )
    elif (
        action == "update" and job_id is None and "prompt" in arguments and "schedule" in arguments
    ):
        problems.choose(
            "update changes an existing job and needs its id from list; to make a new job, "
            "use create:",
            [{"action": "create"}],
        )
    elif action == "list":
        extra = [name for name in changes if name not in {ENABLED_FIELD, "event_id"}]
        arguments.pop(TIMEZONE_FIELD, None)
        if extra:
            text = (
                "list selects jobs by id, event_id or status. It takes no "
                + ", ".join(extra)
                + ". To show jobs, leave them out"
            )
            alternatives: list[dict[str, Any]] = [dict.fromkeys(extra, OMIT)]
            if job_id is not None:
                text += f'; to change job "{job_id}", use update'
                alternatives.append({"action": "update"})
            elif "prompt" in arguments:
                text += "; to make a job, use create"
                alternatives.append({"action": "create"})
            problems.choose(text + ":", alternatives)
    elif action == "delete":
        arguments.pop(TIMEZONE_FIELD, None)
        if changes:
            problems.choose(
                "delete removes the job, so it takes no " + ", ".join(changes) + ". Either delete "
                "it or change it:",
                [dict.fromkeys(changes, OMIT), {"action": "update"}],
            )


def _refuse_bare_id(job_id: Any, problems: _Problems) -> None:
    problems.choose(
        f'it names job "{job_id}" but no action. Choose one:',
        [{"action": name} for name in ("delete", "disable", "enable", "list")],
    )


def _refuse_stop(job_id: Any, problems: _Problems) -> None:
    identifier = job_id if job_id is not None else "<job id from list>"
    problems.choose(
        "stopping a job can mean pausing it (enable resumes it) or deleting it:",
        [
            {"action": "disable", "id": identifier},
            {"action": "delete", "id": identifier},
        ],
    )


__all__ = [
    "CLOCK_SCHEDULE",
    "CURRENT_SESSION",
    "DEDICATED_SESSION",
    "DELIVERY_CHOICES",
    "DELIVER_PLATFORM_FIELD",
    "ENABLED_FIELD",
    "EVENT_REPEAT_REFUSAL",
    "EVENT_TIME_STAND_IN",
    "HERE",
    "JOB_STATUSES",
    "NEW_SESSION",
    "NO_WATCH",
    "SELF_TARGET",
    "CronCallRefusedError",
    "OMIT",
    "REFUSAL_PREFIX",
    "TIMEZONE_FIELD",
    "UNADVERTISED_PARAMETERS",
    "WATCH_STAND_IN",
    "WEBHOOK_SCHEDULE",
    "WEBHOOK_SECRET_FIELD",
    "ambiguous_event_time",
    "event_time_readings",
    "normalize_cron_arguments",
    "take_empty_email_filters",
    "pinned_session_choice",
    "refusal",
    "render_call",
    "schedule_kind",
]
