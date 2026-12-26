"""Resolve cron Agent targets, check pinned Sessions and select result delivery."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from core.automation.cron import (
    CronDelivery,
    CronTargetAgentNotFoundError,
    CronTargetError,
    CronTargetProjectNotFoundError,
    CronTargetUnavailableError,
)
from core.projects import InvalidAgentAddressError, format_agent_address, parse_agent_address
from core.sessions import SessionAddress
from core.tools._cron_arguments import (
    CURRENT_SESSION,
    DEDICATED_SESSION,
    DELIVER_PLATFORM_FIELD,
    HERE,
    NEW_SESSION,
    REFUSAL_PREFIX,
    SELF_TARGET,
    CronCallRefusedError,
    refusal,
)
from core.tools.call_syntax import spelling
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
)

# session_ancestors(address) -> the Parent Sessions of a Sub-Agent Session, nearest first.
SessionAncestors = Callable[[SessionAddress], Awaitable[list[SessionAddress]]]

_TARGET_ADDRESS_RECOMMENDATION = (
    'Set "target" to an existing Agent id, or to agent@project for a member of a Project Team'
)
_TARGET_UNAVAILABLE_RECOMMENDATION = (
    'Choose another "target", or tell the user that the target Agent cannot run and why'
)


def _target_failure(error: CronTargetError | InvalidAgentAddressError) -> JsonObject:
    """Report a target failure with its precise code and target guidance."""
    recommendation = _TARGET_ADDRESS_RECOMMENDATION
    if isinstance(error, CronTargetAgentNotFoundError):
        code = "agent_not_found"
    elif isinstance(error, CronTargetProjectNotFoundError):
        code = "project_not_found"
    elif isinstance(error, CronTargetUnavailableError):
        code = "agent_unavailable"
        recommendation = _TARGET_UNAVAILABLE_RECOMMENDATION
    else:
        # A malformed address names no target that could be looked up.
        code = "invalid_arguments"
    return tool_failure(code, f"{REFUSAL_PREFIX}{str(error).rstrip('. ')}. {recommendation}.")


class _PinRefusedError(Exception):
    """A restricted Session's job would keep another Session under its rules."""


async def _check_pinned_session(
    session_ancestors: SessionAncestors | None,
    context: ToolContext,
    arguments: JsonObject,
    job: tuple[str | None, str, str | None],
) -> None:
    """Refuse a restricted Session's job that runs in a Session outside its own tree.

    The job runs under the scheduling Session's rules, and a Session a job runs
    in keeps that ceiling for all later Runs, so the job may continue only the
    calling Session or a Session of one of its Sub-Agents. ``job`` is the
    Project, Agent and Session the job runs in.
    """
    project_id, agent_id, session_id = job
    if not context.permissions.restricted or session_id is None:
        return
    pinned = SessionAddress(project_id, agent_id, session_id)
    if (project_id, agent_id, session_id) == (
        context.project_id,
        context.agent_id,
        context.session_id,
    ):
        return
    own = (
        SessionAddress(context.project_id, context.agent_id, context.session_id)
        if context.session_id is not None
        else None
    )
    if own is not None and session_ancestors is not None and own in await session_ancestors(pinned):
        return
    reason = (
        f'Session "{pinned.session_id}": the job runs under your permission rules, and that '
        "Session would keep them for all its later Runs."
    )
    if "session" in arguments:
        raise _PinRefusedError(
            refusal(
                f"the permission rules refuse running a job in {reason} Pin a job only to "
                'this conversation ("current") or a Session of your Sub-Agents.',
                arguments,
                session=NEW_SESSION,
            )
        )
    raise _PinRefusedError(
        f"{REFUSAL_PREFIX}the permission rules refuse changing a job that runs in {reason} "
        "If the task needs this change, tell the user."
    )


def _target_agent(context: ToolContext, target: str) -> tuple[str, str | None]:
    """The Agent and Project a target names; "self" is the calling Agent."""
    if target == SELF_TARGET:
        return context.agent_id, context.project_id
    return parse_agent_address(target)


def _session_id(
    context: ToolContext, arguments: JsonObject, agent_id: str, project_id: str | None
) -> str | None:
    """The Session a call pins the job to; new and dedicated have no pinned id."""
    session: str = arguments["session"]
    if session in (NEW_SESSION, DEDICATED_SESSION):
        return None
    if session != CURRENT_SESSION:
        return session.removeprefix("id:")
    if (agent_id, project_id) != (context.agent_id, context.project_id):
        raise CronCallRefusedError(
            refusal(
                'session "current" is your conversation, so a job of '
                f"{format_agent_address(agent_id, project_id)} cannot continue it.",
                arguments,
                session=NEW_SESSION,
            )
        )
    if context.session_id is None:
        raise CronCallRefusedError(
            f"{REFUSAL_PREFIX}this call has no current Session. Pass a Session id to continue "
            'that Session, or "new" for a new Session per run.'
        )
    return context.session_id


def default_job_delivery(context: ToolContext) -> tuple[CronDelivery, str | None]:
    """Deliver personal reminders to the same surface as a job created here."""
    return _delivery(context, {}, context.agent_id, context.project_id)


def _delivery(
    context: ToolContext, arguments: JsonObject, agent_id: str, project_id: str | None
) -> tuple[CronDelivery, str | None]:
    """Where a call sends the job's answers, with a note when here is not this chat.

    here is the chat this Run answers, when the job runs as the Agent whose Channel
    it is; outside a chat it is vBot.
    """
    choice = arguments.get("deliver", HERE)
    if choice != HERE:
        return CronDelivery(kind=choice), None
    surface = context.reply_surface
    chat = (
        surface
        if surface is not None
        and surface.kind == "channel"
        and surface.channel_id
        and surface.platform_target
        else None
    )
    platform = arguments.get(DELIVER_PLATFORM_FIELD)
    if platform is not None and (chat is None or spelling(chat.platform or "") != platform):
        raise CronCallRefusedError(
            refusal(
                f"this conversation is not a {platform} chat, and a job delivers each run's "
                "answer only to this conversation (here), to vBot (app) or nowhere (none).",
                arguments,
                deliver="app",
            )
        )
    if chat is None:
        note = (
            "Outside a Channel chat, here uses app. "
            "Each run's answer appears in its Session in vBot."
            if "deliver" in arguments
            else None
        )
        return CronDelivery(kind="app"), note
    assert chat.channel_id is not None and chat.platform_target is not None
    if (agent_id, project_id) != (context.agent_id, None):
        target = format_agent_address(agent_id, project_id)
        if "deliver" in arguments:
            raise CronCallRefusedError(
                refusal(
                    f"this chat belongs to your Channel, so a job of {target} cannot deliver here.",
                    arguments,
                    deliver="app",
                )
            )
        return (
            CronDelivery(kind="app"),
            f"Each run's answer goes to vBot: this chat belongs to your Channel, not to {target}.",
        )
    return (
        CronDelivery(
            kind="chat",
            channel_id=chat.channel_id,
            platform=chat.platform,
            platform_target="self" if chat.platform == "whatsapp" else chat.platform_target,
            whatsapp_route=chat.platform_target if chat.platform == "whatsapp" else None,
            thread_id=chat.thread_id,
        ),
        None,
    )
