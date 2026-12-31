"""The WebUI chat history projection: pages, appends and their Runs, from one snapshot."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_auto_resume,
    _store_command_status,
    _store_context,
    _store_decode,
    _store_history,
    _store_lineage,
    _store_run_history,
    _store_values,
    _store_visibility,
)
from core.sessions._io import _encode_chat_history_cursor
from core.sessions._store_timeline_window import select_window
from core.sessions._types import (
    JsonObject,
    RunRetryCandidate,
    SessionChatHistorySnapshot,
    SessionMessagePage,
)
from core.sessions.errors import SessionPageCursorError

if TYPE_CHECKING:
    from core.sessions._store_lineage import ViewRange
    from core.sessions._types import SessionAddress


# A Note that records a Model fallback switch, a goal change, delivered
# Sub-Agent messages or sent widget states is also a display notice.
_INLINE_NOTE = (
    "(e.role = 'note' AND (EXISTS "
    "(SELECT 1 FROM note_goal_events AS g WHERE g.entry_key = e.entry_key) OR EXISTS "
    "(SELECT 1 FROM note_subagent_messages AS s WHERE s.entry_key = e.entry_key) OR EXISTS "
    "(SELECT 1 FROM note_widget_states AS w WHERE w.entry_key = e.entry_key)))"
)
_DISPLAY_NOTE = (
    f"({_INLINE_NOTE} OR (e.role = 'note' AND EXISTS "
    "(SELECT 1 FROM note_model_fallbacks AS f WHERE f.entry_key = e.entry_key)))"
)
_VISIBLE = f"(e.role NOT IN ('note', 'history_edit') OR {_DISPLAY_NOTE})"
_STANDALONE = f"(e.run_key IS NULL AND {_INLINE_NOTE})"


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


def _latest_output_measurements(
    connection: sqlite3.Connection, ranges: Sequence[ViewRange]
) -> JsonObject:
    """Find the newest valid sample for each metric in the current Session view."""
    from core.chat import output_measurements

    latest: JsonObject = {}
    for metric in ("speed", "latency"):
        field = f"output_{metric}"
        for span in reversed(ranges):
            rows = connection.execute(
                "SELECT e.model, e.entry_id, a.usage_extra_json "
                f"FROM assistant_output_samples AS s INDEXED BY assistant_by_{metric} "
                "CROSS JOIN entries AS e ON e.session_key = s.session_key AND e.seq = s.seq "
                "CROSS JOIN assistant_entries AS a ON a.entry_key = e.entry_key "
                # SQLite transfers the Session equality across the join, but
                # the sample index needs explicit sequence bounds for a fork.
                f"WHERE s.has_{metric} AND s.seq >= ? AND s.seq < ? "
                f"AND {_store_lineage.range_predicate()} ORDER BY s.seq DESC",
                (span.from_seq, span.upto_seq, *_store_lineage.range_params(span)),
            )
            with closing(rows):
                for row in rows:
                    measurement = output_measurements(
                        json.loads(row["usage_extra_json"]),
                        model=row["model"],
                        message_id=row["entry_id"],
                    ).get(field)
                    if measurement is not None:
                        latest[field] = measurement
                        break
            if field in latest:
                break
    return latest


def _editable(batch: _store_decode.EntryBatch, row: sqlite3.Row, takeover_seq: int) -> bool:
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
    seq = _store_history.view_seq(
        connection, ranges, where="e.role = 'agent_takeover'", role_index=True
    )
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
    connection: sqlite3.Connection, ranges: Sequence[ViewRange], batch: _store_decode.EntryBatch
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


def _message_page(
    batch: _store_decode.EntryBatch,
    editable: frozenset[int],
    fork_point: int,
    *,
    has_more: bool = False,
    before_cursor: str | None = None,
    timeline_structure: tuple[JsonObject, ...] = (),
) -> SessionMessagePage:
    return SessionMessagePage(
        messages=tuple(batch.messages()),
        has_more=has_more,
        editable_sequences=editable,
        before_cursor=before_cursor,
        record_sequences=tuple(int(row["seq"]) for row in batch.rows),
        record_run_ids=tuple(
            None if row["run_key"] is None else batch.run_ids[int(row["run_key"])]
            for row in batch.rows
        ),
        fork_point=fork_point,
        timeline_structure=timeline_structure,
    )


def run_page(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    expected_generation_id: str | None,
    *,
    child_limit: int | None = None,
    before_child: str | None = None,
) -> Callable[[], SessionMessagePage]:
    fork_point, full_view, rows = _store_run_history.run_rows(
        connection, address, run_id, expected_generation_id
    )
    if rows and rows[-1]["seq"] - rows[0]["seq"] + 1 > len(rows):
        # A gap can contain standalone display Notes. Earlier child pages
        # need the same children and positions as the complete timeline.
        key = rows[0]["run_key"]
        visible = _store_lineage.ordered_rows(
            connection,
            full_view,
            columns=f"{_store_decode.ENTRY_COLUMNS}, {_STANDALONE} AS standalone",
            where=_VISIBLE,
            lower=rows[0]["seq"],
            upper=rows[-1]["seq"] + 1,
        )
        anchors = (index for index, row in enumerate(visible) if not row["standalone"])
        for left, right in pairwise(anchors):
            if visible[left]["run_key"] == visible[right]["run_key"] == key:
                rows.extend(visible[left + 1 : right])
        rows.sort(key=lambda row: row["seq"])
    batch, structure = select_window(
        connection, rows, child_limit, before=before_child, keep_measurements=before_child is None
    )
    editable = _editable_sequences(connection, full_view, batch)
    return lambda: _message_page(batch, editable, fork_point, timeline_structure=structure)


def _interleaved_run_key(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    row: sqlite3.Row,
) -> int | None:
    """A page can start or end inside a group of standalone display Notes."""
    if row["run_key"] is not None or row["role"] != "note":
        return None

    # Seek the closest visible records on either side. A notice between
    # distinct Runs or at the end of History must stay outside any Run.
    def neighbor(*, earlier: bool) -> int | None:
        matches = _store_lineage.ordered_rows(
            connection,
            ranges,
            columns="e.run_key",
            where=f"{_VISIBLE} AND NOT {_STANDALONE}",
            lower=0 if earlier else row["seq"],
            upper=row["seq"] + 1 if earlier else _store_lineage.MAX_SEQ,
            descending=earlier,
            limit=1,
        )
        return matches[0]["run_key"] if matches else None

    left = neighbor(earlier=True)
    return left if left is not None and left == neighbor(earlier=False) else None


def _extend_page(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    rows: list[sqlite3.Row],
    *,
    where: str,
    params: Sequence[Any],
    lower: int,
    upper: int | None = None,
) -> None:
    """Extend an ordered, nonempty page without rereading the same entries."""

    def read(start: int, stop: int) -> list[sqlite3.Row]:
        return _store_lineage.ordered_rows(
            connection,
            ranges,
            columns=_store_decode.ENTRY_COLUMNS,
            where=where,
            params=params,
            lower=start,
            upper=stop,
        )

    if lower < rows[0]["seq"]:
        rows[:0] = read(lower, rows[0]["seq"])
    if upper is not None and upper > rows[-1]["seq"] + 1:
        rows.extend(read(rows[-1]["seq"] + 1, upper))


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
) -> tuple[_store_decode.EntryBatch, bool, int | None]:
    """With ``rows_only``, let the caller extend the page before selecting payloads."""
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
        columns=_store_decode.ENTRY_COLUMNS,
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
            if start is not None:
                # A standalone notice can precede the first entry attributed
                # to this Run, but still follow the Run's admission.
                _extend_page(
                    connection, ranges, rows, where=where, params=params, lower=int(start[0])
                )
    if rows_only or not rows:
        return _store_decode.EntryBatch(rows), False, None
    batch = _store_decode.select_batch(connection, rows)
    page_floor = int(rows[0]["seq"])
    has_more = (
        _store_history.view_seq(connection, ranges, where=where, params=params, upper=page_floor)
        is not None
    )
    return batch, has_more, page_floor


def _page_runs(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    batch: _store_decode.EntryBatch,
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
        # A proxy and its target count once. Use the exact Result when linked.
        # Even a child stopped before its Result has a declaration persisted
        # before dispatch. An outer call can start before its declaration.
        "(SELECT COUNT(*) FROM tool_invocations AS i "
        "LEFT JOIN entries AS result ON result.entry_key = i.result_entry_key "
        "WHERE i.run_key = r.run_key AND CASE WHEN i.result_entry_key IS NOT NULL "
        "THEN result.programmatic = 0 ELSE NOT EXISTS ("
        "SELECT 1 FROM tool_calls AS c JOIN entries AS a ON a.entry_key = c.entry_key "
        "WHERE a.run_key = i.run_key AND a.programmatic = 1 AND c.result_entry_key IS NULL "
        "AND c.call_id = i.call_id AND c.name = i.name) END) "
        "END AS tool_call_count, "
        f"{_store_visibility.RUN_HISTORY_SCHEDULE_ID} AS schedule_id, "
        f"{_store_visibility.RUN_HISTORY_TASK_INPUT_ID} AS task_input_id "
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
    include_command_statuses: bool = False,
    complete_runs: bool = False,
    child_limit: int | None = None,
    live_run_id: str | None = None,
    after: tuple[str, int] | None = None,
    skip_unchanged: bool = False,
    include_inherited: bool = True,
    include_summary_state: bool = True,
) -> Callable[[], SessionChatHistorySnapshot]:
    """Read one WebUI history projection of the current view from a single snapshot.

    With ``skip_unchanged``, an ``after`` cursor already at the Session's end
    returns an empty ``unchanged`` snapshot, retaining the current retry decision.
    """
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0):
        raise ChatSessionError("message page limit must be a positive integer")
    state, full_view = _store_history.current_view(connection, address)
    fork_point = _store_history.own_floor(state)
    floor = 0 if include_inherited else fork_point
    ranges = _store_lineage.clip(full_view, floor, _store_lineage.MAX_SEQ) if floor else full_view
    generation = str(state["generation_id"])
    incremental = _can_append(state, after) and after is not None and after[1] >= floor
    through = int(state["next_seq"])
    retry = (
        _store_auto_resume.retry_candidate(connection, address, state["session_key"])
        if complete_runs and before_message_id is None and before_sequence is None
        else None
    )
    if skip_unchanged and incremental and after is not None and after[1] == through:
        unchanged = _unchanged_history_snapshot(generation, through, retry)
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
            columns=_store_decode.ENTRY_COLUMNS,
            where=where,
            params=params,
            lower=after[1],
            upper=through,
        )
        has_more, page_floor = False, None
        if complete_runs:
            # Extend to Run boundaries before reading any side rows.
            batch = _store_decode.EntryBatch(rows)
        else:
            batch = _store_decode.select_batch(connection, rows)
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
            # Extend to Run boundaries before reading any side rows.
            rows_only=complete_runs,
        )
    structure: tuple[JsonObject, ...] = ()
    if complete_runs and batch.rows:
        # A semantic element replaces its entire Run. Expand either page edge
        # to the visible Run boundaries in this same database snapshot; a
        # client never joins partial children or overwrites a newer Run tail
        # with an older page. The requested record limit is a soft boundary.
        # Standalone notices (for example a goal change) can fall between
        # records of the same Run, including at either edge of this page.
        run_keys = [int(row["run_key"]) for row in batch.rows if row["run_key"] is not None]
        keys = {run_keys[0], run_keys[-1]} if run_keys else set()
        for index in {0, len(batch.rows) - 1}:
            if (key := _interleaved_run_key(connection, ranges, batch.rows[index])) is not None:
                keys.add(key)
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
        rows = batch.rows
        _extend_page(
            connection, ranges, rows, where=where, params=params, lower=floor, upper=ceiling
        )
        if live_run_id and child_limit:
            from core.sessions._store_live_timeline import live_run_rows

            rows = live_run_rows(
                connection, rows, session_key=int(state["session_key"]), live_run_id=live_run_id
            )
        batch, structure = select_window(connection, rows, child_limit)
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
                include_command_statuses=include_command_statuses,
                complete_runs=complete_runs,
                child_limit=child_limit,
                live_run_id=live_run_id,
                include_inherited=include_inherited,
                include_summary_state=include_summary_state,
            )
    editable = _editable_sequences(connection, full_view, batch)
    if include_summary_state:
        usage = _store_history.session_usage(connection, state)
        context = _store_context.context_batch(connection, full_view)
        run_usage = _store_history.latest_run_usage(connection, full_view, context)
        output = _latest_output_measurements(connection, full_view)
    else:
        usage, run_usage = {}, None
        context, output = _store_decode.EntryBatch([]), {}
    command_statuses = {}
    if include_summary_state and include_command_statuses:
        command_statuses = _store_command_status.read(
            connection,
            int(state["session_key"]),
            lower=after[1] if incremental and after is not None else fork_point,
            upper=through,
        )
    has_newer = through < int(state["next_seq"])
    runs = _page_runs(connection, ranges, batch, through=through, incremental=incremental)

    def decode() -> SessionChatHistorySnapshot:
        return SessionChatHistorySnapshot(
            page=_message_page(
                batch,
                editable,
                fork_point,
                timeline_structure=structure,
                has_more=has_more,
                before_cursor=(
                    _encode_chat_history_cursor(generation, page_floor)
                    if has_more and page_floor is not None
                    else None
                ),
            ),
            session_usage=usage,
            run_usage=run_usage,
            context_messages=tuple(context.messages()),
            command_statuses=command_statuses,
            generation_id=generation,
            after_cursor=_encode_chat_history_cursor(generation, through),
            incremental=incremental,
            has_newer=has_newer,
            runs=runs,
            retry=retry if not has_newer else None,
            output_speed=output.get("output_speed"),
            output_latency=output.get("output_latency"),
        )

    return decode


def _unchanged_history_snapshot(
    generation: str, through: int, retry: RunRetryCandidate | None
) -> SessionChatHistorySnapshot:
    return SessionChatHistorySnapshot(
        page=SessionMessagePage(messages=(), has_more=False),
        session_usage={},
        context_messages=(),
        command_statuses={},
        generation_id=generation,
        after_cursor=_encode_chat_history_cursor(generation, through),
        incremental=True,
        unchanged=True,
        retry=retry,
    )
