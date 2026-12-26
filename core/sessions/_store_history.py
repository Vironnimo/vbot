"""History reads in a supplied snapshot, each against one explicit view.

- **Current view**: the Session's own non-superseded entries plus the entries
  it inherits through lineage (see ``_store_lineage``). Provider history,
  Recall context, counts, notes and the Skill cache read it.
- **Own audit**: every entry the Session wrote itself, superseded ones
  included, from its fork point on. Materialized copies of inherited history
  precede the fork point and are not the Session's own.
- **Own spend**: the usage of the own audit's Assistant entries.
"""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import chain, groupby
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_codec,
    _store_conversation,
    _store_lineage,
    _store_metadata,
    _store_values,
    _store_visibility,
)
from core.sessions._store_compression import decode_payload
from core.sessions._types import (
    SKILL_CONTEXT_NOTE_PREFIX,
    SKILL_TOOL_MESSAGE_NAME,
    JsonObject,
    SessionReadBatch,
    SessionReadCursor,
    SessionRunRecord,
    SessionRunResult,
    SessionToolResultText,
)
from core.sessions.errors import SessionNotFoundError
from core.sessions.search_content import RECALL_SOURCE_SQL
from core.usage import MAX_REQUEST_TOKENS

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.sessions._store_lineage import ViewRange
    from core.sessions._types import SessionAddress

# Entry predicates over ``entries AS e`` that read one side table each.
HAS_TEXT = (
    "EXISTS (SELECT 1 FROM entry_text AS t WHERE t.entry_key = e.entry_key "
    "AND (NULLIF(t.content, '') IS NOT NULL "
    "OR (t.blocks_json IS NOT NULL AND json_array_length(t.blocks_json) > 0)))"
)
TEXT_PREFIX = (
    "EXISTS (SELECT 1 FROM entry_text AS t WHERE t.entry_key = e.entry_key "
    "AND substr(t.content, 1, ?) = ?)"
)
RESULT_OF_TOOL = (
    "EXISTS (SELECT 1 FROM tool_calls AS c WHERE c.result_entry_key = e.entry_key AND c.name = ?)"
)


def current_view(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    expected_generation_id: str | None = None,
) -> tuple[sqlite3.Row, tuple[ViewRange, ...]]:
    """Return one live Session's row and its current view."""
    state = _store_values._require_live(connection, address)
    if expected_generation_id is not None and str(state["generation_id"]) != expected_generation_id:
        raise SessionNotFoundError(f"session generation changed: {address.session_id}")
    return state, _store_lineage.view_ranges(connection, int(state["session_key"]))


def own_floor(state: sqlite3.Row) -> int:
    """The first seq of the Session's own history: its fork point, else 0."""
    return int(state["fork_point_seq"] or 0)


def view_batch(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    *,
    where: str = "",
    params: Sequence[Any] = (),
    lower: int = 0,
    upper: int = _store_lineage.MAX_SEQ,
    descending: bool = False,
    limit: int | None = None,
) -> _store_codec.EntryBatch:
    """Read current-view entries in seq order with their side rows."""
    rows = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns=_store_codec.ENTRY_COLUMNS,
        where=where,
        params=params,
        lower=lower,
        upper=upper,
        descending=descending,
        limit=limit,
    )
    return _store_codec.select_batch(connection, rows)


def view_seq(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    *,
    where: str,
    params: Sequence[Any] = (),
    lower: int = 0,
    upper: int = _store_lineage.MAX_SEQ,
    newest: bool = True,
    role_index: bool = False,
) -> int | None:
    """Return the newest (or oldest) current-view seq matching *where*."""
    rows = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns="e.seq",
        where=where,
        params=params,
        lower=lower,
        upper=upper,
        descending=newest,
        limit=1,
        role_index=role_index,
    )
    return None if not rows else int(rows[0][0])


def _own_audit(connection: sqlite3.Connection, state: sqlite3.Row, lower: int) -> list[sqlite3.Row]:
    return connection.execute(
        f"SELECT {_store_codec.ENTRY_COLUMNS}, {_store_lineage.own_current()} AS is_current "
        "FROM entries AS e "
        "WHERE e.session_key = ? AND e.seq >= ? ORDER BY e.seq",
        (state["session_key"], max(lower, own_floor(state))),
    ).fetchall()


# -- Usage -------------------------------------------------------------------


_SESSION_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)


def _usage_sum(key: str) -> str:
    # Keep the common case column-only. An exceptional total needs the same proof
    # as in-memory Usage: an array of bounded physical counts with that exact sum.
    path = f"'$.request_token_parts.{key}'"
    valid = f"part.type = 'integer' AND part.atom BETWEEN 0 AND {MAX_REQUEST_TOKENS}"
    return f"""COALESCE(SUM(CASE
        WHEN a.{key} BETWEEN 0 AND {MAX_REQUEST_TOKENS} THEN a.{key}
        WHEN a.{key} > {MAX_REQUEST_TOKENS}
            AND json_type(a.usage_extra_json, {path}) = 'array'
            AND a.{key} = (SELECT SUM(CASE WHEN {valid} THEN part.atom END)
                FROM json_each(a.usage_extra_json, {path}) AS part
                HAVING COUNT(*) = COUNT(CASE WHEN {valid} THEN 1 END))
            THEN a.{key}
        ELSE 0 END), 0) AS {key}"""


_USAGE_SUMS = ", ".join(_usage_sum(key) for key in _SESSION_USAGE_KEYS)
_USAGE_SQL = f"""
SELECT {_USAGE_SUMS}
FROM entries AS e
JOIN assistant_entries AS a ON a.entry_key = e.entry_key
WHERE e.session_key = ? AND e.role = 'assistant' AND e.seq >= ? AND a.usage_present = 1
"""


def session_usage(connection: sqlite3.Connection, state: sqlite3.Row) -> JsonObject:
    """Sum the Session's own spend: its Assistant usage, superseded turns included.

    A fork's inherited prefix is the origin's spend and is not counted. The
    shape matches ``core.chat.usage.aggregate_session_usage``.
    """
    row = connection.execute(_USAGE_SQL, (state["session_key"], own_floor(state))).fetchone()
    return {key: int(row[key]) for key in _SESSION_USAGE_KEYS}


def latest_run_usage(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    context: _store_codec.EntryBatch,
) -> JsonObject | None:
    """Sum the visible steps of the Run that supplied the latest Assistant Usage."""
    latest = next(
        (
            row
            for row in reversed(context.rows)
            if row["role"] == "assistant" and context.assistants[row["entry_key"]]["usage_present"]
        ),
        None,
    )
    if latest is None or latest["run_key"] is None:
        return None
    sql, params = _store_lineage.view_query(
        ranges,
        _USAGE_SUMS,
        joins="JOIN assistant_entries AS a ON a.entry_key = e.entry_key",
        where="e.run_key = ? AND a.usage_present = 1",
    )
    return dict(connection.execute(sql, (*params, latest["run_key"])).fetchone())


_USAGE_ASSISTANT = (
    "e.role = 'assistant' AND EXISTS (SELECT 1 FROM assistant_entries AS a "
    "WHERE a.entry_key = e.entry_key AND a.usage_present = 1)"
)
_CONTEXT_CHECKPOINT = (
    "e.role = 'compaction_checkpoint' AND EXISTS (SELECT 1 FROM checkpoint_entries AS k "
    "WHERE k.entry_key = e.entry_key AND k.context_tokens_after IS NOT NULL)"
)


def context_batch(
    connection: sqlite3.Connection, ranges: Sequence[ViewRange]
) -> _store_codec.EntryBatch:
    """The entries the Context projection reads: the newest anchor and what follows it.

    The anchor is the newest Assistant step with Usage or Compaction checkpoint
    with a post-Compaction size. A checkpoint anchor keeps the newest Assistant
    step with Usage before it, which records the window its Context fills.
    """
    # Each role can seek independently in entries_by_role. A combined OR
    # walks unrelated entries to find the newest match.
    assistant = view_seq(connection, ranges, where=_USAGE_ASSISTANT, role_index=True)
    checkpoint = view_seq(
        connection,
        ranges,
        where=_CONTEXT_CHECKPOINT,
        lower=0 if assistant is None else assistant + 1,
        role_index=True,
    )
    anchor = assistant if checkpoint is None else checkpoint
    if anchor is None:
        return _store_codec.EntryBatch([])
    rows = _store_lineage.ordered_rows(
        connection, ranges, columns=_store_codec.ENTRY_COLUMNS, lower=anchor
    )
    if checkpoint is not None and assistant is not None:
        rows = [
            *_store_lineage.ordered_rows(
                connection,
                ranges,
                columns=_store_codec.ENTRY_COLUMNS,
                lower=assistant,
                upper=assistant + 1,
            ),
            *rows,
        ]
    return _store_codec.select_batch(connection, rows)


def status_snapshot(
    connection: sqlite3.Connection, address: SessionAddress
) -> Callable[[], tuple[str | None, int, JsonObject | None, JsonObject, list[ChatMessage]]]:
    """Read the status facts: first entry time, User count, latest usage, spend and Context."""
    state, ranges = current_view(connection, address)
    first = _store_lineage.ordered_rows(connection, ranges, columns="e.created_at", limit=1)
    user_count = sum(
        int(
            connection.execute(
                "SELECT COUNT(*) FROM entries AS e WHERE e.role = 'user' AND "
                + _store_lineage.range_predicate(),
                _store_lineage.range_params(view_range),
            ).fetchone()[0]
        )
        for view_range in ranges
    )
    latest = view_batch(connection, ranges, where=_USAGE_ASSISTANT, descending=True, limit=1)
    usage = session_usage(connection, state)
    context = context_batch(connection, ranges)
    return lambda: (
        None if not first else str(first[0][0]),
        user_count,
        None if not latest.rows else latest.message(latest.rows[0]).usage,
        usage,
        context.messages(),
    )


# -- Whole views -----------------------------------------------------------------


def messages(
    connection: sqlite3.Connection, address: SessionAddress
) -> Callable[[], list[ChatMessage]]:
    """The own audit: every entry this Session wrote, superseded ones included."""
    state = _store_values._require_live(connection, address)
    batch = _store_codec.select_batch(connection, _own_audit(connection, state, 0))
    return batch.consume_messages


def active_messages(
    connection: sqlite3.Connection, address: SessionAddress
) -> Callable[[], list[ChatMessage]]:
    """The current view, inherited history included."""
    _state, ranges = current_view(connection, address)
    return view_batch(connection, ranges).consume_messages


def run_history(
    connection: sqlite3.Connection,
    address: SessionAddress,
    expected_generation_id: str | None,
) -> Callable[[], tuple[list[ChatMessage], SessionReadCursor, JsonObject]]:
    """Read the active lineage, its cursor and own-audit Usage from one snapshot."""
    state, ranges = current_view(connection, address, expected_generation_id=expected_generation_id)
    batch = view_batch(connection, ranges)
    cursor = _cursor_of(state)
    usage = session_usage(connection, state)
    return lambda: (batch.consume_messages(), cursor, usage)


def active_user_message_count(
    connection: sqlite3.Connection, address: SessionAddress, *, limit: int
) -> int:
    """Count at most ``limit`` current User entries without loading their content."""
    if limit <= 0:
        raise ChatSessionError("user Message count limit must be positive")
    _state, ranges = current_view(connection, address)
    return len(
        _store_lineage.ordered_rows(
            connection, ranges, columns="e.seq", where="e.role = 'user'", limit=limit
        )
    )


def title_user_rows(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    state: sqlite3.Row,
    *,
    columns: str,
    upper: int = _store_lineage.MAX_SEQ,
    limit: int = 2,
) -> list[sqlite3.Row]:
    """Read the User entries that can name this conversation, in title-source order."""
    return _store_lineage.ordered_rows(
        connection,
        ranges,
        columns=columns,
        where="e.role = 'user' AND NOT EXISTS (SELECT 1 FROM user_entry_senders s "
        "WHERE s.entry_key = e.entry_key AND s.source_kind = 'session')",
        lower=_store_metadata.title_source_floor(state),
        upper=upper,
        limit=limit,
        role_index=True,
    )


def title_user_messages(
    connection: sqlite3.Connection,
    address: SessionAddress,
    before: int | None,
    expected_generation_id: str | None,
) -> Callable[[], list[tuple[int, ChatMessage]]]:
    state, ranges = current_view(connection, address, expected_generation_id=expected_generation_id)
    rows = title_user_rows(
        connection,
        ranges,
        state,
        columns=_store_codec.ENTRY_COLUMNS,
        upper=before if before is not None else _store_lineage.MAX_SEQ,
    )
    batch = _store_codec.select_batch(connection, rows)
    return lambda: [(int(row["seq"]), batch.message(row)) for row in rows]


def tool_result_persisted(
    connection: sqlite3.Connection, address: SessionAddress, run_id: str, tool_call_id: str
) -> bool:
    """Check the issuing Run, excluding even locally materialized inherited calls."""
    state = _store_values._require_live(connection, address)
    row = connection.execute(
        "SELECT 1 FROM tool_calls AS c JOIN entries AS e ON e.entry_key = c.entry_key "
        "JOIN runs AS r ON r.run_key = e.run_key "
        "WHERE c.call_id = ? AND r.session_key = ? AND r.run_id = ? "
        "AND r.inherited = 0 AND c.result_entry_key IS NOT NULL LIMIT 1",
        (tool_call_id, state["session_key"], run_id),
    ).fetchone()
    return row is not None


def tool_result_payload(
    connection: sqlite3.Connection, address: SessionAddress, payload_id: str, owner_name: str
) -> str | None:
    """Return the JSON text of one payload *owner_name* attached to a visible Tool Result.

    The payload is visible while the Tool Result entry it was stored with is in
    the Session's current view, own or inherited. A materialized copy keeps the
    payload id, but one view never shows the original and a copy together.
    """
    _state, ranges = current_view(connection, address)
    visible = " OR ".join(f"({_store_lineage.range_predicate('r')})" for _ in ranges)
    params: list[Any] = [payload_id, owner_name]
    for view_range in ranges:
        params.extend(_store_lineage.range_params(view_range))
    # CROSS JOIN fixes the order: the payload id index finds the few candidate
    # rows, and only their result entries are tested against the view.
    row = connection.execute(
        "SELECT COALESCE(p.sealed_payload, p.payload_json) FROM tool_result_payloads AS p "
        "CROSS JOIN tool_calls AS c ON c.call_key = p.call_key "
        "CROSS JOIN entries AS r ON r.entry_key = c.result_entry_key "
        f"WHERE p.payload_id = ? AND p.owner_name = ? AND ({visible}) LIMIT 1",
        params,
    ).fetchone()
    return None if row is None else str(row[0])


def tool_result_payload_by_id(
    connection: sqlite3.Connection, payload_id: str, owner_name: str
) -> str | None:
    """Return the JSON text of payload *payload_id* of *owner_name* in any Session.

    Copies of one payload share its id and content. Ignore legacy copies
    that retained the payload without its Result.
    """
    row = connection.execute(
        "SELECT COALESCE(p.sealed_payload, p.payload_json) FROM tool_result_payloads AS p "
        "JOIN tool_calls AS c ON c.call_key = p.call_key "
        "WHERE p.payload_id = ? AND p.owner_name = ? AND c.result_entry_key IS NOT NULL LIMIT 1",
        (payload_id, owner_name),
    ).fetchone()
    return None if row is None else str(row[0])


def latest_note(
    connection: sqlite3.Connection, address: SessionAddress, *, content_prefix: str
) -> Callable[[], ChatMessage | None]:
    """Load the newest current Note whose content starts with *content_prefix*."""
    if not content_prefix:
        raise ChatSessionError("note prefix must be non-empty")
    _state, ranges = current_view(connection, address)
    batch = view_batch(
        connection,
        ranges,
        where=f"e.role = 'note' AND {TEXT_PREFIX}",
        params=(len(content_prefix), content_prefix),
        descending=True,
        limit=1,
    )
    return lambda: None if not batch.rows else batch.message(batch.rows[0])


def recent_tool_results(
    connection: sqlite3.Connection,
    address: SessionAddress,
    expected_generation_id: str | None,
    *,
    started_after: str | None,
    limit: int,
    max_characters: int,
) -> Callable[[], Iterator[SessionToolResultText]]:
    """Read the current view's Tool Results the Model received, newest first.

    Results of calls a program made inside a Tool are left out: the Model never
    saw them. Entries before a Compaction count. *started_after*, a canonical
    timestamp, keeps only calls that started later. The iterator decodes one
    result at a time and ends before content beyond *max_characters* in total.
    """
    _state, ranges = current_view(
        connection, address, expected_generation_id=expected_generation_id
    )
    where = "e.role = 'tool' AND e.programmatic = 0"
    params: list[Any] = []
    if started_after is not None:
        where += (
            " AND EXISTS (SELECT 1 FROM tool_calls AS c "
            "WHERE c.result_entry_key = e.entry_key AND c.started_at > ?)"
        )
        params.append(started_after)
    keys = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns="e.entry_key",
        where=where,
        params=params,
        descending=True,
        limit=limit,
        role_index=True,
    )
    rows = {
        int(row["result_entry_key"]): row
        for row in connection.execute(
            "SELECT c.result_entry_key, t.content, t.content_zstd, "
            "p.arguments_json, p.arguments_json_zstd FROM json_each(?) AS wanted "
            "CROSS JOIN tool_calls AS c ON c.result_entry_key = wanted.value "
            "JOIN tool_call_payloads AS p ON p.call_key = c.call_key "
            "JOIN entry_text AS t ON t.entry_key = c.result_entry_key",
            (json.dumps([int(row[0]) for row in keys]),),
        )
    }

    def decode() -> Iterator[SessionToolResultText]:
        characters = 0
        for key in keys:
            row = rows.get(int(key[0]))
            if row is None:
                continue
            content = decode_payload(row["content"], row["content_zstd"])
            if content is None:
                continue
            characters += len(content)
            if characters > max_characters:
                return
            arguments = decode_payload(
                row["arguments_json"], row["arguments_json_zstd"], placeholder="{}"
            )
            yield SessionToolResultText(arguments_json=arguments or "{}", content=content)

    return decode


def current_skill_activation_messages(
    connection: sqlite3.Connection, address: SessionAddress
) -> Callable[[], list[ChatMessage]]:
    """Load the Skill activation candidates the current context can still see.

    Candidates are ``[skill-context]`` Notes and ``skill`` Tool Results after the
    newest current Compaction checkpoint; the caller decides which of them carry
    a valid activation.
    """
    _state, ranges = current_view(connection, address)
    checkpoint = view_seq(connection, ranges, where="e.role = 'compaction_checkpoint'")
    batch = view_batch(
        connection,
        ranges,
        where=(f"(e.role = 'note' AND {TEXT_PREFIX}) OR (e.role = 'tool' AND {RESULT_OF_TOOL})"),
        params=(len(SKILL_CONTEXT_NOTE_PREFIX), SKILL_CONTEXT_NOTE_PREFIX, SKILL_TOOL_MESSAGE_NAME),
        lower=0 if checkpoint is None else checkpoint + 1,
    )
    return batch.consume_messages


# -- Read cursors ------------------------------------------------------------

_CURSOR_COLUMNS = """
    session_key, generation_id, history_revision, next_seq, last_entry_id,
    cursor_floor_revision, cursor_floor_seq, fork_point_seq
"""


def _cursor_of(state: sqlite3.Row) -> SessionReadCursor:
    next_seq = int(state["next_seq"])
    return SessionReadCursor(
        str(state["generation_id"]),
        int(state["history_revision"]),
        next_seq,
        state["last_entry_id"],
    )


def _cursor_continues(state: sqlite3.Row, cursor: SessionReadCursor) -> bool:
    """Edits/takeovers raise the sequence floor; metadata rewrites the revision floor."""
    return (
        cursor.generation_id == str(state["generation_id"])
        and cursor.history_revision >= int(state["cursor_floor_revision"])
        and 0 <= cursor.next_seq <= int(state["next_seq"])
        and cursor.next_seq >= int(state["cursor_floor_seq"])
    )


def cursor_is_current(
    connection: sqlite3.Connection, address: SessionAddress, cursor: SessionReadCursor
) -> bool:
    """Whether *cursor* still names the Session's newest entry, without reading history."""
    state = _store_values._require_live(connection, address, columns=_CURSOR_COLUMNS)
    return (
        _cursor_continues(state, cursor)
        and cursor.next_seq == int(state["next_seq"])
        and cursor.last_message_id == state["last_entry_id"]
    )


@dataclass
class HistoryDelta:
    """Selected entries after a cursor, awaiting Message reconstruction."""

    batch: _store_codec.EntryBatch
    audit_rows: list[sqlite3.Row]
    view_rows: list[sqlite3.Row]
    cursor: SessionReadCursor
    inherited_count: int
    active_owned: tuple[bool, ...]


def message_rows_since(
    connection: sqlite3.Connection, address: SessionAddress, cursor: SessionReadCursor | None
) -> HistoryDelta | None:
    """Select the own audit and the current view after *cursor*, or all of both.

    ``None`` means the cursor cannot be continued: another generation, an edit
    or takeover after it, or a different entry before it.
    """
    state = _store_values._require_live(connection, address, columns=_CURSOR_COLUMNS)
    current = _cursor_of(state)
    start = 0
    if cursor is not None:
        if not _cursor_continues(state, cursor):
            return None
        if (
            cursor.next_seq == current.next_seq
            and cursor.last_message_id == current.last_message_id
        ):
            # The Session row names its newest entry, so a current cursor needs no read.
            return HistoryDelta(_store_codec.EntryBatch([]), [], [], current, 0, ())
        start = cursor.next_seq
    ranges = _store_lineage.view_ranges(connection, int(state["session_key"]))
    if cursor is not None:
        anchor = None if start == 0 else _store_lineage.entry_id_at(connection, ranges, start - 1)
        if anchor != cursor.last_message_id:
            return None
    # At and after the fork point every current entry is already in the audit.
    # Read just the visible prefix separately, including materialized copies.
    floor = own_floor(state)
    view = _store_lineage.ordered_rows(
        connection, ranges, columns=_store_codec.ENTRY_COLUMNS, lower=start, upper=floor
    )
    inherited_count = len(view)
    audit = _own_audit(connection, state, start)
    batch = _store_codec.select_batch(connection, [*audit, *view] if view else audit)
    view.extend(row for row in audit if row["is_current"])
    return HistoryDelta(
        batch,
        audit,
        view,
        current,
        inherited_count,
        tuple(row["session_key"] == state["session_key"] for row in view),
    )


def read_batch(delta: HistoryDelta) -> SessionReadBatch:
    """Decode a selected delta into Messages, each entry once."""
    if not delta.inherited_count and len(delta.view_rows) == len(delta.audit_rows):
        # No inherited or superseded entries: both views are the same ordered batch.
        audit = view = tuple(delta.batch.consume_messages())
    else:
        audit = tuple(delta.batch.message(row) for row in delta.audit_rows)
        view = tuple(delta.batch.message(row) for row in delta.view_rows)
    return SessionReadBatch(
        audit,
        delta.cursor,
        view,
        delta.inherited_count,
        delta.active_owned,
        tuple(int(row["seq"]) for row in delta.view_rows),
    )


# -- Runs ------------------------------------------------------------------------

_RUN_COLUMNS = "r.run_key, r.run_id, r.work_id, r.start_seq, r.end_entry_key"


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
        "AND r.inherited = 0 AND r.end_entry_key IS NOT NULL "
        "ORDER BY r.start_seq DESC, r.run_key DESC LIMIT 1",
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
    _, _, batch = run_batch(connection, address, run_id, expected_generation_id)
    return batch.consume_messages


def run_batch(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    expected_generation_id: str | None,
) -> tuple[int, tuple[ViewRange, ...], _store_codec.EntryBatch]:
    """Keep the complete current view alongside the Run for positional checks."""
    state, ranges, key = _run_view(connection, address, run_id, expected_generation_id)
    batch = (
        _store_codec.EntryBatch([])
        if key is None
        else view_batch(connection, ranges, where="e.run_key = ?", params=(key,))
    )
    return own_floor(state), ranges, batch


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


def _summary_batch(connection: sqlite3.Connection, run: sqlite3.Row) -> _store_codec.EntryBatch:
    return _store_codec.select_entries(connection, "e.entry_key = ?", (run["end_entry_key"],))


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
            f"SELECT {_RUN_COLUMNS} FROM runs AS r WHERE r.session_key = ? "
            "AND r.inherited = 0 AND r.end_entry_key IS NOT NULL "
            "ORDER BY r.start_seq DESC, r.run_key DESC LIMIT 1",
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
    assistant = _store_codec.select_entries(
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


_RUN_RECORD_FIELDS = (
    "r.run_id, r.run_kind, r.status, r.started_at, r.completed_at, r.duration_ms, "
    "r.timing_started_at, r.completion_reason, r.iteration_count, r.changed_files, "
    "r.lines_added, r.lines_removed"
)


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


def reflection_runs(connection: sqlite3.Connection, address: SessionAddress) -> list[JsonObject]:
    """Read each settled review attempt, including retries in the same live fork.

    Review ownership was captured in the original Agent scope. Return the
    review's own address so callers retain that attribution after source moves.
    """
    source = _store_values._require_live(connection, address)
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


# -- Recall ------------------------------------------------------------------------

_RECALL_TEXT = (
    "(SELECT COALESCE(session_text(t.content, t.content_zstd), t.search_text, '') FROM entry_text AS t "
    "WHERE t.entry_key = e.entry_key)"
)
_RECALL_HAS_TEXT = (
    "EXISTS (SELECT 1 FROM entry_text AS t WHERE t.entry_key = e.entry_key "
    "AND octet_length(COALESCE(t.content, t.search_text, '')) > 0)"
)


def recall_context(
    connection: sqlite3.Connection,
    address: SessionAddress,
    message_id: str,
    *,
    expected_generation_id: str | None = None,
    message_index: int | None = None,
    include_source: bool = False,
    full_text_bytes: int | None = None,
) -> list[JsonObject]:
    """Read the enclosing question and final answer of one current hit.

    Only current conversation text is projected; the caller already has the
    hit. An anchor an edit replaced returns no context. Public ids may repeat;
    without a sequence, an ambiguous id returns no context. With include_source,
    return the full anchor and neighbors so the reader can mask before clipping.
    full_text_bytes requests complete neighbors within the supplied byte limit.
    """
    try:
        _, ranges = current_view(connection, address, expected_generation_id=expected_generation_id)
    except SessionNotFoundError:
        if expected_generation_id is not None:
            raise
        return []
    anchor = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns="e.seq, e.role",
        where=f"e.entry_id = ? AND e.searchable = 1 AND {RECALL_SOURCE_SQL}",
        params=(message_id,),
        lower=0 if message_index is None else message_index,
        upper=_store_lineage.MAX_SEQ if message_index is None else message_index + 1,
        descending=True,
        limit=2,
    )
    if len(anchor) != 1:
        return []
    seq = int(anchor[0]["seq"])
    wanted = {seq} if include_source else set()
    if anchor[0]["role"] in {"user", "assistant"}:
        user = f"e.role = 'user' AND {RECALL_SOURCE_SQL}"
        first = view_seq(connection, ranges, where=user, upper=seq + 1)
        if first is not None:
            following = view_seq(connection, ranges, where=user, lower=seq + 1, newest=False)
            answer = view_seq(
                connection,
                ranges,
                where=f"e.role = 'assistant' AND e.searchable = 1 AND {_RECALL_HAS_TEXT} AND {RECALL_SOURCE_SQL}",
                lower=first + 1,
                upper=_store_lineage.MAX_SEQ if following is None else following,
            )
            wanted.update(value for value in (first, answer) if value is not None and value != seq)
    elif anchor[0]["role"] != "compaction_checkpoint":
        return []
    if full_text_bytes is not None:
        # A source needed only to mask a Passage is outside the returned context.
        text_column = (
            f"CASE WHEN e.seq = {seq} THEN {_RECALL_TEXT} END" if include_source else "NULL"
        )
    else:
        text_column = _RECALL_TEXT if include_source else f"session_slice({_RECALL_TEXT}, 0, 801)"
    rows = [
        row
        for value in sorted(wanted)
        for row in _store_lineage.ordered_rows(
            connection,
            ranges,
            columns=f"e.entry_key, e.seq, e.entry_id, e.role, e.created_at, {text_column} AS text",
            lower=value,
            upper=value + 1,
        )
    ]
    full = (
        {}
        if full_text_bytes is None
        else _store_conversation.full_text(
            connection, [row for row in rows if row["seq"] != seq], full_text_bytes
        )
    )
    clipped = not include_source and full_text_bytes is None
    return [
        {
            "message_index": int(row["seq"]),
            "message_id": str(row["entry_id"]),
            "role": str(row["role"]),
            "timestamp": str(row["created_at"]),
            "text": text[:800] if clipped else text,
            "truncated": clipped and len(text) > 800,
            **({"anchor": True} if include_source and row["seq"] == seq else {}),
        }
        for row in rows
        if (text := full.get(row["entry_key"], row["text"]))
    ]
