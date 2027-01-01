"""Compose resource and automation services inside the Runtime owner."""

from __future__ import annotations

import stat
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from core.agents.agents import AgentNotFoundError, AgentStore
from core.archive import ArchiveRetentionUnknownError, ArchiveServices
from core.automation import LibrarianService
from core.chat import SessionPermissions, session_permissions
from core.computers.policy import working_directory_execution
from core.performance import PerformanceService
from core.permissions import run_permission_decision
from core.projects import ProjectNotFoundError
from core.runs import ChatRunManager
from core.sessions import SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.sessions.video_jobs import VideoJob
from core.statistics import StatisticsService
from core.storage.errors import StorageError
from core.storage.storage import StorageManager
from core.subagents.links import ancestors
from core.tools._terminal_permissions import may_attach
from core.tools.scratch_areas import ScratchAreas
from core.tools.terminal_manager import (
    TerminalInfo,
    TerminalManager,
    TerminalOwner,
    TerminalSessionView,
    observe_process_tree,
    resolve_root_view,
)
from core.utils.errors import VBotError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from core.automation.cron import CronJob
    from core.computers.ssh import SshDirectory
    from core.projects import ProjectStore
    from core.runtime.runtime import Runtime
    from core.utils.version import BuildIdentity

_LOGGER = get_logger("core")


def _agent_names(agents: AgentStore) -> list[str]:
    """The ids and names of the Agents, which Terminals are not called by."""
    return [name for agent in agents.list() for name in (agent.id, agent.name)]


def _terminal_session_view(sessions: Any, scope: TerminalOwner) -> TerminalSessionView:
    """Name the conversation a Terminal's Session belongs to: the root Session
    of its Sub-Agent tree, with that Session's title."""

    def address(owner: TerminalOwner) -> SessionAddress:
        return SessionAddress(owner.project_id, owner.agent_id, owner.session_id)

    def parent(owner: TerminalOwner) -> TerminalOwner | None:
        value = sessions.metadata_value(address(owner), "subagent_parent")
        if not isinstance(value, dict):
            return None
        agent_id, session_id = value.get("agent_id"), value.get("session_id")
        if not isinstance(agent_id, str) or not isinstance(session_id, str):
            return None
        project_id = value.get("project_id")
        return TerminalOwner(
            project_id=project_id if isinstance(project_id, str) and project_id else None,
            agent_id=agent_id,
            session_id=session_id,
        )

    def title(owner: TerminalOwner) -> str | None:
        for key in ("title", "auto_title"):
            value = sessions.metadata_value(address(owner), key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    return resolve_root_view(scope, parent, title)


def _agent_default_project(agents: AgentStore, agent_id: str) -> str | None:
    """Return the default Project of an Identity Agent, ``None`` for none or no Agent."""
    agent = agents.find(agent_id)
    return None if agent is None else agent.root_project_id


async def _session_work_pending(runtime: Runtime, address: SessionAddress) -> bool:
    """Whether Activity's live wake sources will still wake the Session by themselves."""
    activity = runtime._session_activity
    return activity is not None and bool(await activity.pending_wakes(address))


async def _goal_work_pending(runtime: Runtime, address: SessionAddress) -> bool:
    """Like ``_session_work_pending``, but raises without Activity, so a Goal waits."""
    return bool(await runtime.session_activity.pending_wakes(address))


def _librarian_service(runtime: Runtime) -> LibrarianService:
    """The Librarian over the private Skill homes, Skill use and live automations."""
    authoring = runtime._skill_authoring
    automation = runtime._automation_references
    sessions = runtime._chat_sessions
    agents = runtime._agents
    learning = runtime._learning_changes
    if (
        authoring is None
        or automation is None
        or sessions is None
        or agents is None
        or learning is None
    ):
        raise RuntimeError("Librarian services are not available")
    # The Agent and Project stores satisfy the directory protocols structurally.
    usage = StatisticsService(
        sessions,
        cast(Any, agents),
        cast(Any, runtime._projects),
        index=runtime._statistics_index,
        usage_recorder=runtime._usage_recorder,
    )

    def skills_changed(agent_id: str) -> None:
        runtime.invalidate_agent_skills(agent_id)
        runtime._notify_skills_changed()

    return LibrarianService(
        runtime,
        authoring=authoring,
        learning=learning,
        skills_dir=runtime.agent_skills_dir,
        skill_usage=usage.skill_package_usage_async,
        triggered_skill_names=automation.agent_triggered_skill_names,
        shared_skill_receivers=runtime.shared_skill_receivers,
        skills_changed=skills_changed,
        # The Skill manager shows the Librarian; its observers reload on Skill changes.
        status_changed=runtime._notify_skills_changed,
        reviewing=lambda agent_id: (
            runtime._reflection_service is not None
            and runtime._reflection_service.reviewing(agent_id)
        ),
    )


def _archive_services(runtime: Runtime) -> ArchiveServices:
    """The owners archive operations compose; startup builds them before this."""
    storage = runtime._storage
    sessions = runtime._chat_sessions
    agents = runtime._agents
    projects = runtime._projects
    resolver = runtime._agent_resolver
    runs = runtime._chat_run_manager
    automation = runtime._automation_references
    terminals = runtime._terminal_manager
    commands = runtime._command_manager
    scratch_areas = runtime._scratch_areas
    policy = runtime._skill_policy
    if (
        storage is None
        or sessions is None
        or agents is None
        or projects is None
        or resolver is None
        or runs is None
        or automation is None
        or terminals is None
        or commands is None
        or scratch_areas is None
        or policy is None
    ):
        raise RuntimeError("Archive services are not available")

    def import_usage() -> None:
        # A purge deletes Sessions only after their usage reached the usage ledger.
        if runtime._usage_recorder is None:
            raise RuntimeError("the usage ledger is not available")
        runtime._usage_recorder.import_session_history(sessions)

    async def remove_agent_from_recall(agent_id: str) -> None:
        await runtime.recall.remove_agent_from_recall(agent_id)

    def invalidate_project(project_id: str) -> None:
        resolver.invalidate_team_cache(project_id)
        runtime.invalidate_project_skills(project_id)

    def remove_session_secrets(
        revocation_id: str, addresses: Sequence[SessionAddress], generation_ids: frozenset[str]
    ) -> bool:
        secrets = runtime._agent_secrets
        return secrets is None or secrets.remove_archived_sessions(
            revocation_id, addresses, generation_ids
        )

    def move_agent_secrets(agent_id: str, new_agent_id: str) -> None:
        if runtime._agent_secrets is not None:
            runtime._agent_secrets.retarget_agent(agent_id, new_agent_id)

    def release_agent_secrets(agent_id: str) -> None:
        if runtime._agent_secrets is not None:
            runtime._agent_secrets.remove_identity_agent(agent_id)

    async def close_session_transports(addresses: Sequence[SessionAddress]) -> None:
        if runtime._portals is not None:
            runtime._portals.close_sessions(addresses)
        await runtime.close_session_transports(addresses)

    def retention_days() -> int | None:
        # Strict: a degraded settings file must never widen retention to the default.
        try:
            days: int | None = storage.load_archive_settings(strict=True)["retention_days"]
        except StorageError as error:
            raise ArchiveRetentionUnknownError(str(error)) from error
        return days

    return ArchiveServices(
        data_dir=storage.data_dir,
        sessions=sessions,
        agents=agents,
        projects=projects,
        agent_resolver=resolver,
        runs=runs,
        automation=automation,
        terminals=terminals,
        commands=commands,
        scratch_areas=scratch_areas,
        snapshot_barrier=runtime._snapshot_barrier,
        agent_references=runtime.agent_references,
        import_usage=import_usage,
        remove_agent_from_recall=remove_agent_from_recall,
        remove_session_from_recall=runtime.remove_session_from_recall,
        invalidate_agent_skills=runtime.invalidate_agent_skills,
        invalidate_project=invalidate_project,
        retention_days=retention_days,
        close_session_transports=close_session_transports,
        remove_session_secrets=remove_session_secrets,
        move_agent_secrets=move_agent_secrets,
        release_agent_secrets=release_agent_secrets,
        skill_policy=policy,
    )


def _build_scratch_areas(runtime: Runtime) -> ScratchAreas:
    """Compose live resource activity without making the Tools owner depend on Runtime."""
    storage = runtime._storage
    sessions = runtime._chat_sessions
    runs = runtime._chat_run_manager
    if storage is None or sessions is None or runs is None:
        raise RuntimeError("Scratch Area dependencies are not available")

    def identity(address: SessionAddress) -> str | None:
        try:
            return sessions.get(address).generation_id
        except SessionNotFoundError:
            return None

    def busy_sessions() -> set[SessionAddress]:
        busy = {
            SessionAddress(run.project_id, run.agent_id, run.session_id)
            for run in runs.active_runs()
        }
        busy.update(address for address, _item in runs.all_queued())
        if runtime._command_manager is not None:
            busy.update(runtime._command_manager.busy_addresses())
        if runtime._terminal_manager is not None:
            busy.update(runtime._terminal_manager.busy_addresses())
        return busy

    scratch = ScratchAreas(
        storage.data_dir,
        identity=identity,
        ancestors=partial(ancestors, sessions, strict=True),
        busy_sessions=busy_sessions,
    )
    runs.add_run_started_callback(
        lambda run: scratch.record_run_start(
            SessionAddress(run.project_id, run.agent_id, run.session_id)
        )
    )
    return scratch


def _build_performance_service(
    storage: StorageManager, run_manager: ChatRunManager, build: BuildIdentity | None
) -> PerformanceService:
    """Build the process measurement owner with the Run gauges it samples."""
    return PerformanceService(
        storage.layout.performance,
        samplers={
            "runs.active": lambda: len(run_manager.active_runs()),
            "runs.queued": lambda: len(run_manager.all_queued()),
        },
        build=None if build is None else build.to_payload(),
    )


def _session_output_permissions(runtime: Runtime, address: SessionAddress) -> SessionPermissions:
    sessions = runtime.chat_sessions
    resolver = runtime.agent_resolver
    projects = runtime.projects
    data_dir = Path(runtime.storage.data_dir)
    binding = sessions.temporary_binding(address)
    if binding is None:
        binding = sessions.temporary_agent_binding(address.project_id, address.agent_id)
    if binding is not None:
        agent = resolver.resolve_temporary_agent(
            binding.address, generation_id=binding.generation_id, session=address
        )
    else:
        agent = resolver.resolve_agent(
            address.project_id,
            address.agent_id,
            session_id=address.session_id,
            require_model=False,
        )
    work_project = resolver.resolve_working_project(
        address.project_id, agent, session_id=address.session_id
    )
    root = projects.get(work_project).local_cwd if work_project is not None else None
    overrides = resolver.session_overrides(address)
    return session_permissions(
        agent,
        data_dir=data_dir,
        project_root=root,
        ceiling=overrides.ceiling(),
        read_folders=overrides.read_folders.get("server", ()),
    )


async def authorize_recovered_video(runtime: Runtime, job: VideoJob, path: Path) -> None:
    from core.model_tasks.video_recovery import VideoDestinationChangedError
    from core.tools.scratch_areas import ScratchUnavailableError

    permissions = await runtime.chat_sessions.run_async(
        _session_output_permissions, runtime, job.address
    )
    scratch_root = None
    if permissions.restricted and (scratch := runtime._scratch_areas) is not None:
        with suppress(ScratchUnavailableError):
            scratch_root = (await scratch.folder_for(job.address)).area

    def check() -> None:
        directory = Path(job.directory)
        if (
            Path(job.original_root).resolve(strict=True) != directory
            or not stat.S_ISDIR(directory.stat().st_mode)
            or path.parent != directory
            or path.resolve() != path
        ):
            raise VideoDestinationChangedError("The original video destination changed")
        boundary = permissions.boundary(
            Path(runtime.storage.data_dir),
            owner=job.address,
            generation_id=job.generation,
            scratch_root=scratch_root,
        )
        for target in (Path(job.original_root) / path.name, path):
            refusal = boundary.check_path(target, "write")
            if refusal is not None:
                raise VideoDestinationChangedError(
                    "The Session no longer has write access to the video destination"
                )

    await run_permission_decision(check)


def _cron_ssh_target(runtime: Runtime, job: CronJob) -> SshDirectory | None:
    """Look up the target before resolving Team configuration or starting any remote work."""
    try:
        return runtime.agent_resolver.run_target_ssh_directory(
            job.project_id,
            job.agent_id,
            session_id=job.session_id,
            working_project_id=job.working_project_id,
        )
    except AgentNotFoundError, SessionNotFoundError, ProjectNotFoundError:
        # The subsequent reference check reports the missing Agent, Project or Session.
        return None


async def _ssh_command_output_allowed(runtime: Runtime, address: SessionAddress, host: str) -> bool:
    """Deliver SSH output only while this Session still holds the host and its grant."""
    sessions, resolver = runtime._chat_sessions, runtime._agent_resolver
    if (
        sessions is None
        or resolver is None
        or runtime._storage is None
        or runtime._projects is None
    ):
        return False

    def allowed() -> bool:
        directory = resolver.session_ssh_directory(address)
        if directory is None or directory.host != host:
            return False
        working_directory_execution(sessions.metadata_value(address, "execution"), directory)
        return not _session_output_permissions(runtime, address).restricted

    try:
        return await sessions.run_async(allowed)
    except VBotError, OSError, ValueError:
        return False


async def _terminal_output_allowed(
    runtime: Runtime, address: SessionAddress, info: TerminalInfo
) -> bool:
    """Resolve the current Session boundary before its terminal screen is delivered."""
    sessions = runtime._chat_sessions
    resolver = runtime._agent_resolver
    storage = runtime._storage
    projects = runtime._projects
    if sessions is None or resolver is None or storage is None or projects is None:
        return False
    data_dir = Path(storage.data_dir)

    try:
        permissions = await sessions.run_async(_session_output_permissions, runtime, address)
        if not permissions.restricted:
            return True
        if info.permission_scope is None or info.computer_id != "server":
            return False
        scratch = runtime._scratch_areas
        scratch_root = (await scratch.folder_for(address)).area if scratch is not None else None
        boundary = await run_permission_decision(
            partial(permissions.boundary, data_dir, owner=address, scratch_root=scratch_root)
        )
        return may_attach(boundary, info)
    except (VBotError, OSError) as error:
        _LOGGER.warning(
            "Terminal screen authority unavailable (terminal=%s error=%s)",
            info.terminal_id,
            type(error).__name__,
        )
        return False


def _build_terminal_manager(runtime: Runtime) -> TerminalManager:
    """Wire Terminal ownership, views and title invalidation together."""
    agents, storage, sessions = runtime._agents, runtime._storage, runtime._chat_sessions
    assert agents is not None and storage is not None and sessions is not None
    terminal_manager = TerminalManager(
        runtime._trigger_service,
        cli_launchers=runtime._cli_launchers,
        temporary_files=storage.temporary_files,
        launch_history_path=storage.layout.terminals / "launch-history.json",
        groups_path=storage.layout.terminals / "groups.json",
        data_dir=storage.data_dir,
        process_observer=observe_process_tree,
        session_view=partial(_terminal_session_view, sessions),
        reserved_call_names=partial(_agent_names, agents),
        credential_names=runtime.environment_credential_names,
        computers=runtime._computers,
        session_execution=lambda address: working_directory_execution(
            sessions.metadata_value(address, "execution"),
            runtime.agent_resolver.session_ssh_directory(address),
        ),
        output_allowed=partial(_terminal_output_allowed, runtime),
        output_masker=lambda: runtime.agent_secrets.masker,
        checkpoint_store=sessions,
    )
    sessions.add_title_changed_callback(lambda _address: terminal_manager.forget_session_views())
    return terminal_manager


def _protected_folders(data_dir: Path, projects: ProjectStore, agents: AgentStore) -> Iterator[str]:
    """The folders a shell command must not delete or move as a whole. Blocking.

    vBot's data directory and the roots of every Project and Workspace (user
    decision 2026-11-16; ``core/tools/_powershell.py``, Guards). A store that
    cannot be read protects nothing of its own: the command still runs.
    """
    # Only PowerShell consumes the roots. The POSIX shell never scans either store.
    absolute = str(data_dir.absolute())
    yield absolute
    # A configured data directory can itself be a junction. The stores already
    # return resolved Project and Workspace paths.
    with suppress(OSError):
        resolved = str(data_dir.resolve())
        if resolved != absolute:
            yield resolved
    with suppress(Exception):
        yield from projects.local_project_cwds()
    with suppress(Exception):
        yield from agents.workspace_paths()
