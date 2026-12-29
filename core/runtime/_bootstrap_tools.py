"""Register built-ins in dependency order and publish the final Tool and prompt catalogs."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

from core.activity import SessionActivity
from core.agents import LIVE_BACKEND_BUILTIN
from core.channels import ChannelConfig
from core.chat.session_peers import PeerReplyForwarding, SessionPeers
from core.memory import MemoryService
from core.model_tasks.live import backend_instructions
from core.prompts import (
    PromptAgentStore,
    SkillPromptRegistry,
    SystemPromptManager,
)
from core.providers.http import ProviderHTTPTransports
from core.runtime._bootstrap_services import _protected_folders
from core.runtime._configuration import (
    _SKILLS_DIRNAME,
    _VBOT_ROOT,
)
from core.runtime._new_tools import attach_known_tools
from core.runtime._prompt_blocks import (
    _collect_prompt_block_definitions,
    _loaded_extension_names,
    _StorageManagerBlockStore,
)
from core.sessions import SessionAddress
from core.skills.authoring import SkillAuthoringService
from core.storage.layout import DataDirectoryLayout
from core.subagents import SubAgentCoordinator
from core.subagents.links import ancestors
from core.tools import (
    ChangeTracker,
    FileReadState,
    PageBrowser,
    register_analyze_image_tool,
    register_apply_patch_tool,
    register_background_tasks_tool,
    register_edit_tools,
    register_generate_image_tool,
    register_generate_music_tool,
    register_generate_speech_tool,
    register_generate_video_tool,
    register_read_tool,
    register_shell_tool,
    register_skill_manage_tool,
    register_skill_tool,
    register_terminal_tool,
    register_web_fetch_tool,
    register_web_search_tool,
)
from core.tools.calendar import register_calendar_tool
from core.tools.call_tool import register_call_tool
from core.tools.classify import register_classify_tool
from core.tools.cron import SessionAncestors, register_cron_tool
from core.tools.execute_code import register_execute_code_tool
from core.tools.live import LIVE_TOOL_FAMILY, register_live_tools
from core.tools.load_tools import register_load_tools_tool
from core.tools.peer_session import register_peer_session_tool
from core.tools.phone import register_phone_tools
from core.tools.portal import register_portal_tool
from core.tools.portal_registry import PortalRegistry
from core.tools.secrets import register_secrets_tool
from core.tools.shell_cli import ShellCliAccess
from core.tools.show_widget import register_show_widget_tool
from core.tools.status import register_status_tool
from core.tools.subagent import register_subagent_tools
from core.tools.tools import ToolPromptBlockRegistry, ToolRegistry
from core.tools.update_goal import register_update_goal_tool
from core.tools.update_plan import register_update_plan_tool
from core.tools.vbot import register_vbot_tool

if TYPE_CHECKING:
    from core.runtime.runtime import Runtime
    from core.utils.version import BuildIdentity


def register_builtin_tools(runtime: Runtime) -> None:
    assert runtime._storage is not None
    assert runtime._agent_secrets is not None
    assert runtime._chat_sessions is not None
    assert runtime._usage_recorder is not None
    assert runtime._live_tool_hosts is not None
    assert runtime._speech is not None
    assert runtime._image is not None
    assert runtime._music is not None
    assert runtime._video is not None
    assert runtime._decisions is not None
    assert runtime._update_handoffs is not None
    runtime._tools = ToolRegistry()
    runtime._tools.set_secrets(
        runtime._agent_secrets, generation_scope=runtime._chat_sessions.generation_scope
    )
    # Tool-owned System Prompt block declarations (D6): the tool side of the
    # unified contributor path. Project and Sub-Agent contribute their dynamic
    # catalogs/guidance here; the runtime hands declarations to the prompt
    # manager without importing tool classes into the prompt domain.
    runtime._tool_prompt_blocks = ToolPromptBlockRegistry()
    # Each Agent's Memory history lives beside its default Workspace.
    runtime._memory_service = MemoryService(
        history_root=runtime._storage.layout.agents,
        project_history_root=runtime._storage.layout.projects,
    )
    # Read stamps protect full-file writes; the file edit Tools use the same
    # state for mutation locks and post-success drift warnings (file_state.py).
    runtime._file_state = FileReadState()
    # Session-scoped file-content tracker for git-style change statistics
    # (change_tracker.py). Shared by the file edit Tools and the chat loop.
    runtime._change_tracker = ChangeTracker(scratch_root=runtime._storage.layout.scratch_temporary)
    # Chat lists these only for Agents that load Tools on demand
    # (core/tools/on_demand.py) and on routes that need the proxy.
    register_load_tools_tool(runtime._tools, runtime._tool_prompt_blocks)
    register_call_tool(runtime._tools)
    register_read_tool(
        runtime._tools,
        attachment_store=runtime._attachment_store,
        speech_service=runtime._speech,
        file_state=runtime._file_state,
        speech_max_size_bytes=runtime._speech_upload_max_size_bytes,
    )
    register_apply_patch_tool(runtime._tools, file_state=runtime._file_state)
    register_edit_tools(runtime._tools, file_state=runtime._file_state)
    register_live_tools(runtime._tools, runtime._live_tool_hosts)
    register_vbot_tool(
        runtime._tools,
        cli_launchers=runtime._cli_launchers,
        resolve_agent=lambda context: runtime.agent_resolver.resolve_agent_async(
            context.project_id,
            context.agent_id,
            session_id=context.session_id,
            require_model=False,
            include_temporary=True,
        ),
        data_dir=runtime._storage.data_dir,
        server_bind=lambda: (runtime._server_listen_host, runtime._server_port),
        update_handoffs=runtime._update_handoffs,
    )
    # The Live backend Agent's guidance names only the Tools it has.
    runtime._tool_prompt_blocks.register(
        LIVE_TOOL_FAMILY,
        render=lambda context: backend_instructions(context.tool_available),
        owner=f"builtin:{LIVE_BACKEND_BUILTIN}",
    )
    # The local browser starts with the first page that needs it.
    runtime._page_browser = PageBrowser(runtime._storage.layout.temporary / "browser")
    runtime._web_http_transports = ProviderHTTPTransports(http2=False, max_connections=None)
    register_web_fetch_tool(
        runtime._tools,
        attachment_store=runtime._attachment_store,
        temporary_files=runtime._storage.temporary_files,
        credential_resolver=runtime.resolve_environment_credential,
        settings_loader=runtime._storage.load_web_fetch_settings,
        browser=runtime._page_browser,
        input_estimate_factor=runtime._usage_recorder.input_estimate_factor,
        http_pools=runtime._web_http_transports,
    )
    register_web_search_tool(
        runtime._tools,
        runtime.resolve_environment_credential,
        runtime._storage.load_web_search_settings,
        http_pools=runtime._web_http_transports,
    )
    register_generate_speech_tool(runtime._tools, runtime._speech)
    register_classify_tool(runtime._tools, runtime._decisions)
    register_show_widget_tool(runtime._tools)
    # The server attaches the listeners; until then opening a Portal is refused.
    runtime._portals = PortalRegistry()
    register_portal_tool(runtime._tools, runtime._portals)
    register_analyze_image_tool(
        runtime._tools, runtime._image, attachment_store=runtime._attachment_store
    )
    register_generate_image_tool(runtime._tools, runtime._image)
    register_generate_video_tool(runtime._tools, runtime._video)
    register_generate_music_tool(runtime._tools, runtime._music)


def register_skill_tools(runtime: Runtime, resources_path: Path) -> None:
    assert runtime._tools is not None
    assert runtime._storage is not None
    assert runtime._agents is not None
    register_skill_tool(
        runtime._tools,
        runtime.skills_for,
        runtime.reload_skills_async,
        runtime.archived_skill,
        runtime.background_skill_protection,
    )
    # The agent skill-authoring write core refuses the bundled skills root;
    # ``skill_manage`` writes only the calling agent's private home.
    runtime._skill_authoring = SkillAuthoringService(
        protected_roots=[
            resources_path / _SKILLS_DIRNAME,
            DataDirectoryLayout(runtime._storage.data_dir).skill_documentation,
        ],
    )
    register_skill_manage_tool(
        runtime._tools,
        runtime._skill_authoring,
        runtime.agent_skills_dir,
        runtime.invalidate_agent_skills,
        runtime._resolve_shared_skills_dir,
        runtime._resolve_external_skill_scope,
        lifecycle_guard=runtime._agents.lifecycle_guard,
        resolve_subject_created_at=runtime._agents.capture_creation_identity,
        on_changed=runtime._notify_skills_changed,
        run_started_at=runtime.run_started_at,
        follow_merge=runtime.follow_skill_merge,
        resolve_global_skills_dir=lambda: runtime.global_skills_dir,
        publish_skill=runtime._publish_agent_skill,
        refresh_global_skills=runtime.reload_skills_async,
        resolve_registry=runtime.skills_for,
    )


def complete_tool_catalog(
    runtime: Runtime,
    *,
    build: BuildIdentity,
    fresh_instance: bool,
    mailboxes: Callable[[str], tuple[ChannelConfig, ...]],
) -> None:
    """Install producer-dependent Tools before applying Extension declarations."""
    assert runtime._tools is not None
    assert runtime._cron_service is not None
    assert runtime._calendar_service is not None
    assert runtime._automation_references is not None
    assert runtime._chat_run_manager is not None
    assert runtime._chat_loop is not None
    assert runtime._agent_secrets is not None
    assert runtime._storage is not None
    assert runtime._command_manager is not None
    assert runtime._trigger_service is not None
    assert runtime._chat_sessions is not None
    assert runtime._projects is not None
    assert runtime._agents is not None
    assert runtime._tool_prompt_blocks is not None
    assert runtime._command_checker is not None
    assert runtime._goal_service is not None
    assert runtime._session_plans is not None
    assert runtime._secret_requests is not None
    assert runtime._terminal_manager is not None
    assert runtime._computers is not None
    assert runtime._agent_resolver is not None
    assert runtime._models is not None
    assert runtime._started_at is not None
    assert runtime._providers is not None
    register_cron_tool(
        runtime._tools,
        runtime._cron_service,
        reference_lock=runtime._automation_references.lock,
        session_ancestors=_session_ancestors(runtime),
    )
    register_calendar_tool(
        runtime._tools,
        runtime._calendar_service,
        reference_lock=runtime._automation_references.lock,
        cron_service=runtime._cron_service,
    )
    runtime._shell_cli = ShellCliAccess(
        resolve_agent=lambda context: runtime.agent_resolver.resolve_agent_async(
            context.project_id,
            context.agent_id,
            session_id=context.session_id,
            require_model=False,
            include_temporary=True,
        ),
        resolve_skills=runtime.skills_for,
        data_dir=runtime._storage.data_dir,
        server_bind=lambda: (runtime._server_listen_host, runtime._server_port),
    )
    runtime._subagent_coordinator = SubAgentCoordinator(
        runtime,
        runtime._trigger_service,
        secrets=runtime._agent_secrets,
        can_suggest_cli=partial(
            runtime._shell_cli.can_suggest,
            checker=runtime._command_checker,
            launchers=runtime._cli_launchers,
        ),
    )
    runtime._subagent_coordinator.install(runtime._chat_run_manager)
    register_shell_tool(
        runtime._tools,
        runtime._command_manager,
        mailboxes=mailboxes,
        cli_launchers=runtime._cli_launchers,
        credential_resolver=runtime.resolve_environment_credential,
        credential_names=runtime.environment_credential_names,
        prompt_blocks=runtime._tool_prompt_blocks,
        update_handoffs=runtime._update_handoffs,
        projects=runtime._projects,
        scratch_areas=runtime._scratch_areas,
        secrets=runtime._agent_secrets,
        command_checker=runtime._command_checker,
        subagents=runtime._subagent_coordinator,
        review_shell=runtime._review_shell,
        has_shell_reviewers=runtime._has_shell_reviewers,
        shell_cli=runtime._shell_cli,
        protected_folders=partial(
            _protected_folders,
            Path(runtime._storage.data_dir),
            runtime._projects,
            runtime._agents,
        ),
    )
    register_execute_code_tool(
        runtime._tools,
        cli_launchers=runtime._cli_launchers,
        command_checker=runtime._command_checker,
        credential_names=runtime.environment_credential_names,
        scratch_areas=runtime._scratch_areas,
        prompt_blocks=runtime._tool_prompt_blocks,
    )
    runtime._session_activity = SessionActivity(
        sessions=runtime._chat_sessions,
        runs=runtime._chat_run_manager,
        commands=runtime._command_manager,
        completions=runtime._trigger_service,
        subagents=runtime._subagent_coordinator,
    )
    peers = SessionPeers(
        runtime._chat_sessions, runtime._session_activity, runtime._chat_run_manager
    )
    trigger_service = runtime._trigger_service
    runtime._peer_replies = PeerReplyForwarding(
        runtime._chat_sessions,
        lambda address, **delivery: trigger_service.submit_completion(address, **delivery),
        peers.address_of,
        peers.reference,
    )
    register_peer_session_tool(runtime._tools, peers, runtime._chat_loop)
    register_subagent_tools(
        runtime._tools,
        runtime._subagent_coordinator,
        runtime._tool_prompt_blocks,
    )
    register_update_goal_tool(runtime._tools, runtime._goal_service)
    register_update_plan_tool(runtime._tools, runtime._tool_prompt_blocks, runtime._session_plans)
    register_secrets_tool(
        runtime._tools,
        runtime._agent_secrets,
        runtime._secret_requests,
        runtime._tool_prompt_blocks,
    )
    register_background_tasks_tool(
        runtime._tools,
        runtime._command_manager,
        subagents=runtime._subagent_coordinator,
    )
    register_terminal_tool(
        runtime._tools,
        runtime._terminal_manager,
        runtime._projects,
        subagents=runtime._subagent_coordinator,
        scratch_areas=runtime._scratch_areas,
        command_checker=runtime._command_checker,
    )
    register_phone_tools(
        runtime._tools, runtime._computers, runtime._calendar_service.system_timezone_name
    )
    register_status_tool(
        runtime._tools,
        runtime._agent_resolver,
        runtime._chat_sessions,
        runtime._models,
        runtime._chat_run_manager,
        runtime._started_at,
        runtime._providers,
        runtime._projects,
        runtime._chat_loop.context_capacity,
        runtime.describe_agent_reasoning_render,
        runtime.timezone_name,
        activity_state=runtime._session_activity.state,
    )
    # Built-ins are all registered now; apply extension tools last so a
    # collision with any built-in name is skipped (built-in wins), right
    # before SystemPromptManager consumes the registry.
    if runtime._extensions is not None:
        runtime._extensions.apply_tools(runtime._tools)
    # Safe startup loads no Extension, so it would offer their Tools as new.
    if runtime.safe_startup_mode is None:
        runtime._known_tools = attach_known_tools(runtime, fresh_instance=fresh_instance)
    runtime._system_prompts = SystemPromptManager(
        runtime._storage,
        runtime._tools,
        cast(SkillPromptRegistry, runtime._skills),
        channel_registry=runtime._channel_service,
        vbot_version=str(runtime._config.get("VBOT_VERSION") or build.version),
        vbot_root=_VBOT_ROOT,
        data_root=runtime._storage.data_dir,
        memory_provider=runtime._memory_service,
        block_definitions=_collect_prompt_block_definitions(
            runtime._tool_prompt_blocks, runtime._extensions
        ),
        loaded_extensions=_loaded_extension_names(runtime._extensions),
        block_store=_StorageManagerBlockStore(runtime._storage),
        agent_store=cast(PromptAgentStore, runtime._agents),
        timezone_name=runtime.timezone_name,
    )


def _session_ancestors(runtime: Runtime) -> SessionAncestors | None:
    """The Parent Sessions of a Sub-Agent Session, read on the Session database's pool."""
    sessions = runtime._chat_sessions
    if sessions is None:
        return None

    async def parents(address: SessionAddress) -> list[SessionAddress]:
        return await sessions.run_async(ancestors, sessions, address)

    return parents
