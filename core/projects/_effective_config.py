"""Resolve Team configurations and report effective Agent values with their sources."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.permissions import (
    PERMISSION_RULE_PARTS,
    PermissionRules,
    normalize_permission_rules,
    permission_rules_to_dict,
)
from core.projects._resolution_context import (
    _session_address,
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
    permission_rules_source,
    resolve_permission_rules,
)
from core.projects._runtime_agent import (
    AgentOverrides,
    AgentResolutionError,
    ConfigAgent,
    ResolutionAgentNotFoundError,
)
from core.projects._ssh_repository import (
    ssh_source_resolution,
)
from core.projects._team_resolution import _profile_skill_allowed
from core.projects.sources import (
    AgentProfile,
    definition_locations,
)
from core.settings import AgentDefaults
from core.tools.tool_loading import inherit_tool_loading

if TYPE_CHECKING:
    from core.agents.agents import Agent
    from core.projects.projects import Project

    from .resolver import AgentResolver


def identity_resolution_error(error: Exception) -> AgentResolutionError:
    """Wrap an Identity Agent store failure, keeping a missing Agent precise."""
    from core.agents.agents import AgentNotFoundError

    if isinstance(error, AgentNotFoundError):
        return ResolutionAgentNotFoundError(str(error))
    return AgentResolutionError(str(error))


class EffectiveConfiguration:
    """Use the same live Team definition and Model tiers for Runs and configuration reads."""

    def __init__(self, owner: AgentResolver) -> None:
        self._owner = owner

    def _member(self, project: Project, agent_id: str) -> tuple[list[AgentProfile], AgentProfile]:
        """Check cached membership, then load the definition fresh for this operation."""
        project_id = project.project_id
        team = self._owner._team_resolution._project_team(project)
        if agent_id not in {member.agent_id for member in team}:
            raise ResolutionAgentNotFoundError(
                f"agent '{agent_id}' is not on project '{project_id}' team"
            )

        return team, self._owner._team_resolution._read_agent_fresh(project, agent_id)

    @ssh_source_resolution()
    def resolve_member(
        self,
        project: Project,
        agent_id: str,
        inherit_model: str | None = None,
        *,
        model_override: str | None = None,
        require_model: bool = True,
    ) -> ConfigAgent:
        project_id = project.project_id
        team, scanned = self._member(project, agent_id)
        # Read the global tier once and feed it to all three chains, so one resolve
        # never reads the settings file three times (model + temp + thinking).
        override = project.overrides.get(agent_id, {})
        global_defaults = self._owner.agent_defaults()
        inherits_model = scanned.model == "inherit" and not self._usable_model_preference(
            _overridden_model(project, agent_id)
        )
        if model_override is not None:
            if require_model:
                self._owner.require_model_configured(model_override)
            resolved_model = model_override
        elif not require_model:
            resolved_model = str(
                self._config_model_source(project, scanned, global_defaults)["value"] or ""
            )
        elif inherits_model and inherit_model:
            self._owner.require_model_configured(inherit_model)
            resolved_model = inherit_model
        else:
            resolved_model = self.resolve_model(scanned, project, global_defaults)
        resolved_temperature = _resolve_sampling("temperature", scanned, project, global_defaults)
        resolved_top_p = _resolve_sampling("top_p", scanned, project, global_defaults)
        resolved_thinking_effort = _resolve_thinking_effort(scanned, project, global_defaults)
        tool_access = _project_agent_tool_access(
            project, scanned, self._owner.default_tool_access()
        )
        allowed_skills = effective_project_allowed_skills(
            project, self._owner._project_skill_names(project_id)
        )
        allowed_skills = [name for name in allowed_skills if _profile_skill_allowed(scanned, name)]
        allowed_agents = _effective_allowed_agents(scanned, team)
        tools = _project_agent_tools(tool_access, allowed_agents)
        scanned = self._owner._team_resolution._preload_profile(project_id, scanned, allowed_skills)
        result = _build_config_agent(
            scanned,
            resolved_model,
            resolved_temperature,
            resolved_thinking_effort,
            tool_access,
            allowed_skills,
            tools,
            override.get("compaction_policy"),
            project_id=project_id,
            resolved_top_p=resolved_top_p,
            tool_loading=inherit_tool_loading(
                override.get("tool_loading"),
                global_defaults.tool_loading,
            ),
            permission_rules=resolve_permission_rules(
                (self._owner._team_permission_rules(project, agent_id),),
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
            permission_profile=override.get("permission_profile"),
            project_memory_enabled=override.get("project_memory_enabled", True),
            model_inherit=inherits_model,
        )

    def report(
        self, project_id: str | None, agent_id: str, *, session_id: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Report, per run field, the effective value and the tier that supplied it."""
        builtin = False
        if project_id is None:
            from core.agents.agents import AgentError

            try:
                raw = self._owner._agents.get_raw(agent_id)
            except AgentError as error:
                raise identity_resolution_error(error) from error
            effective = self.for_identity(raw)
            builtin = raw.builtin is not None
        else:
            project = self._owner._load_project(project_id)
            _, scanned = self._member(project, agent_id)
            effective = self.for_member(project, scanned)
        if session_id is not None:
            overrides = self._owner.session_overrides(
                _session_address(project_id, agent_id, session_id)
            )
            for name, value in overrides.agent_changes().items():
                if name in effective:
                    effective[name] = {"value": value, "source": "session"}
            if overrides.changes_permission_rules and not builtin:
                effective["permission_rules"] = self._session_permission_rules_source(
                    effective["permission_rules"], overrides
                )
        return effective

    def _session_permission_rules_source(
        self, agent_source: dict[str, Any], overrides: AgentOverrides
    ) -> dict[str, Any]:
        """The provenance with the Session's choice; an unavailable profile is reported."""
        try:
            resolved = self._owner.session_profile_rules(overrides)
        except AgentResolutionError as error:
            return {**agent_source, "source": "session", "error": str(error)}
        return _session_permission_rules_source(agent_source, resolved)

    def for_identity(
        self, raw: Agent, *, defaults: AgentDefaults | None = None
    ) -> dict[str, dict[str, Any]]:
        """Compute an Identity Agent's effective config from its persisted values.

        The cheap seam behind the Agent listing, like :meth:`for_member`:
        *raw* is what ``AgentStore.get_raw`` returns, which the caller already
        holds, so a roster read never rereads each ``agent.json``.
        """
        defaults = defaults or self._owner.agent_defaults()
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
                inline = self._owner.permission_rules_for_profile(profile)
            except AgentResolutionError as error:
                return {"value": None, "source": source, "parts": {}, "error": str(error)}
            # Every part is set, so even an unreadable shared default is irrelevant.
            return permission_rules_source(((source, inline),), AgentDefaults())
        return permission_rules_source(((source, inline),), defaults, repository=repository)

    def for_member(self, project: Project, scanned: AgentProfile) -> dict[str, dict[str, Any]]:
        override = project.overrides.get(scanned.agent_id, {})
        global_defaults = self._owner.agent_defaults()
        return {
            "model": self._config_model_source(project, scanned, global_defaults),
            "temperature": _config_sampling_source(
                "temperature", project, scanned, global_defaults
            ),
            "top_p": _config_sampling_source("top_p", project, scanned, global_defaults),
            "thinking_effort": _config_thinking_effort_source(project, scanned, global_defaults),
            "tool_access": _config_tool_access_source(
                project, scanned, self._owner.default_tool_access()
            ),
            "project_memory_enabled": {
                "value": override.get("project_memory_enabled", True),
                "source": (
                    "override" if "project_memory_enabled" in override else "project_default"
                ),
            },
            "permission_rules": self._permission_source(
                "override",
                override.get("permission_profile"),
                _override_permission_rules(project, scanned.agent_id),
                global_defaults,
                repository=scanned.permission_rules,
            ),
        }

    def _config_model_source(
        self, project: Project, scanned: AgentProfile, global_defaults: AgentDefaults
    ) -> dict[str, Any]:
        """Return the effective model + source, gated by ``is_configured`` per tier.

        Same chain as :meth:`resolve_model` (override → agent → project
        default → global default) with each tier skipped when its model is not
        configured here, but never raising: a fully-fallen-through chain reports
        ``{"value": None, "source": None}``.
        """
        tiers = (
            ("override", _overridden_model(project, scanned.agent_id)),
            ("agent", self._owner._team_resolution._profile_model(project, scanned)),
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
        return bool(model) and self._owner._model_checker.is_configured(
            model, defer_workspace_access="::" in model
        )

    def resolve_model(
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
