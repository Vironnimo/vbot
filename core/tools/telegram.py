"""The Telegram Tool: Agent-specific access, target selection and result reporting."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

from core.channels import ChannelConfig, ChannelConfigError, ChannelError, checklist_keyboard
from core.channels._telegram_actions import SHARED_TELEGRAM_ACTIONS, TelegramAction, TelegramReceipt
from core.channels._telegram_api import TelegramPhotoRejectedError
from core.channels.adapter import RouteFacts
from core.channels.config import telegram_chats_for
from core.tools._channel_payloads import (
    _build_buttons,
    _build_checklist,
    _build_file_data,
    _preflight_channel_files,
    _record_outbound_message_note,
)
from core.tools._channel_targets import (
    _route_metadata,
    _send_target_from_run,
    _send_target_from_session_metadata,
)
from core.tools._telegram_arguments import (
    TELEGRAM_TOOL_DESCRIPTION,
    TELEGRAM_TOOL_NAME,
    TELEGRAM_TOOL_PARAMETERS,
    normalize_telegram_arguments,
    validate_telegram_arguments,
)
from core.tools.availability import TOOL_CONSTRAINT_IDENTITY_AGENT
from core.tools.contracts import ToolContractError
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


def _channels(
    service: ChannelService, agent_id: str, project_id: str | None
) -> list[ChannelConfig]:
    if project_id is not None:
        return []
    return [
        config
        for config in service.list_channels()
        if config.enabled
        and config.platform == "telegram"
        and (config.agent_id == agent_id or telegram_chats_for(config, agent_id))
    ]


def _chats(config: ChannelConfig, agent_id: str) -> tuple[str, ...]:
    if config.agent_id == agent_id:
        return tuple(str(chat) for chat in config.allowed_chat_ids)
    return telegram_chats_for(config, agent_id)


def _display(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    try:
        call = normalize_telegram_arguments(arguments)
    except ValueError:
        call = arguments
    parts = [
        ToolDisplayPart(str(call[key]), kind="identifier", truncate="middle")
        for key in ("action", "channel_id", "chat_id", "message_id")
        if key in call
    ]
    for key in ("text", "caption", "question", "topic_name", "emoji"):
        if isinstance(call.get(key), str) and call[key].strip():
            parts.append(ToolDisplayPart(call[key]))
            break
    if isinstance(call.get("file_paths"), list):
        parts.extend(
            ToolDisplayPart(Path(item).name) for item in call["file_paths"] if isinstance(item, str)
        )
    return tuple(parts)


def register_telegram_tool(
    registry: ToolRegistry,
    channel_service: ChannelService,
    chat_sessions: ChatSessionManager,
    *,
    max_attachment_size_bytes: int,
) -> None:
    def profile(context: ToolDefinitionProfileContext) -> ToolDefinitionProfile | None:
        configs = _channels(channel_service, context.agent_id, context.project_id)
        if not configs:
            return None
        main = any(config.agent_id == context.agent_id for config in configs)
        parameters = deepcopy(TELEGRAM_TOOL_PARAMETERS)
        description = TELEGRAM_TOOL_DESCRIPTION
        if not main:
            fields = parameters["properties"]
            fields["action"]["enum"] = ["list", *SHARED_TELEGRAM_ACTIONS]
            del fields["topic_name"]
            fields["topic_id"]["description"] = (
                "Send, forward or poll in this topic. Omit chat_id and topic_id together to "
                "keep the current topic."
            )
            description = description.replace(
                "messages, polls and forum topics", "messages and polls in shared chats"
            )
        return ToolDefinitionProfile(
            key="main" if main else "shared", description=description, parameters=parameters
        )

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        try:
            validate_telegram_arguments(arguments)
            configs = _channels(channel_service, context.agent_id, context.project_id)
            if not configs:
                raise ToolContractError("You have no enabled Telegram Channel right now.")
            if requested := arguments.get("channel_id"):
                ids = [config.id for config in configs]
                if requested not in ids and requested.casefold() == TELEGRAM_TOOL_NAME:
                    # The platform's name where a Channel id belongs means no choice.
                    del arguments["channel_id"]
                elif requested not in ids:
                    raise ToolContractError(
                        f'"{requested}" is not one of your Telegram Channels. '
                        f"Use one of: {', '.join(ids)}."
                    )
                else:
                    configs = [config for config in configs if config.id == requested]
            if arguments["action"] == "list":
                return await _list(configs, chat_sessions, context)
            config = _select(configs, arguments, context)
            return await _perform(
                channel_service,
                chat_sessions,
                context,
                config,
                arguments,
                max_attachment_size_bytes,
            )
        except (ToolContractError, ChannelConfigError) as error:
            reason = str(error).strip().rstrip(".")
            return tool_failure("invalid_arguments", f"Nothing was sent or changed. {reason}.")
        except ChannelError as error:
            return _failure(error, explicit_photo=arguments.get("media_type") == "photo")

    registry.register(
        TELEGRAM_TOOL_NAME,
        TELEGRAM_TOOL_DESCRIPTION,
        TELEGRAM_TOOL_PARAMETERS,
        handler,
        parallel_safe=False,
        summary="Send and manage Telegram messages.",
        family="sessions",
        constraints=(TOOL_CONSTRAINT_IDENTITY_AGENT,),
        open_input_schema=True,
        argument_normalizer=normalize_telegram_arguments,
        definition_profile_resolver=profile,
        display=ToolDisplay(parts_builder=_display),
        announce_changes=["parameters"],
        preflight=_preflight_channel_files,
        result_schema={"type": "object"},
    )


def _select(configs: list[ChannelConfig], call: JsonObject, context: ToolContext) -> ChannelConfig:
    surface = context.reply_surface
    if "channel_id" not in call and surface is not None and surface.platform == "telegram":
        for config in configs:
            if config.id == surface.channel_id:
                return config
        raise ToolContractError(
            "This conversation's bot is unavailable. Check action=list before choosing "
            "another Channel."
        )
    if len(configs) != 1:
        raise ToolContractError(
            "Choose channel_id for the intended bot. Use action=list to see your Telegram Channels."
        )
    return configs[0]


def _current_message_id(context: ToolContext, channel_id: str, chat_id: str) -> int | None:
    current = _send_target_from_run(context, channel_id, platform="telegram")
    surface = context.reply_surface
    if current and current[0] == chat_id and surface and surface.message_id:
        return _telegram_id(surface.message_id, positive=True)
    return None


def _telegram_id(raw: str, *, positive: bool = False) -> int | None:
    # Channel configuration also accepts opaque platform IDs. Never turn
    # a malformed value into a different, apparently usable destination.
    try:
        value = int(raw)
    except ValueError:
        return None
    if str(value) != raw or value == 0 or (positive and value < 0):
        return None
    return value


async def _list(
    configs: list[ChannelConfig], sessions: ChatSessionManager, context: ToolContext
) -> JsonObject:
    metadata = await _route_metadata(sessions, context)
    rows = []
    for config in configs:
        chats = _chats(config, context.agent_id)
        ids = [value for chat in chats if (value := _telegram_id(chat)) is not None]
        main = config.agent_id == context.agent_id
        row: JsonObject = {
            "channel_id": config.id,
            "role": "main" if main else "shared",
            "chat_ids": ids,
        }
        invalid = len(ids) != len(chats)
        current = _send_target_from_run(
            context, config.id, platform="telegram"
        ) or _send_target_from_session_metadata(metadata, config.id, platform="telegram")
        if current and (main or current[0] in chats):
            chat_id = _telegram_id(current[0])
            topic_id = _telegram_id(current[1], positive=True) if current[1] is not None else None
            if chat_id is None or (current[1] is not None and topic_id is None):
                invalid = True
            else:
                row["chat_id"] = chat_id
                if topic_id is not None:
                    row["topic_id"] = topic_id
                if incoming := _current_message_id(context, config.id, current[0]):
                    row["message_id"] = incoming
        if invalid:
            row["note"] = (
                "Invalid Telegram IDs were omitted. Check the Channel's chat and topic IDs."
            )
        rows.append(row)
    return tool_success({"channels": rows})


async def _target(
    config: ChannelConfig, call: JsonObject, sessions: ChatSessionManager, context: ToolContext
) -> tuple[int, int | None]:
    chats = _chats(config, context.agent_id)
    topic = call.get("topic_id")
    chat = call.get("chat_id")
    if chat is None:
        current = _send_target_from_run(context, config.id, platform="telegram")
        if current is None:
            metadata = await _route_metadata(sessions, context)
            current = _send_target_from_session_metadata(metadata, config.id, platform="telegram")
        if current:
            chat = current[0]
            if topic is None and call["action"] in ("send", "poll", "forward"):
                topic = current[1]
        elif len(chats) == 1:
            chat = chats[0]
        else:
            raise ToolContractError(
                "Choose the intended chat_id. Use action=list to see configured Telegram chats."
            )
    if config.agent_id != context.agent_id:
        if call["action"] not in SHARED_TELEGRAM_ACTIONS:
            raise ToolContractError(
                "Only the main Agent of this Channel can manage pins and topics."
            )
        if str(chat) not in chats or str(call.get("from_chat_id", chat)) not in chats:
            raise ToolContractError(
                "This chat is outside your Telegram access. Use action=list to see the "
                "shared chats."
            )
    chat_id = _telegram_id(str(chat))
    topic_id = _telegram_id(str(topic), positive=True) if topic is not None else None
    if chat_id is None or (topic is not None and topic_id is None):
        raise ToolContractError(
            "No valid Telegram destination. Check chat_id and topic_id with action=list."
        )
    return chat_id, topic_id


async def _perform(
    service: ChannelService,
    sessions: ChatSessionManager,
    context: ToolContext,
    config: ChannelConfig,
    call: JsonObject,
    max_size: int,
) -> JsonObject:
    chat_id, topic_id = await _target(config, call, sessions, context)
    payload = {
        k: v
        for k, v in call.items()
        if k
        not in {
            "channel_id",
            "chat_id",
            "topic_id",
            "buttons",
            "checklist",
            "done_label",
            "file_paths",
        }
    }
    if call["action"] == "react" and "message_id" not in call:
        payload["message_id"] = _current_message_id(context, config.id, str(chat_id))
        if payload["message_id"] is None:
            raise ToolContractError("No current Telegram message here. Supply message_id to react.")
    if "quote" in call and "reply_to_message_id" not in call:
        payload["reply_to_message_id"] = _current_message_id(context, config.id, str(chat_id))
        if payload["reply_to_message_id"] is None:
            raise ToolContractError("Supply reply_to_message_id for the message you want to quote.")
    for key in ("options", "correct_option_ids"):
        if key in payload:
            payload[key] = tuple(payload[key])
    buttons = _build_buttons(call.get("buttons"))
    checklist = _build_checklist(call.get("checklist"))
    keyboard = (
        checklist_keyboard(
            checklist, done_label=call.get("done_label", "Done"), extra_rows=buttons or ()
        )
        if checklist
        else buttons
    )
    files = (
        await run_tool_worker(
            _build_file_data, call.get("file_paths"), context=context, max_size_bytes=max_size
        )
        if "file_paths" in call
        else []
    )
    action = TelegramAction(
        **payload, chat_id=chat_id, topic_id=topic_id, files=tuple(files), buttons=keyboard
    )
    origin = RouteFacts(context.agent_id, context.session_id, context.session_generation_id)
    await context.revalidate_permissions()
    try:
        receipt = await finish_despite_cancel(
            service.telegram_action(
                config.id,
                action,
                agent_id=context.agent_id,
                origin=origin,
                expected_basis=config.telegram_grants_basis,
            ),
            cancellation_allowed=context.is_cancelled,
            grace_seconds=10.0,
        )
    except CancellationGraceExpiredError, TimeoutError:
        return _failure(
            ChannelError("Telegram did not confirm the action in time", possibly_delivered=True)
        )
    if receipt.message_ids:
        message = action.text
        if action.caption:
            message = "\n".join(filter(None, (message, action.caption)))
        if action.action == "forward":
            message = (
                f"Forwarded message {action.message_id} from chat {action.from_chat_id or chat_id}."
            )
        if action.action == "poll":
            message = f"Poll: {action.question}\n" + "\n".join(action.options)
        partial = receipt.error is not None
        if partial:
            message = (
                f"Telegram confirmed message IDs {list(receipt.message_ids)}. Delivery of the "
                "full call could not be verified."
            )
        await finish_despite_cancel(
            _record_outbound_message_note(
                service,
                config.id,
                str(receipt.chat_id),
                thread_id=str(receipt.topic_id) if receipt.topic_id is not None else None,
                sender_session_id=context.session_id,
                sender_agent_id=context.agent_id,
                expected_platform="telegram",
                telegram_bot_id=receipt.bot_id,
                telegram_basis=config.telegram_grants_basis,
                message=message,
                files=[] if partial else files,
                checklist=None if partial else checklist,
                buttons=None if partial else buttons,
                tool_name="telegram",
            ),
            cancellation_allowed=context.is_cancelled,
        )
    if receipt.error is not None:
        return _failure(receipt.error, receipt)
    result: JsonObject = {
        "action": action.action,
        "channel_id": config.id,
        "chat_id": receipt.chat_id,
    }
    if receipt.message_ids:
        result["message_ids"] = list(receipt.message_ids)
    elif action.message_id is not None:
        result["message_id"] = action.message_id
    if receipt.topic_id is not None:
        result["topic_id"] = receipt.topic_id
    if "done_label" in call and not checklist:
        result["note"] = "done_label had no effect because no checklist was sent."
    return tool_success(result)


def _failure(
    error: ChannelError, receipt: TelegramReceipt | None = None, *, explicit_photo: bool = False
) -> JsonObject:
    cause = error.user_message.strip().rstrip(".") or "Telegram returned no reason"
    if error.possibly_delivered or receipt is not None:
        confirmed = (
            f"Confirmed message IDs in chat {receipt.chat_id}: {list(receipt.message_ids)}. "
            if receipt
            else ""
        )
        return tool_failure(
            "delivery_unconfirmed",
            f"{confirmed}{cause}. It may already be visible in the chat. Do not repeat the "
            "action unless the user says it did not arrive.",
            retryable=False,
        )
    if explicit_photo and isinstance(error, TelegramPhotoRejectedError):
        return tool_failure(
            "channel_error",
            f"Nothing was sent or changed. Telegram rejected the photo upload: {cause}. "
            'If a document is acceptable, use media_type="document".',
        )
    return tool_failure(
        "channel_error",
        f"Telegram did not complete the action, so nothing was sent or changed. {cause}. Check the "
        "target and the bot's access.",
    )
