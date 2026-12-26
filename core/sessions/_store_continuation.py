"""Durable Run and delegation provenance for continuing the same work."""

from __future__ import annotations

import sqlite3

from core.chat.errors import ChatSessionError
from core.runs import RunContinuationSource
from core.sessions import _store_values, _store_visibility
from core.sessions._types import SessionAddress, SessionRunAdmission
from core.sessions.errors import SessionNotFoundError


def record(
    connection: sqlite3.Connection,
    run_key: int,
    generation_id: str,
    source: SessionRunAdmission | RunContinuationSource,
) -> None:
    """Snapshot the entire calling chain; an ancestor can itself be steered later."""
    depth = 0
    while True:
        settings = source.run_overrides
        connection.execute(
            "INSERT INTO run_continuation_sources "
            "(run_key, depth, generation_id, schedule_id, schedule_scope, "
            "model, thinking_effort) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_key,
                depth,
                generation_id,
                source.schedule_id,
                source.schedule_scope,
                settings.model if settings else None,
                settings.thinking_effort if settings else None,
            ),
        )
        if source.parent_source is None:
            return
        source = source.parent_source
        if source.generation_id is None:
            # An origin with no generation can still deliver in this process.
            # Do not let a restart turn this partial chain into ordinary Chat.
            connection.execute("DELETE FROM run_continuation_sources WHERE run_key = ?", (run_key,))
            return
        generation_id = source.generation_id
        depth += 1


def steer(
    connection: sqlite3.Connection,
    address: SessionAddress,
    run_id: str | None,
    source: RunContinuationSource,
) -> None:
    """Replace the snapshot in the transaction that accepts the new input."""
    state = _store_values._require_live(connection, address)
    row = connection.execute(
        "SELECT run_key FROM runs WHERE session_key = ? AND run_id = ? "
        "AND inherited = 0 AND status = 'running'",
        (state["session_key"], run_id),
    ).fetchone()
    if row is None:
        raise ChatSessionError("The Run receiving the new input is no longer active.")
    run_key = int(row["run_key"])
    connection.execute("DELETE FROM run_continuation_sources WHERE run_key = ?", (run_key,))
    record(connection, run_key, str(state["generation_id"]), source)


def ambiguous_origin(connection: sqlite3.Connection, session_key: int) -> bool:
    """Older background turns could be marked user or system without a Schedule."""
    return (
        connection.execute(
            "SELECT 1 FROM sessions s WHERE s.session_key = ? AND ("
            f"{_store_visibility._SUBAGENT_SQL} OR "
            f"(({_store_visibility._AUTOMATION_SQL} OR EXISTS (SELECT 1 "
            "FROM session_review_forks f "
            "WHERE f.session_key = s.session_key)) "
            f"AND NOT {_store_visibility._HAS_PERSONAL_INPUT}))",
            (session_key,),
        ).fetchone()
        is not None
    )


def read(
    connection: sqlite3.Connection,
    address: SessionAddress,
    generation_id: str,
    run_id: str,
) -> RunContinuationSource:
    """Resolve moves by generation. Never infer a caller from the first delegation."""
    from core.projects import AgentOverrides

    state = _store_values._require_live(connection, address)
    if state["generation_id"] != generation_id:
        raise SessionNotFoundError("The Session was replaced.")
    run = connection.execute(
        "SELECT r.run_key, r.run_kind, r.status, r.completion_reason, n.schedule_id, "
        "(SELECT e.cron_approval_scope FROM entries e WHERE e.run_key = r.run_key "
        "AND e.cron_approval_scope IS NOT NULL LIMIT 1) AS approval_scope "
        "FROM runs r LEFT JOIN run_notifications n ON n.run_key = r.run_key "
        "WHERE r.session_key = ? AND r.run_id = ? AND r.inherited = 0",
        (state["session_key"], run_id),
    ).fetchone()
    if run is None:
        raise SessionNotFoundError("The original Run is no longer available.")
    if run["status"] == "cancelled" and run["completion_reason"] == "user":
        raise ChatSessionError("The user stopped the original Run.")
    if run["run_kind"] in ("cron", "calendar") and not run["schedule_id"]:
        raise ChatSessionError("The original Automation cannot be verified.")
    rows = connection.execute(
        "SELECT c.depth, c.generation_id, c.schedule_id, c.schedule_scope, "
        "c.model, c.thinking_effort, s.project_id, s.agent_id, "
        "s.session_id, s.subagent_parent_generation_id FROM run_continuation_sources c "
        "LEFT JOIN sessions s ON s.generation_id = c.generation_id AND s.state = 'live' "
        "WHERE c.run_key = ? ORDER BY c.depth DESC",
        (run["run_key"],),
    ).fetchall()
    if not rows:
        if state["subagent_parent_id"] or state["is_subagent"] or run["run_kind"] == "subagent":
            raise ChatSessionError("The original delegation cannot be verified.")
        if (
            run["run_kind"] in ("user", "system")
            and not run["schedule_id"]
            and ambiguous_origin(connection, state["session_key"])
        ):
            raise ChatSessionError("The original Run source cannot be verified.")
        return RunContinuationSource(
            agent_id=address.agent_id,
            session_id=address.session_id,
            project_id=address.project_id,
            generation_id=generation_id,
            schedule_id=run["schedule_id"],
            schedule_scope=run["approval_scope"],
            notification_policy=None,
            completion_activity=None,
            run_overrides=None,
        )
    source: RunContinuationSource | None = None
    for row in rows:
        if row["session_id"] is None or (
            source is not None and row["subagent_parent_generation_id"] != source.generation_id
        ):
            raise SessionNotFoundError("The original Parent Session is no longer available.")
        settings = AgentOverrides(
            model=row["model"],
            thinking_effort=row["thinking_effort"],
        )
        source = RunContinuationSource(
            agent_id=row["agent_id"],
            session_id=row["session_id"],
            project_id=row["project_id"] or None,
            generation_id=row["generation_id"],
            schedule_id=row["schedule_id"],
            schedule_scope=row["schedule_scope"]
            or (run["approval_scope"] if row["depth"] == 0 else None),
            notification_policy=None,
            completion_activity=None,
            run_overrides=settings if not settings.is_empty else None,
            parent_source=source,
        )
    if (
        source is None
        or source.generation_id != generation_id
        or source.schedule_id != run["schedule_id"]
    ):
        raise ChatSessionError("The original Run source cannot be verified.")
    return source
