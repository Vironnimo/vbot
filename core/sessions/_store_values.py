"""Session row lookup, addresses and validation of stored values."""
# ruff: noqa: E501

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from core.chat.errors import ChatSessionError
from core.sessions._store_visibility import _CHAT_NOTIFICATION_POLICY_SQL
from core.sessions.errors import (
    SessionNotFoundError,
    SessionStoreCorruptError,
)
from core.utils.ids import new_id
from core.utils.timestamps import canonical_timestamp

if TYPE_CHECKING:
    from core.sessions._types import SessionAddress


_LOGGER = logging.getLogger("vbot.sessions")


JsonObject = dict[str, Any]

# Run keys escape the store as Schedule read markers. Generation 1 uses a
# plain INTEGER PRIMARY KEY, so preserve its high-water mark before a cascade
# can remove the highest row. Both admission and detachment allocate above it.
RUN_KEY_HIGH_WATER = (
    "MAX(COALESCE((SELECT MAX(run_key) FROM runs), 0), "
    "COALESCE((SELECT CAST(value AS INTEGER) FROM store_meta WHERE key = 'run_key_floor'), 0))"
)


# The Session columns every state read selects. Metadata reads also join the fork parent.
_SESSION_STATE_COLUMNS = f"""
    s.session_key, s.generation_id, s.project_id, s.agent_id, s.session_id, s.state,
    s.created_at, s.archived_at, s.next_seq, s.history_revision, s.state_revision,
    s.cursor_floor_seq, s.cursor_floor_revision, s.last_activity_at, s.last_entry_id, s.fork_parent_key,
    s.forked_at, s.fork_point_seq, s.title, s.auto_title, s.auto_title_initialized,
    s.source_channel_id, s.platform, s.platform_conv_id, s.is_subagent,
    s.subagent_parent_id, s.subagent_parent_project_id, s.subagent_parent_agent_id,
    s.subagent_parent_session_id, s.subagent_parent_run_id,
    s.subagent_parent_tool_call_id, s.subagent_parent_tool_call_index,
    s.list_visibility_mask, s.latest_completion_run_key, s.latest_completion_status,
    s.latest_completion_at, s.read_completion_run_key, s.prompt_cache_affinity_id,
    s.seen_skills_initialized, s.compaction_policy_json, s.metadata_json, s.full_access_attachment_scope,
    s.agent_overrides_json, s.working_project_id, s.ssh_directory_json, s.subagent_parent_generation_id,
    {_CHAT_NOTIFICATION_POLICY_SQL} AS chat_notification_policy
"""
# Derived facade values: the direct fork source's address and the Run kinds.
_DERIVED_METADATA_COLUMNS = """
    fork_parent.project_id AS fork_parent_project_id,
    fork_parent.agent_id AS fork_parent_agent_id,
    fork_parent.session_id AS fork_parent_session_id,
    (SELECT json_group_array(k.run_kind) FROM session_run_kinds AS k
     WHERE k.session_key = s.session_key) AS run_kinds_json
"""


_DERIVED_METADATA_JOIN = (
    "LEFT JOIN sessions AS fork_parent ON fork_parent.session_key = s.fork_parent_key"
)


# Subagent parent fields in facade order, each with its column.
_SUBAGENT_PARENT_FIELDS = (
    ("id", "subagent_parent_id"),
    ("agent_id", "subagent_parent_agent_id"),
    ("session_id", "subagent_parent_session_id"),
    ("run_id", "subagent_parent_run_id"),
    ("tool_call_id", "subagent_parent_tool_call_id"),
    ("tool_call_index", "subagent_parent_tool_call_index"),
    ("project_id", "subagent_parent_project_id"),
)


def _subagent_parent_columns(value: Any) -> tuple[Any, ...]:
    if value is None:
        return (None,) * len(_SUBAGENT_PARENT_FIELDS)
    if not isinstance(value, dict):
        raise ChatSessionError("Session metadata subagent_parent must be an object")
    known = {key for key, _column in _SUBAGENT_PARENT_FIELDS}
    unknown = set(value) - known
    if unknown:
        raise ChatSessionError(
            "Session metadata subagent_parent has unsupported fields: " + ", ".join(sorted(unknown))
        )
    columns: list[Any] = []
    for key, _column in _SUBAGENT_PARENT_FIELDS:
        field = value.get(key)
        if key == "tool_call_index":
            if field is not None and (
                isinstance(field, bool) or not isinstance(field, int) or field < 0
            ):
                raise ChatSessionError("Session subagent_parent tool_call_index is invalid")
        elif field is not None and not isinstance(field, str):
            raise ChatSessionError(f"Session subagent_parent {key} must be a string")
        columns.append(field)
    return tuple(columns)


def _subagent_parent_from_state(state: sqlite3.Row) -> JsonObject | None:
    values = {key: state[column] for key, column in _SUBAGENT_PARENT_FIELDS}
    if all(value is None for value in values.values()):
        return None
    return values


# Candidates one Message search checks before it reports an incomplete result.
_SEARCH_CANDIDATE_LIMIT = 10_000


def _json_object(value: JsonObject, name: str) -> str:
    if not isinstance(value, dict):
        raise ChatSessionError(f"{name} must be an object")
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ChatSessionError(f"{name} must be JSON-serializable") from exc


def _review_fork_of(fork: str, source: str) -> str:
    """SQL: the Session aliased ``fork`` is a review fork of the one aliased ``source``.

    The relation captures a same-scope review when it is classified. Source
    moves never reassign the review's Agent or break the source association.
    """
    return (
        f"{fork}.fork_parent_key = {source}.session_key AND "
        "EXISTS (SELECT 1 FROM session_review_forks AS review "
        f"WHERE review.session_key = {fork}.session_key "
        f"AND review.source_key = {source}.session_key)"
    )


def _key_list(keys: Sequence[int]) -> str:
    """Encode integer keys for ``IN (SELECT value FROM json_each(?))``."""
    return json.dumps([int(key) for key in keys], separators=(",", ":"))


def _json_list(values: Sequence[str]) -> str:
    """Encode text values for ``IN (SELECT value FROM json_each(?))``."""
    return json.dumps([str(value) for value in values], ensure_ascii=False, separators=(",", ":"))


def _canonical_json_payload(payload: str) -> str:
    """Normalize a stored JSON object before comparing protected configurations."""

    try:
        value = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise SessionStoreCorruptError("invalid temporary Session config") from exc
    if not isinstance(value, dict):
        raise SessionStoreCorruptError("invalid temporary Session config")
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _json_from_payload(value: str, name: str) -> JsonObject:
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError) as exc:
        raise SessionStoreCorruptError(f"invalid {name}") from exc
    if not isinstance(decoded, dict):
        raise SessionStoreCorruptError(f"invalid {name}")
    return decoded


def _json_value_from_payload(value: str, name: str, expected_type: type[Any]) -> Any:
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as exc:
        raise SessionStoreCorruptError(f"invalid {name}") from exc
    if not isinstance(decoded, expected_type):
        raise SessionStoreCorruptError(f"invalid {name}")
    return decoded


def _optional_json(value: Any, name: str, *, ascii_only: bool = False) -> str | None:
    if value is None:
        return None
    try:
        return json.dumps(value, ensure_ascii=ascii_only, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ChatSessionError(f"{name} is not JSON-serializable") from exc


def _timestamp(value: str, name: str = "timestamp") -> str:
    """Return a canonical stored timestamp, rejecting values without an offset."""
    try:
        return canonical_timestamp(value)
    except ValueError as exc:
        raise ChatSessionError(f"{name} must be an ISO 8601 timestamp with an offset") from exc


def _optional_timestamp(value: Any, name: str = "timestamp") -> str | None:
    return None if value is None else _timestamp(value, name)


def _scope(address: SessionAddress) -> tuple[str, str, str]:
    return (address.project_id or "", address.agent_id, address.session_id)


def _address(row: sqlite3.Row | Mapping[str, Any]) -> SessionAddress:
    from core.sessions._types import SessionAddress

    return SessionAddress(
        project_id=row["project_id"] or None,
        agent_id=row["agent_id"],
        session_id=row["session_id"],
    )


def _allocate_address(connection: sqlite3.Connection, scope: SessionAddress) -> SessionAddress:
    from core.sessions._types import SessionAddress

    def available(candidate: str) -> bool:
        # One probe per state: each address index is partial on its state.
        address = _scope(SessionAddress(scope.project_id, scope.agent_id, candidate))
        return (
            connection.execute(
                "SELECT 1 FROM sessions WHERE project_id = ? AND agent_id = ? "
                "AND session_id = ? AND state = 'live' "
                "UNION ALL SELECT 1 FROM sessions WHERE project_id = ? AND agent_id = ? "
                "AND session_id = ? AND state = 'archived' LIMIT 1",
                (*address, *address),
            ).fetchone()
            is None
        )

    return SessionAddress(scope.project_id, scope.agent_id, new_id("ses", claim=available))


_OWNER_MANAGED_ERROR = "This Session is managed by an Extension. Use that Extension to resume it."


def _reject_owner_managed_mutation(connection: sqlite3.Connection, state: sqlite3.Row) -> None:
    binding = connection.execute(
        "SELECT 1 FROM temporary_session_bindings WHERE session_key = ?",
        (state["session_key"],),
    ).fetchone()
    if binding is not None:
        raise ChatSessionError(_OWNER_MANAGED_ERROR)


def _reject_owner_managed_scope_mutation(
    connection: sqlite3.Connection, where: str, params: tuple[Any, ...]
) -> None:
    binding = connection.execute(
        "SELECT b.owner_name FROM temporary_session_bindings AS b "
        "JOIN sessions AS s ON s.session_key = b.session_key WHERE " + where + " LIMIT 1",
        params,
    ).fetchone()
    if binding is not None:
        raise ChatSessionError(
            f"Some of these Sessions are managed by an Extension ({binding[0]}). "
            "Delete them through that Extension, or remove the Extension, then try again."
        )


_LIVE_ADDRESS = "s.project_id = ? AND s.agent_id = ? AND s.session_id = ? AND s.state = 'live'"


def _require_live(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    columns: str = _SESSION_STATE_COLUMNS,
    expected_generation_id: str | None = None,
) -> sqlite3.Row:
    row = _find_live(connection, address, columns=columns)
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
    if expected_generation_id is not None and row["generation_id"] != expected_generation_id:
        raise SessionNotFoundError(f"session generation changed: {address.session_id}")
    return row


def _find_live(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    columns: str = _SESSION_STATE_COLUMNS,
) -> sqlite3.Row | None:
    row = connection.execute(
        f"SELECT {columns} FROM sessions AS s WHERE {_LIVE_ADDRESS}",
        _scope(address),
    ).fetchone()
    return cast(sqlite3.Row | None, row)


def _state_by_key(connection: sqlite3.Connection, session_key: int) -> sqlite3.Row:
    row = connection.execute(
        f"SELECT {_SESSION_STATE_COLUMNS} FROM sessions AS s WHERE s.session_key = ?",
        (session_key,),
    ).fetchone()
    if row is None:
        raise SessionStoreCorruptError(f"Session row disappeared: {session_key}")
    return cast(sqlite3.Row, row)


def _metadata_row(connection: sqlite3.Connection, session_key: int) -> sqlite3.Row:
    """Read one Session's metadata facade inputs, derived values included."""
    row = connection.execute(
        f"SELECT {_SESSION_STATE_COLUMNS}, {_DERIVED_METADATA_COLUMNS} FROM sessions AS s "
        f"{_DERIVED_METADATA_JOIN} WHERE s.session_key = ?",
        (session_key,),
    ).fetchone()
    if row is None:
        raise SessionStoreCorruptError(f"Session row disappeared: {session_key}")
    return cast(sqlite3.Row, row)


def _live_metadata_row(connection: sqlite3.Connection, address: SessionAddress) -> sqlite3.Row:
    row = connection.execute(
        f"SELECT {_SESSION_STATE_COLUMNS}, {_DERIVED_METADATA_COLUMNS} FROM sessions AS s "
        f"{_DERIVED_METADATA_JOIN} WHERE {_LIVE_ADDRESS}",
        _scope(address),
    ).fetchone()
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
    return cast(sqlite3.Row, row)


def _find_live_metadata_row(
    connection: sqlite3.Connection, address: SessionAddress
) -> sqlite3.Row | None:
    row = connection.execute(
        f"SELECT {_SESSION_STATE_COLUMNS}, {_DERIVED_METADATA_COLUMNS} FROM sessions AS s "
        f"{_DERIVED_METADATA_JOIN} WHERE {_LIVE_ADDRESS}",
        _scope(address),
    ).fetchone()
    return cast(sqlite3.Row | None, row)


def _touch_state(connection: sqlite3.Connection, session_key: int) -> None:
    connection.execute(
        "UPDATE sessions SET state_revision = state_revision + 1 WHERE session_key = ?",
        (session_key,),
    )


def subagent_reply_target(state: sqlite3.Row) -> str | None:
    """Return the destination to stamp on newly persisted entries of this Session."""
    if state["subagent_parent_id"] is None:
        return None
    metadata = _json_from_payload(str(state["metadata_json"]), "session metadata")
    return "user" if metadata.get("subagent_reply_target") == "user" else "parent"


def refused_approvals(value: object) -> JsonObject | None:
    """Decode a Run's refused accesses (``accesses``, ``omitted``); unreadable ones are none."""
    if value is None:
        return None
    try:
        refused = json.loads(str(value))
    except ValueError:
        return None
    if (
        not isinstance(refused, dict)
        or not isinstance(refused.get("accesses"), list)
        or not all(isinstance(item, dict) for item in refused["accesses"])
        or not isinstance(refused.get("omitted"), int)
    ):
        return None
    return {"accesses": refused["accesses"], "omitted": refused["omitted"]}


def approval_wait(value: object) -> JsonObject | None:
    """Decode a stored approval wait; an unreadable one is no reason to fail a read."""
    if value is None:
        return None
    try:
        wait = json.loads(str(value))
    except ValueError:
        return None
    return wait if isinstance(wait, dict) else None
