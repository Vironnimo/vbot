"""Compound Session operations: each one domain step in one transaction.

A Compaction commit and a history edit each change history and prompt state
together, so no caller ever observes (or crashes between) half of one.
"""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_codec,
    _store_decode,
    _store_history,
    _store_lineage,
    _store_mutations,
    _store_prompts,
    _store_timeline,
    _store_values,
)
from core.sessions._types import SESSION_TITLE_FOLLOWUP_KEY, PromptEpoch, SeenSkillsUpdate

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.sessions._types import SessionAddress, SessionReadBatch, SessionReadCursor

_NOT_EDITABLE = (
    "Only a current User message with plain text, sent after the latest Agent takeover, "
    "can be edited"
)


def commit_compaction(
    connection: sqlite3.Connection,
    address: SessionAddress,
    checkpoint: ChatMessage,
    *,
    since: SessionReadCursor,
    epoch: PromptEpoch,
    run_id: str | None,
) -> SessionReadBatch | None:
    """Append a Compaction *checkpoint* only while *since* still names the newest entry.

    The checkpoint starts a new prompt epoch: its pins and seen Skills replace
    the Session's. The prompt-cache affinity id stays, so the Provider keeps
    routing to the cache that still holds the unchanged System Prompt and Tool
    prefix. Returns the entries after *since*, or ``None`` (nothing written)
    when another writer advanced the Session first.
    """
    if checkpoint.role != "compaction_checkpoint":
        raise ChatSessionError("a Compaction commit appends one Compaction checkpoint")
    if not _store_history.cursor_is_current(connection, address, since):
        return None
    _store_mutations.append_messages(connection, address, [checkpoint], run_id=run_id)
    start_prompt_epoch(connection, address, epoch)
    delta = _store_history.message_rows_since(connection, address, since)
    assert delta is not None
    return _store_history.read_batch(delta)


def start_prompt_epoch(
    connection: sqlite3.Connection,
    address: SessionAddress,
    epoch: PromptEpoch,
    *,
    expected_generation_id: str | None = None,
) -> None:
    """Replace the live Session's prompt pins and seen Skills with *epoch*'s.

    History stays unchanged; the prompt-cache affinity id stays as well.
    """
    state = _store_values._require_live(
        connection, address, expected_generation_id=expected_generation_id
    )
    session_key = int(state["session_key"])
    _store_prompts.replace_pins(connection, session_key, epoch.pins)
    if epoch.seen_skills is not None:
        _store_prompts.replace_seen_skills(connection, session_key, epoch.seen_skills)


def _edit_target(
    connection: sqlite3.Connection,
    ranges: Sequence[_store_lineage.ViewRange],
    target_message_id: str,
) -> int:
    rows = _store_lineage.ordered_rows(
        connection,
        ranges,
        columns=_store_decode.ENTRY_COLUMNS,
        where="e.entry_id = ? AND e.role = 'user'",
        params=(target_message_id,),
        descending=True,
        limit=1,
    )
    if not rows:
        raise ChatSessionError(_NOT_EDITABLE)
    batch = _store_decode.select_batch(connection, rows)
    takeover = _store_timeline.latest_takeover(connection, ranges)
    if not _store_timeline._editable(batch, rows[0], takeover):
        raise ChatSessionError(_NOT_EDITABLE)
    return int(rows[0]["seq"])


def apply_edit(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    target_message_id: str,
    messages: Sequence[ChatMessage],
    run_id: str | None,
    seen_skills: SeenSkillsUpdate | None = None,
    expected_generation_id: str | None = None,
) -> _store_history.HistoryDelta:
    """Replace history from one User message on, in one transaction.

    Everything from the target on leaves the current view: the Session's own
    entries are superseded and inherited history is cut at the target. A
    ``history_edit`` marker (kept only in the own audit) and *messages* follow
    at the end. Editing a title source clears the generated title. The prompt-cache
    affinity id stays, so the Provider keeps routing to the unchanged prefix. Returns
    the complete history after the edit.
    """
    from core.chat.messages import ChatMessage

    if not any(message.role == "user" for message in messages):
        raise ChatSessionError("a history edit appends its replacement User message")
    for message in messages:
        _store_codec.validate_appendable(message)
    state, ranges = _store_history.current_view(
        connection, address, expected_generation_id=expected_generation_id
    )
    session_key = int(state["session_key"])
    target = _edit_target(connection, ranges, target_message_id)
    followup_title = json.loads(state["metadata_json"]).get(SESSION_TITLE_FOLLOWUP_KEY) is True
    source_count = 2 if followup_title else 1
    preceding = _store_history.title_user_rows(
        connection,
        ranges,
        state,
        columns="e.seq",
        upper=target,
        limit=source_count,
    )
    reset_title = len(preceding) < source_count
    run_key = None
    if run_id is not None:
        run = connection.execute(
            "SELECT run_key FROM runs WHERE session_key = ? AND run_id = ? "
            "AND status = 'running' AND inherited = 0",
            (session_key, run_id),
        ).fetchone()
        if run is None:
            raise ChatSessionError("Messages require an admitted, running Run in this Session")
        run_key = int(run[0])
        connection.execute("UPDATE runs SET history_edit = 1 WHERE run_key = ?", (run_key,))
    marker_seq = int(state["next_seq"])

    connection.execute(
        "UPDATE entries SET superseded_at_seq = ? WHERE session_key = ? AND seq >= ? "
        "AND superseded_at_seq IS NULL",
        (marker_seq, session_key, target),
    )
    # Replaced results leave the current conversation; they must not keep an
    # unread badge alive after their entries can no longer be opened.
    connection.execute(
        "UPDATE run_notifications SET eligible = 0, is_read = 1 WHERE session_key = ? "
        "AND run_key IN (SELECT r.run_key FROM runs AS r JOIN entries AS e "
        "ON e.entry_key = r.end_entry_key WHERE r.session_key = ? "
        "AND e.superseded_at_seq IS NOT NULL)",
        (session_key, session_key),
    )
    _store_lineage.truncate(connection, session_key, target)
    marker = ChatMessage.history_edit(target_message_id)
    marker.validate()
    _store_codec.insert_entry(
        connection,
        session_key,
        marker_seq,
        marker,
        marker.to_dict(),
        run_key=run_key,
        superseded_at_seq=marker_seq,
    )
    connection.execute(
        "UPDATE sessions SET next_seq = ?, cursor_floor_seq = ? WHERE session_key = ?",
        (marker_seq + 1, marker_seq + 1, session_key),
    )
    _store_mutations.append_messages(connection, address, messages, run_id=run_id)

    if seen_skills is not None:
        _store_prompts.record_seen_skills(connection, session_key, seen_skills)
    if reset_title:
        if not preceding and followup_title:
            connection.execute(
                "UPDATE sessions SET metadata_json = json_remove(metadata_json, ?) WHERE session_key = ?",
                (f"$.{SESSION_TITLE_FOLLOWUP_KEY}", session_key),
            )
        connection.execute(
            "UPDATE sessions SET auto_title = NULL, auto_title_initialized = 0, "
            "state_revision = state_revision + 1 WHERE session_key = ? "
            "AND (auto_title IS NOT NULL OR auto_title_initialized = 1)",
            (session_key,),
        )
    delta = _store_history.message_rows_since(connection, address, None)
    assert delta is not None
    return delta
