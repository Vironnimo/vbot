"""Telegram channel adapter implementation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, override
from weakref import WeakValueDictionary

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
from core.channels.checklist import same_checklist, toggled_checklist_buttons
from core.channels.config import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    with_migrated_telegram_chat,
)
from core.channels.engine import ChannelConversationEngine
from core.extensions import (
    CHECKLIST_PREFIX,
    RUN_TRIGGER_PREFIX,
    InteractionButton,
    InteractionEvent,
    InteractionResponder,
)
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

if TYPE_CHECKING:
    from ._telegram_actions import TelegramAction, TelegramReceipt
    from ._telegram_setup import TelegramSetup

from ._telegram_api import (
    _bot_request,
    _load_telegram_error,
    _load_telegram_ext,
    _markup_to_buttons,
    _observed_polling_request,
    _PollingHealth,
    _telegram_error_boundary,
    _TelegramInteractionResponder,
)
from ._telegram_inbound import TelegramInboundBuffer
from ._telegram_inbox import TelegramInbox, TelegramInboxClaim, TelegramInput
from ._telegram_messages import (
    TELEGRAM_MESSAGE_LIMIT,
    _compile_display_name_pattern,
    _extract_message_text,
    _is_integer,
    _parse_message_id,
    _parse_platform_target,
    _parse_start_command,
    _render_poll,
    _render_structured_message,
    _telegram_bot_display_name,
    _telegram_message_id,
    _user_display_name,
    split_telegram_message,
    telegram_binding_target,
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
_INTERACTION_ALREADY_HANDLED_REPLY = "This action was already handled."
_INTERACTION_UNAVAILABLE_REPLY = "This action is no longer available."
# Retries for a send that Telegram answers with RetryAfter (flood control), honoring the
# server-provided delay — the project convention of max 3 retries for transient errors.
_SEND_MAX_RETRIES = 3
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
        # Routes a button tap to the extension registered for its callback prefix.
        # Reads the live extension registry (bound method), so an extension
        # reload/disable needs no channel re-wiring — the next tap uses the current
        # registry. None means taps are always acknowledged but never dispatched.
        self._interaction_dispatcher = interaction_dispatcher
        self._recent_keyboards: OrderedDict[
            tuple[str, str], tuple[tuple[InteractionButton, ...], ...]
        ] = OrderedDict()
        self._keyboard_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._update_offset_store = update_offset_store
        if update_offset_store is not None:
            self._transport.record_reply_origin = self._record_relay_reply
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
        self._bot_id: int | None = None
        self._bot_username: str | None = None
        self._bot_info: TelegramBotInfo | None = None
        self._bot_address_patterns: tuple[re.Pattern[str], ...] = ()
        self._inbound = TelegramInboundBuffer(
            config.id,
            self._engine.handle_inbound_text,
            self._engine.handle_inbound_media,
            self._on_buffer_failure,
        )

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
        if self._bot_id is None or store is None or self._capture_agent_identity is None:
            raise ChannelError(
                "Telegram polling requires a bot identity and a durable Channel inbox"
            )
        owner = await _STATE_IO_POOL.run(self._capture_agent_identity, self._config.agent_id)
        inbox = store.telegram_inbox(self._config.id, self._bot_id, owner)
        await inbox.database.run_writer_async(inbox.activate)
        offset = await inbox.database.run_async(
            store.load_update_offset, self._config.id, self._bot_id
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
        return self._engine.is_sensitive_input_text(self._strip_bot_command_suffix(text.lstrip()))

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
        conversation = self._conversation_facts(update)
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
                result = setup_start(update.message, self._bot_username)
                if result and self._setup.receive_start(self._config.id, self._token, *result):
                    conversation = self._conversation_facts(update)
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
        # AIORateLimiter paces outbound calls against Telegram's flood limits (~30 msg/s
        # overall, 20 msg/min per group) so multi-chunk replies and media groups do not
        # trip flood control, and retries a send Telegram answers with RetryAfter. Without
        # it a rate-limit error mid-reply loses the remaining chunks.
        rate_limiter = telegram_ext.AIORateLimiter(max_retries=_SEND_MAX_RETRIES)
        # Both requests verify with the shared TLS context (``_telegram_api._tls_kwargs``).
        return (
            telegram_ext.Application.builder()
            .token(self._token)
            .rate_limiter(rate_limiter)
            .request(_bot_request())
            .get_updates_request(_observed_polling_request(polling_health))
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
        return self._bot_id

    @property
    def bot_info(self) -> TelegramBotInfo | None:
        return self._bot_info

    def set_management_enabled(self, enabled: bool) -> None:
        """Refresh the live identity after a confirmed change to Telegram settings."""
        if self._bot_info is not None:
            self._bot_info = replace(self._bot_info, can_manage_bots=enabled)

    async def perform(
        self, action: TelegramAction, *, on_confirmed: Callable[[TelegramReceipt], Awaitable[None]]
    ) -> TelegramReceipt:
        if action.action not in ("edit", "delete"):
            return await self._transport.perform(action, on_confirmed=on_confirmed)
        key = (str(action.chat_id), str(action.message_id))
        async with self._keyboard_locks.setdefault(key, asyncio.Lock()):
            receipt = await self._transport.perform(action, on_confirmed=on_confirmed)
            if not receipt.error:
                # Remember even an empty keyboard so a queued tap cannot restore it.
                self._remember_keyboard(key, action.buttons or ())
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

    async def _handle_inbound_message(
        self,
        update: Any,
        claim: TelegramInboxClaim | None,
    ) -> bool:

        conversation = self._conversation_facts(update)
        if conversation is None:
            return False

        if not self._is_chat_allowed(conversation.chat_id):
            self._record_denied_inbound(conversation, update)
            return False

        message_text = _extract_message_text(update)
        if message_text is None:
            return False

        message_text = self._strip_bot_command_suffix(message_text)
        message = getattr(update, "effective_message", None)
        if message is None:
            return False

        # /start is Telegram's first-contact ritual in private chats; groups keep the
        # normal command/gating path (where an unknown /start is simply not addressed).
        if conversation.kind == "direct":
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
            has_message_id
            and message_text.startswith("/")
            and self._engine.is_command(message_text)
        ):
            await self._inbound.flush_chat(conversation.chat_id)
            await self._engine.handle_inbound_text(conversation, message_text, inbox_claim=claim)
            return False

        conversation = await self._with_reply_origin(conversation, message)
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

    def _strip_bot_command_suffix(self, text: str) -> str:
        # Telegram group clients send commands as `/cmd@botusername`. Strip the suffix
        # only when it addresses this bot; `/cmd@otherbot` stays unchanged and is never
        # treated as our command.
        username = self._bot_username
        if not username or not text.startswith("/"):
            return text

        # Match Chat's command boundary, including tabs and newlines. Keep
        # the argument exactly as written, even if it ends in the bot's name.
        first_token = text.split(maxsplit=1)[0]
        command, at_sign, suffix = first_token.partition("@")
        if not at_sign or suffix.casefold() != username.casefold():
            return text
        return command + text[len(first_token) :]

    async def _handle_inbound_media(self, update: Any, claim: TelegramInboxClaim | None) -> bool:

        conversation = self._conversation_facts(update)
        if conversation is None:
            return False

        if not self._is_chat_allowed(conversation.chat_id):
            self._record_denied_inbound(conversation, update)
            return False

        message = getattr(update, "effective_message", None)
        if message is None:
            return False

        conversation = await self._with_reply_origin(conversation, message)
        comment, conversation = await self._inbound._take_forward_comment_for_media(
            conversation, message
        )
        media_group_id = getattr(message, "media_group_id", None)
        if media_group_id is not None:
            self._inbound._buffer_album_message(
                str(media_group_id),
                conversation,
                message,
                comment=comment,
                claim=claim,
            )
            return True

        await self._inbound.flush_chat(conversation.chat_id)
        await self._inbound.dispatch_media(
            conversation, (message,), comment, [claim] if claim else []
        )
        return True

    async def _handle_inbound_structured_message(
        self, update: Any, claim: TelegramInboxClaim | None
    ) -> None:
        """Route a location/contact/poll message as rendered text into the engine."""

        conversation = self._conversation_facts(update)
        if conversation is None:
            return

        if not self._is_chat_allowed(conversation.chat_id):
            self._record_denied_inbound(conversation, update)
            return

        message = getattr(update, "effective_message", None)
        if message is None:
            return

        text = _render_structured_message(message)
        if text is None:
            return

        conversation = await self._with_reply_origin(conversation, message)
        await self._inbound.flush_chat(conversation.chat_id)
        await self._engine.handle_inbound_text(
            conversation,
            text,
            rendered_text=_render_poll(getattr(message, "poll", None)),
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

        conversation = self._conversation_facts(update)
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
        conversation = self._conversation_facts(update)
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

        reply_markup = getattr(message, "reply_markup", None)
        key = (conversation.chat_id, conversation.message_id)
        prefix = data.partition(":")[0]
        responder = _TelegramInteractionResponder(
            self._require_bot(),
            callback_id=str(getattr(callback, "id", "")),
            chat_id=int(conversation.chat_id),
            message_id=int(conversation.message_id),
            channel_id=self._config.id,
            reply_markup=reply_markup,
            # Extensions can also replace a keyboard with a Run button. Run taps
            # themselves settle the checklist on admission, before the close edit.
            on_keyboard_edit=None
            if prefix == RUN_TRIGGER_PREFIX
            else lambda rows: self._remember_keyboard(key, rows),
        )
        inline_keyboard = getattr(reply_markup, "inline_keyboard", None)
        text_value = getattr(message, "text", None)
        event = InteractionEvent(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=conversation.chat_id,
            user_id=conversation.user_id,
            message_id=conversation.message_id,
            data=data,
            buttons=_markup_to_buttons(inline_keyboard),
            text=text_value if isinstance(text_value, str) else None,
            user_display_name=conversation.user_display_name,
            thread_id=conversation.thread_id,
        )

        if prefix in (CHECKLIST_PREFIX, RUN_TRIGGER_PREFIX):
            # Hold through the Bot API write and its confirmation, not just the
            # snapshot check: an older in-flight edit could undo a replacement.
            async with self._keyboard_locks.setdefault(key, asyncio.Lock()):
                await self._handle_reserved_tap(conversation, event, responder, claim)
            return

        if self._interaction_dispatcher is not None:
            async with self._engine.external_action(
                conversation, claim, bot_id=self._bot_id
            ) as admitted:
                if not admitted:
                    return
                await self._interaction_dispatcher(event, responder)
        if not responder.answered:
            with contextlib.suppress(ChannelError):
                await responder.answer()

    async def _handle_reserved_tap(
        self,
        conversation: ConversationFacts,
        event: InteractionEvent,
        responder: _TelegramInteractionResponder,
        claim: TelegramInboxClaim | None,
    ) -> None:
        key = (event.chat_id, event.message_id)
        data = event.data
        prefix = data.partition(":")[0]
        snapshot = event.buttons
        # A delayed tap can arrive with either the old or the new markup. Check
        # both the layout and the tapped button before claiming a Run binding.
        # A Run tap with no markup and no local history still uses its binding.
        if snapshot or key in self._recent_keyboards or prefix == CHECKLIST_PREFIX:
            recent = self._recent_keyboards.get(key, snapshot)
            tapped = next((b for row in snapshot for b in row if b.data == data), None)
            if not any(tapped in row for row in recent) or not same_checklist(recent, snapshot):
                with contextlib.suppress(ChannelError):
                    await responder.answer(_INTERACTION_UNAVAILABLE_REPLY, alert=True)
                return
            if recent != snapshot:
                event = replace(event, buttons=recent)

        if prefix == RUN_TRIGGER_PREFIX:
            await self._inbound.flush_chat(conversation.chat_id)
            # A reserved-prefix tap wakes the agent instead of an extension. Bound
            # buttons first claim their durable origin and repoint the conversation;
            # legacy buttons keep the current Channel route. Only accepted or terminal
            # taps close the keyboard, while busy/denied taps remain retryable.
            try:
                outcome = await self._engine.trigger_interaction_reply(
                    conversation, event, inbox_claim=claim
                )
            except Exception as error:
                _LOGGER.error(
                    "Telegram Run-button handling failed (channel=%s): %s",
                    self._config.id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                with contextlib.suppress(ChannelError):
                    await responder.answer(_INTERACTION_UNAVAILABLE_REPLY, alert=True)
                if claim is not None:
                    raise
                return

            answer_text = None
            answer_alert = False
            close_keyboard = outcome == "enqueued"
            if outcome == "already_handled":
                answer_text = _INTERACTION_ALREADY_HANDLED_REPLY
                close_keyboard = True
            elif outcome == "unavailable":
                answer_text = _INTERACTION_UNAVAILABLE_REPLY
                answer_alert = True
                close_keyboard = True
            with contextlib.suppress(ChannelError):
                await responder.answer(answer_text, alert=answer_alert)
            if close_keyboard:
                # Done can be the first tap. Block an already queued item tap
                # even when no previous edit created a cache entry.
                if any(
                    button.data.startswith(f"{CHECKLIST_PREFIX}:")
                    for row in snapshot
                    for button in row
                ):
                    self._remember_keyboard(key, ())
                with contextlib.suppress(ChannelError):
                    await responder.edit(buttons=[])
            return

        if prefix == CHECKLIST_PREFIX:
            # Poll callbacks are serialized, but their keyboards can predate earlier taps.
            buttons = toggled_checklist_buttons(event.buttons, data)
            try:
                await responder.edit(buttons=buttons)
            except ChannelError:
                with contextlib.suppress(ChannelError):
                    await responder.answer(
                        "Could not confirm the change. Check the list.", alert=True
                    )
                return
            with contextlib.suppress(ChannelError):
                await responder.answer()
            return

    def _remember_keyboard(
        self,
        key: tuple[str, str],
        buttons: Sequence[Sequence[InteractionButton]],
    ) -> None:
        self._recent_keyboards[key] = tuple(tuple(row) for row in buttons)
        self._recent_keyboards.move_to_end(key)
        if len(self._recent_keyboards) > 256:
            self._recent_keyboards.popitem(last=False)

    async def _best_effort_ack(self, callback: Any) -> None:
        """Silently acknowledge a tap; a Bot API failure here is logged, never fatal."""
        try:
            await callback.answer()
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

    # -- Update parsing -------------------------------------------------------------------

    def _conversation_facts(self, update: Any) -> ConversationFacts | None:
        message = getattr(update, "effective_message", None)
        chat = getattr(update, "effective_chat", None)
        user = getattr(update, "effective_user", None)
        if message is None or chat is None or user is None:
            return None

        chat_id = getattr(chat, "id", None)
        user_id = getattr(user, "id", None)
        if not (_is_integer(chat_id) and _is_integer(user_id)):
            return None

        # message_thread_id is only a topic when is_topic_message is set: in non-forum
        # supergroups Telegram also fills it for plain reply threads, and sending a
        # message_thread_id back into a non-forum group fails with "thread not found".
        thread_id_raw = getattr(message, "message_thread_id", None)
        is_topic_message = bool(getattr(message, "is_topic_message", False))
        thread_id = str(thread_id_raw) if is_topic_message and _is_integer(thread_id_raw) else None
        _, thread_id = telegram_binding_target(str(chat_id), thread_id)

        return ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=str(chat_id),
            user_id=str(user_id),
            access_scope_id=str(chat_id) if chat_id < 0 else None,
            thread_id=thread_id,
            # Telegram group chats are identified by negative chat ids.
            kind="group" if chat_id < 0 else "direct",
            user_display_name=_user_display_name(user),
            message_id=_telegram_message_id(message),
            mentioned_bot=self._mentions_bot(message),
            is_reply_to_bot=self._is_reply_to_bot(message),
            telegram_bot_id=self._bot_id,
        )

    async def _with_reply_origin(
        self, conversation: ConversationFacts, message: Any
    ) -> ConversationFacts:
        state = self._update_offset_store
        bot_id = conversation.telegram_bot_id
        if state is None or bot_id is None or not conversation.is_reply_to_bot:
            return conversation
        replied_message = getattr(message, "reply_to_message", None)
        message_id = _parse_message_id(_telegram_message_id(replied_message))
        if not message_id:
            return conversation
        origin = await state.run_async(
            state.telegram_message_origin,
            self._config.id,
            bot_id,
            conversation.chat_id,
            message_id,
            thread_id=conversation.thread_id,
        )
        return replace(conversation, reply_origin=origin) if origin is not None else conversation

    async def _record_relay_reply(self, message: Any, *, origin: RouteFacts, bot_id: int) -> None:
        state = self._update_offset_store
        if state is None:
            return
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        message_id = _parse_message_id(_telegram_message_id(message))
        if not _is_integer(chat_id) or not message_id:
            return
        raw_thread_id = getattr(message, "message_thread_id", None)
        thread_id = (
            str(raw_thread_id)
            if getattr(message, "is_topic_message", False) and _is_integer(raw_thread_id)
            else None
        )
        try:
            await state.run_async(
                state.record_telegram_messages,
                self._config.id,
                bot_id,
                str(chat_id),
                thread_id,
                (message_id,),
                origin,
            )
        except Exception as error:
            _LOGGER.warning(
                "Telegram replied without recording its origin (channel=%s error=%s)",
                self._config.id,
                type(error).__name__,
            )

    def _set_bot_identity(self, bot_user: Any) -> None:
        bot_id = getattr(bot_user, "id", None)
        self._bot_id = bot_id if _is_integer(bot_id) else None
        self._transport.bot_id = self._bot_id

        address_patterns: list[re.Pattern[str]] = []
        username = getattr(bot_user, "username", None)
        if isinstance(username, str) and username.strip():
            self._bot_username = username.strip()
            address_patterns.append(
                re.compile(rf"@{re.escape(self._bot_username)}(?!\w)", re.IGNORECASE)
            )
        else:
            self._bot_username = None

        self._bot_info = (
            TelegramBotInfo.from_user(bot_user)
            if self._bot_id is not None and self._bot_username
            else None
        )

        display_name = _telegram_bot_display_name(bot_user)
        if display_name is not None:
            address_patterns.append(_compile_display_name_pattern(display_name))
        self._bot_address_patterns = tuple(address_patterns)

    def _mentions_bot(self, message: Any) -> bool:
        # Regex over text and caption instead of entity offsets: Telegram entity offsets
        # are UTF-16 code units. Runtime-derived patterns cover both @username and the
        # visible bot name without mutating persisted mention_patterns configuration.
        for attribute_name in ("text", "caption"):
            value = getattr(message, attribute_name, None)
            if isinstance(value, str):
                for pattern in self._bot_address_patterns:
                    if pattern.search(value):
                        return True
        return False

    def _is_reply_to_bot(self, message: Any) -> bool:
        if self._bot_id is None:
            return False
        replied_message = getattr(message, "reply_to_message", None)
        if replied_message is None:
            return False
        replied_user = getattr(replied_message, "from_user", None)
        replied_user_id = getattr(replied_user, "id", None)
        return _is_integer(replied_user_id) and replied_user_id == self._bot_id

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
