"""SessionStore catalog reads in one canonical snapshot per request."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from core.sessions import (
    _store_catalog,
    _store_change_stats,
    _store_external_notes,
    _store_links,
    _store_queries,
    _store_values,
    _store_visibility,
)
from core.sessions._store_transactions import _StoreTransactions
from core.sessions._types import (
    SUBAGENT_PARENT_META_KEY,
    JsonObject,
    SessionAddress,
    SessionDescriptorSource,
    SessionHistoryRevision,
)

if TYPE_CHECKING:
    from core.sessions._types import (
        SessionListCursor,
        SessionListFilters,
        SessionListPage,
        SessionProjectGrouping,
        SubagentLinkSnapshot,
    )


class _CatalogReads(_StoreTransactions):
    """Select addresses, links, descriptors and list pages on the store read pool."""

    def exists(self, address: SessionAddress) -> bool:
        return self._read(lambda connection: _store_catalog.exists(connection, address))

    def fixed_live_session(self, agent_id: str, incarnation: str) -> tuple[str, str] | None:
        def read(connection: sqlite3.Connection) -> tuple[str, str] | None:
            row = connection.execute(
                """SELECT session_id, generation_id FROM sessions
                   INDEXED BY sessions_live_assistant_owner
                   WHERE state = 'live' AND project_id = '' AND agent_id = ?
                     AND json_extract(metadata_json, '$.live_assistant_owner') IS NOT NULL
                     AND json_extract(metadata_json, '$.live_assistant_owner') = ?
                   ORDER BY session_key DESC LIMIT 1""",
                (agent_id, incarnation),
            ).fetchone()
            return (str(row["session_id"]), str(row["generation_id"])) if row else None

        return self._read(read)

    def recent_voice_sessions(
        self, work_generation_id: str, *, limit: int
    ) -> list[tuple[SessionAddress, str]]:
        from core.agents import LIVE_VOICE_AGENT_ID

        def read(connection: sqlite3.Connection) -> list[tuple[SessionAddress, str]]:
            # Filter before the limit in Session-list order. A fork can have
            # the same metadata but cannot inherit the voice generation.
            rows = connection.execute(
                f"""SELECT s.project_id, s.agent_id, s.session_id, s.generation_id
                    FROM sessions AS s
                    WHERE s.state = 'live' AND s.project_id = '' AND s.agent_id = ?
                      AND json_extract(s.metadata_json, '$.live_work_session.generation_id') = ?
                      AND json_extract(s.metadata_json, '$.live_work_session.voice_generation_id')
                          = s.generation_id
                      AND {_store_visibility._session_list_listable_sql()}
                    ORDER BY s.last_activity_at DESC, s.session_id LIMIT ?""",
                (LIVE_VOICE_AGENT_ID, work_generation_id, limit),
            )
            return [(_store_values._address(row), str(row["generation_id"])) for row in rows]

        return self._read(read)

    def personal_chat_title_matches(
        self, matches: Callable[[str], bool], excluded_agent_ids: Sequence[str]
    ) -> list[tuple[SessionAddress, str]]:
        def read(connection: sqlite3.Connection) -> list[tuple[SessionAddress, str]]:
            # Unicode case folding is a caller concern. Stream just the titles
            # and pins from one snapshot, without list summaries or History.
            rows = connection.execute(
                f"""SELECT s.project_id, s.agent_id, s.session_id, s.generation_id,
                           COALESCE(NULLIF(s.title, ''), s.auto_title) AS display_title
                    FROM sessions AS s
                    WHERE s.state = 'live' AND (s.title IS NOT NULL OR s.auto_title IS NOT NULL)
                      AND (s.project_id <> '' OR s.agent_id NOT IN (SELECT value FROM json_each(?)))
                      AND s.ssh_directory_json IS NULL
                      AND NOT {_store_catalog.ARCHIVED_WORKING_PROJECT}
                      AND {_store_visibility._session_list_listable_sql()}
                      AND {_store_visibility._PERSONAL_CHAT_SQL}""",
                (_store_values._json_list(excluded_agent_ids),),
            )
            found = []
            for row in rows:
                if row["display_title"] and matches(row["display_title"]):
                    found.append((_store_values._address(row), str(row["generation_id"])))
                    if len(found) == 2:
                        break
            return found

        return self._read(read)

    def generation_address(self, generation_id: str) -> SessionAddress | None:
        return self._read(
            lambda connection: _store_external_notes.generation_address(connection, generation_id)
        )

    def generation_scope(self, generation_id: str) -> tuple[SessionAddress, bool] | None:
        """Read the address and its parent link in one generation-bound snapshot."""

        def read(connection: sqlite3.Connection) -> tuple[SessionAddress, bool] | None:
            address = _store_external_notes.generation_address(connection, generation_id)
            if address is None:
                return None
            parent = _store_catalog.metadata_value(connection, address, SUBAGENT_PARENT_META_KEY)
            return address, isinstance(parent, dict)

        return self._read(read)

    def existing_addresses(
        self, addresses: Sequence[SessionAddress], *, personal_only: bool = False
    ) -> set[SessionAddress]:
        return self._read(
            lambda connection: _store_catalog.existing_addresses(
                connection, addresses, personal_only=personal_only
            )
        )

    def subagent_children(self, parent: SessionAddress) -> list[SessionAddress]:
        return self._read(lambda connection: _store_links.subagent_children(connection, parent))

    def subagent_child_links(
        self, parents: Sequence[SessionAddress], *, strict: bool
    ) -> dict[SessionAddress, dict[SessionAddress, SubagentLinkSnapshot]]:
        return self._read(
            lambda connection: _store_links.subagent_child_links(connection, parents, strict=strict)
        )

    def subagent_parents(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, SessionAddress]:
        return self._read(lambda connection: _store_links.subagent_parents(connection, addresses))

    def subagent_links_metadata(
        self, addresses: Sequence[SessionAddress], *, strict: bool = False
    ) -> dict[SessionAddress, SubagentLinkSnapshot]:
        return self._read(
            lambda connection: _store_links.subagent_links_metadata(
                connection, addresses, strict=strict
            )
        )

    def subagent_session(self, subagent_id: str) -> SessionAddress | None:
        return self._read(lambda connection: _store_links.subagent_session(connection, subagent_id))

    def subagent_link_metadata(self, address: SessionAddress) -> SubagentLinkSnapshot | None:
        return self._read(
            lambda connection: _store_links.subagent_link_metadata(connection, address)
        )

    def live_addresses_with_metadata_field(
        self, key: str, field: str, value: str
    ) -> dict[SessionAddress, str]:
        return self._read(
            lambda connection: _store_catalog.live_addresses_with_metadata_field(
                connection, key, field, value
            )
        )

    def descriptor_sources(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, SessionDescriptorSource]:
        return self._read_decoded(
            lambda connection: _store_catalog.descriptor_sources(connection, addresses)
        )

    def list_addresses(
        self,
        *,
        project_id: str | None = None,
        agent_id: str | None = None,
        include_all_scopes: bool = False,
        exclude_owner_managed: bool = False,
    ) -> list[SessionAddress]:
        return self._read(
            lambda connection: _store_catalog.list_addresses(
                connection,
                project_id=project_id,
                agent_id=agent_id,
                include_all_scopes=include_all_scopes,
                exclude_owner_managed=exclude_owner_managed,
            )
        )

    def is_expired_ephemeral(self, address: SessionAddress, before: str) -> bool:
        return self._read(
            lambda connection: _store_catalog.is_expired_ephemeral(connection, address, before)
        )

    def expired_ephemeral_addresses(
        self, before: str, limit: int, offset: int = 0
    ) -> list[SessionAddress]:
        return self._read(
            lambda connection: _store_catalog.expired_ephemeral_addresses(
                connection, before, limit, offset
            )
        )

    def list_agent_ids(
        self, project_id: str | None, *, exclude_owner_managed: bool = False
    ) -> list[str]:
        return self._read(
            lambda connection: _store_catalog.list_agent_ids(
                connection, project_id, exclude_owner_managed=exclude_owner_managed
            )
        )

    def list_summaries(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        metadata_keys: Sequence[str] = (),
    ) -> list[JsonObject]:
        return self._read_decoded(
            lambda connection: _store_queries.list_summaries(
                connection, project_id, agent_id, metadata_keys=metadata_keys
            )
        )

    def list_summaries_page(
        self,
        scopes: Sequence[tuple[str | None, str]] | None,
        *,
        limit: int,
        cursor: SessionListCursor | None,
        filters: SessionListFilters,
        required_address: SessionAddress | None,
    ) -> SessionListPage:
        return self._read_decoded(
            lambda connection: _store_queries.list_summaries_page(
                connection,
                scopes,
                limit=limit,
                cursor=cursor,
                filters=filters,
                required_address=required_address,
            )
        )

    def list_project_groups(
        self,
        grouping: SessionProjectGrouping,
        *,
        limit: int,
        filters: SessionListFilters,
    ) -> dict[str | None, SessionListPage]:
        return self._read_decoded(
            lambda connection: _store_queries.list_project_groups(
                connection, grouping, limit=limit, filters=filters
            )
        )

    def list_project_page(
        self,
        grouping: SessionProjectGrouping,
        project_id: str | None,
        *,
        limit: int,
        cursor: SessionListCursor | None,
        filters: SessionListFilters,
    ) -> SessionListPage:
        return self._read_decoded(
            lambda connection: _store_queries.list_project_page(
                connection, grouping, project_id, limit=limit, cursor=cursor, filters=filters
            )
        )

    def summary(
        self,
        address: SessionAddress,
        *,
        metadata_keys: Sequence[str] = (),
        filters: SessionListFilters | None = None,
    ) -> JsonObject | None:
        return self._read_decoded(
            lambda connection: _store_queries.summary(
                connection, address, metadata_keys=metadata_keys, filters=filters
            )
        )

    def change_stats(
        self,
        address: SessionAddress,
        merged: Sequence[SessionAddress] = (),
        *,
        include_files: bool = True,
        cursor: str | None = None,
    ) -> JsonObject | None:
        """Read the Session's totals and optional file details in one snapshot."""
        return self._read(
            lambda connection: _store_change_stats.session_change_stats(
                connection, address, merged, include_files=include_files, cursor=cursor
            )
        )

    def list_completion_activity(
        self, scopes: Sequence[tuple[str | None, str]]
    ) -> dict[tuple[str | None, str], list[JsonObject]]:
        return self._read(
            lambda connection: _store_queries.list_completion_activity(connection, scopes)
        )

    def list_history_revisions(
        self, project_id: str | None, agent_id: str
    ) -> list[SessionHistoryRevision]:
        return self._read(
            lambda connection: _store_catalog.list_history_revisions(
                connection, project_id, agent_id
            )
        )

    def list_all_history_revisions(self) -> list[SessionHistoryRevision]:
        return self._read_decoded(_store_catalog.list_all_history_revisions)

    def list_history_versions(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, tuple[str, int]]:
        return self._read(
            lambda connection: _store_catalog.list_history_versions(connection, addresses)
        )

    def addresses_by_id(self, session_id: str) -> list[SessionAddress]:
        """Find live exact-id matches without guessing an Agent."""
        return self._read(
            lambda connection: [
                _store_values._address(row)
                for row in connection.execute(
                    "SELECT project_id, agent_id, session_id FROM sessions "
                    "WHERE state = 'live' AND session_id = ? ORDER BY project_id, agent_id",
                    (session_id,),
                )
            ]
        )
