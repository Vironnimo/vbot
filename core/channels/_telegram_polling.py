"""Long polling with the offset of the durable Channel inbox."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from core.channels.adapter import TELEGRAM_UPDATE_OFFSET_TTL_SECONDS
from core.channels.config import ChannelError
from core.utils.logging import get_logger

from ._telegram_api import _load_telegram_error, _PollingHealth, _telegram_error_boundary
from ._telegram_inbox import TelegramInbox, TelegramInboxClaim, TelegramInput

# Bot API limit per response. Stop fetching while a full response is still
# buffered locally (for example a continuous stream extending an album timer).
_LOGGER = get_logger("channels.telegram")
_BATCH_SIZE = 100
_ALLOWED_UPDATES = ("message", "callback_query")


class TelegramPoller:
    def __init__(
        self,
        inbox: TelegramInbox,
        bot: Any,
        health: _PollingHealth,
        payload: Callable[[Any], TelegramInput],
        dispatch: Callable[[Any, TelegramInboxClaim], Awaitable[None]],
        drain: Callable[[], Awaitable[None]],
    ) -> None:
        self.inbox = inbox
        self.bot = bot
        self.health = health
        self.payload = payload
        self.dispatch = dispatch
        self.drain = drain
        self.inflight: set[int] = set()

    async def run(self, offset: int) -> None:
        from telegram import Update

        db = self.inbox.database
        await self._expire_receipts()
        pending = await db.run_async(self.inbox.pending)
        # Preserve interleaving with a sensitive item whose bytes stayed upstream.
        if all(handled or payload is not None for _, payload, handled in pending):
            for _, payload, handled in pending:
                if not handled and payload is not None:
                    await self._deliver(Update.de_json(json.loads(payload), self.bot))
            if not offset and self.inflight:
                # After an idle week, the bot may receive an old numeric ID again.
                await self.drain()
                await self._expire_receipts()
                self.inflight.clear()
        last_received = time.monotonic()
        delay = 1.0
        while True:
            if time.monotonic() - last_received >= TELEGRAM_UPDATE_OFFSET_TTL_SECONDS:
                offset = 0
                await self.drain()
                await self._expire_receipts()
                self.inflight.clear()
                last_received = time.monotonic()
            try:
                with _telegram_error_boundary(self.inbox.channel):
                    updates = await self.bot.get_updates(
                        offset=offset + 1 if offset else 0,
                        timeout=10,
                        limit=_BATCH_SIZE,
                        allowed_updates=list(_ALLOWED_UPDATES),
                    )
            except ChannelError as error:
                cause = error.__cause__
                sdk = _load_telegram_error()
                if not isinstance(cause, (sdk.TimedOut, sdk.RetryAfter)):
                    self.health.failed(cause if isinstance(cause, Exception) else error)
                if not error.retryable and not isinstance(cause, sdk.Conflict):
                    raise
                await asyncio.sleep(max(delay, error.retry_after or 0.0))
                delay = min(30.0, delay * 1.5)
                continue
            delay = 1.0
            offered = {update.update_id: update for update in updates if update.update_id > offset}
            if offered:
                # The batch is committed before a subsequent getUpdates can confirm it.
                await db.run_writer_async(
                    self.inbox.receive, [self.payload(update) for update in offered.values()]
                )
                last_received = time.monotonic()
            if not offered and not pending:
                continue
            pending = await db.run_async(self.inbox.pending)
            self.inflight.intersection_update(i for i, _, handled in pending if not handled)
            protected = False
            for update_id, payload, handled in pending:
                if handled:
                    if update_id not in offered and (not offered or update_id <= max(offered)):
                        await db.run_writer_async(self.inbox.retire_unoffered, update_id)
                    continue
                if update_id in self.inflight:
                    continue
                update = offered.get(update_id)
                if update is None and payload is not None:
                    update = Update.de_json(json.loads(payload), self.bot)
                if update is None:
                    # Telegram no longer offers this unconfirmed, content-free receipt
                    # (its upstream retention expired). It cannot be replayed.
                    if not offered or max(offered) >= update_id:
                        await db.run_writer_async(self.inbox.retire_unoffered, update_id)
                        _LOGGER.warning(
                            "Unconfirmed Telegram input expired upstream (channel=%s)",
                            self.inbox.channel,
                        )
                        continue
                    break
                protected |= payload is None
                await self._deliver(update)
            if protected or len(self.inflight) >= _BATCH_SIZE:
                await self.drain()
            if offered:
                await db.run_writer_async(self.inbox.checkpoint, tuple(offered))
                offset = max(offered)
            pending = await db.run_async(self.inbox.pending)

    async def _expire_receipts(self) -> None:
        expired = await self.inbox.database.run_writer_async(self.inbox.expire_receipts)
        if expired:
            _LOGGER.warning(
                "Unconfirmed Telegram inputs expired upstream (channel=%s count=%d)",
                self.inbox.channel,
                expired,
            )

    async def _deliver(self, update: Any) -> None:
        self.inflight.add(update.update_id)
        await self.dispatch(update, TelegramInboxClaim(self.inbox, (update.update_id,)))
