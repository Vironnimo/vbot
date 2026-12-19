"""Built-in channel_send tool for outbound channel messaging and files."""

from __future__ import annotations

import copy
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.channels import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelNotFoundError,
)
from core.tools._channel_send_arguments import (
    ACTION_FIELD,
    CHANNEL_FIELD,
    UNADVERTISED_PARAMETERS,
    normalize_channel_send_arguments,
    refusal,
    stand_in_message_refusal,
)
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDefinitionProfile,
    ToolDefinitionProfileContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolRegistry,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.workers import CancellationGraceExpiredError, finish_despite_cancel

if TYPE_CHECKING:
    from core.channels import ChannelService
    from core.sessions import ChatSessionManager


from core.tools._channel_payloads import (
    _build_file_data,
    _preflight_channel_files,
    _record_outbound_message_note,
)
from core.tools._channel_targets import (
    _SEND_FIELDS,
    _TELEGRAM_FIELDS,
    _TELEGRAM_SEND_REFUSAL,
    _allowed_text,
    _list_targets,
    _one_value,
    _owned_send_channels,
    _platform_name,
    _PreparedChannelSend,
    _resolve_channel,
    _resolve_send_target,
)
from core.tools._channel_targets import ChannelSendRefusedError as ChannelSendRefusedError

# How long a Run cancel lets a send that already started finish: the platform may
# have accepted it, so the call still reports what happened and records the note.
_SEND_CANCEL_GRACE_SECONDS = 10.0

CHANNEL_SEND_TOOL_NAME = "channel_send"
CHANNEL_SEND_TOOL_DESCRIPTION = (
    "Send messages or local files through Slack, Mattermost, Discord, or WhatsApp. "
    "Text replies to Channel messages are delivered automatically."
)


CHANNEL_SEND_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "channel_id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Channel id. Omit if you have one enabled Channel for this Tool, no enabled "
                "Telegram Channel (including shared ones), and this conversation is outside "
                "Telegram and email."
            ),
        },
        "message": {
            "type": "string",
            "minLength": 1,
            "description": "Text to send. Required unless file_paths is set; accompanies files.",
        },
        "platform_target": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Chat id on the platform. Omit to use the current reply's chat on this "
                "Channel, otherwise the Session's last chat on it, otherwise its only allowed chat."
            ),
        },
        "thread_id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Thread or topic id. When omitted, use the default destination's thread if "
                "platform_target is omitted; otherwise send outside a thread."
            ),
        },
        "file_paths": {
            "type": "array",
            "items": {
                "type": "string",
                "minLength": 1,
            },
            "minItems": 1,
            "description": (
                "Local file paths; relative paths start in the working directory. "
                "To forward a file at a known path, pass it directly without reading its contents."
            ),
        },
    },
}

# The fields each platform's adapter delivers; a profile shows the union of its Channels'.
_CHANNEL_PROFILE_FIELDS: dict[str, tuple[str, ...]] = {
    "discord": ("channel_id", "message", "platform_target", "file_paths"),
    "slack": ("channel_id", "message", "platform_target", "thread_id", "file_paths"),
    "mattermost": ("channel_id", "message", "platform_target", "thread_id", "file_paths"),
    "whatsapp": ("channel_id", "message", "platform_target", "file_paths"),
}


def channel_send_supports_files(platform: str | None) -> bool:
    """Whether channel_send can deliver a file to this reply platform."""
    return "file_paths" in _CHANNEL_PROFILE_FIELDS.get(platform or "", ())


@cache
def _repair_contract() -> ToolContract:
    return compile_tool_contract(
        name=CHANNEL_SEND_TOOL_NAME,
        input_schema={
            **CHANNEL_SEND_TOOL_PARAMETERS,
            "properties": {
                **CHANNEL_SEND_TOOL_PARAMETERS["properties"],
                **UNADVERTISED_PARAMETERS,
                **{field: {} for field in _TELEGRAM_FIELDS},
            },
        },
        require_closed_input=False,
    )


def _normalize_channel_send_arguments(arguments: Any) -> Any:
    normalized = normalize_channel_send_arguments(_repair_contract(), arguments)
    if isinstance(normalized, dict) and any(field in normalized for field in _TELEGRAM_FIELDS):
        raise ChannelSendRefusedError(_TELEGRAM_SEND_REFUSAL)
    return normalized


def _channel_send_definition_profile(platforms: list[str]) -> ToolDefinitionProfile:
    """The definition for an Agent whose Channels run on *platforms*: their fields only.

    The Channels themselves are listed in the System Prompt, not here.
    """
    visible_fields = {
        field_name
        for platform in platforms
        for field_name in _CHANNEL_PROFILE_FIELDS.get(platform, ())
    }
    properties = {
        name: copy.deepcopy(schema)
        for name, schema in CHANNEL_SEND_TOOL_PARAMETERS["properties"].items()
        if name in visible_fields
    }
    if "discord" in platforms:
        properties["platform_target"]["description"] += " For a Discord thread, use its id here."
    if "whatsapp" in platforms:
        properties["platform_target"]["description"] += " WhatsApp can send only to your self chat."
    return ToolDefinitionProfile(
        key=f"platforms:{','.join(platforms)}",
        description=CHANNEL_SEND_TOOL_DESCRIPTION,
        parameters={"type": "object", "properties": properties},
    )


def _channel_send_profile_resolver(channel_service: ChannelService):
    def resolve(
        context: ToolDefinitionProfileContext,
    ) -> ToolDefinitionProfile | None:
        configs = _owned_send_channels(channel_service.list_channels(), context.agent_id)
        if not configs:
            return None
        return _channel_send_definition_profile(sorted({config.platform for config in configs}))

    return resolve


def _channel_send_display_parts(raw_arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    # Persisted calls keep the Model's own spelling; label what the call meant.
    try:
        arguments = _normalize_channel_send_arguments(raw_arguments)
    except ValueError:
        arguments = raw_arguments
    if not isinstance(arguments, dict):
        return ()
    parts: list[ToolDisplayPart] = []
    channel_id = arguments.get("channel_id") or arguments.get(CHANNEL_FIELD)
    if isinstance(channel_id, str) and channel_id.strip():
        parts.append(ToolDisplayPart(channel_id.strip(), kind="identifier", truncate="middle"))
    message = arguments.get("message")
    if isinstance(message, str) and message.strip():
        parts.append(ToolDisplayPart(message.strip()))
    elif isinstance(arguments.get("file_paths"), list):
        parts.extend(
            ToolDisplayPart(Path(path).name)
            for path in arguments["file_paths"]
            if isinstance(path, str)
        )
    return tuple(parts)


def register_channel_send_tool(
    registry: ToolRegistry,
    channel_service: ChannelService,
    chat_sessions: ChatSessionManager,
    *,
    max_attachment_size_bytes: int,
) -> None:
    """Register the channel_send tool with a vBot tool registry.

    ``max_attachment_size_bytes`` caps the size of any file an agent sends
    outbound, mirroring the limit enforced on inbound attachments and uploads.
    """

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        return await _handle_channel_send_tool(
            channel_service,
            chat_sessions,
            context,
            arguments,
            max_attachment_size_bytes=max_attachment_size_bytes,
        )

    registry.register(
        CHANNEL_SEND_TOOL_NAME,
        CHANNEL_SEND_TOOL_DESCRIPTION,
        CHANNEL_SEND_TOOL_PARAMETERS,
        handler,
        parallel_safe=False,
        summary="Send messages or files through Slack, Mattermost, Discord, or WhatsApp.",
        open_input_schema=True,
        unadvertised_parameters=UNADVERTISED_PARAMETERS,
        argument_normalizer=_normalize_channel_send_arguments,
        preflight=_preflight_channel_files,
        result_schema={"type": "object"},
        display=ToolDisplay(parts_builder=_channel_send_display_parts),
        definition_profile_resolver=_channel_send_profile_resolver(channel_service),
        # A Channel on another platform can bring that platform's fields.
        announce_changes=["parameters"],
        family="sessions",
    )


async def _handle_channel_send_tool(
    channel_service: ChannelService,
    chat_sessions: ChatSessionManager,
    context: ToolContext,
    arguments: JsonObject,
    *,
    max_attachment_size_bytes: int,
) -> JsonObject:
    prepared: _PreparedChannelSend | None = None
    sending = False
    try:
        if arguments.get(ACTION_FIELD) == "list":
            return await _list_targets(channel_service, chat_sessions, context, arguments)
        prepared = await run_tool_worker(
            _prepare_channel_send,
            channel_service,
            context=context,
            arguments=arguments,
            max_size_bytes=max_attachment_size_bytes,
        )
        platform_target, thread_id = await _resolve_send_target(chat_sessions, context, prepared)
        send_options: dict[str, Any] = {
            "files": prepared.files or None,
            "thread_id": thread_id,
            "buttons": None,
            "expected_agent_id": prepared.channel_config.agent_id,
            "expected_platform": prepared.channel_config.platform,
        }
        await context.revalidate_permissions()
        sending = True
        note_target = await finish_despite_cancel(
            channel_service.send(
                prepared.channel_id,
                prepared.message,
                platform_target,
                **send_options,
            ),
            cancellation_allowed=context.is_cancelled,
            grace_seconds=_SEND_CANCEL_GRACE_SECONDS,
        )
    except CancellationGraceExpiredError:
        return _send_failure(
            ChannelError("the Run was stopped while it was being sent", possibly_delivered=True),
            prepared,
        )
    except TimeoutError:
        return _send_failure(
            ChannelError(
                "the Channel send timed out" if sending else "preparing the send timed out",
                possibly_delivered=sending,
            ),
            prepared,
        )
    except ToolContractError as error:
        return tool_failure("invalid_arguments", str(error))
    except ChannelNotFoundError as error:
        return tool_failure(
            "channel_not_found",
            f"Nothing was sent. {error.user_message}. Check that the intended Channel is enabled "
            "and connected in Channel settings before trying again.",
        )
    except ChannelConfigError as error:
        return tool_failure("invalid_arguments", str(error))
    except ChannelError as error:
        return _send_failure(error, prepared)

    await finish_despite_cancel(
        _record_outbound_message_note(
            channel_service,
            prepared.channel_id,
            note_target or platform_target,
            thread_id=thread_id,
            sender_session_id=context.session_id,
            sender_agent_id=context.agent_id,
            expected_platform=prepared.channel_config.platform,
            message=prepared.message,
            files=prepared.files,
        ),
        cancellation_allowed=context.is_cancelled,
    )
    visible_target = "self" if prepared.channel_config.platform == "whatsapp" else platform_target
    content = f"Sent to chat {visible_target} on {prepared.channel_id}"
    if thread_id is not None:
        content += f", thread {thread_id}"
    content += "."
    if prepared.files:
        content += "\nFiles: " + ", ".join(file.filename for file in prepared.files)
    return tool_success({"content": content})


def _send_failure(error: ChannelError, prepared: _PreparedChannelSend | None = None) -> JsonObject:
    """Say whether a failed send left part of the message in the chat."""
    cause = error.user_message.strip().rstrip(".") or "the Channel reported no reason"
    if error.possibly_delivered:
        return tool_failure(
            "delivery_unconfirmed",
            f"It is unknown how much of the message reached the chat: {cause}. "
            "Check the destination chat before sending again; "
            "repeating the message can show it twice.",
        )
    next_step = "Check the destination and the Channel's connection before trying again."
    if prepared is not None and prepared.requested_platform_target is not None:
        next_step = (
            f'Check that platform_target "{prepared.requested_platform_target}" is the intended '
            "chat and the Channel can reach it. "
        )
        if prepared.channel_config.allowed_chat_ids:
            next_step += _allowed_text(prepared.channel_config) + ". "
        next_step += "Use another target only if that is the intended recipient."
    return tool_failure("channel_error", f"Nothing was sent. {cause}. {next_step}")


def _prepare_channel_send(
    channel_service: ChannelService,
    *,
    context: ToolContext,
    arguments: JsonObject,
    max_size_bytes: int,
) -> _PreparedChannelSend:
    channel_config, target_chat, target_thread = _resolve_channel(
        channel_service, context, arguments
    )
    requested_platform_target = _one_value(
        arguments, "platform_target", target_chat, channel_config
    )
    requested_thread_id = _one_value(arguments, "thread_id", target_thread, channel_config)
    call: JsonObject = {name: arguments[name] for name in _SEND_FIELDS if name in arguments}
    call["channel_id"] = channel_config.id
    if requested_platform_target is not None:
        call["platform_target"] = requested_platform_target
    if requested_thread_id is not None:
        call["thread_id"] = requested_thread_id
    stand_in = stand_in_message_refusal(call)
    if stand_in is not None:
        raise ChannelSendRefusedError(stand_in)
    _validate_platform_arguments(call, channel_config)

    message = arguments.get("message")
    files = _build_file_data(
        arguments.get("file_paths"),
        context=context,
        max_size_bytes=max_size_bytes,
    )
    if message is None and not files:
        raise ChannelSendRefusedError(
            refusal(
                'it needs "message", "file_paths", or both.',
                call,
                message="<text to send>",
            )
        )
    return _PreparedChannelSend(
        channel_id=channel_config.id,
        channel_config=channel_config,
        message=message,
        files=files,
        requested_platform_target=requested_platform_target,
        requested_thread_id=requested_thread_id,
        call=call,
    )


def _validate_platform_arguments(call: JsonObject, channel_config: ChannelConfig) -> None:
    allowed_arguments = frozenset(_CHANNEL_PROFILE_FIELDS.get(channel_config.platform, ()))
    if not allowed_arguments:
        raise ChannelSendRefusedError(
            f"Nothing was sent. channel_send cannot deliver to Channel {channel_config.id}. "
            "Tell the user you could not send it."
        )
    unsupported = sorted(name for name in call if name not in allowed_arguments)
    if channel_config.platform == "discord" and "thread_id" in unsupported:
        raise ChannelSendRefusedError(
            refusal(
                "Nothing was sent. For a Discord thread, use its id as platform_target.",
                call,
                platform_target=call["thread_id"],
                thread_id=None,
            )
        )
    if unsupported:
        names = " and ".join(unsupported)
        verb = "does" if len(unsupported) == 1 else "do"
        raise ChannelSendRefusedError(
            refusal(
                f"{names} {verb} not work on the {_platform_name(channel_config.platform)} "
                f"Channel {channel_config.id}. The call below sends without "
                f"{'it' if len(unsupported) == 1 else 'them'}; send it only if that is meant.",
                call,
                **dict.fromkeys(unsupported),
            )
        )
