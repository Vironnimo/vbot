"""Resolve an admitted Run against its Session, Project, Model and prompt pins."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from core.chat._prompt_block_epoch import PromptBlockPin
from core.chat._run_permissions import (
    PermissionInputs,
    live_run_permission_boundary,
    permitted_project_context,
    require_ssh_prompt_access,
)
from core.chat._run_state import (
    ChatLoopDependencies,
    _ModelTarget,
    _RunExecutionContext,
    _RunRequest,
    goal_is_open,
    owned_skill_registry,
    resolve_run_agent,
    withholds_subagent_tool,
)
from core.chat._session_snapshot import _SessionSnapshot
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.errors import ChatError
from core.chat.events import _close_adapter
from core.chat.messages import ChatMessage, JsonObject
from core.chat.usage import RequestContextUsage
from core.computers.policy import working_directory_execution
from core.computers.ssh import SshDirectory
from core.extensions._declarations import SessionCapabilityExpiredError
from core.json_documents import documents_written
from core.projects import (
    ProjectError,
    resolve_prompt_project,
    resolve_skill_scope,
    runtime_agent_body,
)
from core.projects._ssh_repository import SshSourceReads, ssh_source_resolution
from core.prompts import PinnedSkillCatalog
from core.prompts.pinned_context import (
    PINNED_AGENT_BODY_SLOT,
    PINNED_DYNAMIC_BLOCKS_SLOT,
    PINNED_MEMORY_FILES_SLOT,
    PINNED_SKILL_CATALOG_SLOT,
    PINNED_SOUL_CONTEXT_SLOT,
    PINNED_WORKING_PROJECT_CONTEXT_SLOT,
    TextPin,
    memory_files_pin,
    pins_agent_body,
    skill_catalog_pin,
    soul_pin,
    stamp_prompt_files_read,
    working_project_pin,
)
from core.providers.adapter import ChatTransportPreparer
from core.runs import Run, RunKind, RunStatus
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_SESSION_META_KEY,
    ChatSession,
    PromptPinCandidate,
    PromptStateSnapshot,
    SessionAddress,
    latest_project_tool_context_id,
)
from core.usage import classify_chat_origin
from core.utils.ssh_authority import require_ssh_work, ssh_work_scope
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.chat._request_builder import RequestBuilder
    from core.projects import Project
    from core.skills.skills import SkillRegistry


class _RunProjectInputs:
    """Share the authorized Project prompt read with the dependent Skill lookup at Run start."""

    def __init__(self, dependencies: ChatLoopDependencies) -> None:
        self._dependencies = dependencies
        self._sources: SshSourceReads = {}
        self._target: bool | SshDirectory = True

    def working_project(
        self,
        working_project_id: str,
        resolve_cwd: bool,
        allow_ssh: bool | SshDirectory,
        check_ssh: Callable[[], None],
    ) -> tuple[Path | None, Project | None]:
        try:
            with ssh_source_resolution(self._sources):
                project = resolve_prompt_project(
                    self._dependencies.projects,
                    working_project_id,
                    allow_ssh=allow_ssh,
                    check_ssh=check_ssh,
                )
        except (ProjectError, OSError) as error:
            raise ChatError(str(error)) from error
        if project is not None:
            self._target = project.ssh_directory or False
        return project.local_cwd if resolve_cwd and project is not None else None, project

    def skills(self, project_id: str | None, identity_agent_id: str | None) -> SkillRegistry:
        # The worker checks its current authority. A concurrent Anchor edit cannot
        # redirect the read to a different target from the authorized Project prompt.
        with ssh_work_scope(self._target), ssh_source_resolution(self._sources):
            return self._dependencies.resolve_skills(project_id, identity_agent_id)


async def _resolve_text_pins(
    dependencies: ChatLoopDependencies,
    address: SessionAddress,
    state: PromptStateSnapshot,
    specs: Sequence[TextPin | None],
) -> dict[str, str]:
    texts: dict[str, str] = {}
    missing: list[TextPin] = []
    for spec in specs:
        if spec is None:
            continue
        stored = state.pins.get(spec.slot)
        if stored is not None and spec.accepts(stored):
            texts[spec.slot] = str(stored[spec.text_key])
        else:
            missing.append(spec)
    if missing:
        captured = await asyncio.gather(
            *(_CHAT_TRANSFORM_WORKERS.run(spec.capture) for spec in missing)
        )
        candidates = {
            spec.slot: PromptPinCandidate(value, spec.accepts)
            for spec, value in zip(missing, captured, strict=True)
        }
        winners = await dependencies.sessions.ensure_prompt_pins_async(
            address, candidates, generation_id=state.generation_id
        )
        for spec in missing:
            winner = winners[spec.slot]
            texts[spec.slot] = str(winner[spec.text_key])
            if winner[spec.text_key] == candidates[spec.slot].value[spec.text_key]:
                stamp_prompt_files_read(
                    dependencies.file_read_state, state.generation_id, spec.read_paths
                )
    return texts


def _session_model_alias(
    messages: Sequence[ChatMessage],
    prompt_state: PromptStateSnapshot,
    session_model: str,
    target: _ModelTarget,
) -> tuple[str, str] | None:
    """Require the Session Model's latest exact Connection and Account in this epoch."""
    alias = (session_model, target.model_reference)
    for message in reversed(messages):
        if message.role == "compaction_checkpoint":
            # The checkpoint may have been built while already using this alias.
            # Its own Model call identifies the Summary Model, not the Chat route.
            pin = PromptBlockPin.from_payload(prompt_state.pins.get(PINNED_DYNAMIC_BLOCKS_SLOT))
            return alias if pin and pin.session_model_alias == alias else None
        if (
            message.role == "assistant"
            and message.model == session_model
            and not message.interrupted
        ):
            return alias if message.reasoning_scope == target.model_reference else None
    return None


async def create_run_execution_context(
    dependencies: ChatLoopDependencies,
    requests: RequestBuilder,
    run: Run,
    request: _RunRequest,
    *,
    session: ChatSession,
    session_snapshot: _SessionSnapshot | None = None,
    metadata: JsonObject | None = None,
    metadata_revision: int | None = None,
) -> _RunExecutionContext:
    """Resolve all stable execution inputs once at the Run boundary."""
    if session_snapshot is None:
        session_snapshot = await _SessionSnapshot.load(session)
    project_id = run.project_id
    working_project_id = run.working_project_id
    temporary_binding = request.temporary_binding
    temporary_source = temporary_binding or request.temporary_parent_binding
    owner_binding = temporary_binding
    if owner_binding is None and run.execution_owner is not None:
        owner = run.execution_owner
        owner_binding = await dependencies.sessions.run_async(
            dependencies.sessions.temporary_binding_by_participant,
            owner_name=owner.extension,
            group_id=owner.group_id,
            participant_id=owner.participant_id,
        )
        if owner_binding is None or owner_binding.generation_id != owner.generation_id:
            raise SessionCapabilityExpiredError("session capability expired")
    project_cwd: Path | None
    permission_revision = documents_written()
    permission_inputs = await PermissionInputs.read(
        dependencies, session.address, metadata=metadata
    )
    agent = await resolve_run_agent(
        dependencies, run, request, session_overrides=permission_inputs.overrides
    )
    target, fallback_routes = await requests.targets.for_run_start(agent)
    close_started = False

    async def close_primary_adapter() -> None:
        # Stop can race both setup failure and normal Run finalization.
        nonlocal close_started
        if not close_started:
            close_started = True
            await settle_before_cancelling(_close_adapter(target.adapter))

    try:
        run.add_cancel_callback(close_primary_adapter)
        session_address = SessionAddress(
            project_id=project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        if metadata is None:
            metadata_revision = dependencies.sessions.metadata_revision
            metadata = await dependencies.sessions.get_metadata_async(session_address)
        commands = dependencies.get_command_manager()
        if commands is not None:
            # A cancelled Run stops the shell commands still inside their call;
            # commands already in the background keep running and deliver.
            run.add_cancel_callback(lambda: commands.cancel_run(run.id))

            async def release_command_scope(_status: RunStatus) -> None:
                # Completion observers run after the executor, every Tool task, and
                # all cancellation callbacks have settled, so no shell command for
                # this Run can race the release of its cancellation marker.
                commands.release_run(run.id)

            run.add_completion_observer(release_command_scope)
        temporary_cwd: Path | None = None
        if temporary_source is not None:
            temporary_cwd = getattr(agent, "cwd", None)
            if not isinstance(temporary_cwd, Path):
                raise ChatError(
                    "This Session has an invalid configuration. "
                    "Ask the user to check it through its Extension."
                )
        check_ssh = partial(require_ssh_prompt_access, agent, permission_inputs.overrides.ceiling())
        project_inputs = _RunProjectInputs(dependencies)
        if working_project_id is None:
            project_cwd, prompt_project = None, None
        else:
            # The Working Project's anchor and repository are read off the Event Loop.
            project_cwd, prompt_project = await _CHAT_TRANSFORM_WORKERS.run(
                project_inputs.working_project,
                working_project_id,
                temporary_source is None,
                request.allow_ssh,
                check_ssh,
            )
        ssh_directory = prompt_project.ssh_directory if prompt_project is not None else None
        if "ssh_directory" in metadata:
            ssh_directory = SshDirectory.from_dict(metadata["ssh_directory"])
            check_ssh()
        if ssh_directory is not None and not request.allow_ssh:
            raise ChatError("This input cannot use an SSH working directory.")
        require_ssh_work(ssh_directory)
        if temporary_cwd is not None:
            if ssh_directory is not None:
                raise ChatError("Temporary execution requires a server working directory.")
            project_cwd = temporary_cwd
        prompt_state = await dependencies.sessions.prompt_state_for_directory(
            session_address,
            ssh_directory.to_dict() if ssh_directory else None,
            generation_id=session_snapshot.cursor.generation_id,
        )
        prompt_cache_affinity_id = prompt_state.affinity_id
        if isinstance(target.adapter, ChatTransportPreparer):
            target.adapter.start_chat_transport(
                target.model_id,
                address=session_address,
                affinity_id=target.adapter.request_cache_affinity(
                    prompt_cache_affinity_id, session_address, working_project_id=working_project_id
                ),
                fast_mode=metadata.get("fast_mode") is True,
            )
        has_identity = temporary_source is None or temporary_source.config.get("identity_agent")
        if has_identity:
            skill_project_id, identity_agent_id = resolve_skill_scope(
                project_id, prompt_project, agent
            )
        else:
            skill_project_id, identity_agent_id = working_project_id, None
        registry_work = _CHAT_TRANSFORM_WORKERS.run(
            project_inputs.skills, skill_project_id, identity_agent_id
        )
        memory_workspace: Path | None
        if prompt_project is not None:
            skill_registry, memory_workspace, folder_instructions = await asyncio.gather(
                registry_work,
                _CHAT_TRANSFORM_WORKERS.run(
                    dependencies.projects.memory_workspace, prompt_project.project_id
                ),
                _CHAT_TRANSFORM_WORKERS.run(prompt_project.folder_instructions_finder)
                if prompt_project.ssh_directory == ssh_directory
                else asyncio.sleep(0, result=None),
            )
        else:
            skill_registry = await registry_work
            memory_workspace = folder_instructions = None
        if project_id is not None and temporary_source is None:
            skill_registry = skill_registry.for_project_team()
        skill_registry = owned_skill_registry(skill_registry, owner_binding)
        subagent_session = isinstance(metadata.get(SUBAGENT_PARENT_META_KEY), dict)
        subagent_tool_withheld = subagent_session and await _CHAT_TRANSFORM_WORKERS.run(
            withholds_subagent_tool, dependencies, session_address
        )
        goal_session = goal_is_open(metadata.get(SESSION_GOAL_META_KEY))
        permissions = await live_run_permission_boundary(
            dependencies,
            run,
            partial(resolve_run_agent, dependencies, run, request),
            generation_id=session_snapshot.cursor.generation_id,
            address=session_address,
            project_root=prompt_project.local_cwd if prompt_project is not None else None,
            skill_registry=skill_registry,
            resolved=(permission_revision, permission_inputs, agent),
            ssh_work=ssh_directory is not None,
        )
        # The frame carries only the instruction files the Run may read.
        project_prompt_context = (
            await _CHAT_TRANSFORM_WORKERS.run(
                permitted_project_context,
                prompt_project,
                permissions.boundary,
                memory_workspace=memory_workspace,
            )
            if prompt_project is not None
            else None
        )
        agent_body = runtime_agent_body(agent)
        text_pins = await _resolve_text_pins(
            dependencies,
            session_address,
            prompt_state,
            (
                TextPin(PINNED_AGENT_BODY_SLOT, lambda: agent_body)
                if pins_agent_body(agent)
                else None,
                soul_pin(dependencies, agent) if has_identity else None,
                skill_catalog_pin(dependencies, agent, skill_registry, skill_project_id),
                memory_files_pin(dependencies, agent, project_prompt_context),
                working_project_pin(dependencies, agent, project_prompt_context),
            ),
        )
        agent_body = text_pins.get(PINNED_AGENT_BODY_SLOT, agent_body)
        skill_catalog = PinnedSkillCatalog(catalog_text=text_pins[PINNED_SKILL_CATALOG_SLOT])
        soul_context = text_pins.get(PINNED_SOUL_CONTEXT_SLOT)
        memory_files_context = text_pins.get(PINNED_MEMORY_FILES_SLOT)
        working_project_context = text_pins.get(PINNED_WORKING_PROJECT_CONTEXT_SLOT)
        session.activated_skill_contents(session_snapshot.active_messages)
        session_model = permission_inputs.overrides.model
        override = request.run_overrides
        alias = None
        if (
            override is not None
            and override.model is not None
            and override.model == target.public_model == agent.model
            and session_model
            and session_model != override.model
            and session_model.partition("::")[0] == override.model.partition("::")[0]
        ):
            alias = await _CHAT_TRANSFORM_WORKERS.run(
                _session_model_alias,
                session_snapshot.active_messages,
                prompt_state,
                session_model,
                target,
            )
        context = _RunExecutionContext(
            run=run,
            request=request,
            owner_binding=owner_binding,
            session=session,
            agent=agent,
            agent_body=agent_body,
            primary_target=target,
            close_primary_adapter=close_primary_adapter,
            session_model_alias=alias,
            fallback_routes=fallback_routes,
            project_id=project_id,
            project_cwd=project_cwd,
            ssh_directory=ssh_directory,
            project_prompt_context=project_prompt_context,
            working_project_context=working_project_context,
            soul_context=soul_context,
            memory_files_context=memory_files_context,
            skill_project_id=skill_project_id,
            skill_registry=skill_registry,
            skill_catalog=skill_catalog,
            prompt_cache_affinity_id=prompt_cache_affinity_id,
            initial_prompt_state=prompt_state,
            session_snapshot=session_snapshot,
            subagent_session=subagent_session,
            chat_origin=classify_chat_origin(
                run.run_kind,
                subagent=subagent_session or metadata.get(SUBAGENT_SESSION_META_KEY) is True,
                owned=run.execution_owner is not None,
            ),
            direct_user_input=(
                not request.internal
                and not request.parent_agent_input
                and not request.session_message
                and run.run_kind in (RunKind.USER, RunKind.CHANNEL)
                and (request.sender is None or request.sender.kind != "session")
            ),
            subagent_tool_withheld=subagent_tool_withheld,
            goal_session=goal_session,
            permissions=permissions.boundary,
            execution=working_directory_execution(metadata.get("execution"), ssh_directory),
            permission_sources=permissions,
            metadata=metadata,
            metadata_revision=metadata_revision,
            folder_instructions=folder_instructions,
            # The Session's newest measurement still anchors this Run's Context.
            context_usage=RequestContextUsage.resume(
                session_snapshot.active_messages, dependencies.usage_recorder
            ),
        )
        if project_id is None and temporary_source is None:
            loaded_project_id = (
                latest_project_tool_context_id(session_snapshot.active_messages)
                or session_snapshot.prefix.project_id
            )
            if loaded_project_id is not None:
                await requests._apply_project_skill_context(context, loaded_project_id)
        return context
    except BaseException:
        # Execution takes ownership only once the complete context is returned.
        await close_primary_adapter()
        raise
