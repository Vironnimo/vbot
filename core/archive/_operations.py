"""Archiving an Identity Agent or a Project into one archive entry.

Blocking steps for the Session database's pool. Each archive records the entry
first (``archiving``, with the payload tree it will create), moves the files,
then archives the Sessions and marks the entry ``archived`` in one transaction.
A failure before that commit moves the files back and deletes the entry; when a
compensation step fails, the entry stays ``archiving`` for startup recovery. Once
that commit succeeds, the archive has succeeded: a failed cleanup afterwards is
logged and left ``cleanup_pending`` for startup recovery.
"""

from __future__ import annotations

import builtins
import stat
from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack, suppress
from hashlib import file_digest, sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import (
    AGENT_FORMAT_VERSION,
    Agent,
    AgentError,
    AgentNotFoundError,
    AgentUpdateResult,
    ArchivedAgent,
)
from core.archive._types import AgentArchiveOutcome, ProjectArchiveOutcome
from core.archive.errors import ArchivedSessionSecretsPendingError
from core.projects import PROJECT_FORMAT_VERSION
from core.sessions import (
    ARCHIVE_ENTRIES_DIR,
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_ROOT,
    ARCHIVE_TREE_AGENT,
    ARCHIVE_TREE_PRIVATE_AGENT,
    ARCHIVE_TREE_PROJECT,
    ArchiveEntry,
    ArchiveEntryRef,
    ArchiveScope,
    ArchiveTree,
)
from core.utils.file_status import exists_strict, is_dir_strict, is_link_status
from core.utils.ids import has_id_entry
from core.utils.logging import get_logger
from core.utils.timestamps import canonical_timestamp

if TYPE_CHECKING:
    from core.archive.archive import ArchiveServices

_LOGGER = get_logger("archive")
SESSION_SECRETS_PENDING = "session_secrets_pending"


def payload_path(entry_id: str, name: str) -> str:
    """The data-dir relative payload tree ``name`` of a new entry."""
    return f"{ARCHIVE_ENTRIES_DIR}/{entry_id}/{name}"


def stored_path(services: ArchiveServices, path: str) -> Path:
    """Resolve a recorded path: data-dir relative POSIX, or absolute."""
    candidate = Path(path)
    return candidate if candidate.is_absolute() else services.data_dir / candidate


def prune_empty_parents(services: ArchiveServices, path: Path) -> None:
    """Remove the empty directories from ``path``'s parent up to, not including, ``archive/``."""
    root = (services.data_dir / ARCHIVE_ROOT).resolve()
    current = path.parent
    while current.resolve() != root and current.resolve().is_relative_to(root):
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def archive_agent(
    services: ArchiveServices, agent_id: str, private_ids: tuple[str, ...] = ()
) -> AgentArchiveOutcome:
    """Move an Identity Agent and its live global Sessions into a new entry."""
    ledger = services.sessions.archive_ledger
    with services.snapshot_barrier.compound_mutation():
        ref = ledger.begin(
            ARCHIVE_KIND_AGENT,
            subject_id=agent_id,
            agent_id=agent_id,
            trees=lambda entry_id: (
                ArchiveTree(
                    payload_path(entry_id, "agent"), ARCHIVE_TREE_AGENT, f"agents/{agent_id}"
                ),
                *(
                    ArchiveTree(
                        payload_path(entry_id, f"private/{member_id}"),
                        ARCHIVE_TREE_PRIVATE_AGENT,
                        f"agents/{member_id}",
                    )
                    for member_id in private_ids
                ),
            ),
        )
        tree = services.data_dir / payload_path(ref.entry_id, "agent")
        member_trees = [
            services.data_dir / payload_path(ref.entry_id, f"private/{member_id}")
            for member_id in private_ids
        ]
        try:
            with ExitStack() as stack:
                archived = stack.enter_context(services.agents.archive_files(agent_id, tree))
                members = [
                    stack.enter_context(services.agents.archive_files(member_id, member_tree))
                    for member_id, member_tree in zip(private_ids, member_trees, strict=True)
                ]
                external_workspace = (
                    archived.agent.workspace if archived.workspace_external else None
                )
                facts = {**_agent_facts(archived), SESSION_SECRETS_PENDING: True}
                if members:
                    facts["private_agents"] = [
                        {**_agent_facts(member), "agent_id": member.agent.id} for member in members
                    ]
                session_count = ledger.commit_scope(
                    ref.entry_key,
                    ArchiveScope(agent_id=agent_id, private_agent_ids=private_ids),
                    facts=facts,
                    cleanup_pending=True,
                )
        except BaseException:
            _abandon_unless_retained(services, ref, (tree, *member_trees))
            raise
    policy_agent_ids: tuple[str, ...] = ()
    try:
        entry = ledger.entry_by_key(ref.entry_key)
        if entry is not None:
            policy_agent_ids = cleanup_agent(services, entry)
    except Exception:
        _LOGGER.exception(
            "Archive cleanup failed; it completes at the next start (entry=%s)", ref.entry_id
        )
    return AgentArchiveOutcome(
        ref.entry_id,
        agent_id,
        session_count,
        policy_agent_ids,
        external_workspace,
        private_agent_ids=private_ids,
    )


def holds_agent_id_grants(services: ArchiveServices, entry: ArchiveEntry, agent_id: str) -> bool:
    """Whether the Agent Secret grants naming the archived Agent's id are its own.

    Grants name only an id, and a new Agent is never created under an id they
    name; so they are the archived Agent's unless a live Agent has its id again
    or another entry archived an Agent of that id, which keep them.
    """
    # An unreadable configuration does not make a replacement's grants ours.
    # Callers hold the Agent lifecycle guard through the grant change.
    if has_id_entry(services.data_dir / "agents", agent_id):
        return False
    others = services.sessions.archive_ledger.agent_entry_ids(agent_id)
    return all(other == entry.entry_id for other in others)


def private_agent_ids(entry: ArchiveEntry) -> tuple[str, ...]:
    """The group's private member ids, from the recorded trees."""
    return tuple(
        tree.source_path.removeprefix("agents/")
        for tree in entry.trees
        if tree.role == ARCHIVE_TREE_PRIVATE_AGENT and tree.source_path is not None
    )


def private_agent_facts(entry: ArchiveEntry) -> list[dict[str, Any]] | None:
    """Read private member metadata only when it names the recorded member trees."""
    if entry.kind != ARCHIVE_KIND_AGENT:
        return []
    members = entry.facts.get("private_agents", [])
    if not isinstance(members, list):
        return None
    ids = private_agent_ids(entry)
    if (
        len(members) != len(ids)
        or not all(
            isinstance(member, dict) and isinstance(member.get("agent_id"), str)
            for member in members
        )
        or {member["agent_id"] for member in members} != set(ids)
    ):
        return None
    return members


def _repair_review_currents(
    services: ArchiveServices, entry_key: int, scope: ArchiveScope | None
) -> dict[str, str]:
    """Re-aim surviving owners only while the archived address has no live replacement."""
    currents: dict[str, str] = {}
    for member in services.sessions.archive_ledger.members(entry_key, limit=None):
        address = member.address
        if (
            address.project_id is None
            and (
                scope is None
                or scope.project_id is not None
                or address.agent_id not in (scope.agent_id, *scope.private_agent_ids)
            )
            and not services.sessions.exists(address)
        ):
            try:
                agent = services.agents.reset_current_after_session_removed(
                    address.agent_id, address.session_id
                )
            except AgentNotFoundError:
                # A missing owner needs no repair. A broken or unreadable document
                # in an existing owner directory must stay pending instead.
                if has_id_entry(services.data_dir / "agents", address.agent_id):
                    raise
                continue
            currents[address.agent_id] = agent.current_session_id
    return currents


def cleanup_currents(services: ArchiveServices, entry: ArchiveEntry) -> dict[str, str]:
    """Finish a Project or Session archive's durable current-pointer repair."""
    scope = (
        ArchiveScope(project_id=entry.project_id) if entry.kind == ARCHIVE_KIND_PROJECT else None
    )
    cleanup_session_secrets(services, entry)
    currents = _repair_review_currents(services, entry.entry_key, scope)
    services.sessions.archive_ledger.finish_cleanup(entry.entry_key)
    return currents


def cleanup_session_secrets(services: ArchiveServices, entry: ArchiveEntry) -> None:
    """Revoke the reserved generations' bindings before releasing their addresses."""
    if entry.facts.get(SESSION_SECRETS_PENDING) is not True:
        return
    sessions = services.sessions
    ledger = sessions.archive_ledger
    with services.snapshot_barrier.compound_mutation(), services.session_secrets_cleanup_lock:
        current = ledger.entry_by_key(entry.entry_key)
        if (
            current is None
            or current.entry_id != entry.entry_id
            or current.facts.get(SESSION_SECRETS_PENDING) is not True
        ):
            return
        members = ledger.members(entry.entry_key, limit=None)
        addresses = tuple(member.address for member in members)
        if any(sessions.exists(address) for address in addresses):
            raise ArchivedSessionSecretsPendingError(
                "a live Session holds a reserved address; its Secret bindings cannot be "
                "distinguished from the archived generation's bindings"
            )
        generation_ids = frozenset(member.generation_id for member in members)
        generations = "\0".join(sorted(generation_ids))
        revocation_id = f"{entry.entry_id}-{sha256(generations.encode()).hexdigest()}"
        try:
            removed = services.remove_session_secrets(revocation_id, addresses, generation_ids)
        except Exception as error:
            raise ArchivedSessionSecretsPendingError(
                "archived Session Secrets could not be removed; restore access to the "
                "Secret Store and retry"
            ) from error
        if not removed:
            raise ArchivedSessionSecretsPendingError(
                "Session Secret cleanup already finished, and the reserved addresses now have "
                "new Secret bindings. Resolve them in Settings before retrying"
            )
        ledger.update_facts(entry.entry_key, {SESSION_SECRETS_PENDING: False})


def _agent_facts(archived: ArchivedAgent) -> dict[str, Any]:
    return {
        "name": archived.agent.name,
        "payload_format": AGENT_FORMAT_VERSION,
        "roster_index": archived.roster_index,
        "workspace": {
            "path": archived.workspace,
            "external": archived.workspace_external,
            "moved": False,
        },
        "root_project_id": archived.agent.root_project_id,
    }


def cleanup_agent(services: ArchiveServices, entry: ArchiveEntry) -> tuple[str, ...]:
    """Finish an archived Agent: its id leaves delegation lists and the roster.

    The removed grants are recorded in the entry before any config changes, and
    merged with grants an interrupted earlier run recorded, so a restore can add
    every one back. Repeating it is harmless. When a live Agent has meanwhile
    taken the id, the delegation lists naming it are that Agent's grants: the
    cleanup finishes without touching or recording them.
    """
    ledger = services.sessions.archive_ledger
    members = private_agent_ids(entry)
    cleanup_session_secrets(services, entry)
    _repair_review_currents(
        services, entry.entry_key, ArchiveScope(agent_id=entry.agent_id, private_agent_ids=members)
    )
    recorded = [grant for grant in entry.facts.get("grants") or () if isinstance(grant, Mapping)]

    def record(grants: Iterable[Mapping[str, Any]]) -> None:
        known = {grant.get("agent_id") for grant in recorded}
        merged = [*recorded, *(grant for grant in grants if grant.get("agent_id") not in known)]
        ledger.update_facts(entry.entry_key, {"grants": merged})

    policy_agent_ids: list[str] = []
    for agent_id in (entry.subject_id, *members):
        with services.agents.lifecycle_guard():
            if has_id_entry(services.data_dir / "agents", agent_id):
                continue
            policy_agent_ids.extend(
                services.agents.remove_delegation_grants(
                    agent_id, record if agent_id == entry.subject_id else lambda _grants: None
                )
            )
    try:
        # Reading the roster drops the archived id from the stored order.
        services.agents.list_with_order()
    except (AgentError, OSError) as error:
        _LOGGER.warning(
            "Could not update the Agent roster after an archive (entry=%s): %s",
            entry.entry_id,
            error,
        )
    ledger.finish_cleanup(entry.entry_key)
    return tuple(dict.fromkeys(policy_agent_ids))


def valid_creation_stamp(value: object) -> str | None:
    """Use only a persisted, timezone-aware timestamp as incarnation evidence."""
    if isinstance(value, str):
        try:
            canonical_timestamp(value)
        except ValueError:
            pass
        else:
            return value
    return None


def anchor_evidence(anchor: Path) -> dict[str, int | str] | None:
    """Identity and contents of the original Anchor document without following links."""
    config = anchor / "project.json"
    try:
        directory = anchor.lstat()
        if is_link_status(directory) or not stat.S_ISDIR(directory.st_mode):
            return None
        status = config.lstat()
        if is_link_status(status) or not stat.S_ISREG(status.st_mode) or not status.st_ino:
            return None
        with config.open("rb") as source:
            digest = file_digest(source, "sha256").hexdigest()
    except FileNotFoundError, NotADirectoryError:
        return None
    return {"device": status.st_dev, "inode": status.st_ino, "sha256": digest}


def archive_project(
    services: ArchiveServices, project_id: str, *, copy_identity_files: bool
) -> ProjectArchiveOutcome:
    """Unroot the Project's Identity Agents, then move its Anchor and Sessions into a new entry.

    Each unroot is recorded in the entry before it happens, so a restore (or
    recovery of an interrupted archive) can root the Agent again.
    """
    ledger = services.sessions.archive_ledger
    agents = services.agents
    with services.snapshot_barrier.compound_mutation():
        project = services.projects.get(project_id)
        stamp = valid_creation_stamp(services.projects.creation_timestamp(project_id))
        ref = ledger.begin(
            ARCHIVE_KIND_PROJECT,
            subject_id=project_id,
            project_id=project_id,
            facts={
                "name": project.display_name,
                "cwd": project.cwd,
                "source_created_at": stamp,
                "payload_format": PROJECT_FORMAT_VERSION,
            },
            trees=lambda entry_id: (
                ArchiveTree(
                    payload_path(entry_id, "project"),
                    ARCHIVE_TREE_PROJECT,
                    f"projects/{project_id}",
                ),
            ),
        )
        tree = services.data_dir / payload_path(ref.entry_id, "project")
        unrooted: list[dict[str, Any]] = []
        completed: list[tuple[Agent, AgentUpdateResult]] = []
        copied_files: dict[str, tuple[str, ...]] = {}
        backed_up_files: dict[str, tuple[str, ...]] = {}
        try:
            for agent in agents.agents_rooted_in(project_id):
                default_workspace = agents.default_workspace(agent.id)
                workspace_reset = agent.workspace != default_workspace
                unrooted.append(
                    {
                        "agent_id": agent.id,
                        "agent_created_at": agent.created_at,
                        "workspace_before": agent.workspace,
                        "workspace_reset": workspace_reset,
                    }
                )
                patch: dict[str, Any] = {"unrooted_agents": unrooted}
                if stamp is None and len(unrooted) == 1:
                    evidence = anchor_evidence(services.data_dir / "projects" / project_id)
                    if evidence is None:
                        raise OSError(
                            "Cannot identify the Project Anchor before unrooting its Agents"
                        )
                    patch["rollback_anchor"] = evidence
                ledger.update_facts(ref.entry_key, patch)
                changes: dict[str, Any] = {"root_project_id": None}
                if workspace_reset:
                    changes["workspace"] = default_workspace
                result = agents.update_with_metadata(
                    agent.id,
                    copy_workspace_identity_files=copy_identity_files and workspace_reset,
                    **changes,
                )
                completed.append((agent, result))
                copied_files[agent.id] = tuple(result.copied_files)
                backed_up_files[agent.id] = tuple(result.backed_up_files)
            with services.projects.archive_files(project_id, tree):
                session_count = ledger.commit_scope(
                    ref.entry_key,
                    ArchiveScope(project_id=project_id),
                    facts={SESSION_SECRETS_PENDING: True},
                    cleanup_pending=True,
                )
        except BaseException:
            if _undo_unroots(services, completed):
                _abandon_unless_retained(services, ref, (tree,))
            raise
        try:
            entry = ledger.entry_by_key(ref.entry_key)
            if entry is not None:
                cleanup_currents(services, entry)
        except Exception:
            _LOGGER.exception(
                "Archive cleanup failed; it completes at the next start (entry=%s)", ref.entry_id
            )
    return ProjectArchiveOutcome(
        entry_id=ref.entry_id,
        project_id=project_id,
        session_count=session_count,
        affected_agent_ids=tuple(agent.id for agent, _result in completed),
        copied_files=copied_files,
        backed_up_files=backed_up_files,
    )


def _undo_unroots(
    services: ArchiveServices, completed: Sequence[tuple[Agent, AgentUpdateResult]]
) -> bool:
    """Compensate the unroots of a failed Project archive; ``False`` when one could not."""
    undone = True
    for previous, result in reversed(completed):
        try:
            services.agents.restore_update(previous, result)
        except Exception:
            _LOGGER.exception(
                "Could not root an Agent again after a failed Project archive (agent=%s)",
                previous.id,
            )
            undone = False
    return undone


def reroot_agents(
    services: ArchiveServices, records: Iterable[Any], project_id: str, archived_at: str
) -> builtins.list[str]:
    """Root recorded unrooted Agents in ``project_id`` again; return the Agents changed.

    An Agent that is gone, was replaced under the same id, or is meanwhile
    rooted elsewhere stays as it is. Its previous Workspace returns when the
    unroot reset it to the default, the Agent still uses that default and the
    previous Workspace still exists. A storage
    failure leaves the archive entry pending so recovery can retry.
    """
    rerooted: builtins.list[str] = []
    for record in records:
        if not isinstance(record, Mapping) or not isinstance(record.get("agent_id"), str):
            continue
        agent_id = str(record["agent_id"])
        agent = services.agents.find(agent_id)
        if agent is None and has_id_entry(services.data_dir / "agents", agent_id):
            raise AgentError(f"Cannot read Agent {agent_id} to restore its Default Project")
        if agent is None or agent.root_project_id is not None:
            continue
        recorded_creation = record.get("agent_created_at")
        if recorded_creation is not None:
            if (
                valid_creation_stamp(recorded_creation) is None
                or agent.created_at != recorded_creation
            ):
                continue
        else:
            # Entries without an identity stamp can still exclude an Agent born
            # after the Project was archived. Never guess an unreadable birth time.
            try:
                if canonical_timestamp(agent.created_at) > canonical_timestamp(archived_at):
                    continue
            except ValueError:
                _LOGGER.warning("Cannot identify an Agent for Project restore (agent=%s)", agent_id)
                continue
        changes: dict[str, Any] = {"root_project_id": project_id}
        before = record.get("workspace_before")
        if (
            record.get("workspace_reset") is True
            and isinstance(before, str)
            and agent.workspace == services.agents.default_workspace(agent_id)
            and is_dir_strict(Path(before))
        ):
            changes["workspace"] = before
        with services.agents.lifecycle_guard(), services.projects.configuration_guard():
            services.projects.get(project_id)
            services.agents.update_with_metadata(agent_id, **changes)
        rerooted.append(agent_id)
    return rerooted


def _abandon_unless_retained(
    services: ArchiveServices, ref: ArchiveEntryRef, trees: Sequence[Path]
) -> None:
    """Delete the entry of a failed archive whose files went back.

    When a payload tree remains or cannot be checked, keep its ``archiving``
    entry so startup recovery can return it. Never mask the archive failure.
    """
    try:
        retained = any(exists_strict(tree, follow_symlinks=False) for tree in trees)
    except OSError as error:
        _LOGGER.warning(
            "Archive left for recovery; its files could not be checked (entry=%s error=%s)",
            ref.entry_id,
            type(error).__name__,
        )
        return
    if retained:
        _LOGGER.warning(
            "Archive left for recovery; its files did not go back (entry=%s)", ref.entry_id
        )
        return
    try:
        services.sessions.archive_ledger.abandon(ref.entry_key)
    except Exception:
        _LOGGER.exception("Could not delete the entry of a failed archive (entry=%s)", ref.entry_id)
        return
    with suppress(OSError):
        (services.data_dir / ARCHIVE_ENTRIES_DIR / ref.entry_id).rmdir()
