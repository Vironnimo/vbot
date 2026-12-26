"""SessionStore admission of indexed searches, coverage checks and canonical fallbacks."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from core.database import DatabaseError
from core.sessions import (
    _store_catalog,
    _store_fts,
    _store_search,
    _store_values,
)
from core.sessions._search_request import SessionSearchRequest
from core.sessions._store_transactions import _StoreTransactions
from core.sessions._types import (
    SessionAddress,
    SessionSearchResult,
    TimelineSearchView,
)
from core.sessions.errors import (
    FtsHealth,
    SessionPageCursorError,
    SessionStoreCorruptError,
)


class _SearchReads(_StoreTransactions):
    """Read a matching projection or use the canonical history snapshot."""

    def fts_health(self) -> FtsHealth:
        """Return operator-facing FTS state with explicit canonical coverage checks."""
        result = self._health.check(
            lambda: self._read(
                lambda connection: _store_fts.fts_health(
                    connection, self._index.path, self._index.history_id, verify_coverage=True
                )
            )
        )
        if result.state == "degraded" and result.generation is None:
            # The worker reopens under its lease. It repairs unreadable metadata
            # without discarding a healthy projection that has already replaced it.
            self._index.kick()
        elif result.generation is not None:
            trusted = self._health.trusts(result.generation)
            if result.state == "degraded" and not trusted:
                self._index.mark_damaged(result.generation)
            elif result.available and trusted:
                self._index.confirm(result.generation)
        return result

    def is_fts_available(self) -> bool:
        """Return cheap marker-backed availability; rebuild verification owns coverage scans."""
        try:
            health = self._read(
                lambda connection: _store_fts.fts_health(
                    connection, self._index.path, self._index.history_id
                )
            )
            return (
                health.available
                and self._health.trusts(health.generation)
                and self._index.trusts(health.generation)
            )
        except Exception:
            return False

    def reconcile_search(self) -> None:
        """Drain the disposable index to its current canonical revision."""
        self._index.reconcile()

    def search_index_view(
        self, connection: sqlite3.Connection
    ) -> _store_search.SearchIndexView | None:
        return self._index.view(connection, self._health.trusts)

    def search_messages(self, request: SessionSearchRequest) -> SessionSearchResult:
        def select(*, use_fts: bool, fallback_reason: str | None = None) -> SessionSearchResult:
            def read(connection: sqlite3.Connection) -> SessionSearchResult:
                selection = request
                view = None
                if request.page_timeline:
                    assert request.agent_id is not None and request.session_id is not None
                    address = SessionAddress(
                        request.project_id, request.agent_id, request.session_id
                    )
                    state = _store_values._require_live(connection, address)
                    end = (
                        state["next_seq"] if request.end_sequence is None else request.end_sequence
                    )
                    if not 0 <= end <= state["next_seq"]:
                        raise SessionPageCursorError(
                            "The Session history changed. Repeat the search without --cursor."
                        )
                    selection = replace(request, end_sequence=end)
                    view = TimelineSearchView(
                        state["generation_id"],
                        state["cursor_floor_seq"],
                        state["cursor_floor_revision"],
                        end,
                    )
                index = self.search_index_view(connection) if use_fts else None
                if use_fts and index is None:
                    self._index.kick()
                result = _store_search.search(
                    connection,
                    selection,
                    use_fts=request.use_fts and self._maintain_search,
                    index=index,
                    fallback_reason=fallback_reason
                    or ("fts_unavailable" if use_fts and index is None else None),
                )
                if view is not None:
                    result = replace(result, timeline_view=view)
                if not request.with_agent_revisions:
                    return result
                assert request.agent_id is not None
                revisions = _store_catalog.list_history_revisions(
                    connection, request.project_id, request.agent_id
                )
                return replace(result, agent_revisions=tuple(revisions))

            if use_fts:
                with self._database.read_with_attachment(
                    _store_search.SEARCH_INDEX_SCHEMA, self._index.path
                ) as connection:
                    return read(connection)
            return self._read(read)

        if not request.use_fts or not self._maintain_search:
            return select(use_fts=False)
        if not self._index.path.is_file():
            self._index.kick()
            return select(use_fts=False, fallback_reason="fts_unavailable")
        try:
            return select(use_fts=True)
        except SessionStoreCorruptError:
            raise
        except (sqlite3.Error, DatabaseError) as exc:
            if _store_fts.projection_failure(exc) == "rebuild":
                self._index.mark_damaged()
            else:
                self._index.kick()
            return select(use_fts=False, fallback_reason="fts_error")
