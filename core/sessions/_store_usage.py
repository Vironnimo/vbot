"""Minimal accounting export over every retained Session's own audit.

This read intentionally includes archives and superseded entries. Fork lineage
and materialized inherited prefixes never create a second billable request.
It exports accounting metadata only, without decoding Message content.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from typing import Any

from core.sessions._store_values import _json_from_payload
from core.usage import RetainedUsageAttribution, classify_chat_origin, normalize_request_usage

HISTORY_DELETE_BLOCKED = "Session deletion is paused until Model Usage can import its history"


def set_history_protection(connection: sqlite3.Connection, enabled: bool) -> None:
    """Keep accounting evidence on this writer until the Runtime can import it."""
    if not enabled:
        connection.execute("DROP TRIGGER IF EXISTS temp.preserve_usage_history")
        return
    connection.execute(
        "CREATE TEMP TRIGGER IF NOT EXISTS preserve_usage_history BEFORE DELETE ON main.sessions "
        "WHEN OLD.next_seq > 0 OR EXISTS (SELECT 1 FROM runs WHERE session_key=OLD.session_key) "
        f"BEGIN SELECT RAISE(ABORT, '{HISTORY_DELETE_BLOCKED}'); END"
    )


_COUNTERS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
_FLAGS = ("input_tokens_estimated", "output_tokens_estimated")


def retained_usage_attribution(
    connection: sqlite3.Connection, requests: Sequence[tuple[str, str | None]]
) -> dict[tuple[str, str | None], RetainedUsageAttribution]:
    """Read exact generation and Run provenance, including archived Sessions."""
    return {
        (generation, run_id): RetainedUsageAttribution(
            classify_chat_origin(run_kind, subagent=bool(subagent), owned=bool(owner)),
            binding or "",
        )
        for generation, run_id, run_kind, owner, subagent, binding in connection.execute(
            """
            SELECT s.generation_id, json_extract(p.value, '$[1]'),
                r.run_kind, COALESCE(o.owner_name, b.owner_name),
                s.is_subagent OR s.subagent_parent_agent_id IS NOT NULL, b.owner_name
            FROM json_each(?) p
            JOIN sessions s ON s.generation_id = json_extract(p.value, '$[0]')
            LEFT JOIN runs r ON r.session_key = s.session_key
                AND r.run_id = json_extract(p.value, '$[1]') AND r.inherited = 0
            LEFT JOIN temporary_session_bindings b ON b.session_key = s.session_key
            LEFT JOIN run_execution_owners o ON o.run_key = r.run_key
            """,
            (json.dumps(requests),),
        )
    }


def usage_history(
    connection: sqlite3.Connection, after_entry_key: int, *, limit: int
) -> Callable[[], tuple[dict[str, Any], ...]]:
    """Page billable own entries by immutable canonical entry key."""
    rows = connection.execute(
        "SELECT e.entry_key,e.entry_id AS message_id,e.created_at,e.model,e.role,r.run_id,"
        "CASE WHEN r.inherited=0 THEN r.run_kind END AS run_kind,"
        "s.generation_id,s.agent_id,s.project_id,s.session_id,"
        "(s.is_subagent OR s.subagent_parent_agent_id IS NOT NULL) AS is_subagent,"
        "COALESCE(s.title,s.auto_title,s.session_id) AS session_title,"
        "COALESCE(o.owner_name,b.owner_name) AS owner_name,"
        "COALESCE(o.group_id,b.group_id) AS group_id,o.owner_name AS run_owner_name,"
        "b.owner_name AS session_owner_name,"
        "a.interrupted,a.usage_extra_json AS assistant_usage,"
        "CASE WHEN a.has_tool_calls=1 THEN EXISTS (SELECT 1 FROM tool_calls t "
        "WHERE t.entry_key=e.entry_key AND t.error_code IN ('tool_call_truncated',"
        "'tool_call_rejected')) ELSE 0 END AS terminal_tool_failure,"
        "c.usage_extra_json AS checkpoint_usage,"
        + ",".join(f"a.{key}" for key in (*_COUNTERS, *_FLAGS))
        + " FROM entries AS e JOIN sessions AS s ON s.session_key=e.session_key "
        "LEFT JOIN runs AS r ON r.run_key=e.run_key "
        "LEFT JOIN assistant_entries AS a ON a.entry_key=e.entry_key "
        "LEFT JOIN checkpoint_entries AS c ON c.entry_key=e.entry_key "
        "LEFT JOIN temporary_session_bindings AS b ON b.session_key=s.session_key "
        "LEFT JOIN run_execution_owners AS o ON o.run_key=r.run_key AND r.inherited=0 "
        "WHERE e.entry_key>? AND e.seq>=COALESCE(s.fork_point_seq,0) "
        "AND (e.role='assistant' OR (e.role='compaction_checkpoint' "
        "AND json_type(c.usage_extra_json,'$.model_call.usage')='object')) "
        "ORDER BY e.entry_key LIMIT ?",
        (after_entry_key, limit),
    ).fetchall()
    return lambda: _decode_usage(rows)


def _decode_usage(rows: Sequence[sqlite3.Row]) -> tuple[dict[str, Any], ...]:
    result = []
    for row in rows:
        if row["role"] == "assistant":
            usage = _json_from_payload(row["assistant_usage"] or "{}", "Assistant Usage")
            usage.update({key: row[key] for key in _COUNTERS if row[key] is not None})
            usage.update({key: bool(row[key]) for key in _FLAGS if row[key] is not None})
            if any(usage.get(key) is True for key in _FLAGS):
                usage["estimated"] = True
            model, kind = row["model"], "chat"
        else:
            call = _json_from_payload(row["checkpoint_usage"], "checkpoint Usage")["model_call"]
            usage, model, kind = call["usage"], call.get("model"), "compaction"
        result.append(
            {
                **{
                    key: row[key]
                    for key in (
                        "entry_key",
                        "message_id",
                        "generation_id",
                        "agent_id",
                        "project_id",
                        "session_id",
                        "session_title",
                        "run_id",
                        "run_kind",
                        "owner_name",
                        "run_owner_name",
                        "session_owner_name",
                        "group_id",
                    )
                },
                "project_id": row["project_id"] or None,
                "is_subagent": bool(row["is_subagent"]),
                "timestamp": row["created_at"],
                "model": model if isinstance(model, str) else None,
                "kind": kind,
                "interrupted": bool(row["interrupted"]),
                "terminal_tool_failure": bool(row["terminal_tool_failure"]),
                "usage": normalize_request_usage(usage),
            }
        )
    return tuple(result)
