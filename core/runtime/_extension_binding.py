"""Temporary Session preflight against the current Extension registration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import normalize_agent_tools
from core.agents.temporary import TemporaryAgentConfig
from core.runtime._workers import _RUNTIME_WORKERS
from core.tools import resolve_tool_access
from core.tools._tool_readiness import tool_is_ready_async
from core.tools.availability import normalize_tool_access
from core.tools.tools import Tool

if TYPE_CHECKING:
    from core.runtime._extension_host import ExtensionHostFactory


def _temporary_config_from_binding(binding: Any) -> TemporaryAgentConfig:
    """Decode one retained temporary descriptor through its canonical DTO."""

    raw = getattr(binding, "config", None)
    if not isinstance(raw, Mapping):
        raise RuntimeError("temporary execution configuration is invalid")
    try:
        return TemporaryAgentConfig(
            model=raw["model"],
            cwd=Path(raw["cwd"]),
            tool_access=replace(
                normalize_tool_access(raw["tool_access"]),
                fixed=raw.get("fixed_tool_access", False),
                exact=raw.get("exact_tool_access", bool(raw.get("app_chat_profile"))),
            ),
            allowed_skills=raw["allowed_skills"],
            tools=raw["tools"],
            name=raw["name"],
            temperature=raw.get("temperature"),
            top_p=raw.get("top_p"),
            thinking_effort=raw.get("thinking_effort"),
            fallback_models=raw.get("fallback_models"),
            identity_agent=raw.get("identity_agent"),
            identity_incarnation=raw.get("identity_incarnation"),
            model_override=raw.get("model_override"),
            thinking_effort_override=raw.get("thinking_effort_override"),
            instructions=raw.get("instructions", ""),
            prompt_blocks=raw.get("prompt_blocks"),
            project_memory_enabled=raw.get("project_memory_enabled", True),
            personal_memory_enabled=raw.get("personal_memory_enabled", True),
            private_tools=raw.get("private_tools"),
            permission_rules=raw.get("permission_rules"),
            permission_ceiling=raw.get("permission_ceiling"),
            permission_ceiling_profile=raw.get("permission_ceiling_profile"),
            permission_profile=raw.get("permission_profile"),
            inherit_permission_defaults=raw.get("inherit_permission_defaults", False),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("temporary execution configuration is invalid") from error


def _validate_temporary_tool_configuration(
    config: TemporaryAgentConfig,
    ordinary_tools: Mapping[str, Any],
) -> None:
    """Apply the shared Identity-Agent settings grammar to temporary profiles."""

    try:
        normalize_agent_tools(config.tools)
    except ValueError as error:
        raise RuntimeError("temporary Tool settings are invalid") from error

    requested = set(config.tool_access.denied) | set(config.tool_access.granted)
    if config.tool_access.mode == "selected":
        requested.update(config.tool_access.allowed)
    requested.update(config.tools)
    unknown = requested - set(ordinary_tools)
    if unknown:
        raise RuntimeError("temporary Tool configuration refers to an unavailable Tool")


async def validate_binding(host: ExtensionHostFactory, binding: Any) -> None:
    registry = host._extensions
    if registry is None:
        raise RuntimeError("temporary execution is unavailable")
    capability = registry.session_capability(binding, host.tools)
    if capability is None:
        raise RuntimeError("temporary execution is unavailable")
    try:
        private_tools = await _RUNTIME_WORKERS.run(
            _validate_binding_blocking,
            host,
            binding,
            capability.tool_names,
        )
        if not all(await asyncio.gather(*(tool_is_ready_async(tool) for tool in private_tools))):
            raise RuntimeError("temporary execution is unavailable")
    except Exception as error:
        if host.logger is not None:
            host.logger.warning(
                "Temporary Session preflight failed owner=%s group=%s participant=%s: %s",
                getattr(binding, "owner_name", ""),
                getattr(binding, "group_id", ""),
                getattr(binding, "participant_id", ""),
                error,
            )
        raise RuntimeError("temporary execution is unavailable") from error
    if (
        host._extensions is not registry
        or not registry.is_registration_current(capability.identity)
        or registry.session_capability(binding, host.tools) is None
    ):
        raise RuntimeError("temporary execution is unavailable")


def _validate_binding_blocking(
    host: ExtensionHostFactory,
    binding: Any,
    session_tool_grants: Sequence[str],
) -> list[Tool]:
    config = _temporary_config_from_binding(binding)
    if not config.cwd.is_dir():
        raise RuntimeError("temporary working directory is unavailable")
    resolved = host.agent_resolver.resolve_temporary_agent(
        binding.address,
        generation_id=binding.generation_id,
    )
    if config.identity_agent:
        host.agent_resolver.require_chat_model_configured(resolved.model)
    else:
        host.agent_resolver.require_model_configured(resolved.model)
    for fallback in resolved.fallback_models:
        if config.identity_agent:
            host.agent_resolver.require_chat_model_configured(fallback)
        else:
            host.agent_resolver.require_model_configured(fallback)

    catalog = host.tools.list_tools(include_internal=False)
    ordinary_tools = {tool.name: tool for tool in catalog if not tool.session_scoped}
    private_selections = {tool.name for tool in catalog if tool.session_scoped}
    # Private capabilities are granted by the owner; profiles may only deny
    # them. The ordinary selection applies as configured, also inside a
    # Project.
    assert host._extensions is not None
    record = next(item for item in host._extensions.records() if item.name == binding.owner_name)
    private_names = {tool.name for tool in record.declarations.tools if tool.session_scoped}
    ordinary_config = replace(
        config,
        tool_access=replace(
            config.tool_access,
            # A broad repository profile materializes the complete catalog.
            # Selecting a private name does not grant its capability.
            allowed=tuple(
                name for name in config.tool_access.allowed if name not in private_selections
            ),
            denied=tuple(name for name in config.tool_access.denied if name not in private_names),
        ),
    )
    _validate_temporary_tool_configuration(ordinary_config, ordinary_tools)
    project_id = binding.config.get(
        "working_project_id", getattr(binding.address, "project_id", None)
    )
    if project_id is not None:
        project = host.projects.get(project_id)
        if project.local_cwd is None or config.cwd.resolve() != project.local_cwd.resolve():
            raise RuntimeError("temporary working directory is outside its Project")

    available = host.tools.list_tools(include_internal=False)
    effective = resolve_tool_access(
        resolved.tool_access,
        available,
        resolved.memory_prompt_mode,
        workspace=resolved.workspace,
        project_memory_enabled=resolved.project_memory_enabled,
        session_tool_grants=session_tool_grants,
    )
    effective_by_name = {tool.name: tool for tool in available}
    # Ordinary Tools follow request-time readiness, just like other Agents;
    # an unrelated unconfigured integration cannot prevent this participant
    # from starting. The owner's private handoff capabilities must be ready.
    if set(effective.session_tool_grants) != set(session_tool_grants):
        raise RuntimeError("temporary execution is unavailable")
    return [effective_by_name[name] for name in effective.session_tool_grants]
