"""Discord channel adapter implementation."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace
from importlib import import_module
from typing import Any, override

from core.attachments import AttachmentStore
from core.channels._discord_delivery import (
    DISCORD_MESSAGE_LIMIT,
    DiscordDelivery,
    _error_label,
    split_discord_message,
)
from core.channels._group_attachments import GroupAttachmentKeyError, store_inbound_attachment
from core.channels.adapter import (
    ChannelAdapter,
    ConversationFacts,
    DeniedChatFacts,
    DeniedChatLog,
    FileData,
    QuotedMessageFacts,
    RouteFacts,
    content_blocks_for_attachment,
)
from core.channels.config import ChannelConfig, ChannelConfigError, ChannelError
from core.channels.engine import ChannelConversationEngine
from core.chat.content_blocks import ContentBlock, TextBlock
from core.extensions import InteractionButton
from core.utils.logging import get_logger
from core.utils.retry import retry_async

_LOGGER = get_logger("channels.discord")

_HISTORY_BACKFILL_LIMIT = 50
_DISCORD_CHAT_STATE_LIMIT = 1024


@dataclass
class _MessageLockState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


@dataclass(frozen=True, slots=True)
class _InboundAttachment:
    message: Any
    attachment: Any


class DiscordChannelAdapter(ChannelAdapter):
    """Discord Gateway adapter for bidirectional channel messaging."""

    platform = "discord"
    platform_display_name = "Discord"

    def __init__(
        self,
        config: ChannelConfig,
        engine: ChannelConversationEngine,
        credential_resolver: Callable[[str], str],
        attachment_store: AttachmentStore | None = None,
    ) -> None:
        self._config = config
        self._attachment_store = attachment_store
        self._engine = engine
        self._delivery = DiscordDelivery(lambda: _load_discord())

        token = credential_resolver(config.token_env_var)
        if not isinstance(token, str) or not token.strip():
            raise ChannelConfigError(
                f"Missing Discord token in environment variable: {config.token_env_var}"
            )
        self._token = token.strip()

        self._client: Any | None = None
        self._bot_id: str | None = None
        self._stopping = False
        self._inbound_tasks: set[asyncio.Task[Any]] = set()
        self._allowed_chat_ids = frozenset(config.allowed_chat_ids)
        self._denied_chat_log = DeniedChatLog()
        self._message_locks: dict[str, _MessageLockState] = {}
        self._backfilled_message_ids: OrderedDict[str, set[str]] = OrderedDict()
        self._known_conversations: OrderedDict[str, ConversationFacts] = OrderedDict()

    @override
    async def start(self) -> None:
        """Connect to Discord's Gateway and process messages until stopped."""
        if self._client is not None:
            raise ChannelError(f"Discord channel is already running: {self._config.id}")
        self._engine.attach(self)

        discord = _load_discord()
        intents = discord.Intents.default()
        intents.message_content = True
        # Let the owed reply release its durable send claim before long rate waits.
        # Thirty seconds is the SDK's shortest supported threshold.
        client = discord.Client(intents=intents, max_ratelimit_timeout=30.0)

        async def on_ready() -> None:
            if self._stopping or self._client is not client:
                return
            bot_user = getattr(client, "user", None)
            bot_id = getattr(bot_user, "id", None)
            self._bot_id = str(bot_id) if _is_snowflake(bot_id) else None
            self._report_connected()

        async def on_message(message: Any) -> None:
            if self._client is client:
                await self._handle_inbound_message(message)

        client.event(on_ready)
        client.event(on_message)
        self._stopping = False
        self._bot_id = None
        self._client = client
        await client.start(self._token)

    @override
    async def stop(self) -> None:
        """Stop inbound handling and close the Discord Gateway connection."""
        self._stopping = True
        inbound_tasks = tuple(self._inbound_tasks)
        for task in inbound_tasks:
            task.cancel()
        if inbound_tasks:
            await asyncio.gather(*inbound_tasks, return_exceptions=True)
        self._message_locks.clear()
        self._backfilled_message_ids.clear()
        self._known_conversations.clear()

        client = self._client
        self._client = None
        if client is None:
            return
        try:
            await client.close()
        except Exception as error:
            _LOGGER.warning(
                "Discord adapter close failed (channel=%s error_type=%s)",
                self._config.id,
                type(error).__name__,
            )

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
        """Send one outbound message and/or file payloads to a Discord channel.

        ``thread_id`` is transport parity only and ignored: Discord threads are their
        own channels, addressed directly as the ``platform_target``. Interactive
        ``buttons`` are not supported on Discord — a non-``None`` value is rejected
        rather than silently dropped (Discord interactive support is out of scope).
        """
        if buttons is not None:
            raise ChannelError("buttons are not supported on Discord channels")
        target = await self._resolve_target(platform_target)
        await self._delivery.send_payloads(target, message, list(files or []))
        self._backfilled_message_ids.pop(platform_target, None)

    @override
    async def ensure_outbound_session(
        self, platform_target: str, *, thread_id: str | None = None
    ) -> RouteFacts:
        """Ensure the Session mirroring a cached Discord target exists."""
        target_id = _parse_platform_target(platform_target)
        normalized_target = str(target_id)
        conversation = self._known_conversations.get(normalized_target)
        if conversation is None:
            target = await self._lookup_channel(target_id, cache_only=True)
            conversation = self._conversation_facts_for_target(target)
            self._remember_conversation(conversation)
        else:
            self._known_conversations.move_to_end(normalized_target)
        return await self._engine.ensure_channel_session(conversation)

    # -- ConversationTransport --------------------------------------------------------

    async def send_text(
        self,
        platform_target: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
    ) -> None:
        """Deliver one engine reply, referencing the triggering group message.

        ``thread_id`` is transport parity only and ignored: Discord threads are their
        own channels, addressed directly as the ``platform_target``.
        """
        if buttons is not None:
            raise ChannelError("buttons are not supported on Discord channels")
        target = await self._resolve_target(platform_target)
        reference = self._reply_reference(target, reply_to_message_id)
        await self._delivery.send_payloads(target, text, [], reference=reference)
        self._backfilled_message_ids.pop(platform_target, None)

    def activity_indicator(
        self,
        platform_target: str,
        thread_id: str | None = None,
    ) -> contextlib.AbstractAsyncContextManager[None]:
        """Discord typing indicator as the engine activity callback."""
        return self._typing_indicator(platform_target)

    def caption_text(self, raw_message: Any) -> str | None:
        """Expose Discord message content as the media caption for gating."""
        return _message_content(raw_message)

    async def delete_message(self, platform_target: str, message_id: str) -> bool:
        """Bots can delete others' messages only in servers, with Manage Messages."""
        target = await self._resolve_target(platform_target)
        if getattr(target, "guild", None) is None:
            return False
        target_message = _parse_platform_target(message_id)
        message = await target.fetch_message(target_message)
        if not _matches_message(message, str(target_message), str(target.id)):
            return False
        await message.delete()
        return True

    async def build_media_blocks(self, raw_message: Any) -> list[ContentBlock]:
        """Convert Discord attachments into canonical content blocks."""
        blocks: list[ContentBlock] = []
        attachments: tuple[Any, ...]
        if isinstance(raw_message, _InboundAttachment):
            message = raw_message.message
            attachments = (raw_message.attachment,)
        else:
            message = raw_message
            attachments = _message_attachments(message)
            if content := _rendered_content(message):
                blocks.append(TextBlock(type="text", text=content))
        group = _is_guild_message(message)
        for attachment in attachments:
            description = getattr(attachment, "description", None)
            if isinstance(description, str) and description.strip():
                if group and self._engine.is_sensitive_input_text(description):
                    raise GroupAttachmentKeyError(_snowflake_string(getattr(message, "id", None)))
                quoted = json.dumps(description, ensure_ascii=False)
                blocks.append(TextBlock(type="text", text=f"[media description] {quoted}"))
            record = await self._store_inbound_attachment(attachment, message, group=group)
            blocks.extend(content_blocks_for_attachment(record))
        return blocks

    async def _fetch_reply(self, message: Any) -> Any:
        message_id = _snowflake_string(getattr(message.reference, "message_id", None))
        fetch_message = getattr(message.channel, "fetch_message", None)
        if message_id is None or not callable(fetch_message):
            return None
        try:
            original = await fetch_message(int(message_id))
            return _matching_reply(
                original, message.reference, _snowflake_string(message.channel.id)
            )
        except Exception as error:
            _LOGGER.debug(
                "Discord replied-to message unavailable (channel=%s error_type=%s)",
                self._config.id,
                type(error).__name__,
            )
            return None

    async def build_quoted_message(self, raw_message: Any) -> QuotedMessageFacts | None:
        """Quote another participant's message and download any attached files."""
        reference = _local_reply(raw_message)
        if reference is None:
            return None
        replied_message = _cached_reply(
            reference, _snowflake_string(raw_message.channel.id)
        ) or await self._fetch_reply(raw_message)
        user_id = _message_author_id(replied_message)
        if user_id is None:
            return QuotedMessageFacts(
                user_id=None,
                user_display_name=None,
                content=None,
            )
        if user_id == self._effective_bot_id():
            return None
        blocks: list[ContentBlock] = []
        content, fields = _group_context(replied_message)
        if any(self._engine.is_sensitive_input_text(text) for text in fields):
            raise GroupAttachmentKeyError(_snowflake_string(getattr(replied_message, "id", None)))
        if content:
            blocks.append(TextBlock(type="text", text=content))
        for attachment in _message_attachments(replied_message):
            try:
                blocks.extend(
                    await self.build_media_blocks(_InboundAttachment(replied_message, attachment))
                )
            except GroupAttachmentKeyError:
                raise
            except Exception as error:
                _LOGGER.warning(
                    "Discord quoted attachment unavailable (channel=%s type=%s)",
                    self._config.id,
                    type(error).__name__,
                )
                blocks.append(TextBlock(type="text", text="[quoted attachment unavailable]"))
        return QuotedMessageFacts(
            user_id=user_id,
            user_display_name=_user_display_name(getattr(replied_message, "author", None)),
            content=blocks,
            message_id=_snowflake_string(getattr(replied_message, "id", None)),
        )

    # -- Inbound handling -------------------------------------------------------------

    async def _handle_inbound_message(self, message: Any) -> None:
        # discord.py runs this inside its own event loop and catches/logs any exception to
        # the `discord` logger only, silently dropping the message. Surface failures in the
        # vbot.channels.discord logger so inbound dispatch crashes are not invisible.
        if self._stopping:
            return
        task = asyncio.current_task()
        if task is not None:
            self._inbound_tasks.add(task)
        try:
            await self._dispatch_inbound_message(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.error("Discord inbound dispatch failed", exc_info=True)
        finally:
            if task is not None:
                self._inbound_tasks.discard(task)

    async def _dispatch_inbound_message(self, message: Any) -> None:
        author = getattr(message, "author", None)
        if author is None or bool(getattr(author, "bot", False)):
            return

        channel = getattr(message, "channel", None)
        chat_id = _snowflake_string(getattr(channel, "id", None))
        if chat_id is None:
            return

        async with self._message_lock(chat_id):
            # An uncached guild channel arrives as a PartialMessageable. Its guild
            # can be None and it carries no thread parent. Resolve both before access.
            guild_id = getattr(channel, "guild_id", None)
            if guild_id is not None:
                try:
                    channel = await self._lookup_channel(int(chat_id))
                except ChannelError as error:
                    _LOGGER.warning(
                        "Discord group lookup failed (channel=%s error_type=%s)",
                        self._config.id,
                        type(error).__name__,
                    )
                    return
                if (
                    self._stopping
                    or getattr(getattr(channel, "guild", None), "id", None) != guild_id
                ):
                    return
            conversation = self._conversation_facts(message, channel)
            if conversation is None:
                return
            if (
                chat_id not in self._allowed_chat_ids
                and conversation.access_scope_id not in self._allowed_chat_ids
            ):
                self._record_denied_inbound(conversation, channel)
                return

            content = _message_content(message)
            if (
                conversation.kind == "group"
                and (fields := _metadata_text(message))
                and await self._engine.reject_group_keys(
                    conversation, (), [(conversation, field) for field in fields]
                )
            ):
                return
            rendered = _rendered_content(message)
            attachments = _message_attachments(message)
            if rendered is None and not attachments:
                return

            quote_source = None
            reference = _local_reply(message)
            if conversation.kind == "direct" and reference is not None:
                quote = self._direct_quote(conversation, reference)
                if quote:
                    rendered = f"{rendered}\n{quote}" if rendered else quote
            elif reference is not None:
                replied = _cached_reply(reference, conversation.chat_id)
                bot_id = self._effective_bot_id()
                if (
                    replied is None
                    and bot_id is not None
                    and not self._engine.should_respond(conversation, (content,))
                    and not (content and not attachments and self._engine.is_command(content))
                ):
                    # Author metadata can decide whether this reply addresses us.
                    # Attachment bytes always wait for admission.
                    replied = await self._fetch_reply(message)
                if bot_id is not None and _message_author_id(replied) == bot_id:
                    conversation = replace(conversation, is_reply_to_bot=True)
                else:
                    quote_source = message
            if self._stopping:
                return
            self._remember_conversation(conversation)
            should_backfill = self._should_backfill(conversation, content)
            observed_context = (
                await self._backfill_history(message, channel, conversation)
                if should_backfill
                else []
            )
            # A Gateway operation can finish normally while stop drains its callbacks.
            if self._stopping or observed_context is None:
                return

            if attachments:
                # Keep the caption even if the only attachment fails to download.
                admitted = await self._engine.handle_inbound_media(
                    conversation,
                    tuple(_InboundAttachment(message, attachment) for attachment in attachments),
                    quote_source=quote_source,
                    companion_text=content,
                    rendered_companion=rendered if rendered != content else None,
                    observation_body=_observed_message_body(message, rendered),
                    observed_context=observed_context,
                )
            elif rendered is not None:
                admitted = await self._engine.handle_inbound_text(
                    conversation,
                    content or "",
                    rendered_text=rendered,
                    raw_message=quote_source,
                    observed_context=observed_context,
                )
            else:
                return

            if admitted and should_backfill:
                seen_ids = self._seen_message_ids(conversation.chat_id)
                for observed, _body in observed_context:
                    if observed.message_id is not None:
                        seen_ids.add(observed.message_id)
                if conversation.message_id is not None:
                    seen_ids.add(conversation.message_id)

    def _direct_quote(self, conversation: ConversationFacts, reference: Any) -> str | None:
        """Only quote text Discord already supplied for this exact DM reply."""
        from core.chat.wire_shaping import quote_external_value

        original = _cached_reply(reference, conversation.chat_id)
        author_id = _message_author_id(original)
        if author_id is None or _is_guild_message(original):
            return None
        author = _user_display_name(original.author)
        fields = [_message_content(original), author, *_metadata_text(original)]
        if any(self._engine.is_sensitive_input_text(field) for field in fields if field):
            return None
        text = _rendered_content(original)
        if not text:
            return None
        data = {"author": author, "user_id": author_id, "text": text}
        return f"[quoted-message] {quote_external_value(data)}"

    def _should_backfill(
        self,
        conversation: ConversationFacts,
        content: str | None,
    ) -> bool:
        if conversation.kind != "group":
            return False
        if self._config.response_mode != "mention" or self._config.observe_unaddressed:
            return False
        if content is not None and self._engine.is_command(content):
            return False
        return self._engine.should_respond(conversation, (content,))

    async def _backfill_history(
        self, triggering_message: Any, channel: Any, trigger: ConversationFacts
    ) -> list[tuple[ConversationFacts, str]] | None:
        seen_ids = self._seen_message_ids(str(channel.id))
        observed: list[tuple[ConversationFacts, str]] = []
        card_fields: list[tuple[ConversationFacts, str]] = []
        bot_id = self._effective_bot_id()
        try:
            history = channel.history(
                limit=_HISTORY_BACKFILL_LIMIT,
                before=triggering_message,
                oldest_first=False,
            )
            async for message in history:
                author_id = _snowflake_string(getattr(getattr(message, "author", None), "id", None))
                if bot_id is not None and author_id == bot_id:
                    break

                message_id = _snowflake_string(getattr(message, "id", None))
                if message_id is None or message_id in seen_ids:
                    continue

                content, fields = _group_context(message)
                body = _observed_message_body(message, content)
                conversation = self._conversation_facts(message, channel)
                if body is None or conversation is None:
                    continue
                card_fields.extend((conversation, text) for text in fields)
                observed.append((conversation, body))
        except Exception as error:
            _LOGGER.warning(
                "Discord history backfill failed (channel=%s error_type=%s)",
                self._config.id,
                type(error).__name__,
            )
            return []

        if card_fields and await self._engine.reject_group_keys(trigger, (), card_fields):
            return None
        return list(reversed(observed))

    def _conversation_facts(self, message: Any, channel: Any) -> ConversationFacts | None:
        author = getattr(message, "author", None)
        chat_id = _snowflake_string(getattr(channel, "id", None))
        user_id = _snowflake_string(getattr(author, "id", None))
        if chat_id is None or user_id is None:
            return None

        guild = getattr(channel, "guild", None)
        parent_id = _snowflake_string(getattr(channel, "parent_id", None))
        message_id = _snowflake_string(getattr(message, "id", None))
        return ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=chat_id,
            user_id=user_id,
            access_scope_id=parent_id or chat_id if guild is not None else None,
            thread_id=chat_id if parent_id is not None else None,
            kind="direct" if guild is None else "group",
            user_display_name=_user_display_name(author),
            message_id=message_id,
            mentioned_bot=self._mentions_bot(message),
        )

    def _conversation_facts_for_target(self, target: Any) -> ConversationFacts:
        chat_id = _snowflake_string(getattr(target, "id", None))
        if chat_id is None:
            raise ChannelConfigError("Discord target does not have a valid channel id")

        guild = getattr(target, "guild", None)
        parent_id = _snowflake_string(getattr(target, "parent_id", None))
        user_id = chat_id
        if guild is None:
            recipient = getattr(target, "recipient", None)
            recipient_id = _snowflake_string(getattr(recipient, "id", None))
            if recipient_id is not None:
                user_id = recipient_id

        return ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=chat_id,
            user_id=user_id,
            access_scope_id=parent_id or chat_id if guild is not None else None,
            thread_id=chat_id if parent_id is not None else None,
            kind="direct" if guild is None else "group",
        )

    @override
    def denied_chats(self) -> list[DeniedChatFacts]:
        return self._denied_chat_log.entries()

    def _record_denied_inbound(self, conversation: ConversationFacts, channel: Any) -> None:
        """Record an allowlist-denied inbound message for status/discovery surfaces.

        External identifiers and display names stay in channel status only. The first
        denial per chat logs at info; repeats stay at debug.
        """
        display_name = self._denied_chat_display_name(conversation, channel)
        is_new_chat = self._denied_chat_log.record(
            chat_id=conversation.chat_id,
            kind=conversation.kind,
            display_name=display_name,
        )
        log = _LOGGER.info if is_new_chat else _LOGGER.debug
        log(
            "Inbound Discord message from chat not in allowlist "
            "(channel=%s kind=%s); chat id recorded in channel status",
            self._config.id,
            conversation.kind,
        )

    def _denied_chat_display_name(
        self,
        conversation: ConversationFacts,
        channel: Any,
    ) -> str | None:
        if conversation.kind == "group":
            channel_name = getattr(channel, "name", None)
            guild_name = getattr(getattr(channel, "guild", None), "name", None)
            parts = [
                part.strip()
                for part in (guild_name, channel_name)
                if isinstance(part, str) and part.strip()
            ]
            return " / ".join(parts) if parts else None
        return conversation.user_display_name

    def _mentions_bot(self, message: Any) -> bool:
        bot_id = self._effective_bot_id()
        if bot_id is None:
            return False
        for mentioned_user in getattr(message, "mentions", ()) or ():
            mentioned_id = _snowflake_string(getattr(mentioned_user, "id", None))
            if mentioned_id == bot_id:
                return True
        return bot_id in {str(raw_id) for raw_id in (getattr(message, "raw_mentions", ()) or ())}

    # -- Outbound helpers -------------------------------------------------------------

    async def _lookup_channel(self, target_id: int, *, cache_only: bool = False) -> Any:
        client = self._require_client()
        target = client.get_channel(target_id)
        if target is None:
            if cache_only:
                raise ChannelConfigError(
                    "Discord platform_target is not cached; send to it before recording "
                    "outbound context"
                )
            try:
                target = await client.fetch_channel(target_id)
            except Exception as error:
                classified = self._delivery.classify_error(error)
                if classified.retryable:
                    raise classified from None
                # Resolution errors reach logs; the caller already knows its target.
                raise ChannelConfigError(
                    f"Discord target lookup failed ({_error_label(error)})",
                    user_message=f"Cannot resolve the Discord platform_target: {error}",
                ) from None
        if _snowflake_string(getattr(target, "id", None)) != str(target_id):
            raise ChannelError("Discord target does not have a valid channel id", retryable=True)
        return target

    async def _resolve_target(self, platform_target: str) -> Any:
        target = await self._lookup_channel(_parse_platform_target(platform_target))
        if not callable(getattr(target, "send", None)):
            raise ChannelConfigError("Discord platform_target is not a message channel")
        self._remember_conversation(self._conversation_facts_for_target(target))
        return target

    def _reply_reference(self, target: Any, reply_to_message_id: str | None) -> Any | None:
        if reply_to_message_id is None:
            return None
        try:
            message_id = _parse_platform_target(reply_to_message_id)
            partial_message = target.get_partial_message(message_id)
            return partial_message.to_reference(fail_if_not_exists=False)
        except (AttributeError, ChannelConfigError, TypeError, ValueError) as error:
            # The error text may echo the rejected message id.
            _LOGGER.debug(
                "Ignoring invalid Discord reply target (channel=%s error_type=%s)",
                self._config.id,
                type(error).__name__,
            )
            return None

    @contextlib.asynccontextmanager
    async def _typing_indicator(self, platform_target: str) -> AsyncIterator[None]:
        try:
            target = await self._resolve_target(platform_target)
            indicator = target.typing()
            await indicator.__aenter__()
        except Exception as error:
            _LOGGER.debug(
                "Discord typing indicator unavailable (channel=%s error_type=%s)",
                self._config.id,
                type(error).__name__,
            )
            yield
            return

        try:
            yield
        finally:
            try:
                await indicator.__aexit__(None, None, None)
            except Exception as error:
                _LOGGER.debug(
                    "Discord typing indicator close failed (channel=%s error_type=%s)",
                    self._config.id,
                    type(error).__name__,
                )

    async def _store_inbound_attachment(self, attachment: Any, message: Any, *, group: bool) -> Any:
        attachment_store = self._attachment_store
        if attachment_store is None:
            raise ChannelError("Attachment store is not configured for Discord channels")

        filename = getattr(attachment, "filename", None)
        if not isinstance(filename, str) or not filename.strip():
            attachment_id = _snowflake_string(getattr(attachment, "id", None)) or "attachment"
            filename = f"discord-{attachment_id}"

        # Discord reports the size in the attachment metadata, so an oversized file is
        # refused before read() ever pulls it into memory; store() re-checks as a backstop.
        size = getattr(attachment, "size", None)
        if size is not None and (type(size) is not int or size < 0):
            raise ChannelError("Discord returned an invalid attachment size")
        attachment_store.ensure_within_limit(size)

        async def download() -> bytes:
            try:
                payload: bytes = await attachment.read()
            except Exception as error:
                classified = self._delivery.classify_error(error)
                raise ChannelError(
                    f"Discord attachment download failed ({_error_label(error)})",
                    retryable=classified.retryable,
                    retry_after=classified.retry_after,
                ) from None
            if size is not None and len(payload) < size:
                raise ChannelError("Discord attachment download incomplete", retryable=True)
            return payload

        payload = await retry_async(download)
        return await store_inbound_attachment(
            attachment_store,
            filename.strip(),
            payload,
            group=group,
            message_id=_snowflake_string(getattr(message, "id", None)),
        )

    # -- State helpers ----------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _message_lock(self, platform_target: str) -> AsyncIterator[None]:
        state = self._message_locks.get(platform_target)
        if state is None:
            state = _MessageLockState()
            self._message_locks[platform_target] = state
        state.users += 1
        try:
            async with state.lock:
                yield
        finally:
            state.users -= 1
            if state.users == 0 and self._message_locks.get(platform_target) is state:
                self._message_locks.pop(platform_target, None)

    def _effective_bot_id(self) -> str | None:
        if self._bot_id is not None:
            return self._bot_id
        client = self._client
        user_id = getattr(getattr(client, "user", None), "id", None)
        return _snowflake_string(user_id)

    def _remember_conversation(self, conversation: ConversationFacts) -> None:
        self._known_conversations.pop(conversation.chat_id, None)
        self._known_conversations[conversation.chat_id] = ConversationFacts(
            platform=conversation.platform,
            channel_id=conversation.channel_id,
            chat_id=conversation.chat_id,
            user_id=conversation.user_id,
            access_scope_id=conversation.access_scope_id,
            thread_id=conversation.thread_id,
            kind=conversation.kind,
            user_display_name=conversation.user_display_name,
        )
        while len(self._known_conversations) > _DISCORD_CHAT_STATE_LIMIT:
            self._known_conversations.popitem(last=False)

    def _seen_message_ids(self, platform_target: str) -> set[str]:
        seen = self._backfilled_message_ids.pop(platform_target, None)
        if seen is None:
            seen = set()
        self._backfilled_message_ids[platform_target] = seen
        while len(self._backfilled_message_ids) > _DISCORD_CHAT_STATE_LIMIT:
            self._backfilled_message_ids.popitem(last=False)
        return seen

    def _require_client(self) -> Any:
        client = self._client
        if client is None:
            raise ChannelError(f"Discord channel is not running: {self._config.id}")
        return client


def _message_content(message: Any) -> str | None:
    content = getattr(message, "content", None)
    if not isinstance(content, str) or not content.strip():
        return None
    return content


def _sticker_names(message: Any) -> list[str]:
    return [
        name
        for sticker in getattr(message, "stickers", None) or ()
        if isinstance(name := getattr(sticker, "name", None), str) and name.strip()
    ]


def _metadata_text(message: Any) -> list[str]:
    """Check raw values before JSON escaping can hide a key or a Command."""
    fields = _sticker_names(message)
    if (poll := getattr(message, "poll", None)) is not None:
        fields.append(poll.question)
        fields.extend(answer.text for answer in poll.answers if answer.text)
    return fields


def _poll_data(poll: Any) -> dict[str, object]:
    answers = poll.answers
    counts = [getattr(answer, "vote_count", None) for answer in answers]
    finalized = poll.is_finalized() if hasattr(poll, "is_finalized") else None
    # discord.py also reports zeros for a poll with no results attached.
    has_results = finalized or any(counts)
    options: list[dict[str, object]] = []
    for answer, count in zip(answers, counts, strict=True):
        text = " ".join(str(part) for part in (getattr(answer, "emoji", None), answer.text) if part)
        option: dict[str, object] = {"text": text}
        if has_results and type(count) is int and count >= 0:
            option["votes"] = count
        options.append(option)
    return {
        "question": poll.question,
        "answers": options,
        "finalized": finalized,
        "multiple": getattr(poll, "multiple", None),
    }


def _rendered_content(message: Any) -> str | None:
    """Structured content accompanies text but cannot act as a Command or wake word."""
    from core.chat.wire_shaping import quote_external_value

    parts = []
    if content := _message_content(message):
        parts.append(content)
    poll = getattr(message, "poll", None)
    if poll is not None:
        parts.append(f"[poll] {quote_external_value(_poll_data(poll))}")
    if stickers := _sticker_names(message):
        parts.append(f"[stickers] {quote_external_value(stickers)}")
    return "\n".join(parts) or None


def _message_attachments(message: Any) -> tuple[Any, ...]:
    attachments = getattr(message, "attachments", None)
    if not isinstance(attachments, Sequence):
        return ()
    return tuple(attachments)


def _is_guild_message(message: Any) -> bool:
    # Attachments and resolved quotes keep their original Gateway channel.
    return (
        getattr(message, "guild", None) is not None
        or getattr(getattr(message, "channel", None), "guild_id", None) is not None
    )


def _message_author_id(message: Any) -> str | None:
    return _snowflake_string(getattr(getattr(message, "author", None), "id", None))


def _local_reply(message: Any) -> Any:
    reference = getattr(message, "reference", None)
    if reference is None or getattr(getattr(reference, "type", None), "value", 0) != 0:
        return None
    if getattr(reference, "channel_id", message.channel.id) != message.channel.id:
        return None
    return reference


def _matches_message(original: Any, message_id: str | None, chat_id: str | None) -> bool:
    channel = getattr(original, "channel", None)
    return (
        chat_id is not None
        and message_id is not None
        and _snowflake_string(getattr(original, "id", None)) == message_id
        and _snowflake_string(getattr(channel, "id", None)) == chat_id
    )


def _matching_reply(original: Any, reference: Any, chat_id: str | None) -> Any:
    """Only the referenced post in this chat can supply a quote or address the bot."""
    message_id = _snowflake_string(getattr(reference, "message_id", None))
    if not _matches_message(original, message_id, chat_id) or _message_author_id(original) is None:
        return None
    return original


def _cached_reply(reference: Any, chat_id: str | None) -> Any:
    return _matching_reply(
        getattr(reference, "resolved", None), reference, chat_id
    ) or _matching_reply(getattr(reference, "cached_message", None), reference, chat_id)


def _group_context(message: Any) -> tuple[str | None, list[str]]:
    """Retain rich cards only in quotes and history, with raw fields for key checks."""
    from core.chat.wire_shaping import quote_external_value

    content = _rendered_content(message)
    cards: list[dict[str, object]] = []
    raw = _metadata_text(message)
    for embed in getattr(message, "embeds", None) or ():
        if getattr(embed, "type", None) != "rich":
            continue
        card: dict[str, object] = {}
        for key in ("title", "description"):
            text = getattr(embed, key, None)
            if isinstance(text, str) and text.strip():
                card[key] = text
                raw.append(text)
        fields: list[dict[str, str]] = []
        for item in getattr(embed, "fields", None) or ():
            name, value = getattr(item, "name", None), getattr(item, "value", None)
            if isinstance(name, str) and isinstance(value, str):
                fields.append({"name": name, "value": value})
                raw.extend((name, value))
        if fields:
            card["fields"] = fields
        if card:
            cards.append(card)
    if cards:
        data = f"[Discord embeds] {quote_external_value(cards)}"
        content = f"{content}\n{data}" if content else data
    return content, raw


def _observed_message_body(message: Any, content: str | None) -> str | None:
    parts: list[str] = []
    if content is not None:
        parts.append(content)

    for attachment in _message_attachments(message):
        filename = getattr(attachment, "filename", None)
        if isinstance(filename, str) and filename.strip():
            parts.append(f"[media] {filename.strip()}")
        else:
            parts.append("[media message]")

    if not parts:
        return None
    return "\n".join(parts)


def _user_display_name(user: Any) -> str | None:
    for attribute_name in ("display_name", "global_name", "name"):
        value = getattr(user, attribute_name, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _parse_platform_target(platform_target: str) -> int:
    try:
        target_id = int(platform_target)
    except (TypeError, ValueError) as error:
        raise ChannelConfigError("platform_target must be a Discord channel id") from error
    if target_id <= 0:
        raise ChannelConfigError("platform_target must be a positive Discord channel id")
    return target_id


def _snowflake_string(value: object) -> str | None:
    if not _is_snowflake(value):
        return None
    return str(value)


def _is_snowflake(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _load_discord() -> Any:
    try:
        return import_module("discord")
    except ModuleNotFoundError as error:
        raise ChannelError(
            "discord.py is required for Discord channels; install server dependencies"
        ) from error


__all__ = ["DISCORD_MESSAGE_LIMIT", "DiscordChannelAdapter", "split_discord_message"]
