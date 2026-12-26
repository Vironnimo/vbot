"""New Tools: offering a Tool the user has not seen yet to the user's Agents.

``KnownTools`` (core/tools/known_tools.py) decides which Tools are new; this
module connects it to the registry, preserves earlier access once, and applies
the user's choice to the Agents (tools/access-policy.md -> New Tools).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any

from core.tools.availability import TOOL_ACCESS_MODE_ALL, normalize_tool_access
from core.tools.known_tools import (
    KnownTools,
    offered_tool,
    preserve_earlier_access,
    tool_access_has,
    with_tool_choice,
)
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.agents._types import Agent
    from core.agents.agents import AgentStore
    from core.projects.store import ProjectStore
    from core.runtime.runtime import Runtime
    from core.storage.storage import StorageManager
    from core.tools import Tool
    from core.tools.availability import ToolAccess

_LOGGER = get_logger("tools.new")
_TELEGRAM_DENIALS_MIGRATION = "telegram_tool_denials"


def attach_known_tools(runtime: Runtime, *, fresh_instance: bool) -> KnownTools:
    """Track the registry's Tools from now on; a fresh instance migrates nothing."""
    registry = runtime._tools
    storage = runtime._storage
    assert registry is not None and storage is not None

    def migrate(names: Sequence[str]) -> None:
        if not fresh_instance:
            _preserve_earlier_access(runtime._agents, runtime._projects, names)

    def changed() -> None:
        publisher = runtime._new_tools_publisher
        if publisher is not None:
            publisher()

    known = KnownTools(storage.data_dir, migrate=migrate, changed=changed)

    def migrate_telegram_denials() -> None:
        if fresh_instance:
            return
        changed_policies = _adjust_stored_policies(
            runtime._agents, runtime._projects, _preserve_telegram_denial
        )
        if _adjust_default_policy(storage, _preserve_telegram_denial):
            changed_policies.append("defaults.agent")
        if changed_policies:
            _LOGGER.info(
                "Kept earlier Telegram Tool denials (policies=%s)", ",".join(changed_policies)
            )

    known.migrate_once(_TELEGRAM_DENIALS_MIGRATION, migrate_telegram_denials)

    def observe() -> None:
        known.observe(registry.list_tools(include_internal=True))

    observe()
    registry.add_change_listener(observe)
    return known


def _preserve_telegram_denial(access: ToolAccess) -> ToolAccess:
    if access.mode == TOOL_ACCESS_MODE_ALL and "channel_send" in access.denied:
        return with_tool_choice(access, "telegram", False)
    return access


def _preserve_earlier_access(
    agents: AgentStore | None, projects: ProjectStore | None, names: Sequence[str]
) -> None:
    """Keep All-mode policies without the Tools they needed a grant for before."""
    changed = _adjust_stored_policies(agents, projects, partial(_preserved, names=tuple(names)))
    if changed:
        _LOGGER.info(
            "Kept earlier Tool access (tools=%s agents=%s)", ",".join(names), ",".join(changed)
        )


def _adjust_stored_policies(
    agents: AgentStore | None,
    projects: ProjectStore | None,
    adjust: Callable[[ToolAccess], ToolAccess],
) -> list[str]:
    """Rewrite the Agents' policies and their Project overrides; return what changed."""
    changed: list[str] = []
    if agents is not None:
        changed.extend(agents.adjust_tool_access(adjust, include_extension_owned=True))
    if projects is not None:
        for project in projects.list(allow_partial=True):
            for agent_id, override in project.overrides.items():
                raw = override.get("tool_access")
                if raw is None:
                    continue
                try:
                    current = normalize_tool_access(raw)
                except ValueError:
                    continue
                updated = adjust(current)
                if updated != current:
                    projects.set_override(
                        project.project_id, agent_id, "tool_access", updated.to_dict()
                    )
                    changed.append(f"{agent_id}@{project.project_id}")
    return changed


def _adjust_default_policy(
    storage: StorageManager, adjust: Callable[[ToolAccess], ToolAccess]
) -> bool:
    """Rewrite the stored starting Tool access of new Agents; an unset one stays unset."""
    stored = storage.load_defaults().get("agent", {}).get("tool_access")
    try:
        if stored is None or adjust(normalize_tool_access(stored)) == normalize_tool_access(stored):
            return False
    except ValueError:
        return False

    def mutate(settings: dict[str, Any]) -> bool:
        defaults = settings.get("defaults")
        agent = defaults.get("agent") if isinstance(defaults, dict) else None
        raw = agent.get("tool_access") if isinstance(agent, dict) else None
        if raw is None:
            return False
        try:
            current = normalize_tool_access(raw)
        except ValueError:
            return False
        updated = adjust(current)
        if updated == current:
            return False
        assert isinstance(agent, dict)
        agent["tool_access"] = updated.to_dict()
        return True

    return storage.update_settings(mutate)


def _preserved(access: ToolAccess, *, names: tuple[str, ...]) -> ToolAccess:
    return preserve_earlier_access(access, names)


def offered_agents(agents: AgentStore) -> list[Agent]:
    """The Agents a new Tool is offered to: the user's own, not built-in or Extension-owned."""
    return [
        agent for agent in agents.list() if agent.builtin is None and agent.extension_owner is None
    ]


def _pending_tools(runtime: Runtime, known: KnownTools) -> dict[str, Tool]:
    """Use the current registrations for both the offer and a possibly stale choice."""
    eligible = {
        tool.name: tool
        for tool in runtime.tools.list_tools(include_internal=True)
        if offered_tool(tool)
    }
    return {name: eligible[name] for name in known.pending(eligible)}


def new_tools_offer(runtime: Runtime) -> tuple[list[Tool], list[dict[str, Any]]]:
    """Return the new Tools and, for each offered Agent, whether it already has all of them.

    Safe startup mode tracks no Tools and offers none.
    """
    known = runtime._known_tools
    if known is None:
        return [], []
    if not _pending_tools(runtime, known):
        return [], []
    offered = offered_agents(runtime.agents)
    # The roster read can overlap an Extension replacing or withdrawing Tools.
    pending = _pending_tools(runtime, known)
    if not pending:
        return [], []
    agents = [
        {
            "id": agent.id,
            "name": agent.name,
            "mode": agent.tool_access.mode,
            "enabled": all(tool_access_has(agent.tool_access, name) for name in pending),
        }
        for agent in offered
    ]
    return list(pending.values()), agents


def apply_new_tools(
    runtime: Runtime,
    names: Sequence[str],
    agent_ids: Sequence[str] | None,
) -> tuple[list[str], bool]:
    """Give the new Tools ``names`` exactly to the Agents ``agent_ids``, then mark them seen.

    With no selection (None), just acknowledge the Tools and preserve all policies. Returns the
    changed Agent ids and whether the new Tools changed.
    """
    known = runtime._known_tools
    if known is None:
        return [], False
    pending = _pending_tools(runtime, known)
    chosen = [name for name in dict.fromkeys(names) if name in pending]
    if not chosen:
        return [], False
    updated: list[str] = []

    def apply(current: Callable[[], tuple[str, ...]]) -> None:
        assert agent_ids is not None
        offered = [agent.id for agent in offered_agents(runtime.agents)]
        enabled = set(agent_ids)

        def choose(access: ToolAccess, *, on: bool) -> ToolAccess:
            # The Agent store calls this after loading each policy, right before writing.
            for name in current():
                access = with_tool_choice(access, name, on)
            return access

        for on, ids in (
            (True, [agent_id for agent_id in offered if agent_id in enabled]),
            (False, [agent_id for agent_id in offered if agent_id not in enabled]),
        ):
            if ids:
                updated.extend(
                    runtime.agents.adjust_tool_access(partial(choose, on=on), agent_ids=ids)
                )

    changed = known.apply_selection(chosen, apply if agent_ids is not None else None)
    if updated:
        _LOGGER.info("New Tools applied (tools=%s agents=%s)", ",".join(chosen), ",".join(updated))
    return sorted(updated), changed
