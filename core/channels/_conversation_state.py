"""Conversation ownership, saved selections and navigation in ChannelStateStore."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from types import EllipsisType

from core.channels._access_state import _registered_self_user_id
from core.channels._conversation_routing import (
    ConversationOwner,
    ConversationSwitch,
    _anchor_session_id,
)
from core.channels.adapter import ConversationSelection
from core.channels.config import (
    ChannelError,
    _normalize_channel_id,
)
from core.database import Database
from core.sessions import new_session_id
from core.utils.timestamps import utc_now_timestamp

_CONVERSATION_KINDS = frozenset({"direct", "group"})


class _ConversationState:
    _database: Database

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
