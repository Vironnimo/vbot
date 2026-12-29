"""Rank eligible Passage vectors and recover invalid cosine distances."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.recall._embedding_space import (
    _VECTOR_TABLE,
    PassageIndexError,
    VectorHeader,
    _datetime_micros,
    _read_header,
    _scope_key,
)
from core.recall._passage_catalog import (
    VIEWED_BY_SESSIONS,
    Candidates,
    StoredPassage,
    candidate_refs,
    passage_columns,
    refs_parameter,
    reported_sessions,
    stored_passage,
    time_bounds,
)


class _UnrankableVectorsError(PassageIndexError):
    """A legacy stored vector has no cosine distance to a valid query."""

    def __init__(self, generation: str, refs: list[int], query: bytes) -> None:
        super().__init__("stored embeddings returned an undefined cosine distance")
        self.generation = generation
        self.refs = refs
        self.query = query

    def requeue(self, connection: sqlite3.Connection) -> None:
        # An intervening search may have repaired a row or changed the pin.
        current = _read_header(connection)
        if current is None or current.generation != self.generation:
            return
        for ref in self.refs:
            row = connection.execute(
                f"SELECT vec_distance_cosine(embedding, ?) FROM {_VECTOR_TABLE} WHERE rowid = ?",
                (self.query, ref),
            ).fetchone()
            if row is None or (row[0] is not None and math.isfinite(row[0])):
                continue
            connection.execute(f"DELETE FROM {_VECTOR_TABLE} WHERE rowid = ?", (ref,))
            connection.execute("INSERT INTO pending_vectors (passage_ref) VALUES (?)", (ref,))


@dataclass(frozen=True)
class KnnMatches:
    """The nearest Passages of one KNN query, nearest first.

    ``truncated`` is true when the query asked for more than :data:`KNN_MAX_K`
    rows and the capped query returned a full set: more Passages exist than
    the index can rank.
    """

    matches: tuple[tuple[StoredPassage, str, float], ...]
    truncated: bool = False
    generation: str = ""
    pending: int = 0
    missing_snapshot: str = ""


def nearest_passages(
    connection: sqlite3.Connection,
    *,
    embedding: bytes,
    header: VectorHeader,
    limit: int,
    max_k: int,
    candidates: Candidates,
    since: datetime | None,
    until: datetime | None,
    excluded_times: tuple[tuple[datetime, datetime], ...],
) -> KnnMatches:
    pinned = _read_header(connection)
    if pinned is None or pinned != header:
        raise PassageIndexError(
            "the pinned embedding space is missing or differs from the requested one"
        )
    refs = candidate_refs(connection, candidates)
    missing = candidates.missing_snapshot(refs)
    if not refs:
        return KnnMatches((), generation=pinned.generation, missing_snapshot=missing)
    clauses = [
        "embedding MATCH ?",
        "k = ?",
        "scope_key = ?",
    ]
    parameters: list[object] = [
        _scope_key(candidates.project, candidates.agent_id),
        refs_parameter(refs),
    ]
    selection = VIEWED_BY_SESSIONS
    if excluded_times:
        # vec0 needs a single KNN query. Exclude whole Passages through the
        # candidate rowids, not by filtering after the top-K cut.
        bounds, values = time_bounds("p", None, None, excluded_times)
        selection = (
            f"SELECT p.passage_ref FROM passages AS p WHERE p.passage_ref IN ({selection})"
            f" AND {' AND '.join(bounds)}"
        )
        parameters.extend(values)
    clauses.append(f"rowid IN ({selection})")
    if since is not None:
        clauses.append("end_timestamp >= ?")
        parameters.append(_datetime_micros(since))
    if until is not None:
        clauses.append("start_timestamp <= ?")
        parameters.append(_datetime_micros(until))
    sql = f"""
        WITH knn AS (
          SELECT rowid, distance FROM {_VECTOR_TABLE}
          WHERE {" AND ".join(clauses)}
        )
        SELECT {passage_columns("p")}, knn.distance
        FROM knn JOIN passages AS p ON p.passage_ref = knn.rowid
        ORDER BY knn.distance, p.passage_id, p.passage_ref
    """
    k = min(limit + 1, max_k)
    try:
        while True:
            rows = connection.execute(sql, (embedding, k, *parameters)).fetchall()
            invalid = [
                int(row["passage_ref"])
                for row in rows
                if row["distance"] is None or not math.isfinite(row["distance"])
            ]
            if invalid:
                raise _UnrankableVectorsError(pinned.generation, invalid, embedding)
            # vec0 can cut an equal-distance group before our tie-break.
            # Expand only if this page ends inside such a group.
            if k == max_k or len(rows) < k or rows[limit - 1]["distance"] != rows[-1]["distance"]:
                break
            k = min(k * 2, max_k)
    except sqlite3.OperationalError as error:
        if _is_knn_parameter_error(error):
            raise PassageIndexError(f"invalid KNN query: {error}") from None
        raise
    rows = rows[:limit]
    reported = reported_sessions(connection, [int(row["passage_ref"]) for row in rows], refs)
    return KnnMatches(
        tuple(
            (stored_passage(row), reported[int(row["passage_ref"])], float(row["distance"]))
            for row in rows
        ),
        truncated=limit > max_k and len(rows) >= max_k,
        generation=pinned.generation,
        pending=_count_pending(connection, refs, since, until, excluded_times),
        missing_snapshot=missing,
    )


def _count_pending(
    connection: sqlite3.Connection,
    refs: Mapping[int, Any],
    since: datetime | None,
    until: datetime | None,
    excluded_times: tuple[tuple[datetime, datetime], ...] = (),
) -> int:
    if not refs:
        return 0
    conditions = [
        f"q.passage_ref IN ({VIEWED_BY_SESSIONS})",
        "p.text_hash NOT IN (SELECT text_hash FROM skipped_texts)",
    ]
    bounds, bound_parameters = time_bounds("p", since, until, excluded_times)
    conditions.extend(bounds)
    row = connection.execute(
        # In a fully indexed store no candidate view needs to be enumerated.
        "SELECT CASE WHEN EXISTS(SELECT 1 FROM pending_vectors) THEN ("
        "SELECT COUNT(*) FROM pending_vectors AS q "
        "JOIN passages AS p ON p.passage_ref = q.passage_ref "
        f"WHERE {' AND '.join(conditions)}) ELSE 0 END",
        (refs_parameter(refs), *bound_parameters),
    ).fetchone()
    return int(row[0])


def _is_knn_parameter_error(error: sqlite3.OperationalError) -> bool:
    """sqlite-vec rejected the KNN query's ``k``, not the database."""
    return "k value in knn quer" in str(error).lower()
