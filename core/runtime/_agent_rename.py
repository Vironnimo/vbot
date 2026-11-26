"""Identity Agent rename across every owner that references the Agent id.

The Agent store owns the rename record and the Agent-owned half of a rename: the
Agent tree and config, its Sessions, Sub-Agent parent links, the roster order and
delegation allow-lists (``AgentStore.rename``). Channels, Cron and Bootstrap each
hold references to the Agent id that their owners retarget. Runtime owns every
one of these services, so it orders the two halves: the Agent-owned half first,
so references always name an existing Agent, then the references, then the
record is finished. The running Channel, Cron and Bootstrap services keep their
state on the Event Loop, so a live rename runs there: it reads and changes their
references on the loop and runs each blocking step of the Agent store as its own
call on the Session database's pool. No step holds a pool worker while it waits
for the loop, because the reference steps need that same pool (Cron checks
Sessions there).

Every step selects only what still names the id it replaces, so repeating a
direction converges and reversing the ids reverts it. A failure reverts the whole
rename; a process that dies mid-rename leaves the record, and the next start
completes its direction (:func:`complete_pending_rename`). Because a revert moves
everything that names the new id back, a rename is refused while a reference of
another owner still names the new id (:func:`identity_agent_references`);
``AgentStore.rename`` removes delegation allow-list entries naming it instead.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from core.agents import Agent, AgentRename, AgentStore
from core.automation import BootstrapService, CronService
from core.automation.bootstrap import TERMINAL_BOOTSTRAP_STATUSES
from core.automation.cron import TERMINAL_CRON_JOB_STATUSES
from core.automation.inputs import DirectInputService
from core.channels import ChannelService
from core.database import SnapshotBarrier
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import ChatSessionManager
from core.skills.policy import SkillPolicyService
from core.tools.command_manager import CommandManager
from core.tools.portal_registry import PortalRegistry
from core.tools.terminal_manager import TerminalManager
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

_LOGGER = get_logger("runtime.agent_rename")


@dataclass(frozen=True)
class AgentRenameServices:
    """The owners one Identity Agent rename changes."""

    agents: AgentStore
    sessions: ChatSessionManager
    channels: ChannelService
    cron: CronService
    bootstrap: BootstrapService
    snapshot_barrier: SnapshotBarrier
    # None while startup builds the owners; no Terminal Session, command or
    # Portal survives a restart.
    terminals: TerminalManager | None
    commands: CommandManager | None
    portals: PortalRegistry | None
    # Agent Secret grants to the Agent and its Sessions.
    secrets: AgentSecrets | None = None
    inputs: DirectInputService | None = None
    skill_policy: SkillPolicyService | None = None


@dataclass(frozen=True)
class AgentRenameOutcome:
    """One completed Identity Agent rename and the references it moved."""

    agent: Agent
    session_ids: tuple[str, ...]
    channel_ids: tuple[str, ...]
    cron_job_ids: tuple[str, ...]
    bootstrap_job_ids: tuple[str, ...]
    policy_agent_ids: tuple[str, ...]
    session_link_count: int
    terminal_count: int
    command_count: int
    input_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class _References:
    channel_ids: tuple[str, ...]
    cron_job_ids: tuple[str, ...]
    bootstrap_job_ids: tuple[str, ...]
    terminal_count: int = 0
    command_count: int = 0
    input_ids: tuple[str, ...] = ()


async def rename_identity_agent(
    services: AgentRenameServices, agent_id: str, new_agent_id: str
) -> AgentRenameOutcome:
    """Rename one Identity Agent and every reference to it as one recoverable change.

    Runs on the Event Loop that owns the running Channel, Cron and Bootstrap
    services, whose references it reads and changes there; each blocking
    step of the Agent store is one call on the Session database's pool. The caller
    holds the Run admission guards of both ids. A failure reverts every change
    before it is raised, and a cancelled caller waits until the rename or its
    revert has settled. The rename, every reference change and any revert form
    one compound mutation, so a data snapshot copies the Sessions and the
    documents either before or after all of it.
    """
    return await settle_before_cancelling(_rename(services, agent_id, new_agent_id))


async def identity_agent_references(
    services: AgentRenameServices, agent_id: str
) -> tuple[str, ...]:
    """Name references outside the Agent store that would follow an id's rename.

    This is the selection a rename retargets, labelled ``channel:<id>``,
    ``cron:<id>`` and ``bootstrap:<id>`` and sorted: Channels that answer as the
    Identity Agent and its non-terminal identity Cron and Bootstrap jobs, Secret
    grants, Task inputs and stored Skill Policy entries. Runs on the Event Loop
    that owns the jobs; Channel configs and Skill Policy are read off it.
    """
    references = [
        f"channel:{channel.id}"
        for channel in await services.channels.list_channels_async()
        if channel.agent_id == agent_id
    ]
    references.extend(
        f"cron:{job_id}"
        for job_id in _identity_job_ids(services.cron, agent_id, TERMINAL_CRON_JOB_STATUSES)
    )
    references.extend(
        f"bootstrap:{job_id}"
        for job_id in _identity_job_ids(services.bootstrap, agent_id, TERMINAL_BOOTSTRAP_STATUSES)
    )
    if services.secrets is not None:
        references.extend(
            f"secret:{secret.name}" for secret in services.secrets.naming_identity_agent(agent_id)
        )
    if services.inputs is not None:
        references.extend(
            f"input:{row['id']}"
            for row in services.inputs.list_inputs()
            if row["agent_id"] == agent_id and row.get("project_id") is None
        )
    if services.skill_policy is not None and await services.sessions.run_async(
        services.skill_policy.references_agent, agent_id
    ):
        references.append(f"skill-policy:{agent_id}")
    return tuple(sorted(references))


def complete_pending_rename(services: AgentRenameServices, rename: AgentRename) -> None:
    """Finish a rename whose Agent-owned half ``AgentStore.recover_rename`` completed.

    Runs during startup, before Channels and Cron start. References are
    retargeted in the record's direction; when that fails, the rename is reverted
    instead. A rename that reaches neither end keeps its record for the next start.
    """
    try:
        _retarget_references(services, rename)
    except Exception as error:
        _LOGGER.warning(
            "Agent rename could not be completed after restart; reverting it "
            "(agent=%s new_agent=%s): %s",
            rename.old_id,
            rename.new_id,
            error,
        )
        try:
            rename = services.agents.revert_rename(rename)
            _retarget_references(services, rename)
        except Exception as revert_error:
            _LOGGER.error(
                "Agent rename recovery failed; the next start retries it (agent=%s new_agent=%s)",
                rename.old_id,
                rename.new_id,
                exc_info=(type(revert_error), revert_error, revert_error.__traceback__),
            )
            return
    if not _finish(services, rename):
        return
    _LOGGER.info(
        "Agent rename %s after restart (agent=%s new_agent=%s)",
        "rolled back" if rename.rollback else "completed",
        rename.old_id,
        rename.new_id,
    )


async def _rename(
    services: AgentRenameServices, agent_id: str, new_agent_id: str
) -> AgentRenameOutcome:
    async with services.snapshot_barrier.compound_mutation_async():
        return await _rename_and_retarget(services, agent_id, new_agent_id)


async def _rename_and_retarget(
    services: AgentRenameServices, agent_id: str, new_agent_id: str
) -> AgentRenameOutcome:
    external_references = await identity_agent_references(services, new_agent_id)
    async with services.channels.owed_reply_route_lock:
        reply_keys = await services.channels.owed_reply_keys_moving_with_agent(agent_id)
        result = await services.sessions.run_async(
            services.agents.rename,
            agent_id,
            new_agent_id,
            external_references=external_references,
            channel_reply_keys=reply_keys,
        )
        try:
            await _retarget_owed_replies(services, result.rename)
        except Exception as error:
            reverse = await _revert_session_scope(services, result.rename, error)
            if reverse is not None:
                await services.sessions.run_async(_finish, services, reverse)
            raise
    try:
        references = await _retarget_on_loop(services, result.rename)
    except Exception as error:
        await _revert(services, result.rename, error)
        raise
    await services.sessions.run_async(_finish, services, result.rename)
    outcome = AgentRenameOutcome(
        agent=result.agent,
        session_ids=result.session_ids,
        channel_ids=references.channel_ids,
        cron_job_ids=references.cron_job_ids,
        bootstrap_job_ids=references.bootstrap_job_ids,
        policy_agent_ids=result.policy_agent_ids,
        session_link_count=result.session_link_count,
        terminal_count=references.terminal_count,
        command_count=references.command_count,
        input_ids=references.input_ids,
    )
    _LOGGER.info(
        "Agent renamed (agent=%s new_agent=%s sessions=%s channels=%s cron=%s "
        "bootstrap=%s policies=%s session_links=%s terminals=%s commands=%s)",
        agent_id,
        new_agent_id,
        len(outcome.session_ids),
        len(outcome.channel_ids),
        len(outcome.cron_job_ids),
        len(outcome.bootstrap_job_ids),
        len(outcome.policy_agent_ids),
        outcome.session_link_count,
        outcome.terminal_count,
        outcome.command_count,
    )
    return outcome


async def _revert(services: AgentRenameServices, rename: AgentRename, error: Exception) -> None:
    """Revert a live rename whose references failed; the next start finishes a failed revert."""
    async with services.channels.owed_reply_route_lock:
        reverse = await _revert_session_scope(services, rename, error)
    if reverse is None:
        return
    try:
        await _retarget_on_loop(services, reverse)
    except Exception as revert_error:
        _log_rollback_failure(rename, error, revert_error)
        return
    await services.sessions.run_async(_finish, services, reverse)


async def _revert_session_scope(
    services: AgentRenameServices, rename: AgentRename, error: Exception
) -> AgentRename | None:
    """Move the Sessions and their owed reply routes back under the same lease."""
    try:
        reverse = await services.sessions.run_async(services.agents.revert_rename, rename)
        await _retarget_owed_replies(services, reverse)
    except Exception as revert_error:
        _log_rollback_failure(rename, error, revert_error)
        return None
    return reverse


def _log_rollback_failure(rename: AgentRename, error: Exception, revert_error: Exception) -> None:
    _LOGGER.error(
        "Agent rename rollback incomplete; the next start finishes it "
        "(agent=%s new_agent=%s error=%s)",
        rename.old_id,
        rename.new_id,
        error,
        exc_info=(type(revert_error), revert_error, revert_error.__traceback__),
    )


async def _retarget_owed_replies(services: AgentRenameServices, rename: AgentRename) -> None:
    await services.channels.retarget_owed_run_replies_async(
        rename.source_id, rename.target_id, rename.channel_reply_keys
    )


def _finish(services: AgentRenameServices, rename: AgentRename) -> bool:
    """Remove the record of a rename that reached one end; a failure only defers that."""
    try:
        services.agents.finish_rename(rename)
    except Exception as error:
        _LOGGER.error(
            "Agent rename record could not be removed; the next start removes it "
            "(agent=%s new_agent=%s)",
            rename.old_id,
            rename.new_id,
            exc_info=(type(error), error, error.__traceback__),
        )
        return False
    return True


def _retarget_references(services: AgentRenameServices, rename: AgentRename) -> _References:
    """Point every stored reference owner at the target id.

    Only non-terminal jobs that target the Identity Agent itself move: completed
    history stays as it ran, and a Project-qualified job targets that Project's
    Team Agent. The chat messages any job still holds for the Agent's Channels
    move with those Channels, also in jobs that do not move. For a rename that
    completes at startup, before any owner has started: each owner changes its
    stored references directly. Blocking.
    """
    source, target = rename.source_id, rename.target_id
    services.channels.retarget_owed_run_replies(source, target, rename.channel_reply_keys)
    channel_ids = services.channels.retarget_agent(source, target)
    cron_job_ids = _identity_job_ids(services.cron, source, TERMINAL_CRON_JOB_STATUSES)
    for job_id in cron_job_ids:
        services.cron.retarget_agent(job_id, target)
    # Chat messages still waiting in other jobs follow the Agent's Channels too.
    services.cron.retarget_notifications(source, target)
    bootstrap_job_ids = _identity_job_ids(services.bootstrap, source, TERMINAL_BOOTSTRAP_STATUSES)
    for job_id in bootstrap_job_ids:
        services.bootstrap.retarget_agent(job_id, target)
    input_ids = (
        services.inputs.retarget_agent(source, target) if services.inputs is not None else ()
    )
    if services.secrets is not None:
        services.secrets.retarget_agent(source, target)
    if services.skill_policy is not None:
        services.skill_policy.retarget_agent(source, target)
    return _References(
        channel_ids=channel_ids,
        cron_job_ids=cron_job_ids,
        bootstrap_job_ids=bootstrap_job_ids,
        input_ids=input_ids,
    )


async def _retarget_on_loop(services: AgentRenameServices, rename: AgentRename) -> _References:
    """:func:`_retarget_references` on the Event Loop, which owns the started owners' state.

    The live Terminal Sessions, Portals and commands of the Agent's Sessions
    move as well, so their cleanup and their completion notices follow the
    Sessions to the new id.
    """
    source, target = rename.source_id, rename.target_id
    # A running Channel service rebuilds each adapter; a stopped one only
    # rewrites the configs and starts none.
    channel_ids = await services.channels.retarget_agent_async(source, target)
    cron_job_ids = _identity_job_ids(services.cron, source, TERMINAL_CRON_JOB_STATUSES)
    for job_id in cron_job_ids:
        await services.cron.retarget_agent_async(job_id, target)
    await services.cron.retarget_notifications_async(source, target)
    bootstrap_job_ids = _identity_job_ids(services.bootstrap, source, TERMINAL_BOOTSTRAP_STATUSES)
    for job_id in bootstrap_job_ids:
        # Bootstrap changes its jobs synchronously on the Event Loop.
        services.bootstrap.retarget_agent(job_id, target)
    input_ids = (
        await services.sessions.run_async(services.inputs.retarget_agent, source, target)
        if services.inputs is not None
        else ()
    )
    if services.secrets is not None:
        # A Secret Store write blocks.
        await asyncio.to_thread(services.secrets.retarget_agent, source, target)
    if services.skill_policy is not None:
        await services.sessions.run_async(services.skill_policy.retarget_agent, source, target)
    terminals = services.terminals
    terminal_count = (
        0 if terminals is None else await terminals.transfer_agent_scope(source, target)
    )
    if services.portals is not None:
        services.portals.transfer_agent_scope(source, target)
    commands = services.commands
    command_count = 0 if commands is None else await commands.transfer_agent_scope(source, target)
    return _References(
        channel_ids=channel_ids,
        cron_job_ids=cron_job_ids,
        bootstrap_job_ids=bootstrap_job_ids,
        input_ids=input_ids,
        terminal_count=terminal_count,
        command_count=command_count,
    )


def _identity_job_ids(
    service: CronService | BootstrapService, agent_id: str, terminal_statuses: frozenset[str]
) -> tuple[str, ...]:
    """Return the ids of the non-terminal jobs that target the Identity Agent ``agent_id``."""
    return tuple(
        job.id
        for job in service.list_jobs()
        if job.agent_id == agent_id
        and job.project_id is None
        and getattr(job, "status", "active") not in terminal_statuses
    )
