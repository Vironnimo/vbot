"""The archive: deleted Identity Agents, Projects and Sessions as restorable archive entries.

An archive entry is one archived unit with its Sessions and payload files. The
Session domain keeps the entry rows beside the Sessions they hold
(:class:`~core.sessions.SessionArchiveLedger`); the Agent and Project stores move
their own files (``archive_files``/``restore_files``). This service owns the
policies that compose them: the payload layout ``archive/entries/<entry_id>/``,
the guards around each operation, restore checks, purges, startup recovery and
the owner log lines.

Archiving the same id again creates another entry; no operation replaces or
deletes another entry's payload. Callers hold the automation reference lock
(``AutomationReferences.lock``) across an archive or restore, so the reference
checks here and the change they admit are one step; the Run admission guards are
taken here. Once started, the retention sweep deletes entries whose retention
period has ended (``_retention.py``) and Ephemeral Sessions that have been idle
for ``EPHEMERAL_SESSION_LIFETIME``.
"""

from __future__ import annotations

import builtins
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from typing import TYPE_CHECKING

from core.archive import _operations, _purge, _read_model, _recovery, _restore
from core.archive._retention import RetentionSweeper, default_retention_days
from core.archive._types import (
    AgentArchiveOutcome,
    ArchiveEntryDetail,
    ArchivePage,
    KeptEntry,
    ProjectArchiveOutcome,
    PurgeOutcome,
    PurgePreview,
    RestoreCheck,
    RestoreOutcome,
    SessionArchiveOutcome,
    SkippedPurge,
)
from core.archive.errors import (
    ArchiveAgentBusyError,
    ArchivePurgeConfirmationExpiredError,
    ArchivePurgeConfirmationLimitError,
    ArchiveSubjectInUseError,
)
from core.runs import RunAdmissionBlockedError
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_KIND_SESSION,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_STATE_PURGING,
    EPHEMERAL_SESSION_LIFETIME,
    SESSION_EPHEMERAL_META_KEY,
    ArchiveEntry,
    ArchiveEntryCursor,
    ArchiveEntryFilter,
    ArchiveEntryNotFoundError,
    ArchiveScope,
    SessionAddress,
)
from core.sessions.errors import EphemeralSessionNotExpiredError, SessionNotFoundError
from core.tools.terminal_manager import TerminalOwner
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp

from . import _restore_plan

if TYPE_CHECKING:
    from core.agents import AgentStore
    from core.automation import AutomationReferences
    from core.database import SnapshotBarrier
    from core.projects import AgentResolver, ProjectStore
    from core.runs import ChatRunManager
    from core.sessions import ChatSessionManager
    from core.skills import SkillPolicyService
    from core.tools.command_manager import CommandManager
    from core.tools.scratch_areas import ScratchAreas
    from core.tools.terminal_manager import TerminalManager

_LOGGER = get_logger("archive")

# Purges walk all entries of a filter in pages of this size.
_PURGE_PAGE = 200
_PURGE_CONFIRMATION_SECONDS = 300
_PURGE_CONFIRMATION_LIMIT = 32
_PURGE_CONFIRMATION_ID_LIMIT = 100_000
# One sweep deletes at most this many expired Ephemeral Sessions; the next
# sweep continues.
_EPHEMERAL_PAGE = 100
# Actor and purge reason of an expired Ephemeral Session in the owner log lines.
_EPHEMERAL_ACTOR = "ephemeral"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _keep_agent_secrets(*_agent_ids: str) -> None:
    return None


async def _release_nothing(_sessions: Sequence[SessionAddress]) -> None:
    return None


def _keep_session_secrets(
    _revocation_id: str, _sessions: Sequence[SessionAddress], _generation_ids: frozenset[str]
) -> bool:
    return True


def _in_scope(address: SessionAddress, scope: ArchiveScope) -> bool:
    return address.project_id == scope.project_id and (
        scope.agent_id is None or address.agent_id in (scope.agent_id, *scope.private_agent_ids)
    )


@dataclass(frozen=True)
class ArchiveServices:
    """The owners an archive operation composes.

    ``agent_references`` names the Channels and live automations that keep an
    Identity Agent from being archived; ``import_usage`` brings the usage ledger
    up to date before a purge; ``invalidate_project`` drops a Project's Team and
    Skill caches; ``retention_days`` reads the current retention period in days
    (``None`` keeps entries until they are deleted) and raises
    :class:`ArchiveRetentionUnknownError` when it cannot be read reliably;
    ``clock`` is the current UTC time retention compares with;
    ``close_session_transports`` closes what stays open for archived Sessions:
    Provider transports (such as a Codex WebSocket) and Portals; ``remove_session_secrets``
    revokes the Session Secrets and pass-through grants of committed members,
    which a restore does not bring back. It blocks and repeats safely.
    Agent Secret grants that name an archived Identity Agent's id stay for its
    restore: ``move_agent_secrets(old, new)`` moves them to the id a restore
    gives it, ``release_agent_secrets`` drops them when its entry is purged.
    Both block and repeat safely.
    """

    data_dir: Path
    sessions: ChatSessionManager
    agents: AgentStore
    projects: ProjectStore
    agent_resolver: AgentResolver
    runs: ChatRunManager
    automation: AutomationReferences
    terminals: TerminalManager
    commands: CommandManager
    scratch_areas: ScratchAreas
    snapshot_barrier: SnapshotBarrier
    agent_references: Callable[[str], Awaitable[Sequence[str]]]
    import_usage: Callable[[], None]
    remove_agent_from_recall: Callable[[str], Awaitable[None]]
    remove_session_from_recall: Callable[[str, str, str | None], Awaitable[None]]
    invalidate_agent_skills: Callable[[str], None]
    invalidate_project: Callable[[str], None]
    retention_days: Callable[[], int | None] = default_retention_days
    clock: Callable[[], datetime] = _utc_now
    close_session_transports: Callable[[Sequence[SessionAddress]], Awaitable[None]] = (
        _release_nothing
    )
    remove_session_secrets: Callable[[str, Sequence[SessionAddress], frozenset[str]], bool] = (
        _keep_session_secrets
    )
    move_agent_secrets: Callable[[str, str], object] = _keep_agent_secrets
    release_agent_secrets: Callable[[str], object] = _keep_agent_secrets
    skill_policy: SkillPolicyService | None = None
    session_secrets_cleanup_lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class _PurgeConfirmation:
    expires_at: float
    entry_ids: tuple[str, ...]
    kept_ids: tuple[str, ...]

    @property
    def size(self) -> int:
        return len(self.entry_ids) + len(self.kept_ids)


class ArchiveService:
    """Archive, restore, purge and read archive entries, and delete them after retention."""

    def __init__(self, services: ArchiveServices) -> None:
        self._services = services
        # Only the serving Event Loop creates or consumes confirmations.
        self._purge_confirmations: dict[str, _PurgeConfirmation] = {}
        # Set by stop(): purges end before their next Session or tree.
        self._stopping = threading.Event()
        self._ephemeral_offset = 0
        self._retention = RetentionSweeper(
            services, self._stopping, self._notify, self.expire_ephemeral_sessions
        )

    # -- Retention ---------------------------------------------------------------

    def start(self) -> None:
        """Start the retention sweep; call inside the serving Event Loop.

        The first sweep runs a minute later, then one every hour. Never started
        in a safe startup mode.
        """
        self._retention.start()

    def stop(self) -> None:
        """Stop the retention sweep; a purge in progress ends before its next Session."""
        self._retention.stop()

    async def aclose(self) -> None:
        """Stop the retention sweep and wait for the purge in progress to end."""
        await self._retention.aclose()

    def retention_changed(self) -> None:
        """Sweep at once because the retention period changed; any thread."""
        self._retention.wake()

    async def expire_ephemeral_sessions(self) -> int:
        """Delete the Ephemeral Sessions idle for ``EPHEMERAL_SESSION_LIFETIME``; how many.

        Each goes the way of a permanent Session delete: archived with its
        review forks, then purged. One with an active or queued Run, or one a
        live automation pins, stays for a later sweep. The retention sweep calls
        this; it takes the automation reference lock itself.
        """
        services = self._services
        sessions = services.sessions
        before = format_canonical_timestamp(services.clock() - EPHEMERAL_SESSION_LIFETIME)
        offset = self._ephemeral_offset
        addresses = await sessions.run_async(
            sessions.expired_ephemeral_addresses, before, limit=_EPHEMERAL_PAGE, offset=offset
        )
        if offset and not addresses:
            offset = 0
            addresses = await sessions.run_async(
                sessions.expired_ephemeral_addresses, before, limit=_EPHEMERAL_PAGE
            )
        archived = 0
        deleted = 0
        for address in addresses:
            if self._stopping.is_set():
                break
            try:
                async with services.automation.lock:
                    outcome = await self.archive_session(
                        address, actor=_EPHEMERAL_ACTOR, ephemeral_expiry=True
                    )
            except (
                ArchiveSubjectInUseError,
                RunAdmissionBlockedError,
                SessionNotFoundError,
                EphemeralSessionNotExpiredError,
            ) as exc:
                _LOGGER.debug(
                    "Expired Ephemeral Session stays for a later sweep (agent=%s session=%s "
                    "project=%s): %s",
                    address.agent_id,
                    address.session_id,
                    address.project_id or "-",
                    exc,
                )
                continue
            except Exception:
                _LOGGER.warning(
                    "Could not delete an expired Ephemeral Session (agent=%s session=%s "
                    "project=%s); a later sweep retries it",
                    address.agent_id,
                    address.session_id,
                    address.project_id or "-",
                    exc_info=True,
                )
                continue
            # The archive transaction records expiry before any interruptible cleanup.
            # A later sweep retries it even if the purge never started.
            archived += 1
            try:
                purge = await self.purge(
                    [outcome.entry_id], reason=_EPHEMERAL_ACTOR, actor=_EPHEMERAL_ACTOR
                )
            except Exception:
                purge = None
                _LOGGER.warning(
                    "Could not purge an expired Ephemeral Session (agent=%s session=%s "
                    "project=%s entry=%s); it stays in the archive",
                    address.agent_id,
                    address.session_id,
                    address.project_id or "-",
                    outcome.entry_id,
                    exc_info=True,
                )
            if purge is not None and (purge.purged or purge.pending):
                deleted += 1
            elif purge is not None and purge.skipped:
                _LOGGER.warning(
                    "Could not purge an expired Ephemeral Session (agent=%s session=%s "
                    "project=%s entry=%s): %s; it stays in the archive",
                    address.agent_id,
                    address.session_id,
                    address.project_id or "-",
                    outcome.entry_id,
                    purge.skipped[0].reason,
                )
        # A full page of pinned or busy Sessions must not occupy every later
        # sweep. Successful archives already left the live candidate list.
        self._ephemeral_offset = (
            offset + len(addresses) - archived if len(addresses) == _EPHEMERAL_PAGE else 0
        )
        return deleted

    def add_changed_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call ``callback`` after any archive entry changed; returns its removal."""
        return self._services.sessions.archive_ledger.add_changed_callback(callback)

    # -- Archive -----------------------------------------------------------------

    async def archive_agent(self, agent_id: str, *, actor: str = "rpc") -> AgentArchiveOutcome:
        """Move an Identity Agent with its files and live global Sessions into a new entry.

        Refuses with :class:`ArchiveSubjectInUseError` while a Channel or a live
        automation targets the Agent and with ``RunAdmissionBlockedError`` while
        it has active or queued Runs. A Workspace outside the Agent's directory
        stays where it is. The Agent's id leaves every delegation list.
        """
        services = self._services
        private_agents = await services.sessions.run_async(services.agents.private_agents, agent_id)
        private_ids = tuple(sorted(agent.id for agent in private_agents))
        agent_ids = (agent_id, *private_ids)
        scope = ArchiveScope(agent_id=agent_id, private_agent_ids=private_ids)
        async with AsyncExitStack() as guards:
            for member_id in agent_ids:
                try:
                    await guards.enter_async_context(
                        services.runs.agent_admission_guard(member_id, project_id=None)
                    )
                except RunAdmissionBlockedError as error:
                    raise ArchiveAgentBusyError(member_id) from error
            for member_id in agent_ids:
                references = await services.agent_references(member_id)
                if references:
                    raise ArchiveSubjectInUseError(ARCHIVE_KIND_AGENT, member_id, references)
            async with self._scope_review_guard(scope) as (addresses, reviews):
                for member_id in agent_ids:
                    await services.terminals.close_agent_scope(member_id, None)
                    await services.commands.close_agent_scope(member_id, None)
                await self._close_review_work(reviews)
                scratch_roots = await services.scratch_areas.roots_for_archive(addresses)
                async with services.snapshot_barrier.compound_mutation_async():
                    outcome = await services.sessions.run_async(
                        _operations.archive_agent, services, agent_id, private_ids
                    )
                    archived_reviews = await self._finish_scope_archive(
                        outcome.entry_id, scope, reviews
                    )
                    outcome = replace(outcome, review_addresses=archived_reviews)
                await services.scratch_areas.remove_areas(scratch_roots)
                await self._close_session_transports(addresses)
            # The archive has succeeded; what follows only brings caches, listeners
            # and the Recall index in step, so a failure there never hides it.
            for member_id in agent_ids:
                try:
                    services.invalidate_agent_skills(member_id)
                except Exception:
                    _LOGGER.exception(
                        "Could not drop an archived Agent's Skills (agent=%s)", member_id
                    )
        self._notify()
        _LOGGER.info(
            "Archive entry created (entry=%s kind=agent subject=%s sessions=%d policies=%d "
            "private_agents=%d actor=%s)",
            outcome.entry_id,
            agent_id,
            outcome.session_count,
            len(outcome.policy_agent_ids),
            len(private_ids),
            actor,
        )
        for member_id in agent_ids:
            await services.remove_agent_from_recall(member_id)
        return outcome

    async def archive_project(
        self, project_id: str, *, copy_identity_files: bool = False, actor: str = "rpc"
    ) -> ProjectArchiveOutcome:
        """Move a Project's Anchor and Sessions into a new entry; its repo is never touched.

        Identity Agents whose default Project it is lose that default first; an
        Agent whose Workspace was elsewhere gets its default Workspace back,
        copying the identity files along with ``copy_identity_files``. Identity
        Sessions working in the Project keep it and refuse Runs until a restore. Refuses with
        :class:`ArchiveSubjectInUseError` while a live automation targets the
        Project and with ``RunAdmissionBlockedError`` while it has Runs.
        """
        services = self._services
        scope = ArchiveScope(project_id=project_id)
        await services.sessions.run_async(services.projects.get, project_id)
        async with (
            services.projects.move_guard(project_id),
            services.runs.project_admission_guard(project_id),
        ):
            references = await services.sessions.run_async(
                services.automation.project_references, project_id
            )
            if references:
                raise ArchiveSubjectInUseError(
                    ARCHIVE_KIND_PROJECT,
                    project_id,
                    [reference.label for reference in references],
                    [reference.to_dict() for reference in references],
                )
            async with self._scope_review_guard(scope) as (addresses, reviews):
                await services.terminals.close_project_scope(project_id)
                await services.commands.close_project_scope(project_id)
                await self._close_review_work(reviews)
                scratch_roots = await services.scratch_areas.roots_for_archive(addresses)
                async with services.snapshot_barrier.compound_mutation_async():
                    outcome = await services.sessions.run_async(
                        lambda: _operations.archive_project(
                            services, project_id, copy_identity_files=copy_identity_files
                        )
                    )
                    archived_reviews = await self._finish_scope_archive(
                        outcome.entry_id, scope, reviews
                    )
                    outcome = replace(outcome, review_addresses=archived_reviews)
                await services.scratch_areas.remove_areas(scratch_roots)
                await self._close_session_transports(addresses)
        try:
            services.invalidate_project(project_id)
        except Exception:
            _LOGGER.exception(
                "Could not drop an archived Project's caches (project=%s)", project_id
            )
        self._notify()
        _LOGGER.info(
            "Archive entry created (entry=%s kind=project subject=%s sessions=%d "
            "affected_agents=%d actor=%s)",
            outcome.entry_id,
            project_id,
            outcome.session_count,
            len(outcome.affected_agent_ids),
            actor,
        )
        return outcome

    @asynccontextmanager
    async def _scope_review_guard(
        self, scope: ArchiveScope
    ) -> AsyncIterator[tuple[tuple[SessionAddress, ...], tuple[SessionAddress, ...]]]:
        """Extend the held scope guard to reviews that retained another owner."""
        services = self._services
        addresses = await services.sessions.run_async(
            services.sessions.archive_ledger.scope_addresses, scope
        )
        reviews = tuple(address for address in addresses if not _in_scope(address, scope))
        guard = services.runs.session_admission_guard(*reviews) if reviews else nullcontext()
        async with guard:
            references = (
                await services.sessions.run_async(services.automation.session_references, *reviews)
                if reviews
                else ()
            )
            if references:
                raise ArchiveSubjectInUseError(
                    ARCHIVE_KIND_PROJECT if scope.project_id else ARCHIVE_KIND_AGENT,
                    scope.project_id or scope.agent_id or "",
                    [reference.label for reference in references],
                    [reference.to_dict() for reference in references],
                )
            yield addresses, reviews

    async def _close_review_work(self, addresses: Sequence[SessionAddress]) -> None:
        for address in addresses:
            await self._services.terminals.close_scope(
                TerminalOwner(address.project_id, address.agent_id, address.session_id)
            )
            await self._services.commands.close_scope(address)

    async def _close_session_transports(self, addresses: Sequence[SessionAddress]) -> None:
        # Only a resource release: a failure must never hide a finished archive.
        try:
            await self._services.close_session_transports(addresses)
        except Exception:
            _LOGGER.exception("Could not close archived Sessions' Provider transports")

    async def _finish_scope_archive(
        self, entry_id: str, scope: ArchiveScope, prepared: Sequence[SessionAddress]
    ) -> tuple[SessionAddress, ...]:
        """Use the membership that actually committed for resource and UI cleanup."""
        services = self._services

        def finish() -> tuple[SessionAddress, ...]:
            entry = self._require_entry(entry_id)
            reviews = tuple(
                member.address
                for member in services.sessions.archive_ledger.members(entry.entry_key, limit=None)
                if not _in_scope(member.address, scope)
            )
            return reviews

        reviews = await services.sessions.run_async(finish)
        # Like a Session archive, an idle review created after guard acquisition
        # can join at commit. Close its retained work as well.
        await self._close_review_work([address for address in reviews if address not in prepared])
        return reviews

    async def archive_session(
        self, address: SessionAddress, *, actor: str = "rpc", ephemeral_expiry: bool = False
    ) -> SessionArchiveOutcome:
        """Move one live Session with its live review forks into a new entry.

        For an Identity Agent whose current Session it was, or one of those
        review forks, the current Session moves to the most recently active
        remaining one; with none left the pointer is cleared and
        ``next_session_id`` is ``None``. Refuses with
        :class:`ArchiveSubjectInUseError` while a live automation runs in the
        Session or a review fork and with ``RunAdmissionBlockedError`` while one
        of them has Runs, such as a review that is still running.
        ``ephemeral_expiry`` records the expiry intent with the archive commit,
        so the sweep retries permanent deletion after an interrupted cleanup.
        """
        services = self._services
        sessions = services.sessions
        members = (address, *await sessions.run_async(sessions.review_forks, address))
        async with services.runs.session_admission_guard(*members):
            references = await sessions.run_async(services.automation.session_references, *members)
            if references:
                raise ArchiveSubjectInUseError(
                    ARCHIVE_KIND_SESSION,
                    address.session_id,
                    [reference.label for reference in references],
                    [reference.to_dict() for reference in references],
                )
            await sessions.get_async(address)
            ephemeral_idle_before = None
            if ephemeral_expiry:
                # The candidate list can predate a completed Run. Check again
                # while admission is blocked, before closing any retained work.
                summary = await sessions.run_async(sessions.summary, address)
                ephemeral_idle_before = format_canonical_timestamp(
                    services.clock() - EPHEMERAL_SESSION_LIFETIME
                )
                if (
                    summary is None
                    or summary["last_active_at"] >= ephemeral_idle_before
                    or not await sessions.metadata_value_async(address, SESSION_EPHEMERAL_META_KEY)
                ):
                    raise EphemeralSessionNotExpiredError

            def current_members() -> dict[str, str]:
                removed: dict[str, str] = {}
                for agent_id in {
                    member.agent_id for member in members if member.project_id is None
                }:
                    current = services.agents.get(agent_id).current_session_id
                    if any(
                        member.project_id is None
                        and member.agent_id == agent_id
                        and member.session_id == current
                        for member in members
                    ):
                        removed[agent_id] = current
                return removed

            removed_currents = await sessions.run_async(current_members)
            for member in members:
                await services.terminals.close_scope(
                    TerminalOwner(member.project_id, member.agent_id, member.session_id)
                )
                await services.commands.close_scope(member)
            # Resolve roots while their live Session metadata is still readable. A
            # Sub-Agent on its own must never remove its Parent's shared area.
            scratch_roots = await services.scratch_areas.roots_for_archive(members)
            # Archiving the rows and moving the current pointer is one unit for data snapshots.
            async with services.snapshot_barrier.compound_mutation_async():
                ref = await sessions.archive(
                    address,
                    facts={
                        _operations.SESSION_SECRETS_PENDING: True,
                        **({"ephemeral_expiry": True} if ephemeral_expiry else {}),
                    },
                    cleanup_pending=True,
                    ephemeral_idle_before=ephemeral_idle_before,
                )
                archived_addresses = members
                next_session_id = None
                try:

                    def finish() -> tuple[tuple[SessionAddress, ...], dict[str, str]]:
                        entry = self._require_entry(ref.entry_id)
                        archived = tuple(
                            member.address
                            for member in sessions.archive_ledger.members(
                                entry.entry_key, limit=None
                            )
                        )
                        return archived, _operations.cleanup_currents(services, entry)

                    archived_addresses, currents = await sessions.run_async(finish)
                    if address.project_id is None:
                        next_session_id = currents.get(address.agent_id) or None
                except Exception:
                    _LOGGER.exception(
                        "Archive cleanup failed; it completes at the next start (entry=%s)",
                        ref.entry_id,
                    )
            await services.scratch_areas.remove_areas(scratch_roots)
            await self._close_session_transports(archived_addresses)
            # Review forks carry a reflection Run kind, which keeps them out of Recall.
            await services.remove_session_from_recall(
                address.agent_id, address.session_id, address.project_id
            )
        _LOGGER.info(
            "Archive entry created (entry=%s kind=session subject=%s agent=%s project=%s "
            "sessions=%d actor=%s)",
            ref.entry_id,
            address.session_id,
            address.agent_id,
            address.project_id or "-",
            len(members),
            actor,
        )
        return SessionArchiveOutcome(
            ref.entry_id, address, next_session_id, bool(removed_currents), archived_addresses
        )

    # -- Restore -----------------------------------------------------------------

    async def restore_check(self, entry_id: str, *, target_id: str | None = None) -> RestoreCheck:
        """What a restore would meet: every blocker and warning at once; changes nothing."""
        return await self._services.sessions.run_async(
            _restore_plan.check, self._services, entry_id, target_id
        )

    async def restore(
        self, entry_id: str, *, target_id: str | None = None, actor: str = "rpc"
    ) -> RestoreOutcome:
        """Bring an entry's Agent, Project or Sessions back, under ``target_id`` when given.

        A taken id or Session address refuses with
        :class:`~core.archive.errors.ArchiveRestoreConflictError`; restoring under
        another id avoids it. Other blockers refuse with
        :class:`~core.archive.errors.ArchiveNotRestorableError`. Under a new id
        the Sessions lose their Channel routing, and delegation grants, roots and
        Sub-Agent links follow the new id. The entry is gone afterwards.
        """
        services = self._services
        entry = await services.sessions.run_async(self._require_entry, entry_id)
        target = entry.subject_id if target_id is None else target_id
        async with self._restore_guard(entry, target):
            outcome = await services.sessions.run_async(
                _restore.restore, services, entry_id, target_id
            )
            if entry.kind == ARCHIVE_KIND_AGENT:
                for member_id in (target, *outcome.private_agent_ids):
                    services.invalidate_agent_skills(member_id)
            elif entry.kind == ARCHIVE_KIND_PROJECT:
                services.invalidate_project(target)
        self._notify()
        _LOGGER.info(
            "Archive entry restored (entry=%s kind=%s subject=%s target=%s sessions=%d actor=%s)",
            entry_id,
            entry.kind,
            entry.subject_id,
            target,
            len(outcome.addresses),
            actor,
        )
        return outcome

    @asynccontextmanager
    async def _restore_guard(self, entry: ArchiveEntry, target: str) -> AsyncIterator[None]:
        runs = self._services.runs
        async with AsyncExitStack() as guards:
            if entry.kind == ARCHIVE_KIND_AGENT:
                private_ids = _operations.private_agent_ids(entry)
                for member_id in dict.fromkeys((target, *private_ids)):
                    await guards.enter_async_context(
                        runs.agent_admission_guard(member_id, project_id=None)
                    )
                scope = ArchiveScope(agent_id=entry.agent_id, private_agent_ids=private_ids)
            elif entry.kind == ARCHIVE_KIND_PROJECT:
                await guards.enter_async_context(runs.project_admission_guard(target))
                scope = ArchiveScope(project_id=entry.project_id)
            else:
                scope = None
            members = await self._services.sessions.run_async(
                self._services.sessions.archive_ledger.members, entry.entry_key, limit=None
            )
            renamed = target != entry.subject_id
            # The restored scope's guard covers its retargeted members. Reviews
            # belonging elsewhere keep their addresses and need their own guard.
            addresses = [
                SessionAddress(
                    member.address.project_id,
                    member.address.agent_id,
                    target
                    if scope is None and renamed and not member.review_fork
                    else member.address.session_id,
                )
                for member in members
                if scope is None or not _in_scope(member.address, scope)
            ]
            if addresses:
                await guards.enter_async_context(runs.session_admission_guard(*addresses))
            yield

    # -- Purge -------------------------------------------------------------------

    async def preview_purge(self, filters: ArchiveEntryFilter) -> PurgePreview:
        """Count the exact entries a confirmed bulk delete may claim."""
        entry_ids, kept_ids = await self._services.sessions.run_async(
            self._preview_purge_targets, filters
        )
        if not entry_ids:
            return PurgePreview(None, 0, len(kept_ids))
        now = monotonic()
        confirmation = _PurgeConfirmation(now + _PURGE_CONFIRMATION_SECONDS, entry_ids, kept_ids)
        confirmations = self._purge_confirmations
        for token, preview in tuple(confirmations.items()):
            if preview.expires_at <= now:
                del confirmations[token]
        retained = sum(preview.size for preview in confirmations.values())
        while (
            len(confirmations) >= _PURGE_CONFIRMATION_LIMIT
            or retained + confirmation.size > _PURGE_CONFIRMATION_ID_LIMIT
        ):
            retained -= confirmations.pop(next(iter(confirmations))).size
        token = token_urlsafe(24)
        while token in confirmations:
            token = token_urlsafe(24)
        confirmations[token] = confirmation
        return PurgePreview(token, len(entry_ids), len(kept_ids))

    def _preview_purge_targets(
        self, filters: ArchiveEntryFilter
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        entry_ids: builtins.list[str] = []
        kept_ids: builtins.list[str] = []
        for entry in self._matching_entries(filters):
            if _purge.kept_for_bulk(entry):
                kept_ids.append(entry.entry_id)
            elif entry.state in (ARCHIVE_STATE_ARCHIVED, ARCHIVE_STATE_PURGING):
                entry_ids.append(entry.entry_id)
            if len(entry_ids) + len(kept_ids) > _PURGE_CONFIRMATION_ID_LIMIT:
                raise ArchivePurgeConfirmationLimitError(
                    "Too many items to confirm together. Select fewer items or narrow the filters."
                )
        return tuple(entry_ids), tuple(kept_ids)

    async def purge_confirmed(self, token: str) -> PurgeOutcome:
        """Consume one confirmation and recheck its own entries before deletion."""
        confirmation = self._purge_confirmations.pop(token, None)
        if confirmation is None or confirmation.expires_at <= monotonic():
            raise ArchivePurgeConfirmationExpiredError(
                "This confirmation is no longer available. Open the bulk-delete dialog again."
            )
        entries, initial = await self._services.sessions.run_async(
            self._confirmed_purge_targets, confirmation
        )
        return await self._purge_selected(entries, initial, reason="manual", actor="rpc", bulk=True)

    def _confirmed_purge_targets(
        self, confirmation: _PurgeConfirmation
    ) -> tuple[builtins.list[ArchiveEntry], PurgeOutcome]:
        ledger = self._services.sessions.archive_ledger
        entries: builtins.list[ArchiveEntry] = []
        kept: builtins.list[KeptEntry] = []
        skipped: builtins.list[SkippedPurge] = []
        gone: builtins.list[str] = []
        for entry_id in confirmation.entry_ids:
            entry = ledger.entry(entry_id)
            if entry is None:
                gone.append(entry_id)
            elif protected := _purge.kept_for_bulk(entry):
                kept.append(protected)
            elif entry.state in (ARCHIVE_STATE_ARCHIVED, ARCHIVE_STATE_PURGING):
                entries.append(entry)
            else:
                skipped.append(SkippedPurge(entry_id, _purge.BUSY, entry.state))
        for entry_id in confirmation.kept_ids:
            entry = ledger.entry(entry_id)
            if entry is not None and (protected := _purge.kept_for_bulk(entry)):
                kept.append(protected)
        return entries, PurgeOutcome(gone=tuple(gone), skipped=tuple(skipped), kept=tuple(kept))

    async def purge(
        self,
        entry_ids: Sequence[str] = (),
        *,
        all_matching: ArchiveEntryFilter | None = None,
        reason: str = "manual",
        actor: str = "rpc",
    ) -> PurgeOutcome:
        """Delete entries permanently: their Sessions, payload trees and the entries.

        Give ``entry_ids`` or ``all_matching``. Giving both raises ``ValueError``.
        An unknown id in ``entry_ids`` refuses the whole call with
        ``ArchiveEntryNotFoundError`` and an entry that is neither ``archived``
        nor ``purging`` with ``ArchiveEntryBusyError``,
        before anything is deleted; ``all_matching`` skips such entries and keeps
        ``archived`` entries that may hold the user's folders, reported as kept:
        only naming one deletes it. Recorded
        usage first reaches the usage ledger, so usage totals stay; when that
        fails, nothing is deleted or claimed: an ``archived`` entry is reported
        skipped and stays restorable. An entry whose deletion does not finish,
        because of a failure partway or :meth:`stop` (checked before each Session and
        file), is reported pending and stays
        ``purging`` with what is left; the retention sweep continues it, and
        purging it again continues it at once. An entry another operation took
        between that check and the purge is reported skipped (still held, nothing
        deleted) or gone (no longer in the archive).
        """
        if entry_ids and all_matching is not None:
            raise ValueError("Specify either archive entry ids or a bulk purge filter")
        entries, kept = await self._services.sessions.run_async(
            self._purge_targets, entry_ids, all_matching
        )
        return await self._purge_selected(
            entries,
            PurgeOutcome(kept=kept),
            reason=reason,
            actor=actor,
            bulk=all_matching is not None,
        )

    async def _purge_selected(
        self,
        entries: Sequence[ArchiveEntry],
        initial: PurgeOutcome,
        *,
        reason: str,
        actor: str,
        bulk: bool,
    ) -> PurgeOutcome:
        if not entries:
            return initial
        try:
            outcome = await _purge.PURGE_WORKERS.run(
                _purge.purge_entries,
                self._services,
                entries,
                reason=reason,
                actor=actor,
                stopping=self._stopping,
                bulk=bulk,
            )
        finally:
            self._notify()
        if outcome.pending:
            self._retention.wake()
        return replace(
            outcome,
            kept=initial.kept + outcome.kept,
            gone=initial.gone + outcome.gone,
            skipped=initial.skipped + outcome.skipped,
        )

    def _matching_entries(self, filters: ArchiveEntryFilter) -> Iterator[ArchiveEntry]:
        ledger = self._services.sessions.archive_ledger
        cursor: ArchiveEntryCursor | None = None
        while True:
            found = ledger.page(filters, cursor=cursor, limit=_PURGE_PAGE)
            yield from found.entries
            cursor = found.next_cursor
            if cursor is None:
                return

    def _purge_targets(
        self, entry_ids: Sequence[str], all_matching: ArchiveEntryFilter | None
    ) -> tuple[builtins.list[ArchiveEntry], tuple[KeptEntry, ...]]:
        """The entries to purge, and those a purge of every matching entry keeps."""
        ledger = self._services.sessions.archive_ledger
        if all_matching is not None:
            entries: builtins.list[ArchiveEntry] = []
            kept: builtins.list[KeptEntry] = []
            for entry in self._matching_entries(all_matching):
                if protected := _purge.kept_for_bulk(entry):
                    kept.append(protected)
                elif entry.state in (ARCHIVE_STATE_ARCHIVED, ARCHIVE_STATE_PURGING):
                    entries.append(entry)
            return entries, tuple(kept)
        found_entries = {entry_id: ledger.entry(entry_id) for entry_id in dict.fromkeys(entry_ids)}
        missing = [entry_id for entry_id, entry in found_entries.items() if entry is None]
        if missing:
            raise ArchiveEntryNotFoundError(*missing)
        resolved = [entry for entry in found_entries.values() if entry is not None]
        for entry in resolved:
            if entry.state not in (ARCHIVE_STATE_ARCHIVED, ARCHIVE_STATE_PURGING):
                raise _restore_plan.busy_error(entry)
        return resolved, ()

    # -- Reads -------------------------------------------------------------------

    async def list(
        self,
        filters: ArchiveEntryFilter,
        *,
        cursor: ArchiveEntryCursor | None = None,
        limit: int = 50,
    ) -> ArchivePage:
        """One page of entries, newest first, with the retention period and each ``purge_at``."""
        return await self._services.sessions.run_async(
            _read_model.page, self._services, filters, cursor, limit
        )

    async def show(
        self, entry_id: str, *, session_limit: int = 100, session_offset: int = 0
    ) -> ArchiveEntryDetail:
        """One entry with its first Sessions, payload state and restore check."""
        return await self._services.sessions.run_async(
            _read_model.show, self._services, entry_id, session_limit, session_offset
        )

    # -- Recovery ----------------------------------------------------------------

    def recover(self) -> None:
        """Finish or undo interrupted archive operations; blocking, for startup.

        Adopts archived Sessions an older vBot left without an entry and orphan
        ``archive/entries/arc_*`` payloads, rolls back interrupted archives and
        restores, and completes their cleanup and follow-up.
        """
        if _recovery.recover(self._services):
            self._notify()

    def _require_entry(self, entry_id: str) -> ArchiveEntry:
        entry = self._services.sessions.archive_ledger.entry(entry_id)
        if entry is None:
            raise ArchiveEntryNotFoundError(entry_id)
        return entry

    def _notify(self) -> None:
        self._services.sessions.archive_ledger.notify_changed()


__all__ = ["ArchiveService", "ArchiveServices"]
