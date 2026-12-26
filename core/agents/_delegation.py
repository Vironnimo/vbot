"""Identity bindings for explicit delegation grants, owned by AgentStore.

A future grant records the current length of the target's retirement history.
The first identity retired after that cursor is its target forever. Recording
before detaching a live Agent makes failed cleanup safe without a multi-file
creation transaction; an aborted creation never consumes a future grant.
"""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    error_diagnostic,
    load_validated_json_file,
    validate_json_file,
    warn_unknown_keys,
)
from core.json_documents import (
    OPAQUE,
    JsonDocumentFormat,
    JsonDocumentWriteError,
    document_change,
    json_document,
    json_map,
    validate_format_version,
    write_json_document,
)
from core.settings import is_valid_agent_id
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp, parse_timestamp, utc_now_timestamp

from ._types import Agent, AgentError, RuntimeDelegationBinding, ScopedDelegationBinding

_LOGGER = get_logger("agents")

if TYPE_CHECKING:
    from .agents import AgentStore

_SHAPE = json_document({"origin", "retired"}, {"retired": json_map(OPAQUE)})


@dataclass
class _Retirements:
    origin: int
    retired: dict[str, list[str | None]]


def validate_bindings(value: Any) -> list[JsonDiagnostic]:
    """Validate the optional private grant metadata in an Agent document."""
    if not isinstance(value, dict):
        return [error_diagnostic("$.delegation_bindings", "must be an object")]
    diagnostics: list[JsonDiagnostic] = []
    for target, binding in value.items():
        path = f"$.delegation_bindings.{target}"
        if not isinstance(target, str) or not is_valid_agent_id(target):
            add_error(diagnostics, path, "must name an Identity Agent")
        if type(binding) is int and binding >= 0:
            continue
        try:
            parse_timestamp(binding)
        except TypeError, ValueError:
            add_error(diagnostics, path, "must be a creation timestamp or non-negative cursor")
    return diagnostics


def _validate_retirements(data: Any) -> list[JsonDiagnostic]:
    if not isinstance(data, dict):
        return [error_diagnostic("$", "must be an object")]
    diagnostics: list[JsonDiagnostic] = []
    if not validate_format_version(diagnostics, data, 1):
        return diagnostics
    warn_unknown_keys(diagnostics, "$", data, _SHAPE.fields, "Agent retirement field")
    origin = data.get("origin")
    if type(origin) is not int or origin <= 0:
        add_error(diagnostics, "$.origin", "must be a positive journal identity")
    retired = data.get("retired")
    if not isinstance(retired, dict):
        add_error(diagnostics, "$.retired", "must be an object")
        return diagnostics
    for target, stamps in retired.items():
        path = f"$.retired.{target}"
        if not isinstance(target, str) or not is_valid_agent_id(target):
            add_error(diagnostics, path, "must name an Identity Agent")
        if not isinstance(stamps, list):
            add_error(diagnostics, path, "must be a list of creation timestamps")
            continue
        for index, stamp in enumerate(stamps):
            if stamp is None:
                continue  # Rename destination: existing future grants were revoked.
            try:
                parse_timestamp(stamp)
            except TypeError, ValueError:
                add_error(diagnostics, f"{path}[{index}]", "must be a creation timestamp")
    return diagnostics


_FORMAT = JsonDocumentFormat(
    name="Agent retirements", version=1, shape=_SHAPE, validate=_validate_retirements
)


def validate_agent_retirements_file(path: str | Path) -> JsonValidationReport:
    return validate_json_file(path, _validate_retirements, missing_ok=True)


def _path(store: AgentStore) -> Path:
    return store.data_dir / "agents" / "retirements.json"


def _retirements(store: AgentStore, *, required: bool = False) -> _Retirements:
    try:
        data = load_validated_json_file(
            _path(store),
            _validate_retirements,
            missing_ok=True,
            missing_default=None,
        )
    except JsonConfigValidationError as error:
        raise AgentError(str(error)) from error
    if data is None:
        if required:
            raise AgentError("Agent retirement history is missing")
        return _Retirements(uuid4().int << 64, {})
    return _Retirements(data["origin"], cast(dict[str, list[str | None]], data["retired"]))


def _write_retirements(store: AgentStore, history: _Retirements) -> None:
    try:
        with document_change(_path(store), wait=False):
            write_json_document(
                _path(store), {"origin": history.origin, "retired": history.retired}, _FORMAT
            )
    except JsonDocumentWriteError as error:
        raise AgentError(str(error)) from error


def ensure_incarnation(store: AgentStore, agent: Agent) -> Agent:
    """Establish missing identity proof on a raw Agent under the store lock."""
    if agent.incarnation is not None:
        return agent
    stamped = replace(agent, created_at=new_creation_timestamp(store), creation_time_persisted=True)
    store._write_agent(stamped)
    return stamped


def _stamp(store: AgentStore, target: str) -> str | None:
    if not store.exists(target):
        return None
    return ensure_incarnation(store, store._read_agent_config(store._agent_path(target))).created_at


def new_creation_timestamp(store: AgentStore) -> str:
    """Keep the existing creation identity unique even with a repeated clock."""
    from ._config_schema import _validated_agent_data

    stamps = {
        stamp
        for items in _retirements(store).retired.values()
        for stamp in items
        if stamp is not None
    }
    for path in (store.data_dir / "agents").glob("*/agent.json"):
        try:
            stamp = _validated_agent_data(path).get("created_at")
            if not isinstance(stamp, str):
                continue
            parse_timestamp(stamp)
        except AgentError, OSError, TypeError, ValueError:
            continue
        stamps.add(stamp)
    now = parse_timestamp(utc_now_timestamp())
    identities = {parse_timestamp(stamp) for stamp in stamps}
    while now in identities:
        now += timedelta(microseconds=1)
    return format_canonical_timestamp(now)


def without_unbound_grants(agent: Agent) -> Agent:
    """Revoke legacy explicit Identity grants whose intended target is unproven.

    The missing binding is the migration marker: once the list is saved without
    that target, an explicit re-add goes through ``bind_changes`` normally.
    Wildcards, qualified targets and implicit self-delegation keep their scope.
    """
    from core.tools.availability import subagent_allowed_agents

    allowed = subagent_allowed_agents(agent.tools)
    revoked = {
        target
        for target in allowed
        if target != agent.id
        and is_valid_agent_id(target)
        and target not in agent.delegation_bindings
    }
    if not revoked:
        return agent
    tools = {
        **agent.tools,
        "subagent": {
            **agent.tools.get("subagent", {}),
            "allowed_agents": [target for target in allowed if target not in revoked],
        },
    }
    return replace(agent, tools=tools)


def bind_changes(store: AgentStore, agent: Agent, previous: Agent | None) -> Agent:
    """Bind newly added grants; an unchanged proven grant keeps its meaning."""
    from core.tools.availability import subagent_allowed_agents

    allowed = subagent_allowed_agents(agent.tools)
    before = set(subagent_allowed_agents(previous.tools)) if previous is not None else set()
    bindings = {key: value for key, value in agent.delegation_bindings.items() if key in allowed}
    newly_allowed: list[str] = []
    for target in allowed:
        if target in before or target in bindings or not is_valid_agent_id(target):
            continue
        if target == agent.id:
            bindings[target] = agent.created_at
            continue
        newly_allowed.append(target)
    bindings.update(capture_bindings(store, newly_allowed))
    return replace(agent, delegation_bindings=bindings)


def capture_bindings(store: AgentStore, targets: list[str]) -> dict[str, str | int]:
    """Snapshot new explicit Identity grants under the store's lifecycle lock."""
    bindings: dict[str, str | int] = {}
    retired: _Retirements | None = None
    for target in targets:
        if not is_valid_agent_id(target):
            continue
        stamp = _stamp(store, target)
        if stamp is not None:
            bindings[target] = stamp
        else:
            if retired is None:
                retired = _retirements(store)
                # A cursor is valid only together with its durable history.
                # Later absence cannot silently turn it into a fresh grant.
                _write_retirements(store, retired)
            bindings[target] = retired.origin + len(retired.retired.get(target, []))
    return bindings


def retire(store: AgentStore, target: str) -> None:
    """Record one occurrence while its source still exists, before any detachment."""
    stamp = _stamp(store, target)
    if stamp is None:
        return
    retired = _retirements(store)
    retired.retired.setdefault(target, []).append(stamp)
    _write_retirements(store, retired)


def revoke_future_grants(store: AgentStore, target: str) -> None:
    """Make a rename destination's removed grants inert in older Run snapshots too."""
    retired = _retirements(store)
    retired.retired.setdefault(target, []).append(None)
    _write_retirements(store, retired)


def target_allowed(store: AgentStore, target: str, binding: str | int) -> bool:
    """Compare a captured grant with the current persisted target identity."""
    from ._config_schema import _validated_agent_data

    if not store.exists(target):
        return False
    current = _validated_agent_data(store._agent_path(target)).get("created_at")
    try:
        if not isinstance(current, str):
            return False
        parse_timestamp(current)
    except ValueError:
        return False
    if isinstance(binding, str):
        return current == binding
    history = _retirements(store, required=True)
    retired = history.retired.get(target, [])
    cursor = binding - history.origin
    if type(binding) is not int or cursor < 0 or cursor > len(retired):
        return False
    return cursor == len(retired) or current == retired[cursor]


def retarget(agent: Agent, old: str, new: str, store: AgentStore) -> Agent:
    """Move a grant with its identity; materialize a future cursor before moving it."""
    bindings = dict(agent.delegation_bindings)
    binding = bindings.pop(old, None)
    if type(binding) is int and binding != 0:
        retired = _retirements(store, required=True)
        history = retired.retired.get(old, [])
        cursor = binding - retired.origin
        if cursor < 0 or cursor >= len(history):
            raise AgentError("Delegation grant has no matching Agent retirement")
        # A revoked future grant stays inert when an old holder config returns
        # from an archive and its listed target is renamed again.
        binding = history[cursor] or 0
    if binding is not None:
        bindings[new] = binding
    return replace(agent, delegation_bindings=bindings)


def archived_binding(store: AgentStore, target: str, agent: Agent) -> dict[str, str | None]:
    """Preserve a grant's original target proof when archive cleanup records it.

    A string that survived failed cleanup may name a different, older identity
    than the Agent now being archived. Restoration must never turn it into a
    fresh grant to that replacement. Missing proof remains explicitly unusable.
    """
    binding = agent.delegation_bindings.get(target)
    if binding is None:
        return {"target_created_at": None}
    if isinstance(binding, str):
        return {"target_created_at": binding}
    try:
        history = _retirements(store, required=True)
        retired = history.retired.get(target, [])
        cursor = binding - history.origin
        if 0 <= cursor < len(retired):
            return {"target_created_at": retired[cursor]}
        if cursor == len(retired):
            return {"target_created_at": _stamp(store, target)}
    except AgentError, OSError:
        pass
    return {"target_created_at": None}


def remove_from_allow_lists(
    store: AgentStore, agent_id: str, *, best_effort: bool = False, preserve_own: bool = False
) -> tuple[str, ...]:
    """Remove a bare Identity Agent id from every delegation allow-list.

    Returns the ids of the Agents whose configs changed. An allow-list that
    named only ``agent_id`` becomes empty, which means self-delegation only,
    so no grant widens. With ``best_effort``, a config that cannot be
    written keeps its entry and the failure is logged instead of raised.
    """
    try:
        naming = list(allow_lists_naming(store, agent_id))
    except OSError as error:
        if not best_effort:
            raise
        _LOGGER.warning(
            "Could not read delegation lists to remove an Agent (agent=%s): %s",
            agent_id,
            error,
        )
        return ()
    changed: list[str] = []
    for agent, allowed_agents in naming:
        if preserve_own and agent.id == agent_id:
            continue
        tools = deepcopy(agent.tools)
        tools["subagent"]["allowed_agents"] = [item for item in allowed_agents if item != agent_id]
        try:
            store._write_agent(replace(agent, tools=tools, updated_at=utc_now_timestamp()))
        except (AgentError, OSError) as error:
            if not best_effort:
                raise
            _LOGGER.warning(
                "Could not remove an Agent from a delegation list; the entry stays "
                "(agent=%s policy_agent=%s): %s",
                agent_id,
                agent.id,
                error,
            )
            continue
        changed.append(agent.id)
    return tuple(changed)


def allow_lists_naming(store: AgentStore, agent_id: str) -> Iterator[tuple[Agent, list[str]]]:
    """Yield each Agent whose delegation allow-list names bare ``agent_id``, with that list.

    Project-qualified addresses such as ``builder@project`` name Config Agents
    and are a separate address space, so they never match. Configs are read
    side-effect free, and an invalid one is skipped as the roster skips it.
    """
    for agent_path in sorted((store._data_dir / "agents").glob("*/agent.json")):
        try:
            agent = store._read_agent_config(agent_path)
        except AgentError, OSError:
            continue
        subagent = agent.tools.get("subagent")
        if not isinstance(subagent, dict):
            continue
        allowed_agents = subagent.get("allowed_agents")
        if isinstance(allowed_agents, list) and agent_id in allowed_agents:
            yield agent, allowed_agents


def for_write(agent: Agent) -> Agent:
    """Keep only proven grants and bindings for targets still in the allow-list."""
    agent = without_unbound_grants(agent)
    allowed = agent.tools.get("subagent", {}).get("allowed_agents", [])
    return replace(
        agent,
        delegation_bindings={
            key: value for key, value in agent.delegation_bindings.items() if key in allowed
        },
    )


def delegation_target_allowed(
    store: AgentStore, target_id: str, binding: RuntimeDelegationBinding
) -> bool:
    """Whether a captured explicit grant still addresses this Identity Agent.

    Config loads exclude explicit Identity grants without bindings. This
    check fails closed for unavailable or invalid identity history.
    """
    with store._write_lock:
        try:
            if isinstance(binding, ScopedDelegationBinding):
                target = store.find(target_id)
                if target is None:
                    return False
                proofs = binding.helper if target.placement is not None else binding.chat
                return proofs is not None and all(
                    target_allowed(store, target_id, proof) for proof in proofs
                )
            return target_allowed(store, target_id, binding)
        except AgentError, OSError:
            return False
