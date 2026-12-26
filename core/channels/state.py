"""Durable Channel state in the canonical ``channels.db`` database.

``ChannelStateStore`` owns everything a Channel remembers besides its
configuration: the registry of known Channels with their own platform
identity, per-group admins and seen participants, the conversation routing
pointers, Run-button origin bindings, the inbound receipt window of email
and socket platforms, the replies a Channel still owes its conversations, the
Telegram polling watermark and, through ``email``, the email mailbox
watermarks and recent mails.

Every state row belongs to a registered Channel. Writes for an unregistered
Channel are refused, so a late save cannot recreate state after the Channel was
deleted, and unregistering removes all its rows in one transaction. The
registry records the platform whose ids a Channel's state holds; moving the
Channel to another platform resets that state, because the ids mean nothing
there.

Blocking methods run on the calling thread and are meant for worker threads;
the ``async`` methods run on the database's own worker pool, and ``run_async``
runs a caller's own unit of blocking state work there. ``role_for`` reads
an in-memory index of own identities and admins that every committed access
mutation refreshes, so the per-Tool-dispatch role check never touches storage.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from types import EllipsisType
from typing import Any

from core.channels._access_state import (
    _NO_ACCESS_ROLES,
    _AccessRoles,
    _GroupAccess,
    _load_all_roles,
    _load_channel_roles,
    _registered_self_user_id,
)
from core.channels._conversation_state import _ConversationState, _freeze_observations
from core.channels._email_state import EmailMailState
from core.channels._reply_state import (
    PENDING_REPLY_RETENTION_SECONDS as PENDING_REPLY_RETENTION_SECONDS,
)
from core.channels._reply_state import _ReplyState
from core.channels._run_button_bindings import (
    _normalize_legacy_telegram_bindings,
    _run_button_binding,
)
from core.channels._state_schema import DATABASE_NAME, channel_database_spec
from core.channels._telegram_inbox import TelegramInbox, offset_cutoff, write_offset
from core.channels._telegram_messages import telegram_binding_target
from core.channels._whatsapp_state import WhatsAppAccountState
from core.channels.adapter import (
    InboundClaim,
    RouteFacts,
    RunButtonBinding,
    RunButtonClaim,
    main_conversation_id,
)
from core.channels.config import (
    ChannelConfigError,
    ChannelError,
    ChannelNotFoundError,
    _normalize_channel_id,
)
from core.database import Database, canonical_database_path, open_database
from core.utils.timestamps import (
    format_canonical_timestamp,
    parse_canonical_timestamp,
    utc_now_timestamp,
)
from core.utils.workers import settle_before_cancelling

# Email and socket platforms may redeliver recent events after a reconnect; remembering the
# newest receipts per Channel bounds both the dedupe window and the table.
RECEIVED_MESSAGE_WINDOW = 4096
TELEGRAM_OUTBOUND_WINDOW = 4096

RUN_BUTTON_RETENTION = timedelta(days=30)
RETENTION_BATCH_SIZE = 256


@dataclass(frozen=True)
class _ReceiptClaim:
    database: Database
    channel_id: str
    key: str

    async def settle(self) -> bool:
        return await settle_before_cancelling(self.database.write_async(self))

    def __call__(self, connection: sqlite3.Connection, /) -> bool:
        normalized_id, message_ref = self.channel_id, self.key
        row = connection.execute(
            "SELECT platform FROM channels WHERE channel_id = ?", (normalized_id,)
        ).fetchone()
        if row is None:
            raise ChannelNotFoundError(f"Channel not found: {normalized_id}")
        where = "channel_id = ?"
        args: tuple[str, ...] = (normalized_id,)
        if row[0] == "whatsapp":
            # Receipts use '<route>:<message id>'. Bound the primary-key range to
            # this exact prefix so traffic on a new account cannot evict the old one's.
            route = message_ref.partition(":")[0]
            where += " AND message_ref >= ? AND message_ref < ?"
            args += (f"{route}:", f"{route};")
        inserted = connection.execute(
            "INSERT OR IGNORE INTO channel_received (channel_id, message_ref, received_at) "
            "VALUES (?, ?, ?)",
            (normalized_id, message_ref, utc_now_timestamp()),
        ).rowcount
        if not inserted:
            return False
        connection.execute(
            "DELETE FROM channel_received WHERE channel_id = ? AND message_ref IN ("
            f"SELECT message_ref FROM channel_received WHERE {where} "
            "ORDER BY received_at DESC, message_ref DESC LIMIT -1 OFFSET ?)",
            (normalized_id, *args, RECEIVED_MESSAGE_WINDOW),
        )
        return True


class ChannelStateStore(_GroupAccess, _ConversationState, _ReplyState):
    """Registry, access, routing and delivery state of every Channel."""

    def __init__(self, database: Database) -> None:
        self._database = database
        # Serializes access mutations with the refresh of the role index, so an
        # older commit can never install its roles over a newer one.
        self._access_lock = threading.Lock()
        self._roles: dict[str, _AccessRoles] = {}
        self._run_button_claims_lock = threading.Lock()
        self._run_button_claims: dict[tuple[str, str], int] = {}
        # Mailbox watermarks and recent mails of email Channels (_email_state.py).
        self.email = EmailMailState(database)
        self.whatsapp = WhatsAppAccountState(database)
        with database.read() as connection:
            self._roles = _load_all_roles(connection)

    @classmethod
    def open(cls, data_dir: str | Path) -> ChannelStateStore:
        """Open ``<data_dir>/channels.db`` under the canonical profile."""
        path = canonical_database_path(Path(data_dir).expanduser(), DATABASE_NAME)
        database = open_database(channel_database_spec(path))
        try:
            return cls(database)
        except BaseException:
            database.close()
            raise

    @property
    def database(self) -> Database:
        return self._database

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result:
        """Run blocking Channel state work on the ``channels.db`` worker pool.

        For an async caller's own unit of state work, such as a Run-button claim
        whose compensation state the worker must record even when the caller is
        cancelled. A closed database raises ``DatabaseUnavailableError``.
        """
        return await self._database.run_async(function, *arguments, **keyword_arguments)

    def close(self) -> None:
        if not self._database.is_closed():
            self._database.close()

    # -- Registry -------------------------------------------------------------------

    def adopt(
        self, platforms: Mapping[str, str | None], *, agents: Mapping[str, str] | None = None
    ) -> list[str]:
        """Register every configured Channel and record the platform of its state.

        ``platforms`` maps the id of each Channel that has configuration to the
        platform that configuration names, or to None when it cannot be read;
        None registers the Channel and keeps what was recorded. Existing state
        is kept unless it was recorded for another platform, which resets it as
        ``bind_platform`` does. Returns the ids whose state was reset.
        """
        normalized = {
            _normalize_channel_id(channel_id): None if platform is None else _platform(platform)
            for channel_id, platform in platforms.items()
        }
        if not normalized:
            return []

        def adopt(connection: sqlite3.Connection) -> list[str]:
            connection.executemany(
                "INSERT OR IGNORE INTO channels (channel_id, platform) VALUES (?, ?)",
                sorted(normalized.items()),
            )
            return [
                channel_id
                for channel_id, platform in sorted(normalized.items())
                if platform is not None
                and _bind_platform(
                    connection, channel_id, platform, agents.get(channel_id) if agents else None
                )
            ]

        with self._access_lock:
            reset_ids = self._database.write(adopt)
            with self._database.read() as connection:
                self._roles = _load_all_roles(connection)
        return reset_ids

    def reset(self, channel_id: str, platform: str) -> None:
        """Register a new Channel on ``platform`` with empty state, dropping old rows of its id."""
        normalized_id = _normalize_channel_id(channel_id)
        normalized_platform = _platform(platform)

        def reset(connection: sqlite3.Connection) -> None:
            _freeze_observations(connection, normalized_id)
            connection.execute("DELETE FROM channels WHERE channel_id = ?", (normalized_id,))
            connection.execute(
                "INSERT INTO channels (channel_id, platform, conversations_pinned) "
                "VALUES (?, ?, 1)",
                (normalized_id, normalized_platform),
            )

        with self._access_lock:
            self._database.write(reset)
            self._install_roles(normalized_id, _NO_ACCESS_ROLES, preserve_redirects=False)

    def bind_platform(self, channel_id: str, platform: str, agent_id: str | None = None) -> bool:
        """Record that a registered Channel's state now belongs to ``platform``.

        User, chat and message ids of one platform mean nothing on another, so a
        different platform drops the Channel's own identity, group access,
        conversation pointers, Run-button bindings, receipts and polling
        watermark in one transaction. Only the pointer of the shared direct
        conversation (``main_conversation_id``), whose anchor names no platform
        id, is kept. The same platform, or a first recorded one, keeps
        everything. Returns whether state was reset.
        """
        normalized_id = _normalize_channel_id(channel_id)
        normalized_platform = _platform(platform)

        def bind(connection: sqlite3.Connection) -> bool:
            _registered_self_user_id(connection, normalized_id)
            return _bind_platform(connection, normalized_id, normalized_platform, agent_id)

        with self._access_lock:
            reset = self._database.write(bind)
            if reset:
                with self._database.read() as connection:
                    self._install_roles(
                        normalized_id,
                        _load_channel_roles(connection, normalized_id),
                        preserve_redirects=False,
                    )
        return reset

    def unregister(self, channel_id: str) -> None:
        """Delete a Channel and every state row it owns in one transaction."""
        normalized_id = _normalize_channel_id(channel_id)

        def unregister(connection: sqlite3.Connection) -> None:
            _freeze_observations(connection, normalized_id)
            connection.execute("DELETE FROM channels WHERE channel_id = ?", (normalized_id,))

        with self._access_lock:
            self._database.write(unregister)
            self._install_roles(normalized_id, None)

    # -- Run-button origin bindings ---------------------------------------------------

    def save_run_button_binding(self, channel_id: str, binding: RunButtonBinding) -> None:
        """Persist one pending origin binding before its message is sent."""
        normalized_id = _normalize_channel_id(channel_id)
        if binding.bot_id is not None:
            _telegram_id(binding.bot_id, "Telegram bot id", minimum=1)

        def save(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            connection.execute(
                "INSERT INTO channel_run_buttons "
                "(channel_id, binding_id, platform_target, thread_id, origin_session_id, "
                "button_data_json, created_at, consumed_at, origin_agent_id, "
                "origin_generation_id, bot_id, origin_agent_identity) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    normalized_id,
                    binding.id,
                    binding.platform_target,
                    binding.thread_id,
                    binding.origin_session_id,
                    json.dumps(list(binding.original_button_data), ensure_ascii=False),
                    binding.created_at,
                    utc_now_timestamp() if binding.consumed else None,
                    binding.origin_agent_id,
                    binding.origin_generation_id,
                    binding.bot_id,
                    binding.origin_agent_identity,
                ),
            )

        self._database.write(save)

    async def retarget_run_button_keyboard(
        self, channel_id: str, old: str, new: str, thread_id: str | None, binding_ids: set[str]
    ) -> None:
        """Move the exact keyboard about to be posted via an account-verified group alias."""

        def retarget(connection: sqlite3.Connection) -> None:
            _normalize_legacy_telegram_bindings(connection, channel_id, binding_ids=binding_ids)
            connection.executemany(
                "UPDATE channel_run_buttons SET platform_target = ? "
                "WHERE channel_id = ? AND binding_id = ? AND platform_target = ? "
                "AND thread_id IS ?",
                [(new, channel_id, binding_id, old, thread_id) for binding_id in binding_ids],
            )

        await self._database.run_async(self._database.write, retarget)

    def discard_run_button_binding(self, channel_id: str, binding_id: str) -> None:
        """Remove a binding whose outbound platform send failed."""
        normalized_id = _normalize_channel_id(channel_id)

        def discard(connection: sqlite3.Connection) -> None:
            connection.execute(
                "DELETE FROM channel_run_buttons WHERE channel_id = ? AND binding_id = ?",
                (normalized_id, binding_id),
            )

        self._database.write(discard)

    def claim_run_button_binding(
        self,
        channel_id: str,
        binding_id: str,
        *,
        platform_target: str,
        thread_id: str | None,
        delivery_key: str | None = None,
        bot_id: int | None = None,
    ) -> RunButtonClaim:
        """Consume a binding once, when its original target and thread tap a Run button.

        A successful claim retains it until ``finish_run_button_claim``. A
        rejected admission restores the binding before releasing that lease.
        """
        normalized_id = _normalize_channel_id(channel_id)
        if bot_id is not None:
            _telegram_id(bot_id, "Telegram bot id", minimum=1)

        def claim(connection: sqlite3.Connection) -> RunButtonClaim:
            _normalize_legacy_telegram_bindings(connection, normalized_id, binding_ids={binding_id})
            binding = _run_button_binding(connection, normalized_id, binding_id)
            if binding is None:
                return RunButtonClaim(status="missing")
            if (
                binding.platform_target != platform_target
                or binding.thread_id != thread_id
                or (binding.bot_id is not None and binding.bot_id != bot_id)
            ):
                return RunButtonClaim(status="target_mismatch", binding=binding)
            claimed = connection.execute(
                "UPDATE channel_run_buttons SET consumed_at = ?, consumed_by_delivery = ? "
                "WHERE channel_id = ? AND binding_id = ? "
                "AND (consumed_at IS NULL OR consumed_by_delivery = ?)",
                (utc_now_timestamp(), delivery_key, normalized_id, binding_id, delivery_key),
            ).rowcount
            if claimed != 1:
                return RunButtonClaim(status="consumed", binding=binding)
            return RunButtonClaim(status="claimed", binding=replace(binding, consumed=True))

        key = (normalized_id, binding_id)
        with self._run_button_claims_lock:
            self._run_button_claims[key] = self._run_button_claims.get(key, 0) + 1
        try:
            result = self._database.write(claim)
        except BaseException:
            self.finish_run_button_claim(normalized_id, binding_id)
            raise
        if result.status != "claimed":
            self.finish_run_button_claim(normalized_id, binding_id)
        return result

    def finish_run_button_claim(self, channel_id: str, binding_id: str) -> None:
        """Release a retention lease after admitted work or compensation settles; no I/O."""
        key = (_normalize_channel_id(channel_id), binding_id)
        with self._run_button_claims_lock:
            remaining = self._run_button_claims.get(key, 0) - 1
            if remaining > 0:
                self._run_button_claims[key] = remaining
            else:
                self._run_button_claims.pop(key, None)

    def prune_run_button_bindings(self) -> int:
        """Remove a bounded batch of consumed bindings whose work is complete and expired.

        Pending bindings do not expire. Owed replies retain their binding through
        Run completion and delivery; an in-flight tap retains it through admission
        or compensation. Missing old bindings remain unavailable to duplicate taps.
        """
        cutoff = format_canonical_timestamp(
            parse_canonical_timestamp(utc_now_timestamp()) - RUN_BUTTON_RETENTION
        )
        with self._run_button_claims_lock:
            active = json.dumps(sorted(self._run_button_claims))

        def prune(connection: sqlite3.Connection) -> int:
            return connection.execute(
                "DELETE FROM channel_run_buttons WHERE (channel_id, binding_id) IN ("
                "SELECT b.channel_id, b.binding_id FROM channel_run_buttons AS b "
                "WHERE b.consumed_at IS NOT NULL AND b.consumed_at <= ? "
                "AND NOT EXISTS (SELECT 1 FROM channel_pending_replies AS p "
                "WHERE p.channel_id = b.channel_id AND p.binding_id = b.binding_id) "
                "AND (b.channel_id, b.binding_id) NOT IN ("
                "SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') "
                "FROM json_each(?)) "
                "ORDER BY b.consumed_at, b.channel_id, b.binding_id LIMIT ?)",
                (cutoff, active, RETENTION_BATCH_SIZE),
            ).rowcount

        return self._database.write(prune)

    def restore_run_button_binding(self, channel_id: str, binding_id: str) -> bool:
        """Make a binding retryable when no Run took it; False when it no longer exists."""
        normalized_id = _normalize_channel_id(channel_id)

        def restore(connection: sqlite3.Connection) -> bool:
            restored = connection.execute(
                "UPDATE channel_run_buttons SET consumed_at = NULL, consumed_by_delivery = NULL "
                "WHERE channel_id = ? AND binding_id = ?",
                (normalized_id, binding_id),
            ).rowcount
            return restored == 1

        return self._database.write(restore)

    # -- Inbound receipts -----------------------------------------------------------

    async def has_received(self, channel_id: str, message_ref: str, *aliases: str) -> bool:
        """Return whether an inbound message was already handed to the conversation."""
        normalized_id = _normalize_channel_id(channel_id)

        def read(connection: sqlite3.Connection) -> bool:
            placeholders = ",".join("?" for _ in range(1 + len(aliases)))
            row = connection.execute(
                "SELECT 1 FROM channel_received WHERE channel_id = ? "
                f"AND message_ref IN ({placeholders}) LIMIT 1",
                (normalized_id, message_ref, *aliases),
            ).fetchone()
            return row is not None

        return await self._database.read_async(read)

    def receipt_claim(self, channel_id: str, message_ref: str) -> InboundClaim:
        """Record this receipt inside the transaction admitting its work."""
        return _ReceiptClaim(self._database, _normalize_channel_id(channel_id), message_ref)

    async def record_received(self, channel_id: str, message_ref: str) -> None:
        """Remember an already admitted message even if the adapter stops meanwhile."""
        await self.receipt_claim(channel_id, message_ref).settle()

    # -- Confirmed outbound Telegram messages -------------------------------------------

    def retarget_agent_origins(
        self, source_agent_id: str, target_agent_id: str, agent_identity: str
    ) -> None:
        """Retarget selections and Telegram origins of this exact Agent incarnation."""

        def retarget(connection: sqlite3.Connection) -> None:
            args = (target_agent_id, source_agent_id, agent_identity)
            connection.execute(
                "UPDATE channels SET conversation_agent_id = ? WHERE conversation_agent_id = ? "
                "AND conversation_agent_identity = ?",
                args,
            )
            connection.execute(
                "UPDATE channel_agent_conversations SET agent_id = ? WHERE agent_id = ? "
                "AND agent_identity = ?",
                args,
            )
            connection.execute(
                "UPDATE channel_telegram_outbound SET agent_id = ? WHERE agent_id = ? "
                "AND agent_identity = ?",
                args,
            )
            connection.execute(
                "UPDATE channel_run_buttons SET origin_agent_id = ? WHERE origin_agent_id = ? "
                "AND origin_agent_identity = ?",
                args,
            )

        self._database.write(retarget)

    def record_telegram_messages(
        self,
        channel_id: str,
        bot_id: int,
        chat_id: str,
        thread_id: str | None,
        message_ids: tuple[int, ...],
        origin: RouteFacts,
    ) -> None:
        """Remember concrete messages the verified bot acknowledged for this origin."""
        if not message_ids:
            return
        channel_id = _normalize_channel_id(channel_id)
        bot_id = _telegram_id(bot_id, "Telegram bot id", minimum=1)
        chat_id, thread_id = _telegram_outbound_target(chat_id, thread_id)
        ids = tuple(_telegram_id(value, "Telegram message id", minimum=1) for value in message_ids)
        recorded_at = utc_now_timestamp()

        def record(connection: sqlite3.Connection) -> None:
            row = connection.execute(
                "SELECT platform FROM channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if row is None:
                raise ChannelNotFoundError(f"Channel not found: {channel_id}")
            if row[0] != "telegram":
                raise ChannelConfigError(f"Channel is not Telegram: {channel_id}")
            connection.executemany(
                "INSERT INTO channel_telegram_outbound "
                "(channel_id, bot_id, chat_id, message_id, thread_id, agent_id, session_id, "
                "generation_id, agent_identity, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (channel_id, bot_id, chat_id, message_id) DO NOTHING",
                (
                    (
                        channel_id,
                        bot_id,
                        chat_id,
                        message_id,
                        thread_id,
                        origin.agent_id,
                        origin.session_id,
                        origin.generation_id,
                        origin.agent_identity,
                        recorded_at,
                    )
                    for message_id in ids
                ),
            )
            connection.execute(
                "DELETE FROM channel_telegram_outbound WHERE (channel_id, bot_id, chat_id, "
                "message_id) IN (SELECT channel_id, bot_id, chat_id, message_id "
                "FROM channel_telegram_outbound WHERE channel_id = ? "
                "ORDER BY recorded_at DESC, bot_id DESC, chat_id DESC, message_id DESC "
                "LIMIT -1 OFFSET ?)",
                (channel_id, TELEGRAM_OUTBOUND_WINDOW),
            )

        self._database.write(record)

    def telegram_message_origin(
        self,
        channel_id: str,
        bot_id: int,
        chat_id: str,
        message_id: int,
        *,
        thread_id: str | None | EllipsisType = ...,
    ) -> RouteFacts | None:
        """Look up a bot-owned message, optionally checking the exact topic (including None)."""
        route = self.telegram_message_route(
            channel_id, bot_id, chat_id, message_id, thread_id=thread_id
        )
        return route[0] if route else None

    def telegram_message_route(
        self,
        channel_id: str,
        bot_id: int,
        chat_id: str,
        message_id: int,
        *,
        thread_id: str | None | EllipsisType = ...,
    ) -> tuple[RouteFacts, str | None] | None:
        """Read the sender and actual topic together for message edits."""
        channel_id = _normalize_channel_id(channel_id)
        bot_id = _telegram_id(bot_id, "Telegram bot id", minimum=1)
        message_id = _telegram_id(message_id, "Telegram message id", minimum=1)
        chat_id, topic = _telegram_outbound_target(
            chat_id, None if isinstance(thread_id, EllipsisType) else thread_id
        )
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT thread_id, agent_id, session_id, generation_id, agent_identity "
                "FROM channel_telegram_outbound WHERE channel_id = ? AND bot_id = ? "
                "AND chat_id = ? AND message_id = ?",
                (channel_id, bot_id, chat_id, message_id),
            ).fetchone()
        if row is None or (thread_id is not ... and row["thread_id"] != topic):
            return None
        origin = RouteFacts(
            agent_id=row["agent_id"],
            session_id=row["session_id"],
            generation_id=row["generation_id"],
            agent_identity=row["agent_identity"],
        )
        return origin, row["thread_id"]

    # -- Telegram polling watermark ---------------------------------------------------

    def prune_replaced_telegram_inputs(self) -> int:
        """Discard expired inbox rows even if the replacement bot is idle or disabled."""
        return self._database.write(
            lambda connection: (
                connection.execute(
                    "DELETE FROM channel_telegram_inbox WHERE (channel_id, bot_id, update_id) IN ("
                    "SELECT channel_id, bot_id, update_id FROM channel_telegram_inbox "
                    "WHERE replaced_at <= ? ORDER BY replaced_at LIMIT ?)",
                    (offset_cutoff(), RETENTION_BATCH_SIZE),
                ).rowcount
            )
        )

    def telegram_inbox(self, channel_id: str, bot_id: int, owner: str) -> TelegramInbox:
        return TelegramInbox(
            self._database,
            _normalize_channel_id(channel_id),
            _telegram_id(bot_id, "Telegram bot id", minimum=1),
            owner,
        )

    def load_update_offset(self, channel_id: str, bot_id: int) -> int:
        """Return the bot's fresh update high-water mark; 0 if unknown, expired or another bot's."""
        normalized_id = _normalize_channel_id(channel_id)
        normalized_bot_id = _telegram_id(bot_id, "Telegram bot id", minimum=1)
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT bot_id, last_update_id, updated_at FROM channel_polling "
                "WHERE channel_id = ?",
                (normalized_id,),
            ).fetchone()
        if row is None or row[0] != normalized_bot_id or row[2] <= offset_cutoff():
            return 0
        return int(row[1])

    def save_update_offset(self, channel_id: str, bot_id: int, update_id: int) -> None:
        """Raise the bot's fresh high-water mark; another bot's or an expired mark yields to any."""
        normalized_id = _normalize_channel_id(channel_id)
        normalized_bot_id = _telegram_id(bot_id, "Telegram bot id", minimum=1)
        normalized_update_id = _telegram_id(update_id, "Telegram update id", minimum=0)

        def save(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            write_offset(connection, normalized_id, normalized_bot_id, normalized_update_id)

        self._database.write(save)


def _telegram_id(value: int, name: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value < 2**63:
        qualifier = "positive" if minimum > 0 else "non-negative"
        raise ChannelError(f"{name} must be a {qualifier} integer that fits in 64 bits")
    return value


def _telegram_outbound_target(chat_id: str, thread_id: str | None) -> tuple[str, str | None]:
    chat, topic = telegram_binding_target(chat_id, thread_id)
    if chat == "0" or (topic is not None and int(topic) <= 0):
        raise ChannelConfigError("A Telegram destination needs a nonzero chat id and a valid topic")
    return chat, topic


def _platform(platform: str) -> str:
    if not isinstance(platform, str) or not platform.strip():
        raise ChannelConfigError("Channel platform must be a non-empty string")
    return platform.strip()


def _bind_platform(
    connection: sqlite3.Connection, channel_id: str, platform: str, agent_id: str | None
) -> bool:
    """Record ``platform`` for a registered Channel; reset state recorded for another one."""
    row = connection.execute(
        "SELECT platform, conversation_agent_id, conversations_pinned "
        "FROM channels WHERE channel_id = ?",
        (channel_id,),
    ).fetchone()
    recorded = row[0]
    if recorded == platform:
        return False
    if recorded is None:
        connection.execute(
            "UPDATE channels SET platform = ? WHERE channel_id = ?", (platform, channel_id)
        )
        return False
    # Even the platform-neutral main conversation belongs to one Agent.
    # This also covers a crash after publishing a simultaneous Agent change.
    kept = (
        []
        if agent_id is not None and row[1] not in (None, agent_id)
        else connection.execute(
            "SELECT conversation_id, conversation_kind, active_session_id, "
            "active_generation_id, updated_at "
            "FROM channel_conversations WHERE channel_id = ? AND conversation_id = ?",
            (channel_id, main_conversation_id(channel_id)),
        ).fetchall()
    )
    default_policy = connection.execute(
        "SELECT mode FROM channel_member_tool_policies "
        "WHERE channel_id = ? AND access_scope_id = ''",
        (channel_id,),
    ).fetchone()
    default_tools = connection.execute(
        "SELECT tool_name FROM channel_member_tools WHERE channel_id = ? AND access_scope_id = ''",
        (channel_id,),
    ).fetchall()
    _freeze_observations(connection, channel_id)
    connection.execute("DELETE FROM channels WHERE channel_id = ?", (channel_id,))
    connection.execute(
        "INSERT INTO channels (channel_id, platform, conversations_pinned) VALUES (?, ?, ?)",
        (channel_id, platform, row[2]),
    )
    if default_policy is not None:
        connection.execute(
            "INSERT INTO channel_member_tool_policies (channel_id, access_scope_id, mode) "
            "VALUES (?, '', ?)",
            (channel_id, default_policy[0]),
        )
        connection.executemany(
            "INSERT INTO channel_member_tools (channel_id, access_scope_id, tool_name) "
            "VALUES (?, '', ?)",
            [(channel_id, row[0]) for row in default_tools],
        )
    connection.executemany(
        "INSERT INTO channel_conversations "
        "(channel_id, conversation_id, conversation_kind, active_session_id, "
        "active_generation_id, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(channel_id, *row) for row in kept],
    )
    return True


__all__ = ["RECEIVED_MESSAGE_WINDOW", "ChannelStateStore"]
