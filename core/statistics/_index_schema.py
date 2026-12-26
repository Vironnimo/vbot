"""Statistics projection schema, prepared inserts and connection settings."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from core.database import (
    APPLICATION_IDS,
    DISPOSABLE,
    DatabaseSpec,
)
from core.statistics._accounting import ACCOUNTING_SCHEMA
from core.statistics._projection import (
    CALL_COLUMNS,
    CALL_TABLE_DEFINITION,
)
from core.statistics._rollups import ROLLUP_SCHEMA

if TYPE_CHECKING:
    pass


# The kernel discards and rebuilds an index built for another projection
# version. Bump it when the fact or aggregate tables or the meaning of their
# rows change; the kernel adds a new table empty, so a new aggregate needs a
# bump to be filled.
_PROJECTION_VERSION = 25


SESSION_FACT_TABLES = (
    "stat_records",
    "stat_calls",
    "stat_tools",
    "stat_errors",
    "stat_checkpoints",
    "stat_runs",
    "stat_skills",
)

_SCHEMA = (
    f"""
CREATE TABLE stat_sessions (
    session_key INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    history_revision INTEGER NOT NULL,
    tool_revision INTEGER NOT NULL,
    next_seq INTEGER NOT NULL,
    last_message_id TEXT,
    min_instant INTEGER,
    max_instant INTEGER,
    owner_name TEXT NOT NULL,
    is_subagent INTEGER NOT NULL,
    UNIQUE (project_id, agent_id, session_id)
);
CREATE UNIQUE INDEX stat_sessions_generation ON stat_sessions(generation_id)
    WHERE generation_id <> '';
CREATE TABLE stat_session_state (
    history_id TEXT PRIMARY KEY
) WITHOUT ROWID;
CREATE TABLE stat_records (
    session_key INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    instant INTEGER NOT NULL,
    run_id TEXT,
    request_input_tokens INTEGER,
    request_cache_read_tokens INTEGER,
    request_cache_baseline_tokens INTEGER,
    PRIMARY KEY (session_key, seq)
) WITHOUT ROWID;
CREATE INDEX stat_records_instant ON stat_records(instant);
CREATE INDEX stat_records_run
    ON stat_records(session_key, run_id, seq, role, instant)
    WHERE run_id IS NOT NULL;
CREATE INDEX stat_records_cache_order ON stat_records(session_key, seq)
    WHERE role IN ('assistant', 'compaction_checkpoint', 'agent_takeover');
CREATE TABLE stat_calls {CALL_TABLE_DEFINITION};
CREATE INDEX stat_calls_retrospective
    ON stat_calls(model_key) WHERE retrospective = 1;
CREATE INDEX stat_calls_unpriced
    ON stat_calls(model_key) WHERE retrospective = 1 AND priced = 0;
CREATE TABLE stat_tools (
    session_key INTEGER NOT NULL,
    invocation_key INTEGER NOT NULL,
    instant INTEGER NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    outcome INTEGER,
    error_code TEXT,
    duration_ms INTEGER,
    run_id TEXT,
    latency_bucket INTEGER,
    PRIMARY KEY (session_key, invocation_key)
) WITHOUT ROWID;
CREATE INDEX stat_tools_instant ON stat_tools(instant);
CREATE INDEX stat_tools_rejected ON stat_tools(instant) WHERE outcome = 0;
CREATE INDEX stat_tools_run ON stat_tools(session_key, run_id);
CREATE INDEX stat_tools_hour ON stat_tools(session_key, name, instant);
CREATE INDEX stat_tools_time ON stat_tools(session_key, instant);
CREATE TABLE stat_errors (
    session_key INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    instant INTEGER NOT NULL,
    day INTEGER NOT NULL,
    kind TEXT NOT NULL,
    PRIMARY KEY (session_key, seq)
) WITHOUT ROWID;
CREATE INDEX stat_errors_instant ON stat_errors(instant);
CREATE TABLE stat_checkpoints (
    session_key INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    instant INTEGER NOT NULL,
    strategy TEXT NOT NULL,
    context_before INTEGER,
    context_after INTEGER,
    duration_ms INTEGER,
    PRIMARY KEY (session_key, seq)
) WITHOUT ROWID;
CREATE TABLE stat_runs (
    session_key INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    instant INTEGER NOT NULL,
    day INTEGER NOT NULL,
    run_id TEXT,
    status TEXT NOT NULL,
    duration_ms INTEGER,
    timing_started_at TEXT,
    timing_completed_at TEXT,
    activity_start INTEGER,
    activity_end INTEGER,
    PRIMARY KEY (session_key, seq)
) WITHOUT ROWID;
CREATE INDEX stat_runs_run ON stat_runs(session_key, run_id);
CREATE INDEX stat_runs_activity
    ON stat_runs(activity_end, activity_start)
    WHERE activity_start IS NOT NULL AND activity_end IS NOT NULL;
CREATE TABLE stat_skills (
    session_key INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    package_source TEXT,
    package_name TEXT,
    package_location TEXT,
    PRIMARY KEY (session_key, seq)
) WITHOUT ROWID;
-- The Session's own canonical Run records, replaced from Sessions on refresh.
CREATE TABLE stat_run_records (
    session_key INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    run_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    start_instant INTEGER NOT NULL,
    end_instant INTEGER,
    duration_ms INTEGER,
    completion_reason TEXT,
    iteration_count INTEGER,
    changed_files INTEGER,
    lines_added INTEGER,
    lines_removed INTEGER,
    PRIMARY KEY (session_key, run_id)
) WITHOUT ROWID;
CREATE TABLE stat_pricing (
    model_key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL
) WITHOUT ROWID;
"""
    + ACCOUNTING_SCHEMA
    + ROLLUP_SCHEMA
)
_RUN_RECORD_COLUMNS = (
    "session_key, run_id, run_kind, status, start_instant, end_instant, duration_ms, "
    "completion_reason, iteration_count, changed_files, lines_added, lines_removed"
)

_INSERT_COLUMNS = {
    "records": (
        "stat_records",
        "session_key, seq, role, timestamp, instant, run_id, request_input_tokens, "
        "request_cache_read_tokens, request_cache_baseline_tokens",
    ),
    "calls": (
        "stat_calls",
        CALL_COLUMNS,
    ),
    "errors": ("stat_errors", "session_key, seq, instant, day, kind"),
    "checkpoints": (
        "stat_checkpoints",
        "session_key, seq, instant, strategy, context_before, context_after, duration_ms",
    ),
    "runs": (
        "stat_runs",
        "session_key, seq, instant, day, run_id, status, duration_ms, timing_started_at, "
        "timing_completed_at, activity_start, activity_end",
    ),
    "skills": (
        "stat_skills",
        "session_key, seq, name, package_source, package_name, package_location",
    ),
}
_INSERT_ROWS = {
    name: (
        f"INSERT INTO {table} ({columns}) "
        f"VALUES ({', '.join('?' for _column in columns.split(','))})"
    )
    for name, (table, columns) in _INSERT_COLUMNS.items()
}


def _prepare_connection(connection: sqlite3.Connection) -> None:
    # Aggregation builds temporary tables; keep them off the disk.
    connection.execute("PRAGMA temp_store = MEMORY")


def statistics_database_spec(path: Path) -> DatabaseSpec:
    """Declare the disposable Statistics index at ``path``."""
    return DatabaseSpec(
        name="statistics",
        path=path,
        profile=DISPOSABLE,
        application_id=APPLICATION_IDS["statistics"],
        format_generation=1,
        schema_sql=_SCHEMA,
        projection_version=_PROJECTION_VERSION,
        connection_setup=_prepare_connection,
    )
