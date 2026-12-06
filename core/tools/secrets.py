"""The ``secrets`` Tool: an Agent lists, requests and generates Secrets.

Values never reach the Agent. ``request`` asks the user through
:class:`core.secrets.requests.SecretRequests` and waits; ``generate`` stores a
random password the Agent then uses by reference.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING, Any, Final

from core.projects.address import format_agent_address
from core.runs import RunKind
from core.secrets.agent_secrets import (
    DEFAULT_PASSWORD_SYMBOLS,
    AgentSecret,
    SecretField,
    SecretNameInUseError,
    SecretRecordError,
    normalize_secret_name,
)
from core.secrets.commands import secret_command_example
from core.secrets.requests import REQUEST_TIMEOUT_SECONDS, SecretRequestRefusedError
from core.secrets.sources import SourceStatus
from core.sessions import SessionAddress
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments, spelling
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolRegistry,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger
from core.utils.workers import OwnerWorkerPools

_SECRET_RECORD = OwnerWorkerPools[str](name="secret_record", max_workers=1)

if TYPE_CHECKING:
    from core.secrets.agent_secrets import AgentSecrets, Lifetime, SecretKind
    from core.secrets.requests import SecretRequests
    from core.tools.tools import ToolPromptBlockRegistry

_LOGGER = get_logger("tools.secrets")

SECRETS_TOOL_NAME: Final = "secrets"
# Reasons for every sentence: ``.vorch/domain-maps/secrets.md`` -> Agent-facing text.
SECRETS_TOOL_DESCRIPTION: Final = (
    "Manage Secrets: passwords, API keys and other values you use by reference without "
    "seeing them. When a task needs such a value you do not have, request it here instead "
    "of asking the user to write it in the chat."
)
SECRETS_TOOL_PARAMETERS: Final[JsonObject] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["list", "request", "generate"],
            "description": (
                "request asks the user for a value and waits up to 10 minutes where forms are "
                "available. An answered request can replace a Secret you hold directly. "
                "generate stores a random password under a new name."
            ),
        },
        "name": {
            "type": "string",
            "description": "Required for request and generate, such as GITHUB or STRIPE_API_KEY.",
        },
        "kind": {
            "type": "string",
            "enum": ["token", "login", "text"],
            "description": (
                "For request: token for one key or code, login for a username and password, "
                "text for multi-line values such as an SSH key. Omit for token."
            ),
        },
        "description": {
            "type": "string",
            "description": (
                "For request and generate: what the Secret is for, shown to the user, such as "
                "GitHub account for pushing to vbot."
            ),
        },
        "lifetime": {
            "type": "string",
            "enum": ["session", "permanent", "once"],
            "description": (
                "For generate, omit for permanent or use session to keep the password until "
                "this session ends. For request, omit for session or suggest permanent or "
                "once (one use). The user decides."
            ),
        },
        "username": {
            "type": "string",
            "description": "For generate: the account's username or email. Omit if it has none.",
        },
        "length": {
            "type": "integer",
            "minimum": 8,
            "maximum": 128,
            "default": 24,
            "description": "Password length for generate. Omit for 24 characters.",
        },
        "symbols": {
            "type": "string",
            "description": (
                'For generate, pass permitted printable ASCII symbols without spaces. Use "" '
                "for letters and digits only. Omit to allow common ASCII symbols."
            ),
        },
    },
    "required": ["action"],
}
SECRETS_TOOL_SUMMARY: Final = "Use passwords and API keys without seeing them."

_ACTIONS: Final = {
    "list": "list",
    "show": "list",
    "get": "list",
    "request": "request",
    "ask": "request",
    "generate": "generate",
}
_KINDS: Final[dict[str, SecretKind]] = {
    "token": "token",
    "key": "token",
    "api_key": "token",
    "apikey": "token",
    "code": "token",
    "login": "login",
    "password": "login",
    "account": "login",
    "credentials": "login",
    "text": "text",
    "multiline": "text",
    "ssh_key": "text",
    "note": "text",
}
_LIFETIMES: Final[dict[str, Lifetime]] = {
    "session": "session",
    "temporary": "session",
    "permanent": "permanent",
    "persistent": "permanent",
    "forever": "permanent",
    "once": "once",
    "one_time": "once",
    "onetime": "once",
    "single_use": "once",
}
_ALIASES: Final = SpellingAliases(
    {
        "name": ("secret", "secret_name", "key"),
        "kind": ("type",),
        "description": ("reason", "purpose"),
        "username": ("user", "email", "login"),
    }
)
_SINK_TEXT: Final = {
    "environment": "shell env_keys",
    "terminal": "terminal input",
    "files": "file contents",
    "typing": "typed text",
    "external_tools": "external Tool arguments",
}
_LIFETIME_TEXT: Final = {
    "session": "this session",
    "once": "one use, this session",
}
SECRET_USE_HINT: Final = (
    "Write a reference where the value belongs; vBot puts the value there, and output shows "
    "it to you as the reference."
)
_REQUEST_DECLINED: Final = (
    "The user declined the Secret request. Continue without it or ask how to proceed."
)
_REQUEST_EXPIRED: Final = (
    f"The Secret request expired after {int(REQUEST_TIMEOUT_SECONDS // 60)} minutes without "
    "an answer. No Secret was provided."
)
_REQUEST_PRIVATE_CHAT: Final = "No Secret was requested. This private chat cannot show a form."
_REQUEST_WEBUI_HINT: Final = "Ask the user to open this Session in the WebUI and use /secret there."
_REQUEST_OUTSIDE_FORM: Final = f"No Secret was requested. {_REQUEST_WEBUI_HINT}"
_REQUEST_UNATTENDED: Final = (
    "No Secret was requested. Nobody can answer in this run. Report what you need so the user "
    "can give it in this Session through the WebUI."
)
_ATTENDED_RUN_KINDS: Final = frozenset({RunKind.USER, RunKind.LIVE})
# Reasons for every sentence: ``.vorch/domain-maps/secrets.md`` -> Agent-facing text.
SECRETS_PROMPT_BLOCK_HEAD: Final = (
    "## Secrets\n\n"
    "You can use these Secrets without seeing their values. Write a reference such as "
    "{{secret:NAME.field}} where the value belongs, in the places listed for each Secret; "
    "vBot inserts the value there. Tool output shows values as their references. "
    "To write the text {{secret:NAME}} itself, such as in documentation, write "
    "{{!secret:NAME}}."
)
SECRETS_CATALOG_TITLE: Final = "Secrets"


def register_secrets_tool(
    registry: ToolRegistry,
    secrets: AgentSecrets,
    requests: SecretRequests,
    prompt_blocks: ToolPromptBlockRegistry | None = None,
) -> None:
    """Register ``secrets`` and the ``## Secrets`` block that lists an Agent's Secrets."""
    if prompt_blocks is not None:
        prompt_blocks.register(
            SECRETS_TOOL_NAME, render=lambda context: _render_prompt_block(context, secrets)
        )

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        return await _handle(secrets, requests, context, arguments)

    registry.register(
        SECRETS_TOOL_NAME,
        SECRETS_TOOL_DESCRIPTION,
        SECRETS_TOOL_PARAMETERS,
        handler,
        summary=SECRETS_TOOL_SUMMARY,
        open_input_schema=True,
        argument_normalizer=_prepare_call,
        announce_changes=("parameters.lifetime",),
        result_schema={"type": "object"},
        display=ToolDisplay(summary_builder=_summary),
        family="vbot",
    )


def _render_prompt_block(context: Any, secrets: AgentSecrets) -> Any:
    """The Agent's own Secrets as a catalog; Session Secrets reach it as notes instead."""
    from core.prompts import BlockCatalog, RenderedBlock

    # A Sub-Agent Session has only the Secrets passed to it; its Tool results list them.
    if context.subagent_session:
        return ""
    agent_id = format_agent_address(context.agent.id, context.agent_project_id)
    own = [
        secret
        for secret in secrets.all()
        if secret.session_id is None and agent_id in secret.agents
    ]
    if not own:
        return ""
    entries = tuple((secret.name, secret_line(secret)) for secret in own)
    text = "\n".join([SECRETS_PROMPT_BLOCK_HEAD, *(line for _, line in entries)])
    return RenderedBlock(
        text=text,
        catalog=BlockCatalog(
            title=SECRETS_CATALOG_TITLE,
            entries=entries,
            frame=SECRETS_PROMPT_BLOCK_HEAD,
            entry_fingerprints={s.name: secret_catalog_fingerprint(s) for s in own},
        ),
    )


def secret_catalog_fingerprint(secret: AgentSecret) -> str:
    """Bind a pinned description to this record and its public field and permission display."""
    metadata = secret_line(replace(secret, description=""))
    return hashlib.sha256(
        (secret.id + "\0" + metadata).encode("utf-8", "surrogatepass")
    ).hexdigest()


def secret_line(secret: AgentSecret) -> str:
    """One Secret on one line, as results, the System Prompt block and notes show it."""
    fields = ", ".join(f"{item.name} {_shown(secret, item)}" for item in secret.fields)
    head = f"- {secret.name} ({secret.kind}"
    if secret.lifetime == "until" and secret.expires_at is not None:
        head += f", until {secret.expires_at.isoformat(timespec='minutes')}"
    elif secret.lifetime != "permanent":
        head += f", {_LIFETIME_TEXT[secret.lifetime]}"
    head += ")"
    if secret.description:
        head += f": {secret.description}"
    return f"{head}. {fields}. Usable in: {_usable_in(secret)}."


def _shown(secret: AgentSecret, item: SecretField) -> str:
    """A visible field's value, or a concealed field's reference."""
    if not item.concealed and item.value is not None:
        return item.value
    return secret.reference(item.name)


def _usable_in(secret: AgentSecret) -> str:
    places = []
    for sink in sorted(secret.sinks):
        if sink == "environment":
            variables = ", ".join(secret.environment_names().values())
            places.append(f'shell env_keys ["{secret.name}"] ({variables})')
        else:
            places.append(_SINK_TEXT[sink])
    return ", ".join(places) if places else "nowhere until the user allows a use in Settings"


def _summary(arguments: JsonObject) -> str | None:
    action = _ACTIONS.get(str(arguments.get("action", "")).strip().lower())
    name = arguments.get("name")
    if action is None:
        return None
    if action != "list" and isinstance(name, str) and name.strip():
        return f"{action} {name.strip()}"
    return action


async def _handle(
    secrets: AgentSecrets, requests: SecretRequests, context: ToolContext, arguments: JsonObject
) -> JsonObject:
    action = arguments["action"]
    try:
        if action == "list":
            return tool_success({"content": await _list_text(secrets, context)})
        if action == "request":
            return await _request(secrets, requests, context, arguments)
        return await _generate(secrets, context, arguments)
    except SecretRequestRefusedError as error:
        return tool_failure(error.code, str(error))
    except Exception as error:
        _LOGGER.error(
            "secrets %s failed (agent=%s session=%s error=%s)",
            action,
            context.agent_id,
            context.session_id,
            type(error).__name__,
        )
        recovery = {
            "list": "Could not list the Secrets. Try list again. If it fails, tell the user.",
            "generate": "Could not confirm whether the password was stored. Use list to check "
            "the Secret name before generating another password.",
            "request": "Could not confirm the outcome of the Secret request. Ask the user to "
            "check the form or Settings -> Secrets before requesting it again.",
        }
        return tool_failure("secrets_failed", recovery[action])


@cache
def _syntax_contract() -> ToolContract:
    # Only length needs type repair. Keep other supplied values intact until we know their
    # action, so an object or a number cannot turn into string metadata or a symbol alphabet.
    fields: JsonObject = {key: {} for key in SECRETS_TOOL_PARAMETERS["properties"]}
    fields["length"] = {"type": "integer"}
    return compile_tool_contract(
        name=SECRETS_TOOL_NAME,
        input_schema={"type": "object", "properties": fields},
        require_closed_input=False,
    )


def _word(value: Any, choices: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return choices.get(value.strip().lower().replace("-", "_").replace(" ", "_"), value)
    return value


def _name_spelling(value: Any) -> Any:
    if isinstance(value, str) and value.strip():
        try:
            return normalize_secret_name(value)
        except SecretRecordError:
            pass  # Only actions that use a name need it to be valid.
    return value


def _prepare_call(raw: Any) -> JsonObject:
    try:
        arguments = normalize_call_arguments(
            _syntax_contract(),
            raw,
            field_aliases=_ALIASES,
            field_normalizers={
                "action": lambda v: _word(v, _ACTIONS),
                "kind": lambda v: _word(v, _KINDS),
                "lifetime": lambda v: _word(v, _LIFETIMES),
                "name": _name_spelling,
                "username": lambda v: v.strip() if isinstance(v, str) else v,
                "description": lambda v: v.strip() if isinstance(v, str) else v,
            },
        )
    except ValueError:
        # Shared conflict diagnostics can contain the supplied values.
        raise ToolContractError(
            "Nothing was changed. Use one argument object with a valid Secret name "
            "and one value per parameter. Aliases for the same field must agree."
        ) from None
    if not isinstance(arguments, dict):
        raise ToolContractError(
            "Nothing was changed. Send one JSON object with action and its fields."
        )
    for field in ("name", "kind", "lifetime", "username", "length"):
        if arguments.get(field) in (None, ""):
            arguments.pop(field, None)
    action = arguments.get("action")
    if not isinstance(action, str) or action not in ("list", "request", "generate"):
        raise ToolContractError("Nothing was changed. Set action to list, request or generate.")
    for field in arguments:
        name = spelling(field)
        if name in {
            "value",
            "values",
            "credential",
            "credentials",
            "plaintext",
            "code",
            "pin",
            "pwd",
            "pass",
            "passwd",
            "accesskey",
            "authorization",
            "bearer",
            "otp",
            "totp",
        } or name.endswith(
            ("password", "passphrase", "apikey", "token", "privatekey", "secret", "secretvalue")
        ):
            raise ToolContractError(
                "Nothing was changed. Secret values come from the user through request or from "
                "generate. Send the Secret name without its value."
            )
        if name in {
            "ttl",
            "ttlseconds",
            "ttlminutes",
            "scope",
            "persist",
            "persistent",
            "temporary",
            "permanent",
            "sessiononly",
            "onetime",
            "save",
            "expires",
            "expiresat",
            "expiresin",
            "expiry",
            "expirydate",
            "expiration",
        }:
            raise ToolContractError(
                "Nothing was changed. Request accepts lifetime as session, once or permanent. "
                "For generate, set lifetime to session or permanent."
            )
        if name in {"request", "arguments"}:
            raise ToolContractError(
                "Nothing was changed. Send action and its fields in one object."
            )
    unused = {
        "list": SECRETS_TOOL_PARAMETERS["properties"].keys() - {"action"},
        "request": {"symbols", "length", "username"},
        "generate": set(),
    }
    for field in unused[action]:
        arguments.pop(field, None)
    if arguments.get("description") is None:
        arguments.pop("description", None)
    for field in ("name", "description", "username"):
        if field in arguments and not isinstance(arguments[field], str):
            raise ToolContractError(f"Nothing was changed. Send {field} as text.")
    for field, choices in (("kind", _KINDS), ("lifetime", _LIFETIMES)):
        if field in arguments and arguments[field] not in choices.values():
            options = ", ".join(dict.fromkeys(choices.values()))
            raise ToolContractError(f"Nothing was changed. Set {field} to one of {options}.")
    if action == "generate":
        if arguments.get("lifetime") == "once":
            raise ToolContractError(
                "Nothing was generated. Generate accepts session or permanent. "
                "Use request with lifetime once for a one-use Secret."
            )
        if arguments.get("kind", "login") != "login":
            raise ToolContractError(
                "Nothing was generated. Generate stores a login. Use request for a token or text."
            )
        length = arguments.get("length", 24)
        if type(length) is not int or not 8 <= length <= 128:
            raise ToolContractError(
                "Nothing was generated. Set length to a whole number from 8 to 128."
            )
        symbols = arguments.get("symbols")
        if symbols is None:
            arguments.pop("symbols", None)
        elif isinstance(symbols, bool):
            arguments["symbols"] = DEFAULT_PASSWORD_SYMBOLS if symbols else ""
        elif not isinstance(symbols, str) or any(not "!" <= ch <= "~" for ch in symbols):
            raise ToolContractError(
                "Nothing was generated. Send symbols as printable ASCII characters without spaces. "
                'Use "" for letters and digits only.'
            )
    return arguments


def _has_request_form(context: ToolContext) -> bool:
    surface = context.reply_surface
    if surface is None:
        return context.run_kind in _ATTENDED_RUN_KINDS
    return surface.kind in {"webui", "tui"}


async def _list_text(secrets: AgentSecrets, context: ToolContext) -> str:
    usable = secrets.usable(
        SessionAddress(context.project_id, context.agent_id, context.session_id),
        passed_only=context.subagent_session,
    )
    if not usable:
        surface = context.reply_surface
        if _has_request_form(context) or (surface is not None and surface.kind == "channel"):
            return "You have no Secrets. Use action request to ask the user for one."
        return "You have no Secrets. If you need one, name it and its purpose in your report."
    lines = ["Your Secrets:"]
    names = tuple(
        dict.fromkeys(secret.source.source for secret in usable if secret.source is not None)
    )
    states = dict(
        zip(
            names,
            await asyncio.gather(*(secrets.source_status_async(name) for name in names)),
            strict=True,
        )
    )
    for secret in usable:
        status = states[secret.source.source] if secret.source is not None else None
        lines.extend(await _secret_lines(secrets, secret, status))
    lines.append(SECRET_USE_HINT)
    return "\n".join(lines)


async def _secret_lines(
    secrets: AgentSecrets, secret: AgentSecret, status: SourceStatus | None = None
) -> list[str]:
    lines = [secret_line(secret)]
    if secret.source is not None:
        status = status or await secrets.source_status_async(secret.source.source)
        if status.state != "available":
            lines.append(
                f"  It comes from {secrets.source_label(secret.source.source)}, which is "
                f"{status.state}: ask the user "
                "to unlock it in Settings -> Secrets."
            )
    return lines


def _name(arguments: dict[str, Any], action: str) -> str | JsonObject:
    raw = arguments.get("name")
    if not isinstance(raw, str) or not raw.strip():
        return tool_failure(
            "invalid_arguments",
            f"Nothing was {'requested' if action == 'request' else 'generated'}. {action} needs "
            "name, the Secret name such as GITHUB.",
        )
    try:
        return normalize_secret_name(raw)
    except SecretRecordError:
        return tool_failure(
            "invalid_arguments",
            "Nothing was changed. Give the Secret a name that starts with a letter, "
            "such as GITHUB.",
        )


def _request_followup(status: str, new_kind: SecretKind | None, lifetime: Lifetime) -> str:
    if new_kind is None:
        # A command naming a replacement can overwrite a different Secret on replay.
        return f"{status} {_REQUEST_WEBUI_HINT}"
    example = secret_command_example("<name>", new_kind, lifetime)
    return (
        f"{status} If you still need it, ask the user to choose a new Secret name and send "
        f"this command as a separate message:\n{example}"
    )


def legacy_secret_request_outcome(body: str) -> str | None:
    """Recover the public outcome of a named request receipt without replaying its command."""
    # Older receipts interleaved status and record metadata, and did not distinguish
    # private from group channels. Replay only their public outcome and a safe next step.
    if body.startswith("The user declined to give "):
        return _REQUEST_DECLINED
    if body.startswith("Nobody answered the request for "):
        return f"{_REQUEST_EXPIRED} {_REQUEST_WEBUI_HINT}"
    if body.startswith("Nothing was requested yet: the user is on "):
        return _REQUEST_OUTSIDE_FORM
    if body.startswith("Nothing was requested: nobody can answer in this run."):
        return _REQUEST_UNATTENDED

    return None


async def _request(
    secrets: AgentSecrets,
    requests: SecretRequests,
    context: ToolContext,
    arguments: dict[str, Any],
) -> JsonObject:
    name = _name(arguments, "request")
    if isinstance(name, dict):
        return name
    kind = arguments.get("kind")
    lifetime = arguments.get("lifetime", "session")
    description = (arguments.get("description") or "").strip()
    surface = context.reply_surface
    if not _has_request_form(context):
        if surface is not None and surface.kind == "cli":
            return tool_success({"content": _REQUEST_OUTSIDE_FORM})
        existing = requests.target(
            SessionAddress(context.project_id, context.agent_id, context.session_id),
            name,
            kind,
            passed_only=context.subagent_session,
        )
        if surface is not None and surface.kind == "channel":
            if surface.conversation_kind == "group":
                return tool_success({"content": _REQUEST_OUTSIDE_FORM})
            return tool_success(
                {
                    "content": _request_followup(
                        _REQUEST_PRIVATE_CHAT,
                        None if existing else kind or "token",
                        lifetime,
                    )
                }
            )
        return tool_failure("no_user", _REQUEST_UNATTENDED)
    outcome = await requests.request(
        agent_id=context.agent_id,
        session_id=context.session_id,
        project_id=context.project_id,
        name=name,
        kind=kind,
        description=description,
        lifetime=lifetime,
        passed_only=context.subagent_session,
    )
    if outcome.status == "stored" and outcome.secret is not None:
        verb = "replaced the value of" if outcome.replaced else "stored"
        lines = [f"The user {verb} {outcome.secret.name}:"]
        lines.extend(await _secret_lines(secrets, outcome.secret))
        lines.append(SECRET_USE_HINT)
        return tool_success({"content": "\n".join(lines)})
    if outcome.status == "declined":
        return tool_success({"content": _REQUEST_DECLINED})
    return tool_success(
        {
            "content": _request_followup(
                _REQUEST_EXPIRED,
                outcome.expired_new_kind,
                lifetime,
            )
        }
    )


async def _generate(
    secrets: AgentSecrets, context: ToolContext, arguments: dict[str, Any]
) -> JsonObject:
    name = _name(arguments, "generate")
    if isinstance(name, dict):
        return name
    length = arguments.get("length", 24)
    symbols = arguments.get("symbols", DEFAULT_PASSWORD_SYMBOLS)
    username = (arguments.get("username") or "").strip()
    values = {"password": secrets.generate_password(length, symbols)}
    if username:
        values["username"] = username
    try:
        secret = await _SECRET_RECORD.for_owner(name).run(
            secrets.create,
            name=name,
            kind="login",
            values=values,
            actor=f"agent:{context.agent_id}",
            lifetime=arguments.get("lifetime", "permanent"),
            session_id=context.session_id,
            passed_only=context.subagent_session,
            require_unused_name=True,
            expected_session_generation_id=context.session_generation_id,
            agents=[format_agent_address(context.agent_id, context.project_id)],
            description=(arguments.get("description") or "").strip(),
        )
    except SecretNameInUseError:
        return tool_failure(
            "secret_exists",
            f"Nothing was generated. {name} already exists. Use another name, such as "
            f"{name}_NEW, or ask the user to delete {name} "
            "in Settings -> Secrets.",
        )
    except SecretRecordError as error:
        return tool_failure("invalid_arguments", f"Nothing was generated. {error}")
    lines = [f"Generated a {length}-character password and stored it as {secret.name}:"]
    lines.extend(await _secret_lines(secrets, secret))
    lines.append(f"{SECRET_USE_HINT} The user can see the password in Settings -> Secrets.")
    return tool_success({"content": "\n".join(lines)})


__all__ = [
    "SECRETS_TOOL_DESCRIPTION",
    "SECRETS_TOOL_NAME",
    "SECRETS_TOOL_PARAMETERS",
    "register_secrets_tool",
]
