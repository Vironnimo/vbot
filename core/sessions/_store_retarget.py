"""Retarget Identity Agent Sessions and references and capture inherited settings."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence

from core.chat.errors import ChatSessionError
from core.permissions import PERMISSION_RULE_PARTS
from core.sessions import (
    _store_metadata,
    _store_values,
)
from core.sessions._archive_types import ARCHIVE_KIND_AGENT, ARCHIVE_KIND_SESSION
from core.sessions._store_mutations import metadata_change, rename_session_secrets_reserved
from core.sessions._types import (
    JsonObject,
    SessionIdentityReferenceUpdate,
)

_GLOBAL_AGENT_SCOPE = "s.project_id = '' AND s.agent_id = ? AND s.state = 'live'"


def _stays_archived_with_its_owner(alias: str) -> str:
    """SQL: the archived Session ``alias`` belongs to an owner that restores or deletes it.

    An archived Agent of the same id holds it in its own entry or its owner's
    private group, or an Extension manages it.
    """
    return (
        "(EXISTS (SELECT 1 FROM archive_entry_sessions AS held "
        "JOIN archive_entries AS holder ON holder.entry_key = held.entry_key "
        f"WHERE held.session_key = {alias}.session_key AND holder.kind = '{ARCHIVE_KIND_AGENT}' "
        f"AND (holder.subject_id = {alias}.agent_id OR EXISTS ("
        "SELECT 1 FROM archive_entry_trees AS tree WHERE tree.entry_key = holder.entry_key "
        f"AND tree.role = 'private_agent' AND tree.source_path = 'agents/' || {alias}.agent_id))) "
        "OR EXISTS (SELECT 1 FROM temporary_session_bindings AS managed "
        f"WHERE managed.session_key = {alias}.session_key))"
    )


def archived_identity_session(alias: str) -> str:
    """SQL: the Session ``alias`` is archived and follows a rename of its Identity Agent.

    The next parameter names the Agent. Every archived global Session of it
    follows, so its archive entry restores it to the renamed Agent, except one
    an archived Agent of the same id holds in its own entry, which that entry
    restores with that Agent, and one an Extension manages, which only the
    Extension resumes or deletes.
    """
    return (
        f"{alias}.project_id = '' AND {alias}.agent_id = ? AND {alias}.state = 'archived' "
        f"AND NOT {_stays_archived_with_its_owner(alias)}"
    )


def _renamed_session(alias: str) -> str:
    """SQL: the Session ``alias`` moves with a rename of the Identity Agent the next parameter names.

    Its live global Sessions move, and its archived ones that follow it
    (:func:`archived_identity_session`).
    """
    return (
        f"{alias}.project_id = '' AND {alias}.agent_id = ? AND ({alias}.state = 'live' "
        f"OR ({alias}.state = 'archived' AND NOT {_stays_archived_with_its_owner(alias)}))"
    )


def retarget_identity_agent(
    connection: sqlite3.Connection, old_agent_id: str, new_agent_id: str
) -> int:
    """Rename every global Session address of one Identity Agent, live and archived.

    Archived Sessions follow (:func:`archived_identity_session`), and so does the
    scope of every ``session`` archive entry of the Agent, so a restore brings
    them back to the renamed Agent. Archived generations may share an address,
    so only live addresses can collide. Returns how many archived Sessions and
    archive entries changed.
    """
    _store_values._reject_owner_managed_scope_mutation(
        connection, _GLOBAL_AGENT_SCOPE, (old_agent_id,)
    )
    # Agent Secret retargeting moves address-based grants between these ids.
    # Complete any generation-specific cleanup before either id is changed.
    if rename_session_secrets_reserved(connection, old_agent_id, new_agent_id):
        raise ChatSessionError(
            "Cannot rename this Agent while an archived Session's Secret cleanup is pending."
        )
    collision = connection.execute(
        "SELECT 1 FROM sessions AS s WHERE s.project_id = '' AND s.agent_id = ? "
        "AND s.state = 'live' AND EXISTS (SELECT 1 FROM sessions AS target "
        "WHERE target.project_id = '' AND target.agent_id = ? "
        "AND target.session_id = s.session_id AND target.state = 'live')",
        (old_agent_id, new_agent_id),
    ).fetchone()
    if collision is not None:
        raise ChatSessionError("destination Agent already has a Session with the same id")
    connection.execute(
        "UPDATE sessions SET agent_id = ?, state_revision = state_revision + 1 "
        "WHERE project_id = '' AND agent_id = ? AND state = 'live'",
        (new_agent_id, old_agent_id),
    )
    connection.execute(
        "UPDATE session_takeovers SET target_agent_id = ? "
        "WHERE target_project_id = '' AND target_agent_id = ? AND session_key IN ("
        "SELECT session_key FROM sessions WHERE project_id = '' AND agent_id = ? AND state = 'live')",
        (new_agent_id, old_agent_id, new_agent_id),
    )
    connection.execute(
        "UPDATE session_takeovers SET source_agent_id = ? "
        "WHERE source_project_id = '' AND source_agent_id = ?",
        (new_agent_id, old_agent_id),
    )
    archived = connection.execute(
        "UPDATE sessions SET agent_id = ?, state_revision = state_revision + 1 "
        "WHERE session_key IN (SELECT s.session_key FROM sessions AS s "
        f"WHERE {archived_identity_session('s')})",
        (new_agent_id, old_agent_id),
    ).rowcount
    entries = connection.execute(
        "UPDATE archive_entries SET agent_id = ? "
        "WHERE kind = ? AND project_id = '' AND agent_id = ?",
        (new_agent_id, ARCHIVE_KIND_SESSION, old_agent_id),
    ).rowcount
    # Package owners follow an Identity Agent rename, including use in other
    # Agents' Sessions. This changes old entries rather than appending new ones,
    # so invalidate existing read cursors for their own and inherited views.
    connection.execute(
        "WITH affected AS (SELECT DISTINCT session_key FROM entries "
        "WHERE skill_package_source = 'agent' AND skill_package_location = ?) "
        "UPDATE sessions SET history_revision = history_revision + 1, "
        "cursor_floor_revision = history_revision + 1, state_revision = state_revision + 1 "
        "WHERE session_key IN (SELECT session_key FROM affected UNION "
        "SELECT l.session_key FROM session_lineage AS l JOIN affected AS a "
        "ON l.ancestor_key = a.session_key)",
        (old_agent_id,),
    )
    connection.execute(
        "UPDATE entries SET skill_package_location = ? "
        "WHERE skill_package_source = 'agent' AND skill_package_location = ?",
        (new_agent_id, old_agent_id),
    )
    return int(archived) + int(entries)


# A Session with incomplete inline rules still inherits the missing parts.
# Independently archived Sessions return to the same Agent on restore.
_INHERITED_ACCESS = (
    " FROM sessions s WHERE (s.state = 'live' OR (s.state = 'archived' AND EXISTS ("
    "SELECT 1 FROM archive_entry_sessions m JOIN archive_entries e ON e.entry_key = m.entry_key "
    "WHERE m.session_key = s.session_key AND e.kind = ?))) "
    "AND NOT EXISTS (SELECT 1 FROM temporary_session_bindings t WHERE t.session_key = s.session_key) "
    "AND json_extract(s.agent_overrides_json, '$.permission_profile') IS NULL AND ("
    + " OR ".join(
        f"json_extract(s.agent_overrides_json, '$.permission_rules.{part}') IS NULL"
        for part in PERMISSION_RULE_PARTS
    )
    + ")"
)


def inherited_access_agents(connection: sqlite3.Connection) -> list[tuple[str | None, str]]:
    return [
        (project_id or None, agent_id)
        for project_id, agent_id in connection.execute(
            "SELECT DISTINCT s.project_id, s.agent_id" + _INHERITED_ACCESS, (ARCHIVE_KIND_SESSION,)
        )
    ]


def capture_missing_access(
    connection: sqlite3.Connection,
    project_id: str | None,
    agent_id: str,
    bind: Callable[[JsonObject], None],
) -> None:
    rows = connection.execute(
        "SELECT s.session_key" + _INHERITED_ACCESS + " AND s.project_id = ? AND s.agent_id = ?",
        (ARCHIVE_KIND_SESSION, project_id or "", agent_id),
    ).fetchall()
    _bind_metadata(connection, rows, bind)


def capture_missing_start_settings(
    connection: sqlite3.Connection,
    project_id: str | None,
    agent_id: str,
    bind: Callable[[JsonObject], None],
) -> None:
    """Only live, user-managed Sessions still inheriting Model or effort need a write."""
    rows = connection.execute(
        "SELECT s.session_key FROM sessions s "
        "WHERE s.state = 'live' AND s.project_id = ? AND s.agent_id = ? "
        "AND (json_extract(s.agent_overrides_json, '$.model') IS NULL "
        "OR coalesce(json_extract(s.agent_overrides_json, '$.thinking_effort'), '') = '') "
        "AND NOT EXISTS (SELECT 1 FROM temporary_session_bindings t "
        "WHERE t.session_key = s.session_key)",
        (project_id or "", agent_id),
    ).fetchall()
    _bind_metadata(connection, rows, bind)


def _bind_metadata(
    connection: sqlite3.Connection,
    rows: Sequence[sqlite3.Row],
    bind: Callable[[JsonObject], None],
) -> None:
    for (session_key,) in rows:
        row = _store_values._metadata_row(connection, session_key)
        _, _, storage = metadata_change(row, bind)
        if storage is not None:
            _store_metadata._write_metadata_storage(connection, session_key, storage)


def retarget_metadata_value(
    connection: sqlite3.Connection,
    agent_id: str,
    key: str,
    old_value: str,
    new_value: str,
    *,
    matching: Mapping[str, str] | None = None,
) -> int:
    """Give one open metadata value of an Identity Agent's global Sessions a new value.

    Live and archived Sessions change, so an archived one keeps the value through
    a restore, but only those whose ``key`` still holds ``old_value`` and whose
    ``matching`` keys hold the given values; returns their count.
    """
    conditions = {key: old_value, **(matching or {})}
    for name in conditions:
        if not name.isidentifier() or _store_metadata._is_reserved_prompt_key(name):
            raise ChatSessionError(f"Session metadata {name} cannot be retargeted")
    cursor = connection.execute(
        "UPDATE sessions SET metadata_json = json_set(metadata_json, ?, ?), "
        "state_revision = state_revision + 1 WHERE project_id = '' AND agent_id = ? "
        "AND state IN ('live', 'archived')"
        + "".join(" AND json_extract(metadata_json, ?) = ?" for _ in conditions),
        (
            f"$.{key}",
            new_value,
            agent_id,
            *(part for name, value in conditions.items() for part in (f"$.{name}", value)),
        ),
    )
    return int(cursor.rowcount)


def _write_subagent_parent(
    connection: sqlite3.Connection, session_key: int, parent: JsonObject | None
) -> None:
    columns = [column for _key, column in _store_values._SUBAGENT_PARENT_FIELDS]
    connection.execute(
        "UPDATE sessions SET "
        + ", ".join(f"{column} = ?" for column in columns)
        + ", state_revision = state_revision + 1 WHERE session_key = ?",
        (*_store_values._subagent_parent_columns(parent), session_key),
    )


def retarget_identity_agent_references(
    connection: sqlite3.Connection, old_agent_id: str, new_agent_id: str
) -> tuple[SessionIdentityReferenceUpdate, ...]:
    """Point Sub-Agent parent links at the renamed Identity Agent's moved Sessions.

    A link of a live or archived child follows its parent Session's address: it
    moves only while that Session, live or archived, is under ``new_agent_id``
    the way :func:`retarget_identity_agent` moves Sessions there, and a link
    that recorded its parent's generation moves only with that generation. Links
    to a parent that stayed behind, such as a Session an archived Agent of the
    old id holds, or that no longer exists keep their Agent id.
    """
    rows = connection.execute(
        f"SELECT {_store_values._SESSION_STATE_COLUMNS} FROM sessions AS s "
        "WHERE s.subagent_parent_project_id IS NULL "
        "AND s.subagent_parent_agent_id = ? AND EXISTS (SELECT 1 FROM sessions AS parent "
        f"WHERE {_renamed_session('parent')} "
        "AND parent.session_id = s.subagent_parent_session_id "
        "AND COALESCE(s.subagent_parent_generation_id, '') IN ('', parent.generation_id)) "
        "ORDER BY s.session_key",
        (old_agent_id, new_agent_id),
    ).fetchall()
    updates = []
    for row in rows:
        previous = _store_values._subagent_parent_from_state(row)
        assert previous is not None
        updated = {**previous, "agent_id": new_agent_id}
        _write_subagent_parent(connection, int(row["session_key"]), updated)
        updates.append(
            SessionIdentityReferenceUpdate(_store_values._address(row), previous, updated)
        )
    return tuple(updates)
