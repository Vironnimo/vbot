"""One Session search specification shared by service, store and query execution."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property

from core.sessions._types import SessionSearchOrder
from core.sessions.search_content import LiteralSearchQuery
from core.utils.timestamps import canonical_timestamp


@dataclass(frozen=True)
class SessionSearchRequest:
    """Normalize and match one bounded search without depending on database state."""

    query: str
    project_id: str | None
    agent_id: str | None
    session_id: str | None = None
    match_mode: str = "all_terms"
    order: SessionSearchOrder = "relevance"
    limit: int = 1_000
    roles: Sequence[str] | None = None
    since: str | None = None
    until: str | None = None
    excluded_session_ids: Sequence[str] = ()
    include_subagents: bool = False
    use_fts: bool = True
    timeline_only: bool = False
    include_inherited: bool = True
    with_agent_revisions: bool = False
    page_timeline: bool = False
    before_candidate: tuple[str, int] | None = None
    end_sequence: int | None = None

    def __post_init__(self) -> None:
        if (
            self.page_timeline or self.before_candidate is not None or self.end_sequence is not None
        ) and not (self.timeline_only and self.order == "newest" and self.page_timeline):
            raise ValueError("Candidate paging requires a newest-first timeline search")
        if self.with_agent_revisions and self.agent_id is None:
            raise ValueError("A search with Session revisions requires an Agent")
        if self.timeline_only and not (self.agent_id and self.session_id):
            raise ValueError("Timeline search requires an exact Session address")
        if not self.include_inherited and not self.timeline_only:
            raise ValueError("Excluding inherited history requires a timeline search")

    @cached_property
    def literal_query(self) -> LiteralSearchQuery:
        return LiteralSearchQuery(self.query, self.match_mode)

    @cached_property
    def timeline_index_query(self) -> LiteralSearchQuery:
        # Timeline queries match substrings even for short terms. For an OR,
        # an unindexable alternative therefore requires a scan of this Session.
        words = self.literal_query.compact.casefold().split()
        anchors = [term for term in words if len(term) >= 3]
        if self.match_mode == "any_term" and len(anchors) != len(words):
            anchors = []
        return LiteralSearchQuery(" ".join(anchors), self.match_mode)

    @property
    def empty(self) -> bool:
        return (
            not self.literal_query.compact
            or self.limit <= 0
            or (self.roles is not None and not self.roles)
        )

    @property
    def tool_inclusive(self) -> bool:
        return self.roles is None or "tool" in self.roles

    def since_timestamp(self) -> str | None:
        return None if self.since is None else canonical_timestamp(self.since)

    def until_timestamp(self) -> str | None:
        return None if self.until is None else canonical_timestamp(self.until)
