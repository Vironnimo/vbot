"""Identity, Project and temporary Agent resolution with fresh source reads."""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol

from core.agents import SKILL_AGENT_CREATED_AT_KEY
from core.database import SnapshotBarrier
from core.permissions import (
    PERMISSION_RULE_PARTS,
    PermissionCeiling,
    PermissionRules,
    PermissionRulesError,
    normalize_permission_rules,
    permission_profile_catalog,
    permission_rules_to_dict,
    resolve_permission_profile,
)
from core.projects._model_configuration import (
    ConnectionRestrictedModel,
    CredentialProbe,
    ModelConfigurationChecker,
    ModelConfigurationError,
    ModelProbe,
    ProviderProbe,
)
from core.projects._project_context import resolve_prompt_project as resolve_prompt_project
from core.projects._project_context import resolve_skill_scope as resolve_skill_scope
from core.projects._project_context import runtime_agent_body as runtime_agent_body
from core.projects._resolution_context import (
    _LOCAL_REPOSITORY_WORKERS,
    _RESOLUTION_WORKERS,
    _SSH_REPOSITORY_WORKERS,
    _require_one_override_source,
    _session_address,
    _skill_binding_key,
)
from core.projects._resolution_values import (
    _build_config_agent,
    _config_sampling_source,
    _config_thinking_effort_source,
    _config_tool_access_source,
    _effective_allowed_agents,
    _identity_optional_source,
    _identity_string_list_source,
    _identity_string_source,
    _overridden_model,
    _override_permission_rules,
    _project_agent_tool_access,
    _project_agent_tools,
    _resolve_sampling,
    _resolve_thinking_effort,
    effective_project_allowed_skills,
    inherited_permission_rules,
    permission_rules_source,
    resolve_permission_rules,
)
from core.projects._runtime_agent import (
    AGENT_OVERRIDE_FIELDS,
    AGENT_OVERRIDES_META_KEY,
    AgentOverrides,
    AgentResolutionError,
    ConfigAgent,
    GlobalAgentDefaultsProvider,
    ProjectSkillNamesProvider,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
    RuntimeAgent,
    WorkingProjectMissingError,
)
from core.projects._session_resolution import (
    DEFAULT_PROJECT_MISSING_MESSAGE,
    SESSION_PROFILE_MISSING_MESSAGE,
    SKILL_SUBJECT_MISSING_MESSAGE,
    TEAM_WORKING_PROJECT_MESSAGE,
    SessionResolution,
)
from core.projects._ssh_repository import (
    require_source_access,
    ssh_source_resolution,
    with_source_access,
)
from core.projects._team_resolution import TeamResolution, _profile_skill_allowed
from core.projects._temporary_resolution import TemporaryResolution
from core.projects.projects import ProjectError, ProjectNotFoundError
from core.projects.sources import (
    AgentAdapter,
    AgentProfile,
    ScanResult,
    definition_locations,
)
from core.sessions import AGENT_DEFAULT_PROJECT
from core.settings import AgentDefaults
from core.settings.agent_defaults import SHIPPED_AGENT_TOOLS
from core.tools.availability import ToolAccess
from core.tools.tool_loading import complete_tool_loading, inherit_tool_loading
from core.utils.ssh_authority import ssh_work_allowed

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from core.agents.agents import Agent, AgentStore
    from core.agents.temporary import OwnedIdentityAgent, TemporaryAgent, TemporaryAgentConfig
    from core.computers.ssh import SshDirectory
    from core.models.models import ModelRegistry
    from core.projects.projects import Project
    from core.projects.store import ProjectStore
    from core.providers.providers import ProviderRegistry
    from core.runtime.interfaces import ProviderCredentialResolverProtocol
    from core.sessions import SessionAddress, SessionWorkingProject, WorkingProjectChoice


__all__ = [
    "AGENT_OVERRIDE_FIELDS",
    "AgentOverrides",
    "AgentResolutionError",
    "AgentResolver",
    "ConfigAgent",
    "ConnectionRestrictedModel",
    "CredentialProbe",
    "DEFAULT_PROJECT_MISSING_MESSAGE",
    "GlobalAgentDefaultsProvider",
    "ModelConfigurationChecker",
    "ModelConfigurationError",
    "ModelProbe",
    "ProjectSkillNamesProvider",
    "ProviderProbe",
    "ResolutionAgentNotFoundError",
    "ResolutionProjectNotFoundError",
    "RuntimeAgent",
    "SKILL_SUBJECT_MISSING_MESSAGE",
    "SessionMetadataStore",
    "TEAM_WORKING_PROJECT_MESSAGE",
    "WorkingProjectMissingError",
    "build_agent_resolver",
    "effective_project_allowed_skills",
    "resolve_prompt_project",
    "resolve_skill_scope",
    "runtime_agent_body",
]


class SessionMetadataStore(Protocol):
    """The Session metadata operations the resolver needs for Agent overrides and bindings."""

    def working_project(self, address: SessionAddress) -> SessionWorkingProject: ...

    async def working_project_async(self, address: SessionAddress) -> SessionWorkingProject: ...

    def metadata_value(self, address: SessionAddress, key: str) -> Any: ...

    async def metadata_value_async(self, address: SessionAddress, key: str) -> Any: ...

    def mutate_metadata(
        self,
        address: SessionAddress,
        mutation: Callable[[Any], None],
        *,
        expected_generation_id: str | None = None,
    ) -> Any: ...

    def ensure_metadata(
        self,
        address: SessionAddress,
        mutation: Callable[[Any], None],
        *,
        create_missing: bool = False,
    ) -> tuple[Any, Any]: ...

    def inherited_access_agents(self) -> list[tuple[str | None, str]]: ...

    def capture_missing_access(
        self, project_id: str | None, agent_id: str, bind: Callable[[dict[str, Any]], None]
    ) -> None: ...

    def capture_missing_start_settings(
        self, project_id: str | None, agent_id: str, bind: Callable[[dict[str, Any]], None]
    ) -> None: ...

    def get(self, address: SessionAddress) -> Any: ...

    async def run_async(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any: ...


def _no_project_skills(_project_id: str) -> frozenset[str]:
    """Default project-skill probe: a project with no own skills (bundled-only)."""
    return frozenset()


def _identity_resolution_error(error: Exception) -> AgentResolutionError:
    """Wrap an Identity Agent store failure, keeping a missing Agent precise."""
    from core.agents.agents import AgentNotFoundError

    if isinstance(error, AgentNotFoundError):
        return ResolutionAgentNotFoundError(str(error))
    return AgentResolutionError(str(error))


class AgentResolver:
    """Resolve ``(project_id | None, agent_id)`` into a uniform runtime agent.

    The single run-time entry point for agent resolution. Holds a per-project
    Team-scan cache (the slow "who is on the Team" answer) while reading each
    individual agent's config fresh from its repo file (the fast-changing "what
    is its config" answer) on every resolve.
    """

    def __init__(
        self,
        agents: AgentStore,
        projects: ProjectStore,
        model_checker: ModelConfigurationChecker,
        global_agent_defaults: GlobalAgentDefaultsProvider,
        *,
        permission_profiles: Callable[[], Mapping[str, Any]] = dict,
        source_adapters: dict[str, AgentAdapter] | None = None,
        project_skill_names: ProjectSkillNamesProvider | None = None,
        profile_skill_content: Callable[[str, str, list[str]], str | None] | None = None,
        skill_pool_names: Callable[[str | None], frozenset[str]] | None = None,
        tool_names: Callable[[], tuple[str, ...]] | None = None,
        temporary_agents: Any | None = None,
        sessions: SessionMetadataStore | None = None,
        snapshot_barrier: SnapshotBarrier | None = None,
    ) -> None:
        self._agents = agents
        self._projects = projects
        self._snapshot_barrier = snapshot_barrier or SnapshotBarrier()
        self._model_checker = model_checker
        self._global_agent_defaults = global_agent_defaults
        self._permission_profiles = permission_profiles
        # Captured once; ``scan_project`` falls back to its own default registry
        # when this is ``None``, so tests can inject a custom registry.
        self._source_adapters = source_adapters
        # Project-skill probe for config-agent skill resolution; defaults to "no
        # project skills" so a resolver built without it degrades to bundled-only
        # rather than failing (the runtime always wires the real probe).
        self._project_skill_names = project_skill_names or _no_project_skills
        self._profile_skill_content = profile_skill_content or (
            lambda project_id, name, allowed: None
        )
        self._skill_pool_names = skill_pool_names or (
            lambda project_id: (
                self._project_skill_names(project_id) if project_id is not None else frozenset()
            )
        )
        self._tool_names = tool_names or (lambda: ())
        self._temporary_agents = temporary_agents
        # Without Sessions (tests of the chains alone) no Session has overrides.
        self._sessions = sessions
        # Team-scan cache keyed by project id. A run reads from here; an explicit
        # re-scan / project-open repopulates it via ``rescan_project``.
        self._team_cache: dict[str, tuple[Hashable, ScanResult]] = {}
        self._session_resolution = SessionResolution(self)
        self._team_resolution = TeamResolution(self)
        self._temporary_resolution = TemporaryResolution(self)

    def resolve_agent(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        new_session_overrides: AgentOverrides | None = None,
        run_overrides: AgentOverrides | None = None,
        require_model: bool = True,
        include_temporary: bool = False,
        project_snapshot: Project | None = None,
    ) -> RuntimeAgent:
        """Resolve one agent to a runnable :class:`RuntimeAgent`.

        ``project_id is None`` returns the store identity agent unchanged. A set
        ``project_id`` returns a :class:`ConfigAgent` synthesized from the
        project's Team scan plus the resolved model. With ``session_id`` the
        result is the Agent as that Session runs it: the Session's Agent overrides
        replace the resolved values in an immutable runtime view, never in either
        source configuration; a Session that does not exist yet has none. A Session
        of the Librarian bound to an Agent (``SKILL_AGENT_ID_KEY``) also runs it on
        that Agent's Skills (:meth:`_bind_skill_subject`). Raises
        :class:`ResolutionProjectNotFoundError` / :class:`ResolutionAgentNotFoundError`
        (both :class:`AgentResolutionError`) for an unknown project/agent, a plain
        :class:`AgentResolutionError` for a config agent whose model chain fell
        through or a Librarian Session whose Agent is gone, and
        :class:`ModelConfigurationError` for a Session Model that cannot run.

        ``new_session_overrides`` resolves the Agent as a Session that does not
        exist yet runs it with these overrides (the first Run of a new Session);
        it excludes ``session_id``.

        A reader can pin Team resolution to its already checked ``project_snapshot``
        when it also needs that same Anchor for a filesystem operation.

        ``run_overrides`` replaces settings in this resolved view only, after
        Session settings. It never writes Session or Agent defaults.

        ``require_model=False`` preserves Session Model overrides without
        checking their availability. A Config Agent's default chain still skips
        unavailable Models and returns an empty Model when exhausted. Run
        admission keeps the default availability checks. Session inspection uses
        ``include_temporary=True`` to resolve a temporary Agent's immutable
        binding for the addressed Session, including a Session it delegated to itself.
        """
        if project_snapshot is not None:
            if project_snapshot.project_id != project_id:
                raise ValueError("The Project snapshot belongs to another Agent address.")
            require_source_access(project_snapshot.ssh_directory)
        _require_one_override_source(session_id, new_session_overrides)
        address = None if session_id is None else _session_address(project_id, agent_id, session_id)
        if address is not None and self._temporary_agents is not None:
            bound = self._temporary_agents.session_agent(
                address, include_temporary=include_temporary
            )
            if bound is not None:
                return self._temporary_resolution.apply_to_session(
                    bound, address, address, require_model=require_model
                )
        overrides = (
            self.session_overrides(address)
            if address is not None
            else new_session_overrides or AgentOverrides()
        )
        overrides = _with_run_settings(overrides, run_overrides)
        if project_id is None:
            agent: RuntimeAgent = self._resolve_identity_agent(agent_id)
        else:
            agent = self._resolve_config_agent(
                project_snapshot
                if project_snapshot is not None
                else self._load_project(project_id),
                agent_id,
                model_override=overrides.model,
                require_model=require_model,
            )
        agent = self._session_resolution._apply_overrides(
            agent,
            overrides,
            require_model=require_model,
            stored_model=address is not None and not (run_overrides and run_overrides.model),
        )
        if address is None:
            return agent
        key = _skill_binding_key(agent) if project_id is None else None
        if key is not None:
            agent = self._session_resolution._bind_skill_subject(
                agent,
                self._session_resolution._session_value(address, key),
                self._session_resolution._session_value(address, SKILL_AGENT_CREATED_AT_KEY),
            )
        return agent

    def resolve_temporary_agent(
        self,
        address: Any,
        *,
        generation_id: str,
        session: SessionAddress | None = None,
    ) -> RuntimeAgent:
        """Resolve only an exact canonical temporary Session generation (`TemporaryResolution`)."""
        return self._temporary_resolution.resolve(
            address, generation_id=generation_id, session=session
        )

    async def resolve_agent_async(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        new_session_overrides: AgentOverrides | None = None,
        session_overrides: AgentOverrides | None = None,
        run_overrides: AgentOverrides | None = None,
        require_model: bool = True,
        include_temporary: bool = False,
        allow_ssh: bool | SshDirectory = True,
    ) -> RuntimeAgent:
        """Event-Loop-safe :meth:`resolve_agent`.

        A Project Agent reads its anchor on the configuration pool and its
        repository on the worker of its local checkout or SSH host. An Identity
        Agent read verifies, and may repair, its current-Session pointer, so it
        runs as one unit on the Session database's pool
        (:meth:`AgentStore.get_async`). The Session's overrides are read on the
        Session database's pool; their Model is checked on the
        ``agent-resolution`` pool. A Run can supply the Session overrides it
        already read to use the same snapshot for the Agent and its permission checks.
        """
        _require_one_override_source(session_id, new_session_overrides)
        address = None if session_id is None else _session_address(project_id, agent_id, session_id)
        if address is None:
            if session_overrides is not None:
                raise ValueError("session_overrides requires a Session id")
            overrides = new_session_overrides or AgentOverrides()
        elif session_overrides is not None:
            overrides = session_overrides
        else:
            overrides = await self.session_overrides_async(address)
        if address is not None and self._temporary_agents is not None:
            bound = await self._temporary_agents.session_agent_async(
                address, include_temporary=include_temporary
            )
            if bound is not None:
                return await self._temporary_resolution.apply_to_session_async(
                    bound, address, overrides, require_model=require_model
                )
        overrides = _with_run_settings(overrides, run_overrides)
        if project_id is not None:
            agent: RuntimeAgent = await self._resolve_config_agent_async(
                project_id,
                agent_id,
                allow_ssh=allow_ssh,
                model_override=overrides.model,
                require_model=require_model,
            )
        else:
            from core.agents.agents import AgentError

            try:
                agent = await self._agents.get_async(agent_id)
            except AgentError as error:
                raise _identity_resolution_error(error) from error
            agent = await _RESOLUTION_WORKERS.run(self._identity_with_permissions, agent)
        if not overrides.is_empty:
            agent = await _RESOLUTION_WORKERS.run(
                self._session_resolution._apply_overrides,
                agent,
                overrides,
                require_model=require_model,
                stored_model=address is not None and not (run_overrides and run_overrides.model),
            )
        key = _skill_binding_key(agent) if project_id is None else None
        if address is not None and key is not None:
            subject_id = await self._session_resolution._session_value_async(address, key)
            if subject_id is not None:
                subject_created_at = await self._session_resolution._session_value_async(
                    address, SKILL_AGENT_CREATED_AT_KEY
                )
                agent = await _RESOLUTION_WORKERS.run(
                    self._session_resolution._bind_skill_subject,
                    agent,
                    subject_id,
                    subject_created_at,
                )
        return agent

    async def resolve_delegated_agent_async(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        caller_model: str,
        allow_ssh: bool | SshDirectory = True,
    ) -> RuntimeAgent:
        """Resolve `inherit` before requiring a default Model, for delegation only."""
        if project_id is None:
            return await self.resolve_agent_async(None, agent_id)
        return await self._resolve_config_agent_async(
            project_id, agent_id, inherit_model=caller_model, allow_ssh=allow_ssh
        )

    async def _resolve_config_agent_async(
        self,
        project_id: str,
        agent_id: str,
        *,
        allow_ssh: bool | SshDirectory,
        inherit_model: str | None = None,
        model_override: str | None = None,
        require_model: bool = True,
    ) -> ConfigAgent:
        authority = allow_ssh if ssh_work_allowed() else False
        project = await _RESOLUTION_WORKERS.run(
            with_source_access, authority, self._load_project, project_id
        )
        workers = (
            _SSH_REPOSITORY_WORKERS.for_owner(project.ssh_directory.host)
            if project.ssh_directory is not None
            else _LOCAL_REPOSITORY_WORKERS.for_owner(project.cwd)
        )
        return await workers.run(
            with_source_access,
            authority,
            self._resolve_config_agent,
            project,
            agent_id,
            inherit_model,
            model_override=model_override,
            require_model=require_model,
        )

    async def resolve_temporary_agent_async(
        self,
        address: Any,
        *,
        generation_id: str,
        session: SessionAddress | None = None,
        session_overrides: AgentOverrides | None = None,
    ) -> RuntimeAgent:
        """Event-Loop-safe :meth:`resolve_temporary_agent`."""
        return await self._temporary_resolution.resolve_async(
            address,
            generation_id=generation_id,
            session=session,
            session_overrides=session_overrides,
        )

    def resolve_working_project(
        self,
        project_id: str | None,
        agent: RuntimeAgent,
        *,
        session_id: str | None = None,
        requested: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
    ) -> str | None:
        """Return the Project a Run of *agent* works in, or ``None`` for its Workspace.

        A Project Agent (``project_id`` set) works in its address Project. With
        ``session_id``, a Session of an Identity Agent works in the Project it was
        created with; once that Project no longer exists the Session is refused
        with :class:`WorkingProjectMissingError`, never moved to the Workspace.
        Without a Session, or for one that does not exist yet, the result is
        where a new Session with *requested* works
        (:meth:`new_session_working_project`).
        """
        return self._session_resolution.resolve_working_project(
            project_id, agent, session_id=session_id, requested=requested
        )

    async def resolve_working_project_async(
        self,
        project_id: str | None,
        agent: RuntimeAgent,
        *,
        session_id: str | None = None,
        requested: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
    ) -> str | None:
        """Event-Loop-safe :meth:`resolve_working_project`.

        The Session read runs on the Session database's pool; the Project check
        reads Project files on the ``agent-resolution`` pool.
        """
        return await self._session_resolution.resolve_working_project_async(
            project_id, agent, session_id=session_id, requested=requested
        )

    def new_session_working_project(
        self,
        project_id: str | None,
        agent: RuntimeAgent,
        requested: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
    ) -> str | None:
        """Return the Project a new Session of *agent* works in, ``None`` for its Workspace.

        A Session of a Project Agent works in its address Project and takes no
        other choice. For an Identity Agent, *requested* names a Project, which
        must exist (:class:`ResolutionProjectNotFoundError`), ``None`` names the
        Workspace, and :data:`~core.sessions.AGENT_DEFAULT_PROJECT` the Agent's
        default Project (its ``root_project_id``).
        """
        return self._session_resolution.new_session_working_project(project_id, agent, requested)

    async def session_working_project_async(self, address: SessionAddress) -> str | None:
        """Return the Project the Session at *address* works in, ``None`` for the Workspace.

        A Project Session works in its address Project; a Session of an Identity
        Agent in the Project it was created with (a missing Session has none).
        Raises :class:`WorkingProjectMissingError` once that Project no longer
        exists. The Session read runs on the Session database's pool, the Project
        check on the ``agent-resolution`` pool.
        """
        return await self._session_resolution.session_working_project_async(address)

    def session_overrides(self, address: SessionAddress) -> AgentOverrides:
        """Return the Agent overrides *address* stores (none for a missing Session)."""
        return self._session_resolution.session_overrides(address)

    def session_ssh_directory(self, address: SessionAddress) -> SshDirectory | None:
        """The existing Session's operator-bound SSH target; a missing binding fails closed."""
        if self._sessions is None:
            raise AgentResolutionError("The Session store is unavailable.")
        binding = self._sessions.working_project(address)
        if binding.project_id is None:
            return binding.ssh_directory
        if binding.archived:
            raise WorkingProjectMissingError(binding.project_id)
        return self._projects.get(binding.project_id).ssh_directory

    def run_target_ssh_directory(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
    ) -> SshDirectory | None:
        """Check the Session or new Run's concrete directory without loading its repository."""
        if session_id is not None:
            directory = self.session_ssh_directory(
                _session_address(project_id, agent_id, session_id)
            )
        else:
            if project_id is None:
                project_id = (
                    self._agents.get_raw(agent_id).root_project_id
                    if working_project_id is AGENT_DEFAULT_PROJECT
                    else working_project_id
                )
            directory = self._projects.get(project_id).ssh_directory if project_id else None
        if directory is not None:
            require_source_access(directory)
        return directory

    async def session_overrides_async(
        self, address: SessionAddress, *, metadata: dict[str, Any] | None = None
    ) -> AgentOverrides:
        """Event-Loop-safe :meth:`session_overrides`."""
        if metadata is not None:
            return AgentOverrides.from_stored(metadata.get(AGENT_OVERRIDES_META_KEY))
        return await self._session_resolution.session_overrides_async(address)

    def capture_session_settings(
        self, address: SessionAddress, agent: RuntimeAgent
    ) -> AgentOverrides:
        """Fill uncaptured Session start settings, preserving concurrent explicit choices."""
        return self._session_resolution.capture_session_settings(address, agent)

    def join_session_ceiling(
        self, address: SessionAddress, ceiling: PermissionCeiling | None
    ) -> None:
        """Narrow the Session's stored permission ceiling by *ceiling*. Blocking."""
        self._session_resolution.join_session_ceiling(address, ceiling)

    def clear_session_ceiling(self, address: SessionAddress) -> bool:
        """Remove the Session's stored permission ceiling; whether it had one. Blocking."""
        return self._session_resolution.clear_session_ceiling(address)

    def set_session_permission_rules(
        self,
        address: SessionAddress,
        rules: Mapping[str, Any] | None = None,
        *,
        profile: str | None = None,
        expected_ceiling: str | None = None,
    ) -> tuple[AgentOverrides, bool]:
        """Set or clear the user's rules or profile for one Session; whether a ceiling was removed.

        Blocking; see ``SessionResolution.set_session_permission_rules``.
        """
        return self._session_resolution.set_session_permission_rules(
            address, rules, profile=profile, expected_ceiling=expected_ceiling
        )

    def set_session_refuse_approvals(
        self, address: SessionAddress, refuse: bool | None
    ) -> AgentOverrides:
        """Choose whether one Session refuses missing access without asking. Blocking.

        See ``SessionResolution.set_session_refuse_approvals``.
        """
        return self._session_resolution.set_session_refuse_approvals(address, refuse)

    def change_session_permission_grants(
        self,
        address: SessionAddress,
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
        read_folder: str | None = None,
        remove_folder: str | None = None,
        computer_id: str = "server",
    ) -> AgentOverrides:
        """Add and remove Session Grants of one Session. Blocking.

        See ``SessionResolution.change_session_permission_grants``.
        """
        return self._session_resolution.change_session_permission_grants(
            address,
            add=add,
            remove=remove,
            read_folder=read_folder,
            remove_folder=remove_folder,
            computer_id=computer_id,
        )

    def preserve_shared_access(self) -> None:
        """Bind legacy Sessions before the shared Agent permission defaults change."""
        if self._sessions is None:
            return
        for project_id, agent_id in self._sessions.inherited_access_agents():
            try:
                agent = self.resolve_agent(project_id, agent_id, require_model=False)
            except ResolutionAgentNotFoundError, ResolutionProjectNotFoundError:
                continue
            if getattr(agent, "permission_profile", None) is None:
                self._session_resolution.bind_agent_access(project_id, agent_id, agent)

    def preserve_agent_access(
        self, project_id: str | None, agent_id: str, previous_profile: str | None
    ) -> None:
        """Bind older Sessions to their current access before an Agent permission edit."""
        self._session_resolution.preserve_agent_access(project_id, agent_id, previous_profile)

    def preserve_agent_sessions(self, project_id: str | None, agent_id: str) -> None:
        """Keep existing Sessions' choices before changing their Agent's start values.

        Older Sessions can still inherit either value. Materialize those values
        under the caller's configuration mutation guard before the default moves.
        This does not validate availability: replacing a broken Model must work.
        """
        return self._session_resolution.preserve_agent_sessions(project_id, agent_id)

    async def capture_session_settings_async(
        self, address: SessionAddress, agent: RuntimeAgent
    ) -> AgentOverrides:
        return await self._session_resolution.capture_session_settings_async(address, agent)

    def remember_session_settings(
        self, address: SessionAddress, changes: Mapping[str, Any], *, reset_model: bool = False
    ) -> AgentOverrides:
        """Remember choices for this and new Sessions. Only /model reset clears the default."""
        return self._session_resolution.remember_session_settings(
            address, changes, reset_model=reset_model
        )

    def update_session_overrides(
        self, address: SessionAddress, changes: Mapping[str, Any]
    ) -> AgentOverrides:
        """Replace or clear some of one Session's Agent overrides; return the result.

        *changes* maps override fields to their new value; ``None`` clears one.
        Fields it leaves out keep their stored value, and stored fields a newer
        vBot added survive. Every value is validated first, a Model also for
        usability, so an invalid change writes nothing.
        """
        return self._session_resolution.update_session_overrides(address, changes)

    async def update_session_overrides_async(
        self,
        address: SessionAddress,
        changes: Mapping[str, Any],
        *,
        expected_model: str | None = None,
        expected_generation_id: str | None = None,
    ) -> AgentOverrides:
        """Event-Loop-safe :meth:`update_session_overrides` on the Session database's pool."""
        return await self._session_resolution.update_session_overrides_async(
            address,
            changes,
            expected_model=expected_model,
            expected_generation_id=expected_generation_id,
        )

    def prepare_temporary_config(
        self, config: TemporaryAgentConfig, project_id: str | None
    ) -> TemporaryAgentConfig:
        """Resolve a repository Profile within the owner's selection, for a snapshot."""
        if project_id is not None and self._projects.get(project_id).ssh_directory is not None:
            raise AgentResolutionError("Temporary execution requires a server working directory.")
        return self._temporary_resolution.prepare_config(config, project_id)

    def preview_temporary_agent(
        self, config: TemporaryAgentConfig, project_id: str | None = None
    ) -> TemporaryAgent | OwnedIdentityAgent:
        """Resolve editor configuration like a started one, without creating a Session."""
        return self._temporary_resolution.preview(config, project_id)

    def _resolve_identity_agent(self, agent_id: str) -> Agent:
        """Resolve one persisted Identity Agent."""
        from core.agents.agents import AgentError

        try:
            agent = self._agents.get(agent_id)
        except AgentError as error:
            raise _identity_resolution_error(error) from error
        return self._identity_with_permissions(agent)

    def permission_profile_names(self) -> list[str]:
        return list(permission_profile_catalog(self._permission_profiles()))

    def default_permission_rules(
        self, member: AgentProfile | None = None
    ) -> PermissionRules | None:
        """Resolve the effective inherited rules, refusing an unreadable shared default."""
        return resolve_permission_rules(
            (),
            AgentDefaults.from_dict(self._global_agent_defaults()),
            repository=member.permission_rules if member is not None else None,
        )

    def permission_rules_for_profile(self, name: str) -> PermissionRules:
        """Resolve a selected profile now. A missing reference always prevents execution."""
        try:
            return resolve_permission_profile(name, self._permission_profiles())
        except PermissionRulesError as error:
            raise AgentResolutionError(str(error)) from error

    def session_profile_rules(self, overrides: AgentOverrides) -> AgentOverrides:
        """*overrides* with the current rules of the Session's selected profile.

        Raises :class:`AgentResolutionError` when that profile no longer exists,
        so the Session stops instead of falling back to wider rules.
        """
        if overrides.permission_profile is None:
            return overrides
        try:
            return overrides.with_profile_rules(
                lambda name: resolve_permission_profile(name, self._permission_profiles())
            )
        except PermissionRulesError as error:
            raise AgentResolutionError(
                SESSION_PROFILE_MISSING_MESSAGE.format(profile=overrides.permission_profile)
            ) from error

    def _session_permission_rules_source(
        self, agent_source: dict[str, Any], overrides: AgentOverrides
    ) -> dict[str, Any]:
        """The provenance with the Session's choice; an unavailable profile is reported."""
        try:
            resolved = self.session_profile_rules(overrides)
        except AgentResolutionError as error:
            return {**agent_source, "source": "session", "error": str(error)}
        return _session_permission_rules_source(agent_source, resolved)

    def _identity_with_permissions(self, agent: Agent) -> Agent:
        if agent.permission_profile is not None:
            selected = self.permission_rules_for_profile(agent.permission_profile)
            # Keep the explicit Full Access parts as well: a temporary participant
            # uses this Identity Agent beneath its owner's rules and above the defaults.
            return replace(agent, permission_rules=selected)
        if agent.builtin is None:
            # The store baked a valid default; an invalid one refuses the Agent
            # unless its own rules set every part.
            resolve_permission_rules(
                (agent.permission_rules,), AgentDefaults.from_dict(self._global_agent_defaults())
            )
        return agent

    def _team_permission_rules(self, project: Project, agent_id: str) -> PermissionRules | None:
        profile = project.overrides.get(agent_id, {}).get("permission_profile")
        if profile is not None:
            return self.permission_rules_for_profile(profile)
        return _override_permission_rules(project, agent_id)

    @ssh_source_resolution()
    def _resolve_config_agent(
        self,
        project: Project,
        agent_id: str,
        inherit_model: str | None = None,
        *,
        model_override: str | None = None,
        require_model: bool = True,
    ) -> ConfigAgent:
        project_id = project.project_id
        team = self._team_resolution._project_team(project)
        if agent_id not in {member.agent_id for member in team}:
            raise ResolutionAgentNotFoundError(
                f"agent '{agent_id}' is not on project '{project_id}' team"
            )

        # Single-agent config freshness: re-read the agent's source file now so a
        # repo edit between the open-time scan and this run takes effect. The
        # cached Team only told us the agent still belongs; the live config comes
        # from disk.
        scanned = self._team_resolution._read_agent_fresh(project, agent_id)
        # Read the global tier once and feed it to all three chains, so one resolve
        # never reads the settings file three times (model + temp + thinking).
        global_defaults = AgentDefaults.from_dict(self._global_agent_defaults())
        inherits_model = scanned.model == "inherit" and not self._usable_model_preference(
            _overridden_model(project, agent_id)
        )
        if model_override is not None:
            if require_model:
                self.require_model_configured(model_override)
            resolved_model = model_override
        elif not require_model:
            resolved_model = str(
                self._config_model_source(project, scanned, global_defaults)["value"] or ""
            )
        elif inherits_model and inherit_model:
            self.require_model_configured(inherit_model)
            resolved_model = inherit_model
        else:
            resolved_model = self._resolve_model_or_raise(scanned, project, global_defaults)
        resolved_temperature = _resolve_sampling("temperature", scanned, project, global_defaults)
        resolved_top_p = _resolve_sampling("top_p", scanned, project, global_defaults)
        resolved_thinking_effort = _resolve_thinking_effort(scanned, project, global_defaults)
        tool_access = _project_agent_tool_access(project, scanned, self.default_tool_access())
        allowed_skills = effective_project_allowed_skills(
            project, self._project_skill_names(project_id)
        )
        allowed_skills = [name for name in allowed_skills if _profile_skill_allowed(scanned, name)]
        allowed_agents = _effective_allowed_agents(scanned, team)
        tools = _project_agent_tools(tool_access, allowed_agents)
        scanned = self._team_resolution._preload_profile(project_id, scanned, allowed_skills)
        result = _build_config_agent(
            scanned,
            resolved_model,
            resolved_temperature,
            resolved_thinking_effort,
            tool_access,
            allowed_skills,
            tools,
            project.overrides.get(agent_id, {}).get("compaction_policy"),
            project_id=project_id,
            resolved_top_p=resolved_top_p,
            tool_loading=inherit_tool_loading(
                project.overrides.get(agent_id, {}).get("tool_loading"),
                global_defaults.tool_loading,
            ),
            permission_rules=resolve_permission_rules(
                (self._team_permission_rules(project, agent_id),),
                global_defaults,
                repository=scanned.permission_rules,
            ),
            # A restricted member must not loosen its rules through a definition
            # that would replace its own.
            definition_locations=definition_locations(
                project.repository_root(), project.sources, scanned.source
            ),
        )
        return replace(
            result,
            permission_profile=project.overrides.get(agent_id, {}).get("permission_profile"),
            project_memory_enabled=project.overrides.get(agent_id, {}).get(
                "project_memory_enabled", True
            ),
            model_inherit=inherits_model,
        )

    def effective_config(
        self, project_id: str | None, agent_id: str, *, session_id: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Report, per run field, the effective value and the tier that supplied it.

        The provenance-aware companion to :meth:`resolve_agent`, sharing the *same*
        chain logic so the two can never drift. Each field maps to
        ``{"value": ..., "source": ...}``:

        - **Config agents** (``project_id`` set): fields ``model``, ``temperature``,
          ``top_p``, ``thinking_effort``, ``tool_access``. Sources: ``"override"``
          (the vBot override layer), ``"agent"`` (the repo-declared scanned value),
          ``"project_default"``,
          ``"global_default"``, or ``None`` when every tier fell through. Unlike
          :meth:`resolve_agent`, a model chain that falls all the way through does
          **not** raise here — it returns ``{"value": None, "source": None}`` (an
          unknown project/agent still raises :class:`AgentResolutionError`). Each
          tier is gated by the same ``is_configured`` model check, so an unconfigured
          override/agent/default model falls through exactly as at run time.
        - **Identity agents** (``project_id is None``): fields ``model``,
          ``fallback_models``, ``temperature``, ``top_p``, ``thinking_effort``. Sources:
          ``"agent"`` (the own persisted value) or ``"global_default"``, or ``None``
          when neither has a value. No ``is_configured`` gating — this mirrors
          ``core.agents._config.apply_defaults`` exactly: a default applies when the persisted
          ``model`` is ``""`` / ``fallback_models`` is ``[]`` or
          ``temperature``/``top_p``/``thinking_effort`` is ``None``.

        ``thinking_effort`` also carries ``inherited``: the level that applies without
        the edited layer (the Identity Agent's own value, a config agent's override).

        With ``session_id``, each field that Session overrides reports its value
        with source ``"session"``.
        """
        builtin = False
        if project_id is None:
            from core.agents.agents import AgentError

            try:
                raw = self._agents.get_raw(agent_id)
            except AgentError as error:
                raise _identity_resolution_error(error) from error
            effective = self.effective_config_for_identity(raw)
            builtin = raw.builtin is not None
        else:
            effective = self._config_effective_config(project_id, agent_id)
        if session_id is not None:
            overrides = self.session_overrides(_session_address(project_id, agent_id, session_id))
            for name, value in overrides.agent_changes().items():
                if name in effective:
                    effective[name] = {"value": value, "source": "session"}
            if overrides.changes_permission_rules and not builtin:
                effective["permission_rules"] = self._session_permission_rules_source(
                    effective["permission_rules"], overrides
                )
        return effective

    def agent_defaults(self) -> AgentDefaults:
        """Read the shared defaults for one resolution or roster projection."""
        return AgentDefaults.from_dict(self._global_agent_defaults())

    def inherited_tool_loading(self, *, defaults: AgentDefaults | None = None) -> dict[str, Any]:
        """Return the On-demand Tools setting an Agent runs with where it sets no part itself.

        Both parts complete: the global default ``defaults.agent.tool_loading``, switched
        off and with the built-in always-loaded Tools where it sets nothing. Identity and
        Project Agents inherit the same value; editors show it as the default.
        """
        return complete_tool_loading((defaults or self.agent_defaults()).tool_loading)

    def inherited_permission_rules(
        self, member: AgentProfile | None = None, *, defaults: AgentDefaults | None = None
    ) -> dict[str, Any] | None:
        """Return the Permission Rules an Agent inherits for each part it does not set itself.

        An Identity Agent inherits ``defaults.agent.permission_rules``; a Team
        *member*'s vBot override inherits that default restricted by the
        repository's rules. ``None`` when nothing is inherited (full access) or
        the stored default is invalid; editors show the value as the default.
        """
        return inherited_permission_rules(
            defaults or self.agent_defaults(),
            repository=member.permission_rules if member is not None else None,
        )

    def default_tool_access(self) -> ToolAccess:
        """Return the Tools of a Team member whose repository definition names none.

        vBot's fixed working set (``SHIPPED_AGENT_TOOLS``): changing
        ``defaults.agent.tool_access`` only seeds newly created Agents and does
        not alter existing Repository Agents live; per-member Project overrides
        customize individual Team members.
        """
        return ToolAccess(mode="selected", allowed=SHIPPED_AGENT_TOOLS)

    def effective_tools_for_member(
        self, project: Project, member: AgentProfile, team: list[AgentProfile]
    ) -> dict[str, Any]:
        """Project repository-owned Tool settings against the Team in the same scan."""
        tool_access = _project_agent_tool_access(project, member, self.default_tool_access())
        allowed_agents = _effective_allowed_agents(member, team)
        return _project_agent_tools(tool_access, allowed_agents)

    def effective_config_for_member(
        self, project: Project, scanned: AgentProfile
    ) -> dict[str, dict[str, Any]]:
        """Compute a config agent's effective config from an already-scanned member.

        The cheap seam behind the team listing: it runs the *same* per-tier chain
        logic as :meth:`effective_config` but takes a scanned profile the caller
        already has, so building a team response never re-scans the repo once per
        member. The chain logic itself still lives here (one place), not in the RPC
        layer.
        """
        global_defaults = AgentDefaults.from_dict(self._global_agent_defaults())
        return self._config_effective_from_scanned(project, scanned, global_defaults)

    def effective_config_for_identity(
        self, raw: Agent, *, defaults: AgentDefaults | None = None
    ) -> dict[str, dict[str, Any]]:
        """Compute an Identity Agent's effective config from its persisted values.

        The cheap seam behind the Agent listing, like :meth:`effective_config_for_member`:
        *raw* is what ``AgentStore.get_raw`` returns, which the caller already
        holds, so a roster read never rereads each ``agent.json``.
        """
        defaults = defaults or self.agent_defaults()
        return {
            "model": _identity_string_source(raw.model, defaults.model),
            "fallback_models": _identity_string_list_source(
                raw.fallback_models, defaults.fallback_models
            ),
            "temperature": _identity_optional_source(raw.temperature, defaults.temperature),
            "top_p": _identity_optional_source(raw.top_p, defaults.top_p),
            # ``inherited``: the level the Agent has without its own value.
            "thinking_effort": {
                **_identity_optional_source(raw.thinking_effort, defaults.thinking_effort),
                "inherited": defaults.thinking_effort,
            },
            # Built-in Agents keep full access whatever is stored or inherited.
            "permission_rules": (
                {"value": None, "source": None, "parts": {}}
                if raw.builtin is not None
                else self._permission_source(
                    "agent", raw.permission_profile, raw.permission_rules, defaults
                )
            ),
        }

    def _permission_source(
        self,
        source: str,
        profile: str | None,
        inline: PermissionRules | None,
        defaults: AgentDefaults,
        *,
        repository: PermissionRules | None = None,
    ) -> dict[str, Any]:
        if profile is not None:
            try:
                inline = self.permission_rules_for_profile(profile)
            except AgentResolutionError as error:
                return {"value": None, "source": source, "parts": {}, "error": str(error)}
            # Every part is set, so even an unreadable shared default is irrelevant.
            return permission_rules_source(((source, inline),), AgentDefaults())
        return permission_rules_source(((source, inline),), defaults, repository=repository)

    def _config_effective_config(self, project_id: str, agent_id: str) -> dict[str, dict[str, Any]]:
        project = self._load_project(project_id)
        team = self._team_resolution._project_team(project)
        if agent_id not in {member.agent_id for member in team}:
            raise ResolutionAgentNotFoundError(
                f"agent '{agent_id}' is not on project '{project_id}' team"
            )
        scanned = self._team_resolution._read_agent_fresh(project, agent_id)
        global_defaults = AgentDefaults.from_dict(self._global_agent_defaults())
        return self._config_effective_from_scanned(project, scanned, global_defaults)

    def _config_effective_from_scanned(
        self, project: Project, scanned: AgentProfile, global_defaults: AgentDefaults
    ) -> dict[str, dict[str, Any]]:
        return {
            "model": self._config_model_source(project, scanned, global_defaults),
            "temperature": _config_sampling_source(
                "temperature", project, scanned, global_defaults
            ),
            "top_p": _config_sampling_source("top_p", project, scanned, global_defaults),
            "thinking_effort": _config_thinking_effort_source(project, scanned, global_defaults),
            "tool_access": _config_tool_access_source(project, scanned, self.default_tool_access()),
            "project_memory_enabled": {
                "value": project.overrides.get(scanned.agent_id, {}).get(
                    "project_memory_enabled", True
                ),
                "source": (
                    "override"
                    if "project_memory_enabled" in project.overrides.get(scanned.agent_id, {})
                    else "project_default"
                ),
            },
            "permission_rules": self._permission_source(
                "override",
                project.overrides.get(scanned.agent_id, {}).get("permission_profile"),
                _override_permission_rules(project, scanned.agent_id),
                global_defaults,
                repository=scanned.permission_rules,
            ),
        }

    def _config_model_source(
        self, project: Project, scanned: AgentProfile, global_defaults: AgentDefaults
    ) -> dict[str, Any]:
        """Return the effective model + source, gated by ``is_configured`` per tier.

        Same chain as :meth:`_resolve_model_or_raise` (override → agent → project
        default → global default) with each tier skipped when its model is not
        configured here, but never raising: a fully-fallen-through chain reports
        ``{"value": None, "source": None}``.
        """
        tiers = (
            ("override", _overridden_model(project, scanned.agent_id)),
            ("agent", self._team_resolution._profile_model(project, scanned)),
            ("project_default", project.default_model),
            ("global_default", str(global_defaults.model or "")),
        )
        for source, candidate in tiers:
            if self._usable_model_preference(candidate):
                return {"value": candidate, "source": source}
        return {"value": None, "source": None}

    def _usable_model_preference(self, model: str) -> bool:
        # A pinned workspace remains the selected route even after its catalog
        # changes. Chat must either use an explicit fallback or report the refusal.
        return bool(model) and self._model_checker.is_configured(
            model, defer_workspace_access="::" in model
        )

    def scan_project_report(self, project: Project) -> ScanResult:
        """Scan a project into Team + a **complete** report (incl. model + pointer findings).

        This is the project-scoped scan the open/re-scan path uses: it runs the
        structural scan, then appends one ``BAD_MODEL`` finding per config agent
        whose declared model is not configured in this instance and one ``ORPHAN``
        finding per anchor pointer — the project's ``default_agent`` and every
        session-owning agent under the anchor — that names an agent the scan did
        not produce (both via :meth:`ScanReport.with_findings`). Both checks happen
        **here, at scan time** — not lazily at first run.
        """
        return self._team_resolution.scan_project_report(project)

    def team_for_project(self, project_id: str | Project) -> list[AgentProfile]:
        """Return the current cached Team snapshot for one registered Project."""
        return self._team_resolution.team_for_project(project_id)

    def rescan_project(self, project: Project) -> ScanResult:
        """Re-run the project scan and refresh the cached Team for this project.

        Called at project-open and on an explicit re-scan. Returns the same
        Team + complete report as :meth:`scan_project_report` and updates the
        Team-membership cache so subsequent ``resolve_agent`` calls see the new
        Team without re-walking the repo.
        """
        return self.scan_project_report(project)

    def invalidate_team_cache(self, project_id: str | None = None) -> None:
        """Drop the cached Team for one project, or for all when ``None``."""
        return self._team_resolution.invalidate_team_cache(project_id)

    def is_model_configured(self, model: str) -> bool:
        """Return whether *model* can actually run in this instance.

        The single public seam over the shared :class:`ModelConfigurationChecker`
        rule (provider registered, model in catalog, a usable connection the
        model's allowlist permits — a pinned ``::connection`` checked verbatim),
        reused by the ``/model`` command's set-time validation so the
        accepted-model rule and the scan's ``BAD_MODEL`` rule (and the resolver
        chain's per-tier gate) can never drift. An empty/malformed string is not
        configured.
        """
        return self._model_checker.is_configured(model)

    def require_model_configured(self, model: str) -> None:
        """Raise with the shared Model-usability reason when *model* cannot run."""
        self._model_checker.require_configured(model)

    def require_chat_model_configured(self, model: str) -> None:
        """Require a configured Model supporting Chat for a new selection."""
        self._model_checker.require_chat_configured(model)

    async def require_model_configured_async(self, model: str) -> None:
        """Event-Loop-safe :meth:`require_model_configured` on the ``agent-resolution`` pool."""
        await _RESOLUTION_WORKERS.run(self._model_checker.require_configured, model)

    def cached_scan(self, project: Project) -> ScanResult:
        """Return a report on cached repository definitions and current Project state."""
        return self._team_resolution.cached_scan(project)

    def _load_project(self, project_id: str) -> Project:
        try:
            return self._projects.get(project_id)
        except ProjectNotFoundError as error:
            raise ResolutionProjectNotFoundError(str(error)) from error
        except ProjectError as error:
            raise AgentResolutionError(str(error)) from error

    def _resolve_model_or_raise(
        self, scanned: AgentProfile, project: Project, global_defaults: AgentDefaults
    ) -> str:
        """Run the model chain and return the first usable model, or raise.

        Chain: override → agent model → project default → global default. The override
        (``project.overrides[agent_id]["model"]`` — vBot-owned, data-dir only) is the
        **top** tier, so an overridden model wins over the repo-declared one. Each
        candidate counts only when it exists/is configured in this instance, so an
        overridden model whose credential later vanished degrades to the repo value
        rather than erroring (same ``is_configured`` gate as every tier). Falling all
        the way through is a clear "cannot run" error.
        """
        effective = self._config_model_source(project, scanned, global_defaults)
        if effective["value"]:
            return str(effective["value"])
        raise AgentResolutionError(
            f"Agent '{scanned.agent_id}' has no usable Model; "
            "set a Project default or a vBot override."
        )

    def translated_profile(self, project: Project, scanned: AgentProfile) -> AgentProfile:
        return self._team_resolution.translated_profile(project, scanned)


def _with_run_settings(
    base: AgentOverrides, run_overrides: AgentOverrides | None
) -> AgentOverrides:
    """Overlay Run settings without replacing the Session's permission ceiling.

    A Run's own Permission Rules (a Cron job's) replace the Session's rules and
    profile for this Run; the Session's grants, read folders and ceiling stay.
    """
    if run_overrides is None or run_overrides.is_empty:
        return base
    if (
        run_overrides.permission_ceiling is not None
        or run_overrides.permission_grants
        or run_overrides.read_folders
        or run_overrides.temperature is not None
        or run_overrides.top_p is not None
    ):
        raise ValueError("Run overrides can replace only Model, thinking effort and rules")
    changes: dict[str, Any] = run_overrides.as_dict()
    if run_overrides.permission_rules is not None or run_overrides.permission_profile is not None:
        changes["permission_rules"] = run_overrides.permission_rules
        changes["permission_profile"] = run_overrides.permission_profile
    return replace(base, **changes)


def build_agent_resolver(
    agents: AgentStore,
    projects: ProjectStore,
    models: ModelRegistry,
    providers: ProviderRegistry,
    provider_credentials: ProviderCredentialResolverProtocol,
    global_agent_defaults: Callable[[], Mapping[str, Any]],
    *,
    permission_profiles: Callable[[], Mapping[str, Any]] = dict,
    source_adapters: dict[str, AgentAdapter] | None = None,
    project_skill_names: ProjectSkillNamesProvider | None = None,
    profile_skill_content: Callable[[str, str, list[str]], str | None] | None = None,
    skill_pool_names: Callable[[str | None], frozenset[str]] | None = None,
    tool_names: Callable[[], tuple[str, ...]] | None = None,
    temporary_agents: Any | None = None,
    sessions: SessionMetadataStore | None = None,
    snapshot_barrier: SnapshotBarrier | None = None,
) -> AgentResolver:
    """Assemble an :class:`AgentResolver` from the runtime services.

    The runtime wiring point: it adapts the concrete registries to the resolver's
    local probe protocols and builds the shared model-configuration checker, so
    the runtime only hands over the services it already owns. ``global_agent_defaults``
    returns the live ``defaults.agent`` map (the global tier of every chain), and
    ``project_skill_names`` returns a project's own scanned skills (the project-skill
    tier of config-agent skill resolution).
    """
    checker = ModelConfigurationChecker(models, providers, provider_credentials)
    return AgentResolver(
        agents,
        projects,
        checker,
        global_agent_defaults,
        permission_profiles=permission_profiles,
        source_adapters=source_adapters,
        project_skill_names=project_skill_names,
        profile_skill_content=profile_skill_content,
        skill_pool_names=skill_pool_names,
        tool_names=tool_names,
        temporary_agents=temporary_agents,
        sessions=sessions,
        snapshot_barrier=snapshot_barrier,
    )


def _session_permission_rules_source(
    agent_source: dict[str, Any], overrides: AgentOverrides
) -> dict[str, Any]:
    """The ``permission_rules`` provenance with the Session's rule set over the Agent's.

    Each part the Session sets reports source ``session``; the others keep the
    level that supplied them, and an invalid default stays reported.
    """
    stored = agent_source.get("value")
    agent_rules = normalize_permission_rules(stored) if stored is not None else None
    effective = overrides.rules_over(agent_rules)
    if overrides.permission_rules is None and effective == agent_rules:
        # Session Grants under full access change nothing.
        return agent_source
    session_rules = overrides.permission_rules or {}
    parts = {
        **agent_source.get("parts", {}),
        **{part: "session" for part in PERMISSION_RULE_PARTS if part in session_rules},
    }
    result: dict[str, Any] = {
        "value": permission_rules_to_dict(effective) if effective is not None else None,
        "source": "session",
        "parts": parts,
    }
    if "error" in agent_source:
        result["error"] = agent_source["error"]
    return result
