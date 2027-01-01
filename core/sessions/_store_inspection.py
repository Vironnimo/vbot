"""Bounded transcript and compact activity reads over the canonical current view.

SQL bounds text before materialization. Tool outcomes come from recorded results,
not an interpretation of their arguments. No Model or disposable index is involved.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from core.chat.errors import ChatSessionError
from core.sessions import _store_lineage, _store_values
from core.sessions._types import SessionAddress

type JsonObject = dict[str, Any]

_TEXT = (
    "(SELECT COALESCE(session_text(t.content, t.content_zstd), t.search_text, '') "
    "FROM entry_text t WHERE t.entry_key=e.entry_key)"
)
_RUN = "(SELECT r.run_id FROM runs r WHERE r.run_key=e.run_key)"
_ROLES = "e.role IN ('user', 'assistant', 'tool', 'error', 'run_summary')"
_DECLARATION_WIDTH = 200


def read(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    summary: bool,
    limit: int,
    cursor: JsonObject | None,
    run_id: str | None,
    entry: int | None,
    offset: int,
) -> JsonObject:
    if not 1 <= limit <= 100 or offset < 0 or (entry is not None and entry < 0):
        raise ChatSessionError("Invalid inspection bounds")
    if entry is not None and (summary or cursor is not None or run_id is not None):
        raise ChatSessionError("An exact entry cannot be combined with summary, cursor or Run")
    if offset and entry is None:
        raise ChatSessionError("An offset requires an exact entry")
    # No stored text can reach a larger offset. Keep SQL literals integral
    # even when a caller supplies a position outside SQLite's integer range.
    offset = min(offset, connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH))
    state = _store_values._require_live(connection, address)
    generation = str(state["generation_id"])
    revision = int(state["history_revision"])
    before = int(state["next_seq"])
    if cursor is not None:
        if (
            cursor.get("generation") != generation
            or cursor.get("summary") is not summary
            or cursor.get("run_id") != run_id
            or cursor.get("floor_sequence") != int(state["cursor_floor_seq"])
            or not isinstance(cursor.get("revision"), int)
            or not int(state["cursor_floor_revision"]) <= cursor["revision"] <= revision
            or not isinstance(cursor.get("before"), int)
            or not 0 <= cursor["before"] <= before
        ):
            raise ChatSessionError(
                "The Session history or selection changed; read it again without --cursor"
            )
        before = cursor["before"]
    ranges = _store_lineage.view_ranges(connection, int(state["session_key"]))
    visible_result = _store_lineage.view_query(
        ranges, "1", where="e.entry_key = c.result_entry_key"
    )
    where, params = _ROLES, []
    if summary:
        where += (
            f" AND (e.role <> 'assistant' OR octet_length({_TEXT}) > 0 OR EXISTS "
            "(SELECT 1 FROM tool_calls c WHERE c.entry_key=e.entry_key "
            f"AND NOT EXISTS ({visible_result[0]})))"
        )
        params.extend(visible_result[1])
    if run_id is not None:
        where += f" AND {_RUN} = ?"
        params.append(run_id)
        if not _store_lineage.ordered_rows(
            connection, ranges, columns="e.seq", where=where, params=params, limit=1
        ):
            raise ChatSessionError(f"No visible entries for Run {run_id} in this Session")
    width = 600 if summary else (3200 if entry is not None else 1400)
    columns = (
        f"e.entry_key, e.session_key, e.seq, e.role, e.created_at, {_RUN} AS run_id, "
        f"session_slice({_TEXT}, {offset}, {width + 1}) AS text, "
        "(SELECT r.status FROM runs r WHERE r.end_entry_key=e.entry_key) AS run_status"
    )
    rows = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns=columns,
        where=where,
        params=params,
        lower=entry if entry is not None else 0,
        upper=entry + 1 if entry is not None else before,
        descending=entry is None,
        limit=limit + 1,
    )
    if entry is not None and not rows:
        raise ChatSessionError(f"No visible entry at sequence {entry} in this Session")
    more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    entries = [
        _entry(
            connection,
            row,
            summary=summary,
            width=width,
            offset=offset,
            visible_result=visible_result,
            inherited=(
                int(row["session_key"]) != int(state["session_key"])
                or int(row["seq"]) < int(state["fork_point_seq"] or 0)
            ),
        )
        for row in rows
    ]
    result: JsonObject = {
        "generation_id": generation,
        "summary": summary,
        "run_id": run_id,
        "entries": entries,
        "next_cursor": None,
    }
    if more:
        result["next_cursor"] = {
            "generation": generation,
            "revision": revision,
            "summary": summary,
            "run_id": run_id,
            "before": int(rows[0]["seq"]),
            "floor_sequence": int(state["cursor_floor_seq"]),
        }
    if entry is not None:
        item = entries[0]
        if any(call["arguments_truncated"] for call in item.get("pending_calls", [])):
            # The text and up to 20 declarations share a character offset. Do not
            # repeat text on the next, narrower page of declaration arguments.
            if len(item["text"]) > _DECLARATION_WIDTH:
                item.update(text=item["text"][:_DECLARATION_WIDTH], truncated=True)
            result["next_offset"] = offset + _DECLARATION_WIDTH
        elif item["truncated"] or item.get("arguments_truncated"):
            result["next_offset"] = offset + width
    if summary:
        for name, role, descending in (
            ("task", "user", False),
            ("latest_answer", "assistant", True),
        ):
            selected = _store_lineage.ordered_rows(
                connection,
                ranges,
                columns=columns,
                where=f"{where} AND e.role = '{role}' AND octet_length({_TEXT}) > 0",
                params=params,
                descending=descending,
                limit=1,
            )
            result[name] = _text_entry(selected[0], width) if selected else None
    return result


def _text_entry(row: sqlite3.Row, width: int) -> JsonObject:
    text = str(row["text"] or "")
    return {
        "seq": int(row["seq"]),
        "role": str(row["role"]),
        "at": str(row["created_at"]),
        "run_id": row["run_id"],
        "text": text[:width],
        "truncated": len(text) > width,
        "status": row["run_status"],
    }


def _json_text(source: str, path: str, width: int) -> str:
    """Slice only text fields, including escaped NULs and lone surrogates."""
    return (
        f"CASE WHEN json_type({source}, '{path}') = 'text' THEN "
        f"session_slice(CAST(json_extract({source}, '{path}') AS BLOB), 0, {width}) END"
    )


def _json_integer(source: str, path: str) -> str:
    """Open Tool data can hold an arbitrarily large string or object at a numeric key."""
    return (
        f"CASE WHEN json_type({source}, '{path}') = 'integer' "
        f"THEN json_extract({source}, '{path}') END"
    )


def _entry(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    summary: bool,
    width: int,
    offset: int,
    visible_result: tuple[str, list[Any]],
    inherited: bool,
) -> JsonObject:
    item = _text_entry(row, width)
    key = int(row["entry_key"])
    if row["role"] == "tool":
        call = connection.execute(
            "WITH payload AS MATERIALIZED ("
            "SELECT c.call_key, c.name, c.status, c.result_ok, c.error_code, c.duration_ms, "
            "c.error_retryable, c.error_attempts, "
            "session_text(t.content, t.content_zstd) AS content, "
            "session_text(p.arguments_json, p.arguments_json_zstd, '{}') AS arguments_json, "
            "session_text(p.display_json, p.display_json_zstd) AS display_json "
            "FROM tool_calls c LEFT JOIN tool_call_payloads p ON p.call_key=c.call_key "
            "LEFT JOIN entry_text t ON t.entry_key=c.result_entry_key WHERE c.result_entry_key=?) "
            "SELECT call_key, name, status, "
            "COALESCE(result_ok, CASE json_type(result, '$.ok') "
            "WHEN 'true' THEN 1 WHEN 'false' THEN 0 END) AS result_ok, "
            "session_slice(error_code, 0, 201) AS error_code, duration_ms, "
            "error_retryable, error_attempts, "
            f"{_json_text('display_json', '$.summary', 401)} AS summary, "
            f"substr(arguments_json, {offset + 1}, {width + 1}) AS arguments, "
            f"{_json_text('result', '$.error.message', 601)} AS error, "
            f"{_json_integer('result', '$.data.exit_code')} AS exit_code, "
            f"{_json_text('result', '$.data.status', 101)} AS result_status, "
            f"{_json_text('result', '$.data.command_id', 201)} AS command_id "
            "FROM (SELECT call_key, name, status, result_ok, error_code, duration_ms, "
            "error_retryable, error_attempts, arguments_json, display_json, "
            "CASE WHEN json_valid(content) THEN content END AS result FROM payload)",
            (key,),
        ).fetchone()
        if call is not None:
            arguments = str(call["arguments"] or "")
            action = str(call["summary"] or arguments)
            action_width = 400 if call["summary"] else 200
            item.update(
                tool=call["name"],
                status="failed"
                if call["result_ok"] == 0 and call["status"] == "completed"
                else call["status"],
                ok=call["result_ok"],
                error_code=call["error_code"],
                error_retryable=None
                if call["error_retryable"] is None
                else bool(call["error_retryable"]),
                error_attempts=call["error_attempts"],
                error=call["error"],
                exit_code=call["exit_code"],
                result_status=call["result_status"],
                command_id=call["command_id"],
                duration_ms=call["duration_ms"],
                action=action[:action_width],
                action_truncated=len(action) > action_width,
            )
            changes = connection.execute(
                f"SELECT {_json_text('f.value', '$.path', 201)} AS path, "
                f"{_json_text('f.value', '$.change', 101)} AS change, "
                f"{_json_integer('f.value', '$.added')} AS added, "
                f"{_json_integer('f.value', '$.removed')} AS removed "
                "FROM tool_call_payloads p, "
                "json_each(session_text(p.display_json, p.display_json_zstd), '$.details') d, "
                # json_each returns strings as bare text, not JSON for another
                # json_extract. Skip non-object details and file records.
                "json_each(CASE WHEN d.type <> 'object' THEN NULL "
                "WHEN json_extract(d.value, '$.type')='file_changes' THEN d.value END, "
                "'$.files') f "
                "WHERE p.call_key=? AND f.type='object' LIMIT 11",
                (call["call_key"],),
            ).fetchall()
            item["file_changes"] = [
                {
                    **dict(change),
                    "path": str(change["path"] or "")[:200],
                    "path_truncated": len(str(change["path"] or "")) > 200,
                }
                for change in changes[:10]
            ]
            item["more_file_changes"] = len(changes) > 10
            if not summary:
                item.update(arguments=arguments[:width], arguments_truncated=len(arguments) > width)
            else:
                item.update(text="", truncated=False)
    if row["role"] == "assistant":
        # Only Results visible in this lineage can replace their declaration.
        # A Parent can complete a call after a fork has frozen its history.
        calls = connection.execute(
            "SELECT c.name, CASE WHEN NOT ? AND c.result_entry_key IS NULL THEN c.status "
            "ELSE 'unresolved' END AS status, "
            "substr(session_text(p.arguments_json, p.arguments_json_zstd, '{}'), ?, ?) "
            "AS arguments "
            "FROM tool_calls c LEFT JOIN tool_call_payloads p ON p.call_key=c.call_key "
            f"WHERE c.entry_key=? AND NOT EXISTS ({visible_result[0]}) "
            "ORDER BY c.ordinal LIMIT 21",
            (inherited, offset + 1, _DECLARATION_WIDTH + 1, key, *visible_result[1]),
        ).fetchall()
        item["pending_calls"] = [
            {
                **dict(call),
                "arguments": str(call["arguments"] or "")[:_DECLARATION_WIDTH],
                "arguments_truncated": len(str(call["arguments"] or "")) > _DECLARATION_WIDTH,
            }
            for call in calls[:20]
        ]
        item["more_calls"] = len(calls) > 20
    return item
