"""Channel selection and explicit or default destination resolution."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from email.utils import parseaddr
from typing import TYPE_CHECKING

from core.channels import (
    ALLOWED_CHANNEL_PLATFORMS,
    ChannelConfig,
    ChannelNotFoundError,
)
from core.channels.adapter import FileData, bound_whatsapp_target
from core.channels.config import normalize_email_address
from core.sessions import SessionAddress, SessionNotFoundError
from core.tools._channel_send_arguments import (
    ACTION_FIELD,
    CHANNEL_FIELD,
    REFUSAL_PREFIX,
    TARGET_FIELD,
    choice,
    refusal,
    render_call,
)
from core.tools.arguments import optional_string, required_string
from core.tools.call_syntax import spelling
from core.tools.contracts import ToolContractError
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_success,
)

if TYPE_CHECKING:
    from core.channels import ChannelService
    from core.sessions import ChatSessionManager


_LISTED_CHATS = 10
_SEND_FIELDS = ("message", "file_paths")
_TELEGRAM_FIELDS = ("buttons", "checklist", "done_label")
_EMAIL_SEND_REFUSAL = (
    f"{REFUSAL_PREFIX}Nothing was sent. For mailbox actions, use the himalaya Skill "
    "if it is available to you."
)
_TELEGRAM_SEND_REFUSAL = (
    f"{REFUSAL_PREFIX}Nothing was sent. For Telegram delivery, use the telegram Tool "
    "if it is available to you."
)
_EXCLUDED_PLATFORM_REFUSALS = {"email": _EMAIL_SEND_REFUSAL, "telegram": _TELEGRAM_SEND_REFUSAL}


class ChannelSendRefusedError(ToolContractError):
    """A Channel action was refused before delivery; the message names the fix."""


@dataclass(frozen=True)
class _PreparedChannelSend:
    channel_id: str
    channel_config: ChannelConfig
    message: str | None
    files: list[FileData]
    requested_platform_target: str | None
    requested_thread_id: str | None
    call: JsonObject


_PLATFORM_NAMES = {
    "discord": "Discord",
    "slack": "Slack",
    "mattermost": "Mattermost",
    "whatsapp": "WhatsApp",
}


def _platform_name(platform: str) -> str:
    return _PLATFORM_NAMES.get(platform, platform.title())


def _owned_send_channels(configs: Sequence[ChannelConfig], agent_id: str) -> list[ChannelConfig]:
    return sorted(
        (
            config
            for config in configs
            if config.enabled
            and config.agent_id == agent_id
            and config.platform not in _EXCLUDED_PLATFORM_REFUSALS
        ),
        key=lambda config: (config.platform, config.id),
    )


def _resolve_channel(
    channel_service: ChannelService, context: ToolContext, arguments: JsonObject
) -> tuple[ChannelConfig, str | None, str | None]:
    """Return the messenger Channel, with the chat and thread a ``target`` carries."""
    configs = channel_service.list_channels()
    owned = _owned_send_channels(configs, context.agent_id)
    owned_ids = {config.id for config in owned}
    excluded_channels = {
        config.id: config.platform
        for config in configs
        if config.platform in _EXCLUDED_PLATFORM_REFUSALS
        and config.references_agent(context.agent_id)
    }
    target = arguments.get(TARGET_FIELD)
    reference = arguments.get(CHANNEL_FIELD)
    explicit = arguments.get("channel_id")
    head = target.split(":", 1)[0].strip() if isinstance(target, str) else None
    for candidate in (head, reference, explicit):
        if isinstance(candidate, str):
            _refuse_excluded_channel(candidate, owned_ids, excluded_channels)

    chat: str | None = None
    thread: str | None = None
    references: list[str] = []
    if isinstance(target, str):
        prefix, chat, thread = _split_target(target, owned, arguments)
        if prefix is not None:
            references.append(prefix)
    if isinstance(reference, str):
        references.append(reference)
    resolved: list[ChannelConfig] = []
    if isinstance(explicit, str):
        resolved.append(_owned_channel(owned, explicit, arguments, context.agent_id))
    resolved.extend(_channel_by_reference(owned, item, arguments) for item in references)
    distinct = list({config.id: config for config in resolved}.values())
    if len(distinct) > 1:
        raise ChannelSendRefusedError(
            choice(
                "the call names different Channels:",
                [_call_for(arguments, config, chat, thread) for config in distinct],
            )
        )
    if distinct:
        return distinct[0], chat, thread
    if _is_email_target(chat) or _is_email_target(arguments.get("platform_target")):
        raise ChannelSendRefusedError(_EMAIL_SEND_REFUSAL)
    reply_platform = context.reply_surface.platform if context.reply_surface is not None else None
    if reply_platform == "email":
        raise ChannelSendRefusedError(
            f"{_EMAIL_SEND_REFUSAL} To send to a supported Channel from an email conversation, "
            "give its channel_id."
        )
    if reply_platform == "telegram" or any(
        config.platform == "telegram"
        and config.enabled
        and config.references_agent(context.agent_id)
        for config in configs
    ):
        raise ChannelSendRefusedError(
            f"{_TELEGRAM_SEND_REFUSAL} To send through another Channel, give its channel_id."
        )
    if len(owned) == 1:
        return owned[0], chat, thread
    if not owned:
        raise ChannelNotFoundError(
            f"Agent {context.agent_id} has no enabled Channel to send through."
        )
    raise ChannelSendRefusedError(
        choice(
            'it needs "channel_id"; you have several Channels:',
            [_call_for(arguments, config, chat, thread) for config in owned],
        )
    )


def _split_target(
    target: str, owned: list[ChannelConfig], arguments: JsonObject
) -> tuple[str | None, str | None, str | None]:
    """Read ``platform``, ``channel:chat`` or ``platform:chat:thread``, or a plain chat id."""
    if target.lower().startswith("mailto:") and target.split(":", 1)[0] not in {
        config.id for config in owned
    }:
        return None, target, None
    parts = [part.strip() for part in target.split(":")]
    head = parts[0]
    names_channel = head in {config.id for config in owned} or (
        spelling(head) in ALLOWED_CHANNEL_PLATFORMS
    )
    if len(parts) == 1:
        return (head, None, None) if names_channel else (None, head, None)
    if not names_channel or len(parts) > 3 or not parts[1]:
        ids = ", ".join(config.id for config in owned)
        raise ChannelSendRefusedError(
            refusal(
                f'"target" "{target}" is not "channel:chat" with one of your Channels ({ids}). '
                "Name the Channel and the chat separately.",
                _canonical(arguments),
                channel_id=owned[0].id if len(owned) == 1 else "<channel id>",
                platform_target="<chat id>",
            )
        )
    return head, parts[1], parts[2] if len(parts) == 3 and parts[2] else None


def _refuse_excluded_channel(
    reference: str, owned_ids: set[str], excluded_channels: dict[str, str]
) -> None:
    if reference in owned_ids:
        return  # An exact id can coincide with the name of a different platform.
    platform = excluded_channels.get(reference, spelling(reference))
    if platform in _EXCLUDED_PLATFORM_REFUSALS:
        raise ChannelSendRefusedError(_EXCLUDED_PLATFORM_REFUSALS[platform])


def _is_email_target(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if value.lstrip().lower().startswith("mailto:"):
        return True
    return "@" in value and normalize_email_address(parseaddr(value)[1]) is not None


def _owned_channel(
    owned: list[ChannelConfig], channel_id: str, arguments: JsonObject, agent_id: str
) -> ChannelConfig:
    """The Agent's enabled Channel with exactly this id; ids are never matched loosely."""
    for config in owned:
        if config.id == channel_id:
            return config
    if not owned:
        raise ChannelNotFoundError(f"Agent {agent_id} has no enabled Channel to send through.")
    raise ChannelSendRefusedError(
        choice(
            f'you have no Channel "{channel_id}"; your Channels are {_channel_listing(owned)}:',
            [_call_for(arguments, config, None, None) for config in owned],
        )
    )


def _channel_listing(owned: list[ChannelConfig]) -> str:
    return ", ".join(f"{config.id} ({_platform_name(config.platform)})" for config in owned)


def _channel_by_reference(
    owned: list[ChannelConfig], reference: str, arguments: JsonObject
) -> ChannelConfig:
    """An exact Channel id of the Agent, or its only Channel on a named platform."""
    for config in owned:
        if config.id == reference:
            return config
    platform = spelling(reference)
    matches = [config for config in owned if config.platform == platform]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ChannelSendRefusedError(
            choice(
                f"you have several {_platform_name(platform)} Channels:",
                [_call_for(arguments, config, None, None) for config in matches],
            )
        )
    what = (
        f"no {_platform_name(platform)} Channel"
        if platform in ALLOWED_CHANNEL_PLATFORMS
        else f'no Channel "{reference}"'
    )
    raise ChannelSendRefusedError(
        choice(
            f"you have {what}; your Channels are {_channel_listing(owned)}:",
            [_call_for(arguments, config, None, None) for config in owned],
        )
    )


def _one_value(
    arguments: JsonObject, name: str, from_target: str | None, config: ChannelConfig
) -> str | None:
    """The explicit field and the part of ``target`` must agree."""
    explicit = optional_string(arguments.get(name), field_name=name)
    if explicit is not None and from_target is not None and explicit != from_target:
        raise ChannelSendRefusedError(
            choice(
                f'"{name}" "{explicit}" and "target" name different values:',
                [
                    render_call(_canonical(arguments), channel_id=config.id, **{name: value})
                    for value in (explicit, from_target)
                ],
            )
        )
    return explicit if explicit is not None else from_target


def _canonical(arguments: JsonObject) -> JsonObject:
    return {
        key: value
        for key, value in arguments.items()
        if key not in (ACTION_FIELD, CHANNEL_FIELD, TARGET_FIELD)
    }


def _call_for(
    arguments: JsonObject, config: ChannelConfig, chat: str | None, thread: str | None
) -> str:
    call = _canonical(arguments)
    call["channel_id"] = config.id
    if chat is not None and "platform_target" not in call:
        call["platform_target"] = chat
    if thread is not None and "thread_id" not in call:
        call["thread_id"] = thread
    return render_call(call)


async def _list_targets(
    channel_service: ChannelService,
    chat_sessions: ChatSessionManager,
    context: ToolContext,
    arguments: JsonObject,
) -> JsonObject:
    """Show the Agent's Channels, this conversation's chat and the allowed chats."""
    sends = sorted(name for name in _SEND_FIELDS if name in arguments)
    if sends:
        raise ChannelSendRefusedError(
            f"{REFUSAL_PREFIX}action list only shows where messages can go, but the call also "
            f"has {', '.join(sends)}. To send, leave action out: "
            f"{render_call(_canonical(arguments))}"
        )
    owned = _owned_send_channels(channel_service.list_channels(), context.agent_id)
    metadata = await _route_metadata(chat_sessions, context) if owned else {}
    blocks: list[str] = []
    for config in owned:
        lines = [f"{config.id} ({_platform_name(config.platform)})"]
        current = _send_target_from_run(
            context, config.id, platform=config.platform
        ) or _send_target_from_session_metadata(metadata, config.id, platform=config.platform)
        if current is not None:
            chat, thread = current
            if config.platform == "whatsapp":
                chat = "self"
            lines.append(
                f"  this conversation's chat: {chat}" + (f", thread {thread}" if thread else "")
            )
        lines.append("  " + _allowed_text(config))
        blocks.append("\n".join(lines))
    data: JsonObject = {"channels": len(owned)}
    if blocks:
        data["content"] = "\n\n".join(blocks)
    return tool_success(data)


def _allowed_text(config: ChannelConfig) -> str:
    chats = [str(item) for item in config.allowed_chat_ids]
    if not chats:
        return "allowed chats: none yet"
    shown = ", ".join(chats[:_LISTED_CHATS])
    more = f", and {len(chats) - _LISTED_CHATS} more" if len(chats) > _LISTED_CHATS else ""
    return f"allowed chats: {shown}{more}"


async def _resolve_send_target(
    chat_sessions: ChatSessionManager,
    context: ToolContext,
    prepared: _PreparedChannelSend,
) -> tuple[str, str | None]:
    """Resolve the (platform_target, thread_id) pair for one send.

    An explicit target never inherits a thread. Otherwise prefer the admitted
    Run's destination, which later ingress cannot change, before falling back to
    the Session's last destination or the Channel's sole allowed chat.
    """
    requested_thread_id = prepared.requested_thread_id
    whatsapp = prepared.channel_config.platform == "whatsapp"
    explicit = prepared.requested_platform_target
    if explicit is not None:
        if not whatsapp:
            return explicit, requested_thread_id
        if explicit != "self":
            raise ChannelSendRefusedError("WhatsApp can send only to your self chat.")

    platform = prepared.channel_config.platform
    target = _send_target_from_run(context, prepared.channel_id, platform=platform)
    if target is None:
        metadata = await _route_metadata(chat_sessions, context)
        target = _send_target_from_session_metadata(
            metadata, prepared.channel_id, platform=platform
        )
    if target is not None:
        chat, thread = target
        if whatsapp:
            chat = bound_whatsapp_target(chat)
        return chat, requested_thread_id if requested_thread_id is not None else thread
    if explicit is not None:
        return explicit, requested_thread_id

    config_platform_target = _platform_target_from_channel_config(prepared.channel_config)
    if config_platform_target is not None:
        return config_platform_target, requested_thread_id

    raise ChannelSendRefusedError(_missing_target(prepared))


async def _route_metadata(chat_sessions: ChatSessionManager, context: ToolContext) -> JsonObject:
    address = SessionAddress(
        project_id=context.project_id, agent_id=context.agent_id, session_id=context.session_id
    )
    if context.session_generation_id is None:
        return await chat_sessions.get_metadata_async(address)
    try:
        return await chat_sessions.run_async(
            chat_sessions.get_metadata,
            address,
            expected_generation_id=context.session_generation_id,
        )
    except SessionNotFoundError as error:
        raise ChannelSendRefusedError(
            "This Session ended. Its default destination is no longer available. Nothing was sent."
        ) from error


def _send_target_from_run(
    context: ToolContext, channel_id: str, *, platform: str
) -> tuple[str, str | None] | None:
    surface = context.reply_surface
    if (
        surface is None
        or surface.platform != platform
        or surface.channel_id != channel_id
        or surface.platform_target is None
    ):
        return None
    return surface.platform_target, surface.thread_id


def _missing_target(prepared: _PreparedChannelSend) -> str:
    """Name the chats a send without a target could mean, one call each."""
    config = prepared.channel_config
    chats = [str(item) for item in config.allowed_chat_ids]
    why = (
        f"this conversation is not with a chat on {config.id}, and the Channel allows no "
        "chats yet, so there is no chat to send to by default. Give the chat's id on "
        f"{_platform_name(config.platform)}:"
        if not chats
        else f"this conversation is not with a chat on {config.id}, and the Channel allows "
        f"{len(chats)} chats, so it is not clear which one is meant. Choose one:"
    )
    if not chats:
        return refusal(why.removesuffix(":") + ".", prepared.call, platform_target="<chat id>")
    calls = [render_call(prepared.call, platform_target=chat) for chat in chats[:_LISTED_CHATS]]
    more = len(chats) - len(calls)
    return choice(why, calls) + (f"; and {more} more configured chats." if more else "")


def _send_target_from_session_metadata(
    metadata: JsonObject, channel_id: str, *, platform: str
) -> tuple[str, str | None] | None:
    last_reply_target = metadata.get("last_reply_target")
    if not isinstance(last_reply_target, dict):
        return None

    if last_reply_target.get("channel_id") != channel_id:
        return None
    # Only Telegram can retarget another Channel's Session. In older targets
    # without their own platform, the outer platform describes the source.
    source = metadata.get("source_channel_id")
    inferred = "telegram" if source and source != channel_id else metadata.get("platform", platform)
    if last_reply_target.get("platform", inferred) != platform:
        return None

    metadata_platform_target = last_reply_target.get("platform_target")
    if metadata_platform_target is None:
        return None

    platform_target = required_string(
        metadata_platform_target, field_name="last_reply_target.platform_target"
    )
    thread_id_value = last_reply_target.get("thread_id")
    thread_id = optional_string(thread_id_value, field_name="last_reply_target.thread_id")
    return platform_target, thread_id


def _platform_target_from_channel_config(channel_config: ChannelConfig) -> str | None:
    if len(channel_config.allowed_chat_ids) != 1:
        return None
    return str(channel_config.allowed_chat_ids[0])
