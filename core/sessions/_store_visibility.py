"""Session list, notification and Recall eligibility in canonical SQL."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from core.sessions._types import JsonObject


# Chat History display sources. Copies retain labels and counts without owning
# notification records, Accessor receipts or dispatches. The caller aliases the Run r.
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
RUN_HISTORY_TOOL_CALL_COUNT = (
    "CASE WHEN r.inherited = 1 THEN r.history_tool_call_count ELSE "
    # A proxy and its target count once. Use the exact Result when linked.
    # Even a child stopped before its Result has a declaration persisted
    # before dispatch. An outer call can start before its declaration.
    "(SELECT COUNT(*) FROM tool_invocations AS i "
    "LEFT JOIN entries AS result ON result.entry_key = i.result_entry_key "
    "WHERE i.run_key = r.run_key AND CASE WHEN i.result_entry_key IS NOT NULL "
    "THEN result.programmatic = 0 ELSE NOT EXISTS ("
    "SELECT 1 FROM tool_calls AS c JOIN entries AS a ON a.entry_key = c.entry_key "
    "WHERE a.run_key = i.run_key AND a.programmatic = 1 AND c.result_entry_key IS NULL "
    "AND c.call_id = i.call_id AND c.name = i.name) END) END"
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


# Local read state covers every source. The Session row filters those results
# by Session policy, while Schedule results have their own badge outside Chat.
_LOCAL_UNREAD_WHERE = "n.session_key = s.session_key AND n.eligible = 1 AND n.is_read = 0"
_ERROR_STATUS_SQL = "r.status IN ('failed', 'interrupted')"
_CHAT_NOTIFICATION_WHERE = f"""
    {_LOCAL_UNREAD_WHERE} AND n.schedule_id IS NULL AND {_NON_EPHEMERAL_SESSION_SQL}
    AND (s.notification_policy = 'all' OR
         (s.notification_policy = 'errors' AND {_ERROR_STATUS_SQL}))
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
      WHERE {_LOCAL_UNREAD_WHERE} ORDER BY n.run_key DESC LIMIT 1)
    LEFT JOIN runs AS marker ON marker.run_key = CASE {_CHAT_NOTIFICATION_POLICY_SQL}
      WHEN 'all' THEN unread.run_key
      WHEN 'errors' THEN (
        SELECT n.run_key FROM run_notifications AS n JOIN runs AS r ON r.run_key = n.run_key
        WHERE {_LOCAL_UNREAD_WHERE} AND {_ERROR_STATUS_SQL} ORDER BY n.run_key DESC LIMIT 1)
    END
"""
_COMPLETION_ACTIVITY_COLUMNS = f"""
    latest.run_id AS latest_completion_run_id,
    notification.run_id AS notification_run_id, notification.status AS notification_run_status,
    notification.completed_at AS notification_run_at,
    unread.run_id AS local_unread_run_id, unread.status AS local_unread_run_status,
    unread.completed_at AS local_unread_run_at,
    marker.status AS marker_status, marker.completed_at AS marker_completed_at,
    s.notification_policy,
    {_PERSONAL_CHAT_SQL} AS is_personal_chat,
    {_HAS_CHAT_RESULTS} AS has_chat_results,
    {_HAS_SCHEDULE_RUNS} AS has_schedule_runs,
    s.generation_id AS notification_generation_id,
    s.state_revision AS notification_revision,
    -- Follow-up Runs in one work span share one Chat result. A Run without
    -- a recorded span stands alone. Read acknowledgements remain per Run.
    (SELECT COUNT(DISTINCT COALESCE(
        NULLIF(json_extract(r.timing_extra_json, '$.work_span_id'), ''),
        NULLIF(json_extract(r.timing_extra_json, '$.work_started_at'), ''), n.run_key))
     FROM run_notifications AS n JOIN runs AS r ON r.run_key = n.run_key
     WHERE {_CHAT_NOTIFICATION_WHERE}) AS notification_count,
    (SELECT COUNT(*) FROM run_notifications AS n WHERE {_LOCAL_UNREAD_WHERE}) AS local_unread_count
"""


# Names the result columns of _COMPLETION_ACTIVITY_COLUMNS.
COMPLETION_ACTIVITY_NAMES = (
    "latest_completion_run_id",
    "notification_run_id",
    "notification_run_status",
    "notification_run_at",
    "local_unread_run_id",
    "local_unread_run_status",
    "local_unread_run_at",
    "marker_status",
    "marker_completed_at",
    "notification_policy",
    "is_personal_chat",
    "has_chat_results",
    "has_schedule_runs",
    "notification_generation_id",
    "notification_revision",
    "notification_count",
    "local_unread_count",
)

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


_SUBAGENT_FLAG_KEY = "is_subagent_session"
_SUBAGENT_PARENT_KEY = "subagent_parent"
_EPHEMERAL_KEY = "ephemeral"


_RUN_KINDS_KEY = "run_kinds"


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
