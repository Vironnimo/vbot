"""Identity Agent catalog, Session coordination and compensated mutations."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import RLock
from typing import Any

from core.agents import _archive, _current_session, _delegation, _placement
from core.agents import _workspace as workspace_ops
from core.agents._builtins import BuiltinAgents
from core.agents._config import (
    DEFAULT_ALLOWED_ITEMS,
    DEFAULT_FALLBACK_MODELS,
    DEFAULT_MODEL,
    DEFAULT_TEMPERATURE,
    DEFAULT_THINKING_EFFORT,
    _agent_document,
    _agent_from_dict,
    _apply_defaults,
    _validate_agent_id,
    _validate_new_agent_id,
    normalize_agent_tools,
)
from core.agents._config_schema import (
    AGENT_FORMAT,
    _validated_agent_data,
    load_validated_agent_json,
    validate_agent_data,
    validate_agent_file,
    validate_agent_order_data,
    validate_agent_order_file,
    validate_agent_rename_data,
    validate_agent_rename_file,
)
from core.agents._mutations import AgentMutations
from core.agents._rename import AgentRenames
from core.agents._roster import AgentRoster
from core.agents._soul import SoulConflictError, SoulFile, SoulFileError, read_soul, write_soul
from core.agents._types import (
    BUILTIN_AGENT_IDS,
    BUILTIN_AGENT_NAMES,
    DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED,
    DEFAULT_LIBRARIAN_ENABLED,
    LIBRARIAN_AGENT_ID,
    LIBRARIAN_AGENT_NAME,
    LIBRARIAN_TOOLS,
    LIVE_BACKEND_AGENT_ID,
    LIVE_BACKEND_BUILTIN,
    LIVE_VOICE_AGENT_ID,
    LIVE_VOICE_BUILTIN,
    SKILL_AGENT_CREATED_AT_KEY,
    SKILL_AGENT_ID_KEY,
    Agent,
    AgentAlreadyExistsError,
    AgentError,
    AgentListResult,
    AgentNotFoundError,
    AgentOrderConflictError,
    AgentPlacement,
    AgentPlacementError,
    AgentReferencedError,
    AgentRename,
    AgentRenameResult,
    AgentUpdateResult,
    ArchivedAgent,
    ArchivedAgentPayload,
    BuiltinAgent,
    BuiltinAgentError,
    BuiltinAgentProblem,
    InvalidAgentIdError,
    InvalidAgentOrderError,
    LibrarianProblem,
    RuntimeDelegationBinding,
    is_builtin_agent,
    is_librarian,
    is_live_agent,
    librarian_problem_message,
    skill_subject_id,
)
from core.agents._workspace import (
    WORKSPACE_IDENTITY_FILES,
    WORKSPACE_TEMPLATE_FILES,
    _is_missing_workspace,
    _workspace_for_storage,
    default_workspace_dir,
)
from core.config_validation import ValidatedConfigFiles
from core.database import MemberFrozenError, SnapshotBarrier
from core.json_documents import JsonDocumentWriteError, document_change, write_json_document
from core.memory import DEFAULT_MEMORY_PROMPT_MODE, MemoryPromptMode
from core.permissions import PermissionRules
from core.sessions import ChatSessionManager
from core.settings import AgentDefaults, is_valid_agent_id
from core.tools.availability import ToolAccess
from core.utils.ids import has_id_entry
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp

__all__ = [
    "Agent",
    "AgentAlreadyExistsError",
    "AgentError",
    "AgentListResult",
    "AgentNotFoundError",
    "AgentOrderConflictError",
    "AgentPlacement",
    "AgentPlacementError",
    "AgentReferencedError",
    "AgentRename",
    "AgentRenameResult",
    "AgentStore",
    "AgentUpdateResult",
    "ArchivedAgent",
    "ArchivedAgentPayload",
    "BUILTIN_AGENT_IDS",
    "BUILTIN_AGENT_NAMES",
    "BuiltinAgentError",
    "BuiltinAgentProblem",
    "DEFAULT_ALLOWED_ITEMS",
    "DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED",
    "DEFAULT_FALLBACK_MODELS",
    "DEFAULT_MODEL",
    "DEFAULT_TEMPERATURE",
    "DEFAULT_THINKING_EFFORT",
    "InvalidAgentIdError",
    "InvalidAgentOrderError",
    "LIBRARIAN_AGENT_ID",
    "LIBRARIAN_AGENT_NAME",
    "LIBRARIAN_TOOLS",
    "LIVE_BACKEND_AGENT_ID",
    "LIVE_BACKEND_BUILTIN",
    "LIVE_VOICE_AGENT_ID",
    "LIVE_VOICE_BUILTIN",
    "LibrarianProblem",
    "SKILL_AGENT_CREATED_AT_KEY",
    "SKILL_AGENT_ID_KEY",
    "SoulConflictError",
    "SoulFile",
    "SoulFileError",
    "WORKSPACE_IDENTITY_FILES",
    "WORKSPACE_TEMPLATE_FILES",
    "default_workspace_dir",
    "is_builtin_agent",
    "is_librarian",
    "is_live_agent",
    "librarian_problem_message",
    "load_validated_agent_json",
    "normalize_agent_tools",
    "skill_subject_id",
    "validate_agent_data",
    "validate_agent_file",
    "validate_agent_order_data",
    "validate_agent_order_file",
    "validate_agent_rename_data",
    "validate_agent_rename_file",
]


_AGENT_ORDER_FILE_NAME = "order.json"


_LOGGER = get_logger("agents")

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

_DEFAULT_TEMPLATE_DIR = _PROJECT_ROOT / "resources" / "workspace-templates"


class AgentStore:
    """CRUD store for persisted agent configs and workspaces."""

    def __init__(
        self,
        data_dir: str | Path,
        template_dir: str | Path | None = None,
        defaults_provider: Callable[[], dict[str, Any]] | None = None,
        sessions: ChatSessionManager | None = None,
        snapshot_barrier: SnapshotBarrier | None = None,
        id_references: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir).expanduser().resolve()
        # What other owners keep under an Identity Agent id that a new Agent of
        # that id would inherit: Agent Secret grants an archived Agent keeps.
        self._id_references = id_references
        self._template_dir = (
            Path(template_dir) if template_dir is not None else _DEFAULT_TEMPLATE_DIR
        )
        self._defaults_provider = defaults_provider
        self._documents = ValidatedConfigFiles()
        self._sessions = sessions
        self._owns_sessions = sessions is None
        self._reported_order_error: str | None = None
        # RPC workers can overlap reads that repair state and lifecycle updates.
        # Hold this across each complete read-modify-write, including Session
        # repair and roster revisions, rather than just the final file replace.
        # Event Loop code takes it for reads, so no thread may wait for a data
        # snapshot while holding it: a mutation admits its document change before
        # the lock (``_change``), and a read that repairs retries through that
        # admission when a snapshot is being taken (``_repairing_read``).
        self._write_lock = RLock()
        # Rename and delete change Sessions and ``agent.json`` together, and create
        # writes the Agent tree with its ``agent.json``; a data snapshot of the
        # Runtime's barrier never copies between the steps of one of them.
        self._snapshot_barrier = (
            snapshot_barrier if snapshot_barrier is not None else SnapshotBarrier()
        )
        self._renames = AgentRenames(self)
        self._roster = AgentRoster(self)
        self._builtins = BuiltinAgents(self)
        self._mutations = AgentMutations(self)

    @contextmanager
    def lifecycle_guard(self) -> Iterator[None]:
        """Keep an Agent-owned filesystem mutation together with its scope lookup.

        Other domain owners use this guard across lookup, writes and invalidation
        so rename/archive cannot detach an already-resolved private home. Callers
        must run blocking guarded work in a worker without callbacks to the loop.
        """
        with self._change():
            yield

    @contextmanager
    def incarnation_guard(self, agent_id: str, expected_incarnation: str) -> Iterator[None]:
        """Keep work addressed by a durable creation stamp on that exact Agent."""
        with self.lifecycle_guard():
            document = _validated_agent_data(self._require_agent_path(agent_id))
            if document.get("created_at") != expected_incarnation:
                raise AgentNotFoundError(f"The original Agent at {agent_id} no longer exists")
            yield

    def close(self) -> None:
        with self._write_lock:
            if self._owns_sessions and self._sessions is not None:
                self._sessions.close()
                self._sessions = None
                self._owns_sessions = False

    @property
    def data_dir(self) -> Path:
        """Root directory containing agents, workspaces, and archives."""
        return self._data_dir

    def create(
        self,
        agent_id: str,
        name: str | None = None,
        *,
        model: str = DEFAULT_MODEL,
        fallback_models: list[str] | None = None,
        workspace: str | Path | None = None,
        temperature: float | None = DEFAULT_TEMPERATURE,
        top_p: float | None = None,
        thinking_effort: str | None = DEFAULT_THINKING_EFFORT,
        memory_prompt_mode: MemoryPromptMode = DEFAULT_MEMORY_PROMPT_MODE,
        project_memory_enabled: bool | None = None,
        tool_access: ToolAccess | Mapping[str, Any] | None = None,
        allowed_skills: list[str] | None = None,
        excluded_skills: list[str] | None = None,
        tools: Mapping[str, Any] | None = None,
        custom_system_prompt_enabled: bool = DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED,
        seed_custom_prompt: Callable[[str], None] | None = None,
        compaction_policy: dict[str, Any] | None = None,
        tool_loading: Mapping[str, Any] | None = None,
        permission_rules: PermissionRules | Mapping[str, Any] | None = None,
        permission_profile: str | None = None,
        librarian_enabled: bool = DEFAULT_LIBRARIAN_ENABLED,
        description: str | None = None,
        placement: AgentPlacement | None = None,
        extension_owner: str | None = None,
        extension_creation_request: dict[str, str] | None = None,
    ) -> Agent:
        """Create and persist a new Agent and its Workspace; it has no Session yet.

        The id must be free and may not be one vBot reserves (:class:`InvalidAgentIdError`);
        an id other owners still reference is refused with :class:`AgentReferencedError`
        (:meth:`id_references`).
        When custom prompts are enabled, the supplied seeder prepares this
        Agent's scope inside the creation guard before publishing its config.
        """
        _validate_new_agent_id(agent_id)
        references = self.id_references(agent_id)
        if references:
            raise AgentReferencedError(agent_id, references, creating=True)
        return self._mutations._create(
            agent_id,
            name,
            builtin=None,
            model=model,
            fallback_models=fallback_models,
            workspace=workspace,
            temperature=temperature,
            top_p=top_p,
            thinking_effort=thinking_effort,
            memory_prompt_mode=memory_prompt_mode,
            project_memory_enabled=project_memory_enabled,
            tool_access=tool_access,
            allowed_skills=allowed_skills,
            excluded_skills=excluded_skills,
            tools=tools,
            custom_system_prompt_enabled=custom_system_prompt_enabled,
            seed_custom_prompt=seed_custom_prompt,
            compaction_policy=compaction_policy,
            tool_loading=tool_loading,
            permission_rules=permission_rules,
            permission_profile=permission_profile,
            librarian_enabled=librarian_enabled,
            description=description,
            placement=placement,
            extension_owner=extension_owner,
            extension_creation_request=extension_creation_request,
        )

    def identify(self, agent_id: str) -> Agent:
        """Read a durable incarnation, establishing missing legacy proof once."""
        from ._delegation import _stamp

        with self.lifecycle_guard():
            _stamp(self, agent_id)
            return self.get(agent_id)

    def id_references(self, agent_id: str) -> tuple[str, ...]:
        """What a new Agent named ``agent_id`` would inherit, as ``<kind>:<id>`` labels.

        Agent Secret grants (``secret:<name>``) that still name the id, usually
        kept by an archived Agent of that id for its restore; empty when the id
        is clear.
        """
        if self._id_references is None:
            return ()
        return tuple(self._id_references(agent_id))

    def get(self, agent_id: str) -> Agent:
        """Load an agent from disk by its exact id, with a verified current-Session pointer."""

        def read() -> Agent:
            agent_path = self._require_agent_path(agent_id)
            raw_agent = self._load_verified_agent(agent_path)
            return _apply_defaults(raw_agent, self._agent_defaults())

        return self._repairing_read(read)

    async def get_async(self, agent_id: str) -> Agent:
        """Event-Loop-safe :meth:`get`, run as one unit on the Session database's pool.

        The read seeds the Workspace and verifies, and may repair, the
        current-Session pointer under the store lock, so it runs where Session
        work runs. A closed Session database raises
        :class:`~core.database.DatabaseUnavailableError`.
        """
        sessions = self._sessions
        if sessions is None:
            # A standalone store (tests) opens its own Session service lazily.
            sessions = self._session_manager()
        return await sessions.run_async(self.get, agent_id)

    def get_raw(self, agent_id: str) -> Agent:
        """Seed the Workspace but keep the saved values for configuration provenance.

        This omits live defaults and leaves the current Session unverified. Use
        :meth:`get` to resolve defaults and repair a dangling selection.
        """

        def read() -> Agent:
            return self._load_seeded_agent(self._require_agent_path(agent_id))

        return self._repairing_read(read)

    def exists(self, agent_id: str) -> bool:
        """Return whether a valid identity Agent with exactly this id can be loaded.

        The probe never raises. Invalid ids, missing files, case variants of a
        stored id, malformed configs, and configs whose persisted id disagrees with
        their directory all yield ``False`` so a broken Agent is never treated as
        an available target.
        """
        return self.find(agent_id) is not None

    def find(self, agent_id: str) -> Agent | None:
        """Return the persisted config of a valid identity Agent, or ``None``.

        The same side-effect-free, never-raising probe as :meth:`exists`: it neither
        seeds the Workspace nor verifies the current-Session pointer, and it returns
        values without ``defaults.agent`` applied. Revoked unproven delegation
        grants are excluded without rewriting the file.
        """
        with self._write_lock:
            if not is_valid_agent_id(agent_id):
                return None
            try:
                agent_path = self._stored_agent_path(agent_id)
                if agent_path is None:
                    return None
                return self._read_agent_config(agent_path)
            except AgentError, OSError:
                return None

    def list(self) -> list[Agent]:
        """Enumerate non-built-in identities for runtime catalogs and lifecycle operations."""
        return self._roster.list()

    def resolve_incarnations(self, stamps: Iterable[str]) -> dict[str, str]:
        """Resolve only unique live creation stamps for comparison with recorded ids.

        Read the validated configs once, without stamping legacy records,
        seeding Workspaces or repairing Sessions. A copied stamp is ambiguous
        even when one of the Agents still has the recorded id.
        """
        return self._roster.resolve_incarnations(stamps)

    def list_with_builtins(self) -> builtins.list[Agent]:
        """Return the roster followed by the built-in Agents that are available."""
        return list(self.list_with_order(include_builtins=True).agents)

    def workspace_paths(self) -> builtins.list[str]:
        """The configured roots, including built-ins, without seeding or Session repairs."""
        return self._roster.workspace_paths()

    def builtin_agent(self, builtin: BuiltinAgent) -> Agent | None:
        """Return a built-in Agent with defaults applied, ``None`` while unavailable."""
        return self._builtins.builtin_agent(builtin)

    def builtin_problem(self, builtin: BuiltinAgent) -> BuiltinAgentProblem | None:
        """Why a built-in Agent is unavailable, ``None`` while it is available.

        ``missing``: no Agent has its id yet (startup creates it); ``agent_id_taken``:
        an Agent of the user or an unfinished rename holds the id;
        ``invalid_config``: its ``agent.json`` cannot be loaded. Never raises.
        """
        return self._builtins.builtin_problem(builtin)

    def librarian(self) -> Agent | None:
        """Return the built-in Librarian with defaults applied, ``None`` while unavailable."""
        return self._builtins.librarian()

    def librarian_problem(self) -> LibrarianProblem | None:
        """Why the built-in Librarian is unavailable (:meth:`builtin_problem`)."""
        return self._builtins.librarian_problem()

    def migrate_inherited_access(self) -> tuple[str, ...]:
        """Materialize ``tool_access`` and ``allowed_skills`` on legacy inheriting Agents."""
        return self._roster.migrate_inherited_access()

    def apply_access_defaults(
        self,
        agent_ids: Sequence[str],
        *,
        tool_access: ToolAccess | Mapping[str, Any] | None = None,
        allowed_skills: Sequence[str] | None = None,
    ) -> tuple[builtins.list[str], builtins.list[str], builtins.list[Agent]]:
        """Stamp Tool access and/or Skill selection onto personal Identity Agents."""
        return self._mutations.apply_access_defaults(
            agent_ids,
            tool_access=tool_access,
            allowed_skills=allowed_skills,
        )

    def adjust_tool_access(
        self,
        adjust: Callable[[ToolAccess], ToolAccess],
        *,
        agent_ids: Sequence[str] | None = None,
        include_extension_owned: bool = False,
    ) -> builtins.list[str]:
        """Rewrite the Tool policy of the user's Agents; return the ids that changed."""
        return self._mutations.adjust_tool_access(
            adjust, agent_ids=agent_ids, include_extension_owned=include_extension_owned
        )

    def ensure_builtin_agents(self) -> None:
        """Create each built-in Agent that is missing.

        A new built-in Agent gets a new Agent's defaults, so it runs the default
        Model until the user picks one; the Agents of a Live call start with
        their default Tools. An Agent of the user that holds a reserved id and an
        ``agent.json`` that cannot be loaded stay as they are; the warning names
        the problem.
        """
        return self._builtins.ensure_builtin_agents()

    def list_with_order(self, *, include_builtins: bool = False) -> AgentListResult:
        """Return the canonical roster plus its conflict-detection revision.

        Built-ins can be included for cross-owner checks without joining the saved order.
        A missing order document preserves the historical id order and is
        materialized on the first non-empty read. Stale ids are discarded and
        newly discovered valid Agents append at the end. A malformed order file
        never hides Agents: the roster falls back to id order and the invalid
        file remains available for ``doctor config`` diagnostics.
        """
        return self._roster.list_with_order(include_builtins=include_builtins)

    def personal_roster(self) -> AgentListResult:
        """The user's identities in their chosen order, excluding identities owned by others."""
        return self._roster.list_with_order(personal_only=True)

    def reorder(
        self,
        agent_ids: builtins.list[str],
        *,
        expected_revision: int,
    ) -> AgentListResult:
        """Atomically replace the canonical order when roster and revision match."""
        return self._roster.reorder(agent_ids, expected_revision=expected_revision)

    def ensure_bootstrap(self) -> Agent | None:
        """Create one valid bootstrap Agent when the store has none.

        Invalid Agent directories are preserved for diagnosis. If one already
        occupies ``main``, the bootstrap Agent uses the first free ``main-N`` id.
        """
        return self._builtins.ensure_bootstrap()

    def update(self, agent_id: str, **changes: Any) -> Agent:
        """Update mutable fields for an existing agent."""
        return self.update_with_metadata(agent_id, **changes).agent

    def update_with_metadata(
        self,
        agent_id: str,
        *,
        copy_workspace_identity_files: bool = False,
        require_no_permission_profile: bool = False,
        **changes: Any,
    ) -> AgentUpdateResult:
        """Update an Agent and transactionally relocate its identity files.

        The copy directive is operation input, not persisted configuration. Only
        ``SOUL.md``, ``USER.md``, and ``MEMORY.md`` can move. Sources are preserved,
        replaced destination files are backed up under the Agent's data home, and
        a failure restores every destination touched before leaving the config on
        its original Workspace.
        """
        return self._mutations.update_with_metadata(
            agent_id,
            copy_workspace_identity_files=copy_workspace_identity_files,
            require_no_permission_profile=require_no_permission_profile,
            **changes,
        )

    def restore_update(self, previous_agent: Agent, result: AgentUpdateResult) -> None:
        """Compensate a completed update during a larger coordinated operation."""
        return self._mutations.restore_update(previous_agent, result)

    def rename(
        self,
        agent_id: str,
        new_agent_id: str,
        *,
        external_references: Iterable[str] = (),
        channel_reply_keys: tuple[tuple[str, str], ...] = (),
    ) -> AgentRenameResult:
        """Rename the tree and Sessions, leaving a recovery record for other owners.

        Call finish_rename after retargeting their references, or revert_rename
        on failure. Both ids stay reserved until the record is cleared.
        """
        return self._renames.rename(
            agent_id,
            new_agent_id,
            external_references=external_references,
            channel_reply_keys=channel_reply_keys,
        )

    def revert_rename(self, rename: AgentRename) -> AgentRename:
        """Roll back the pending rename. Call finish_rename after retargeting references."""
        return self._renames.revert_rename(rename)

    def finish_rename(self, rename: AgentRename) -> None:
        """Remove the pending ``rename`` record once every reference is retargeted."""
        return self._renames.finish_rename(rename)

    def recover_rename(self) -> AgentRename | None:
        """Resume the recorded direction at startup, leaving other references to the caller.

        An incomplete recovery logs the failure and leaves its record pending.
        """
        return self._renames.recover_rename()

    def agents_rooted_in(self, project_id: str) -> builtins.list[Agent]:
        """Return Identity Agents explicitly referencing one Project."""
        roster = self.list_with_order().require_complete()
        return [
            roster.persisted[agent.id]
            for agent in roster.agents
            if agent.root_project_id == project_id
        ]

    def archive_files(self, agent_id: str, tree: Path) -> AbstractContextManager[ArchivedAgent]:
        """Move the Agent's directory to the payload ``tree`` for the caller's commit.

        Use as ``with store.archive_files(agent_id, tree) as archived:`` and commit
        the Sessions inside the body; a failing body moves the tree back. The
        store lock and a compound mutation of the snapshot barrier are held across
        the body. A Workspace outside the Agent's directory stays where it is.
        Product-level reference and Run admission guards belong to the caller.
        """
        return _archive.archive_files(self, agent_id, tree)

    def remove_delegation_grants(
        self, agent_id: str, record: Callable[[builtins.list[_archive.Grant]], None]
    ) -> tuple[str, ...]:
        """Remove an archived Agent's bare id from every delegation list, best effort.

        ``record`` receives each grant (holder id, immutable creation timestamp,
        and position) before any config is written. A qualified ``agent@project``
        entry names a Project's Team Agent and stays. Returns the ids of the Agents
        whose configs changed.
        """
        return _archive.remove_delegation_grants(self, agent_id, record)

    def inspect_archived(self, source: Path) -> ArchivedAgentPayload:
        """Read an archived Agent directory without changing it; report why it cannot return."""
        return _archive.inspect_archived(self, source)

    def restore_target_problem(self, agent_id: str) -> str | None:
        """Why an archived Agent cannot return as ``agent_id``: ``invalid_target_id``,
        ``agent_id_taken``, or ``None`` when it can."""
        return _archive.restore_target_problem(self, agent_id)

    def restore_files(
        self,
        source: Path,
        target_id: str,
        *,
        workspace: str | None,
        root_project_id: str | None,
        owner_id: str | None = None,
    ) -> AbstractContextManager[Agent]:
        """Move an archived Agent directory back as ``target_id`` for the caller's commit.

        The archived ``agent.json`` is rewritten to the target id, Workspace and
        root first; ``workspace=None`` keeps the archived Workspace. A failing body
        moves the tree back into ``source``.
        """
        return _archive.restore_files(
            self,
            source,
            target_id,
            workspace=workspace,
            root_project_id=root_project_id,
            owner_id=owner_id,
        )

    def complete_restore_files(
        self,
        target_id: str,
        *,
        source_id: str,
        expected_created_at: str | None,
        workspace: str | None,
        root_project_id: str | None,
        owner_id: str | None = None,
    ) -> None:
        """Complete an interrupted restore's config rewrite on its already moved tree.

        Uses the same rewrite as ``restore_files`` and preserves the current
        Session pointer while those Sessions are still archived.
        """
        _archive.complete_restore_files(
            self,
            target_id,
            source_id=source_id,
            expected_created_at=expected_created_at,
            workspace=workspace,
            root_project_id=root_project_id,
            owner_id=owner_id,
        )

    def delegation_grant_problem(self, grant: Mapping[str, Any]) -> str | None:
        """Why a recorded grant cannot return to its holder, without changing state.

        ``holder_missing``: no exact stored holder; ``holder_unproven``: missing
        or invalid creation stamps or an unreadable/invalid config;
        ``holder_replaced``: valid creation stamps differ. ``None`` identifies
        the original holder incarnation. Never raises or repairs its config.
        """
        return _archive.delegation_grant_problem(self, grant)

    def restore_delegation_grants(
        self, agent_id: str, grants: Iterable[Mapping[str, Any]]
    ) -> tuple[str, ...]:
        """Re-add ``agent_id`` to proven delegation lists and report failed writes for retry."""
        return _archive.restore_delegation_grants(self, agent_id, builtins.list(grants))

    def restore_roster_positions(
        self, positions: Iterable[tuple[str, int]], *, expected_revision: int
    ) -> None:
        """Restore a group's archived positions together if the roster revision still matches."""
        _archive.restore_roster_positions(self, positions, expected_revision)

    def read_soul(self, agent_id: str) -> SoulFile:
        """Return the Agent's SOUL.md from its Workspace with the revision a write must name."""

        def read() -> SoulFile:
            agent = self._load_seeded_agent(self._require_agent_path(agent_id))
            return read_soul(Path(agent.workspace))

        return self._repairing_read(read)

    def write_soul(self, agent_id: str, content: str, *, expected_revision: str) -> SoulFile:
        """Replace the Agent's SOUL.md unless it changed since ``expected_revision``.

        Raises :class:`SoulConflictError` with the current file when it did, and
        :class:`BuiltinAgentError` for a built-in Agent, whose Workspace vBot keeps.
        Held under the store lock, so a rename or archive cannot move the
        Workspace away during the write.
        """
        with self._change():
            agent = self._load_seeded_agent(self._require_agent_path(agent_id))
            if is_builtin_agent(agent):
                raise BuiltinAgentError(f"Built-in Agent {agent_id} has no editable SOUL.md")
            return write_soul(Path(agent.workspace), content, expected_revision=expected_revision)

    def reset_current_after_session_removed(
        self, agent_id: str, removed_session_id: str, *, expected_incarnation: str | None = None
    ) -> Agent:
        """Re-point an identity agent's current session after one is gone."""
        return _current_session.reset_current_after_session_removed(
            self, agent_id, removed_session_id, expected_incarnation=expected_incarnation
        )

    def configuration_revision(self, agent_id: str) -> str:
        """Fingerprint the persisted document, including old files without an update timestamp."""
        with self._write_lock:
            return sha256(self._require_agent_path(agent_id).read_bytes()).hexdigest()

    def current_session_selection(self, agent_id: str) -> tuple[str | None, str | None, str]:
        """Snapshot an Identity Agent's exact selection and persisted revision."""
        with self._write_lock:
            return _current_session.selection(
                _validated_agent_data(self._require_agent_path(agent_id))
            )

    def select_session_after_takeover(
        self, agent_id: str, session_id: str, expected_selection: tuple[str | None, str | None, str]
    ) -> bool:
        """Select a moved personal chat only if the recorded Agent revision still matches."""
        with self._change():
            agent_path = self._require_agent_path(agent_id)
            data = _validated_agent_data(agent_path)
            if _current_session.selection(data) != expected_selection:
                return False
            if not _current_session.can_be_current(self, agent_id, session_id):
                return False
            agent = self._read_agent_config(agent_path)
            self._write_agent(
                replace(agent, current_session_id=session_id, updated_at=utc_now_timestamp())
            )
            return True

    @contextmanager
    def _change(self) -> Iterator[None]:
        """Admit a change of the Agent documents, then hold the store lock.

        In this order a change that waits for a data snapshot waits without the
        lock, which Event Loop readers take.
        """
        with document_change(self._data_dir / "agents"), self._write_lock:
            yield

    def _repairing_read[Read](self, read: Callable[[], Read]) -> Read:
        """Run a read that may repair what it finds; it never waits for a snapshot under the lock.

        A repair writes without waiting (``_write_agent``): while a data snapshot
        is being taken it raises ``MemberFrozenError`` instead, and the read gives
        the lock up, waits for the snapshot and runs again. A read that repairs
        nothing never waits, so Agent resolution goes on during a snapshot.
        """
        try:
            with self._write_lock:
                return read()
        except MemberFrozenError:
            pass
        with self._change():
            return read()

    def _agent_dir(self, agent_id: str) -> Path:
        return self._data_dir / "agents" / agent_id

    def _agent_path(self, agent_id: str) -> Path:
        return self._agent_dir(agent_id) / "agent.json"

    def _stored_agent_path(self, agent_id: str) -> Path | None:
        """Return ``agent.json`` of the Agent stored under exactly ``agent_id``, or ``None``.

        Ids are exact on every platform. A case-insensitive filesystem would open
        the stored ``main`` tree for ``MAIN``; that different id names no Agent.
        """
        agent_path = self._agent_path(agent_id)
        if not has_id_entry(agent_path.parent.parent, agent_id) or not self._documents.present(
            agent_path
        ):
            return None
        return agent_path

    def _require_agent_path(self, agent_id: str) -> Path:
        """Validate ``agent_id`` and return its stored config path or raise not-found."""
        _validate_agent_id(agent_id)
        agent_path = self._stored_agent_path(agent_id)
        if agent_path is None:
            raise AgentNotFoundError(f"Agent not found: {agent_id}")
        return agent_path

    def _agent_order_path(self) -> Path:
        return self._data_dir / "agents" / _AGENT_ORDER_FILE_NAME

    def default_workspace(self, agent_id: str) -> str:
        """Return an agent's default identity home as a resolved absolute path.

        ``<data_dir>/agents/<id>/workspace/`` — the location a workspace is
        seeded to at creation and the target the WebUI "set workspace to default"
        action writes. Returned in the same ``str(Path.resolve())`` form as the
        persisted ``workspace`` field, so a caller can compare the two directly
        to tell whether an agent uses a custom identity/Memory home.
        """
        return str(self._default_workspace(agent_id).resolve())

    def _default_workspace(self, agent_id: str) -> Path:
        return default_workspace_dir(self._data_dir, agent_id)

    def _write_agent(self, agent: Agent) -> None:
        """Write one config; it never waits under the lock (see ``_repairing_read``)."""
        agent_path = self._agent_path(agent.id)
        original = agent
        agent = _delegation.for_write(agent)
        with self._write_lock, document_change(agent_path, wait=False):
            persisted = _agent_document(
                agent,
                workspace=_workspace_for_storage(agent.workspace, data_dir=self._data_dir),
            )
            try:
                write_json_document(agent_path, persisted, AGENT_FORMAT)
            except JsonDocumentWriteError as error:
                raise AgentError(str(error)) from error
        if agent.tools != original.tools:
            _LOGGER.info("Unproven delegation grants revoked (agent=%s)", agent.id)

    def resolved_placement(
        self, agent: Agent, roster: Iterable[Agent] | None = None
    ) -> dict[str, Any]:
        """Public placement without its private owner proof; a roster avoids more reads."""
        with self._write_lock:
            find = self.find if roster is None else {item.id: item for item in roster}.get
            return _placement.resolved(agent, find)

    def private_agents(
        self, owner_id: str, roster: Iterable[Agent] | None = None
    ) -> builtins.list[Agent]:
        """Return only verified Private Agents belonging to this owner."""
        with self._write_lock:
            if roster is None:
                roster = self.list_with_order().require_complete().agents
            return _placement.private_agents(owner_id, roster)

    def automatic_targets(
        self, caller_id: str, roster: Iterable[Agent] | None = None
    ) -> builtins.list[str]:
        """Private Agents of a caller's group, excluding the caller and its owner."""
        with self._write_lock:
            return _placement.automatic_targets(
                caller_id, self.list() if roster is None else roster
            )

    def placement_target_allowed(
        self,
        caller_id: str,
        target_id: str,
        *,
        listed: bool,
        wildcard: bool,
        roster: Iterable[Agent] | None = None,
    ) -> bool:
        """Apply the Identity-to-Identity target rule against current owner proofs."""
        if caller_id == target_id:
            return True
        with self._write_lock:
            find = self.find if roster is None else {item.id: item for item in roster}.get
            return _placement.target_allowed(
                find(caller_id), find(target_id), find, listed=listed, wildcard=wildcard
            )

    def placement_requires_guard(self, caller_id: str, target_id: str) -> bool:
        """Whether placement admission needs serialization with lifecycle changes."""
        with self._write_lock:
            return any(
                agent is not None and agent.placement is not None
                for agent in (self.find(caller_id), self.find(target_id))
            )

    def delegation_target_allowed(self, target_id: str, binding: RuntimeDelegationBinding) -> bool:
        """Whether a captured explicit grant still addresses this Identity Agent."""
        return _delegation.delegation_target_allowed(self, target_id, binding)

    def capture_creation_identity(self, agent_id: str) -> str:
        """Bind new work to the persisted Agent incarnation, stamping legacy configs once.

        Call at explicit admission, never to infer the owner of existing work.
        """
        with self._change():
            agent = self._read_agent_config(self._require_agent_path(agent_id))
            return _delegation.ensure_incarnation(self, agent).created_at

    def capture_delegation_bindings(self, tools: Mapping[str, Any]) -> dict[str, str | int]:
        """Bind a new temporary Agent's explicit Identity targets to their incarnations."""
        from core.tools.availability import subagent_allowed_agents

        targets = [target for target in subagent_allowed_agents(tools) if is_valid_agent_id(target)]
        if not targets:
            return {}
        with self._change():
            return _delegation.capture_bindings(self, targets)

    def _agent_defaults(self) -> AgentDefaults:
        if self._defaults_provider is None:
            return AgentDefaults()

        defaults = self._defaults_provider()
        if not isinstance(defaults, dict):
            raise AgentError("defaults provider must return a dictionary")
        return AgentDefaults.from_dict(defaults)

    def _load_verified_agent(self, agent_path: Path) -> Agent:
        """Load a seeded config whose current pointer is empty or names a live personal chat."""
        with self._write_lock:
            agent = self._load_seeded_agent(agent_path)
            if agent.current_session_id and not _current_session.can_be_current(
                self, agent.id, agent.current_session_id
            ):
                return _current_session.repair(self, agent)
            return agent

    def _load_seeded_agent(self, agent_path: Path) -> Agent:
        """Load a config, seeding its Workspace; the current-Session pointer is unverified."""
        with self._write_lock:
            data = self._documents.read(agent_path, _validated_agent_data)
            workspace_missing = _is_missing_workspace(data.get("workspace"))
            agent = self._decode(data)
            current = _delegation.without_unbound_grants(agent)
            self._seed_workspace(Path(agent.workspace))
            if workspace_missing or current is not agent:
                self._write_agent(agent)
            return current

    def _read_agent_config(self, agent_path: Path) -> Agent:
        """Load and construct an agent from its config file with no side effects.

        Unlike :meth:`_load_seeded_agent` this seeds no workspace and runs no
        current-session normalization, so a caller can inspect a dangling current
        pointer before it would otherwise be silently replaced. Unproven legacy
        delegation grants are filtered in memory, without writing.
        """
        data = self._documents.read(agent_path, _validated_agent_data)
        return _delegation.without_unbound_grants(self._decode(data))

    def _decode(self, data: dict[str, Any]) -> Agent:
        """Copy cached fields before constructing the independently mutable Agent."""
        return _agent_from_dict(
            deepcopy(data),
            data_dir=self._data_dir,
            default_workspace=self._default_workspace(data["id"]),
        )

    def _session_manager(self) -> ChatSessionManager:
        with self._write_lock:
            if self._sessions is None:
                from core.sessions import ChatSessionManager
                from core.storage.layout import initialize_data_directory

                # Standalone/test usage: ensure a current-format marker exists for a
                # freshly created data directory without silently manufacturing
                # authorization for an already-initialized root that deliberately
                # lacks one. ``initialize_data_directory`` only writes the bootstrap
                # marker when it created the root itself.
                marker = self._data_dir / "data-store.json"
                if not marker.exists():
                    with suppress(Exception):
                        initialize_data_directory(self._data_dir)
                self._sessions = ChatSessionManager(self._data_dir)
                self._owns_sessions = True
            return self._sessions

    def _seed_workspace(self, workspace_path: Path) -> None:
        workspace_ops.seed_workspace(self._template_dir, workspace_path)
