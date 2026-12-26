"""The Session store: typed reads and transactional writes on the Session database."""

from __future__ import annotations

import builtins
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatSessionError
from core.database import Database, DatabaseError, DatabaseUnavailableError, open_database
from core.database.snapshots import read_retained_snapshot_members
from core.secrets.store import SecretStore
from core.sessions import (
    _store_accessor_inputs,
    _store_archive,
    _store_attachments,
    _store_catalog,
    _store_change_stats,
    _store_context,
    _store_continuation,
    _store_conversation,
    _store_external_notes,
    _store_fts,
    _store_history,
    _store_inspection,
    _store_links,
    _store_metadata,
    _store_mutations,
    _store_operations,
    _store_prompts,
    _store_queries,
    _store_retarget,
    _store_run_history,
    _store_search,
    _store_timeline,
    _store_transfers,
    _store_usage,
    _store_values,
    _takeovers,
)
from core.sessions._archive_types import ArchiveEntryRef
from core.sessions._execution_store import TRANSCRIPT_WRITE_PATIENCE_S, SessionExecutionStore
from core.sessions._live_generations import LiveSessionGenerations
from core.sessions._search_events import source_state
from core.sessions._search_request import SessionSearchRequest
from core.sessions._store_compression import session_payload_sql_errors
from core.sessions._store_health import SessionHealth
from core.sessions._store_schema import session_database_spec
from core.sessions._types import (
    SUBAGENT_PARENT_META_KEY,
    JsonObject,
    SessionAddress,
    SessionChatHistorySnapshot,
    SessionConversationPage,
    SessionDescriptorSource,
    SessionHistoryRevision,
    SessionMessagePage,
    SessionSearchResult,
    TimelineSearchView,
)
from core.sessions.errors import (
    FtsHealth,
    SessionNotFoundError,
    SessionPageCursorError,
    SessionStoreCorruptError,
)
from core.utils.surrogates import replace_lone_surrogates

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.computers.ssh import SshDirectory
    from core.runs import RunContinuationSource
    from core.sessions._types import (
        PromptEpoch,
        PromptPinCandidate,
        PromptStateSnapshot,
        SeenSkillsUpdate,
        SessionIdentityReferenceUpdate,
        SessionListCursor,
        SessionListFilters,
        SessionListPage,
        SessionProjectGrouping,
        SessionReadBatch,
        SessionReadCursor,
        SessionRunRecord,
        SessionRunResult,
        SessionToolResultText,
        SessionWorkingProject,
        SubagentLinkSnapshot,
        ToolResultFacts,
    )
    from core.usage import RetainedUsageAttribution

# ruff: noqa: E501


WRITE_PATIENCE_S = 20.0


class SessionStore:
    """The canonical Session database, served by the shared database kernel.

    Opening goes through the kernel's canonical profile: marker authorization,
    identity and format checks, additive reconcile, automatic restore from a
    data snapshot. Search uses a disposable projection. Reads use pooled read
    transactions; writes run as whole ``BEGIN IMMEDIATE`` transactions, each
    one complete domain step.
    """

    def __init__(
        self, path: Path, *, secrets: SecretStore | None = None, maintain_search: bool = True
    ) -> None:
        self.execution = SessionExecutionStore(self)
        self.path = Path(path)
        self._secrets = secrets if secrets is not None else SecretStore(self.path.parent)
        self._health = SessionHealth(self.path)
        self._database = open_database(session_database_spec(self.path, health=self._health))
        self._index = _store_fts.SearchIndex(self._database, maintain=maintain_search)
        self._health.history_id = self._index.history_id
        self._maintain_search = maintain_search
        self._metadata_revision = 0
        self._metadata_revision_lock = threading.Lock()
        self._live_generations: LiveSessionGenerations | None = None
        self._index.kick()

    def live_generations(self) -> LiveSessionGenerations:
        """Initialize identities before the Runtime starts serving."""
        if self._live_generations is None:
            self._live_generations = self._database.write(LiveSessionGenerations)
        return self._live_generations

    @property
    def database(self) -> Database:
        """The kernel handle, for data snapshots, status and blocking-work offload."""
        return self._database

    @property
    def _writer(self) -> sqlite3.Connection:
        return self._database.writer

    @property
    def metadata_revision(self) -> int:
        """A process-local number that changes after every metadata write.

        It advances once a write transaction that rewrote any Session's
        metadata storage ends, committed or not, so an unchanged value proves
        that no Session's metadata changed in this process meanwhile. Read it
        before the metadata it validates.
        """
        return self._metadata_revision

    async def run_async[Decoded](
        self, function: Callable[..., Decoded], *arguments: Any, **keyword_arguments: Any
    ) -> Decoded:
        """Run blocking Session work on the database's bounded worker pool."""
        return await self._database.run_async(function, *arguments, **keyword_arguments)

    async def write_async[Decoded](
        self,
        function: Callable[..., Decoded],
        *arguments: Any,
        patience_s: float = WRITE_PATIENCE_S,
        **keyword_arguments: Any,
    ) -> Decoded:
        """Run the existing Session mutation, including commit hooks, on the writer."""
        return await self._database.run_writer_async(
            function, *arguments, patience_s=patience_s, **keyword_arguments
        )

    def _read[Decoded](self, select: Callable[[sqlite3.Connection], Decoded]) -> Decoded:
        with self._database.read() as connection, session_payload_sql_errors(connection):
            return select(connection)

    def _read_decoded[Decoded](
        self, select: Callable[[sqlite3.Connection], Callable[[], Decoded]]
    ) -> Decoded:
        """Select rows in one read transaction, then decode them after it ends.

        A rollback-journal store serves reads under its runtime lock, so Message
        reconstruction outside the transaction never delays a writer.
        """
        with self._database.read() as connection, session_payload_sql_errors(connection):
            decode = select(connection)
        return decode()

    def _execute_write[WriteResult](
        self,
        func: Callable[[sqlite3.Connection], WriteResult],
        patience_s: float = WRITE_PATIENCE_S,
    ) -> WriteResult:
        generations = self._live_generations
        changed_search = False

        def tracked_write(connection: sqlite3.Connection) -> WriteResult:
            nonlocal changed_search
            previous = source_state(connection).revision if self._maintain_search else None
            result = func(connection)
            if generations is not None:
                generations.fence()
            changed_search = previous is not None and source_state(connection).revision != previous
            return result

        try:
            result = self._database.write(
                tracked_write,
                patience_s=patience_s,
                transaction_finished=generations.publish if generations is not None else None,
            )
            if changed_search:
                self._index.kick()
            return result
        except sqlite3.IntegrityError as exc:
            if str(exc) == _store_usage.HISTORY_DELETE_BLOCKED:
                raise DatabaseUnavailableError(str(exc)) from exc
            raise
        finally:
            # After the transaction ended, so a reader that sees the new
            # revision also reads the committed metadata.
            if _store_metadata.take_metadata_storage_written():
                with self._metadata_revision_lock:
                    self._metadata_revision += 1

    def close(self) -> None:
        try:
            self._index.close()
            self._database.close()
        finally:
            if self._live_generations is not None:
                self._live_generations.clear()

    def verify_read_write(self) -> None:
        """Exercise the opened read/write path without changing canonical rows."""
        self._database.verify_read_write()

    def referenced_attachment_ids(self) -> frozenset[str]:
        return self._read(_store_attachments.referenced)

    def unreferenced_attachment_ids(self, *, additional: Sequence[str] = ()) -> tuple[str, ...]:
        """Unowned known or supplied blobs at a quiescent lifecycle boundary only."""
        candidates = self._read(
            lambda connection: _store_attachments.unreferenced(connection, additional=additional)
        )
        if not candidates:
            return ()
        protected: set[str] = set()
        for references in read_retained_snapshot_members(
            self.path.parent, "sessions", _store_attachments.snapshot_references
        ):
            protected.update(references)
        return tuple(
            attachment_id for attachment_id in candidates if attachment_id not in protected
        )

    def forget_collected_attachment_ids(self, ids: Sequence[str]) -> None:
        self._execute_write(lambda connection: _store_attachments.forget(connection, ids))

    def set_usage_history_protection(self, enabled: bool) -> None:
        self._database.write(
            lambda connection: _store_usage.set_history_protection(connection, enabled)
        )

    def usage_history(self, after_entry_key: int, *, limit: int) -> tuple[JsonObject, ...]:
        return self._read_decoded(
            lambda connection: _store_usage.usage_history(connection, after_entry_key, limit=limit)
        )

    def retained_usage_attribution(
        self, requests: Sequence[tuple[str, str | None]]
    ) -> dict[tuple[str, str | None], RetainedUsageAttribution]:
        return self._read(
            lambda connection: _store_usage.retained_usage_attribution(connection, requests)
        )

    # -- Session lifecycle -------------------------------------------------------

    def create(
        self,
        address: SessionAddress,
        created_at: str | None = None,
        *,
        generate_id: bool = False,
        run_kind: str | None = None,
        metadata: JsonObject | None = None,
        working_project_id: str | None = None,
        ssh_directory: SshDirectory | None = None,
        initial_messages: Sequence[ChatMessage] = (),
    ) -> tuple[SessionAddress, str, bool]:
        def create(connection: sqlite3.Connection) -> tuple[SessionAddress, str, bool]:
            provenance = (metadata or {}).get("external_import")
            if initial_messages and isinstance(provenance, dict):
                existing = connection.execute(
                    "SELECT session_id, generation_id FROM sessions AS s "
                    "WHERE state = 'live' AND forked_at IS NULL "
                    "AND project_id = ? AND agent_id = ? AND working_project_id IS ? "
                    f"AND NOT {_store_catalog.ARCHIVED_WORKING_PROJECT} "
                    "AND json_extract(metadata_json, '$.external_import.source') = ? "
                    "AND json_extract(metadata_json, '$.external_import.session_id') = ? "
                    "AND json_extract(metadata_json, '$.external_import.digest') = ? "
                    "AND json_extract(metadata_json, '$.external_import.cwd') = ? "
                    "AND coalesce(json_extract(metadata_json, '$.external_import.title'), s.title) = ?",
                    (
                        address.project_id or "",
                        address.agent_id,
                        working_project_id,
                        provenance.get("source"),
                        provenance.get("session_id"),
                        provenance.get("digest"),
                        provenance.get("cwd"),
                        provenance.get("title"),
                    ),
                ).fetchone()
                if existing is not None:
                    from core.sessions._types import SessionAddress

                    return (
                        SessionAddress(
                            address.project_id, address.agent_id, str(existing["session_id"])
                        ),
                        str(existing["generation_id"]),
                        False,
                    )
            created = _store_mutations.create(
                connection,
                address,
                created_at,
                generate_id=generate_id,
                run_kind=run_kind,
                metadata=metadata,
                working_project_id=working_project_id,
                ssh_directory=ssh_directory,
            )
            if initial_messages:
                _store_mutations.append_messages(connection, created, initial_messages)
            return (
                created,
                str(_store_values._require_live(connection, created)["generation_id"]),
                True,
            )

        return self._execute_write(create)

    def ensure_live(
        self, address: SessionAddress, new_working_project: Callable[[], str | None] | None = None
    ) -> None:
        """Create a missing live Session; an existing one costs only a read.

        *new_working_project* returns the working Project a created Session
        starts in; it runs only when the Session is missing.
        """
        if self._read(lambda connection: _store_values._find_live(connection, address)) is not None:
            return
        working_project_id = None if new_working_project is None else new_working_project()
        self._execute_write(
            lambda connection: _store_mutations.ensure_live(connection, address, working_project_id)
        )

    def exists(self, address: SessionAddress) -> bool:
        return self._read(lambda connection: _store_catalog.exists(connection, address))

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

    def full_access_attachment_scope(self, address: SessionAddress, generation_id: str) -> str:
        def scope(connection: sqlite3.Connection) -> str:
            state = _store_values._require_live(connection, address)
            if state["generation_id"] != generation_id:
                raise SessionNotFoundError(f"session generation changed: {address.session_id}")
            return str(state["full_access_attachment_scope"] or generation_id)

        return self._read(scope)

    def require_live(self, address: SessionAddress) -> str:
        """Return the live generation id, or raise ``SessionNotFoundError``."""
        return self._read(
            lambda connection: str(
                _store_values._require_live(connection, address)["generation_id"]
            )
        )

    def archive(
        self,
        address: SessionAddress,
        *,
        facts: Mapping[str, Any] | None = None,
        cleanup_pending: bool = False,
        ephemeral_idle_before: str | None = None,
    ) -> ArchiveEntryRef:
        """Archive one live Session with its review forks as its own ``session`` archive entry."""
        return self._execute_write(
            lambda connection: _store_archive.archive_session(
                connection,
                address,
                facts,
                cleanup_pending=cleanup_pending,
                ephemeral_idle_before=ephemeral_idle_before,
            )
        )

    def review_forks(
        self, address: SessionAddress, *, recursive: bool = True
    ) -> tuple[SessionAddress, ...]:
        """The live review forks that follow one live Session; see ``_store_mutations``."""
        return self._read(
            lambda connection: _store_mutations.review_fork_addresses(
                connection, address, recursive=recursive
            )
        )

    def move(
        self,
        source: SessionAddress,
        target: SessionAddress,
        *,
        takeover: _takeovers.SessionTakeover | None = None,
        messages: Sequence[ChatMessage] = (),
        finalize_metadata: Callable[[JsonObject], ChatMessage | None] | None = None,
        expected_generation_id: str | None = None,
    ) -> str:
        # The Secret Store must admit document writes before entering SQLite.
        sealed_task = (
            _takeovers.seal_task(self._secrets, takeover.operation_id, takeover.task)
            if takeover is not None and takeover.task is not None
            else None
        )
        return self._execute_write(
            lambda connection: _store_transfers.move(
                connection,
                source,
                target,
                takeover=takeover,
                sealed_task=sealed_task,
                messages=messages,
                finalize_metadata=finalize_metadata,
                expected_generation_id=expected_generation_id,
            )
        )

    def pending_takeover_current_repair(
        self, agent_id: str, session_id: str, incarnation: str | None
    ) -> bool:
        return self._read(
            lambda connection: _takeovers.pending_current_repair(
                connection, agent_id, session_id, incarnation
            )
        )

    def pending_takeovers(self) -> tuple[_takeovers.PendingSessionTakeover, ...]:
        return self._read(_takeovers.pending)

    def read_takeover_task(self, pending: _takeovers.PendingSessionTakeover) -> str | None:
        return _takeovers.open_task(self._secrets, pending)

    def complete_takeover(self, operation_id: str) -> None:
        self._execute_write(lambda connection: _takeovers.complete(connection, operation_id))

    def latest_side_chat(self, source: SessionAddress) -> tuple[str, SessionAddress | None]:
        return self._read(lambda connection: _store_catalog.latest_side_chat(connection, source))

    def fork(
        self,
        source: SessionAddress,
        target_scope: SessionAddress,
        *,
        title: str | None = None,
        run_kind: str | None = None,
        side_chat_note: str | None = None,
        side_chat_request: tuple[str, str] | None = None,
        expected_source_generation_id: str | None = None,
        allow_owner_managed_source: bool = False,
    ) -> tuple[SessionAddress, bool, str]:
        """Return the fork, whether this call created it, and its exact generation."""
        return self._execute_write(
            lambda connection: _store_transfers.fork(
                connection,
                source,
                target_scope,
                title=title,
                run_kind=run_kind,
                side_chat_note=side_chat_note,
                side_chat_request=side_chat_request,
                expected_source_generation_id=expected_source_generation_id,
                allow_owner_managed_source=allow_owner_managed_source,
            )
        )

    def delete(self, address: SessionAddress) -> None:
        return self._execute_write(lambda connection: _store_mutations.delete(connection, address))

    def discard_unused(self, address: SessionAddress, generation_id: str) -> bool:
        return self._execute_write(
            lambda connection: _store_mutations.discard_unused(connection, address, generation_id)
        )

    def runs_moving_with_identity_agent(
        self, agent_id: str, session_runs: Sequence[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        def read(connection: sqlite3.Connection) -> set[tuple[str, str]]:
            return {
                (session_id, run_id)
                for session_id, run_id in session_runs
                if connection.execute(
                    "SELECT 1 FROM sessions AS s JOIN runs AS r ON r.session_key = s.session_key "
                    f"WHERE {_store_retarget._renamed_session('s')} AND s.session_id = ? "
                    "AND r.run_id = ? AND r.inherited = 0 LIMIT 1",
                    (agent_id, session_id, run_id),
                ).fetchone()
                is not None
            }

        return self._read(read)

    def retarget_identity_agent(self, old_agent_id: str, new_agent_id: str) -> int:
        return self._execute_write(
            lambda connection: _store_retarget.retarget_identity_agent(
                connection, old_agent_id, new_agent_id
            )
        )

    def retarget_identity_agent_references(
        self, old_agent_id: str, new_agent_id: str
    ) -> tuple[SessionIdentityReferenceUpdate, ...]:
        return self._execute_write(
            lambda connection: _store_retarget.retarget_identity_agent_references(
                connection, old_agent_id, new_agent_id
            )
        )

    def inherited_access_agents(self) -> list[tuple[str | None, str]]:
        return self._read(_store_retarget.inherited_access_agents)

    def capture_missing_access(
        self, project_id: str | None, agent_id: str, bind: Callable[[JsonObject], None]
    ) -> None:
        """Bind inherited access for live and individually archived Sessions."""
        self._execute_write(
            lambda connection: _store_retarget.capture_missing_access(
                connection, project_id, agent_id, bind
            )
        )

    def capture_missing_start_settings(
        self, project_id: str | None, agent_id: str, bind: Callable[[JsonObject], None]
    ) -> None:
        self._execute_write(
            lambda connection: _store_retarget.capture_missing_start_settings(
                connection, project_id, agent_id, bind
            )
        )

    def retarget_metadata_value(
        self,
        agent_id: str,
        key: str,
        old_value: str,
        new_value: str,
        *,
        matching: Mapping[str, str] | None = None,
    ) -> int:
        return self._execute_write(
            lambda connection: _store_retarget.retarget_metadata_value(
                connection, agent_id, key, old_value, new_value, matching=matching
            )
        )

    # -- Metadata facade ---------------------------------------------------------

    def metadata(
        self, address: SessionAddress, *, expected_generation_id: str | None = None
    ) -> JsonObject:
        return self.metadata_with_generation(
            address, expected_generation_id=expected_generation_id
        )[1]

    def metadata_with_generation(
        self, address: SessionAddress, *, expected_generation_id: str | None = None
    ) -> tuple[str, JsonObject]:
        def read(connection: sqlite3.Connection) -> tuple[str, JsonObject]:
            state = _store_values._live_metadata_row(connection, address)
            generation = str(state["generation_id"])
            if expected_generation_id is not None and generation != expected_generation_id:
                raise SessionNotFoundError(f"session generation changed: {address.session_id}")
            return generation, _store_metadata._session_metadata_from_state(state)

        return self._read(read)

    def working_project(self, address: SessionAddress) -> SessionWorkingProject:
        """Read the Working Project and whether its original incarnation was archived."""
        return self._read(lambda connection: _store_catalog.working_project(connection, address))

    def metadata_value(self, address: SessionAddress, key: str) -> Any:
        """Return one metadata value, or ``None`` when the Session has none."""
        return self._read(
            lambda connection: _store_catalog.metadata_value(connection, address, key)
        )

    def descriptor_sources(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, SessionDescriptorSource]:
        return self._read_decoded(
            lambda connection: _store_catalog.descriptor_sources(connection, addresses)
        )

    def replace_metadata(self, address: SessionAddress, metadata: JsonObject) -> None:
        return self._execute_write(
            lambda connection: _store_mutations.replace_metadata(connection, address, metadata)
        )

    def set_pinned(self, address: SessionAddress, pinned: bool) -> str | None:
        return self._execute_write(
            lambda connection: _store_mutations.set_pinned(connection, address, pinned)
        )

    def mutate_metadata(
        self,
        address: SessionAddress,
        mutation: Callable[[JsonObject], None],
        *,
        expected_generation_id: str | None = None,
        expected_user_sequences: tuple[int, ...] = (),
    ) -> tuple[JsonObject, JsonObject]:
        return self._execute_write(
            lambda connection: _store_mutations.mutate_metadata(
                connection,
                address,
                mutation,
                expected_generation_id=expected_generation_id,
                expected_user_sequences=expected_user_sequences,
            )
        )

    def mutate_metadata_with_note(
        self,
        address: SessionAddress,
        mutation: Callable[[JsonObject], ChatMessage | None],
        *,
        expected_generation_id: str,
    ) -> bool:
        return self._execute_write(
            lambda connection: _store_mutations.mutate_metadata_with_note(
                connection, address, mutation, expected_generation_id=expected_generation_id
            )
        )

    def ensure_metadata(
        self,
        address: SessionAddress,
        mutation: Callable[[JsonObject], None],
        *,
        create_missing: bool,
        new_working_project: Callable[[], str | None] | None = None,
    ) -> tuple[JsonObject, JsonObject]:
        """Try the mutation on a read snapshot; enter the writer only for a real change.

        *new_working_project* returns the working Project a Session this creates
        starts in; it runs only when the Session is missing.
        """
        state = self._read(
            lambda connection: _store_values._find_live_metadata_row(connection, address)
        )
        if state is not None:
            previous, updated, storage = _store_mutations.metadata_change(state, mutation)
            if storage is None:
                return previous, updated

            def update_existing(
                connection: sqlite3.Connection,
            ) -> tuple[JsonObject, JsonObject] | None:
                # An archive can win between the read and the write. Leave the
                # transaction before resolving the Agent's Default Project.
                if create_missing and not _store_catalog.exists(connection, address):
                    return None
                return _store_mutations.mutate_metadata(connection, address, mutation)

            result = self._execute_write(update_existing)
            if result is not None:
                return result
        elif not create_missing:
            raise SessionNotFoundError(f"session does not exist: {address.session_id}")

        working_project_id = None if new_working_project is None else new_working_project()

        def ensure(connection: sqlite3.Connection) -> tuple[JsonObject, JsonObject]:
            _store_mutations.ensure_live(connection, address, working_project_id)
            return _store_mutations.mutate_metadata(connection, address, mutation)

        return self._execute_write(ensure)

    # -- Prompt state ------------------------------------------------------------

    def prompt_state_snapshot(self, address: SessionAddress) -> PromptStateSnapshot:
        return self._read(lambda conn: _store_prompts.prompt_state_snapshot(conn, address))

    def ensure_prompt_pins(
        self,
        address: SessionAddress,
        candidates: Mapping[str, PromptPinCandidate],
        *,
        generation_id: str,
    ) -> dict[str, JsonObject]:
        return self._execute_write(
            lambda conn: _store_prompts.ensure_prompt_pins(
                conn, address, candidates, generation_id=generation_id
            )
        )

    def prompt_pin(self, address: SessionAddress, slot: str) -> JsonObject | None:
        return self._read(lambda connection: _store_prompts.prompt_pin(connection, address, slot))

    def ensure_prompt_pin(
        self,
        address: SessionAddress,
        slot: str,
        value: JsonObject,
        accept: Callable[[JsonObject], bool],
    ) -> JsonObject:
        """Return the pin in *slot* when *accept* keeps it, else pin and return *value*.

        An accepted pin costs only a read; the write re-checks in its transaction.
        """
        current = self.prompt_pin(address, slot)
        if current is not None and accept(current):
            return current
        return self._execute_write(
            lambda connection: _store_prompts.ensure_prompt_pin(
                connection, address, slot, value, accept
            )
        )

    def seen_skills(self, address: SessionAddress) -> frozenset[str] | None:
        return self._read(lambda connection: _store_prompts.seen_skills(connection, address))

    def record_seen_skills(self, address: SessionAddress, update: SeenSkillsUpdate) -> None:
        def _fn(connection: sqlite3.Connection) -> None:
            state = _store_values._require_live(connection, address)
            _store_prompts.record_seen_skills(connection, int(state["session_key"]), update)

        self._execute_write(_fn)

    def rebind_prompt_state(
        self, address: SessionAddress, directory: JsonObject | None, *, generation_id: str
    ) -> PromptStateSnapshot:
        def rebind(connection: sqlite3.Connection) -> PromptStateSnapshot:
            if _store_values._require_live(connection, address)["generation_id"] != generation_id:
                raise SessionNotFoundError(f"Session generation changed: {address.session_id}")
            _store_prompts.prompt_directory_affinity(connection, address, directory, update=True)
            return _store_prompts.prompt_state_snapshot(connection, address)

        return self._execute_write(rebind)

    def bind_prompt_directory(self, address: SessionAddress, directory: JsonObject | None) -> str:
        """Resolve affinity for this target; replace stale prompt state atomically on a change."""
        affinity = self._read(
            lambda connection: _store_prompts.prompt_directory_affinity(
                connection, address, directory, update=False
            )
        )
        if affinity is None:
            affinity = self._execute_write(
                lambda connection: _store_prompts.prompt_directory_affinity(
                    connection, address, directory, update=True
                )
            )
        assert affinity is not None
        return affinity

    def prompt_cache_affinity_id(self, address: SessionAddress) -> str:
        return self._read(
            lambda connection: _store_prompts.prompt_cache_affinity_id(connection, address)
        )

    # -- Runs ---------------------------------------------------------------------

    # -- History writes -------------------------------------------------------------

    def append_messages(
        self,
        address: SessionAddress,
        messages: Sequence[ChatMessage],
        *,
        run_id: str | None = None,
        assistant_message_id: str | None = None,
        tool_results: Mapping[str, ToolResultFacts] | None = None,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
        since: SessionReadCursor | None = None,
        accessor_input_ids: Sequence[str] = (),
        steering_source: RunContinuationSource | None = None,
        metadata_update: JsonObject | None = None,
        expected_generation_id: str | None = None,
    ) -> SessionReadBatch | None:
        """Append Messages in one transaction.

        *tool_results* reports each appended Tool Result's outcome by Tool call
        id. *seen_skills* records the Skills a persisted announcement named in
        the same transaction. *subagent_reply_target* selects the destination of
        later answers in a linked Session, atomically with this input.
        *metadata_update* merges partial metadata in the same transaction,
        preserving other fields and applying the usual metadata validation.
        With *since*, the transaction also selects every entry after
        that cursor (this append and any concurrent writer's), so the caller
        needs no follow-up read; ``None`` then means the cursor cannot be
        continued.
        """

        tool_results = self._seal_tool_results(tool_results)

        def _fn(connection: sqlite3.Connection) -> _store_history.HistoryDelta | None:
            if expected_generation_id is not None:
                state = _store_values._require_live(connection, address)
                if state["generation_id"] != expected_generation_id:
                    raise SessionNotFoundError("The target Session was replaced")
            steering = None
            if accessor_input_ids:
                if not messages:
                    raise ChatSessionError("Steered Accessor inputs require transcript messages")
                steering = _store_accessor_inputs.prepare_steering(
                    connection, address, accessor_input_ids, run_id
                )
                if steering is None:
                    return self._select_since(connection, address, since)
            if subagent_reply_target is not None:
                _store_mutations.record_subagent_reply_target(
                    connection, address, subagent_reply_target
                )
            _store_mutations.append_messages(
                connection,
                address,
                messages,
                run_id=run_id,
                assistant_message_id=assistant_message_id,
                tool_results=tool_results,
            )
            if seen_skills is not None:
                state = _store_values._require_live(connection, address)
                _store_prompts.record_seen_skills(
                    connection, int(state["session_key"]), seen_skills
                )
            if steering_source is not None:
                _store_continuation.steer(connection, address, run_id, steering_source)
            if steering is not None:
                _store_accessor_inputs.commit_steering(connection, steering)
            if metadata_update:
                _store_mutations.mutate_metadata(
                    connection, address, lambda metadata: metadata.update(metadata_update)
                )
            return self._select_since(connection, address, since)

        delta = self._execute_write(_fn, patience_s=TRANSCRIPT_WRITE_PATIENCE_S)
        return None if delta is None else _store_history.read_batch(delta)

    @staticmethod
    def _select_since(
        connection: sqlite3.Connection,
        address: SessionAddress,
        since: SessionReadCursor | None,
    ) -> _store_history.HistoryDelta | None:
        if since is None:
            return None
        return _store_history.message_rows_since(connection, address, since)

    def commit_compaction(
        self,
        address: SessionAddress,
        checkpoint: ChatMessage,
        *,
        since: SessionReadCursor,
        epoch: PromptEpoch,
        run_id: str | None,
    ) -> SessionReadBatch | None:
        """Commit a Compaction checkpoint and its prompt epoch while *since* is current.

        Returns the entries after *since*, or ``None`` (nothing written) when
        another writer advanced first.
        """
        return self._execute_write(
            lambda connection: _store_operations.commit_compaction(
                connection, address, checkpoint, since=since, epoch=epoch, run_id=run_id
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def start_prompt_epoch(self, address: SessionAddress, epoch: PromptEpoch) -> None:
        """Start a prompt epoch without a checkpoint: replace pins and seen Skills.

        Soft compaction uses it (``compaction/soft-compaction.md``); history and
        the prompt-cache affinity id stay unchanged.
        """
        self._execute_write(
            lambda connection: _store_operations.start_prompt_epoch(connection, address, epoch),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def apply_edit(
        self,
        address: SessionAddress,
        *,
        target_message_id: str,
        messages: Sequence[ChatMessage],
        run_id: str | None,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
    ) -> SessionReadBatch:
        """Replace history from one User message on; see ``_store_operations.apply_edit``.

        *subagent_reply_target* records the answer destination in the same transaction, as in
        :meth:`append_messages`. Returns the Session's complete own audit and
        current view after the edit.
        """

        def _fn(connection: sqlite3.Connection) -> _store_history.HistoryDelta:
            if subagent_reply_target is not None:
                _store_mutations.record_subagent_reply_target(
                    connection, address, subagent_reply_target
                )
            delta = _store_operations.apply_edit(
                connection,
                address,
                target_message_id=target_message_id,
                messages=messages,
                run_id=run_id,
                seen_skills=seen_skills,
            )
            return delta

        delta = self._execute_write(_fn, patience_s=TRANSCRIPT_WRITE_PATIENCE_S)
        return _store_history.read_batch(delta)

    # -- Extension-owned Sessions -----------------------------------------------------

    def messages(self, address: SessionAddress) -> list[ChatMessage]:
        """The Session's own audit: every entry it wrote, superseded ones included."""
        return self._read_decoded(lambda connection: _store_history.messages(connection, address))

    def active_messages(self, address: SessionAddress) -> list[ChatMessage]:
        """The Session's current view, inherited history included."""
        return self._read_decoded(
            lambda connection: _store_history.active_messages(connection, address)
        )

    def active_user_message_count(self, address: SessionAddress, *, limit: int) -> int:
        return self._read(
            lambda connection: _store_history.active_user_message_count(
                connection, address, limit=limit
            )
        )

    def title_user_messages(
        self,
        address: SessionAddress,
        before: int | None,
        expected_generation_id: str | None,
    ) -> list[tuple[int, ChatMessage]]:
        return self._read_decoded(
            lambda connection: _store_history.title_user_messages(
                connection, address, before, expected_generation_id
            )
        )

    def tool_result_persisted(
        self, address: SessionAddress, run_id: str, tool_call_id: str
    ) -> bool:
        return self._read(
            lambda connection: _store_history.tool_result_persisted(
                connection, address, run_id, tool_call_id
            )
        )

    def tool_result_payload(
        self, address: SessionAddress, payload_id: str, *, owner_name: str
    ) -> str | None:
        content = self._read(
            lambda connection: _store_history.tool_result_payload(
                connection, address, payload_id, owner_name
            )
        )
        return self._open_tool_payload(content, payload_id, owner_name)

    def tool_result_payload_by_id(self, payload_id: str, *, owner_name: str) -> str | None:
        content = self._read(
            lambda connection: _store_history.tool_result_payload_by_id(
                connection, payload_id, owner_name
            )
        )
        return self._open_tool_payload(content, payload_id, owner_name)

    def _seal_tool_results(
        self, tool_results: Mapping[str, ToolResultFacts] | None
    ) -> Mapping[str, ToolResultFacts] | None:
        """Prepare ordinary and receipt-bearing appends before their transaction."""
        if tool_results:
            tool_results = {
                call_id: replace(
                    facts,
                    payloads=tuple(
                        replace(
                            payload,
                            sealed_payload="sealed:1:"
                            + self._secrets.seal_data(
                                replace_lone_surrogates(payload.payload_json).encode("utf-8"),
                                purpose="session-tool-payload/1",
                                identity=f"{payload.owner_name}\0{payload.payload_id}",
                            ),
                        )
                        for payload in facts.payloads
                    ),
                )
                for call_id, facts in tool_results.items()
            }

        return tool_results

    def _open_tool_payload(
        self, content: str | None, payload_id: str, owner_name: str
    ) -> str | None:
        if content is None or not content.startswith("sealed:1:"):
            return content
        return self._secrets.open_data(
            content.removeprefix("sealed:1:"),
            purpose="session-tool-payload/1",
            identity=f"{owner_name}\0{payload_id}",
        ).decode("utf-8")

    def latest_note(self, address: SessionAddress, *, content_prefix: str) -> ChatMessage | None:
        return self._read_decoded(
            lambda connection: _store_history.latest_note(
                connection, address, content_prefix=content_prefix
            )
        )

    def recent_tool_results(
        self,
        address: SessionAddress,
        expected_generation_id: str | None,
        *,
        started_after: str | None,
        limit: int,
        max_characters: int,
    ) -> Iterator[SessionToolResultText]:
        return self._read_decoded(
            lambda connection: _store_history.recent_tool_results(
                connection,
                address,
                expected_generation_id,
                started_after=started_after,
                limit=limit,
                max_characters=max_characters,
            )
        )

    def current_skill_activation_messages(self, address: SessionAddress) -> list[ChatMessage]:
        return self._read_decoded(
            lambda connection: _store_history.current_skill_activation_messages(connection, address)
        )

    def messages_since(
        self, address: SessionAddress, cursor: SessionReadCursor | None
    ) -> SessionReadBatch | None:
        delta = self._read(
            lambda connection: _store_history.message_rows_since(connection, address, cursor)
        )
        return None if delta is None else _store_history.read_batch(delta)

    def run_history(
        self, address: SessionAddress, expected_generation_id: str | None
    ) -> tuple[list[ChatMessage], SessionReadCursor, JsonObject]:
        return self._read_decoded(
            lambda connection: _store_history.run_history(
                connection, address, expected_generation_id
            )
        )

    def chat_history_snapshot(
        self,
        address: SessionAddress,
        *,
        limit: int | None,
        before_message_id: str | None,
        before_sequence: int | None,
        expected_generation_id: str | None,
        excluded_roles: Sequence[str],
        complete_run_segment: bool,
        background_tool_names: Sequence[str],
        background_note_marker: str | None,
        complete_runs: bool = False,
        after: tuple[str, int] | None = None,
        skip_unchanged: bool = False,
        include_inherited: bool = True,
        include_summary_state: bool = True,
    ) -> SessionChatHistorySnapshot:
        return self._read_decoded(
            lambda connection: _store_timeline.chat_history_snapshot(
                connection,
                address,
                limit=limit,
                before_message_id=before_message_id,
                before_sequence=before_sequence,
                expected_generation_id=expected_generation_id,
                excluded_roles=excluded_roles,
                complete_run_segment=complete_run_segment,
                complete_runs=complete_runs,
                background_tool_names=background_tool_names,
                background_note_marker=background_note_marker,
                after=after,
                skip_unchanged=skip_unchanged,
                include_inherited=include_inherited,
                include_summary_state=include_summary_state,
            )
        )

    def status_snapshot(
        self,
        address: SessionAddress,
    ) -> tuple[str | None, int, JsonObject | None, JsonObject, list[ChatMessage]]:
        return self._read_decoded(
            lambda connection: _store_context.status_snapshot(connection, address)
        )

    def running_run_records(self) -> dict[tuple[str, int], list[SessionRunRecord]]:
        return self._read(_store_run_history.running_run_records)

    def run_records(
        self, address: SessionAddress, expected_generation_id: str | None = None
    ) -> tuple[SessionRunRecord, ...]:
        return self._read(
            lambda connection: _store_run_history.run_records(
                connection, address, expected_generation_id
            )
        )

    def reflection_runs(self, address: SessionAddress) -> list[JsonObject]:
        return self._read(
            lambda connection: _store_run_history.reflection_runs(connection, address)
        )

    def run_messages(
        self, address: SessionAddress, run_id: str, *, expected_generation_id: str | None = None
    ) -> list[ChatMessage]:
        return self._read_decoded(
            lambda connection: _store_run_history.run_messages(
                connection, address, run_id, expected_generation_id=expected_generation_id
            )
        )

    def run_page(
        self, address: SessionAddress, run_id: str, *, expected_generation_id: str | None = None
    ) -> SessionMessagePage:
        return self._read_decoded(
            lambda connection: _store_timeline.run_page(
                connection, address, run_id, expected_generation_id
            )
        )

    def run_tool_call(
        self,
        address: SessionAddress,
        run_id: str,
        tool_id: str,
        *,
        expected_generation_id: str | None = None,
    ) -> JsonObject | None:
        return self._read_decoded(
            lambda connection: _store_run_history.run_tool_call(
                connection, address, run_id, tool_id, expected_generation_id=expected_generation_id
            )
        )

    def run_summary(
        self,
        address: SessionAddress,
        *,
        run_id: str | None = None,
        work_id: str | None = None,
    ) -> ChatMessage | None:
        return self._read_decoded(
            lambda connection: _store_run_history.run_summary(
                connection, address, run_id=run_id, work_id=work_id
            )
        )

    def run_result(
        self,
        address: SessionAddress,
        *,
        run_id: str | None = None,
        work_id: str | None = None,
        require_latest: bool = False,
        expected_generation_id: str | None = None,
    ) -> SessionRunResult | None:
        return self._read_decoded(
            lambda connection: _store_run_history.run_result(
                connection,
                address,
                run_id=run_id,
                work_id=work_id,
                require_latest=require_latest,
                expected_generation_id=expected_generation_id,
            )
        )

    def recall_context(
        self,
        address: SessionAddress,
        message_id: str,
        *,
        expected_generation_id: str | None = None,
        message_index: int | None = None,
        include_source: bool = False,
        full_text_bytes: int | None = None,
    ) -> builtins.list[JsonObject]:
        """Return bounded conversation text beside a search anchor."""
        return self._read(
            lambda connection: _store_context.recall_context(
                connection,
                address,
                message_id,
                expected_generation_id=expected_generation_id,
                message_index=message_index,
                include_source=include_source,
                full_text_bytes=full_text_bytes,
            )
        )

    # -- Session lists ------------------------------------------------------------------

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
        self, address: SessionAddress, merged: Sequence[SessionAddress] = ()
    ) -> JsonObject | None:
        """Return the Session's change statistics with its changed files, or ``None``."""
        return self._read(
            lambda connection: _store_change_stats.session_change_stats(connection, address, merged)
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

    # -- Search -------------------------------------------------------------------------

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
        """Read a bounded transcript or compact activity page in one transaction."""
        return self._read(
            lambda connection: _store_inspection.read(
                connection,
                address,
                summary=summary,
                limit=limit,
                cursor=cursor,
                run_id=run_id,
                entry=entry,
                offset=offset,
            )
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
        """Return bounded current User/Assistant text with generation checks."""
        return self._read(
            lambda connection: _store_conversation.conversation_page(
                connection,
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
        )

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
