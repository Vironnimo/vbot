"""Discord: Gateway lifecycle, access and routing of inbound messages."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import core.channels.discord as discord_module
from core.attachments import AttachmentStore
from core.channels import ChannelConfigError
from core.channels.adapter import ConversationFacts
from core.channels.discord import DiscordChannelAdapter
from core.chat import CommandDispatcher, CommandUnavailability, MessageSender
from core.chat.content_blocks import MediaBlock, TextBlock
from core.runs import ChatRunManager
from core.sessions import ChatSessionManager

from .discord_test_support import (
    BOT_MENTION,
    CHANNEL_ID,
    GROUP_REPLY_SURFACE,
    FakeAttachment,
    FakeChannel,
    make_adapter,
    make_config,
    make_message,
    session_address,
)
from .engine_test_support import (
    assert_member_trigger,
    command_outcome,
    make_channel_engine,
    make_command_dispatcher,
)

pytestmark = pytest.mark.usefixtures("channel_data_directory")


def test_constructor_requires_token(tmp_path: Path) -> None:
    with pytest.raises(ChannelConfigError):
        config = make_config(allowed_chat_ids=[100])
        DiscordChannelAdapter(
            config,
            make_channel_engine(
                tmp_path,
                config,
                SimpleNamespace(),
                ChatSessionManager(tmp_path, maintain_search=False),
            ),
            lambda _key: "",
        )


@pytest.mark.asyncio
async def test_start_enables_message_content_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeIntents:
        def __init__(self) -> None:
            self.message_content = False

        @classmethod
        def default(cls) -> FakeIntents:
            return cls()

    class FakeGatewayClient:
        created: list[FakeGatewayClient] = []

        def __init__(self, *, intents: FakeIntents, max_ratelimit_timeout: float) -> None:
            self.intents = intents
            self.max_ratelimit_timeout = max_ratelimit_timeout
            self.user = SimpleNamespace(id=999)
            self.events: dict[str, Any] = {}
            self.started_with: str | None = None
            self.closed = False
            self.created.append(self)

        def event(self, callback: Any) -> Any:
            self.events[callback.__name__] = callback
            return callback

        async def start(self, token: str) -> None:
            self.started_with = token
            await self.events["on_ready"]()

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        discord_module,
        "_load_discord",
        lambda: SimpleNamespace(Intents=FakeIntents, Client=FakeGatewayClient),
    )
    config = make_config(allowed_chat_ids=[100])
    adapter = DiscordChannelAdapter(
        config,
        make_channel_engine(
            tmp_path, config, SimpleNamespace(), ChatSessionManager(tmp_path, maintain_search=False)
        ),
        lambda _key: "test-token",
    )

    await adapter.start()

    client = FakeGatewayClient.created[0]
    assert client.intents.message_content is True
    assert client.max_ratelimit_timeout == 30.0
    assert client.started_with == "test-token"
    assert set(client.events) == {"on_message", "on_ready"}
    assert adapter._bot_id == "999"
    await adapter.stop()
    assert client.closed is True


@pytest.mark.asyncio
async def test_stop_drains_backfill_and_waiting_gateway_callbacks(tmp_path: Path) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])
    history_started = asyncio.Event()
    release_history = asyncio.Event()
    history_cancelled = asyncio.Event()

    async def history(**_kwargs: Any) -> Any:
        history_started.set()
        try:
            await release_history.wait()
        except asyncio.CancelledError:
            history_cancelled.set()
            # A transport can finish a read normally after receiving cancellation.
            return
        if False:
            yield None

    channel.history = history  # type: ignore[method-assign]
    message = make_message(
        channel, message_id=200, author_id=50, content="hello <@999>", mentions=[BOT_MENTION]
    )
    first = asyncio.create_task(h.receive(message))
    await history_started.wait()
    # The second callback waits behind the chat's message lock.
    second = asyncio.create_task(h.receive(message))
    await asyncio.sleep(0)

    try:
        await h.adapter.stop()
        assert first.done() and second.done()
        assert history_cancelled.is_set()
        h.reserve_waiting_work.assert_not_called()
        h.client.close.assert_awaited_once()
        assert h.adapter._message_locks == {}
    finally:
        release_history.set()
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.asyncio
async def test_late_gateway_callback_after_stop_cannot_admit_work(tmp_path: Path) -> None:
    channel = FakeChannel(100, guild=None, recipient_id=50)
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])

    await h.adapter.stop()
    await h.receive(make_message(channel, message_id=200, author_id=50, content="hello"))

    h.reserve_waiting_work.assert_not_called()
    h.trigger.assert_not_awaited()


@pytest.mark.asyncio
async def test_transient_per_chat_state_is_bounded_and_idle_locks_are_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Private bookkeeping: no public surface shows the eviction or the lock cleanup.
    adapter = make_adapter(tmp_path, target=FakeChannel(100, guild=SimpleNamespace(id=1))).adapter
    monkeypatch.setattr(discord_module, "_DISCORD_CHAT_STATE_LIMIT", 2)

    for chat_id in ("one", "two", "one", "three"):
        adapter._remember_conversation(
            ConversationFacts(
                platform="discord",
                channel_id=CHANNEL_ID,
                chat_id=chat_id,
                user_id="50",
                access_scope_id=chat_id,
                kind="group",
            )
        )
        adapter._seen_message_ids(chat_id).add(f"message-{chat_id}")

    assert list(adapter._known_conversations) == ["one", "three"]
    assert list(adapter._backfilled_message_ids) == ["one", "three"]

    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def hold_lock() -> None:
        async with adapter._message_lock("three"):
            first_entered.set()
            await release_first.wait()

    async def wait_for_lock() -> None:
        async with adapter._message_lock("three"):
            pass

    first = asyncio.create_task(hold_lock())
    await first_entered.wait()
    second = asyncio.create_task(wait_for_lock())
    await asyncio.sleep(0)
    assert adapter._message_locks["three"].users == 2
    release_first.set()
    await asyncio.gather(first, second)

    assert adapter._message_locks == {}
    await adapter.stop()


@pytest.mark.asyncio
async def test_group_mention_triggers_shared_run_with_sender(tmp_path: Path) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])

    await h.receive(
        make_message(
            channel,
            message_id=200,
            author_id=50,
            content="hello <@999>",
            display_name="Alice",
            mentions=[BOT_MENTION],
        )
    )
    await h.drain()

    assert h.sessions.exists(session_address(100))
    assert_member_trigger(
        h.trigger,
        "assistant",
        "hello <@999>",
        "ch-dc-assistant-100",
        sender=MessageSender(id="50", display_name="Alice"),
        reply_surface=GROUP_REPLY_SURFACE,
    )
    assert channel.sent[0]["content"] == "ok"
    await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("author", "cached", "original_chat", "original_id", "addresses_bot"),
    [
        (999, True, 100, 199, True),
        (999, False, 100, 199, True),
        (77, False, 100, 199, False),
        (None, False, 100, 199, False),
        (999, True, 101, 199, False),
        (999, False, 100, 198, False),
    ],
)
async def test_group_reply_only_addresses_the_referenced_bot(
    tmp_path: Path,
    author: int | None,
    cached: bool,
    original_chat: int,
    original_id: int,
    addresses_bot: bool,
) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])
    attachment = FakeAttachment(300, "plan.png", b"")
    original = None
    if author is not None:
        original = make_message(
            FakeChannel(original_chat, guild=channel.guild),
            message_id=original_id,
            author_id=author,
            content="Plan",
            attachments=[attachment],
        )
        channel.fetch_message.side_effect = None
        channel.fetch_message.return_value = original
    reference = SimpleNamespace(
        channel_id=100, message_id=199, cached_message=original if cached else None
    )
    try:
        await h.receive(
            make_message(
                channel, message_id=200, author_id=50, content="Follow-up", reference=reference
            )
        )
        await h.drain()
        if cached and original_chat == 100 and original_id == 199:
            channel.fetch_message.assert_not_awaited()
        else:
            channel.fetch_message.assert_awaited_once_with(199)
        attachment.read.assert_not_awaited()
        if addresses_bot:
            h.trigger.assert_awaited_once()
            assert h.trigger.await_args is not None
            assert h.trigger.await_args.args[1] == "Follow-up"
        else:
            h.trigger.assert_not_awaited()
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_sibling", [False, True])
async def test_an_oversized_attachment_does_not_drop_the_caption_or_sibling(
    tmp_path: Path, with_sibling: bool
) -> None:
    target = FakeChannel(100, guild=None)
    store = AttachmentStore(tmp_path)
    h = make_adapter(tmp_path, target=target, allowed_chat_ids=[100], attachment_store=store)
    oversized = FakeAttachment(300, "too-big.png", b"", size=store.max_size_bytes + 1)
    accepted = FakeAttachment(301, "accepted.png", b"\x89PNG\r\n\x1a\nDATA")

    try:
        await h.receive(
            make_message(
                target,
                message_id=200,
                author_id=50,
                content="Please review these",
                attachments=[oversized, accepted] if with_sibling else [oversized],
            )
        )
        await h.drain()

        oversized.read.assert_not_awaited()
        h.trigger.assert_awaited_once()
        assert h.trigger.await_args is not None
        caption, *attachments, missing = h.trigger.await_args.args[1]
        assert caption == TextBlock(type="text", text="Please review these")
        assert isinstance(missing, TextBlock) and "1" in missing.text
        if with_sibling:
            accepted.read.assert_awaited_once()
            (attachment,) = attachments
            assert isinstance(attachment, MediaBlock)
            assert attachment.filename == "accepted.png"
        else:
            assert not attachments
        assert len(target.sent) == 2
        assert target.sent[-1]["content"] == "ok"
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caption", "counts", "finalized", "multiple"),
    [("", (7, 0), True, False), ("Compare", (2, 7), False, True), ("", (0, 0), False, False)],
)
async def test_native_poll_reaches_the_run_with_or_without_text(
    tmp_path: Path, caption: str, counts: tuple[int, int], finalized: bool, multiple: bool
) -> None:
    channel = FakeChannel(100, guild=None)
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])
    message = make_message(channel, message_id=197, author_id=50, content=caption)
    message.poll = SimpleNamespace(
        question="When?",
        answers=[
            SimpleNamespace(text="Monday", vote_count=counts[0]),
            SimpleNamespace(text="Friday", vote_count=counts[1]),
        ],
        is_finalized=lambda: finalized,
        multiple=multiple,
    )
    try:
        await h.receive(message)
        await h.drain()
        h.trigger.assert_awaited_once()
        assert h.trigger.await_args is not None
        body = h.trigger.await_args.args[1]
        assert body.startswith(caption)
        data = json.loads(body.split("[poll] ")[1])
        assert data["question"] == "When?"
        assert data["finalized"] == finalized and data["multiple"] == multiple
        assert [item["text"] for item in data["answers"]] == ["Monday", "Friday"]
        expected = counts if any(counts) else (None, None)
        assert tuple(item.get("votes") for item in data["answers"]) == expected
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
async def test_stickers_reach_the_run_and_its_local_reply_in_order(tmp_path: Path) -> None:
    channel = FakeChannel(100, guild=None, recipient_id=50)
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])
    original = make_message(channel, message_id=190, author_id=50, content=None)
    original.stickers = [SimpleNamespace(name="Approved"), SimpleNamespace(name="Cancelled")]
    try:
        await h.receive(original)
        await h.drain()
        assert h.trigger.await_args is not None
        body = h.trigger.await_args.args[1]
        assert json.loads(body.removeprefix("[stickers] ")) == ["Approved", "Cancelled"]
        await h.receive(
            make_message(
                channel,
                message_id=191,
                author_id=50,
                content="Which?",
                reference=SimpleNamespace(message_id=190, cached_message=original),
            )
        )
        await h.drain()
        assert h.trigger.await_args is not None
        assert (
            json.loads(h.trigger.await_args.args[1].split("[quoted-message] ")[1])["text"] == body
        )
        channel.fetch_message.assert_not_awaited()
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
async def test_direct_reply_quotes_only_the_supplied_local_text(tmp_path: Path) -> None:
    channel = FakeChannel(100, guild=None, recipient_id=50)
    h = make_adapter(
        tmp_path,
        target=channel,
        allowed_chat_ids=[100],
        command_dispatcher=CommandDispatcher(ChatRunManager()),
    )
    try:
        for index, (key, proposal) in enumerate(
            (("resolved", "Tuesday 09:00"), ("cached_message", "Friday 15:00"))
        ):
            original = make_message(
                channel,
                message_id=190 + index,
                author_id=50,
                display_name="Jonas",
                content=proposal,
            )
            reference = SimpleNamespace(channel_id=100, message_id=original.id, **{key: original})
            await h.receive(
                make_message(
                    channel,
                    message_id=200 + index,
                    author_id=50,
                    content="This one",
                    reference=reference,
                )
            )
            await h.drain()
            assert h.trigger.await_args is not None
            text, quoted = h.trigger.await_args.args[1].split("\n[quoted-message] ")
            assert text == "This one"
            assert json.loads(quoted) == {"author": "Jonas", "user_id": "50", "text": proposal}
            assert h.trigger.await_args.kwargs.get("sender") is None
        secret = make_message(
            channel, message_id=192, author_id=50, content="/secret TOKEN private-value"
        )
        foreign = make_message(
            FakeChannel(101, guild=None), message_id=193, author_id=50, content="Foreign"
        )
        poll = make_message(channel, message_id=194, author_id=50, content="Choose")
        key_value = "ghp_" + ("AbCdEf0123456789" * 3)[:36]
        poll.poll = SimpleNamespace(
            question="When?", answers=[SimpleNamespace(text=f"Plan\n{key_value}")]
        )
        sticker = make_message(channel, message_id=195, author_id=50, content=None)
        sticker.stickers = [SimpleNamespace(name=f"Plan\n{key_value}")]
        for index, ref in enumerate(
            (
                SimpleNamespace(message_id=190),
                SimpleNamespace(channel_id=101, message_id=191, resolved=original),
                SimpleNamespace(channel_id=100, message_id=190, resolved=original),
                SimpleNamespace(channel_id=100, message_id=192, resolved=secret),
                SimpleNamespace(channel_id=100, message_id=193, cached_message=foreign),
                SimpleNamespace(channel_id=100, message_id=194, resolved=poll),
                SimpleNamespace(channel_id=100, message_id=195, resolved=sticker),
            )
        ):
            await h.receive(
                make_message(
                    channel, message_id=210 + index, author_id=50, content="This one", reference=ref
                )
            )
            await h.drain()
            assert h.trigger.await_args is not None and h.trigger.await_args.args[1] == "This one"
        assert h.trigger.await_count == 9
        channel.fetch_message.assert_not_awaited()
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False])
async def test_group_reply_attributes_the_selected_text_to_its_author(
    tmp_path: Path, cached: bool
) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])
    try:
        for index, proposal in enumerate(("Tuesday 09:00", "Friday 15:00", "")):
            original = make_message(
                channel, message_id=190 + index, author_id=77, display_name="Mira", content=proposal
            )
            if not proposal:
                original.stickers = [SimpleNamespace(id=1)]
            channel.fetch_message.side_effect = None
            channel.fetch_message.return_value = original
            await h.receive(
                make_message(
                    channel,
                    message_id=200 + index,
                    author_id=50,
                    display_name="Jonas",
                    content="This one, <@999>",
                    mentions=[BOT_MENTION],
                    reference=SimpleNamespace(
                        message_id=original.id, cached_message=original if cached else None
                    ),
                )
            )
            await h.drain()
            assert h.trigger.await_args is not None
            expected = [
                TextBlock(type="text", text="This one, <@999>"),
                TextBlock(type="text", text="[quoted-message] [Mira|77|member]:"),
            ]
            if proposal:
                expected.append(TextBlock(type="text", text=proposal))
            assert h.trigger.await_args.args[1] == expected
            assert h.trigger.await_args.kwargs["sender"].id == "50"
        assert h.trigger.await_count == 3
        assert channel.fetch_message.await_count == (0 if cached else 3)
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("file_count", [0, 1, 2])
async def test_addressed_group_reply_downloads_quoted_attachment_on_demand(
    tmp_path: Path,
    file_count: int,
) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    h = make_adapter(
        tmp_path,
        target=channel,
        allowed_chat_ids=[100],
        admin_user_ids=[50],
        attachment_store=AttachmentStore(tmp_path),
    )
    quoted_attachment = FakeAttachment(300, "juan.png", b"\x89PNG\r\n\x1a\nDATA")
    oversized = FakeAttachment(301, "large.png", b"", size=10**10)
    quoted_message = make_message(
        channel,
        message_id=199,
        author_id=77,
        content="Sunset",
        display_name="Juan",
        attachments=[oversized, quoted_attachment],
    )
    message = make_message(
        channel,
        message_id=200,
        author_id=50,
        content="What do you think, <@999>?",
        display_name="Alice",
        mentions=[BOT_MENTION],
        attachments=[
            FakeAttachment(401 + i, f"plan-{i}.png", b"\x89PNG\r\n\x1a\nDATA")
            for i in range(file_count)
        ],
        reference=SimpleNamespace(resolved=quoted_message, cached_message=None, message_id=199),
    )

    await h.receive(message)
    await h.drain()

    quoted_attachment.read.assert_awaited_once()
    oversized.read.assert_not_awaited()
    h.trigger.assert_awaited_once()
    awaited = h.trigger.await_args
    assert awaited is not None
    blocks = awaited.args[1]
    assert isinstance(blocks, list)
    assert blocks[0] == TextBlock(type="text", text="What do you think, <@999>?")
    assert [block.filename for block in blocks[1:-4]] == [
        f"plan-{i}.png" for i in range(file_count)
    ]
    assert blocks[-4:-2] == [
        TextBlock(type="text", text="[quoted-message] [Juan|77|member]:"),
        TextBlock(type="text", text="Sunset"),
    ]
    assert isinstance(blocks[-2], TextBlock)
    assert isinstance(blocks[-1], MediaBlock)
    assert blocks[-1].filename == "juan.png"
    assert awaited.kwargs["sender"] == MessageSender(id="50", display_name="Alice", role="admin")
    assert "tool_restriction" not in awaited.kwargs
    await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unavailable", "reply"),
    [
        (
            CommandUnavailability(command="/agent", surface="channel"),
            "The /agent command is not available through Discord.",
        ),
        (
            CommandUnavailability(command="/goal", surface="channel", conversation="group"),
            "The /goal command is not available in group chats.",
        ),
    ],
)
async def test_unavailable_command_reports_why_on_discord(
    tmp_path: Path, unavailable: CommandUnavailability, reply: str
) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    dispatcher = make_command_dispatcher(
        result=command_outcome("agent", "switched"),
        execution_mode="immediate",
        unavailable=unavailable,
    )
    h = make_adapter(
        tmp_path,
        target=channel,
        allowed_chat_ids=[100],
        admin_user_ids=[50],
        command_dispatcher=dispatcher,
    )

    await h.receive(make_message(channel, message_id=201, author_id=50, content="/agent planner"))

    assert [payload["content"] for payload in channel.sent] == [reply]
    h.trigger.assert_not_awaited()
    dispatcher.execute.assert_not_awaited()
    await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False])
async def test_thread_inherits_parent_allowlist_and_uses_own_session(
    tmp_path: Path, cached: bool
) -> None:
    thread = FakeChannel(101, guild=SimpleNamespace(id=1), parent_id=100)
    h = make_adapter(tmp_path, target=thread, allowed_chat_ids=[100], response_mode="all")
    message = make_message(thread, message_id=201, author_id=50, content="thread message")
    if not cached:
        message.channel = SimpleNamespace(id=101, guild_id=1)
        message.guild = None
        h.client._channels.clear()
        h.client.fetch_channel.side_effect = None
        h.client.fetch_channel.return_value = thread

    await h.receive(message)
    await h.drain()

    metadata = h.sessions.get_metadata(session_address(101))
    assert metadata["platform_conv_id"] == "101"
    assert metadata["last_reply_target"]["platform_target"] == "101"
    # Group roles are scoped to the parent Discord channel, not to the thread.
    assert h.access.participants == {"100": {"50": "Alice"}}
    await h.adapter.stop()


@pytest.mark.asyncio
async def test_uncached_guild_channel_never_routes_as_a_dm(tmp_path: Path) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])
    message = make_message(channel, message_id=201, author_id=50, content="ordinary group post")
    message.channel = SimpleNamespace(id=100, guild_id=1)
    message.guild = None
    try:
        await h.receive(message)
        assert h.access.participants == {"100": {"50": "Alice"}}
        h.client._channels.clear()
        message.content = "hello <@999>"
        message.mentions = [BOT_MENTION]
        await h.receive(message)
        h.client.fetch_channel.assert_awaited_once_with(100)
        h.reserve_waiting_work.assert_not_called()
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
async def test_uncached_group_quote_checks_sensitive_descriptions_before_download(
    tmp_path: Path,
) -> None:
    channel = FakeChannel(100, guild=SimpleNamespace(id=1))
    h = make_adapter(
        tmp_path, target=channel, allowed_chat_ids=[100], attachment_store=AttachmentStore(tmp_path)
    )
    key = "ghp_" + ("AbCdEf0123456789" * 3)[:36]
    file = FakeAttachment(300, "plan.txt", b"plan", description=key)
    original = make_message(
        channel, message_id=199, author_id=77, content="Plan", attachments=[file]
    )
    original.channel = SimpleNamespace(id=100, guild_id=1)
    original.guild = None
    try:
        await h.receive(
            make_message(
                channel,
                message_id=200,
                author_id=50,
                content="Check <@999>",
                mentions=[BOT_MENTION],
                reference=SimpleNamespace(resolved=original, message_id=199),
            )
        )
        await h.drain()
        file.read.assert_not_awaited()
        h.trigger.assert_not_awaited()
        channel.fetch_message.assert_awaited_once_with(199)
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guild", "kind", "display_name"),
    [
        (SimpleNamespace(id=1, name="My Server"), "group", "My Server / general"),
        (None, "direct", "Alice"),
    ],
    ids=["guild-channel", "direct-message"],
)
async def test_denied_chat_is_recorded_with_its_display_name(
    tmp_path: Path,
    guild: object | None,
    kind: str,
    display_name: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel = FakeChannel(200, guild=guild, name="general", recipient_id=None if guild else 50)
    h = make_adapter(tmp_path, target=channel, allowed_chat_ids=[100])
    caplog.set_level(logging.DEBUG, logger="vbot.channels.discord")

    await h.receive(make_message(channel, message_id=201, author_id=50, content="hello"))
    await h.receive(make_message(channel, message_id=202, author_id=50, content="again"))

    h.reserve_waiting_work.assert_not_called()
    denied = [(entry.chat_id, entry.kind, entry.display_name) for entry in h.adapter.denied_chats()]
    assert denied == [("200", kind, display_name)]
    # Chat ids and names stay in channel status; the log names only the kind.
    messages = [record.getMessage() for record in caplog.records]
    assert messages
    assert not [message for message in messages if "200" in message or display_name in message]
    await h.adapter.stop()
