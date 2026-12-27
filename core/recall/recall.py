"""Recall backend interfaces and registry."""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from core.sessions import ChatSessionManager

JsonObject = dict[str, Any]
RecallMatchMode = Literal["all_terms", "any_term", "phrase"]
RecallOrder = Literal["relevance", "newest", "oldest"]
RecallResultType = Literal["message", "passage", "backend_defined"]

RECALL_BACKEND_CANONICAL_SCAN = "canonical_scan"
RECALL_BACKEND_SQLITE_FTS = "sqlite_fts"
RECALL_BACKEND_VECTOR = "vector"
RECALL_BACKEND_HYBRID = "hybrid"
DEFAULT_RECALL_BACKEND = RECALL_BACKEND_SQLITE_FTS
# First-party backends that rank by embeddings and need the Passage vectors.
SEMANTIC_RECALL_BACKENDS = frozenset({RECALL_BACKEND_VECTOR, RECALL_BACKEND_HYBRID})
FIRST_PARTY_RECALL_BACKENDS = frozenset(
    {
        RECALL_BACKEND_SQLITE_FTS,
        RECALL_BACKEND_VECTOR,
        RECALL_BACKEND_HYBRID,
    }
)


class RecallSearchError(RuntimeError):
    """Expected search failure with a stable machine code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RecallSearchCapabilities:
    """Model-facing search behavior implemented by one Recall backend."""

    result_type: RecallResultType
    guidance: str
    tool_summary: str | None = None
    query_description: str | None = None
    match_argument: str | None = None
    match_modes: tuple[RecallMatchMode, ...] = ()
    order_modes: tuple[RecallOrder, ...] = ("relevance",)
    default_order: RecallOrder = "relevance"
    supports_roles: bool = False
    default_match: RecallMatchMode = "all_terms"


@dataclass(frozen=True)
class RecallSearchRequest:
    """Normalized query-only request for the Recall backend contract.

    Candidates are the scope's live Sessions whose Recall visibility the request
    admits: conversations, plus delegated Sub-Agent Sessions with
    ``include_subagents``. ``excluded_session_ids`` removes further Sessions,
    such as the current conversation.
    """

    agent_id: str
    project_id: str | None
    session_id: str | None
    query: str
    since: datetime | None
    until: datetime | None
    roles: tuple[str, ...]
    match_mode: RecallMatchMode
    order: RecallOrder
    offset: int
    limit: int
    snapshot_id: str | None = None
    excluded_session_ids: tuple[str, ...] = ()
    include_subagents: bool = False
    # Half-open UTC holes in the inclusive period, e.g. a rollback across midnight.
    excluded_times: tuple[tuple[datetime, datetime], ...] = ()


@dataclass(frozen=True)
class RecallSearchHit:
    """One ranked retrieval item before Tool-level excerpt fitting."""

    result_type: RecallResultType
    session_id: str
    message_id: str
    role: str
    timestamp: str
    text: str
    score: float
    passage_id: str | None = None
    start_message_id: str | None = None
    end_message_id: str | None = None
    end_timestamp: str | None = None
    match_start: int | None = None
    match_end: int | None = None
    sources: tuple[str, ...] = ()
    source_start: int = 0
    source_length: int | None = None
    message_index: int | None = None
    word_cuts: tuple[bool, bool] = (False, False)
    # Built-in backends identify the reported Session. Extensions can omit this.
    generation_id: str | None = None


@dataclass(frozen=True)
class RecallSearchPage:
    """A deterministic slice of one backend ranking."""

    hits: tuple[RecallSearchHit, ...]
    result_type: RecallResultType
    ranking: str
    snapshot_id: str
    has_more: bool
    total_candidate_sessions: int
    degraded: bool = False
    degradation_reason: str | None = None


@dataclass(frozen=True)
class RecallBackendContext:
    data_dir: Path
    sessions: ChatSessionManager
    logger: Any | None = None
    # The vector recall backend uses these to resolve the embedding binding
    # and look up the bound model's context window; both are optional so
    # the canonical/FTS backends keep working unchanged.
    embeddings: Any | None = None
    model_registry: Any | None = None


@runtime_checkable
class RecallBackend(Protocol):
    """Query contract implemented by every Recall backend."""

    def search_capabilities(self) -> RecallSearchCapabilities:
        """Describe the search controls and result unit this backend implements."""

    async def search_page(self, request: RecallSearchRequest) -> RecallSearchPage:
        """Return one deterministic page from the backend-native ranking."""


@runtime_checkable
class SupportsSessionRemoval(Protocol):
    """Optional backend capability: drop one session from an index the backend keeps.

    Recall is otherwise read-only (:class:`RecallBackend`). The Runtime evicts a
    deleted session from its shared Passage index itself; a backend that keeps
    a derived index of its own (an Extension backend) implements this so session
    deletion evicts the session there immediately instead of waiting for the
    backend's own reconcile. The runtime checks ``isinstance`` before calling,
    so a backend without removal simply falls back to self-healing rather than
    erroring.
    """

    async def remove_session(
        self, agent_id: str, session_id: str, project_id: str | None = None
    ) -> None:
        """Remove all index entries for one session in the given project scope."""


@runtime_checkable
class SupportsClose(Protocol):
    """Optional backend capability: release the resources a backend holds.

    Backends with a derived index hold its database open and may run
    background indexing. The runtime closes a backend it replaces or shuts
    down; a closed backend fails later searches.
    """

    async def aclose(self) -> None:
        """Stop background work, wait for it, and release held resources."""

    def close(self) -> None:
        """Release held resources without waiting; background work is cancelled."""


RecallBackendFactory = Callable[[RecallBackendContext], RecallBackend]


class RecallBackendRegistry:
    """Registry for first-party and extension-provided recall backends."""

    def __init__(self) -> None:
        self._factories: dict[str, RecallBackendFactory] = {}

    @classmethod
    def with_builtins(
        cls,
        *,
        passage_index: Any | None = None,
        on_waiting: Callable[[], None] | None = None,
    ) -> RecallBackendRegistry:
        """A registry of the first-party backends.

        ``passage_index`` is the one shared :class:`~core.recall.passage_index.PassageIndex`
        the ``vector`` and ``hybrid`` backends search, and ``on_waiting`` nudges
        document embedding when a search finds Passages without a vector.
        Without an index each such backend opens and owns its own.
        """
        from core.recall.hybrid import HybridRecallBackend
        from core.recall.sqlite_fts import SqliteFtsRecallBackend
        from core.recall.vector import VectorRecallBackend

        registry = cls()
        registry.register(RECALL_BACKEND_SQLITE_FTS, SqliteFtsRecallBackend)
        registry.register(
            RECALL_BACKEND_VECTOR,
            functools.partial(VectorRecallBackend, index=passage_index, on_waiting=on_waiting),
        )
        registry.register(
            RECALL_BACKEND_HYBRID,
            functools.partial(HybridRecallBackend, index=passage_index, on_waiting=on_waiting),
        )
        return registry

    def register(self, name: str, factory: RecallBackendFactory) -> None:
        normalized_name = name.strip()
        if not normalized_name or normalized_name != normalized_name.lower():
            raise ValueError("recall backend names must use lowercase snake_case")
        if normalized_name == RECALL_BACKEND_CANONICAL_SCAN:
            raise ValueError("canonical_scan is reserved for the internal fallback")
        if normalized_name in self._factories:
            raise ValueError(f"recall backend already registered: {normalized_name}")
        self._factories[normalized_name] = factory

    def create(self, name: str, context: RecallBackendContext) -> RecallBackend:
        try:
            factory = self._factories[name]
        except KeyError as error:
            raise KeyError(f"unknown recall backend: {name}") from error
        backend = factory(context)
        if (
            not isinstance(backend, RecallBackend)
            or not callable(backend.search_capabilities)
            or not callable(backend.search_page)
        ):
            raise ValueError(
                f"Recall backend {name!r} must implement search_capabilities and search_page"
            )
        if not isinstance(backend.search_capabilities(), RecallSearchCapabilities):
            raise ValueError(f"Recall backend {name!r} returned invalid search capabilities")
        return backend

    def names(self) -> list[str]:
        return sorted(self._factories)
