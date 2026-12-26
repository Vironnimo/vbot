"""Live editor catalog and prospective prompt inspection for owner-bound hosts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING, Any

from core.agents.temporary import TemporaryAgentConfig
from core.models.query import ModelQuery
from core.projects.resolver import effective_project_allowed_skills
from core.prompts.prompts import ProjectPromptContext
from core.providers.account_catalogs import account_model_routes
from core.providers.providers import ProviderConfig, model_has_zdr
from core.runtime._workers import _RUNTIME_WORKERS
from core.tools.availability import (
    BASH_ALLOWED_ENV_KEY,
    BASH_TOOL_SETTINGS_KEY,
    SUBAGENT_ALLOWED_AGENTS_KEY,
    SUBAGENT_TOOL_SETTINGS_KEY,
    activation_sources,
    normalize_tool_access,
)
from core.tools.on_demand import ToolListing

if TYPE_CHECKING:
    from core.runtime._extension_host import ExtensionHostFactory


async def extension_catalog(host: ExtensionHostFactory, identity: Any) -> dict[str, Any]:
    if host._extensions is None or not host._extensions.is_registration_current(identity):
        raise ValueError("Extension registration is no longer current")
    catalog = await _RUNTIME_WORKERS.run(_catalog_projection, host)
    if host._extensions is None or not host._extensions.is_registration_current(identity):
        raise ValueError("Extension registration is no longer current")
    return catalog


async def inspect_extension_prompt(
    host: ExtensionHostFactory, identity: Any, config: TemporaryAgentConfig, project_id: str | None
) -> dict[str, Any]:
    if host._extensions is None or not host._extensions.is_registration_current(identity):
        raise ValueError("Extension registration is no longer current")
    config = await _RUNTIME_WORKERS.run(
        host.agent_resolver.prepare_temporary_config, config, project_id
    )
    agent = await _RUNTIME_WORKERS.run(
        host.agent_resolver.preview_temporary_agent,
        replace(config, repository_profile=None, identity_profile=None),
        project_id,
    )
    registry = host._extensions
    if registry is None:
        raise ValueError("Extension registration is no longer current")
    grants = registry.preview_session_tools(
        identity, host.tools, config.tool_access, tuple(config.private_tools or ())
    )
    listing, model_direct_inputs = await host.chat_loop.preview_prompt_inputs(
        agent, session_tool_grants=grants
    )
    if config.private_tools and set(config.private_tools).difference(
        tool["name"] for tool in listing.definitions
    ):
        raise ValueError("The participant cannot access all required private Tools")
    result = await _RUNTIME_WORKERS.run(
        _prompt_projection,
        host,
        config,
        project_id,
        agent,
        listing,
        grants,
        model_direct_inputs,
    )
    if host._extensions is None or not host._extensions.is_registration_current(identity):
        raise ValueError("Extension registration is no longer current")
    return result


def _prompt_projection(
    host: ExtensionHostFactory,
    config: TemporaryAgentConfig,
    project_id: str | None,
    agent: Any,
    listing: ToolListing,
    grants: tuple[str, ...],
    model_direct_inputs: str,
) -> dict[str, Any]:
    host._ensure_started()
    project = host.projects.get(project_id) if project_id else None
    context = (
        ProjectPromptContext.from_project(
            project.project_id,
            project.display_name,
            project.repository_root(),
            project.instruction_files,
            ssh_directory=project.ssh_directory,
            memory_workspace=host.projects.memory_workspace(project.project_id),
            memory_enabled=project.memory_enabled,
        )
        if project is not None
        else None
    )
    blocks: list[dict[str, Any]] = []
    text = host.system_prompts.build_system_prompt(
        agent,
        agent_body=config.instructions,
        project_context=context,
        agent_project_id=None if config.identity_agent else project_id,
        skill_registry=host.skills_for(project_id, config.identity_agent).restricted_to(
            config.allowed_skills
        ),
        effective_tool_definitions=listing.listed,
        on_demand_tools=tuple(listing.on_demand.items()),
        tool_groups=listing.tool_groups,
        session_tool_grants=grants,
        model_direct_inputs=model_direct_inputs,
        block_details=blocks,
    )
    return {
        "text": text,
        "blocks": blocks,
        "tools": listing.definitions,
        "model": agent.model,
        "thinking_effort": agent.thinking_effort,
    }


def _inherited_agent_defaults(host: ExtensionHostFactory) -> dict[str, Any]:
    """Return the Agent default template values and live default thinking effort.

    ``tool_access`` and ``allowed_skills`` are the starting template values for
    newly created Agents and Swarm profiles (``defaults.agent``);
    ``thinking_effort`` remains the live shared default. Tool names no
    registered Tool has are left out: they grant and deny nothing.
    """
    defaults = host.agent_resolver.agent_defaults()
    registered = {
        tool.name
        for tool in host.tools.list_tools(include_internal=False)
        if not tool.session_scoped
    }
    access = normalize_tool_access(defaults.tool_access)
    access = replace(
        access,
        allowed=tuple(name for name in access.allowed if name in registered),
        denied=tuple(name for name in access.denied if name in registered),
    )
    return {
        "tool_access": access.to_dict(),
        "allowed_skills": list(defaults.allowed_skills),
        "thinking_effort": defaults.thinking_effort,
    }


def _catalog_projection(host: ExtensionHostFactory) -> dict[str, Any]:
    host._ensure_started()
    tools = host.tools.list_tools()
    # The temporary execution API accepts a server Path; its catalog contains
    # only Projects which can actually supply that working directory.
    projects = [project for project in host.projects.list() if project.local_cwd is not None]
    skill_choices = [
        {"name": skill.name, "description": skill.description}
        for skill in host._get_skills().list_all()
    ]
    return {
        # Profiles that existing Extension jobs and workflows can name.
        "agents": [
            {
                "id": agent.id,
                "name": agent.name,
                "description": agent.description,
                "placement": agent.placement.kind if agent.placement is not None else "chat",
                "incarnation": agent.incarnation,
                **(
                    {"extension_owner": agent.extension_owner}
                    if agent.extension_owner is not None
                    else {}
                ),
            }
            for agent in host.agents.list()
        ],
        "projects": [
            {
                "id": project.project_id,
                "name": project.display_name,
                "cwd": project.cwd,
                "agent_profiles": [
                    {
                        "id": member.agent_id,
                        "name": member.display_name,
                        "source": member.source,
                        "status": member.status,
                    }
                    for member in host.agent_resolver.cached_scan(project).team
                    if not member.unavailable_reason
                ],
                "allowed_skills": effective_project_allowed_skills(
                    project, host.project_skill_names(project.project_id)
                ),
            }
            for project in projects
        ],
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
                "constraints": list(tool.constraints),
                "family": tool.family,
                "family_label": tool.family_label,
                "activation": tool.activation,
                "activation_source": (
                    list(tool.activation_source)
                    if isinstance(tool.activation_source, tuple)
                    else tool.activation_source
                ),
            }
            for tool in tools
            if tool.catalog_visible and not tool.session_scoped
        ],
        "skills": skill_choices,
        "permission_profiles": host.agent_resolver.permission_profile_names(),
        "agent_defaults": _inherited_agent_defaults(host),
        "tool_activations": [
            {"name": tool.name, "sources": list(activation_sources(tool, catalog=tools))}
            for tool in tools
            if not tool.session_scoped and tool.activation == "follows"
        ],
        "tool_settings": {
            BASH_TOOL_SETTINGS_KEY: {
                "type": "object",
                "properties": {
                    BASH_ALLOWED_ENV_KEY: {
                        "type": "array",
                        "items": {"type": "string"},
                        "uniqueItems": True,
                    }
                },
                "additionalProperties": False,
            },
            SUBAGENT_TOOL_SETTINGS_KEY: {
                "type": "object",
                "properties": {
                    SUBAGENT_ALLOWED_AGENTS_KEY: {
                        "type": "array",
                        "items": {"type": "string"},
                        "uniqueItems": True,
                    }
                },
                "additionalProperties": False,
            },
        },
        "models": _catalog_models(host),
        "prompt_blocks": host.system_prompts.list_blocks(),
    }


def _catalog_models(host: ExtensionHostFactory) -> list[dict[str, Any]]:
    @cache
    def provider_routes(
        provider_id: str,
    ) -> tuple[ProviderConfig | None, dict[str, Callable[[str], str | None]]]:
        try:
            provider = host.providers.get(provider_id)
        except KeyError:
            return None, {}
        return provider, {
            connection.id: account_model_routes(
                host.provider_credentials, provider_id, f"{provider_id}:{connection.id}"
            )
            for connection in provider.connections
            if host.provider_credentials.is_usable(provider_id, f"{provider_id}:{connection.id}")
        }

    models: list[dict[str, Any]] = []
    for provider_id, model in host.models.query(ModelQuery()):
        provider, routes = provider_routes(provider_id)
        # An empty ``connections`` allowlist lets the Model run on every Connection.
        connections = [
            connection_id
            for connection_id, route in routes.items()
            if model.allows_connection(connection_id) and route(model.model_id) is not None
        ]
        if connections:
            models.append(
                {
                    "id": f"{provider_id}/{model.model_id}",
                    "name": model.name,
                    **({"zdr": True} if model_has_zdr(provider, model.metadata) else {}),
                    "connections": connections,
                    # The window of the Connection a bare binding resolves
                    # to: the first usable one the Model allows.
                    "context_window": model.context_window_for(connections[0]),
                    "capabilities": {
                        "task_types": list(model.capabilities.task_types),
                        "tools": model.capabilities.tools,
                        "reasoning": {
                            "supported": model.capabilities.reasoning.supported,
                            "control": model.capabilities.reasoning.control,
                            "levels": list(model.capabilities.reasoning.levels),
                            "budget_max": model.capabilities.reasoning.budget_max,
                            "mandatory": model.capabilities.reasoning.mandatory,
                        },
                    },
                }
            )
    return models
