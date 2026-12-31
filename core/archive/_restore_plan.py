"""Read-only restore plans, target admissibility and member scope checks."""

from __future__ import annotations

import builtins
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import Agent, default_workspace_dir
from core.archive._operations import (
    SESSION_SECRETS_PENDING,
    private_agent_facts,
    private_agent_ids,
    stored_path,
)
from core.archive._types import (
    RESTORE_CONFLICT_CODES,
    RestoreCheck,
    RestoreProblem,
)
from core.archive.errors import (
    ArchiveNotRestorableError,
    ArchiveRestoreConflictError,
)
from core.projects import (
    AgentResolutionError,
    Project,
    ProjectError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_KIND_SESSION,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_STATE_PURGING,
    ARCHIVE_STATE_RESTORING,
    ARCHIVE_TREE_AGENT,
    ARCHIVE_TREE_PRIVATE_AGENT,
    ARCHIVE_TREE_PROJECT,
    ARCHIVE_TREE_WORKSPACE,
    SESSION_ID_PATTERN,
    ArchiveEntry,
    ArchiveEntryBusyError,
    ArchiveEntryNotFoundError,
    ArchiveTree,
    SessionAddress,
)
from core.skills.policy import SkillPolicyPreflightError
from core.utils.file_status import exists_strict, is_dir_strict
from core.utils.ids import has_id_entry, is_reserved_name, reserved_name_message

if TYPE_CHECKING:
    from core.archive.archive import ArchiveServices

RESTORABLE_KINDS = frozenset({ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT, ARCHIVE_KIND_SESSION})

PAYLOAD_PROBLEMS = {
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
class RestorePlan:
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
    return plan_restore(services, require_entry(services, entry_id), target_id).check


def accepts_target_id(entry: ArchiveEntry) -> bool:
    """Whether a restore of the entry may name a new id.

    An Agent or Project entry takes a new Agent or Project id. A ``session``
    entry takes a new Session id only for its one Session; the review forks that
    followed it keep theirs.
    """
    if entry.kind in (ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT):
        return True
    return entry.kind == ARCHIVE_KIND_SESSION and entry.session_count - entry.review_fork_count == 1


def require_entry(services: ArchiveServices, entry_id: str) -> ArchiveEntry:
    entry = services.sessions.archive_ledger.entry(entry_id)
    if entry is None:
        raise ArchiveEntryNotFoundError(entry_id)
    return entry


def plan_restore(
    services: ArchiveServices, entry: ArchiveEntry, target_id: str | None
) -> RestorePlan:
    target = entry.subject_id if target_id is None else target_id
    findings = _Findings()
    if entry.kind not in RESTORABLE_KINDS:
        findings.block(
            "kind_not_restorable", f"an entry of kind {entry.kind} can only be deleted permanently"
        )
        return RestorePlan(_checked(entry, target, findings), entry)
    if entry.state != ARCHIVE_STATE_ARCHIVED:
        # Whatever else the check finds belongs to the operation that holds the entry.
        _block_busy(entry, findings)
        return RestorePlan(_checked(entry, target, findings), entry)
    if private_agent_facts(entry) is None:
        _payload_problem("payload_invalid", findings)
        return RestorePlan(_checked(entry, target, findings), entry)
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
    return RestorePlan(_checked(entry, target, findings), entry)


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
    tree = payload_tree(entry, role) if isinstance(role, str) else role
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
            PAYLOAD_PROBLEMS[problem],
            path=None if tree is None else tree.path,
            source_path=None if tree is None else tree.source_path,
        )
        return None
    return source


def _payload_problem(code: str, findings: _Findings) -> None:
    findings.block(code, PAYLOAD_PROBLEMS.get(code, code))


def _check_addresses(
    services: ArchiveServices, entry: ArchiveEntry, findings: _Findings, **replacement: str
) -> None:
    taken = services.sessions.archive_ledger.taken_addresses(entry.entry_key, **replacement)
    if taken:
        findings.blockers.append(addresses_taken(taken))


def addresses_taken(addresses: Sequence[SessionAddress]) -> RestoreProblem:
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


def skill_policy_problem(services: ArchiveServices) -> RestoreProblem | None:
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
) -> RestorePlan:
    agent: Agent | None = None
    source = _payload_source(services, entry, ARCHIVE_TREE_AGENT, findings)
    if source is not None:
        inspected = services.agents.inspect_archived(source)
        if inspected.problem is not None:
            _payload_problem(inspected.problem, findings)
        agent = inspected.agent
    target_problem = services.agents.restore_target_problem(target)
    renamed = target != entry.subject_id
    if renamed and (policy_problem := skill_policy_problem(services)):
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
        return RestorePlan(_checked(entry, target, findings), entry, source)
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
    return RestorePlan(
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
    moved_tree = payload_tree(entry, ARCHIVE_TREE_WORKSPACE) if legacy_workspace else None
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
) -> RestorePlan:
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
    return RestorePlan(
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
            try:
                services.agent_resolver.resolve_agent(project_id, agent_id, require_model=False)
            except ResolutionProjectNotFoundError:
                findings.block(
                    "scope_missing",
                    f"Project {project_id} does not exist; restore it first",
                    project_id=project_id,
                    entry_id=ledger.newest_entry_id(ARCHIVE_KIND_PROJECT, project_id),
                )
            except ResolutionAgentNotFoundError:
                findings.block(
                    "scope_missing",
                    f"Agent {agent_id} is not in the Team of Project {project_id}",
                    project_id=project_id,
                    agent_id=agent_id,
                )
            except AgentResolutionError, ProjectError, OSError:
                findings.block(
                    "scope_unavailable",
                    f"Could not verify Agent {agent_id} in the Team of Project {project_id}. "
                    "Check the Project and retry.",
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


def raise_blockers(plan: RestorePlan) -> None:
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


def payload_tree(entry: ArchiveEntry, role: str) -> ArchiveTree | None:
    return next((tree for tree in entry.trees if tree.role == role), None)


def member_scope_problem(services: ArchiveServices, entry: ArchiveEntry) -> str | None:
    """Summarize the same scope blockers when a pending restore is retried."""
    findings = _Findings()
    _check_member_scopes(services, entry, findings)
    if findings.blockers:
        return "; ".join(blocker.message for blocker in findings.blockers)
    return None
