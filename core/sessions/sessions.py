"""Session service lifecycle, admission and metadata policy."""

from __future__ import annotations

import asyncio
import builtins
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.runs import RunKind
from core.sessions._archive_types import ArchiveEntryRef
from core.sessions._io import _SessionWriteLock, _SessionWriteLocks
from core.sessions._lifecycle import SessionLifecycle
from core.sessions._metadata import _validate_session_id
from core.sessions._metadata import (
    new_session_id as new_session_id,
)
from core.sessions._run_persistence import SessionRunPersistence
from core.sessions._session_catalog import _SessionCatalog
from core.sessions._session_deliveries import _SessionDeliveries
from core.sessions._space_reclaim import reclaim_session_space
from core.sessions._takeovers import PendingSessionTakeover, SessionTakeover
from core.sessions._types import (
    AGENT_DEFAULT_PROJECT,
    AutoResumeRecoverySnapshot,
    JsonObject,
    PromptPinCandidate,
    PromptStateSnapshot,
    RunRetryCandidate,
    SeenSkillsUpdate,
    SessionAddress,
    SessionIdentityReferenceUpdate,
    SessionWorkingProject,
    TemporarySessionBinding,
    WorkingProjectChoice,
)
from core.sessions.archive_ledger import SessionArchiveLedger
from core.sessions.errors import SessionNotFoundError
from core.sessions.notifications import ACTIVITY_WRITE_PATIENCE_S, SessionNotifications
from core.sessions.session import ChatSession
from core.sessions.store import SessionStore
from core.sessions.video_jobs import SessionVideoJobs

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.computers.ssh import SshDirectory
    from core.database import Database
    from core.runs import Run, RunContinuationSource
    from core.secrets.store import SecretStore
    from core.sessions._live_generations import LiveSessionGenerations
    from core.sessions._types import BootstrapRunReceipt
    from core.usage import RetainedUsageAttribution


class ChatSessionManager(_SessionCatalog, _SessionDeliveries):
    """One SQLite-only Session service, injected into Runtime consumers."""

    def __init__(
        self,
        data_dir: Path,
        store: SessionStore | None = None,
        *,
        store_path: Path | None = None,
        secrets: SecretStore | None = None,
        maintain_search: bool = True,
    ) -> None:
        self.data_dir = data_dir
        self._store = store or SessionStore(
            store_path or data_dir / "sessions.db",
            secrets=secrets,
            maintain_search=maintain_search,
        )
        self._owns_store = store is None
        self._space_reclaim: asyncio.Task[None] | None = None
        self._archive_ledger = SessionArchiveLedger(self._store)
        self._completion_read_callbacks: list[Callable[[SessionAddress, str], None]] = []
        self._write_locks = _SessionWriteLocks()
        self._runs = SessionRunPersistence(
            self._store,
            lambda address, run_id: self._lifecycle._notify_callbacks(
                "completion_read", self._completion_read_callbacks, address, run_id
            ),
        )
        self.video_jobs = SessionVideoJobs(self._store)
        self.notifications = SessionNotifications(
            self._store,
            lambda address, run_id: self._lifecycle._notify_callbacks(
                "completion_read", self._completion_read_callbacks, address, run_id
            ),
        )
        self._lifecycle = SessionLifecycle(
            self._store, self.write_lock, self._archive_ledger.notify_changed
        )

    def close(self) -> None:
        if self._space_reclaim is not None:
            self._space_reclaim.cancel()
        self._write_locks.clear()
        if self._owns_store:
            self._store.close()

    def start_space_reclaim(self) -> None:
        if self._space_reclaim is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._space_reclaim = loop.create_task(
            reclaim_session_space(self.database), name="sessions-space-reclaim"
        )

    async def stop_space_reclaim(self) -> None:
        if self._space_reclaim is not None:
            task, self._space_reclaim = self._space_reclaim, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @property
    def database(self) -> Database:
        """The Session database handle, for data snapshots and data-store status."""
        return self._store.database

    @property
    def history_id(self) -> str:
        """Opaque continuity token of the Session history for projections that follow it.

        Stable across restarts. A data snapshot restore keeps the database
        identity but brings back older history, after which a Session can reach
        a ``(generation_id, history_revision)`` it had before, with other
        content. The token therefore also names the database's latest restore
        (``Database.restore_id``): a projection that sees another token rereads
        every Session instead of trusting its freshness stamps.
        """
        database = self._store.database
        return f"{database.database_id}:{database.restore_id or ''}"

    @property
    def archive_ledger(self) -> SessionArchiveLedger:
        """The archive entries kept beside the Sessions they hold."""
        return self._archive_ledger

    def set_usage_history_protection(self, enabled: bool) -> None:
        """Preserve Sessions with history while the Runtime's Usage import is pending."""
        self._store.set_usage_history_protection(enabled)

    def usage_history(
        self, after_entry_key: int = 0, *, limit: int = 1000
    ) -> tuple[JsonObject, ...]:
        """Accounting-only own audit across live and archived Session generations."""
        return self._store.usage_history(after_entry_key, limit=limit)

    def retained_usage_attribution(
        self, requests: Sequence[tuple[str, str | None]]
    ) -> dict[tuple[str, str | None], RetainedUsageAttribution]:
        """Return accounting attribution for the exact retained request generations."""
        return self._store.retained_usage_attribution(requests)

    def add_title_changed_callback(
        self, callback: Callable[[SessionAddress], None]
    ) -> Callable[[], None]:
        self._lifecycle.title_changed_callbacks.append(callback)
        return lambda: (
            self._lifecycle.title_changed_callbacks.remove(callback)
            if callback in self._lifecycle.title_changed_callbacks
            else None
        )

    def add_moved_callback(
        self, callback: Callable[[SessionAddress, SessionAddress], None]
    ) -> Callable[[], None]:
        """Report the old and new addresses after a Session move, including Agent Takeover."""
        callbacks = self._lifecycle.moved_callbacks
        callbacks.append(callback)
        return lambda: callbacks.remove(callback) if callback in callbacks else None

    def add_completion_read_callback(
        self, callback: Callable[[SessionAddress, str], None]
    ) -> Callable[[], None]:
        self._completion_read_callbacks.append(callback)
        return lambda: (
            self._completion_read_callbacks.remove(callback)
            if callback in self._completion_read_callbacks
            else None
        )

    def set_agent_default_project(self, provider: Callable[[str], str | None] | None) -> None:
        """Name where a new Session of an Identity Agent works when its creator names nothing.

        *provider* maps an Identity Agent id to its default Project (``None``:
        its Workspace) and must not raise. Without one, such Sessions work in
        the Workspace.
        """
        self._lifecycle.agent_default_project = provider

    def write_lock(self, address: SessionAddress) -> _SessionWriteLock:
        return self._write_locks.get(address)

    def create(
        self,
        agent_id: str,
        session_id: str | None = None,
        project_id: str | None = None,
        *,
        actor: str | None = None,
        run_kind: RunKind | None = None,
        metadata: JsonObject | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ssh_directory: SshDirectory | None = None,
        initial_messages: Sequence[ChatMessage] = (),
    ) -> ChatSession:
        return self._lifecycle.create(
            agent_id,
            session_id,
            project_id,
            actor=actor,
            run_kind=run_kind,
            metadata=metadata,
            working_project_id=working_project_id,
            ssh_directory=ssh_directory,
            initial_messages=initial_messages,
        )

    async def move(self, source: SessionAddress, target: SessionAddress) -> ChatSession:
        return await self._lifecycle.move(source, target)

    async def move_for_takeover(
        self,
        takeover: SessionTakeover,
        messages: Sequence[ChatMessage],
        *,
        finalize_metadata: Callable[[JsonObject], ChatMessage | None] | None = None,
        expected_generation_id: str | None = None,
    ) -> ChatSession:
        """Commit the moved history and its unfinished follow-up work in one write."""
        return await self._lifecycle.move(
            takeover.source,
            takeover.target,
            takeover=takeover,
            messages=messages,
            finalize_metadata=finalize_metadata,
            expected_generation_id=expected_generation_id,
        )

    def pending_takeover_current_repair(
        self, agent_id: str, session_id: str, incarnation: str | None
    ) -> bool:
        """Whether this Agent lost its selected chat to a still-pending Agent Takeover."""
        return self._store.pending_takeover_current_repair(agent_id, session_id, incarnation)

    async def pending_takeovers(self) -> tuple[PendingSessionTakeover, ...]:
        return await self._store.run_async(self._store.pending_takeovers)

    async def read_takeover_task(self, pending: PendingSessionTakeover) -> str | None:
        return await self._store.run_async(self._store.read_takeover_task, pending)

    async def complete_takeover(self, operation_id: str) -> None:
        await self._store.write_async(self._store.complete_takeover, operation_id)

    async def latest_side_chat(self, source: SessionAddress) -> tuple[str, SessionAddress | None]:
        """Read the latest child and its generation, or the source generation for a draft."""
        return await self._store.run_async(self._store.latest_side_chat, source)

    async def fork(
        self,
        source: SessionAddress,
        *,
        target_agent_id: str | None = None,
        target_project_id: str | None = None,
        title: str | None = None,
        run_kind: RunKind | None = None,
        side_chat_note: str | None = None,
        side_chat_request: tuple[str, str] | None = None,
        expected_source_generation_id: str | None = None,
    ) -> ChatSession:
        return await self._lifecycle.fork(
            source,
            target_agent_id=target_agent_id,
            target_project_id=target_project_id,
            title=title,
            run_kind=run_kind,
            side_chat_note=side_chat_note,
            side_chat_request=side_chat_request,
            expected_source_generation_id=expected_source_generation_id,
        )

    async def archive(
        self,
        address: SessionAddress,
        *,
        facts: Mapping[str, Any] | None = None,
        cleanup_pending: bool = False,
        ephemeral_idle_before: str | None = None,
    ) -> ArchiveEntryRef:
        return await self._lifecycle.archive(
            address,
            facts=facts,
            cleanup_pending=cleanup_pending,
            ephemeral_idle_before=ephemeral_idle_before,
        )

    def set_title(self, address: SessionAddress, title: str) -> str | None:
        return self._lifecycle.set_title(address, title)

    def set_auto_title(
        self,
        address: SessionAddress,
        title: str,
        *,
        initialized: bool = True,
        expected_generation_id: str | None = None,
        expected_user_sequences: tuple[int, ...] = (),
    ) -> str | None:
        return self._lifecycle.set_auto_title(
            address,
            title,
            initialized=initialized,
            expected_generation_id=expected_generation_id,
            expected_user_sequences=expected_user_sequences,
        )

    def mark_auto_title_initialized(
        self,
        address: SessionAddress,
        *,
        expected_generation_id: str | None = None,
        expected_user_sequences: tuple[int, ...] = (),
    ) -> None:
        return self._lifecycle.mark_auto_title_initialized(
            address,
            expected_generation_id=expected_generation_id,
            expected_user_sequences=expected_user_sequences,
        )

    async def create_async(
        self,
        agent_id: str,
        session_id: str | None = None,
        project_id: str | None = None,
        *,
        actor: str | None = None,
        run_kind: RunKind | None = None,
        metadata: JsonObject | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ssh_directory: SshDirectory | None = None,
    ) -> ChatSession:
        return await self._store.run_async(
            lambda: self.create(
                agent_id,
                session_id,
                project_id,
                actor=actor,
                run_kind=run_kind,
                metadata=metadata,
                working_project_id=working_project_id,
                ssh_directory=ssh_directory,
            )
        )

    def get(self, address: SessionAddress) -> ChatSession:
        """Resolve a live Session and capture its generation for later Run admission."""
        return self._lifecycle.get(address)

    async def get_async(self, address: SessionAddress) -> ChatSession:
        return await self._store.run_async(self.get, address)

    async def get_input_target_async(
        self, address: SessionAddress, *, expected_generation_id: str | None = None
    ) -> tuple[ChatSession, TemporarySessionBinding | None]:
        """Read the exact live Session a new Accessor input may address and its binding."""
        _validate_session_id(address.session_id)
        generation, binding = await self._store.run_async(
            self._store.execution.input_target, address, expected_generation_id
        )
        return ChatSession(self._store, address, generation_id=generation), binding

    async def get_with_metadata_async(
        self, address: SessionAddress, *, expected_generation_id: str | None = None
    ) -> tuple[ChatSession, JsonObject]:
        _validate_session_id(address.session_id)
        generation, metadata = await self._store.run_async(
            self._store.metadata_with_generation,
            address,
            expected_generation_id=expected_generation_id,
        )
        return ChatSession(self._store, address, generation_id=generation), metadata

    def get_or_create(self, address: SessionAddress) -> ChatSession:
        """Return the live Session, creating it when missing (existing ones cost a read).

        A created Session of an Identity Agent works in the Agent's default Project.
        """
        return self._lifecycle.get_or_create(address)

    def get_metadata(
        self, address: SessionAddress, *, expected_generation_id: str | None = None
    ) -> JsonObject:
        return self._store.metadata(address, expected_generation_id=expected_generation_id)

    def ensure_metadata(
        self,
        address: SessionAddress,
        mutation: Callable[[JsonObject], None],
        *,
        create_missing: bool = False,
    ) -> tuple[JsonObject, JsonObject]:
        """Re-assert metadata, writing only a real change (or a ``create_missing`` Session).

        The mutation may run twice, so it must be deterministic and side-effect free.
        A created Session of an Identity Agent works in the Agent's default Project.
        """
        return self._lifecycle.ensure_metadata(address, mutation, create_missing=create_missing)

    async def get_metadata_async(self, address: SessionAddress) -> JsonObject:
        return await self._store.run_async(self.get_metadata, address)

    def set_metadata(self, address: SessionAddress, data: JsonObject) -> None:
        self._store.replace_metadata(address, data)

    def mutate_metadata(
        self,
        address: SessionAddress,
        mutation: Callable[[JsonObject], None],
        *,
        expected_generation_id: str | None = None,
    ) -> JsonObject:
        """Atomically mutate metadata without overwriting concurrent domain fields."""
        _previous, updated = self.mutate_metadata_with_previous(
            address, mutation, expected_generation_id=expected_generation_id
        )
        return updated

    def mutate_metadata_with_previous(
        self,
        address: SessionAddress,
        mutation: Callable[[JsonObject], None],
        *,
        expected_generation_id: str | None = None,
    ) -> tuple[JsonObject, JsonObject]:
        """Atomically mutate metadata and return exact before/after snapshots."""
        return self._store.mutate_metadata(
            address, mutation, expected_generation_id=expected_generation_id
        )

    def mutate_metadata_with_note(
        self,
        address: SessionAddress,
        mutation: Callable[[JsonObject], ChatMessage | None],
        *,
        expected_generation_id: str,
        active_run_id: str | None = None,
    ) -> tuple[ChatMessage, str | None] | None:
        """Commit both changes and return the appended Note with its actual Run id."""
        return self._store.mutate_metadata_with_note(
            address,
            mutation,
            expected_generation_id=expected_generation_id,
            active_run_id=active_run_id,
        )

    def working_project(self, address: SessionAddress) -> SessionWorkingProject:
        """Read the Working Project binding, including an archived original incarnation."""
        return self._store.working_project(address)

    async def working_project_async(self, address: SessionAddress) -> SessionWorkingProject:
        return await self._store.run_async(self.working_project, address)

    def metadata_value(self, address: SessionAddress, key: str) -> Any:
        """Read one metadata value (``None`` when absent) from the Session row alone."""
        return self._store.metadata_value(address, key)

    @property
    def metadata_revision(self) -> int:
        """Changes after every metadata write of this process (``SessionStore``)."""
        return self._store.metadata_revision

    async def metadata_value_async(self, address: SessionAddress, key: str) -> Any:
        return await self._store.run_async(self.metadata_value, address, key)

    def bind_prompt_directory(self, address: SessionAddress, directory: JsonObject | None) -> str:
        """Return cache affinity after binding the prompt to the Run's working directory."""
        return self._store.bind_prompt_directory(address, directory)

    def prompt_cache_affinity_id(self, address: SessionAddress) -> str:
        """Return the Session's prompt-cache affinity id (forks in one scope share it)."""
        return self._store.prompt_cache_affinity_id(address)

    def prompt_state_snapshot(self, address: SessionAddress) -> PromptStateSnapshot:
        return self._store.prompt_state_snapshot(address)

    def ensure_prompt_pins(
        self,
        address: SessionAddress,
        candidates: Mapping[str, PromptPinCandidate],
        *,
        generation_id: str,
    ) -> dict[str, JsonObject]:
        return self._store.ensure_prompt_pins(address, candidates, generation_id=generation_id)

    async def prompt_state_for_directory(
        self,
        address: SessionAddress,
        directory: JsonObject | None,
        *,
        generation_id: str,
    ) -> PromptStateSnapshot:
        state = await self._store.run_async(self._store.prompt_state_snapshot, address)
        if state.generation_id != generation_id:
            raise SessionNotFoundError(f"Session generation changed: {address.session_id}")
        if state.pins.get("pinned_ssh_directory") == directory:
            return state
        return await self._store.write_async(
            self._store.rebind_prompt_state, address, directory, generation_id=generation_id
        )

    async def ensure_prompt_pins_async(
        self,
        address: SessionAddress,
        candidates: Mapping[str, PromptPinCandidate],
        *,
        generation_id: str,
    ) -> dict[str, JsonObject]:
        return await self._store.write_async(
            self.ensure_prompt_pins, address, candidates, generation_id=generation_id
        )

    def prompt_pin(self, address: SessionAddress, slot: str) -> JsonObject | None:
        """Return the value pinned in one prompt pin *slot*, or ``None``.

        A pin keeps one prompt input fixed for the current prompt epoch; a
        Compaction commit starts the next epoch with fresh pins.
        """
        return self._store.prompt_pin(address, slot)

    def ensure_prompt_pin(
        self,
        address: SessionAddress,
        slot: str,
        value: JsonObject,
        accept: Callable[[JsonObject], bool],
    ) -> JsonObject:
        """Keep an acceptable pin in *slot*, else pin *value*; return the pin in effect."""
        return self._store.ensure_prompt_pin(address, slot, value, accept)

    def seen_skills(self, address: SessionAddress) -> frozenset[str] | None:
        """Return the Skills announced to this Session, or ``None`` before the first record."""
        return self._store.seen_skills(address)

    def record_seen_skills(self, address: SessionAddress, update: SeenSkillsUpdate) -> None:
        self._store.record_seen_skills(address, update)

    def recover_interrupted_runs(self) -> list[JsonObject]:
        """Settle Runs a stopped process left running; return their unanswered approvals."""
        return self._runs.recover_interrupted_runs()

    def bootstrap_run_receipt(self, work_id: str) -> BootstrapRunReceipt | None:
        """Canonical evidence for the exact Bootstrap attempt, including removed Sessions."""
        return self._store.execution.bootstrap_run_receipt(work_id)

    def live_generations(self) -> LiveSessionGenerations:
        """Enable committed in-memory identities for runtime grant checks."""
        return self._store.live_generations()

    async def continuation_source(
        self, address: SessionAddress, generation_id: str, run_id: str
    ) -> RunContinuationSource:
        """Read the exact delegation chain and Model settings, without live callbacks."""
        return await self._store.run_async(
            self._store.execution.continuation_source, address, generation_id, run_id
        )

    async def start_run(self, run: Run) -> None:
        return await self._runs.start_run(run)

    async def record_approval_wait(
        self, run: Run, request_id: str, wait: JsonObject | None
    ) -> None:
        await self._runs.record_approval_wait(run, request_id, wait)

    async def record_refused_approval(self, run: Run, refused: JsonObject) -> None:
        await self._runs.record_refused_approval(run, refused)

    async def finish_run(
        self, run: Run, status: str, payload: JsonObject, *, completion_reason: str | None
    ) -> JsonObject:
        return await self._runs.finish_run(
            run, status, payload, completion_reason=completion_reason
        )

    def mark_terminal_run_read(self, address: SessionAddress, run_id: str) -> JsonObject:
        result = self.notifications.mark_read(address, [run_id])
        result.pop("read_run_ids")
        return result

    async def mark_terminal_run_read_async(
        self, address: SessionAddress, run_id: str
    ) -> JsonObject:
        return await self._store.write_async(
            self.mark_terminal_run_read, address, run_id, patience_s=ACTIVITY_WRITE_PATIENCE_S
        )

    async def set_title_async(self, address: SessionAddress, title: str) -> str | None:
        return await self._store.write_async(self.set_title, address, title)

    def set_pinned(self, address: SessionAddress, pinned: bool) -> str | None:
        """Pin or unpin a live Session; return its pin time, ``None`` when unpinned."""
        return self._store.set_pinned(address, pinned)

    async def set_pinned_async(self, address: SessionAddress, pinned: bool) -> str | None:
        return await self._store.write_async(self.set_pinned, address, pinned)

    def referenced_attachment_ids(self) -> frozenset[str]:
        """Blob references retained by every live, archived and superseded history entry."""
        return self._store.referenced_attachment_ids()

    def unreferenced_attachment_ids(self, *, additional: Sequence[str] = ()) -> tuple[str, ...]:
        """Unowned known or supplied blobs, excluding retained snapshots.

        Only for quiescent lifecycle boundaries. Attachment collection supplies
        expired uploads through *additional*, including ones never admitted.
        """
        return self._store.unreferenced_attachment_ids(additional=additional)

    def forget_collected_attachment_ids(self, ids: Sequence[str]) -> None:
        """Acknowledge only blobs collection successfully removed."""
        self._store.forget_collected_attachment_ids(ids)

    def retry_candidate(
        self, address: SessionAddress, generation_id: str
    ) -> RunRetryCandidate | None:
        """Return the unfinished tail eligible for manual continuation, if any."""
        return self._store.execution.retry_candidate(address, generation_id)

    def claim_auto_resume_candidates(
        self,
        *,
        enabled: bool,
        max_age_seconds: float,
        now_iso: str | None = None,
    ) -> AutoResumeRecoverySnapshot:
        """Claim unchecked host-stopped Runs and closed-terminal records once per startup."""
        return self._store.execution.claim_auto_resume_candidates(
            enabled=enabled,
            max_age_seconds=max_age_seconds,
            now_iso=now_iso,
        )

    def create_bound_temporary_session(
        self,
        address: SessionAddress,
        *,
        owner_name: str,
        group_id: str,
        participant_id: str,
        config: JsonObject,
    ) -> TemporarySessionBinding:
        return self._lifecycle.create_bound_temporary_session(
            address,
            owner_name=owner_name,
            group_id=group_id,
            participant_id=participant_id,
            config=config,
        )

    async def delete_temporary_group(self, *, owner_name: str, group_id: str) -> int:
        return await self._lifecycle.delete_temporary_group(
            owner_name=owner_name, group_id=group_id
        )

    async def archive_temporary_group(self, *, owner_name: str, group_id: str, reason: str) -> int:
        return await self._lifecycle.archive_temporary_group(
            owner_name=owner_name, group_id=group_id, reason=reason
        )

    def retarget_identity_agent_references(
        self, old_agent_id: str, new_agent_id: str
    ) -> tuple[SessionIdentityReferenceUpdate, ...]:
        """Point Sub-Agent parent links, live and archived, at an Identity Agent's moved Sessions.

        Run after :meth:`retarget_identity_agent_sessions`: a link naming
        ``old_agent_id`` changes only when its parent Session, live or archived,
        moved to ``new_agent_id`` (and is the generation the link recorded). A
        link to a parent that stayed behind or no longer exists keeps its id, so
        reversing the ids moves back only links to moved Sessions, and a repeated
        call after an interruption finishes the retarget.
        """
        return self._store.retarget_identity_agent_references(old_agent_id, new_agent_id)

    def inherited_access_agents(self) -> builtins.list[tuple[str | None, str]]:
        return self._store.inherited_access_agents()

    def capture_missing_access(
        self, project_id: str | None, agent_id: str, bind: Callable[[JsonObject], None]
    ) -> None:
        """Bind inherited access for live and individually archived Sessions."""
        self._store.capture_missing_access(project_id, agent_id, bind)

    def capture_missing_start_settings(
        self, project_id: str | None, agent_id: str, bind: Callable[[JsonObject], None]
    ) -> None:
        """Bind inherited Model and effort of live, user-managed Sessions together."""
        self._store.capture_missing_start_settings(project_id, agent_id, bind)

    def retarget_metadata_value(
        self,
        agent_id: str,
        key: str,
        old_value: str,
        new_value: str,
        *,
        matching: Mapping[str, str] | None = None,
    ) -> int:
        """Point one open metadata value of an Identity Agent's global Sessions elsewhere.

        Every live or archived global Session of ``agent_id`` whose metadata
        ``key`` holds ``old_value``, and whose ``matching`` keys hold the given
        values, gets ``new_value`` in one transaction, such as the Librarian
        Sessions bound to a renamed Agent; an archived one keeps it through a
        restore. Returns how many changed; only values still naming ``old_value``
        change, so a repeated call after an interruption finishes it.
        """
        return self._store.retarget_metadata_value(
            agent_id, key, old_value, new_value, matching=matching
        )

    def delete(self, address: SessionAddress) -> None:
        """Delete one live Session; its live review forks go first.

        A review fork with a running Run stays, whole.
        """
        self._store.delete(address)

    def discard_unused(self, address: SessionAddress, generation_id: str) -> bool:
        """Discard only this newly created generation if no history or Run has used it.

        The caller must also hold its Run admission guard to exclude pending admission.
        """
        return self._store.discard_unused(address, generation_id)

    def review_forks(
        self, address: SessionAddress, *, recursive: bool = True
    ) -> tuple[SessionAddress, ...]:
        """The live review forks that follow one live Session, oldest first.

        Review ownership is captured in the original scope and survives source
        moves. Nested review forks follow too unless ``recursive=False`` asks
        only for direct reviews. Archive and delete take the whole tree along,
        so a caller guarding the Session's Runs must guard theirs as well.
        """
        _validate_session_id(address.session_id)
        return self._store.review_forks(address, recursive=recursive)

    async def runs_moving_with_identity_agent(
        self, agent_id: str, session_runs: Sequence[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """Which exact Session/Run pairs belong to the Identity Agent's rename."""
        return await self._store.run_async(
            self._store.runs_moving_with_identity_agent, agent_id, session_runs
        )

    def retarget_identity_agent_sessions(self, old_agent_id: str, new_agent_id: str) -> None:
        """Move every global Session of an Identity Agent to its new id, live and archived.

        The archived ones and the scope of the Agent's ``session`` archive entries
        follow in the same transaction, so a restore brings them back to the
        renamed Agent. Archived Sessions that an archived Agent of the old id
        holds in its own entry, or that an Extension manages, stay. Only
        Sessions still owned by ``old_agent_id`` move, so a repeated call after
        an interruption finishes the move.
        """
        if self._store.retarget_identity_agent(old_agent_id, new_agent_id):
            self._archive_ledger.notify_changed()
