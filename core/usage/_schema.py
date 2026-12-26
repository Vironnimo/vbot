"""Canonical request accounting schema; Generation 1 evolves additively."""

import sqlite3
from pathlib import Path

from core.database import (
    APPLICATION_IDS,
    CANONICAL,
    TRAILING_CAPTURE,
    DatabaseSpec,
    Migration,
    SnapshotFacts,
)

from . import _execution_totals
from ._repair import OUTLIER_INDEX_SQL

DATABASE_NAME = "model_usage"
HISTORY_IMPORT = "session-history-v5"
_COLUMNS = (
    "id,revision,timestamp,model,kind,status,usage_json,agent_id,project_id,"
    "session_id,run_id,connection_id,session_title,owner_name,group_id,session_generation_id,"
    "duration_ms,failure_class,http_status,chat_origin,session_owner_name"
)
_PLACEHOLDERS = ",".join("?" for _ in _COLUMNS.split(","))
_INSERT_USAGE = f"INSERT INTO usage_calls ({_COLUMNS}) VALUES ({_PLACEHOLDERS})"

SCHEMA_SQL = """
CREATE TABLE usage_revision (
    singleton INTEGER PRIMARY KEY,
    revision INTEGER NOT NULL
) STRICT;

CREATE TABLE usage_calls (
    id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    model TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    usage_json TEXT NOT NULL,
    agent_id TEXT,
    project_id TEXT,
    session_id TEXT,
    run_id TEXT,
    connection_id TEXT,
    session_title TEXT,
    owner_name TEXT,
    group_id TEXT,
    session_generation_id TEXT,
    duration_ms INTEGER,
    failure_class TEXT,
    http_status INTEGER,
    input_calibrated INTEGER NOT NULL DEFAULT 0,
    chat_origin TEXT,
    session_owner_name TEXT,
    cache_probed INTEGER NOT NULL DEFAULT 0
) STRICT;

-- duration_ms: dispatch to settlement, measured by the recorder; NULL when
-- unknown, such as a call interrupted by a restart or recorded before
-- 2026-10-20. failure_class (core.utils.errors.FailureClass) and http_status:
-- why a failed call failed; NULL for every other outcome or when unknown.

-- Statistics reconciles changed calls, including updates to cumulative Usage.
CREATE UNIQUE INDEX usage_calls_by_revision ON usage_calls (revision);
CREATE INDEX usage_calls_started ON usage_calls (id) WHERE status = 'started';
CREATE INDEX usage_calls_by_owner_group ON usage_calls (owner_name, group_id, run_id);
CREATE INDEX usage_calls_without_chat_origin ON usage_calls (revision)
    WHERE kind = 'chat' AND chat_origin IS NULL AND session_generation_id IS NOT NULL;
CREATE INDEX usage_calls_missing_attribution ON usage_calls (revision)
    WHERE session_generation_id IS NOT NULL AND ((kind = 'chat' AND chat_origin IS NULL)
        OR (owner_name IS NOT NULL AND session_owner_name IS NULL));

-- Resumable, named Session-history import: insertion and cursor move are atomic.
-- source_restore_id is the source database's latest restore when the cursor
-- moved (NULL: none); another one means the cursor no longer applies.
CREATE TABLE usage_imports (
    name TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    cursor INTEGER NOT NULL,
    source_restore_id TEXT
) STRICT;

-- Input estimate calibration (_calibration.py): per provider/model, decayed
-- sums of Provider-measured and locally estimated Chat request input.
-- estimator_version: the local estimator the sums were learned against
-- (core.utils.tokens.ESTIMATOR_VERSION); NULL means before versioning.
CREATE TABLE input_estimate_calibration (
    model TEXT PRIMARY KEY,
    measured_tokens REAL NOT NULL,
    estimated_tokens REAL NOT NULL,
    samples INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    estimator_version INTEGER
) STRICT;

-- learned prompt-cache retention: per Provider, decayed hit and probe sums per
-- pause bucket (core/usage/_cache_retention.py).
CREATE TABLE prompt_cache_retention (
    provider TEXT PRIMARY KEY,
    buckets_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;
"""
SCHEMA_SQL += OUTLIER_INDEX_SQL + _execution_totals.SCHEMA_SQL


def _resume_history_without_provider_estimates(connection: sqlite3.Connection) -> None:
    """Only ledgers carrying estimated Provider charges need to revisit earlier history."""
    connection.execute(
        "INSERT OR IGNORE INTO usage_imports (name, source_id, cursor, source_restore_id) "
        "SELECT ?, source_id, cursor, source_restore_id FROM usage_imports "
        "WHERE name = 'session-history-v2' AND NOT EXISTS (SELECT 1 FROM usage_calls "
        "WHERE json_extract(usage_json, '$.cost.source') = 'provider' "
        "AND json_extract(usage_json, '$.cost.estimated') = 1)",
        ("session-history-v3",),
    )


def _resume_history_without_speed_evidence(connection: sqlite3.Connection) -> None:
    """Revisit retained evidence for effective throughput or a recorded Provider window."""
    connection.execute(
        "INSERT OR IGNORE INTO usage_imports (name, source_id, cursor, source_restore_id) "
        "SELECT ?, source_id, cursor, source_restore_id FROM usage_imports "
        "WHERE name = 'session-history-v3' AND NOT EXISTS (SELECT 1 FROM usage_calls "
        "WHERE kind='chat' AND status='completed' AND ((duration_ms>0 "
        "AND json_extract(usage_json, '$.output_tokens')>0) "
        "OR json_extract(usage_json, '$.speed.basis')='provider'))",
        ("session-history-v4",),
    )


def _resume_history_without_missing_run_owners(connection: sqlite3.Connection) -> None:
    """Only replay if retained Run ownership could fill missing group accounting."""
    connection.execute(
        "INSERT OR IGNORE INTO usage_imports (name, source_id, cursor, source_restore_id) "
        "SELECT ?, source_id, cursor, source_restore_id FROM usage_imports "
        "WHERE name = 'session-history-v4' AND NOT EXISTS (SELECT 1 FROM usage_calls "
        "WHERE owner_name IS NULL AND group_id IS NULL AND run_id IS NOT NULL "
        "AND (kind='compaction' "
        "OR (kind='chat' AND (chat_origin IS NULL OR chat_origin='extension'))))",
        (HISTORY_IMPORT,),
    )


def usage_database_spec(path: Path) -> DatabaseSpec:
    return DatabaseSpec(
        name=DATABASE_NAME,
        path=path,
        profile=CANONICAL,
        application_id=APPLICATION_IDS[DATABASE_NAME],
        format_generation=1,
        schema_sql=SCHEMA_SQL,
        after_open=_execution_totals.repair_retained_usage,
        migrations=(
            Migration("owned_execution_totals", apply=_execution_totals.backfill),
            Migration("history_provider_charges", apply=_resume_history_without_provider_estimates),
            Migration("history_effective_output", apply=_resume_history_without_speed_evidence),
            Migration("history_run_owners", apply=_resume_history_without_missing_run_owners),
        ),
        snapshot_facts=SnapshotFacts(
            {
                "call_count": "SELECT COUNT(*) FROM usage_calls",
                "revision": "SELECT COALESCE(MAX(revision), 0) FROM usage_revision",
            }
        ),
        # Recording goes on while a data snapshot is taken. A copy newer than the
        # Session copy stays correct: calls are keyed by id, and a new Session
        # handle replays the whole Session history (``import_session_history``).
        snapshot_capture=TRAILING_CAPTURE,
    )
