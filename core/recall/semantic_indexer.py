"""Background document embedding for semantic Recall.

:class:`SemanticIndexer` is the single owner of document embedding. One
instance per Runtime fills the vectors of the shared Passage index
(:mod:`core.recall.passage_index`) while the selected Recall backend ranks by
meaning and an embedding model is configured. Searches only embed their query.

A pass first refreshes the Passage catalog for every scope with live Sessions,
over the Sessions Recall may return (conversation and Sub-Agent Sessions,
never hidden ones), and evicts scopes that have none left. It then drains the
waiting texts newest first, one provider call at a time, in batches no larger
than the embedding target asks for (a local engine computes on this machine
and keeps its batches small).

Passes run on a schedule: shortly after start, after a Run ends (coalesced),
periodically as a sweep that also catches edits, imports and Channel traffic,
right after a Settings change or rebuild, and when a search finds Passages that
still wait. Failures are isolated:

- a transient provider failure (network, timeout, 429, 5xx) backs off from
  30 seconds, doubling up to 30 minutes, and honors ``Retry-After``;
- a batch the provider rejects permanently (another 4xx, context overflow) is
  bisected: accepted halves are stored, and a single text that still fails is
  recorded as skipped until the embedding space changes or the index is reset;
- a configuration failure (unusable binding, rejected credentials, unknown
  model, a local model that is not installed or whose engine fails) puts the
  indexer into ``error`` until a Settings change, a finished local
  installation, a rebuild or the next attempt after the same backoff.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Any, Literal

from core.model_tasks import (
    EmbeddingConfigurationError,
    EmbeddingError,
    EmbeddingInputTooLongError,
    EmbeddingSpaceIdentity,
    EmbeddingUnsupportedTargetError,
    EmbeddingUsage,
)
from core.model_tasks.task_execution import TASK_BINDING_WORKERS
from core.models.pricing import TokenPricing
from core.providers.errors import ProviderAuthError, ProviderContextOverflowError
from core.providers.task_client import TaskRequestRoute
from core.recall._passage_catalog import SourceReadError
from core.recall.canonical import RecallScope
from core.recall.passage_index import (
    IndexCounts,
    IndexSpent,
    PassageIndex,
    SpaceMovedError,
    SpentMeasure,
    VectorHeader,
    space_change_reason,
)
from core.sessions import ChatSessionManager, recall_visibilities
from core.utils.log_conditions import LoggedConditions
from core.utils.timestamps import format_canonical_timestamp

IndexState = Literal["disabled", "unconfigured", "idle", "indexing", "retrying", "error"]

START_DELAY_S = 5.0
RUN_DEBOUNCE_S = 20.0
SWEEP_INTERVAL_S = 600.0
BACKOFF_INITIAL_S = 30.0
BACKOFF_MAX_S = 1800.0
BATCH_SIZE = 64
# Pushed status updates while indexing are at least this far apart.
STATUS_INTERVAL_S = 2.0
# Until a request of the space reported its tokens, estimates assume this
# many characters per token.
CHARS_PER_TOKEN = 4
# A pass reports its rate, and with it the time left, once it has measured
# its finished batches over at least this many seconds.
RATE_MIN_SECONDS = 5.0
# Space changes one pass follows before it gives up as unstable.
_MAX_SPACE_MOVES = 3
_TOKENS_PER_PRICE_UNIT = 1_000_000

_FailureKind = Literal["transient", "permanent", "configuration"]

# Stable failure codes with their short English explanation.
_MESSAGES = {
    "provider_unavailable": "The embedding provider is unreachable or failing temporarily.",
    "provider_rate_limited": "The embedding provider is limiting the request rate.",
    "provider_auth": "The embedding provider rejected the credentials.",
    "embedding_unusable": "The configured embedding model cannot be used.",
    "embedding_model_unavailable": "The embedding provider does not offer the configured model.",
    "embedding_failed": "The embedding provider returned an unusable response.",
    "provider_rejected": "The embedding provider rejected the texts.",
    "context_overflow": "The embedding model rejected texts longer than its input limit.",
    "index_unavailable": "The Passage index could not be read or written.",
    "space_unstable": "The embedding space kept changing during indexing.",
    "local_model_missing": "The local embedding model is not installed or not ready.",
    "local_engine_failed": "The local embedding engine failed.",
}


@dataclass(frozen=True)
class IndexFailure:
    """The last indexing failure: a stable code and a short English message."""

    code: str
    message: str

    @classmethod
    def of(cls, code: str) -> IndexFailure:
        return cls(code, _MESSAGES[code])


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


@dataclass(frozen=True)
class _Classified:
    kind: _FailureKind
    failure: IndexFailure
    retry_after: float | None = None


class _HaltError(Exception):
    """Stop the pass; the classified failure decides the backoff and state."""

    def __init__(self, classified: _Classified) -> None:
        super().__init__(classified.failure.code)
        self.classified = classified


class _RestartError(Exception):
    """The binding or requested index generation changed during the pass."""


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


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SemanticIndexer:
    """Fill the Passage index's vectors in the background, one provider call at a time.

    The clock, monotonic time and delays are injectable so tests run without
    real waits. ``binding_configured`` reports whether a ``text_embedding``
    binding is set at all; ``pricing`` returns the Model DB price of a
    ``provider/model`` reference.
    """

    def __init__(
        self,
        *,
        index: PassageIndex,
        sessions: ChatSessionManager,
        embeddings: Any | None,
        binding_configured: Callable[[], bool],
        pricing: Callable[[str], TokenPricing | None] | None = None,
        logger: Any | None = None,
        clock: Callable[[], datetime] = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        start_delay_s: float = START_DELAY_S,
        run_debounce_s: float = RUN_DEBOUNCE_S,
        sweep_interval_s: float = SWEEP_INTERVAL_S,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self._index = index
        self._sessions = sessions
        self._embeddings = embeddings
        self._binding_configured = binding_configured
        self._pricing = pricing
        self.logger = logger
        self._clock = clock
        self._monotonic = monotonic
        self._start_delay_s = start_delay_s
        self._run_debounce_s = run_debounce_s
        self._sweep_interval_s = sweep_interval_s
        self._batch_size = batch_size
        self._batch_hint: _BatchHint | None = None
        self._enabled = False
        self._pass_revision = 0
        self._rebuild_lock = asyncio.Lock()
        self._state: IndexState = "idle"
        self._last_error: IndexFailure | None = None
        self._failures = 0
        self._due: float | None = None
        self._backoff_until: float | None = None
        self._completed_once = False
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[IndexStatus], None]] = []
        self._published: tuple[bool, IndexState] | None = None
        self._last_publish = -math.inf
        self._conditions = LoggedConditions(limit=8)
        # The pass in progress: when its first batch started, and the texts
        # its finished batches embedded or skipped.
        self._pace_started: float | None = None
        self._pace_texts = 0

    # -- Control -------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    def start(self) -> None:
        """Run passes on the running Event Loop until :meth:`aclose`."""
        if self._task is not None or self._closed:
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._task = self._loop.create_task(self._run(), name="recall-semantic-indexer")
        # Triggers before the start do not skip the start delay.
        self._due = None
        self._schedule(self._start_delay_s, force=True)

    def set_enabled(self, enabled: bool) -> None:
        """Follow the selected backend: only a backend ranking by meaning needs vectors."""
        if enabled == self._enabled:
            return
        self._enabled = enabled
        self._pass_revision += 1
        if enabled:
            self._schedule(0.0, force=True)
        else:
            self._due = None
            self._signal()

    def settings_changed(self) -> None:
        """The embedding binding changed: retry at once, without the backoff."""
        self._batch_hint = None
        self._pass_revision += 1
        self._schedule(0.0, force=True)

    def run_finished(self) -> None:
        """A Run ended; its Messages are indexed within the debounce delay."""
        self._schedule(self._run_debounce_s)

    def waiting_found(self) -> None:
        """A search found Passages without a vector."""
        self._schedule(0.0)

    async def rebuild(self) -> None:
        """Drop every vector and skipped text and index everything again."""
        async with self._rebuild_lock:
            self._pass_revision += 1
            if await self._index.exists():
                await self._index.reset_vectors()
                self._log_info("Reset Recall Passage vectors")
            self._completed_once = False
            self._schedule(0.0, force=True)
        await self._publish(force=True)

    def add_listener(self, listener: Callable[[IndexStatus], None]) -> Callable[[], None]:
        """Call *listener* with each published status; returns the unsubscribe call.

        Status is published on every state change and at most every
        ``STATUS_INTERVAL_S`` seconds while indexing.
        """
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    async def aclose(self) -> None:
        """Stop the pass in progress and the schedule."""
        self._closed = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task})
        self._listeners.clear()

    def close(self) -> None:
        """Synchronous :meth:`aclose`: the task is cancelled, not awaited."""
        self._closed = True
        task, self._task = self._task, None
        if task is not None and not task.done() and not task.get_loop().is_closed():
            task.get_loop().call_soon_threadsafe(task.cancel)
        self._listeners.clear()

    async def run_pass(self) -> None:
        """Run one pass now, outside the schedule (scripts and tests)."""
        await self._run_one_pass()

    # -- Status --------------------------------------------------------------------

    async def status(self) -> IndexStatus:
        """The current state, coverage, spent usage and estimate."""
        configured, identity, _error = await TASK_BINDING_WORKERS.run(self._resolve)
        counts, spent = IndexCounts(), IndexSpent()
        # Without its file the index holds nothing; status never creates it.
        if await self._index.exists():
            try:
                counts = await self._index.counts()
                spent = await self._index.spent()
            except Exception as error:
                self._debug("Recall index status unavailable (error=%s)", type(error).__name__)
        tokens_per_character = _tokens_per_character(spent.measure)
        price = _token_price(spent.measure, self._catalog_token_price(identity))
        tokens = math.ceil(counts.waiting_characters * tokens_per_character)
        state = self._visible_state(configured)
        rate, eta_seconds = (
            self._pace(counts.waiting_texts) if state == "indexing" else (None, None)
        )
        return IndexStatus(
            semantic_enabled=self._enabled,
            state=state,
            provider=identity.provider_id if identity is not None else None,
            model=identity.model_id if identity is not None else None,
            indexed=counts.indexed,
            waiting=counts.waiting,
            skipped=counts.skipped,
            last_error=self._last_error if self._enabled else None,
            next_attempt_at=self._next_attempt_at(),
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

    def _pace(self, waiting_texts: int) -> tuple[float | None, int | None]:
        """Texts per second of the pass in progress and the seconds *waiting_texts* take."""
        started, texts = self._pace_started, self._pace_texts
        if started is None or texts == 0:
            return None, None
        elapsed = self._monotonic() - started
        if elapsed < RATE_MIN_SECONDS:
            return None, None
        return texts / elapsed, math.ceil(waiting_texts * elapsed / texts)

    def _visible_state(self, configured: bool) -> IndexState:
        if not self._enabled:
            return "disabled"
        if not configured:
            return "unconfigured"
        if self._state in ("disabled", "unconfigured"):
            return "idle"
        return self._state

    def _next_attempt_at(self) -> str | None:
        if self._due is None or not self._enabled:
            return None
        delay = max(0.0, self._due - self._monotonic())
        return format_canonical_timestamp(self._clock() + timedelta(seconds=delay))

    def _catalog_token_price(self, identity: EmbeddingSpaceIdentity | None) -> float | None:
        """The Model DB input price per token; a local Model is free."""
        if identity is not None and identity.local:
            return 0.0
        if identity is None or self._pricing is None:
            return None
        pricing = self._pricing(f"{identity.provider_id}/{identity.model_id}")
        if pricing is None or not pricing.supported or pricing.rates.input is None:
            return None
        return pricing.rates.input / _TOKENS_PER_PRICE_UNIT

    # -- Scheduling ----------------------------------------------------------------

    def _schedule(self, delay_s: float, *, force: bool = False) -> None:
        """Bring the next pass forward to *delay_s* from now.

        Without ``force`` a pending backoff still holds; ``force`` clears it.
        """
        if not self._enabled or self._closed:
            return
        due = self._monotonic() + max(0.0, delay_s)
        if force:
            self._backoff_until = None
            self._failures = 0
        elif self._backoff_until is not None:
            due = max(due, self._backoff_until)
        if self._due is None or due < self._due:
            self._due = due
        self._signal()

    def _signal(self) -> None:
        loop, wake = self._loop, self._wake
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            wake.set()
        else:
            loop.call_soon_threadsafe(wake.set)

    async def _run(self) -> None:
        wake = self._wake
        assert wake is not None
        while not self._closed:
            wake.clear()
            await self._publish_state_change()
            delay = None if self._due is None else self._due - self._monotonic()
            if delay is None or delay > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=delay)
                continue
            await self._run_one_pass()

    async def _run_one_pass(self) -> None:
        async with self._rebuild_lock:
            self._due = None
            revision = self._pass_revision
            if not self._enabled:
                return
        try:
            await self._pass(revision)
        except _HaltError as halt:
            self._fail(halt.classified)
        except _RestartError:
            self._state = "idle"
            self._schedule(0.0)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._index.discard_if_damaged(error)
            self._warn_index_failure(error)
            if revision == self._pass_revision:
                self._fail(_Classified("transient", IndexFailure.of("index_unavailable")))
            else:
                self._state = "idle"
        else:
            self._recovered()
        if self._due is None and self._enabled:
            self._due = self._monotonic() + self._sweep_interval_s
        await self._publish(force=True)

    def _fail(self, classified: _Classified) -> None:
        self._failures += 1
        # Bound the exponent too: a long outage must not overflow before min runs.
        doublings = min(self._failures - 1, math.ceil(math.log2(BACKOFF_MAX_S / BACKOFF_INITIAL_S)))
        backoff = min(BACKOFF_INITIAL_S * 2**doublings, BACKOFF_MAX_S)
        if classified.retry_after is not None and classified.retry_after > backoff:
            # A provider hint may lengthen the wait, but never past the backoff ceiling:
            # an unbounded hint ("Retry-After: inf") would stop the indexer for good.
            backoff = min(classified.retry_after, BACKOFF_MAX_S)
        self._state = "retrying" if classified.kind == "transient" else "error"
        self._last_error = classified.failure
        self._due = self._backoff_until = self._monotonic() + backoff
        if self._conditions.started("indexing", classified.failure.code):
            self._log_warning(
                "Paused Recall indexing (code=%s state=%s retry_in_s=%d)",
                classified.failure.code,
                self._state,
                round(backoff),
            )

    def _recovered(self) -> None:
        self._last_error = None
        if self._failures:
            self._failures = 0
            self._backoff_until = None
        if self._conditions.ended("indexing"):
            self._log_info("Resumed Recall indexing")

    # -- One pass --------------------------------------------------------------------

    def _resolve(self) -> tuple[bool, EmbeddingSpaceIdentity | None, EmbeddingError | None]:
        """Whether a binding is set, its space, or why it cannot be used. Blocking."""
        if self._embeddings is None or not self._binding_configured():
            return False, None, None
        try:
            return True, self._embeddings.resolve_space(), None
        except EmbeddingError as error:
            return True, None, error

    async def _pass(self, revision: int) -> None:
        configured, identity, error = await TASK_BINDING_WORKERS.run(self._resolve)
        self._require_current_pass(revision)
        if not configured:
            self._state = "unconfigured"
            self._last_error = None
            return
        if identity is None:
            raise _HaltError(_classify(error or EmbeddingConfigurationError("unusable binding")))
        binding = VectorHeader.for_space(identity)
        batch_size = await TASK_BINDING_WORKERS.run(self._document_batch_size)
        await self._refresh_catalog(revision)
        try:
            await self._drain(binding, batch_size, _PassTotals(revision, local=identity.local))
        finally:
            self._pace_started = None
            self._pace_texts = 0

    def _document_batch_size(self) -> int:
        """This indexer's batch size, or the embedding target's smaller one. Blocking."""
        preferred = self._embeddings.document_batch_size() if self._embeddings else None
        return min(self._batch_size, preferred) if preferred else self._batch_size

    async def _refresh_catalog(self, revision: int) -> None:
        """Bring every live scope's Recall-visible Sessions into the catalog.

        One Session read lists them all and one stamp read compares them with
        the catalog, so only scopes that changed are reread and written.
        """
        sessions = self._sessions

        async def refresh() -> None:
            try:
                await self._index.refresh_scopes(
                    sessions,
                    functools.partial(_index_scopes, sessions),
                    proceed=self._proceeding,
                )
            except SourceReadError as failure:
                self._require_current_pass(revision)
                raise _HaltError(
                    _Classified("transient", IndexFailure.of("index_unavailable"))
                ) from failure.error

        await self._index.recovering(refresh, warning=self._warn_index_failure)

    def _proceeding(self) -> bool:
        return self._enabled and not self._closed

    async def _drain(self, binding: VectorHeader, batch_size: int, totals: _PassTotals) -> None:
        started_at = self._monotonic()
        started = False
        header = await self._enter_space(binding, totals.revision)
        while self._enabled and not self._closed:
            hint = self._batch_hint
            limit = batch_size
            if (
                hint
                and self._embeddings is not None
                and hint.binding == binding
                and hint.expires > self._monotonic()
            ):
                if hint.route == await TASK_BINDING_WORKERS.run(
                    self._embeddings.document_batch_route
                ):
                    limit = min(limit, hint.limit)
                else:
                    self._batch_hint = None
            batch = await self._index.pending_texts(limit=limit)
            self._require_current_pass(totals.revision)
            if not batch:
                break
            if not started:
                started = True
                self._state = "indexing"
                counts = await self._index.counts()
                self._log_info(
                    "Started Recall indexing (waiting=%d provider=%s model=%s)",
                    counts.waiting,
                    binding.provider_id,
                    binding.model_id,
                )
                await self._publish(force=True)
                self._pace_started = self._monotonic()
            outcome = _BatchOutcome()
            try:
                header = await self._embed(binding, header, batch, outcome, totals)
                self._require_current_pass(totals.revision)
                if outcome.rejected:
                    if not outcome.embedded and len(batch) > 1 and outcome.unconfirmed_rejection:
                        # Unexplained failures of every singleton can indicate a
                        # bad request shape. Confirmed input overflows can be skipped.
                        rejection = outcome.unconfirmed_rejection
                        raise _HaltError(_Classified("configuration", rejection.failure))
                    async with self._rebuild_lock:
                        self._require_current_pass(totals.revision)
                        if not await self._index.record_skipped(
                            header, outcome.rejected, at=self._clock(), binding=binding
                        ):
                            raise SpaceMovedError()
                    totals.skipped += len(outcome.rejected)
                elif outcome.largest_request < len(batch) and len(outcome.routes) == 1:
                    # All texts from the rejected batch succeeded on the very same endpoint/account.
                    route = next(iter(outcome.routes))
                    if route is not None:
                        self._batch_hint = _BatchHint(
                            binding, route, outcome.largest_request, self._monotonic() + 86400
                        )
            except SpaceMovedError:
                totals.moved_space()
                header = await self._pinned(binding)
                continue
            finally:
                totals.embedded += outcome.embedded
                totals.usage = totals.usage.combined(outcome.usage)
            self._require_current_pass(totals.revision)
            self._pace_texts += outcome.embedded + len(outcome.rejected)
            self._recovered()
            self._debug(
                "Embedded Recall Passage batch (texts=%d embedded=%d skipped=%d requests=%d)",
                len(batch),
                outcome.embedded,
                len(outcome.rejected),
                outcome.usage.requests,
            )
            await self._publish()
        self._state = "idle"
        if not self._enabled or self._closed:
            return
        if started or not self._completed_once:
            async with self._rebuild_lock:
                self._require_current_pass(totals.revision)
                await self._index.mark_completed(self._clock())
                self._completed_once = True
        if started:
            self._log_info(
                "Indexed Recall Passages (embedded=%d skipped=%d duration_ms=%d requests=%d "
                "input_tokens=%d cost=%.6g)",
                totals.embedded,
                totals.skipped,
                round((self._monotonic() - started_at) * 1000),
                totals.usage.requests,
                totals.usage.input_tokens,
                totals.usage.cost,
            )

    async def _pinned(self, binding: VectorHeader) -> VectorHeader | None:
        """The pinned header when it belongs to the binding's space."""
        stored = await self._index.read_header()
        if stored is not None and not stored.same_space(binding):
            raise _RestartError()
        return stored

    async def _enter_space(self, binding: VectorHeader, revision: int) -> VectorHeader | None:
        """The binding's pinned header; another space's vectors are dropped.

        Without this a binding change that leaves nothing waiting would keep
        the old space's vectors, which no search of the new space can use.
        """
        stored = await self._index.read_header()
        self._require_current_pass(revision)
        if stored is not None and stored.same_space(binding):
            return stored
        async with self._rebuild_lock:
            self._require_current_pass(revision)
            if stored is None:
                await self._index.clear_obsolete_provisional_skips(binding)
                return None
            try:
                if not await self._index.use_observed_space(None, stored):
                    return None
            except SpaceMovedError:
                return await self._pinned(binding)
            self._completed_once = False
        self._log_info(
            "Reset Recall Passage vectors (reason=%s)", space_change_reason(stored, binding)
        )
        return None

    def _require_current_pass(self, revision: int) -> None:
        if revision != self._pass_revision:
            raise _RestartError()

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
        self._require_current_pass(totals.revision)
        embeddings = self._embeddings
        if embeddings is None:
            raise _HaltError(_Classified("configuration", IndexFailure.of("embedding_unusable")))
        try:
            result = await embeddings.embed(
                [text for _text_hash, text in items], purpose="document"
            )
        except EmbeddingError as error:
            self._require_current_pass(totals.revision)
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
        self._require_current_pass(totals.revision)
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
        async with self._rebuild_lock:
            self._require_current_pass(totals.revision)
            if header != resolved:
                if await self._index.use_observed_space(resolved, header):
                    if header is not None:
                        totals.moved_space()
                    self._log_info(
                        "Pinned Recall embedding space "
                        "(provider=%s model=%s dimension=%d reason=%s)",
                        resolved.provider_id,
                        resolved.response_model_id or resolved.model_id,
                        resolved.dimension,
                        space_change_reason(header, resolved),
                    )
                # Keep the physical generation for the next batch, including
                # a pin made by a concurrent query in the same space.
                header = await self._index.read_header()
                if header is None or header != resolved:
                    raise SpaceMovedError()
            characters = sum(len(text) for _text_hash, text in items)
            self._require_current_pass(totals.revision)
            if not await self._index.store_vectors(
                header, vectors, usage=result.usage, characters=characters
            ):
                raise SpaceMovedError()
        outcome.routes.add(result.request_route)
        outcome.largest_request = max(outcome.largest_request, len(items))
        outcome.embedded += len(vectors)
        return header

    # -- Publishing --------------------------------------------------------------------

    async def _publish_state_change(self) -> None:
        if self._listeners and self._published != (self._enabled, self._state):
            await self._publish(force=True)

    async def _publish(self, *, force: bool = False) -> None:
        if not self._listeners:
            return
        now = self._monotonic()
        if not force and now - self._last_publish < STATUS_INTERVAL_S:
            return
        self._last_publish = now
        self._published = (self._enabled, self._state)
        try:
            status = await self.status()
        except Exception as error:
            if self._conditions.started("status", type(error).__name__):
                self._log_warning(
                    "Could not publish Recall index status (error=%s)", type(error).__name__
                )
            return
        if self._conditions.ended("status"):
            self._log_info("Restored Recall index status publication")
        for listener in list(self._listeners):
            try:
                listener(status)
            except Exception as error:
                self._log_warning("Recall index status listener failed: %s", error)

    # -- Logging -----------------------------------------------------------------------

    def _warn_index_failure(self, error: BaseException) -> None:
        if self._conditions.started("index", type(error).__name__):
            self._log_warning("Recall Passage index failed (error=%s)", error)

    def _log_info(self, message: str, *args: object) -> None:
        if self.logger is not None and hasattr(self.logger, "info"):
            self.logger.info(message, *args)

    def _log_warning(self, message: str, *args: object) -> None:
        if self.logger is not None and hasattr(self.logger, "warning"):
            self.logger.warning(message, *args)

    def _debug(self, message: str, *args: object) -> None:
        if self.logger is not None and hasattr(self.logger, "debug"):
            self.logger.debug(message, *args)


def _index_scopes(sessions: ChatSessionManager) -> dict[tuple[str | None, str], RecallScope]:
    """Every Recall-visible live Session as refresh candidates, by ``(project_id, agent_id)``.

    Hidden Sessions count as gone, so the catalog prunes any it still holds,
    and a scope without a Recall-visible Session is evicted. Blocking.
    """
    admitted = recall_visibilities(include_subagents=True)
    candidates: dict[tuple[str | None, str], dict[str, tuple[str, int]]] = {}
    creation_orders: dict[tuple[str | None, str], dict[str, int]] = {}
    for revision in sessions.list_all_history_revisions():
        if revision.recall_visibility not in admitted:
            continue
        address = revision.address
        scope = (address.project_id, address.agent_id)
        candidates.setdefault(scope, {})[address.session_id] = (
            revision.generation_id,
            revision.history_revision,
        )
        creation_orders.setdefault(scope, {})[address.session_id] = revision.creation_order
    return {
        scope: RecallScope(
            live_session_ids=frozenset(versions),
            candidates=versions,
            snapshot_id="",
            creation_orders=creation_orders[scope],
        )
        for scope, versions in candidates.items()
    }


def _classify(error: BaseException, *, local: bool = False) -> _Classified:
    """Sort an embedding failure into transient, permanent or configuration.

    A *local* embedding Model fails as not installed, as a text over its input
    limit, or as its engine failing; it has no provider to retry.
    """
    if local and isinstance(error, EmbeddingConfigurationError):
        return _Classified("configuration", IndexFailure.of("local_model_missing"))
    if isinstance(error, EmbeddingConfigurationError | EmbeddingUnsupportedTargetError):
        return _Classified("configuration", IndexFailure.of("embedding_unusable"))
    if local:
        if isinstance(error, EmbeddingInputTooLongError):
            return _Classified("permanent", IndexFailure.of("context_overflow"))
        return _Classified("configuration", IndexFailure.of("local_engine_failed"))
    cause = error.__cause__ if error.__cause__ is not None else error
    status = getattr(cause, "status_code", None)
    if isinstance(cause, ProviderAuthError) or status in (401, 403):
        return _Classified("configuration", IndexFailure.of("provider_auth"))
    if getattr(cause, "retryable", False):
        retry_after = getattr(cause, "retry_after", None)
        code = "provider_rate_limited" if status == 429 else "provider_unavailable"
        return _Classified(
            "transient",
            IndexFailure.of(code),
            retry_after=float(retry_after) if isinstance(retry_after, int | float) else None,
        )
    if (
        isinstance(error, EmbeddingInputTooLongError)
        or isinstance(cause, ProviderContextOverflowError)
        or (status in {None, 400, 422} and _is_context_overflow(error))
    ):
        return _Classified("permanent", IndexFailure.of("context_overflow"))
    if status in (400, 413, 422):
        return _Classified("permanent", IndexFailure.of("provider_rejected"))
    if status == 404:
        return _Classified("configuration", IndexFailure.of("embedding_model_unavailable"))
    return _Classified("configuration", IndexFailure.of("embedding_failed"))


def _is_context_overflow(error: BaseException) -> bool:
    """Recognize the older OpenRouter input-limit diagnostic without a structured error code."""
    return bool(
        re.search(
            r"this model's maximum context length is [0-9]+ tokens\.\s*\(parameter=input_tokens\)",
            str(error),
            re.IGNORECASE,
        )
    )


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


__all__ = [
    "BATCH_SIZE",
    "IndexFailure",
    "IndexState",
    "IndexStatus",
    "SemanticIndexer",
]
