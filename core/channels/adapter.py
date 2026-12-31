"""Channel adapter interfaces and routing fact dataclasses."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import EllipsisType
from typing import TYPE_CHECKING, Any, Literal, Protocol

from core.channels.config import ChannelError
from core.chat.content_blocks import ContentBlock, FileBlock, MediaBlock
from core.chat.messages import GroupRole
from core.extensions import InteractionButton
from core.tools.availability import ToolAccess
from core.utils.retry import retry_async

if TYPE_CHECKING:
    import sqlite3

    from core.attachments import AttachmentRecord
    from core.channels._telegram_inbox import TelegramInbox
    from core.channels.config import ChannelConfig

# Denied inbound chats are kept for operator visibility only; the bound keeps the
# in-memory log small under spam while still covering every realistic setup flow.
DENIED_CHAT_LOG_LIMIT = 20


BOUND_RUN_CALLBACK_VERSION = "v1"
BOUND_RUN_CALLBACK_PREFIX = f"run:{BOUND_RUN_CALLBACK_VERSION}:"


@dataclass(frozen=True)
class RunButtonBinding:
    """Durable origin for one outbound message's collectively one-shot Run buttons."""

    id: str
    platform_target: str
    thread_id: str | None
    origin_session_id: str
    original_button_data: tuple[str, ...]
    created_at: str
    consumed: bool = False
    origin_agent_id: str | None = None
    origin_generation_id: str | None = None
    bot_id: int | None = None
    origin_agent_identity: str | None = None


RunButtonClaimStatus = Literal["claimed", "consumed", "missing", "target_mismatch"]


@dataclass(frozen=True)
class RunButtonClaim:
    """Result of atomically claiming one persisted Run-button binding."""

    status: RunButtonClaimStatus
    binding: RunButtonBinding | None = None


class RunButtonBindingRegistry(Protocol):
    """Persistence seam used by the engine without importing Channel storage.

    Persistence methods block; async callers run them through :meth:`run_async`.
    """

    def claim_run_button_binding(
        self,
        channel_id: str,
        binding_id: str,
        *,
        platform_target: str,
        thread_id: str | None,
        delivery_key: str | None = None,
        bot_id: int | None = None,
    ) -> RunButtonClaim: ...

    def restore_run_button_binding(self, channel_id: str, binding_id: str) -> bool: ...

    def finish_run_button_claim(self, channel_id: str, binding_id: str) -> None:
        """Release in-memory retention protection after admitted work or compensation settles.

        This does no persistence I/O and can run on the Event Loop.
        """
        ...

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result:
        """Run blocking registry work on the worker pool of the registry's database."""
        ...


# Telegram retains undelivered updates for 24 hours and may randomize update ids
# after a week idle. Keep a safety margin over replay retention, below that reset.
TELEGRAM_UPDATE_OFFSET_TTL_SECONDS = 48 * 60 * 60


class UpdateOffsetStore(Protocol):
    """Bot-scoped durable inbox and last confirming polling offset."""

    def telegram_inbox(self, channel_id: str, bot_id: int, owner: str) -> TelegramInbox: ...

    def load_update_offset(self, channel_id: str, bot_id: int) -> int: ...

    def telegram_message_origin(
        self, channel_id: str, bot_id: int, chat_id: str, message_id: int, *, thread_id: str | None
    ) -> RouteFacts | None: ...

    def record_telegram_messages(
        self,
        channel_id: str,
        bot_id: int,
        chat_id: str,
        thread_id: str | None,
        message_ids: tuple[int, ...],
        origin: RouteFacts,
    ) -> None: ...

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result: ...


class ChannelAccessRegistry(Protocol):
    """Live, platform-neutral group access seam used by the Channel engine.

    ``snapshot_participant_access`` records a sender and freezes its role and
    member ceiling at ingress. Live role/ceiling reads perform no storage I/O.
    """

    async def snapshot_participant_access(
        self,
        channel_id: str,
        access_scope_id: str,
        user_id: str,
        display_name: str,
    ) -> tuple[GroupRole, ToolAccess]: ...

    def member_tools_for(self, channel_id: str, access_scope_id: str) -> ToolAccess: ...

    def role_for(
        self,
        channel_id: str,
        access_scope_id: str,
        user_id: str,
    ) -> GroupRole: ...


def bound_whatsapp_target(route: str) -> str:
    """Address an account's route, including the original route named 'self'."""
    return "whatsapp:self" if route == "self" else route


def main_conversation_id(channel_id: str) -> str:
    """Return the anchor of a Channel's shared direct conversation (``dm_scope`` "main").

    It is the only conversation anchor that names no platform id, so its pointer
    stays valid when the Channel moves to another platform.
    """
    return f"ch-{channel_id}-main"


type ConversationSelection = tuple[str | None, str | None]


class ConversationPointerStore(Protocol):
    """Durable routing pointers from a conversation anchor to its active Session.

    A conversation is identified by its derived anchor Session id. Without a
    pointer the anchor itself is the active Session. The methods block: async
    callers run them through :meth:`run_async`, synchronous callers are worker
    threads.
    """

    def conversation_selection(
        self, channel_id: str, conversation_id: str
    ) -> ConversationSelection: ...

    def point_conversation(
        self,
        channel_id: str,
        conversation_id: str,
        conversation_kind: str,
        session_id: str | None,
        *,
        expected_previous: ConversationSelection | EllipsisType = ...,
        generation_id: str | None = None,
    ) -> ConversationSelection: ...

    def restore_conversation_pointer(
        self,
        channel_id: str,
        conversation_id: str,
        previous: ConversationSelection,
        *,
        expected_session_id: str,
    ) -> None: ...

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result:
        """Run blocking pointer work on the worker pool of the store's database."""
        ...


@dataclass(frozen=True)
class PendingReply:
    """One reply a Channel owes a conversation until it was sent.

    Without ``run_id`` it answers an admitted inbound item that no Run took over
    yet; ``binding_id`` names the Run-button binding a tap claimed for it. With
    ``run_id`` it carries that Run's answer; ``route`` locates the Run's history.
    ``owner`` is the conversation engine that recorded it.
    """

    id: str
    reply_plan: ReplyPlanFacts
    owner: str
    created_at: str
    route: RouteFacts | None = None
    run_id: str | None = None
    binding_id: str | None = None
    # Accepted tap's wire keyboard, reissued if no Run took over. Keep unknown
    # payload fields when this durable record is read and written again.
    retry_keyboard: dict[str, Any] | None = None
    retry_at: str | None = None
    recovery_notice: str | None = None
    recovery_bot_id: int | None = None
    # Credential reference only, for a Telegram relay owed before getMe.
    recovery_token_env_var: str | None = None


class InboundClaim(Protocol):
    """Transfer a stored delivery inside the transaction that admits its work."""

    @property
    def key(self) -> str:
        """Stable identity of this delivery within its Channel."""
        ...

    def __call__(self, connection: sqlite3.Connection, /) -> bool:
        """Take this delivery once, returning False if already consumed."""
        ...

    async def settle(self) -> bool:
        """Take this delivery when no queued work needs to be recorded."""
        ...


class PendingReplyStore(Protocol):
    """Durable replies a Channel owes its conversations, sent at most once.

    A reply is recorded before its answer exists, claimed while one send is in
    flight and removed once that send ended. A claimed reply that an ended engine
    left behind may have reached the chat and is dropped, never sent again. The
    methods block; async callers run them through :meth:`run_async`.
    """

    def owe_reply(
        self, channel_id: str, reply: PendingReply, *, inbox_claim: InboundClaim | None = None
    ) -> bool: ...

    def claim_reply(self, channel_id: str, reply_id: str) -> bool: ...

    def release_reply(
        self, channel_id: str, reply_id: str, retry_at: str | None = None
    ) -> None: ...

    def settle_reply(self, channel_id: str, reply_id: str) -> None: ...

    def take_pending_replies(
        self, channel_id: str, owner: str, platform_target: str | None = None
    ) -> tuple[list[PendingReply], int]: ...

    async def owed_run_reply_route(self, channel_id: str, reply_id: str) -> RouteFacts | None: ...

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result: ...


class ReceivedMessageStore(Protocol):
    """Durable inbound receipt window for platforms that redeliver after reconnects."""

    async def has_received(
        self, channel_id: str, message_ref: str, *aliases: str, patience_s: float | None = None
    ) -> bool: ...

    def receipt_claim(self, channel_id: str, message_ref: str) -> InboundClaim: ...

    async def record_received(self, channel_id: str, message_ref: str) -> None: ...


def bound_run_callback_data(binding_id: str, button_index: int) -> str:
    """Return the private callback value for one origin-bound ``run:*`` button."""
    return f"{BOUND_RUN_CALLBACK_PREFIX}{binding_id}:{button_index}"


def parse_bound_run_callback_data(data: str) -> tuple[str, int] | None:
    """Parse the private bound callback form; ordinary ``run:<payload>`` stays unbound."""
    if not data.startswith(BOUND_RUN_CALLBACK_PREFIX):
        return None
    remainder = data[len(BOUND_RUN_CALLBACK_PREFIX) :]
    binding_id, separator, raw_index = remainder.partition(":")
    if not binding_id or not separator or not raw_index.isascii() or not raw_index.isdigit():
        return None
    return binding_id, int(raw_index)


@dataclass(frozen=True)
class ConversationFacts:
    """Facts about where one inbound platform message came from."""

    platform: str
    channel_id: str
    chat_id: str
    user_id: str
    # Stable group authorization scope supplied by the adapter. Telegram topics
    # use their parent chat id; Discord threads use their parent channel id.
    access_scope_id: str | None = None
    # Immutable role snapshot added by the engine when the event enters its Queue.
    sender_role: GroupRole | None = None
    member_tools: ToolAccess | None = None
    thread_id: str | None = None
    # The adapter classifies the conversation; the engine derives session ids from it.
    # A group conversation routes to a shared session keyed by chat id, ignoring dm_scope.
    kind: Literal["direct", "group"] = "direct"
    # Human-readable platform name of the sender; the engine falls back to user_id.
    user_display_name: str | None = None
    # Platform message id of the inbound message; used for group reply threading.
    message_id: str | None = None
    # Addressing facts supplied by the adapter; the engine owns the gating decision.
    mentioned_bot: bool = False
    is_reply_to_bot: bool = False
    # Telegram supplies this only from a verified bot and matched chat/topic/message.
    reply_origin: RouteFacts | None = None
    telegram_bot_id: int | None = None


@dataclass(frozen=True)
class DeniedChatFacts:
    """One inbound chat that was rejected by a channel's allowlist.

    Recorded so operators can discover a chat's platform id without third-party
    tooling: message the bot once, read the id from channel status, allow it.
    """

    chat_id: str
    kind: Literal["direct", "group"]
    display_name: str | None
    last_seen_at: str
    count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "chat_id": self.chat_id,
            "kind": self.kind,
            "display_name": self.display_name,
            "last_seen_at": self.last_seen_at,
            "count": self.count,
        }


class DeniedChatLog:
    """Bounded in-memory record of inbound chats rejected by the allowlist.

    Purely observational: recording a denial never changes gating. The log lives
    with the adapter instance, so allowing a chat (which restarts the adapter)
    naturally clears its entry.
    """

    def __init__(self, limit: int = DENIED_CHAT_LOG_LIMIT) -> None:
        self._limit = limit
        # Dict insertion order doubles as recency order: recording an existing chat
        # re-inserts it at the end. Timestamps are display data only — ordering by
        # them would be ambiguous when the clock resolution makes two ties.
        self._entries: dict[str, DeniedChatFacts] = {}

    def record(
        self,
        *,
        chat_id: str,
        kind: Literal["direct", "group"],
        display_name: str | None,
    ) -> bool:
        """Record one denied inbound message; return True when the chat is new."""
        now = datetime.now(UTC).isoformat()
        existing = self._entries.pop(chat_id, None)
        if existing is not None:
            self._entries[chat_id] = replace(
                existing,
                # A denied chat can gain a usable name later (e.g. first denial
                # came from a payload without one); never regress to None.
                display_name=display_name or existing.display_name,
                last_seen_at=now,
                count=existing.count + 1,
            )
            return False

        if len(self._entries) >= self._limit:
            oldest_chat_id = next(iter(self._entries))
            del self._entries[oldest_chat_id]
        self._entries[chat_id] = DeniedChatFacts(
            chat_id=chat_id,
            kind=kind,
            display_name=display_name,
            last_seen_at=now,
            count=1,
        )
        return True

    def entries(self) -> list[DeniedChatFacts]:
        """Return denied chats, most recently seen first."""
        return list(reversed(self._entries.values()))


@dataclass(frozen=True)
class RouteFacts:
    """Facts about routing one inbound message into the chat system."""

    agent_id: str
    session_id: str
    generation_id: str | None = None
    agent_identity: str | None = None


@dataclass(frozen=True)
class ReplyPlanFacts:
    """Facts that define where outbound reply text should be delivered."""

    channel_id: str
    platform_target: str
    # Platform message id replies should reference (group conversations only).
    reply_to_message_id: str | None = None
    # Platform thread/topic replies should land in (Telegram forum topics). Adapters
    # whose thread targets are separate platform targets (Discord) ignore it.
    thread_id: str | None = None


@dataclass(frozen=True)
class MessageFacts:
    """Facts about the model-visible inbound message payload."""

    content: str


@dataclass(frozen=True)
class QuotedMessageFacts:
    """One replied-to platform message resolved for on-demand attachment ingestion.

    ``content=None`` means the platform exposed a reply reference but the original
    message is no longer available. An empty list means a resolved original with
    no supported content. Blocks belong to the quoted sender, never to the sender
    of the triggering message.
    """

    user_id: str | None
    user_display_name: str | None
    content: list[ContentBlock] | None
    message_id: str | None = None


@dataclass(frozen=True)
class FileData:
    """One outbound file payload prepared for a channel adapter send."""

    filename: str
    media_type: str
    data: bytes


def content_blocks_for_attachment(
    record: AttachmentRecord, *, text_encoding: str | None = None
) -> list[ContentBlock]:
    """Classify one stored inbound attachment into its canonical content blocks.

    Shared by every channel adapter so inbound-file handling cannot drift between
    platforms. image/audio/video become a MediaBlock (the chat-layer resolver then
    decides native input vs. transcription vs. a path note). Text files remain a
    FileBlock too: the chat resolver renders them through the shared read renderer,
    keeping the original local and applying the read tool's 50 KiB, 2,000-line
    boundary. Everything else stays a generic FileBlock. This is the single
    classification point regardless of how the platform delivered the file (e.g. a
    Telegram MP3 sent as a "document" is media, not a generic file).
    """
    if record.media_type.startswith(("image/", "audio/", "video/")):
        return [
            MediaBlock(
                type="media",
                attachment_id=record.id,
                filename=record.filename,
                media_type=record.media_type,
            )
        ]
    file_block = FileBlock(
        type="file",
        attachment_id=record.id,
        filename=record.filename,
        media_type=record.media_type,
        text_encoding=text_encoding
        if record.media_type in {"text/plain", "application/octet-stream"}
        else None,
    )
    return [file_block]


_owed_before_first_part = ContextVar("channel_owed_before_first_part", default=False)


@contextmanager
def owed_reply_attempt() -> Iterator[None]:
    """Let the durable sender release its claim before waiting on a confirmed refusal."""
    with _owed_before_first_part.set(True):
        yield


async def retry_send_part[T](
    operation: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any
) -> T:
    if _owed_before_first_part.get():
        return await operation(*args, **kwargs)
    try:
        return await retry_async(operation, *args, **kwargs)
    except ChannelError as error:
        # A standalone send cannot restart the whole message after exhausting a part.
        error.retryable = False
        raise


class DeliveryProgress:
    """Mark a multi-part send's failure as possibly delivered once a part was shown.

    Wrap the parts in ``with progress:`` and call ``delivered()`` after each part
    the platform acknowledged as visible; a ``ChannelError`` leaving the block
    afterwards carries ``possibly_delivered``.
    """

    def __init__(self) -> None:
        self._delivered = False

    @staticmethod
    @contextmanager
    def staging() -> Iterator[None]:
        """An upload can have taken effect without making a file visible in chat."""
        try:
            yield
        except ChannelError as error:
            # Keep the write's retry policy. The surrounding progress scope
            # still accounts for earlier posts that *were* acknowledged.
            error.possibly_delivered = False
            raise

    def delivered(self) -> None:
        self._delivered = True
        if _owed_before_first_part.get():
            _owed_before_first_part.set(False)

    def __enter__(self) -> DeliveryProgress:
        return self

    def __exit__(self, _type: object, error: BaseException | None, _traceback: object) -> None:
        if self._delivered and isinstance(error, ChannelError):
            error.possibly_delivered = True
            error.retryable = False


class ChannelAdapter(ABC):
    """Base class for platform-specific channel adapters."""

    platform: str
    _connection_observer: Callable[[], None] | None = None
    # Bound by the host when a registered platform constructs this receiver.
    _transport_config: ChannelConfig | None = None

    def observe_connection(self, observer: Callable[[], None]) -> None:
        """Register the callback run each time the platform connection comes up.

        The supervising service logs the adapter's start or recovery from it, so
        adapters report the fact instead of logging their own start line.
        """
        self._connection_observer = observer

    def _report_connected(self) -> None:
        """Tell the observer that the platform connection is up (again)."""
        observer = self._connection_observer
        if observer is not None:
            observer()

    def denied_chats(self) -> list[DeniedChatFacts]:
        """Return recently denied inbound chats for status/discovery surfaces.

        Adapters that gate inbound messages by allowlist override this with their
        ``DeniedChatLog`` entries; the default keeps adapters without inbound
        gating valid.
        """
        return []

    @abstractmethod
    async def start(self) -> None:
        """Start receiving inbound platform events."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop receiving inbound platform events and release resources."""

    @abstractmethod
    async def send(
        self,
        message: str | None,
        platform_target: str,
        *,
        files: list[FileData] | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
    ) -> None:
        """Send one outbound message to a platform target.

        ``thread_id`` addresses a thread/topic inside the target where the platform
        models topics as sub-addresses of one chat (Telegram forum topics). Adapters
        whose threads are their own platform targets (Discord) ignore it.

        ``buttons`` attaches an inline-keyboard (rows of :class:`InteractionButton`)
        to the message so taps come back as channel interaction events. Only
        adapters that support interactive messages honor it; the rest reject a
        non-``None`` value with a clean error.

        A failure raises ``ChannelError``. It sets ``possibly_delivered`` unless
        nothing of the message can be visible: once a part was acknowledged
        (``DeliveryProgress``), or when a write's outcome is unknown.
        """

    @abstractmethod
    async def ensure_outbound_session(
        self, platform_target: str, *, thread_id: str | None = None
    ) -> RouteFacts:
        """Resolve and ensure the Session that mirrors an outbound target chat.

        Proactive sends (e.g. the ``channel_send`` tool) record outbound context into the
        target chat's Session. This resolves that Session, creating it with channel context
        when it does not exist yet, so the model later sees what was sent proactively.
        Its Reply Target records the thread/topic used for this send, when provided.
        """
