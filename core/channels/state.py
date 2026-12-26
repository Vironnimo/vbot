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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import EllipsisType
from typing import Any

from core.channels._access_state import (
    _NO_ACCESS_ROLES,
    _access_projection,
    _AccessRoles,
    _load_all_roles,
    _load_channel_roles,
    _load_member_tools,
    _registered_self_user_id,
)
from core.channels._conversation_routing import (
    ConversationOwner,
    ConversationSwitch,
    _anchor_session_id,
    _conversation_anchor,
)
from core.channels._email_state import EmailMailState
from core.channels._member_tools import DEFAULT_MEMBER_TOOLS, normalize_member_tools
from core.channels._state_schema import DATABASE_NAME, channel_database_spec
from core.channels._telegram_inbox import TelegramInbox, offset_cutoff, write_offset
from core.channels._telegram_messages import telegram_binding_target
from core.channels._whatsapp_state import WhatsAppAccountState
from core.channels.adapter import (
    ConversationSelection,
    InboundClaim,
    PendingReply,
    ReplyPlanFacts,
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
from core.chat.messages import GroupRole
from core.config_validation import JsonObject
from core.database import Database, canonical_database_path, open_database
from core.sessions import new_session_id
from core.tools.availability import ToolAccess
from core.utils.logging import get_logger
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

# A reply still owed after this long, for example while its Channel was disabled,
# no longer fits the conversation and is dropped instead of sent.
PENDING_REPLY_RETENTION_SECONDS = 7 * 24 * 3600

RUN_BUTTON_RETENTION = timedelta(days=30)
RETENTION_BATCH_SIZE = 256

_LOGGER = get_logger("channels.state")

_CONVERSATION_KINDS = frozenset({"direct", "group"})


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


class ChannelStateStore:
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

    def conversation_owner(self, channel_id: str) -> ConversationOwner | None:
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT conversation_agent_id, conversation_agent_identity, conversation_account "
                "FROM channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        return ConversationOwner(*row) if row is not None and row[0] is not None else None

    def needs_conversation_adoption(self, channel_id: str) -> bool:
        """Only legacy registrations can have active anchors without a generation."""
        with self._database.read() as connection:
            return not connection.execute(
                "SELECT conversations_pinned FROM channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()[0]

    def claim_conversations(
        self,
        channel_id: str,
        owner: ConversationOwner,
        *,
        legacy: tuple[dict[str, str], dict[str, tuple[str, str]]] | None = None,
    ) -> None:
        """Bind the owner and any pre-upgrade selections before opening the Channel."""

        def claim(connection: sqlite3.Connection) -> None:
            connection.execute(
                "UPDATE channels SET conversation_agent_id = ?, conversation_agent_identity = ?, "
                "conversation_account = ? WHERE channel_id = ? AND conversation_agent_id IS NULL",
                (owner.agent_id, owner.identity, owner.account, channel_id),
            )
            if (
                legacy is None
                or not connection.execute(
                    "UPDATE channels SET conversations_pinned = 1 "
                    "WHERE channel_id = ? AND conversations_pinned = 0",
                    (channel_id,),
                ).rowcount
            ):
                return
            generations, anchors = legacy
            now = utc_now_timestamp()
            connection.executemany(
                "INSERT INTO channel_conversations "
                "(channel_id, conversation_id, conversation_kind, "
                "active_generation_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (channel_id, conversation_id) DO NOTHING",
                (
                    (channel_id, key, kind, generations[target], now)
                    for key, (kind, target) in anchors.items()
                ),
            )
            pointers = connection.execute(
                "SELECT conversation_id, active_session_id FROM channel_conversations "
                "WHERE channel_id = ? AND active_generation_id IS NULL",
                (channel_id,),
            ).fetchall()
            connection.executemany(
                "UPDATE channel_conversations SET active_generation_id = ? "
                "WHERE channel_id = ? AND conversation_id = ?",
                (
                    (generation, channel_id, key)
                    for key, target in pointers
                    if (generation := generations.get(target or _anchor_session_id(key)))
                ),
            )
            connection.execute(
                "UPDATE channel_pending_replies SET conversation_account = ? WHERE channel_id = ?",
                (owner.account, channel_id),
            )

        self._database.write(claim)

    def clear_agent_routes(
        self,
        channel_id: str,
        keep_agent_ids: Sequence[str] = (),
        *,
        switch: ConversationSwitch | None = None,
    ) -> Callable[[], None]:
        """Exchange conversation selections and revoke obsolete delivery routes.

        Buttons and sent-message routes of *keep_agent_ids*, the Agents that still
        reach the Channel after it, stay; legacy buttons without an origin Agent
        followed the old main Agent and go. Platform access, receipts and the
        polling watermark still belong to the same platform account and stay
        intact. Existing owed replies carry their own original Agent and Session,
        independently of these routes. The returned rollback restores only the
        conversation pointers if the previous Agent's config is reinstated.
        """
        normalized_id = _normalize_channel_id(channel_id)
        kept = tuple(sorted(set(keep_agent_ids)))
        # Selects the Agents whose routes go: all of them, or all but the kept ones.
        removed = f"NOT IN ({', '.join('?' * len(kept))})" if kept else "IS NOT NULL"

        installed_at = utc_now_timestamp()

        def clear(
            connection: sqlite3.Connection,
        ) -> list[tuple[str, str, str | None, str | None, str]]:
            _registered_self_user_id(connection, normalized_id)
            pointers = connection.execute(
                "DELETE FROM channel_conversations WHERE channel_id = ? "
                "RETURNING conversation_id, conversation_kind, active_session_id, "
                "active_generation_id, updated_at",
                (normalized_id,),
            ).fetchall()
            if switch is not None:
                _switch_conversations(connection, normalized_id, switch, pointers, installed_at)
            connection.execute(
                "DELETE FROM channel_run_buttons WHERE channel_id = ? "
                f"AND (origin_agent_id IS NULL OR origin_agent_id {removed})",
                (normalized_id, *kept),
            )
            connection.execute(
                "DELETE FROM channel_telegram_outbound "
                f"WHERE channel_id = ? AND agent_id {removed}",
                (normalized_id, *kept),
            )

            return pointers

        pointers = self._database.write(clear)

        def restore_pointers() -> None:
            if not pointers and switch is None:
                return

            def restore(connection: sqlite3.Connection) -> None:
                # Do not replace navigation recorded after the reset.
                if switch is not None:
                    connection.execute(
                        "DELETE FROM channel_conversations WHERE channel_id = ? AND updated_at = ?",
                        (normalized_id, installed_at),
                    )
                    _set_conversation_owner(connection, normalized_id, switch.previous)
                connection.executemany(
                    "INSERT INTO channel_conversations "
                    "(channel_id, conversation_id, conversation_kind, active_session_id, "
                    "active_generation_id, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (channel_id, conversation_id) DO NOTHING",
                    ((normalized_id, *row) for row in pointers),
                )

            self._database.write(restore)

        return restore_pointers

    def unregister(self, channel_id: str) -> None:
        """Delete a Channel and every state row it owns in one transaction."""
        normalized_id = _normalize_channel_id(channel_id)

        def unregister(connection: sqlite3.Connection) -> None:
            _freeze_observations(connection, normalized_id)
            connection.execute("DELETE FROM channels WHERE channel_id = ?", (normalized_id,))

        with self._access_lock:
            self._database.write(unregister)
            self._install_roles(normalized_id, None)

    # -- Group access ---------------------------------------------------------------

    async def snapshot_participant_role(
        self,
        channel_id: str,
        access_scope_id: str,
        user_id: str,
        display_name: str,
    ) -> GroupRole:
        """Record one seen participant and return its role."""
        role, _policy = await self.snapshot_participant_access(
            channel_id, access_scope_id, user_id, display_name
        )
        return role

    async def snapshot_participant_access(
        self, channel_id: str, access_scope_id: str, user_id: str, display_name: str
    ) -> tuple[GroupRole, ToolAccess]:
        """Freeze sender role and effective member ceiling in one admission transaction."""
        normalized_id = _normalize_channel_id(channel_id)
        scope_id = _normalize_platform_access_id(access_scope_id, "access_scope_id")
        normalized_user_id = _normalize_platform_access_id(user_id, "user_id")
        normalized_display_name = (
            display_name.strip() if isinstance(display_name, str) else normalized_user_id
        ) or normalized_user_id
        seen_at = utc_now_timestamp()

        def snapshot(connection: sqlite3.Connection) -> tuple[GroupRole, ToolAccess]:
            current_scope_id = self._roles.get(normalized_id, _NO_ACCESS_ROLES).current_scope(
                scope_id
            )
            self_user_id = _registered_self_user_id(connection, normalized_id)
            connection.execute(
                "INSERT INTO channel_participants "
                "(channel_id, access_scope_id, user_id, display_name, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (channel_id, access_scope_id, user_id) DO UPDATE SET "
                "display_name = excluded.display_name, last_seen_at = excluded.last_seen_at",
                (
                    normalized_id,
                    current_scope_id,
                    normalized_user_id,
                    normalized_display_name,
                    seen_at,
                ),
            )
            policies = _load_member_tools(connection, normalized_id, current_scope_id)
            policy = policies.get(current_scope_id, policies.get("", DEFAULT_MEMBER_TOOLS))
            if normalized_user_id == self_user_id:
                return "admin", policy
            admin = connection.execute(
                "SELECT 1 FROM channel_admins "
                "WHERE channel_id = ? AND access_scope_id = ? AND user_id = ?",
                (normalized_id, current_scope_id, normalized_user_id),
            ).fetchone()
            return ("admin" if admin is not None else "member"), policy

        def record() -> tuple[GroupRole, ToolAccess]:
            with self._access_lock:
                return self._database.write(snapshot)

        return await self._database.run_async(record)

    def role_for(self, channel_id: str, access_scope_id: str, user_id: str) -> GroupRole:
        """Resolve the current role from the in-memory index without storage I/O."""
        normalized_id = _normalize_channel_id(channel_id)
        roles = self._roles.get(normalized_id, _NO_ACCESS_ROLES)
        return roles.role_for(
            _normalize_platform_access_id(access_scope_id, "access_scope_id"),
            _normalize_platform_access_id(user_id, "user_id"),
        )

    def member_tools_for(self, channel_id: str, access_scope_id: str) -> ToolAccess:
        """Read the effective member ceiling without storage I/O."""
        normalized_id = _normalize_channel_id(channel_id)
        roles = self._roles.get(normalized_id, _NO_ACCESS_ROLES)
        return roles.tools_for(access_scope_id)

    async def set_member_tools(
        self, channel_id: str, policy: Any, access_scope_id: str | None = None
    ) -> JsonObject:
        """Replace the Channel default or a group override; null restores inheritance."""
        normalized_id = _normalize_channel_id(channel_id)
        scope_id = (
            ""
            if access_scope_id is None
            else _normalize_platform_access_id(access_scope_id, "access_scope_id")
        )
        value = None if policy is None else normalize_member_tools(policy)

        def update(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            if value is None:
                connection.execute(
                    "DELETE FROM channel_member_tool_policies "
                    "WHERE channel_id = ? AND access_scope_id = ?",
                    (normalized_id, scope_id),
                )
            else:
                connection.execute(
                    "INSERT INTO channel_member_tool_policies (channel_id, access_scope_id, mode) "
                    "VALUES (?, ?, ?) ON CONFLICT (channel_id, access_scope_id) "
                    "DO UPDATE SET mode = excluded.mode",
                    (normalized_id, scope_id, value.mode),
                )
                connection.execute(
                    "DELETE FROM channel_member_tools WHERE channel_id = ? AND access_scope_id = ?",
                    (normalized_id, scope_id),
                )
                connection.executemany(
                    "INSERT INTO channel_member_tools (channel_id, access_scope_id, tool_name) "
                    "VALUES (?, ?, ?)",
                    [(normalized_id, scope_id, name) for name in value.allowed],
                )

        return await self._database.run_async(self._mutate_access, normalized_id, update)

    async def access_state(self, channel_id: str) -> JsonObject:
        """Return the own identity and every group's admins and seen participants."""
        normalized_id = _normalize_channel_id(channel_id)

        def read(connection: sqlite3.Connection) -> JsonObject:
            return _access_projection(connection, normalized_id)[0]

        return await self._database.read_async(read)

    async def set_self_user_id(self, channel_id: str, user_id: str) -> JsonObject:
        """Set the Channel account's own identity from its seen participants."""
        normalized_id = _normalize_channel_id(channel_id)
        normalized_user_id = _normalize_platform_access_id(user_id, "user_id")

        def update(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            seen = connection.execute(
                "SELECT 1 FROM channel_participants WHERE channel_id = ? AND user_id = ? LIMIT 1",
                (normalized_id, normalized_user_id),
            ).fetchone()
            if seen is None:
                raise ChannelConfigError(
                    f"Channel participant has not been seen: {normalized_user_id}"
                )
            connection.execute(
                "UPDATE channels SET self_user_id = ? WHERE channel_id = ?",
                (normalized_user_id, normalized_id),
            )

        return await self._database.run_async(self._mutate_access, normalized_id, update)

    async def grant_group_admin(
        self, channel_id: str, access_scope_id: str, user_id: str
    ) -> JsonObject:
        """Add one user to one group's additional admins, idempotently."""
        normalized_id = _normalize_channel_id(channel_id)
        scope_id = _normalize_platform_access_id(access_scope_id, "access_scope_id")
        normalized_user_id = _normalize_platform_access_id(user_id, "user_id")

        def grant(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            connection.execute(
                "INSERT OR IGNORE INTO channel_admins (channel_id, access_scope_id, user_id) "
                "VALUES (?, ?, ?)",
                (normalized_id, scope_id, normalized_user_id),
            )

        return await self._database.run_async(self._mutate_access, normalized_id, grant)

    async def revoke_group_admin(
        self, channel_id: str, access_scope_id: str, user_id: str
    ) -> JsonObject:
        """Remove one additional admin; the configured own identity stays admin."""
        normalized_id = _normalize_channel_id(channel_id)
        scope_id = _normalize_platform_access_id(access_scope_id, "access_scope_id")
        normalized_user_id = _normalize_platform_access_id(user_id, "user_id")

        def revoke(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            connection.execute(
                "DELETE FROM channel_admins "
                "WHERE channel_id = ? AND access_scope_id = ? AND user_id = ?",
                (normalized_id, scope_id, normalized_user_id),
            )

        return await self._database.run_async(self._mutate_access, normalized_id, revoke)

    def migrate_group_access(
        self, channel_id: str, old_access_scope_id: str, new_access_scope_id: str
    ) -> None:
        """Merge a group's admins and participants into its new scope after a platform move.

        Admins are united; for a participant seen in both scopes the newer
        sighting wins. The old scope keeps no durable state afterwards; admitted
        work follows the new scope through the in-memory access index.
        """
        normalized_id = _normalize_channel_id(channel_id)
        old_scope_id = _normalize_platform_access_id(old_access_scope_id, "old_access_scope_id")
        new_scope_id = _normalize_platform_access_id(new_access_scope_id, "new_access_scope_id")
        if old_scope_id == new_scope_id:
            return

        def migrate(connection: sqlite3.Connection) -> _AccessRoles | None:
            _normalize_legacy_telegram_bindings(connection, normalized_id, old_target=old_scope_id)
            # The live engine has bridged its active conversation. An Agent
            # away during the move must find its own selection after returning.
            old_key = _conversation_anchor(normalized_id, old_scope_id)
            new_key = _conversation_anchor(normalized_id, new_scope_id)
            connection.execute(
                "UPDATE OR IGNORE channel_agent_conversations SET conversation_id = ? "
                "WHERE channel_id = ? AND conversation_id = ? AND conversation_kind = 'group'",
                (new_key, normalized_id, old_key),
            )
            connection.execute(
                "DELETE FROM channel_agent_conversations WHERE channel_id = ? "
                "AND conversation_id = ? AND conversation_kind = 'group'",
                (normalized_id, old_key),
            )
            connection.execute(
                "UPDATE channel_run_buttons SET platform_target = ? "
                "WHERE channel_id = ? AND platform_target = ?",
                (new_scope_id, normalized_id, old_scope_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO channel_admins (channel_id, access_scope_id, user_id) "
                "SELECT channel_id, ?, user_id FROM channel_admins "
                "WHERE channel_id = ? AND access_scope_id = ?",
                (new_scope_id, normalized_id, old_scope_id),
            )
            connection.execute(
                "INSERT INTO channel_participants "
                "(channel_id, access_scope_id, user_id, display_name, last_seen_at) "
                "SELECT channel_id, ?, user_id, display_name, last_seen_at "
                "FROM channel_participants WHERE channel_id = ? AND access_scope_id = ? "
                "ON CONFLICT (channel_id, access_scope_id, user_id) DO UPDATE SET "
                "display_name = excluded.display_name, last_seen_at = excluded.last_seen_at "
                "WHERE excluded.last_seen_at > channel_participants.last_seen_at",
                (new_scope_id, normalized_id, old_scope_id),
            )
            # A destination override wins intact if both scopes already have one.
            target = connection.execute(
                "SELECT 1 FROM channel_member_tool_policies "
                "WHERE channel_id = ? AND access_scope_id = ?",
                (normalized_id, new_scope_id),
            ).fetchone()
            if target is None:
                connection.execute(
                    "INSERT INTO channel_member_tool_policies (channel_id, access_scope_id, mode) "
                    "SELECT channel_id, ?, mode FROM channel_member_tool_policies "
                    "WHERE channel_id = ? AND access_scope_id = ?",
                    (new_scope_id, normalized_id, old_scope_id),
                )
                connection.execute(
                    "INSERT INTO channel_member_tools (channel_id, access_scope_id, tool_name) "
                    "SELECT channel_id, ?, tool_name FROM channel_member_tools "
                    "WHERE channel_id = ? AND access_scope_id = ?",
                    (new_scope_id, normalized_id, old_scope_id),
                )
            for table in ("channel_admins", "channel_participants", "channel_member_tool_policies"):
                connection.execute(
                    f"DELETE FROM {table} WHERE channel_id = ? AND access_scope_id = ?",
                    (normalized_id, old_scope_id),
                )
            return _load_channel_roles(connection, normalized_id)

        with self._access_lock:
            previous = self._roles.get(normalized_id, _NO_ACCESS_ROLES)
            if old_scope_id in previous.scope_redirects:
                return
            roles = self._database.write(migrate)
            redirects = {
                key: new_scope_id if target == old_scope_id else target
                for key, target in previous.scope_redirects.items()
                if key != new_scope_id
            }
            redirects[old_scope_id] = new_scope_id
            if roles is not None:
                roles = replace(roles, scope_redirects=redirects)
            # Publish redirects and policy/role facts as one immutable snapshot.
            self._install_roles(normalized_id, roles, preserve_redirects=False)

    def _mutate_access(
        self,
        channel_id: str,
        mutation: Callable[[sqlite3.Connection], None],
    ) -> JsonObject:
        def mutate(connection: sqlite3.Connection) -> tuple[JsonObject, _AccessRoles]:
            mutation(connection)
            return _access_projection(connection, channel_id)

        with self._access_lock:
            projection, roles = self._database.write(mutate)
            self._install_roles(channel_id, roles)
        return projection

    def _install_roles(
        self, channel_id: str, roles: _AccessRoles | None, *, preserve_redirects: bool = True
    ) -> None:
        updated = dict(self._roles)
        if roles is None:
            updated.pop(channel_id, None)
        else:
            if preserve_redirects:
                roles = replace(
                    roles, scope_redirects=updated.get(channel_id, _NO_ACCESS_ROLES).scope_redirects
                )
            updated[channel_id] = roles
        self._roles = updated

    # -- Conversation routing -------------------------------------------------------

    def active_session_id(self, channel_id: str, conversation_id: str) -> str | None:
        """Return the Session a conversation currently routes to, if it was moved."""
        return self.conversation_selection(channel_id, conversation_id)[0]

    def conversation_selection(
        self, channel_id: str, conversation_id: str
    ) -> ConversationSelection:
        """Return the current pointer and the generation required for a resumed selection."""
        normalized_id = _normalize_channel_id(channel_id)
        with self._database.read() as connection:
            return _conversation_selection(connection, normalized_id, conversation_id)

    def point_conversation(
        self,
        channel_id: str,
        conversation_id: str,
        conversation_kind: str,
        session_id: str | None,
        *,
        expected_previous: ConversationSelection | EllipsisType = ...,
        generation_id: str | None = None,
    ) -> ConversationSelection:
        """Read the previous pointer and redirect it if the caller's expectation still holds."""
        normalized_id = _normalize_channel_id(channel_id)
        if conversation_kind not in _CONVERSATION_KINDS:
            raise ChannelError(f"Unknown Channel conversation kind: {conversation_kind}")
        updated_at = utc_now_timestamp()

        def point(connection: sqlite3.Connection) -> ConversationSelection:
            _registered_self_user_id(connection, normalized_id)
            previous = _conversation_selection(connection, normalized_id, conversation_id)
            if expected_previous is not ... and previous != expected_previous:
                return previous
            connection.execute(
                "INSERT INTO channel_conversations "
                "(channel_id, conversation_id, conversation_kind, active_session_id, "
                "active_generation_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (channel_id, conversation_id) DO UPDATE SET "
                "conversation_kind = excluded.conversation_kind, "
                "active_session_id = excluded.active_session_id, "
                "active_generation_id = excluded.active_generation_id, "
                "updated_at = excluded.updated_at",
                (
                    normalized_id,
                    conversation_id,
                    conversation_kind,
                    session_id,
                    generation_id,
                    updated_at,
                ),
            )
            return previous

        return self._database.write(point)

    def restore_conversation_pointer(
        self,
        channel_id: str,
        conversation_id: str,
        previous: ConversationSelection,
        *,
        expected_session_id: str,
    ) -> None:
        """Undo one pointer change unless later navigation replaced it."""
        normalized_id = _normalize_channel_id(channel_id)
        updated_at = utc_now_timestamp()

        def restore(connection: sqlite3.Connection) -> None:
            connection.execute(
                "UPDATE channel_conversations SET active_session_id = ?, "
                "active_generation_id = ?, updated_at = ? "
                "WHERE channel_id = ? AND conversation_id = ? AND active_session_id = ?",
                (
                    *previous,
                    updated_at,
                    normalized_id,
                    conversation_id,
                    expected_session_id,
                ),
            )

        self._database.write(restore)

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

    # -- Pending replies ---------------------------------------------------------------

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

        return self._database.write(owe)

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
                "(SELECT conversation_account FROM channels WHERE channel_id = ?)",
                (sending_at, normalized_id, reply_id, cutoff, normalized_id),
            ).rowcount
            if claimed:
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
                "retry_at, recovery_notice, recovery_bot_id, origin_generation_id, "
                "origin_agent_identity, recovery_token_env_var "
                "FROM channel_pending_replies "
                f"WHERE {where} ORDER BY created_at, reply_id",
                args,
            ).fetchall()
            return [_pending_reply(normalized_id, tuple(row)) for row in rows], dropped

        return self._database.write(take)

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


def _conversation_selection(
    connection: sqlite3.Connection, channel_id: str, key: str
) -> ConversationSelection:
    # A long peer key from an earlier version may only be known by the
    # shortened Session id. Explicit navigation under the real key wins.
    for candidate in dict.fromkeys((key, _anchor_session_id(key))):
        row = connection.execute(
            "SELECT active_session_id, active_generation_id FROM channel_conversations "
            "WHERE channel_id = ? AND conversation_id = ?",
            (channel_id, candidate),
        ).fetchone()
        if row is not None:
            return row[0], row[1]
    return None, None


def _set_conversation_owner(
    connection: sqlite3.Connection, channel_id: str, owner: ConversationOwner
) -> None:
    connection.execute(
        "UPDATE channels SET conversation_agent_id = ?, conversation_agent_identity = ?, "
        "conversation_account = ? WHERE channel_id = ?",
        (owner.agent_id, owner.identity, owner.account, channel_id),
    )


def _freeze_observations(connection: sqlite3.Connection, channel_id: str) -> None:
    # Accepted Notes outlive the Channel, but must never follow the incoming
    # account's pointer. Their admission generation remains authoritative.
    connection.execute(
        "UPDATE channel_observation_inbox SET routed = 1 WHERE channel_id = ? AND routed = 0",
        (channel_id,),
    )


def _switch_conversations(
    connection: sqlite3.Connection,
    channel_id: str,
    switch: ConversationSwitch,
    pointers: Sequence[tuple[str, str, str | None, str | None, str]],
    now: str,
) -> None:
    """Save this Agent's latest choices and install only the next Agent's own ones."""
    _freeze_observations(connection, channel_id)
    previous, current = switch.previous, switch.current
    owner = (channel_id, previous.agent_id, previous.identity or "", previous.account or "")
    connection.execute(
        "DELETE FROM channel_agent_conversations WHERE channel_id = ? AND agent_id = ? "
        "AND agent_identity = ? AND account = ?",
        owner,
    )
    choices: dict[str, tuple[str, str | None, str | None, str]] = {}
    for key, kind, active, generation, updated_at in pointers:
        if active is not None or generation is not None:
            # Never infer the generation from whatever now occupies the address.
            target = active or _anchor_session_id(key)
            choices[key] = (kind, target, generation, updated_at)
    if not previous.verified:
        # Keep only a record that the deterministic anchor is unsafe to reuse.
        choices = {key: (choice[0], None, None, now) for key, choice in choices.items()}
    connection.executemany(
        "INSERT INTO channel_agent_conversations "
        "(channel_id, agent_id, agent_identity, account, conversation_id, conversation_kind, "
        "session_id, generation_id, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ((*owner, key, *choice) for key, choice in choices.items()),
    )

    # The same slug may have belonged to a different Agent or account before.
    # In that case even the deterministic anchor can name a different history.
    selected: dict[str, tuple[str, str, str | None]] = {}
    for key, kind, session_id, generation, identity, account in connection.execute(
        "SELECT conversation_id, conversation_kind, session_id, generation_id, "
        "agent_identity, account "
        "FROM channel_agent_conversations WHERE channel_id = ? AND agent_id = ?",
        (channel_id, current.agent_id),
    ):
        if (
            current.verified
            and session_id is not None
            and identity == current.identity
            and account == current.account
            and switch.returning.get(session_id) == generation
        ):
            # A missing target with no generation can still be a pending /new.
            selected[key] = (kind, session_id, generation)
        elif key not in selected:
            selected[key] = (kind, new_session_id(), None)
    connection.executemany(
        "INSERT INTO channel_conversations "
        "(channel_id, conversation_id, conversation_kind, active_session_id, "
        "active_generation_id, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ((channel_id, key, *choice, now) for key, choice in selected.items()),
    )
    _set_conversation_owner(connection, channel_id, current)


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


def _normalize_legacy_telegram_bindings(
    connection: sqlite3.Connection,
    channel_id: str,
    *,
    binding_ids: set[str] | None = None,
    old_target: str | None = None,
) -> None:
    """Repair old decimal spellings only where a Telegram binding is about to be used."""
    query = (
        "SELECT binding_id, platform_target, thread_id FROM channel_run_buttons "
        "JOIN channels USING (channel_id) WHERE channel_id = ? AND platform = 'telegram' "
        "AND (platform_target != CAST(CAST(platform_target AS INTEGER) AS TEXT) "
        "OR thread_id != CAST(CAST(thread_id AS INTEGER) AS TEXT))"
    )
    # CAST only screens candidates. The platform parser decides identity;
    # SQLite alone would accept malformed values such as '7not-a-topic'.
    args = [channel_id]
    if binding_ids is not None:
        query += " AND binding_id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(sorted(binding_ids)))
    for row_id, raw_chat, raw_topic in connection.execute(query, args).fetchall():
        try:
            chat, topic = telegram_binding_target(raw_chat, raw_topic)
        except ChannelConfigError:
            continue
        if (old_target is None or chat == old_target) and (chat, topic) != (raw_chat, raw_topic):
            connection.execute(
                "UPDATE channel_run_buttons SET platform_target = ?, thread_id = ? "
                "WHERE channel_id = ? AND binding_id = ?",
                (chat, topic, channel_id, row_id),
            )


def _run_button_binding(
    connection: sqlite3.Connection, channel_id: str, binding_id: str
) -> RunButtonBinding | None:
    row = connection.execute(
        "SELECT platform_target, thread_id, origin_session_id, button_data_json, created_at, "
        "consumed_at, origin_agent_id, origin_generation_id, bot_id, origin_agent_identity "
        "FROM channel_run_buttons WHERE channel_id = ? AND binding_id = ?",
        (channel_id, binding_id),
    ).fetchone()
    if row is None:
        return None
    (
        platform_target,
        thread_id,
        origin_session_id,
        button_data_json,
        created_at,
        consumed_at,
        origin_agent_id,
        origin_generation_id,
        bot_id,
        origin_agent_identity,
    ) = row
    button_data = json.loads(button_data_json)
    if not all(isinstance(item, str) for item in button_data):
        raise ChannelError(f"Run-button binding {binding_id!r} has invalid button data")
    return RunButtonBinding(
        id=binding_id,
        platform_target=platform_target,
        thread_id=thread_id,
        origin_session_id=origin_session_id,
        original_button_data=tuple(button_data),
        created_at=created_at,
        consumed=consumed_at is not None,
        origin_agent_id=origin_agent_id,
        origin_generation_id=origin_generation_id,
        bot_id=bot_id,
        origin_agent_identity=origin_agent_identity,
    )


def _normalize_platform_access_id(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ChannelConfigError(f"{field_name} must be a non-empty string")
    return value.strip()


__all__ = ["RECEIVED_MESSAGE_WINDOW", "ChannelStateStore"]
