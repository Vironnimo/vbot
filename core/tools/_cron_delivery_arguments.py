"""Read Session and delivery choices before resolving a cron target."""

from __future__ import annotations

from typing import Any

from core.sessions import SESSION_ID_PATTERN
from core.tools._cron_call import (
    REFUSAL_PREFIX,
    _Problems,
    _set_field,
)
from core.tools._scheduling_call import _TEMPLATE, _json_object
from core.tools.call_syntax import (
    is_placeholder,
    spelling,
)
from core.tools.contracts import ToolContractError

CURRENT_SESSION = "current"
"""The ``session`` that names the calling Session; the handler resolves it."""
DEDICATED_SESSION = "dedicated"
"""The first run starts the job's own Session; later runs reuse it."""
NEW_SESSION = "new"
"""The ``session`` that starts each run in a new Session."""

DELIVER_PLATFORM_FIELD = "deliver_platform"
"""The platform a ``deliver`` value named; "here" holds only in a chat on it."""

HERE = "here"
DELIVERY_CHOICES = (HERE, "app", "none")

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
