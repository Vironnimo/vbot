"""Session rows, the metadata facade, scope and value validation."""
# ruff: noqa: E501

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from core.chat.errors import ChatSessionError
from core.sessions.errors import (
    SessionNotFoundError,
    SessionStoreCorruptError,
)
from core.utils.ids import new_id
from core.utils.timestamps import canonical_timestamp

if TYPE_CHECKING:
    from core.sessions._types import SessionAddress


_LOGGER = logging.getLogger("vbot.sessions")
_DESCRIPTOR_SOURCE_BATCH_SIZE = 900
JsonObject = dict[str, Any]

# Run keys escape the store as Schedule read markers. Generation 1 uses a
# plain INTEGER PRIMARY KEY, so preserve its high-water mark before a cascade
# can remove the highest row. Both admission and detachment allocate above it.
RUN_KEY_HIGH_WATER = (
    "MAX(COALESCE((SELECT MAX(run_key) FROM runs), 0), "
    "COALESCE((SELECT CAST(value AS INTEGER) FROM store_meta WHERE key = 'run_key_floor'), 0))"
)

# Chat History display sources. Copied Runs retain a label but have neither
# notification records nor Accessor receipts of their own. The caller aliases the Run r.
RUN_HISTORY_SCHEDULE_ID = (
    "COALESCE(r.history_schedule_id, (SELECT n.schedule_id FROM run_notifications AS n "
    "WHERE n.run_key = r.run_key))"
)
RUN_HISTORY_TASK_INPUT_ID = (
    "COALESCE(r.history_task_input_id, "
    "(SELECT json_extract(s.metadata_json, '$.input_source_id') "
    "FROM session_accessor_inputs AS i JOIN sessions AS s ON s.session_key = i.session_key "
    "WHERE i.session_key = r.session_key AND i.run_key = r.run_key AND i.state = 'started' "
    "AND substr(i.input_id, 1, instr(i.input_id, ':') - 1) "
    "= json_extract(s.metadata_json, '$.input_source_id')))"
)

_LIST_VISIBILITY_SUBAGENT_SESSION = 1 << 0
_LIST_VISIBILITY_BACKGROUND = 1 << 1
_LIST_VISIBILITY_CRON = 1 << 2
_LIST_VISIBILITY_MEMORY_REFLECTION = 1 << 3
_LIST_VISIBILITY_SKILL_REFLECTION = 1 << 4
_LIST_VISIBILITY_REFLECTION = 1 << 5
_LIST_VISIBILITY_VALID_RUN_KINDS = 1 << 6
_LIST_VISIBILITY_USER_FACING = 1 << 7
_LIST_VISIBILITY_SUBAGENT_RUN_KIND = 1 << 8
_LIST_VISIBILITY_SUBAGENT_PARENT = 1 << 9
# A Session with a Librarian Run: never recalled. Listed only in the built-in
# Librarian's scope; elsewhere it is a pass Session of an earlier vBot, which ran
# passes in a hidden Session of the curated Agent.
_LIST_VISIBILITY_LIBRARIAN = 1 << 10
# A Session with a Live Run: never recalled, listed only in the scope of a
# built-in Agent of a Live call.
_LIST_VISIBILITY_LIVE = 1 << 11

# Ephemeral Sessions can be opened by address, but their results never ask
# for attention in Chat. The partial expiry index in schema.py uses this bit.
_LIST_VISIBILITY_EPHEMERAL = 1 << 12
_NON_EPHEMERAL_SESSION_SQL = f"(s.list_visibility_mask & {_LIST_VISIBILITY_EPHEMERAL}) = 0"
_CHAT_NOTIFICATION_POLICY_SQL = (
    f"CASE WHEN {_NON_EPHEMERAL_SESSION_SQL} THEN s.notification_policy ELSE 'muted' END"
)

# The Session columns every state read selects; metadata facade reads add the
# derived values in ``_SESSION_METADATA_SQL``.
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
# Counters use the source's policy; local read state remains independent.
_CHAT_NOTIFICATION_WHERE = f"""
    n.session_key = s.session_key AND n.schedule_id IS NULL
    AND n.eligible = 1 AND n.is_read = 0 AND {_NON_EPHEMERAL_SESSION_SQL}
    AND (s.notification_policy = 'all' OR
         (s.notification_policy = 'errors' AND r.status IN ('failed', 'interrupted')))
"""
_HAS_CHAT_RESULTS = """EXISTS (
    SELECT 1 FROM run_notifications AS n INDEXED BY run_notifications_session_chat_eligible
    WHERE n.session_key = s.session_key AND n.schedule_id IS NULL AND n.eligible = 1)"""
_HAS_SCHEDULE_RUNS = """EXISTS (
    SELECT 1 FROM run_notifications AS n INDEXED BY run_notifications_session_schedule
    WHERE n.session_key = s.session_key AND n.schedule_id IS NOT NULL)"""
# Chat selection is independent of notification eligibility. A background
# Session stays in its original category, but joins personal conversations
# when the user writes there. Check accepted carriers before admission and
# the Session's own history afterwards. Forked entries and peer messages do
# not count. A queued Task uses its credential namespace even before admission.
_CHANNEL_SQL = (
    "(COALESCE(TRIM(s.platform), '') <> '' AND COALESCE(TRIM(s.platform_conv_id), '') <> '')"
)
_SUBAGENT_SQL = f"(s.list_visibility_mask & {_LIST_VISIBILITY_SUBAGENT_SESSION | _LIST_VISIBILITY_SUBAGENT_PARENT | _LIST_VISIBILITY_SUBAGENT_RUN_KIND}) != 0"
_AUTOMATION_SQL = f"""((s.list_visibility_mask & {_LIST_VISIBILITY_CRON}) != 0
    OR {_HAS_SCHEDULE_RUNS}
    OR json_type(s.metadata_json, '$.input_source_id') IS 'text'
    OR EXISTS (SELECT 1 FROM session_run_kinds AS k
               WHERE k.session_key = s.session_key AND k.run_kind = 'calendar'))"""
_PENDING_PERSONAL_INPUT = """EXISTS (
    SELECT 1 FROM session_accessor_inputs AS i
    JOIN session_accessor_input_carriers AS c ON c.input_key = i.input_key
    WHERE i.session_key = s.session_key AND i.state IN ('queued', 'started')
    AND substr(i.input_id, 1, instr(i.input_id, ':') - 1)
        IS NOT json_extract(s.metadata_json, '$.input_source_id')
    AND json_extract(c.message_json, '$.sender.kind') IS NOT 'session'
    AND json_extract(c.message_json, '$.input_origin') IS NOT 'extension')"""
# A Cron fire and a Parent's delegation both write a User entry. Some
# imported histories label every Run "user" but preserve the actual kinds
# on the Session. A second delegated input can also be from the Parent.
_OWN_PERSONAL_INPUT = f"""EXISTS (
    SELECT 1 FROM entries AS e INDEXED BY entries_by_role
    JOIN runs AS r ON r.run_key = e.run_key
    WHERE e.session_key = s.session_key AND e.role = 'user' AND r.inherited = 0
    AND e.subagent_reply_target IS NOT 'parent'
    AND NOT EXISTS (SELECT 1 FROM user_entry_senders AS sender
                    WHERE sender.entry_key = e.entry_key AND sender.source_kind = 'session')
    AND NOT EXISTS (SELECT 1 FROM user_entry_origins AS origin
                    WHERE origin.entry_key = e.entry_key AND origin.input_origin = 'extension')
    AND (
        (r.run_kind = 'user' AND {RUN_HISTORY_SCHEDULE_ID} IS NULL AND {RUN_HISTORY_TASK_INPUT_ID} IS NULL
            AND EXISTS (SELECT 1 FROM session_run_kinds k
                        WHERE k.session_key = s.session_key AND k.run_kind = 'user'))
        OR (r.run_kind IN ('cron', 'calendar', 'session_message')
            AND EXISTS (SELECT 1 FROM entries AS first
                        WHERE first.run_key = r.run_key AND first.role = 'user' AND first.seq < e.seq))
        OR (r.run_kind = 'subagent' AND e.subagent_reply_target = 'user')
        OR (r.run_kind IN ('subagent', 'system', 'reflection', 'memory_reflection', 'skill_reflection')
            AND EXISTS (SELECT 1 FROM session_accessor_inputs AS steer
                        WHERE steer.run_key = r.run_key AND steer.state = 'steered'))
    ))"""
_HAS_PERSONAL_INPUT = f"""(json_type(s.metadata_json, '$.user_steered') IS 'true'
    OR {_PENDING_PERSONAL_INPUT} OR {_OWN_PERSONAL_INPUT})"""
_PERSONAL_CHAT_SQL = f"""(CASE
    WHEN NOT {_NON_EPHEMERAL_SESSION_SQL} OR {_CHANNEL_SQL} THEN 0
    WHEN {_SUBAGENT_SQL} OR (s.list_visibility_mask & {_LIST_VISIBILITY_REFLECTION}) != 0
         OR {_AUTOMATION_SQL}
    THEN {_HAS_PERSONAL_INPUT}
    ELSE 1 END)"""
_COMPLETION_ACTIVITY_JOIN = f"""
    LEFT JOIN runs AS latest ON latest.run_key = s.latest_completion_run_key
    LEFT JOIN runs AS notification ON notification.run_key = (
      SELECT n.run_key FROM run_notifications AS n JOIN runs AS r ON r.run_key = n.run_key
      WHERE {_CHAT_NOTIFICATION_WHERE} ORDER BY n.run_key DESC LIMIT 1)
    LEFT JOIN runs AS unread ON unread.run_key = (
      SELECT n.run_key FROM run_notifications AS n
      WHERE n.session_key = s.session_key AND n.eligible = 1 AND n.is_read = 0
      ORDER BY n.run_key DESC LIMIT 1)
"""
_COMPLETION_ACTIVITY_COLUMNS = f"""
    latest.run_id AS latest_completion_run_id,
    notification.run_id AS notification_run_id, notification.status AS notification_run_status,
    notification.completed_at AS notification_run_at,
    unread.run_id AS local_unread_run_id, unread.status AS local_unread_run_status,
    unread.completed_at AS local_unread_run_at,
    s.notification_policy,
    {_PERSONAL_CHAT_SQL} AS is_personal_chat,
    {_HAS_CHAT_RESULTS} AS has_chat_results,
    {_HAS_SCHEDULE_RUNS} AS has_schedule_runs,
    s.generation_id AS notification_generation_id,
    s.state_revision AS notification_revision,
    (SELECT COUNT(*) FROM run_notifications AS n JOIN runs AS r ON r.run_key = n.run_key
     WHERE {_CHAT_NOTIFICATION_WHERE}) AS notification_count,
    (SELECT COUNT(*) FROM run_notifications AS n
     WHERE n.session_key = s.session_key AND n.eligible = 1 AND n.is_read = 0) AS local_unread_count
"""
_DERIVED_METADATA_JOIN = (
    "LEFT JOIN sessions AS fork_parent ON fork_parent.session_key = s.fork_parent_key"
)
_SESSION_LIST_JOINS = f"{_DERIVED_METADATA_JOIN} {_COMPLETION_ACTIVITY_JOIN}"
_SESSION_LIST_COLUMNS = f"""
    s.session_key,
    s.project_id,
    s.agent_id,
    s.session_id,
    s.created_at,
    s.last_activity_at,
    s.title,
    s.auto_title,
    s.source_channel_id,
    s.platform,
    s.platform_conv_id,
    s.is_subagent,
    s.subagent_parent_id,
    s.subagent_parent_project_id,
    s.subagent_parent_agent_id,
    s.subagent_parent_session_id,
    s.subagent_parent_run_id,
    s.subagent_parent_tool_call_id,
    s.subagent_parent_tool_call_index,
    s.forked_at,
    s.fork_point_seq,
    fork_parent.state AS fork_parent_state,
    s.compaction_policy_json,
    s.agent_overrides_json,
    s.working_project_id, s.ssh_directory_json,
    s.pinned_at,
    s.latest_completion_status,
    s.metadata_json -> '$.goal' AS goal_json,
    json_extract(s.metadata_json, '$.fast_mode') AS fast_mode,
    CASE WHEN s.agent_id = 'live-voice' AND s.project_id = '' THEN (
      SELECT backend.session_id FROM sessions AS backend INDEXED BY sessions_live_backend_voice_order
      WHERE backend.state = 'live' AND backend.project_id = ''
        AND backend.agent_id = 'live-backend'
        AND json_extract(backend.metadata_json, '$.live_voice_session_id') IS NOT NULL
        AND CAST(json_extract(backend.metadata_json, '$.live_voice_session_id') AS TEXT) = s.session_id
      ORDER BY backend.last_activity_at DESC, backend.session_id LIMIT 1
    ) END AS live_backend_session_id,
    {_COMPLETION_ACTIVITY_COLUMNS},
    {_DERIVED_METADATA_COLUMNS}
"""
_SESSION_LIST_BACKGROUND_KINDS = (
    "cron",
    "reflection",
    "memory_reflection",
    "skill_reflection",
    "librarian",
)
_RECALL_VALID_RUN_KINDS = (
    "user",
    "session_message",
    "channel",
    "calendar",
    "cron",
    "reflection",
    "memory_reflection",
    "skill_reflection",
    "librarian",
    "live",
    "subagent",
    "system",
)
_RECALL_REFLECTION_RUN_KINDS = (
    "reflection",
    "memory_reflection",
    "skill_reflection",
)
_REFLECTION_RUN_KINDS_SQL = (
    "(" + ", ".join(f"'{kind}'" for kind in _RECALL_REFLECTION_RUN_KINDS) + ")"
)
_RECALL_USER_FACING_RUN_KINDS = ("user", "session_message", "channel", "cron", "calendar")
# Summary values a Session list may add on request, by name.
_SUMMARY_METADATA_COLUMNS = {
    "execution": "s.metadata_json -> '$.execution'",
    # The plan the Agent keeps with update_plan (owner: ``core/tools/update_plan.py``).
    "plan": "s.metadata_json -> '$.plan'",
    "generation_id": "json_quote(s.generation_id)",
    "seen_skills": (
        "CASE WHEN s.seen_skills_initialized = 1 THEN "
        "(SELECT json_group_array(k.skill_name) FROM (SELECT skill_name FROM session_seen_skills "
        "WHERE session_key = s.session_key ORDER BY skill_name) AS k) END"
    ),
}
# Metadata facade keys stored in dedicated columns.
_TITLE_KEYS = ("title", "auto_title")
_CHANNEL_KEYS = ("source_channel_id", "platform", "platform_conv_id")
_AUTO_TITLE_INITIALIZED_KEY = "auto_title_initialized"
_SUBAGENT_FLAG_KEY = "is_subagent_session"
_SUBAGENT_PARENT_KEY = "subagent_parent"
_EPHEMERAL_KEY = "ephemeral"
_COMPACTION_POLICY_KEY = "compaction_policy"
_AGENT_OVERRIDES_KEY = "agent_overrides"
# Facade keys derived from relations or fixed at creation; a write may repeat
# but never change them.
_FORK_SOURCE_KEY = "fork_source"
_RUN_KINDS_KEY = "run_kinds"
_WORKING_PROJECT_KEY = "working_project_id"
_SSH_DIRECTORY_KEY = "ssh_directory"
_MANAGED_KEYS = (_FORK_SOURCE_KEY, _RUN_KINDS_KEY, _WORKING_PROJECT_KEY, _SSH_DIRECTORY_KEY)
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
# Prompt state has dedicated Session APIs and never enters open metadata.
_PROMPT_STATE_KEYS = frozenset({"seen_skills", "prompt_cache_affinity_id"})
_PROMPT_PIN_KEY_PREFIX = "pinned_"
# Column names a metadata write assigns, in ``_MetadataStorage.columns`` order.
_METADATA_WRITE_COLUMNS = (
    "title",
    "auto_title",
    "auto_title_initialized",
    "source_channel_id",
    "platform",
    "platform_conv_id",
    "is_subagent",
    *(column for _key, column in _SUBAGENT_PARENT_FIELDS),
    "compaction_policy_json",
    "agent_overrides_json",
    "metadata_json",
    "list_visibility_mask",
)


@dataclass(frozen=True)
class _MetadataStorage:
    """The persisted form of one metadata facade value."""

    columns: tuple[Any, ...]


def _session_list_visibility_mask(metadata: JsonObject) -> int:
    mask = 0
    if metadata.get(_SUBAGENT_FLAG_KEY) is True:
        mask |= _LIST_VISIBILITY_SUBAGENT_SESSION
    if isinstance(metadata.get(_SUBAGENT_PARENT_KEY), dict):
        mask |= _LIST_VISIBILITY_SUBAGENT_PARENT
    if metadata.get(_EPHEMERAL_KEY) is True:
        mask |= _LIST_VISIBILITY_EPHEMERAL

    run_kinds = metadata.get(_RUN_KINDS_KEY)
    valid_run_kinds = (
        isinstance(run_kinds, list)
        and bool(run_kinds)
        and all(isinstance(kind, str) and kind in _RECALL_VALID_RUN_KINDS for kind in run_kinds)
    )
    if not valid_run_kinds:
        return mask
    mask |= _LIST_VISIBILITY_VALID_RUN_KINDS
    kinds = set(cast(list[str], run_kinds))
    if kinds & set(_RECALL_REFLECTION_RUN_KINDS):
        mask |= _LIST_VISIBILITY_REFLECTION
    if kinds & set(_RECALL_USER_FACING_RUN_KINDS):
        mask |= _LIST_VISIBILITY_USER_FACING
    if "cron" in kinds:
        mask |= _LIST_VISIBILITY_CRON
    if "memory_reflection" in kinds:
        mask |= _LIST_VISIBILITY_MEMORY_REFLECTION
    if "skill_reflection" in kinds:
        mask |= _LIST_VISIBILITY_SKILL_REFLECTION
    if "reflection" in kinds:
        mask |= _LIST_VISIBILITY_REFLECTION
    if "subagent" in kinds:
        mask |= _LIST_VISIBILITY_SUBAGENT_RUN_KIND
    if "librarian" in kinds:
        mask |= _LIST_VISIBILITY_LIBRARIAN
    if "live" in kinds:
        mask |= _LIST_VISIBILITY_LIVE

    platform = metadata.get("platform")
    platform_conversation = metadata.get("platform_conv_id")
    is_channel = (
        isinstance(platform, str)
        and bool(platform.strip())
        and isinstance(platform_conversation, str)
        and bool(platform_conversation.strip())
    )
    if not is_channel and kinds <= set(_SESSION_LIST_BACKGROUND_KINDS):
        mask |= _LIST_VISIBILITY_BACKGROUND
    return mask


def _is_reserved_prompt_key(key: str) -> bool:
    return key in _PROMPT_STATE_KEYS or key.startswith(_PROMPT_PIN_KEY_PREFIX)


def _optional_text_value(metadata: JsonObject, key: str) -> str | None:
    value = metadata.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ChatSessionError(f"Session metadata {key} must be a string")
    return value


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


def _session_metadata_storage(metadata: JsonObject, derived: JsonObject) -> _MetadataStorage:
    """Split the metadata facade into its columns and the open metadata object.

    *derived* holds the current managed values (``fork_source``, ``run_kinds``
    and ``working_project_id``); a write may repeat them but not change them.
    Prompt state keys are rejected: they have dedicated Session APIs.
    """
    if not isinstance(metadata, dict):
        raise ChatSessionError("session metadata must be an object")
    residual = dict(metadata)
    for key in _MANAGED_KEYS:
        if key in residual and residual.pop(key) != derived.get(key):
            raise ChatSessionError(f"Session metadata {key} is managed by Sessions")
    reserved = sorted(key for key in residual if _is_reserved_prompt_key(key))
    if reserved:
        raise ChatSessionError(
            "Session prompt state has dedicated APIs, not metadata: " + ", ".join(reserved)
        )
    titles = tuple(_optional_text_value(residual, key) for key in _TITLE_KEYS)
    channels = tuple(_optional_text_value(residual, key) for key in _CHANNEL_KEYS)
    initialized = residual.get(_AUTO_TITLE_INITIALIZED_KEY)
    if initialized is not None and not isinstance(initialized, bool):
        raise ChatSessionError("Session metadata auto_title_initialized must be a boolean")
    subagent = residual.get(_SUBAGENT_FLAG_KEY)
    if subagent is not None and not isinstance(subagent, bool):
        raise ChatSessionError("Session metadata is_subagent_session must be a boolean")
    ephemeral = residual.get(_EPHEMERAL_KEY)
    if ephemeral is not None and not isinstance(ephemeral, bool):
        raise ChatSessionError("Session metadata ephemeral must be a boolean")
    parent = _subagent_parent_columns(residual.get(_SUBAGENT_PARENT_KEY))
    policy = residual.get(_COMPACTION_POLICY_KEY)
    if policy is not None and not isinstance(policy, dict):
        raise ChatSessionError("Session metadata compaction_policy must be an object")
    overrides = residual.get(_AGENT_OVERRIDES_KEY)
    if overrides is not None and not isinstance(overrides, dict):
        raise ChatSessionError("Session metadata agent_overrides must be an object")
    for key in (
        *_TITLE_KEYS,
        *_CHANNEL_KEYS,
        _AUTO_TITLE_INITIALIZED_KEY,
        _SUBAGENT_FLAG_KEY,
        _SUBAGENT_PARENT_KEY,
        _COMPACTION_POLICY_KEY,
        _AGENT_OVERRIDES_KEY,
    ):
        residual.pop(key, None)
    visibility = dict(metadata)
    visibility[_RUN_KINDS_KEY] = derived.get(_RUN_KINDS_KEY)
    return _MetadataStorage(
        (
            *titles,
            int(initialized is True),
            *channels,
            int(subagent is True),
            *parent,
            None if policy is None else _json_object(policy, "compaction policy"),
            None if not overrides else _json_object(overrides, "agent overrides"),
            _json_object(residual, "session metadata"),
            _session_list_visibility_mask(visibility),
        )
    )


def is_side_chat(state: sqlite3.Row) -> bool:
    """The fork retains its marker even if the source generation is deleted."""
    return (
        state["fork_point_seq"] is not None
        and json.loads(state["metadata_json"]).get("side_chat") is True
    )


def title_source_floor(state: sqlite3.Row) -> int:
    """Side chats take their title from their own conversation."""
    return int(state["fork_point_seq"]) if is_side_chat(state) else 0


def _working_project_from_state(state: sqlite3.Row) -> str | None:
    """Return the Project one Session row works in: its address Project, else its own."""
    if state["project_id"]:
        return str(state["project_id"])
    value = state["working_project_id"]
    return None if value is None else str(value)


def _derived_metadata_from_state(state: sqlite3.Row) -> JsonObject:
    """Return the managed facade values of one metadata row."""
    derived: JsonObject = {}
    working_project_id = _working_project_from_state(state)
    if working_project_id is not None:
        derived[_WORKING_PROJECT_KEY] = working_project_id
    if state["ssh_directory_json"] is not None:
        derived[_SSH_DIRECTORY_KEY] = _json_from_payload(
            state["ssh_directory_json"], "Session SSH directory"
        )
    if state["fork_parent_session_id"] is not None:
        derived[_FORK_SOURCE_KEY] = {
            "agent_id": str(state["fork_parent_agent_id"]),
            "session_id": str(state["fork_parent_session_id"]),
            "project_id": str(state["fork_parent_project_id"]) or None,
            "forked_at": str(state["forked_at"]),
        }
    run_kinds = _json_value_from_payload(
        str(state["run_kinds_json"] or "[]"), "Session run kinds", list
    )
    if run_kinds:
        derived[_RUN_KINDS_KEY] = sorted(run_kinds)
    return derived


def _session_metadata_from_state(state: sqlite3.Row) -> JsonObject:
    """Build the metadata facade from one row of ``_SESSION_METADATA_SQL``."""
    metadata = _json_from_payload(str(state["metadata_json"]), "session metadata")
    for key in _TITLE_KEYS + _CHANNEL_KEYS:
        if state[key] is not None:
            metadata[key] = str(state[key])
    if state["auto_title_initialized"]:
        metadata[_AUTO_TITLE_INITIALIZED_KEY] = True
    if state["is_subagent"]:
        metadata[_SUBAGENT_FLAG_KEY] = True
    parent = _subagent_parent_from_state(state)
    if parent is not None:
        metadata[_SUBAGENT_PARENT_KEY] = parent
    if state["compaction_policy_json"] is not None:
        metadata[_COMPACTION_POLICY_KEY] = _json_from_payload(
            str(state["compaction_policy_json"]), "Session compaction policy"
        )
    if state["agent_overrides_json"] is not None:
        metadata[_AGENT_OVERRIDES_KEY] = _json_from_payload(
            str(state["agent_overrides_json"]), "Session agent overrides"
        )
    metadata.pop(_SSH_DIRECTORY_KEY, None)
    metadata.update(_derived_metadata_from_state(state))
    return metadata


def _subagent_parent_from_state(state: sqlite3.Row) -> JsonObject | None:
    values = {key: state[column] for key, column in _SUBAGENT_PARENT_FIELDS}
    if all(value is None for value in values.values()):
        return None
    return values


_TEMPORARY_AGENT_SQL = "json_extract(b.config_json, '$.identity_agent') IS NULL"


def capture_temporary_origins(
    connection: sqlite3.Connection, *, child_key: int | None = None
) -> None:
    """Remember proven self-delegation independently of the group's lifetime.

    A new Parent link can attach an existing subtree. The migration starts
    from all surviving bindings instead. Never infer origin from an Agent id.
    """
    if child_key is None:
        seeds = f"""
            SELECT c.session_key, c.generation_id, p.generation_id, p.project_id, p.agent_id
            FROM temporary_session_bindings AS b
            JOIN sessions AS p ON p.session_key = b.session_key
            JOIN sessions AS c ON c.subagent_parent_generation_id = p.generation_id
                AND c.project_id = p.project_id AND c.agent_id = p.agent_id
            WHERE {_TEMPORARY_AGENT_SQL}
        """
    else:
        seeds = f"""
            SELECT c.session_key, c.generation_id, COALESCE(o.root_generation_id, p.generation_id),
                   p.project_id, p.agent_id
            FROM sessions AS c
            JOIN sessions AS p ON p.generation_id = c.subagent_parent_generation_id
                AND c.project_id = p.project_id AND c.agent_id = p.agent_id
            LEFT JOIN temporary_session_bindings AS b ON b.session_key = p.session_key
            LEFT JOIN temporary_session_origins AS o ON o.session_key = p.session_key
                AND o.project_id = p.project_id AND o.agent_id = p.agent_id
            WHERE c.session_key = ? AND (o.session_key IS NOT NULL
                OR (b.session_key IS NOT NULL AND {_TEMPORARY_AGENT_SQL}))
        """
    connection.execute(
        f"""WITH RECURSIVE delegated(session_key, generation_id, root_id, project_id, agent_id) AS (
            {seeds}
            UNION
            SELECT c.session_key, c.generation_id, p.root_id, p.project_id, p.agent_id
            FROM delegated AS p
            JOIN sessions AS c ON c.subagent_parent_generation_id = p.generation_id
                AND c.project_id = p.project_id AND c.agent_id = p.agent_id
        )
        INSERT OR IGNORE INTO temporary_session_origins
            (session_key, root_generation_id, project_id, agent_id)
        SELECT session_key, root_id, project_id, agent_id FROM delegated""",
        () if child_key is None else (child_key,),
    )


# Live temporary Agents own a whole scope. Once archived or purged, only
# the exact generations proven to have originated there stay hidden in it.
_EXCLUDE_OWNER_MANAGED_SQL = f"""(
    s.session_key NOT IN (SELECT session_key FROM temporary_session_bindings)
    AND NOT EXISTS (
        SELECT 1 FROM temporary_session_origins AS o WHERE o.session_key = s.session_key
            AND o.project_id = s.project_id AND o.agent_id = s.agent_id
    )
    AND s.session_key NOT IN (
        WITH participants AS MATERIALIZED (
            SELECT p.project_id, p.agent_id
            FROM temporary_session_bindings AS b
            CROSS JOIN sessions AS p ON p.session_key = b.session_key
            WHERE p.state = 'live' AND CASE WHEN EXISTS (
                SELECT 1 FROM sessions AS other
                WHERE other.state = 'live' AND other.project_id = p.project_id
                    AND other.agent_id = p.agent_id AND other.session_key != p.session_key
            ) THEN {_TEMPORARY_AGENT_SQL} END
        )
        SELECT peer.session_key FROM participants AS p
        CROSS JOIN sessions AS peer ON peer.project_id = p.project_id AND peer.agent_id = p.agent_id
        WHERE peer.state = 'live'
    )
)"""


def _session_list_listable_sql() -> str:
    """Return the ``sessions AS s`` predicate no Session list filter can lift.

    Ephemeral Sessions, a built-in Agent's kinds outside its own scope and the
    Sessions of Extension-managed temporary Agents are never listed, pinned or not.
    """
    from core.agents import LIBRARIAN_AGENT_ID, LIVE_BACKEND_AGENT_ID, LIVE_VOICE_AGENT_ID

    return (
        f"{_NON_EPHEMERAL_SESSION_SQL} AND "
        f"((s.list_visibility_mask & {_LIST_VISIBILITY_LIBRARIAN}) = 0 OR "
        f"(s.project_id = '' AND s.agent_id = '{LIBRARIAN_AGENT_ID}')) AND "
        f"((s.list_visibility_mask & {_LIST_VISIBILITY_LIVE}) = 0 OR (s.project_id = '' AND "
        f"s.agent_id IN ('{LIVE_VOICE_AGENT_ID}', '{LIVE_BACKEND_AGENT_ID}'))) AND "
        f"{_EXCLUDE_OWNER_MANAGED_SQL}"
    )


def _session_list_visibility_sql(
    *,
    include_subagents: bool,
    include_memory_reflections: bool,
    include_skill_reflections: bool,
    include_cron: bool,
    include_channels: bool,
) -> tuple[str, list[Any]]:
    """Return the ``sessions AS s`` predicate of one Session-list filter set."""
    categories = (
        include_subagents,
        include_memory_reflections,
        include_skill_reflections,
        include_cron,
        include_channels,
    )
    if not any(categories):
        return f"{_session_list_listable_sql()} AND {_PERSONAL_CHAT_SQL}", []
    if all(categories):
        return _session_list_listable_sql(), []
    hidden_reflections = 0
    if not include_memory_reflections:
        hidden_reflections |= _LIST_VISIBILITY_MEMORY_REFLECTION
    if not include_skill_reflections:
        hidden_reflections |= _LIST_VISIBILITY_SKILL_REFLECTION
    if not (include_memory_reflections or include_skill_reflections):
        hidden_reflections |= _LIST_VISIBILITY_REFLECTION
    # Channel and Sub-Agent filters select their own scope independently.
    # A combined review matches either dimension. Other mixed background
    # Sessions must satisfy every applicable filter.
    allowed = f"(s.list_visibility_mask & {hidden_reflections}) = 0"
    if not include_cron:
        allowed += f" AND NOT {_AUTOMATION_SQL}"
    visible = (
        f"{_session_list_listable_sql()} AND (CASE "
        f"WHEN {_CHANNEL_SQL} THEN ? "
        f"WHEN (CASE WHEN {_SUBAGENT_SQL} THEN ? ELSE {allowed} END) THEN 1 "
        f"ELSE {_HAS_PERSONAL_INPUT} END)"
    )
    return visible, [int(include_channels), int(include_subagents)]


_RECALL_SUBAGENT_MASK = _LIST_VISIBILITY_SUBAGENT_SESSION | _LIST_VISIBILITY_SUBAGENT_RUN_KIND
_RECALL_HIDDEN_MASK = (
    _LIST_VISIBILITY_REFLECTION
    | _LIST_VISIBILITY_LIBRARIAN
    | _LIST_VISIBILITY_LIVE
    | _LIST_VISIBILITY_EPHEMERAL
)


def _recall_visibility_case(alias: str) -> str:
    """The one definition of ``SessionRecallVisibility`` over ``list_visibility_mask``.

    Ephemeral Sessions and Reflection, Librarian and Live kinds hide a Session even
    when it also carries User or Sub-Agent markers. Sub-Agent markers (flag or Run
    kind) make it a delegated Session.
    Otherwise Sessions without valid Run kinds and Sessions with a User-facing
    Run kind are conversations; the rest (system-only) stay hidden.
    """
    mask = f"{alias}.list_visibility_mask"
    return (
        "CASE"
        f" WHEN ({mask} & {_RECALL_HIDDEN_MASK}) != 0 THEN 'hidden'"
        f" WHEN ({mask} & {_RECALL_SUBAGENT_MASK}) != 0 THEN 'subagent'"
        f" WHEN ({mask} & {_LIST_VISIBILITY_VALID_RUN_KINDS}) = 0"
        f" OR ({mask} & {_LIST_VISIBILITY_USER_FACING}) != 0 THEN 'conversation'"
        " ELSE 'hidden' END"
    )


_RECALL_VISIBILITY_SQL = _recall_visibility_case("s")


def _recall_visibility_sql(*, include_subagents: bool, alias: str = "s") -> str:
    """Return the predicate admitting the Sessions one search may return."""
    from core.sessions._types import recall_visibilities

    admitted = ", ".join(
        f"'{visibility}'" for visibility in recall_visibilities(include_subagents=include_subagents)
    )
    return f"{_recall_visibility_case(alias)} IN ({admitted})"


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


def _address(row: sqlite3.Row) -> SessionAddress:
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
) -> sqlite3.Row:
    row = _find_live(connection, address, columns=columns)
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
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


def _metadata_storage_of(state: sqlite3.Row) -> _MetadataStorage:
    """Return the metadata storage one Session row currently holds."""
    return _MetadataStorage(tuple(state[column] for column in _METADATA_WRITE_COLUMNS))


# Set when this thread's write transaction rewrote a Session's metadata
# storage; ``SessionStore`` advances its metadata revision once it ends.
_metadata_storage_written = threading.local()


def take_metadata_storage_written() -> bool:
    """Whether this thread wrote metadata storage since the last call; resets it."""
    written = bool(getattr(_metadata_storage_written, "value", False))
    _metadata_storage_written.value = False
    return written


def _write_metadata_storage(
    connection: sqlite3.Connection, session_key: int, storage: _MetadataStorage
) -> None:
    _metadata_storage_written.value = True
    previous = _state_by_key(connection, session_key)
    parent_columns = tuple(column for _key, column in _SUBAGENT_PARENT_FIELDS)
    parent = tuple(
        storage.columns[_METADATA_WRITE_COLUMNS.index(column)] for column in parent_columns
    )
    old_parent = tuple(previous[column] for column in parent_columns)
    generation = previous["subagent_parent_generation_id"]
    if parent != old_parent:
        values = dict(zip(parent_columns, parent, strict=True))
        row = connection.execute(
            "SELECT generation_id FROM sessions WHERE project_id = ? AND agent_id = ? "
            "AND session_id = ? AND state = 'live'",
            (
                values["subagent_parent_project_id"] or "",
                values["subagent_parent_agent_id"],
                values["subagent_parent_session_id"],
            ),
        ).fetchone()
        # Empty means an explicitly written link with no provable Parent, not a
        # legacy link that a migration may still identify.
        generation = (
            None if all(value is None for value in parent) else ("" if row is None else row[0])
        )
    connection.execute(
        "UPDATE sessions SET "
        + ", ".join(f"{column} = ?" for column in _METADATA_WRITE_COLUMNS)
        + ", subagent_parent_generation_id = ?, state_revision = state_revision + 1 WHERE session_key = ?",
        (*storage.columns, generation, session_key),
    )
    if generation and parent != old_parent:
        capture_temporary_origins(connection, child_key=session_key)


def _refresh_visibility(connection: sqlite3.Connection, session_key: int) -> None:
    """Recompute the list visibility mask after a relation it reads changed."""
    row = _metadata_row(connection, session_key)
    mask = _session_list_visibility_mask(_session_metadata_from_state(row))
    if mask != int(row["list_visibility_mask"]):
        connection.execute(
            "UPDATE sessions SET list_visibility_mask = ? WHERE session_key = ?",
            (mask, session_key),
        )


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
