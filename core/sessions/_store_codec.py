"""Validate and write history entries, their per-role payloads and Tool result links."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_attachments,
    _store_command_status,
    _store_fts,
    _store_lineage,
    _store_tool_invocations,
    _store_values,
)
from core.sessions._store_compression import pack_payload
from core.sessions._types import JsonObject, ToolResultFacts, ToolResultPayload
from core.sessions.errors import SessionStoreCorruptError
from core.utils.ids import is_safe_id
from core.utils.surrogates import replace_lone_surrogates, without_lone_surrogates

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.chat.output_files import AssistantFileReference


# Roles a plain append may write. Run footers belong to ``finish_run`` and edit
# markers to ``apply_edit``, which keep their relations consistent.
APPENDABLE_ROLES = frozenset(
    {
        "system",
        "user",
        "assistant",
        "tool",
        "note",
        "error",
        "compaction_checkpoint",
        "agent_takeover",
    }
)
TOOL_RESULT_STATUSES = frozenset({"completed", "failed", "cancelled"})
# Roles without an ``entry_text`` row.
_TEXTLESS_ROLES = frozenset({"run_summary", "history_edit"})


def _split_structured_fields(
    payload: JsonObject | None,
    validators: Mapping[str, Callable[[Any], bool]],
) -> tuple[dict[str, Any], str | None, bool]:
    """Promote stable fields while retaining unknown/future fields losslessly."""
    if payload is None:
        return {}, None, False
    remaining = dict(payload)
    promoted: dict[str, Any] = {}
    for key, validator in validators.items():
        if key in remaining and validator(remaining[key]):
            promoted[key] = remaining.pop(key)
    return promoted, _store_values._optional_json(remaining or None, "structured extras"), True


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _is_string(value: Any) -> bool:
    return isinstance(value, str)


def _timing_fields(
    payload: JsonObject | None,
) -> tuple[dict[str, Any], str | None, bool]:
    return _split_structured_fields(
        payload,
        {
            "started_at": _is_string,
            "completed_at": _is_string,
            "duration_ms": _is_non_negative_int,
        },
    )


_USAGE_VALIDATORS: dict[str, Callable[[Any], bool]] = {
    "input_tokens": _is_non_negative_int,
    "output_tokens": _is_non_negative_int,
    "cache_read_tokens": _is_non_negative_int,
    "cache_write_tokens": _is_non_negative_int,
    "reasoning_tokens": _is_non_negative_int,
    "input_tokens_estimated": _is_bool,
    "output_tokens_estimated": _is_bool,
}
_CHECKPOINT_USAGE_VALIDATORS: dict[str, Callable[[Any], bool]] = {
    "compacted_token_count": _is_non_negative_int,
    "context_tokens_before": _is_non_negative_int,
    "context_tokens_after": _is_non_negative_int,
    "compaction_duration_ms": _is_non_negative_int,
}
_USAGE_FLAG_COLUMNS = ("input_tokens_estimated", "output_tokens_estimated")
# The whole-turn ``estimated`` summarizes the field-level flags (Message
# validation keeps them in step), so it is derived on read instead of stored.
_USAGE_SUMMARY_KEY = "estimated"
_USAGE_COUNT_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)


def validate_appendable(message: ChatMessage) -> None:
    """Validate one Message a plain append may persist."""
    message.validate()
    if message.role not in APPENDABLE_ROLES:
        raise ChatSessionError(f"{message.role} entries are written by their Session operation")


def storable(message: ChatMessage) -> tuple[ChatMessage, JsonObject]:
    """Prepare a Message and its serialized fields for SQLite and attachment indexing.

    UTF-8 cannot encode a lone surrogate, so one anywhere in a Message would
    fail its whole write, and the Run that writes it. Chat replaces them where
    Model output and Tool Results enter a Run; this guards every other path.
    External source records have their own escaped JSON column preserving their exact data.
    """
    data = message.to_dict()
    source = message.external_history
    if source is not None and "raw" in source:
        data["external_history"] = {key: value for key, value in source.items() if key != "raw"}
    replaced = without_lone_surrogates(data)
    if source is not None and "raw" in source:
        replaced["external_history"]["raw"] = source["raw"]
    if replaced is data:
        return message, data
    from core.chat.messages import ChatMessage

    # These trusted writer-only fields intentionally never round-trip through JSON.
    normalized = replace(
        ChatMessage.from_dict(replaced),
        completion_receipts=message.completion_receipts,
        cron_approval_scope=message.cron_approval_scope,
    )
    return normalized, normalized.to_dict()


def validate_tool_results(
    messages: Sequence[ChatMessage], tool_results: Mapping[str, ToolResultFacts]
) -> None:
    """Every fact must describe one Tool result of the same batch."""
    result_ids = {message.tool_call_id for message in messages if message.role == "tool"}
    for call_id, facts in tool_results.items():
        if call_id not in result_ids:
            raise ChatSessionError(f"Tool result facts have no Tool result: {call_id}")
        if not isinstance(facts, ToolResultFacts) or facts.status not in TOOL_RESULT_STATUSES:
            raise ChatSessionError(f"Tool result facts are invalid: {call_id}")
        if (
            (facts.ok is not None and not isinstance(facts.ok, bool))
            or (facts.error_code is not None and not isinstance(facts.error_code, str))
            or (facts.error_retryable is not None and not isinstance(facts.error_retryable, bool))
            or (facts.error_attempts is not None and not _is_non_negative_int(facts.error_attempts))
            or not _valid_payloads(facts.payloads)
        ):
            raise ChatSessionError(f"Tool result facts are invalid: {call_id}")


def _valid_payloads(payloads: Any) -> bool:
    """Payloads are distinct safe ids, each with an owner and JSON text."""
    if not isinstance(payloads, tuple) or not all(
        isinstance(payload, ToolResultPayload)
        and is_safe_id(payload.payload_id)
        and isinstance(payload.owner_name, str)
        and payload.owner_name
        and isinstance(payload.payload_json, str)
        for payload in payloads
    ):
        return False
    return len({payload.payload_id for payload in payloads}) == len(payloads)


def _text_row(
    message: ChatMessage,
) -> tuple[str | None, bytes | None, str | None, str | None] | None:
    if message.role in _TEXTLESS_ROLES or message.content is None:
        return None
    if isinstance(message.content, str):
        if message.role == "tool":
            content, frame = pack_payload(message.content)
            return content, frame, None, None
        return message.content, None, None, None
    from core.chat.content_blocks import content_block_to_dict
    from core.sessions.search_content import content_to_text

    blocks = [content_block_to_dict(block) for block in message.content]
    return (
        None,
        None,
        _store_values._optional_json(blocks, "content"),
        content_to_text(message.content),
    )


def insert_entry(
    connection: sqlite3.Connection,
    session_key: int,
    seq: int,
    message: ChatMessage,
    serialized: JsonObject,
    *,
    run_key: int | None,
    superseded_at_seq: int | None = None,
) -> tuple[int, bool]:
    """Write one validated Message and return its entry key and search eligibility.

    Tool results are linked to their call separately (:func:`link_tool_result`).
    """
    searchable = _store_fts._message_is_searchable(message)
    cursor = connection.execute(
        "INSERT INTO entries (session_key, seq, role, entry_id, created_at, run_key, model, "
        "searchable, superseded_at_seq, subagent_reply_target, skill_package_source, "
        "skill_package_name, skill_package_location, programmatic, parent_tool_call_id, "
        "cron_approval_scope) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            session_key,
            seq,
            message.role,
            message.id,
            _store_values._timestamp(message.timestamp, "Message timestamp"),
            run_key,
            message.model,
            int(searchable),
            superseded_at_seq,
            message.subagent_reply_target,
            message.skill_package.source if message.skill_package else None,
            message.skill_package.name if message.skill_package else None,
            message.skill_package.location if message.skill_package else None,
            int(message.programmatic),
            message.parent_tool_call_id,
            message.cron_approval_scope,
        ),
    )
    if cursor.lastrowid is None:
        raise SessionStoreCorruptError("SQLite did not return an entry key")
    entry_key = int(cursor.lastrowid)
    text = _text_row(message)
    if text is not None:
        connection.execute(
            "INSERT INTO entry_text (entry_key, content, content_zstd, blocks_json, "
            "search_text, external_history_json) VALUES (?, ?, ?, ?, ?, ?)",
            (
                entry_key,
                *text,
                _store_values._optional_json(
                    message.external_history, "external history", ascii_only=True
                ),
            ),
        )
    match message.role:
        case "assistant":
            _insert_assistant(connection, entry_key, message)
        case "user":
            _insert_user(connection, entry_key, message)
        case "error":
            connection.execute(
                "INSERT INTO error_entries (entry_key, error_kind) VALUES (?, ?)",
                (entry_key, message.error_kind),
            )
        case "history_edit":
            connection.execute(
                "INSERT INTO history_edit_entries (entry_key, target_entry_id) VALUES (?, ?)",
                (entry_key, message.target_message_id),
            )
        case "note" if message.model_fallback is not None:
            connection.execute(
                "INSERT INTO note_model_fallbacks (entry_key, from_model, to_model, retry_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    entry_key,
                    message.model_fallback.from_model,
                    message.model_fallback.to_model,
                    message.model_fallback.retry_at,
                ),
            )
        case "note" if message.goal_event is not None:
            goal = message.goal_event
            connection.execute(
                "INSERT INTO note_goal_events "
                "(entry_key, event, reason, objective, turn, max_turns) VALUES (?, ?, ?, ?, ?, ?)",
                (entry_key, goal.event, goal.reason, goal.objective, goal.turn, goal.max_turns),
            )
        case "compaction_checkpoint":
            _insert_checkpoint(connection, entry_key, message)
    if message.role == "note" and message.subagent_messages:
        connection.executemany(
            "INSERT INTO note_subagent_messages (entry_key, ordinal, subagent_id, title, content, "
            "delivery_id, agent_id, session_id, project_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    entry_key,
                    ordinal,
                    item.subagent_id,
                    item.title,
                    item.content,
                    item.delivery_id,
                    item.agent_id,
                    item.session_id,
                    item.project_id,
                )
                for ordinal, item in enumerate(message.subagent_messages)
            ],
        )
    if message.role == "note" and message.widget_states:
        connection.executemany(
            "INSERT INTO note_widget_states (entry_key, ordinal, widget_id, title, state_json) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (
                    entry_key,
                    ordinal,
                    item.widget_id,
                    item.title,
                    json.dumps(item.state, ensure_ascii=False, separators=(",", ":")),
                )
                for ordinal, item in enumerate(message.widget_states)
            ],
        )
    if message.role in {"tool", "note"}:
        _store_command_status.record(connection, session_key, seq, message)
    _store_attachments.record(connection, entry_key, serialized)
    return entry_key, searchable


def _insert_user(connection: sqlite3.Connection, entry_key: int, message: ChatMessage) -> None:
    if message.sender is not None:
        connection.execute(
            "INSERT INTO user_entry_senders "
            "(entry_key, sender_id, display_name, sender_role, source_kind) VALUES (?, ?, ?, ?, ?)",
            (
                entry_key,
                message.sender.id,
                message.sender.display_name,
                message.sender.role,
                message.sender.kind,
            ),
        )
    if message.input_origin is not None:
        connection.execute(
            "INSERT INTO user_entry_origins (entry_key, input_origin) VALUES (?, ?)",
            (entry_key, message.input_origin),
        )


def _output_file_fields(reference: AssistantFileReference) -> tuple[str, str | None]:
    details = {
        key: value
        for key, value in reference.to_dict().items()
        if key not in {"path", "line_index", "start_index", "end_index"}
    }
    path = reference.path
    if details.keys() & {"attachment_id", "ssh_directory", "error"}:
        # Older readers treat every path as a live server file. Only give them
        # a directory, never a remote path or the source of a saved copy.
        details["path"] = path
        path = "/"
    return path, _store_values._optional_json(details or None, "output file details")


def _insert_assistant(connection: sqlite3.Connection, entry_key: int, message: ChatMessage) -> None:
    stored_usage = (
        None
        if message.usage is None
        else {key: value for key, value in message.usage.items() if key != _USAGE_SUMMARY_KEY}
    )
    usage, usage_extra, usage_present = _split_structured_fields(stored_usage, _USAGE_VALIDATORS)
    timing, timing_extra, _timing_present = _timing_fields(message.reasoning_timing)
    connection.execute(
        "INSERT INTO assistant_entries (entry_key, thinking_effort, phase, reasoning_scope, has_tool_calls, "
        "interrupted, interruption_cause, usage_present, input_tokens, output_tokens, "
        "cache_read_tokens, cache_write_tokens, reasoning_tokens, input_tokens_estimated, "
        "output_tokens_estimated, reasoning_started_at, reasoning_completed_at, "
        "reasoning_duration_ms, usage_extra_json, reasoning_timing_extra_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            entry_key,
            message.thinking_effort,
            message.phase,
            message.reasoning_scope,
            int(message.tool_calls is not None),
            int(message.interrupted),
            message.interruption_cause,
            int(usage_present),
            *(usage.get(column) for column in _USAGE_COUNT_COLUMNS),
            *(None if key not in usage else int(usage[key]) for key in _USAGE_FLAG_COLUMNS),
            _store_values._optional_timestamp(timing.get("started_at"), "reasoning timing"),
            _store_values._optional_timestamp(timing.get("completed_at"), "reasoning timing"),
            timing.get("duration_ms"),
            usage_extra,
            timing_extra,
        ),
    )
    if (
        message.reasoning is not None
        or message.reasoning_summary is not None
        or message.reasoning_meta is not None
    ):
        connection.execute(
            "INSERT INTO assistant_reasoning (entry_key, reasoning, reasoning_zstd, "
            "summary_json, summary_json_zstd, meta_json, meta_json_zstd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                entry_key,
                *pack_payload(message.reasoning),
                *pack_payload(
                    _store_values._optional_json(message.reasoning_summary, "reasoning_summary")
                ),
                *pack_payload(
                    _store_values._optional_json(message.reasoning_meta, "reasoning_meta")
                ),
            ),
        )
    for ordinal, tool_call in enumerate(message.tool_calls or ()):
        rejection = tool_call.rejection
        cursor = connection.execute(
            "INSERT INTO tool_calls (entry_key, ordinal, call_id, name, status, rejection_code, "
            "rejection_fingerprint, argument_sequence_index, argument_sequence_length) "
            "VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (
                entry_key,
                ordinal,
                tool_call.id,
                tool_call.name,
                None if rejection is None else rejection.code,
                None if rejection is None else rejection.fingerprint,
                tool_call.argument_sequence_index,
                tool_call.argument_sequence_length,
            ),
        )
        connection.execute(
            "INSERT INTO tool_call_payloads (call_key, arguments_json, arguments_json_zstd, "
            "rejection_message, rejection_message_zstd) VALUES (?, ?, ?, ?, ?)",
            (
                cursor.lastrowid,
                *pack_payload(
                    _store_values._json_object(tool_call.arguments, "tool call arguments"),
                    placeholder="{}",
                ),
                *pack_payload(None if rejection is None else rejection.message),
            ),
        )
    connection.executemany(
        "INSERT INTO assistant_output_files (entry_key, ordinal, path, details_json, line_index, "
        "start_index, end_index) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                entry_key,
                ordinal,
                *_output_file_fields(reference),
                reference.line_index,
                reference.start_index,
                reference.end_index,
            )
            for ordinal, reference in enumerate(message.output_files or ())
        ],
    )


def _insert_checkpoint(
    connection: sqlite3.Connection, entry_key: int, message: ChatMessage
) -> None:
    usage, usage_extra, usage_present = _split_structured_fields(
        message.usage, _CHECKPOINT_USAGE_VALIDATORS
    )
    connection.execute(
        "INSERT INTO checkpoint_entries (entry_key, policy, strategy, compacted_token_count, "
        "context_tokens_before, context_tokens_after, duration_ms, usage_present, "
        "usage_extra_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            entry_key,
            message.compaction_policy,
            message.compaction_strategy,
            usage.get("compacted_token_count"),
            usage.get("context_tokens_before"),
            usage.get("context_tokens_after"),
            usage.get("compaction_duration_ms"),
            int(usage_present),
            usage_extra,
        ),
    )
    connection.execute(
        "INSERT INTO checkpoint_projections (entry_key, projection_json) VALUES (?, ?)",
        (entry_key, _store_values._optional_json(message.projection, "projection")),
    )


def link_tool_result(
    connection: sqlite3.Connection,
    session_key: int,
    entry_key: int,
    message: ChatMessage,
    *,
    run_key: int | None,
    assistant_message_id: str | None,
    facts: ToolResultFacts | None,
) -> None:
    """Attach one stored Tool result to the single open call it answers."""
    clauses = ["c.call_id = ?", "e.session_key = ?", _store_lineage.own_current()]
    values: list[Any] = [message.tool_call_id, session_key]
    if run_key is not None:
        clauses.append("e.run_key = ?")
        values.append(run_key)
    if assistant_message_id is not None:
        clauses.append("e.entry_id = ?")
        values.append(replace_lone_surrogates(assistant_message_id))
    rows = connection.execute(
        "SELECT c.call_key, c.result_entry_key, c.name, e.run_key, "
        "(e.run_key IS NULL OR (r.status = 'running' AND r.inherited = 0)) AS can_link, "
        "e.seq >= COALESCE(s.fork_point_seq, 0) AS own_call "
        "FROM tool_calls AS c JOIN entries AS e ON e.entry_key = c.entry_key "
        "JOIN sessions AS s ON s.session_key = e.session_key "
        "LEFT JOIN runs AS r ON r.run_key = e.run_key WHERE " + " AND ".join(clauses),
        values,
    ).fetchall()
    if len(rows) != 1 or not rows[0]["can_link"] or rows[0]["name"] != message.name:
        raise ChatSessionError("Tool result must identify exactly one stored invocation")
    if rows[0]["result_entry_key"] is not None:
        raise ChatSessionError("Tool invocation already has a result")
    if run_key is None and rows[0]["run_key"] is not None:
        # Even an unbound append must give History and the invocation ledger
        # the same Run. Otherwise Run reads lose the Result they just accepted.
        connection.execute(
            "UPDATE entries SET run_key = ? WHERE entry_key = ?", (rows[0]["run_key"], entry_key)
        )
    call_key = int(rows[0]["call_key"])
    timing, timing_extra, _present = _timing_fields(message.timing)
    error_code = (
        replace_lone_surrogates(facts.error_code)
        if facts is not None and facts.error_code is not None
        else None
    )
    connection.execute(
        "UPDATE tool_calls SET result_entry_key = ?, status = ?, result_ok = ?, error_code = ?, "
        "error_retryable = ?, error_attempts = ?, started_at = ?, completed_at = ?, "
        "duration_ms = ? WHERE call_key = ?",
        (
            entry_key,
            "completed" if facts is None else facts.status,
            None if facts is None or facts.ok is None else int(facts.ok),
            error_code,
            None if facts is None or facts.error_retryable is None else int(facts.error_retryable),
            None if facts is None else facts.error_attempts,
            _store_values._optional_timestamp(timing.get("started_at"), "Tool timing"),
            _store_values._optional_timestamp(timing.get("completed_at"), "Tool timing"),
            timing.get("duration_ms"),
            call_key,
        ),
    )
    connection.execute(
        "UPDATE tool_call_payloads SET display_json = ?, display_json_zstd = ?, "
        "timing_extra_json = ?, timing_extra_json_zstd = ?, media_json = ?, media_json_zstd = ? "
        "WHERE call_key = ?",
        (
            *pack_payload(_store_values._optional_json(message.tool_display, "tool_display")),
            *pack_payload(timing_extra),
            *pack_payload(_store_values._optional_json(message.tool_media, "tool_media")),
            call_key,
        ),
    )
    _store_tool_invocations.link_result(
        connection,
        session_key=session_key,
        run_key=rows[0]["run_key"],
        result_entry_key=entry_key,
        call_id=str(message.tool_call_id),
        name=rows[0]["name"],
        timestamp=_store_values._timestamp(message.timestamp, "Message timestamp"),
        started_at=_store_values._optional_timestamp(timing.get("started_at"), "Tool timing"),
        status="completed" if facts is None else facts.status,
        result_ok=None if facts is None else facts.ok,
        error_code=error_code,
        duration_ms=timing.get("duration_ms"),
        invocation_key=None if facts is None else facts.invocation_key,
        content=message.content if isinstance(message.content, str) else None,
        own_call=bool(rows[0]["own_call"]),
    )
    if facts is not None and facts.payloads:
        created_at = _store_values._timestamp(message.timestamp, "Message timestamp")
        payloads = [
            (
                payload.payload_id,
                payload.owner_name,
                replace_lone_surrogates(payload.payload_json),
                payload.sealed_payload,
            )
            for payload in facts.payloads
        ]
        connection.executemany(
            "INSERT INTO tool_result_payloads (payload_id, call_key, owner_name, created_at, "
            "payload_json, sealed_payload) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    payload_id,
                    call_key,
                    owner_name,
                    created_at,
                    payload_json if sealed is None else "null",
                    sealed,
                )
                for payload_id, owner_name, payload_json, sealed in payloads
            ],
        )
        for _payload_id, _owner_name, payload_json, _sealed in payloads:
            _store_attachments.record(connection, entry_key, json.loads(payload_json))
