"""Read Context anchors, Session status and the current neighbors of Recall hits."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from core.sessions import (
    _store_conversation,
    _store_decode,
    _store_history,
    _store_lineage,
)
from core.sessions._types import (
    JsonObject,
)
from core.sessions.errors import SessionNotFoundError
from core.sessions.search_content import RECALL_SOURCE_SQL

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.sessions._store_lineage import ViewRange
    from core.sessions._types import SessionAddress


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
) -> _store_decode.EntryBatch:
    """The entries the Context projection reads: the newest anchor and what follows it.

    The anchor is the newest Assistant step with Usage or Compaction checkpoint
    with a post-Compaction size. A checkpoint anchor keeps the newest Assistant
    step with Usage before it, which records the window its Context fills.
    """
    # Each role can seek independently in entries_by_role. A combined OR
    # walks unrelated entries to find the newest match.
    assistant = _store_history.view_seq(connection, ranges, where=_USAGE_ASSISTANT, role_index=True)
    checkpoint = _store_history.view_seq(
        connection,
        ranges,
        where=_CONTEXT_CHECKPOINT,
        lower=0 if assistant is None else assistant + 1,
        role_index=True,
    )
    anchor = assistant if checkpoint is None else checkpoint
    if anchor is None:
        return _store_decode.EntryBatch([])
    rows = _store_lineage.ordered_rows(
        connection, ranges, columns=_store_decode.ENTRY_COLUMNS, lower=anchor
    )
    if checkpoint is not None and assistant is not None:
        rows = [
            *_store_lineage.ordered_rows(
                connection,
                ranges,
                columns=_store_decode.ENTRY_COLUMNS,
                lower=assistant,
                upper=assistant + 1,
            ),
            *rows,
        ]
    return _store_decode.select_batch(connection, rows)


def status_snapshot(
    connection: sqlite3.Connection, address: SessionAddress
) -> Callable[[], tuple[str | None, int, JsonObject | None, JsonObject, list[ChatMessage]]]:
    """Read the status facts: first entry time, User count, latest usage, spend and Context."""
    state, ranges = _store_history.current_view(connection, address)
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
    latest = _store_history.view_batch(
        connection, ranges, where=_USAGE_ASSISTANT, descending=True, limit=1
    )
    usage = _store_history.session_usage(connection, state)
    context = context_batch(connection, ranges)
    return lambda: (
        None if not first else str(first[0][0]),
        user_count,
        None if not latest.rows else latest.message(latest.rows[0]).usage,
        usage,
        context.messages(),
    )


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
        _, ranges = _store_history.current_view(
            connection, address, expected_generation_id=expected_generation_id
        )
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
        first = _store_history.view_seq(connection, ranges, where=user, upper=seq + 1)
        if first is not None:
            following = _store_history.view_seq(
                connection, ranges, where=user, lower=seq + 1, newest=False
            )
            answer = _store_history.view_seq(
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
