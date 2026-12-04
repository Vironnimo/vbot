"""Document embedding measurements retained with the pinned Recall space."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import IntFlag

from core.model_tasks import EmbeddingUsage
from core.usage import MAX_REQUEST_TOKENS


class _InvalidTokens(IntFlag):
    """Persisted bits for independent sums proven impossible before further accumulation."""

    INPUT = 1
    TOTAL = 2
    MEASURED = 4
    PRICED = 8
    UNPRICED = 16


@dataclass(frozen=True)
class SpentMeasure:
    """Spent embedding requests by what their provider reported.

    ``requests`` counts the classified requests. Spent usage counts more when
    the index holds usage from before this measure or from a call that
    reported tokens or cost for only some of its requests.
    """

    requests: int = 0
    # Requests that reported tokens: the characters of their texts and the tokens.
    characters: int = 0
    tokens: int | None = 0
    # The tokens and cost of requests that reported both.
    priced_tokens: int | None = 0
    priced_cost: float = 0.0
    # Requests without a cost report: the tokens they reported, and the
    # characters of the texts of those that reported none.
    unpriced_tokens: int | None = 0
    unpriced_characters: int = 0


@dataclass(frozen=True)
class IndexSpent:
    """Provider usage of document embedding since the current space was pinned."""

    requests: int = 0
    token_reports: int = 0
    input_tokens: int | None = 0
    total_tokens: int | None = 0
    cost_reports: int = 0
    cost: float = 0.0
    measure: SpentMeasure = SpentMeasure()
    last_completed_at: str | None = None


def ensure_indexer_state(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO indexer_state (singleton, requests, token_reports, input_tokens, "
        "total_tokens, cost_reports, cost) VALUES (1, 0, 0, 0, 0, 0, 0.0) "
        "ON CONFLICT (singleton) DO NOTHING"
    )


def add_spent(connection: sqlite3.Connection, usage: EmbeddingUsage, characters: int) -> None:
    ensure_indexer_state(connection)
    invalid = _invalid_tokens(_state(connection))
    measure = _measure(usage, characters)
    connection.execute(
        "UPDATE indexer_state SET requests = requests + ?, token_reports = token_reports + ?, "
        "input_tokens = input_tokens + ?, total_tokens = total_tokens + ?, "
        "cost_reports = cost_reports + ?, cost = cost + ?, "
        "classified_requests = classified_requests + ?, "
        "measured_characters = measured_characters + ?, measured_tokens = measured_tokens + ?, "
        "priced_tokens = priced_tokens + ?, priced_cost = priced_cost + ?, "
        "unpriced_tokens = unpriced_tokens + ?, unpriced_characters = unpriced_characters + ?, "
        "invalid_token_sums = ? WHERE singleton = 1",
        (
            usage.requests,
            usage.token_reports,
            0 if invalid & _InvalidTokens.INPUT else usage.input_tokens,
            0 if invalid & _InvalidTokens.TOTAL else usage.total_tokens,
            usage.cost_reports,
            float(usage.cost),
            measure.requests,
            measure.characters,
            0 if invalid & _InvalidTokens.MEASURED else measure.tokens,
            0 if invalid & _InvalidTokens.PRICED else measure.priced_tokens,
            measure.priced_cost,
            0 if invalid & _InvalidTokens.UNPRICED else measure.unpriced_tokens,
            measure.unpriced_characters,
            int(invalid),
        ),
    )


def _measure(usage: EmbeddingUsage, characters: int) -> SpentMeasure:
    """Classify the requests of one embedding call by what their provider reported.

    A call that reported tokens or cost for only some of its requests stays
    unclassified: its reports cannot be matched to its texts.
    """
    requests = usage.requests
    if requests == 0 or {usage.token_reports, usage.cost_reports} - {0, requests}:
        return SpentMeasure()
    priced = usage.cost_reports == requests
    if usage.token_reports == 0:
        return SpentMeasure(requests=requests, unpriced_characters=0 if priced else characters)
    tokens = usage.input_tokens if usage.input_token_reports == requests else usage.total_tokens
    if priced:
        return SpentMeasure(
            requests=requests,
            characters=characters,
            tokens=tokens,
            priced_tokens=tokens,
            priced_cost=float(usage.cost),
        )
    return SpentMeasure(
        requests=requests, characters=characters, tokens=tokens, unpriced_tokens=tokens
    )


def _state(connection: sqlite3.Connection) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT s.requests, s.token_reports, s.input_tokens, s.total_tokens, s.cost_reports, "
        "s.cost, s.classified_requests, s.measured_characters, s.measured_tokens, "
        "s.priced_tokens, s.priced_cost, s.unpriced_tokens, s.unpriced_characters, "
        "s.invalid_token_sums, s.last_completed_at, h.provider_id FROM indexer_state AS s "
        "LEFT JOIN store_header AS h ON h.singleton = s.singleton WHERE s.singleton = 1"
    ).fetchone()
    return row


def _invalid_tokens(row: sqlite3.Row | None) -> _InvalidTokens:
    if row is None or row["provider_id"] in (None, "local"):
        return _InvalidTokens(0)
    stored = _InvalidTokens(row["invalid_token_sums"])
    invalid = stored
    reported = row["token_reports"]
    classified = min(reported, row["classified_requests"])
    paid = row["cost_reports"]
    for field, reports, flag in (
        ("input_tokens", reported, _InvalidTokens.INPUT),
        ("total_tokens", reported, _InvalidTokens.TOTAL),
        ("measured_tokens", classified, _InvalidTokens.MEASURED),
        ("priced_tokens", min(classified, paid), _InvalidTokens.PRICED),
        ("unpriced_tokens", min(classified, row["requests"] - paid), _InvalidTokens.UNPRICED),
    ):
        if row[field] > reports * MAX_REQUEST_TOKENS:
            invalid |= flag
    # Every measured token belongs to exactly one of the two cost buckets.
    if invalid & (_InvalidTokens.PRICED | _InvalidTokens.UNPRICED):
        invalid |= _InvalidTokens.MEASURED
    if (invalid & ~stored) & (
        _InvalidTokens.MEASURED | _InvalidTokens.PRICED | _InvalidTokens.UNPRICED
    ):
        # Each classified call used inputs or totals. Keep a column too small
        # to contain the bad report. If both could contain it, neither is
        # trustworthy. Classify at discovery, before healthy later reports add up.
        if row["total_tokens"] > MAX_REQUEST_TOKENS:
            invalid |= _InvalidTokens.TOTAL
        if row["input_tokens"] > MAX_REQUEST_TOKENS:
            invalid |= _InvalidTokens.INPUT
    # Older total-only reports stored zero for a missing input count. After
    # rejecting their total there is no evidence that they reported zero inputs.
    if invalid & _InvalidTokens.TOTAL and row["input_tokens"] == 0:
        invalid |= _InvalidTokens.INPUT
    return invalid


def read_spent(connection: sqlite3.Connection) -> IndexSpent:
    row = _state(connection)
    if row is None:
        return IndexSpent()
    invalid = _invalid_tokens(row)
    return IndexSpent(
        requests=row["requests"],
        token_reports=row["token_reports"],
        input_tokens=None if invalid & _InvalidTokens.INPUT else row["input_tokens"],
        total_tokens=None if invalid & _InvalidTokens.TOTAL else row["total_tokens"],
        cost_reports=row["cost_reports"],
        cost=row["cost"],
        measure=SpentMeasure(
            requests=row["classified_requests"],
            characters=row["measured_characters"],
            tokens=None if invalid & _InvalidTokens.MEASURED else row["measured_tokens"],
            priced_tokens=None if invalid & _InvalidTokens.PRICED else row["priced_tokens"],
            priced_cost=row["priced_cost"],
            unpriced_tokens=None if invalid & _InvalidTokens.UNPRICED else row["unpriced_tokens"],
            unpriced_characters=row["unpriced_characters"],
        ),
        last_completed_at=row["last_completed_at"],
    )
