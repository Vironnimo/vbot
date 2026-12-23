"""Restoring an archive entry: the read-only check, the restore and its follow-up.

Blocking steps for the Session database's pool. A restore claims the entry
(``restoring``), moves the payload back and makes the Sessions live in one
transaction (``restored``), including proven Parent links and Working Project
associations; a failure before that commit moves the files back and returns the
entry to ``archived``. The follow-up (roster, grants, roots, empty payload
directories) is idempotent, runs again from startup recovery after a crash,
and deletes the entry last. Startup recovery
never moves files that are live again back into the archive: it finishes such a
restore or leaves them in place (:func:`settle_interrupted`).
"""

from __future__ import annotations

import builtins
import os
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import Agent, AgentError, AgentNotFoundError, default_workspace_dir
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
    RESTORE_CONFLICT_CODES,
    RestoreCheck,
    RestoreOutcome,
    RestoreProblem,
)
from core.archive.errors import (
    ArchivedSessionSecretsPendingError,
    ArchiveNotRestorableError,
    ArchiveRestoreConflictError,
)
from core.projects import Project, ProjectError, ProjectNotFoundError
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_KIND_SESSION,
    ARCHIVE_ROOT,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_STATE_PURGING,
    ARCHIVE_STATE_RESTORING,
    ARCHIVE_TREE_AGENT,
    ARCHIVE_TREE_PRIVATE_AGENT,
    ARCHIVE_TREE_PROJECT,
    ARCHIVE_TREE_WORKSPACE,
    SESSION_ID_PATTERN,
    ArchiveAddressTakenError,
    ArchiveEntry,
    ArchiveEntryBusyError,
    ArchiveEntryError,
    ArchiveEntryNotFoundError,
    ArchiveMembersManagedError,
    ArchiveTree,
    SessionAddress,
)
from core.skills.policy import SkillPolicyPreflightError
from core.utils.file_status import exists_strict, is_dir_strict
from core.utils.ids import has_id_entry, is_reserved_name, reserved_name_message
from core.utils.logging import get_logger
from core.utils.ssh_authority import require_ssh_work, ssh_work_authority
from core.utils.tree_move import move_tree

if TYPE_CHECKING:
    from core.archive.archive import ArchiveServices

_LOGGER = get_logger("archive")

RESTORABLE_KINDS = frozenset({ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT, ARCHIVE_KIND_SESSION})

_PAYLOAD_PROBLEMS = {
    "payload_missing": "its files are missing",
    "payload_unavailable": "its archived files are unavailable; restore access and retry",
    "payload_invalid": "its configuration file cannot be read",
    "older_format": "it was archived in an older format this vBot cannot read",
    "newer_format": "it was archived by a newer vBot",
}


@dataclass(frozen=True)
class _PrivatePlan:
    agent_id: str
    source: Path
    source_created_at: str
    workspace: str | None
    root_project_id: str | None


@dataclass(frozen=True)
class _Plan:
    """A checked restore and how it runs."""

    check: RestoreCheck
    entry: ArchiveEntry
    # The payload tree of the Agent or Anchor (``None`` for Sessions).
    source: Path | None = None
    # The Agent's Workspace after the restore (``None`` keeps the archived one) and root.
    workspace: str | None = None
    root_project_id: str | None = None
    # A Workspace an older vBot moved into the archive: its payload tree and its destination.
    workspace_move: tuple[Path, Path] | None = None
    source_created_at: str | None = None
    private_agents: tuple[_PrivatePlan, ...] = ()


@dataclass
class _Findings:
    blockers: builtins.list[RestoreProblem] = field(default_factory=list)
    warnings: builtins.list[RestoreProblem] = field(default_factory=list)

    def block(self, code: str, message: str, **details: Any) -> None:
        self.blockers.append(RestoreProblem(code, message, details))

    def warn(self, code: str, message: str, **details: Any) -> None:
        self.warnings.append(RestoreProblem(code, message, details))


def check(services: ArchiveServices, entry_id: str, target_id: str | None) -> RestoreCheck:
    """Everything a restore of ``entry_id`` under ``target_id`` would meet; changes nothing."""
    return _plan(services, _require_entry(services, entry_id), target_id).check


def accepts_target_id(entry: ArchiveEntry) -> bool:
    """Whether a restore of the entry may name a new id.

    An Agent or Project entry takes a new Agent or Project id. A ``session``
    entry takes a new Session id only for its one Session; the review forks that
    followed it keep theirs.
    """
    if entry.kind in (ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT):
        return True
    return entry.kind == ARCHIVE_KIND_SESSION and entry.session_count - entry.review_fork_count == 1


def restore(services: ArchiveServices, entry_id: str, target_id: str | None) -> RestoreOutcome:
    """Restore one entry, under ``target_id`` when given, and run its follow-up.

    Raises :class:`ArchiveRestoreConflictError` when the target's id or Session
    addresses are taken, :class:`ArchiveEntryBusyError` when another operation
    holds the entry and :class:`ArchiveNotRestorableError` for every other blocker,
    such as member Sessions an Extension manages (``owner_managed``).
    """
    ledger = services.sessions.archive_ledger
    plan = _plan(services, _require_entry(services, entry_id), target_id)
    _raise_blockers(plan)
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
            if policy_problem := _skill_policy_problem(services):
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
                    entry = _require_entry(services, entry_id)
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
                entry.entry_id, entry.kind, (_addresses_taken(error.addresses),)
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
    target = _restore_target(entry)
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
            [RestoreProblem("payload_invalid", _PAYLOAD_PROBLEMS["payload_invalid"])],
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


def settle_interrupted(services: ArchiveServices, entry: ArchiveEntry) -> str:
    """Settle a ``restoring`` entry an interrupted restore left; return what happened.

    ``rolled_back``: the files are still, or again, in the payload, or nowhere;
    the entry is ``archived`` again. ``completed``: the files are live as a valid
    Agent or Project of the target id, so the restore finishes from there.
    ``stuck``: the files are live but the restore cannot finish. Live files may
    hold new data, so they are never moved back into the payload: they stay in
    place and the entry stays ``restoring`` with the reason, which its restore
    check shows; once the reason is resolved or the folder moved away, the next
    start settles the entry again.
    """
    ledger = services.sessions.archive_ledger
    if entry.kind not in (ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT):
        ledger.abort_restore(entry.entry_key)
        return "rolled_back"
    if entry.kind == ARCHIVE_KIND_AGENT:
        return _settle_agent(services, entry)
    target = _restore_target(entry)
    tree = _tree(entry, ARCHIVE_TREE_PROJECT)
    payload = None if tree is None else stored_path(services, tree.path)
    live = services.data_dir / "projects" / target
    payload_present = payload is not None and is_dir_strict(payload)
    live_present = exists_strict(live, follow_symlinks=False)
    if payload_present or not live_present:
        ledger.abort_restore(entry.entry_key)
        return "rolled_back"
    plan = entry.facts.get("restore_plan")
    findings = _Findings()
    _check_member_scopes(services, entry, findings)
    config_problem = (
        "; ".join(blocker.message for blocker in findings.blockers) if findings.blockers else None
    )
    if config_problem is None:
        try:
            services.projects.complete_restore_files(
                target,
                source_id=entry.subject_id,
                expected_created_at=(
                    plan.get("source_created_at") if isinstance(plan, Mapping) else None
                ),
            )
        except ProjectError as error:
            config_problem = str(error)
    if config_problem is not None:
        problem = config_problem
    elif not services.projects.exists(target):
        problem = f"it holds no valid Project {target}"
    else:
        renamed = target != entry.subject_id
        new_id = target if renamed else None
        try:
            ledger.commit_restore(
                entry.entry_key,
                project_id=new_id,
                strip_channel_keys=renamed,
            )
        except ArchiveEntryError as error:
            problem = str(error)
        else:
            restored = ledger.entry_by_key(entry.entry_key)
            if restored is not None:
                follow_up(services, restored)
            return "completed"
    plan = entry.facts.get("restore_plan")
    ledger.update_facts(
        entry.entry_key,
        {
            "restore_plan": {
                **(plan if isinstance(plan, Mapping) else {}),
                "live_path": str(live),
                "problem": problem,
            }
        },
    )
    return "stuck"


def _settle_agent(services: ArchiveServices, entry: ArchiveEntry) -> str:
    """Finish a partly live group forward; live trees never return to the payload."""
    ledger = services.sessions.archive_ledger
    target = _restore_target(entry)
    recorded = entry.facts.get("restore_plan")
    plan = recorded if isinstance(recorded, Mapping) else {}
    members = {
        item["agent_id"]: item
        for item in plan.get("private_agents", ())
        if isinstance(item, Mapping) and isinstance(item.get("agent_id"), str)
    }
    trees = [
        tree
        for tree in entry.trees
        if tree.role in (ARCHIVE_TREE_AGENT, ARCHIVE_TREE_PRIVATE_AGENT)
    ]
    states = []
    for tree in trees:
        member_id = (
            target
            if tree.role == ARCHIVE_TREE_AGENT
            else (tree.source_path or "").removeprefix("agents/")
        )
        live = services.data_dir / "agents" / member_id
        payload = stored_path(services, tree.path)
        states.append(
            (
                tree,
                member_id,
                live,
                payload,
                exists_strict(live, follow_symlinks=False),
                is_dir_strict(payload),
            )
        )
    first_live = next((live for _, _, live, _, present, _ in states if present), None)
    if first_live is None:
        returned = _return_moved_workspace(services, entry)
        ledger.abort_restore(entry.entry_key, returned_workspace=returned)
        return "rolled_back"
    problem: str | None = None
    problem_path = str(first_live)
    for tree, member_id, live, payload, live_present, payload_present in states:
        if live_present == payload_present:
            problem = f"Agent {member_id} has both a live tree and payload, or neither"
        elif tree.role == ARCHIVE_TREE_PRIVATE_AGENT and member_id not in members:
            problem = f"Agent {member_id} has no recorded restore plan"
        elif not live_present and services.agents.restore_target_problem(member_id) is not None:
            problem = f"Agent {member_id} cannot return to its recorded location"
        elif len(states) > 1:
            # Prove the whole group before moving or rewriting any one tree.
            # The store rechecks each live document when it performs the rewrite.
            member_plan = plan if tree.role == ARCHIVE_TREE_AGENT else members[member_id]
            source_id = entry.subject_id if tree.role == ARCHIVE_TREE_AGENT else member_id
            inspected = services.agents.inspect_archived(live if live_present else payload)
            agent = inspected.agent
            if agent is None:
                problem = f"Agent {member_id}: {inspected.problem}"
            elif (
                agent.id not in (source_id, member_id)
                or not agent.creation_time_persisted
                or agent.created_at != valid_creation_stamp(member_plan.get("source_created_at"))
            ):
                problem = (
                    f"The restore target cannot be verified as the archived Agent: {member_id}"
                )
        if problem is not None:
            if live_present:
                problem_path = str(live)
            break
    findings = _Findings()
    if problem is None:
        _check_member_scopes(services, entry, findings)
        if findings.blockers:
            problem = "; ".join(blocker.message for blocker in findings.blockers)
    if problem is None:
        try:
            for tree, member_id, live, payload, live_present, _present in states:
                problem_path = str(live)
                if not live_present:
                    move_tree(payload, live)
                member_plan = plan if tree.role == ARCHIVE_TREE_AGENT else members[member_id]
                services.agents.complete_restore_files(
                    member_id,
                    source_id=entry.subject_id if tree.role == ARCHIVE_TREE_AGENT else member_id,
                    expected_created_at=member_plan.get("source_created_at"),
                    workspace=member_plan.get("workspace"),
                    root_project_id=member_plan.get(
                        "root_project_id",
                        entry.facts.get("root_project_id")
                        if tree.role == ARCHIVE_TREE_AGENT
                        else None,
                    ),
                    owner_id=target if tree.role == ARCHIVE_TREE_PRIVATE_AGENT else None,
                )
            ledger.commit_restore(
                entry.entry_key,
                agent_id=target if target != entry.subject_id else None,
                strip_channel_keys=target != entry.subject_id,
            )
        except (AgentError, ArchiveEntryError, OSError) as error:
            problem = str(error)
        else:
            restored = ledger.entry_by_key(entry.entry_key)
            if restored is not None:
                follow_up(services, restored)
            return "completed"
    ledger.update_facts(
        entry.entry_key, {"restore_plan": {**plan, "live_path": problem_path, "problem": problem}}
    )
    return "stuck"


def _return_moved_workspace(services: ArchiveServices, entry: ArchiveEntry) -> str | None:
    """Return a moved Workspace an interrupted restore placed inside the archive.

    A Workspace already back in its own folder outside the archive stays there:
    the ledger must release its payload path so a later restore attaches it in place.
    """
    workspace_tree = _tree(entry, ARCHIVE_TREE_WORKSPACE)
    plan = entry.facts.get("restore_plan")
    destination = plan.get("workspace_destination") if isinstance(plan, Mapping) else None
    if workspace_tree is None or not isinstance(destination, str):
        return None
    moved = stored_path(services, workspace_tree.path)
    placed = Path(destination)
    if exists_strict(moved, follow_symlinks=False) or not is_dir_strict(placed):
        return None
    if placed.resolve().is_relative_to((services.data_dir / ARCHIVE_ROOT).resolve()):
        move_tree(placed, moved)
    elif workspace_tree.source_path and placed == stored_path(services, workspace_tree.source_path):
        return workspace_tree.path
    return None


# -- Check -------------------------------------------------------------------------


def _require_entry(services: ArchiveServices, entry_id: str) -> ArchiveEntry:
    entry = services.sessions.archive_ledger.entry(entry_id)
    if entry is None:
        raise ArchiveEntryNotFoundError(entry_id)
    return entry


def _plan(services: ArchiveServices, entry: ArchiveEntry, target_id: str | None) -> _Plan:
    target = entry.subject_id if target_id is None else target_id
    findings = _Findings()
    if entry.kind not in RESTORABLE_KINDS:
        findings.block(
            "kind_not_restorable", f"an entry of kind {entry.kind} can only be deleted permanently"
        )
        return _Plan(_checked(entry, target, findings), entry)
    if entry.state != ARCHIVE_STATE_ARCHIVED:
        # Whatever else the check finds belongs to the operation that holds the entry.
        _block_busy(entry, findings)
        return _Plan(_checked(entry, target, findings), entry)
    if private_agent_facts(entry) is None:
        _payload_problem("payload_invalid", findings)
        return _Plan(_checked(entry, target, findings), entry)
    if entry.facts.get(SESSION_SECRETS_PENDING) is True:
        if any(
            services.sessions.exists(member.address)
            for member in services.sessions.archive_ledger.members(entry.entry_key, limit=None)
        ):
            findings.block(
                SESSION_SECRETS_PENDING,
                "a live Session holds a reserved address; its Secret bindings cannot be "
                "distinguished from the archived generation's bindings",
            )
        else:
            findings.warn(
                SESSION_SECRETS_PENDING,
                "Session Secrets must be removed before the entry can be restored. "
                "Restore retries the cleanup.",
            )
    if target != entry.subject_id:
        unproven_children = services.sessions.archive_ledger.unproven_parent_link_count(
            entry.entry_key
        )
        if unproven_children:
            findings.warn(
                "subagent_parent_unproven",
                f"{unproven_children} child Sessions have no provable Parent generation. "
                "Their links are left unchanged and may still name a replacement at the "
                "old address. Start fresh delegations instead of resuming them as "
                "restored children.",
                session_count=unproven_children,
            )
    _check_member_scopes(services, entry, findings)
    if entry.kind == ARCHIVE_KIND_AGENT:
        return _plan_agent(services, entry, target, findings)
    if entry.kind == ARCHIVE_KIND_PROJECT:
        return _plan_project(services, entry, target, findings)
    _check_session(services, entry, target, findings)
    return _Plan(_checked(entry, target, findings), entry)


def busy_error(entry: ArchiveEntry) -> ArchiveEntryBusyError:
    """The refusal for an entry another operation holds, saying what the caller can do."""
    reason, details = _busy_reason(entry)
    return ArchiveEntryBusyError(entry.entry_id, entry.state, reason=reason, details=details)


def _block_busy(entry: ArchiveEntry, findings: _Findings) -> None:
    reason, details = _busy_reason(entry)
    findings.block("entry_busy", reason, state=entry.state, **details)


def _busy_reason(entry: ArchiveEntry) -> tuple[str, dict[str, Any]]:
    """What the operation holding ``entry`` means for the caller, and its facts."""
    plan = entry.facts.get("restore_plan")
    problem = plan.get("problem") if isinstance(plan, Mapping) else None
    if entry.state == ARCHIVE_STATE_RESTORING and isinstance(problem, str):
        assert isinstance(plan, Mapping)
        live_path = plan.get("live_path")
        return (
            f"an interrupted restore left the files live at {live_path} and cannot finish: "
            f"{problem}. Once that is resolved, or the folder is moved out of the data "
            "directory, the next start of vBot finishes or undoes the restore",
            {"path": live_path, "problem": problem},
        )
    if entry.state == ARCHIVE_STATE_PURGING:
        return "it is being deleted permanently and will not become restorable", {}
    return "another operation is using it; retry after that operation finished", {}


def _checked(entry: ArchiveEntry, target: str, findings: _Findings) -> RestoreCheck:
    return RestoreCheck(
        entry_id=entry.entry_id,
        kind=entry.kind,
        target_id=target,
        blockers=tuple(findings.blockers),
        warnings=tuple(findings.warnings),
    )


def _payload_source(
    services: ArchiveServices, entry: ArchiveEntry, role: str | ArchiveTree, findings: _Findings
) -> Path | None:
    tree = _tree(entry, role) if isinstance(role, str) else role
    source = None if tree is None else stored_path(services, tree.path)
    problem = None
    try:
        if source is None or not is_dir_strict(source):
            problem = "payload_missing"
    except OSError:
        problem = "payload_unavailable"
    if problem is not None:
        findings.block(
            problem,
            _PAYLOAD_PROBLEMS[problem],
            path=None if tree is None else tree.path,
            source_path=None if tree is None else tree.source_path,
        )
        return None
    return source


def _payload_problem(code: str, findings: _Findings) -> None:
    findings.block(code, _PAYLOAD_PROBLEMS.get(code, code))


def _check_addresses(
    services: ArchiveServices, entry: ArchiveEntry, findings: _Findings, **replacement: str
) -> None:
    taken = services.sessions.archive_ledger.taken_addresses(entry.entry_key, **replacement)
    if taken:
        findings.blockers.append(_addresses_taken(taken))


def _addresses_taken(addresses: Sequence[SessionAddress]) -> RestoreProblem:
    return RestoreProblem(
        "session_address_taken",
        "Session addresses are in use or reserved for cleanup: "
        + ", ".join(sorted({address.session_id for address in addresses})),
        {
            "addresses": [
                {
                    "project_id": address.project_id,
                    "agent_id": address.agent_id,
                    "session_id": address.session_id,
                }
                for address in addresses
            ]
        },
    )


def _skill_policy_problem(services: ArchiveServices) -> RestoreProblem | None:
    if services.skill_policy is not None:
        try:
            services.skill_policy.load_for_update()
        except SkillPolicyPreflightError:
            return RestoreProblem(
                "skill_policy_unavailable",
                "The Skill Policy could not be read or is invalid. "
                "Check it before restoring this Agent under another id.",
            )
    return None


def _plan_agent(
    services: ArchiveServices, entry: ArchiveEntry, target: str, findings: _Findings
) -> _Plan:
    agent: Agent | None = None
    source = _payload_source(services, entry, ARCHIVE_TREE_AGENT, findings)
    if source is not None:
        inspected = services.agents.inspect_archived(source)
        if inspected.problem is not None:
            _payload_problem(inspected.problem, findings)
        agent = inspected.agent
    target_problem = services.agents.restore_target_problem(target)
    renamed = target != entry.subject_id
    if renamed and (policy_problem := _skill_policy_problem(services)):
        findings.blockers.append(policy_problem)
    if target_problem == "invalid_target_id":
        findings.block("invalid_target_id", f"{target} is not a valid Agent id")
    elif renamed and is_reserved_name(target):
        # Before the taken check: Windows reports a device name such as ``nul`` as taken.
        findings.block("reserved_target_id", reserved_name_message("Agent id", target))
    elif target_problem is not None:
        findings.block("agent_id_taken", f"an Agent with id {target} exists", agent_id=target)
    elif renamed and (references := services.agents.id_references(target)):
        # Another archived Agent of that id keeps them; this one would inherit them.
        findings.block(
            "agent_id_referenced",
            f"Agent Secrets are still granted to {target} ({', '.join(references)})",
            agent_id=target,
            references=list(references),
        )
    else:
        _check_addresses(services, entry, findings, **({"agent_id": target} if renamed else {}))
    for grant in entry.facts.get("grants") or ():
        holder = grant.get("agent_id") if isinstance(grant, Mapping) else None
        if not isinstance(holder, str) or holder == target:
            continue
        problem = services.agents.delegation_grant_problem(grant)
        if problem == "holder_missing":
            findings.warn(
                "grant_target_missing",
                f"Agent {holder} no longer exists; its delegation grant is not restored",
                agent_id=holder,
            )
        elif problem == "holder_unproven":
            findings.warn(
                "grant_holder_unproven",
                f"The archived grant for Agent {holder} has no provable holder identity. "
                "Its policy is left unchanged; review its delegation allow-list explicitly.",
                agent_id=holder,
            )
        elif problem == "holder_replaced":
            findings.warn(
                "grant_holder_replaced",
                f"Agent {holder} is a replacement, not the original grant holder. "
                "Its policy is left unchanged; review its delegation allow-list explicitly.",
                agent_id=holder,
            )
    members: list[_PrivatePlan] = []
    for tree in entry.trees:
        if tree.role != ARCHIVE_TREE_PRIVATE_AGENT:
            continue
        member_id = (tree.source_path or "").removeprefix("agents/")
        member_source = _payload_source(services, entry, tree, findings)
        if services.agents.restore_target_problem(member_id) is not None or member_id == target:
            findings.block(
                "private_agent_id_taken",
                f"Agent {member_id} exists and this entry brings back an Agent of that id; "
                "rename or delete it, then restore again",
                agent_id=member_id,
            )
        if member_source is None:
            continue
        inspected_member = services.agents.inspect_archived(member_source)
        if inspected_member.problem is not None:
            _payload_problem(inspected_member.problem, findings)
        member = inspected_member.agent
        if member is None:
            continue
        if member.id != member_id:
            _payload_problem("payload_invalid", findings)
            continue
        member_root = _plan_root(services, member, findings)
        member_workspace, _move = _plan_workspace(
            services, entry, member_source, member, member_id, findings, legacy_workspace=False
        )
        members.append(
            _PrivatePlan(member_id, member_source, member.created_at, member_workspace, member_root)
        )
    if agent is None or source is None:
        return _Plan(_checked(entry, target, findings), entry, source)
    if (
        agent.placement is not None
        and agent.placement.kind == "private"
        and services.agents.resolved_placement(agent)["orphaned"]
    ):
        matches = [
            candidate
            for candidate in services.agents.list()
            if candidate.placement is None and candidate.created_at == agent.placement.owner_binding
        ]
        if len(matches) != 1:
            findings.warn(
                "private_owner_missing",
                f"Its owner {agent.placement.owner_id} is no longer there. "
                "It comes back without an owner, and no Agent can use it "
                "until you give it a place.",
                owner_id=agent.placement.owner_id,
            )
    root = _plan_root(services, agent, findings)
    workspace, workspace_move = _plan_workspace(services, entry, source, agent, target, findings)
    return _Plan(
        _checked(entry, target, findings),
        entry,
        source,
        workspace=workspace,
        root_project_id=root,
        workspace_move=workspace_move,
        source_created_at=agent.created_at,
        private_agents=tuple(members),
    )


def _plan_root(services: ArchiveServices, agent: Agent, findings: _Findings) -> str | None:
    root = agent.root_project_id
    if root is None or services.projects.exists(root):
        return root
    # ProjectStore.exists also rejects invalid and unreadable configurations.
    # Only a genuinely absent Anchor permits dropping the Default Project.
    try:
        missing = not has_id_entry(services.data_dir / "projects", root)
    except OSError:
        missing = False
    if missing:
        findings.warn(
            "root_project_missing",
            f"Project {root} does not exist; the Agent is restored without it",
            project_id=root,
        )
    else:
        findings.block(
            "root_project_unavailable",
            f"vBot cannot read the configuration of Default Project {root}. "
            "Check the file and its permissions, then restore the Agent again.",
            project_id=root,
        )
    return None


def _workspace_unavailable(workspace: Path, findings: _Findings) -> None:
    findings.block(
        "external_workspace_unavailable",
        f"the Workspace folder {workspace} cannot be accessed; "
        "restore access to this folder, then restore the Agent again",
        path=str(workspace),
    )


def _plan_workspace(
    services: ArchiveServices,
    entry: ArchiveEntry,
    source: Path,
    agent: Agent,
    target: str,
    findings: _Findings,
    *,
    legacy_workspace: bool = True,
) -> tuple[str | None, tuple[Path, Path] | None]:
    """Where the restored Agent's Workspace lives.

    A Workspace inside the Agent's directory travels with it. An external one
    stays where it was and is re-attached; a missing or inaccessible one blocks
    restoration. A Workspace an older vBot moved into the archive returns to
    its folder, or becomes the default Workspace when that folder is in use.
    """
    default = str(default_workspace_dir(services.data_dir, target).resolve())
    moved_tree = _tree(entry, ARCHIVE_TREE_WORKSPACE) if legacy_workspace else None
    if moved_tree is not None:
        moved = _payload_source(services, entry, moved_tree, findings)
        if moved is None:
            return None, None
        folder = (
            None
            if moved_tree.source_path is None
            else stored_path(services, moved_tree.source_path)
        )
        if folder is not None:
            try:
                if not exists_strict(folder, follow_symlinks=False):
                    return None, (moved, folder)
            except OSError:
                _workspace_unavailable(folder, findings)
                return None, None
        try:
            default_taken = exists_strict(source / "workspace", follow_symlinks=False)
        except OSError:
            _payload_problem("payload_unavailable", findings)
            return None, None
        if not default_taken:
            findings.warn(
                "workspace_path_taken",
                f"the Workspace folder {folder} is in use; the archived Workspace becomes "
                "the default Workspace",
                path=None if folder is None else str(folder),
            )
            return default, (moved, source / "workspace")
        findings.block(
            "workspace_path_taken",
            f"the archived Workspace returns to {folder}, which is in use, and so is the "
            f"Agent's default Workspace; move or rename {folder}, then restore again",
            path=None if folder is None else str(folder),
            archived_workspace=str(moved),
        )
        return None, None
    workspace = Path(agent.workspace)
    home = services.data_dir / "agents" / agent.id
    if not workspace.resolve().is_relative_to(home.resolve()):
        try:
            available = is_dir_strict(workspace)
            if available:
                # A stat alone need not establish access to a mounted directory.
                with os.scandir(workspace):
                    pass
        except OSError:
            _workspace_unavailable(workspace, findings)
        else:
            if not available:
                findings.block(
                    "external_workspace_missing",
                    f"the Workspace folder {workspace} is missing or is not a directory; "
                    "restore this folder, then restore the Agent again",
                    path=str(workspace),
                )
    return None, None


def _plan_project(
    services: ArchiveServices, entry: ArchiveEntry, target: str, findings: _Findings
) -> _Plan:
    project: Project | None = None
    source = _payload_source(services, entry, ARCHIVE_TREE_PROJECT, findings)
    if source is not None:
        inspected = services.projects.inspect_archived(source)
        if inspected.problem is not None:
            _payload_problem(inspected.problem, findings)
        project = inspected.project
    target_problem = services.projects.restore_target_problem(target)
    renamed = target != entry.subject_id
    if renamed and entry.facts.get("working_project_provenance") is not True:
        findings.warn(
            "working_project_association_unproven",
            "This archive has no recorded Working Project associations. Identity Sessions "
            "are left unchanged because the old Project id may name a replacement; move "
            "or fork affected Sessions into the restored Project explicitly.",
            project_id=entry.subject_id,
            target_id=target,
        )
    if target_problem == "invalid_target_id":
        findings.block("invalid_target_id", f"{target} is not a valid Project id")
    elif renamed and is_reserved_name(target):
        # Before the taken check: Windows reports a device name such as ``nul`` as taken.
        findings.block("reserved_target_id", reserved_name_message("Project id", target))
    elif target_problem is not None:
        findings.block("project_id_taken", f"a Project with id {target} exists", project_id=target)
    else:
        _check_addresses(services, entry, findings, **({"project_id": target} if renamed else {}))
    if project is not None:
        owner = services.projects.find_by_cwd(project.cwd, ssh_directory=project.ssh_directory)
        if owner is not None and owner.project_id != target:
            findings.block(
                "project_cwd_claimed",
                f"Project {owner.project_id} already uses the folder {project.cwd}; "
                "remove that Project first",
                project_id=owner.project_id,
                cwd=project.cwd,
            )
    return _Plan(
        _checked(entry, target, findings),
        entry,
        source,
        source_created_at=None if project is None else project.created_at,
    )


def _check_session(
    services: ArchiveServices, entry: ArchiveEntry, target: str, findings: _Findings
) -> None:
    renamed = target != entry.subject_id
    if renamed and not accepts_target_id(entry):
        findings.block(
            "invalid_target_id",
            "the entry holds several Sessions; restore it without a new Session id",
        )
    elif renamed and SESSION_ID_PATTERN.fullmatch(target) is None:
        findings.block("invalid_target_id", f"{target} is not a valid Session id")
    else:
        _check_addresses(services, entry, findings, **({"session_id": target} if renamed else {}))


def _check_member_scopes(
    services: ArchiveServices, entry: ArchiveEntry, findings: _Findings
) -> None:
    """Every surviving review owner must exist before restoring the whole entry."""
    ledger = services.sessions.archive_ledger
    scopes = {
        (member.address.project_id or "", member.address.agent_id)
        for member in ledger.members(entry.entry_key, limit=None)
    }
    if entry.kind == ARCHIVE_KIND_AGENT:
        scopes.discard(("", entry.agent_id))
        for member_id in private_agent_ids(entry):
            scopes.discard(("", member_id))
    elif entry.kind == ARCHIVE_KIND_PROJECT:
        scopes = {scope for scope in scopes if scope[0] != entry.project_id}
    else:
        scopes.add((entry.project_id, entry.agent_id))
    for project_id, agent_id in sorted(scopes):
        if project_id:
            if not services.projects.exists(project_id):
                findings.block(
                    "scope_missing",
                    f"Project {project_id} does not exist; restore it first",
                    project_id=project_id,
                    entry_id=ledger.newest_entry_id(ARCHIVE_KIND_PROJECT, project_id),
                )
                continue
            try:
                services.agent_resolver.resolve_agent(project_id, agent_id)
            except Exception:
                findings.block(
                    "scope_missing",
                    f"Agent {agent_id} is not in the Team of Project {project_id}",
                    project_id=project_id,
                    agent_id=agent_id,
                )
        elif not services.agents.exists(agent_id):
            # A rename takes the archived Sessions along, so a missing Agent was
            # deleted: its newest entry restores it, or else only a new Agent of
            # that id can take its Sessions.
            entries = ledger.agent_entry_ids(agent_id)
            entry_id = entries[0] if entries else None
            findings.block(
                "scope_missing",
                f"Agent {agent_id} does not exist; restore its archive entry {entry_id} first"
                if entry_id is not None
                else f"Agent {agent_id} no longer exists and no archive entry holds it; "
                f"create an Agent with the id {agent_id}, then restore again",
                agent_id=agent_id,
                entry_id=entry_id,
            )


def _raise_blockers(plan: _Plan) -> None:
    blockers = plan.check.blockers
    if not blockers:
        return
    busy = next((blocker for blocker in blockers if blocker.code == "entry_busy"), None)
    if busy is not None:
        raise ArchiveEntryBusyError(
            plan.entry.entry_id,
            plan.entry.state,
            reason=busy.message,
            details={key: value for key, value in busy.details.items() if key != "state"},
        )
    if all(blocker.code in RESTORE_CONFLICT_CODES for blocker in blockers):
        raise ArchiveRestoreConflictError(plan.entry.entry_id, plan.entry.kind, blockers)
    raise ArchiveNotRestorableError(plan.entry.entry_id, blockers)


# -- Restore -----------------------------------------------------------------------


def _move_and_commit(
    services: ArchiveServices, plan: _Plan, target: str, renamed: bool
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


def _abort(services: ArchiveServices, plan: _Plan) -> None:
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


def _restore_target(entry: ArchiveEntry) -> str:
    plan = entry.facts.get("restore_plan")
    target = plan.get("target_id") if isinstance(plan, Mapping) else None
    return target if isinstance(target, str) and target else entry.subject_id


def _tree(entry: ArchiveEntry, role: str) -> ArchiveTree | None:
    return next((tree for tree in entry.trees if tree.role == role), None)
