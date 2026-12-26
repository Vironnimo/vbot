"""Embed, bisect and store document batches against a checked index generation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from core.model_tasks import (
    EmbeddingError,
    EmbeddingUsage,
)
from core.providers.task_client import TaskRequestRoute
from core.recall._index_failures import (
    IndexFailure,
    _Classified,
    _classify,
    _HaltError,
    _RestartError,
)
from core.recall.passage_index import (
    PassageIndex,
    SpaceMovedError,
    VectorHeader,
    space_change_reason,
)

# Space changes one pass follows before it gives up as unstable.
_MAX_SPACE_MOVES = 3


@dataclass
class _BatchOutcome:
    embedded: int = 0
    largest_request: int = 0
    routes: set[TaskRequestRoute | None] = field(default_factory=set)
    usage: EmbeddingUsage = field(default_factory=EmbeddingUsage)
    rejected: dict[str, str] = field(default_factory=dict)
    unconfirmed_rejection: _Classified | None = None


@dataclass(frozen=True)
class _BatchHint:
    binding: VectorHeader
    route: TaskRequestRoute
    limit: int
    expires: float


@dataclass
class _PassTotals:
    revision: int
    embedded: int = 0
    skipped: int = 0
    usage: EmbeddingUsage = field(default_factory=EmbeddingUsage)
    # Pinned spaces this pass left: a re-pin or a space another writer pinned.
    space_moves: int = 0
    # The embedding Model runs on this computer, so failures name its engine.
    local: bool = False

    def moved_space(self) -> None:
        self.space_moves += 1
        if self.space_moves > _MAX_SPACE_MOVES:
            raise _HaltError(_Classified("configuration", IndexFailure.of("space_unstable")))


@dataclass(frozen=True)
class DocumentBatches:
    index: PassageIndex
    embeddings: Any | None
    rebuild_lock: asyncio.Lock
    require_current_pass: Callable[[int], None]
    log_info: Callable[..., None]
    clock: Callable[[], datetime]
    monotonic: Callable[[], float]

    async def process(
        self,
        binding: VectorHeader,
        header: VectorHeader | None,
        batch: list[tuple[str, str]],
        totals: _PassTotals,
    ) -> tuple[VectorHeader | None, _BatchOutcome, _BatchHint | None]:
        hint: _BatchHint | None = None
        outcome = _BatchOutcome()
        try:
            header = await self._embed(binding, header, batch, outcome, totals)
            self.require_current_pass(totals.revision)
            if outcome.rejected:
                if not outcome.embedded and len(batch) > 1 and outcome.unconfirmed_rejection:
                    # Unexplained failures of every singleton can indicate a
                    # bad request shape. Confirmed input overflows can be skipped.
                    rejection = outcome.unconfirmed_rejection
                    raise _HaltError(_Classified("configuration", rejection.failure))
                async with self.rebuild_lock:
                    self.require_current_pass(totals.revision)
                    if not await self.index.record_skipped(
                        header, outcome.rejected, at=self.clock(), binding=binding
                    ):
                        raise SpaceMovedError()
                totals.skipped += len(outcome.rejected)
            elif outcome.largest_request < len(batch) and len(outcome.routes) == 1:
                # All texts from the rejected batch succeeded on the very same endpoint/account.
                route = next(iter(outcome.routes))
                if route is not None:
                    hint = _BatchHint(
                        binding, route, outcome.largest_request, self.monotonic() + 86400
                    )
            return header, outcome, hint
        finally:
            totals.embedded += outcome.embedded
            totals.usage = totals.usage.combined(outcome.usage)

    async def _embed(
        self,
        binding: VectorHeader,
        header: VectorHeader | None,
        items: list[tuple[str, str]],
        outcome: _BatchOutcome,
        totals: _PassTotals,
    ) -> VectorHeader | None:
        """Embed and store *items*, bisecting a batch the provider rejects.

        A served model that differs from the pinned one re-pins the space, which
        queues every Passage again; a pass gives up after a few such moves.
        """
        self.require_current_pass(totals.revision)
        embeddings = self.embeddings
        if embeddings is None:
            raise _HaltError(_Classified("configuration", IndexFailure.of("embedding_unusable")))
        try:
            result = await embeddings.embed(
                [text for _text_hash, text in items], purpose="document"
            )
        except EmbeddingError as error:
            self.require_current_pass(totals.revision)
            classified = _classify(error, local=totals.local)
            if classified.kind != "permanent":
                raise _HaltError(classified) from error
            if len(items) == 1:
                outcome.rejected[items[0][0]] = classified.failure.code
                if classified.failure.code != "context_overflow":
                    outcome.unconfirmed_rejection = outcome.unconfirmed_rejection or classified
                return header
            outcome.routes.add(getattr(error, "request_route", None))
            middle = len(items) // 2
            header = await self._embed(binding, header, items[:middle], outcome, totals)
            return await self._embed(binding, header, items[middle:], outcome, totals)
        self.require_current_pass(totals.revision)
        outcome.usage = outcome.usage.combined(result.usage)
        resolved = VectorHeader.from_result(result)
        if not resolved.same_space(binding):
            # The binding changed while the call ran.
            raise _RestartError()
        vectors = {}
        for (text_hash, _text), vector in zip(items, result.vectors, strict=True):
            if any(vector):
                vectors[text_hash] = vector
            else:
                outcome.rejected[text_hash] = "embedding_failed"
        if not vectors or not resolved.supported_dimension:
            # An unusable response may reflect a broken or incompatible Model.
            # Leave these texts queued so the next attempt can recover.
            raise _HaltError(_Classified("configuration", IndexFailure.of("embedding_failed")))
        async with self.rebuild_lock:
            self.require_current_pass(totals.revision)
            if header != resolved:
                if await self.index.use_observed_space(resolved, header):
                    if header is not None:
                        totals.moved_space()
                    self.log_info(
                        "Pinned Recall embedding space "
                        "(provider=%s model=%s dimension=%d reason=%s)",
                        resolved.provider_id,
                        resolved.response_model_id or resolved.model_id,
                        resolved.dimension,
                        space_change_reason(header, resolved),
                    )
                # Keep the physical generation for the next batch, including
                # a pin made by a concurrent query in the same space.
                header = await self.index.read_header()
                if header is None or header != resolved:
                    raise SpaceMovedError()
            characters = sum(len(text) for _text_hash, text in items)
            self.require_current_pass(totals.revision)
            if not await self.index.store_vectors(
                header, vectors, usage=result.usage, characters=characters
            ):
                raise SpaceMovedError()
        outcome.routes.add(result.request_route)
        outcome.largest_request = max(outcome.largest_request, len(items))
        outcome.embedded += len(vectors)
        return header
