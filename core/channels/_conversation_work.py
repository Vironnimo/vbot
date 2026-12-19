"""Conversation transport contract and admitted Channel work payloads."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import uuid4

from core.channels.adapter import (
    ConversationFacts,
    MessageFacts,
    QuotedMessageFacts,
    RouteFacts,
)
from core.chat.commands import (
    PreparedCommand,
)
from core.chat.content_blocks import ContentBlock
from core.extensions import InteractionButton
from core.runs import (
    WaitingWorkAdmission,
)


class ConversationTransport(Protocol):
    """Platform I/O surface the engine drives.

    An adapter or its transport component implements this; the engine stays free of platform
    libraries. Raw platform
    messages are opaque to the engine and only ``build_media_blocks`` understands them.
    """

    @property
    def platform_display_name(self) -> str:
        """Human-facing platform name used verbatim in reply and reminder text."""

    async def send_text(
        self,
        platform_target: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
    ) -> None:
        """Deliver one outbound text reply, optionally referencing a message/thread."""

    def activity_indicator(
        self,
        platform_target: str,
        thread_id: str | None = None,
    ) -> contextlib.AbstractAsyncContextManager[None]:
        """Show a best-effort activity indicator for a target until the block exits."""

    async def build_media_blocks(self, raw_message: Any) -> list[ContentBlock]:
        """Convert one raw platform message into canonical content blocks."""

    async def build_quoted_message(self, raw_message: Any) -> QuotedMessageFacts | None:
        """Resolve attachment content from the message referenced by ``raw_message``.

        Called only after the triggering message passed response gating and Queue
        admission, so adapters may perform metadata fetches and attachment downloads.
        """

    def caption_text(self, raw_message: Any) -> str | None:
        """Extract caption text from one raw platform message for gating checks."""

    async def delete_message(self, platform_target: str, message_id: str) -> bool:
        """Remove one inbound message; False where the platform does not let the bot."""


@dataclass(slots=True)
class _PendingItem:
    """The durable reply an admitted item is owed until a Run takes it over.

    ``recorded`` resolves to whether the record was written; ``taken`` turns true
    once a Run's answer replaced the item's notice.
    """

    reply_id: str
    created_at: str
    recorded: asyncio.Task[bool] = field(repr=False)
    taken: bool = False
    recovery_bot_id: int | None = None


# Ordinary queued work resolves its Session when the conversation worker processes
# it, so messages behind /new follow the new anchor. Origin-bound button prompts
# are the exception: their explicit route must survive later navigation.
@dataclass(slots=True, frozen=True)
class _QueuedInboundMessage:
    conversation: ConversationFacts
    message: MessageFacts
    # The platform trigger stays opaque until the worker may resolve a replied-to
    # attachment after response gating and waiting-work admission.
    raw_message: Any | None = None
    admission: WaitingWorkAdmission | None = None
    observed_context: tuple[_QueuedObservedMessage, ...] = ()
    pending: _PendingItem | None = None


@dataclass(slots=True, frozen=True)
class _QueuedPreparedCommand:
    conversation: ConversationFacts
    command: PreparedCommand
    admission: WaitingWorkAdmission | None = None
    pending: _PendingItem | None = None


@dataclass(slots=True, frozen=True)
class _QueuedInboundMedia:
    conversation: ConversationFacts
    # Raw platform messages; conversion to content blocks happens in the per-conversation
    # worker via the transport so the adapter's update pipeline never blocks.
    messages: tuple[Any, ...]
    message_ids: tuple[str | None, ...]
    # One triggering post can reference a quote shared across all its files.
    raw_message: Any | None = None
    # Some platforms deliver a user's comment and the media it introduces as separate
    # transport messages. Adapters may reunite that comment with the media before queueing.
    companion_text: str | None = None
    admission: WaitingWorkAdmission | None = None
    observed_context: tuple[_QueuedObservedMessage, ...] = ()
    pending: _PendingItem | None = None


@dataclass(slots=True, frozen=True)
class _QueuedObservedMessage:
    conversation: ConversationFacts
    note: str
    delivery_id: str = field(default_factory=lambda: uuid4().hex)
    admission: WaitingWorkAdmission | None = None
    following_notes: tuple[str, ...] = ()
    pending: _PendingItem | None = None


@dataclass(slots=True, frozen=True)
class _QueuedInternalPrompt:
    conversation: ConversationFacts
    prompt: str
    admission: WaitingWorkAdmission | None = None
    # Bound button taps retain their origin while ordinary ingress follows navigation.
    route: RouteFacts | None = None
    # The Run-button binding a bound tap claimed; restored when no Run took it over.
    binding_id: str | None = None
    retry_keyboard: dict[str, Any] | None = None
    pending: _PendingItem | None = None


_QueuedWork = (
    _QueuedInboundMessage
    | _QueuedPreparedCommand
    | _QueuedInboundMedia
    | _QueuedObservedMessage
    | _QueuedInternalPrompt
)
