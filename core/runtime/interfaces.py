"""Protocol interfaces for the vBot runtime.

Defines typing.Protocol contracts that enable constructor-injection
and testability without dragging in concrete implementations.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from core.providers.accounts import Account, ConnectionRef, ProviderAccount

if TYPE_CHECKING:
    from core.agents.agents import AgentStore
    from core.automation.references import AutomationReferences
    from core.chat import ChatLoop
    from core.computers import ComputerRegistry
    from core.extensions import ExtensionRegistry
    from core.models.models import ModelRegistry
    from core.projects import AgentResolver, ProjectStore
    from core.prompts import SystemPromptManager
    from core.providers.adapter import ProviderAdapter
    from core.providers.providers import ProviderRegistry
    from core.runs import ChatRunManager
    from core.sessions import ChatSessionManager
    from core.skills.skills import SkillMetadata, SkillRegistry
    from core.storage import StorageManager
    from core.tools.command_manager import CommandManager
    from core.tools.file_state import FileReadState
    from core.tools.terminal_manager import TerminalManager
    from core.tools.tools import ToolRegistry


class LoggerProtocol(Protocol):
    """Protocol for any logger-like object.

    Any object with these three methods satisfies the contract,
    whether it is a standard ``logging.Logger``, a mock, or a
    custom implementation.
    """

    def info(self, msg: str, *args: Any) -> None:
        """Log an informational message."""
        ...

    def error(self, msg: str, *args: Any) -> None:
        """Log an error message."""
        ...

    def debug(self, msg: str, *args: Any) -> None:
        """Log a debug message."""
        ...

    def warning(self, msg: str, *args: Any) -> None:
        """Log a warning message."""
        ...


class ConfigProtocol(Protocol):
    """Protocol for any configuration provider.

    Any object with a ``get(key, default)`` method satisfies the
    contract.
    """

    def get(self, key: str, default: Any = None) -> Any:
        """Return the value for *key*, or *default* if not found."""
        ...


class ProviderCredentialResolverProtocol(Protocol):
    """Protocol for centralized provider credential access."""

    def snapshot_connection_settings(
        self, overrides: Mapping[str, bool] | None = None
    ) -> ProviderCredentialResolverProtocol:
        """Resolve a sweep of Connections against one read of their Settings."""
        ...

    def reload_fallback_credentials(self, fallback_credentials: Mapping[str, str]) -> None:
        """Replace the data-dir credential snapshot while preserving resolver identity."""
        ...

    def has_credentials(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether *provider_id* or *connection_id* has a non-empty credential."""
        ...

    def is_connection_enabled(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether the connection (or any of the provider's) is enabled."""
        ...

    def is_connection_added(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether the connection (or any of the provider's) was explicitly added."""
        ...

    def is_usable(self, provider_id: str, connection_id: str | None = None) -> bool:
        """Return whether the connection (or any of the provider's) is enabled AND credentialed."""
        ...

    def get_credentials(self, provider_id: str, connection_id: str | None = None) -> str:
        """Return the credential value for *provider_id* or *connection_id*."""
        ...

    def list_accounts(self, provider_id: str, local_connection_id: str) -> list[ProviderAccount]:
        """Return the connection's accounts, default first then sorted."""
        ...

    def account_usage_fingerprint(
        self,
        account: Account,
        *,
        used_token: str | None = None,
        used_chatgpt_account_id: str | None = None,
    ) -> str | None:
        """Identify the login and route for a usage measurement without a Provider call."""
        ...

    def resolve_account_id(
        self,
        provider_id: str,
        local_connection_id: str,
        account_id: str | None = None,
    ) -> str:
        """Resolve an explicit or implicit account id to a usable account."""
        ...


class RuntimeServices(Protocol):
    """Service surface of a started runtime, as consumed by core modules.

    Mirrors the service accessors :class:`core.runtime.runtime.Runtime`
    exposes after ``start()``. Modules that genuinely coordinate across the
    whole Runtime (for example Sub-Agent coordination) type their parameter
    with this protocol and access services directly. ChatLoop instead owns an
    explicit dependency contract and a Run-local execution context. A missing
    attribute here is a wiring bug, not a silently disabled feature.
    """

    @property
    def agents(self) -> AgentStore:
        """Persisted agent store."""
        ...

    @property
    def providers(self) -> ProviderRegistry:
        """Provider config registry."""
        ...

    @property
    def models(self) -> ModelRegistry:
        """Model catalog registry."""
        ...

    @property
    def provider_credentials(self) -> ProviderCredentialResolverProtocol:
        """Central provider credential resolution."""
        ...

    @property
    def storage(self) -> StorageManager:
        """Data-directory, settings, and prompt-fragment storage."""
        ...

    @property
    def chat_sessions(self) -> ChatSessionManager:
        """Persisted chat session manager."""
        ...

    @property
    def projects(self) -> ProjectStore:
        """Persisted project anchor store (cwd, default agent/model, sessions)."""
        ...

    @property
    def agent_resolver(self) -> AgentResolver:
        """Uniform ``(project_id | None, agent_id)`` → runtime-agent resolution."""
        ...

    @property
    def chat_run_manager(self) -> ChatRunManager:
        """Shared run lifecycle manager and busy-session queue."""
        ...

    @property
    def automation_references(self) -> AutomationReferences:
        """Reference checks and the shared Agent lifecycle serialization lock."""
        ...

    @property
    def tools(self) -> ToolRegistry:
        """Runtime tool registry."""
        ...

    @property
    def skills(self) -> SkillRegistry:
        """Loaded skill metadata registry (the global/identity pool)."""
        ...

    def skills_for(
        self, project_id: str | None, identity_agent_id: str | None = None
    ) -> SkillRegistry:
        """Return the skill registry for a run, scoped to its project and agent.

        ``project_id``/``identity_agent_id`` both ``None`` returns the global
        registry (identity runs, unchanged); a set ``project_id`` returns the
        project's merged registry (its own source format's skill directory first, then the
        bundled pool); an ``identity_agent_id`` layers its private Skills on top and
        marks both those and the Project's effective Skills as allowed for the scoped
        context. Callers pass the run's agent id here **only for identity runs** — a
        config-agent run passes ``None``, so a project-local team slug can never pull
        a same-named identity agent's private skills past the project skill whitelist.
        The single seam every run-time skill consumer resolves through.
        """
        ...

    def refresh_skills_for(
        self, project_id: str | None, identity_agent_id: str | None = None
    ) -> SkillRegistry:
        """Rescan Skill sources and return a fresh scoped registry."""
        ...

    def project_skill_names(self, project_id: str | None) -> frozenset[str]:
        """Return the names of a project's own scanned skills (empty for ``None``)."""
        ...

    def project_own_skills(self, project_id: str) -> list[SkillMetadata]:
        """Return a Project's own scanned skills for explicit Project Context."""
        ...

    def project_context_skills(
        self,
        project_id: str,
        identity_agent_id: str | None = None,
        allowed_skills: Sequence[str] | None = None,
        skill_ceiling: frozenset[str] | None = None,
    ) -> list[SkillMetadata]:
        """Return the Project's granted Skills as they resolve for the calling Agent."""
        ...

    @property
    def extensions(self) -> ExtensionRegistry | None:
        """Loaded extension hooks, or ``None`` when none are loaded."""
        ...

    @property
    def system_prompts(self) -> SystemPromptManager:
        """System prompt assembly."""
        ...

    @property
    def computers(self) -> ComputerRegistry:
        """Connected computers and capability request routing."""
        ...

    @property
    def terminal_manager(self) -> TerminalManager:
        """Shared Session-scoped interactive terminal lifecycle management."""
        ...

    @property
    def command_manager(self) -> CommandManager:
        """The shell's one-shot commands, in the foreground and in the background."""
        ...

    @property
    def file_read_state(self) -> FileReadState:
        """Shared per-session read-before-write guard (read and the file edit Tools)."""
        ...

    @property
    def chat_loop(self) -> ChatLoop:
        """The Runtime's Chat loop; every Model request streams."""
        ...

    def get_adapter(self, connection: ConnectionRef) -> ProviderAdapter:
        """Build a wired provider adapter for one connection."""
        ...

    def local_context_windows(self) -> Mapping[str, Any]:
        """Live local-model context-window map (Settings, overridden by served windows)."""
        ...
