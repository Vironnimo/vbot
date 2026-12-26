"""Group access mutations, role indexes and SQL projections inside ChannelStateStore."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from core.channels._conversation_routing import _conversation_anchor
from core.channels._member_tools import DEFAULT_MEMBER_TOOLS, normalize_member_tools
from core.channels._run_button_bindings import _normalize_legacy_telegram_bindings
from core.channels.config import (
    ChannelConfigError,
    ChannelNotFoundError,
    _normalize_channel_id,
)
from core.chat.messages import GroupRole
from core.config_validation import JsonObject
from core.database import Database
from core.tools.availability import ToolAccess
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp

_LOGGER = get_logger("channels.state")
_INVALID_POLICIES = LoggedConditions()


@dataclass(frozen=True)
class _AccessRoles:
    """One Channel's own identity and additional admins, as ``role_for`` reads them."""

    self_user_id: str | None
    admins: frozenset[tuple[str, str]]
    member_tools: Mapping[str, ToolAccess] = field(default_factory=dict)
    scope_redirects: Mapping[str, str] = field(default_factory=dict)

    def current_scope(self, scope_id: str) -> str:
        return self.scope_redirects.get(scope_id, scope_id)

    def tools_for(self, scope_id: str) -> ToolAccess:
        return self.member_tools.get(
            self.current_scope(scope_id), self.member_tools.get("", DEFAULT_MEMBER_TOOLS)
        )

    def role_for(self, access_scope_id: str, user_id: str) -> GroupRole:
        if (
            user_id == self.self_user_id
            or (self.current_scope(access_scope_id), user_id) in self.admins
        ):
            return "admin"
        return "member"


_NO_ACCESS_ROLES = _AccessRoles(self_user_id=None, admins=frozenset())


def _registered_self_user_id(connection: sqlite3.Connection, channel_id: str) -> str | None:
    row = connection.execute(
        "SELECT self_user_id FROM channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    if row is None:
        raise ChannelNotFoundError(f"Channel not found: {channel_id}")
    return None if row[0] is None else str(row[0])


def _load_all_roles(connection: sqlite3.Connection) -> dict[str, _AccessRoles]:
    self_ids = {
        str(channel_id): self_user_id
        for channel_id, self_user_id in connection.execute(
            "SELECT channel_id, self_user_id FROM channels"
        )
    }
    admins: dict[str, set[tuple[str, str]]] = {channel_id: set() for channel_id in self_ids}
    for channel_id, access_scope_id, user_id in connection.execute(
        "SELECT channel_id, access_scope_id, user_id FROM channel_admins"
    ):
        admins.setdefault(str(channel_id), set()).add((str(access_scope_id), str(user_id)))
    return {
        channel_id: _AccessRoles(
            self_user_id=self_ids.get(channel_id),
            admins=frozenset(admins[channel_id]),
            member_tools=_load_member_tools(connection, channel_id),
        )
        for channel_id in admins
    }


def _load_channel_roles(connection: sqlite3.Connection, channel_id: str) -> _AccessRoles | None:
    row = connection.execute(
        "SELECT self_user_id FROM channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    if row is None:
        return None
    admins = frozenset(
        (str(access_scope_id), str(user_id))
        for access_scope_id, user_id in connection.execute(
            "SELECT access_scope_id, user_id FROM channel_admins WHERE channel_id = ?",
            (channel_id,),
        )
    )
    return _AccessRoles(
        self_user_id=row[0], admins=admins, member_tools=_load_member_tools(connection, channel_id)
    )


def _load_member_tools(
    connection: sqlite3.Connection, channel_id: str, scope_id: str | None = None
) -> dict[str, ToolAccess]:
    restriction = (
        "" if scope_id is None else " AND (p.access_scope_id = '' OR p.access_scope_id = ?)"
    )
    parameters = (channel_id,) if scope_id is None else (channel_id, scope_id)
    rows = connection.execute(
        "SELECT p.access_scope_id, p.mode, t.tool_name FROM channel_member_tool_policies p "
        "LEFT JOIN channel_member_tools t ON t.channel_id = p.channel_id "
        "AND t.access_scope_id = p.access_scope_id WHERE p.channel_id = ?"
        + restriction
        + " ORDER BY p.access_scope_id, t.tool_name",
        parameters,
    )
    modes: dict[str, str] = {}
    names: dict[str, list[str]] = {}
    for scope, mode, name in rows:
        modes[scope] = mode
        if name is not None:
            names.setdefault(scope, []).append(name)
    policies = {}
    for scope, mode in modes.items():
        value: JsonObject = {"mode": mode}
        if mode == "selected":
            value["allowed"] = names.get(scope, [])
        try:
            policies[scope] = normalize_member_tools(value)
        except ChannelConfigError:
            # An unreadable ceiling must never fall back to a broader inherited one.
            policies[scope] = ToolAccess(mode="none")
            if _INVALID_POLICIES.started((channel_id, scope)):
                _LOGGER.warning(
                    "Invalid stored member Tool policy disabled member Tools (channel=%s)",
                    channel_id,
                )
        else:
            if _INVALID_POLICIES.ended((channel_id, scope)):
                _LOGGER.info("Stored member Tool policy recovered (channel=%s)", channel_id)
    return policies


def _access_projection(
    connection: sqlite3.Connection, channel_id: str
) -> tuple[JsonObject, _AccessRoles]:
    self_user_id = _registered_self_user_id(connection, channel_id)
    admins: dict[str, set[str]] = {}
    for access_scope_id, user_id in connection.execute(
        "SELECT access_scope_id, user_id FROM channel_admins WHERE channel_id = ?",
        (channel_id,),
    ):
        admins.setdefault(str(access_scope_id), set()).add(str(user_id))
    participants: dict[str, list[tuple[str, str, str]]] = {}
    for access_scope_id, user_id, display_name, last_seen_at in connection.execute(
        "SELECT access_scope_id, user_id, display_name, last_seen_at "
        "FROM channel_participants WHERE channel_id = ? ORDER BY access_scope_id, user_id",
        (channel_id,),
    ):
        participants.setdefault(str(access_scope_id), []).append(
            (str(user_id), str(display_name), str(last_seen_at))
        )
    policies = _load_member_tools(connection, channel_id)
    roles = _AccessRoles(
        self_user_id=self_user_id,
        member_tools=policies,
        admins=frozenset(
            (access_scope_id, user_id)
            for access_scope_id, user_ids in admins.items()
            for user_id in user_ids
        ),
    )
    groups: list[JsonObject] = []
    for access_scope_id in sorted((set(admins) | set(participants) | set(policies)) - {""}):
        admin_ids = set(admins.get(access_scope_id, ()))
        if self_user_id is not None:
            admin_ids.add(self_user_id)
        groups.append(
            {
                "access_scope_id": access_scope_id,
                "member_tools": policies[access_scope_id].to_dict()
                if access_scope_id in policies
                else None,
                "effective_member_tools": roles.tools_for(access_scope_id).to_dict(),
                "admin_user_ids": sorted(admin_ids),
                "participants": [
                    {
                        "user_id": user_id,
                        "display_name": display_name,
                        "last_seen_at": last_seen_at,
                        "role": roles.role_for(access_scope_id, user_id),
                    }
                    for user_id, display_name, last_seen_at in participants.get(access_scope_id, ())
                ],
            }
        )
    projection: JsonObject = {
        "channel_id": channel_id,
        "self_user_id": self_user_id,
        "member_tools": roles.tools_for("").to_dict(),
        "groups": groups,
    }
    return projection, roles


class _GroupAccess:
    """Mutations publish a single immutable index under the registry's access lock."""

    _database: Database
    _access_lock: threading.Lock
    _roles: dict[str, _AccessRoles]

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


def _normalize_platform_access_id(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ChannelConfigError(f"{field_name} must be a non-empty string")
    return value.strip()
