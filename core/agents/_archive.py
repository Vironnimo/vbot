"""Moving one Identity Agent's files into an archive payload and back.

AgentStore internals: each function takes the store and runs under its change
admission and lock. Every tree moves through :func:`move_tree`, whose failure
always means "not moved", so compensation never has to guess which copy is
whole; it never deletes payload content.
"""

from __future__ import annotations

import builtins
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import _delegation
from core.agents._config import (
    _agent_document,
    _agent_from_dict,
    _apply_defaults,
    _validate_agent_id,
    _validate_new_agent_id,
)
from core.agents._config_schema import (
    AGENT_FORMAT,
    AGENT_FORMAT_VERSION,
    _validated_agent_data,
    load_validated_agent_json,
)
from core.agents._types import (
    BUILTIN_AGENT_IDS,
    Agent,
    AgentAlreadyExistsError,
    AgentError,
    ArchivedAgent,
    ArchivedAgentPayload,
    BuiltinAgentError,
    _AgentOrderDocument,
)
from core.agents._workspace import (
    _rebase_path_with_tree,
    _resolve_workspace,
    _workspace_for_storage,
)
from core.config_validation import decode_json_document_for_update
from core.json_documents import JsonDocumentWriteError, document_version_state, write_json_document
from core.settings import is_valid_agent_id
from core.utils.atomic import atomic_write_bytes
from core.utils.file_status import is_file_strict
from core.utils.ids import has_id_entry
from core.utils.logging import get_logger
from core.utils.timestamps import parse_timestamp, utc_now_timestamp
from core.utils.tree_move import move_tree

if TYPE_CHECKING:
    from core.agents.agents import AgentStore


_LOGGER = get_logger("agents")

# One removed or restored delegation grant: the holder's id and immutable
# creation timestamp, plus the archived id's position in its list.
Grant = Mapping[str, Any]


@contextmanager
def archive_files(store: AgentStore, agent_id: str, tree: Path) -> Iterator[ArchivedAgent]:
    """Move ``agents/<agent_id>`` to ``tree`` for the duration of the caller's commit.

    The body runs with the move done and the store locked; if it raises, the
    tree moves back. A Workspace outside the Agent's directory stays in place.
    """
    with store._snapshot_barrier.compound_mutation(), store._change():
        agent = store._read_agent_config(store._require_agent_path(agent_id))
        if agent.builtin is not None:
            raise BuiltinAgentError(f"The {agent.name} is built into vBot and cannot be deleted")
        _delegation.retire(store, agent_id)
        agent = store._read_agent_config(store._require_agent_path(agent_id))
        order = store._roster._load_agent_order()
        roster_index = (
            order.agent_ids.index(agent_id)
            if order is not None and agent_id in order.agent_ids
            else None
        )
        home = store._agent_dir(agent_id)
        workspace = _workspace_for_storage(agent.workspace, data_dir=store.data_dir)
        archived = ArchivedAgent(
            agent=_apply_defaults(agent, store._agent_defaults()),
            roster_index=roster_index,
            workspace=workspace,
            workspace_external=not Path(agent.workspace).resolve().is_relative_to(home.resolve()),
        )
        try:
            tree.parent.mkdir(parents=True, exist_ok=True)
            move_tree(home, tree)
        except OSError as exc:
            raise AgentError(f"Agent archival failed: {exc}") from exc
        try:
            yield archived
        except BaseException as exc:
            _move_back(tree, home, exc, "Agent archival failed")
            raise


def _move_back(source: Path, destination: Path, error: BaseException, failure: str) -> None:
    """Return a moved tree; when that fails too, say where the files are."""
    try:
        move_tree(source, destination)
    except OSError as move_error:
        raise AgentError(f"{failure} ({error}); Agent files retained at {source}") from move_error


def _return_to_payload(config: Path, archived_document: bytes) -> None:
    """Give a restored ``agent.json`` its archived bytes back before it returns to the payload.

    Should that fail, the payload keeps the rewritten document, which restores
    all the same; the failure is logged.
    """
    try:
        atomic_write_bytes(config, archived_document)
    except OSError as error:
        _LOGGER.warning("Could not return %s to its archived content: %s", config, error)


def remove_delegation_grants(
    store: AgentStore, agent_id: str, record: Callable[[builtins.list[Grant]], None]
) -> tuple[str, ...]:
    """Remove a bare ``agent_id`` from every delegation list; return the changed holders.

    ``record`` receives the grants before any config is written, so a restore
    can re-add them even when this step stops halfway. Best effort: a config
    that cannot be written keeps its entry and the failure is logged.
    """
    with store._change():
        try:
            grants: builtins.list[Grant] = [
                {
                    "agent_id": holder.id,
                    "agent_created_at": holder.incarnation,
                    "index": allowed.index(agent_id),
                    **_delegation.archived_binding(store, agent_id, holder),
                }
                for holder, allowed in _delegation.allow_lists_naming(store, agent_id)
            ]
        except OSError as error:
            _LOGGER.warning(
                "Could not read delegation lists to remove an Agent (agent=%s): %s",
                agent_id,
                error,
            )
            return ()
        if grants:
            record(grants)
        return _delegation.remove_from_allow_lists(store, agent_id, best_effort=True)


def inspect_archived(store: AgentStore, source: Path) -> ArchivedAgentPayload:
    """Read an archived Agent payload, the directory holding its ``agent.json``."""
    path = source / "agent.json"
    try:
        raw = decode_json_document_for_update(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ArchivedAgentPayload(None, "payload_missing")
    except OSError, ValueError, RecursionError:
        return ArchivedAgentPayload(None, "payload_invalid")
    version = document_version_state(raw, AGENT_FORMAT_VERSION)
    if version != "current":
        return ArchivedAgentPayload(None, f"{version}_format")
    try:
        data = load_validated_agent_json(path)
    except AgentError, OSError:
        return ArchivedAgentPayload(None, "payload_invalid")
    return ArchivedAgentPayload(
        _agent_from_dict(
            data, data_dir=store.data_dir, default_workspace=store._default_workspace(data["id"])
        )
    )


def restore_target_problem(store: AgentStore, target_id: str) -> str | None:
    """``invalid_target_id``, ``agent_id_taken`` (an Agent or an unfinished rename
    holds it, or a built-in Agent reserves it) or ``None`` when an archived
    Agent can return as ``target_id``."""
    if not is_valid_agent_id(target_id):
        return "invalid_target_id"
    if (
        target_id.casefold() in BUILTIN_AGENT_IDS.values()
        or has_id_entry(store.data_dir / "agents", target_id)
        or os.path.lexists(store._agent_dir(target_id))
        or store._agent_dir(target_id) in store._renames._pending_rename_paths()
    ):
        return "agent_id_taken"
    return None


@contextmanager
def restore_files(
    store: AgentStore,
    source: Path,
    target_id: str,
    *,
    workspace: str | None,
    root_project_id: str | None,
    owner_id: str | None = None,
) -> Iterator[Agent]:
    """Move an archived Agent payload to ``agents/<target_id>`` for the caller's commit.

    Once moved, its ``agent.json`` is rewritten to the target id, the Workspace
    and the root; unknown fields stay. ``workspace=None`` keeps the archived
    Workspace, moved along when it lies inside the Agent's directory. If the
    rewrite or the body raises, ``agent.json`` gets its archived bytes back and
    the tree moves back into the payload, so a failed restore leaves the payload
    as it was.
    """
    with store._snapshot_barrier.compound_mutation(), store._change():
        _validate_agent_id(target_id)
        data = load_validated_agent_json(source / "agent.json")
        archived_id = str(data["id"])
        if target_id != archived_id:
            # Returning under a new id names a new directory; the archived id is
            # existing data. Checked first: Windows reports a device name as taken.
            _validate_new_agent_id(target_id)
        if restore_target_problem(store, target_id) is not None:
            raise AgentAlreadyExistsError(f"Agent already exists: {target_id}")
        agents_dir = store.data_dir / "agents"
        home = store._agent_dir(target_id)
        restored = _restored_agent(
            store,
            data,
            target_id,
            workspace=workspace,
            root_project_id=root_project_id,
            owner_id=owner_id,
        )
        try:
            archived_document = (source / "agent.json").read_bytes()
            agents_dir.mkdir(parents=True, exist_ok=True)
            move_tree(source, home)
        except OSError as exc:
            raise AgentError(f"Agent restore failed: {exc}") from exc
        try:
            _write_restored_agent(store, restored)
            yield _apply_defaults(restored, store._agent_defaults())
        except BaseException as exc:
            _return_to_payload(home / "agent.json", archived_document)
            _move_back(home, source, exc, "Agent restore failed")
            raise


def _restored_agent(
    store: AgentStore,
    data: dict[str, Any],
    target_id: str,
    *,
    workspace: str | None,
    root_project_id: str | None,
    owner_id: str | None = None,
) -> Agent:
    if data.get("builtin") is None and (
        data.get("tool_access") is None or data.get("allowed_skills") is None
    ):
        # An archive entry written while Agents inherited Tool access or Skills
        # keeps the current shared template values on restore.
        defaults = store._agent_defaults()
        data = {
            **data,
            **({"tool_access": defaults.tool_access} if data.get("tool_access") is None else {}),
            **(
                {"allowed_skills": list(defaults.allowed_skills)}
                if data.get("allowed_skills") is None
                else {}
            ),
        }
    agent = _agent_from_dict(
        data, data_dir=store.data_dir, default_workspace=store._default_workspace(data["id"])
    )
    placement = agent.placement
    if placement is not None and placement.kind == "private":
        if owner_id is not None:
            placement = replace(placement, owner_id=owner_id)
        elif store.resolved_placement(agent)["orphaned"]:
            owners = [
                candidate
                for candidate in store.list_with_order().require_complete().agents
                if candidate.placement is None and candidate.incarnation == placement.owner_binding
            ]
            if len(owners) == 1:
                placement = replace(placement, owner_id=owners[0].id)
    restored_workspace = (
        _rebase_path_with_tree(
            agent.workspace, store._agent_dir(agent.id), store._agent_dir(target_id)
        )
        if workspace is None
        else _resolve_workspace(workspace, data_dir=store.data_dir)
    )
    return _delegation.without_unbound_grants(
        replace(
            agent,
            placement=placement,
            id=target_id,
            workspace=str(restored_workspace),
            root_project_id=root_project_id,
            updated_at=utc_now_timestamp(),
        )
    )


def _write_restored_agent(store: AgentStore, restored: Agent) -> None:
    try:
        write_json_document(
            store._agent_dir(restored.id) / "agent.json",
            _agent_document(
                restored,
                workspace=_workspace_for_storage(restored.workspace, data_dir=store.data_dir),
            ),
            AGENT_FORMAT,
        )
    except JsonDocumentWriteError as error:
        raise AgentError(str(error)) from error
    store._seed_workspace(Path(restored.workspace))


def complete_restore_files(
    store: AgentStore,
    target_id: str,
    *,
    source_id: str,
    expected_created_at: str | None,
    workspace: str | None,
    root_project_id: str | None,
    owner_id: str | None = None,
) -> None:
    """Replay the config rewrite after an interrupted move, without repairing Session pointers."""
    with store._snapshot_barrier.compound_mutation(), store._change():
        _validate_agent_id(target_id)
        data = load_validated_agent_json(store._agent_dir(target_id) / "agent.json")
        if data["id"] not in (source_id, target_id):
            raise AgentError(f"Agent restore target belongs to another Agent: {target_id}")
        try:
            if not isinstance(expected_created_at, str):
                raise ValueError
            parse_timestamp(expected_created_at)
            if data.get("created_at") != expected_created_at:
                raise ValueError
        except ValueError as error:
            raise AgentError(
                f"The restore target cannot be verified as the archived Agent: {target_id}"
            ) from error
        restored = _restored_agent(
            store,
            data,
            target_id,
            workspace=workspace,
            root_project_id=root_project_id,
            owner_id=owner_id,
        )
        _write_restored_agent(store, restored)


def _delegation_grant_holder(store: AgentStore, grant: Grant) -> tuple[Agent | None, str | None]:
    """Identify one grant's holder under the store lock, without repairing its config."""
    holder_id = grant.get("agent_id")
    if not isinstance(holder_id, str) or not is_valid_agent_id(holder_id):
        return None, "holder_unproven"
    holder_path = store._agent_dir(holder_id) / "agent.json"
    present = has_id_entry(store.data_dir / "agents", holder_id) and is_file_strict(holder_path)
    data = _validated_agent_data(holder_path) if present else {}
    problem = "holder_unproven" if present else "holder_missing"
    recorded_creation = grant.get("agent_created_at")
    holder_creation = data.get("created_at")
    if not isinstance(recorded_creation, str):
        return None, problem
    try:
        parse_timestamp(recorded_creation)
    except ValueError:
        return None, problem
    if holder_creation != recorded_creation:
        if isinstance(holder_creation, str):
            try:
                parse_timestamp(holder_creation)
            except ValueError:
                pass
            else:
                problem = "holder_replaced"
        # A holder may have been renamed while its target was archived. Only a
        # unique persisted match proves it; synthesized defaults never do.
        matches: builtins.list[dict[str, Any]] = []
        for path in (store.data_dir / "agents").glob("*/agent.json"):
            # Agent ids still distinguish case on Windows after a case-only rename.
            if path.parent.name == holder_id:
                continue
            try:
                candidate = _validated_agent_data(path)
            except AgentError, OSError:
                continue
            if candidate.get("created_at") == recorded_creation:
                matches.append(candidate)
        if len(matches) != 1:
            return None, "holder_unproven" if matches else problem
        data = matches[0]
        holder_id = data["id"]
    return (
        _delegation.without_unbound_grants(
            _agent_from_dict(
                data, data_dir=store.data_dir, default_workspace=store._default_workspace(holder_id)
            )
        ),
        None,
    )


def delegation_grant_problem(store: AgentStore, grant: Grant) -> str | None:
    """Read-only, never-raising incarnation check shared with grant restoration."""
    with store._write_lock:
        try:
            return _delegation_grant_holder(store, grant)[1]
        except AgentError, OSError:
            return "holder_unproven"


def restore_delegation_grants(
    store: AgentStore, target_id: str, grants: Sequence[Grant]
) -> tuple[str, ...]:
    """Re-add ``target_id`` to the delegation lists that held the archived id.

    Each grant goes back at its recorded position only for the same holder
    incarnation, when it does not list the target yet. Missing or invalid
    holder or target creation stamps cannot prove the original grant and are
    skipped, including older unstamped records. Failed writes propagate for retry.
    """
    changed: builtins.list[str] = []
    with store._change():
        for grant in grants:
            holder_id = grant.get("agent_id")
            index = grant.get("index")
            if not isinstance(holder_id, str):
                continue
            try:
                holder, _problem = _delegation_grant_holder(store, grant)
                if holder is None or holder.id == target_id:
                    continue
                bindings = dict(holder.delegation_bindings)
                target_creation = grant.get("target_created_at")
                if not isinstance(target_creation, str):
                    continue
                try:
                    parse_timestamp(target_creation)
                except ValueError:
                    continue
                if store.exists(target_id) and not store.delegation_target_allowed(
                    target_id, target_creation
                ):
                    continue
                bindings[target_id] = target_creation
                tools = deepcopy(holder.tools)
                subagent = tools.get("subagent")
                if not isinstance(subagent, dict):
                    continue
                allowed = builtins.list(subagent.get("allowed_agents") or [])
                if target_id in allowed:
                    continue
                position = index if isinstance(index, int) and index >= 0 else len(allowed)
                allowed.insert(min(position, len(allowed)), target_id)
                subagent["allowed_agents"] = allowed
                updated = _delegation.bind_changes(
                    store,
                    replace(
                        holder,
                        tools=tools,
                        delegation_bindings=bindings,
                        updated_at=utc_now_timestamp(),
                    ),
                    holder,
                )
            except (AgentError, OSError) as error:
                _LOGGER.warning(
                    "Could not restore a delegation grant (agent=%s policy_agent=%s): %s",
                    target_id,
                    holder_id,
                    error,
                )
                continue
            # A confirmed grant must remain pending if writing its holder failed.
            store._write_agent(updated)
            changed.append(holder.id)
    return tuple(changed)


def restore_roster_positions(
    store: AgentStore, positions: Iterable[tuple[str, int]], expected_revision: int
) -> None:
    """Insert earlier slots first to restore owner and private members in one roster write."""
    with store._change():
        if store.list_with_order().require_complete().order_revision != expected_revision:
            return
        order = store._roster._load_agent_order()
        if order is None:
            return
        agent_ids = list(order.agent_ids)
        for agent_id, index in sorted(positions, key=lambda item: item[1]):
            if agent_id in agent_ids:
                agent_ids.remove(agent_id)
                agent_ids.insert(min(max(index, 0), len(agent_ids)), agent_id)
        if tuple(agent_ids) != order.agent_ids:
            store._roster._write_agent_order(
                _AgentOrderDocument(agent_ids=tuple(agent_ids), revision=order.revision + 1)
            )
