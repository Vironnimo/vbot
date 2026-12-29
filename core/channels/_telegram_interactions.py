"""Telegram keyboard snapshots and dispatch for admitted button taps."""

from __future__ import annotations

import asyncio
import contextlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any
from weakref import WeakValueDictionary

from core.channels.adapter import ConversationFacts, parse_bound_run_callback_data
from core.channels.checklist import same_checklist, toggled_checklist_buttons
from core.channels.config import ChannelError
from core.channels.engine import ChannelConversationEngine
from core.extensions import (
    CHECKLIST_PREFIX,
    RUN_TRIGGER_PREFIX,
    InteractionButton,
    InteractionEvent,
    InteractionResponder,
)
from core.utils.logging import get_logger

from ._telegram_api import (
    _markup_to_buttons,
    _TelegramInteractionResponder,
)
from ._telegram_inbound import TelegramInboundBuffer
from ._telegram_inbox import TelegramInboxClaim

_LOGGER = get_logger("channels.telegram")

_INTERACTION_ALREADY_HANDLED_REPLY = "This action was already handled."
_INTERACTION_UNAVAILABLE_REPLY = "This action is no longer available."


class TelegramInteractions:
    def __init__(
        self,
        engine: ChannelConversationEngine,
        inbound: TelegramInboundBuffer,
        interaction_dispatcher: Callable[[InteractionEvent, InteractionResponder], Awaitable[bool]]
        | None,
    ) -> None:
        self._engine = engine
        self._inbound = inbound
        # Routes a button tap to the extension registered for its callback prefix.
        # Reads the live extension registry (bound method), so an extension
        # reload/disable needs no channel re-wiring — the next tap uses the current
        # registry. None means taps are always acknowledged but never dispatched.
        self._interaction_dispatcher = interaction_dispatcher
        self._recent_keyboards: OrderedDict[
            tuple[str, str], tuple[tuple[InteractionButton, ...], ...]
        ] = OrderedDict()
        self._keyboard_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )

    def keyboard_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        return self._keyboard_locks.setdefault(key, asyncio.Lock())

    def remember_keyboard(
        self,
        key: tuple[str, str],
        buttons: Sequence[Sequence[InteractionButton]],
    ) -> None:
        self._recent_keyboards[key] = tuple(tuple(row) for row in buttons)
        self._recent_keyboards.move_to_end(key)
        if len(self._recent_keyboards) > 256:
            self._recent_keyboards.popitem(last=False)

    async def dispatch(
        self,
        bot: Any,
        callback: Any,
        conversation: ConversationFacts,
        claim: TelegramInboxClaim | None,
    ) -> None:
        data: str = callback.data
        message = callback.message
        assert conversation.message_id is not None
        reply_markup = getattr(message, "reply_markup", None)
        key = (conversation.chat_id, conversation.message_id)
        prefix = data.partition(":")[0]
        responder = _TelegramInteractionResponder(
            bot,
            callback_id=str(getattr(callback, "id", "")),
            chat_id=int(conversation.chat_id),
            message_id=int(conversation.message_id),
            channel_id=conversation.channel_id,
            reply_markup=reply_markup,
            # Extensions can also replace a keyboard with a Run button. Run taps
            # themselves settle the checklist on admission, before the close edit.
            on_keyboard_edit=None
            if prefix == RUN_TRIGGER_PREFIX
            else lambda rows: self.remember_keyboard(key, rows),
        )
        inline_keyboard = getattr(reply_markup, "inline_keyboard", None)
        text_value = getattr(message, "text", None)
        event = InteractionEvent(
            platform=conversation.platform,
            channel_id=conversation.channel_id,
            chat_id=conversation.chat_id,
            user_id=conversation.user_id,
            message_id=conversation.message_id,
            data=data,
            buttons=_markup_to_buttons(inline_keyboard),
            text=text_value if isinstance(text_value, str) else None,
            user_display_name=conversation.user_display_name,
            thread_id=conversation.thread_id,
        )

        if prefix in (CHECKLIST_PREFIX, RUN_TRIGGER_PREFIX):
            # Hold through the Bot API write and its confirmation, not just the
            # snapshot check: an older in-flight edit could undo a replacement.
            async with self.keyboard_lock(key):
                await self._handle_reserved_tap(conversation, event, responder, claim)
            return

        try:
            if self._interaction_dispatcher is not None:
                async with self._engine.external_action(
                    conversation, claim, bot_id=conversation.telegram_bot_id
                ) as admitted:
                    if admitted:
                        await self._interaction_dispatcher(event, responder)
        finally:
            if not responder.answered:
                with contextlib.suppress(ChannelError):
                    await responder.answer()

    async def _handle_reserved_tap(
        self,
        conversation: ConversationFacts,
        event: InteractionEvent,
        responder: _TelegramInteractionResponder,
        claim: TelegramInboxClaim | None,
    ) -> None:
        key = (event.chat_id, event.message_id)
        data = event.data
        prefix = data.partition(":")[0]
        snapshot = event.buttons
        # A delayed tap can arrive with either the old or the new markup. Check
        # both the layout and the tapped button before claiming a Run binding.
        # A Run tap with no markup and no local history still uses its binding.
        if snapshot or key in self._recent_keyboards or prefix == CHECKLIST_PREFIX:
            recent = self._recent_keyboards.get(key, snapshot)
            tapped = next((b for row in snapshot for b in row if b.data == data), None)
            if not any(tapped in row for row in recent) or not same_checklist(recent, snapshot):
                with contextlib.suppress(ChannelError):
                    await responder.answer(_INTERACTION_UNAVAILABLE_REPLY, alert=True)
                return
            if recent != snapshot:
                event = replace(event, buttons=recent)

        if prefix == RUN_TRIGGER_PREFIX:
            await self._inbound.flush_chat(conversation.chat_id)
            # A reserved-prefix tap wakes the agent instead of an extension. Bound
            # buttons first claim their durable origin and repoint the conversation;
            # legacy buttons keep the current Channel route. Only accepted or terminal
            # taps close the keyboard, while busy/denied taps remain retryable.
            try:
                outcome = await self._engine.trigger_interaction_reply(
                    conversation, event, inbox_claim=claim
                )
            except Exception as error:
                _LOGGER.error(
                    "Telegram Run-button handling failed (channel=%s): %s",
                    conversation.channel_id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                with contextlib.suppress(ChannelError):
                    await responder.answer(_INTERACTION_UNAVAILABLE_REPLY, alert=True)
                if claim is not None:
                    raise
                return

            answer_text = None
            answer_alert = False
            close_keyboard = outcome == "enqueued"
            if outcome == "already_handled":
                answer_text = _INTERACTION_ALREADY_HANDLED_REPLY
                close_keyboard = True
            elif outcome == "unavailable":
                answer_text = _INTERACTION_UNAVAILABLE_REPLY
                answer_alert = True
                close_keyboard = True
            with contextlib.suppress(ChannelError):
                await responder.answer(answer_text, alert=answer_alert)
            if close_keyboard:
                # A plain Extension Run button has no durable one-shot binding.
                # Ignore overlapping taps after admission, just as for Done on
                # a checklist that has not yet been edited.
                if parse_bound_run_callback_data(data) is None or any(
                    button.data.startswith(f"{CHECKLIST_PREFIX}:")
                    for row in snapshot
                    for button in row
                ):
                    self.remember_keyboard(key, ())
                with contextlib.suppress(ChannelError):
                    await responder.edit(buttons=[])
            return

        if prefix == CHECKLIST_PREFIX:
            # Poll callbacks are serialized, but their keyboards can predate earlier taps.
            buttons = toggled_checklist_buttons(event.buttons, data)
            try:
                await responder.edit(buttons=buttons)
            except ChannelError:
                with contextlib.suppress(ChannelError):
                    await responder.answer(
                        "Could not confirm the change. Check the list.", alert=True
                    )
                return
            with contextlib.suppress(ChannelError):
                await responder.answer()
            return
