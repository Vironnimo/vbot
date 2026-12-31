"""Bot identity, conversation facts and Telegram reply origins."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

import regex

from core.channels.adapter import (
    ConversationFacts,
    RouteFacts,
    UpdateOffsetStore,
)
from core.utils.logging import get_logger
from core.utils.text_match import canonical_casefold

from ._telegram_messages import (
    _compile_display_name_pattern,
    _is_integer,
    _parse_message_id,
    _telegram_bot_display_name,
    _telegram_message_author,
    _telegram_message_id,
    _user_display_name,
    telegram_binding_target,
)
from ._telegram_setup_api import TelegramBotInfo

_LOGGER = get_logger("channels.telegram")
# Local parts may start with punctuation (notably phone numbers prefixed
# with '+'). Keep punctuation around a standalone @mention, e.g. **@bot**.
_PUNCT = r".!#$%&'*+/=?^`{|}~-"
_LOCAL = rf"[\w{_PUNCT}]"
_EMAIL_TOKEN = regex.compile(
    rf'(?<!{_LOCAL})(?:"(?:[^"\\\r\n]|\\.)+"|[{_PUNCT}]*+\w{_LOCAL}*+|[{_PUNCT}]++(?=@[\w-]+\.\w))@[\w.-]+'
)


class TelegramAddressing:
    def __init__(
        self, channel_id: str, platform: str, update_offset_store: UpdateOffsetStore | None
    ) -> None:
        self._channel_id = channel_id
        self.platform = platform
        self._update_offset_store = update_offset_store
        self.bot_id: int | None = None
        self.username: str | None = None
        self.bot_info: TelegramBotInfo | None = None
        self._username_pattern: re.Pattern[str] | None = None
        self._display_pattern: regex.Pattern[str] | None = None

    def set_bot_identity(self, bot_user: Any) -> None:
        bot_id = getattr(bot_user, "id", None)
        self.bot_id = bot_id if _is_integer(bot_id) else None

        username = getattr(bot_user, "username", None)
        if isinstance(username, str) and username.strip():
            self.username = username.strip()
            self._username_pattern = re.compile(
                rf"@{re.escape(self.username)}(?!\w)", re.IGNORECASE
            )
        else:
            self.username = None
            self._username_pattern = None

        self.bot_info = (
            TelegramBotInfo.from_user(bot_user)
            if self.bot_id is not None and self.username
            else None
        )

        display_name = _telegram_bot_display_name(bot_user)
        self._display_pattern = (
            _compile_display_name_pattern(canonical_casefold(display_name))
            if display_name
            else None
        )

    def _mentions_bot(self, message: Any) -> bool:
        # Regex over text and caption instead of entity offsets: Telegram entity offsets
        # are UTF-16 code units. Runtime-derived patterns cover both @username and the
        # visible bot name without mutating persisted mention_patterns configuration.
        for attribute_name in ("text", "caption"):
            value = getattr(message, attribute_name, None)
            if isinstance(value, str):
                if attribute_name == "text" and self.strip_bot_command_suffix(value) != value:
                    return True
                # An address can contain both @username and a visible name.
                # Mask only for this check, not for the turn or configured aliases.
                visible = _EMAIL_TOKEN.sub("\0", value)
                if self._username_pattern and self._username_pattern.search(visible):
                    return True
                if self._display_pattern and self._display_pattern.search(
                    canonical_casefold(visible)
                ):
                    return True
        return False

    def _is_reply_to_bot(self, message: Any) -> bool:
        if self.bot_id is None:
            return False
        replied_message = getattr(message, "reply_to_message", None)
        if replied_message is None:
            return False
        author = _telegram_message_author(replied_message)
        return author is not None and author[0] == str(self.bot_id)

    def strip_bot_command_suffix(self, text: str, *, for_secret_check: bool = False) -> str:
        # A forwarded Secret may have been addressed to another bot. Only the
        # protection check may ignore its destination, never Command dispatch.
        if for_secret_check:
            text = text.lstrip()
        if not text.startswith("/"):
            return text

        # Match Chat's command boundary, including tabs and newlines. Keep
        # the argument exactly as written, even if it ends in the bot's name.
        first_token = text.split(maxsplit=1)[0]
        command, at_sign, suffix = first_token.partition("@")
        if not at_sign:
            return text
        if for_secret_check:
            if not re.fullmatch(r"[A-Za-z0-9_]+", suffix):
                return text
        elif not self.username or suffix.casefold() != self.username.casefold():
            return text
        return command + text[len(first_token) :]

    def conversation_facts(self, update: Any) -> ConversationFacts | None:
        message = getattr(update, "effective_message", None)
        chat = getattr(update, "effective_chat", None)
        user = getattr(update, "effective_user", None)
        if message is None or chat is None:
            return None

        chat_id = getattr(chat, "id", None)
        if not _is_integer(chat_id):
            return None
        # For a callback the message belongs to the bot, not to the tapper.
        if (
            chat_id < 0
            and getattr(update, "callback_query", None) is None
            and getattr(message, "sender_chat", None) is not None
        ):
            author = _telegram_message_author(message)
            if author is None:
                return None
            user_id, display_name = author
        else:
            raw_user_id = getattr(user, "id", None)
            if not _is_integer(raw_user_id):
                return None
            user_id, display_name = str(raw_user_id), _user_display_name(user)

        # message_thread_id is only a topic when is_topic_message is set: in non-forum
        # supergroups Telegram also fills it for plain reply threads, and sending a
        # message_thread_id back into a non-forum group fails with "thread not found".
        thread_id_raw = getattr(message, "message_thread_id", None)
        is_topic_message = bool(getattr(message, "is_topic_message", False))
        thread_id = str(thread_id_raw) if is_topic_message and _is_integer(thread_id_raw) else None
        _, thread_id = telegram_binding_target(str(chat_id), thread_id)

        return ConversationFacts(
            platform=self.platform,
            channel_id=self._channel_id,
            chat_id=str(chat_id),
            user_id=user_id,
            access_scope_id=str(chat_id) if chat_id < 0 else None,
            thread_id=thread_id,
            # Telegram group chats are identified by negative chat ids.
            kind="group" if chat_id < 0 else "direct",
            user_display_name=display_name,
            message_id=_telegram_message_id(message),
            mentioned_bot=self._mentions_bot(message),
            is_reply_to_bot=self._is_reply_to_bot(message),
            telegram_bot_id=self.bot_id,
        )

    async def with_reply_origin(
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
            self._channel_id,
            bot_id,
            conversation.chat_id,
            message_id,
            thread_id=conversation.thread_id,
        )
        return replace(conversation, reply_origin=origin) if origin is not None else conversation

    async def record_relay_reply(self, message: Any, *, origin: RouteFacts, bot_id: int) -> None:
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
                self._channel_id,
                bot_id,
                str(chat_id),
                thread_id,
                (message_id,),
                origin,
            )
        except Exception as error:
            _LOGGER.warning(
                "Telegram replied without recording its origin (channel=%s error=%s)",
                self._channel_id,
                type(error).__name__,
            )
