"""Wire Chat producers and reconcile interrupted work across the Channel open barrier."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from core.archive import ArchiveService
from core.automation import (
    AutomationReferences,
    AutoResumeCoordinator,
    AutoResumePlan,
    CronService,
    GoalService,
    TriggerService,
)
from core.calendar import CalendarService
from core.channels import ChannelService, ChannelStorage
from core.channels._member_tools import member_tool_catalog
from core.chat import CommandDispatcher
from core.computers import ComputerRegistry
from core.database import (
    DatabaseCorruptError,
    DatabaseUnavailableError,
)
from core.permissions import (
    CommandChecker,
    PermissionBoundary,
    PermissionCeiling,
)
from core.runtime._agent_rename import complete_pending_rename
from core.runtime._bootstrap_services import (
    _archive_services,
    _build_terminal_manager,
    _cron_ssh_target,
    _goal_work_pending,
    _librarian_service,
    _protected_folders,
    _ssh_command_output_allowed,
)
from core.settings.paths import resume_interrupted_runs_enabled
from core.tools._command_launch import PipeLauncher
from core.tools.command_manager import CommandManager
from core.tools.shell import PowerShellAccessError, powershell_executable
from core.tools.shell_environment import inherited_value
from core.tools.watch_checks import WatchCheckRunner

if TYPE_CHECKING:
    from typing import Any

    from core.agents import AgentRename
    from core.permissions.commands.commands import CommandAnalyzer
    from core.runtime.runtime import Runtime


def bootstrap_producers(
    runtime: Runtime,
    settings: dict[str, Any],
    timezone_name: str,
    pending_rename: AgentRename | None,
) -> Iterator[Callable[[], None]]:
    """Yield the blocking open before consuming any one-shot recovery records."""
    storage = runtime._storage
    assert storage is not None
    assert runtime._chat_loop is not None
    assert runtime._chat_run_manager is not None
    assert runtime._chat_sessions is not None
    assert runtime._agent_secrets is not None
    assert runtime._agents is not None
    assert runtime._agent_resolver is not None
    assert runtime._models is not None
    assert runtime._providers is not None
    assert runtime._projects is not None
    assert runtime._tools is not None
    assert runtime._started_at is not None
    runtime._trigger_service = TriggerService(
        runtime._chat_loop,
        runtime._chat_run_manager,
        runtime,
        sessions=runtime._chat_sessions,
        secret_masker=lambda: runtime.agent_secrets.masker,
        secrets=runtime._agent_secrets,
    )
    runtime._trigger_service.set_owned_completion_starter(runtime._start_owned_completion)
    runtime._trigger_service.set_owned_completion_validator(runtime._validate_owned_completion)
    assert runtime._startup_id is not None
    runtime._auto_resume = AutoResumeCoordinator(
        sessions=runtime._chat_sessions,
        chat_loop=runtime._chat_loop,
        trigger_service=runtime._trigger_service,
        startup_id=runtime._startup_id,
    )
    # Analyzes restricted Sessions' commands; its analyzer starts on first use.
    runtime._command_checker = CommandChecker(_command_analyzer)
    runtime._computers = ComputerRegistry(storage.data_dir, agents=runtime._agents)
    runtime._terminal_manager = _build_terminal_manager(runtime)
    pipe_launcher = PipeLauncher()
    runtime._command_manager = CommandManager(
        runtime._trigger_service,
        launcher=pipe_launcher,
        temporary_files=storage.temporary_files,
        checkpoint_store=runtime._chat_sessions,
        ssh_output_allowed=partial(_ssh_command_output_allowed, runtime),
        secrets=runtime._agent_secrets,
    )
    runtime._goal_service = GoalService(
        sessions=runtime._chat_sessions,
        run_manager=runtime._chat_run_manager,
        chat_loop=runtime._chat_loop,
        work_pending=partial(_goal_work_pending, runtime),
    )
    runtime._goal_service.install()
    runtime._auto_resume.set_goal_service(runtime._goal_service)
    runtime._calendar_service = CalendarService(storage.data_dir, tz=timezone_name)
    # Load before the scheduler and live requests can consult the catalog.
    runtime._calendar_service.list_events()
    runtime._cron_service = CronService(
        runtime._trigger_service,
        storage.data_dir,
        agent_resolver=runtime._agent_resolver,
        ssh_target=partial(_cron_ssh_target, runtime),
        sessions=runtime._chat_sessions,
        tz=timezone_name,
        calendar=runtime._calendar_service,
        startup_id=runtime._startup_id,
        secret_masker=lambda: runtime.agent_secrets.masker,
    )
    runtime._calendar_service.bind_event_jobs(runtime._cron_service)
    runtime._cron_service.tasks.bind_chat(runtime._chat_loop)
    runtime._auto_resume.set_cron_service(runtime._cron_service)
    runtime._chat_run_manager.add_run_started_callback(runtime._cron_service.tasks.run_started)
    runtime._chat_run_manager.add_queue_changed_callback(runtime._cron_service.tasks.queue_changed)
    runtime._automation_references = AutomationReferences(cron=runtime._cron_service)
    runtime._librarian_service = _librarian_service(runtime)
    runtime._archive = ArchiveService(_archive_services(runtime))
    runtime._command_dispatcher = CommandDispatcher(
        runtime._chat_run_manager,
        agent_resolver=runtime._agent_resolver,
        sessions=runtime._chat_sessions,
        models=runtime._models,
        started_at=runtime._started_at,
        providers=runtime._providers,
        projects=runtime._projects,
        agents=runtime._agents,
        context_window_resolver=runtime._chat_loop.context_capacity,
        trigger_service=runtime._trigger_service,
        reflection_service=runtime._reflection_service,
        storage=storage,
        terminal_manager=runtime._terminal_manager,
        command_manager=runtime._command_manager,
        reasoning_render_describer=runtime.describe_agent_reasoning_render,
        wire_profile_describer=runtime.describe_agent_wire_profile,
        automation_references=runtime._automation_references,
        snapshot_barrier=runtime._snapshot_barrier,
        stop_all=lambda address: runtime.subagents.stop_tree(address),
        activity_state=lambda address: runtime.session_activity.state(address),
        goals=runtime._goal_service,
        secrets=runtime._agent_secrets,
        secret_requests=runtime._secret_requests,
        chat_loop=runtime._chat_loop,
    )
    if runtime._extensions is not None:
        runtime._extensions.apply_commands(runtime._command_dispatcher)
    build_channels = partial(
        ChannelService,
        runtime._trigger_service,
        runtime._chat_sessions,
        agent_store=runtime._agents,
        data_root=storage.data_dir,
        credential_resolver=runtime.resolve_environment_credential,
        attachment_store=runtime._attachment_store,
        command_dispatcher=runtime._command_dispatcher,
        interaction_dispatcher=runtime._dispatch_channel_interaction,
        tool_catalog=member_tool_catalog(runtime._tools),
    )

    def open_channels() -> None:
        try:
            # Cleanup owns the service even if cancellation arrives while
            # the worker is reconciling saved conversations.
            runtime._channel_service = build_channels()
        except (DatabaseUnavailableError, DatabaseCorruptError, OSError) as error:
            if runtime.safe_startup_mode == "verification" or pending_rename is not None:
                raise
            runtime._channel_service_error = f"Channel state unavailable (channels.db): {error}"
            assert runtime.logger is not None
            runtime.logger.warning("%s", runtime._channel_service_error)
            # A confined shell still withholds the custom token names from saved configs.
            for channel in ChannelStorage(storage.data_dir).load_all():
                runtime._resolved_credential_names.update(
                    (channel.token_env_var, channel.app_token_env_var)
                )

    yield open_channels
    # Only the serving start after update verification can report unanswered
    # approvals and let Auto-Resume keep eligible goals active. Finish recovery
    # after Channel open succeeds and before any producer can run.
    if runtime.safe_startup_mode != "verification":
        unanswered_approvals = runtime._chat_sessions.recover_interrupted_runs()
        runtime._chat_run_manager.add_unanswered_approvals(unanswered_approvals)
        auto_resume_plan = (
            runtime._auto_resume.prepare(enabled=resume_interrupted_runs_enabled(settings))
            if runtime.safe_startup_mode is None and runtime._operational_producers == "enabled"
            else AutoResumePlan.empty()
        )
        runtime._goal_service.pause_after_restart(
            skip_addresses=auto_resume_plan.keep_active_goal_addresses
        )
    if runtime._operational_producers == "enabled":
        storage.temporary_files.start()
        runtime._start_terminal_manager()
        runtime._command_manager.start(recover=runtime.safe_startup_mode is None)
    if runtime._channel_service is not None:
        if runtime._extensions is not None:
            runtime._extensions.apply_channels(runtime._channel_service)
        runtime._trigger_service.set_completion_run_relay(
            runtime._channel_service.relay_completion_run
        )
        runtime._goal_service.set_run_relay(runtime._channel_service.relay_completion_run)
        runtime._auto_resume.set_run_relay(runtime._channel_service.relay_completion_run)
        runtime._channel_service.set_mail_sink(runtime._cron_service)
        runtime._channel_service._notify_tool_registration_changed_hook = partial(
            runtime._reload_channel_tool_if_started, runtime._channel_service
        )
    runtime._cron_service.set_chat_delivery(
        runtime._channel_service, reference_lock=runtime._automation_references.lock
    )
    runtime._watch_checks = WatchCheckRunner(
        cli_launchers=runtime._cli_launchers,
        launcher=pipe_launcher,
        agent_resolver=runtime._agent_resolver,
        sessions=runtime._chat_sessions,
        projects=runtime._projects,
        data_root=storage.data_dir,
        command_checker=runtime._command_checker,
        ceiling_boundary=partial(_watch_boundary, runtime, Path(storage.data_dir)),
        credential_names=runtime.environment_credential_names,
        protected_folders=partial(
            _protected_folders,
            Path(storage.data_dir),
            runtime._projects,
            runtime._agents,
        ),
    )
    runtime._cron_service.set_watch_checks(runtime._watch_checks)
    runtime._cron_service.set_webhook_secrets(storage.secrets)
    if pending_rename is not None:
        complete_pending_rename(runtime._agent_rename_services(), pending_rename)
    # Archive payloads are outside the update snapshot. Settle interrupted
    # operations after verification, before Channels, Cron and Runs start.
    if runtime.safe_startup_mode != "verification":
        runtime._archive.recover()
    if (
        runtime.safe_startup_mode is None
        and runtime._operational_producers == "enabled"
        and runtime._channel_service is not None
    ):
        runtime._start_channel_service()
    runtime._sync_channel_tool_registration()
    if runtime.safe_startup_mode is None and runtime._operational_producers == "enabled":
        runtime._start_cron_service()


def _watch_boundary(
    runtime: Runtime,
    data_dir: Path,
    ceiling: PermissionCeiling,
    agent_id: str | None,
    project_id: str | None,
    working_project_id: str | None,
) -> PermissionBoundary:
    """The boundary a Cron watch check of a job with *ceiling* runs under. Blocking.

    Only the ceiling's layers: a check runs no Agent. A command check (with the
    job's ``agent_id``) is composed like a Session of that Agent
    (``core.chat.session_permissions``): it works where the Agent works, its
    Workspace stays reachable and the Agent's configuration stays protected. A
    URL check needs no folders.
    """
    from core.chat import SessionPermissions, session_permissions

    if agent_id is None:
        permissions = SessionPermissions(
            rules=None,
            ceilings=(ceiling,),
            workdir=data_dir,
            project_root=None,
            workspace=None,
            agent_config=None,
            rule_files=(),
            allowed_skills=None,
        )
    else:
        agent = runtime.agent_resolver.resolve_agent(project_id, agent_id, require_model=False)
        project_root = (
            runtime.projects.get(working_project_id).local_cwd
            if working_project_id is not None
            else None
        )
        permissions = session_permissions(
            agent, data_dir=data_dir, project_root=project_root, ceiling=ceiling
        ).without_agent_rules()
    return permissions.boundary(
        data_dir,
        owner=None,
        loopback_port=runtime._server_port,
        own_hosts=runtime._own_server_hosts,
    )


def _command_analyzer() -> CommandAnalyzer:
    """The command analyzer of restricted Sessions, parsing with the shell's own PowerShell."""
    from core.permissions.commands.commands import CommandAnalyzer

    try:
        executable = powershell_executable(inherited_value("PATH"))
    except PowerShellAccessError:
        # The optional PowerShell parser is unavailable. Other services can still start.
        executable = None
    return CommandAnalyzer(powershell_executable=executable)
