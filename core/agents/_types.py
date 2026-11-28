"""Identity Agent records and domain errors."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from core.agents.app_chats import APP_CHAT_PROFILES, AppChatBuiltin, app_chat_profile
from core.memory import (
    DEFAULT_MEMORY_PROMPT_MODE,
    MemoryPromptMode,
)
from core.permissions import PermissionCeiling, PermissionRules
from core.tools.availability import (
    ToolAccess,
)
from core.utils.timestamps import parse_timestamp

DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED = False
# Librarian passes curate an Agent's own Skills unless its switch is off.
DEFAULT_LIBRARIAN_ENABLED = True

# The built-in Agents vBot creates itself. ``agent.json`` marks one with
# ``builtin``; the mark is valid only on its reserved id.
type BuiltinAgent = Literal["librarian", "live_voice", "live_backend"] | AppChatBuiltin
LIBRARIAN_BUILTIN: BuiltinAgent = "librarian"
# The Agents of a Live voice call: the voice Agent records the call in its
# Session, the backend Agent answers the requests the voice Model hands on.
LIVE_VOICE_BUILTIN: BuiltinAgent = "live_voice"
LIVE_BACKEND_BUILTIN: BuiltinAgent = "live_backend"
LIVE_AGENT_BUILTINS: frozenset[str] = frozenset({LIVE_VOICE_BUILTIN, LIVE_BACKEND_BUILTIN})
# The Librarian curates other Agents' Skills in Sessions of its own.
LIBRARIAN_AGENT_ID = "librarian"
LIBRARIAN_AGENT_NAME = "Librarian"
LIVE_VOICE_AGENT_ID = "live-voice"
LIVE_BACKEND_AGENT_ID = "live-backend"
# Each built-in Agent's reserved id and name, in creation order.
BUILTIN_AGENT_IDS: dict[BuiltinAgent, str] = {
    LIBRARIAN_BUILTIN: LIBRARIAN_AGENT_ID,
    LIVE_VOICE_BUILTIN: LIVE_VOICE_AGENT_ID,
    LIVE_BACKEND_BUILTIN: LIVE_BACKEND_AGENT_ID,
    **{profile.builtin: profile.agent_id for profile in APP_CHAT_PROFILES.values()},
}
BUILTIN_AGENT_NAMES: dict[BuiltinAgent, str] = {
    LIBRARIAN_BUILTIN: LIBRARIAN_AGENT_NAME,
    LIVE_VOICE_BUILTIN: "Live voice",
    LIVE_BACKEND_BUILTIN: "Live backend",
    **{profile.builtin: profile.name for profile in APP_CHAT_PROFILES.values()},
}
BUILTIN_AGENTS: frozenset[str] = frozenset(BUILTIN_AGENT_IDS)
# The Librarian's whole Tool set; nothing widens it.
LIBRARIAN_TOOLS = ("skill", "skill_manage")
# Why a built-in Agent is unavailable: no Agent has its id yet, a user's Agent
# (or an unfinished rename) holds the id, or its ``agent.json`` cannot be loaded.
BuiltinAgentProblem = Literal["missing", "agent_id_taken", "invalid_config"]
LibrarianProblem = BuiltinAgentProblem
# Session metadata binding a Session of the Librarian to the Agent whose Skills
# it maintains, its Skill subject. vBot writes it when a pass starts; a Session
# without it works on the Librarian's own Skills.
SKILL_AGENT_ID_KEY = "skill_agent_id"
# The immutable creation timestamp distinguishes the subject from a reused Agent id.
SKILL_AGENT_CREATED_AT_KEY = "skill_agent_created_at"


class AgentError(ValueError):
    """Base error for expected agent lifecycle failures."""


class AgentAlreadyExistsError(AgentError):
    """Raised when creating an agent whose ID already exists."""


class AgentNotFoundError(AgentError):
    """Raised when an agent cannot be found."""


class AgentPlacementError(AgentError):
    """A refused placement transition, with a stable reason for accessors."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class AgentPlacement:
    """A hidden Identity Agent's placement and private owner incarnation proof."""

    kind: Literal["helper", "private"]
    owner_id: str | None = None
    owner_binding: str | None = None


class AgentReferencedError(AgentError):
    """Raised when a rename or a new Agent takes an Agent id that references still name.

    ``references`` names each one as ``<kind>:<id>``, such as ``channel:tg-main``,
    ``cron:<job id>``, ``secret:<name>`` or ``archive:<entry id>`` (an archive
    entry holding Sessions of an earlier Agent of that id, which a rename would
    take over). A new Agent is refused only for Agent Secret grants, which an
    archived Agent of that id keeps for its restore.
    """

    def __init__(self, agent_id: str, references: Iterable[str], *, creating: bool = False) -> None:
        self.agent_id = agent_id
        self.references = tuple(sorted(references))
        if creating:
            message = (
                f"Cannot create Agent {agent_id}: Agent Secrets still grant access to "
                f"that id ({', '.join(self.references)}), usually because an archived "
                f"Agent {agent_id} keeps them for its restore. Restore that Agent, or "
                "remove these grants under Settings -> Secrets first"
            )
        else:
            message = (
                f"Cannot rename an Agent to {agent_id} while {', '.join(self.references)} "
                "still reference it; change or remove these references first"
            )
            if any(reference.startswith("archive:") for reference in self.references):
                message += (
                    f". The archive entries hold Sessions of an earlier Agent {agent_id}: "
                    "delete them permanently, or choose another id"
                )
        super().__init__(message)


class InvalidAgentIdError(AgentError):
    """Raised when an agent ID is unsafe for filesystem use."""


class BuiltinAgentError(AgentError):
    """Raised when an operation would rename, delete or reconfigure a built-in Agent."""


class InvalidAgentOrderError(AgentError):
    """Raised when a requested Identity Agent order is malformed."""


class AgentOrderConflictError(AgentError):
    """Raised when a reorder was based on stale roster or revision state."""

    def __init__(self, message: str, *, current_revision: int) -> None:
        super().__init__(message)
        self.current_revision = current_revision


@dataclass(frozen=True)
class ScopedDelegationBinding:
    """Proofs required by both the Identity Agent and its Session owner for a target.

    A wildcard admits a Chat Agent without a proof. A Helper needs an explicit
    entry on both sides. None means at least one side never granted that Helper.
    """

    chat: tuple[str | int, ...]
    helper: tuple[str | int, ...] | None


type RuntimeDelegationBinding = str | int | ScopedDelegationBinding


def runtime_delegation_bindings(agent: Any) -> Mapping[str, RuntimeDelegationBinding]:
    scoped = getattr(agent, "scoped_delegation_bindings", None)
    return scoped if scoped is not None else getattr(agent, "delegation_bindings", {})


@dataclass(frozen=True)
class Agent:
    """Persisted agent configuration stored in ``agent.json``."""

    id: str
    name: str
    model: str
    fallback_models: list[str]
    workspace: str
    temperature: float | None
    thinking_effort: str | None
    tool_access: ToolAccess
    allowed_skills: list[str]
    created_at: str
    updated_at: str
    tools: dict[str, Any] = field(default_factory=dict)
    # Private identity proof for explicit bare delegation targets. A timestamp
    # binds an existing incarnation; an integer waits at its retirement cursor.
    delegation_bindings: dict[str, str | int] = field(default_factory=dict)
    # Skill names removed from what ``allowed_skills`` grants. Never hides the Agent's
    # own private Skills or the active Project's Skills.
    excluded_skills: list[str] = field(default_factory=list)
    # Shell lines a new Session in the Agent's Workspace runs before its first Model
    # request (``core.utils.context_commands``); written only when set.
    context_commands: list[str] = field(default_factory=list)
    # Nucleus sampling; ``None`` leaves it to the Provider (written only when set).
    top_p: float | None = None
    root_project_id: str | None = None
    current_session_id: str = ""
    custom_system_prompt_enabled: bool = DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED
    memory_prompt_mode: MemoryPromptMode = DEFAULT_MEMORY_PROMPT_MODE
    project_memory_enabled: bool = True
    compaction_policy: dict[str, Any] | None = None
    # On-demand Tools (``core.tools.on_demand``): ``None`` leaves them off.
    tool_loading: dict[str, Any] | None = None
    # Permission Rules (``core.permissions``); ``None`` sets no part, so the
    # Agent inherits ``defaults.agent.permission_rules`` or has full access.
    permission_rules: PermissionRules | None = None
    # Operator-selected name. The resolver reads its current rules for each Run.
    permission_profile: str | None = None
    # Whether Librarian passes curate this Agent's own Skills; ``librarian.enabled``
    # still switches scheduled passes off for every Agent.
    librarian_enabled: bool = DEFAULT_LIBRARIAN_ENABLED
    # Which built-in Agent this is, ``None`` for an Agent of the user. A built-in
    # Agent is left out of the roster and keeps fixed capabilities.
    builtin: BuiltinAgent | None = None
    # Never persisted: the Agent whose Skills this Agent works on, set only on the
    # Librarian as one of its bound Sessions runs it (``SKILL_AGENT_ID_KEY``).
    skill_agent_id: str | None = None
    # Never persisted: which of ``INHERITABLE_AGENT_FIELDS`` the Agent leaves to
    # ``defaults.agent``. Its stored value of such a field is a stand-in; the Agent
    # store's baked reads carry the current default instead.
    inherits: frozenset[str] = frozenset()
    # What the Agent is for, in one short line the user writes; Sub-Agent catalogs
    # show it so other Agents pick it only for fitting work (written only when set).
    description: str = ""
    placement: AgentPlacement | None = None
    # Trusted Extension that created and may configure this exact identity.
    extension_owner: str | None = None
    extension_creation_request: dict[str, str] | None = None
    # Older documents can lack a timestamp. Their display fallback is not proof
    # that this identity is the one named by an existing membership.
    creation_time_persisted: bool = field(default=True, repr=False, compare=False)

    @property
    def incarnation(self) -> str | None:
        if not self.creation_time_persisted:
            return None
        try:
            parse_timestamp(self.created_at)
        except TypeError, ValueError:
            return None
        return self.created_at

    @property
    def bundled_prompt(self) -> bool:
        """Whether this identity uses code-selected, packaged prompt blocks."""
        return app_chat_profile(self) is not None

    @property
    def instructions(self) -> str:
        profile = app_chat_profile(self)
        return profile.role if profile else ""

    @property
    def prompt_blocks(self) -> Sequence[str] | None:
        profile = app_chat_profile(self)
        return profile.prompt_blocks if profile else None

    @property
    def permission_ceiling(self) -> PermissionCeiling | None:
        """An Identity Agent carries no ceiling; a Session's ceiling is in its overrides."""
        return None

    @property
    def rule_files(self) -> tuple[Path, ...]:
        """Its rules live in ``agent.json``, which the Run's boundary protects itself."""
        return ()


def is_builtin_agent(agent: object) -> bool:
    """Whether ``agent`` (any resolved Agent) is one of vBot's built-in Agents."""
    return getattr(agent, "builtin", None) is not None


def is_librarian(agent: object) -> bool:
    """Whether ``agent`` (any resolved Agent) is the built-in Librarian."""
    return getattr(agent, "builtin", None) == LIBRARIAN_BUILTIN


def is_live_agent(agent: object) -> bool:
    """Whether ``agent`` (any resolved Agent) is one of the built-in Agents of a Live call."""
    return getattr(agent, "builtin", None) in LIVE_AGENT_BUILTINS


def librarian_problem_message(problem: LibrarianProblem) -> str:
    """Say why the Librarian is unavailable and what the user can do about it."""
    if problem == "agent_id_taken":
        return (
            f"The Librarian is unavailable: one of your Agents uses its id {LIBRARIAN_AGENT_ID}. "
            f"Rename that Agent (vbot agent rename {LIBRARIAN_AGENT_ID} <new-id>) and restart "
            "vBot to create the Librarian."
        )
    if problem == "invalid_config":
        return (
            f"The Librarian is unavailable: agents/{LIBRARIAN_AGENT_ID}/agent.json cannot be "
            "loaded. Fix that file (vbot doctor config names the problem) and restart vBot."
        )
    return "The Librarian is unavailable: it does not exist yet. Restart vBot to create it."


def skill_subject_id(agent: Any) -> str:
    """Return the id of the Agent whose Skills ``agent`` (any resolved Agent) works on.

    That is the subject of a Librarian Session, otherwise the Agent itself.
    """
    subject = getattr(agent, "skill_agent_id", None)
    return subject if isinstance(subject, str) and subject else str(agent.id)


@dataclass(frozen=True)
class AgentListResult:
    """The canonical Identity Agent roster and its persisted order revision."""

    agents: tuple[Agent, ...]
    order_revision: int
    order_changed: bool = False
    # Each listed Agent's persisted values by id, as ``AgentStore.get_raw``
    # returns them, so a caller that needs both views reads no file again.
    persisted: Mapping[str, Agent] = field(default_factory=dict)
    # A personal listing resolves placements during its scan. A Private Agent's
    # verified owner may live outside the returned roster.
    placements: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    # A partial listing can be shown, but cannot establish absence for a mutation.
    complete: bool = True

    def require_complete(self) -> AgentListResult:
        if not self.complete:
            raise AgentError("The Agent roster is incomplete. Retry when all Agents are readable.")
        return self


@dataclass(frozen=True)
class _AgentOrderDocument:
    """Validated collection metadata stored once for the whole Agent roster."""

    agent_ids: tuple[str, ...]
    revision: int


@dataclass(frozen=True)
class AgentUpdateResult:
    """An Agent update plus non-persisted Workspace relocation metadata."""

    agent: Agent
    copied_files: tuple[str, ...] = ()
    backed_up_files: tuple[str, ...] = ()
    backup_dir: str | None = None
    created_files: tuple[str, ...] = field(default=(), repr=False)
    destination: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AgentRename:
    """One pending Identity Agent rename, recorded in ``agents/rename-pending.json``.

    The record names the direction still to reach: ``source_id`` is replaced by
    ``target_id`` everywhere. A failed rename reverses the record in place, so
    ``rollback`` marks a record that now leads back to the original id.
    ``staging_name`` is the sibling directory a case-only rename passes through.
    """

    source_id: str
    target_id: str
    staging_name: str | None = None
    rollback: bool = False
    channel_reply_keys: tuple[tuple[str, str], ...] = ()

    @property
    def old_id(self) -> str:
        """The id the Agent had before the rename started."""
        return self.target_id if self.rollback else self.source_id

    @property
    def new_id(self) -> str:
        """The id the rename set out to give the Agent."""
        return self.source_id if self.rollback else self.target_id

    def reversed(self) -> AgentRename:
        """Return the record that leads back to ``source_id``."""
        return AgentRename(
            source_id=self.target_id,
            target_id=self.source_id,
            staging_name=self.staging_name,
            rollback=not self.rollback,
            channel_reply_keys=self.channel_reply_keys,
        )


@dataclass(frozen=True)
class AgentRenameResult:
    """The Agent-owned half of a pending rename, applied and still recorded.

    ``session_ids`` are the live Sessions that moved to the new id,
    ``policy_agent_ids`` the Agents whose delegation allow-list changed and
    ``session_link_count`` the Sub-Agent parent links that now name it.
    """

    rename: AgentRename
    agent: Agent
    session_ids: tuple[str, ...] = ()
    policy_agent_ids: tuple[str, ...] = ()
    session_link_count: int = 0


@dataclass(frozen=True)
class ArchivedAgent:
    """An Identity Agent whose files just moved into an archive payload.

    ``roster_index`` is its position in the roster, ``workspace`` its stored
    Workspace path (data-dir relative when inside the data directory) and
    ``workspace_external`` whether that Workspace lies outside the Agent's own
    directory, where an archive leaves it in place.
    """

    agent: Agent
    roster_index: int | None
    workspace: str
    workspace_external: bool


@dataclass(frozen=True)
class ArchivedAgentPayload:
    """What an archived Agent payload holds, read without side effects.

    ``problem`` names why it cannot be restored: ``payload_missing``,
    ``payload_invalid``, ``older_format`` or ``newer_format``; ``agent`` is then
    ``None``.
    """

    agent: Agent | None
    problem: str | None = None
