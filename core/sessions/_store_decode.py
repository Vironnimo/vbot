"""Select role-specific side tables in batches and reconstruct history Messages."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatMessageValidationError
from core.sessions import (
    _store_values,
)
from core.sessions._store_codec import (
    _TEXTLESS_ROLES,
    _USAGE_COUNT_COLUMNS,
    _USAGE_FLAG_COLUMNS,
    _USAGE_SUMMARY_KEY,
)
from core.sessions._store_compression import decode_payload
from core.sessions._types import JsonObject
from core.sessions.errors import SessionStoreCorruptError

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage


# The entry columns every read selects; ``e`` names ``entries``.
ENTRY_COLUMNS = (
    "e.entry_key, e.session_key, e.seq, e.role, e.entry_id, e.created_at, e.run_key, "
    "e.model, e.subagent_reply_target, "
    "e.skill_package_source, e.skill_package_name, e.skill_package_location, "
    "e.programmatic, e.parent_tool_call_id"
)


def _payload_text(row: sqlite3.Row, name: str) -> str | None:
    placeholder = "{}" if name == "arguments_json" else None
    return decode_payload(row[name], row[f"{name}_zstd"], placeholder=placeholder)


def _share_reasoning_text(meta: Any, reasoning: str) -> None:
    """Reuse exact copies in metadata fields and replay blocks of this Message only."""
    if not isinstance(meta, dict):
        return
    for name, value in meta.items():
        if value == reasoning:
            meta[name] = reasoning
        elif isinstance(value, list):
            for block in value:
                if isinstance(block, dict):
                    for field_name, text in block.items():
                        if text == reasoning:
                            block[field_name] = reasoning


@dataclass
class EntryBatch:
    """Entry rows with their side rows, decoded to Messages after the read.

    Selecting runs inside the read transaction; :meth:`messages` builds the
    ChatMessages afterwards, once per entry key.
    """

    rows: list[sqlite3.Row]
    text: dict[int, sqlite3.Row] = field(default_factory=dict)
    assistants: dict[int, sqlite3.Row] = field(default_factory=dict)
    reasoning: dict[int, sqlite3.Row] = field(default_factory=dict)
    output_files: dict[int, list[sqlite3.Row]] = field(default_factory=dict)
    tool_calls: dict[int, list[sqlite3.Row]] = field(default_factory=dict)
    tool_results: dict[int, sqlite3.Row] = field(default_factory=dict)
    senders: dict[int, sqlite3.Row] = field(default_factory=dict)
    origins: dict[int, sqlite3.Row] = field(default_factory=dict)
    errors: dict[int, sqlite3.Row] = field(default_factory=dict)
    edits: dict[int, sqlite3.Row] = field(default_factory=dict)
    model_fallbacks: dict[int, sqlite3.Row] = field(default_factory=dict)
    goal_events: dict[int, sqlite3.Row] = field(default_factory=dict)
    subagent_messages: dict[int, list[sqlite3.Row]] = field(default_factory=dict)
    widget_states: dict[int, list[sqlite3.Row]] = field(default_factory=dict)
    checkpoints: dict[int, sqlite3.Row] = field(default_factory=dict)
    run_ids: dict[int, str] = field(default_factory=dict)
    run_summaries: dict[int, sqlite3.Row] = field(default_factory=dict)
    change_paths: dict[int, list[sqlite3.Row]] = field(default_factory=dict)
    _decoded: dict[int, ChatMessage] = field(default_factory=dict)

    def messages(self) -> list[ChatMessage]:
        return [self.message(row) for row in self.rows]

    def consume_messages(self) -> list[ChatMessage]:
        """Decode a single ordered view once, releasing large raw payloads as we go."""
        messages: list[ChatMessage] = []
        self.rows.reverse()
        while self.rows:
            row = self.rows.pop()
            messages.append(self._decode(row))
            key = int(row["entry_key"])
            self.text.pop(key, None)
            if row["role"] == "assistant":
                self.assistants.pop(key)
                self.reasoning.pop(key, None)
                self.tool_calls.pop(key, None)
            elif row["role"] == "tool":
                self.tool_results.pop(key)
            elif row["role"] == "compaction_checkpoint":
                self.checkpoints.pop(key)
        return messages

    def message(self, row: sqlite3.Row) -> ChatMessage:
        key = int(row["entry_key"])
        decoded = self._decoded.get(key)
        if decoded is None:
            decoded = self._decode(row)
            self._decoded[key] = decoded
        return decoded

    def _decode(self, row: sqlite3.Row) -> ChatMessage:
        from core.chat.messages import ChatMessage

        key = int(row["entry_key"])
        role = str(row["role"])
        try:
            data: JsonObject = {"id": str(row["entry_id"]), "role": role}
            data["timestamp"] = str(row["created_at"])
            if row["programmatic"]:
                data["programmatic"] = True
            if row["parent_tool_call_id"] is not None:
                data["parent_tool_call_id"] = str(row["parent_tool_call_id"])
            if row["subagent_reply_target"] is not None:
                data["subagent_reply_target"] = str(row["subagent_reply_target"])
            if row["skill_package_source"] is not None:
                data["skill_package"] = {
                    "source": str(row["skill_package_source"]),
                    "name": str(row["skill_package_name"]),
                    "location": row["skill_package_location"],
                }
            if row["model"] is not None:
                data["model"] = str(row["model"])
            if row["run_key"] is not None:
                data["run_id"] = self.run_ids[int(row["run_key"])]
            text = self.text.get(key)
            if text is not None:
                if text["external_history_json"] is not None:
                    data["external_history"] = json.loads(str(text["external_history_json"]))
                if text["blocks_json"] is not None:
                    data["content"] = json.loads(str(text["blocks_json"]))
                elif (content := _payload_text(text, "content")) is not None:
                    data["content"] = content
            match role:
                case "assistant":
                    self._decode_assistant(key, data)
                case "tool":
                    self._decode_tool_result(key, data)
                case "user":
                    sender = self.senders.get(key)
                    if sender is not None:
                        data["sender"] = {
                            "id": sender["sender_id"],
                            "display_name": sender["display_name"],
                            "role": sender["sender_role"],
                        }
                        if sender["source_kind"] != "user":
                            data["sender"]["kind"] = sender["source_kind"]
                    origin = self.origins.get(key)
                    if origin is not None:
                        data["input_origin"] = str(origin["input_origin"])
                case "error":
                    data["error_kind"] = str(self.errors[key]["error_kind"])
                case "history_edit":
                    data["target_message_id"] = str(self.edits[key]["target_entry_id"])
                case "note" if key in self.model_fallbacks:
                    fallback = self.model_fallbacks[key]
                    data["model_fallback"] = {
                        "from_model": str(fallback["from_model"]),
                        "to_model": str(fallback["to_model"]),
                    }
                    if fallback["retry_at"] is not None:
                        data["model_fallback"]["retry_at"] = str(fallback["retry_at"])
                case "note" if key in self.goal_events:
                    goal = self.goal_events[key]
                    data["goal_event"] = {
                        field_name: goal[field_name]
                        for field_name in ("event", "reason", "objective", "turn", "max_turns")
                        if goal[field_name] is not None
                    }
                case "compaction_checkpoint":
                    self._decode_checkpoint(key, data)
                case "run_summary":
                    self._decode_run_summary(key, data)
            subagent_messages = self.subagent_messages.get(key)
            if subagent_messages:
                data["subagent_messages"] = [
                    {
                        field_name: row[field_name]
                        for field_name in _SUBAGENT_MESSAGE_FIELDS
                        if row[field_name] is not None
                    }
                    for row in subagent_messages
                ]
            widget_states = self.widget_states.get(key)
            if widget_states:
                data["widget_states"] = [
                    {
                        "widget_id": str(row["widget_id"]),
                        "title": str(row["title"]),
                        "state": json.loads(row["state_json"]),
                    }
                    for row in widget_states
                ]
            return ChatMessage.from_dict(data, take_ownership=True)
        except (ChatMessageValidationError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise SessionStoreCorruptError(f"invalid stored Session entry: {key}") from exc

    def _decode_assistant(self, key: int, data: JsonObject) -> None:
        assistant = self.assistants[key]
        for column in ("thinking_effort", "phase", "reasoning_scope", "interruption_cause"):
            if assistant[column] is not None:
                data[column] = assistant[column]
        if assistant["interrupted"]:
            data["interrupted"] = True
        reasoning = self.reasoning.get(key)
        if reasoning is not None:
            if (content := _payload_text(reasoning, "reasoning")) is not None:
                data["reasoning"] = content
            if (summary := _payload_text(reasoning, "summary_json")) is not None:
                data["reasoning_summary"] = json.loads(summary)
            if (meta := _payload_text(reasoning, "meta_json")) is not None:
                data["reasoning_meta"] = json.loads(meta)
                if content:
                    _share_reasoning_text(data["reasoning_meta"], content)
        timing = _timing_value(
            assistant["reasoning_started_at"],
            assistant["reasoning_completed_at"],
            assistant["reasoning_duration_ms"],
            assistant["reasoning_timing_extra_json"],
        )
        if timing is not None:
            data["reasoning_timing"] = timing
        if assistant["usage_present"]:
            usage = _json_extras(assistant["usage_extra_json"])
            for column in _USAGE_COUNT_COLUMNS:
                if assistant[column] is not None:
                    usage[column] = assistant[column]
            for column in _USAGE_FLAG_COLUMNS:
                if assistant[column] is not None:
                    usage[column] = bool(assistant[column])
            if any(assistant[column] == 1 for column in _USAGE_FLAG_COLUMNS):
                usage[_USAGE_SUMMARY_KEY] = True
            data["usage"] = usage
        if assistant["has_tool_calls"]:
            calls: list[JsonObject] = []
            for call in self.tool_calls.get(key, ()):
                value: JsonObject = {
                    "id": call["call_id"],
                    "name": call["name"],
                    "arguments": json.loads(str(_payload_text(call, "arguments_json"))),
                }
                if call["rejection_code"] is not None:
                    value["rejection"] = {
                        "code": call["rejection_code"],
                        "message": _payload_text(call, "rejection_message"),
                        "fingerprint": call["rejection_fingerprint"],
                    }
                if call["argument_sequence_index"] is not None:
                    value["argument_sequence_index"] = call["argument_sequence_index"]
                    value["argument_sequence_length"] = call["argument_sequence_length"]
                calls.append(value)
            data["tool_calls"] = calls
        files = self.output_files.get(key)
        if files:
            data["output_files"] = [
                {
                    "path": file["path"],
                    **_json_extras(file["details_json"]),
                    "line_index": file["line_index"],
                    "start_index": file["start_index"],
                    "end_index": file["end_index"],
                }
                for file in files
            ]

    def _decode_tool_result(self, key: int, data: JsonObject) -> None:
        call = self.tool_results[key]
        data["tool_call_id"] = call["call_id"]
        data["name"] = call["name"]
        timing = _timing_value(
            call["started_at"],
            call["completed_at"],
            call["duration_ms"],
            _payload_text(call, "timing_extra_json"),
        )
        if timing is not None:
            data["timing"] = timing
        if (display := _payload_text(call, "display_json")) is not None:
            data["tool_display"] = json.loads(display)
        if (media := _payload_text(call, "media_json")) is not None:
            data["tool_media"] = json.loads(media)

    def _decode_checkpoint(self, key: int, data: JsonObject) -> None:
        checkpoint = self.checkpoints[key]
        data["compaction_policy"] = checkpoint["policy"]
        data["compaction_strategy"] = checkpoint["strategy"]
        data["projection"] = json.loads(str(checkpoint["projection_json"]))
        if checkpoint["usage_present"]:
            usage = _json_extras(checkpoint["usage_extra_json"])
            for usage_key, column in (
                ("compacted_token_count", "compacted_token_count"),
                ("context_tokens_before", "context_tokens_before"),
                ("context_tokens_after", "context_tokens_after"),
                ("compaction_duration_ms", "duration_ms"),
            ):
                if checkpoint[column] is not None:
                    usage[usage_key] = checkpoint[column]
            data["usage"] = usage

    def _decode_run_summary(self, key: int, data: JsonObject) -> None:
        run = self.run_summaries[key]
        data["run_id"] = run["run_id"]
        data["status"] = run["status"]
        if run["work_id"] is not None:
            data["work_id"] = run["work_id"]
        if run["iteration_count"] is not None:
            data["iteration_count"] = run["iteration_count"]
        if run["completion_reason"] and run["status"] in {"cancelled", "interrupted"}:
            data["completion_reason"] = run["completion_reason"]
        if run["status"] == "interrupted" and (
            wait := _store_values.approval_wait(run["approval_wait_json"])
        ):
            data["unanswered_approval"] = {
                key: wait[key] for key in ("tool_name", "requirements") if key in wait
            }
        if refused := _store_values.refused_approvals(run["refused_approvals_json"]):
            data["refused_approvals"] = refused
        timing = _timing_value(
            run["timing_started_at"],
            run["completed_at"],
            run["duration_ms"],
            run["timing_extra_json"],
        )
        data["timing"] = {} if timing is None else timing
        if run["changed_files"] is not None:
            changes = _json_extras(run["change_stats_extra_json"])
            path_rows = self.change_paths.get(int(run["run_key"]), [])
            changes.update(
                {
                    "files": run["changed_files"],
                    "added": run["lines_added"],
                    "removed": run["lines_removed"],
                    "paths": [str(row["path"]) for row in path_rows],
                }
            )
            # Runs recorded before per-file counts existed have none to report.
            if all(
                row["lines_added"] is not None and row["lines_removed"] is not None
                for row in path_rows
            ):
                changes["file_stats"] = [
                    {
                        "path": str(row["path"]),
                        "added": row["lines_added"],
                        "removed": row["lines_removed"],
                    }
                    for row in path_rows
                ]
            data["change_stats"] = changes


def _json_extras(value: Any) -> JsonObject:
    if value is None:
        return {}
    decoded = json.loads(str(value))
    if not isinstance(decoded, dict):
        raise ValueError("stored extras must be an object")
    return decoded


def _timing_value(
    started_at: Any, completed_at: Any, duration_ms: Any, extra: Any
) -> JsonObject | None:
    if started_at is None and completed_at is None and duration_ms is None and extra is None:
        return None
    timing = _json_extras(extra)
    for timing_key, value in (
        ("started_at", started_at),
        ("completed_at", completed_at),
        ("duration_ms", duration_ms),
    ):
        if value is not None:
            timing[timing_key] = value
    return timing


def _rows_by_key(
    connection: sqlite3.Connection, sql: str, keys: Sequence[int]
) -> dict[int, sqlite3.Row]:
    if not keys:
        return {}
    return {int(row[0]): row for row in connection.execute(sql, (_store_values._key_list(keys),))}


def _grouped_rows(
    connection: sqlite3.Connection, sql: str, keys: Sequence[int]
) -> dict[int, list[sqlite3.Row]]:
    grouped: dict[int, list[sqlite3.Row]] = {}
    if keys:
        for row in connection.execute(sql, (_store_values._key_list(keys),)):
            grouped.setdefault(int(row[0]), []).append(row)
    return grouped


_KEYS = "IN (SELECT value FROM json_each(?))"
_SUBAGENT_MESSAGE_FIELDS = (
    "subagent_id",
    "title",
    "content",
    "delivery_id",
    "agent_id",
    "session_id",
    "project_id",
)
_ASSISTANT_COLUMNS = (
    "entry_key, thinking_effort, phase, reasoning_scope, has_tool_calls, interrupted, interruption_cause, "
    "usage_present, "
    + ", ".join(_USAGE_COUNT_COLUMNS)
    + ", "
    + ", ".join(_USAGE_FLAG_COLUMNS)
    + ", reasoning_started_at, reasoning_completed_at, reasoning_duration_ms, "
    "usage_extra_json, reasoning_timing_extra_json"
)
_CHECKPOINT_COLUMNS = (
    "c.entry_key, c.policy, c.strategy, c.compacted_token_count, c.context_tokens_before, "
    "c.context_tokens_after, c.duration_ms, c.usage_present, c.usage_extra_json"
)
_RUN_SUMMARY_COLUMNS = (
    "end_entry_key, run_key, run_id, work_id, status, completion_reason, iteration_count, "
    "timing_started_at, completed_at, duration_ms, timing_extra_json, changed_files, "
    "lines_added, lines_removed, change_stats_extra_json, approval_wait_json, "
    "refused_approvals_json"
)


def select_batch(connection: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> EntryBatch:
    """Fetch the side rows *rows* need, querying only tables their roles use."""
    batch = EntryBatch(list(rows))
    by_role: dict[str, list[int]] = {}
    for row in rows:
        by_role.setdefault(str(row["role"]), []).append(int(row["entry_key"]))
    texted = [int(row["entry_key"]) for row in rows if str(row["role"]) not in _TEXTLESS_ROLES]
    batch.text = _rows_by_key(
        connection,
        "SELECT entry_key, content, content_zstd, blocks_json, "
        f"external_history_json FROM entry_text WHERE entry_key {_KEYS}",
        texted,
    )
    assistants = by_role.get("assistant", [])
    batch.assistants = _rows_by_key(
        connection,
        f"SELECT {_ASSISTANT_COLUMNS} FROM assistant_entries WHERE entry_key {_KEYS}",
        assistants,
    )
    batch.reasoning = _rows_by_key(
        connection,
        "SELECT entry_key, reasoning, reasoning_zstd, summary_json, summary_json_zstd, "
        "meta_json, meta_json_zstd FROM assistant_reasoning "
        f"WHERE entry_key {_KEYS}",
        assistants,
    )
    batch.output_files = _grouped_rows(
        connection,
        "SELECT entry_key, path, details_json, line_index, start_index, end_index FROM assistant_output_files "
        f"WHERE entry_key {_KEYS} ORDER BY entry_key, ordinal",
        assistants,
    )
    batch.tool_calls = _grouped_rows(
        connection,
        "SELECT c.entry_key, c.call_id, c.name, c.rejection_code, c.rejection_fingerprint, "
        "c.argument_sequence_index, c.argument_sequence_length, "
        "p.arguments_json, p.arguments_json_zstd, p.rejection_message, p.rejection_message_zstd "
        "FROM tool_calls AS c JOIN tool_call_payloads AS p "
        f"ON p.call_key = c.call_key WHERE c.entry_key {_KEYS} ORDER BY c.entry_key, c.ordinal",
        [key for key, assistant in batch.assistants.items() if assistant["has_tool_calls"]],
    )
    batch.tool_results = _rows_by_key(
        connection,
        "SELECT c.result_entry_key, c.call_id, c.name, c.started_at, c.completed_at, "
        "c.duration_ms, p.display_json, p.display_json_zstd, p.timing_extra_json, "
        "p.timing_extra_json_zstd, p.media_json, p.media_json_zstd FROM tool_calls AS c "
        f"JOIN tool_call_payloads AS p ON p.call_key = c.call_key WHERE c.result_entry_key {_KEYS}",
        by_role.get("tool", []),
    )
    batch.senders = _rows_by_key(
        connection,
        "SELECT entry_key, sender_id, display_name, sender_role, source_kind "
        "FROM user_entry_senders "
        f"WHERE entry_key {_KEYS}",
        by_role.get("user", []),
    )
    batch.origins = _rows_by_key(
        connection,
        f"SELECT entry_key, input_origin FROM user_entry_origins WHERE entry_key {_KEYS}",
        by_role.get("user", []),
    )
    batch.errors = _rows_by_key(
        connection,
        f"SELECT entry_key, error_kind FROM error_entries WHERE entry_key {_KEYS}",
        by_role.get("error", []),
    )
    batch.edits = _rows_by_key(
        connection,
        f"SELECT entry_key, target_entry_id FROM history_edit_entries WHERE entry_key {_KEYS}",
        by_role.get("history_edit", []),
    )
    batch.model_fallbacks = _rows_by_key(
        connection,
        f"SELECT entry_key, from_model, to_model, retry_at FROM note_model_fallbacks WHERE entry_key {_KEYS}",
        by_role.get("note", []),
    )
    batch.goal_events = _rows_by_key(
        connection,
        "SELECT entry_key, event, reason, objective, turn, max_turns FROM note_goal_events "
        f"WHERE entry_key {_KEYS}",
        by_role.get("note", []),
    )
    batch.subagent_messages = _grouped_rows(
        connection,
        f"SELECT entry_key, {', '.join(_SUBAGENT_MESSAGE_FIELDS)} FROM note_subagent_messages "
        f"WHERE entry_key {_KEYS} ORDER BY entry_key, ordinal",
        by_role.get("note", []),
    )
    batch.widget_states = _grouped_rows(
        connection,
        "SELECT entry_key, widget_id, title, state_json FROM note_widget_states "
        f"WHERE entry_key {_KEYS} ORDER BY entry_key, ordinal",
        by_role.get("note", []),
    )
    batch.checkpoints = _rows_by_key(
        connection,
        f"SELECT {_CHECKPOINT_COLUMNS}, p.projection_json FROM checkpoint_entries AS c "
        f"JOIN checkpoint_projections AS p ON p.entry_key = c.entry_key WHERE c.entry_key {_KEYS}",
        by_role.get("compaction_checkpoint", []),
    )
    run_keys = sorted({int(row["run_key"]) for row in rows if row["run_key"] is not None})
    if run_keys:
        batch.run_ids = {
            int(row[0]): str(row[1])
            for row in connection.execute(
                f"SELECT run_key, run_id FROM runs WHERE run_key {_KEYS}",
                (_store_values._key_list(run_keys),),
            )
        }
    summaries = by_role.get("run_summary", [])
    batch.run_summaries = _rows_by_key(
        connection,
        f"SELECT {_RUN_SUMMARY_COLUMNS} FROM runs WHERE end_entry_key {_KEYS}",
        summaries,
    )
    summary_runs = [int(row["run_key"]) for row in batch.run_summaries.values()]
    batch.change_paths = _grouped_rows(
        connection,
        "SELECT run_key, path, lines_added, lines_removed FROM run_change_paths "
        f"WHERE run_key {_KEYS} ORDER BY run_key, ordinal",
        summary_runs,
    )
    return batch


def select_entries(
    connection: sqlite3.Connection, where: str, params: Sequence[Any], *, tail: str = ""
) -> EntryBatch:
    """Select entries by one ``e``-aliased predicate, then their side rows."""
    rows = connection.execute(
        f"SELECT {ENTRY_COLUMNS} FROM entries AS e WHERE {where} {tail}", params
    ).fetchall()
    return select_batch(connection, rows)
