"""Shared transport, builders, and dependencies for Channel engine tests."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import ExitStack
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from unittest.mock import AsyncMock, Mock
from weakref import WeakValueDictionary

from core.attachments import AttachmentStore
from core.channels import ChannelConfig
from core.channels._member_tools import DEFAULT_MEMBER_TOOLS
from core.channels._observations import ChannelObservationInbox
from core.channels._telegram_inbox import TelegramInboxClaim, TelegramInput
from core.channels.adapter import (
    ChannelAccessRegistry,
    ChannelAdapter,
    ConversationFacts,
    QuotedMessageFacts,
    RunButtonBindingRegistry,
)
from core.channels.engine import ChannelConversationEngine
from core.channels.state import ChannelStateStore
from core.chat import MessageSender, ReplySurface
from core.chat.commands import (
    CommandFeedback,
    CommandNavigation,
    CommandOutcome,
    CommandUnavailability,
    PreparedCommand,
)
from core.chat.content_blocks import ContentBlock
from core.chat.messages import GroupRole
from core.database import write_bootstrap_marker
from core.extensions import InteractionButton
from core.runs import (
    ASSISTANT_OUTPUT_EVENT,
    ChatRunManager,
    Run,
    RunInterruptedError,
    RunKind,
    WaitingWorkAdmission,
)
from core.sessions import ChatSessionManager
from core.tools.availability import ToolAccess

# Generous Channel queue drain deadline: under xdist load the queue worker can
# need several seconds for lazy imports and durable Session setup before the
# queue drains. It stays below the gate's 30 s per-test timeout, so a real hang
# still fails as a readable TimeoutError instead of a crashed worker.
QUEUE_DRAIN_TIMEOUT_SECONDS = 20.0

SESSION_ID = "ch-tg-assistant-12345"
CHANNEL_REPLY_SURFACE = ReplySurface.channel(
    platform="telegram",
    platform_display_name="Telegram",
    channel_id="tg-assistant",
)
CHANNEL_GROUP_REPLY_SURFACE = ReplySurface.channel(
    platform="telegram",
    platform_display_name="Telegram",
    channel_id="tg-assistant",
    conversation_kind="group",
)


_CHANNEL_STATES: WeakValueDictionary[Path, ChannelStateStore] = WeakValueDictionary()
_STORE_CLEANUP = ExitStack()


def close_test_stores() -> None:
    """Release every store opened by the builders, including failed constructions."""
    try:
        _STORE_CLEANUP.close()
    finally:
        _CHANNEL_STATES.clear()


def make_sessions(data_dir: Path) -> ChatSessionManager:
    """Build Sessions owned by the Channel test's store-cleanup fixture."""
    sessions = ChatSessionManager(data_dir, maintain_search=False)
    _STORE_CLEANUP.callback(sessions.close)
    return sessions


def stored_telegram_update(data_dir: Path) -> TelegramInboxClaim:
    """The same claim a Telegram handler carries from its persisted update."""
    inbox = channel_state(data_dir).telegram_inbox("tg-assistant", 17, "original-owner")
    inbox.receive([TelegramInput(42, "{}")])
    return TelegramInboxClaim(inbox, (42,))


def channel_state(data_dir: Path, *channel_ids: str) -> ChannelStateStore:
    """Return the one Channel state store of a test data directory.

    Opens ``channels.db`` on first use (writing the data-store marker when the
    directory has none) and registers the named Channels, by default the
    ``tg-assistant`` Channel the engine tests configure.
    """
    key = data_dir.resolve()
    state = _CHANNEL_STATES.get(key)
    if state is None:
        if not (data_dir / "data-store.json").exists():
            write_bootstrap_marker(data_dir)
        state = ChannelStateStore.open(data_dir)
        _STORE_CLEANUP.callback(state.close)
        _CHANNEL_STATES[key] = state
    state.adopt(dict.fromkeys(channel_ids or ("tg-assistant",)))
    return state


class MemoryChannelAccessRegistry(ChannelAccessRegistry):
    """Small live access registry for adapter/engine unit tests."""

    def __init__(self, admin_user_ids: list[str] | None = None) -> None:
        self.admin_user_ids = set(admin_user_ids or [])
        self.member_tools: dict[str, ToolAccess] = {}
        self.participants: dict[str, dict[str, str]] = {}

    @override
    async def snapshot_participant_access(
        self,
        channel_id: str,
        access_scope_id: str,
        user_id: str,
        display_name: str,
    ) -> tuple[GroupRole, ToolAccess]:
        del channel_id
        self.participants.setdefault(access_scope_id, {})[user_id] = display_name
        return self.role_for("", access_scope_id, user_id), self.member_tools_for(
            "", access_scope_id
        )

    @override
    def member_tools_for(self, channel_id: str, access_scope_id: str) -> ToolAccess:
        del channel_id
        return self.member_tools.get(access_scope_id, DEFAULT_MEMBER_TOOLS)

    @override
    def role_for(self, channel_id: str, access_scope_id: str, user_id: str) -> GroupRole:
        del channel_id, access_scope_id
        return "admin" if user_id in self.admin_user_ids else "member"


class FakeTransport:
    """Minimal ConversationTransport for engine tests; records outbound text."""

    platform_display_name = "Telegram"

    def __init__(
        self,
        *,
        media_builder: Callable[[Any], Awaitable[list[ContentBlock]]] | None = None,
        quoted_builder: Callable[[Any], Awaitable[QuotedMessageFacts | None]] | None = None,
    ) -> None:
        self.sent: list[tuple[str, str]] = []
        self.sent_reply_targets: list[str | None] = []
        self.sent_thread_ids: list[str | None] = []
        self.sent_buttons: list[list[list[InteractionButton]] | None] = []
        self.activity_targets: list[str] = []
        self.activity_thread_ids: list[str | None] = []
        self.deleted: list[tuple[str, str]] = []
        self.can_delete = True
        self._media_builder = media_builder
        self._quoted_builder = quoted_builder

    async def send_text(
        self,
        platform_target: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
    ) -> None:
        self.sent.append((platform_target, text))
        self.sent_reply_targets.append(reply_to_message_id)
        self.sent_thread_ids.append(thread_id)
        self.sent_buttons.append(buttons)

    @contextlib.asynccontextmanager
    async def activity_indicator(
        self, platform_target: str, thread_id: str | None = None
    ) -> AsyncIterator[None]:
        self.activity_targets.append(platform_target)
        self.activity_thread_ids.append(thread_id)
        yield

    async def build_media_blocks(self, raw_message: Any) -> list[ContentBlock]:
        if self._media_builder is None:
            raise AssertionError("media builder not configured for this test")
        return await self._media_builder(raw_message)

    async def build_quoted_message(self, raw_message: Any) -> QuotedMessageFacts | None:
        if self._quoted_builder is None:
            return None
        return await self._quoted_builder(raw_message)

    def caption_text(self, raw_message: Any) -> str | None:
        return getattr(raw_message, "caption", None)

    async def delete_message(self, platform_target: str, message_id: str) -> bool:
        self.deleted.append((platform_target, message_id))
        return self.can_delete

    @property
    def sent_texts(self) -> list[str]:
        return [text for _target, text in self.sent]


def make_config(
    *,
    dm_scope: str = "per_conversation",
    response_mode: str = "mention",
    mention_patterns: list[str] | None = None,
    observe_unaddressed: bool = False,
    allowed_chat_ids: list[str] | None = None,
) -> ChannelConfig:
    return ChannelConfig(
        id="tg-assistant",
        platform="telegram",
        agent_id="assistant",
        dm_scope=dm_scope,
        allowed_chat_ids=["12345"] if allowed_chat_ids is None else list(allowed_chat_ids),
        token_env_var="TELEGRAM_BOT_TOKEN_TG_ASSISTANT",
        enabled=True,
        response_mode=response_mode,
        mention_patterns=list(mention_patterns or []),
        observe_unaddressed=observe_unaddressed,
    )


def make_conversation(
    *,
    chat_id: int | str = 12345,
    user_id: int | str = 50,
    kind: str = "direct",
    user_display_name: str | None = None,
    message_id: str | None = None,
    thread_id: str | None = None,
    mentioned_bot: bool = False,
    is_reply_to_bot: bool = False,
) -> ConversationFacts:
    return ConversationFacts(
        platform="telegram",
        channel_id="tg-assistant",
        chat_id=str(chat_id),
        user_id=str(user_id),
        access_scope_id=str(chat_id) if kind == "group" else None,
        thread_id=thread_id,
        kind=cast(Any, kind),
        user_display_name=user_display_name,
        message_id=message_id,
        mentioned_bot=mentioned_bot,
        is_reply_to_bot=is_reply_to_bot,
    )


def command_outcome(
    command: str,
    text: str,
    *,
    kind: str = "notice",
) -> CommandOutcome:
    return CommandOutcome(
        command=command,
        feedback=CommandFeedback(kind=cast(Any, kind), text=text),
    )


def make_command_dispatcher(
    *,
    result: CommandOutcome | None = None,
    argument: str | None = None,
    execution_mode: str | None = None,
    unavailable: CommandUnavailability | None = None,
) -> SimpleNamespace:
    prepared = (
        PreparedCommand(
            name=result.command,
            argument=argument,
            execution_mode=cast(
                Any,
                execution_mode
                or ("immediate" if result.command in {"help", "status", "stop"} else "serialized"),
            ),
        )
        if result is not None
        else None
    )
    return SimpleNamespace(
        prepare=Mock(side_effect=lambda text: prepared if text.strip().startswith("/") else None),
        unavailability=Mock(return_value=unavailable),
        execute=AsyncMock(return_value=result),
    )


def make_new_only_dispatcher() -> SimpleNamespace:
    """Dispatcher whose `/new` asks for a new Session, as the core `/new` does.

    Like the core command it creates no Session: the Channel's next inbound
    message starts it.
    """

    dispatcher = SimpleNamespace()

    def prepare(text: str) -> PreparedCommand | None:
        if text.strip() != "/new":
            return None
        return PreparedCommand(name="new", argument=None, execution_mode="serialized")

    async def execute(_prepared: PreparedCommand, context: Any) -> CommandOutcome:
        return CommandOutcome(
            command="new",
            feedback=CommandFeedback(
                kind="notice", text="New session: it starts with your next message."
            ),
            navigation=CommandNavigation(kind="new_session", agent_id=context.agent_id),
        )

    dispatcher.prepare = Mock(side_effect=prepare)
    dispatcher.unavailability = Mock(return_value=None)
    dispatcher.execute = AsyncMock(side_effect=execute)
    return dispatcher


_COMPLETED_RUN_IDS = count()


def make_completed_run(*, output_text: str, session_id: str = SESSION_ID) -> Run:
    # Distinct turns can both be owed before the first send is claimed.
    run = Run(
        run_id=f"run-completed-{next(_COMPLETED_RUN_IDS)}",
        agent_id="assistant",
        session_id=session_id,
    )
    run.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": output_text}})
    run.mark_completed("ok")
    return run


def make_empty_completed_run(*, session_id: str = SESSION_ID) -> Run:
    run = Run(run_id="run-empty", agent_id="assistant", session_id=session_id)
    run.mark_completed("ok")
    return run


def make_failed_run(*, message: str, session_id: str = SESSION_ID) -> Run:
    run = Run(run_id="run-failed", agent_id="assistant", session_id=session_id)
    run.mark_failed(RuntimeError(message))
    return run


def make_cancelled_run(*, session_id: str = SESSION_ID) -> Run:
    run = Run(run_id="run-cancelled", agent_id="assistant", session_id=session_id)
    run.mark_cancelled()
    return run


def make_interrupted_run(*, output_text: str | None, session_id: str = SESSION_ID) -> Run:
    run = Run(run_id="run-interrupted", agent_id="assistant", session_id=session_id)
    if output_text is not None:
        run.emit(
            ASSISTANT_OUTPUT_EVENT,
            {"message": {"content": output_text, "interrupted": True}},
        )
    run.mark_interrupted(RunInterruptedError("network", result=output_text))
    return run


def make_trigger_service(
    trigger_run: AsyncMock,
    *,
    waiting_work_manager: ChatRunManager | None = None,
    running_run: Run | None = None,
) -> SimpleNamespace:
    """Build the trigger service double a Channel engine runs on.

    With ``waiting_work_manager``, admissions are real and the triggered Run takes
    its admission over, as in production; otherwise every reservation succeeds.
    ``reserve_waiting_work`` is a Mock, so a test can assert nothing was admitted.
    ``running_run`` is the Run this process still runs, whatever id is asked for.
    """

    async def trigger_with_admission(*args: Any, **kwargs: Any) -> Any:
        admission = kwargs.pop("waiting_work_admission", None)
        if waiting_work_manager is not None and isinstance(admission, WaitingWorkAdmission):
            waiting_work_manager.release_waiting_work(admission)
        return await trigger_run(*args, **kwargs)

    async def submit_channel_message(*args: Any, **kwargs: Any) -> SimpleNamespace:
        run = await trigger_with_admission(*args, run_kind=RunKind.CHANNEL, **kwargs)
        delivery = asyncio.get_running_loop().create_future()
        delivery.set_result(run)
        return SimpleNamespace(future=delivery)

    admission_ids = count()

    def reserve_waiting_work(*, scope: str, scope_limit: int) -> WaitingWorkAdmission:
        if waiting_work_manager is not None:
            return waiting_work_manager.reserve_waiting_work(
                scope=scope,
                scope_limit=scope_limit,
            )
        del scope_limit
        return WaitingWorkAdmission(id=f"admission-{next(admission_ids)}", scope=scope)

    def release_waiting_work(admission: WaitingWorkAdmission | None) -> bool:
        if waiting_work_manager is not None and admission is not None:
            return waiting_work_manager.release_waiting_work(admission)
        return True

    return SimpleNamespace(
        trigger_run=trigger_with_admission,
        submit_channel_message=submit_channel_message,
        reserve_waiting_work=Mock(side_effect=reserve_waiting_work),
        release_waiting_work=release_waiting_work,
        running_run=Mock(return_value=running_run),
    )


def make_channel_engine(
    data_dir: Path,
    config: ChannelConfig,
    trigger_service: object,
    chat_sessions: ChatSessionManager,
    *,
    command_dispatcher: object | None = None,
    run_button_binding_registry: RunButtonBindingRegistry | None = None,
    access_registry: ChannelAccessRegistry | None = None,
    tool_catalog: Callable[[], Sequence[Any]] = tuple,
    telegram_agent_identity: Callable[[str], str | None] | None = None,
    current_engine: Callable[[], ChannelConversationEngine | None] | None = None,
) -> ChannelConversationEngine:
    """Build a Channel's engine on the data directory's Channel state, as the service does."""
    state = channel_state(data_dir, config.id)
    return ChannelConversationEngine(
        config,
        cast(Any, trigger_service),
        cast(Any, chat_sessions),
        command_dispatcher=cast(Any, command_dispatcher or make_command_dispatcher()),
        conversation_pointers=state,
        pending_replies=state,
        observation_inbox=ChannelObservationInbox(state, chat_sessions),
        attachment_store=AttachmentStore(data_dir),
        run_button_binding_registry=run_button_binding_registry,
        tool_catalog=tool_catalog,
        telegram_agent_identity=telegram_agent_identity,
        access_registry=access_registry
        or cast(ChannelAccessRegistry, MemoryChannelAccessRegistry([])),
        current_engine=current_engine,
    )


def connect(engine: ChannelConversationEngine, transport: object) -> None:
    """Attach and connect a transport, as the Channel service does once its adapter connects."""
    engine.attach(cast(Any, transport))
    engine.set_connected(True)


_ENGINE_ENDING_TYPES: dict[type[Any], type[Any]] = {}


def ending_engine_on_stop[Adapter: ChannelAdapter](adapter_type: type[Adapter]) -> type[Adapter]:
    """Return ``adapter_type`` whose stop also ends its engine.

    In production the Channel service ends the engine after the adapter stopped;
    adapter tests have no service, so their adapters do it.
    """
    subclass = _ENGINE_ENDING_TYPES.get(adapter_type)
    if subclass is None:

        async def stop(self: Any) -> None:
            await adapter_type.stop(self)
            await self._engine.stop()

        subclass = type(adapter_type.__name__, (adapter_type,), {"stop": stop})
        _ENGINE_ENDING_TYPES[adapter_type] = subclass
    return cast(type[Adapter], subclass)


def make_engine(
    tmp_path: Path,
    *,
    dm_scope: str = "per_conversation",
    response_mode: str = "mention",
    mention_patterns: list[str] | None = None,
    admin_user_ids: list[str] | None = None,
    observe_unaddressed: bool = False,
    trigger_run: AsyncMock | None = None,
    command_dispatcher: object | None = None,
    transport: FakeTransport | None = None,
    waiting_work_manager: ChatRunManager | None = None,
    run_button_binding_registry: RunButtonBindingRegistry | None = None,
    access_registry: ChannelAccessRegistry | None = None,
    tool_catalog: Callable[[], Sequence[Any]] = tuple,
    running_run: Run | None = None,
    telegram_agent_identity: Callable[[str], str | None] | None = None,
) -> tuple[ChannelConversationEngine, ChatSessionManager, AsyncMock, FakeTransport]:
    """Build an engine on real Sessions and the data directory's Channel state.

    ``channel_state(tmp_path)`` returns the same store, for reading and
    arranging conversation pointers or Run-button bindings.
    """
    chat_sessions = make_sessions(tmp_path)
    trigger_mock = trigger_run or AsyncMock()
    trigger_service = make_trigger_service(
        trigger_mock,
        waiting_work_manager=waiting_work_manager,
        running_run=running_run,
    )
    resolved_transport = transport or FakeTransport()
    engine = make_channel_engine(
        tmp_path,
        make_config(
            dm_scope=dm_scope,
            response_mode=response_mode,
            mention_patterns=mention_patterns,
            observe_unaddressed=observe_unaddressed,
        ),
        trigger_service,
        chat_sessions,
        command_dispatcher=command_dispatcher,
        run_button_binding_registry=run_button_binding_registry,
        tool_catalog=tool_catalog,
        telegram_agent_identity=telegram_agent_identity,
        access_registry=access_registry
        or cast(
            ChannelAccessRegistry,
            MemoryChannelAccessRegistry(list(admin_user_ids or [])),
        ),
    )
    connect(engine, resolved_transport)
    return engine, chat_sessions, trigger_mock, resolved_transport


async def settle_replies(engine: ChannelConversationEngine) -> None:
    """Wait until the replies the engine sends on its own, such as background relays, finished."""
    while pending := [task for task in engine._replies._tasks if not task.done()]:
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True),
            timeout=QUEUE_DRAIN_TIMEOUT_SECONDS,
        )


async def drain(engine: ChannelConversationEngine, platform_target: int | str) -> None:
    """Wait until the conversation's worker processed its queue and retired."""

    async def retired() -> None:
        while (worker := engine._chat_workers.get(str(platform_target))) is not None:
            await asyncio.wait({worker})
        await engine._replies.wait_for_turns(str(platform_target))
        await asyncio.sleep(0)

    await asyncio.wait_for(retired(), timeout=QUEUE_DRAIN_TIMEOUT_SECONDS)


class HeldRuns:
    """Trigger double whose first Run per Session stays active until released.

    Follow-up submissions are recorded immediately. This double has no Session
    Queue, so each returns a separate completed Run without output.
    """

    def __init__(self) -> None:
        self.trigger = AsyncMock(side_effect=self._start)
        self._started: dict[str, asyncio.Event] = {}
        self._held: list[Run] = []

    async def _start(self, agent_id: str, content: Any, session_id: str, **_kwargs: Any) -> Run:
        run = Run(
            run_id=f"run-{self.trigger.await_count}", agent_id=agent_id, session_id=session_id
        )
        started = self._started.setdefault(session_id, asyncio.Event())
        if started.is_set():
            run.mark_completed("ok")
        else:
            self._held.append(run)
            started.set()
        return run

    async def wait_started(self, session_id: str = SESSION_ID) -> None:
        """Wait until the Session's held Run was triggered."""
        started = self._started.setdefault(session_id, asyncio.Event())
        await asyncio.wait_for(started.wait(), timeout=QUEUE_DRAIN_TIMEOUT_SECONDS)

    def release(self) -> None:
        """Complete every held Run so the workers continue."""
        for run in self._held:
            run.mark_completed("ok")

    @property
    def contents(self) -> list[Any]:
        """Return the content of every triggered Run, in trigger order."""
        return [call.args[1] for call in self.trigger.await_args_list]


def assert_member_trigger(
    trigger_mock: AsyncMock,
    *args: Any,
    sender: MessageSender,
    reply_surface: ReplySurface = CHANNEL_GROUP_REPLY_SURFACE,
) -> Callable[[str], str | None]:
    """Assert the stable member Run inputs and return its live denial resolver."""
    assert trigger_mock.await_count == 1
    awaited_args = trigger_mock.await_args
    assert awaited_args is not None
    assert awaited_args.args == args
    kwargs = dict(awaited_args.kwargs)
    assert kwargs.pop("sender") == sender
    assert kwargs.pop("reply_surface") == reply_surface
    assert kwargs.pop("run_kind") is RunKind.CHANNEL
    assert kwargs.pop("expected_session_generation_id")
    resolver = kwargs.pop("tool_denial_resolver")
    assert callable(resolver)
    assert kwargs == {}
    return cast(Callable[[str], str | None], resolver)
