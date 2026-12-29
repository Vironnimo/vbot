"""The Session store: typed reads and transactional writes on the Session database."""

# ruff: noqa: E501

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.database.snapshots import read_retained_snapshot_members
from core.secrets.store import SecretStore
from core.sessions import (
    _store_archive,
    _store_attachments,
    _store_catalog,
    _store_metadata,
    _store_mutations,
    _store_prompts,
    _store_retarget,
    _store_transfers,
    _store_usage,
    _store_values,
    _takeovers,
)
from core.sessions._archive_types import ArchiveEntryRef
from core.sessions._catalog_reads import _CatalogReads
from core.sessions._execution_store import SessionExecutionStore
from core.sessions._history_transactions import _HistoryTransactions
from core.sessions._search_reads import _SearchReads
from core.sessions._store_transactions import WRITE_PATIENCE_S as WRITE_PATIENCE_S
from core.sessions._types import (
    JsonObject,
    SessionAddress,
)
from core.sessions.errors import SessionNotFoundError

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.computers.ssh import SshDirectory
    from core.sessions._types import (
        PromptPinCandidate,
        PromptStateSnapshot,
        SeenSkillsUpdate,
        SessionIdentityReferenceUpdate,
        SessionWorkingProject,
    )
    from core.usage import RetainedUsageAttribution


class SessionStore(_HistoryTransactions, _CatalogReads, _SearchReads):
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
        super().__init__(path, secrets=secrets, maintain_search=maintain_search)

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

    def delete(self, address: SessionAddress, *, expected_generation_id: str | None = None) -> None:
        return self._execute_write(
            lambda connection: _store_mutations.delete(
                connection, address, expected_generation_id=expected_generation_id
            )
        )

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
        active_run_id: str | None = None,
    ) -> tuple[ChatMessage, str | None] | None:
        return self._execute_write(
            lambda connection: _store_mutations.mutate_metadata_with_note(
                connection,
                address,
                mutation,
                expected_generation_id=expected_generation_id,
                active_run_id=active_run_id,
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
