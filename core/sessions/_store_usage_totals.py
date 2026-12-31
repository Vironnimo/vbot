"""Incremental Usage totals and output measurements in the Session database."""

from __future__ import annotations

import sqlite3

from core.usage import MAX_REQUEST_TOKENS

COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
COLUMNS = ", ".join(COUNTERS)


def _count(source: str, key: str) -> str:
    # Keep the common case column-only. An exceptional total needs the same proof
    # as in-memory Usage: an array of bounded physical counts with that exact sum.
    path = f"'$.request_token_parts.{key}'"
    valid = f"part.type = 'integer' AND part.atom BETWEEN 0 AND {MAX_REQUEST_TOKENS}"
    return f"""CASE
        WHEN {source}.{key} BETWEEN 0 AND {MAX_REQUEST_TOKENS} THEN {source}.{key}
        WHEN {source}.{key} > {MAX_REQUEST_TOKENS}
            AND json_type({source}.usage_extra_json, {path}) = 'array'
            AND {source}.{key} = (SELECT SUM(CASE WHEN {valid} THEN part.atom END)
                FROM json_each({source}.usage_extra_json, {path}) AS part
                HAVING COUNT(*) = COUNT(CASE WHEN {valid} THEN 1 END))
            THEN {source}.{key}
        ELSE 0 END"""


SUMS = ", ".join(f"COALESCE(SUM({_count('a', key)}), 0) AS {key}" for key in COUNTERS)
_FIELDS = ", ".join(f"{key} INTEGER NOT NULL" for key in COUNTERS)
_STEP = ", ".join(_count("NEW", key) for key in COUNTERS)
_ADD = ", ".join(f"{key} = {key} + excluded.{key}" for key in COUNTERS)


def _index_samples(*, step: bool) -> str:
    # Keep only the positions that can supply a measurement. The Chat reader
    # still validates the value and projects the full original record.
    return f"""
        INSERT INTO assistant_output_samples (session_key, seq, has_speed, has_latency)
        SELECT session_key, seq, has_speed, has_latency FROM (
            SELECT e.session_key, e.seq,
                json_extract(a.usage_extra_json, '$.speed.basis') = 'streaming'
                    AND json_extract(a.usage_extra_json, '$.speed.output_tokens_per_second') > 0
                    AS has_speed,
                json_extract(a.usage_extra_json, '$.speed.first_token_ms') >= 0 AS has_latency
            FROM assistant_entries AS a JOIN entries AS e ON e.entry_key = a.entry_key
            WHERE e.programmatic = 0 AND a.usage_extra_json IS NOT NULL
                {"AND a.entry_key = NEW.entry_key" if step else ""}
        ) WHERE has_speed OR has_latency
        ON CONFLICT(session_key, seq) DO NOTHING"""


# Assistant Usage is append-only. A history edit leaves own spend untouched.
# A Run with superseded steps may have several different visible prefixes in
# its forks. NULL last_seq makes every projection of it use the lineage read.
USAGE_TOTALS_SCHEMA = f"""
CREATE TABLE session_usage_totals (
  session_key INTEGER PRIMARY KEY REFERENCES sessions (session_key) ON DELETE CASCADE,
  {_FIELDS}
) STRICT;

CREATE TABLE run_usage_totals (
  run_key INTEGER PRIMARY KEY REFERENCES runs (run_key) ON DELETE CASCADE,
  first_seq INTEGER NOT NULL,
  last_seq INTEGER,
  {_FIELDS}
) STRICT;

CREATE TABLE assistant_output_samples (
  session_key INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  has_speed INTEGER,
  has_latency INTEGER,
  PRIMARY KEY (session_key, seq),
  FOREIGN KEY (session_key, seq) REFERENCES entries (session_key, seq) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE INDEX assistant_by_speed ON assistant_output_samples (session_key, seq) WHERE has_speed;
CREATE INDEX assistant_by_latency ON assistant_output_samples (session_key, seq) WHERE has_latency;

CREATE TRIGGER usage_step_added AFTER INSERT ON assistant_entries
WHEN NEW.usage_present = 1
BEGIN
  INSERT INTO session_usage_totals (session_key, {COLUMNS})
    SELECT e.session_key, {_STEP}
    FROM entries AS e JOIN sessions AS s ON s.session_key = e.session_key
    WHERE e.entry_key = NEW.entry_key AND e.seq >= COALESCE(s.fork_point_seq, 0)
    ON CONFLICT(session_key) DO UPDATE SET {_ADD};
  INSERT INTO run_usage_totals (run_key, first_seq, last_seq, {COLUMNS})
    SELECT e.run_key, e.seq, e.seq, {_STEP}
    FROM entries AS e WHERE e.entry_key = NEW.entry_key AND e.run_key IS NOT NULL
    ON CONFLICT(run_key) DO UPDATE SET first_seq = MIN(first_seq, excluded.first_seq),
        last_seq = MAX(last_seq, excluded.last_seq), {_ADD};
  {_index_samples(step=True)};
END;

CREATE TRIGGER usage_step_superseded AFTER UPDATE OF superseded_at_seq ON entries
WHEN NEW.role = 'assistant' AND NEW.run_key IS NOT NULL AND NEW.superseded_at_seq IS NOT NULL
BEGIN
  UPDATE run_usage_totals SET last_seq = NULL WHERE run_key = NEW.run_key AND last_seq IS NOT NULL;
END;
"""


def backfill(connection: sqlite3.Connection) -> None:
    """Adopt existing measurements, including archived generations."""
    connection.execute(f"""
        INSERT OR IGNORE INTO session_usage_totals (session_key, {COLUMNS})
        SELECT e.session_key, {SUMS}
        FROM entries AS e JOIN assistant_entries AS a ON a.entry_key = e.entry_key
        JOIN sessions AS s ON s.session_key = e.session_key
        WHERE a.usage_present = 1 AND e.seq >= COALESCE(s.fork_point_seq, 0)
        GROUP BY e.session_key
    """)
    connection.execute(f"""
        INSERT OR IGNORE INTO run_usage_totals (run_key, first_seq, last_seq, {COLUMNS})
        SELECT e.run_key, MIN(e.seq), CASE WHEN COUNT(e.superseded_at_seq) = 0 THEN MAX(e.seq) END,
               {SUMS}
        FROM entries AS e JOIN assistant_entries AS a ON a.entry_key = e.entry_key
        WHERE a.usage_present = 1 AND e.run_key IS NOT NULL
        GROUP BY e.run_key
    """)
    connection.execute(_index_samples(step=False))
