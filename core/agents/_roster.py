"""Identity Agent enumeration, roster revisions and order persistence."""

from __future__ import annotations

import builtins
from pathlib import Path
from typing import TYPE_CHECKING

from core.agents._config import (
    AGENT_ORDER_FORMAT,
    AGENT_ORDER_SHAPE,
    _agent_order_document,
    _apply_defaults,
    validate_agent_order_data,
)
from core.agents._delegation import ensure_incarnation
from core.agents._placement import resolved
from core.agents._types import (
    BUILTIN_AGENT_IDS,
    Agent,
    AgentError,
    AgentListResult,
    AgentOrderConflictError,
    InvalidAgentOrderError,
    _AgentOrderDocument,
)
from core.config_validation import JsonConfigValidationError, load_validated_json_file
from core.json_documents import (
    JsonDocumentWriteError,
    document_change,
    strip_unknown_fields,
    write_json_document,
)
from core.settings import is_valid_agent_id
from core.utils.file_status import exists_strict, is_file_strict
from core.utils.logging import get_logger
from core.utils.user_order import apply_order, reorder_state, validated_reorder_request

if TYPE_CHECKING:
    from core.agents.agents import AgentStore


_LOGGER = get_logger("agents")


class AgentRoster:
    def __init__(self, owner: AgentStore) -> None:
        self._owner = owner

    def list(self) -> list[Agent]:
        """Enumerate personal and Extension-owned identities, excluding built-ins."""
        return list(self.list_with_order().agents)

    def list_with_order(
        self, *, personal_only: bool = False, include_builtins: bool = False
    ) -> AgentListResult:
        """Return the canonical roster plus its conflict-detection revision.

        A missing order document preserves the historical id order and is
        materialized on the first non-empty read. Stale ids are discarded and
        newly discovered valid Agents append at the end. A malformed order file
        never hides Agents: the roster falls back to id order and the invalid
        file remains available for ``doctor config`` diagnostics.
        """
        return self._owner._repairing_read(
            lambda: self._list_with_order(personal_only, include_builtins=include_builtins)
        )

    def _list_with_order(
        self,
        personal_only: bool,
        *,
        include_builtins: bool = False,
        strict_order: bool = False,
        reconcile_order: bool = True,
    ) -> AgentListResult:
        """:meth:`list_with_order` under the store lock."""
        agents_dir = self._owner._data_dir / "agents"
        defaults = self._owner._agent_defaults()
        try:
            entries = sorted(agents_dir.iterdir())
        except FileNotFoundError:
            return AgentListResult(agents=(), order_revision=0)
        except OSError as error:
            _LOGGER.warning("Could not scan Agent configs in %s: %s", agents_dir, error)
            return AgentListResult(agents=(), order_revision=0, complete=False)

        order = self._load_agent_order(strict=strict_order)
        complete = True
        invalid_ids: set[str] = set()
        unresolved: list[Path] = []
        loaded: list[tuple[Path, Agent]] = []
        owners: dict[str, Agent] = {}
        for entry in entries:
            agent_path = entry / "agent.json"
            try:
                if not is_file_strict(agent_path):
                    if is_valid_agent_id(entry.name):
                        unresolved.append(entry)
                    continue
                agent = self._owner._load_seeded_agent(agent_path)
                if personal_only and agent.extension_owner is None and agent.builtin is None:
                    agent = ensure_incarnation(self._owner, agent)
            except (AgentError, OSError) as error:
                invalid_ids.add(entry.name)
                unresolved.append(entry)
                if (
                    isinstance(error, OSError)
                    or isinstance(error.__cause__, JsonDocumentWriteError)
                    or (
                        isinstance(error.__cause__, JsonConfigValidationError)
                        and isinstance(error.__cause__.__cause__, OSError)
                    )
                ):
                    complete = False
                _LOGGER.warning("Skipping invalid Agent config %s: %s", agent_path, error)
                continue
            if agent.builtin is not None and not include_builtins:
                continue
            if personal_only and agent.placement is None:
                owners[agent.id] = agent
            if not personal_only or agent.extension_owner is None:
                loaded.append((agent_path, agent))
        # One Session read verifies every current pointer of the roster.
        live = self._owner._live_current_session_agent_ids([agent for _path, agent in loaded])
        agents: list[Agent] = []
        extension_agents: list[Agent] = []
        builtin_agents: dict[str, Agent] = {}
        persisted: dict[str, Agent] = {}
        for agent_path, raw_agent in loaded:
            try:
                if raw_agent.current_session_id and raw_agent.id not in live:
                    raw_agent = self._owner._repair_current_session(raw_agent)
                if raw_agent.builtin is not None:
                    builtin_agents[raw_agent.id] = _apply_defaults(raw_agent, defaults)
                    persisted[raw_agent.id] = raw_agent
                    continue
                collection = agents if raw_agent.extension_owner is None else extension_agents
                collection.append(_apply_defaults(raw_agent, defaults))
                persisted[raw_agent.id] = raw_agent
            except (AgentError, OSError) as error:
                complete = False
                _LOGGER.warning("Skipping invalid Agent config %s: %s", agent_path, error)

        # A malformed directory that never joined the roster does not block
        # bootstrap. A saved member, however, still owns its slot until removed.
        if order is not None and not invalid_ids.isdisjoint(order.agent_ids):
            complete = False
        ordered_agents = apply_order(
            agents, order.agent_ids if order is not None else (), item_id=lambda agent: agent.id
        )
        listed_agents = (
            *ordered_agents,
            *extension_agents,
            *(builtin_agents[id_] for id_ in BUILTIN_AGENT_IDS.values() if id_ in builtin_agents),
        )
        placements = (
            {agent.id: resolved(agent, owners.get) for agent in ordered_agents}
            if personal_only
            else {}
        )
        effective_ids = tuple(agent.id for agent in ordered_agents)
        if (
            order is not None
            and order.agent_ids != effective_ids
            and self._owner._renames._rename_record_path() in entries
        ):
            # The tree may have moved ahead of the order. Only rename recovery
            # can replace the old id without losing its position.
            try:
                reserved = self._owner._renames._pending_rename_paths()
            except AgentError, OSError:
                complete = False
            else:
                missing = set(order.agent_ids).difference(effective_ids)
                if any(agents_dir / agent_id in reserved for agent_id in missing):
                    complete = False
        if not reconcile_order or not complete or (not agents and order is None):
            return AgentListResult(
                agents=listed_agents,
                order_revision=order.revision if order is not None else 0,
                persisted=persisted,
                placements=placements,
                complete=complete,
                unresolved=tuple(unresolved),
            )

        order_path = self._owner._agent_order_path()
        try:
            order_is_invalid = order is None and exists_strict(order_path)
        except OSError:
            order_is_invalid = True  # an order that cannot be checked is never replaced
        if order is None and not order_is_invalid:
            materialized = _AgentOrderDocument(agent_ids=effective_ids, revision=1)
            try:
                self._write_agent_order(materialized)
            except (AgentError, OSError) as error:
                _LOGGER.warning("Could not persist Identity Agent order: %s", error)
            else:
                order = materialized
        elif order is not None and order.agent_ids != effective_ids:
            reconciled = _AgentOrderDocument(
                agent_ids=effective_ids,
                revision=order.revision + 1,
            )
            try:
                self._write_agent_order(reconciled)
            except (AgentError, OSError) as error:
                _LOGGER.warning("Could not reconcile Identity Agent order: %s", error)
            else:
                order = reconciled

        return AgentListResult(
            agents=listed_agents,
            order_revision=order.revision if order is not None else 0,
            persisted=persisted,
            placements=placements,
            unresolved=tuple(unresolved),
        )

    def reorder(
        self,
        agent_ids: builtins.list[str],
        *,
        expected_revision: int,
    ) -> AgentListResult:
        """Atomically replace the canonical order when roster and revision match."""
        with self._owner._change():
            try:
                agent_ids = validated_reorder_request(
                    agent_ids,
                    expected_revision,
                    ids_field="agent_ids",
                    valid_id=is_valid_agent_id,
                    item_label="Agent",
                )
            except ValueError as error:
                raise InvalidAgentOrderError(str(error)) from error

            current = self._list_with_order(
                personal_only=True, strict_order=True
            ).require_complete()
            current_ids = [agent.id for agent in current.agents]
            state = reorder_state(
                agent_ids,
                current_ids,
                expected_revision=expected_revision,
                current_revision=current.order_revision,
                repair_required=current.order_revision == 0,
            )
            if state == "membership_conflict":
                raise AgentOrderConflictError(
                    "Identity Agent roster changed; reload it before reordering",
                    current_revision=current.order_revision,
                )

            if state == "unchanged":
                return current
            if state == "revision_conflict":
                raise AgentOrderConflictError(
                    "Identity Agent order changed; reload it before reordering",
                    current_revision=current.order_revision,
                )

            next_order = _AgentOrderDocument(
                agent_ids=tuple(agent_ids),
                revision=current.order_revision + 1,
            )
            self._write_agent_order(next_order)
            agents_by_id = {agent.id: agent for agent in current.agents}
            return AgentListResult(
                agents=tuple(agents_by_id[agent_id] for agent_id in agent_ids),
                order_revision=next_order.revision,
                order_changed=True,
                persisted=current.persisted,
                placements=current.placements,
            )

    def _load_agent_order(self, *, strict: bool = False) -> _AgentOrderDocument | None:
        order_path = self._owner._agent_order_path()
        try:
            data = load_validated_json_file(
                order_path,
                validate_agent_order_data,
                missing_ok=True,
                missing_default=None,
            )
        except JsonConfigValidationError as error:
            if strict:
                raise AgentError(f"Refusing to overwrite Agent order: {error}") from error
            message = str(error)
            if message != self._owner._reported_order_error:
                _LOGGER.warning("Ignoring invalid Identity Agent order: %s", message)
                self._owner._reported_order_error = message
            return None

        self._owner._reported_order_error = None
        if data is None:
            return None
        data = strip_unknown_fields(data, AGENT_ORDER_SHAPE)
        return _AgentOrderDocument(
            agent_ids=tuple(data["agent_ids"]),
            revision=data["revision"],
        )

    def _write_agent_order(self, order: _AgentOrderDocument) -> None:
        """Write the roster order; it never waits under the lock (see ``_repairing_read``)."""
        order_path = self._owner._agent_order_path()
        with self._owner._write_lock, document_change(order_path, wait=False):
            try:
                write_json_document(order_path, _agent_order_document(order), AGENT_ORDER_FORMAT)
            except JsonDocumentWriteError as error:
                raise AgentError(str(error)) from error
        self._owner._reported_order_error = None
