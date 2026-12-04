"""The WebUI chat history projection: pages, appends and their Runs, from one snapshot."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatSessionError
from core.sessions import _store_codec, _store_history, _store_lineage, _store_values
from core.sessions._io import _encode_chat_history_cursor
from core.sessions._types import (
    HistoricalOutputLookup,
    JsonObject,
    SessionBackgroundRecord,
    SessionChatHistorySnapshot,
    SessionMessagePage,
)
from core.sessions.errors import SessionPageCursorError
from core.usage import MAX_REQUEST_TOKENS

if TYPE_CHECKING:
    from core.sessions._store_lineage import ViewRange
    from core.sessions._types import SessionAddress


# A Note that records a Model fallback switch, a goal change, delivered
# Sub-Agent messages or sent widget states is also a display notice.
_DISPLAY_NOTE = (
    "(e.role = 'note' AND (EXISTS "
    "(SELECT 1 FROM note_model_fallbacks AS f WHERE f.entry_key = e.entry_key) OR EXISTS "
    "(SELECT 1 FROM note_goal_events AS g WHERE g.entry_key = e.entry_key) OR EXISTS "
    "(SELECT 1 FROM note_subagent_messages AS s WHERE s.entry_key = e.entry_key) OR EXISTS "
    "(SELECT 1 FROM note_widget_states AS w WHERE w.entry_key = e.entry_key)))"
)


def _role_filter(excluded_roles: Sequence[str]) -> tuple[str, list[Any]]:
    """Exclude *excluded_roles*; excluded Notes keep their display notices."""
    excluded = tuple(dict.fromkeys(excluded_roles))
    if not excluded:
        return "", []
    clause = f"e.role NOT IN ({', '.join('?' for _ in excluded)})"
    if "note" in excluded:
        clause = f"({clause} OR {_DISPLAY_NOTE})"
    return clause, list(excluded)


def _can_append(state: sqlite3.Row, after: tuple[str, int] | None) -> bool:
    """An edit changes an existing prefix; an append cursor cannot describe that."""
    if after is None:
        return False
    generation, sequence = after
    return (
        generation == state["generation_id"]
        and 0 <= sequence <= int(state["next_seq"])
        and sequence >= int(state["cursor_floor_seq"])
    )


def _output_measurement_rows(
    connection: sqlite3.Connection, ranges: Sequence[ViewRange]
) -> dict[str, sqlite3.Row]:
    """Read the latest speed and latency independently from the full current view.

    Select only identity and Usage extras, never Assistant bodies or Tool
    payloads. The JSON predicates narrow candidates; Chat owns their public
    measurement projection.
    """
    rate = "json_extract(a.usage_extra_json, '$.speed.output_tokens_per_second')"
    latency = "json_extract(a.usage_extra_json, '$.speed.first_token_ms')"
    speed_valid = (
        "json_type(a.usage_extra_json, '$.speed.output_tokens_per_second') IN ('integer', 'real') "
        "AND json_extract(a.usage_extra_json, '$.speed.basis') = 'effective' "
        "AND NOT (COALESCE(json_type(a.usage_extra_json, '$.speed.tokens'), '') "
        "IN ('integer','real') "
        f"AND json_extract(a.usage_extra_json, '$.speed.tokens') > {MAX_REQUEST_TOKENS}) "
        f"AND {rate} > 0 AND {rate} < 1e999"
    )
    latency_valid = (
        "json_type(a.usage_extra_json, '$.speed.first_token_ms') IN ('integer', 'real') "
        f"AND {latency} >= 0 AND {latency} < 1e999"
    )
    # Read each Assistant record at most once until both independent measurements
    # have a source; other message roles never enter the scan.
    sql = (
        "SELECT e.seq, e.model, e.entry_id, a.usage_extra_json, "
        f"({speed_valid}) AS has_speed, ({latency_valid}) AS has_latency "
        "FROM entries AS e INDEXED BY entries_by_role "
        "CROSS JOIN assistant_entries AS a ON a.entry_key = e.entry_key "
        f"WHERE {_store_lineage.range_predicate()} AND e.role = 'assistant' "
        f"AND a.usage_present = 1 AND (({speed_valid}) OR ({latency_valid})) "
        "ORDER BY e.seq DESC"
    )
    result: dict[str, sqlite3.Row] = {}
    for span in reversed(ranges):
        with closing(connection.execute(sql, _store_lineage.range_params(span))) as rows:
            for row in rows:
                if row["has_speed"]:
                    result.setdefault("output_speed", row)
                if row["has_latency"]:
                    result.setdefault("output_latency", row)
                if len(result) == 2:
                    return result
    return result


def _historical_output_candidates(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    measured: sqlite3.Row | None,
) -> Iterator[tuple[str, str, str, int]]:
    """Visit eligible visible identities newest first, stopping when the ledger finds a match."""
    from core.chat._output_speed import MIN_FOOTER_OUTPUT_TOKENS

    lower = int(measured["seq"]) + 1 if measured is not None else 0
    for span in reversed(_store_lineage.clip(ranges, lower, _store_lineage.MAX_SEQ)):
        rows = connection.execute(
            "SELECT e.entry_id,e.model,a.output_tokens,json_extract(a.usage_extra_json,'$.usage_call_id') AS call_id "
            "FROM entries e CROSS JOIN assistant_entries a ON a.entry_key=e.entry_key "
            f"WHERE {_store_lineage.range_predicate()} AND e.role='assistant' AND e.model IS NOT NULL "
            "AND a.interrupted=0 AND a.output_tokens BETWEEN ? AND ? "
            "AND a.output_tokens_estimated IS NOT 1 "
            "AND json_type(a.usage_extra_json,'$.last_request_usage') IS NULL "
            "AND json_extract(a.usage_extra_json,'$.speed.basis') IS NOT 'effective' "
            "AND json_type(a.usage_extra_json,'$.usage_call_id')='text' ORDER BY e.seq DESC",
            (*_store_lineage.range_params(span), MIN_FOOTER_OUTPUT_TOKENS, MAX_REQUEST_TOKENS),
        )
        for row in rows:
            yield row["call_id"], row["entry_id"], row["model"], row["output_tokens"]


def _editable(batch: _store_codec.EntryBatch, row: sqlite3.Row, takeover_seq: int) -> bool:
    """A User entry with plain text, no named sender and no later Agent takeover."""
    key = int(row["entry_key"])
    text = batch.text.get(key)
    return (
        str(row["role"]) == "user"
        and text is not None
        and text["content"] is not None
        and key not in batch.senders
        and int(row["seq"]) > takeover_seq
    )


def latest_takeover(connection: sqlite3.Connection, ranges: Sequence[ViewRange]) -> int:
    """The seq of the newest current Agent takeover, or -1."""
    seq = _store_history.view_seq(connection, ranges, where="e.role = 'agent_takeover'")
    return -1 if seq is None else seq


def _latest_user_positions(
    connection: sqlite3.Connection, ranges: Sequence[ViewRange], message_ids: Sequence[str]
) -> Iterator[tuple[str, int]]:
    """Find the latest occurrence of each requested User id in each range."""
    if not message_ids:
        return
    ids = _store_values._json_list(message_ids)
    for span in ranges:
        yield from connection.execute(
            "SELECT e.entry_id, MAX(e.seq) FROM json_each(?) AS ids "
            "CROSS JOIN entries AS e INDEXED BY entries_by_id WHERE e.entry_id = ids.value "
            f"AND e.role = 'user' AND {_store_lineage.range_predicate()} GROUP BY e.entry_id",
            (ids, *_store_lineage.range_params(span)),
        )


def _editable_sequences(
    connection: sqlite3.Connection, ranges: Sequence[ViewRange], batch: _store_codec.EntryBatch
) -> frozenset[int]:
    """Only the newest current User row of a public id is addressable by an edit."""
    takeover = latest_takeover(connection, ranges)
    candidates = {
        str(row["entry_id"]): int(row["seq"])
        for row in batch.rows
        if _editable(batch, row, takeover)
    }
    if not candidates:
        return frozenset()
    newest = dict(candidates)
    later = _store_lineage.clip(ranges, min(candidates.values()) + 1, _store_lineage.MAX_SEQ)
    for message_id, seq in _latest_user_positions(connection, later, list(candidates)):
        newest[message_id] = max(newest[message_id], seq)
    return frozenset(seq for message_id, seq in candidates.items() if newest[message_id] == seq)


def _page(
    connection: sqlite3.Connection,
    state: sqlite3.Row,
    ranges: Sequence[ViewRange],
    *,
    limit: int | None,
    before_message_id: str | None,
    before_sequence: int | None,
    expected_generation_id: str | None,
    excluded_roles: Sequence[str],
    complete_run_segment: bool,
    rows_only: bool,
) -> tuple[_store_codec.EntryBatch, bool, int | None]:
    """Read one page; with ``rows_only`` just its entry rows, for a caller that rereads them."""
    where, params = _role_filter(excluded_roles)
    cutoff = int(state["next_seq"])
    if before_sequence is not None:
        if str(state["generation_id"]) != expected_generation_id:
            raise SessionPageCursorError("before cursor is invalid")
        if (
            _store_history.view_seq(
                connection,
                ranges,
                where=where,
                params=params,
                lower=before_sequence,
                upper=before_sequence + 1,
            )
            is None
        ):
            raise SessionPageCursorError("before cursor is invalid")
        cutoff = before_sequence
    elif before_message_id is not None:
        found = _store_history.view_seq(
            connection,
            ranges,
            where=" AND ".join(filter(None, [where, "e.entry_id = ?"])),
            params=[*params, before_message_id],
            newest=False,
        )
        if found is None:
            raise SessionPageCursorError("before must reference an active message id")
        cutoff = found
    rows = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns=_store_codec.ENTRY_COLUMNS,
        where=where,
        params=params,
        upper=cutoff,
        descending=limit is not None,
        limit=limit,
    )
    if limit is not None:
        rows.reverse()
        if rows and complete_run_segment and rows[0]["run_key"] is not None:
            start = connection.execute(
                "SELECT start_seq FROM runs WHERE run_key = ?", (rows[0]["run_key"],)
            ).fetchone()
            if start is not None and int(start[0]) < int(rows[0]["seq"]):
                rows = _store_lineage.ordered_rows(
                    connection,
                    ranges,
                    columns=_store_codec.ENTRY_COLUMNS,
                    where=where,
                    params=params,
                    lower=int(start[0]),
                    upper=cutoff,
                )
    if rows_only or not rows:
        return _store_codec.EntryBatch(rows), False, None
    batch = _store_codec.select_batch(connection, rows)
    page_floor = int(rows[0]["seq"])
    has_more = (
        _store_history.view_seq(connection, ranges, where=where, params=params, upper=page_floor)
        is not None
    )
    return batch, has_more, page_floor


def _background_records(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    *,
    tool_names: Sequence[str],
    note_marker: str | None,
    lower: int,
    upper: int,
) -> list[SessionBackgroundRecord]:
    """Read current Tool results of ``tool_names`` and Notes holding ``note_marker``.

    Only the values a status fold reads are selected, in seq order.
    """
    clipped = _store_lineage.clip(ranges, lower, upper)
    names = tuple(dict.fromkeys(tool_names))
    candidates: list[str] = []
    params: list[Any] = []
    if note_marker:
        candidates.append("(e.role = 'note' AND instr(t.content, ?) > 0)")
        params.append(note_marker)
    if names:
        candidates.append(f"(e.role = 'tool' AND c.name IN ({', '.join('?' for _ in names)}))")
        params.extend(names)
    if not candidates or not clipped:
        return []
    sql, view_params = _store_lineage.view_query(
        clipped,
        "e.role, c.name, t.content",
        joins=(
            "LEFT JOIN entry_text AS t ON t.entry_key = e.entry_key "
            "LEFT JOIN tool_calls AS c ON c.result_entry_key = e.entry_key"
        ),
        where=f"e.role IN ('note', 'tool') AND ({' OR '.join(candidates)})",
        tail="ORDER BY e.seq",
    )
    return [
        SessionBackgroundRecord(
            role=str(row["role"]),
            name=None if row["name"] is None else str(row["name"]),
            content=None if row["content"] is None else str(row["content"]),
        )
        for row in connection.execute(sql, [*view_params, *params])
    ]


def _page_runs(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    batch: _store_codec.EntryBatch,
    *,
    through: int,
    incremental: bool,
) -> tuple[JsonObject, ...]:
    """Describe the page's Runs in start order and whether the page holds each one whole."""
    run_keys = sorted({int(row["run_key"]) for row in batch.rows if row["run_key"] is not None})
    if not run_keys:
        return ()
    floor = min(int(row["seq"]) for row in batch.rows)
    page_terminals = {int(row["seq"]) for row in batch.rows if row["role"] == "run_summary"}
    visible_terminal = " OR ".join(_store_lineage.range_predicate("t") for _ in ranges) or "0"
    terminal_params = [
        value for view_range in ranges for value in _store_lineage.range_params(view_range)
    ]
    runs = connection.execute(
        "SELECT r.run_key, r.run_id, r.status, r.start_seq, t.seq AS terminal_seq, "
        "CASE WHEN r.inherited = 0 AND t.seq < ? THEN "
        "(SELECT COUNT(*) FROM tool_invocations AS i WHERE i.run_key = r.run_key) "
        "END AS tool_call_count, "
        f"{_store_values.RUN_HISTORY_SCHEDULE_ID} AS schedule_id, "
        f"{_store_values.RUN_HISTORY_TASK_INPUT_ID} AS task_input_id "
        "FROM runs AS r LEFT JOIN entries AS t ON t.entry_key = r.end_entry_key "
        f"AND ({visible_terminal}) "
        "WHERE r.run_key IN (SELECT value FROM json_each(?)) ORDER BY r.start_seq, r.run_key",
        (through, *terminal_params, _store_values._key_list(run_keys)),
    ).fetchall()
    result = []
    for run in runs:
        terminal = run["terminal_seq"]
        automation = (
            {"kind": "schedule", "id": run["schedule_id"]}
            if run["schedule_id"] is not None
            else {"kind": "task_input", "id": run["task_input_id"]}
            if run["task_input_id"] is not None
            else None
        )
        result.append(
            {
                "run_id": run["run_id"],
                "status": run["status"],
                "start_sequence": run["start_seq"],
                "terminal_sequence": terminal,
                **(
                    {"tool_call_count": run["tool_call_count"]}
                    if run["tool_call_count"] is not None
                    else {}
                ),
                **({"automation": automation} if automation is not None else {}),
                "complete": terminal in page_terminals
                and (
                    incremental
                    or int(run["start_seq"]) >= floor
                    # Only a Run that starts below the page can have records before it.
                    or _store_history.view_seq(
                        connection,
                        ranges,
                        where=(
                            "e.run_key = ? AND (e.role NOT IN ('system', 'note', 'history_edit') "
                            f"OR {_DISPLAY_NOTE})"
                        ),
                        params=(run["run_key"],),
                        upper=floor,
                    )
                    is None
                ),
            }
        )
    return tuple(result)


def chat_history_snapshot(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    limit: int | None,
    before_message_id: str | None,
    before_sequence: int | None,
    expected_generation_id: str | None,
    excluded_roles: Sequence[str],
    complete_run_segment: bool,
    background_tool_names: Sequence[str] = (),
    background_note_marker: str | None = None,
    complete_runs: bool = False,
    after: tuple[str, int] | None = None,
    skip_unchanged: bool = False,
    include_inherited: bool = True,
    include_summary_state: bool = True,
    lookup_historical_output: HistoricalOutputLookup | None = None,
) -> Callable[[], SessionChatHistorySnapshot]:
    """Read one WebUI history projection of the current view from a single snapshot.

    With ``skip_unchanged``, an ``after`` cursor already at the Session's end
    reads only the Session row and returns an empty ``unchanged`` snapshot.
    """
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0):
        raise ChatSessionError("message page limit must be a positive integer")
    state, full_view = _store_history.current_view(connection, address)
    floor = 0 if include_inherited else _store_history.own_floor(state)
    ranges = _store_lineage.clip(full_view, floor, _store_lineage.MAX_SEQ) if floor else full_view
    generation = str(state["generation_id"])
    incremental = _can_append(state, after) and after is not None and after[1] >= floor
    through = int(state["next_seq"])
    if skip_unchanged and incremental and after is not None and after[1] == through:
        unchanged = _unchanged_history_snapshot(generation, through)
        return lambda: unchanged
    if incremental:
        assert after is not None
        through = min(after[1] + (limit or 500), through)
        where, params = _role_filter(excluded_roles)
        # Bound raw entries, hidden Notes included: an empty visible batch still
        # advances the cursor, and every continuation has a finite amount of work.
        rows = _store_lineage.ordered_rows(
            connection,
            ranges,
            columns=_store_codec.ENTRY_COLUMNS,
            where=where,
            params=params,
            lower=after[1],
            upper=through,
        )
        has_more, page_floor = False, None
        if complete_runs:
            # The Runs these rows touch are read below, with their side rows.
            batch = _store_codec.EntryBatch(rows)
        else:
            batch = _store_codec.select_batch(connection, rows)
    else:
        batch, has_more, page_floor = _page(
            connection,
            state,
            ranges,
            limit=limit,
            before_message_id=before_message_id,
            before_sequence=before_sequence,
            expected_generation_id=expected_generation_id,
            excluded_roles=excluded_roles,
            complete_run_segment=complete_run_segment,
            # The Runs the page touches are read below, with their side rows.
            rows_only=complete_runs,
        )
    if complete_runs and batch.rows:
        # A semantic element replaces its entire Run. Expand either page edge
        # to the visible Run boundaries in this same database snapshot; a
        # client never joins partial children or overwrites a newer Run tail
        # with an older page. The requested record limit is a soft boundary.
        keys = {
            int(row["run_key"])
            for row in (batch.rows[0], batch.rows[-1])
            if row["run_key"] is not None
        }
        floor = int(batch.rows[0]["seq"])
        ceiling = int(batch.rows[-1]["seq"]) + 1
        for key in keys:
            first = _store_history.view_seq(
                connection, ranges, where="e.run_key = ?", params=(key,), newest=False
            )
            last = _store_history.view_seq(connection, ranges, where="e.run_key = ?", params=(key,))
            if first is not None:
                floor = min(floor, first)
            if last is not None:
                ceiling = max(ceiling, last + 1)
        where, params = _role_filter(excluded_roles)
        batch = _store_history.view_batch(
            connection, ranges, where=where, params=params, lower=floor, upper=ceiling
        )
        through = max(through, ceiling)
        if not incremental:
            # Run boundaries may include hidden Notes; a before cursor must
            # anchor a visible entry, as the next page read validates it.
            page_floor = int(batch.rows[0]["seq"])
            has_more = (
                _store_history.view_seq(
                    connection, ranges, where=where, params=params, upper=page_floor
                )
                is not None
            )
    if incremental and after is not None:
        # A new occurrence also changes the edit control on an earlier page.
        # Include the records past the requested limit that a complete Run adds.
        user_ids = list(
            {
                str(row["entry_id"])
                for row in batch.rows
                if row["role"] == "user" and row["seq"] >= after[1]
            }
        )
        prefix = _store_lineage.clip(ranges, 0, after[1])
        if next(_latest_user_positions(connection, prefix, user_ids), None) is not None:
            return chat_history_snapshot(
                connection,
                address,
                limit=limit,
                before_message_id=None,
                before_sequence=None,
                expected_generation_id=expected_generation_id,
                excluded_roles=excluded_roles,
                complete_run_segment=complete_run_segment,
                background_tool_names=background_tool_names,
                background_note_marker=background_note_marker,
                complete_runs=complete_runs,
                include_inherited=include_inherited,
                include_summary_state=include_summary_state,
                lookup_historical_output=lookup_historical_output,
            )
    editable = _editable_sequences(connection, full_view, batch)
    if include_summary_state:
        usage = _store_history.session_usage(connection, state)
        context = _store_history.context_batch(connection, full_view)
        run_usage = _store_history.latest_run_usage(connection, full_view, context)
        output_rows = _output_measurement_rows(connection, full_view)
        historical_speed = (
            lookup_historical_output(
                _historical_output_candidates(
                    connection, full_view, output_rows.get("output_speed")
                )
            )
            if lookup_historical_output is not None
            and before_message_id is None
            and before_sequence is None
            else None
        )
        background = _background_records(
            connection,
            ranges,
            tool_names=background_tool_names,
            note_marker=background_note_marker,
            lower=after[1] if incremental and after is not None else 0,
            upper=through,
        )
    else:
        usage, run_usage, historical_speed = {}, None, None
        context, output_rows, background = _store_codec.EntryBatch([]), {}, []
    has_newer = through < int(state["next_seq"])
    runs = _page_runs(connection, ranges, batch, through=through, incremental=incremental)

    def decode() -> SessionChatHistorySnapshot:
        from core.chat import output_measurements

        output = {
            name: output_measurements(
                json.loads(row["usage_extra_json"]),
                model=row["model"],
                message_id=row["entry_id"],
            ).get(name)
            for name, row in output_rows.items()
        }
        return SessionChatHistorySnapshot(
            page=SessionMessagePage(
                messages=tuple(batch.messages()),
                has_more=has_more,
                editable_sequences=editable,
                before_cursor=(
                    _encode_chat_history_cursor(generation, page_floor)
                    if has_more and page_floor is not None
                    else None
                ),
                record_sequences=tuple(int(row["seq"]) for row in batch.rows),
                record_run_ids=tuple(
                    None if row["run_key"] is None else batch.run_ids[int(row["run_key"])]
                    for row in batch.rows
                ),
            ),
            session_usage=usage,
            run_usage=run_usage,
            context_messages=tuple(context.messages()),
            background_records=tuple(background),
            generation_id=generation,
            after_cursor=_encode_chat_history_cursor(generation, through),
            incremental=incremental,
            has_newer=has_newer,
            runs=runs,
            output_speed=historical_speed or output.get("output_speed"),
            output_latency=output.get("output_latency"),
        )

    return decode


def _unchanged_history_snapshot(generation: str, through: int) -> SessionChatHistorySnapshot:
    return SessionChatHistorySnapshot(
        page=SessionMessagePage(messages=(), has_more=False),
        session_usage={},
        context_messages=(),
        background_records=(),
        generation_id=generation,
        after_cursor=_encode_chat_history_cursor(generation, through),
        incremental=True,
        unchanged=True,
    )
