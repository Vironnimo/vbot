"""The durable Sub-Agent tree, read from the Parent link of each Sub-Agent Session.

A Sub-Agent Session stores its Parent link in Session metadata
(``subagent_parent``): the public Sub-Agent id and the Parent Session's address.
Every question about the tree (who is whose child, how deep a Session is, which
Sub-Agent an id names) is answered from those links, so the tree survives
restarts and needs no in-memory registry. All functions here are blocking.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.sessions import (
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_REPLY_TARGET_META_KEY,
    SUBAGENT_SESSION_META_KEY,
    SessionAddress,
)
from core.sessions.errors import SessionNotFoundError

if TYPE_CHECKING:
    from core.sessions import ChatSessionManager, SubagentLinkSnapshot

# General ancestry lookups have a separate bound from the configured depth.
_MAX_CHAIN_LENGTH = 64
_TITLE_KEYS = ("title", "auto_title")


@dataclass(frozen=True)
class SubAgentLink:
    """One Sub-Agent Session and its link to the Parent Session."""

    id: str
    session: SessionAddress
    parent: SessionAddress
    title: str
    reply_target: str
    parent_generation_id: str | None = None
    generation_id: str | None = None
    last_run_status: str | None = None
    last_run_reason: str | None = None


def read_link(
    sessions: ChatSessionManager, address: SessionAddress, *, strict: bool = False
) -> SubAgentLink | None:
    """Return the Parent link, propagating unavailable metadata when ``strict``.

    A missing Session ends the tree in either mode. Callers making destructive
    decisions must distinguish that absence from a failed metadata read.
    """
    try:
        snapshot = sessions.subagent_link_metadata(address)
    except SessionNotFoundError:
        return None
    except Exception:
        if strict:
            raise
        return None
    if snapshot is None:
        return None
    return _link_from_snapshot(address, snapshot)


def find_link(sessions: ChatSessionManager, subagent_id: str) -> SubAgentLink | None:
    """Return the live Sub-Agent Session with public id *subagent_id*."""
    address = sessions.subagent_session(subagent_id)
    # The address may have been reused between the index and metadata reads.
    link = read_link(sessions, address) if address is not None else None
    return link if link is not None and link.id == subagent_id else None


def read_links(
    sessions: ChatSessionManager, addresses: Sequence[SessionAddress], *, strict: bool = True
) -> dict[SessionAddress, SubAgentLink]:
    """Read live Parent links from one Session snapshot."""
    return {
        address: link
        for address, snapshot in sessions.subagent_links_metadata(addresses, strict=strict).items()
        if (link := _link_from_snapshot(address, snapshot)) is not None
    }


def children(
    sessions: ChatSessionManager, parent: SessionAddress, *, strict: bool = False
) -> list[SubAgentLink]:
    """Return the Sub-Agents linked directly to *parent*, oldest first."""
    return _child_links(
        sessions.subagent_child_links([parent], strict=strict).get(parent, {}), parent
    )


def _child_links(
    snapshots: dict[SessionAddress, SubagentLinkSnapshot], parent: SessionAddress
) -> list[SubAgentLink]:
    return [
        link
        for address, snapshot in snapshots.items()
        if (link := _link_from_snapshot(address, snapshot)) is not None and link.parent == parent
    ]


def descendants(
    sessions: ChatSessionManager, root: SessionAddress, *, strict: bool = False
) -> list[SubAgentLink]:
    """Walk the complete subtree breadth first.

    Control operations need every descendant regardless of historical tree size.
    A visited set prevents corrupt cycles and duplicate links from repeating work.
    """
    found: list[SubAgentLink] = []
    seen = {root}
    pending = [root]
    while pending:
        level = sessions.subagent_child_links(pending, strict=strict)
        next_level: list[SessionAddress] = []
        for parent in pending:
            for link in _child_links(level.get(parent, {}), parent):
                if link.session in seen:
                    continue
                seen.add(link.session)
                found.append(link)
                next_level.append(link.session)
        pending = next_level
    return found


def descendant_paths(
    sessions: ChatSessionManager,
    root: SessionAddress,
    generation_id: str,
    candidates: set[SessionAddress],
) -> list[SubAgentLink]:
    """Read just the branches reaching candidate Sessions, for display only.

    Walk up from the few known owners in batches. Only links reachable from
    the requested generation belong to its tree. Return them in the same
    parent-before-child order that direct_subagent_ids uses for a full walk.
    """
    children_by_parent: dict[SessionAddress, list[SubAgentLink]] = {}
    seen = {root}
    pending = candidates - seen
    while pending:
        seen.update(pending)
        level = read_links(sessions, list(pending), strict=False)
        for link in level.values():
            children_by_parent.setdefault(link.parent, []).append(link)
        pending = {link.parent for link in level.values()} - seen

    # No cycle can reach the root: each child has one Parent, and we never
    # read the root's own Parent. An address can change between level reads.
    queue: deque[tuple[SessionAddress, str | None]] = deque([(root, generation_id)])
    paths = []
    while queue:
        parent, generation = queue.popleft()
        for link in children_by_parent.get(parent, ()):
            if link.parent_generation_id and link.parent_generation_id != generation:
                continue
            paths.append(link)
            queue.append((link.session, link.generation_id))
    return paths


def direct_subagent_ids(links: Sequence[SubAgentLink]) -> dict[SessionAddress, str]:
    """Group a descendants walk by the root's direct Sub-Agent on each branch."""
    above: dict[SessionAddress, str] = {}
    # Breadth first: every Parent except the root is already in the walk.
    for link in links:
        above[link.session] = above.get(link.parent, link.id)
    return above


def ancestors(
    sessions: ChatSessionManager, address: SessionAddress, *, strict: bool = False
) -> list[SessionAddress]:
    """Return Parents nearest first; ``strict`` refuses an unreadable chain."""

    def parent_of(child: SessionAddress) -> SessionAddress | None:
        link = read_link(sessions, child, strict=strict)
        return link.parent if link is not None else None

    return _ancestor_chain(address, parent_of, _MAX_CHAIN_LENGTH)


def depth_limit_reached(sessions: ChatSessionManager, address: SessionAddress, limit: int) -> bool:
    """Count only live Parent addresses, independently of display metadata."""

    def parent_of(child: SessionAddress) -> SessionAddress | None:
        return sessions.subagent_parents([child]).get(child)

    return len(_ancestor_chain(address, parent_of, limit)) >= limit


def _ancestor_chain(
    address: SessionAddress,
    parent_of: Callable[[SessionAddress], SessionAddress | None],
    limit: int,
) -> list[SessionAddress]:
    chain: list[SessionAddress] = []
    seen = {address}
    while len(chain) < limit:
        parent = parent_of(address)
        if parent is None or parent in seen:
            break
        chain.append(parent)
        seen.add(parent)
        address = parent
    return chain


def link_session(
    sessions: ChatSessionManager,
    address: SessionAddress,
    *,
    subagent_id: str,
    parent: SessionAddress,
    run_id: str,
    tool_call_id: str | None,
    tool_call_index: int | None,
) -> None:
    """Store the Parent link of a new Sub-Agent Session."""

    values = _link_metadata(
        subagent_id=subagent_id,
        parent=parent,
        run_id=run_id,
        tool_call_id=tool_call_id,
        tool_call_index=tool_call_index,
    )
    sessions.mutate_metadata(address, lambda metadata: metadata.update(values))


def _link_metadata(
    *,
    subagent_id: str,
    parent: SessionAddress,
    run_id: str,
    tool_call_id: str | None,
    tool_call_index: int | None,
) -> dict[str, Any]:
    """Build the Parent-link fields for creation or explicit linking."""
    return {
        SUBAGENT_SESSION_META_KEY: True,
        SUBAGENT_PARENT_META_KEY: {
            "id": subagent_id,
            "agent_id": parent.agent_id,
            "session_id": parent.session_id,
            "run_id": run_id,
            "tool_call_id": tool_call_id,
            "tool_call_index": tool_call_index,
            "project_id": parent.project_id,
        },
    }


def _link_from_snapshot(
    address: SessionAddress, snapshot: SubagentLinkSnapshot
) -> SubAgentLink | None:
    metadata = snapshot.metadata
    raw = metadata.get(SUBAGENT_PARENT_META_KEY)
    if not isinstance(raw, dict):
        return None
    subagent_id, agent_id, session_id = raw.get("id"), raw.get("agent_id"), raw.get("session_id")
    project_id = raw.get("project_id")
    if not (
        isinstance(subagent_id, str)
        and subagent_id
        and isinstance(agent_id, str)
        and agent_id
        and isinstance(session_id, str)
        and session_id
    ):
        return None
    if project_id is not None and not isinstance(project_id, str):
        return None
    return SubAgentLink(
        id=subagent_id,
        session=address,
        parent=SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id),
        title=next(
            (value for key in _TITLE_KEYS if isinstance(value := metadata.get(key), str) and value),
            "",
        ),
        reply_target="user" if metadata.get(SUBAGENT_REPLY_TARGET_META_KEY) == "user" else "parent",
        parent_generation_id=snapshot.parent_generation_id,
        generation_id=snapshot.generation_id,
        last_run_status=snapshot.last_run_status,
        last_run_reason=snapshot.last_run_reason,
    )


__all__ = [
    "SubAgentLink",
    "ancestors",
    "children",
    "depth_limit_reached",
    "descendant_paths",
    "descendants",
    "direct_subagent_ids",
    "find_link",
    "link_session",
    "read_link",
    "read_links",
]
