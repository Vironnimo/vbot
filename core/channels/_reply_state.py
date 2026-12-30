"""Durable owed replies, delivery claims and recovery in ChannelStateStore."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from core.channels._access_state import _registered_self_user_id
from core.channels.adapter import (
    InboundClaim,
    PendingReply,
    ReplyPlanFacts,
    RouteFacts,
)
from core.channels.config import _normalize_channel_id
from core.database import Database, DatabaseUnavailableError
from core.utils.logging import get_logger
from core.utils.timestamps import (
    format_canonical_timestamp,
    utc_now_timestamp,
)

# A reply still owed after this long, for example while its Channel was disabled,
# no longer fits the conversation and is dropped instead of sent.
PENDING_REPLY_RETENTION_SECONDS = 7 * 24 * 3600

_LOGGER = get_logger("channels.state")


class _ReplyState:
    _database: Database

    async def owed_run_reply_keys(self, agent_id: str) -> list[tuple[str, str, str, str]]:
        """Return the Channel/reply key and Session/Run identity of each candidate."""

        def read(connection: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
            return [
                (row["channel_id"], row["reply_id"], row["session_id"], row["run_id"])
                for row in connection.execute(
                    "SELECT channel_id, reply_id, session_id, run_id FROM channel_pending_replies "
                    "WHERE agent_id = ? AND session_id IS NOT NULL AND run_id IS NOT NULL "
                    "ORDER BY channel_id, reply_id",
                    (agent_id,),
                )
            ]

        return await self._database.read_async(read)

    def retarget_owed_run_replies(
        self, agent_id: str, new_agent_id: str, keys: Sequence[tuple[str, str]]
    ) -> None:
        """Apply one direction of the rename to its journaled reply keys only."""
        if not keys:
            return

        def retarget(connection: sqlite3.Connection) -> None:
            connection.executemany(
                "UPDATE channel_pending_replies SET agent_id = ? "
                "WHERE channel_id = ? AND reply_id = ? AND agent_id = ? AND run_id IS NOT NULL",
                ((new_agent_id, channel_id, reply_id, agent_id) for channel_id, reply_id in keys),
            )

        self._database.write(retarget)

    async def owed_run_reply_route(self, channel_id: str, reply_id: str) -> RouteFacts | None:
        """Read a recovering Run reply's current Session scope by durable key."""

        def read(connection: sqlite3.Connection) -> RouteFacts | None:
            row = connection.execute(
                "SELECT agent_id, session_id, origin_generation_id, origin_agent_identity "
                "FROM channel_pending_replies "
                "WHERE channel_id = ? AND reply_id = ? AND run_id IS NOT NULL",
                (channel_id, reply_id),
            ).fetchone()
            if row is None or row["agent_id"] is None or row["session_id"] is None:
                return None
            return RouteFacts(
                agent_id=row["agent_id"],
                session_id=row["session_id"],
                generation_id=row["origin_generation_id"],
                agent_identity=row["origin_agent_identity"],
            )

        return await self._database.read_async(read)

    def owe_reply(
        self, channel_id: str, reply: PendingReply, *, inbox_claim: InboundClaim | None = None
    ) -> bool:
        """Record a reply the Channel owes, or replace the one recorded under its id."""
        normalized_id = _normalize_channel_id(channel_id)
        plan = reply.reply_plan
        route = reply.route

        def owe(connection: sqlite3.Connection) -> bool:
            _registered_self_user_id(connection, normalized_id)
            if inbox_claim is not None:
                if not inbox_claim(connection):
                    return False
                if reply.binding_id is not None:
                    connection.execute(
                        "UPDATE channel_run_buttons SET consumed_by_delivery = NULL "
                        "WHERE channel_id = ? AND binding_id = ? AND consumed_by_delivery = ?",
                        (normalized_id, reply.binding_id, inbox_claim.key),
                    )
            connection.execute(
                "INSERT INTO channel_pending_replies (channel_id, reply_id, platform_target, "
                "thread_id, reply_to_message_id, agent_id, session_id, run_id, binding_id, "
                "owner, created_at, sending_at, retry_keyboard_json, "
                "recovery_notice, recovery_bot_id, origin_generation_id, origin_agent_identity, "
                "recovery_token_env_var, conversation_account) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, "
                "(SELECT conversation_account FROM channels WHERE channel_id = ?)) "
                "ON CONFLICT (channel_id, reply_id) DO UPDATE SET "
                "platform_target = excluded.platform_target, thread_id = excluded.thread_id, "
                "reply_to_message_id = excluded.reply_to_message_id, "
                "agent_id = excluded.agent_id, session_id = excluded.session_id, "
                "run_id = excluded.run_id, binding_id = "
                "COALESCE(excluded.binding_id, channel_pending_replies.binding_id), "
                "owner = excluded.owner, retry_keyboard_json = excluded.retry_keyboard_json, "
                "recovery_notice = excluded.recovery_notice, "
                "recovery_bot_id = excluded.recovery_bot_id, "
                "recovery_token_env_var = excluded.recovery_token_env_var, "
                "origin_generation_id = excluded.origin_generation_id, "
                "origin_agent_identity = excluded.origin_agent_identity",
                (
                    normalized_id,
                    reply.id,
                    plan.platform_target,
                    plan.thread_id,
                    plan.reply_to_message_id,
                    None if route is None else route.agent_id,
                    None if route is None else route.session_id,
                    reply.run_id,
                    reply.binding_id,
                    reply.owner,
                    reply.created_at,
                    (
                        json.dumps(reply.retry_keyboard, ensure_ascii=False)
                        if reply.retry_keyboard is not None
                        else None
                    ),
                    reply.recovery_notice,
                    reply.recovery_bot_id,
                    None if route is None else route.generation_id,
                    None if route is None else route.agent_identity,
                    reply.recovery_token_env_var,
                    normalized_id,
                ),
            )

            return True

        try:
            return self._database.write(owe)
        except DatabaseUnavailableError, OSError, sqlite3.DatabaseError:
            if inbox_claim is None:
                raise
            # A lost commit acknowledgement must not strand the admitted turn.
            # A prior delivery of the same message has a different reply id.
            with self._database.read() as connection:
                if connection.execute(
                    "SELECT 1 FROM channel_pending_replies WHERE channel_id = ? AND reply_id = ? "
                    "AND owner = ? AND sending_at IS NULL",
                    (normalized_id, reply.id, reply.owner),
                ).fetchone():
                    return True
            raise

    def claim_reply(self, channel_id: str, reply_id: str) -> bool:
        """Mark a recorded reply as being sent; False when it is gone or already claimed."""
        normalized_id = _normalize_channel_id(channel_id)
        sending_at = utc_now_timestamp()

        cutoff = format_canonical_timestamp(
            datetime.now(UTC) - timedelta(seconds=PENDING_REPLY_RETENTION_SECONDS)
        )

        def claim(connection: sqlite3.Connection) -> tuple[bool, bool]:
            claimed = connection.execute(
                "UPDATE channel_pending_replies SET sending_at = ? "
                "WHERE channel_id = ? AND reply_id = ? AND sending_at IS NULL "
                "AND (retry_at IS NULL OR created_at >= ?) AND conversation_account IS "
                "(SELECT conversation_account FROM channels WHERE channel_id = ?) "
                "RETURNING run_id, platform_target, thread_id, conversation_account, "
                "recovery_bot_id, recovery_token_env_var, agent_id, session_id, "
                "origin_generation_id, origin_agent_identity",
                (sending_at, normalized_id, reply_id, cutoff, normalized_id),
            ).fetchone()
            if claimed is not None:
                if claimed["run_id"] is not None:
                    # A delayed recovery scan can overlap a live relay of the same
                    # Run. Claim this destination once, even across another restart.
                    connection.execute(
                        "DELETE FROM channel_pending_replies "
                        "WHERE channel_id = ? AND reply_id != ? AND sending_at IS NULL "
                        "AND run_id = ? AND platform_target = ? AND thread_id IS ? "
                        "AND conversation_account IS ? AND recovery_bot_id IS ? "
                        "AND recovery_token_env_var IS ? AND agent_id = ? AND session_id = ? "
                        "AND origin_generation_id IS ? AND origin_agent_identity IS ?",
                        (normalized_id, reply_id, *claimed),
                    )
                return True, False
            expired = connection.execute(
                "DELETE FROM channel_pending_replies WHERE channel_id = ? AND reply_id = ? "
                "AND sending_at IS NULL AND retry_at IS NOT NULL AND created_at < ?",
                (normalized_id, reply_id, cutoff),
            ).rowcount
            return False, bool(expired)

        claimed, expired = self._database.write(claim)
        if expired:
            _LOGGER.error("Channel Run reply expired before delivery (channel=%s)", normalized_id)
        return claimed

    def release_reply(self, channel_id: str, reply_id: str, retry_at: str | None = None) -> None:
        """Make a claimed reply sendable again after a send that provably did not reach the chat."""
        normalized_id = _normalize_channel_id(channel_id)

        def release(connection: sqlite3.Connection) -> None:
            connection.execute(
                "UPDATE channel_pending_replies SET sending_at = NULL, retry_at = ? "
                "WHERE channel_id = ? AND reply_id = ?",
                (retry_at, normalized_id, reply_id),
            )

        self._database.write(release)

    def settle_reply(self, channel_id: str, reply_id: str) -> None:
        """Forget a reply that was sent or no longer needs sending."""
        normalized_id = _normalize_channel_id(channel_id)

        def settle(connection: sqlite3.Connection) -> None:
            connection.execute(
                "DELETE FROM channel_pending_replies WHERE channel_id = ? AND reply_id = ?",
                (normalized_id, reply_id),
            )

        self._database.write(settle)

    def take_pending_replies(
        self, channel_id: str, owner: str, platform_target: str | None = None
    ) -> tuple[list[PendingReply], int]:
        """Return the replies other engines left owed, oldest first, for ``owner`` to send.

        Replies those engines left mid-send may have reached the chat, and replies
        older than ``PENDING_REPLY_RETENTION_SECONDS`` no longer fit it: both are
        deleted, never sent, and counted in the second result.
        """
        normalized_id = _normalize_channel_id(channel_id)
        cutoff = format_canonical_timestamp(
            datetime.now(UTC) - timedelta(seconds=PENDING_REPLY_RETENTION_SECONDS)
        )

        # An account-specific connection must leave other accounts' replies untouched,
        # including the age/abandoned-send decision made when their own route resumes.
        where = (
            "channel_id = ? AND owner != ? AND conversation_account IS "
            "(SELECT conversation_account FROM channels WHERE channel_id = ?)"
        )
        args: tuple[str, ...] = (normalized_id, owner, normalized_id)
        if platform_target is not None:
            where += " AND platform_target = ?"
            args += (platform_target,)

        def take(connection: sqlite3.Connection) -> tuple[list[PendingReply], int]:
            dropped = connection.execute(
                f"DELETE FROM channel_pending_replies WHERE {where} "
                "AND (sending_at IS NOT NULL OR created_at < ?)",
                (*args, cutoff),
            ).rowcount
            rows = connection.execute(
                "SELECT reply_id, platform_target, thread_id, reply_to_message_id, agent_id, "
                "session_id, run_id, binding_id, owner, created_at, retry_keyboard_json, "
                "retry_at, recovery_notice, COALESCE(recovery_bot_id, "
                "(SELECT b.bot_id FROM channel_run_buttons b WHERE p.run_id IS NULL "
                "AND b.channel_id = p.channel_id AND b.binding_id = p.binding_id)), "
                "origin_generation_id, "
                "origin_agent_identity, recovery_token_env_var "
                "FROM channel_pending_replies p "
                f"WHERE {where} ORDER BY created_at, reply_id",
                args,
            ).fetchall()
            return [_pending_reply(normalized_id, tuple(row)) for row in rows], dropped

        return self._database.write(take)


def _pending_reply(channel_id: str, row: tuple[Any, ...]) -> PendingReply:
    (
        reply_id,
        platform_target,
        thread_id,
        reply_to_message_id,
        agent_id,
        session_id,
        run_id,
        binding_id,
        owner,
        created_at,
        retry_keyboard_json,
        retry_at,
        recovery_notice,
        recovery_bot_id,
        origin_generation_id,
        origin_agent_identity,
        recovery_token_env_var,
    ) = row
    return PendingReply(
        id=str(reply_id),
        reply_plan=ReplyPlanFacts(
            channel_id=channel_id,
            platform_target=str(platform_target),
            reply_to_message_id=reply_to_message_id,
            thread_id=thread_id,
        ),
        owner=str(owner),
        created_at=str(created_at),
        route=(
            RouteFacts(
                agent_id=str(agent_id),
                session_id=str(session_id),
                generation_id=origin_generation_id,
                agent_identity=origin_agent_identity,
            )
            if agent_id is not None and session_id is not None
            else None
        ),
        run_id=run_id,
        binding_id=binding_id,
        retry_at=retry_at,
        recovery_notice=recovery_notice,
        recovery_bot_id=recovery_bot_id,
        recovery_token_env_var=recovery_token_env_var,
        retry_keyboard=json.loads(retry_keyboard_json) if retry_keyboard_json is not None else None,
    )
