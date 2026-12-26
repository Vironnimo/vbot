"""Internal outbound validation, Run-button binding and completion relay."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from core.channels._telegram_actions import SHARED_TELEGRAM_ACTIONS, TelegramAction, TelegramReceipt
from core.channels._telegram_messages import telegram_binding_target
from core.channels.adapter import (
    FileData,
    ReplyPlanFacts,
    RouteFacts,
    RunButtonBinding,
    bound_run_callback_data,
    bound_whatsapp_target,
)
from core.channels.platforms import call_transport
from core.chat.messages import ReplySurface
from core.extensions import InteractionButton
from core.sessions import ChatSessionError, SessionAddress
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.channels.adapter import ChannelAdapter
    from core.channels.telegram import TelegramChannelAdapter
    from core.runs import Run
    from core.sessions import ChatSessionManager

from core.channels.config import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    _normalize_channel_id,
    telegram_chats_for,
)

if TYPE_CHECKING:
    from core.channels.channels import ChannelService

_LOGGER = get_logger("channels")

_MAX_CALLBACK_DATA_BYTES = 64


def _normalize_outbound_buttons(
    buttons: list[list[InteractionButton]] | None,
) -> list[list[InteractionButton]] | None:
    """Validate an outbound inline-keyboard before it reaches an adapter.

    Returns ``None`` when no buttons were given (or every row is empty). Raises
    :class:`ChannelConfigError` on a malformed structure or a button whose
    callback ``data`` is empty or exceeds the 64-byte Telegram limit — so a bad
    payload fails at the service boundary, uniformly across adapters, rather than
    deep inside the Bot API call.
    """
    if buttons is None:
        return None
    if not isinstance(buttons, list):
        raise ChannelConfigError("buttons must be a list of button rows when provided")

    normalized: list[list[InteractionButton]] = []
    for row in buttons:
        if not isinstance(row, list):
            raise ChannelConfigError("each button row must be a list of buttons")
        normalized_row: list[InteractionButton] = []
        for button in row:
            if not isinstance(button, InteractionButton):
                raise ChannelConfigError("buttons must contain InteractionButton values only")
            if not isinstance(button.label, str) or not button.label:
                raise ChannelConfigError("each button label must be a non-empty string")
            if not isinstance(button.data, str) or not button.data:
                raise ChannelConfigError("each button data must be a non-empty string")
            if len(button.data.encode("utf-8")) > _MAX_CALLBACK_DATA_BYTES:
                raise ChannelConfigError(
                    f"button data exceeds {_MAX_CALLBACK_DATA_BYTES} bytes: {button.data!r}"
                )
            normalized_row.append(button)
        if normalized_row:
            normalized.append(normalized_row)

    return normalized or None


def _bind_outbound_run_buttons(
    rows: list[list[InteractionButton]],
    *,
    platform_target: str,
    thread_id: str | None,
    origin_session_id: str,
) -> tuple[list[list[InteractionButton]], RunButtonBinding | None]:
    binding_id = uuid4().hex
    original_data: list[str] = []
    bound_rows: list[list[InteractionButton]] = []
    for row in rows:
        bound_row: list[InteractionButton] = []
        for button in row:
            if button.data.split(":", 1)[0] != "run":
                bound_row.append(button)
                continue
            button_index = len(original_data)
            original_data.append(button.data)
            bound_row.append(
                InteractionButton(
                    label=button.label,
                    data=bound_run_callback_data(binding_id, button_index),
                )
            )
        bound_rows.append(bound_row)
    if not original_data:
        return rows, None
    return bound_rows, RunButtonBinding(
        id=binding_id,
        platform_target=platform_target,
        thread_id=thread_id,
        origin_session_id=origin_session_id,
        original_button_data=tuple(original_data),
        created_at=utc_now_timestamp(),
    )


def _telegram_adapter(
    service: ChannelService,
    channel_id: str,
    agent_id: str,
    chat_id: str,
    *,
    action: TelegramAction | None = None,
    expected_basis: str | None = None,
) -> TelegramChannelAdapter:
    from core.channels.telegram import TelegramChannelAdapter

    adapter = service._connections.active_adapter(channel_id)
    if not isinstance(adapter, TelegramChannelAdapter) or adapter.bot_id is None:
        raise ChannelConfigError("The Telegram bot is not connected. Check the Channel settings.")
    current = service._storage.cached(channel_id)
    live = adapter._transport_config
    if live is None:
        live = service._connections.active_engine(channel_id).config
    if (
        not current.enabled
        or not live.enabled
        or current.platform != "telegram"
        or current.telegram_grants_basis != live.telegram_grants_basis
        or (expected_basis is not None and current.telegram_grants_basis != expected_basis)
    ):
        raise ChannelConfigError("The Telegram Channel changed. Use action=list to check access.")
    if current.agent_id != agent_id:
        granted = telegram_chats_for(current, agent_id)
        if chat_id not in granted or (
            action is not None
            and action.from_chat_id is not None
            and str(action.from_chat_id) not in granted
        ):
            raise ChannelConfigError("This Telegram chat is not shared with you. Use action=list.")
        if action is not None and action.action not in SHARED_TELEGRAM_ACTIONS:
            raise ChannelConfigError("Only the Channel's main Agent can manage pins and topics.")
    return adapter


async def _telegram_origin(service: ChannelService, origin: RouteFacts) -> RouteFacts:
    address = SessionAddress(
        project_id=None, agent_id=origin.agent_id, session_id=origin.session_id
    )
    try:
        session, _ = await service._chat_sessions.get_input_target_async(
            address, expected_generation_id=origin.generation_id
        )
    except ChatSessionError as error:
        raise ChannelConfigError("This Session ended. No Telegram action was taken.") from error
    stamp = await service._state.run_async(
        service._agent_store.capture_creation_identity, origin.agent_id
    )
    return replace(origin, generation_id=session.generation_id, agent_identity=stamp)


async def telegram_action(
    service: ChannelService,
    channel_id: str,
    action: TelegramAction,
    *,
    agent_id: str,
    origin: RouteFacts | None,
    expected_basis: str | None = None,
) -> TelegramReceipt:
    """Authorize the exact bot and both chats, then track confirmed deliveries."""
    channel_id = _normalize_channel_id(channel_id)
    chat_id = str(action.chat_id)
    thread_id = str(action.topic_id) if action.topic_id is not None else None

    def connection() -> TelegramChannelAdapter:
        return _telegram_adapter(
            service, channel_id, agent_id, chat_id, action=action, expected_basis=expected_basis
        )

    adapter = connection()
    bot_id = adapter.bot_id
    assert bot_id is not None
    if origin is None:
        raise ChannelConfigError("Telegram requires an Identity Agent Session.")
    if origin.agent_id != agent_id:
        raise ChannelConfigError("The Telegram sender does not match this Session.")
    origin = await _telegram_origin(service, origin)
    state = service._state
    if action.action in ("edit", "delete"):
        if action.message_id is None:
            raise ChannelConfigError("Use the message_id returned by telegram.")
        route = await state.run_async(
            state.telegram_message_route, channel_id, bot_id, chat_id, action.message_id
        )
        # A message ID identifies its chat-wide target. Bind replacement buttons
        # to its recorded topic even if the editor is in another one.
        author, thread_id = route if route else (None, None)
        owner = None
        if (
            author is not None
            and author.agent_id == agent_id
            and author.agent_identity == origin.agent_identity
            and author.generation_id
        ):
            sessions = service._chat_sessions
            owner = await sessions.run_async(sessions.generation_address, author.generation_id)
        if owner is None or owner.agent_id != agent_id or owner.project_id is not None:
            raise ChannelConfigError("You can only change your own tracked Telegram messages.")
    buttons = _normalize_outbound_buttons(
        [list(row) for row in action.buttons] if action.buttons is not None else None
    )

    async def record(part: TelegramReceipt) -> None:
        if not part.message_ids:
            return
        # A reply to the first post can arrive while later uploads are still running.
        await state.run_async(
            state.record_telegram_messages,
            channel_id,
            bot_id,
            str(part.chat_id),
            str(part.topic_id) if part.topic_id is not None else None,
            part.message_ids,
            origin,
        )

    saved: list[RunButtonBinding] = []
    started = False
    try:
        if buttons:
            buttons = await state.run_async(
                _bind_run_buttons,
                service,
                channel_id,
                buttons,
                platform_target=chat_id,
                thread_id=thread_id,
                run_origin=origin,
                saved=saved,
                telegram_bot_id=bot_id,
            )
        if connection() is not adapter or adapter.bot_id != bot_id:
            raise ChannelConfigError("The Telegram connection changed. Check the Channel first.")
        started = True
        receipt = await adapter.perform(replace(action, buttons=buttons), on_confirmed=record)
        if saved and receipt.buttons_unsent:
            await _discard_unsent_binding(service, channel_id, saved[0])
        if receipt.error is not None and not receipt.message_ids:
            raise receipt.error
        return replace(receipt, bot_id=bot_id)
    except BaseException as error:
        if saved and (
            not started or isinstance(error, ChannelError) and not error.possibly_delivered
        ):
            await _discard_unsent_binding(service, channel_id, saved[0])
        raise


async def send(
    service: ChannelService,
    channel_id: str,
    message: str | None,
    platform_target: str,
    *,
    files: list[FileData] | None = None,
    thread_id: str | None = None,
    buttons: list[list[InteractionButton]] | None = None,
    run_origin: RouteFacts | None = None,
    expected_agent_id: str | None = None,
    expected_platform: str | None = None,
) -> str | None:
    """Send and return the bound WhatsApp destination for the Session note."""
    normalized_id = _normalize_channel_id(channel_id)
    _check_chat_target(platform_target, thread_id)

    normalized_message: str | None
    if message is None:
        normalized_message = None
    elif isinstance(message, str) and message.strip():
        normalized_message = message
    else:
        raise ChannelConfigError("message must be a non-empty string when provided")

    normalized_files: list[FileData] | None
    if files is None:
        normalized_files = None
    elif not isinstance(files, list):
        raise ChannelConfigError("files must be a list of FileData when provided")
    else:
        normalized_files = []
        for file_data in files:
            if not isinstance(file_data, FileData):
                raise ChannelConfigError("files must contain FileData values only")
            normalized_files.append(file_data)

    normalized_buttons = _normalize_outbound_buttons(buttons)
    if run_origin is not None and not isinstance(run_origin, RouteFacts):
        raise ChannelConfigError("run_origin must be RouteFacts when provided")

    if normalized_message is None and not normalized_files:
        raise ChannelConfigError("at least one of message or files must be provided")

    saved: list[RunButtonBinding] = []
    sending = False
    try:
        adapter = _delivery_adapter(service, normalized_id, expected_agent_id, expected_platform)
        note_target = None
        if adapter.platform == "whatsapp" and platform_target == "self":
            note_target = bound_whatsapp_target(_whatsapp_route(adapter))
            platform_target = note_target
        outbound_buttons = normalized_buttons
        if run_origin is not None and normalized_buttons is not None:
            # One hop per database: the origin check on the Session database's
            # pool, then the ownership check and the binding it authorizes as one
            # unit on the Channel state's pool.
            chat_sessions = service._chat_sessions
            origin = SessionAddress(
                project_id=None, agent_id=run_origin.agent_id, session_id=run_origin.session_id
            )
            if not await chat_sessions.run_async(chat_sessions.exists, origin):
                raise ChannelConfigError(
                    f"Run-button origin Session does not exist: {run_origin.session_id}"
                )
            outbound_buttons = await service._state.run_async(
                _bind_run_buttons,
                service,
                normalized_id,
                normalized_buttons,
                platform_target=platform_target,
                thread_id=thread_id,
                run_origin=run_origin,
                saved=saved,
            )
            if service._connections.active_adapter(normalized_id) is not adapter:
                # The platform/account behind an explicit target may have changed.
                # The binding belongs to this attempt and is discarded below.
                raise ChannelError("The Channel connection changed while preparing delivery")
        sending = True
        await call_transport(
            adapter._transport_config,
            adapter.send,
            normalized_message,
            platform_target,
            files=normalized_files,
            thread_id=thread_id,
            buttons=outbound_buttons,
            possibly_delivered=True,
        )
        return note_target
    except BaseException as error:
        # Once the adapter started sending, only a failure that shows nothing was
        # delivered frees the binding: a tap on a delivered button must still work.
        unsent = not sending or (isinstance(error, ChannelError) and not error.possibly_delivered)
        if saved and unsent:
            await _discard_unsent_binding(service, normalized_id, saved[0])
        raise


async def _discard_unsent_binding(
    service: ChannelService, channel_id: str, binding: RunButtonBinding
) -> None:
    """Remove a binding whose message was not sent, even under repeated cancellation."""

    async def discard() -> None:
        try:
            await service._state.run_async(
                service._state.discard_run_button_binding, channel_id, binding.id
            )
        except Exception as cleanup_error:
            _LOGGER.warning(
                "Could not discard unsent Run-button binding (channel=%s): %s",
                channel_id,
                cleanup_error,
                exc_info=(type(cleanup_error), cleanup_error, cleanup_error.__traceback__),
            )

    await settle_before_cancelling(discard())


async def relay_completion_run(
    service: ChannelService, run: Run, reply_surface: ReplySurface
) -> None:
    """Relay a background completion Run to its Session's latest Channel target.

    Returns once the Run ended; its answer is owed durably and reaches the chat
    once the Channel is connected.
    """
    if reply_surface.kind != "channel" or reply_surface.channel_id is None:
        return
    address = SessionAddress(
        project_id=run.project_id,
        agent_id=run.agent_id,
        session_id=run.session_id,
    )
    _, metadata = await service._chat_sessions.get_with_metadata_async(
        address, expected_generation_id=run.expected_session_generation_id
    )
    raw_target = metadata.get("last_reply_target")
    if not isinstance(raw_target, dict):
        raise ChannelConfigError(f"Session has no Channel reply target: {run.session_id}")
    channel_id = raw_target.get("channel_id")
    platform_target = raw_target.get("platform_target")
    thread_id = raw_target.get("thread_id")
    # Exact Telegram replies can retarget a Session from another Channel.
    # Older such targets lack their own platform (see conversation routing).
    source = metadata.get("source_channel_id")
    inferred = (
        "telegram"
        if source and source != channel_id
        else metadata.get("platform", reply_surface.platform)
    )
    if (
        channel_id != reply_surface.channel_id
        or raw_target.get("platform", inferred) != reply_surface.platform
    ):
        raise ChannelConfigError(
            f"Session reply target does not match Channel {reply_surface.channel_id}"
        )
    if not isinstance(platform_target, str) or not platform_target:
        raise ChannelConfigError("Session Channel reply target is invalid")
    if thread_id is not None and (not isinstance(thread_id, str) or not thread_id):
        raise ChannelConfigError("Session Channel thread target is invalid")

    await _relay(
        service,
        run,
        ReplyPlanFacts(channel_id=channel_id, platform_target=platform_target, thread_id=thread_id),
        expected_platform=reply_surface.platform,
    )


async def relay_run_to_chat(
    service: ChannelService,
    run: Run,
    channel_id: str,
    platform_target: str,
    *,
    thread_id: str | None = None,
) -> None:
    """Relay one Run's answer to a chat of its Agent's Channel, owed durably first.

    Only Runs of Identity Sessions qualify, as only Identity Agents own Channels.
    Returns once the Run ended and its answer is owed.
    """
    normalized_id = _normalize_channel_id(channel_id)
    _check_chat_target(platform_target, thread_id)
    await _relay(
        service,
        run,
        ReplyPlanFacts(
            channel_id=normalized_id, platform_target=platform_target, thread_id=thread_id
        ),
    )


async def _relay(
    service: ChannelService,
    run: Run,
    reply_plan: ReplyPlanFacts,
    *,
    expected_platform: str | None = None,
) -> None:
    if run.project_id is not None:
        raise ChannelConfigError("Only Runs of an Identity Agent's Session reach a Channel chat")
    channel_id = reply_plan.channel_id
    saved = await service.get_channel(channel_id)
    engine = service._connections.active_engine(channel_id)
    for config in (saved, engine.config):
        # An additional Telegram Agent reaches the chats granted to it, like its Tool.
        granted = reply_plan.platform_target in telegram_chats_for(config, run.agent_id)
        if config.agent_id != run.agent_id and not granted:
            raise ChannelConfigError(
                f"Channel {channel_id} belongs to Agent {config.agent_id}, not {run.agent_id}"
            )
        if config.platform != (expected_platform or saved.platform):
            raise ChannelConfigError(
                f"Session reply surface no longer matches Channel {channel_id}"
            )
    if expected_platform is None and saved.platform == "whatsapp":
        # Capture an explicit destination at admission, even if the connection is down.
        # A Session's metadata already records its route, including the original 'self'.
        if reply_plan.platform_target == "self":
            route = await service.whatsapp_reply_target(channel_id)
            reply_plan = replace(reply_plan, platform_target=route)
        elif reply_plan.platform_target == bound_whatsapp_target("self"):
            reply_plan = replace(reply_plan, platform_target="self")
    origin = None
    if saved.platform == "telegram" and saved.agent_id != run.agent_id:
        origin = await _telegram_origin(
            service, RouteFacts(run.agent_id, run.session_id, run.expected_session_generation_id)
        )
        if service._connections.active_engine(channel_id) is not engine:
            raise ChannelConfigError("The Telegram Channel changed during relay admission.")
    await engine.relay_run(run, reply_plan, reply_origin=origin)


def _whatsapp_route(adapter: ChannelAdapter) -> str:
    route = getattr(adapter, "reply_target", None)
    if not isinstance(route, str) or not route:
        raise ChannelError(
            "WhatsApp has no active account. Check pairing in Channel settings.", retryable=True
        )
    return route


async def outbound_route(
    adapter: ChannelAdapter, platform_target: str, *, thread_id: str | None
) -> RouteFacts:
    return await call_transport(
        adapter._transport_config,
        adapter.ensure_outbound_session,
        platform_target,
        thread_id=thread_id,
    )


async def record_outbound_note(
    service: ChannelService,
    channel_id: str,
    platform_target: str,
    note: str,
    *,
    thread_id: str | None = None,
    skip_session_id: str | None = None,
    expected_agent_id: str | None = None,
    expected_platform: str | None = None,
    telegram_bot_id: int | None = None,
    telegram_basis: str | None = None,
) -> bool:
    """Add *note* to the Session that mirrors one chat.

    Only the main Agent's sends establish a conversation and its reply target.
    """
    normalized_id = _normalize_channel_id(channel_id)
    _check_chat_target(platform_target, thread_id)
    adapter: ChannelAdapter
    route: RouteFacts | None = None
    if expected_platform == "telegram" and telegram_bot_id is not None and expected_agent_id:
        bot = _telegram_adapter(
            service,
            normalized_id,
            expected_agent_id,
            platform_target,
            expected_basis=telegram_basis,
        )
        if bot.bot_id != telegram_bot_id:
            return False
        adapter = bot
        engine = service._connections.active_engine(normalized_id)
        if expected_agent_id != engine.config.agent_id:
            route = await engine.existing_channel_route(
                bot._conversation_facts_for_target(platform_target)
            )
            if route is None:
                return False
    else:
        adapter = _delivery_adapter(service, normalized_id, expected_agent_id, expected_platform)
    if route is None:
        route = await outbound_route(adapter, platform_target, thread_id=thread_id)
    if route.session_id == skip_session_id and expected_agent_id in (None, route.agent_id):
        return False
    chat_sessions = service._chat_sessions
    target = SessionAddress(project_id=None, agent_id=route.agent_id, session_id=route.session_id)
    # The lock serializes the note against an open Tool cycle of that Session.
    # It is task-reentrant, so a Run may write a note into its own Session.
    async with chat_sessions.write_lock(target):
        session = None
        if route.generation_id is not None:
            session, _ = await chat_sessions.get_input_target_async(
                target, expected_generation_id=route.generation_id
            )
        if (
            telegram_bot_id is not None
            and service._connections.active_adapter(normalized_id) is not adapter
        ):
            return False
        if session is not None:
            await session.add_note_async(note)
        else:
            await chat_sessions.run_async(_append_note, chat_sessions, target, note)
    return True


def _delivery_adapter(
    service: ChannelService,
    channel_id: str,
    expected_agent_id: str | None,
    expected_platform: str | None,
) -> ChannelAdapter:
    adapter = service._connections.active_adapter(channel_id)
    if expected_agent_id is not None or expected_platform is not None:
        # Use the receiver's own registration, including while it is being
        # replaced. A host-supplied receiver can instead use its current engine.
        config = adapter._transport_config
        if not isinstance(config, ChannelConfig):
            config = service._connections.active_engine(channel_id).config
        if expected_agent_id is not None and config.agent_id != expected_agent_id:
            raise ChannelConfigError("The Channel now belongs to another Agent")
        if expected_platform is not None and config.platform != expected_platform:
            raise ChannelConfigError("The Channel now uses another platform")
    return adapter


def _append_note(chat_sessions: ChatSessionManager, target: SessionAddress, note: str) -> None:
    chat_sessions.get_or_create(target).add_note(note)


def _check_chat_target(platform_target: str, thread_id: str | None) -> None:
    if not isinstance(platform_target, str) or not platform_target:
        raise ChannelConfigError("platform_target must be a non-empty string")
    if thread_id is not None and (not isinstance(thread_id, str) or not thread_id.strip()):
        raise ChannelConfigError("thread_id must be a non-empty string when provided")


def _bind_run_buttons(
    service: ChannelService,
    channel_id: str,
    buttons: list[list[InteractionButton]],
    *,
    platform_target: str,
    thread_id: str | None,
    run_origin: RouteFacts,
    saved: list[RunButtonBinding],
    telegram_bot_id: int | None = None,
) -> list[list[InteractionButton]]:
    """Check that the origin Agent owns the Channel, then persist its Run-button binding."""
    config = service._storage.get(channel_id)
    if run_origin.agent_id != config.agent_id and not (
        telegram_bot_id is not None
        and platform_target in telegram_chats_for(config, run_origin.agent_id)
    ):
        raise ChannelConfigError(
            f"Run-button origin agent {run_origin.agent_id} does not own Channel {channel_id}"
        )
    if config.platform == "telegram":
        platform_target, thread_id = telegram_binding_target(platform_target, thread_id)
    outbound_buttons, binding = _bind_outbound_run_buttons(
        buttons,
        platform_target=platform_target,
        thread_id=thread_id,
        origin_session_id=run_origin.session_id,
    )
    if binding is not None:
        if telegram_bot_id is not None:
            binding = replace(
                binding,
                bot_id=telegram_bot_id,
                origin_agent_id=run_origin.agent_id,
                origin_agent_identity=run_origin.agent_identity,
                origin_generation_id=run_origin.generation_id,
            )
        service._state.save_run_button_binding(channel_id, binding)
        # Recorded inside the worker: cancellation drains the worker but does not
        # return its result, and the caller must still discard the unsent binding.
        saved.append(binding)
    return outbound_buttons
