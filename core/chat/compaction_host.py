"""Chat-owned request operations used by Compaction run coordination."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from core.agents import skill_subject_id
from core.chat._boundaries import _finish_visible_boundary
from core.chat._quick_chat import FrameSource
from core.chat._request_builder import (
    RequestBuilder,
)
from core.chat._request_epoch import ActiveWorkSnapshot, _finalize_compaction_checkpoint
from core.chat._request_images import PINNED_IMAGE_DELIVERY_SLOT, retain_delivery_pin
from core.chat._request_inputs import _CompactionPromptRefresh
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
    resolve_run_agent,
    withholds_subagent_tool,
)
from core.chat._scratch_context import SCRATCH_ANNOUNCED_META_KEY
from core.chat._soft_compaction import (
    SoftCompactionFacts,
    apply_edits,
    cache_retention_seconds,
    cache_state,
    changes_context,
    plan_edits,
)
from core.chat._tool_epoch import called_tool_names
from core.chat.messages import ChatMessage, JsonObject
from core.chat.usage import RequestContextUsage
from core.chat.wire_shaping import PINNED_IMAGE_RETIREMENT_SLOT, RequestImageBudget
from core.compaction.errors import CompactionError, CompactionPromptChangedError
from core.compaction.run_coordination import SummaryTarget
from core.computers.policy import working_directory_execution
from core.projects import resolve_prompt_project, resolve_skill_scope, runtime_agent_body
from core.prompts.pinned_context import (
    PINNED_DYNAMIC_BLOCKS_SLOT,
    PINNED_THINKING_EFFORT_SLOT,
    PINNED_TOOL_DEFINITIONS_SLOT,
    pinned_agent_body,
    pinned_memory_files,
    pinned_skill_catalog,
    pinned_soul_context,
    pinned_working_project_context,
    pins_agent_body,
    prompt_epoch_pins,
    stamp_prompt_files_read,
)
from core.prompts.prompts import project_memory_visible
from core.providers.adapter import close_inactive_adapter
from core.secrets.agent_secrets import EMPTY_MASKER
from core.sessions import ChatSession, PromptEpoch
from core.tools._command_types import CommandOwner
from core.tools.file_state import FileRead
from core.tools.terminal_manager import TerminalOwner
from core.utils.logging import get_logger
from core.utils.ssh_authority import require_ssh_work
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from core.chat._request_targets import _ChainRoute
    from core.chat._run_state import _RunExecutionContext
    from core.compaction.compaction import CompactionService, CompactionSettings
    from core.computers.ssh import SshDirectory
    from core.runs import Run
    from core.sessions import SessionReadCursor, TemporarySessionBinding


_PROMPT_REFRESH_ATTEMPTS = 3
_LOGGER = get_logger("chat.compaction")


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


class ChatCompactionHost:
    """Complete Chat-side host for Compaction request operations.

    Compaction coordinates policy, Model work, checkpoint persistence, and Run
    events. This host owns every operation that needs Chat request internals so
    the coordinator never needs to import or reconstruct those details.
    """

    def __init__(
        self,
        dependencies: ChatLoopDependencies,
        requests: RequestBuilder,
        compaction_service: CompactionService | None,
    ) -> None:
        self._requests = requests
        self._dependencies = dependencies
        self._compaction_service = compaction_service

    @property
    def compaction_service(self) -> Any:
        return self._compaction_service

    @property
    def sessions(self) -> Any:
        return self._dependencies.sessions

    @property
    def storage(self) -> Any:
        return self._dependencies.storage

    @property
    def models(self) -> Any:
        return self._dependencies.models

    async def run_transform(
        self,
        function: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        from core.chat._workers import (
            _CHAT_TRANSFORM_WORKERS,
        )

        return await _CHAT_TRANSFORM_WORKERS.run(function, *args, **kwargs)

    async def resolve_summary_adapter(
        self,
        target: _ModelTarget,
        settings: CompactionSettings,
        *,
        excluded_accounts: frozenset[str],
    ) -> SummaryTarget:
        """Bind quota reports to the credential in use when the Adapter was acquired."""
        active = SummaryTarget(
            target.adapter, target.model_id, f"{target.provider_id}/{target.model_id}"
        )
        model = settings.summary_model
        if not model:
            return active
        health = self._requests.targets.health
        adapter = target.adapter

        def acquire() -> _ChainRoute | None:
            # Retain ownership before a worker result can be lost to cancellation.
            nonlocal adapter
            adapter, route = self._requests.targets.resolve_summary_adapter(
                target, model, excluded_accounts=excluded_accounts
            )
            return route

        # A concurrent edit can land on either side of the worker's credential
        # read. Neither revision is safe to assume; reacquire once before sending.
        for _ in range(2):
            revisions = health.credential_revisions()
            try:
                route = await self.run_transform(acquire)
                if route is None:
                    return active
                if not health.credentials_current(route.connection_scope, revisions):
                    continue
                summary = SummaryTarget(
                    adapter,
                    route.model_id,
                    f"{route.provider_id}/{route.model_id}",
                    partial(
                        health.account_exhausted,
                        route.connection_scope,
                        credential_revisions=revisions,
                    ),
                    credentials_current=partial(
                        health.credentials_current, route.connection_scope, revisions
                    ),
                )
                adapter = target.adapter  # Ownership passed to the returned SummaryTarget.
                return summary
            finally:
                if adapter is not target.adapter:
                    await settle_before_cancelling(self.close_adapter(adapter))
                    adapter = target.adapter
        return active

    def resolve_context_window(self, agent: Any, target: Any) -> int | None:
        return self._requests.targets.resolve_context_window(agent, target)

    def context_accounting(self, messages: list[ChatMessage]) -> RequestContextUsage:
        """The Session's Context accounting, continuing its newest measurement."""
        return RequestContextUsage.resume(messages, self._dependencies.usage_recorder)

    async def materialize_manual_request(
        self,
        run: Run,
        agent: Any,
        session: ChatSession,
        messages: list[ChatMessage],
        settings: CompactionSettings,
        *,
        temporary_binding: TemporarySessionBinding | None,
    ) -> ManualCompactionRequest:
        """Build the exact manual Compaction request and acquire its adapters."""
        from core.chat._run_state import require_session_working_directory

        await require_session_working_directory(self._dependencies, session.address)
        target = await self._requests.targets.for_agent(agent)
        summary: SummaryTarget | None = None
        try:
            summary = await self.resolve_summary_adapter(
                target,
                settings,
                excluded_accounts=self._requests.targets.health.exhausted_accounts(),
            )

            def check_ssh() -> None:
                ceiling = self._dependencies.agent_resolver.session_overrides(
                    session.address
                ).ceiling()
                require_ssh_prompt_access(agent, ceiling)

            selection = await self._dependencies.sessions.working_project_async(session.address)
            if selection.ssh_directory:
                require_ssh_work(selection.ssh_directory)
                await self.run_transform(check_ssh)
            prompt_project = await self.run_transform(
                resolve_prompt_project,
                self._dependencies.projects,
                run.working_project_id,
                check_ssh=check_ssh,
            )
            ssh_directory = selection.ssh_directory or (
                prompt_project.ssh_directory if prompt_project else None
            )
            require_ssh_work(ssh_directory)
            project_cwd = prompt_project.local_cwd if prompt_project else None
            await self.run_transform(
                self._dependencies.sessions.bind_prompt_directory,
                session.address,
                ssh_directory.to_dict() if ssh_directory else None,
            )
            soul_context = await self.run_transform(
                pinned_soul_context,
                self._dependencies,
                run.agent_id,
                run.session_id,
                agent,
                run.project_id,
            )
            agent_body = await self.run_transform(
                pinned_agent_body,
                self._dependencies,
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
            skill_registry = await self.run_transform(
                self._dependencies.resolve_skills,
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
            skill_catalog = await self.run_transform(
                pinned_skill_catalog,
                self._dependencies,
                run.agent_id,
                run.session_id,
                agent,
                skill_registry,
                run.project_id,
                skill_project_id=skill_project_id,
            )
            subagent_session = await self.run_transform(
                is_subagent_session, self._dependencies.sessions, session.address
            )
            subagent_tool_withheld = subagent_session and await self.run_transform(
                withholds_subagent_tool, self._dependencies, session.address
            )
            # The next epoch's pin shows the boundary this Session's Runs have.
            resolver = self._dependencies.agent_resolver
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
                self._dependencies,
                run,
                resolve_permissions_agent,
                address=session.address,
                project_root=prompt_project.local_cwd if prompt_project is not None else None,
                skill_registry=skill_registry,
                ssh_work=ssh_directory is not None,
            )
            permissions = await refresh_permissions()
            prompt_context = (
                await self.run_transform(
                    permitted_project_context,
                    prompt_project,
                    permissions.boundary,
                    memory_workspace=await self.run_transform(
                        self._dependencies.projects.memory_workspace, prompt_project.project_id
                    ),
                )
                if prompt_project is not None
                else None
            )
            memory_files_context = await self.run_transform(
                pinned_memory_files,
                self._dependencies,
                run.agent_id,
                run.session_id,
                agent,
                run.project_id,
                prompt_context,
            )
            working_project_context = await self.run_transform(
                pinned_working_project_context,
                self._dependencies,
                run.agent_id,
                run.session_id,
                agent,
                prompt_project,
                prompt_context,
                run.project_id,
            )
            quick_chat = None
            if (
                ssh_directory is None
                and temporary_binding is None
                and "image" in target.input_modalities
            ):
                execution = await self.sessions.metadata_value_async(session.address, "execution")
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
                goal_session=await self.run_transform(
                    has_open_goal, self._dependencies.sessions, session.address
                ),
                permissions=permissions.boundary,
                temporary_binding=own_binding,
            )
            state = await self._requests.build_request_state(agent, session, inputs=inputs)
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
        except BaseException:
            await self._close_manual_adapters(target.adapter, summary.adapter if summary else None)
            raise

    async def close_manual_request(self, request: ManualCompactionRequest) -> None:
        await self._close_manual_adapters(request.active_target.adapter, request.summary.adapter)

    async def _close_manual_adapters(self, active: Any, summary: Any) -> None:
        adapters = (active, summary) if active is not summary else (active,)
        await settle_before_cancelling(
            asyncio.gather(
                *(self.close_adapter(adapter) for adapter in adapters if adapter is not None)
            )
        )

    async def close_adapter(self, adapter: Any) -> None:
        try:
            await close_inactive_adapter(adapter)
        except Exception as error:
            _LOGGER.warning(
                "Compaction adapter cleanup failed (error_type=%s)", type(error).__name__
            )

    async def _capture_active_work(self, session: ChatSession) -> ActiveWorkSnapshot:
        """Snapshot live Sub-Agents, background commands and open Terminals for *session*."""
        address = session.address
        masker = (
            self._dependencies.secrets.masker_for(address)
            if self._dependencies.secrets is not None
            else EMPTY_MASKER
        )

        def clean(value: str, *, limit: int = 160) -> str:
            text = " ".join(masker.mask(value).split())
            return text if len(text) <= limit else f"{text[: limit - 3]}..."

        subagents: list[JsonObject] = []
        if self._dependencies.list_subagents is not None:
            try:
                states = await self._dependencies.list_subagents(address)
                for state in states:
                    if state.status not in ("working", "queued"):
                        continue
                    entry: JsonObject = {
                        "id": state.id,
                        "title": clean(state.title, limit=120),
                        "agent_id": state.agent_id,
                        "status": state.status,
                    }
                    if state.parent_id:
                        entry["parent_id"] = state.parent_id
                    subagents.append(entry)
            except Exception:
                _LOGGER.warning(
                    "Active Sub-Agent snapshot unavailable at Compaction (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )

        background_commands: list[JsonObject] = []
        commands = self._dependencies.get_command_manager()
        if commands is not None:
            try:
                owner = CommandOwner(address.project_id, address.agent_id, address.session_id)
                for report in commands.commands((owner,)):
                    if report.finished:
                        continue
                    cmd_entry: JsonObject = {
                        "command_id": report.command_id,
                        "state": "running" if not report.ended else "processes_running",
                        "command": clean(report.command),
                        "pid": report.pid,
                    }
                    if report.description:
                        cmd_entry["description"] = clean(report.description, limit=120)
                    if report.ssh_host:
                        cmd_entry["ssh_host"] = report.ssh_host
                    background_commands.append(cmd_entry)
            except Exception:
                _LOGGER.warning(
                    "Background command snapshot unavailable at Compaction (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )

        open_terminals: list[JsonObject] = []
        terminals = (
            self._dependencies.get_terminal_manager()
            if self._dependencies.get_terminal_manager is not None
            else None
        )
        if terminals is not None:
            try:
                term_owner = TerminalOwner(address.project_id, address.agent_id, address.session_id)
                for info in terminals.list_terminals():
                    if info.state not in ("ready", "working"):
                        continue
                    if term_owner not in (info.attachment, info.owner, info.lifecycle_owner):
                        continue
                    term_entry: JsonObject = {
                        "terminal_id": info.terminal_id,
                        "state": info.state,
                        "program": clean(info.call_name or info.command, limit=80),
                        "cwd": str(info.cwd).replace("\\", "/"),
                    }
                    if info.title:
                        term_entry["title"] = clean(info.title, limit=120)
                    if info.computer_name and info.computer_id != "server":
                        term_entry["computer"] = info.computer_name
                    open_terminals.append(term_entry)
            except Exception:
                _LOGGER.warning(
                    "Open Terminal snapshot unavailable at Compaction (agent=%s session=%s)",
                    address.agent_id,
                    address.session_id,
                    exc_info=True,
                )

        return ActiveWorkSnapshot(
            subagents=tuple(subagents),
            background_commands=tuple(background_commands),
            open_terminals=tuple(open_terminals),
        )

    async def finalize_checkpoint(
        self,
        checkpoint: ChatMessage,
        session_messages: list[ChatMessage],
        session: ChatSession,
    ) -> ChatMessage:
        announced = await self.sessions.metadata_value_async(
            session.address, SCRATCH_ANNOUNCED_META_KEY
        )
        scratch_note_id = announced.get("note_id") if isinstance(announced, dict) else None
        goal_open = await self.run_transform(has_open_goal, self.sessions, session.address)
        plan = await self._dependencies.stored_plan(session.address)
        active_work = await self._capture_active_work(session)
        return cast(
            ChatMessage,
            await self.run_transform(
                _finalize_compaction_checkpoint,
                checkpoint,
                session_messages,
                scratch_note_id,
                session.run_id,
                goal_open,
                plan,
                self._dependencies.local_date_reminder,
                active_work,
            ),
        )

    async def prepare_manual_prompt_refresh(
        self,
        run: Run,
        agent: Any,
        request: ManualCompactionRequest,
    ) -> _CompactionPromptRefresh:
        return await self._prepare_prompt_refresh(
            run,
            agent,
            request.project_cwd,
            request.request_inputs.ssh_directory,
            request.activation_skill_project_id,
            getattr(request.request_inputs.skill_registry, "selection_ceiling", None),
            request.refresh_permissions,
        )

    async def prepare_automatic_prompt_refresh(
        self, context: _RunExecutionContext
    ) -> _CompactionPromptRefresh:
        refresh_permissions = partial(
            live_run_permission_boundary,
            self._dependencies,
            context.run,
            partial(resolve_run_agent, self._dependencies, context.run, context.request),
            address=context.session.address,
            project_root=context.permission_sources.project_root,
            sources=context.permission_sources.inputs.sources,
            skill_registry=context.skill_registry,
            ssh_work=context.ssh_directory is not None,
        )
        return await self._prepare_prompt_refresh(
            context.run,
            context.agent,
            context.project_cwd,
            context.ssh_directory,
            context.skill_project_id,
            getattr(context.skill_registry, "selection_ceiling", None),
            refresh_permissions,
        )

    async def _prepare_prompt_refresh(
        self,
        run: Run,
        agent: Any,
        project_cwd: Path | None,
        ssh_directory: SshDirectory | None,
        activation_skill_project_id: str | None,
        skill_ceiling: frozenset[str] | None,
        refresh_permissions: Callable[[], Awaitable[RunPermissions]],
    ) -> _CompactionPromptRefresh:
        for _ in range(_PROMPT_REFRESH_ATTEMPTS):
            permissions = await refresh_permissions()
            refresh = await self.run_transform(
                self._prepare_prompt_refresh_sync,
                agent_id=run.agent_id,
                session_id=run.session_id,
                agent=agent,
                project_id=run.project_id,
                working_project_id=run.working_project_id,
                project_cwd=project_cwd,
                ssh_directory=ssh_directory,
                activation_skill_project_id=activation_skill_project_id,
                permissions=permissions,
                skill_ceiling=skill_ceiling,
            )
            if await permissions.inputs.is_current(self._dependencies, permissions.address):
                return cast(_CompactionPromptRefresh, refresh)
        raise CompactionPromptChangedError("Permissions changed during Compaction. Please retry.")

    def _prepare_prompt_refresh_sync(
        self,
        *,
        agent_id: str,
        session_id: str,
        agent: Any,
        project_id: str | None,
        working_project_id: str | None,
        project_cwd: Path | None,
        ssh_directory: SshDirectory | None,
        activation_skill_project_id: str | None,
        permissions: RunPermissions,
        skill_ceiling: frozenset[str] | None = None,
    ) -> _CompactionPromptRefresh:
        from core.agents.temporary import TemporaryAgent

        is_temporary = isinstance(agent, TemporaryAgent)
        prompt_project = resolve_prompt_project(
            self._dependencies.projects,
            working_project_id,
            allow_ssh=ssh_directory or False,
            check_ssh=permissions.boundary.require_ssh_access,
        )
        project_prompt_context = (
            permitted_project_context(
                prompt_project,
                permissions.boundary,
                project_cwd,
                memory_workspace=self._dependencies.projects.memory_workspace(
                    prompt_project.project_id
                ),
            )
            if prompt_project is not None
            else None
        )
        prompt_skill_project_id, prompt_identity_agent_id = resolve_skill_scope(
            project_id,
            prompt_project,
            agent,
        )
        if is_temporary:
            prompt_skill_project_id, prompt_identity_agent_id = working_project_id, None
        prompt_skill_registry = self._dependencies.refresh_skills(
            prompt_skill_project_id,
            prompt_identity_agent_id,
        )
        activation_identity_agent_id = (
            skill_subject_id(agent) if project_id is None and not is_temporary else None
        )
        if (
            activation_skill_project_id == prompt_skill_project_id
            and activation_identity_agent_id == prompt_identity_agent_id
        ):
            activation_skill_registry = prompt_skill_registry
        else:
            activation_skill_registry = self._requests.resolve_activation_skills(
                activation_skill_project_id,
                activation_identity_agent_id,
                permissions.address,
            )

        if project_id is not None and not is_temporary:
            prompt_skill_registry = prompt_skill_registry.for_project_team()
            activation_skill_registry = activation_skill_registry.for_project_team()
        if skill_ceiling is not None:
            prompt_skill_registry = prompt_skill_registry.restricted_to(skill_ceiling)
            activation_skill_registry = activation_skill_registry.restricted_to(skill_ceiling)

        system_prompts = self._dependencies.get_system_prompts()
        skill_catalog = system_prompts.render_skill_catalog(agent, prompt_skill_registry)
        # Temporary configuration is the immutable, already-admitted Session binding.
        # It has no Identity/Team record to reload, including in delegated child Runs.
        refreshed_agent = (
            agent
            if is_temporary
            else self._dependencies.agent_resolver.resolve_agent(
                project_id, agent_id, session_id=session_id
            )
        )
        working_project_context: str | None = None
        soul_context: str | None = None
        memory_files_context: str | None = None
        read_paths: list[FileRead] = []
        if project_prompt_context is not None:
            working_project_context = system_prompts.render_working_project_context(
                refreshed_agent,
                project_prompt_context,
                on_read=read_paths.append,
            )
        if getattr(refreshed_agent, "workspace", None):
            identity_read_paths: list[FileRead] = []
            soul_context = system_prompts.render_soul(
                refreshed_agent,
                on_read=identity_read_paths.append,
            )
            read_paths.extend(identity_read_paths)
        # Match memory_files_pin at Run admission. Revoked Project Memory needs an
        # empty snapshot: None would re-read it with the Run's original Agent.
        if getattr(refreshed_agent, "workspace", None) or project_prompt_context is not None:
            memory_files_context = system_prompts.render_memory_files(
                refreshed_agent,
                project_context=project_prompt_context,
                on_read=read_paths.append,
            )

        # Select the prompt scope before capturing its layout, blocks and includes.
        # Adopt the new prompt inputs and Memory scopes together on commit.
        # Keep the Run's admitted Model, Workspace and Tool access.
        if (
            agent.name != refreshed_agent.name
            or agent.custom_system_prompt_enabled != refreshed_agent.custom_system_prompt_enabled
            or agent.memory_prompt_mode != refreshed_agent.memory_prompt_mode
            or agent.project_memory_enabled != refreshed_agent.project_memory_enabled
        ):
            agent = replace(
                agent,
                name=refreshed_agent.name,
                custom_system_prompt_enabled=refreshed_agent.custom_system_prompt_enabled,
                memory_prompt_mode=refreshed_agent.memory_prompt_mode,
                project_memory_enabled=refreshed_agent.project_memory_enabled,
            )
        available_skill_names = self._requests.available_skill_names(agent, prompt_skill_registry)
        return _CompactionPromptRefresh(
            run_agent=agent,
            permission_sources=permissions,
            agent_body=runtime_agent_body(refreshed_agent),
            project_prompt_context=project_prompt_context,
            working_project_context=working_project_context,
            soul_context=soul_context,
            memory_files_context=memory_files_context,
            skill_registry=activation_skill_registry,
            skill_catalog=skill_catalog,
            skill_project_id=prompt_skill_project_id,
            prompt_read_paths=tuple(read_paths),
            available_skill_names=tuple(available_skill_names),
            memory_project_id=(
                project_prompt_context.project_id
                if project_prompt_context is not None
                and project_memory_visible(refreshed_agent, project_prompt_context)
                else None
            ),
            pins_agent_body=pins_agent_body(refreshed_agent),
        )

    async def commit_checkpoint(
        self,
        run: Run,
        session: ChatSession,
        checkpoint: ChatMessage,
        *,
        since: SessionReadCursor,
        prompt_refresh: object | None,
        request_state: RequestState,
    ) -> bool:
        """Commit a manual *checkpoint* and its prompt epoch while *since* is current.

        *request_state* is the projected post-Compaction request; its Tool pin
        starts the new epoch. A Stop of *run* while the commit runs waits for
        its outcome, so a stored checkpoint is never reported as cancelled.
        """
        return await _finish_visible_boundary(
            self._commit_manual_checkpoint(
                session,
                checkpoint,
                since=since,
                prompt_refresh=prompt_refresh,
                request_state=request_state,
            ),
            run,
            True,
        )

    async def _commit_manual_checkpoint(
        self,
        session: ChatSession,
        checkpoint: ChatMessage,
        *,
        since: SessionReadCursor,
        prompt_refresh: object | None,
        request_state: RequestState,
    ) -> bool:
        refresh = cast(_CompactionPromptRefresh | None, prompt_refresh)
        async with self.sessions.write_lock(session.address):
            delivery = await self.sessions.run_async(
                self.sessions.prompt_pin, session.address, PINNED_IMAGE_DELIVERY_SLOT
            )
            committed = await session.commit_compaction_async(
                checkpoint, since=since, epoch=_prompt_epoch(refresh, request_state, delivery)
            )
        if committed is None:
            return False
        await self._stamp_prompt_files_read(session, refresh, request_state)
        return True

    async def commit_automatic_checkpoint(
        self,
        context: Any,
        checkpoint: ChatMessage,
        *,
        prompt_refresh: object | None,
        request_state: RequestState,
    ) -> bool:
        """Commit an automatic *checkpoint* against the Run snapshot and adopt its epoch.

        The Run snapshot advances past the checkpoint from the same transaction,
        and the Run continues with the refreshed prompt inputs and *request_state*,
        the projected request whose Tool pin starts the new epoch. The prompt-cache
        affinity id stays the Session's.
        """
        return await _finish_visible_boundary(
            self._commit_automatic_checkpoint(
                context,
                checkpoint,
                prompt_refresh=prompt_refresh,
                request_state=request_state,
            ),
            context.run,
            True,
        )

    async def _commit_automatic_checkpoint(
        self,
        context: Any,
        checkpoint: ChatMessage,
        *,
        prompt_refresh: object | None,
        request_state: RequestState,
    ) -> bool:
        refresh = cast(_CompactionPromptRefresh | None, prompt_refresh)
        session = context.session
        async with self.sessions.write_lock(session.address):
            delivery = await self.sessions.run_async(
                self.sessions.prompt_pin, session.address, PINNED_IMAGE_DELIVERY_SLOT
            )
            committed = await context.session_snapshot.commit_checkpoint(
                session, checkpoint, epoch=_prompt_epoch(refresh, request_state, delivery)
            )
        if not committed:
            return False
        context.image_budget = request_state.image_budget or RequestImageBudget()
        if refresh is not None:
            self.apply_prompt_refresh(context, refresh)
        await self._stamp_prompt_files_read(session, refresh, request_state)
        return True

    async def _stamp_prompt_files_read(
        self,
        session: ChatSession,
        refresh: _CompactionPromptRefresh | None,
        request_state: RequestState,
    ) -> None:
        paths = list(request_state.pending_prompt_reads)
        if refresh is not None:
            paths.extend(refresh.prompt_read_paths)
        if not paths:
            return
        try:
            await self.run_transform(
                stamp_prompt_files_read,
                self._dependencies.file_read_state,
                session.generation_id,
                paths,
            )
        except Exception:
            # The committed epoch is usable; an unstamped file requires an explicit read.
            _LOGGER.exception(
                "Compaction prompt files could not be stamped (session=%s)", session.id
            )

    async def project_post_compaction_request(
        self,
        *,
        agent: Any,
        session: ChatSession,
        session_messages: list[ChatMessage],
        checkpoint: ChatMessage,
        context_tokens_before: int,
        request_inputs: object,
        prompt_refresh: object | None,
        active_target: Any,
        accounting: RequestContextUsage,
        live_request_messages: list[JsonObject] | None = None,
    ) -> tuple[ChatMessage, RequestState]:
        projected_state = await self._project_fresh_epoch(
            agent,
            session,
            session_messages,
            checkpoint=checkpoint,
            inputs=cast(RequestBuildInputs, request_inputs),
            prompt_refresh=prompt_refresh,
            live_request_messages=live_request_messages,
        )
        # The new prompt epoch has no measurement yet: a whole corrected estimate.
        context_tokens_after = await self.run_transform(
            accounting.estimate,
            projected_state.messages,
            target=active_target,
            tools=projected_state.tools,
        )
        # The newest whole step, refreshed prompt and notes arriving during the
        # summary call can still fill the window despite a large history reclaim.
        # Check the actual send limits, not the trigger's estimation margin.
        window = await self.run_transform(self.resolve_context_window, agent, active_target)
        adapter, model_id = active_target.adapter, active_target.model_id
        input_limit = adapter.input_token_limit(model_id)
        if window is not None:
            effort = projected_state.effort
            reserve = adapter.minimum_output_tokens(
                model_id, effort.current if effort is not None else agent.thinking_effort
            )
            room = window - max(1, reserve)
            input_limit = room if input_limit is None else min(room, input_limit)
        if input_limit is not None and context_tokens_after > input_limit:
            raise CompactionError(
                f"The compacted request still needs {context_tokens_after} input tokens, "
                f"but the Model has room for {max(0, input_limit)}. No checkpoint was saved."
            )
        stamped_checkpoint = checkpoint.with_compaction_context_tokens(
            context_tokens_before=context_tokens_before,
            context_tokens_after=context_tokens_after,
            estimate_factor=accounting.factor(active_target),
        )
        return stamped_checkpoint, projected_state

    async def _project_fresh_epoch(
        self,
        agent: Any,
        session: ChatSession,
        session_messages: list[ChatMessage],
        *,
        checkpoint: ChatMessage | None = None,
        inputs: RequestBuildInputs,
        prompt_refresh: object | None,
        live_request_messages: list[JsonObject] | None,
        facts: SoftCompactionFacts | None = None,
    ) -> RequestState:
        """Build the first request of a new prompt epoch after *session_messages*.

        A Compaction's *checkpoint* follows them; a soft compaction has none and
        passes its *facts*, for which the soft compaction rules clean the request
        up. Their retirements join the epoch's fresh image budget, which the
        commit persists. A Compaction keeps every image its limits allow: the
        Agent may be in the middle of work on the newest ones.
        """
        refresh = cast(_CompactionPromptRefresh | None, prompt_refresh)
        inputs = inputs.merged_with_refresh(refresh)
        if refresh is not None:
            agent = refresh.run_agent
        delivery_pin = await self.sessions.run_async(
            self.sessions.prompt_pin, session.address, PINNED_IMAGE_DELIVERY_SLOT
        )
        image_budget = (inputs.image_budget or RequestImageBudget()).new_epoch(
            delivery_pin,
            model_reference=inputs.reasoning_scope_model,
            temporary_route=inputs.temporary_route,
        )
        # The new epoch lists every Tool offered now and shows every dynamic
        # block as it renders now; the commit persists both pins. On-demand
        # Tools the Agent called in the ending epoch stay in its Tool list;
        # those it only loaded are listed in the System Prompt again.
        called = await self.run_transform(called_tool_names, session_messages)
        projected_state = await self._requests.rebuild_live_request_state(
            agent,
            session,
            inputs=replace(
                inputs,
                fresh_prompt_epoch=True,
                keep_listed_tools=called,
                image_budget=image_budget,
            ).with_session_messages(
                [*session_messages, checkpoint] if checkpoint is not None else session_messages
            ),
            live_messages=live_request_messages,
        )
        if facts is None:
            return replace(projected_state, image_budget=image_budget)
        rule_facts = facts

        def clean_up(messages: list[JsonObject]) -> list[JsonObject] | None:
            edits = plan_edits(messages, image_budget, rule_facts)
            return image_budget.project(messages) if apply_edits(edits, image_budget) else None

        cleaned = await self.run_transform(clean_up, projected_state.messages)
        if cleaned is not None:
            projected_state = replace(projected_state, messages=cleaned)
        return replace(projected_state, image_budget=image_budget)

    async def soft_compact(
        self,
        context: _RunExecutionContext,
        target: Any,
        request_messages: list[JsonObject],
    ) -> RequestState | None:
        """Clean up the context before a Run's first request when the cache is cold.

        Returns the new prompt epoch's request state once committed, or ``None``
        when the cache is warm or no rule changes the context. Either way the
        Run learns whether this request can probe the cache retention.
        """
        recorder = self._dependencies.usage_recorder

        def retention() -> int:
            return cache_retention_seconds(
                target.adapter.prompt_cache_retention_seconds(target.model_id),
                recorder.prompt_cache_retention_seconds(target.provider_id)
                if recorder is not None
                else None,
            )

        state = cache_state(
            context.session_snapshot.active_messages,
            provider_id=target.provider_id,
            public_model=target.public_model,
            model_reference=target.model_reference,
            retention_seconds=retention,
            temporary_route=context.temporary_route(target),
        )
        context.cache_probe = state.probe
        current_state = context.request_state
        if state.facts is None or current_state is None:
            return None
        edits = await self.run_transform(
            plan_edits, request_messages, context.image_budget, state.facts
        )
        if not changes_context(edits, context.image_budget):
            return None
        refresh: object | None = None
        try:
            refresh = await self.prepare_automatic_prompt_refresh(context)
        except CompactionPromptChangedError:
            return None
        except Exception:
            _LOGGER.warning(
                "Prompt context refresh failed before soft compaction (run=%s session=%s)",
                context.run.id,
                context.session.id,
                exc_info=True,
            )
        session = context.session
        async with self.sessions.write_lock(session.address):
            await context.session_snapshot.refresh(session)
        effort = current_state.effort
        projected = await self._project_fresh_epoch(
            context.agent,
            session,
            list(context.session_snapshot.active_messages),
            inputs=replace(
                RequestBuildInputs.from_context(context, target),
                fresh_thinking_effort=effort.current if effort is not None else None,
            ),
            prompt_refresh=refresh,
            live_request_messages=current_state.messages,
            facts=state.facts,
        )
        typed_refresh = cast(_CompactionPromptRefresh | None, refresh)
        async with self.sessions.write_lock(session.address):
            delivery = await self.sessions.run_async(
                self.sessions.prompt_pin, session.address, PINNED_IMAGE_DELIVERY_SLOT
            )
            await session.start_prompt_epoch_async(
                _prompt_epoch(typed_refresh, projected, delivery)
            )
        context.cache_probe = None
        context.image_budget = projected.image_budget or RequestImageBudget()
        if typed_refresh is not None:
            self.apply_prompt_refresh(context, typed_refresh)
        await self._stamp_prompt_files_read(session, typed_refresh, projected)
        context.context_usage.reset()
        _LOGGER.info(
            "Soft compaction started a new prompt epoch (run=%s session=%s reason=%s "
            "pause_s=%s retired_images=%d)",
            context.run.id,
            session.id,
            state.facts.reason,
            round(state.facts.pause_seconds) if state.facts.pause_seconds is not None else None,
            sum(len(edit.keys) for edit in edits),
        )
        return projected

    async def project_automatic_compaction_request(
        self,
        *,
        context: Any,
        target: Any,
        session_messages: list[ChatMessage],
        checkpoint: ChatMessage,
        context_tokens_before: int,
        prompt_refresh: object | None,
        live_request_messages: list[JsonObject] | None,
    ) -> tuple[ChatMessage, RequestState]:
        # The new epoch pins the effort the Run's requests use now, which a
        # change during the Run may have moved away from the Run's Agent.
        effort = context.request_state.effort if context.request_state is not None else None
        return await self.project_post_compaction_request(
            agent=context.agent,
            session=context.session,
            session_messages=session_messages,
            checkpoint=checkpoint,
            context_tokens_before=context_tokens_before,
            request_inputs=replace(
                RequestBuildInputs.from_context(context, target),
                fresh_thinking_effort=effort.current if effort is not None else None,
            ),
            prompt_refresh=prompt_refresh,
            active_target=target,
            accounting=context.context_usage,
            live_request_messages=live_request_messages,
        )

    async def rebuild_after_stale_compaction(
        self,
        context: Any,
        target: Any,
        live_request_messages: list[JsonObject],
    ) -> RequestState:
        await context.session_snapshot.refresh(context.session)
        return await self._requests.rebuild_live_request_state(
            context.agent,
            context.session,
            inputs=RequestBuildInputs.from_context(context, target).with_session_messages(
                context.session_snapshot.active_messages
            ),
            live_messages=live_request_messages,
        )

    @staticmethod
    def apply_prompt_refresh(context: Any, refresh: object) -> None:
        typed_refresh = cast(_CompactionPromptRefresh, refresh)
        context.agent = typed_refresh.run_agent
        context.permissions = typed_refresh.permission_sources.boundary
        context.permission_sources = typed_refresh.permission_sources
        context.agent_body = typed_refresh.agent_body
        context.project_prompt_context = typed_refresh.project_prompt_context
        context.working_project_context = typed_refresh.working_project_context
        context.soul_context = typed_refresh.soul_context
        context.memory_files_context = typed_refresh.memory_files_context
        context.skill_registry = typed_refresh.skill_registry
        context.skill_catalog = typed_refresh.skill_catalog


def _prompt_epoch(
    refresh: _CompactionPromptRefresh | None,
    request_state: RequestState,
    delivery_pin: JsonObject | None,
) -> PromptEpoch:
    """The prompt epoch a committed checkpoint starts: fresh pins and seen Skills.

    The Tool pin, the dynamic block pin and the thinking effort pin of the
    projected request always start the new epoch, even when the rest of the
    prompt refresh failed: the checkpoint drops the notes that announced their
    changes, so the old pins would lose them.
    """
    tool_epoch = request_state.tool_epoch
    prompt_blocks = request_state.prompt_blocks
    request_pins = {
        PINNED_TOOL_DEFINITIONS_SLOT: (
            tool_epoch.pin.to_payload() if tool_epoch is not None else None
        ),
        PINNED_DYNAMIC_BLOCKS_SLOT: (
            prompt_blocks.to_payload() if prompt_blocks is not None else None
        ),
        PINNED_THINKING_EFFORT_SLOT: (
            request_state.effort.pin.to_payload() if request_state.effort is not None else None
        ),
        # The new epoch starts without old retirements, then applies its own limit.
        PINNED_IMAGE_RETIREMENT_SLOT: (
            request_state.image_budget.take_unsaved_pin()
            if request_state.image_budget is not None
            else None
        ),
        PINNED_IMAGE_DELIVERY_SLOT: retain_delivery_pin(delivery_pin, request_state.messages),
    }
    if refresh is None:
        return PromptEpoch(pins=request_pins)
    return PromptEpoch(
        pins={
            **request_pins,
            **prompt_epoch_pins(
                skill_catalog=refresh.skill_catalog,
                skill_project_id=refresh.skill_project_id,
                working_project_context=refresh.working_project_context,
                working_project_id=(
                    refresh.project_prompt_context.project_id
                    if refresh.project_prompt_context is not None
                    else None
                ),
                soul_context=refresh.soul_context,
                memory_files_context=refresh.memory_files_context,
                memory_prompt_mode=refresh.run_agent.memory_prompt_mode,
                memory_project_id=refresh.memory_project_id,
                agent_body=refresh.agent_body if refresh.pins_agent_body else None,
            ),
        },
        seen_skills=refresh.available_skill_names,
    )
