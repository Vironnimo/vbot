"""Prepare a manual Compaction from the admitted Session and its available Model routes."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.chat._quick_chat import FrameSource
from core.chat._request_builder import RequestBuilder
from core.chat._run_permissions import (
    RunPermissions,
    live_run_permission_boundary,
    permitted_project_context,
    require_ssh_prompt_access,
)
from core.chat._run_state import (
    ChatLoopDependencies,
    RequestBuildInputs,
    RequestState,
    _ModelTarget,
    has_open_goal,
    is_subagent_session,
    withholds_subagent_tool,
)
from core.chat.messages import ChatMessage
from core.compaction.run_coordination import SummaryTarget
from core.computers.policy import working_directory_execution
from core.projects import resolve_prompt_project, resolve_skill_scope, runtime_agent_body
from core.prompts.pinned_context import (
    pinned_agent_body,
    pinned_memory_files,
    pinned_skill_catalog,
    pinned_soul_context,
    pinned_working_project_context,
)
from core.sessions import ChatSession
from core.utils.ssh_authority import require_ssh_work

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from core.runs import Run
    from core.sessions import TemporarySessionBinding


@dataclass(frozen=True)
class ManualCompactionRequest:
    """Materialized Chat request and adapters for one manual Compaction."""

    project_cwd: Path | None
    activation_skill_project_id: str | None
    request_state: RequestState
    request_inputs: RequestBuildInputs
    refresh_permissions: Callable[[], Awaitable[RunPermissions]]
    active_provider_id: str
    active_target: _ModelTarget
    summary: SummaryTarget


async def build_manual_request(
    dependencies: ChatLoopDependencies,
    requests: RequestBuilder,
    run_transform: Callable[..., Awaitable[Any]],
    run: Run,
    agent: Any,
    session: ChatSession,
    messages: list[ChatMessage],
    *,
    target: _ModelTarget,
    summary: SummaryTarget,
    temporary_binding: TemporarySessionBinding | None,
) -> ManualCompactionRequest:
    """Read the Session's current pins and materialize its pre-checkpoint request."""

    def check_ssh() -> None:
        ceiling = dependencies.agent_resolver.session_overrides(session.address).ceiling()
        require_ssh_prompt_access(agent, ceiling)

    selection = await dependencies.sessions.working_project_async(session.address)
    if selection.ssh_directory:
        require_ssh_work(selection.ssh_directory)
        await run_transform(check_ssh)
    prompt_project = await run_transform(
        resolve_prompt_project,
        dependencies.projects,
        run.working_project_id,
        check_ssh=check_ssh,
    )
    ssh_directory = selection.ssh_directory or (
        prompt_project.ssh_directory if prompt_project else None
    )
    require_ssh_work(ssh_directory)
    project_cwd = prompt_project.local_cwd if prompt_project else None
    await run_transform(
        dependencies.sessions.bind_prompt_directory,
        session.address,
        ssh_directory.to_dict() if ssh_directory else None,
    )
    soul_context = await run_transform(
        pinned_soul_context,
        dependencies,
        run.agent_id,
        run.session_id,
        agent,
        run.project_id,
    )
    agent_body = await run_transform(
        pinned_agent_body,
        dependencies,
        run.agent_id,
        run.session_id,
        agent,
        run.project_id,
        runtime_agent_body(agent),
    )
    skill_project_id, identity_agent_id = resolve_skill_scope(
        run.project_id,
        prompt_project,
        agent,
    )
    skill_registry = await run_transform(
        dependencies.resolve_skills,
        skill_project_id,
        identity_agent_id,
    )
    from core.chat._run_state import owned_skill_registry

    own_binding = (
        temporary_binding
        if temporary_binding is not None and temporary_binding.address == session.address
        else None
    )
    if run.project_id is not None and temporary_binding is None:
        skill_registry = skill_registry.for_project_team()
    skill_registry = owned_skill_registry(skill_registry, own_binding)
    skill_catalog = await run_transform(
        pinned_skill_catalog,
        dependencies,
        run.agent_id,
        run.session_id,
        agent,
        skill_registry,
        run.project_id,
        skill_project_id=skill_project_id,
    )
    subagent_session = await run_transform(
        is_subagent_session, dependencies.sessions, session.address
    )
    subagent_tool_withheld = subagent_session and await run_transform(
        withholds_subagent_tool, dependencies, session.address
    )
    # The next epoch's pin shows the boundary this Session's Runs have.
    resolver = dependencies.agent_resolver
    resolve_permissions_agent = (
        partial(
            resolver.resolve_temporary_agent_async,
            temporary_binding.address,
            generation_id=temporary_binding.generation_id,
            session=session.address,
        )
        if temporary_binding is not None
        else partial(
            resolver.resolve_agent_async,
            run.project_id,
            run.agent_id,
            session_id=run.session_id,
        )
    )
    refresh_permissions = partial(
        live_run_permission_boundary,
        dependencies,
        run,
        resolve_permissions_agent,
        address=session.address,
        project_root=prompt_project.local_cwd if prompt_project is not None else None,
        skill_registry=skill_registry,
        ssh_work=ssh_directory is not None,
    )
    permissions = await refresh_permissions()
    prompt_context = (
        await run_transform(
            permitted_project_context,
            prompt_project,
            permissions.boundary,
            memory_workspace=await run_transform(
                dependencies.projects.memory_workspace, prompt_project.project_id
            ),
        )
        if prompt_project is not None
        else None
    )
    memory_files_context = await run_transform(
        pinned_memory_files,
        dependencies,
        run.agent_id,
        run.session_id,
        agent,
        run.project_id,
        prompt_context,
    )
    working_project_context = await run_transform(
        pinned_working_project_context,
        dependencies,
        run.agent_id,
        run.session_id,
        agent,
        prompt_project,
        prompt_context,
        run.project_id,
    )
    quick_chat = None
    if ssh_directory is None and temporary_binding is None and "image" in target.input_modalities:
        execution = await dependencies.sessions.metadata_value_async(session.address, "execution")
        quick_chat = FrameSource(
            run,
            session,
            agent,
            permissions.boundary,
            working_directory_execution(execution, None),
        )
    inputs = RequestBuildInputs(
        quick_chat=quick_chat,
        ssh_directory=ssh_directory,
        replay_policy=target.replay_policy,
        reasoning_scope_model=target.model_reference,
        readable_replay=target.supports_readable_replay,
        input_modalities=target.input_modalities,
        wire_media_types=target.wire_media_types,
        model_direct_inputs=target.direct_inputs,
        max_image_bytes=target.max_image_bytes,
        image_resolution=target.image_resolution,
        max_request_images=target.max_request_images,
        tool_route_model_family=target.model_family,
        agent_body=agent_body,
        project_context=prompt_context,
        working_project_context=working_project_context,
        soul_context=soul_context,
        memory_files_context=memory_files_context,
        agent_project_id=run.project_id,
        skill_registry=skill_registry,
        skill_catalog=skill_catalog,
        session_messages_override=messages,
        subagent_session=subagent_session,
        subagent_tool_withheld=subagent_tool_withheld,
        goal_session=await run_transform(has_open_goal, dependencies.sessions, session.address),
        permissions=permissions.boundary,
        temporary_binding=own_binding,
    )
    state = await requests.build_request_state(agent, session, inputs=inputs)
    return ManualCompactionRequest(
        project_cwd=project_cwd,
        activation_skill_project_id=skill_project_id,
        request_state=state,
        request_inputs=inputs,
        refresh_permissions=refresh_permissions,
        active_provider_id=target.provider_id,
        active_target=target,
        summary=summary,
    )
