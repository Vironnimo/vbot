"""Build the Extension host against one started Runtime and resolve calls in its scope."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.extensions import ExtensionRegistry
from core.extensions.operations import ExtensionHost
from core.extensions.runtime import ExtensionRuntime
from core.runtime import _settings
from core.runtime._configuration import _extension_load_options
from core.runtime._extension_host import ExtensionHostFactory
from core.runtime._workers import _RUNTIME_WORKERS
from core.settings.normalizers import extra_extension_directories

if TYPE_CHECKING:
    from core.permissions import PermissionBoundary
    from core.runtime.runtime import Runtime


def configure_extensions(runtime: Runtime, resources_path: Path, settings: dict[str, Any]) -> None:
    """Discover Extensions before the global Skill scan and bind live reload to the same graph."""
    assert runtime._storage is not None
    assert runtime._providers is not None
    assert runtime._provider_runtime is not None
    assert runtime.logger is not None
    live_config = partial(_live_extension_config, runtime)
    assert runtime._tools is not None
    extension_dirs = extra_extension_directories(settings)
    disabled_extensions, extension_config = _extension_load_options(settings)
    if runtime.safe_startup_mode is None:
        from core.extensions.dependencies import activate as activate_extension_dependencies

        activate_extension_dependencies(runtime._storage.data_dir)
        runtime._extensions = ExtensionRegistry.load(
            runtime._storage.data_dir / "extensions",
            extra_dirs=extension_dirs,
            disabled=disabled_extensions,
            config=extension_config,
            bundled_dir=resources_path / "extensions",
            config_provider=live_config,
            credential_resolver=runtime.resolve_environment_credential,
        )
    else:
        runtime._extensions = ExtensionRegistry()
    failed_extension_count = len(runtime._extensions.diagnostics())
    if failed_extension_count > 0:
        runtime.logger.warning(
            "Loaded extensions with %s failed extensions; see vbot.extensions errors for details",
            failed_extension_count,
        )
    runtime._extensions.apply_providers(runtime._providers)
    runtime._extension_runtime = ExtensionRuntime(
        storage=runtime._storage,
        resources_path=resources_path,
        tools=runtime._tools,
        get_registry=lambda: runtime._extensions,
        set_registry=runtime._set_extension_registry,
        get_command_dispatcher=lambda: runtime._command_dispatcher,
        extra_directories=extra_extension_directories,
        load_options=_extension_load_options,
        live_config=live_config,
        resolve_credential=runtime.resolve_environment_credential,
        reload_recall=runtime.reload_recall_backend,
        refresh_prompts=runtime._refresh_prompt_block_definitions,
        reload_skills=runtime.reload_skills_async,
        recover_recall=runtime._recover_recall_backend_if_deactivated,
        logger=runtime.logger,
        make_host=runtime._extension_host,
        archive_uninstalled_groups=runtime._archive_uninstalled_extension_groups,
        refresh_secret_sources=runtime._refresh_secret_sources_async,
        providers=runtime._providers,
        get_channels=lambda: runtime._channel_service,
        integrations_changed=runtime._provider_runtime._notify_catalog_changed,
        resume_integrations=lambda: runtime._operational_producers == "enabled",
        provider_publication=runtime._provider_runtime.model_configuration_publication_async,
    )
    runtime._refresh_secret_sources()


def _live_extension_config(runtime: Runtime, name: str) -> dict[str, Any]:
    """Read one extension's persisted config **live** from ``settings.json``.

    Backs ``ExtensionAPI.get_config()``: ``settings.update`` writes the
    ``extensions.config`` section, and the next call here sees it without a
    restart. Storage isolates malformed sections and normalizes the usable
    configuration with the same rules as initial registration.
    """
    if runtime._storage is None:
        return {}
    extensions_settings = runtime._storage.load_extensions_settings()
    config = extensions_settings.get("config", {})
    if not isinstance(config, dict):
        return {}
    value = config.get(name, {})
    return value if isinstance(value, dict) else {}


def build_host_factory(runtime: Runtime) -> ExtensionHostFactory:
    assert runtime._temporary_agents is not None
    return ExtensionHostFactory(
        host=ExtensionHost(
            data_dir=runtime.storage.data_dir,
            sample=runtime._sample_extension,
            resolve_agent=runtime.agent_resolver.resolve_agent,
            resolve_tool_agent=runtime._extension_tool_agent,
            resolve_tool_agent_async=runtime._extension_tool_agent_async,
            store_attachment=partial(runtime.attachment_store.store, require_known_type=True),
            resolve_credential=runtime.resolve_environment_credential,
            set_credential=partial(_settings.set_extension_credential, runtime),
            set_credential_async=partial(_settings.set_extension_credential_async, runtime),
            resolve_cwd=partial(_extension_cwd, runtime),
            resolve_permissions=partial(_extension_permissions, runtime),
            oauth_redirects=runtime.oauth_redirects,
        ),
        computers=runtime.computers,
        ensure_started=runtime._ensure_started,
        agent_resolver=runtime.agent_resolver,
        chat_loop=runtime.chat_loop,
        chat_run_manager=runtime.chat_run_manager,
        temporary_agents=runtime._temporary_agents,
        projects=runtime.projects,
        agents=runtime.agents,
        sessions=runtime.chat_sessions,
        secrets=runtime.agent_secrets,
        secret_store=runtime.storage.secrets,
        statistics_index=runtime.statistics_index,
        usage_recorder=runtime.usage_recorder,
        tools=runtime.tools,
        models=runtime.models,
        providers=runtime.providers,
        provider_credentials=runtime.provider_credentials,
        system_prompts=runtime.system_prompts,
        get_registry=lambda: runtime._extensions,
        get_skills=lambda: runtime.skills,
        skills_for=runtime.skills_for,
        project_skill_names=runtime.project_skill_names,
        resources=(runtime.terminal_manager, runtime.command_manager, runtime.trigger_service),
        terminals=runtime.terminal_manager,
        commands=runtime.command_manager,
        triggers=runtime.trigger_service,
        portals=runtime._portals,
        scratch_areas=runtime.scratch_areas,
        get_change_publisher=lambda: runtime._extension_change_publisher,
        get_notification_publisher=lambda: runtime._extension_notification_publisher,
        get_title_service=lambda: runtime._session_title_service,
        session_boundary=runtime._session_boundary,
        logger=runtime.logger,
        decisions=runtime._decisions,
        cron=runtime._cron_service,
    )


def _extension_cwd(runtime: Runtime, project_id: str | None, agent_id: str) -> Path:
    # No Session is at hand: the Agent works where its new Sessions would.
    agent = runtime.agent_resolver.resolve_agent(project_id, agent_id)
    working_project_id = runtime.agent_resolver.new_session_working_project(project_id, agent)
    if working_project_id is not None:
        cwd = runtime.projects.get(working_project_id).local_cwd
        if cwd is None:
            raise ValueError("This Extension operation requires a server working directory.")
        return cwd
    return Path(agent.workspace)


async def _extension_permissions(
    runtime: Runtime, project_id: str | None, agent_id: str
) -> PermissionBoundary:
    """The boundary of a new Session of the addressed Agent, as ``_extension_cwd``."""
    return await _RUNTIME_WORKERS.run(_new_session_boundary, runtime, project_id, agent_id)


def _new_session_boundary(
    runtime: Runtime, project_id: str | None, agent_id: str
) -> PermissionBoundary:
    agent = runtime.agent_resolver.resolve_agent(project_id, agent_id)
    working_project_id = runtime.agent_resolver.new_session_working_project(project_id, agent)
    project_root = (
        runtime.projects.get(working_project_id).local_cwd
        if working_project_id is not None
        else None
    )
    return runtime._session_boundary(agent, project_root, None, None)


def extension_tool_agent(runtime: Runtime, context: Any) -> Any:
    from core.sessions import SessionAddress, SessionNotFoundError

    address = SessionAddress(context.project_id, context.agent_id, context.session_id)
    try:
        binding = runtime.chat_sessions.temporary_binding(address)
    except SessionNotFoundError:
        # A temporary invocation needs its live Session. A call outside any
        # Session (Extension management such as MCP ``invoke``) runs as the
        # addressed Agent, which no Session overrides.
        if context.execution_owner is not None:
            raise ValueError("Temporary Tool invocation no longer owns this Session") from None
        return runtime.agent_resolver.resolve_agent(context.project_id, context.agent_id)
    if binding is not None:
        owner = context.execution_owner
        if owner is None or (
            owner.extension != binding.owner_name
            or owner.group_id != binding.group_id
            or owner.participant_id != binding.participant_id
            or owner.generation_id != binding.generation_id
        ):
            raise ValueError("Temporary Tool invocation no longer owns this Session")
        return runtime.agent_resolver.resolve_temporary_agent(
            address, generation_id=binding.generation_id, session=address
        )
    return runtime.agent_resolver.resolve_agent(
        context.project_id, context.agent_id, session_id=context.session_id
    )
