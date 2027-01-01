"""Session Agent overrides and Working Project resolution."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from core.permissions import (
    normalize_read_folders,
    normalize_session_grants,
    permission_rules_to_dict,
)
from core.projects._resolution_context import _RESOLUTION_WORKERS, _session_address
from core.projects._runtime_agent import (
    AGENT_OVERRIDE_FIELDS,
    AGENT_OVERRIDES_META_KEY,
    AgentOverrides,
    AgentResolutionError,
    ConfigAgent,
    ResolutionProjectNotFoundError,
    RuntimeAgent,
    WorkingProjectMissingError,
)
from core.sessions import AGENT_DEFAULT_PROJECT
from core.storage.errors import SettingsConflictError
from core.utils.ids import is_safe_id
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from core.agents.agents import Agent
    from core.permissions import PermissionCeiling
    from core.projects.resolver import AgentResolver
    from core.sessions import SessionAddress, SessionWorkingProject, WorkingProjectChoice

_LOGGER = get_logger("projects.sessions")


class SessionResolution:
    def __init__(self, owner: AgentResolver) -> None:
        self._owner = owner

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
        if project_id is None:
            stored = self._stored_working_project(agent.id, session_id)
            if stored is not None:
                return self._require_session_project(stored)
        return self.new_session_working_project(project_id, agent, requested)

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
        if project_id is None:
            stored = await self._stored_working_project_async(agent.id, session_id)
            if stored is not None:
                return await _RESOLUTION_WORKERS.run(self._require_session_project, stored)
        return await _RESOLUTION_WORKERS.run(
            self.new_session_working_project, project_id, agent, requested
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
        if project_id is not None:
            if requested is not AGENT_DEFAULT_PROJECT:
                raise AgentResolutionError(
                    TEAM_WORKING_PROJECT_MESSAGE.format(agent_id=agent.id, project_id=project_id)
                )
            return project_id
        if requested is AGENT_DEFAULT_PROJECT:
            default = getattr(agent, "root_project_id", None)
            if default is not None and not self._owner._projects.exists(default):
                raise AgentResolutionError(
                    DEFAULT_PROJECT_MISSING_MESSAGE.format(agent_id=agent.id, project_id=default)
                )
            return cast("str | None", default)
        if requested is not None and not self._owner._projects.exists(requested):
            raise ResolutionProjectNotFoundError(f"Project not found: {requested}")
        return requested

    async def session_working_project_async(self, address: SessionAddress) -> str | None:
        """Return the Project the Session at *address* works in, ``None`` for the Workspace.

        A Project Session works in its address Project; a Session of an Identity
        Agent in the Project it was created with (a missing Session has none).
        Raises :class:`WorkingProjectMissingError` once that Project no longer
        exists. The Session read runs on the Session database's pool, the Project
        check on the ``agent-resolution`` pool.
        """
        if address.project_id is not None:
            return address.project_id
        stored = await self._stored_working_project_async(address.agent_id, address.session_id)
        if stored is None:
            return None
        return await _RESOLUTION_WORKERS.run(self._require_session_project, stored)

    def _require_session_project(self, binding: SessionWorkingProject) -> str | None:
        """Require the bound Project, never a replacement reusing its public id."""
        project_id = binding.project_id
        if project_id is not None and (
            binding.archived or not self._owner._projects.exists(project_id)
        ):
            raise WorkingProjectMissingError(project_id)
        return project_id

    def _stored_working_project(
        self, agent_id: str, session_id: str | None
    ) -> SessionWorkingProject | None:
        """Return the Session's Working Project binding, or ``None`` without a Session."""
        if session_id is None or self._owner._sessions is None:
            return None
        from core.sessions import SessionNotFoundError

        try:
            return self._owner._sessions.working_project(
                _session_address(None, agent_id, session_id)
            )
        except SessionNotFoundError:
            return None

    async def _stored_working_project_async(
        self, agent_id: str, session_id: str | None
    ) -> SessionWorkingProject | None:
        """Event-Loop-safe :meth:`_stored_working_project`."""
        if session_id is None or self._owner._sessions is None:
            return None
        from core.sessions import SessionNotFoundError

        try:
            return await self._owner._sessions.working_project_async(
                _session_address(None, agent_id, session_id)
            )
        except SessionNotFoundError:
            return None

    def session_overrides(self, address: SessionAddress) -> AgentOverrides:
        """Return the Agent overrides *address* stores (none for a missing Session)."""
        return AgentOverrides.from_stored(self._session_value(address, AGENT_OVERRIDES_META_KEY))

    async def session_overrides_async(self, address: SessionAddress) -> AgentOverrides:
        """Event-Loop-safe :meth:`session_overrides`."""
        return AgentOverrides.from_stored(
            await self._session_value_async(address, AGENT_OVERRIDES_META_KEY)
        )

    def capture_session_settings(
        self, address: SessionAddress, agent: RuntimeAgent
    ) -> AgentOverrides:
        """Fill uncaptured start settings, preserving concurrent explicit choices."""
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")

        def capture(metadata: Any) -> None:
            self._bind_start_settings(metadata, agent)

        sessions = self._owner._sessions
        _, updated = sessions.ensure_metadata(address, capture)
        saved = AgentOverrides.from_stored(updated.get(AGENT_OVERRIDES_META_KEY))
        if not saved.inherits_access:
            return saved
        # The resolved Run may already include Session Grants or inline overrides.
        if getattr(agent, "builtin", None) or hasattr(agent, "extension_rules"):
            return saved
        base = self._owner.resolve_agent(address.project_id, address.agent_id, require_model=False)

        def bind(metadata: Any) -> None:
            self._bind_access(metadata, base)

        _, updated = sessions.ensure_metadata(address, bind)
        return AgentOverrides.from_stored(updated.get(AGENT_OVERRIDES_META_KEY))

    def join_session_ceiling(
        self, address: SessionAddress, ceiling: PermissionCeiling | None
    ) -> None:
        """Narrow the Session's stored ceiling by *ceiling*, never widening it.

        Every later Run of the Session applies the joined ceiling, follow-up Runs
        included. Raises ``ValueError`` when the stored ceiling cannot be read.
        """
        if ceiling is None:
            return
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")

        def join(metadata: Any) -> None:
            stored = metadata.get(AGENT_OVERRIDES_META_KEY) or {}
            joined = AgentOverrides.from_stored(stored).with_ceiling(ceiling)
            metadata[AGENT_OVERRIDES_META_KEY] = {
                **stored,
                "permission_ceiling": dict(joined.permission_ceiling or {}),
            }

        self._owner._sessions.ensure_metadata(address, join)

    def clear_session_ceiling(self, address: SessionAddress) -> bool:
        """Remove the Session's stored ceiling; whether it had one.

        The user's decision: later Runs of the Session work under the Agent's
        own rules only. A Run in progress keeps its boundary, and a later Cron
        fire or delegation joins its ceiling again.
        """
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")

        def clear(metadata: Any) -> None:
            stored = metadata.get(AGENT_OVERRIDES_META_KEY)
            if isinstance(stored, dict) and "permission_ceiling" in stored:
                metadata[AGENT_OVERRIDES_META_KEY] = {
                    key: value for key, value in stored.items() if key != "permission_ceiling"
                }

        previous, _updated = self._owner._sessions.ensure_metadata(address, clear)
        stored = previous.get(AGENT_OVERRIDES_META_KEY)
        cleared = isinstance(stored, dict) and "permission_ceiling" in stored
        if cleared:
            _LOGGER.info(
                "Session permission ceiling cleared (agent=%s project=%s session=%s)",
                address.agent_id,
                address.project_id,
                address.session_id,
            )
        return cleared

    def set_session_permission_rules(
        self,
        address: SessionAddress,
        rules: Mapping[str, Any] | None = None,
        *,
        profile: str | None = None,
        expected_ceiling: str | None = None,
    ) -> tuple[AgentOverrides, bool]:
        """Set the user's rule set or Permission Profile for one Session.

        At most one of *rules* and *profile*; neither returns the Session to the
        Agent's rules. The Session stores a profile by name, so later edits of
        the profile reach it. Returns the stored overrides and whether an
        inherited ceiling was removed: a choice that restricts nothing (the Full
        Access profile) is the user's choice of full access, which a ceiling from
        a parent Session or a Cron job would otherwise still narrow. Raises
        ``ValueError`` for an invalid rule set and :class:`AgentResolutionError`
        for an unknown profile before anything is written; a Run in progress
        applies the change at its next Tool round.
        """
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")
        if rules is not None and profile is not None:
            raise ValueError("A Session selects either its own rules or a permission profile.")
        requested = AgentOverrides(permission_rules=rules, permission_profile=profile)
        if profile is not None:
            # An unknown profile is refused now, not at the Session's next Run.
            selected = self._owner.permission_rules_for_profile(profile)
            full_access = AgentOverrides(
                permission_rules=permission_rules_to_dict(selected)
            ).grants_full_access
        else:
            full_access = requested.grants_full_access

        def mutate(metadata: Any) -> None:
            stored = metadata.get(AGENT_OVERRIDES_META_KEY)
            merged = dict(stored) if isinstance(stored, dict) else {}
            merged.pop("permission_rules", None)
            merged.pop("permission_profile", None)
            if requested.permission_rules is not None:
                merged["permission_rules"] = dict(requested.permission_rules)
            if requested.permission_profile is not None:
                merged["permission_profile"] = requested.permission_profile
            if full_access:
                if expected_ceiling is not None:
                    current = AgentOverrides.from_stored(stored).ceiling()
                    if (current.revision if current else "") != expected_ceiling:
                        raise SettingsConflictError(("session.permission_ceiling",))
                merged.pop("permission_ceiling", None)
            if merged:
                metadata[AGENT_OVERRIDES_META_KEY] = merged
            else:
                metadata.pop(AGENT_OVERRIDES_META_KEY, None)

        previous, updated = self._owner._sessions.ensure_metadata(address, mutate)
        before = previous.get(AGENT_OVERRIDES_META_KEY)
        cleared = full_access and isinstance(before, dict) and "permission_ceiling" in before
        if requested.permission_profile is not None:
            change = "profile set"
        elif requested.permission_rules is not None:
            change = "set"
        else:
            change = "cleared"
        _LOGGER.info(
            "Session permission rules %s (agent=%s project=%s session=%s ceiling_cleared=%s)",
            change,
            address.agent_id,
            address.project_id,
            address.session_id,
            cleared,
        )
        return AgentOverrides.from_stored(updated.get(AGENT_OVERRIDES_META_KEY)), cleared

    def set_session_refuse_approvals(
        self, address: SessionAddress, refuse: bool | None
    ) -> AgentOverrides:
        """Choose for one Session whether missing access is refused without asking.

        ``None`` follows the Settings default again. A Run in progress applies
        the change at its next Tool round.
        """
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")
        if refuse is not None and not isinstance(refuse, bool):
            raise ValueError("refuse_approvals must be a boolean or null")

        def mutate(metadata: Any) -> None:
            stored = metadata.get(AGENT_OVERRIDES_META_KEY)
            merged = dict(stored) if isinstance(stored, dict) else {}
            if refuse is None:
                merged.pop("refuse_approvals", None)
            else:
                merged["refuse_approvals"] = refuse
            if merged:
                metadata[AGENT_OVERRIDES_META_KEY] = merged
            else:
                metadata.pop(AGENT_OVERRIDES_META_KEY, None)

        _previous, updated = self._owner._sessions.ensure_metadata(address, mutate)
        _LOGGER.info(
            "Session approvals set to %s (agent=%s project=%s session=%s)",
            {None: "default", True: "refuse", False: "ask"}[refuse],
            address.agent_id,
            address.project_id,
            address.session_id,
        )
        return AgentOverrides.from_stored(updated.get(AGENT_OVERRIDES_META_KEY))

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
        """Add and remove Session Grants of one Session in one write.

        Rules compare in normalized form, so a differently written rule removes
        its stored twin. Raises ``PermissionRulesError`` (a ``ValueError``) for
        a rule that cannot be a Session Grant before anything is written; a Run
        in progress applies the change at its next Tool round.
        """
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")
        if not is_safe_id(computer_id):
            raise ValueError("A Session folder grant needs a Computer id.")
        added = normalize_session_grants(list(add))
        removed = normalize_session_grants(list(remove))

        def mutate(metadata: Any) -> None:
            stored = metadata.get(AGENT_OVERRIDES_META_KEY)
            merged = dict(stored) if isinstance(stored, dict) else {}
            by_computer = dict(AgentOverrides.from_stored(merged).read_folders)
            folders = by_computer.get(computer_id, ())
            if read_folder is not None:
                folders = normalize_read_folders((*folders, read_folder))
            if remove_folder is not None:
                folders = tuple(folder for folder in folders if folder != remove_folder)
            if folders:
                by_computer[computer_id] = folders
            else:
                by_computer.pop(computer_id, None)
            if by_computer:
                merged["read_folders"] = {key: list(paths) for key, paths in by_computer.items()}
            else:
                merged.pop("read_folders", None)
            current = normalize_session_grants(list(merged.get("permission_grants") or ()))
            grants = [rule for rule in (*current, *added) if rule not in removed]
            texts = list(dict.fromkeys(rule.text for rule in grants))
            if texts:
                merged["permission_grants"] = texts
            else:
                merged.pop("permission_grants", None)
            if merged:
                metadata[AGENT_OVERRIDES_META_KEY] = merged
            else:
                metadata.pop(AGENT_OVERRIDES_META_KEY, None)

        _previous, updated = self._owner._sessions.ensure_metadata(address, mutate)
        _LOGGER.info(
            "Session permission grants changed "
            "(agent=%s project=%s session=%s added=%d removed=%d)",
            address.agent_id,
            address.project_id,
            address.session_id,
            len(added) + (read_folder is not None),
            len(removed) + (remove_folder is not None),
        )
        return AgentOverrides.from_stored(updated.get(AGENT_OVERRIDES_META_KEY))

    def preserve_agent_access(
        self, project_id: str | None, agent_id: str, previous_profile: str | None
    ) -> None:
        sessions = self._owner._sessions
        if sessions is None:
            return
        try:
            agent = self._owner.resolve_agent(project_id, agent_id, require_model=False)
        except AgentResolutionError:
            if previous_profile is None:
                raise

            # A missing named profile already blocks these Runs. Keep that
            # reference so repairing the Agent cannot silently re-enable them.
            def keep_missing(metadata: dict[str, Any]) -> None:
                fields = dict(metadata.get(AGENT_OVERRIDES_META_KEY) or {})
                if fields.get("permission_rules") is not None:
                    raise AgentResolutionError(
                        "Restore the missing profile before changing partial Session rules."
                    )
                metadata[AGENT_OVERRIDES_META_KEY] = {
                    **fields,
                    "permission_profile": previous_profile,
                }

            sessions.capture_missing_access(project_id, agent_id, keep_missing)
            return
        self.bind_agent_access(project_id, agent_id, agent)

    def bind_agent_access(self, project_id: str | None, agent_id: str, agent: RuntimeAgent) -> None:
        sessions = self._owner._sessions
        if sessions is None or getattr(agent, "builtin", None) or hasattr(agent, "extension_rules"):
            return

        sessions.capture_missing_access(
            project_id, agent_id, lambda metadata: self._bind_access(metadata, agent)
        )

    @staticmethod
    def _bind_access(metadata: dict[str, Any], agent: RuntimeAgent) -> None:
        fields = metadata.get(AGENT_OVERRIDES_META_KEY) or {}
        own = AgentOverrides.from_stored(fields)
        if own.inherits_access:
            captured = own.capture_access(agent)
            metadata[AGENT_OVERRIDES_META_KEY] = {
                **fields,
                **captured.session_metadata()[AGENT_OVERRIDES_META_KEY],
            }

    @staticmethod
    def _bind_start_settings(metadata: dict[str, Any], agent: RuntimeAgent) -> None:
        stored = dict(metadata.get(AGENT_OVERRIDES_META_KEY) or {})
        stored.pop("thinking_effort_default", None)
        settings = AgentOverrides.from_stored(stored).capture(agent)
        metadata[AGENT_OVERRIDES_META_KEY] = {**stored, **settings.as_dict()}

    def preserve_agent_sessions(self, project_id: str | None, agent_id: str) -> None:
        """Keep existing Sessions' choices before changing their Agent's start values.

        Older Sessions can still inherit either value. Materialize those values
        under the caller's configuration mutation guard before the default moves.
        This does not validate availability: replacing a broken Model must work.
        """
        if self._owner._sessions is None:
            return
        self._preserve_start_settings(project_id, agent_id)

    def _preserve_start_settings(self, project_id: str | None, agent_id: str) -> RuntimeAgent:
        assert self._owner._sessions is not None
        agent = self._owner.resolve_agent(project_id, agent_id, require_model=False)
        self._owner._sessions.capture_missing_start_settings(
            project_id, agent_id, lambda metadata: self._bind_start_settings(metadata, agent)
        )
        return agent

    async def capture_session_settings_async(
        self, address: SessionAddress, agent: RuntimeAgent
    ) -> AgentOverrides:
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")
        result: AgentOverrides = await self._owner._sessions.run_async(
            self.capture_session_settings, address, agent
        )
        return result

    def remember_session_settings(
        self,
        address: SessionAddress,
        changes: Mapping[str, Any],
        *,
        reset_model: bool = False,
        expected_generation_id: str | None = None,
    ) -> AgentOverrides:
        """Set this Session's choices and the Agent's start values for new Sessions."""
        if set(changes) - {"model", "thinking_effort"}:
            raise ValueError("Only model and thinking_effort can be remembered for new Sessions")
        if reset_model and "model" in changes:
            raise ValueError("A Model cannot be set and reset together")
        if "model" in changes and changes["model"] is None:
            raise ValueError("A remembered Model must be selected explicitly")
        patch = self._validated_patch(changes)
        if reset_model:
            patch["model"] = None
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")
        # Reject a stale selection before preserving inherited values on live
        # Sessions. The final metadata write must still target this generation.
        generation = self._owner._sessions.get(address).generation_id
        if expected_generation_id is not None and generation != expected_generation_id:
            from core.sessions import SessionNotFoundError

            raise SessionNotFoundError(f"session generation changed: {address.session_id}")
        project_id, agent_id = address.project_id, address.agent_id
        agent = self._preserve_start_settings(project_id, agent_id)

        # A reset follows the lower tiers. Read repository sources before entering
        # the snapshot barrier, and never expose an uncaptured Session in between.
        if project_id is not None:
            projects = self._owner._projects
            project = projects.get(project_id)
            current = project.overrides.get(agent_id, {})
            previous = {key: current.get(key) for key in patch}
            cleared = {key for key, value in patch.items() if value is None}
            if cleared.intersection(current):
                remaining = {key: value for key, value in current.items() if key not in cleared}
                agent = self._owner.resolve_agent(
                    project_id,
                    agent_id,
                    require_model=False,
                    project_snapshot=replace(
                        project, overrides={**project.overrides, agent_id: remaining}
                    ),
                )
            with self._owner._snapshot_barrier.compound_mutation():
                projects.set_start_settings(project_id, agent_id, patch)
                try:
                    return self._write_overrides(
                        address, patch, capture_from=agent, expected_generation_id=generation
                    )
                except Exception:
                    projects.set_start_settings(project_id, agent_id, previous)
                    raise

        agents = self._owner._agents
        with self._owner._snapshot_barrier.compound_mutation(), agents.lifecycle_guard():
            saved = agents.get_raw(agent_id)
            agent_changes = dict(patch)
            if reset_model:
                agent_changes["model"] = ""
            result = agents.update_with_metadata(agent_id, **agent_changes)
            try:
                agent = self._owner._identity_with_permissions(result.agent)
                return self._write_overrides(
                    address, patch, capture_from=agent, expected_generation_id=generation
                )
            except Exception:
                agents.restore_update(saved, result)
                raise

    def _session_value(self, address: SessionAddress, key: str) -> Any:
        """Return one metadata value of *address*, ``None`` for a missing Session."""
        if self._owner._sessions is None:
            return None
        from core.sessions import SessionNotFoundError

        try:
            return self._owner._sessions.metadata_value(address, key)
        except SessionNotFoundError:
            return None

    async def _session_value_async(self, address: SessionAddress, key: str) -> Any:
        """Event-Loop-safe :meth:`_session_value`."""
        if self._owner._sessions is None:
            return None
        from core.sessions import SessionNotFoundError

        try:
            return await self._owner._sessions.metadata_value_async(address, key)
        except SessionNotFoundError:
            return None

    def _bind_skill_subject(
        self, agent: RuntimeAgent, subject_id: Any, subject_created_at: Any
    ) -> RuntimeAgent:
        """Return the Librarian as a bound Session runs it: on its subject Agent's Skills.

        The runtime view names the subject (``skill_agent_id``) and takes its Skill
        selection (``allowed_skills``), so the Skill catalog, triggers and the Skill
        Tools of that Session resolve the subject's Skills; nothing else changes.
        ``None`` (an unbound Session) keeps the Librarian's own Skills. A subject that
        is not the original Agent of the user any more refuses the Session.
        """
        if subject_id is None:
            return agent
        subject = self._owner._agents.find(subject_id) if isinstance(subject_id, str) else None
        if subject is None or subject.builtin is not None:
            raise AgentResolutionError(SKILL_SUBJECT_MISSING_MESSAGE.format(agent_id=subject_id))
        if not isinstance(subject_created_at, str) or not subject_created_at:
            raise AgentResolutionError(
                "This Librarian Session has no verified Agent identity. "
                "Its history remains available; start a new Librarian pass to continue."
            )
        if subject.created_at != subject_created_at:
            raise AgentResolutionError(SKILL_SUBJECT_MISSING_MESSAGE.format(agent_id=subject_id))
        return replace(
            cast("Agent", agent),
            skill_agent_id=subject.id,
            allowed_skills=list(subject.allowed_skills),
        )

    def update_session_overrides(
        self,
        address: SessionAddress,
        changes: Mapping[str, Any],
        *,
        expected: Mapping[str, str | None] | None = None,
        expected_generation_id: str | None = None,
        inherited: RuntimeAgent | None = None,
    ) -> AgentOverrides:
        """Replace or clear some of one Session's Agent overrides; return the result.

        *changes* maps override fields to their new value; ``None`` clears one.
        Fields it leaves out keep their stored value, and stored fields a newer
        vBot added survive. Every value is validated first, a Model also for
        usability, so an invalid change writes nothing.
        """
        return self._write_overrides(
            address,
            self._validated_patch(changes),
            expected=expected,
            expected_generation_id=expected_generation_id,
            inherited=inherited,
        )

    def _validated_patch(self, changes: Mapping[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(changes) - set(AGENT_OVERRIDE_FIELDS))
        if unknown:
            raise ValueError("unknown Agent override: " + ", ".join(unknown))
        requested = AgentOverrides(
            **{name: value for name, value in changes.items() if value is not None}
        )
        if requested.model is not None:
            self._owner.require_chat_model_configured(requested.model)
        normalized = requested.as_dict()
        return {key: normalized.get(key) for key in changes}

    def _write_overrides(
        self,
        address: SessionAddress,
        patch: Mapping[str, Any],
        *,
        capture_from: RuntimeAgent | None = None,
        expected: Mapping[str, str | None] | None = None,
        expected_generation_id: str | None = None,
        inherited: RuntimeAgent | None = None,
    ) -> AgentOverrides:
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")

        def mutate(metadata: Any) -> None:
            stored = metadata.get(AGENT_OVERRIDES_META_KEY)
            merged = dict(stored) if isinstance(stored, dict) else {}
            if expected:
                conflicts = tuple(
                    f"session.{field}"
                    for field, value in expected.items()
                    if (merged.get(field) or getattr(inherited, field, None) or None) != value
                )
                if conflicts:
                    raise SettingsConflictError(conflicts)
            # The retired Provider default flag of older versions.
            merged.pop("thinking_effort_default", None)
            for name, value in patch.items():
                if value is not None:
                    merged[name] = value
                else:
                    merged.pop(name, None)
            if merged:
                metadata[AGENT_OVERRIDES_META_KEY] = merged
            else:
                metadata.pop(AGENT_OVERRIDES_META_KEY, None)
            if capture_from is not None:
                self._bind_start_settings(metadata, capture_from)
                if not getattr(capture_from, "builtin", None):
                    self._bind_access(metadata, capture_from)

        updated = self._owner._sessions.mutate_metadata(
            address, mutate, expected_generation_id=expected_generation_id
        )
        return AgentOverrides.from_stored(updated.get(AGENT_OVERRIDES_META_KEY))

    async def update_session_overrides_async(
        self,
        address: SessionAddress,
        changes: Mapping[str, Any],
        *,
        expected: Mapping[str, str | None] | None = None,
        expected_generation_id: str | None = None,
    ) -> AgentOverrides:
        """Event-Loop-safe :meth:`update_session_overrides` on the Session database's pool."""
        if self._owner._sessions is None:
            raise AgentResolutionError("Session Agent overrides are unavailable")
        # Resolve defaults outside the metadata transaction under the caller's
        # Agent mutation guard. Compare the actual stored values inside the write.
        inherited = None
        if expected:
            if expected.keys() - {"model", "thinking_effort"}:
                raise ValueError("Only the Session Model and thinking effort can be checked")
            stored = await self.session_overrides_async(address)
            if any(
                value is None or not getattr(stored, field) for field, value in expected.items()
            ):
                inherited = await self._owner.resolve_agent_async(
                    address.project_id, address.agent_id, require_model=False
                )
        result: AgentOverrides = await self._owner._sessions.run_async(
            self.update_session_overrides,
            address,
            changes,
            expected=expected,
            expected_generation_id=expected_generation_id,
            inherited=inherited,
        )
        return result

    def _apply_overrides(
        self,
        agent: RuntimeAgent,
        overrides: AgentOverrides,
        *,
        require_model: bool = True,
        stored_model: bool = False,
    ) -> RuntimeAgent:
        """Return an immutable runtime view with only the overridden fields replaced."""
        if overrides.is_empty:
            return agent

        changes = overrides.agent_changes()
        # Built-in Agents keep full access, whatever a Session stores.
        if overrides.changes_permission_rules and getattr(agent, "builtin", None) is None:
            resolved = self._owner.session_profile_rules(overrides)
            changes["permission_rules"] = resolved.rules_over(agent.permission_rules)
        if require_model and overrides.model is not None:
            if stored_model:
                self._owner._model_checker.require_configured(
                    overrides.model, defer_workspace_access=bool(agent.fallback_models)
                )
            else:
                self._owner.require_chat_model_configured(overrides.model)
        if isinstance(agent, ConfigAgent):
            return replace(agent, **changes)
        from core.agents.agents import Agent
        from core.agents.temporary import TemporaryAgent

        if isinstance(agent, Agent):
            return replace(agent, **changes)
        if isinstance(agent, TemporaryAgent):
            return replace(agent, **changes)
        raise TypeError(f"unsupported RuntimeAgent implementation: {type(agent).__name__}")


# A Librarian Session cannot run once the Agent whose Skills it maintains is gone.
SKILL_SUBJECT_MISSING_MESSAGE = (
    "This Session works on the Skills of Agent {agent_id}, which no longer exists, "
    "so it cannot continue."
)


# A Session that selected a Permission Profile stops once the profile is gone,
# instead of running under the Agent's possibly wider rules.
SESSION_PROFILE_MISSING_MESSAGE = (
    "This Session uses the permission profile {profile!r}, which no longer exists. "
    "Choose another access for this Session."
)


# An Agent's default Project names where its new Sessions work.
DEFAULT_PROJECT_MISSING_MESSAGE = (
    "Agent {agent_id} starts new Sessions in Project {project_id}, which no longer exists. "
    "Choose another default Project for the Agent."
)


# A Team Agent's Session works in the Team's Project, never in another one.
TEAM_WORKING_PROJECT_MESSAGE = (
    "A Session of Team Agent {agent_id}@{project_id} works in Project {project_id}; "
    "it cannot work in another Project."
)
