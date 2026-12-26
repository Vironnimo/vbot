"""Uniform runtime Agent contracts and Session Agent overrides."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from core.memory import MemoryPromptMode
from core.permissions import (
    BUILTIN_PERMISSION_PROFILES,
    PERMISSION_PRESETS,
    PERMISSION_RULE_PARTS,
    PermissionCeiling,
    join_ceilings,
    normalize_permission_profile_name,
    normalize_permission_rules,
    normalize_read_folders,
    normalize_session_grants,
    permission_rules_to_dict,
    resolve_rule_set,
)
from core.settings import validate_temperature, validate_thinking_effort, validate_top_p
from core.utils.ids import is_safe_id

if TYPE_CHECKING:
    from typing import Any

    from core.permissions import PermissionRules
    from core.sessions import SessionAddress, SessionWorkingProject
    from core.tools.availability import ToolAccess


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


_CONFIG_AGENT_WORKSPACE = ""

_CONFIG_AGENT_MEMORY_MODE: MemoryPromptMode = "off"

_CONFIG_AGENT_FALLBACK_MODELS: tuple[str, ...] = ()

_CONFIG_AGENT_CUSTOM_PROMPT_ENABLED = False

_CONFIG_AGENT_TIMESTAMP = ""


@runtime_checkable
class RuntimeAgent(Protocol):
    """The uniform run-time agent surface both resolution branches return.

    This is the contract the run consumers (chat loop, sub-agents, ``/status``,
    prompt assembly) read. The store :class:`core.agents.agents.Agent` already
    satisfies it field-for-field, so the identity branch returns the store agent
    as-is and the config branch returns a :class:`ConfigAgent` exposing the same
    surface. Keeping it a Protocol (not a new base class) is what makes the
    later run-path migration a re-type, not a rewrite.

    Every attribute here is one a run path reads today off the identity
    ``Agent``:

    - ``id`` — the project-local agent id (for a config agent, the slug).
    - ``name`` — display name.
    - ``model`` — the **resolved** ``<provider>/<model-id>`` the run uses (for a
      config agent, the model chain has already run; never empty).
    - ``fallback_models`` — ordered fallback chain (empty for a config agent in v1).
    - ``workspace`` — identity/memory home; **empty** for a config agent.
    - ``temperature`` / ``top_p`` — sampling knobs (``None`` leaves them to the
      Provider); ``thinking_effort`` — resolved reasoning effort level.
    - ``tool_access`` — explicit Tool Access Policy; ``allowed_skills`` remains
      an allow-list and ``tools`` carries optional Tool-owned settings (for a
      config agent, Project-derived).
    - ``memory_prompt_mode`` — pinned-memory selection (``"off"`` for config).
    - ``custom_system_prompt_enabled`` — private prompt scope (``False`` for config).
    - ``current_session_id`` — the agent's active session (empty for config; the
      anchor owns project-session selection).
    - ``created_at`` / ``updated_at`` — persisted timestamps (empty for config).
    - ``tool_loading`` — the On-demand Tools setting (``core.tools.on_demand``);
      ``None`` leaves them off (for a config agent, the Project override).
    - ``permission_rules`` — the resolved Permission Rules (``core.permissions``);
      ``None`` is full access, and so is a set that restricts nothing
      (``PermissionRules.restricts``: no base narrowed, no deny rule), such as a
      temporary Agent's own, one with allow rules only, or an Identity Agent's
      explicit full access while no shared default applies.
    - ``permission_ceiling`` — a ceiling the Agent itself carries (a temporary
      Agent's Extension); ``None`` for every other Agent. A Session's inherited
      ceiling lives in its :class:`AgentOverrides`.
    - ``rule_files`` — repository locations the Agent's rules and settings come
      from (a Team member's profile and settings files, and where a definition
      could replace its profile); empty for others. Restricted Sessions never
      change them.
    """

    @property
    def id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def model(self) -> str: ...
    @property
    def fallback_models(self) -> list[str]: ...
    @property
    def workspace(self) -> str: ...

    @property
    def root_project_id(self) -> str | None: ...
    @property
    def temperature(self) -> float | None: ...
    @property
    def top_p(self) -> float | None: ...
    @property
    def thinking_effort(self) -> str | None: ...
    @property
    def tool_access(self) -> ToolAccess: ...
    @property
    def allowed_skills(self) -> list[str]: ...
    @property
    def tools(self) -> dict[str, Any]: ...
    @property
    def memory_prompt_mode(self) -> MemoryPromptMode: ...

    @property
    def project_memory_enabled(self) -> bool: ...
    @property
    def custom_system_prompt_enabled(self) -> bool: ...
    @property
    def current_session_id(self) -> str: ...
    @property
    def created_at(self) -> str: ...
    @property
    def updated_at(self) -> str: ...
    @property
    def compaction_policy(self) -> dict[str, Any] | None: ...
    @property
    def tool_loading(self) -> dict[str, Any] | None: ...
    @property
    def permission_rules(self) -> PermissionRules | None: ...
    @property
    def permission_ceiling(self) -> PermissionCeiling | None: ...
    @property
    def rule_files(self) -> tuple[Path, ...]: ...


AGENT_OVERRIDE_FIELDS = ("model", "thinking_effort", "temperature", "top_p")
# The Session metadata key holding a Session's Agent overrides.
AGENT_OVERRIDES_META_KEY = "agent_overrides"


@dataclass(frozen=True)
class AgentOverrides:
    """The Agent Run settings one Session replaces for every Run it executes.

    ``None`` keeps the Agent's resolved value. A Session stores these values as
    one object in its metadata (``agent_overrides``); :meth:`from_stored` reads
    it, ignoring fields it does not know: those a newer vBot may have added and
    ``model_defaults``, which an earlier vBot set on Librarian pass Sessions.

    ``permission_ceiling`` is no Agent setting: it is the Permission Boundary of
    whoever caused this Session's Runs (the Session that started or messages this
    Sub-Agent Session, the Cron jobs that fire into it), in its stored ceiling
    form (``PermissionBoundary.to_ceiling_dict``). Every Run of the Session
    applies it on top of the Agent's own rules. Only :meth:`with_ceiling`
    changes it, and only narrows it; no Session override update does.

    ``permission_rules`` is the user's rule set for this Session alone, in
    stored form: the most specific level above the Agent's resolved rules, per
    part (:meth:`rules_over`). Only the user's setter
    (``SessionResolution.set_session_permission_rules``) changes it.

    ``permission_profile`` is the user's choice of a named Permission Profile
    for this Session alone, instead of ``permission_rules`` (the setter stores
    one or the other). It stays a name: the resolver reads the profile's current
    rules at every resolution (:meth:`with_profile_rules`), so an edit of the
    profile reaches the Session, and a profile deleted since stops its Runs.

    ``permission_grants`` are the Session Grants: allow rules the user added
    while approving a Tool call, as normalized rule strings. They add to the
    Agent's own rules (after the Session's rule set) and never to an inherited
    ceiling; under full access they change nothing.

    ``refuse_approvals`` is the user's choice for this Session of how a Tool
    call that needs more access than the rules give is answered: ``True``
    refuses it at once, ``False`` asks the user, ``None`` follows the Settings
    default ``permissions.refuse_approvals``. Only
    ``SessionResolution.set_session_refuse_approvals`` changes it.
    """

    model: str | None = None
    thinking_effort: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    permission_ceiling: Mapping[str, Any] | None = None
    permission_rules: Mapping[str, Any] | None = None
    permission_profile: str | None = None
    permission_grants: tuple[str, ...] = ()
    read_folders: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    refuse_approvals: bool | None = None

    def __post_init__(self) -> None:
        if self.refuse_approvals is not None and not isinstance(self.refuse_approvals, bool):
            raise ValueError("refuse_approvals must be a boolean")
        if self.permission_ceiling is not None:
            # Strict: an unreadable stored ceiling stops the Session's Runs.
            PermissionCeiling.from_ceiling_dict(self.permission_ceiling)
        if self.permission_rules is not None:
            # Strict too: an unreadable Session rule set must not mean full access.
            object.__setattr__(
                self,
                "permission_rules",
                permission_rules_to_dict(normalize_permission_rules(self.permission_rules)),
            )
        if self.permission_profile is not None:
            normalize_permission_profile_name(self.permission_profile)
        object.__setattr__(
            self,
            "permission_grants",
            tuple(rule.text for rule in normalize_session_grants(self.permission_grants)),
        )
        if not isinstance(self.read_folders, Mapping) or not all(
            is_safe_id(key) for key in self.read_folders
        ):
            raise ValueError("Session read folders must be grouped by Computer id.")
        object.__setattr__(
            self,
            "read_folders",
            {key: normalize_read_folders(paths) for key, paths in self.read_folders.items()},
        )
        if self.model is not None and (not isinstance(self.model, str) or not self.model):
            raise ValueError("model must be a non-empty string")
        if self.thinking_effort is not None:
            validate_thinking_effort(
                self.thinking_effort,
                label="thinking_effort",
                allow_none=False,
            )
            if not self.thinking_effort:
                raise ValueError("thinking_effort must name an effort")
        if self.temperature is not None:
            object.__setattr__(
                self,
                "temperature",
                validate_temperature(self.temperature, label="temperature"),
            )
        if self.top_p is not None:
            object.__setattr__(self, "top_p", validate_top_p(self.top_p, label="top_p"))

    @classmethod
    def from_stored(cls, value: Any) -> AgentOverrides:
        """Read a Session's stored ``agent_overrides`` object (absent: no overrides)."""
        if value is None:
            return cls()
        if not isinstance(value, dict):
            raise ValueError("Session agent_overrides must be an object")
        return cls(
            # A ``thinking_effort_default`` flag of older versions (the retired
            # Provider default) is ignored: the Session inherits the Agent's effort.
            **{
                name: value.get(name)
                for name in AGENT_OVERRIDE_FIELDS
                if name != "thinking_effort" or value.get(name) != ""
            },
            permission_ceiling=value.get("permission_ceiling"),
            permission_rules=value.get("permission_rules"),
            permission_profile=value.get("permission_profile"),
            permission_grants=tuple(value.get("permission_grants") or ()),
            read_folders=value.get("read_folders", {}),
            refuse_approvals=value.get("refuse_approvals"),
        )

    def ceiling(self) -> PermissionCeiling | None:
        """The inherited Permission Boundary every Run of this Session applies, if any."""
        if self.permission_ceiling is None:
            return None
        return PermissionCeiling.from_ceiling_dict(self.permission_ceiling)

    def with_profile_rules(self, resolve: Callable[[str], PermissionRules]) -> AgentOverrides:
        """These overrides with the selected profile's current rules as the Session's rules.

        *resolve* reads a profile by name and raises for one that is unavailable;
        without a selected profile the overrides stay as they are.
        """
        if self.permission_profile is None:
            return self
        rules = permission_rules_to_dict(resolve(self.permission_profile))
        return replace(self, permission_rules=rules, permission_profile=None)

    def rules_over(self, agent_rules: PermissionRules | None) -> PermissionRules | None:
        """The Session's rule set over *agent_rules* (``None``: full access), per part.

        Without Session rules the Agent's rules stay as they are; a part the
        Session sets replaces the Agent's, so the Full access preset lifts them all.
        The Session Grants then add to the allow rules of a restricting result.
        A selected profile must be resolved first (:meth:`with_profile_rules`).
        """
        if self.permission_profile is not None:
            raise ValueError("Resolve the Session's permission profile before applying it.")
        rules = agent_rules
        if self.permission_rules is not None:
            rules = resolve_rule_set(
                normalize_permission_rules(self.permission_rules),
                agent_rules if agent_rules is not None else PERMISSION_PRESETS["full_access"],
            )
        if rules is None or not self.permission_grants:
            return rules
        added = [
            rule
            for rule in normalize_session_grants(self.permission_grants)
            if rule not in (rules.allow or ())
        ]
        return replace(rules, allow=(*(rules.allow or ()), *added))

    @property
    def changes_permission_rules(self) -> bool:
        """Whether :meth:`rules_over` can differ from the Agent's rules."""
        return (
            self.permission_rules is not None
            or self.permission_profile is not None
            or bool(self.permission_grants)
        )

    @property
    def grants_full_access(self) -> bool:
        """Whether the Session's rule set sets every part and restricts nothing.

        Such a set lifts the Agent's rules whatever they are (the Full access
        preset); a partial set that restricts nothing keeps the Agent's other parts.
        """
        if self.permission_rules is None:
            return False
        rules = normalize_permission_rules(self.permission_rules)
        return not rules.restricts and all(
            getattr(rules, part) is not None for part in PERMISSION_RULE_PARTS
        )

    def with_ceiling(self, added: PermissionCeiling | None) -> AgentOverrides:
        """These overrides with *added* joined into the ceiling, which never widens."""
        joined = join_ceilings(self.ceiling(), added)
        if joined is None:
            return self
        return replace(self, permission_ceiling=joined.to_ceiling_dict())

    @property
    def inherits_access(self) -> bool:
        if self.permission_profile is not None:
            return False
        if self.permission_rules is None:
            return True
        own = normalize_permission_rules(self.permission_rules)
        return any(getattr(own, part) is None for part in PERMISSION_RULE_PARTS)

    def capture_access(self, agent: RuntimeAgent) -> AgentOverrides:
        """Keep the selected profile by name, or the complete unnamed starting rules."""
        if not self.inherits_access:
            return self
        # Built-in and owner-managed participants get their policy from their owner.
        if getattr(agent, "builtin", None) or hasattr(agent, "extension_rules"):
            return self
        if self.permission_rules is not None:
            own = normalize_permission_rules(self.permission_rules)
            full = PERMISSION_PRESETS["full_access"]
            complete = resolve_rule_set(own, agent.permission_rules, full) or full
            return replace(self, permission_rules=permission_rules_to_dict(complete))
        profile = getattr(agent, "permission_profile", None)
        if profile is not None:
            return replace(self, permission_profile=profile)
        rules = resolve_rule_set(agent.permission_rules, PERMISSION_PRESETS["full_access"])
        if rules is None:
            return replace(self, permission_profile="full_access")
        if rules == BUILTIN_PERMISSION_PROFILES["restricted"]:
            return replace(self, permission_profile="restricted")
        return replace(self, permission_rules=permission_rules_to_dict(rules))

    def capture(self, agent: RuntimeAgent) -> AgentOverrides:
        """Keep this Session's Model and effort independently of later Agent edits."""
        return replace(
            self,
            model=self.model or agent.model or None,
            thinking_effort=self.thinking_effort or agent.thinking_effort or None,
        )

    @property
    def is_empty(self) -> bool:
        """Return whether this value replaces no Agent setting and carries no ceiling."""
        return (
            self.permission_ceiling is None
            and self.permission_rules is None
            and self.permission_profile is None
            and not self.permission_grants
            and not self.read_folders
            and self.refuse_approvals is None
            and all(getattr(self, name) is None for name in AGENT_OVERRIDE_FIELDS)
        )

    def as_dict(self) -> dict[str, Any]:
        """Return only the replaced settings as stored, keyed by field name.

        The permission fields stay out: they
        replace no plain Agent field, and :meth:`session_metadata` stores them.
        """
        return {
            name: getattr(self, name)
            for name in AGENT_OVERRIDE_FIELDS
            if getattr(self, name) is not None
        }

    def agent_changes(self) -> dict[str, Any]:
        """Return the runtime Agent fields these overrides replace, keyed by field name."""
        return self.as_dict()

    def session_metadata(self) -> dict[str, Any]:
        """Return the Session metadata that stores these overrides (empty for none)."""
        if self.is_empty:
            return {}
        stored = self.as_dict()
        if self.permission_ceiling is not None:
            stored["permission_ceiling"] = dict(self.permission_ceiling)
        if self.permission_rules is not None:
            stored["permission_rules"] = dict(self.permission_rules)
        if self.permission_profile is not None:
            stored["permission_profile"] = self.permission_profile
        if self.permission_grants:
            stored["permission_grants"] = list(self.permission_grants)
        if self.read_folders:
            stored["read_folders"] = {key: list(paths) for key, paths in self.read_folders.items()}
        if self.refuse_approvals is not None:
            stored["refuse_approvals"] = self.refuse_approvals
        return {AGENT_OVERRIDES_META_KEY: stored}


@dataclass(frozen=True)
class ConfigAgent:
    """A run-time agent synthesized from a scanned project profile + a model.

    Field set mirrors the store :class:`Agent` so it satisfies
    :class:`RuntimeAgent`; the values come from the :class:`AgentProfile` profile
    (verbatim ``body`` becomes the system prompt later) plus the model resolved
    through the chain and the project-derived ``tool_access``/``allowed_skills``.
    It carries the scanned ``body`` and
    ``source_path`` so the prompt builder (a later task) can insert the body
    verbatim and so callers can point at the source repo file.
    """

    id: str
    name: str
    model: str
    temperature: float | None
    tool_access: ToolAccess
    allowed_skills: list[str]
    tools: dict[str, Any]
    body: str
    source_path: Path
    source: str
    # Resolved through the chain (agent → project default → global default);
    # ``temperature`` and ``top_p`` carry the first tier that delivered (or
    # ``None`` for the Provider default), while ``thinking_effort`` falls back
    # to the shipped default level.
    project_id: str | None = None
    top_p: float | None = None
    thinking_effort: str | None = None
    fallback_models: list[str] = field(default_factory=lambda: list(_CONFIG_AGENT_FALLBACK_MODELS))
    workspace: str = _CONFIG_AGENT_WORKSPACE
    root_project_id: str | None = None
    memory_prompt_mode: MemoryPromptMode = _CONFIG_AGENT_MEMORY_MODE
    project_memory_enabled: bool = True
    custom_system_prompt_enabled: bool = _CONFIG_AGENT_CUSTOM_PROMPT_ENABLED
    current_session_id: str = ""
    created_at: str = _CONFIG_AGENT_TIMESTAMP
    updated_at: str = _CONFIG_AGENT_TIMESTAMP
    compaction_policy: dict[str, Any] | None = None
    # On-demand Tools from the Project's override; ``None`` leaves them off.
    tool_loading: dict[str, Any] | None = None
    # Permission Rules resolved per part: the vBot override, then the repository
    # translation, then ``defaults.agent.permission_rules``; ``None`` is full access.
    permission_rules: PermissionRules | None = None
    permission_profile: str | None = None
    # The profile, the repository files its rules come from (``AgentProfile.rule_files``)
    # and where a definition could replace the profile (``definition_locations``).
    rule_files: tuple[Path, ...] = ()
    preload_skills: tuple[str, ...] = ()
    model_inherit: bool = False

    @property
    def permission_ceiling(self) -> PermissionCeiling | None:
        """A Team member carries no ceiling of its own."""
        return None


class AgentResolutionError(ValueError):
    """An agent could not be resolved into a runnable runtime agent.

    Expected (handled-locally) failure: an unknown project/agent, or a config
    agent whose model chain fell all the way through (no usable model). It is a
    clear "cannot run" signal, never a silent degrade. A missing Agent or
    Project raises one of the precise subclasses below, so accessors can report
    the missing resource without parsing the message.
    """


class ResolutionAgentNotFoundError(AgentResolutionError):
    """The addressed Agent does not exist.

    No stored Identity Agent has exactly this id, or the Project Team (and its
    freshly read repository source) has no member with exactly this id.
    """


class ResolutionProjectNotFoundError(AgentResolutionError):
    """The addressed Project has no Anchor with exactly this id."""


# A Session keeps the Project it was created with; it never moves to another one.
WORKING_PROJECT_MISSING_MESSAGE = (
    "This Session works in Project {project_id}, which no longer exists. "
    "Restore the Project to continue this Session, or start a new Session."
)


class WorkingProjectMissingError(AgentResolutionError):
    """The Project a Session works in no longer exists, so the Session cannot run.

    The Session stays readable; it runs again once the Project is restored.
    """

    def __init__(self, project_id: str) -> None:
        super().__init__(WORKING_PROJECT_MISSING_MESSAGE.format(project_id=project_id))
        self.project_id = project_id


class GlobalAgentDefaultsProvider(Protocol):
    """Returns the instance-wide ``defaults.agent`` map (model, temperature, …).

    One seam for the whole global tier of the resolution chains: the resolver
    reads ``model`` / ``temperature`` / ``thinking_effort`` out of the returned
    mapping. Missing keys mean "no global default" for that field. An empty map is
    a valid answer (nothing configured globally)."""

    def __call__(self) -> Mapping[str, Any]: ...


class ProjectSkillNamesProvider(Protocol):
    """Returns the names of a project's own scanned skills, by project id.

    The skill-side counterpart to the model/credential probes: it lets the resolver
    compute a config agent's effective skills without importing ``core.runtime`` or
    the skills module. The runtime wires it to its cached project-skill scan; an
    unknown project yields an empty set (the agent then has only its opted-in
    bundled skills)."""

    def __call__(self, project_id: str) -> frozenset[str]: ...
