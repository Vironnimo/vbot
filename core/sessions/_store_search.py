"""Exact, bounded Message search within one supplied read transaction.

Search reads current entries only: an entry is eligible while the current view
of some eligible Session contains it. A hit is reported for the Session that
owns the entry when that Session is eligible and still shows it; otherwise for
the newest eligible Session that inherits it. Each entry is one candidate, so a
fork never duplicates its origin's hits.
"""

from __future__ import annotations

import builtins
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from typing import Any

from core.sessions import _store_fts, _store_lineage, _store_values
from core.sessions._search_request import SessionSearchRequest
from core.sessions._types import SessionSearchHit, SessionSearchOrder, SessionSearchResult
from core.sessions.schema import FTS_TABLE, FTS_TRIGRAM_ROLES, FTS_TRIGRAM_TABLE

# ruff: noqa: E501


# Candidates are checked in batches whose text is read by key; the first batch
# is sized to the request so a typical page reads only the rows it returns.
_MIN_FIRST_BATCH = 16
_CHECK_BATCH = 256

_Batch = builtins.list[tuple[int, float]]

# The entries current in an eligible Session's view: its own non-superseded
# entries, and the ancestor entries its lineage segments admit.
_OWN_CURRENT = (
    "SELECT e.entry_key, e.created_at FROM entries AS e "
    "WHERE e.session_key IN (SELECT session_key FROM eligible) "
    f"AND {_store_lineage.own_current('e')}"
)
_INHERITED_CURRENT = (
    "SELECT e.entry_key, e.created_at FROM session_lineage AS l "
    f"JOIN entries AS e ON {_store_lineage.segment_admits('e', 'l')} "
    "WHERE l.session_key IN (SELECT session_key FROM eligible)"
)
# The same membership for one entry ``e``: its eligible owner still shows it,
# or a lineage segment of an eligible Session admits it. FTS hits are checked
# this way, each by its key, instead of enumerating every current entry. Only
# entries of the few Sessions that eligible ones inherit from
# (``eligible_ancestors``) reach the lineage check; its ``+`` keeps that probe
# on the owner's segments (``session_lineage_by_ancestor``) instead of one
# index seek per eligible Session.
_ELIGIBLE_ANCESTORS = (
    "eligible_ancestors (session_key) AS MATERIALIZED (SELECT DISTINCT l.ancestor_key "
    "FROM session_lineage AS l WHERE l.session_key IN (SELECT session_key FROM eligible))"
)
_IS_CURRENT = (
    f"((e.session_key IN (SELECT session_key FROM eligible) AND {_store_lineage.own_current('e')}) "
    "OR (e.session_key IN (SELECT session_key FROM eligible_ancestors) AND EXISTS ("
    f"SELECT 1 FROM session_lineage AS l WHERE {_store_lineage.segment_admits('e', 'l')} "
    "AND +l.session_key IN (SELECT session_key FROM eligible))))"
)
# The Session a hit is reported for (see the module docstring).
_REPORTED_SESSION = (
    "COALESCE("
    f"CASE WHEN {_store_lineage.own_current('e')} "
    "AND e.session_key IN (SELECT session_key FROM eligible) THEN e.session_key END, "
    "(SELECT l.session_key FROM session_lineage AS l "
    f"WHERE {_store_lineage.segment_admits('e', 'l')} "
    "AND l.session_key IN (SELECT session_key FROM eligible) "
    "ORDER BY l.session_key DESC LIMIT 1))"
)


@dataclass(frozen=True)
class _Filter:
    """The eligible Sessions (a ``WITH eligible`` clause) and the entry filter."""

    eligible_sql: str
    eligible_params: tuple[Any, ...]
    entry_sql: str
    entry_params: tuple[Any, ...]

    def current_entries(self) -> tuple[str, list[Any]]:
        """``SELECT entry_key, created_at`` of every eligible current entry, deduplicated."""
        where = f" AND {self.entry_sql}" if self.entry_sql else ""
        return (
            f"{_OWN_CURRENT}{where} UNION {_INHERITED_CURRENT}{where}",
            [*self.entry_params, *self.entry_params],
        )

    def hit_check(self) -> tuple[str, str, list[Any]]:
        """Whether the entry ``e`` is one of :meth:`current_entries`.

        Returns the ``WITH`` clause its statement starts with (bound by
        ``eligible_params``), the predicate on ``e`` and the predicate's
        parameters.
        """
        where = f"{self.entry_sql} AND " if self.entry_sql else ""
        return (
            f"{self.eligible_sql}, {_ELIGIBLE_ANCESTORS}",
            f"{where}{_IS_CURRENT}",
            [*self.entry_params],
        )


def search(
    connection: sqlite3.Connection,
    request: SessionSearchRequest,
    *,
    use_fts: bool = True,
    fallback_reason: str | None = None,
) -> SessionSearchResult:
    """Return up to ``limit`` exactly matching current Messages in ``order``.

    FTS or a scan only enumerates candidates in order; each candidate's
    conversation text is checked against the literal query before it counts,
    so the result is full whenever enough matches exist. At most
    ``_SEARCH_CANDIDATE_LIMIT`` candidates are checked; a result cut short by
    that budget is marked incomplete. Scans order by Message time, newest first
    for relevance. ``fallback_reason`` labels a scan the caller forced with
    ``use_fts=False``. All SQL runs in the caller's read transaction.
    """
    empty = SessionSearchResult((), True, "fts" if use_fts else "scan", fallback_reason)
    if request.empty:
        return empty
    search_filter = _search_filter(request)
    literal = request.literal_query
    conversation = request.roles is not None and set(request.roles).issubset(FTS_TRIGRAM_ROLES)
    check = _Check(
        connection,
        search_filter,
        matches=partial(
            literal.matches,
            whole_short_terms=request.use_fts and conversation and not request.timeline_only,
        ),
        limit=request.limit,
        timeline_only=request.timeline_only,
        page_timeline=request.page_timeline,
    )

    if use_fts:
        if _store_fts._fts_health_from_connection(connection, verify_coverage=False).available:
            tool_inclusive = request.tool_inclusive
            # SQLite builds without the trigram tokenizer have no trigram index.
            has_trigram = conversation and _store_fts._fts_table_exists(
                connection, FTS_TRIGRAM_TABLE
            )
            query = request.timeline_index_query if request.timeline_only else literal
            parts = query.index_expressions(FTS_TABLE, FTS_TRIGRAM_TABLE if has_trigram else None)
            if request.timeline_only and (not has_trigram or not parts):
                hits, complete = check.run(
                    _scan_candidates(connection, search_filter, request.order)
                )
                return SessionSearchResult(
                    tuple(hits),
                    complete,
                    "scan",
                    "timeline_substring",
                    next_candidate=check.next_candidate,
                )
            if (
                conversation
                and not has_trigram
                and any(len(term) >= 3 for term in literal.compact.casefold().split())
            ):
                hits, complete = check.run(
                    _scan_candidates(connection, search_filter, request.order)
                )
                return SessionSearchResult(
                    tuple(hits),
                    complete,
                    "scan",
                    "fts_unavailable",
                    next_candidate=check.next_candidate,
                )
            hits, complete = check.run(
                _fts_candidates(connection, parts, search_filter, request.order, request.match_mode)
            )
            # The trigram index omits Tool rows, so a Tool-inclusive search uses
            # whole-token FTS; when that finds nothing, substrings are scanned.
            if hits or not tool_inclusive:
                revision = (
                    ".".join(
                        _store_fts.rank_revision(connection, table) or "" for table, _ in parts
                    )
                    if request.order == "relevance"
                    else None
                )
                return SessionSearchResult(
                    tuple(hits),
                    complete,
                    "fts",
                    rank_revision=revision,
                    next_candidate=check.next_candidate,
                )
            fallback_reason = "tool_inclusive"
        else:
            fallback_reason = "fts_unavailable"
    hits, complete = check.run(_scan_candidates(connection, search_filter, request.order))
    return SessionSearchResult(
        tuple(hits), complete, "scan", fallback_reason, next_candidate=check.next_candidate
    )


def _search_filter(request: SessionSearchRequest) -> _Filter:
    """Return the eligible live Sessions and the entry filter of one search."""
    fork_point = "" if request.include_inherited else ", s.fork_point_seq"
    eligible = (
        f"eligible AS MATERIALIZED (SELECT s.session_key{fork_point} FROM sessions AS s "
        "WHERE s.state = 'live' AND s.project_id = ?"
    )
    if not request.timeline_only:
        eligible += " AND " + _store_values._recall_visibility_sql(
            include_subagents=request.include_subagents
        )
    eligible_params: list[Any] = [request.project_id if request.project_id is not None else ""]
    if request.agent_id is not None:
        eligible += " AND s.agent_id = ?"
        eligible_params.append(request.agent_id)
    if request.session_id is not None:
        eligible += " AND s.session_id = ?"
        eligible_params.append(request.session_id)
    if request.excluded_session_ids:
        eligible += " AND s.session_id NOT IN (SELECT value FROM json_each(?))"
        eligible_params.append(_store_values._json_list(request.excluded_session_ids))
    eligible += ")"
    clauses: list[str] = ["e.searchable = 1"]
    entry_params: list[Any] = []
    if request.timeline_only:
        clauses.append("e.role IN ('user', 'assistant')")
    if not request.include_inherited:
        # A fork can store materialized copies of its inherited prefix itself.
        clauses.append(
            "e.seq >= (SELECT COALESCE(s.fork_point_seq, 0) FROM eligible AS s "
            "WHERE s.session_key = e.session_key)"
        )
    if request.roles is not None:
        clauses.append("e.role IN (SELECT value FROM json_each(?))")
        entry_params.append(json.dumps(list(request.roles)))
    # Stored times are canonical, so text order is time order and exact.
    if request.since is not None:
        clauses.append("e.created_at >= ?")
        entry_params.append(request.since_timestamp())
    if request.until is not None:
        clauses.append("e.created_at <= ?")
        entry_params.append(request.until_timestamp())
    if request.before_candidate is not None:
        clauses.append("(e.created_at, e.entry_key) < (?, ?)")
        entry_params.extend(request.before_candidate)
    if request.end_sequence is not None:
        clauses.append("e.seq < ?")
        entry_params.append(request.end_sequence)
    return _Filter(eligible, tuple(eligible_params), " AND ".join(clauses), tuple(entry_params))


def _fts_candidates(
    connection: sqlite3.Connection,
    parts: tuple[tuple[str, str], ...],
    search_filter: _Filter,
    order: SessionSearchOrder,
    match_mode: str,
) -> sqlite3.Cursor:
    """Enumerate eligible FTS hits by rank, or by Message time.

    One full ``MATCH`` scan ranks every hit, so bm25 statistics stay those of
    the whole index; rank order breaks ties by recency and then by key
    before applying the candidate limit. Only the hits are checked for being current in
    an eligible Session, each by its key, so the cost follows the hits and not
    the size of the store.
    """
    budget = _store_values._SEARCH_CANDIDATE_LIMIT + 1
    with_sql, current_sql, current_params = search_filter.hit_check()
    if len(parts) > 1 or order == "relevance":
        selects = []
        params: list[Any] = list(search_filter.eligible_params)
        for table, expression in parts:
            score = f"bm25({table})" if order == "relevance" else "0.0"
            selects.append(
                f"SELECT e.entry_key, {score}, e.created_at FROM {table} "
                f"JOIN entries AS e ON e.entry_key = {table}.rowid "
                f"WHERE {table} MATCH ? AND {current_sql}"
            )
            params.extend(("{content search_text} : (" + expression + ")", *current_params))
        # One row per MATCH arm. Combine only mixed token/substring searches
        # and intersect for all_terms before the candidate budget is applied.
        group = ""
        ranking = "score"
        if len(parts) > 1:
            ranking = "SUM(score)"
            group = " GROUP BY k" + (" HAVING count(*) = 2" if match_mode != "any_term" else "")
        by = {
            "relevance": "rank, created_at DESC, k",
            "newest": "created_at DESC, k DESC",
            "oldest": "created_at, k",
        }[order]
        return connection.execute(
            f"WITH {with_sql}, ranked(k, score, created_at) AS MATERIALIZED "
            f"({' UNION ALL '.join(selects)}) SELECT k, {ranking} AS rank FROM ranked{group} "
            f"ORDER BY {by} LIMIT ?",
            (*params, budget),
        )
    ((fts_table, expression),) = parts
    expression = "{content search_text} : (" + expression + ")"
    direction = "ASC" if order == "oldest" else "DESC"
    return connection.execute(
        f"WITH {with_sql} "
        "SELECT e.entry_key, 0.0 FROM entries AS e "
        f"WHERE e.entry_key IN (SELECT rowid FROM {fts_table} WHERE {fts_table} MATCH ?) "
        f"AND {current_sql} "
        f"ORDER BY e.created_at {direction}, e.entry_key {direction} LIMIT ?",
        (*search_filter.eligible_params, expression, *current_params, budget),
    )


def _scan_candidates(
    connection: sqlite3.Connection, search_filter: _Filter, order: SessionSearchOrder
) -> sqlite3.Cursor:
    """Enumerate eligible entries by Message time; relevance scans newest first."""
    direction = "ASC" if order == "oldest" else "DESC"
    current_sql, current_params = search_filter.current_entries()
    return connection.execute(
        f"WITH {search_filter.eligible_sql} "
        f"SELECT c.entry_key, 0.0 FROM ({current_sql}) AS c "
        f"ORDER BY c.created_at {direction}, c.entry_key {direction} LIMIT ?",
        (
            *search_filter.eligible_params,
            *current_params,
            _store_values._SEARCH_CANDIDATE_LIMIT + 1,
        ),
    )


class _Check:
    """Check ordered candidates against the literal query within the budget."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        search_filter: _Filter,
        *,
        matches: Callable[[str], bool],
        limit: int,
        timeline_only: bool,
        page_timeline: bool,
    ) -> None:
        from core.sessions.search_content import (
            RECALL_TOOL_RESULT_NAMES,
            SESSION_RECALL_CONVERSATION_ROLES,
        )

        self._connection = connection
        self._filter = search_filter
        self._matches = matches
        self._limit = limit
        self._timeline_only = timeline_only
        self._page_timeline = page_timeline
        self.next_candidate: tuple[str, int] | None = None
        self._roles = frozenset(SESSION_RECALL_CONVERSATION_ROLES)
        self._artifact_tools = RECALL_TOOL_RESULT_NAMES

    def run(self, cursor: sqlite3.Cursor) -> tuple[builtins.list[SessionSearchHit], bool]:
        """Return the first ``limit`` matches and whether the budget covered them."""
        budget = _store_values._SEARCH_CANDIDATE_LIMIT
        hits: builtins.list[SessionSearchHit] = []
        last_scanned: tuple[str, int] | None = None
        with closing(cursor):
            for batch in _batches(cursor, first=self._limit):
                rows = self._rows(key for key, _ in batch)
                for key, rank in batch:
                    if budget == 0 or len(hits) == self._limit:
                        self.next_candidate = last_scanned
                        return hits, False
                    budget -= 1
                    row = rows.get(key)
                    if row is None:
                        continue
                    if self._page_timeline:
                        last_scanned = (str(row["created_at"]), key)
                    text = self._text(row)
                    if not text or not self._matches(text):
                        continue
                    hits.append(
                        SessionSearchHit(
                            address=_store_values._address(row),
                            message_id=str(row["entry_id"]),
                            role=str(row["role"]),
                            timestamp=str(row["created_at"]),
                            text=text,
                            rank=rank,
                            message_index=int(row["seq"]),
                            run_id=row["run_id"],
                        )
                    )
                    if len(hits) == self._limit and not self._page_timeline:
                        return hits, True
        return hits, True

    def _rows(self, keys: Iterable[int]) -> dict[int, sqlite3.Row]:
        """Read each candidate's text and the Session its hit is reported for."""
        external_fields = (
            "json_extract(t.external_history_json, '$.kind') AS external_kind, "
            "json_extract(t.external_history_json, '$.role') AS external_role, "
            if self._timeline_only
            else ""
        )
        return {
            int(row["entry_key"]): row
            for row in self._connection.execute(
                f"WITH {self._filter.eligible_sql}, "
                f"candidates (entry_key, reported_key) AS (SELECT e.entry_key, {_REPORTED_SESSION} "
                "FROM entries AS e WHERE e.entry_key IN (SELECT value FROM json_each(?))) "
                "SELECT e.entry_key, e.entry_id, e.seq, e.role, e.created_at, r.run_id, "
                "COALESCE(t.content, t.search_text) AS text, c.name AS tool_name, "
                f"{external_fields}s.project_id, s.agent_id, s.session_id "
                "FROM candidates AS k JOIN entries AS e ON e.entry_key = k.entry_key "
                "JOIN sessions AS s ON s.session_key = k.reported_key "
                "LEFT JOIN runs AS r ON r.run_key = e.run_key "
                "LEFT JOIN entry_text AS t ON t.entry_key = e.entry_key "
                "LEFT JOIN tool_calls AS c ON c.result_entry_key = e.entry_key",
                (*self._filter.eligible_params, _store_values._key_list(list(keys))),
            )
        }

    def _text(self, row: sqlite3.Row) -> str:
        """Return an entry's conversation text, or ``""`` when search ignores it.

        Search reads only conversation roles, never notes or Skill contexts,
        and never the persisted results of earlier Recall searches.
        """
        role = row["role"]
        if self._timeline_only:
            from core.runs import is_silent_answer

            if row["external_kind"] is not None:
                if row["external_kind"] != "message" or row["external_role"] not in (
                    "user",
                    "assistant",
                ):
                    return ""
            elif role == "assistant" and is_silent_answer(row["text"]):
                return ""
        if role not in self._roles or (role == "tool" and row["tool_name"] in self._artifact_tools):
            return ""
        return str(row["text"] or "")


def _batches(rows: Iterable[Any], *, first: int) -> Iterator[_Batch]:
    """Group ordered ``(key, rank)`` rows for keyed text reads."""
    size = min(max(first, _MIN_FIRST_BATCH), _CHECK_BATCH)
    batch: _Batch = []
    for key, rank in rows:
        if len(batch) >= size:
            yield batch
            batch, size = [], _CHECK_BATCH
        batch.append((int(key), float(rank)))
    if batch:
        yield batch
