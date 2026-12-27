"""The Permission Boundary of a Session, composed in one place.

:func:`session_permissions` gathers what a Session's boundary is built from:
the Agent's rules, every ceiling the Session inherited, its folders and the
files its rules come from. A Run (:func:`run_permission_boundary`), the
Session's description for the WebUI and a Cron watch check all start there, so
they never disagree on what a Session may reach.

The boundary rides from the Run's execution context to every Tool Call
(``ToolContext.permissions``). An Agent without rules, in a Session without an
inherited ceiling, gets ``PermissionBoundary.UNRESTRICTED`` without building
a boundary. Before each Tool round
:class:`RunPermissions` notices a changed rule source or Session override, and
the Run rebuilds it.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

from core.access.server_record import server_access_path
from core.agents import Agent, TemporaryAgent, default_workspace_dir
from core.agents.temporary import OwnedIdentityAgent
from core.attachments import session_attachment_dir
from core.chat._scratch_context import SCRATCH_RUN_KINDS
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.errors import ChatError
from core.database import config_backup_root, snapshot_root
from core.database.recovery import QUARANTINE_ROOT_NAME
from core.json_documents import documents_written
from core.permissions import (
    BoundaryContext,
    PermissionAccess,
    PermissionBoundary,
    PermissionCeiling,
    PermissionRules,
    ScopedArtifactReads,
)
from core.projects._ssh_repository import ssh_rule_sources_changed
from core.prompts import (
    BLOCK_KIND_DATA,
    BLOCK_OWNER_ALWAYS,
    BlockDefinition,
    ProjectPromptContext,
    RenderedBlock,
)
from core.runs.run import RunKind
from core.secrets import PLAINTEXT_CREDENTIAL_PATTERNS, SECRET_STORE_FILE_NAME, KeyFileProtection
from core.settings import refuse_approvals_default
from core.skills.policy import SkillPackageRef
from core.storage.layout import DataDirectoryLayout
from core.storage.temp_files import artifact_owner, session_artifact_dirs, terminal_log_scope
from core.tools import _powershell_host
from core.utils.config import VBOT_ROOT
from core.utils.logging import get_logger
from core.utils.server_control import CONTROL_DIRECTORY_NAME

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies
    from core.projects import AgentOverrides, Project, RuntimeAgent
    from core.runs import Run
    from core.sessions import SessionAddress
    from core.skills import SkillRegistry
    from core.tools.scratch_areas import ScratchFolder

_LOGGER = get_logger("chat.permissions")

_INVALID_CEILING = (
    "This Session's inherited permission rules cannot be read, so it does not run. "
    "Continue the work in a new Session."
)


@cache
def installation_dirs(home: Path) -> tuple[Path, ...]:
    """Runtime code that a restricted Agent cannot replace.

    A source checkout (``.git`` beside the packages) is the user's working tree,
    not an installation: there the interpreter and compiled shell host stay protected,
    so a restricted Agent may still change vBot's sources where its rules allow.
    """
    candidates: list[Path] = []
    if not (VBOT_ROOT / ".git").exists():
        candidates.append(VBOT_ROOT)
    for prefix in (sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix):
        if prefix:
            candidates.append(Path(prefix))
    candidates.append(Path(sys.executable).parent)
    directories = tuple(dict.fromkeys(path.resolve() for path in candidates))
    if sys.platform == "win32":
        return (*directories, _powershell_host.cache_directory(home))
    return directories


def credential_paths(data_dir: Path) -> tuple[str, ...]:
    """What a restricted Agent may neither read nor change, also with the user's approval.

    The Secret Store and every copy of it (data snapshots, configuration backups,
    the quarantine), plaintext credential files it has not converted yet, its key
    files outside the data folder, the Device and access records, the server's
    local access token, and every Agent's settings. Patterns in rule syntax.
    """
    layout = DataDirectoryLayout(data_dir)
    paths = (
        data_dir / SECRET_STORE_FILE_NAME,
        *(data_dir / pattern for pattern in PLAINTEXT_CREDENTIAL_PATTERNS),
        snapshot_root(data_dir),
        config_backup_root(data_dir),
        data_dir / QUARANTINE_ROOT_NAME,
        server_access_path(data_dir).parent,
        data_dir / CONTROL_DIRECTORY_NAME,
        layout.agents / "*" / "agent.json",
        *KeyFileProtection().key_paths(),
    )
    return tuple(dict.fromkeys(path.as_posix() for path in paths))


@dataclass(frozen=True, slots=True)
class SessionPermissions:
    """What one Session's Permission Boundary is composed of, before it is built.

    ``rules`` are the Agent's own (``None``: they restrict nothing); ``ceilings``
    are the Session's stored ceiling and the one a temporary Agent's Extension
    imposes. ``agent_config`` is an Identity Agent's ``agent.json``, which the
    Session may neither read nor change; ``rule_files`` are a Team member's
    repository profile and settings files and where a definition could replace
    the profile, readable but never writable.
    """

    rules: PermissionRules | None
    ceilings: tuple[PermissionCeiling, ...]
    workdir: Path
    project_root: Path | None
    workspace: Path | None
    agent_config: Path | None
    rule_files: tuple[Path, ...]
    allowed_skills: tuple[str, ...] | None
    read_folders: tuple[str, ...] = ()
    extension_rules: PermissionRules | None = None

    @property
    def restricted(self) -> bool:
        return self.rules is not None or self.extension_rules is not None or bool(self.ceilings)

    def without_agent_rules(self) -> SessionPermissions:
        """Only the ceilings, as a Cron watch check applies them: it runs no Agent."""
        return replace(self, rules=None, read_folders=())

    def placeholder_values(self) -> dict[str, str | None]:
        """The Agent's rule placeholders in this Session; ``{scratch}`` stays per conversation."""
        return {
            "workdir": str(self.workdir),
            "project": str(self.project_root) if self.project_root is not None else None,
            "workspace": str(self.workspace) if self.workspace is not None else None,
            "home": str(Path.home()),
        }

    def boundary(
        self,
        data_dir: Path,
        *,
        owner: SessionAddress | None,
        generation_id: str | None = None,
        scratch_root: Path | None = None,
        skill_dirs: Sequence[Path] = (),
        loopback_port: int | None = None,
        own_hosts: Callable[[], tuple[str, ...]] | None = None,
        refuses_approvals: bool = False,
    ) -> PermissionBoundary:
        """Build the boundary; ``owner`` grants that Session's own temporary files.

        ``own_hosts`` returns what else reaches the server on ``loopback_port``
        (``BoundaryContext.own_hosts``); only a restricted Session asks it.
        Blocking for a restricted Session: rule paths resolve on the filesystem.
        """
        if not self.restricted:
            return PermissionBoundary.UNRESTRICTED
        artifact_folder = (
            artifact_owner(owner.project_id, owner.agent_id, owner.session_id)
            if owner is not None
            else None
        )
        artifacts = (
            session_artifact_dirs(data_dir, artifact_folder, generation_id=generation_id)
            if artifact_folder
            else ()
        )
        if generation_id is not None:
            try:
                attachments = session_attachment_dir(data_dir, generation_id)
            except OSError as exc:
                _LOGGER.warning("Session attachment folder unavailable (%s)", type(exc).__name__)
            else:
                artifacts = (*artifacts, attachments)
        terminal_logs = terminal_log_scope(data_dir, artifact_folder)
        home = Path.home()
        context = BoundaryContext(
            workdir=self.workdir,
            home=home,
            data_dir=data_dir,
            project_root=self.project_root,
            scratch_root=scratch_root,
            workspace=self.workspace,
            agent_config=self.agent_config,
            rule_files=self.rule_files,
            install_dirs=installation_dirs(home),
            readable_dirs=(*artifacts, *skill_dirs),
            credential_paths=credential_paths(data_dir),
            scoped_artifact_reads=ScopedArtifactReads(terminal_logs.root, terminal_logs.allows),
            session_read_folders=self.read_folders,
            loopback_port=loopback_port,
            own_hosts=own_hosts() if own_hosts is not None and loopback_port is not None else (),
            refuses_approvals=refuses_approvals,
        )
        return PermissionBoundary.build(
            self.rules, context, ceilings=self.ceilings, extension_rules=self.extension_rules
        )


def _permission_layers(
    agent: RuntimeAgent, ceiling: PermissionCeiling | None
) -> tuple[PermissionRules | None, tuple[PermissionCeiling, ...], PermissionRules | None]:
    rules = agent.permission_rules
    ceilings = tuple(item for item in (ceiling, agent.permission_ceiling) if item is not None)
    extension = (
        agent.extension_rules if isinstance(agent, TemporaryAgent | OwnedIdentityAgent) else None
    )
    return (
        rules if rules and rules.restricts else None,
        ceilings,
        extension if extension and extension.restricts else None,
    )


def require_ssh_prompt_access(agent: RuntimeAgent, ceiling: PermissionCeiling | None) -> None:
    """Check effective Agent rules before opening an SSH Project for a Model request."""
    if any(_permission_layers(agent, ceiling)):
        raise ChatError(
            "An SSH working directory requires Full access for this Agent and Session. "
            "Choose a local working directory or select Full access in Permissions."
        )


def session_permissions(
    agent: RuntimeAgent,
    *,
    data_dir: Path,
    project_root: Path | None,
    ceiling: PermissionCeiling | None,
    read_folders: tuple[str, ...] = (),
) -> SessionPermissions:
    """Compose the boundary of a Session of *agent* working in *project_root*.

    ``ceiling`` is the Session's stored one (``AgentOverrides.ceiling``). The
    working directory follows Tool path resolution: a temporary Agent's own
    folder, else the Working Project's repository, else the Agent's Workspace.
    """
    rules, ceilings, extension_rules = _permission_layers(agent, ceiling)
    workspace = Path(agent.workspace) if agent.workspace else None
    workdir: Path
    if isinstance(agent, TemporaryAgent | OwnedIdentityAgent):
        workdir = agent.cwd
    elif project_root is not None:
        workdir = project_root
    else:
        workdir = workspace or default_workspace_dir(data_dir, agent.id)
    allowed = agent.allowed_skills
    return SessionPermissions(
        rules=rules,
        extension_rules=extension_rules,
        ceilings=ceilings,
        read_folders=read_folders,
        workdir=workdir,
        project_root=project_root,
        workspace=workspace,
        agent_config=(
            DataDirectoryLayout(data_dir).agents / agent.id / "agent.json"
            if isinstance(agent, Agent)
            else None
        ),
        rule_files=tuple(agent.rule_files),
        allowed_skills=tuple(allowed) if allowed is not None else None,
    )


def _skill_dirs(
    skill_registry: SkillRegistry, allowed_skills: Sequence[str] | None, data_dir: Path
) -> list[Path]:
    skills = (
        skill_registry.list_all()
        if allowed_skills is None
        else skill_registry.filter_allowed(list(allowed_skills))
    )
    directories: list[Path] = []
    documentation = DataDirectoryLayout(data_dir).skill_documentation.resolve()
    for skill in skills:
        package = skill.path.parent if skill.path.suffix else skill.path
        if (
            skill.package_ref == SkillPackageRef("bundled", "vbot-docs")
            and package.name == "vbot-docs"
            and package.parent.parent == documentation
        ):
            # This reserved cache holds only generations of the same allowed
            # bundled package. A live Skill read can return a newer generation
            # during this Run; retain reads across generations, never writes.
            package = documentation
        directories.append(package)
    return directories


async def _session_overrides(
    dependencies: ChatLoopDependencies, address: SessionAddress, metadata: dict[str, Any] | None
) -> AgentOverrides:
    """The Session's stored overrides, which hold its ceiling and the user's rules for it."""
    try:
        return await dependencies.agent_resolver.session_overrides_async(address, metadata=metadata)
    except ValueError as error:
        _LOGGER.warning("Unreadable Session permission rules (session=%s)", address.session_id)
        raise ChatError(_INVALID_CEILING) from error


# SSH authority also verifies the contents of the two local configuration documents.
_Stamp = tuple[int, int, bytes | None] | None


def _stamps(paths: Sequence[Path], verify_documents: bool = False) -> tuple[_Stamp, ...]:
    """Blocking: the state of each rule source file."""
    stamps: list[_Stamp] = []
    for index, path in enumerate(paths):
        try:
            status = os.stat(path)
        except FileNotFoundError:
            stamps.append(None)
        except OSError:
            if verify_documents:
                raise
            stamps.append(None)
        else:
            digest = None
            if verify_documents and index < 2 and stat.S_ISREG(status.st_mode):
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").digest()
            stamps.append((status.st_mtime_ns, status.st_size, digest))
    return tuple(stamps)


@dataclass(frozen=True, slots=True)
class PermissionInputs:
    """The Session's stored rule state and file versions used for one resolution."""

    sources: tuple[Path, ...]
    stamps: tuple[_Stamp, ...]
    overrides: AgentOverrides
    verify_documents: bool = False

    def matches(self, other: PermissionInputs) -> bool:
        """Only the Session overrides governing permissions and approvals affect a live boundary."""
        return (
            self.sources == other.sources
            and self.stamps == other.stamps
            and self.overrides.permission_rules == other.overrides.permission_rules
            and self.overrides.permission_profile == other.overrides.permission_profile
            and self.overrides.permission_ceiling == other.overrides.permission_ceiling
            and self.overrides.permission_grants == other.overrides.permission_grants
            and self.overrides.read_folders == other.overrides.read_folders
            and self.overrides.refuse_approvals == other.overrides.refuse_approvals
        )

    async def is_current(
        self,
        dependencies: ChatLoopDependencies,
        address: SessionAddress,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        if await ssh_rule_sources_changed(self.sources):
            return False
        latest = await self.read(
            dependencies,
            address,
            self.sources,
            verify_documents=self.verify_documents,
            metadata=metadata,
        )
        return self.matches(latest)

    @staticmethod
    def files(
        data_dir: Path, address: SessionAddress, rule_files: tuple[Path, ...] = ()
    ) -> tuple[Path, ...]:
        layout = DataDirectoryLayout(data_dir)
        config = (
            layout.projects / address.project_id / "project.json"
            if address.project_id is not None
            else layout.agents / address.agent_id / "agent.json"
        )
        return (layout.settings_file, config, *rule_files)

    @classmethod
    async def read(
        cls,
        dependencies: ChatLoopDependencies,
        address: SessionAddress,
        sources: tuple[Path, ...] = (),
        *,
        verify_documents: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> PermissionInputs:
        if not sources:
            sources = cls.files(Path(dependencies.storage.data_dir), address)
        overrides = await _session_overrides(dependencies, address, metadata)
        stamps = await _CHAT_TRANSFORM_WORKERS.run(_stamps, sources, verify_documents)
        return cls(sources, stamps, overrides, verify_documents)


@dataclass(frozen=True, slots=True)
class RunPermissions:
    """A Run's boundary and what it was built from, to notice a change of its rules.

    ``documents`` counts the configuration documents vBot had written
    (:func:`core.json_documents.documents_written`): every rule edit through
    vBot changes it, so every Run notices one without any I/O. Every Run also
    compares its rule source files, because an external edit can restrict a
    previously unrestricted Agent. The overrides are what the Session stored when the
    boundary was built (the user's rules for it and its ceiling), which lives in
    the Session database, not in a document.
    """

    boundary: PermissionBoundary
    documents: int
    address: SessionAddress
    project_root: Path | None
    inputs: PermissionInputs
    scratch_folder: ScratchFolder | None = None

    async def changed(
        self, dependencies: ChatLoopDependencies, *, metadata: dict[str, Any] | None = None
    ) -> bool:
        """Whether a rule source or the Session's stored rules may have changed since the build."""
        if documents_written() != self.documents:
            return True
        return (
            not await self.inputs.is_current(dependencies, self.address, metadata=metadata)
            or documents_written() != self.documents
        )


async def run_permission_boundary(
    dependencies: ChatLoopDependencies,
    run: Run,
    agent: RuntimeAgent,
    *,
    overrides: AgentOverrides,
    generation_id: str | None = None,
    address: SessionAddress,
    project_root: Path | None,
    skill_registry: SkillRegistry,
    ssh_work: bool = False,
) -> RunPermissions:
    """Build the boundary of one Run: the Agent's rules plus every inherited ceiling.

    The Session stores the ceilings of whoever caused its Runs (the Session that
    started a Sub-Agent Session, the Cron jobs that fired into it); a temporary
    Agent carries its Extension's. The document count is read before anything
    else, so an edit during the build still shows at the next Tool round.

    Nobody approves additional access (``refuses_approvals``) in a Run that
    refuses approvals by its kind, or when the Session chose so; a Session
    without a choice follows the Settings default, except in the Runs a
    Sub-Agent Session does for its Parent, which keep asking.
    """
    documents = documents_written()
    data_dir = Path(dependencies.storage.data_dir)
    permissions = session_permissions(
        agent,
        data_dir=data_dir,
        project_root=project_root,
        ceiling=overrides.ceiling(),
        read_folders=overrides.read_folders.get("server", ()),
    )
    if not permissions.restricted:
        sources = PermissionInputs.files(data_dir, address, permissions.rule_files)
        stamps = await _CHAT_TRANSFORM_WORKERS.run(_stamps, sources, ssh_work)
        return RunPermissions(
            PermissionBoundary.UNRESTRICTED,
            documents,
            address,
            project_root,
            PermissionInputs(sources, stamps, overrides, ssh_work),
        )
    scratch_folder = None
    scratch = dependencies.scratch_areas
    if scratch is not None and run.run_kind in SCRATCH_RUN_KINDS:
        from core.tools.scratch_areas import ScratchUnavailableError

        with suppress(ScratchUnavailableError):
            scratch_folder = await scratch.folder_for(address)
    port = dependencies.server_port() if dependencies.server_port else None

    def refuses_approvals() -> bool:
        """Blocking: the Settings default reads the Settings file."""
        if run.refuses_approvals:
            return True
        if overrides.refuse_approvals is not None:
            return overrides.refuse_approvals
        return run.run_kind != RunKind.SUBAGENT and refuse_approvals_default(
            dependencies.storage.load_settings()
        )

    return await _CHAT_TRANSFORM_WORKERS.run(
        _build_run_permissions,
        generation_id,
        permissions,
        documents,
        data_dir,
        address,
        project_root,
        scratch_folder,
        skill_registry,
        port,
        dependencies.server_hosts,
        overrides,
        refuses_approvals,
    )


class _ResolvePermissionAgent(Protocol):
    async def __call__(self, *, session_overrides: AgentOverrides) -> RuntimeAgent: ...


async def live_run_permission_boundary(
    dependencies: ChatLoopDependencies,
    run: Run,
    resolve_agent: _ResolvePermissionAgent,
    *,
    generation_id: str | None = None,
    address: SessionAddress,
    project_root: Path | None,
    skill_registry: SkillRegistry,
    sources: tuple[Path, ...] = (),
    ssh_work: bool = False,
    resolved: tuple[int, PermissionInputs, RuntimeAgent] | None = None,
) -> RunPermissions:
    """Build a Tool boundary from one configuration revision, including profile resolution.

    A Settings or Agent edit between resolving the Agent and stamping its rule
    sources must not attach the new revision to the previous permissions.
    """
    retried = False
    while True:
        if resolved is None:
            revision = documents_written()
            before = await PermissionInputs.read(
                dependencies, address, sources, verify_documents=ssh_work
            )
            agent = await resolve_agent(session_overrides=before.overrides)
        else:
            revision, before, agent = resolved
            resolved = None
        if ssh_work:
            require_ssh_prompt_access(agent, before.overrides.ceiling())
        # The resolver may discover Project rule sources while reading them.
        # Stamp the complete set before resolving again: a later stamp alone
        # cannot show whether the file changed after the resolver opened it.
        sources = PermissionInputs.files(
            Path(dependencies.storage.data_dir), address, tuple(agent.rule_files)
        )
        if (
            sources != before.sources
            or before.verify_documents != ssh_work
            or (not retried and revision != documents_written())
        ):
            retried = True
            continue
        permissions = await run_permission_boundary(
            dependencies,
            run,
            agent,
            generation_id=generation_id,
            overrides=before.overrides,
            address=address,
            project_root=project_root,
            skill_registry=skill_registry,
            ssh_work=ssh_work,
        )
        sources = permissions.inputs.sources
        # Retry when resolution discovers more rule files, an operator revokes
        # Session access, or an external write races the build. Unrelated document
        # writes do not starve a busy Runtime once the concrete inputs agree.
        if (
            before.matches(permissions.inputs)
            and (retried or revision == documents_written())
            and await permissions.inputs.is_current(dependencies, address)
        ):
            return permissions
        retried = True


def _build_run_permissions(
    generation_id: str | None,
    permissions: SessionPermissions,
    documents: int,
    data_dir: Path,
    address: SessionAddress,
    project_root: Path | None,
    scratch_folder: ScratchFolder | None,
    skill_registry: SkillRegistry,
    port: int | None,
    own_hosts: Callable[[], tuple[str, ...]] | None,
    overrides: AgentOverrides,
    refuses_approvals: Callable[[], bool],
) -> RunPermissions:
    """Blocking: the sources' stamps are taken before the boundary is built from them."""
    sources = PermissionInputs.files(data_dir, address, permissions.rule_files)
    stamps = _stamps(sources)
    boundary = permissions.boundary(
        data_dir,
        owner=address,
        generation_id=generation_id,
        scratch_root=scratch_folder.area if scratch_folder else None,
        skill_dirs=_skill_dirs(skill_registry, permissions.allowed_skills, data_dir),
        loopback_port=port,
        own_hosts=own_hosts,
        refuses_approvals=refuses_approvals(),
    )
    return RunPermissions(
        boundary,
        documents,
        address,
        project_root,
        PermissionInputs(sources, stamps, overrides),
        scratch_folder,
    )


def permitted_project_context(
    project: Project,
    boundary: PermissionBoundary,
    cwd: Path | None = None,
    *,
    memory_workspace: Path | None = None,
) -> ProjectPromptContext:
    """The Working Project frame's input, with the instruction files *boundary* lets a Run read.

    A file the boundary refuses (a deny rule, a link out of the readable area)
    is left out, as the ``project`` Tool leaves it out, so its content never
    reaches the System Prompt. *cwd* replaces the Project's directory where the
    Run works elsewhere. Blocking: resolves links.
    """
    ssh = project.ssh_directory
    if ssh is not None:
        root = project.repository_root()
        files = [] if boundary.restricted else list(project.auto_load)
    else:
        root = cwd if cwd is not None else Path(project.cwd)
        files = [
            name for name in project.auto_load if boundary.check_path(root / name, "read") is None
        ]
    return ProjectPromptContext.from_project(
        project.project_id,
        project.display_name,
        root,
        files,
        memory_workspace=memory_workspace,
        memory_enabled=project.memory_enabled,
        ssh_directory=ssh,
    )


# The System Prompt block telling every Agent its boundary, full access
# included. Chat adds it to the request's temporary blocks, so it is pinned per
# prompt epoch and a change within an epoch arrives as a ``[prompt-block-change]``
# System Reminder worded by :func:`describe_permissions_change`.
PERMISSIONS_BLOCK_ID = "core:permissions"
_PERMISSIONS_HEADING = "## Permission rules"
_PERMISSIONS_FULL = (
    "You have full access: vBot does not limit which files your Tools read or change, "
    "which commands they run or which hosts they reach. Ask the user before you change "
    "system settings, the configuration of other programs or files outside the folders "
    "of your task, unless your task asks for that change."
)
# For every Agent: what no rule decides, such as which of the allowed files to delete.
_PERMISSIONS_CARE = (
    "Before you delete, overwrite or move files or folders, check that each path is the "
    "one your task means; when a wildcard or recursive command could reach more, list "
    "what it matches first. Show, copy or send the contents of credential files, such as "
    "keys, tokens and `.env` files, only when the user asks for it."
)
_PERMISSIONS_CHANGED = (
    'Your permission rules changed. From now on this applies instead of the "Permission '
    'rules" section of your System Prompt:\n\n{text}'
)
_PERMISSIONS_WIDENED = "Calls that the earlier rules refused can run now."
_PERMISSIONS_LEAD = "The user set permission rules for you{inherited}."
_PERMISSIONS_SCOPE = (
    "Tools can request approval for additional access; deny rules cannot be overridden. "
    "These limits also apply to scripts and programs that vBot does not check."
)
_PERMISSIONS_SCOPE_UNATTENDED = (
    "Calls outside these limits are refused; nobody approves additional access during "
    "this Run. These limits also apply to scripts and programs that vBot does not check."
)
# Where a ceiling's rules come from, as the lead names them.
_INHERITED_FROM: Final[dict[str, str]] = {
    "parent": "the Session that started you",
    "cron": "the Session that scheduled this job",
    "extension": "the Extension that runs you",
}
# What stays readable beyond the listed folders: the Agent's Skill folders and
# the files vBot's Tool results hand it (command logs, fetched pages, media).
_ALSO_READABLE = "your Skills and the files vBot's Tool results point you to"
_PERMISSIONS_LINES: Final[tuple[tuple[PermissionAccess, str, str], ...]] = (
    (
        "read",
        f"You can read files only in: {{items}}, plus {_ALSO_READABLE}.",
        f"You can read only {_ALSO_READABLE}.",
    ),
    ("write", "You can change files only in: {items}.", "You cannot change any files."),
    ("command", "You can run only these commands: {items}.", "You cannot run any commands."),
    ("web", "Commands can reach only these hosts: {items}.", "Commands cannot reach any host."),
)
_PERMISSIONS_DENIED = "Always refused, even inside these folders: {items}."
_PERMISSIONS_DENIED_ONLY = "Always refused: {items}."


def _in_scratch(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def permission_scratch_root(boundary: PermissionBoundary) -> str | None:
    """The Scratch Area named by this Run's permission block, if any."""
    for layer in boundary.layers:
        root = layer.scratch
        if root is None:
            continue
        if (
            layer.read != "anywhere"
            or layer.write != "anywhere"
            or any(
                rule.kind in ("Read", "Edit") and _in_scratch(rule.pattern, root)
                for rule in layer.deny
            )
        ):
            return root
    return None


def _prompt_path(path: str, scratch: str | None) -> str:
    """Keep the rule's path relative to Scratch without pinning a Session path."""
    if scratch is not None and _in_scratch(path, scratch):
        return "{scratch}" + path[len(scratch) :]
    return path


def permissions_block_text(boundary: PermissionBoundary) -> str:
    """The ``core:permissions`` text for *boundary*: its limits, or full access."""
    if not boundary.restricted:
        return "\n\n".join((_PERMISSIONS_HEADING, _PERMISSIONS_FULL, _PERMISSIONS_CARE))
    lines: list[str] = []
    folders = False
    scratch = permission_scratch_root(boundary)
    for access, listed, nothing in _PERMISSIONS_LINES:
        allowed = boundary.allowed_summary(access)
        if allowed is None:
            continue
        paths = access in ("read", "write")
        folders = folders or paths
        items = _items(allowed, scratch=scratch if paths else None)
        lines.append(listed.format(items=items) if allowed else nothing)
    denied = tuple(
        dict.fromkeys(
            replace(rule, pattern=_prompt_path(rule.pattern, scratch)).text
            if rule.kind in ("Read", "Edit")
            else rule.text
            for layer in boundary.layers
            for rule in layer.deny
            if rule.kind != "Web"
        )
    )
    if denied:
        template = _PERMISSIONS_DENIED if folders else _PERMISSIONS_DENIED_ONLY
        lines.append(template.format(items=_items(denied)))
    network_denied = tuple(
        dict.fromkeys(
            rule.pattern for layer in boundary.layers for rule in layer.deny if rule.kind == "Web"
        )
    )
    if network_denied:
        lines.append(f"Commands cannot reach these hosts: {_items(network_denied)}.")
    sources = dict.fromkeys(
        _INHERITED_FROM[layer.source] for layer in boundary.layers if layer.source != "agent"
    )
    inherited = f", including those of {' and '.join(sources)}" if sources else ""
    scope = _PERMISSIONS_SCOPE_UNATTENDED if boundary.refuses_approvals else _PERMISSIONS_SCOPE
    lead = f"{_PERMISSIONS_LEAD.format(inherited=inherited)} {scope}"
    limits = "\n".join((lead, *(f"- {line}" for line in lines)))
    return "\n\n".join((_PERMISSIONS_HEADING, limits, _PERMISSIONS_CARE))


def describe_permissions_change(before: RenderedBlock, after: RenderedBlock) -> str | None:
    """The System Reminder for a changed ``core:permissions`` block.

    ``None`` when the block starts or stops showing (a Session pinned before
    every Run showed it): the generic wording then fits.
    """
    text = after.text.strip()
    if not before.text.strip() or not text:
        return None
    described = _PERMISSIONS_CHANGED.format(text=text)
    if _PERMISSIONS_FULL in text and _PERMISSIONS_FULL not in before.text:
        described = f"{described}\n\n{_PERMISSIONS_WIDENED}"
    return described


def permissions_prompt_block(boundary: PermissionBoundary) -> BlockDefinition:
    """The Run's ``core:permissions`` block."""
    text = permissions_block_text(boundary)
    return BlockDefinition(
        id=PERMISSIONS_BLOCK_ID,
        owner=BLOCK_OWNER_ALWAYS,
        kind=BLOCK_KIND_DATA,
        default_text=text,
        default_rank=10_000,
    )


def _items(values: Sequence[str], *, scratch: str | None = None) -> str:
    return ", ".join(
        "your Scratch Area" if value == scratch else f"`{_prompt_path(value, scratch)}`"
        for value in values
    )
