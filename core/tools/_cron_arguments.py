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
import re
from collections.abc import Iterator, Mapping
from typing import Any, get_args

from core.automation.cron import CronJobStatus
from core.sessions import SESSION_ID_PATTERN
from core.tools._argument_repair import coerce_boolean
from core.tools._cron_call import (
    ENABLED_FIELD,
    OMIT,
    REFUSAL_PREFIX,
    TIMEZONE_FIELD,
    CronCallRefusedError,
    _Problems,
    _set_field,
    refusal,
    render_call,
)
from core.tools._cron_schedule_arguments import (
    _AGENT_TURN_KINDS,
    CLOCK_SCHEDULE,
    EMAIL_SCHEDULE,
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
from core.tools._durations import (
    LATE_LIMITS_FIELD,
    LATE_LIMITS_PARAMETER,
    late_limit_refusal,
    take_late_limits,
)
from core.tools.call_syntax import (
    PLACEHOLDER_WORDS,
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, ToolContractError

CURRENT_SESSION = "current"
"""The ``session`` that names the calling Session; the handler resolves it."""
DEDICATED_SESSION = "dedicated"
"""The first run starts the job's own Session; later runs reuse it."""
NEW_SESSION = "new"
"""The ``session`` that starts each run in a new Session."""
NO_WATCH = "none"
"""The ``watch`` that stops watching on update; on create it is the default."""
WATCH_RUNS_FIELD = "watch_runs"
WATCH_RUNS_ON_CHANGE = "on_change"
WATCH_RUNS_ALWAYS = "always"
DELIVER_PLATFORM_FIELD = "deliver_platform"
"""The platform a ``deliver`` value named; "here" holds only in a chat on it."""
WEBHOOK_SECRET_FIELD = "webhook_secret_name"
"""The field a webhook call sent its own secret in; vBot makes the secret, so it has no effect."""
HERE = "here"
DELIVERY_CHOICES = (HERE, "app", "none")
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
    "working_project",
    "model",
    "thinking_effort",
    "deliver",
    "notification_policy",
    "watch",
    WATCH_RUNS_FIELD,
    "email_channel",
    "email_from",
    "email_subject",
    ENABLED_FIELD,
)
_LATE_START = (
    "A run that vBot missed, for example while the server was off, starts once, late, and "
    "its Run is told how late it is. To have a late Run skip the instruction, say so in "
    'prompt, for example "Skip this if it starts more than 30 minutes late."'
)
_TEMPLATE = re.compile(r"^\s*<[^<>]+>\s*$")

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
_SESSION_KEYS = frozenset({"sessionid", "session", "sessionkey", "sessiontarget"})
_FRESH_SESSION_WORDS = frozenset(
    {"new", "fresh", "isolated", "auto", "default", "newsession", "separate"}
)
# OpenClaw's "main" Session is the conversation the job was made in.
_CURRENT_SESSION_WORDS = frozenset(
    {
        "current",
        "this",
        "here",
        "main",
        "self",
        "currentsession",
        "thissession",
        "conversation",
        "thisconversation",
    }
)
_RESERVED_SESSION_WORDS = (
    _CURRENT_SESSION_WORDS | _FRESH_SESSION_WORDS | {"same", DEDICATED_SESSION}
)
_DELIVERY_KEYS = frozenset(
    {"deliver", "delivery", "deliverto", "notify", "notifyoncompletion", "notifyuser", "announce"}
)
_HERE_WORDS = frozenset(
    {
        "here",
        "origin",
        "chat",
        "thischat",
        "this",
        "current",
        "same",
        "reply",
        "conversation",
        "source",
        "last",
        "announce",
        "user",
        "true",
        "yes",
        "on",
    }
)
_APP_WORDS = frozenset({"app", "vbot", "desktop", "notification", "webui", "inbox"})
_NO_DELIVERY_WORDS = frozenset({"none", "local", "off", "silent", "false", "no", "nowhere"})
_PLATFORM_WORDS = frozenset({"telegram", "discord", "slack", "mattermost", "whatsapp"})
_DELIVERY_FORMS = (
    "A job delivers each run's answer to this conversation (here), to vBot (app) or nowhere (none):"
)
_WATCH_KEYS = frozenset({"watch", "monitor"})
_WATCH_URL_KEYS = frozenset({"watchurl", "monitorurl", "checkurl"})
_WATCH_COMMAND_KEYS = frozenset({"watchcommand", "monitorcommand", "checkcommand", "watchcmd"})
_NO_WATCH_WORDS = frozenset({"none", "off", "nowatch", "false", "no"})
# Hermes script gates and script-only jobs; an OpenClaw trigger object carries its script.
_SCRIPT_KEYS = frozenset({"script", "monitorscript", "watchscript", "triggerscript", "noagent"})
_SCRIPT_TRIGGER_KEYS = frozenset({"trigger"})
WATCH_STAND_IN = "<command or URL to check>"
_URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
# Hermes webhook routes filter events and carry their own secret.
_WEBHOOK_FILTER_KEYS = frozenset(
    {"events", "eventtypes", "eventfilter", "eventfilters", "filter", "filters"}
)
_WEBHOOK_SECRET_KEYS = frozenset(
    {
        "secret",
        "token",
        "webhooksecret",
        "hmacsecret",
        "signingsecret",
        "webhooktoken",
        "hooktoken",
    }
)
# Names of an email job's fields, read only next to schedule "email".
_EMAIL_FIELD_KEYS = {
    "email_channel": frozenset(
        {"emailchannel", "emailchannelid", "channel", "channelid", "mailbox", "inbox", "account"}
    ),
    "email_from": frozenset(
        {"emailfrom", "from", "sender", "senders", "fromaddress", "emailsenders", "fromfilter"}
    ),
    "email_subject": frozenset(
        {"emailsubject", "subject", "subjectcontains", "subjectfilter", "emailsubjectcontains"}
    ),
}
_EMAIL_SEPARATORS = re.compile(r"[\s,;]+")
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
    problems = _Problems()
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


_WATCH_RUNS_SYNONYMS = {
    **dict.fromkeys(("always", "every", "everytime", "everyrun", "each", "eachrun"), "always"),
    **dict.fromkeys(("onchange", "change", "changed", "changes", "onlyonchange"), "on_change"),
}


def _watch_runs_word(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _WATCH_RUNS_SYNONYMS.get(spelling(value), value)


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
            problems.choose(
                f'the schedule "{schedule}" repeats, but the call asks for a single run:',
                [{"schedule": schedule}, {"schedule": "in " + schedule.split(" ", 1)[1]}],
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


def pinned_session_choice(session_id: str) -> str:
    """Make a literal Session id that also names a mode safe to send back."""
    if spelling(session_id) in _RESERVED_SESSION_WORDS or is_placeholder(session_id):
        return f"id:{session_id}"
    return session_id


def _read_session(arguments: dict[str, Any], problems: _Problems) -> None:
    """Read Session choices as ``current``, ``dedicated``, ``new`` or a Session id."""
    for key in list(arguments):
        if spelling(key) not in _SESSION_KEYS:
            continue
        item = arguments.pop(key)
        if isinstance(item, str) and spelling(item) == "same":
            raise ToolContractError(
                f'{REFUSAL_PREFIX}session "same" has two meanings. Use "current" for this '
                'conversation or "dedicated" for a separate Session the job reuses.'
            )
        if isinstance(item, str) and item.strip().casefold().startswith("id:"):
            session_id = item.strip()[3:].strip()
            if not SESSION_ID_PATTERN.fullmatch(session_id):
                raise ToolContractError(f"{REFUSAL_PREFIX}supply a valid Session id after id:.")
            value = f"id:{session_id}"
        elif isinstance(item, str) and spelling(item) in _CURRENT_SESSION_WORDS:
            value = CURRENT_SESSION
        elif isinstance(item, str) and spelling(item) == DEDICATED_SESSION:
            value = DEDICATED_SESSION
        elif is_placeholder(item):
            continue
        elif isinstance(item, str) and spelling(item) in _FRESH_SESSION_WORDS:
            value = NEW_SESSION
        elif isinstance(item, str) and not _TEMPLATE.match(item):
            value = item.strip()
        else:
            raise ToolContractError(
                f'{REFUSAL_PREFIX}"{key}" takes current, dedicated, new or a Session id. '
                "Send the intended Session choice."
            )
        _set_field(arguments, "session", value, problems)


def _read_delivery(arguments: dict[str, Any], problems: _Problems) -> None:
    """Read delivery requests as ``here``, ``app`` or ``none``."""
    for key in list(arguments):
        if spelling(key) not in _DELIVERY_KEYS:
            continue
        choice = _delivery_choice(arguments.pop(key), problems)
        if choice is None:
            continue
        word, platform = choice
        _set_field(arguments, "deliver", word, problems)
        if platform is not None:
            _set_field(arguments, DELIVER_PLATFORM_FIELD, platform, problems)


def _delivery_choice(item: Any, problems: _Problems) -> tuple[str, str | None] | None:
    """The delivery a value asks for, with the platform it names; None asks for nothing."""
    request = _json_object(item)
    if request is not None:
        # OpenClaw: {"mode": "announce" | "none", "channel": ..., "to": ...}.
        fields = {spelling(name): value for name, value in request.items()}
        if fields.keys() - {"mode", "to", "target", "chatid", "channel"}:
            raise ToolContractError(
                f"{REFUSAL_PREFIX}this delivery object contains unsupported fields. "
                "Choose deliver here, app or none for the intended destination."
            )
        mode = fields.get("mode")
        chosen = HERE
        if mode is not None:
            word = spelling(mode) if isinstance(mode, str) else ""
            if word in _NO_DELIVERY_WORDS:
                chosen = "none"
            elif word in _APP_WORDS:
                chosen = "app"
            elif word not in _HERE_WORDS and not is_placeholder(mode):
                _refuse_delivery(str(mode), problems)
                return None
        if chosen != HERE:
            # The Channel and chat route are inactive when delivery is off or app-only.
            return chosen, None
        chat = next(
            (
                fields[name]
                for name in ("to", "target", "chatid")
                if not is_placeholder(fields.get(name))
            ),
            None,
        )
        if not is_placeholder(chat):
            _refuse_other_chat(f"{fields.get('channel', '')}:{chat}".lstrip(":"), problems)
            return None
        channel = fields.get("channel")
        item = HERE if is_placeholder(channel) else channel
    if isinstance(item, bool):
        return (HERE if item else "none"), None
    if not isinstance(item, str):
        if item is not None:
            _refuse_delivery(str(item), problems)
        return None
    word = spelling(item)
    for choice, words in ((HERE, _HERE_WORDS), ("app", _APP_WORDS), ("none", _NO_DELIVERY_WORDS)):
        if word in words:
            return choice, None
    if word in _PLATFORM_WORDS:
        return HERE, word
    if is_placeholder(item):
        return None
    platform, separator, _chat = item.partition(":")
    if separator and spelling(platform) in _PLATFORM_WORDS:
        _refuse_other_chat(item, problems)
    else:
        _refuse_delivery(item, problems)
    return None


def _refuse_other_chat(chat: str, problems: _Problems) -> None:
    problems.choose(
        f'deliver "{chat}" names another chat. {_DELIVERY_FORMS}',
        [{"deliver": HERE}, {"deliver": "app"}],
    )


def _refuse_delivery(item: str, problems: _Problems) -> None:
    problems.choose(
        f'deliver "{item}" is not a delivery target. {_DELIVERY_FORMS}',
        [{"deliver": choice} for choice in DELIVERY_CHOICES],
    )


def _read_watch(arguments: dict[str, Any], problems: _Problems) -> None:
    """Read what a job checks before each run as one ``watch`` string; refuse script gates."""
    for key in list(arguments):
        word = spelling(key)
        if word in _WATCH_KEYS | _WATCH_URL_KEYS | _WATCH_COMMAND_KEYS:
            value = _watch_value(
                key, arguments.pop(key), arguments, problems, url=word in _WATCH_URL_KEYS
            )
            if value is not None:
                _set_field(arguments, "watch", value, problems)
        elif word in _SCRIPT_KEYS or (
            word in _SCRIPT_TRIGGER_KEYS
            and "script" in map(spelling, _json_object(arguments[key]) or {})
        ):
            item = arguments.pop(key)
            if is_placeholder(item) or (word == "noagent" and coerce_boolean(item) is False):
                continue
            problems.add(
                f'"{key}" is not available: a job runs no script of its own and always runs its '
                "prompt. watch checks a command or URL before each run and gives the run its "
                'output; with watch_runs "always" every run starts with it.',
                watch=WATCH_STAND_IN,
                watch_runs=WATCH_RUNS_ALWAYS,
            )


def _watch_value(
    key: str, item: Any, arguments: dict[str, Any], problems: _Problems, *, url: bool
) -> str | None:
    """The ``watch`` string a value asks for; None asks for nothing."""
    request = _json_object(item)
    if request is not None:
        # The RPC and stored shape: {"command": ...} or {"url": ...}.
        fields = {spelling(name): value for name, value in request.items()}
        if fields.keys() - {"command", "url", "always"}:
            raise ToolContractError(
                f"{REFUSAL_PREFIX}this watch contains unsupported fields. Pass watch as one "
                "command or HTTP(S) URL and use watch_runs to choose when the job runs."
            )
        if "always" in fields and fields["always"] is not None:
            always = coerce_boolean(fields["always"])
            if not isinstance(always, bool):
                raise ToolContractError(f"{REFUSAL_PREFIX}watch.always must be true or false.")
            mode = WATCH_RUNS_ALWAYS if always else WATCH_RUNS_ON_CHANGE
            if WATCH_RUNS_FIELD in arguments and arguments[WATCH_RUNS_FIELD] != mode:
                raise ToolContractError(
                    f"{REFUSAL_PREFIX}watch.always and watch_runs disagree. "
                    "Choose one watch_runs mode."
                )
            arguments[WATCH_RUNS_FIELD] = mode
        found = [(name, fields[name]) for name in ("command", "url") if name in fields]
        if len(found) != 1 or not isinstance(found[0][1], str):
            problems.add(
                "watch takes one string: a command, or an http(s) URL.", watch=WATCH_STAND_IN
            )
            return None
        kind, item = found[0]
        if (url and kind != "url") or (spelling(key) in _WATCH_COMMAND_KEYS and kind != "command"):
            raise ToolContractError(
                f"{REFUSAL_PREFIX}{key} conflicts with its nested {kind} field. "
                "Pass one watch target as a command or HTTP(S) URL."
            )
        url = kind == "url"
    if item is False or (isinstance(item, str) and spelling(item) in _NO_WATCH_WORDS):
        return NO_WATCH
    if is_placeholder(item):
        return None
    if not isinstance(item, str):
        problems.add("watch takes one string: a command, or an http(s) URL.", watch=WATCH_STAND_IN)
        return None
    if _TEMPLATE.match(item):
        # Dropped, the watch the call was meant to set would be lost; run, it would fail.
        raise ToolContractError(
            f'{REFUSAL_PREFIX}{key} "{item.strip()}" is a stand-in. Send the command or '
            "http(s) URL to check in its place, or leave watch out."
        )
    text = item.strip()
    if url:
        scheme = _URL_SCHEME.match(text)
        if scheme is None or re.fullmatch(r"[0-9]+(?:[/#?].*)?", text[scheme.end() :]):
            text = "https://" + text
        if not re.fullmatch(r"https?://\S+", text, re.IGNORECASE):
            raise ToolContractError(
                f"{REFUSAL_PREFIX}{key} names a URL. Pass a single HTTP(S) address to watch."
            )
    elif (request is not None or spelling(key) in _WATCH_COMMAND_KEYS) and re.fullmatch(
        r"https?://\S+", text, re.IGNORECASE
    ):
        raise ToolContractError(
            f"{REFUSAL_PREFIX}watch names a command but contains only a URL. Pass the URL as "
            "watch to fetch it, or supply the command to run."
        )
    return text


def _read_webhook(arguments: dict[str, Any], problems: _Problems) -> None:
    """Settle the event filter and secret a webhook route of another harness brings along."""
    if arguments.get("schedule") != WEBHOOK_SCHEDULE:
        return
    for key in list(arguments):
        word = spelling(key)
        if word in _WEBHOOK_FILTER_KEYS:
            item = arguments.pop(key)
            if is_placeholder(item) or item in ([], {}):
                continue
            # Dropped, the job would run for every event the call meant to filter out.
            problems.add(
                f'"{key}" is not available: every request that proves the job\'s secret starts '
                "a run, and the run sees the request's headers, such as X-GitHub-Event. To act "
                "on some events only, name them in prompt."
            )
        elif word in _WEBHOOK_SECRET_KEYS:
            item = arguments.pop(key)
            if not is_placeholder(item):
                arguments[WEBHOOK_SECRET_FIELD] = key


def _email_senders(item: Any) -> Any:
    if not isinstance(item, str):
        return item
    if not item.strip():
        return None
    if item.lstrip().startswith("["):
        try:
            return json.loads(item)
        except ValueError:
            return item
    senders = [part for part in _EMAIL_SEPARATORS.split(item) if part]
    return senders or item


def _read_email(arguments: dict[str, Any]) -> None:
    """Read an email job's fields under the names other harnesses and Models use.

    Short names such as ``channel`` or ``from`` count only next to schedule
    ``email``; senders sent as one text are split at commas and spaces.
    """
    email_job = arguments.get("schedule") == EMAIL_SCHEDULE
    choices: dict[str, Any] = {}
    for key in list(arguments):
        word = spelling(key)
        for name, words in _EMAIL_FIELD_KEYS.items():
            if key == name or (word in words and (email_job or word == spelling(name))):
                item = arguments.pop(key)
                if name == "email_from":
                    item = _email_senders(item)
                if item is None or isinstance(item, str) and item and not item.strip():
                    break
                if name == "email_channel" and item == "":
                    break
                if name in choices and choices[name] != item:
                    raise ToolContractError(
                        f"{REFUSAL_PREFIX}it gives two different values for {name}. "
                        f"Pass the intended value once as {name}."
                    )
                choices[name] = item
                break
    arguments.update(choices)


def take_empty_email_filters(arguments: dict[str, Any]) -> dict[str, Any]:
    """Separate optional-field padding from an email update's two clearing values."""
    return {
        key: arguments.pop(key)
        for key, clear in (("email_from", []), ("email_subject", ""))
        if arguments.get(key) == clear
    }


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


# -- helpers --------------------------------------------------------------------------------


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            loaded = json.loads(value)
        except ValueError:
            return None
        return loaded if isinstance(loaded, dict) else None
    return None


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
