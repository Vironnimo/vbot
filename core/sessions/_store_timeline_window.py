"""Choose the payloads for a window without reading an entire Run's Tool output."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from typing import Any

from core.sessions import _store_decode, _store_values
from core.sessions._types import JsonObject


def select_window(
    connection: sqlite3.Connection,
    rows: list[sqlite3.Row],
    child_limit: int | None,
    *,
    before: str | None = None,
    keep_measurements: bool = False,
) -> tuple[_store_decode.EntryBatch, tuple[JsonObject, ...]]:
    """Keep narrow fold inputs for skipped records. Never truncate at a raw row.

    A Result may belong to a much earlier declaration, a programmatic child
    can precede its parent and a proxy can disappear. Only the ordinary
    Timeline reducer knows the actual order, occurrence ids and positions.
    """
    if not child_limit or len(rows) <= child_limit:
        return _store_decode.select_batch(connection, rows), ()
    spans: dict[int, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        if row["run_key"] is not None:
            spans[row["run_key"]].append(index)
    omitted: dict[int, JsonObject] = {}
    for key, indices in spans.items():
        if len(indices) <= child_limit:
            continue
        # History can attach unowned Assistant/Tool records to the preceding
        # Run, even past its summary. A late parent can reorder its children.
        end = indices[-1] + 1
        while end < len(rows) and rows[end]["run_key"] is None:
            if rows[end]["role"] in {"assistant", "tool"}:
                break
            end += 1
        if end < len(rows) and rows[end]["run_key"] is None:
            continue
        segment = rows[indices[0] : indices[-1] + 1]
        if any(
            row["run_key"] not in (key, None)
            or row["role"] == "agent_takeover"
            or (row["run_key"] is None and row["role"] != "note")
            for row in segment
        ):
            continue
        (run_id,) = connection.execute(
            "SELECT run_id FROM runs WHERE run_key = ?", (key,)
        ).fetchone()
        omitted.update(_omitted_records(connection, segment, run_id, child_limit, before))
        if keep_measurements and omitted:
            _retain_samples(connection, segment, omitted)
    selected = [row for row in rows if row["seq"] not in omitted]
    return _store_decode.select_batch(connection, selected), tuple(omitted.values())


def _omitted_records(
    connection: sqlite3.Connection,
    rows: list[sqlite3.Row],
    run_id: str,
    limit: int,
    before: str | None,
) -> dict[int, JsonObject]:
    from core.chat.timeline import hidden_history_sequences

    records, last_usage = _structure(connection, rows, run_id)
    if not records:
        return {}
    hidden = hidden_history_sequences(records, limit, before)
    # Keep the original start timestamp, cursor and last step Usage.
    hidden.discard(rows[0]["seq"])
    if last_usage is not None:
        hidden.discard(last_usage)
    return {
        record["history_sequence"]: record
        for record in records
        if record["history_sequence"] in hidden
    }


def _retain_samples(
    connection: sqlite3.Connection,
    rows: list[sqlite3.Row],
    omitted: dict[int, JsonObject],
) -> None:
    """A reconnect to a settled Run reports its own latest speed and latency."""
    from core.chat import output_measurements

    keys = [
        row["entry_key"]
        for row in reversed(rows)
        if row["role"] == "assistant" and not row["programmatic"]
    ]
    samples: set[str] = set()
    for seq, usage in connection.execute(
        "SELECT e.seq, a.usage_extra_json FROM json_each(?) AS k "
        "CROSS JOIN entries AS e ON e.entry_key=k.value "
        "CROSS JOIN assistant_entries AS a ON a.entry_key=e.entry_key "
        "WHERE a.usage_extra_json IS NOT NULL ORDER BY e.seq DESC",
        (_store_values._key_list(keys),),
    ):
        measured = output_measurements(json.loads(usage))
        if measured.keys() - samples:
            omitted.pop(seq, None)
            samples.update(measured)
            if len(samples) == 2:
                return


def _structure(
    connection: sqlite3.Connection, rows: list[sqlite3.Row], run_id: str
) -> tuple[list[JsonObject], int | None]:
    """Read row shapes, including any commentary attached to an answer."""
    from core.providers.reasoning import assistant_commentary
    from core.runs import SILENT_ANSWER, is_silent_answer

    keys = _store_values._key_list([row["entry_key"] for row in rows])
    calls: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for key, call_id, name in connection.execute(
        "SELECT entry_key, call_id, name FROM tool_calls "
        "WHERE entry_key IN (SELECT value FROM json_each(?)) ORDER BY entry_key, ordinal",
        (keys,),
    ):
        calls[key].append({"id": call_id, "name": name})

    details = connection.execute(
        """SELECT t.external_history_json IS NOT NULL AS external,
                  CASE WHEN e.role = 'assistant' AND octet_length(t.content) > 0
                       THEN CASE WHEN instr(t.content, ?) THEN t.content ELSE '…' END
                       END AS answer,
                  a.usage_present,
                  CASE WHEN a.phase = 'final_answer' AND NOT a.interrupted AND NOT a.has_tool_calls
                       THEN session_text(b.meta_json, b.meta_json_zstd) END AS answer_meta,
                  (octet_length(b.reasoning) > 0 OR b.reasoning_zstd IS NOT NULL) AS reasoning,
                  c.call_id, c.name, f.from_model, f.to_model,
                  CASE WHEN f.entry_key IS NOT NULL THEN 'model_fallback'
                       WHEN g.entry_key IS NOT NULL THEN 'goal_event'
                       WHEN EXISTS (SELECT 1 FROM note_subagent_messages n
                                     WHERE n.entry_key=e.entry_key)
                         THEN 'subagent_message'
                       WHEN EXISTS (SELECT 1 FROM note_widget_states w
                                     WHERE w.entry_key=e.entry_key)
                         THEN 'widget_state'
                       ELSE e.role END AS role
             FROM json_each(?) k CROSS JOIN entries e ON e.entry_key = k.value
             LEFT JOIN entry_text t ON t.entry_key = e.entry_key
             LEFT JOIN assistant_entries a ON a.entry_key = e.entry_key
             LEFT JOIN assistant_reasoning b ON b.entry_key = e.entry_key
             LEFT JOIN tool_calls c ON c.result_entry_key = e.entry_key
             LEFT JOIN note_model_fallbacks f ON f.entry_key = e.entry_key
             LEFT JOIN note_goal_events g ON g.entry_key = e.entry_key
             ORDER BY k.key""",
        (SILENT_ANSWER, keys),
    )
    result = []
    last_usage = None
    for entry, row in zip(rows, details, strict=True):
        if row["external"]:
            return [], None
        role = row["role"]
        if role in {"note", "history_edit"}:
            continue
        record: JsonObject = {
            "role": role,
            "id": entry["entry_id"],
            "history_sequence": entry["seq"],
            "timestamp": entry["created_at"],
            "history_run_id": run_id if entry["run_key"] is not None else None,
        }
        if entry["programmatic"]:
            record.update(programmatic=True, parent_tool_call_id=entry["parent_tool_call_id"])
        if role == "assistant":
            if row["answer_meta"]:
                # Count the same children before and after loading the window.
                # Even a hidden Silent answer consumes its ordinal.
                comments = assistant_commentary(json.loads(row["answer_meta"]))
                if comments:
                    record["commentary"] = [
                        SILENT_ANSWER if is_silent_answer(text) else "…" for text in comments
                    ]
            if row["reasoning"]:
                record["reasoning"] = "…"
            if text := row["answer"]:
                record["content"] = SILENT_ANSWER if is_silent_answer(text) else "…"
            if row["usage_present"]:
                last_usage = entry["seq"]
            if declared := calls.get(entry["entry_key"]):
                record["tool_calls"] = declared
        elif role == "tool":
            record.update(tool_call_id=row["call_id"], name=row["name"])
        elif role == "model_fallback":
            record.update(from_model=row["from_model"], to_model=row["to_model"])
        result.append(record)
    return result, last_usage
