"""Prompt-time Tool visibility shared by schemas, catalogs, and block gates."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from core.agents._types import runtime_delegation_bindings
from core.agents.app_chats import app_chat_tool_grants
from core.prompts._types import (
    JsonObject,
    OnDemandEntry,
    PromptAgent,
    PromptAgentStore,
    ToolPromptRegistry,
)
from core.prompts.blocks import ToolAvailability
from core.tools.availability import (
    agent_tool_settings,
    apply_agent_target_tool_visibility,
    resolve_tool_access,
    subagent_allowed_agents,
)
from core.tools.on_demand import (
    CALL_TOOL_NAME,
    LOAD_TOOLS_TOOL_NAME,
    loads_tools_on_demand,
    on_demand_tool_entries,
    tool_group_names,
)
from core.tools.tools import ToolDefinitionProfileContext

# Registry names and summaries of Tools and apps, resolved on first use.
OnDemandEntries = Callable[[], tuple[OnDemandEntry, ...]]


class PromptToolPolicy:
    """Resolve the same Agent policy for every prompt-time view of its Tools."""

    def __init__(
        self, registry: ToolPromptRegistry, agent_store: PromptAgentStore | None = None
    ) -> None:
        self._registry = registry
        self._agents = agent_store

    def _subagent_targets(self, agent: PromptAgent) -> list[str]:
        allowed = subagent_allowed_agents(agent_tool_settings(getattr(agent, "tools", {})))
        bindings = runtime_delegation_bindings(agent)
        if "*" in allowed or getattr(agent, "project_id", None) is not None:
            return allowed
        if self._agents is None:
            return [target for target in allowed if target == agent.id or target not in bindings]
        targets = [
            target
            for target in allowed
            if target == agent.id
            or "@" in target
            or (
                (
                    target not in bindings
                    or self._agents.delegation_target_allowed(target, bindings[target])
                )
                and self._agents.placement_target_allowed(
                    agent.id, target, listed=True, wildcard=False
                )
            )
        ]
        return list(dict.fromkeys([*targets, *self._agents.automatic_targets(agent.id)]))

    def tool_availability(
        self,
        agent: PromptAgent,
        *,
        effective_tool_names: Collection[str] | None = None,
        session_tool_grants: Sequence[str] = (),
    ) -> ToolAvailability:
        """Return which Tools *agent* can call, asked by registry name.

        With *effective_tool_names* (the Tools a request lists) this is plain
        membership. Otherwise the Agent's live Tool policy is resolved once, on the
        first question, through the same path the Tool list uses.
        """
        if effective_tool_names is not None:
            listed = effective_tool_names
            return lambda tool_name: tool_name in listed
        resolved: frozenset[str] | None = None

        def available(tool_name: str) -> bool:
            nonlocal resolved
            if resolved is None:
                resolved = frozenset(
                    str(definition.get("name"))
                    for definition in self.prompt_definitions(agent, session_tool_grants)
                )
            return tool_name in resolved

        return available

    def agent_tool_allowed(
        self,
        agent: PromptAgent,
        tool_name: str,
        *,
        effective_tool_names: Collection[str] | None = None,
        session_tool_grants: Sequence[str] = (),
    ) -> bool:
        """Return whether *tool_name* is in the agent's effective prompt tool set.

        With *effective_tool_names* (the Tools the request lists) this is plain
        membership. Otherwise it reuses the same prompt-definition path the tools
        block uses (allowlist + derived ``memory`` visibility), so gate 2 cannot
        drift from what the tool list actually shows. A *tool_name* ending in
        ``*`` is a prefix: any listed name starting with the rest matches.
        """
        if tool_name.endswith("*"):
            prefix = tool_name[:-1]

            def matches(name: object) -> bool:
                return isinstance(name, str) and name.startswith(prefix)
        else:

            def matches(name: object) -> bool:
                return name == tool_name

        if effective_tool_names is not None:
            return any(matches(name) for name in effective_tool_names)
        definitions = self.prompt_definitions(agent, session_tool_grants)
        return any(matches(definition.get("name")) for definition in definitions)

    def provider_definitions(
        self,
        agent: PromptAgent,
        session_tool_grants: Sequence[str] = (),
        *,
        ready_only: bool = True,
    ) -> list[JsonObject]:
        profile_context = ToolDefinitionProfileContext.for_agent(agent)
        registered = self._registry.list_tools()
        resolution = resolve_tool_access(
            agent.tool_access,
            registered,
            profile_context.memory_prompt_mode,
            workspace=agent.workspace,
            project_memory_enabled=profile_context.project_memory_enabled,
            session_tool_grants=app_chat_tool_grants(agent, session_tool_grants),
        )
        definitions = self._registry.provider_definitions(
            resolution.allowed_tools,
            session_grants=resolution.session_tool_grants,
            ready_only=ready_only,
            profile_context=profile_context,
        )
        return _with_on_demand_transports(
            agent,
            registered,
            apply_agent_target_tool_visibility(
                definitions,
                agent_id=agent.id,
                allowed_agents=self._subagent_targets(agent),
            ),
            lambda: self._registry.provider_definitions(
                [CALL_TOOL_NAME, LOAD_TOOLS_TOOL_NAME],
                include_internal=True,
                ready_only=ready_only,
                profile_context=profile_context,
            ),
        )

    def prompt_definitions(
        self,
        agent: PromptAgent,
        session_tool_grants: Sequence[str] = (),
    ) -> list[JsonObject]:
        profile_context = ToolDefinitionProfileContext.for_agent(agent)
        registered = self._registry.list_tools()
        resolution = resolve_tool_access(
            agent.tool_access,
            registered,
            profile_context.memory_prompt_mode,
            workspace=agent.workspace,
            project_memory_enabled=profile_context.project_memory_enabled,
            session_tool_grants=app_chat_tool_grants(agent, session_tool_grants),
        )
        definitions = self._registry.prompt_definitions(
            resolution.allowed_tools,
            session_grants=resolution.session_tool_grants,
            profile_context=profile_context,
        )
        return _with_on_demand_transports(
            agent,
            registered,
            apply_agent_target_tool_visibility(
                definitions,
                agent_id=agent.id,
                allowed_agents=self._subagent_targets(agent),
            ),
            lambda: self._registry.prompt_definitions(
                [CALL_TOOL_NAME, LOAD_TOOLS_TOOL_NAME],
                include_internal=True,
                profile_context=profile_context,
            ),
        )

    def on_demand_entries(
        self,
        agent: PromptAgent,
        *,
        effective_tool_definitions: Sequence[Mapping[str, Any]] | None,
        on_demand_tools: Sequence[tuple[str, str]] | None,
        tool_groups: Collection[str],
        session_tool_grants: Sequence[str],
    ) -> OnDemandEntries:
        """Return the On-demand Tools one build lists, resolved on first use.

        Given *on_demand_tools* are used as they are. Without them, a build with
        *effective_tool_definitions* lists none, and a live build classifies the
        Tools the Agent's Tool list would offer.
        """
        if on_demand_tools is not None:
            given = tuple(
                OnDemandEntry(name, summary, name in tool_groups)
                for name, summary in on_demand_tools
            )
            return lambda: given
        if effective_tool_definitions is not None:
            return tuple
        resolved: tuple[OnDemandEntry, ...] | None = None

        def entries() -> tuple[OnDemandEntry, ...]:
            nonlocal resolved
            if resolved is None:
                groups = tool_group_names(self._registry.list_tools())
                if not groups and not loads_tools_on_demand(agent):
                    resolved = ()
                    return resolved
                summaries = on_demand_tool_entries(
                    self._registry,
                    agent,
                    self.provider_definitions(agent, session_tool_grants),
                    session_tool_grants=session_tool_grants,
                    tool_groups=groups,
                )
                resolved = tuple(
                    OnDemandEntry(name, summary, name in groups) for name, summary in summaries
                )
            return resolved

        return entries


def _tool_names(
    definitions: Sequence[Mapping[str, Any]] | None, on_demand: OnDemandEntries
) -> frozenset[str] | None:
    """Return the Tools a build with *definitions* counts as available, or ``None`` (live).

    The On-demand Tools count: the Agent can call them.
    """
    if definitions is None:
        return None
    return frozenset(
        [
            *(str(definition["name"]) for definition in definitions),
            *(entry.name for entry in on_demand()),
        ]
    )


def _with_on_demand_transports(
    agent: PromptAgent,
    registered: Sequence[Any],
    definitions: list[JsonObject],
    transports: Callable[[], list[JsonObject]],
) -> list[JsonObject]:
    """Only an offered app or ordinary On-demand loading needs the transports."""
    names = {definition["name"] for definition in definitions}
    if not loads_tools_on_demand(agent) and names.isdisjoint(tool_group_names(registered)):
        return definitions
    return [*definitions, *(tool for tool in transports() if tool["name"] not in names)]
