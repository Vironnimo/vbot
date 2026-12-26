"""Runtime integration for owner-bound Extension operations and temporary Runs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from core.agents import AgentStore
from core.agents.temporary import TemporaryAgentRegistry
from core.agents.temporary_execution import (
    ExecutionResources,
    TemporaryExecutionGroups,
    release_temporary_group,
)
from core.automation.cron import CronService
from core.chat import ChatLoop
from core.computers.computers import ComputerRegistry, ExtensionComputers
from core.extensions import ExtensionRegistry
from core.extensions.databases import ExtensionDatabases
from core.extensions.notifications import (
    MAX_NOTIFICATION_BODY,
    MAX_NOTIFICATION_KEY,
    MAX_NOTIFICATION_TITLE,
    PAGE_BADGES_RESOURCE,
    notification_text,
    validate_page_route,
)
from core.extensions.operations import ExtensionHost
from core.extensions.services import ExtensionServiceCatalog
from core.model_tasks.decision_types import DecisionError
from core.model_tasks.decisions import DecisionService
from core.model_tasks.task_execution import TaskUsageContext
from core.models.models import ModelRegistry
from core.permissions import PermissionBoundary, PermissionCeiling
from core.projects import AgentResolver, ProjectStore, RuntimeAgent
from core.prompts import SystemPromptManager
from core.providers.providers import ProviderRegistry
from core.runs import (
    ChatRunManager,
    Run,
    RunAdmissionBlockedError,
    RunNotFoundError,
)
from core.runtime._extension_binding import validate_binding
from core.runtime._extension_catalog import extension_catalog, inspect_extension_prompt
from core.runtime._extension_identities import ExtensionIdentityAgents
from core.runtime._extension_receipts import ToolReceipts
from core.runtime._extension_triggers import ExtensionTriggerHandlers, ExtensionTriggers
from core.runtime._shell_review_context import current_input_authority, shell_review_context
from core.runtime.interfaces import (
    LoggerProtocol,
    ProviderCredentialResolverProtocol,
)
from core.sessions import (
    ChatSessionManager,
    SessionAddress,
)
from core.sessions.titles import SessionTitleService
from core.skills.skills import SkillRegistry
from core.statistics import StatisticsIndex, StatisticsService
from core.tools.command_manager import CommandManager
from core.tools.portal_registry import PortalRegistry
from core.tools.scratch_areas import ScratchAreas
from core.tools.terminal_manager import TerminalManager, TerminalOwner
from core.tools.tools import ToolContext, ToolRegistry
from core.usage import UsageRecorder
from core.utils.ids import is_safe_id
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.automation.automation import TriggerService
    from core.extensions._declarations import ExtensionRegistrationIdentity
    from core.secrets.agent_secrets import AgentSecrets
    from core.secrets.store import SecretStore


# Blocking: the Permission Boundary of an Agent's work outside a Run, from the
# Agent, its Working Project's directory, the Session's stored ceiling and the
# Session whose temporary files it may read (Runtime._session_boundary).
type SessionBoundaryBuilder = Callable[
    [RuntimeAgent, Path | None, PermissionCeiling | None, SessionAddress | None],
    PermissionBoundary,
]


class ExtensionHostFactory:
    """Own temporary execution groups and Extension catalog/inspection capabilities."""

    def __init__(
        self,
        *,
        host: ExtensionHost,
        computers: ComputerRegistry,
        ensure_started: Callable[[], None],
        agent_resolver: AgentResolver,
        chat_loop: ChatLoop,
        chat_run_manager: ChatRunManager,
        temporary_agents: TemporaryAgentRegistry,
        projects: ProjectStore,
        agents: AgentStore,
        sessions: ChatSessionManager,
        secrets: AgentSecrets,
        secret_store: SecretStore,
        statistics_index: StatisticsIndex,
        usage_recorder: UsageRecorder,
        tools: ToolRegistry,
        models: ModelRegistry,
        providers: ProviderRegistry,
        provider_credentials: ProviderCredentialResolverProtocol,
        system_prompts: SystemPromptManager,
        get_registry: Callable[[], ExtensionRegistry | None],
        get_skills: Callable[[], SkillRegistry],
        skills_for: Callable[[str | None, str | None], SkillRegistry],
        project_skill_names: Callable[[str | None], frozenset[str]],
        resources: Sequence[ExecutionResources],
        terminals: TerminalManager,
        commands: CommandManager,
        triggers: TriggerService,
        portals: PortalRegistry | None,
        scratch_areas: ScratchAreas,
        get_change_publisher: Callable[[], Callable[[str, str, Sequence[str], int], None] | None],
        get_notification_publisher: Callable[[], Callable[[dict[str, Any]], None] | None],
        get_title_service: Callable[[], SessionTitleService | None],
        session_boundary: SessionBoundaryBuilder,
        logger: LoggerProtocol | None,
        decisions: DecisionService | None = None,
        cron: CronService | None = None,
    ) -> None:
        self._host = host
        self._credential_writes = asyncio.Lock()
        self._computers = computers
        self._computer_hosts: dict[Any, ExtensionComputers] = {}
        self._ensure_started = ensure_started
        self.agent_resolver = agent_resolver
        self.chat_loop = chat_loop
        self.chat_run_manager = chat_run_manager
        self._temporary_agents = temporary_agents
        self.projects = projects
        self.agents = agents
        self.chat_sessions = sessions
        self._secrets = secrets
        self._secret_store = secret_store
        self._statistics_index = statistics_index
        self._usage_recorder = usage_recorder
        self.tools = tools
        self.models = models
        self.providers = providers
        self.provider_credentials = provider_credentials
        self.system_prompts = system_prompts
        self._get_registry = get_registry
        self._get_skills = get_skills
        self.skills_for = skills_for
        self.project_skill_names = project_skill_names
        self._resources = resources
        self._terminals = terminals
        self._commands = commands
        self._triggers = triggers
        self._receipts = ToolReceipts(self)
        self._portals = portals
        self._scratch_areas = scratch_areas
        self._get_change_publisher = get_change_publisher
        self._get_notification_publisher = get_notification_publisher
        self._get_title_service = get_title_service
        self._session_boundary = session_boundary
        self.logger = logger
        self._decisions = decisions
        self._cron = cron
        self._trigger_handlers = None if cron is None else ExtensionTriggerHandlers(cron)
        self._temporary_groups: dict[ExtensionRegistrationIdentity, TemporaryExecutionGroups] = {}
        self._statistics_service: StatisticsService | None = None
        self.databases = ExtensionDatabases(host.data_dir)
        self.services = ExtensionServiceCatalog()
        self._service_observers = [
            chat_run_manager.add_run_started_callback(self._observe_service_run),
            chat_run_manager.add_run_finished_callback(self._observe_service_run),
            chat_run_manager.add_queue_changed_callback(
                lambda address: self.services.publish("queue", self._service_address(address))
            ),
            sessions.add_title_changed_callback(
                lambda address: self.services.publish("sessions", self._service_address(address))
            ),
        ]

    @staticmethod
    def _service_address(address: SessionAddress) -> dict[str, Any]:
        return {
            "agent_id": address.agent_id,
            "project_id": address.project_id,
            "session_id": address.session_id,
        }

    def _observe_service_run(self, run: Run) -> None:
        self.services.publish(
            "runs",
            {
                "agent_id": run.agent_id,
                "project_id": run.project_id,
                "session_id": run.session_id,
                "run_id": run.id,
            },
        )

    def close_services(self) -> None:
        self._temporary_groups.clear()
        for computers in self._computer_hosts.values():
            computers._retire()
        self._computer_hosts.clear()
        for unsubscribe in self._service_observers:
            unsubscribe()
        self._service_observers.clear()
        self.services.close()

    @property
    def _extensions(self) -> ExtensionRegistry | None:
        return self._get_registry()

    def make_host(self) -> ExtensionHost:
        self._ensure_started()
        self.services.install_exports(self._extensions)
        return replace(
            self._host,
            for_owner=self._extension_owner_host,
            release_owner=self._release_owner,
        )

    async def _release_owner(self, identity: Any) -> None:
        self._temporary_groups.pop(identity, None)
        if computers := self._computer_hosts.pop(identity, None):
            computers._retire()
        await self.services.release_owner(identity)
        self._receipts.release(identity)
        if self._trigger_handlers is not None:
            self._trigger_handlers.release(identity)
        await self.databases.release(identity)

    def _extension_owner_host(self, identity: Any) -> ExtensionHost:
        if self._extensions is None:
            raise RuntimeError("temporary execution is unavailable")
        self._ensure_started()
        state_dir = self._host.data_dir / "extension-data" / identity.name
        state_dir.mkdir(parents=True, exist_ok=True)
        groups = self._temporary_groups.get(identity)
        if groups is None:
            groups = TemporaryExecutionGroups(
                self._temporary_agents,
                self.chat_loop,
                lambda candidate: (
                    self._extensions is not None
                    and self._extensions.is_registration_current(candidate)
                ),
                identity,
                run_manager=self.chat_run_manager,
                resources=self._resources,
                validate_binding=partial(validate_binding, self),
                input_policy=self._extensions.session_input_policy(identity, self.tools),
                usage=lambda group_id, query: self._extension_group_usage(
                    identity.name, group_id, query
                ),
                title=lambda group_id, source_text: self._extension_group_title(
                    identity.name, group_id, source_text
                ),
                close_session_work=self._close_session_work,
                scratch_areas=self._scratch_areas,
            )
            groups = self._temporary_groups.setdefault(identity, groups)
        computers = self._computer_hosts.get(identity)
        if computers is None:
            computers = ExtensionComputers(
                self._computers, partial(self._require_registration, identity)
            )
            self._computer_hosts[identity] = computers
        return replace(
            self._host,
            computers=computers,
            decide=lambda context, request: self._decide(identity, context, request),
            review_context=lambda context: self._review_context(identity, context),
            input_authority=lambda context: self._input_authority(identity, context),
            sample=self._guard_host_async_call(identity, self._host.sample),
            resolve_agent=self._guard_host_call(identity, self._host.resolve_agent),
            resolve_tool_agent=self._guard_host_call(identity, self._host.resolve_tool_agent),
            resolve_tool_agent_async=(
                self._guard_host_async_call(identity, self._host.resolve_tool_agent_async)
                if self._host.resolve_tool_agent_async is not None
                else None
            ),
            store_attachment=self._guard_host_call(identity, self._host.store_attachment),
            resolve_credential=self._guard_host_call(identity, self._host.resolve_credential),
            set_credential=self._guard_host_call(identity, self._host.set_credential),
            set_credential_async=partial(self._set_credential_async, identity),
            resolve_cwd=(
                self._guard_host_call(identity, self._host.resolve_cwd)
                if self._host.resolve_cwd is not None
                else None
            ),
            resolve_permissions=(
                self._guard_host_async_call(identity, self._host.resolve_permissions)
                if self._host.resolve_permissions is not None
                else None
            ),
            for_owner=self._guard_host_call(
                identity, lambda _identity: self._extension_owner_host(identity)
            ),
            temporary_agents=groups,
            identity_agents=ExtensionIdentityAgents(
                self.agents,
                identity,
                self._require_registration,
                require_chat_model=self.agent_resolver.require_chat_model_configured,
            ),
            state_dir=state_dir,
            services=self.services.for_owner(
                identity, partial(self._require_registration, identity)
            ),
            open_database=self.databases.opener(identity),
            protected_data=self.databases.protection(identity, self._secret_store),
            capture_tool_call=lambda context: self._receipts.capture(identity, context),
            defer_tool_call=lambda context: self._receipts.capture(
                identity, context, deferred=True
            ),
            restore_tool_call=lambda receipt: self._receipts.restore(identity, receipt),
            deliver_tool_outcome=lambda receipt, text: self._receipts.deliver(
                identity, receipt, text
            ),
            catalog=lambda: extension_catalog(self, identity),
            inspect_prompt=lambda config, project_id: inspect_extension_prompt(
                self, identity, config, project_id
            ),
            publish_change=lambda resource, ids, revision: self._publish_extension_change(
                identity, resource, ids, revision
            ),
            notify=partial(self._notify, identity),
            set_page_badge=lambda page_id, count: self._set_page_badge(identity, page_id, count),
            execution_usage=partial(self._execution_usage, identity),
            execution_usage_changes=partial(self._execution_usage_changes, identity),
            pending_approvals=lambda group_id, run_ids: self._pending_approvals(
                identity, group_id, run_ids
            ),
            load_result_payload=lambda context, payload_id: self._load_result_payload(
                identity, context, payload_id
            ),
            triggers=(
                None
                if self._cron is None or self._trigger_handlers is None
                else ExtensionTriggers(
                    self._cron,
                    self._trigger_handlers,
                    identity,
                    partial(self._require_registration, identity),
                )
            ),
        )

    async def _set_credential_async(
        self, identity: Any, key: str, value: str, *, expected: str | None = None
    ) -> bool:
        # Serialize writes to one store through live publication. A queued
        # caller can still cancel or lose its registration before admission.
        self._require_registration(identity)
        async with self._credential_writes:
            self._require_registration(identity)
            return await self._host.set_credential_async(key, value, expected=expected)

    def _guard_host_call[**P, T](self, identity: Any, handler: Callable[P, T]) -> Callable[P, T]:
        """Refuse new service calls from a cached host after its registration retires."""

        def call(*args: P.args, **kwargs: P.kwargs) -> T:
            self._require_registration(identity)
            return handler(*args, **kwargs)

        return call

    async def _decide(
        self, identity: Any, context: ToolContext | None, request: dict[str, Any]
    ) -> dict[str, Any]:
        """One native Decision request, attributed to its declaring Extension."""
        self._require_registration(identity)
        if self._decisions is None:
            raise DecisionError("The Decision Model is unavailable.", code="not_configured")
        if (
            set(request) - {"state", "questions", "context", "require_exact"}
            or "state" not in request
        ):
            raise DecisionError("Supply state, questions and optional context or require_exact.")
        if not isinstance(request.get("require_exact", False), bool):
            raise DecisionError("require_exact must be a boolean.")
        outcomes = await self._decisions.classify(
            [request["state"]],
            request.get("questions"),
            context=request.get("context"),
            secret_masker=lambda: (
                self.tools.secret_masker_for(context) if context else self.tools.secret_masker
            ),
            require_exact=request.get("require_exact", False),
            usage_context=TaskUsageContext(
                owner_name=identity.name,
                agent_id=context.agent_id if context else None,
                project_id=context.project_id if context else None,
                session_id=context.session_id if context else None,
                run_id=context.run_id if context else None,
                group_id=(
                    context.execution_owner.group_id
                    if context and context.execution_owner
                    else None
                ),
            ),
        )
        self._require_registration(identity)
        result = outcomes[0]
        if isinstance(result, DecisionError):
            raise result
        if request.get("require_exact"):
            # The Model evaluated a snapshot. Its answer cannot authorize a
            # command whose exact evidence is no longer visible to this Session.
            masker = self.tools.secret_masker_for(context) if context else self.tools.secret_masker
            if masker.mask_value(request, include_keys=True) != request:
                raise DecisionError(
                    "The exact request contains protected Secret data.", code="incomplete_authority"
                )
        return result

    async def _review_context(self, identity: Any, context: ToolContext) -> dict[str, Any]:
        self._require_registration(identity)
        result = await self.chat_sessions.run_async(
            shell_review_context,
            self.chat_sessions,
            context,
            self.tools.secret_masker_for(context),
            self._cron,
        )
        self._require_registration(identity)
        shown = self.tools.secret_masker_for(context).mask_value(result, include_keys=True)
        if any(shown[key] != result[key] for key in ("user_requests", "authorized_tasks")):
            shown["authority_truncated"] = True
        return shown

    async def _input_authority(
        self, identity: Any, context: ToolContext
    ) -> Literal["user", "authorized_task", "none"]:
        self._require_registration(identity)
        try:
            run = self.chat_run_manager.get(context.run_id)
        except RunNotFoundError:
            run = None
        authority = await current_input_authority(
            self.chat_sessions, context, run=run, cron=self._cron
        )
        self._require_registration(identity)
        return authority

    def _guard_host_async_call[**P, T](
        self, identity: Any, handler: Callable[P, Awaitable[T]]
    ) -> Callable[P, Awaitable[T]]:
        async def call(*args: P.args, **kwargs: P.kwargs) -> T:
            # Check when awaited, not when an Extension constructs the coroutine.
            self._require_registration(identity)
            return await handler(*args, **kwargs)

        return call

    async def _close_session_work(self, address: SessionAddress) -> None:
        await self._terminals.close_scope(
            TerminalOwner(address.project_id, address.agent_id, address.session_id)
        )
        await self._commands.close_scope(address)
        if self._portals is not None:
            self._portals.close_sessions([address])

    async def archive_uninstalled_owner_groups(self, installed: frozenset[str]) -> None:
        """Archive the live owner-managed Sessions of every owner not in *installed*.

        A group with active or queued work stays live until the next load. The
        triggers of an owner not in *installed* are deleted.
        """
        if self._trigger_handlers is not None:
            await self._trigger_handlers.remove_uninstalled(installed)
        for owner_name in await self.chat_sessions.temporary_owners_async():
            if owner_name in installed:
                continue
            groups = sessions = 0
            after = ""
            while True:
                group_ids = await self.chat_sessions.temporary_groups_async(
                    owner_name=owner_name, after=after, limit=100
                )
                for group_id in group_ids:
                    try:
                        archived = await release_temporary_group(
                            self.chat_sessions,
                            self.chat_run_manager,
                            owner_name,
                            group_id,
                            delete=False,
                            close_session_work=self._close_session_work,
                            scratch_areas=self._scratch_areas,
                            archive_reason="extension_removed",
                        )
                    except RunAdmissionBlockedError:
                        if self.logger is not None:
                            self.logger.warning(
                                "Owner-managed Sessions kept while they have work "
                                "(owner=%s group=%s)",
                                owner_name,
                                group_id,
                            )
                        continue
                    groups += 1
                    sessions += archived
                if len(group_ids) < 100:
                    break
                after = group_ids[-1]
            if self.logger is not None and sessions:
                self.logger.warning(
                    "Archived owner-managed Sessions of a removed Extension "
                    "(owner=%s groups=%d sessions=%d)",
                    owner_name,
                    groups,
                    sessions,
                )

    async def _load_result_payload(
        self, identity: Any, context: ToolContext, payload_id: str
    ) -> Any:
        """Load one owned payload whose Tool Result the calling Session can see."""
        if self._extensions is None or not self._extensions.is_registration_current(identity):
            raise ValueError("Extension registration is no longer current")
        # A call outside a Session (management, direct invocation) names no view.
        if not context.result_payloads_available or not is_safe_id(payload_id):
            return None
        address = SessionAddress(context.project_id, context.agent_id, context.session_id)
        return await self.chat_sessions.tool_result_payload_async(
            address, payload_id, owner_name=identity.name
        )

    def _validate_temporary_admission(self, address: Any, admission: Any) -> None:
        if admission.owner is None:
            return
        matching = [
            groups for groups in self._temporary_groups.values() if groups.owns(admission.owner)
        ]
        if len(matching) != 1:
            raise RunAdmissionBlockedError(
                "This Session is no longer available. Check its state through its Extension."
            )
        matching[0].validate(address, admission)

    async def _execution_usage(
        self, identity: Any, group_id: str, run_ids: list[str] | None = None
    ) -> dict[str, Any]:
        self._require_registration(identity)
        if self._usage_recorder is None:
            raise RuntimeError("Model usage accounting is unavailable")
        result = await self._usage_recorder.execution_totals(identity.name, group_id, run_ids)
        self._require_registration(identity)
        return result

    async def _execution_usage_changes(
        self,
        identity: Any,
        after: int = 0,
        *,
        ledger_id: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        self._require_registration(identity)
        if self._usage_recorder is None:
            raise RuntimeError("Model usage accounting is unavailable")
        result = await self._usage_recorder.execution_changes(
            identity.name,
            after,
            ledger_id=ledger_id,
            limit=limit,
        )
        self._require_registration(identity)
        return result

    async def _extension_group_usage(
        self,
        owner_name: str,
        group_id: str,
        query: dict[str, Any],
    ) -> dict[str, Any]:
        if self._statistics_service is None:
            self._ensure_started()
            self._statistics_service = StatisticsService(
                self.chat_sessions,
                cast(Any, self.agents),
                cast(Any, self.projects),
                pricing_lookup=self.models.pricing_for,
                index=self._statistics_index,
                usage_recorder=self._usage_recorder,
            )
        return await self._statistics_service.group_usage(
            owner_name=owner_name,
            group_id=group_id,
            query=query,
        )

    async def _extension_group_title(
        self, owner_name: str, group_id: str, source_text: str
    ) -> str | None:
        title_service = self._get_title_service()
        if title_service is None:
            raise RuntimeError("Extension group titles are unavailable")
        participants = await self.chat_sessions.list_owned_session_summaries_async(
            owner_name=owner_name, group_id=group_id
        )
        return await title_service.generate_group_title(
            owner_name=owner_name,
            group_id=group_id,
            source_text=source_text,
            participants=participants,
        )

    def _publish_extension_change(
        self,
        identity: Any,
        resource: str,
        ids: Sequence[str],
        revision: int,
    ) -> None:
        if (
            self._extensions is None
            or not self._extensions.is_registration_current(identity)
            or not isinstance(resource, str)
            or not resource
            or not isinstance(revision, int)
            or revision < 0
            or not all(isinstance(item, str) and item for item in ids)
        ):
            raise ValueError("extension change is unavailable")
        publisher = self._get_change_publisher()
        if publisher is not None:
            publisher(identity.name, resource, tuple(ids), revision)

    def _require_registration(self, identity: Any) -> None:
        if self._extensions is None or not self._extensions.is_registration_current(identity):
            raise ValueError("Extension registration is no longer current")

    async def _notify(
        self,
        identity: Any,
        title: str,
        body: str,
        *,
        page_id: str,
        route: str = "",
        key: str | None = None,
    ) -> None:
        self._require_registration(identity)
        assert self._extensions is not None
        if not isinstance(page_id, str) or self._extensions.current_page(identity, page_id) is None:
            raise ValueError("Extension page is unavailable")
        title = notification_text(title, name="title", maximum=MAX_NOTIFICATION_TITLE)
        body = notification_text(body, name="body", maximum=MAX_NOTIFICATION_BODY, multiline=True)
        validate_page_route(route)
        if key is not None:
            key = notification_text(key, name="key", maximum=MAX_NOTIFICATION_KEY)
        publisher = self._get_notification_publisher()
        if publisher is not None:
            publisher(
                {
                    "extension": identity.name,
                    "page_id": page_id,
                    "route": route,
                    "title": title,
                    "body": body,
                    "key": key,
                    "at": utc_now_timestamp(),
                }
            )

    def _set_page_badge(self, identity: Any, page_id: str, count: int) -> None:
        self._require_registration(identity)
        assert self._extensions is not None
        if not isinstance(page_id, str):
            raise ValueError("Extension page is unavailable")
        revision = self._extensions.set_page_badge(identity, page_id, count)
        if revision is not None:
            self._publish_extension_change(identity, PAGE_BADGES_RESOURCE, (page_id,), revision)

    async def _pending_approvals(
        self, identity: Any, group_id: str, run_ids: Sequence[str]
    ) -> dict[str, Any]:
        self._require_registration(identity)
        if (
            not isinstance(group_id, str)
            or not group_id
            or isinstance(run_ids, str)
            or len(run_ids) > 1000
            or not all(isinstance(run_id, str) and run_id for run_id in run_ids)
        ):
            raise ValueError("Supply a group id and at most 1000 Run ids")
        records = await self.chat_sessions.owned_runs_by_id_async(
            owner_name=identity.name, group_id=group_id, run_ids=run_ids
        )
        self._require_registration(identity)
        snapshot = self.chat_run_manager.approvals_snapshot()
        pending = {request["run_id"] for request in snapshot["requests"]}
        return {
            "revision": snapshot["revision"],
            "requests": [
                {
                    "run_id": record.run_id,
                    "project_id": record.address.project_id,
                    "agent_id": record.address.agent_id,
                    "session_id": record.address.session_id,
                }
                for record in records.values()
                if record.run_id in pending
            ],
        }

    def _validate_owned_completion(self, address: Any, owner: Any) -> None:
        """Raise unless the owner's work may still be admitted to this Session."""
        from core.runs import RunAdmission

        self._validate_temporary_admission(address, RunAdmission(owner=owner))

    async def _start_owned_completion(
        self,
        address: Any,
        owner: Any,
        content: str,
        notice_ids: tuple[str, ...],
        on_persisted: Any,
        *,
        expected_session_generation_id: str | None = None,
    ) -> Any:
        self._validate_owned_completion(address, owner)
        groups = next(groups for groups in self._temporary_groups.values() if groups.owns(owner))
        return await groups.continue_completion(
            address,
            owner,
            content,
            notice_ids,
            on_persisted,
            expected_session_generation_id=expected_session_generation_id,
        )
