"""Agent, Session, Working Project and SSH checks for Cron targets."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from core.automation._cron_delivery import (
    check_chat_delivery,
    check_email_channel,
)
from core.automation._cron_execution import _missing_session_text
from core.automation._cron_jobs import (
    CronJob,
    CronJobValidationError,
    _target_validation_error,
)
from core.projects import (
    AgentResolutionError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
    WorkingProjectMissingError,
    format_agent_address,
)
from core.projects._ssh_repository import with_source_access
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SessionAddress,
)

if TYPE_CHECKING:
    from core.automation.cron import CronService
    from core.computers.ssh import SshDirectory


def missing_target(service: CronService, job: CronJob) -> str | None:
    """Say which part of the job's target no longer exists, if one does; blocking."""
    if job.owner is not None:
        return None
    target = format_agent_address(job.agent_id, job.project_id)
    if service._agent_resolver is not None:
        agent = None
        try:
            agent = service._agent_resolver.resolve_agent(
                job.project_id, job.agent_id, require_model=False
            )
        except ResolutionProjectNotFoundError:
            return f"Project {job.project_id} no longer exists"
        except ResolutionAgentNotFoundError:
            return f"Agent {target} no longer exists"
        except AgentResolutionError:
            pass  # It exists but cannot run now; the fire records why.
        if (
            agent is not None
            and job.project_id is None
            and (job.session_id is not None or job.working_project_id is not AGENT_DEFAULT_PROJECT)
        ):
            try:
                service._agent_resolver.resolve_working_project(
                    None, agent, session_id=job.session_id, requested=job.working_project_id
                )
            except WorkingProjectMissingError as error:
                return f"Project {error.project_id} no longer exists"
            except ResolutionProjectNotFoundError:
                return f"Project {job.working_project_id} no longer exists"
            except AgentResolutionError:
                pass
    if (
        job.session_id is not None
        and service._sessions is not None
        and not service._sessions.exists(
            SessionAddress(
                project_id=job.project_id, agent_id=job.agent_id, session_id=job.session_id
            )
        )
    ):
        return f"Session {job.session_id} of {target} no longer exists"
    return None


async def check_ssh_target(
    service: CronService, job: CronJob, allowed: SshDirectory | Literal["operator"] | None
) -> None:
    if allowed == "operator" or job.owner is not None:
        return
    target = await configured_directory(service, job)
    if target != allowed:
        raise CronJobValidationError(
            "This job targets a different SSH working directory. Ask the user to schedule it."
        )


async def configured_directory(service: CronService, job: CronJob) -> SshDirectory | None:
    if service._ssh_target is None:
        return None
    try:
        if service._sessions is not None:
            return await service._sessions.run_async(service._ssh_target, job)
        return service._ssh_target(job)
    except Exception as error:
        raise _target_validation_error(job, error) from error


async def validate_references_async(
    service: CronService,
    job: CronJob,
    *,
    check_delivery: bool = False,
    bind_delivery: bool = False,
    check_email: bool = False,
    snapshot_new: bool = False,
    allowed_ssh_directory: SshDirectory | Literal["operator"] | None = None,
) -> None:
    """Event-Loop-safe :func:`validate_references`: its reads use the Session pool.

    With ``check_delivery``, a chat delivery's Channel must exist and belong
    to the job's Agent; with ``check_email``, so must an email job's email
    Channel.
    """
    validate = partial(validate_references, service, snapshot_new=snapshot_new)
    scope = True if allowed_ssh_directory == "operator" else allowed_ssh_directory or False
    if service._sessions is None:
        with_source_access(scope, validate, job)
    else:
        await service._sessions.run_async(with_source_access, scope, validate, job)
    if check_delivery:
        await check_chat_delivery(job, service._chats, bind_platform=bind_delivery)
    if check_email:
        await check_email_channel(job, service._chats)
    # A default can change during resolution. Check the selected binding
    # after capturing the Project id this job will actually persist.
    await check_ssh_target(service, job, allowed_ssh_directory)


def validate_references(service: CronService, job: CronJob, *, snapshot_new: bool = False) -> None:
    """Refuse a job whose target Agent or selected Session is unavailable. Blocking."""
    if job.owner is not None:
        return
    if service._agent_resolver is not None:
        try:
            kwargs: dict[str, Any] = {}
            if job.session_id is not None:
                kwargs["session_id"] = job.session_id
            if (settings := job.run_settings()) is not None:
                kwargs["run_overrides"] = settings
            agent = service._agent_resolver.resolve_agent(job.project_id, job.agent_id, **kwargs)
            choose_new = snapshot_new and job.session_id is None and job.project_id is None
            if job.project_id is None and (
                choose_new
                or job.session_id is not None
                or job.working_project_id is not AGENT_DEFAULT_PROJECT
            ):
                actual = service._agent_resolver.resolve_working_project(
                    job.project_id,
                    agent,
                    session_id=job.session_id,
                    requested=job.working_project_id,
                )
                if (
                    job.session_id is not None
                    and job.working_project_id is not AGENT_DEFAULT_PROJECT
                    and actual != job.working_project_id
                ):
                    raise CronJobValidationError("A pinned Session keeps its own Working Project")
                if choose_new:
                    job.working_project_id = actual
        except Exception as error:
            if isinstance(error, CronJobValidationError):
                raise
            raise _target_validation_error(job, error) from error
    elif (
        snapshot_new
        and job.session_id is None
        and job.project_id is None
        and job.working_project_id is AGENT_DEFAULT_PROJECT
    ):
        job.working_project_id = None
    if (
        job.session_id is not None
        and service._sessions is not None
        and not service._sessions.exists(
            SessionAddress(
                project_id=job.project_id, agent_id=job.agent_id, session_id=job.session_id
            )
        )
    ):
        raise CronJobValidationError(_missing_session_text(job))
