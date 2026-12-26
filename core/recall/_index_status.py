"""Describe Recall index coverage and estimate remaining work and cost."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal

from core.model_tasks import (
    EmbeddingSpaceIdentity,
)
from core.models.pricing import TokenPricing
from core.recall._index_failures import (
    IndexFailure,
)
from core.recall.passage_index import (
    IndexCounts,
    IndexSpent,
    SpentMeasure,
)

IndexState = Literal["disabled", "unconfigured", "idle", "indexing", "retrying", "error"]


# Until a request of the space reported its tokens, estimates assume this
# many characters per token.
CHARS_PER_TOKEN = 4
# A pass reports its rate, and with it the time left, once it has measured
# its finished batches over at least this many seconds.
RATE_MIN_SECONDS = 5.0
_TOKENS_PER_PRICE_UNIT = 1_000_000


@dataclass(frozen=True)
class IndexStatus:
    """Observable state of semantic indexing.

    Counts are distinct stored Passages of the Sessions Recall may return.
    ``spent`` is the document embedding usage since the current space was
    pinned; ``estimate_*`` describe the texts still waiting. Estimates use the
    tokens per character and the price per token the space's requests
    reported, else ``CHARS_PER_TOKEN`` and the Model DB input price;
    ``spent_cost`` is the reported cost plus such an estimate for the requests
    that reported none. Costs are USD and ``None`` when unknown. While a pass
    embeds, ``rate`` is the texts it embedded or skipped per second so far and
    ``eta_seconds`` the time the texts still waiting take at that rate; both
    are ``None`` outside a pass and until the pass has finished a batch and
    run ``RATE_MIN_SECONDS``.
    Passages that share a text share its vector, so a text is the unit the
    embedding model works through.
    """

    semantic_enabled: bool
    state: IndexState
    provider: str | None = None
    model: str | None = None
    indexed: int = 0
    waiting: int = 0
    skipped: int = 0
    last_error: IndexFailure | None = None
    next_attempt_at: str | None = None
    last_completed_at: str | None = None
    spent_requests: int = 0
    spent_input_tokens: int | None = 0
    spent_total_tokens: int | None = 0
    spent_cost: float | None = 0.0
    estimate_characters: int = 0
    estimate_tokens: int = 0
    estimate_cost: float | None = None
    rate: float | None = None
    eta_seconds: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "semantic_enabled": self.semantic_enabled,
            "state": self.state,
            "provider": self.provider,
            "model": self.model,
            "indexed": self.indexed,
            "waiting": self.waiting,
            "skipped": self.skipped,
            "last_error": (
                None
                if self.last_error is None
                else {"code": self.last_error.code, "message": self.last_error.message}
            ),
            "next_attempt_at": self.next_attempt_at,
            "last_completed_at": self.last_completed_at,
            "spent": {
                "requests": self.spent_requests,
                "input_tokens": self.spent_input_tokens,
                "total_tokens": self.spent_total_tokens,
                "cost": self.spent_cost,
            },
            "estimate": {
                "characters": self.estimate_characters,
                "tokens": self.estimate_tokens,
                "cost": self.estimate_cost,
            },
            "rate": self.rate,
            "eta_seconds": self.eta_seconds,
        }


def index_status(
    *,
    enabled: bool,
    state: IndexState,
    identity: EmbeddingSpaceIdentity | None,
    counts: IndexCounts,
    spent: IndexSpent,
    pricing: Callable[[str], TokenPricing | None] | None,
    last_error: IndexFailure | None,
    next_attempt_at: str | None,
    rate: float | None,
    eta_seconds: int | None,
) -> IndexStatus:
    tokens_per_character = _tokens_per_character(spent.measure)
    price = _token_price(spent.measure, _catalog_token_price(identity, pricing))
    tokens = math.ceil(counts.waiting_characters * tokens_per_character)
    return IndexStatus(
        semantic_enabled=enabled,
        state=state,
        provider=identity.provider_id if identity is not None else None,
        model=identity.model_id if identity is not None else None,
        indexed=counts.indexed,
        waiting=counts.waiting,
        skipped=counts.skipped,
        last_error=last_error if enabled else None,
        next_attempt_at=next_attempt_at,
        last_completed_at=spent.last_completed_at,
        spent_requests=spent.requests,
        spent_input_tokens=spent.input_tokens,
        spent_total_tokens=spent.total_tokens,
        spent_cost=_spent_cost(spent, price, tokens_per_character),
        estimate_characters=counts.waiting_characters,
        estimate_tokens=tokens,
        estimate_cost=None if price is None else tokens * price,
        rate=rate,
        eta_seconds=eta_seconds,
    )


def _catalog_token_price(
    identity: EmbeddingSpaceIdentity | None, lookup: Callable[[str], TokenPricing | None] | None
) -> float | None:
    """The Model DB input price per token; a local Model is free."""
    if identity is not None and identity.local:
        return 0.0
    if identity is None or lookup is None:
        return None
    pricing = lookup(f"{identity.provider_id}/{identity.model_id}")
    if pricing is None or not pricing.supported or pricing.rates.input is None:
        return None
    return pricing.rates.input / _TOKENS_PER_PRICE_UNIT


def _tokens_per_character(measure: SpentMeasure) -> Fraction:
    """Tokens per character the space's requests reported, else ``CHARS_PER_TOKEN``."""
    if measure.characters > 0 and measure.tokens is not None and measure.tokens > 0:
        return Fraction(measure.tokens, measure.characters)
    return Fraction(1, CHARS_PER_TOKEN)


def _token_price(measure: SpentMeasure, catalog_price: float | None) -> float | None:
    """USD per token the space's requests reported with their tokens, else *catalog_price*."""
    if measure.priced_tokens is not None and measure.priced_tokens > 0:
        return measure.priced_cost / measure.priced_tokens
    return catalog_price


def _spent_cost(
    spent: IndexSpent, price: float | None, tokens_per_character: Fraction
) -> float | None:
    """The reported cost plus, at *price* per token, an estimate for requests that reported none.

    A request without a cost counts the tokens it reported, else its texts'
    characters at *tokens_per_character*.
    """
    measure = spent.measure
    if spent.cost_reports == spent.requests:
        return spent.cost
    if price is None:
        return None
    if measure.requests == spent.requests and measure.unpriced_tokens is not None:
        tokens = measure.unpriced_tokens + math.ceil(
            measure.unpriced_characters * tokens_per_character
        )
        return spent.cost + tokens * price
    # Old unclassified requests can use a trusted total if every request reported
    # tokens and none reported a cost.
    if (
        spent.cost_reports == 0
        and spent.token_reports == spent.requests
        and spent.total_tokens is not None
    ):
        return spent.total_tokens * price
    return None
