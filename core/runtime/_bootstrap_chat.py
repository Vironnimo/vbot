"""Bind Projects, Agents and the Skill scan to the shared Chat loop."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

from core.agents.agents import Agent
from core.agents.temporary import TemporaryAgentRegistry
from core.automation import (
    LearningChanges,
    ReflectionService,
)
from core.channels import ChannelConfig
from core.chat import ChatLoop, ChatLoopDependencies, ChatMessage
from core.chat.block_resolver import ContentBlockResolver
from core.chat.local_date import local_date_reminder
from core.compaction import CompactionService
from core.projects import ProjectStore, build_agent_resolver
from core.runs import ChatRunManager, Run
from core.runtime._bootstrap_services import (
    _build_performance_service,
    _build_scratch_areas,
    _session_work_pending,
)
from core.runtime._configuration import _global_agent_defaults
from core.runtime._recall import RecallIntegration
from core.sessions import ChatSession, SessionAddress
from core.sessions.titles import SessionTitleService
from core.skills.authoring import skill_owner_roster
from core.skills.runtime import SkillRuntime
from core.tools import (
    register_memory_tool,
    register_project_tool,
)
from core.tools.skill import skill_loadable

if TYPE_CHECKING:
    from concurrent.futures import Future

    from core.runtime.runtime import Runtime
    from core.skills._global_scanning import PreparedGlobalSkills
    from core.subagents._types import SubAgentState


def bootstrap_chat(
    runtime: Runtime,
    resources_path: Path,
    loading_skills: Future[PreparedGlobalSkills],
    mailboxes: Callable[[str], tuple[ChannelConfig, ...]],
    chat_class: type[ChatLoop],
) -> bool:
    """Return whether Agent setup created the bootstrap Agent on a fresh instance."""
    storage = runtime._storage
    assert storage is not None
    assert runtime._agents is not None
    assert runtime._models is not None
    assert runtime._providers is not None
    assert runtime._provider_credentials is not None
    assert runtime._chat_sessions is not None
    assert runtime._tools is not None
    assert runtime._file_state is not None
    assert runtime._change_tracker is not None
    assert runtime._memory_service is not None
    assert runtime._embeddings is not None
    assert runtime._usage_recorder is not None
    assert runtime._skill_policy is not None
    assert runtime._skill_authoring is not None
    assert runtime._agent_secrets is not None
    assert runtime._session_plans is not None
    assert runtime.logger is not None
    runtime._projects = ProjectStore(
        storage.data_dir,
        sessions=runtime._chat_sessions,
        snapshot_barrier=runtime._snapshot_barrier,
    )
    register_project_tool(
        runtime._tools,
        runtime._projects,
        lambda: runtime.system_prompts,
        runtime.project_context_skills,
        runtime._file_state,
        memory_service=runtime._memory_service,
    )
    register_memory_tool(runtime._tools, runtime._memory_service, projects=runtime._projects)
    runtime._temporary_agents = TemporaryAgentRegistry(
        runtime._chat_sessions,
        capture_delegation_bindings=runtime._agents.capture_delegation_bindings,
        resolve_identity=lambda agent_id: cast(
            Agent, runtime.agent_resolver.resolve_agent(None, agent_id)
        ),
        profile_rules=lambda name: runtime.agent_resolver.permission_rules_for_profile(name),
        default_rules=lambda: runtime.agent_resolver.default_permission_rules(),
        default_thinking_effort=lambda: runtime.agent_resolver.agent_defaults().thinking_effort,
        prepare_config=lambda config, project_id: runtime.agent_resolver.prepare_temporary_config(
            config, project_id
        ),
    )
    runtime._agent_resolver = build_agent_resolver(
        runtime._agents,
        runtime._projects,
        runtime._models,
        runtime._providers,
        runtime._provider_credentials,
        lambda: _global_agent_defaults(runtime._storage),
        permission_profiles=lambda: storage.load_settings().get("permission_profiles", {}),
        project_skill_names=runtime.project_skill_names,
        profile_skill_content=runtime.profile_skill_content,
        preview_skill_preloads=runtime.preview_skill_preloads,
        skill_pool_names=lambda project_id: frozenset(
            skill.name for skill in runtime.skills_for(project_id).list_all()
        ),
        tool_names=lambda: tuple(
            tool.name for tool in runtime.tools.list_tools(include_session_scoped=False)
        ),
        temporary_agents=runtime._temporary_agents,
        sessions=runtime._chat_sessions,
        snapshot_barrier=runtime._snapshot_barrier,
    )
    # Creating the bootstrap Agent and the built-in Agents enters the snapshot
    # barrier on the calling thread, the Event Loop in the server lifespan. It never
    # waits there: no request, and so no data snapshot, is served before startup
    # completes.
    agents = runtime._agents
    agents.migrate_inherited_access()
    # Only an instance that existed before keeps its earlier Tool access.
    fresh_instance = agents.ensure_bootstrap() is not None
    agents.ensure_builtin_agents()
    runtime._recall = RecallIntegration(
        storage=storage,
        sessions=runtime._chat_sessions,
        tools=runtime._tools,
        models=runtime._models,
        embeddings=runtime._embeddings,
        extensions=lambda: runtime._extensions,
        logger=runtime.logger,
        agent_roster=lambda project_id: (
            [
                (member.agent_id, member.display_name)
                for member in runtime.agent_resolver.team_for_project(project_id)
            ]
            if project_id is not None
            else [(agent.id, agent.name) for agent in agents.list_with_builtins()]
        ),
        skill_check=partial(
            skill_loadable, runtime.skills_for, bundled_resource="references/session-search.md"
        ),
    )
    runtime._chat_run_manager = ChatRunManager(
        persistence=runtime._chat_sessions,
        input_withdrawer=runtime._chat_sessions.remove_accessor_input_async,
        unadmitted_input_withdrawer=runtime._chat_sessions.withdraw_unadmitted_accessor_input,
        admission_validator=runtime._validate_temporary_admission,
    )
    runtime.chat_runs = runtime._chat_run_manager
    runtime._scratch_areas = _build_scratch_areas(runtime)
    runtime._recall.observe_runs(runtime._chat_run_manager)
    runtime._performance = _build_performance_service(
        storage, runtime._chat_run_manager, runtime._build
    )
    if runtime._attachment_store is None:
        raise RuntimeError("Attachment store not available")
    resolver = ContentBlockResolver(runtime._attachment_store, transcriber=runtime._speech)

    # The reflection service starts review runs through the runtime's
    # streaming loop lazily at review time, so constructing it before the
    # loops is safe — the loops only need its notify hook.
    async def wait_for_librarian(agent_id: str) -> None:
        librarian = runtime._librarian_service
        if librarian is not None:
            await librarian.wait_for_pass(agent_id)

    runtime._reflection_service = ReflectionService(
        runtime,
        # Built later; a background review leaves the Skills to a running pass.
        librarian_wait=wait_for_librarian,
        librarian_running=lambda agent_id: (
            runtime._librarian_service is not None and runtime._librarian_service.running(agent_id)
        ),
    )
    # What a Run changed in Memory and own/shared Skills, and its undo.
    runtime._learning_changes = LearningChanges(
        memory=runtime._memory_service,
        skills=runtime._skill_authoring,
        skill_home=runtime.agent_skills_dir,
        run_active=runtime._chat_run_manager.is_running,
        project_memories=lambda: {
            project.project_id: runtime.projects.memory_workspace(project.project_id)
            for project in runtime.projects.list()
        },
        project_guard=runtime._projects.configuration_guard,
        skill_homes=lambda: {
            agent.id: runtime.agent_skills_dir(agent.id)
            for agent in skill_owner_roster(runtime.agents).require_complete().agents
        },
        agent_guard=runtime._agents.lifecycle_guard,
        subject_created_at=lambda agent_id: runtime.agents.get(agent_id).created_at,
    )
    runtime._session_title_service = SessionTitleService(
        runtime,
        usage_recorder=runtime._usage_recorder,
        secret_masker=lambda: runtime.agent_secrets.masker,
    )
    assert runtime._image is not None

    async def deliver_background_completions(run: Run, session: ChatSession) -> ChatMessage | None:
        service = runtime._trigger_service
        return (
            None if service is None else await service.deliver_background_completions(run, session)
        )

    async def subagent_ancestors(address: SessionAddress) -> list[SessionAddress]:
        coordinator = runtime._subagent_coordinator
        return [] if coordinator is None else await coordinator.ancestor_sessions(address)

    async def list_subagents(address: SessionAddress) -> list[SubAgentState]:
        coordinator = runtime._subagent_coordinator
        return [] if coordinator is None else await coordinator.subagents(address)

    prepared_skills = loading_skills.result()
    runtime._skills = prepared_skills.registry
    invalid_skill_count = len(runtime._skills.invalid_diagnostics())
    if invalid_skill_count > 0:
        runtime.logger.warning(
            "Loaded skills with %s invalid skill directories; see vbot.skills warnings for details",
            invalid_skill_count,
        )

    runtime._skill_runtime = SkillRuntime(
        mailbox_access=lambda agent_id: bool(mailboxes(agent_id)),
        registry=runtime._skills,
        docs_path=prepared_skills.docs_path,
        policy=runtime._skill_policy,
        storage=storage,
        agents=runtime._agents,
        projects=lambda: runtime.projects,
        extensions=runtime._extensions,
        resources_path=resources_path,
        logger=runtime.logger,
        reload_skills=runtime.reload_skills,
        authoring=runtime._skill_authoring,
    )
    chat_dependencies = ChatLoopDependencies(
        agent_resolver=runtime._agent_resolver,
        projects=runtime._projects,
        providers=runtime._providers,
        models=runtime._models,
        provider_credentials=runtime._provider_credentials,
        sessions=runtime._chat_sessions,
        run_manager=runtime._chat_run_manager,
        tools=runtime._tools,
        file_read_state=runtime._file_state,
        change_tracker=runtime._change_tracker,
        scratch_areas=runtime._scratch_areas,
        secrets=runtime._agent_secrets,
        storage=storage,
        get_extension_registry=lambda: runtime.extensions,
        get_system_prompts=lambda: runtime.system_prompts,
        local_date_reminder=partial(local_date_reminder, timezone_name=runtime.timezone_name),
        get_adapter=runtime.get_adapter,
        resolve_skills=runtime.skills_for,
        refresh_skills=runtime.refresh_skills_for,
        get_local_context_windows=runtime.local_context_windows,
        image_understanding_available=runtime._image.analysis_is_available,
        usage_recorder=runtime._usage_recorder,
        deliver_background_completions=deliver_background_completions,
        get_command_manager=lambda: runtime._command_manager,
        get_terminal_manager=lambda: runtime._terminal_manager,
        list_subagents=list_subagents,
        get_context_command_runner=lambda: runtime._watch_checks,
        subagent_ancestors=subagent_ancestors,
        peer_message_committed=lambda run, sender: (
            runtime._peer_replies.peer_message_committed(run, sender)
            if runtime._peer_replies is not None
            else None
        ),
        subagent_reply_target_changed=lambda address, target, message_id, generation_id: (
            runtime._subagent_coordinator.subagent_reply_target_changed(
                address, target, message_id, generation_id
            )
            if runtime._subagent_coordinator is not None
            else None
        ),
        server_port=lambda: runtime._server_port,
        server_hosts=runtime._own_server_hosts,
        subagent_tool_usable=lambda address: (
            runtime._subagent_coordinator is None
            or runtime._subagent_coordinator.subagent_tool_usable(address)
        ),
        work_pending=partial(_session_work_pending, runtime),
        plans=runtime._session_plans,
    )
    runtime._chat_loop = chat_class(
        chat_dependencies,
        attachment_resolver=resolver,
        compaction_service=CompactionService(
            pricing_lookup=runtime._models.pricing_for,
            usage_recorder=runtime._usage_recorder,
            secret_masker=chat_dependencies.secret_masker_for,
        ),
        reflection_service=runtime._reflection_service,
        session_title_service=runtime._session_title_service,
    )
    return fresh_instance
