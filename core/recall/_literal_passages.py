"""Choose literal FTS arms and verify matches against full Passage text."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Any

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
from core.recall.recall import RecallSearchRequest
from core.sessions.search_content import LiteralSearchQuery

_TRIGRAM_TABLE = "passages_fts"
_TOKEN_TABLE = "passages_fts_tokens"
TRIGRAM_RANKING = "bm25_trigram"
_TOKEN_RANKING = "bm25_token"


@dataclass(frozen=True)
class LiteralQuery:
    """The indexed MATCH arms and ranking label of one literal Passage query."""

    parts: tuple[tuple[str, str], ...]
    ranking: str
    scan_nul: bool = False


def literal_query(request: RecallSearchRequest) -> LiteralQuery | None:
    """Select the word and substring index expressions required by the query."""
    literal = LiteralSearchQuery(request.query, request.match_mode)
    # FTS5 terminates MATCH expressions at a NUL, even inside a quoted term.
    # Only any_term can also match Passages without a NUL via the other terms.
    scan_nul = "\0" in request.query
    if scan_nul:
        terms = [term for term in literal.values if "\0" not in term]
        if request.match_mode != "any_term" or not terms:
            return LiteralQuery((), "substring_scan_newest", scan_nul=True)
        literal = LiteralSearchQuery(" ".join(terms), request.match_mode)
    parts = literal.index_expressions(_TOKEN_TABLE, _TRIGRAM_TABLE)
    if not parts:
        return LiteralQuery((), "substring_scan_newest") if literal.compact else None
    ranking = TRIGRAM_RANKING if parts[0][0] == _TRIGRAM_TABLE else _TOKEN_RANKING
    return LiteralQuery(parts, ranking, scan_nul=scan_nul)


def _matching_passages(
    connection: sqlite3.Connection,
    request: RecallSearchRequest,
    candidates: Candidates,
    query: LiteralQuery,
    wanted: int,
) -> list[tuple[StoredPassage, str, float]]:
    """Return up to *wanted* ranked Passages whose text matches the query literally.

    FTS supplies candidates in rank order; a token-index candidate matches
    whole tokens only (``C#`` is the token ``c``), so each candidate is checked
    before it counts and pages stay full. Each Passage carries the candidate
    Session it is reported for.
    """

    refs = candidate_refs(connection, candidates)
    if not refs:
        return []
    bounds, bound_parameters = time_bounds(
        "p", request.since, request.until, request.excluded_times
    )
    selects = []
    parameters: list[Any] = []
    scope = [f"p.passage_ref IN ({VIEWED_BY_SESSIONS})", *bounds]
    if query.scan_nul or not query.parts:
        # A scan covers alternatives that have no FTS anchor. Only restrict
        # it to NUL-bearing rows when every unindexed match requires a NUL.
        nul_filter = " AND instr(p.text, char(0)) > 0" if query.scan_nul else ""
        selects.append(
            "SELECT p.passage_ref, 0.0 AS score FROM passages AS p "
            f"WHERE {' AND '.join(scope)}{nul_filter}"
        )
        parameters.extend((refs_parameter(refs), *bound_parameters))
    for table, expression in query.parts:
        conditions = [f"{table} MATCH ?", *scope]
        selects.append(
            f"SELECT p.passage_ref, bm25({table}) AS score FROM {table} "
            f"JOIN passages AS p ON p.passage_ref = {table}.rowid WHERE {' AND '.join(conditions)}"
        )
        parameters.extend((expression, refs_parameter(refs), *bound_parameters))
    ranking = "SELECT passage_ref, score AS rank FROM arms"
    if len(selects) > 1:
        ranking = "SELECT passage_ref, SUM(score) AS rank FROM arms GROUP BY passage_ref"
        if request.match_mode != "any_term":
            ranking += " HAVING count(*) = 2"
    # Keep complete texts out of SQLite's sort for broad queries. Both the
    # ranking and the point reads below share the same read transaction.
    sql = f"""
        WITH arms AS MATERIALIZED ({" UNION ALL ".join(selects)}), ranked AS ({ranking})
        SELECT p.passage_ref, ranked.rank FROM ranked
        JOIN passages AS p ON p.passage_ref = ranked.passage_ref
        ORDER BY ranked.rank, p.start_timestamp DESC, p.passage_id ASC, p.passage_ref ASC
    """
    lookup = f"SELECT {passage_columns('p')} FROM passages AS p WHERE p.passage_ref = ?"
    matched: list[tuple[StoredPassage, float]] = []
    literal = LiteralSearchQuery(request.query, request.match_mode)
    with closing(connection.execute(sql, parameters)) as cursor:
        for passage_ref, rank in cursor:
            # A scan or a short token can reject many candidates. Decode
            # the remaining source metadata only for confirmed hits.
            text, left, right = connection.execute(
                "SELECT text, starts_inside_word, ends_inside_word FROM passages "
                "WHERE passage_ref = ?",
                (passage_ref,),
            ).fetchone()
            if literal.matches(
                str(text),
                whole_short_terms=True,
                word_cuts=(bool(left), bool(right)),
            ):
                row = connection.execute(lookup, (passage_ref,)).fetchone()
                matched.append((stored_passage(row), float(rank)))
                if len(matched) >= wanted:
                    break
    reported = reported_sessions(connection, [passage.passage_ref for passage, _ in matched], refs)
    return [(passage, reported[passage.passage_ref], rank) for passage, rank in matched]
