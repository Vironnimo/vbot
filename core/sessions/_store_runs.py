"""Run admission, completion, restart recovery and completion activity."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime

from core.chat.errors import ChatError, ChatSessionError
from core.runs.run import FORWARDED_RUN_KINDS
from core.sessions import (
    _store_accessor_inputs,
    _store_auto_resume,
    _store_codec,
    _store_continuation,
    _store_lineage,
    _store_mutations,
    _store_notifications,
    _store_owned,
    _store_values,
    _store_visibility,
)
from core.sessions._io import _encode_chat_history_cursor
from core.sessions._metadata import _RUN_KIND_VALUES, _completion_activity_from_state
from core.sessions._types import (
    BOOTSTRAP_WORK_ID_PREFIX,
    BootstrapRunReceipt,
    DeliveryReceiptWrite,
    JsonObject,
    RecoveredRun,
    SessionAddress,
    SessionRunAdmission,
    SessionRunCompletion,
)
from core.sessions.errors import SessionStoreCorruptError
from core.sessions.notifications import notification_allowed
from core.utils.logging import get_logger
from core.utils.surrogates import replace_lone_surrogates, without_lone_surrogates
from core.utils.timestamps import utc_now_timestamp

_LOGGER = get_logger("sessions")

_OWNER_MISMATCH_ERROR = (
    "This Session no longer matches this Run. Ask the user to resume it through its Extension."
)
_FILE_STAT_KEYS = {"path", "added", "removed"}
_CHANGE_STATS_VALIDATORS = {
    "files": _store_codec._is_non_negative_int,
    "added": _store_codec._is_non_negative_int,
    "removed": _store_codec._is_non_negative_int,
    "paths": lambda value: isinstance(value, list) and all(isinstance(path, str) for path in value),
    # Only the exact stored shape is promoted; anything richer stays in the extras.
    "file_stats": lambda value: (
        isinstance(value, list)
        and all(isinstance(entry, dict) and entry.keys() == _FILE_STAT_KEYS for entry in value)
    ),
}

# How many refused accesses one Run summary lists; ``omitted`` counts the rest.
REFUSED_APPROVALS_LIMIT = 20


def _owner_fields(admission: SessionRunAdmission) -> tuple[str, str, str, str, str] | None:
    owner = admission.owner
    if owner is None:
        if admission.input_id is not None:
            raise ChatSessionError("an owner input requires an execution owner")
        return None
    fields = (
        owner.extension,
        owner.group_id,
        owner.participant_id,
        owner.generation_id,
        owner.epoch,
    )
    if not all(isinstance(value, str) and value for value in fields) or (
        admission.input_id is not None
        and (not isinstance(admission.input_id, str) or not admission.input_id)
    ):
        raise ChatSessionError(_OWNER_MISMATCH_ERROR)
    return fields


def _validate_admission(admission: SessionRunAdmission) -> None:
    if not isinstance(admission.run_id, str) or not admission.run_id:
        raise ChatSessionError("invalid Run start")
    if admission.run_kind not in _RUN_KIND_VALUES:
        raise ChatSessionError(f"unknown run kind: {admission.run_kind}")
    if admission.accessor_input_id is not None and (
        admission.input_id is not None
        or (
            admission.owner is not None
            and (
                admission.run_kind != "user"
                or admission.owner.generation_id != admission.expected_generation_id
            )
        )
    ):
        raise ChatSessionError("An ordinary Accessor input cannot claim Extension-owned execution")
    if admission.work_id is not None and (
        not isinstance(admission.work_id, str) or not admission.work_id
    ):
        raise ChatSessionError("invalid Run work id")


def admit_run(
    connection: sqlite3.Connection, address: SessionAddress, admission: SessionRunAdmission
) -> list[str]:
    """Admit one Run: its row, its Run kind and its execution owner together.

    Without an expected generation, a missing live Session is created.
    Otherwise the same generation must still be live. Admitting an already
    running Run here is a no-op when it carries the same owner; a settled or inherited Run
    is never admitted again. An owner's participant binding must still be live
    in the generation the owner names.
    """
    _validate_admission(admission)
    owner = _owner_fields(admission)
    started_at = _store_values._timestamp(admission.started_at, "Run start")
    if admission.expected_generation_id is None:
        _store_mutations.ensure_live(connection, address, admission.working_project_id)
    state = _store_values._require_live(connection, address)
    if (
        admission.expected_generation_id is not None
        and state["generation_id"] != admission.expected_generation_id
    ):
        raise ChatSessionError("Session generation changed before Run admission")
    session_key = int(state["session_key"])
    existing = connection.execute(
        "SELECT r.run_key, r.status, r.inherited, o.owner_name, o.group_id, o.participant_id, "
        "o.participant_generation_id, o.epoch, o.input_id FROM runs AS r "
        "LEFT JOIN run_execution_owners AS o ON o.run_key = r.run_key "
        "WHERE r.session_key = ? AND r.run_id = ?",
        (session_key, admission.run_id),
    ).fetchone()
    if existing is not None:
        if existing["status"] != "running" or existing["inherited"]:
            raise ChatSessionError("A settled or inherited Run cannot be admitted again")
        recorded = (
            None
            if existing["owner_name"] is None
            else (
                str(existing["owner_name"]),
                str(existing["group_id"]),
                str(existing["participant_id"]),
                str(existing["participant_generation_id"]),
                str(existing["epoch"]),
            )
        )
        if (owner is not None or admission.accessor_input_id is not None) and (
            recorded != owner or existing["input_id"] != admission.input_id
        ):
            raise ChatSessionError(_OWNER_MISMATCH_ERROR)
        if admission.accessor_input_id is not None:
            # Lost admission acknowledgements replay the exact claim. An
            # already running Run can never adopt a new input at admission.
            receipt = _store_accessor_inputs.lookup(connection, admission.accessor_input_id)
            if (
                receipt is None
                or receipt["input_state"] != "started"
                or receipt["run_key"] != existing["run_key"]
                or receipt["session_key"] != session_key
            ):
                raise ChatSessionError("This Run did not start with the supplied Accessor input")
        return []
    if admission.auto_resume_of is not None:
        _store_auto_resume.claim_resumed_run(connection, session_key, admission.auto_resume_of)
    if admission.retry_of is not None:
        candidate = _store_auto_resume.retry_candidate(connection, address, session_key)
        if candidate is None or candidate.run_id != admission.retry_of:
            raise ChatSessionError("This Run can no longer be retried.")
    if _store_lineage.inherited_run_key(connection, session_key, admission.run_id) is not None:
        raise ChatSessionError("A settled or inherited Run cannot be admitted again")
    if owner is not None:
        # The owner's participant binding must still name the generation the
        # owner holds. The Run may execute in that Session or in a descendant
        # Session the owner continues.
        binding = connection.execute(
            "SELECT 1 FROM temporary_session_bindings AS b "
            "JOIN sessions AS s ON s.session_key = b.session_key "
            "WHERE b.owner_name = ? AND b.group_id = ? AND b.participant_id = ? "
            "AND s.generation_id = ? AND s.state = 'live'",
            owner[:4],
        ).fetchone()
        if binding is None:
            raise ChatSessionError(_OWNER_MISMATCH_ERROR)
    if admission.owner_carrier is not None:
        if owner is None or not admission.input_id or owner[3] != state["generation_id"]:
            raise ChatSessionError(_OWNER_MISMATCH_ERROR)
        message, digest, kind = admission.owner_carrier
        _store_owned.append_messages_with_receipts(
            connection,
            address,
            generation_id=owner[3],
            owner_name=owner[0],
            messages=[message],
            receipts=[DeliveryReceiptWrite(0, admission.input_id, digest, kind, message.role)],
            deduplicate_carrier=True,
        )
        state = _store_values._require_live(connection, address)
    cursor = connection.execute(
        "INSERT INTO runs (run_key, session_key, run_id, work_id, run_kind, "
        "contributes_to_activity, status, started_at, start_seq, history_edit, "
        "auto_resume_of, auto_resume_checked) "
        f"VALUES ({_store_values.RUN_KEY_HIGH_WATER} + 1, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)",
        (
            session_key,
            admission.run_id,
            admission.work_id,
            admission.run_kind,
            int(admission.contributes_to_activity),
            started_at,
            int(state["next_seq"]),
            int(admission.history_edit),
            admission.auto_resume_of,
            # A Channel retry depends on live ingress authority and an exact
            # delivery plan that a new process cannot reconstruct.
            int(admission.retry_of is not None and admission.run_kind == "channel"),
        ),
    )
    run_key = int(cursor.lastrowid or 0)
    if _is_bootstrap_work(admission.run_kind, admission.work_id):
        if admission.auto_resume_of is not None:
            transferred = connection.execute(
                "UPDATE bootstrap_run_receipts SET run_id = ?, status = 'running', "
                "completed_at = NULL WHERE work_id = ? AND run_id = ? AND generation_id = ? "
                "AND status IN ('cancelled', 'interrupted')",
                (
                    admission.run_id,
                    admission.work_id,
                    admission.auto_resume_of,
                    state["generation_id"],
                ),
            )
            if not transferred.rowcount:
                raise ChatSessionError("The interrupted startup Run no longer owns this claim")
        else:
            connection.execute(
                "INSERT INTO bootstrap_run_receipts "
                "(work_id, run_id, generation_id, session_id, status) "
                "VALUES (?, ?, ?, ?, 'running')",
                (admission.work_id, admission.run_id, state["generation_id"], address.session_id),
            )
    if owner is None and (
        admission.schedule_id or admission.parent_source or state["subagent_parent_id"]
    ):
        _store_continuation.record(connection, run_key, str(state["generation_id"]), admission)
    if admission.schedule_id is not None:
        connection.execute(
            "INSERT INTO run_notifications (run_key, session_key, schedule_id, policy, eligible) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                run_key,
                session_key,
                admission.schedule_id,
                admission.notification_policy,
                int(admission.notification_eligible),
            ),
        )
    if owner is not None:
        try:
            connection.execute(
                "INSERT INTO run_execution_owners (run_key, session_key, run_id, input_id, "
                "owner_name, group_id, participant_id, participant_generation_id, epoch) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_key, session_key, admission.run_id, admission.input_id, *owner),
            )
        except sqlite3.IntegrityError as exc:
            raise ChatSessionError(_OWNER_MISMATCH_ERROR) from exc
    if admission.accessor_input_id is not None:
        _store_accessor_inputs.claim(connection, session_key, admission.accessor_input_id, run_key)
    _store_mutations.record_run_kind_by_key(connection, session_key, admission.run_kind)
    read = (
        _store_notifications.mark_through_sequence(
            connection, session_key, int(state["next_seq"]) - 1
        )
        if owner is None and admission.run_kind in {"user", "channel"}
        else []
    )
    _store_values._touch_state(connection, session_key)
    return read


def finish_run(
    connection: sqlite3.Connection, address: SessionAddress, completion: SessionRunCompletion
) -> JsonObject:
    """Complete one running Run with its summary entry, in one transaction.

    The summary entry closes the Run's history. Unresolved Tool calls of the
    Run end cancelled (for a cancelled Run) or interrupted, its stream draft is
    deleted, and an activity-contributing Run becomes the Session's latest
    completion. Returns the committed cursor.
    """
    from core.chat.messages import ChatMessage

    state = _store_values._require_live(
        connection, address, expected_generation_id=completion.expected_generation_id
    )
    session_key = int(state["session_key"])
    run = connection.execute(
        "SELECT run_key, run_kind, work_id, status, inherited FROM runs "
        "WHERE session_key = ? AND run_id = ?",
        (session_key, completion.run_id),
    ).fetchone()
    if run is None or run["status"] != "running" or run["inherited"]:
        raise ChatSessionError("Only an admitted running Run can be completed")
    run_key = int(run["run_key"])
    from core.sessions import _store_tool_invocations

    _store_tool_invocations.settle_run(connection, session_key, run_key, completion.status)
    if _store_accessor_inputs.materialize_unwritten_input(connection, address, completion.run_id):
        state = _store_values._require_live(connection, address)
    summary = ChatMessage.run_summary(
        run_id=completion.run_id,
        work_id=completion.work_id,
        status=completion.status,
        timing=completion.timing,
        iteration_count=completion.iteration_count,
        change_stats=completion.change_stats,
        completion_reason=(
            completion.completion_reason
            if completion.status in {"cancelled", "interrupted"}
            else None
        ),
        timestamp=datetime.fromisoformat(
            _store_values._timestamp(completion.timing.get("completed_at", ""), "Run completion")
        ),
    )
    summary = replace(summary, subagent_reply_target=_store_values.subagent_reply_target(state))
    summary.validate()
    # Changed paths are file names, which can hold lone surrogates.
    summary, serialized = _store_codec.storable(summary)
    timing, timing_extra, _present = _store_codec._timing_fields(summary.timing)
    completed_at = _store_values._timestamp(str(timing["completed_at"]), "Run completion")
    if _is_bootstrap_work(run["run_kind"], run["work_id"]):
        connection.execute(
            "UPDATE bootstrap_run_receipts SET status = ?, completed_at = ? "
            "WHERE work_id = ? AND run_id = ? AND generation_id = ?",
            (
                completion.status,
                completed_at,
                run["work_id"],
                completion.run_id,
                state["generation_id"],
            ),
        )
    seq = int(state["next_seq"])
    entry_key, _ = _store_codec.insert_entry(
        connection, session_key, seq, summary, serialized, run_key=run_key
    )
    connection.execute(
        "UPDATE runs SET work_id = COALESCE(?, work_id), status = ?, completed_at = ?, "
        "duration_ms = ?, timing_started_at = ?, timing_extra_json = ?, iteration_count = ?, "
        "completion_reason = ?, end_entry_key = ?, "
        # A live cancellation knows about all requests, including those whose
        # wait records were already cleared by cancellation cleanup.
        "auto_resume_checked = CASE WHEN ? IN ('shutdown', 'update') "
        "AND COALESCE(?, approval_wait_json IS NOT NULL) THEN 1 ELSE auto_resume_checked END, "
        # Only a restart leaves the request it waited for: nobody answered it.
        "approval_wait_json = CASE WHEN ? = 'process_restart' THEN approval_wait_json END "
        "WHERE run_key = ?",
        (
            completion.work_id,
            completion.status,
            completed_at,
            timing.get("duration_ms"),
            _store_values._optional_timestamp(timing.get("started_at"), "Run timing"),
            timing_extra,
            completion.iteration_count,
            completion.completion_reason,
            entry_key,
            completion.completion_reason,
            completion.approval_pending_at_cancel,
            completion.completion_reason,
            run_key,
        ),
    )
    if (
        state["subagent_parent_generation_id"]
        and run["run_kind"] in FORWARDED_RUN_KINDS
        and (
            completion.status in {"completed", "failed", "interrupted"}
            or (
                completion.status == "cancelled"
                and completion.completion_reason in {"shutdown", "update"}
            )
        )
    ):
        # An unfinished turn can owe the Parent an outcome even before any
        # Assistant output. Earlier answers keep their own recipient across a
        # redirect. A temporary Extension owner ends with its process.
        owes_outcome = (
            completion.status != "completed" and summary.subagent_reply_target == "parent"
        )
        connection.execute(
            "INSERT INTO subagent_answer_handoffs (run_key, parent_key, child_run_id) "
            "SELECT ?, p.session_key, ? FROM sessions p WHERE p.generation_id = ? "
            "AND p.state = 'live' AND NOT EXISTS "
            "(SELECT 1 FROM run_execution_owners WHERE run_key = ?) AND (? OR EXISTS "
            "(SELECT 1 FROM entries WHERE run_key = ? AND role = 'assistant' "
            "AND subagent_reply_target = 'parent'))",
            (
                run_key,
                completion.run_id,
                state["subagent_parent_generation_id"],
                run_key,
                owes_outcome,
                run_key,
            ),
        )
    # Without final statistics (a Run a restart interrupted) the Run keeps the
    # statistics it recorded while running.
    if summary.change_stats is not None:
        _write_change_stats(connection, run_key, summary.change_stats)
    # Probe the ending Run's entries before checking whether each Call has a Result.
    # Without unary + SQLite prefers the unique result index and visits NULLs of all Runs.
    connection.execute(
        "UPDATE tool_calls SET status = ?, completed_at = ? WHERE +result_entry_key IS NULL "
        "AND status IN ('pending', 'running') AND entry_key IN "
        "(SELECT entry_key FROM entries WHERE run_key = ?)",
        (
            "cancelled" if completion.status == "cancelled" else "interrupted",
            completed_at,
            run_key,
        ),
    )
    connection.execute("DELETE FROM run_stream_drafts WHERE run_key = ?", (run_key,))
    # Admission precedes the User carrier, so started inputs keep their blob
    # roots until terminal settlement (including restart recovery).
    connection.execute(
        "DELETE FROM session_accessor_input_attachments WHERE input_key IN "
        "(SELECT input_key FROM session_accessor_inputs WHERE run_key = ?)",
        (run_key,),
    )
    connection.execute(
        "DELETE FROM session_accessor_input_carriers WHERE input_key IN "
        "(SELECT input_key FROM session_accessor_inputs WHERE run_key = ?)",
        (run_key,),
    )
    # Completed receipt projections need identity and outcome, not a second
    # durable copy of input already retained in canonical History.
    connection.execute(
        "UPDATE session_accessor_input_payloads SET payload_json = '{}' WHERE input_key IN "
        "(SELECT i.input_key FROM session_accessor_inputs AS i WHERE i.run_key = ? "
        "AND EXISTS (SELECT 1 FROM entries AS e WHERE e.run_key = i.run_key AND e.role = 'user'))",
        (run_key,),
    )
    latest = (
        (run_key, completion.status, completed_at)
        if completion.contributes_to_activity
        else (
            state["latest_completion_run_key"],
            state["latest_completion_status"],
            state["latest_completion_at"],
        )
    )
    # A result addressed to the Parent or a stop requested by the user
    # requires no new attention, even when the user has left this Session.
    read_on_completion = completion.contributes_to_activity and (
        summary.subagent_reply_target == "parent" or completion.cancelled_by_user
    )
    read = run_key if read_on_completion else state["read_completion_run_key"]
    source = connection.execute(
        "SELECT schedule_id, policy FROM run_notifications WHERE run_key = ?", (run_key,)
    ).fetchone()
    policy = (
        (completion.notification_policy or source["policy"])
        if source is not None and source["schedule_id"] is not None
        else state["chat_notification_policy"]
    )
    connection.execute(
        "INSERT INTO run_notifications (run_key, session_key, eligible, is_read, policy) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(run_key) DO UPDATE SET "
        "eligible = excluded.eligible, is_read = excluded.is_read, policy = excluded.policy",
        (
            run_key,
            session_key,
            int(completion.contributes_to_activity),
            int(read_on_completion or not completion.contributes_to_activity),
            policy,
        ),
    )
    connection.execute(
        "UPDATE sessions SET next_seq = ?, last_activity_at = ?, "
        "last_entry_id = ?, latest_completion_run_key = ?, latest_completion_status = ?, "
        "latest_completion_at = ?, read_completion_run_key = ?, "
        "history_revision = history_revision + 1, "
        "state_revision = state_revision + 1 WHERE session_key = ?",
        (seq + 1, completed_at, summary.id, *latest, read, session_key),
    )
    generation_id = str(state["generation_id"])
    result: JsonObject = {
        "history_persisted": True,
        "notification_allowed": (
            completion.contributes_to_activity
            and not read_on_completion
            and notification_allowed(policy, completion.status)
        ),
        "schedule_id": source["schedule_id"] if source is not None else None,
        "history_generation_id": generation_id,
        "history_cursor": _encode_chat_history_cursor(generation_id, seq + 1),
        "terminal_sequence": seq,
    }
    result["notification_activity"] = _completion_activity_from_state(
        _completion_activity(connection, session_key)
    )
    if read_on_completion:
        result["completion_read"] = True
    return result


def record_run_changes(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    change_stats: JsonObject,
    expected_generation_id: str | None,
) -> None:
    """Store a running Run's change statistics so far; its completion replaces them.

    A Run that a process restart interrupts keeps the statistics it reached.
    """
    from core.chat.messages import ChatMessage

    run_key = _running_run_key(
        connection, address, run_id, expected_generation_id, "records change statistics"
    )
    ChatMessage.validate_change_stats(change_stats)
    _write_change_stats(connection, run_key, without_lone_surrogates(change_stats))


def _write_change_stats(
    connection: sqlite3.Connection, run_key: int, change_stats: JsonObject
) -> None:
    """Replace one Run's stored change statistics with validated ``change_stats``."""
    changes, changes_extra, _present = _store_codec._split_structured_fields(
        change_stats, _CHANGE_STATS_VALIDATORS
    )
    connection.execute(
        "UPDATE runs SET changed_files = ?, lines_added = ?, lines_removed = ?, "
        "change_stats_extra_json = ? WHERE run_key = ?",
        (
            changes.get("files"),
            changes.get("added"),
            changes.get("removed"),
            changes_extra,
            run_key,
        ),
    )
    connection.execute("DELETE FROM run_change_paths WHERE run_key = ?", (run_key,))
    paths = changes.get("paths", [])
    # Validation aligned file_stats with paths entry by entry.
    line_counts = [
        (entry["added"], entry["removed"]) for entry in changes.get("file_stats", ())
    ] or [(None, None)] * len(paths)
    connection.executemany(
        "INSERT INTO run_change_paths (run_key, ordinal, path, lines_added, lines_removed) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (run_key, ordinal, path, *counts)
            for ordinal, (path, counts) in enumerate(zip(paths, line_counts, strict=True))
        ],
    )


def _running_run_key(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    expected_generation_id: str | None,
    action: str,
) -> int:
    state = _store_values._require_live(
        connection,
        address,
        columns="s.session_key, s.generation_id",
        expected_generation_id=expected_generation_id,
    )
    run = connection.execute(
        "SELECT run_key, status, inherited FROM runs WHERE session_key = ? AND run_id = ?",
        (int(state["session_key"]), run_id),
    ).fetchone()
    if run is None or run["status"] != "running" or run["inherited"]:
        raise ChatSessionError(f"Only an admitted running Run {action}")
    return int(run["run_key"])


_APPROVAL_TARGET = (
    "run_id = ? AND status = 'running' AND inherited = 0 AND session_key IN "
    f"(SELECT s.session_key FROM sessions AS s WHERE {_store_values._LIVE_ADDRESS} "
    "AND s.generation_id = COALESCE(?, s.generation_id))"
)


def record_approval_wait(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    request_id: str,
    wait: JsonObject | None,
    expected_generation_id: str | None,
) -> None:
    """Note the approval request a running Run waits for, or that request's end.

    Ending names its request, so a late end never clears a newer request's
    wait. A Session or Run that is gone has nothing left to note.
    """
    target = (run_id, *_store_values._scope(address), expected_generation_id)
    if wait is None:
        connection.execute(
            f"UPDATE runs SET approval_wait_json = NULL WHERE {_APPROVAL_TARGET} "
            "AND json_extract(approval_wait_json, '$.request_id') = ?",
            (*target, request_id),
        )
        return
    connection.execute(
        f"UPDATE runs SET approval_wait_json = ? WHERE {_APPROVAL_TARGET}",
        (json.dumps({**wait, "request_id": request_id}, ensure_ascii=False), *target),
    )


def record_refused_approval(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    refused: JsonObject,
    expected_generation_id: str | None,
) -> None:
    """Add a request a running Run refused without asking to its list of refused accesses.

    The list keeps each access once and at most ``REFUSED_APPROVALS_LIMIT``
    entries; ``omitted`` counts the rest. A Session or Run that is gone has
    nothing left to note.
    """
    row = connection.execute(
        f"SELECT run_key, refused_approvals_json FROM runs WHERE {_APPROVAL_TARGET}",
        (run_id, *_store_values._scope(address), expected_generation_id),
    ).fetchone()
    if row is None:
        return
    stored = _store_values.refused_approvals(row["refused_approvals_json"]) or {
        "accesses": [],
        "omitted": 0,
    }
    accesses = list(stored["accesses"])
    if refused in accesses:
        return
    omitted = int(stored["omitted"])
    if len(accesses) < REFUSED_APPROVALS_LIMIT:
        accesses.append(refused)
    else:
        omitted += 1
    connection.execute(
        "UPDATE runs SET refused_approvals_json = ? WHERE run_key = ?",
        (
            json.dumps({"accesses": accesses, "omitted": omitted}, ensure_ascii=False),
            int(row["run_key"]),
        ),
    )


def append_stream_draft(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    expected_generation_id: str | None,
    *,
    model: str,
    reasoning_delta: str,
    content_delta: str,
    tool_calls: Sequence[JsonObject] = (),
) -> None:
    """Append streamed output of a running Run's current Model step to its draft.

    *tool_calls* are the canonical Tool Calls that started since the last chunk.
    Lone surrogates, which UTF-8 cannot encode, are stored as U+FFFD, as in the
    Assistant entry that later holds this output.
    """
    if not model:
        raise ChatSessionError("A stream draft chunk requires its Model")
    if not reasoning_delta and not content_delta and not tool_calls:
        return
    run_key = _running_run_key(
        connection, address, run_id, expected_generation_id, "records a stream draft"
    )
    connection.execute(
        "INSERT INTO run_stream_drafts "
        "(run_key, model, reasoning_delta, content_delta, tool_calls_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            run_key,
            replace_lone_surrogates(model),
            replace_lone_surrogates(reasoning_delta),
            replace_lone_surrogates(content_delta),
            (
                json.dumps(without_lone_surrogates(list(tool_calls)), ensure_ascii=False)
                if tool_calls
                else None
            ),
        ),
    )


def discard_stream_draft(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str,
    expected_generation_id: str | None,
) -> None:
    """Delete a running Run's stream draft, whose Model step starts over."""
    run_key = _running_run_key(
        connection, address, run_id, expected_generation_id, "discards a stream draft"
    )
    connection.execute("DELETE FROM run_stream_drafts WHERE run_key = ?", (run_key,))


def _materialize_stream_draft(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_key: int,
    run_id: str,
    timestamp: datetime,
) -> None:
    """Append what a Run streamed before a restart as its interrupted Assistant entry."""
    from core.chat.messages import ChatMessage, ToolCall

    chunks = connection.execute(
        "SELECT model, reasoning_delta, content_delta, tool_calls_json FROM run_stream_drafts "
        "WHERE run_key = ? ORDER BY chunk_key",
        (run_key,),
    ).fetchall()
    content = "".join(str(chunk["content_delta"]) for chunk in chunks)
    reasoning = "".join(str(chunk["reasoning_delta"]) for chunk in chunks)
    # Calls that started before the restart may have had effects; the entry
    # records them, and the next request reports their unknown outcome.
    tool_calls = [
        ToolCall.from_dict(call)
        for chunk in chunks
        if chunk["tool_calls_json"] is not None
        for call in json.loads(str(chunk["tool_calls_json"]))
    ]
    if not content and not reasoning and not tool_calls:
        return
    message = ChatMessage.assistant(
        model=str(chunks[-1]["model"]),
        content=content or None,
        reasoning=reasoning or None,
        tool_calls=tool_calls or None,
        interrupted=True,
        interruption_cause="process_restart",
        timestamp=timestamp,
    )
    _store_mutations.append_messages(connection, address, [message], run_id=run_id)


def recover_interrupted_runs(connection: sqlite3.Connection) -> tuple[RecoveredRun, ...]:
    """Settle Runs a stopped process left running, without retrying any work.

    Output a Run streamed but had not yet stored as an Assistant entry becomes
    its interrupted Assistant entry, before the Run's summary entry. Returns
    the settled Runs.
    """
    now = utc_now_timestamp()
    rows = connection.execute(
        "SELECT r.run_key, r.run_id, r.run_kind, r.work_id, "
        "COALESCE((SELECT n.eligible FROM run_notifications AS n WHERE n.run_key = r.run_key), "
        "r.contributes_to_activity) AS contributes_to_activity, "
        "r.iteration_count, r.started_at, r.approval_wait_json, "
        "s.last_activity_at, s.project_id, s.agent_id, s.session_id FROM runs AS r "
        "JOIN sessions AS s ON s.session_key = r.session_key "
        "WHERE r.status = 'running' AND r.inherited = 0 AND s.state = 'live' "
        "ORDER BY r.run_key"
    ).fetchall()
    recovered: list[RecoveredRun] = []
    for row in rows:
        connection.execute("SAVEPOINT recover_run")
        try:
            recovered.append(_recover_run(connection, row, now))
        except (
            ChatError,
            SessionStoreCorruptError,
            sqlite3.IntegrityError,
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
            RecursionError,
            OverflowError,
        ) as exc:
            # A partially materialized carrier must not outlive its failed settlement.
            # Leave the original Run, draft and receipts intact for repair.
            connection.execute("ROLLBACK TO recover_run")
            _LOGGER.warning(
                "Interrupted Run recovery deferred (run=%s error=%s)",
                row["run_id"],
                type(exc).__name__,
            )
        connection.execute("RELEASE recover_run")
    return tuple(recovered)


def _recover_run(connection: sqlite3.Connection, row: sqlite3.Row, now: str) -> RecoveredRun:
    started_at = str(row["started_at"])
    last_activity_at = str(row["last_activity_at"])
    pre_recovery_activity_at = max(started_at, last_activity_at)
    started = datetime.fromisoformat(started_at)
    completed = datetime.fromisoformat(now)
    address = _store_values._address(row)
    run_id = str(row["run_id"])
    iterations = int(row["iteration_count"] or 0)
    _store_accessor_inputs.materialize_unwritten_input(connection, address, run_id)
    _materialize_stream_draft(connection, address, int(row["run_key"]), run_id, completed)
    finish_run(
        connection,
        address,
        SessionRunCompletion(
            run_id=run_id,
            status="interrupted",
            contributes_to_activity=bool(row["contributes_to_activity"]),
            work_id=row["work_id"],
            iteration_count=iterations,
            completion_reason="process_restart",
            timing={
                "started_at": started_at,
                "completed_at": now,
                "duration_ms": max(0, round((completed - started).total_seconds() * 1000)),
            },
        ),
    )
    # Recovery and Auto-Resume selection can be separated by another restart.
    connection.execute(
        "UPDATE runs SET pre_recovery_activity_at = ? WHERE run_key = ?",
        (pre_recovery_activity_at, row["run_key"]),
    )
    return RecoveredRun(
        address=address,
        run_id=run_id,
        run_kind=str(row["run_kind"]),
        started_at=started_at,
        iteration_count=iterations,
        unanswered_approval=_store_values.approval_wait(row["approval_wait_json"]),
    )


def _is_bootstrap_work(run_kind: str, work_id: str | None) -> bool:
    # The private startup claim identifies the work. Visible Automations run as
    # Cron, while the system-owned update continuation retains its internal identity.
    return (
        run_kind in {"cron", "system"}
        and work_id is not None
        and work_id.startswith(f"{BOOTSTRAP_WORK_ID_PREFIX}_")
    )


def bootstrap_run_receipt(
    connection: sqlite3.Connection, work_id: str
) -> BootstrapRunReceipt | None:
    row = connection.execute(
        "SELECT r.run_id, COALESCE(s.session_id, r.session_id) AS session_id, "
        "r.status, r.completed_at FROM bootstrap_run_receipts AS r "
        "LEFT JOIN sessions AS s ON s.generation_id = r.generation_id WHERE r.work_id = ?",
        (work_id,),
    ).fetchone()
    return (
        BootstrapRunReceipt(row["run_id"], row["session_id"], row["status"], row["completed_at"])
        if row is not None
        else None
    )


def _completion_activity(connection: sqlite3.Connection, session_key: int) -> sqlite3.Row:
    row: sqlite3.Row = connection.execute(
        f"SELECT {_store_visibility._COMPLETION_ACTIVITY_COLUMNS} FROM sessions AS s "
        f"{_store_visibility._COMPLETION_ACTIVITY_JOIN} "
        "WHERE s.session_key = ?",
        (session_key,),
    ).fetchone()
    return row
