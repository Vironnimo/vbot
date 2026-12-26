"""Authorization, execution and outcome projection for Channel Commands."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from core.channels.adapter import (
    ConversationFacts,
    InboundClaim,
    ReplyPlanFacts,
    RouteFacts,
)
from core.chat.commands import (
    CommandDispatcher,
    CommandExecutionContext,
    CommandOutcome,
    CommandUnavailability,
    PreparedCommand,
)
from core.utils.logging import get_logger
from core.utils.workers import finish_despite_cancel

if TYPE_CHECKING:
    from core.channels.config import ChannelConfig

from ._conversation_access import ChannelAccessPolicy
from ._conversation_content import _FAILED_REPLY
from ._conversation_replies import ChannelReplies
from ._conversation_routing import ChannelSessionRouting
from ._conversation_work import _QueuedPreparedCommand

_LOGGER = get_logger("channels.engine")

_NEW_SESSION_STARTED_REPLY = (
    "Started a new session. Your previous conversation has been saved and is still available."
)
_SECRET_LEFT_IN_CHAT_REPLY = (
    "{platform} keeps your message with the value in this chat, and vBot cannot remove it "
    "there: delete it yourself."
)
_SECRET_LEFT_IN_GROUP_REPLY = (
    "Everyone in this chat can read the value you sent: delete the message and change the value."
)
_SECRET_REMOVED_FROM_GROUP_REPLY = (
    "vBot removed your message; change the value if someone may have read it."
)


def _carries_secret_argument(command: PreparedCommand | None) -> bool:
    return (
        command is not None and command.secret_argument and bool((command.argument or "").strip())
    )


class ConversationCommands:
    def __init__(
        self,
        config: ChannelConfig,
        command_dispatcher: CommandDispatcher,
        access: ChannelAccessPolicy,
        routing: ChannelSessionRouting,
        replies: ChannelReplies,
    ) -> None:
        self._config = config
        self._command_dispatcher = command_dispatcher
        self._access = access
        self._routing = routing
        self._replies = replies

    async def admit(
        self,
        conversation: ConversationFacts,
        prepared_command: PreparedCommand,
        inbox_claim: InboundClaim | None,
    ) -> bool | _QueuedPreparedCommand:
        """Handle an immediate Command or return the authorized work for the FIFO."""
        # Commands are inherently addressed; group commands are gated by sender
        # authorization instead of response mode. Authorization precedes both
        # availability projection and every command side effect.
        if conversation.kind == "group" and not self._access._command_sender_authorized(
            conversation
        ):
            await self._remove_secret_message(
                prepared_command, conversation, self._routing._reply_plan_for(conversation)
            )
            _LOGGER.debug(
                "Channel command denied for member (channel=%s)",
                self._config.id,
            )
            return False
        reply_plan = self._routing._reply_plan_for(conversation)
        unavailable = self._command_dispatcher.unavailability(
            prepared_command, self._replies.reply_surface(conversation.kind)
        )
        if unavailable is not None:
            reply_plan, removal = await self._remove_secret_message(
                prepared_command, conversation, reply_plan
            )
            if inbox_claim is not None and not await inbox_claim.settle():
                return True
            await self._send_command_unavailability(reply_plan, unavailable, removal)
            return True
        if prepared_command.execution_mode == "immediate":
            pending = None
            if inbox_claim is not None:
                pending = self._replies.owe_admitted(
                    _QueuedPreparedCommand(conversation, prepared_command),
                    reply_plan,
                    inbox_claim,
                )
                if not await finish_despite_cancel(pending.recorded):
                    return True
            route, reply_plan = await self._routing._prepare_inbound_route_async(conversation)
            await self.execute_prepared_command(
                prepared_command,
                conversation,
                route,
                reply_plan,
                from_ingress=True,
            )
            await self._replies.settle_admitted(pending)
            return True
        return _QueuedPreparedCommand(conversation=conversation, command=prepared_command)

    def text_carries_secret_argument(self, text: str) -> bool:
        return text.lstrip().startswith("/") and _carries_secret_argument(
            self._command_dispatcher.prepare(text)
        )

    async def _send_command_unavailability(
        self,
        reply_plan: ReplyPlanFacts,
        unavailable: CommandUnavailability,
        removal: str | None = None,
    ) -> None:
        if unavailable.conversation == "group":
            text = f"The {unavailable.command} command is not available in group chats."
        else:
            text = (
                f"The {unavailable.command} command is not available through "
                f"{self._replies.platform_display_name()}."
            )
        if removal is not None:
            text = f"{text} {removal}"
        await self._replies.send_ingress(reply_plan, text)

    async def _remove_secret_message(
        self,
        prepared: PreparedCommand,
        conversation: ConversationFacts,
        reply_plan: ReplyPlanFacts,
    ) -> tuple[ReplyPlanFacts, str | None]:
        """Remove a message whose Command argument can hold a Secret value.

        Returns the reply plan to answer with (no longer referencing a removed
        message) and what to tell the user about the message, if anything.
        """
        if not _carries_secret_argument(prepared):
            return reply_plan, None
        removed = await self._replies.remove_inbound(
            reply_plan.platform_target, conversation.message_id
        )
        if removed:
            plan = replace(reply_plan, reply_to_message_id=None)
            if conversation.kind == "group":
                return plan, _SECRET_REMOVED_FROM_GROUP_REPLY
            return plan, None
        platform = self._replies.platform_display_name()
        if conversation.kind == "group":
            return reply_plan, _SECRET_LEFT_IN_GROUP_REPLY
        return reply_plan, _SECRET_LEFT_IN_CHAT_REPLY.format(platform=platform)

    async def execute_prepared_command(
        self,
        prepared: PreparedCommand,
        conversation: ConversationFacts,
        route: RouteFacts,
        reply_plan: ReplyPlanFacts,
        *,
        from_ingress: bool,
    ) -> None:
        """Run a Command and project its outcome.

        From the adapter's inbound handling (``from_ingress``) replies do not wait
        for a connection and Command Runs relay in the background.
        """
        send = self._replies.send_ingress if from_ingress else self._replies.send
        reply_plan, removal = await self._remove_secret_message(prepared, conversation, reply_plan)
        context = CommandExecutionContext(
            agent_id=route.agent_id,
            session_id=route.session_id,
            project_id=None,
            reply_surface=self._replies.reply_surface(
                conversation.kind, reply_plan, message_id=conversation.message_id
            ),
            sender=self._access._sender_for(conversation),
        )
        try:
            if prepared.execution_mode == "serialized":
                async with self._replies.activity(reply_plan):
                    outcome = await self._command_dispatcher.execute(prepared, context)
            else:
                outcome = await self._command_dispatcher.execute(prepared, context)
            if removal is not None and outcome.feedback is not None:
                feedback = replace(outcome.feedback, text=f"{outcome.feedback.text} {removal}")
                outcome = replace(outcome, feedback=feedback)
            await self._project_command_outcome(
                outcome,
                conversation,
                reply_plan,
                from_ingress=from_ingress,
            )
        except Exception as error:
            self._log_command_failure(prepared.name, route, reply_plan, error)
            await send(
                reply_plan, _FAILED_REPLY if removal is None else f"{_FAILED_REPLY} {removal}"
            )

    async def _project_command_outcome(
        self,
        outcome: CommandOutcome,
        conversation: ConversationFacts,
        reply_plan: ReplyPlanFacts,
        *,
        from_ingress: bool,
    ) -> None:
        send = self._replies.send_ingress if from_ingress else self._replies.send
        continued = False
        navigation = outcome.navigation
        if navigation is not None and navigation.kind in {"continue_in_session", "new_session"}:
            if navigation.agent_id != self._config.agent_id or navigation.project_id is not None:
                raise ValueError(
                    "Channel continuation navigation must stay on its configured Agent"
                )
            if navigation.kind == "new_session":
                # The conversation's next message creates the Session (``/new``).
                await self._routing._move_to_new_session_async(conversation)
            else:
                route = RouteFacts(agent_id=navigation.agent_id, session_id=navigation.session_id)
                await self._routing._apply_continuation_navigation_async(
                    route,
                    conversation,
                    reply_plan,
                )
            await send(reply_plan, _NEW_SESSION_STARTED_REPLY)
            continued = True

        if not continued and outcome.feedback is not None and outcome.feedback.text.strip():
            await send(reply_plan, outcome.feedback.text)
        for command_run in outcome.runs:
            if from_ingress:
                self._replies.spawn(self._replies.relay(command_run.run, reply_plan))
            else:
                await self._replies.relay(command_run.run, reply_plan, detached=True)

    def _log_command_failure(
        self,
        command_name: str,
        route: RouteFacts,
        reply_plan: ReplyPlanFacts,
        error: Exception,
    ) -> None:
        _LOGGER.error(
            "Channel command failed (command=%s channel=%s agent=%s): %s",
            command_name,
            reply_plan.channel_id,
            route.agent_id,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    # -- Lifecycle --------------------------------------------------------------------
