"""Validation and repair of current Session pointers under the Agent store lock."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.json_documents import document_change
from core.sessions import SessionAddress
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp

from ._config import _apply_defaults
from ._types import Agent, AgentError

if TYPE_CHECKING:
    from .agents import AgentStore

_LOGGER = get_logger("agents")


def selection(data: Mapping[str, Any]) -> tuple[str | None, str | None, str]:
    return (data.get("created_at"), data.get("updated_at"), data.get("current_session_id") or "")


def reset_current_after_session_removed(
    store: AgentStore,
    agent_id: str,
    removed_session_id: str,
    *,
    expected_incarnation: str | None = None,
) -> Agent:
    """Re-point an identity agent's current session after one is gone.

    Invoked as the final step of removing a session from this home — a move
    to another agent, or a deletion. If the removed session was this agent's
    current session, the pointer lands on the most recently active
    *remaining* session (max ``last_active_at``), or is cleared when none
    remain: the Agent then opens a new Session with its next message. If the
    removed session was not the current one, the pointer is left untouched.

    Read the stored config before any normalization to respect a newer selection.
    """
    with store._change():
        agent_path = store._require_agent_path(agent_id)
        agent = store._read_agent_config(agent_path)
        persisted_creation = agent.created_at if agent.creation_time_persisted else None
        if (
            expected_incarnation is not None and persisted_creation != expected_incarnation
        ) or agent.current_session_id != removed_session_id:
            return _apply_defaults(agent, store._agent_defaults())

        updated_agent = repair(store, agent, removed=True)
        return _apply_defaults(updated_agent, store._agent_defaults())


def live_agent_ids(store: AgentStore, agents: list[Agent]) -> set[str]:
    """Return the ids of *agents* whose current-Session pointer names a live personal chat.

    The pointer lives in ``agent.json`` and Sessions live in SQLite, with no
    transaction across both. Session removal re-aims it at write time
    (``reset_current_after_session_removed``), but a failed or interrupted
    re-aim, a restored Session store, or an offline edit can still leave it
    dangling, so reads that return the pointer keep verifying it - all
    pointers of a roster in one Session read.
    """
    pointers = {
        SessionAddress(None, agent.id, agent.current_session_id): agent.id
        for agent in agents
        if agent.current_session_id
    }
    if not pointers:
        return set()
    live = store._session_manager().existing_addresses(list(pointers), personal_only=True)
    return {pointers[address] for address in live}


def repair(store: AgentStore, agent: Agent, *, removed: bool = False) -> Agent:
    """Reads racing archive or Agent Takeover follow-up make the same selection."""
    sessions = store._session_manager()
    if not removed:
        removed = sessions.archive_ledger.pending_current_repair(
            agent.id, agent.current_session_id
        ) or sessions.pending_takeover_current_repair(
            agent.id,
            agent.current_session_id,
            agent.created_at if agent.creation_time_persisted else None,
        )
    if not removed:
        # A failed startup recovery can leave Sessions and the Agent tree
        # on opposite sides of the move. The selection is not dangling.
        pending = store._renames._load_rename_record()
        if pending and agent.id in (pending.source_id, pending.target_id):
            other = pending.target_id if agent.id == pending.source_id else pending.source_id
            if can_be_current(store, other, agent.current_session_id):
                raise AgentError("Current Session is waiting for Agent rename recovery")
    landing = sessions.newest_session_id(agent.id) if removed else None
    # A repair that a data snapshot defers retries after it (``_repairing_read``).
    with document_change(store._agent_path(agent.id), wait=False):
        updated_agent = replace(
            agent, current_session_id=landing or "", updated_at=utc_now_timestamp()
        )
        store._write_agent(updated_agent)
    if not removed:
        _LOGGER.info("Dangling current Session pointer cleared (agent=%s)", agent.id)
    return updated_agent


def validate(store: AgentStore, agent_id: str, session_id: Any) -> None:
    if not isinstance(session_id, str) or not session_id:
        raise AgentError("current_session_id must be a non-empty string")
    if not can_be_current(store, agent_id, session_id):
        address = SessionAddress(None, agent_id, session_id)
        if not store._session_manager().exists(address):
            raise AgentError(f"current session does not exist: {session_id}")
        raise AgentError("Only a personal chat can be the current Session.")


def can_be_current(store: AgentStore, agent_id: str, session_id: str) -> bool:
    address = SessionAddress(project_id=None, agent_id=agent_id, session_id=session_id)
    return bool(store._session_manager().existing_addresses([address], personal_only=True))
