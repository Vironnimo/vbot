"""Read watch gates, webhook settings and email triggers on a cron call."""

from __future__ import annotations

import json
import re
from typing import Any

from core.tools._argument_repair import coerce_boolean
from core.tools._cron_call import (
    REFUSAL_PREFIX,
    _Problems,
    _set_field,
)
from core.tools._cron_schedule_arguments import (
    EMAIL_SCHEDULE,
    WEBHOOK_SCHEDULE,
)
from core.tools._scheduling_call import _TEMPLATE, _json_object
from core.tools.call_syntax import (
    is_placeholder,
    spelling,
)
from core.tools.contracts import ToolContractError

NO_WATCH = "none"
"""The ``watch`` that stops watching on update; on create it is the default."""
WATCH_RUNS_FIELD = "watch_runs"
WATCH_RUNS_ON_CHANGE = "on_change"
WATCH_RUNS_ALWAYS = "always"

WEBHOOK_SECRET_FIELD = "webhook_secret_name"
"""The field a webhook call sent its own secret in; vBot makes the secret, so it has no effect."""

# Which mails start the runs of a job on schedule email.
EMAIL_FIELDS = ("email_channel", "email_from", "email_subject")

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

_WATCH_RUNS_SYNONYMS = {
    **dict.fromkeys(("always", "every", "everytime", "everyrun", "each", "eachrun"), "always"),
    **dict.fromkeys(("onchange", "change", "changed", "changes", "onlyonchange"), "on_change"),
}


def _watch_runs_word(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _WATCH_RUNS_SYNONYMS.get(spelling(value), value)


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
