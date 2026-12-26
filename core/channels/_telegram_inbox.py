"""The durable hand-off between one Telegram bot's poller and Channel admission."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from typing import NamedTuple

from core.channels._access_state import _registered_self_user_id
from core.channels._telegram_messages import _telegram_id
from core.channels.adapter import TELEGRAM_UPDATE_OFFSET_TTL_SECONDS
from core.database import Database
from core.utils.timestamps import (
    format_canonical_timestamp,
    parse_canonical_timestamp,
    utc_now_timestamp,
)


def offset_cutoff() -> str:
    return format_canonical_timestamp(
        parse_canonical_timestamp(utc_now_timestamp())
        - timedelta(seconds=TELEGRAM_UPDATE_OFFSET_TTL_SECONDS)
    )


def _write_offset(connection: sqlite3.Connection, channel: str, bot: int, update: int) -> None:
    connection.execute(
        "INSERT INTO channel_polling (channel_id, bot_id, last_update_id, updated_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (channel_id) DO UPDATE SET "
        "bot_id = excluded.bot_id, last_update_id = excluded.last_update_id, "
        "updated_at = excluded.updated_at WHERE channel_polling.bot_id IS NOT excluded.bot_id "
        "OR excluded.last_update_id > channel_polling.last_update_id "
        "OR channel_polling.updated_at <= ?",
        (channel, bot, update, utc_now_timestamp(), offset_cutoff()),
    )


class TelegramInput(NamedTuple):
    update_id: int
    payload: str | None
    reply_target: str | None = None
    reply_thread: str | None = None


@dataclass(frozen=True)
class TelegramInbox:
    database: Database
    channel: str
    bot: int
    owner: str

    def activate(self) -> None:
        """Resume this verified bot and start the other bots' return window once."""

        def activate(connection: sqlite3.Connection) -> None:
            params = (self.channel, self.bot)
            connection.execute(
                "DELETE FROM channel_telegram_inbox WHERE channel_id = ? AND bot_id = ? "
                "AND replaced_at <= ?",
                (*params, offset_cutoff()),
            )
            connection.execute(
                "UPDATE channel_telegram_inbox SET replaced_at = NULL "
                "WHERE channel_id = ? AND bot_id = ? AND replaced_at IS NOT NULL",
                params,
            )
            connection.execute(
                "UPDATE channel_telegram_inbox SET replaced_at = ? "
                "WHERE channel_id = ? AND bot_id != ? AND replaced_at IS NULL",
                (utc_now_timestamp(), *params),
            )

        self.database.write(activate)

    def replaced_owner_inputs(self) -> dict[tuple[str, str | None, str | None], list[int]]:
        """Read only original routing and IDs; another Agent cannot receive the contents."""
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT owner, reply_target, reply_thread, update_id FROM channel_telegram_inbox "
                "WHERE channel_id = ? AND bot_id = ? AND owner != ? AND handled = 0 "
                "ORDER BY admission_order",
                (self.channel, self.bot, self.owner),
            )
            grouped: dict[tuple[str, str | None, str | None], list[int]] = {}
            for owner, target, thread, update in rows:
                grouped.setdefault((owner, target, thread), []).append(update)
            return grouped

    def expire_receipts(self) -> int:
        """Telegram no longer holds old receipt-only inputs; their IDs may be reused."""
        cutoff = offset_cutoff()

        def expire(connection: sqlite3.Connection) -> int:
            rows = connection.execute(
                "DELETE FROM channel_telegram_inbox WHERE channel_id = ? AND bot_id = ? "
                "AND payload IS NULL AND received_at <= ? RETURNING handled",
                (self.channel, self.bot, cutoff),
            )
            return sum(not row[0] for row in rows)

        return self.database.write(expire)

    def pending(self) -> list[tuple[int, str | None, bool]]:
        with self.database.read() as connection:
            return [
                (int(row[0]), row[1], bool(row[2]))
                for row in connection.execute(
                    "SELECT update_id, payload, handled FROM channel_telegram_inbox "
                    "WHERE channel_id = ? AND bot_id = ? "
                    "AND ((owner = ? AND handled = 0) OR (handled = 1 AND checkpointed = 0)) "
                    "ORDER BY admission_order",
                    (self.channel, self.bot, self.owner),
                )
            ]

    def receive(self, updates: list[TelegramInput]) -> None:
        """Keep original payloads and admission order across unconfirmed redeliveries."""
        for update in updates:
            _telegram_id(update.update_id, "Telegram update id", minimum=0)

        def write(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, self.channel)
            params = (self.channel, self.bot)
            last = connection.execute(
                "SELECT coalesce(max(admission_order), 0) FROM channel_telegram_inbox "
                "WHERE channel_id = ? AND bot_id = ?",
                params,
            ).fetchone()[0]
            connection.executemany(
                "INSERT INTO channel_telegram_inbox "
                "(channel_id, bot_id, update_id, payload, reply_target, reply_thread, "
                "admission_order, owner, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (channel_id, bot_id, update_id) DO NOTHING",
                [
                    (*params, *update, last + i, self.owner, utc_now_timestamp())
                    for i, update in enumerate(updates, 1)
                ],
            )

        self.database.write(write)

    def retire_unoffered(self, update_id: int) -> None:
        """A successful poll proved Telegram no longer retains this receipt-only update."""
        self.database.write(
            lambda connection: connection.execute(
                "DELETE FROM channel_telegram_inbox WHERE channel_id = ? AND bot_id = ? "
                "AND update_id = ? AND payload IS NULL",
                (self.channel, self.bot, update_id),
            )
        )

    def checkpoint(self, update_ids: tuple[int, ...]) -> None:
        """The confirming poll may use this offset once every row is recoverable or handled."""

        def write(connection: sqlite3.Connection) -> None:
            params = (self.channel, self.bot)
            placeholders = ",".join("?" for _ in update_ids)
            rows = connection.execute(
                "SELECT count(*) FROM channel_telegram_inbox WHERE channel_id = ? AND bot_id = ? "
                f"AND update_id IN ({placeholders}) AND (payload IS NOT NULL OR handled = 1)",
                (*params, *update_ids),
            ).fetchone()[0]
            if rows != len(update_ids):
                _registered_self_user_id(connection, self.channel)
                raise RuntimeError("Telegram input is still awaiting durable admission")
            _write_offset(connection, *params, max(update_ids))
            connection.execute(
                "UPDATE channel_telegram_inbox SET checkpointed = 1 WHERE channel_id = ? "
                f"AND bot_id = ? AND update_id IN ({placeholders})",
                (*params, *update_ids),
            )
            # The next getUpdates confirms this batch upstream. A replacement
            # bot can overwrite the Channel's offset before that call succeeds,
            # so keep this bot's receipts until Telegram offers a later batch.
            connection.execute(
                "DELETE FROM channel_telegram_inbox WHERE channel_id = ? AND bot_id = ? "
                "AND handled = 1 AND checkpointed = 1 AND update_id < ?",
                (*params, min(update_ids)),
            )

        self.database.write(write)


@dataclass(frozen=True)
class TelegramInboxClaim:
    inbox: TelegramInbox
    ids: tuple[int, ...]

    @property
    def key(self) -> str:
        return f"telegram:{self.inbox.bot}:" + ",".join(map(str, self.ids))

    def __call__(self, connection: sqlite3.Connection, /) -> bool:
        params = (self.inbox.channel, self.inbox.bot, self.inbox.owner, *self.ids)
        placeholders = ",".join("?" for _ in self.ids)
        predicate = f"channel_id = ? AND bot_id = ? AND owner = ? AND update_id IN ({placeholders})"
        count = connection.execute(
            f"SELECT count(*) FROM channel_telegram_inbox WHERE {predicate} AND handled = 0", params
        ).fetchone()[0]
        if count != len(self.ids):
            return False
        connection.execute(
            "UPDATE channel_telegram_inbox SET handled = 1, payload = NULL, "
            f"reply_target = NULL, reply_thread = NULL WHERE {predicate}",
            params,
        )
        return True

    async def settle(self) -> bool:
        return await self.inbox.database.write_async(self)
