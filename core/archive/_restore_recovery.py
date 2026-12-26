"""Recover interrupted restores without moving live trees back to the archive."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from core.agents import AgentError
from core.archive._operations import (
    stored_path,
    valid_creation_stamp,
)
from core.projects import ProjectError
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_ROOT,
    ARCHIVE_TREE_AGENT,
    ARCHIVE_TREE_PRIVATE_AGENT,
    ARCHIVE_TREE_PROJECT,
    ARCHIVE_TREE_WORKSPACE,
    ArchiveEntry,
    ArchiveEntryError,
)
from core.utils.file_status import exists_strict, is_dir_strict
from core.utils.tree_move import move_tree

if TYPE_CHECKING:
    from core.archive.archive import ArchiveServices

from . import _restore
from ._restore_plan import member_scope_problem, payload_tree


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
    target = _restore.restore_target(entry)
    tree = payload_tree(entry, ARCHIVE_TREE_PROJECT)
    payload = None if tree is None else stored_path(services, tree.path)
    live = services.data_dir / "projects" / target
    payload_present = payload is not None and is_dir_strict(payload)
    live_present = exists_strict(live, follow_symlinks=False)
    if payload_present or not live_present:
        ledger.abort_restore(entry.entry_key)
        return "rolled_back"
    plan = entry.facts.get("restore_plan")
    config_problem = member_scope_problem(services, entry)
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
            return _finish(services, entry)
    return _stuck(services, entry, str(live), problem)


def _finish(services: ArchiveServices, entry: ArchiveEntry) -> str:
    restored = services.sessions.archive_ledger.entry_by_key(entry.entry_key)
    if restored is not None:
        _restore.follow_up(services, restored)
    return "completed"


def _stuck(services: ArchiveServices, entry: ArchiveEntry, path: str, problem: str) -> str:
    recorded = entry.facts.get("restore_plan")
    plan = recorded if isinstance(recorded, Mapping) else {}
    services.sessions.archive_ledger.update_facts(
        entry.entry_key, {"restore_plan": {**plan, "live_path": path, "problem": problem}}
    )
    return "stuck"


def _settle_agent(services: ArchiveServices, entry: ArchiveEntry) -> str:
    """Finish a partly live group forward; live trees never return to the payload."""
    ledger = services.sessions.archive_ledger
    target = _restore.restore_target(entry)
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
    if problem is None:
        problem = member_scope_problem(services, entry)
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
            return _finish(services, entry)
    return _stuck(services, entry, problem_path, problem)


def _return_moved_workspace(services: ArchiveServices, entry: ArchiveEntry) -> str | None:
    """Return a moved Workspace an interrupted restore placed inside the archive.

    A Workspace already back in its own folder outside the archive stays there:
    the ledger must release its payload path so a later restore attaches it in place.
    """
    workspace_tree = payload_tree(entry, ARCHIVE_TREE_WORKSPACE)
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
