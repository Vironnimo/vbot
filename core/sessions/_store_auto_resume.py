"""Durable Auto-Resume candidate claiming and open-terminal checkpoints."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime

from core.chat.errors import ChatSessionError
from core.sessions import _store_continuation, _store_values
from core.sessions._types import (
    BOOTSTRAP_WORK_ID_PREFIX,
    AutoResumeCandidate,
    AutoResumeRecoverySnapshot,
    ClosedTerminalRecord,
    IdleActiveGoalCandidate,
    RunRetryCandidate,
    SessionAddress,
    SkippedSubAgentResume,
)
from core.utils.timestamps import parse_timestamp, utc_now_timestamp

RESUMABLE_RUN_KINDS = frozenset(
    {"user", "channel", "cron", "subagent", "system", "session_message"}
)


def open_terminal_put(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    terminal_id: str,
    call_name: str,
    program: str,
    computer_id: str,
    started_at: str,
) -> None:
    """Record or update a live Agent-attached interactive Terminal."""
    connection.execute(
        "INSERT INTO session_open_terminals "
        "(terminal_id, session_key, call_name, program, computer_id, started_at) "
        "SELECT ?, s.session_key, ?, ?, ?, ? FROM sessions AS s "
        "WHERE s.project_id = ? AND s.agent_id = ? AND s.session_id = ? AND s.state = 'live' "
        "ON CONFLICT(terminal_id) DO UPDATE SET "
        "session_key = excluded.session_key, call_name = excluded.call_name, "
        "program = excluded.program, computer_id = excluded.computer_id, "
        "started_at = excluded.started_at",
        (
            terminal_id,
            call_name,
            program,
            computer_id,
            started_at,
            address.project_id or "",
            address.agent_id,
            address.session_id,
        ),
    )


def open_terminal_delete(connection: sqlite3.Connection, terminal_id: str) -> None:
    """Remove a Terminal that exited, detached, or closed outside server shutdown."""
    connection.execute(
        "DELETE FROM session_open_terminals WHERE terminal_id = ?",
        (terminal_id,),
    )


def _drain_open_terminals(connection: sqlite3.Connection) -> tuple[ClosedTerminalRecord, ...]:
    rows = connection.execute(
        "SELECT t.terminal_id, t.call_name, t.program, t.computer_id, t.started_at, "
        "s.project_id, s.agent_id, s.session_id, s.generation_id "
        "FROM session_open_terminals AS t "
        "JOIN sessions AS s ON s.session_key = t.session_key "
        "WHERE s.state = 'live' ORDER BY t.started_at, t.terminal_id"
    ).fetchall()
    connection.execute("DELETE FROM session_open_terminals")
    return tuple(
        ClosedTerminalRecord(
            terminal_id=str(row["terminal_id"]),
            address=SessionAddress(
                row["project_id"] or None, str(row["agent_id"]), str(row["session_id"])
            ),
            generation_id=str(row["generation_id"]),
            call_name=str(row["call_name"]),
            program=str(row["program"]),
            computer_id=str(row["computer_id"]),
            started_at=str(row["started_at"]),
        )
        for row in rows
    )


def _within_window(reference_iso: str, now: datetime, max_age_seconds: float) -> bool:
    try:
        reference = parse_timestamp(reference_iso)
    except ValueError:
        return False
    age = (now - reference).total_seconds()
    return age <= max_age_seconds


def _run_finished_answering(connection: sqlite3.Connection, run_key: int) -> bool:
    """Whether *run_key* already persisted a complete final Assistant answer."""
    row = connection.execute(
        "SELECT e.role, a.interrupted, a.has_tool_calls, a.phase FROM entries AS e "
        "LEFT JOIN assistant_entries AS a ON a.entry_key = e.entry_key "
        "WHERE e.run_key = ? AND e.role IN ('user', 'assistant', 'tool') "
        "AND e.programmatic = 0 AND e.superseded_at_seq IS NULL "
        "ORDER BY e.seq DESC LIMIT 1",
        (run_key,),
    ).fetchone()
    if row is None:
        return False
    return (
        row["role"] == "assistant"
        and row["phase"] != "commentary"
        and int(row["interrupted"] or 0) == 0
        and int(row["has_tool_calls"] or 0) == 0
    )


def _run_made_progress(connection: sqlite3.Connection, run_key: int, iteration_count: int) -> bool:
    """Whether *run_key* completed at least one Model step before stopping."""
    if iteration_count > 0:
        return True
    row = connection.execute(
        "SELECT 1 FROM entries AS e "
        "JOIN assistant_entries AS a ON a.entry_key = e.entry_key "
        "WHERE e.run_key = ? AND e.role = 'assistant' "
        "AND e.programmatic = 0 AND a.interrupted = 0 LIMIT 1",
        (run_key,),
    ).fetchone()
    return row is not None


def _has_newer_conversation_entry(
    connection: sqlite3.Connection, session_key: int, end_entry_key: int | None, start_seq: int
) -> bool:
    boundary_seq = start_seq
    if end_entry_key is not None:
        row = connection.execute(
            "SELECT seq FROM entries WHERE entry_key = ?", (end_entry_key,)
        ).fetchone()
        if row is not None:
            boundary_seq = int(row["seq"])
    newer = connection.execute(
        "SELECT 1 FROM entries WHERE session_key = ? AND seq > ? "
        "AND role IN ('user', 'assistant', 'tool') AND superseded_at_seq IS NULL LIMIT 1",
        (session_key, boundary_seq),
    ).fetchone()
    return newer is not None


def claim_resumed_run(connection: sqlite3.Connection, session_key: int, run_id: str) -> None:
    """Recheck the prepared continuation in its Run admission transaction.

    A manual retry or another input may have reached this generation since
    startup. Only a committed successor takes over the interrupted handoff.
    """
    previous = connection.execute(
        "SELECT r.run_key, r.run_id, r.start_seq, r.end_entry_key, e.superseded_at_seq, "
        "r.completion_reason FROM runs r LEFT JOIN entries e ON e.entry_key = r.end_entry_key "
        "WHERE r.session_key = ? AND r.inherited = 0 "
        "ORDER BY r.start_seq DESC, r.run_key DESC LIMIT 1",
        (session_key,),
    ).fetchone()
    if (
        previous is None
        or previous["run_id"] != run_id
        or previous["completion_reason"] not in ("shutdown", "update", "process_restart")
        or previous["end_entry_key"] is None
        or previous["superseded_at_seq"] is not None
        or _has_newer_conversation_entry(
            connection, session_key, previous["end_entry_key"], previous["start_seq"]
        )
        or connection.execute(
            "SELECT 1 FROM session_accessor_inputs "
            "WHERE session_key = ? AND state = 'queued' LIMIT 1",
            (session_key,),
        ).fetchone()
    ):
        raise ChatSessionError("New work superseded the interrupted Run.")
    # The successor takes over the unfinished turn, never answers already
    # committed before a Steer. Forwarding determines which texts are complete.
    connection.execute(
        "DELETE FROM subagent_answer_handoffs WHERE run_key = ? AND NOT EXISTS "
        "(SELECT 1 FROM entries e WHERE e.run_key = subagent_answer_handoffs.run_key "
        "AND e.role = 'assistant' AND e.subagent_reply_target = 'parent')",
        (previous["run_key"],),
    )


def retry_candidate(
    connection: sqlite3.Connection, address: SessionAddress, session_key: int
) -> RunRetryCandidate | None:
    """Same test for displaying Try again and admitting it in the writer.

    Seek to the last own Run *before* checking status. A later turn always
    retires a retry, even if it ended without producing any messages.
    """
    row = connection.execute(
        "SELECT r.run_key, r.run_id, r.run_kind, r.status, r.work_id, r.contributes_to_activity, "
        "r.start_seq, r.end_entry_key, r.approval_wait_json, n.schedule_id, "
        "e.superseded_at_seq, s.subagent_parent_generation_id, s.is_subagent, "
        "s.fork_parent_key, s.subagent_parent_id, c.run_key AS source_key, s.generation_id, "
        "s.source_channel_id, s.platform_conv_id "
        "FROM runs r JOIN sessions s ON s.session_key = r.session_key "
        "LEFT JOIN entries e ON e.entry_key = r.end_entry_key "
        "LEFT JOIN run_notifications n ON n.run_key = r.run_key "
        "LEFT JOIN run_continuation_sources c ON c.run_key = r.run_key AND c.depth = 0 "
        "WHERE r.session_key = ? AND r.inherited = 0 "
        "ORDER BY r.start_seq DESC, r.run_key DESC LIMIT 1",
        (session_key,),
    ).fetchone()
    if row is None or row["status"] not in ("failed", "interrupted"):
        return None
    kind, work_id, schedule_id = row["run_kind"], row["work_id"], row["schedule_id"]
    review = kind in ("memory_reflection", "skill_reflection", "reflection")
    if (
        (kind not in RESUMABLE_RUN_KINDS and not review)
        or kind == "session_message"
        or (review and row["fork_parent_key"] is None)
        or (kind == "cron" and schedule_id is None)
        or (schedule_id and kind not in ("cron", "system"))
        or (work_id and work_id.startswith(f"{BOOTSTRAP_WORK_ID_PREFIX}_"))
        or row["approval_wait_json"] is not None
        or row["end_entry_key"] is None
        or row["superseded_at_seq"] is not None
        or (
            (row["is_subagent"] or row["subagent_parent_id"] or kind == "subagent")
            and (row["source_key"] is None or row["subagent_parent_generation_id"] is None)
        )
    ):
        return None
    run_key = row["run_key"]
    if (
        review
        and not connection.execute(
            "SELECT 1 FROM session_review_forks f JOIN sessions s ON s.session_key = f.source_key "
            "WHERE f.session_key = ? AND f.source_key = ? AND s.state = 'live'",
            (session_key, row["fork_parent_key"]),
        ).fetchone()
    ):
        return None
    # A failed manual Compaction or a failure before input persistence has no
    # task to resume. Internal continuations and reviews use a Note as input.
    required_role = "user" if kind == "user" else "note"
    if not connection.execute(
        "SELECT 1 WHERE EXISTS (SELECT 1 FROM entries WHERE run_key = ? "
        "AND superseded_at_seq IS NULL AND role IN (?, 'user')) "
        # A peer can also have steered a Run of another kind. Its reply
        # subscription ends with this Run and cannot follow a manual retry.
        "AND NOT EXISTS (SELECT 1 FROM entries e JOIN user_entry_senders u "
        "ON u.entry_key = e.entry_key WHERE e.run_key = ? AND u.source_kind = 'session' "
        "AND e.superseded_at_seq IS NULL) "
        "AND NOT EXISTS (SELECT 1 FROM run_execution_owners WHERE run_key = ?) "
        "AND NOT EXISTS (SELECT 1 FROM temporary_session_bindings WHERE session_key = ?) "
        "AND NOT EXISTS (SELECT 1 FROM session_accessor_inputs WHERE session_key = ? "
        "AND state = 'queued') "
        "AND (? IS NULL OR EXISTS (SELECT 1 FROM sessions WHERE generation_id = ? "
        "AND state = 'live'))",
        (
            run_key,
            required_role,
            run_key,
            run_key,
            session_key,
            session_key,
            row["subagent_parent_generation_id"],
            row["subagent_parent_generation_id"],
        ),
    ).fetchone():
        return None
    if _has_newer_conversation_entry(
        connection, session_key, row["end_entry_key"], row["start_seq"]
    ) or _run_finished_answering(connection, run_key):
        return None
    # Older imported and resumed background turns could be marked user
    # or system without the settings of the originating job. Do not start
    # them as unrestricted chat merely because the Schedule id is missing.
    if (
        kind in ("user", "system")
        and row["source_key"] is None
        and not schedule_id
        and connection.execute(
            "SELECT 1 FROM sessions s WHERE s.session_key = ? AND ("
            f"{_store_values._SUBAGENT_SQL} OR "
            f"(({_store_values._AUTOMATION_SQL} OR EXISTS (SELECT 1 FROM session_review_forks f "
            "WHERE f.session_key = s.session_key)) "
            f"AND NOT {_store_values._HAS_PERSONAL_INPUT}))",
            (session_key,),
        ).fetchone()
    ):
        return None
    # A Channel command or a later internal turn may carry a Channel
    # destination without the original transport's live reply binding.
    # Never silently turn it into a local conversation.
    surface = None
    if not schedule_id and kind in ("user", "system", "channel"):
        from core.chat import reply_surface_from_note
        from core.chat.messages import REPLY_SURFACE_NOTE_PREFIX
        from core.sessions import _store_history

        note = _store_history.latest_note(
            connection, address, content_prefix=REPLY_SURFACE_NOTE_PREFIX
        )()
        surface = reply_surface_from_note(note) if note is not None else None
        if (kind == "channel") != (surface is not None and surface.kind == "channel"):
            return None
        if surface is None and (row["source_channel_id"] or row["platform_conv_id"]):
            return None
    source = None
    if row["source_key"] is not None or schedule_id:
        try:
            source = _store_continuation.read(
                connection, address, row["generation_id"], row["run_id"]
            )
        except ChatSessionError:
            # Missing or superseded ancestors make a retry unsafe.
            return None
    return RunRetryCandidate(
        run_id=row["run_id"],
        run_kind=kind,
        work_id=work_id,
        schedule_id=schedule_id,
        schedule_scope=source.schedule_scope if source else None,
        parent_source=source.parent_source if source else None,
        contributes_to_activity=bool(row["contributes_to_activity"]),
        reply_surface=surface,
    )


def claim_auto_resume_candidates(
    connection: sqlite3.Connection,
    *,
    enabled: bool,
    max_age_seconds: float,
    recovered_activity_at: Mapping[str, str] = {},
    now_iso: str | None = None,
) -> AutoResumeRecoverySnapshot:
    """Evaluate unchecked host-stopped Runs and drain closed-terminal records in one transaction.

    Every unchecked Run stopped by ``shutdown``, ``update`` or ``process_restart``
    is marked ``auto_resume_checked = 1`` so a later restart cannot revive it.
    """
    now_text = now_iso or utc_now_timestamp()
    now = parse_timestamp(now_text).astimezone(UTC)
    closed_terminals = _drain_open_terminals(connection)

    rows = connection.execute(
        "SELECT r.run_key, r.session_key, r.run_id, r.run_kind, r.work_id, "
        "r.contributes_to_activity, r.status, r.started_at, r.start_seq, r.completed_at, "
        "r.end_entry_key, r.completion_reason, r.iteration_count, r.approval_wait_json, "
        "r.auto_resume_of, "
        "EXISTS (SELECT 1 FROM run_continuation_sources c "
        "WHERE c.run_key = r.run_key AND c.depth = 0) AS has_source, "
        "(SELECT n.schedule_id FROM run_notifications AS n WHERE n.run_key = r.run_key) "
        "AS schedule_id, "
        "(SELECT 1 FROM run_execution_owners AS o WHERE o.run_key = r.run_key LIMIT 1) "
        "AS has_owner, "
        "(SELECT 1 FROM temporary_session_bindings AS tb "
        " WHERE tb.session_key = r.session_key LIMIT 1) AS has_temp_binding, "
        "(SELECT MAX(r2.run_key) FROM runs AS r2 "
        " WHERE r2.session_key = r.session_key AND r2.inherited = 0) AS latest_run_key, "
        "(SELECT 1 FROM session_accessor_inputs AS ai "
        " WHERE ai.session_key = r.session_key AND ai.state = 'queued' LIMIT 1) "
        "AS has_queued_input, "
        "s.project_id, s.agent_id, s.session_id, s.generation_id, s.title, s.auto_title, "
        "s.is_subagent, s.subagent_parent_id, s.subagent_parent_project_id, "
        "s.subagent_parent_agent_id, "
        "s.subagent_parent_session_id, s.subagent_parent_generation_id, "
        "json_extract(s.metadata_json, '$.goal.status') AS goal_status "
        "FROM runs AS r "
        "JOIN sessions AS s ON s.session_key = r.session_key "
        "WHERE r.auto_resume_checked = 0 AND r.inherited = 0 AND s.state = 'live' "
        "AND ((r.status = 'interrupted' AND r.completion_reason = 'process_restart') "
        "  OR (r.status = 'cancelled' AND r.completion_reason IN ('shutdown', 'update'))) "
        "ORDER BY r.run_key"
    ).fetchall()

    if rows:
        connection.executemany(
            "UPDATE runs SET auto_resume_checked = 1 WHERE run_key = ?",
            [(int(row["run_key"]),) for row in rows],
        )

    if not enabled:
        return AutoResumeRecoverySnapshot(
            candidates=(),
            skipped_subagents=(),
            closed_terminals=closed_terminals,
            idle_active_goals=(),
        )

    candidates: list[AutoResumeCandidate] = []
    skipped_subagents: list[SkippedSubAgentResume] = []
    resumed_session_keys: set[int] = set()
    skipped_session_keys: set[int] = set()

    for row in rows:
        run_key = int(row["run_key"])
        session_key = int(row["session_key"])
        run_id = str(row["run_id"])
        run_kind = str(row["run_kind"])
        work_id = str(row["work_id"]) if row["work_id"] is not None else None
        address = SessionAddress(
            row["project_id"] or None, str(row["agent_id"]), str(row["session_id"])
        )
        parent_address = (
            SessionAddress(
                row["subagent_parent_project_id"] or None,
                str(row["subagent_parent_agent_id"]),
                str(row["subagent_parent_session_id"]),
            )
            if row["subagent_parent_agent_id"] and row["subagent_parent_session_id"]
            else None
        )
        subagent_id = (
            str(row["subagent_parent_id"]) if row["subagent_parent_id"] is not None else None
        )
        subagent_title = (
            str(row["title"])
            if row["title"]
            else (str(row["auto_title"]) if row["auto_title"] else None)
        )

        # Latest own Run only; an older host-stopped Run in the same Session is superseded.
        if int(row["latest_run_key"] or 0) != run_key:
            continue

        reference_time = (
            recovered_activity_at.get(run_id) or str(row["started_at"])
            if row["completion_reason"] == "process_restart"
            else str(row["completed_at"] or row["started_at"])
        )

        eligible = (
            run_kind in RESUMABLE_RUN_KINDS
            # Manual Compaction also holds a user Run, but has no User input
            # of its own. Never continue an earlier turn on its behalf.
            and (
                run_kind != "user"
                or connection.execute(
                    "SELECT 1 FROM entries WHERE run_key = ? AND role = 'user' "
                    "AND superseded_at_seq IS NULL LIMIT 1",
                    (run_key,),
                ).fetchone()
                is not None
            )
            and not (
                run_kind == "system"
                and work_id is not None
                and work_id.startswith(f"{BOOTSTRAP_WORK_ID_PREFIX}_")
            )
            # Older delegations retain only their first caller. A later send
            # or Steer may have changed the Automation that owns the answer.
            and (
                row["has_source"]
                or (subagent_id is None and not row["is_subagent"] and run_kind != "subagent")
            )
            and (run_kind != "cron" or row["schedule_id"] is not None)
            and row["has_owner"] is None
            and row["has_temp_binding"] is None
            and row["approval_wait_json"] is None
            and row["has_queued_input"] is None
            and _within_window(reference_time, now, max_age_seconds)
            and not _has_newer_conversation_entry(
                connection,
                session_key,
                int(row["end_entry_key"]) if row["end_entry_key"] is not None else None,
                int(row["start_seq"]),
            )
            and not _run_finished_answering(connection, run_key)
        )

        if eligible and row["auto_resume_of"] is not None:
            eligible = _run_made_progress(connection, run_key, int(row["iteration_count"] or 0))

        if eligible:
            resumed_session_keys.add(session_key)
            candidates.append(
                AutoResumeCandidate(
                    address=address,
                    generation_id=str(row["generation_id"]),
                    run_id=run_id,
                    run_kind=run_kind,
                    work_id=work_id,
                    schedule_id=(
                        str(row["schedule_id"]) if row["schedule_id"] is not None else None
                    ),
                    contributes_to_activity=bool(row["contributes_to_activity"]),
                    subagent_parent_id=subagent_id,
                    subagent_title=subagent_title,
                    parent_address=parent_address,
                    parent_generation_id=(
                        str(row["subagent_parent_generation_id"])
                        if row["subagent_parent_generation_id"]
                        else None
                    ),
                    has_active_goal=row["goal_status"] == "active",
                )
            )
        else:
            skipped_session_keys.add(session_key)
            if (
                subagent_id is not None
                and parent_address is not None
                and row["has_owner"] is None
                and row["has_temp_binding"] is None
                and _within_window(reference_time, now, max_age_seconds)
            ):
                skipped_subagents.append(
                    SkippedSubAgentResume(
                        subagent_id=subagent_id,
                        title=subagent_title,
                        address=address,
                        parent_address=parent_address,
                        parent_generation_id=(
                            str(row["subagent_parent_generation_id"])
                            if row["subagent_parent_generation_id"]
                            else None
                        ),
                    )
                )

    idle_active_goals = _idle_active_goals(
        connection,
        now=now,
        max_age_seconds=max_age_seconds,
        excluded_session_keys=resumed_session_keys | skipped_session_keys,
    )
    return AutoResumeRecoverySnapshot(
        candidates=tuple(candidates),
        skipped_subagents=tuple(skipped_subagents),
        closed_terminals=closed_terminals,
        idle_active_goals=idle_active_goals,
    )


def _idle_active_goals(
    connection: sqlite3.Connection,
    *,
    now: datetime,
    max_age_seconds: float,
    excluded_session_keys: set[int],
) -> tuple[IdleActiveGoalCandidate, ...]:
    """Find active `/goal` Sessions with no interrupted Run of their own that should stay active."""
    rows = connection.execute(
        "SELECT s.session_key, s.project_id, s.agent_id, s.session_id, s.generation_id, "
        "(SELECT 1 FROM session_background_commands AS c "
        " WHERE c.session_key = s.session_key LIMIT 1) AS has_bg_command, "
        "(SELECT 1 FROM session_accessor_inputs AS ai "
        " WHERE ai.session_key = s.session_key AND ai.state = 'queued' LIMIT 1) "
        "AS has_queued_input, "
        "(SELECT r.status FROM runs AS r "
        " WHERE r.session_key = s.session_key AND r.inherited = 0 "
        " ORDER BY r.run_key DESC LIMIT 1) AS latest_run_status, "
        "(SELECT r.completed_at FROM runs AS r "
        " WHERE r.session_key = s.session_key AND r.inherited = 0 "
        " ORDER BY r.run_key DESC LIMIT 1) AS latest_run_completed_at "
        "FROM sessions AS s "
        "WHERE s.state = 'live' AND json_extract(s.metadata_json, '$.goal.status') = 'active'"
    ).fetchall()
    result: list[IdleActiveGoalCandidate] = []
    for row in rows:
        session_key = int(row["session_key"])
        if session_key in excluded_session_keys:
            continue
        has_pending_wake = row["has_bg_command"] is not None or row["has_queued_input"] is not None
        recent_completed = (
            row["latest_run_status"] == "completed"
            and row["latest_run_completed_at"] is not None
            and _within_window(str(row["latest_run_completed_at"]), now, max_age_seconds)
        )
        if has_pending_wake or recent_completed:
            result.append(
                IdleActiveGoalCandidate(
                    address=SessionAddress(
                        row["project_id"] or None, str(row["agent_id"]), str(row["session_id"])
                    ),
                    generation_id=str(row["generation_id"]),
                    has_pending_wake=has_pending_wake,
                )
            )
    return tuple(result)
