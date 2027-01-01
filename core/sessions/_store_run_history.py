"""Read Runs, summaries, results and Tool timeline details in the selected history view."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import fields
from itertools import chain, groupby
from typing import TYPE_CHECKING

from core.chat.errors import ChatSessionError
from core.database import read_rows_at_once
from core.sessions import (
    _store_decode,
    _store_lineage,
    _store_values,
    _store_visibility,
)
from core.sessions._store_compression import decode_payload
from core.sessions._store_history import current_view, own_floor
from core.sessions._types import (
    JsonObject,
    SessionRunRecord,
    SessionRunResult,
)
from core.sessions.errors import SessionNotFoundError

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.sessions._store_lineage import ViewRange
    from core.sessions._types import SessionAddress


HAS_TEXT = (
    "EXISTS (SELECT 1 FROM entry_text AS t WHERE t.entry_key = e.entry_key "
    "AND (session_has_text(t.content) "
    "OR (t.blocks_json IS NOT NULL AND json_array_length(t.blocks_json) > 0)))"
)


_RUN_COLUMNS = "r.run_key, r.run_id, r.work_id, r.start_seq, r.end_entry_key"
_LATEST_FINISHED = (
    "r.inherited = 0 AND r.end_entry_key IS NOT NULL "
    "ORDER BY r.start_seq DESC, r.run_key DESC LIMIT 1"
)


def _finished_run(
    connection: sqlite3.Connection,
    state: sqlite3.Row,
    ranges: Sequence[ViewRange],
    *,
    run_id: str | None = None,
    work_id: str | None = None,
) -> sqlite3.Row | None:
    """Find a Run by id or Work id: the Session's own first, then the ones it inherits.

    An inherited Run counts when its summary entry is in the current view.
    With several matches, the latest-started one wins.
    """
    field, value = ("r.run_id", run_id) if run_id is not None else ("r.work_id", work_id)
    own = connection.execute(
        f"SELECT {_RUN_COLUMNS} FROM runs AS r WHERE r.session_key = ? AND {field} = ? "
        f"AND {_LATEST_FINISHED}",
        (state["session_key"], value),
    ).fetchone()
    if own is not None:
        return own  # type: ignore[no-any-return]
    # A materialized prefix is still inherited. It follows the same visibility
    # rules as a shared prefix, including subsequent edits in this fork.
    for view_range in reversed(_store_lineage.clip(ranges, 0, own_floor(state))):
        row = connection.execute(
            f"SELECT {_RUN_COLUMNS} FROM runs AS r JOIN entries AS e "
            f"ON e.entry_key = r.end_entry_key WHERE {field} = ? AND "
            + _store_lineage.range_predicate()
            + " ORDER BY r.start_seq DESC, r.run_key DESC LIMIT 1",
            (value, *_store_lineage.range_params(view_range)),
        ).fetchone()
        if row is not None:
            return row  # type: ignore[no-any-return]
    return None


def run_messages(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    *,
    expected_generation_id: str | None = None,
) -> Callable[[], list[ChatMessage]]:
    """Load the current entries one Run wrote in the requested Session generation."""
    _, _, rows = run_rows(connection, address, run_id, expected_generation_id)
    return _store_decode.select_batch(connection, rows).consume_messages


def run_rows(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    expected_generation_id: str | None,
) -> tuple[int, tuple[ViewRange, ...], list[sqlite3.Row]]:
    """Keep the complete current view alongside the Run for positional checks."""
    state, ranges, key = _run_view(connection, address, run_id, expected_generation_id)
    rows = (
        []
        if key is None
        else _store_lineage.ordered_rows(
            connection,
            ranges,
            columns=_store_decode.ENTRY_COLUMNS,
            where="e.run_key = ?",
            params=(key,),
        )
    )
    return own_floor(state), ranges, rows


def _run_view(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    expected_generation_id: str | None,
) -> tuple[sqlite3.Row, tuple[ViewRange, ...], int | None]:
    state, ranges = current_view(connection, address, expected_generation_id=expected_generation_id)
    session_key = int(state["session_key"])
    own = connection.execute(
        "SELECT run_key FROM runs WHERE session_key = ? AND run_id = ?", (session_key, run_id)
    ).fetchone()
    key = (
        int(own[0])
        if own is not None
        else _store_lineage.inherited_run_key(connection, session_key, run_id)
    )
    return state, ranges, key


def run_tool_call(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    tool_id: str,
    *,
    expected_generation_id: str | None = None,
) -> Callable[[], JsonObject | None]:
    """Resolve the current Tool row before reading its stored arguments and result."""
    from core.chat.timeline import history_tool_call

    _, ranges, key = _run_view(connection, address, run_id, expected_generation_id)
    if key is None:
        return lambda: None
    sql, params = _store_lineage.view_query(
        ranges,
        "e.entry_key, e.entry_id, e.role, e.programmatic, e.parent_tool_call_id, "
        "t.external_history_json IS NOT NULL AS external, declaration.call_key, "
        "COALESCE(declaration.call_id, result.call_id) AS call_id, "
        "COALESCE(declaration.name, result.name) AS name",
        joins=(
            "LEFT JOIN entry_text AS t ON t.entry_key = e.entry_key "
            "LEFT JOIN tool_calls AS declaration ON e.role = 'assistant' "
            "AND declaration.entry_key = e.entry_key "
            "LEFT JOIN tool_calls AS result ON e.role = 'tool' "
            "AND result.result_entry_key = e.entry_key"
        ),
        where=(
            "e.run_key = ? AND (e.role IN ('assistant', 'tool', 'agent_takeover') "
            "OR (e.role NOT IN ('note', 'history_edit') AND t.external_history_json IS NOT NULL))"
        ),
        tail="ORDER BY e.seq, declaration.ordinal",
    )
    records = _tool_timeline_records(connection.execute(sql, (*params, key)))
    raw = history_tool_call(records, run_id, tool_id)
    if raw is None:
        return lambda: None
    arguments, arguments_frame, result, result_frame = connection.execute(
        "SELECT p.arguments_json, p.arguments_json_zstd, t.content, t.content_zstd "
        "FROM (SELECT ? AS call_key, ? AS entry_key) AS selected "
        "LEFT JOIN tool_call_payloads AS p ON p.call_key = selected.call_key "
        "LEFT JOIN entry_text AS t ON t.entry_key = selected.entry_key",
        (raw["arguments"], raw["result"]),
    ).fetchone()

    def decode() -> JsonObject:
        arguments_text = decode_payload(arguments, arguments_frame, placeholder="{}")
        return {
            "name": raw["name"],
            "arguments": json.loads(arguments_text) if arguments_text is not None else None,
            "result": decode_payload(result, result_frame),
        }

    return decode


def _tool_timeline_records(rows: Iterable[sqlite3.Row]) -> Iterator[JsonObject]:
    """Supply identity and storage keys in History order, without payloads."""
    for _, entries in groupby(rows, key=lambda row: row["entry_key"]):
        entry = next(entries)
        role = entry["role"]
        record: JsonObject = {
            "id": entry["entry_id"],
            "role": role,
            "programmatic": bool(entry["programmatic"]),
            "parent_tool_call_id": entry["parent_tool_call_id"],
        }
        if entry["external"]:
            record["external_history"] = True
        elif role == "assistant":
            record["tool_calls"] = [
                {"id": call["call_id"], "name": call["name"], "arguments": call["call_key"]}
                for call in chain((entry,), entries)
                if call["call_key"] is not None
            ]
        elif role == "tool":
            record.update(
                tool_call_id=entry["call_id"], name=entry["name"], content=entry["entry_key"]
            )
        yield record


def _summary_batch(connection: sqlite3.Connection, run: sqlite3.Row) -> _store_decode.EntryBatch:
    return _store_decode.select_entries(connection, "e.entry_key = ?", (run["end_entry_key"],))


def run_summary(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    run_id: str | None = None,
    work_id: str | None = None,
) -> Callable[[], ChatMessage | None]:
    if (run_id is None) == (work_id is None):
        raise ChatSessionError("exactly one of run_id or work_id is required")
    state, ranges = current_view(connection, address)
    run = _finished_run(connection, state, ranges, run_id=run_id, work_id=work_id)
    if run is None:
        return lambda: None
    batch = _summary_batch(connection, run)
    return lambda: batch.message(batch.rows[0])


def run_result(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    run_id: str | None = None,
    work_id: str | None = None,
    require_latest: bool = False,
    expected_generation_id: str | None = None,
) -> Callable[[], SessionRunResult | None]:
    """Project a finished Run's last text answer, summary, latest Tool and response settings."""
    if run_id is not None and work_id is not None:
        raise ChatSessionError("run_id and work_id cannot be combined")
    state, ranges = current_view(connection, address, expected_generation_id=expected_generation_id)
    if run_id is None and work_id is None:
        run = connection.execute(
            f"SELECT {_RUN_COLUMNS} FROM runs AS r WHERE r.session_key = ? AND {_LATEST_FINISHED}",
            (state["session_key"],),
        ).fetchone()
    else:
        run = _finished_run(connection, state, ranges, run_id=run_id, work_id=work_id)
    if run is None:
        return lambda: None
    if require_latest:
        latest = connection.execute(
            "SELECT run_key FROM runs WHERE session_key = ? AND inherited = 0 "
            "ORDER BY start_seq DESC, run_key DESC LIMIT 1",
            (state["session_key"],),
        ).fetchone()
        if latest is None or int(latest[0]) != int(run["run_key"]):
            return lambda: None
    summary = _summary_batch(connection, run)
    assistant = _store_decode.select_entries(
        connection,
        f"e.run_key = ? AND e.role = 'assistant' AND {HAS_TEXT}",
        (run["run_key"],),
        tail="ORDER BY e.seq DESC LIMIT 1",
    )
    latest_tool = connection.execute(
        "SELECT c.name FROM entries AS e JOIN tool_calls AS c ON c.entry_key = e.entry_key "
        "WHERE e.run_key = ? ORDER BY e.seq DESC, c.ordinal DESC LIMIT 1",
        (run["run_key"],),
    ).fetchone()
    # Keep the last text answer intact even if the Run stopped during a later
    # Tool call. Only the Model and effort of that response are needed here.
    latest = connection.execute(
        "SELECT e.model, a.thinking_effort FROM entries AS e "
        "JOIN assistant_entries AS a ON a.entry_key = e.entry_key "
        "WHERE e.run_key = ? AND e.role = 'assistant' ORDER BY e.seq DESC LIMIT 1",
        (run["run_key"],),
    ).fetchone()
    return lambda: SessionRunResult(
        assistant=None if not assistant.rows else assistant.message(assistant.rows[0]),
        summary=summary.message(summary.rows[0]),
        latest_tool_name=None if latest_tool is None else str(latest_tool[0]),
        latest_model=latest["model"] if latest is not None else None,
        latest_thinking_effort=latest["thinking_effort"] if latest is not None else None,
    )


_RUN_RECORD_NAMES = tuple(field.name for field in fields(SessionRunRecord))
_RUN_RECORD_FIELDS = ", ".join(f"r.{name}" for name in _RUN_RECORD_NAMES)


def latest_finished_run_records(
    connection: sqlite3.Connection, generation_ids: Sequence[str]
) -> dict[str, SessionRunRecord]:
    """Match run_result's default selection without loading answers or summary payloads."""
    rows = read_rows_at_once(
        connection,
        ("generation_id", *_RUN_RECORD_NAMES),
        f"SELECT s.generation_id, {_RUN_RECORD_FIELDS} FROM sessions AS s "
        "JOIN runs AS r ON r.run_key = ("
        "SELECT r.run_key FROM runs AS r WHERE r.session_key = s.session_key "
        f"AND {_LATEST_FINISHED}) "
        "WHERE s.state = 'live' AND s.generation_id IN (SELECT value FROM json_each(?))",
        (_store_values._json_list(generation_ids),),
    )
    return {row.pop("generation_id"): SessionRunRecord(**row) for row in rows}


def running_run_records(
    connection: sqlite3.Connection,
) -> dict[tuple[str, int], list[SessionRunRecord]]:
    """Read only live own Runs from the partial running index, keyed by Session version."""
    result: dict[tuple[str, int], list[SessionRunRecord]] = {}
    for row in connection.execute(
        f"SELECT s.generation_id, s.history_revision, {_RUN_RECORD_FIELDS} "
        "FROM runs r CROSS JOIN sessions s ON s.session_key = r.session_key "
        "WHERE r.status = 'running' AND r.inherited = 0 AND s.state = 'live'"
    ):
        result.setdefault((row[0], row[1]), []).append(SessionRunRecord(*row[2:]))
    return result


def run_records(
    connection: sqlite3.Connection, address: SessionAddress, expected_generation_id: str | None
) -> tuple[SessionRunRecord, ...]:
    """Read the Runs the Session admitted itself, in start order.

    Runs copied from a fork source are not the Session's own. With
    *expected_generation_id*, another live generation counts as missing.
    """
    state = _store_values._require_live(connection, address)
    if expected_generation_id is not None and str(state["generation_id"]) != expected_generation_id:
        raise SessionNotFoundError(f"session generation changed: {address.session_id}")
    rows = connection.execute(
        f"SELECT {_RUN_RECORD_FIELDS} FROM runs r WHERE r.session_key = ? AND r.inherited = 0 "
        "ORDER BY r.start_seq, r.run_key",
        (state["session_key"],),
    ).fetchall()
    return tuple(SessionRunRecord(*row) for row in rows)


def reflection_runs(
    connection: sqlite3.Connection,
    address: SessionAddress,
    expected_generation_id: str | None = None,
) -> list[JsonObject]:
    """Read each settled review attempt, including retries in the same live fork.

    Review ownership was captured in the original Agent scope. Return the
    review's own address so callers retain that attribution after source moves.
    """
    source = _store_values._require_live(
        connection, address, expected_generation_id=expected_generation_id
    )
    rows = connection.execute(
        f"""
        SELECT s.session_id, s.agent_id, NULLIF(s.project_id, '') AS project_id,
          r.run_id, r.status, r.started_at, r.run_kind
        FROM sessions AS p
        JOIN sessions AS s ON {_store_values._review_fork_of("s", "p")}
        JOIN runs AS r ON r.session_key = s.session_key
        WHERE p.session_key = ? AND s.state = 'live'
          AND r.status <> 'running' AND r.inherited = 0
          AND r.run_kind IN {_store_visibility._REFLECTION_RUN_KINDS_SQL}
        ORDER BY r.started_at, r.run_id
        """,
        (source["session_key"],),
    ).fetchall()
    return [dict(row) for row in rows]
