"""Identify configured bots and resolve Telegram names without persisting an address book."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from ._telegram_setup_api import TelegramBotInfo, TelegramContact, TelegramSetupApi
from .adapter import ChannelAdapter
from .config import ChannelConfig, ChannelConfigError, ChannelError
from .storage import ChannelStorage

if TYPE_CHECKING:
    from .telegram import TelegramChannelAdapter


def bot_details(bot: TelegramBotInfo) -> dict[str, str]:
    return {"id": bot.id, "username": bot.username, "name": bot.name}


def chat_details(contact: TelegramContact) -> dict[str, str]:
    return {
        "chat_id": contact.chat_id,
        "name": contact.name,
        "username": contact.username,
        "kind": contact.kind,
    }


def fingerprint(token: str) -> bytes:
    return hashlib.sha256(token.strip().encode()).digest()


class TelegramAccounts:
    """Live connection identities and short-lived labels for the current access list."""

    def __init__(
        self,
        storage: ChannelStorage,
        adapter: Callable[[str], ChannelAdapter | None],
        credentials: Callable[[str], str],
    ) -> None:
        self.storage = storage
        self._adapter = adapter
        self._credentials = credentials
        self._names: dict[tuple[bytes, str], tuple[float, TelegramContact]] = {}
        self._lookups = asyncio.Semaphore(4)

    def config(self, channel_id: str) -> ChannelConfig:
        config = self.storage.cached(channel_id)
        if config.platform != "telegram":
            raise ChannelConfigError("Choose a Telegram Channel.")
        return config

    def token(self, config: ChannelConfig) -> str:
        return (self._credentials(config.token_env_var) or "").strip()

    def live_bot(self, channel_id: str) -> TelegramBotInfo | None:
        info = getattr(self._adapter(channel_id), "bot_info", None)
        return info if isinstance(info, TelegramBotInfo) else None

    def set_management_enabled(self, channel_id: str, bot_id: str, enabled: bool) -> None:
        bot = self.live_bot(channel_id)
        if not bot or bot.id != bot_id:
            raise ChannelConfigError("Reconnect the manager bot before continuing.")
        if bot.can_manage_bots != enabled:
            adapter = cast("TelegramChannelAdapter", self._adapter(channel_id))
            adapter.set_management_enabled(enabled)

    def registered(self, bot_id: str) -> list[ChannelConfig]:
        # A revoked token can no longer pass getMe. Its prefix still identifies
        # the configured bot for collision detection. Always verify a NEW token.
        matches = []
        for config in self.storage.snapshot():
            if config.platform == "telegram":
                active = self.live_bot(config.id)
                token = self.token(config)
                if (active and active.id == bot_id) or token.startswith(bot_id + ":"):
                    matches.append(config)
        return matches

    def managers(self) -> list[dict[str, Any]]:
        managers = []
        for config in self.storage.snapshot():
            if config.platform != "telegram" or not config.enabled:
                continue
            bot = self.live_bot(config.id)
            if bot and any(chat.isdecimal() for chat in config.allowed_chat_ids):
                managers.append(
                    {
                        **bot_details(bot),
                        "id": config.id,
                        "can_manage_bots": bot.can_manage_bots,
                    }
                )
        return managers

    def remember(self, token: str, contact: TelegramContact) -> None:
        now = time.monotonic()
        if len(self._names) >= 1024:
            self._names.pop(next(iter(self._names)))
        self._names[fingerprint(token), contact.chat_id] = (now + 300, contact)

    async def directory(self, channel_id: str) -> dict[str, Any]:
        config = self.config(channel_id)
        token = self.token(config)
        bot = self.live_bot(channel_id)
        key = fingerprint(token)
        names: dict[str, TelegramContact] = {}
        queue = iter(config.allowed_chat_ids)

        async def lookup() -> None:
            async with self._lookups:
                for chat in queue:
                    cached = self._names.get((key, chat))
                    if cached and cached[0] > time.monotonic():
                        names[chat] = cached[1]
                    elif token and chat.removeprefix("-").isdecimal():
                        try:
                            result = await TelegramSetupApi(token).get_chat(chat)
                        except ChannelError:
                            continue
                        if result.chat_id == chat:
                            self.remember(token, result)
                            names[chat] = result

        # A slow or unreachable Telegram server must not prevent revocation.
        try:
            async with asyncio.timeout(5):
                await asyncio.gather(
                    *(lookup() for _ in range(min(4, len(config.allowed_chat_ids))))
                )
        except TimeoutError:
            pass
        current = self.config(channel_id)
        if (
            current.access_review_basis != config.access_review_basis
            or self.token(current) != token
        ):
            raise ChannelConfigError("This Channel changed. Reload its chat list.")
        chats = [
            chat_details(names[chat])
            if chat in names
            else {
                "chat_id": chat,
                "name": "",
                "username": "",
                "kind": "group" if chat.startswith("-") else "direct",
            }
            for chat in config.allowed_chat_ids
        ]
        return {
            "id": config.id,
            "bot": bot_details(bot) if bot else None,
            "chats": chats,
            "error": "Some Telegram names are unavailable." if len(names) < len(chats) else "",
        }
