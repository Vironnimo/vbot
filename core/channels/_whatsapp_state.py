"""WhatsApp account ownership of a Channel's independent self-chat routes."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass

from core.channels.config import ChannelConfigError, ChannelNotFoundError, _normalize_channel_id
from core.database import Database
from core.utils.ids import new_id


@dataclass(frozen=True, slots=True)
class WhatsAppBinding:
    """A ready route, or the source version needed to confirm a pending choice."""

    route: str | None = None
    source: str | None = None
    legacy: bool = False


class WhatsAppAccountState:
    def __init__(self, database: Database) -> None:
        self._database = database

    def active_route(self, channel_id: str) -> str | None:
        """Return the last confirmed account's route, including while it is offline."""
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT route FROM channel_whatsapp_routes WHERE channel_id = ? "
                "AND active_version IS NOT NULL AND account_key IS NOT NULL",
                (_normalize_channel_id(channel_id),),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def connect(
        self, channel_id: str, account_key: str, *, legacy_state: bool = False
    ) -> WhatsAppBinding:
        """Resume a known account, bind an unused Channel, or offer the transfer source."""
        return self._select(channel_id, account_key, legacy_state=legacy_state)

    def choose(
        self, channel_id: str, account_key: str, source: str, choice: str
    ) -> WhatsAppBinding:
        """Commit a separate route or transfer precisely the route offered to this account."""
        if choice not in {"separate", "transfer"}:
            raise ChannelConfigError("Choose a separate WhatsApp conversation or a transfer")
        return self._select(channel_id, account_key, source=source, choice=choice)

    def _select(
        self,
        channel_id: str,
        account_key: str,
        *,
        legacy_state: bool = False,
        source: str | None = None,
        choice: str | None = None,
    ) -> WhatsAppBinding:
        channel_id = _normalize_channel_id(channel_id)
        if not re.fullmatch(r"[0-9a-f]{64}", account_key):
            raise ChannelConfigError("WhatsApp did not establish its linked account")

        def select(connection: sqlite3.Connection) -> WhatsAppBinding:
            platform = connection.execute(
                "SELECT platform FROM channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if platform is None:
                raise ChannelNotFoundError(f"Channel not found: {channel_id}")
            if platform[0] != "whatsapp":
                raise ChannelConfigError("This operation requires a WhatsApp Channel")
            active = connection.execute(
                "SELECT route, account_key, active_version FROM channel_whatsapp_routes "
                "WHERE channel_id = ? AND active_version IS NOT NULL",
                (channel_id,),
            ).fetchone()
            if active is None:
                if choice is not None:
                    raise _stale_choice()
                if not legacy_state and not _has_earlier_state(connection, channel_id):
                    return WhatsAppBinding(route=_new_route(connection, channel_id, account_key))
                version = new_id("wap")
                connection.execute(
                    "INSERT INTO channel_whatsapp_routes (channel_id, route, active_version) "
                    "VALUES (?, 'self', ?)",
                    (channel_id, version),
                )
                active = ("self", None, version)

            known = connection.execute(
                "SELECT route FROM channel_whatsapp_routes "
                "WHERE channel_id = ? AND account_key = ?",
                (channel_id, account_key),
            ).fetchone()
            if known is not None:
                if choice is not None:
                    raise _stale_choice()
                route = str(known[0])
                if route != active[0]:
                    _activate(connection, channel_id, route, account_key)
                return WhatsAppBinding(route=route)

            # An unclaimed pre-upgrade conversation remains available after
            # choosing a separate route and takes priority until explicitly adopted.
            legacy = (
                connection.execute(
                    "SELECT 1 FROM channel_whatsapp_routes "
                    "WHERE channel_id = ? AND route = 'self' AND account_key IS NULL",
                    (channel_id,),
                ).fetchone()
                is not None
            )
            version = hashlib.sha256(f"{active[2]}:{account_key}".encode("ascii")).hexdigest()
            if choice is None:
                return WhatsAppBinding(source=version, legacy=legacy)
            if source != version:
                raise _stale_choice()
            if choice == "separate":
                _deactivate(connection, channel_id)
                return WhatsAppBinding(route=_new_route(connection, channel_id, account_key))
            route = "self" if legacy else str(active[0])
            _activate(connection, channel_id, route, account_key)
            return WhatsAppBinding(route=route)

        return self._database.write(select)


def _has_earlier_state(connection: sqlite3.Connection, channel_id: str) -> bool:
    # Restored Channels can have durable conversation state even when the
    # bridge-side delivery file is absent. Called only before their first binding.
    return bool(
        connection.execute(
            "SELECT EXISTS(SELECT 1 FROM channel_conversations WHERE channel_id = ?) "
            "OR EXISTS(SELECT 1 FROM channel_pending_replies WHERE channel_id = ?) "
            "OR EXISTS(SELECT 1 FROM channel_received WHERE channel_id = ?)",
            (channel_id, channel_id, channel_id),
        ).fetchone()[0]
    )


def _new_route(connection: sqlite3.Connection, channel_id: str, account_key: str) -> str:
    def claim(route: str) -> bool:
        return (
            connection.execute(
                "INSERT INTO channel_whatsapp_routes "
                "(channel_id, route, account_key, active_version) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (channel_id, route) DO NOTHING",
                (channel_id, route, account_key, new_id("wap")),
            ).rowcount
            == 1
        )

    return new_id("wa", claim=claim)


def _deactivate(connection: sqlite3.Connection, channel_id: str) -> None:
    connection.execute(
        "UPDATE channel_whatsapp_routes SET active_version = NULL "
        "WHERE channel_id = ? AND active_version IS NOT NULL",
        (channel_id,),
    )


def _activate(
    connection: sqlite3.Connection, channel_id: str, route: str, account_key: str
) -> None:
    _deactivate(connection, channel_id)
    connection.execute(
        "UPDATE channel_whatsapp_routes SET account_key = ?, active_version = ? "
        "WHERE channel_id = ? AND route = ?",
        (account_key, new_id("wap"), channel_id, route),
    )


def _stale_choice() -> ChannelConfigError:
    return ChannelConfigError("WhatsApp account selection changed. Refresh the pairing status.")
