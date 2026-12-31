"""Session service lookups, lists, revision snapshots and search."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Sequence
from typing import Literal

from core.sessions._metadata import _validate_session_id
from core.sessions._search_request import SessionSearchRequest
from core.sessions._types import (
    JsonObject,
    OwnedSessionSummary,
    SessionAddress,
    SessionConversationPage,
    SessionDescriptorSource,
    SessionHistoryRevision,
    SessionListCursor,
    SessionListFilters,
    SessionListPage,
    SessionProjectGrouping,
    SessionRunRecord,
    SessionSearchOrder,
    SessionSearchResult,
    SubagentLinkSnapshot,
)
from core.sessions.errors import FtsHealth
from core.sessions.session import ChatSession
from core.sessions.store import SessionStore


class _SessionCatalog:
    """Read the live Session catalog and its history projections."""

    _store: SessionStore

    def exists(self, address: SessionAddress) -> bool:
        _validate_session_id(address.session_id)
        return self._store.exists(address)

    def existing_addresses(
        self, addresses: Sequence[SessionAddress], *, personal_only: bool = False
    ) -> set[SessionAddress]:
        """Return live addresses, optionally limited to personal Chat landing targets."""
        return self._store.existing_addresses(addresses, personal_only=personal_only)

    def subagent_children(self, parent: SessionAddress) -> list[SessionAddress]:
        """Return the live Sub-Agent Sessions linked to *parent*, oldest first."""
        return self._store.subagent_children(parent)

    def subagent_child_links(
        self, parents: Sequence[SessionAddress], *, strict: bool
    ) -> dict[SessionAddress, dict[SessionAddress, SubagentLinkSnapshot]]:
        """Read generation-checked link metadata for one or more Parents' live children."""
        return self._store.subagent_child_links(parents, strict=strict)

    def subagent_parents(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, SessionAddress]:
        """Return generation-checked Parent addresses without decoding Session metadata."""
        return self._store.subagent_parents(addresses)

    def subagent_links_metadata(
        self, addresses: Sequence[SessionAddress], *, strict: bool = False
    ) -> dict[SessionAddress, SubagentLinkSnapshot]:
        """Read generation-checked metadata for the live links among these addresses."""
        return self._store.subagent_links_metadata(addresses, strict=strict)

    def subagent_session(self, subagent_id: str) -> SessionAddress | None:
        """Return the live Sub-Agent Session with this public Sub-Agent id, if any."""
        return self._store.subagent_session(subagent_id)

    def subagent_link_metadata(self, address: SessionAddress) -> SubagentLinkSnapshot | None:
        """Return a link snapshot unless its known Parent generation is no longer live.

        The link and Parent are read in one snapshot, and the generation is
        retained for later delivery admission. Canonical metadata stays unchanged;
        legacy links without provenance retain address-based lookup.
        """
        return self._store.subagent_link_metadata(address)

    def live_addresses_with_metadata_field(
        self, key: str, field: str, value: str
    ) -> dict[SessionAddress, str]:
        """Map each live address matching the metadata field to its generation."""
        return self._store.live_addresses_with_metadata_field(key, field, value)

    def descriptor_sources(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, SessionDescriptorSource]:
        """Load descriptor inputs, including Recall visibility, for many Sessions at once."""
        return self._store.descriptor_sources(addresses)

    def list(self, agent_id: str, project_id: str | None = None) -> list[ChatSession]:
        return [
            ChatSession(self._store, address)
            for address in self._store.list_addresses(project_id=project_id, agent_id=agent_id)
        ]

    def list_addresses(
        self,
        project_id: str | None = None,
        *,
        agent_id: str | None = None,
        exclude_owner_managed: bool = False,
    ) -> builtins.list[SessionAddress]:
        """List live addresses in one scope or one Agent, optionally without Extension ones."""
        return self._store.list_addresses(
            project_id=project_id,
            agent_id=agent_id,
            exclude_owner_managed=exclude_owner_managed,
        )

    def is_expired_ephemeral(self, address: SessionAddress, before: str) -> bool:
        """Recheck a live Ephemeral Session immediately before expiry cleanup."""
        return self._store.is_expired_ephemeral(address, before)

    def expired_ephemeral_addresses(
        self, before: str, *, limit: int, offset: int = 0
    ) -> builtins.list[SessionAddress]:
        """Live Ephemeral Sessions whose last activity is older than *before*.

        *before* is a canonical UTC timestamp; at most *limit* addresses, least
        recently active first.
        """
        return self._store.expired_ephemeral_addresses(before, limit, offset)

    def generation_address(self, generation_id: str) -> SessionAddress | None:
        """Find the live address of the same generation after a move or Agent rename."""
        return self._store.generation_address(generation_id)

    def fixed_live_session(self, agent_id: str, incarnation: str) -> tuple[str, str] | None:
        """Return the fixed Live work Session id and generation for this Identity Agent."""
        return self._store.fixed_live_session(agent_id, incarnation)

    def recent_voice_sessions(
        self, work_generation_id: str, *, limit: int
    ) -> builtins.list[tuple[SessionAddress, str]]:
        """Find Live call candidates. The caller must verify the entire link before use."""
        if limit < 1:
            raise ValueError("Session limit must be positive")
        return self._store.recent_voice_sessions(work_generation_id, limit=limit)

    def personal_chat_title_matches(
        self,
        matches: Callable[[str], bool],
        *,
        excluded_agent_ids: Sequence[str],
    ) -> builtins.list[tuple[SessionAddress, str]]:
        """Identify a personal chat by title, stopping at the second match.

        The predicate must be a pure text comparison. Excluded Agent ids refer
        to Identity Agents only, preserving Project Agents with the same id.
        """
        return self._store.personal_chat_title_matches(matches, excluded_agent_ids)

    def generation_scope(self, generation_id: str) -> tuple[SessionAddress, bool] | None:
        """Return the address and Sub-Agent status for this live generation."""
        return self._store.generation_scope(generation_id)

    def list_agent_ids(
        self, project_id: str | None = None, *, exclude_owner_managed: bool = False
    ) -> builtins.list[str]:
        """Return each Agent id owning a live Session in one scope, in one indexed read."""
        return self._store.list_agent_ids(project_id, exclude_owner_managed=exclude_owner_managed)

    def newest_session_id(self, agent_id: str, project_id: str | None = None) -> str | None:
        """Return the most recently active personal Chat Session for automatic selection."""
        page = self.list_summaries_page(
            [(project_id, agent_id)],
            limit=1,
            filters=SessionListFilters(
                include_subagents=False,
                include_memory_reflections=False,
                include_skill_reflections=False,
                include_cron=False,
                include_channels=False,
            ),
        )
        return str(page.sessions[0]["id"]) if page.sessions else None

    def list_summaries(
        self,
        agent_id: str,
        project_id: str | None = None,
        *,
        metadata_keys: Sequence[str] = (),
    ) -> builtins.list[JsonObject]:
        """Return normalized Session-list fields without open-ended metadata."""
        return self._store.list_summaries(project_id, agent_id, metadata_keys=metadata_keys)

    def list_summaries_page(
        self,
        scopes: Sequence[tuple[str | None, str]] | None,
        *,
        limit: int,
        cursor: SessionListCursor | None = None,
        filters: SessionListFilters | None = None,
        required_address: SessionAddress | None = None,
    ) -> SessionListPage:
        """Return a bounded Session-list read model without open-ended metadata.

        A live ``required_address`` within ``scopes`` joins the page even when
        the filters hide it.
        """
        return self._store.list_summaries_page(
            scopes,
            limit=limit,
            cursor=cursor,
            filters=filters or SessionListFilters(),
            required_address=required_address,
        )

    def list_project_groups(
        self,
        grouping: SessionProjectGrouping,
        *,
        limit: int,
        filters: SessionListFilters | None = None,
    ) -> dict[str | None, SessionListPage]:
        """Return the newest ``limit`` Sessions of every Agent per Working Project group.

        Every Project of ``grouping`` and the ``None`` group (Sessions working
        in no registered Project) get a page with its total count and cursor,
        also when empty; ``list_project_page`` continues a group.
        """
        return self._store.list_project_groups(
            grouping, limit=limit, filters=filters or SessionListFilters()
        )

    def list_project_page(
        self,
        grouping: SessionProjectGrouping,
        project_id: str | None,
        *,
        limit: int,
        cursor: SessionListCursor | None = None,
        filters: SessionListFilters | None = None,
    ) -> SessionListPage:
        """Return one keyset page of one Working Project group of ``grouping``."""
        return self._store.list_project_page(
            grouping,
            project_id,
            limit=limit,
            cursor=cursor,
            filters=filters or SessionListFilters(),
        )

    def summary(
        self,
        address: SessionAddress,
        *,
        metadata_keys: Sequence[str] = (),
        filters: SessionListFilters | None = None,
    ) -> JsonObject | None:
        """Read one live Session's list row by exact address; ``None`` if absent."""
        return self._store.summary(address, metadata_keys=metadata_keys, filters=filters)

    def change_stats(
        self,
        address: SessionAddress,
        *,
        merged: Sequence[SessionAddress] = (),
        include_files: bool = True,
        cursor: str | None = None,
    ) -> JsonObject | None:
        """Return change totals across the Session's own Runs, or None if empty.

        Include a page of per-path counts by default, or just the number of
        available paths with ``include_files=False``. Continue with the returned
        ``next_cursor`` when present. Live Sessions in *merged* (such as
        Sub-Agents) contribute their own Runs.
        """
        return self._store.change_stats(address, merged, include_files=include_files, cursor=cursor)

    def list_completion_activity(
        self, scopes: Sequence[tuple[str | None, str]]
    ) -> dict[tuple[str | None, str], builtins.list[JsonObject]]:
        """Map every ``(project_id, agent_id)`` scope to its live Sessions with a completion."""
        return self._store.list_completion_activity(scopes)

    def list_history_revisions(
        self, agent_id: str, project_id: str | None = None
    ) -> builtins.list[SessionHistoryRevision]:
        """Return every live Session version of one scope with its Recall visibility."""
        return self._store.list_history_revisions(project_id, agent_id)

    def list_all_history_revisions(self) -> builtins.list[SessionHistoryRevision]:
        """Return every live Session version of every scope with its Recall visibility.

        One read, ordered by scope and Session id: a projection that follows
        every scope compares its freshness stamps without a read per scope.
        """
        return self._store.list_all_history_revisions()

    def list_history_versions(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, tuple[str, int]]:
        """Batched generation/revision lookup for derived-projection freshness."""
        return self._store.list_history_versions(addresses)

    def addresses_by_id(self, session_id: str) -> builtins.list[SessionAddress]:
        """Find all live Sessions with this exact id, across Agent scopes."""
        return self._store.addresses_by_id(session_id)

    def inspection_page(
        self,
        address: SessionAddress,
        *,
        summary: bool = False,
        limit: int = 20,
        cursor: JsonObject | None = None,
        run_id: str | None = None,
        entry: int | None = None,
        offset: int = 0,
    ) -> JsonObject:
        """Read transcript/summary data without loading unbounded history."""
        return self._store.inspection_page(
            address,
            summary=summary,
            limit=limit,
            cursor=cursor,
            run_id=run_id,
            entry=entry,
            offset=offset,
        )

    def conversation_page(
        self,
        address: SessionAddress,
        *,
        expected_generation_id: str,
        limit: int = 8,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
        max_text_chars: int = 2000,
        include_peer_messages: bool = True,
        full_text_bytes: int | None = None,
        include_latest_user: bool = True,
    ) -> SessionConversationPage:
        """Read current conversation text without hydrating Tool history.

        With full_text_bytes, return the selected messages and requested task
        whole or raise SessionPageTooLargeError. Ingress provenance stays bounded.
        """
        return self._store.conversation_page(
            address,
            expected_generation_id=expected_generation_id,
            limit=limit,
            before_sequence=before_sequence,
            after_sequence=after_sequence,
            max_text_chars=max_text_chars,
            include_peer_messages=include_peer_messages,
            full_text_bytes=full_text_bytes,
            include_latest_user=include_latest_user,
        )

    def running_run_records(self) -> dict[tuple[str, int], builtins.list[SessionRunRecord]]:
        """Return each live Session's own running Runs by generation and history revision."""
        return self._store.running_run_records()

    def latest_finished_run_records(
        self, generation_ids: Sequence[str]
    ) -> dict[str, SessionRunRecord]:
        """Return the latest settled own Run of each requested live Session generation."""
        return self._store.latest_finished_run_records(generation_ids) if generation_ids else {}

    def list_statistics_sessions(
        self, *, include_skills: bool = False, addresses: Sequence[SessionAddress] | None = None
    ) -> tuple[builtins.list[JsonObject], builtins.list[OwnedSessionSummary]]:
        """Return live Sessions with labels and history versions, optionally by exact address."""
        return self._store.execution.statistics_sessions(
            include_skills=include_skills, addresses=addresses
        )

    def is_fts_available(self) -> bool:
        return self._store.is_fts_available()

    def fts_health(self) -> FtsHealth:
        return self._store.fts_health()

    def recall_context(
        self,
        address: SessionAddress,
        message_id: str,
        *,
        expected_generation_id: str | None = None,
        message_index: int | None = None,
        include_source: bool | Literal["status"] = False,
        full_text_bytes: int | None = None,
    ) -> builtins.list[JsonObject]:
        """Return the bounded question/final-answer context for a past Message.

        A missing expected generation raises SessionNotFoundError even when
        the hit would have no neighbors.
        """
        return self._store.recall_context(
            address,
            message_id,
            expected_generation_id=expected_generation_id,
            message_index=message_index,
            include_source=include_source,
            full_text_bytes=full_text_bytes,
        )

    def search_messages(
        self,
        query: str,
        *,
        project_id: str | None,
        agent_id: str | None,
        session_id: str | None = None,
        match_mode: str = "all_terms",
        order: SessionSearchOrder = "relevance",
        limit: int = 1_000,
        roles: Sequence[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        excluded_times: Sequence[tuple[str, str]] = (),
        excluded_session_ids: Sequence[str] = (),
        include_subagents: bool = False,
        use_fts: bool = True,
        timeline_only: bool = False,
        include_inherited: bool = True,
        with_agent_revisions: bool = False,
        page_timeline: bool = False,
        before_candidate: tuple[str, int] | None = None,
        end_sequence: int | None = None,
    ) -> SessionSearchResult:
        """Return up to ``limit`` active Messages whose conversation text matches.

        Recall visibility applies unless searching the timeline of one exact
        live Session. Each candidate is checked literally (case-insensitive
        substring per ``match_mode``) before it counts, so results are exact
        and full when enough matches exist; a candidate budget marks longer
        searches incomplete. FTS supplies candidates by relevance or time;
        ``use_fts=False`` or an unavailable index scans by Message time.
        """
        return self._store.search_messages(
            SessionSearchRequest(
                query,
                project_id=project_id,
                agent_id=agent_id,
                session_id=session_id,
                match_mode=match_mode,
                order=order,
                limit=limit,
                roles=roles,
                since=since,
                until=until,
                excluded_times=excluded_times,
                excluded_session_ids=excluded_session_ids,
                include_subagents=include_subagents,
                use_fts=use_fts,
                timeline_only=timeline_only,
                include_inherited=include_inherited,
                with_agent_revisions=with_agent_revisions,
                page_timeline=page_timeline,
                before_candidate=before_candidate,
                end_sequence=end_sequence,
            )
        )
