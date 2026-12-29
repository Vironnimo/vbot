"""Telegram channel adapter implementation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, override

from core.attachments import AttachmentStore
from core.channels.adapter import (
    ChannelAdapter,
    ConversationFacts,
    DeniedChatFacts,
    DeniedChatLog,
    FileData,
    RouteFacts,
    UpdateOffsetStore,
)
from core.channels.config import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    with_migrated_telegram_chat,
)
from core.channels.engine import ChannelConversationEngine
from core.extensions import (
    InteractionButton,
    InteractionEvent,
    InteractionResponder,
)
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

if TYPE_CHECKING:
    from ._telegram_actions import TelegramAction, TelegramReceipt
    from ._telegram_setup import TelegramSetup

from ._telegram_addressing import TelegramAddressing
from ._telegram_api import (
    _bot_request,
    _load_telegram_error,
    _load_telegram_ext,
    _PollingHealth,
    _telegram_error_boundary,
    _telegram_write,
)
from ._telegram_inbound import TelegramInboundBuffer
from ._telegram_inbox import TelegramInbox, TelegramInboxClaim, TelegramInput
from ._telegram_interactions import TelegramInteractions
from ._telegram_messages import (
    TELEGRAM_MESSAGE_LIMIT,
    _extract_message_text,
    _is_integer,
    _message_content,
    _metadata_values,
    _parse_message_id,
    _parse_platform_target,
    _parse_start_command,
    _render_poll,
    _render_structured_message,
    split_telegram_message,
)
from ._telegram_polling import TelegramPoller
from ._telegram_setup_api import (
    TelegramBotInfo,
    is_setup_start,
    is_setup_update,
    setup_start,
)
from ._telegram_transport import TELEGRAM_CAPTION_LIMIT, TelegramTransport

_LOGGER = get_logger("channels.telegram")
# Durable polling watermark and chat-migration writes; never on the Event Loop.
_STATE_IO_POOL = BoundedWorkerPool(name="telegram-state-io", max_workers=2)

_UNSUPPORTED_MESSAGE_TYPE_REPLY = "Sorry, this message type isn't supported yet."
# Telegram's first-contact ritual: every user's first DM to a bot is the /start command.
# It is translated into an internal note-driven Run so the agent greets in its own
# voice instead of the model receiving a literal "/start" user message.
_START_GREETING_PROMPT = (
    "The user has just opened this chat with Telegram's /start command. "
    "Greet them briefly in your own voice and let them know how you can help."
)
_CHAT_MIGRATED_REPLY = (
    "This group was upgraded by Telegram and has a new chat id. "
    "I've updated my configuration; the conversation continues here."
)
# Waits between attempts to initialize while the network is unavailable, about 30 s
# in all before a start fails to the supervisor.
_CONNECT_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0)
# Retries of the webhook deletion polling starts with; initializing just reached Telegram.
_BOOTSTRAP_RETRIES = 3
# Test seam: tests skip the connect retry waits.
_sleep = asyncio.sleep


class TelegramChannelAdapter(ChannelAdapter):
    """Telegram long-polling adapter for bidirectional channel messaging."""

    platform = "telegram"
    platform_display_name = "Telegram"

    def __init__(
        self,
        config: ChannelConfig,
        engine: ChannelConversationEngine,
        credential_resolver: Callable[[str], str],
        attachment_store: AttachmentStore | None = None,
        *,
        chat_migration_persister: Callable[[str, str], bool] | None = None,
        migration_account_is_current: Callable[[], bool] | None = None,
        retarget_keyboard: Callable[[str, str, str | None, set[str]], Awaitable[None]]
        | None = None,
        interaction_dispatcher: (
            Callable[[InteractionEvent, InteractionResponder], Awaitable[bool]] | None
        ) = None,
        update_offset_store: UpdateOffsetStore | None = None,
        capture_agent_identity: Callable[[str], str] | None = None,
        setup: TelegramSetup | None = None,
    ) -> None:
        self._config = config
        self._setup = setup
        self._retarget_keyboard = retarget_keyboard
        self._transport = TelegramTransport(
            config.id,
            self._require_bot,
            attachment_store,
            is_sensitive_input_text=self._is_sensitive_input_text,
            adopt_migration=self._adopt_outbound_migration,
            retarget_keyboard=self._retarget_migrated_keyboard if retarget_keyboard else None,
        )
        # Persists a group→supergroup chat-id swap into the channel config and
        # group access state (ChannelService wires it). It blocks, so the adapter
        # runs it on its state I/O pool; None keeps the swap runtime-only.
        self._chat_migration_persister = chat_migration_persister
        self._migration_account_is_current = migration_account_is_current
        self._addressing = TelegramAddressing(config.id, self.platform, update_offset_store)
        self._update_offset_store = update_offset_store
        if update_offset_store is not None:
            self._transport.record_reply_origin = self._addressing.record_relay_reply
        self._capture_agent_identity = capture_agent_identity
        self._polling_task: asyncio.Task[None] | None = None
        self._buffer_failure: BaseException | None = None
        self._handlers: list[Any] = []
        self._engine = engine

        token = credential_resolver(config.token_env_var)
        if not isinstance(token, str) or not token.strip():
            raise ChannelConfigError(
                f"Missing Telegram token in environment variable: {config.token_env_var}"
            )
        self._token = token.strip()

        self._application: Any | None = None
        self._polling_health: _PollingHealth | None = None
        self._token_rejected = False
        self._stop_event = asyncio.Event()
        self._allowed_chat_ids = frozenset(config.allowed_chat_ids)
        self._denied_chat_log = DeniedChatLog()
        self._inbound = TelegramInboundBuffer(
            config.id,
            self._engine.handle_inbound_text,
            self._engine.handle_inbound_media,
            self._on_buffer_failure,
        )

        self._interactions = TelegramInteractions(engine, self._inbound, interaction_dispatcher)

    @override
    async def start(self) -> None:
        """Start Telegram long-polling and wait until stop is requested."""
        self._engine.attach(self._transport)
        if self._application is not None:
            await self._stop_event.wait()
            return

        telegram_ext = _load_telegram_ext()
        polling_health = _PollingHealth(self._config.id, self._on_token_rejected)
        self._polling_health = polling_health
        application = self._build_application(telegram_ext, polling_health)
        self._handlers = self._build_message_handlers(telegram_ext)
        self._application = application
        self._stop_event.clear()

        # Initializing fetches the bot's own identity (getMe).
        await self._initialize(application)
        # The identity feeds the addressing facts (@mention and visible-name detection,
        # reply-to-bot checks, /cmd@botname suffix parsing) for group gating.
        self._set_bot_identity(application.bot.bot)
        store = self._update_offset_store
        if self._addressing.bot_id is None or store is None or self._capture_agent_identity is None:
            raise ChannelError(
                "Telegram polling requires a bot identity and a durable Channel inbox"
            )
        owner = await _STATE_IO_POOL.run(self._capture_agent_identity, self._config.agent_id)
        inbox = store.telegram_inbox(self._config.id, self._addressing.bot_id, owner)
        await inbox.database.run_writer_async(inbox.activate)
        offset = await inbox.database.run_async(
            store.load_update_offset, self._config.id, self._addressing.bot_id
        )
        for attempt in range(_BOOTSTRAP_RETRIES + 1):
            try:
                with _telegram_error_boundary(self._config.id):
                    await application.bot.delete_webhook(drop_pending_updates=False)
                break
            except ChannelError as error:
                if not error.retryable or attempt == _BOOTSTRAP_RETRIES:
                    raise
                await _sleep(max(2.0**attempt, error.retry_after or 0.0))
        poller = TelegramPoller(
            inbox,
            application.bot,
            polling_health,
            self._inbox_payload,
            self._dispatch_update,
            self._inbound.wait_idle,
        )
        self._report_connected()
        await self._interrupt_reassigned_inputs(inbox)
        task = asyncio.create_task(poller.run(offset), name=f"telegram:{self._config.id}:poll")
        self._polling_task = task
        task.add_done_callback(lambda _: self._stop_event.set())
        await self._stop_event.wait()
        if self._token_rejected:
            raise ChannelConfigError(
                f"Telegram rejected the bot token while polling (channel={self._config.id})"
            )
        if self._buffer_failure is not None:
            raise self._buffer_failure
        if task.done() and not task.cancelled():
            await task

    def _on_buffer_failure(self, error: BaseException) -> None:
        self._buffer_failure = error
        self._stop_event.set()

    async def _interrupt_reassigned_inputs(self, inbox: TelegramInbox) -> None:
        # Keep the old input away from the replacement Agent. Its allowed chat can
        # receive an interruption notice without creating or touching a Session.
        previous = await inbox.database.run_async(inbox.replaced_owner_inputs)
        for (owner, target, thread), update_ids in previous.items():
            claim = TelegramInboxClaim(replace(inbox, owner=owner), tuple(update_ids))
            if target is None or not self._is_chat_allowed(target):
                await claim.settle()
                continue
            conversation = replace(self._conversation_facts_for_target(target), thread_id=thread)
            await self._engine.interrupt_inbound(
                conversation,
                claim,
                "This chat now uses a different Agent. Please send your request again.",
                bot_id=inbox.bot,
            )

    def _is_sensitive_input_text(self, text: str) -> bool:
        return self._engine.is_sensitive_input_text(
            self._addressing.strip_bot_command_suffix(text, for_secret_check=True)
        )

    def _inbox_payload(self, update: Any) -> TelegramInput:
        chat = getattr(update, "effective_chat", None)
        if chat is None or not self._is_chat_allowed(str(chat.id)) or is_setup_update(update):
            return TelegramInput(update.update_id, None)
        raw: str = update.to_json()

        def sensitive(value: Any) -> bool:
            if isinstance(value, str):
                return (
                    self._token in value
                    or is_setup_start(value)
                    or self._is_sensitive_input_text(value)
                )
            if isinstance(value, dict):
                return any(sensitive(k) or sensitive(v) for k, v in value.items())
            if isinstance(value, list):
                return any(sensitive(v) for v in value)
            return False

        payload = None if sensitive(json.loads(raw)) else raw
        conversation = self._addressing.conversation_facts(update)
        if conversation is None:
            return TelegramInput(update.update_id, payload)
        message = update.effective_message
        if not self._engine.should_respond(conversation, (message.text, message.caption)):
            return TelegramInput(update.update_id, payload)
        return TelegramInput(
            update.update_id, payload, conversation.chat_id, conversation.thread_id
        )

    async def _dispatch_update(self, update: Any, claim: TelegramInboxClaim) -> None:
        # A link can arrive before the chat has access or after setup expires.
        # Only the approved initial replay can trigger an ordinary greeting.
        if is_setup_update(update):
            if update.managed_bot and self._setup:
                change = update.managed_bot
                self._setup.receive_managed(
                    self._config.id,
                    self._token,
                    str(change.user.id),
                    str(change.bot.id),
                    change.bot.username or "",
                )
            elif update.message and self._setup:
                result = setup_start(update.message, self._addressing.username)
                if result and self._setup.receive_start(self._config.id, self._token, *result):
                    conversation = self._addressing.conversation_facts(update)
                    if (
                        conversation is not None
                        and conversation.kind == "direct"
                        and self._is_chat_allowed(conversation.chat_id)
                    ):
                        await self._greet(conversation, "", claim)
            await claim.settle()
            return
        for handler in self._handlers:
            if handler.check_update(update):
                deferred = await handler.callback(update, claim)
                if deferred:
                    return
                break
        await claim.settle()

    async def _initialize(self, application: Any) -> None:
        """Initialize the application, riding out a network blip while connecting.

        A server start or a resume from sleep often finds the network not ready for
        a few seconds; only a longer outage fails the start to the supervisor.
        """
        for delay in (*_CONNECT_RETRY_DELAYS, None):
            try:
                with _telegram_error_boundary(self._config.id):
                    await application.initialize()
                return
            except ChannelError as error:
                if delay is None or not error.retryable:
                    raise
                wait = max(delay, error.retry_after or 0.0)
                _LOGGER.debug(
                    "Telegram connect failed, retrying (channel=%s delay=%.0fs): %s",
                    self._config.id,
                    wait,
                    error,
                )
                await _sleep(wait)

    def _on_token_rejected(self) -> None:
        # Let the supervisor report the rejected credential and reconnect.
        self._token_rejected = True
        self._stop_event.set()

    def _build_application(self, telegram_ext: Any, polling_health: _PollingHealth) -> Any:
        # Pace calls, but surface RetryAfter immediately. An owed answer must
        # release its durable send claim before waiting on a refused first part.
        rate_limiter = telegram_ext.AIORateLimiter(max_retries=0)
        # Both requests verify with the shared TLS context (``_telegram_api._tls_kwargs``).
        return (
            telegram_ext.Application.builder()
            .token(self._token)
            .rate_limiter(rate_limiter)
            .request(_bot_request(channel_id=self._config.id))
            .get_updates_request(_bot_request(health=polling_health))
            .build()
        )

    def _build_message_handlers(self, telegram_ext: Any) -> list[Any]:
        # UpdateType.MESSAGE restricts handlers to new messages: edited messages must not
        # trigger new Runs, and channel posts are out of scope for chat routing.
        new_messages_only = telegram_ext.filters.UpdateType.MESSAGE
        media_message_types = (
            telegram_ext.filters.PHOTO
            | telegram_ext.filters.Document.ALL
            | telegram_ext.filters.VOICE
            | telegram_ext.filters.AUDIO
            | telegram_ext.filters.VIDEO
            | telegram_ext.filters.VIDEO_NOTE
            | telegram_ext.filters.ANIMATION
        )
        # Location (incl. venue), contact, and poll messages are rendered as bracketed
        # text for the model instead of being dropped.
        structured_message_types = (
            telegram_ext.filters.LOCATION | telegram_ext.filters.CONTACT | telegram_ext.filters.POLL
        )
        # Everything else that is a real user message (stickers, dice, games, ...) gets
        # the polite unsupported-type reply instead of silence. Status updates (member
        # joined, pinned message, ...) are service noise, not user messages, and stay
        # excluded — migration status updates have their own handler above.
        unsupported_message_types = ~(
            telegram_ext.filters.TEXT
            | media_message_types
            | structured_message_types
            | telegram_ext.filters.StatusUpdate.ALL
        )
        return [
            # Migration service messages first: a group→supergroup upgrade changes the
            # chat id in place and would otherwise silently kill the allowlist match.
            telegram_ext.MessageHandler(
                telegram_ext.filters.StatusUpdate.MIGRATE & new_messages_only,
                self._handle_chat_migration,
            ),
            telegram_ext.MessageHandler(
                telegram_ext.filters.TEXT & new_messages_only,
                self._handle_inbound_message,
            ),
            telegram_ext.MessageHandler(
                media_message_types & new_messages_only,
                self._handle_inbound_media,
            ),
            telegram_ext.MessageHandler(
                structured_message_types & new_messages_only,
                self._handle_inbound_structured_message,
            ),
            telegram_ext.MessageHandler(
                unsupported_message_types & new_messages_only,
                self._handle_unsupported_message_type,
            ),
            # A button tap is a distinct update type (callback_query), not a message,
            # so this handler is additive and never wrapped with UpdateType.MESSAGE.
            telegram_ext.CallbackQueryHandler(self._handle_callback_query),
        ]

    @override
    async def stop(self) -> None:
        """Stop polling, hand buffered albums to the engine, and release resources."""
        self._stop_event.set()
        if self._polling_health is not None:
            self._polling_health.close()
        task = self._polling_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._polling_task = None
        await self._stop_workers()
        application, self._application = self._application, None
        if application is not None:
            await self._run_lifecycle_step(application.shutdown, "application.shutdown")
            await self._run_lifecycle_step(application.bot.shutdown, "bot.shutdown")

    @property
    def bot_id(self) -> int | None:
        return self._addressing.bot_id

    @property
    def bot_info(self) -> TelegramBotInfo | None:
        return self._addressing.bot_info

    def set_management_enabled(self, enabled: bool) -> None:
        """Refresh the live identity after a confirmed change to Telegram settings."""
        if self._addressing.bot_info is not None:
            self._addressing.bot_info = replace(self._addressing.bot_info, can_manage_bots=enabled)

    async def perform(
        self, action: TelegramAction, *, on_confirmed: Callable[[TelegramReceipt], Awaitable[None]]
    ) -> TelegramReceipt:
        if action.action not in ("edit", "delete"):
            return await self._transport.perform(action, on_confirmed=on_confirmed)
        key = (str(action.chat_id), str(action.message_id))
        async with self._interactions.keyboard_lock(key):
            receipt = await self._transport.perform(action, on_confirmed=on_confirmed)
            if not receipt.error:
                # Remember even an empty keyboard so a queued tap cannot restore it.
                self._interactions.remember_keyboard(key, action.buttons or ())
            return receipt

    @override
    async def send(
        self,
        message: str | None,
        platform_target: str,
        *,
        files: list[FileData] | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
    ) -> None:
        """Send one outbound message and optional attachments or buttons."""
        await self._transport.send(
            message, platform_target, files=files, thread_id=thread_id, buttons=buttons
        )

    # -- Inbound handlers -----------------------------------------------------------------

    async def _incoming_conversation(self, update: Any) -> ConversationFacts | None:
        conversation = self._addressing.conversation_facts(update)
        if conversation is None:
            return None
        if not self._is_chat_allowed(conversation.chat_id):
            self._record_denied_inbound(conversation, update)
            return None
        if conversation.kind == "group":
            sources = tuple(
                (conversation, value) for value in _metadata_values(update.effective_message)
            )
            if sources and await self._engine.reject_group_keys(conversation, sources):
                return None
        return conversation

    async def _handle_inbound_message(
        self,
        update: Any,
        claim: TelegramInboxClaim | None,
    ) -> bool:

        conversation = await self._incoming_conversation(update)
        if conversation is None:
            return False

        message_text = _extract_message_text(update)
        if message_text is None:
            return False

        message = getattr(update, "effective_message", None)
        if message is None:
            return False

        forwarded = getattr(message, "forward_origin", None) is not None
        if forwarded:
            check = self._addressing.strip_bot_command_suffix(message_text, for_secret_check=True)
            if await self._engine.reject_forwarded_secret(conversation, check, claim):
                return False
        else:
            message_text = self._addressing.strip_bot_command_suffix(message_text)

        # /start is Telegram's first-contact ritual in private chats; groups keep the
        # normal command/gating path (where an unknown /start is simply not addressed).
        if not forwarded and conversation.kind == "direct":
            start_payload = _parse_start_command(message_text)
            if start_payload is not None:
                if (
                    not start_payload
                    and self._setup
                    and self._setup.greeting_pending(
                        self._config.id, self._token, conversation.chat_id
                    )
                ):
                    # A bare Start tapped before pairing must not greet the user twice.
                    return False
                await self._greet(conversation, start_payload, claim)
                return False

        # Commands must retain their immediate semantics. Normal text is held
        # for one short settle window because Telegram represents a comment entered in
        # the forwarding UI as a plain message immediately before the forwarded media.
        has_message_id = _parse_message_id(conversation.message_id) is not None
        if (
            not forwarded
            and has_message_id
            and message_text.startswith("/")
            and self._engine.is_command(message_text)
        ):
            await self._inbound.flush_chat(conversation.chat_id)
            await self._engine.handle_inbound_text(conversation, message_text, inbox_claim=claim)
            return False

        conversation = await self._addressing.with_reply_origin(conversation, message)
        await self._inbound._buffer_possible_forward_comment(
            conversation,
            message_text,
            message,
            claim,
            excerpt=self._transport.selected_quote(message)
            if conversation.kind == "direct"
            else None,
        )
        return True

    async def _greet(
        self, conversation: ConversationFacts, payload: str, claim: TelegramInboxClaim | None
    ) -> None:
        await self._inbound.flush_chat(conversation.chat_id)
        await self._engine.trigger_internal_reply(
            conversation, _start_greeting_prompt(payload), inbox_claim=claim
        )

    async def _handle_inbound_media(self, update: Any, claim: TelegramInboxClaim | None) -> bool:

        conversation = await self._incoming_conversation(update)
        if conversation is None:
            return False

        message = getattr(update, "effective_message", None)
        if message is None:
            return False

        caption = getattr(message, "caption", None)
        if getattr(message, "forward_origin", None) is not None and caption:
            check = self._addressing.strip_bot_command_suffix(caption, for_secret_check=True)
            if await self._engine.reject_forwarded_secret(conversation, check, claim):
                return False
        conversation = await self._addressing.with_reply_origin(conversation, message)
        await self._inbound.add_media(conversation, message, claim)
        return True

    async def _handle_inbound_structured_message(
        self, update: Any, claim: TelegramInboxClaim | None
    ) -> None:
        """Route a location/contact/poll message as rendered text into the engine."""

        conversation = await self._incoming_conversation(update)
        if conversation is None:
            return

        message = getattr(update, "effective_message", None)
        if message is None:
            return

        text = _render_structured_message(message)
        if text is None:
            return

        conversation = await self._addressing.with_reply_origin(conversation, message)
        await self._inbound.flush_chat(conversation.chat_id)
        await self._engine.handle_inbound_text(
            conversation,
            text,
            rendered_text=_message_content(
                message, _render_poll(getattr(message, "poll", None)) or text
            ),
            raw_message=message,
            inbox_claim=claim,
        )

    async def _handle_chat_migration(self, update: Any, claim: TelegramInboxClaim | None) -> None:
        """Adopt the new chat id when Telegram upgrades a group to a supergroup.

        The upgrade changes the chat id in place; without this the allowlist stops
        matching and the bot silently goes dead in that chat. The allowlist swap is
        applied to the running adapter, the conversation anchor is bridged so the
        session history continues seamlessly, and then the swap and the group access
        persist. Only a repeated announcement would repair a crash between the steps,
        so the order decides what such a crash leaves: an unpersisted swap keeps the
        new chat visibly denied, and allowing it by hand continues the bridged
        history instead of silently answering in an empty Session.
        """
        message = getattr(update, "effective_message", None)
        chat = getattr(update, "effective_chat", None)
        if message is None or chat is None:
            return
        chat_id = getattr(chat, "id", None)
        if not _is_integer(chat_id):
            return

        migrate_to = getattr(message, "migrate_to_chat_id", None)
        migrate_from = getattr(message, "migrate_from_chat_id", None)
        if _is_integer(migrate_to):
            old, new = chat_id, migrate_to
        elif _is_integer(migrate_from):
            old, new = migrate_from, chat_id
        else:
            return

        if not await self._migration_is_current() or not await self._adopt_chat_migration(
            old, new, require_persistence=claim is not None
        ):
            return
        try:
            await self.send(_CHAT_MIGRATED_REPLY, str(new))
        except ChannelError as error:
            # Best-effort courtesy note; the migration itself already succeeded.
            _LOGGER.warning(
                "Cannot confirm chat migration in new chat (channel=%s): %s",
                self._config.id,
                error,
            )

    async def _migration_is_current(self) -> bool:
        check = self._migration_account_is_current
        return check is None or await _STATE_IO_POOL.run(check)

    async def _retarget_migrated_keyboard(
        self, old: str, new: str, thread: str | None, bindings: set[str]
    ) -> None:
        if not await self._migration_is_current():
            raise ChannelError("Telegram group migration could not be verified")
        assert self._retarget_keyboard is not None
        await self._retarget_keyboard(old, new, thread, bindings)

    async def _adopt_outbound_migration(self, old: int, new: int) -> bool:
        if not await self._migration_is_current():
            return False
        if await self._adopt_chat_migration(old, new):
            return True
        # An owed reply can still name the old group after an adapter restart.
        # Telegram confirmed the move for this request and the destination was
        # already approved; no access or Session state needs migrating again.
        if str(new) in self._allowed_chat_ids and self._transport.current_chat_id(old) in {
            old,
            new,
        }:
            self._transport.remember_migration(old, new)
            return True
        return False

    async def _adopt_chat_migration(
        self, old: int, new: int, *, require_persistence: bool = False
    ) -> bool:
        old_chat_id, new_chat_id = str(old), str(new)
        if old >= 0 or new >= 0 or old == new or old_chat_id not in self._allowed_chat_ids:
            return False
        self._transport.remember_migration(old, new)
        self._allowed_chat_ids = frozenset(
            new_chat_id if allowed == old_chat_id else allowed for allowed in self._allowed_chat_ids
        )
        _LOGGER.info(
            "Telegram chat migrated to supergroup (channel=%s)",
            self._config.id,
        )

        try:
            await self._engine.migrate_group_conversation(old_chat_id, new_chat_id)
        except Exception as error:
            if require_persistence:
                raise
            _LOGGER.error(
                "Cannot bridge migrated chat conversation (channel=%s): %s",
                self._config.id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

        persister = self._chat_migration_persister

        async def persist_and_publish() -> None:
            if persister is not None and not await _STATE_IO_POOL.run(
                persister, old_chat_id, new_chat_id
            ):
                return
            # A draining adapter applies only the verified id change to its own
            # config. It cannot adopt a replacement adapter's Agent or grants.
            if self._transport_config is not None:
                self._transport_config = with_migrated_telegram_chat(
                    self._transport_config, old_chat_id, new_chat_id
                )
            self._engine.adopt_migrated_telegram_chat(old_chat_id, new_chat_id)

        try:
            await settle_before_cancelling(persist_and_publish())
        except Exception as error:
            if require_persistence:
                raise
            _LOGGER.error(
                "Cannot persist migrated chat id (channel=%s): %s",
                self._config.id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

        return True

    async def _handle_unsupported_message_type(
        self, update: Any, claim: TelegramInboxClaim | None
    ) -> None:
        """Reply to allowed chats that this message type cannot be processed yet."""

        conversation = self._addressing.conversation_facts(update)
        if conversation is None:
            return

        if not self._is_chat_allowed(conversation.chat_id):
            self._record_denied_inbound(conversation, update)
            return

        # Unaddressed group messages are dropped, so an unsupported-type reply would be
        # spam (e.g. for every sticker in a group). Same gating decision as real media.
        if not self._engine.should_respond(conversation):
            return

        await self._inbound.flush_chat(conversation.chat_id)
        # Same reply semantics as engine replies: group replies reference the message
        # they answer, and the reply follows the message into its forum topic.
        if claim and not await claim.settle():
            return
        await self._transport.send_text(
            conversation.chat_id,
            _UNSUPPORTED_MESSAGE_TYPE_REPLY,
            reply_to_message_id=(conversation.message_id if conversation.kind == "group" else None),
            thread_id=conversation.thread_id,
        )

    async def _handle_callback_query(self, update: Any, claim: TelegramInboxClaim | None) -> None:
        """Turn a Telegram button tap (callback_query) into a dispatched interaction.

        Checklist item taps (reserved ``chk:``) flip their glyph in place and
        extension-owned taps stay deterministic and in-process. The reserved
        ``run:`` prefix instead enters the conversation engine and its per-chat FIFO
        because it deliberately wakes the agent. Identity and the allowlist gate
        reuse the same inbound plumbing as messages. Every tap is acknowledged
        exactly once — by the Run path, the checklist toggle, an extension handler,
        or the fallback here — so the tapper's spinner always stops.
        """

        callback = getattr(update, "callback_query", None)
        if callback is None:
            return

        data = getattr(callback, "data", None)
        message = getattr(callback, "message", None)
        conversation = self._addressing.conversation_facts(update)
        if (
            not isinstance(data, str)
            or not data
            or message is None
            or conversation is None
            or conversation.message_id is None
        ):
            await self._best_effort_ack(callback)
            return

        if not self._is_chat_allowed(conversation.chat_id):
            self._record_denied_inbound(conversation, update)
            await self._best_effort_ack(callback)
            return

        await self._interactions.dispatch(self._require_bot(), callback, conversation, claim)

    async def _best_effort_ack(self, callback: Any) -> None:
        """Silently acknowledge a tap; a Bot API failure here is logged, never fatal."""
        try:
            await _telegram_write(self._config.id, callback.answer)
        except Exception as error:
            _LOGGER.debug(
                "Telegram callback ack failed (channel=%s): %s",
                self._config.id,
                error,
            )

    @override
    async def ensure_outbound_session(
        self, platform_target: str, *, thread_id: str | None = None
    ) -> RouteFacts:
        """Ensure the Session mirroring an outbound Telegram chat exists with channel context."""
        return await self._engine.ensure_channel_session(
            replace(self._conversation_facts_for_target(platform_target), thread_id=thread_id)
        )

    def _conversation_facts_for_target(self, platform_target: str) -> ConversationFacts:
        chat_id = self._transport.current_chat_id(_parse_platform_target(platform_target))
        # Telegram private chats use chat_id == user_id, and group chats (negative ids) ignore
        # dm_scope, so the chat id alone determines the routed session for a proactive send.
        return ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=str(chat_id),
            user_id=str(chat_id),
            access_scope_id=str(chat_id) if chat_id < 0 else None,
            thread_id=None,
            kind="group" if chat_id < 0 else "direct",
        )

    def _set_bot_identity(self, bot_user: Any) -> None:
        self._addressing.set_bot_identity(bot_user)
        self._transport.bot_id = self._addressing.bot_id

    def _is_chat_allowed(self, chat_id: str) -> bool:
        # D8: empty allowed_chat_ids means deny all inbound chats.
        return chat_id in self._allowed_chat_ids

    @override
    def denied_chats(self) -> list[DeniedChatFacts]:
        return self._denied_chat_log.entries()

    def _record_denied_inbound(self, conversation: ConversationFacts, update: Any) -> None:
        """Record an allowlist-denied inbound message for status/discovery surfaces.

        External identifiers and display names stay in channel status only.
        """
        display_name = self._denied_chat_display_name(conversation, update)
        is_new_chat = self._denied_chat_log.record(
            chat_id=conversation.chat_id,
            kind=conversation.kind,
            display_name=display_name,
        )
        log = _LOGGER.info if is_new_chat else _LOGGER.debug
        log(
            "Inbound Telegram message from chat not in allowlist "
            "(channel=%s kind=%s); chat id recorded in channel status",
            self._config.id,
            conversation.kind,
        )

    def _denied_chat_display_name(
        self,
        conversation: ConversationFacts,
        update: Any,
    ) -> str | None:
        if conversation.kind == "group":
            title = getattr(getattr(update, "effective_chat", None), "title", None)
            if isinstance(title, str) and title.strip():
                return title.strip()
            return None
        return conversation.user_display_name

    # -- Lifecycle helpers ----------------------------------------------------------------

    async def _stop_workers(self) -> None:
        await self._inbound.stop()

    async def _run_lifecycle_step(self, operation: Any, label: str) -> None:
        try:
            await operation()
        except RuntimeError:
            return
        except Exception as error:
            if self._token_rejected and isinstance(error, _load_telegram_error().InvalidToken):
                # The updater re-raises the rejection that ended its polling; start()
                # already failed with it.
                return
            _LOGGER.warning(
                "Telegram adapter lifecycle step failed (%s channel=%s): %s",
                label,
                self._config.id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    def _require_bot(self) -> Any:
        application = self._application
        if application is None:
            raise ChannelError(f"Telegram channel is not running: {self._config.id}")
        return application.bot


def _start_greeting_prompt(start_payload: str) -> str:
    if not start_payload:
        return _START_GREETING_PROMPT
    # Deep links (t.me/<bot>?start=<payload>) deliver a parameter worth surfacing.
    return f'{_START_GREETING_PROMPT} They arrived with the start parameter "{start_payload}".'


__all__ = [
    "TELEGRAM_CAPTION_LIMIT",
    "TELEGRAM_MESSAGE_LIMIT",
    "TelegramChannelAdapter",
    "split_telegram_message",
]
