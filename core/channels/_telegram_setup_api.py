"""Telegram setup I/O. Only the Channel adapter acknowledges Telegram updates."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from core.utils.retry import retry_async

from ._telegram_api import (
    TELEGRAM_UPDATE_LIMIT,
    _bot_request,
    _load_telegram,
    _load_telegram_error,
    _read_updates,
    _retry_after_seconds,
)
from ._telegram_messages import _is_integer, _telegram_bot_display_name, _user_display_name
from .config import ChannelConfigError, ChannelError

_START = re.compile(r"/start(?:@([A-Za-z0-9_]+))?\s+(vbot_.*)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class TelegramBotInfo:
    id: str
    username: str
    name: str
    can_manage_bots: bool
    webhook: bool

    @classmethod
    def from_user(cls, user: Any, *, webhook: bool = False) -> TelegramBotInfo:
        return cls(
            id=str(user.id),
            username=user.username,
            name=_telegram_bot_display_name(user) or user.username,
            can_manage_bots=getattr(user, "can_manage_bots", False) is True,
            webhook=webhook,
        )


@dataclass(frozen=True, slots=True)
class TelegramContact:
    chat_id: str
    name: str
    username: str
    kind: str
    user_id: str


def is_setup_start(text: object) -> bool:
    """Reserve even malformed or expired links before normal Command processing."""
    return isinstance(text, str) and _START.fullmatch(text.strip()) is not None


def is_setup_update(update: Any) -> bool:
    message = update.message
    return update.managed_bot is not None or (
        message is not None
        and (
            message.managed_bot_created is not None
            or is_setup_start(message.text)
            or is_setup_start(message.caption)
        )
    )


def _contact(chat: Any, user: Any | None = None) -> TelegramContact:
    if chat.type == "private":
        person = user or chat
        username = person.username or ""
        name = _user_display_name(person) or username or str(chat.id)
        return TelegramContact(str(chat.id), name, username, "direct", str(chat.id))
    if chat.type in ("group", "supergroup"):
        return TelegramContact(
            str(chat.id),
            chat.title or str(chat.id),
            chat.username or "",
            "group",
            str(user.id) if user else "",
        )
    raise ChannelConfigError("Choose a private chat or a group in Telegram.")


def setup_start(message: Any, bot_username: str | None) -> tuple[str, TelegramContact] | None:
    """Extract the actor and destination of a new, addressed setup message."""
    match = _START.fullmatch((message.text or "").strip())
    if not match:
        return None
    target, payload = match.groups()
    if target and target.casefold() != (bot_username or "").casefold():
        return None
    if not re.fullmatch(r"vbot_[A-Za-z0-9_-]{1,59}", payload):
        return None
    user, chat = message.from_user, message.chat
    if (
        user is None
        or user.is_bot
        or message.sender_chat
        or message.forward_origin
        or not _is_integer(user.id)
        or user.id <= 0
        or not _is_integer(chat.id)
    ):
        return None
    if chat.type == "private":
        if chat.id != user.id:
            return None
    elif chat.type not in ("group", "supergroup") or not target or chat.id >= 0:
        return None
    return payload, _contact(chat, user)


async def _response[T](request: Awaitable[T]) -> T:
    # PTB's response parsers can quote untrusted data. Keep this boundary around
    # PTB only so local setup defects reach the caller's unexpected-error handler.
    try:
        return await request
    except AttributeError, KeyError, TypeError, ValueError, OverflowError:
        raise ChannelError("Unexpected response from Telegram. Start setup again.") from None


class TelegramSetupApi:
    """Short-lived calls with a supplied token. Neither credentials nor upstream errors escape."""

    def __init__(self, token: str) -> None:
        self._token = token.strip()

    @asynccontextmanager
    async def _bot(self) -> AsyncIterator[Any]:
        # PTB embeds the token in the URL. Reject path and query syntax before sending it.
        if not re.fullmatch(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{1,256}", self._token):
            raise ChannelConfigError("Enter the complete bot token from BotFather.")
        sdk = _load_telegram_error()
        try:
            # Setup makes sequential requests. Own one transport for their lifetime
            # and call getMe only when needed, avoiding a second call per getChat.
            async with _bot_request() as request:
                yield _load_telegram().Bot(
                    self._token, request=request, get_updates_request=request
                )
        except sdk.InvalidToken:
            raise ChannelConfigError(
                "Telegram rejected the token. Check it in BotFather."
            ) from None
        except sdk.Conflict:
            raise ChannelConfigError(
                "Another service is receiving this bot's messages. Disconnect it and try again."
            ) from None
        except sdk.TelegramError as error:
            if isinstance(error, (sdk.BadRequest, sdk.Forbidden)):
                raise ChannelConfigError(
                    "Telegram refused the request. Check the bot's access."
                ) from None
            raise ChannelError(
                "Telegram is unavailable. Try again later.",
                retryable=isinstance(error, (sdk.RetryAfter, sdk.NetworkError)),
                retry_after=_retry_after_seconds(error),
            ) from None

    async def inspect_bot(self) -> TelegramBotInfo:
        async with self._bot() as bot:
            identity = await _response(bot.get_me())
            if not identity.is_bot or not identity.username:
                raise ChannelConfigError("Check this bot's username in BotFather.")
            return TelegramBotInfo.from_user(
                identity, webhook=bool((await _response(bot.get_webhook_info())).url)
            )

    async def wait_for_start(self, payload: str) -> TelegramContact:
        """Peek at a new bot's queue until the setup owner cancels or the link arrives."""
        # All calls in this wait are reads. Recheck the bot and webhook on a fresh
        # connection without extending the setup owner's deadline.
        return await retry_async(self._poll_for_start, payload)

    async def _poll_for_start(self, payload: str) -> TelegramContact:
        async with self._bot() as bot:
            identity = await _response(bot.get_me())
            webhook = await _response(bot.get_webhook_info())
            if webhook.url:
                raise ChannelConfigError(
                    "This bot has a webhook. Disconnect it from the other service and try again."
                )
            if webhook.allowed_updates and "message" not in webhook.allowed_updates:
                raise ChannelConfigError(
                    "This bot's previous service disabled message updates. "
                    "Allow message updates there or use a new bot."
                )
            while True:
                # No offset, even when the queue contains unrelated messages. The
                # durable adapter alone decides when it is safe to confirm them.
                updates = await _response(_read_updates(bot, timeout=5))
                previous_chats: set[str] = set()
                for update in updates:
                    if not update.message:
                        continue
                    if not is_setup_update(update):
                        # Tapping Start before following the setup link is harmless.
                        # The new adapter coalesces that greeting with the link replay.
                        if (update.message.text or "").strip() != "/start":
                            previous_chats.add(str(update.message.chat.id))
                        continue
                    result = setup_start(update.message, identity.username)
                    if not result or result[0] != payload or result[1].kind != "direct":
                        continue
                    # The new Channel would also admit messages sent to this bot
                    # before its owner chose to connect this chat to an Agent.
                    if result[1].chat_id in previous_chats:
                        raise ChannelConfigError(
                            "This chat has earlier messages waiting. Process them in the "
                            "previous service before connecting or use a new bot."
                        )
                    return result[1]
                if len(updates) == TELEGRAM_UPDATE_LIMIT:
                    raise ChannelConfigError(
                        "Too many waiting messages. Process them first or use a new bot."
                    )
                if updates:
                    # getUpdates returns immediately for a non-empty backlog.
                    await asyncio.sleep(1)

    async def get_chat(self, chat_id: str) -> TelegramContact:
        async with self._bot() as bot:
            return _contact(await _response(bot.get_chat(chat_id=chat_id)))

    async def enable_management(self) -> None:
        async with self._bot() as bot:
            # PTB 22.8 supports managed bots but predates Bot API 10.5's setMySettings.
            if (
                await _response(bot.do_api_request("setMySettings", {"can_manage_bots": True}))
                is not True
            ):
                raise ChannelConfigError("Enable Bot Management Mode in BotFather and try again.")

    async def managed_token(self, bot_id: str) -> str:
        async with self._bot() as bot:
            token: str = await _response(bot.get_managed_bot_token(user_id=int(bot_id)))
            return token
