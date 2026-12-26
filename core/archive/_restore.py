"""Restoring an archive entry: the read-only check, the restore and its follow-up.

Blocking steps for the Session database's pool. A restore claims the entry
(``restoring``), moves the payload back and makes the Sessions live in one
transaction (``restored``), including proven Parent links and Working Project
associations; a failure before that commit moves the files back and returns the
entry to ``archived``. The follow-up (roster, grants, roots, empty payload
directories) is idempotent, runs again from startup recovery after a crash,
and deletes the entry last. Startup recovery
never moves files that are live again back into the archive: it finishes such a
restore or leaves them in place (see ``_restore_recovery.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack, suppress
from typing import TYPE_CHECKING, Any

from core.agents import AgentError, AgentNotFoundError
from core.archive._operations import (
    SESSION_SECRETS_PENDING,
    cleanup_agent,
    cleanup_currents,
    cleanup_session_secrets,
    holds_agent_id_grants,
    private_agent_facts,
    private_agent_ids,
    prune_empty_parents,
    reroot_agents,
    stored_path,
    valid_creation_stamp,
)
from core.archive._types import (
    RestoreOutcome,
    RestoreProblem,
)
from core.archive.errors import (
    ArchivedSessionSecretsPendingError,
    ArchiveNotRestorableError,
    ArchiveRestoreConflictError,
)
from core.projects import ProjectNotFoundError
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_KIND_SESSION,
    ArchiveAddressTakenError,
    ArchiveEntry,
    ArchiveMembersManagedError,
    SessionAddress,
)
from core.utils.file_status import exists_strict, is_dir_strict
from core.utils.ids import has_id_entry
from core.utils.logging import get_logger
from core.utils.ssh_authority import require_ssh_work, ssh_work_authority
from core.utils.tree_move import move_tree

from ._restore_plan import (
    PAYLOAD_PROBLEMS,
    RestorePlan,
    addresses_taken,
    plan_restore,
    raise_blockers,
    require_entry,
    skill_policy_problem,
)

if TYPE_CHECKING:
    from core.archive.archive import ArchiveServices

_LOGGER = get_logger("archive")


def restore(services: ArchiveServices, entry_id: str, target_id: str | None) -> RestoreOutcome:
    """Restore one entry, under ``target_id`` when given, and run its follow-up.

    Raises :class:`ArchiveRestoreConflictError` when the target's id or Session
    addresses are taken, :class:`ArchiveEntryBusyError` when another operation
    holds the entry and :class:`ArchiveNotRestorableError` for every other blocker,
    such as member Sessions an Extension manages (``owner_managed``).
    """
    ledger = services.sessions.archive_ledger
    plan = plan_restore(services, require_entry(services, entry_id), target_id)
    raise_blockers(plan)
    entry = plan.entry
    target = plan.check.target_id
    renamed = target != entry.subject_id
    restore_plan: dict[str, Any] = {"target_id": target, "strip_channel_keys": renamed}
    if entry.kind in (ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT):
        restore_plan["source_created_at"] = plan.source_created_at
    if entry.kind == ARCHIVE_KIND_AGENT:
        restore_plan["workspace"] = plan.workspace
        restore_plan["root_project_id"] = plan.root_project_id
        restore_plan["private_agents"] = [
            {
                "agent_id": member.agent_id,
                "source_created_at": member.source_created_at,
                "workspace": member.workspace,
                "root_project_id": member.root_project_id,
            }
            for member in plan.private_agents
        ]
    if plan.workspace_move is not None:
        restore_plan["workspace_destination"] = str(plan.workspace_move[1])
    with services.snapshot_barrier.compound_mutation(), ExitStack() as projects:
        roots = {
            member.root_project_id
            for member in plan.private_agents
            if member.root_project_id is not None
        }
        if plan.root_project_id is not None:
            roots.add(plan.root_project_id)
        scoped_ssh = ssh_work_authority() is not True
        if roots or entry.kind in (ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT):
            projects.enter_context(services.agents.lifecycle_guard())
        if roots or scoped_ssh:
            projects.enter_context(
                services.projects.configuration_guard(
                    moving_project=target if entry.kind == ARCHIVE_KIND_PROJECT else None
                )
            )
        for root in roots:
            services.projects.get(root)
        if scoped_ssh:
            for binding in ledger.member_working_locations(entry.entry_key):
                if binding.ssh_directory is not None:
                    require_ssh_work(binding.ssh_directory)
                if binding.project_id is not None:
                    # A removed Project still prevents this Session from running.
                    with suppress(ProjectNotFoundError):
                        services.projects.get(binding.project_id)
        if renamed and entry.kind == ARCHIVE_KIND_AGENT and services.skill_policy is not None:
            projects.enter_context(services.skill_policy.exclusive())
            if policy_problem := skill_policy_problem(services):
                raise ArchiveNotRestorableError(entry_id, (policy_problem,))
        try:
            cleanup_session_secrets(services, entry)
        except ArchivedSessionSecretsPendingError as error:
            raise ArchiveNotRestorableError(
                entry_id, (RestoreProblem(error.code, str(error)),)
            ) from error
        entry = ledger.begin_restore(entry.entry_id, restore_plan)
        try:
            if entry.cleanup_pending:
                if entry.kind == ARCHIVE_KIND_AGENT:
                    cleanup_agent(services, entry)
                    entry = require_entry(services, entry_id)
                else:
                    cleanup_currents(services, entry)
            if entry.kind in (ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT):
                # Cleanup can record grants and repair their holders' or rooted
                # Agents' current pointers. Capture revisions after those writes.
                restore_plan["follow_up_versions"] = _association_versions(
                    services, entry, before_move=True
                )
                ledger.update_facts(entry.entry_key, {"restore_plan": restore_plan})
            addresses = _move_and_commit(services, plan, target, renamed)
        except ArchiveAddressTakenError as error:
            _abort(services, plan)
            raise ArchiveRestoreConflictError(
                entry.entry_id, entry.kind, (addresses_taken(error.addresses),)
            ) from error
        except ArchiveMembersManagedError as error:
            _abort(services, plan)
            raise ArchiveNotRestorableError(
                entry.entry_id,
                (
                    RestoreProblem(
                        "owner_managed",
                        "an Extension manages its Sessions; use that Extension to resume them",
                    ),
                ),
            ) from error
        except BaseException:
            _abort(services, plan)
            raise
    restored = ledger.entry_by_key(entry.entry_key)
    grant_agent_ids = follow_up(services, restored) if restored is not None else ()
    return RestoreOutcome(
        entry_id=entry.entry_id,
        kind=entry.kind,
        subject_id=entry.subject_id,
        target_id=target,
        addresses=addresses,
        warnings=tuple(
            warning for warning in plan.check.warnings if warning.code != SESSION_SECRETS_PENDING
        ),
        grant_agent_ids=grant_agent_ids,
        private_agent_ids=private_agent_ids(entry),
    )


def follow_up(
    services: ArchiveServices, entry: ArchiveEntry, *, replay: bool = False
) -> tuple[str, ...]:
    """Finish a ``restored`` entry, then delete it.

    Roster position, delegation grants, default Projects and empty payload
    directories. Returns the Agents whose delegation lists name a restored Agent again.
    """
    ledger = services.sessions.archive_ledger
    grant_agent_ids: tuple[str, ...] = ()
    if entry.kind != ARCHIVE_KIND_SESSION and not entry.facts.get("follow_up_complete"):
        with services.snapshot_barrier.compound_mutation(), services.agents.lifecycle_guard():
            grant_agent_ids = _restore_associations(services, entry, replay=replay)
            ledger.update_facts(entry.entry_key, {"follow_up_complete": True})
    for tree in entry.trees:
        path = stored_path(services, tree.path)
        if not exists_strict(path):
            prune_empty_parents(services, path)
    ledger.finish_restore(entry.entry_key)
    return grant_agent_ids


def _association_versions(
    services: ArchiveServices, entry: ArchiveEntry, *, before_move: bool = False
) -> dict[str, Any]:
    """Record observed revisions while the Agent lifecycle is locked."""
    if entry.kind == ARCHIVE_KIND_PROJECT:
        roots: dict[str, str] = {}
        for record in entry.facts.get("unrooted_agents") or ():
            if not isinstance(record, Mapping) or not isinstance(
                agent_id := record.get("agent_id"), str
            ):
                continue
            agent = services.agents.find(agent_id)
            if agent is not None:
                roots[agent_id] = services.agents.configuration_revision(agent_id)
            elif has_id_entry(services.data_dir / "agents", agent_id):
                raise AgentError(f"Cannot read Agent {agent_id} to restore its Default Project")
        return roots
    roster = services.agents.list_with_order().require_complete()
    holders = {
        grant.get("agent_created_at")
        for grant in entry.facts.get("grants") or ()
        if isinstance(grant, Mapping) and isinstance(grant.get("agent_created_at"), str)
    }
    # Returning the previously absent personal Agent(s) appends their ids in one
    # reconciliation of the roster. An operator reorder advances it again.
    return {
        "roster": roster.order_revision + int(before_move),
        "holders": {
            agent.created_at: services.agents.configuration_revision(agent.id)
            for agent in roster.persisted.values()
            if agent.created_at in holders
        },
    }


def _restore_associations(
    services: ArchiveServices, entry: ArchiveEntry, *, replay: bool
) -> tuple[str, ...]:
    target = restore_target(entry)
    facts = entry.facts
    live_targets = _restored_targets(services, entry, target) if replay else None
    eligible = live_targets is None or target in live_targets
    plan = facts.get("restore_plan")
    versions = plan.get("follow_up_versions") if isinstance(plan, Mapping) else None
    if versions is None:
        versions = facts.get("follow_up_versions")
    current = _association_versions(services, entry)
    if not isinstance(versions, Mapping):
        if replay and live_targets:
            raise OSError("Cannot replay restore associations without their original revisions")
        # A pre-upgrade restore just committed by startup has no prior post-commit effects.
        versions = current
        services.sessions.archive_ledger.update_facts(
            entry.entry_key, {"follow_up_versions": versions}
        )
    if entry.kind == ARCHIVE_KIND_PROJECT:
        if eligible:
            reroot_agents(
                services,
                [
                    record
                    for record in facts.get("unrooted_agents") or ()
                    if isinstance(record, Mapping)
                    and isinstance(agent_id := record.get("agent_id"), str)
                    and agent_id in current
                    and current[agent_id] == versions.get(agent_id)
                ],
                target,
                entry.archived_at,
            )
        return ()
    members = private_agent_facts(entry)
    if members is None:
        raise ArchiveNotRestorableError(
            entry.entry_id,
            [RestoreProblem("payload_invalid", PAYLOAD_PROBLEMS["payload_invalid"])],
        )
    positions = [(target, facts.get("roster_index"))]
    positions.extend((member["agent_id"], member.get("roster_index")) for member in members)
    grants = [grant for grant in facts.get("grants") or () if isinstance(grant, Mapping)]
    current_holders = current["holders"]
    revision = versions.get("roster")
    if isinstance(revision, int):
        services.agents.restore_roster_positions(
            [
                (agent_id, index)
                for agent_id, index in positions
                if isinstance(index, int) and (live_targets is None or agent_id in live_targets)
            ],
            expected_revision=revision,
        )
    if not eligible:
        return ()
    recorded_holders = versions.get("holders")
    grant_agent_ids: tuple[str, ...] = ()
    if isinstance(recorded_holders, Mapping):
        grant_agent_ids = services.agents.restore_delegation_grants(
            target,
            [
                grant
                for grant in grants
                if isinstance(stamp := grant.get("agent_created_at"), str)
                and stamp in recorded_holders
                and current_holders.get(stamp) == recorded_holders[stamp]
            ],
        )
    if target != entry.subject_id and holds_agent_id_grants(services, entry, entry.subject_id):
        services.move_agent_secrets(entry.subject_id, target)
    if target != entry.subject_id and services.skill_policy and isinstance(plan, Mapping):
        stamp = valid_creation_stamp(plan.get("source_created_at"))
        if stamp is not None:
            services.skill_policy.restore_shares(entry.subject_id, target, stamp)
    return grant_agent_ids


def _restored_targets(services: ArchiveServices, entry: ArchiveEntry, target: str) -> set[str]:
    """A committed restore may have been superseded before startup can replay its follow-up."""
    plan = entry.facts.get("restore_plan")
    if not isinstance(plan, Mapping):
        return set()
    stamp = valid_creation_stamp(plan.get("source_created_at"))
    if entry.kind == ARCHIVE_KIND_PROJECT:
        try:
            if isinstance(stamp, str) and services.projects.creation_timestamp(target) == stamp:
                return {target}
        except ProjectNotFoundError:
            if has_id_entry(services.data_dir / "projects", target):
                raise
        return set()
    matches: set[str] = set()
    if entry.kind == ARCHIVE_KIND_AGENT:
        candidates: list[Mapping[str, Any]] = [{"agent_id": target, "source_created_at": stamp}]
        candidates.extend(
            member for member in plan.get("private_agents", ()) if isinstance(member, Mapping)
        )
        for member in candidates:
            agent_id, created_at = member.get("agent_id"), member.get("source_created_at")
            if isinstance(agent_id, str) and valid_creation_stamp(created_at) is not None:
                try:
                    if services.agents.current_session_selection(agent_id)[0] == created_at:
                        matches.add(agent_id)
                except AgentNotFoundError:
                    if has_id_entry(services.data_dir / "agents", agent_id):
                        raise
    return matches


def _move_and_commit(
    services: ArchiveServices, plan: RestorePlan, target: str, renamed: bool
) -> tuple[SessionAddress, ...]:
    ledger = services.sessions.archive_ledger
    entry = plan.entry
    if entry.kind == ARCHIVE_KIND_SESSION:
        return ledger.commit_restore(
            entry.entry_key,
            session_id=target if renamed else None,
            strip_channel_keys=renamed,
        )
    assert plan.source is not None
    if entry.kind == ARCHIVE_KIND_PROJECT:
        with services.projects.restore_files(plan.source, target):
            return ledger.commit_restore(
                entry.entry_key,
                project_id=target if renamed else None,
                strip_channel_keys=renamed,
            )
    if plan.workspace_move is not None:
        move_tree(*plan.workspace_move)
    try:
        with ExitStack() as stack:
            stack.enter_context(
                services.agents.restore_files(
                    plan.source,
                    target,
                    workspace=plan.workspace,
                    root_project_id=plan.root_project_id,
                )
            )
            for member in plan.private_agents:
                stack.enter_context(
                    services.agents.restore_files(
                        member.source,
                        member.agent_id,
                        workspace=member.workspace,
                        root_project_id=member.root_project_id,
                        owner_id=target,
                    )
                )
            return ledger.commit_restore(
                entry.entry_key,
                agent_id=target if renamed else None,
                strip_channel_keys=renamed,
            )
    except BaseException:
        if plan.workspace_move is not None:
            moved, destination = plan.workspace_move
            if is_dir_strict(destination) and not exists_strict(moved):
                move_tree(destination, moved)
        raise


def _abort(services: ArchiveServices, plan: RestorePlan) -> None:
    """Return a failed restore's entry to ``archived`` once its files are back in the payload."""
    try:
        source_returned = (
            (plan.source is None or is_dir_strict(plan.source))
            and all(is_dir_strict(member.source) for member in plan.private_agents)
            and (plan.workspace_move is None or is_dir_strict(plan.workspace_move[0]))
        )
    except OSError:
        source_returned = False
    if not source_returned:
        _LOGGER.warning(
            "Restore left for recovery; its files did not go back (entry=%s)", plan.entry.entry_id
        )
        return
    try:
        services.sessions.archive_ledger.abort_restore(plan.entry.entry_key)
    except Exception:
        _LOGGER.exception(
            "Could not reopen the entry of a failed restore (entry=%s)", plan.entry.entry_id
        )


def restore_target(entry: ArchiveEntry) -> str:
    plan = entry.facts.get("restore_plan")
    target = plan.get("target_id") if isinstance(plan, Mapping) else None
    return target if isinstance(target, str) and target else entry.subject_id
