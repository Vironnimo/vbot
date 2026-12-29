"""Prepare queued text, quoted content and media after FIFO admission."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from core.channels.adapter import (
    ConversationFacts,
    QuotedMessageFacts,
    ReplyPlanFacts,
    RouteFacts,
)
from core.channels.platforms import call_transport
from core.chat.content_blocks import ContentBlock, TextBlock
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.attachments import AttachmentStore
    from core.channels.config import ChannelConfig

from ._conversation_access import ChannelAccessPolicy
from ._conversation_commands import ConversationCommands
from ._conversation_content import (
    _FAILED_REPLY,
    _media_failure_reply,
    _sender_tag,
)
from ._conversation_origins import ConversationOrigins
from ._conversation_replies import ChannelReplies
from ._conversation_routing import ChannelSessionRouting
from ._conversation_work import (
    _QueuedInboundMedia,
    _QueuedInboundMessage,
)
from ._group_attachments import GroupAttachmentKeyError, group_content_has_key

_LOGGER = get_logger("channels.engine")

_GROUP_KEY_REPLY = (
    "A secret was shared in this group. Rotate it and send its replacement privately."
)
_QUOTED_MESSAGE_PREFIX = "[quoted-message]"
_QUOTED_MESSAGE_UNAVAILABLE = "[quoted-message unavailable]"


class ConversationInputs:
    def __init__(
        self,
        config: ChannelConfig,
        access: ChannelAccessPolicy,
        routing: ChannelSessionRouting,
        replies: ChannelReplies,
        origins: ConversationOrigins,
        commands: ConversationCommands,
        attachment_store: AttachmentStore | None,
    ) -> None:
        self._config = config
        self._access = access
        self._routing = routing
        self._replies = replies
        self._origins = origins
        self._commands = commands
        self._attachment_store = attachment_store

    async def remove_group_key(
        self, plan: ReplyPlanFacts, target: str, message_id: str | None
    ) -> ReplyPlanFacts:
        removed = await self._replies.remove_inbound(target, message_id)
        if removed and (target, message_id) == (plan.platform_target, plan.reply_to_message_id):
            return replace(plan, reply_to_message_id=None)
        return plan

    async def process_queued_message(self, queued: _QueuedInboundMessage) -> None:
        # Prepared commands have their own queued-work type; only plain messages
        # reach this path, so processing goes straight to trigger/relay.
        route, reply_plan = await self._message_route(queued.conversation)
        if route is None:
            await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
            return
        await self._relay_inbound(queued, route, reply_plan, queued.message.content)

    async def _relay_inbound(
        self,
        queued: _QueuedInboundMessage | _QueuedInboundMedia,
        route: RouteFacts,
        reply_plan: ReplyPlanFacts,
        content: str | list[ContentBlock],
    ) -> None:
        if queued.conversation.kind == "group" and queued.raw_message is not None:
            try:
                transport = await self._replies.ready_transport(reply_plan.platform_target)
                quoted = await call_transport(
                    self._config, transport.build_quoted_message, queued.raw_message
                )
                if (
                    quoted is not None
                    and quoted.content
                    and await group_content_has_key(
                        quoted.content,
                        self._attachment_store,
                        self._commands.text_carries_secret_argument,
                    )
                ):
                    raise GroupAttachmentKeyError(quoted.message_id)
            except GroupAttachmentKeyError as error:
                reply_plan = await self.remove_group_key(
                    reply_plan, queued.conversation.chat_id, error.message_id
                )
                await self._replies.answer_admitted(queued.pending, reply_plan, _GROUP_KEY_REPLY)
                return
            except Exception as error:
                _LOGGER.warning(
                    "Channel quoted attachment processing failed (channel=%s): %s",
                    self._config.id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                quoted = QuotedMessageFacts(
                    user_id=None,
                    user_display_name=None,
                    content=None,
                )
            if quoted is not None:
                if isinstance(content, str):
                    content = [TextBlock(type="text", text=content)]
                content.extend(await self._quoted_blocks(queued.conversation, quoted))

        if queued.conversation.reply_origin is not None and not await self._origins.origin_route(
            queued.conversation, route, button=False
        ):
            await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
            return
        await self._replies.trigger_and_relay(
            route,
            reply_plan,
            content,
            conversation=queued.conversation,
            sender=self._access._sender_for(queued.conversation),
            waiting_work_admission=queued.admission,
            pending=queued.pending,
            origin_bot_id=(
                queued.conversation.telegram_bot_id if queued.conversation.reply_origin else None
            ),
            start_guard=(
                self._origins.origin_start_guard(queued.conversation, route)
                if queued.conversation.reply_origin is not None
                else None
            ),
        )

    async def _message_route(
        self, conversation: ConversationFacts
    ) -> tuple[RouteFacts | None, ReplyPlanFacts]:
        origin = conversation.reply_origin
        if origin is None:
            return await self._routing._prepare_inbound_route_async(conversation)
        reply_plan = self._routing._reply_plan_for(conversation)
        return await self._origins.process_origin(conversation, origin, reply_plan), reply_plan

    async def _quoted_blocks(
        self,
        conversation: ConversationFacts,
        quoted: QuotedMessageFacts,
    ) -> list[ContentBlock]:
        if quoted.content is None or quoted.user_id is None:
            return [TextBlock(type="text", text=_QUOTED_MESSAGE_UNAVAILABLE)]

        quoted_conversation = await self._access._snapshot_group_sender(
            replace(
                conversation,
                user_id=quoted.user_id,
                user_display_name=quoted.user_display_name,
                sender_role=None,
                message_id=None,
                mentioned_bot=False,
                is_reply_to_bot=False,
            )
        )
        quoted_sender = self._access._sender_for(quoted_conversation)
        if quoted_sender is None:
            raise AssertionError("quoted group message must have a sender")
        return [
            TextBlock(
                type="text",
                text=f"{_QUOTED_MESSAGE_PREFIX} {_sender_tag(quoted_sender)}:",
            ),
            *quoted.content,
        ]

    async def process_queued_media(self, queued: _QueuedInboundMedia) -> None:
        route, reply_plan = await self._message_route(queued.conversation)
        if route is None:
            await self._replies.answer_admitted(queued.pending, reply_plan, _FAILED_REPLY)
            return
        # Per-message handling: one failing album item must not drop its siblings,
        # and every failure produces user-visible feedback instead of silence.
        content_blocks: list[ContentBlock] = []
        if queued.companion_text is not None:
            content_blocks.append(TextBlock(type="text", text=queued.companion_text))
        failure_replies: list[str] = []
        missing: list[str] = []
        rejected = False
        for index, (message, source) in enumerate(
            zip(queued.messages, queued.message_ids, strict=True), start=1
        ):
            try:
                transport = await self._replies.ready_transport(reply_plan.platform_target)
                blocks = await call_transport(self._config, transport.build_media_blocks, message)
                if queued.conversation.kind == "group" and await group_content_has_key(
                    blocks, self._attachment_store, self._commands.text_carries_secret_argument
                ):
                    raise GroupAttachmentKeyError(source)
                content_blocks.extend(blocks)
            except GroupAttachmentKeyError:
                rejected = True
                reply_plan = await self.remove_group_key(
                    reply_plan, queued.conversation.chat_id, source
                )
            except Exception as error:
                _LOGGER.warning(
                    "Channel inbound media processing failed (channel=%s): %s",
                    self._config.id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                failure_replies.append(_media_failure_reply(error))
                missing.append(str(index))

        if rejected:
            await self._replies.answer_admitted(queued.pending, reply_plan, _GROUP_KEY_REPLY)
            return

        for reply in dict.fromkeys(failure_replies):
            await self._replies.send(reply_plan, reply)

        if not content_blocks:
            return
        if missing:
            content_blocks.append(
                TextBlock(
                    type="text", text=f"[Unavailable attachments by position: {', '.join(missing)}]"
                )
            )
        await self._relay_inbound(queued, route, reply_plan, content_blocks)
