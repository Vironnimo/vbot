"""History reads in a supplied snapshot, each against one explicit view.

- **Current view**: the Session's own non-superseded entries plus the entries
  it inherits through lineage (see ``_store_lineage``). Provider history,
  Recall context, counts, notes and the Skill cache read it.
- **Own audit**: every entry the Session wrote itself, superseded ones
  included, from its fork point on. Materialized copies of inherited history
  precede the fork point and are not the Session's own.
- **Own spend**: the usage of the own audit's Assistant entries.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_decode,
    _store_lineage,
    _store_metadata,
    _store_usage_totals,
    _store_values,
)
from core.sessions._store_compression import decode_payload
from core.sessions._types import (
    IMPORT_REMINDER_PREFIX,
    PROJECT_TOOL_MESSAGE_NAME,
    SKILL_CONTEXT_NOTE_PREFIX,
    SKILL_TOOL_MESSAGE_NAME,
    JsonObject,
    RunHistoryPrefix,
    SessionReadBatch,
    SessionReadCursor,
    SessionRunHistory,
    SessionToolResultText,
)
from core.utils.surrogates import replace_lone_surrogates

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.sessions._store_lineage import ViewRange
    from core.sessions._types import SessionAddress


# Entry predicates over ``entries AS e`` that read one side table each.
TEXT_PREFIX = (
    "EXISTS (SELECT 1 FROM entry_text AS t WHERE t.entry_key = e.entry_key "
    "AND substr(t.content, 1, ?) = ?)"
)
RESULT_OF_TOOL = (
    "EXISTS (SELECT 1 FROM tool_calls AS c WHERE c.result_entry_key = e.entry_key AND c.name = ?)"
)
USAGE_ASSISTANT = (
    "e.role = 'assistant' AND EXISTS (SELECT 1 FROM assistant_entries AS a "
    "WHERE a.entry_key = e.entry_key AND a.usage_present = 1)"
)
_CONTEXT_CHECKPOINT = (
    "e.role = 'compaction_checkpoint' AND EXISTS (SELECT 1 FROM checkpoint_entries AS k "
    "WHERE k.entry_key = e.entry_key AND k.context_tokens_after IS NOT NULL)"
)
_WINDOW_ASSISTANT = (
    "e.role = 'assistant' AND EXISTS (SELECT 1 FROM assistant_entries AS a "
    "WHERE a.entry_key = e.entry_key AND a.usage_present = 1 "
    "AND json_type(a.usage_extra_json, '$.context_usage.context_window') = 'integer' "
    "AND json_extract(a.usage_extra_json, '$.context_usage.context_window') > 0)"
)


def current_view(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    expected_generation_id: str | None = None,
) -> tuple[sqlite3.Row, tuple[ViewRange, ...]]:
    """Return one live Session's row and its current view."""
    state = _store_values._require_live(
        connection, address, expected_generation_id=expected_generation_id
    )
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
) -> _store_decode.EntryBatch:
    """Read current-view entries in seq order with their side rows."""
    rows = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns=_store_decode.ENTRY_COLUMNS,
        where=where,
        params=params,
        lower=lower,
        upper=upper,
        descending=descending,
        limit=limit,
    )
    return _store_decode.select_batch(connection, rows)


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
        f"SELECT {_store_decode.ENTRY_COLUMNS}, {_store_lineage.own_current()} AS is_current "
        "FROM entries AS e "
        "WHERE e.session_key = ? AND e.seq >= ? ORDER BY e.seq",
        (state["session_key"], max(lower, own_floor(state))),
    ).fetchall()


# -- Usage -------------------------------------------------------------------


def context_anchors(
    connection: sqlite3.Connection, ranges: Sequence[ViewRange]
) -> tuple[int | None, int | None]:
    """Seek the latest measured Assistant and any later sized checkpoint independently."""
    assistant = view_seq(connection, ranges, where=USAGE_ASSISTANT, role_index=True)
    checkpoint = view_seq(
        connection,
        ranges,
        where=_CONTEXT_CHECKPOINT,
        lower=0 if assistant is None else assistant + 1,
        role_index=True,
    )
    return assistant, checkpoint


def session_usage(connection: sqlite3.Connection, state: sqlite3.Row) -> JsonObject:
    """Read own spend including superseded turns, excluding any inherited prefix."""
    row = connection.execute(
        f"SELECT {_store_usage_totals.COLUMNS} FROM session_usage_totals WHERE session_key = ?",
        (state["session_key"],),
    ).fetchone()
    return dict(row) if row is not None else dict.fromkeys(_store_usage_totals.COUNTERS, 0)


def latest_run_usage(
    connection: sqlite3.Connection,
    ranges: Sequence[ViewRange],
    context: _store_decode.EntryBatch,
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
    # Only a Run whose measurements all fit in this visible range is reusable.
    # An edit can leave only a prefix even if the original Run is intact.
    segment = next(r for r in ranges if r.from_seq <= latest["seq"] < r.upto_seq)
    totals = connection.execute(
        f"SELECT {_store_usage_totals.COLUMNS} FROM run_usage_totals "
        "WHERE run_key = ? AND first_seq >= ? AND last_seq = ?",
        (latest["run_key"], segment.from_seq, latest["seq"]),
    ).fetchone()
    if totals is not None:
        return dict(totals)
    sql, params = _store_lineage.view_query(
        ranges,
        _store_usage_totals.SUMS,
        joins="JOIN assistant_entries AS a ON a.entry_key = e.entry_key",
        where="e.run_key = ? AND a.usage_present = 1",
    )
    return dict(connection.execute(sql, (*params, latest["run_key"])).fetchone())


# -- Whole views -----------------------------------------------------------------


def messages(
    connection: sqlite3.Connection, address: SessionAddress
) -> Callable[[], list[ChatMessage]]:
    """The own audit: every entry this Session wrote, superseded ones included."""
    state = _store_values._require_live(connection, address)
    batch = _store_decode.select_batch(connection, _own_audit(connection, state, 0))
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
    *,
    full: bool = False,
) -> Callable[[], SessionRunHistory]:
    """Read one generation's Run inputs, cursor and own-audit spend atomically."""
    state, ranges = current_view(connection, address, expected_generation_id=expected_generation_id)
    checkpoint = (
        None
        if full
        else view_seq(connection, ranges, where="e.role = 'compaction_checkpoint'", role_index=True)
    )
    if checkpoint is not None and checkpoint > 0:
        batch, decode_prefix = _run_window(connection, ranges, checkpoint)
    else:
        batch, decode_prefix = view_batch(connection, ranges), RunHistoryPrefix
    sequences = tuple(int(row["seq"]) for row in batch.rows)
    cursor = _cursor_of(state)
    usage = session_usage(connection, state)

    def decode() -> SessionRunHistory:
        prefix = decode_prefix()
        return SessionRunHistory(batch.consume_messages(), sequences, cursor, usage, prefix)

    return decode


def _run_window(
    connection: sqlite3.Connection, ranges: Sequence[ViewRange], checkpoint: int
) -> tuple[_store_decode.EntryBatch, Callable[[], RunHistoryPrefix]]:
    """Select the same entries Chat keeps when trimming a live Run after Compaction."""
    measured, sized = context_anchors(connection, ranges)
    anchor = measured if sized is None else sized
    # Older checkpoints can lack a size. Usage needs every entry after its anchor.
    lower = min(anchor, checkpoint) if anchor is not None else checkpoint
    # Tool replay starts at the last ordinary Assistant. Steering counts all
    # Assistants, including programmatic ones. Either can precede several checkpoints.
    carrier = view_seq(
        connection,
        ranges,
        where="e.role = 'assistant' AND e.programmatic = 0",
        upper=checkpoint,
        role_index=True,
    )
    assistant = view_seq(
        connection, ranges, where="e.role = 'assistant'", upper=checkpoint, role_index=True
    )
    # Preserve the order of successful Project loads across programmatic calls.
    # A null ordinary Assistant makes the Tool branch false, leaving all earlier
    # Project loads in the prefix.
    rows = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns=_store_decode.ENTRY_COLUMNS,
        lower=carrier if carrier is not None else assistant or 0,
        upper=lower,
        where=(
            "e.seq IN (?, ?) OR (e.role = 'user' AND e.seq > ?) "
            f"OR (e.role = 'tool' AND e.seq > ? AND (e.programmatic = 0 OR {RESULT_OF_TOOL}))"
        ),
        params=(
            carrier,
            assistant,
            assistant if assistant is not None else -1,
            carrier,
            PROJECT_TOOL_MESSAGE_NAME,
        ),
    )
    window = view_seq(connection, ranges, where=_WINDOW_ASSISTANT, role_index=True)
    if window is not None and window < lower and window not in (carrier, assistant):
        rows.extend(
            _store_lineage.ordered_rows(
                connection,
                ranges,
                columns=_store_decode.ENTRY_COLUMNS,
                lower=window,
                upper=window + 1,
            )
        )
        rows.sort(key=lambda row: row["seq"])
    decode_prefix = _run_prefix(connection, _store_lineage.clip(ranges, 0, lower), rows)
    rows.extend(
        _store_lineage.ordered_rows(
            connection, ranges, columns=_store_decode.ENTRY_COLUMNS, lower=lower
        )
    )
    return _store_decode.select_batch(connection, rows), decode_prefix


def _run_prefix(
    connection: sqlite3.Connection,
    earlier: Sequence[ViewRange],
    retained: Sequence[sqlite3.Row],
) -> Callable[[], RunHistoryPrefix]:
    """Collect facts from the omitted entries without hydrating their Message bodies."""
    predicate = _store_lineage.range_predicate()
    transition = view_seq(
        connection,
        earlier,
        where=f"e.role = 'note' AND {TEXT_PREFIX}",
        params=(len(IMPORT_REMINDER_PREFIX), IMPORT_REMINDER_PREFIX),
        role_index=True,
    )
    checkpoints = count = highest = 0
    sources: set[str] = set()
    projects: list[sqlite3.Row] = []
    kept = json.dumps([row["seq"] for row in retained])
    for span in earlier:
        params = _store_lineage.range_params(span)
        checkpoints += connection.execute(
            "SELECT COUNT(*) FROM entries AS e "
            f"WHERE e.role = 'compaction_checkpoint' AND {predicate}",
            params,
        ).fetchone()[0]
        # Imported records can only be Users or Assistants. Let SQLite extract
        # the small source name, never passing the original record to Python.
        sources.update(
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT json_extract(t.external_history_json, '$.source') "
                "FROM entries AS e INDEXED BY entries_by_role "
                "CROSS JOIN entry_text AS t ON t.entry_key = e.entry_key "
                f"WHERE {predicate} AND e.role IN ('user', 'assistant') "
                "AND t.external_history_json IS NOT NULL "
                "AND e.seq NOT IN (SELECT value FROM json_each(?))",
                (*params, kept),
            )
        )
        # Keep the number as JSON text. SQLite numeric extraction rounds
        # references above the signed 64-bit range to floating point.
        for (reference,) in connection.execute(
            "SELECT NULLIF(b.value -> '$.image_reference', 'null') "
            "FROM entries AS e INDEXED BY entries_by_role "
            "CROSS JOIN entry_text AS t ON t.entry_key = e.entry_key "
            "CROSS JOIN json_each(t.blocks_json) AS b "
            f"WHERE {predicate} AND e.role = 'user' AND t.blocks_json IS NOT NULL "
            "AND e.seq NOT IN (SELECT value FROM json_each(?)) "
            "AND json_extract(b.value, '$.type') = 'media' "
            "AND json_extract(b.value, '$.media_type') GLOB 'image/*'",
            (*params, kept),
        ):
            count += 1
            highest = max(highest, int(reference or 0))
        projects.extend(
            connection.execute(
                "SELECT t.content, t.content_zstd FROM entries AS e INDEXED BY entries_by_role "
                "CROSS JOIN tool_calls AS c ON c.result_entry_key = e.entry_key "
                "CROSS JOIN entry_text AS t ON t.entry_key = e.entry_key "
                f"WHERE {predicate} AND e.role = 'tool' AND c.name = ? "
                "AND e.seq NOT IN (SELECT value FROM json_each(?)) ORDER BY e.seq",
                (*params, PROJECT_TOOL_MESSAGE_NAME, kept),
            )
        )

    def decode() -> RunHistoryPrefix:
        from core.sessions.history import project_id_from_tool_result

        # Only decompress and parse candidates after releasing the database reader.
        project = None
        while projects:
            row = projects.pop()
            content = decode_payload(row["content"], row["content_zstd"])
            if content and (project := project_id_from_tool_result(content)):
                break
        projects.clear()
        return RunHistoryPrefix(
            checkpoints=checkpoints,
            image_count=count,
            highest_image_reference=highest,
            project_id=project,
            import_sources=frozenset(sources),
            transition_seen=transition is not None,
        )

    return decode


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
        columns=_store_decode.ENTRY_COLUMNS,
        upper=before if before is not None else _store_lineage.MAX_SEQ,
    )
    batch = _store_decode.select_batch(connection, rows)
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
        (replace_lone_surrogates(tool_call_id), state["session_key"], run_id),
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
    connection: sqlite3.Connection,
    address: SessionAddress,
    expected_generation_id: str | None = None,
) -> Callable[[], list[ChatMessage]]:
    """Load the Skill activation candidates the current context can still see.

    Candidates are ``[skill-context]`` Notes and ``skill`` Tool Results after the
    newest current Compaction checkpoint; the caller decides which of them carry
    a valid activation.
    """
    _state, ranges = current_view(
        connection, address, expected_generation_id=expected_generation_id
    )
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

    batch: _store_decode.EntryBatch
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
            return HistoryDelta(_store_decode.EntryBatch([]), [], [], current, 0, ())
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
        connection, ranges, columns=_store_decode.ENTRY_COLUMNS, lower=start, upper=floor
    )
    inherited_count = len(view)
    audit = _own_audit(connection, state, start)
    batch = _store_decode.select_batch(connection, [*audit, *view] if view else audit)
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
