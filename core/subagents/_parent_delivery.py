"""Submit an explicit Parent message and restore the child reply target."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from core.chat.messages import SubAgentMessage
from core.sessions import (
    SessionAddress,
    SessionNotFoundError,
)
from core.subagents._constants import (
    MESSAGE_PARENT_DELIVERY_UNAVAILABLE_MESSAGE,
    MESSAGE_PARENT_QUEUED_NOTE,
    MESSAGE_PARENT_REPLY_TARGET_UNCONFIRMED_NOTE,
    PARENT_MESSAGE_SECTION_TEMPLATE,
)
from core.subagents._delegation import _caller
from core.subagents.links import SubAgentLink
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
    tool_success,
)
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.workers import finish_despite_cancel

if TYPE_CHECKING:
    from core.subagents.subagents import SubAgentCoordinator


_LOGGER = get_logger("subagents")


async def deliver_to_parent(
    coordinator: SubAgentCoordinator, context: ToolContext, link: SubAgentLink, content: str
) -> JsonObject:
    caller = _caller(context)
    parent = link.parent
    activity = await coordinator._activities.ensure(
        caller, link.generation_id, parent=parent, parent_generation_id=link.parent_generation_id
    )
    delivery_id = new_id("subagent-message")
    delivery = coordinator._trigger_service.submit_completion(
        parent,
        notice_id=delivery_id,
        origin_run_id=context.run_id,
        expected_session_generation_id=link.parent_generation_id,
        body=PARENT_MESSAGE_SECTION_TEMPLATE.format(
            id=link.id,
            title=link.title or link.id,
            delivery_id=delivery_id,
            content=content,
        ),
        execution_owner=context.execution_owner,
        subagent_message=SubAgentMessage(
            subagent_id=link.id,
            title=link.title or link.id,
            content=content,
            delivery_id=delivery_id,
            agent_id=caller.agent_id,
            session_id=caller.session_id,
            project_id=caller.project_id,
        ),
    )
    delivery.add_done_callback(_log_message_delivery)
    if activity is not None:
        activity.track_delivery(
            delivery, delivery_id=delivery_id, run_id=context.run_id, parent=parent
        )
    if delivery.cancelled():
        return tool_failure("delivery_unavailable", MESSAGE_PARENT_DELIVERY_UNAVAILABLE_MESSAGE)
    # Once accepted, cancellation must not leave the message sent but its answer
    # still addressed to the user. The Session lock orders this with steering.
    try:
        confirmed = await finish_despite_cancel(
            _resume_parent_replies(coordinator, caller, link.generation_id)
        )
    except Exception:
        _LOGGER.exception(
            "Could not confirm the reply target after queueing Parent message %s", delivery_id
        )
        confirmed = False
    note = MESSAGE_PARENT_QUEUED_NOTE if confirmed else MESSAGE_PARENT_REPLY_TARGET_UNCONFIRMED_NOTE
    return tool_success({"status": "queued", "delivery_id": delivery_id, "note": note})


async def _resume_parent_replies(
    coordinator: SubAgentCoordinator, address: SessionAddress, generation_id: str | None
) -> bool:
    sessions = coordinator._runtime.chat_sessions
    async with sessions.write_lock(address):
        try:
            session = await sessions.get_async(address)
            if session.generation_id != generation_id:
                return False
            await session.append_many_async([], subagent_reply_target="parent")
        except SessionNotFoundError:
            return False
        coordinator._forwarding.notify_changed(address)
        return True


def _log_message_delivery(delivery: asyncio.Future[None]) -> None:
    if delivery.cancelled() or delivery.exception() is None:
        return
    _LOGGER.warning("Sub-Agent message to its Parent failed: %s", delivery.exception())
