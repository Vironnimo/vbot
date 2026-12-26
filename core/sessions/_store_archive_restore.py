"""Check restore targets and return the original Session generations to live addresses."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_metadata,
    _store_mutations,
    _store_prompts,
    _store_transfers,
    _store_values,
)
from core.sessions._archive_types import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_STATE_RESTORED,
    ARCHIVE_STATE_RESTORING,
    ARCHIVE_TREE_WORKSPACE,
    ArchiveEntry,
)
from core.sessions._store_archive import (
    _facts_json,
    _merged_facts,
    _require_session_secrets_clean,
    _require_state,
)
from core.sessions._store_archive_queries import (
    _MEMBER_REVIEW_FORK,
    _facts,
    entry_by_id,
    entry_by_key,
)
from core.sessions._types import SessionAddress
from core.sessions.errors import (
    ArchiveAddressTakenError,
    ArchiveEntryNotFoundError,
    ArchiveMembersManagedError,
)

# Metadata facade keys a restore under a new id drops: the routing members of
# ``SESSION_FORK_ALWAYS_STRIP_META_KEYS``. A copy under a new id must not claim
# the Channel conversation the original address still routes.
_CHANNEL_ROUTING_KEYS = ("source_channel_id", "platform", "platform_conv_id", "last_reply_target")


def begin_restore(
    connection: sqlite3.Connection, entry_id: str, plan: Mapping[str, Any]
) -> ArchiveEntry:
    """Claim an ``archived`` entry for a restore and record its plan for recovery."""
    entry = entry_by_id(connection, entry_id)
    if entry is None:
        raise ArchiveEntryNotFoundError(entry_id)
    row = _require_state(connection, entry.entry_key, ARCHIVE_STATE_ARCHIVED)
    _require_session_secrets_clean(entry)
    connection.execute(
        "UPDATE archive_entries SET state = ?, facts_json = ? WHERE entry_key = ?",
        (
            ARCHIVE_STATE_RESTORING,
            _merged_facts(row, {"restore_plan": dict(plan)}),
            entry.entry_key,
        ),
    )
    restored = entry_by_key(connection, entry.entry_key)
    assert restored is not None
    return restored


def _member_rows(connection: sqlite3.Connection, entry_key: int) -> list[sqlite3.Row]:
    return list(
        connection.execute(
            "SELECT s.session_key, s.project_id, s.agent_id, s.session_id, "
            f"{_MEMBER_REVIEW_FORK} AS review_fork FROM archive_entry_sessions AS m "
            "JOIN sessions AS s ON s.session_key = m.session_key WHERE m.entry_key = ? "
            "ORDER BY m.session_key",
            (entry_key,),
        )
    )


def _strip_channel_routing(connection: sqlite3.Connection, session_key: int) -> None:
    row = _store_values._metadata_row(connection, session_key)
    metadata = _store_metadata._session_metadata_from_state(row)
    if not any(key in metadata for key in _CHANNEL_ROUTING_KEYS):
        return
    for key in _CHANNEL_ROUTING_KEYS:
        metadata.pop(key, None)
    storage = _store_metadata._session_metadata_storage(
        metadata, _store_metadata._derived_metadata_from_state(row)
    )
    _store_metadata._write_metadata_storage(connection, session_key, storage)


def _restore_targets(
    connection: sqlite3.Connection,
    entry_key: int,
    *,
    project_id: str | None,
    agent_id: str | None,
    session_id: str | None,
) -> tuple[list[tuple[int, SessionAddress]], tuple[SessionAddress, ...]]:
    """Each member's key and restored address, with the unavailable targets.

    A new ``session_id`` names the entry's one Session; its review forks keep theirs.
    """
    members = _member_rows(connection, entry_key)
    if session_id is not None and sum(not member["review_fork"] for member in members) != 1:
        raise ChatSessionError(
            "only an entry of one Session can be restored under a new Session id"
        )
    entry = entry_by_key(connection, entry_key)
    assert entry is not None
    targets: list[tuple[int, SessionAddress]] = []
    for member in members:
        # A review kept its learning owner when its source moved. Restoring
        # that source under another name must not move the review's owner.
        original_owner = not member["review_fork"] or (
            str(member["project_id"]) == (entry.project_id or "")
            and (entry.kind == ARCHIVE_KIND_PROJECT or str(member["agent_id"]) == entry.agent_id)
        )
        if entry.kind == ARCHIVE_KIND_AGENT:
            original_owner = (
                str(member["project_id"]) == "" and str(member["agent_id"]) == entry.agent_id
            )
        target = SessionAddress(
            project_id=(str(member["project_id"]) or None)
            if project_id is None or not original_owner
            else project_id or None,
            agent_id=str(member["agent_id"])
            if agent_id is None or not original_owner
            else agent_id,
            session_id=str(member["session_id"])
            if session_id is None or member["review_fork"]
            else session_id,
        )
        targets.append((int(member["session_key"]), target))
    seen: set[SessionAddress] = set()
    taken: list[SessionAddress] = []
    for _key, target in targets:
        if (
            target in seen
            or _store_values._find_live(connection, target) is not None
            or _store_mutations.session_secrets_reserved(
                connection, target, excluding_entry_key=entry_key
            )
        ):
            taken.append(target)
        seen.add(target)
    return targets, tuple(taken)


def taken_addresses(
    connection: sqlite3.Connection,
    entry_key: int,
    *,
    project_id: str | None = None,
    agent_id: str | None = None,
    session_id: str | None = None,
) -> tuple[SessionAddress, ...]:
    """The addresses a restore finds already held or reserved for Secret cleanup."""
    return _restore_targets(
        connection, entry_key, project_id=project_id, agent_id=agent_id, session_id=session_id
    )[1]


def unproven_parent_link_count(connection: sqlite3.Connection, entry_key: int) -> int:
    """Count children a renamed restore cannot safely reconnect to its members."""
    return int(
        connection.execute(
            "SELECT COUNT(DISTINCT child.session_key) FROM archive_entry_sessions AS m "
            "JOIN sessions AS parent ON parent.session_key = m.session_key "
            "JOIN sessions AS child ON child.subagent_parent_agent_id = parent.agent_id "
            "AND child.subagent_parent_session_id = parent.session_id "
            "AND child.subagent_parent_project_id IS NULLIF(parent.project_id, '') "
            "WHERE m.entry_key = ? AND child.subagent_parent_session_id IS NOT NULL "
            "AND (child.subagent_parent_generation_id IS NULL OR child.subagent_parent_generation_id = '')",
            (entry_key,),
        ).fetchone()[0]
    )


def commit_restore(
    connection: sqlite3.Connection,
    entry_key: int,
    *,
    project_id: str | None = None,
    agent_id: str | None = None,
    session_id: str | None = None,
    strip_channel_keys: bool = False,
) -> tuple[SessionAddress, ...]:
    """Make every member of a ``restoring`` entry live again; return their addresses.

    A given ``project_id``, ``agent_id`` or ``session_id`` replaces that part of
    every member's address (a new ``session_id`` only that of the entry's one
    Session; its review forks keep theirs). A live Session at any resulting
    address refuses the whole restore with :class:`ArchiveAddressTakenError`.
    ``strip_channel_keys`` drops the Channel routing of the members. The
    membership goes and the entry becomes ``restored``. Members an Extension
    manages refuse it with :class:`ArchiveMembersManagedError`. Proven Parent links
    and Working Project associations follow in this same transaction; reused
    public addresses and history timestamps never establish ownership.
    """
    row = _require_state(connection, entry_key, ARCHIVE_STATE_RESTORING)
    owned = connection.execute(
        "SELECT 1 FROM temporary_session_bindings WHERE session_key IN "
        "(SELECT session_key FROM archive_entry_sessions WHERE entry_key = ?) LIMIT 1",
        (entry_key,),
    ).fetchone()
    if owned is not None:
        raise ArchiveMembersManagedError(str(row["entry_id"]))
    targets, taken = _restore_targets(
        connection, entry_key, project_id=project_id, agent_id=agent_id, session_id=session_id
    )
    if taken:
        raise ArchiveAddressTakenError(str(row["entry_id"]), taken)
    for session_key, target in targets:
        original = _store_values._state_by_key(connection, session_key)
        source = _store_values._address(original)
        affinity = original["prompt_cache_affinity_id"]
        if source != target:
            if _store_transfers._same_scope(source, target):
                # The default affinity derives from the old address, as on a move.
                affinity = _store_prompts.affinity_of(original)
            # Address reuse never establishes lineage. Original children follow
            # their exact Parent generation, including children archived elsewhere.
            connection.execute(
                "UPDATE sessions SET subagent_parent_project_id = ?, subagent_parent_agent_id = ?, "
                "subagent_parent_session_id = ?, state_revision = state_revision + 1 "
                "WHERE subagent_parent_generation_id = ?",
                (
                    target.project_id,
                    target.agent_id,
                    target.session_id,
                    original["generation_id"],
                ),
            )
        connection.execute(
            "UPDATE sessions SET state = 'live', archived_at = NULL, project_id = ?, agent_id = ?, "
            "session_id = ?, prompt_cache_affinity_id = ?, state_revision = state_revision + 1 "
            "WHERE session_key = ?",
            (*_store_values._scope(target), affinity, session_key),
        )
        if strip_channel_keys and source != target:
            _strip_channel_routing(connection, session_key)
    if row["kind"] == ARCHIVE_KIND_PROJECT:
        if project_id is not None:
            connection.execute(
                "UPDATE sessions SET working_project_id = ?, state_revision = state_revision + 1 "
                "WHERE session_key IN (SELECT session_key FROM session_working_project_archives "
                "WHERE archive_id = ?)",
                (project_id, row["entry_id"]),
            )
        connection.execute(
            "DELETE FROM session_working_project_archives WHERE archive_id = ?", (row["entry_id"],)
        )
    connection.execute("DELETE FROM archive_entry_sessions WHERE entry_key = ?", (entry_key,))
    connection.execute(
        "UPDATE archive_entries SET state = ? WHERE entry_key = ?",
        (ARCHIVE_STATE_RESTORED, entry_key),
    )
    return tuple(target for _key, target in targets)


def abort_restore(
    connection: sqlite3.Connection, entry_key: int, *, returned_workspace: str | None = None
) -> None:
    """Return a ``restoring`` entry to ``archived``; its Sessions never left the archive."""
    row = connection.execute(
        "SELECT entry_id, facts_json FROM archive_entries WHERE entry_key = ? AND state = ?",
        (entry_key, ARCHIVE_STATE_RESTORING),
    ).fetchone()
    if row is None:
        return
    facts = _facts(row)
    facts.pop("restore_plan", None)
    if returned_workspace is not None:
        # Recovery left this Workspace live. No subsequent purge owns its old payload path.
        connection.execute(
            "DELETE FROM archive_entry_trees WHERE entry_key = ? AND role = ? AND path = ?",
            (entry_key, ARCHIVE_TREE_WORKSPACE, returned_workspace),
        )
        if isinstance(workspace := facts.get("workspace"), dict):
            workspace["moved"] = False
        if isinstance(folders := facts.get("user_folders"), list):
            facts["user_folders"] = [path for path in folders if path != returned_workspace]
    connection.execute(
        "UPDATE archive_entries SET state = ?, facts_json = ? WHERE entry_key = ?",
        (ARCHIVE_STATE_ARCHIVED, _facts_json(facts), entry_key),
    )


def finish_restore(connection: sqlite3.Connection, entry_key: int) -> None:
    """Delete a ``restored`` entry once its follow-up is done."""
    connection.execute(
        "DELETE FROM archive_entries WHERE entry_key = ? AND state = ?",
        (entry_key, ARCHIVE_STATE_RESTORED),
    )
