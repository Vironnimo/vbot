"""Telegram outbound delivery: reply targeting, chunking, retries, typing and files."""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import telegram
import telegram.ext as telegram_ext
import telegram.request
from telegram.error import BadRequest, ChatMigrated, NetworkError, RetryAfter, TimedOut

from core.channels import ChannelError
from core.channels._telegram_api import _bot_request
from core.channels._telegram_transport import TelegramTransport
from core.channels.adapter import FileData, ReplyPlanFacts, RouteFacts, owed_reply_attempt
from core.channels.telegram import (
    TELEGRAM_CAPTION_LIMIT,
    TELEGRAM_MESSAGE_LIMIT,
    split_telegram_message,
)
from core.sessions import SessionAddress

from .engine_test_support import (
    QUEUE_DRAIN_TIMEOUT_SECONDS,
    HeldRuns,
    channel_state,
    make_completed_run,
    settle_replies,
)
from .telegram_test_support import (
    ManualClock,
    drain_chat_queue,
    make_adapter,
    make_update,
)

pytestmark = pytest.mark.usefixtures("channel_data_directory")

_GROUP_SESSION = "ch-tg-assistant--10001"


def _unsent_failure() -> NetworkError:
    """A PTB failure translated from an httpx connection that never opened."""
    error = NetworkError("httpx.ConnectError: connection refused")
    error.__cause__ = httpx.ConnectError("connection refused")
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_id", "topic", "replace_agent"),
    [(12345, None, False), (-10001, 42, False), (12345, None, True)],
    ids=["direct", "forum-topic", "replaced-before-relay"],
)
async def test_replies_follow_the_origin_across_tool_posts_and_automatic_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chat_id: int,
    topic: int | None,
    replace_agent: bool,
) -> None:
    session_id = "research-webui"
    identity = "original"

    async def start(*_args: Any, **kwargs: Any) -> Any:
        nonlocal identity
        await kwargs["prepare_guard"]()
        if replace_agent:
            identity = "replacement"
        return make_completed_run(output_text="answer", session_id=session_id)

    trigger = AsyncMock(side_effect=start)
    adapter, sessions, _, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[chat_id],
        admin_user_ids=["50"],
        bot_id=42,
        trigger_run=trigger,
        telegram_agent_identity=lambda _agent_id: identity,
    )
    adapter._engine.config.telegram_grants["research"] = [str(chat_id)]
    origin_session = sessions.create("research", session_id=session_id)
    origin = RouteFacts("research", session_id, origin_session.generation_id, identity)
    state = channel_state(tmp_path)
    state.bind_platform("tg-assistant", "telegram")
    thread_id = str(topic) if topic is not None else None
    state.record_telegram_messages("tg-assistant", 42, str(chat_id), thread_id, (9,), origin)
    bot.send_message.return_value = SimpleNamespace(
        message_id=20,
        chat=SimpleNamespace(id=chat_id),
        message_thread_id=topic,
        is_topic_message=topic is not None,
    )

    try:
        for index, replied_to in enumerate((9, 20), start=10):
            update = make_update(
                chat_id=chat_id,
                text=f"question {index}",
                message_id=index,
                message_thread_id=topic,
                is_topic_message=topic is not None,
                reply_to_message=SimpleNamespace(
                    message_id=replied_to, from_user=SimpleNamespace(id=42)
                ),
            )
            await adapter._handle_inbound_message(update, None)
            await drain_chat_queue(adapter, chat_id)
            if replace_agent:
                trigger.assert_awaited_once()
                bot.send_message.assert_not_awaited()
                assert (
                    state.telegram_message_origin(
                        "tg-assistant", 42, str(chat_id), 20, thread_id=thread_id
                    )
                    is None
                )
                return

        assert [call.args for call in trigger.await_args_list] == [
            ("research", "question 10", session_id),
            ("research", "question 11", session_id),
        ]
        for call in trigger.await_args_list:
            assert call.kwargs["expected_session_generation_id"] == origin_session.generation_id
            assert call.kwargs["reply_surface"].platform_target == str(chat_id)
            assert call.kwargs["reply_surface"].thread_id == thread_id
        assert (
            state.telegram_message_origin("tg-assistant", 42, str(chat_id), 20, thread_id=thread_id)
            == origin
        )
        assert not sessions.exists(SessionAddress(None, "assistant", f"ch-tg-assistant-{chat_id}"))
        # The origin stays a WebUI Session; only its reply target follows the chat.
        metadata = sessions.get_metadata(SessionAddress(None, "research", session_id))
        assert "source_channel_id" not in metadata
        assert "platform_conv_id" not in metadata
        assert metadata["last_reply_target"]["platform"] == "telegram"
        assert metadata["last_reply_target"]["platform_target"] == str(chat_id)
    finally:
        await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_id", "thread", "is_topic_message", "reply_to", "message_thread_id"),
    [
        # Direct chats answer in sequence and never quote the question.
        (12345, None, False, None, None),
        # Group replies quote the question; forum topic replies stay in their topic.
        (-10001, 42, True, 777, 42),
        # Outside forum topics the thread id marks a plain reply chain; sending it
        # back would fail with "message thread not found".
        (-10001, 42, False, 777, None),
    ],
    ids=["direct", "forum-topic", "group-reply-chain"],
)
async def test_a_reply_quotes_the_group_message_on_its_first_chunk_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chat_id: int,
    thread: int | None,
    is_topic_message: bool,
    reply_to: int | None,
    message_thread_id: int | None,
) -> None:
    long_reply = "x" * (TELEGRAM_MESSAGE_LIMIT + 5)
    trigger = AsyncMock(
        return_value=make_completed_run(
            output_text=long_reply,
            session_id=_GROUP_SESSION if chat_id < 0 else "ch-tg-assistant-12345",
        )
    )
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[chat_id],
        response_mode="all",
        trigger_run=trigger,
    )

    await adapter._handle_inbound_message(
        make_update(
            chat_id=chat_id,
            text="hello",
            message_id=777 if chat_id < 0 else 555,
            message_thread_id=thread,
            is_topic_message=is_topic_message,
        ),
        None,
    )
    await drain_chat_queue(adapter, chat_id)

    first, second = (sent.kwargs for sent in bot.send_message.await_args_list)
    assert (first["chat_id"], len(first["text"]), second["chat_id"], len(second["text"])) == (
        chat_id,
        TELEGRAM_MESSAGE_LIMIT,
        chat_id,
        5,
    )
    assert first.get("message_thread_id") == second.get("message_thread_id") == message_thread_id
    if reply_to is None:
        assert "reply_parameters" not in first
    else:
        # The quoted message may be deleted meanwhile; the reply is still delivered.
        assert first["reply_parameters"] == telegram.ReplyParameters(
            message_id=reply_to, allow_sending_without_reply=True
        )
    assert "reply_parameters" not in second
    await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failed_chunk", "refusals"),
    [(1, 1), (1, 4), (0, 4)],
    ids=["transient", "partial", "deferred-first-chunk"],
)
async def test_a_failed_chunk_is_retried_without_resending_delivered_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_chunk: int, refusals: int
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345]
    )
    chunks = [letter * TELEGRAM_MESSAGE_LIMIT for letter in "abc"]
    payloads: list[dict[str, Any]] = []

    deferred = AsyncMock()
    monkeypatch.setattr("core.channels._conversation_replies._retry_sleep", deferred)

    async def send_message(**payload: Any) -> None:
        payloads.append(payload)
        attempts = sum(1 for sent in payloads if sent["text"] == chunks[failed_chunk])
        if payload["text"] == chunks[failed_chunk] and attempts <= refusals:
            raise _unsent_failure()

    bot.send_message.side_effect = send_message
    run = make_completed_run(output_text="".join(chunks))

    await adapter._engine.relay_run(
        run,
        ReplyPlanFacts(
            channel_id="tg-assistant",
            platform_target="12345",
            reply_to_message_id="42",
            thread_id="17",
        ),
    )
    await settle_replies(adapter._engine)

    if failed_chunk == 0:
        assert deferred.await_args is not None and deferred.await_args.args[0] >= 60
        expected = [chunks[0]] * 4 + chunks
    elif refusals == 4:
        expected = [chunks[0]] + [chunks[1]] * 4
    else:
        expected = [chunks[0], chunks[1], chunks[1], chunks[2]]
    assert [payload["text"] for payload in payloads] == expected
    assert all(payload["message_thread_id"] == 17 for payload in payloads)
    assert all(
        ("reply_parameters" in payload) == (payload["text"] == chunks[0]) for payload in payloads
    )
    await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_files", [False, True], ids=["text-chunks", "text-then-files"])
async def test_a_send_failing_after_a_delivered_part_is_possibly_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_files: bool
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345]
    )
    rejected = BadRequest("Chat not found")
    if with_files:
        # A message over the caption limit goes out as text before the files.
        message = "a" * (TELEGRAM_CAPTION_LIMIT + 1)
        bot.send_document.side_effect = [RetryAfter(3), rejected]
        files = [FileData("notes.txt", "text/plain", b"notes")]
    else:
        message = "a" * TELEGRAM_MESSAGE_LIMIT + "b"
        bot.send_message.side_effect = [None, rejected]
        files = None

    with pytest.raises(ChannelError) as raised:
        await adapter.send(message, "12345", files=files)

    # A certain rejection of a later part still leaves the first part visible.
    assert raised.value.possibly_delivered is True
    if with_files:
        bot.send_message.assert_awaited_once()
        assert bot.send_document.await_count == 2
    await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_error", "ptb_timedelta", "attempts", "retry_hints", "retry_after", "maybe_shown"),
    [
        # BadRequest also subclasses NetworkError, yet a rejected request never retries.
        (lambda: BadRequest("Message caption is too long"), False, 1, [], None, False),
        # Telegram may have posted the message before the timeout or the dropped
        # connection, so a repeat could duplicate it.
        (lambda: TimedOut("read timeout"), False, 1, [], None, True),
        (lambda: NetworkError("server disconnected"), False, 1, [], None, True),
        # A connection that never opened sent nothing.
        (_unsent_failure, False, 4, [None] * 3, None, False),
        (lambda: RetryAfter(retry_after=7), False, 4, [7.0] * 3, 7.0, False),
        # python-telegram-bot reports the flood wait as a timedelta in this mode.
        (lambda: RetryAfter(retry_after=7), True, 4, [7.0] * 3, 7.0, False),
    ],
    ids=[
        "bad-request",
        "timed-out",
        "disconnected",
        "connect-failed",
        "flood-wait-seconds",
        "flood-wait-timedelta",
    ],
)
async def test_send_errors_are_retried_by_their_telegram_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_error: Callable[[], Exception],
    ptb_timedelta: bool,
    attempts: int,
    retry_hints: list[float | None],
    retry_after: float | None,
    maybe_shown: bool,
) -> None:
    monkeypatch.setenv("PTB_TIMEDELTA", "1" if ptb_timedelta else "0")
    hints: list[float | None] = []

    def record_delay(
        _attempt: int, *, initial_delay: float, retry_after: float | None
    ) -> tuple[float, bool]:
        hints.append(retry_after)
        return 0, retry_after is not None

    monkeypatch.setattr("core.utils.retry.compute_retry_delay", record_delay)
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345]
    )
    error = make_error()
    bot.send_message.side_effect = error

    with pytest.raises(ChannelError) as raised:
        await adapter.send("hi", "12345")

    assert raised.value.__cause__ is error
    assert bot.send_message.await_count == attempts
    assert hints == retry_hints
    # The caller must not retry a send whose chunk already exhausted its attempts.
    assert raised.value.retryable is False
    assert raised.value.retry_after == retry_after
    assert raised.value.possibly_delivered is maybe_shown
    assert "error_type=" not in raised.value.user_message
    assert "channel=" not in raised.value.user_message
    await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_error",
    [
        lambda: ChatMigrated(-1001234567890),
        # Telegram's texts are server text; PTB appends parameters it does not know.
        lambda: BadRequest(
            "Chat not found. The server response contained unknown parameters: "
            "{'moved_to': -1001234567890}"
        ),
    ],
    ids=["chat-migrated", "unknown-parameters"],
)
async def test_send_errors_name_no_telegram_chat_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_error: Callable[[], Exception]
) -> None:
    # A lost reply is logged with its error and traceback: no external chat id in either.
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345]
    )
    bot.send_message.side_effect = make_error()

    with pytest.raises(ChannelError) as raised:
        await adapter.send("hi", "12345")

    assert "1234567890" not in "".join(traceback.format_exception(raised.value))
    await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503, 401, 429])
async def test_telegram_http_failures_preserve_owed_delivery_status_and_privacy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    # A truncated post may have been delivered. A rejected token is definitive.
    body = (
        b'{"ok":false,"parameters":{"retry_after":120}}'
        if status == 429
        else b'{"ok":true,"result":{"text":"private-body'
    )
    response = AsyncMock(return_value=(status, body))
    monkeypatch.setattr(telegram.request.HTTPXRequest, "do_request", response)
    async with _bot_request(channel_id="test") as request:
        bot = telegram_ext.ExtBot(
            "1:fake",
            request=request,
            get_updates_request=request,
            rate_limiter=telegram_ext.AIORateLimiter(max_retries=0),
        )
        transport = TelegramTransport("test", lambda: bot, None)
        with owed_reply_attempt(), pytest.raises(ChannelError) as raised:
            await transport.send_text("12345", "hi")

    response.assert_awaited_once()
    assert raised.value.possibly_delivered == (status in (200, 503))
    assert raised.value.retryable == (status == 429)
    assert raised.value.retry_after == (120 if status == 429 else None)
    assert "private-body" not in caplog.text
    assert "private-body" not in "".join(traceback.format_exception(raised.value))
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_messages_split_by_telegram_utf16_length_without_breaking_characters() -> None:
    # "😀" is one code point but two UTF-16 units, so four units hold two of them.
    assert split_telegram_message("😀" * 8, max_chars=4) == ["😀😀"] * 4
    assert split_telegram_message("a\ud800😀b\udc00", max_chars=4) == ["a\ud800😀", "b\udc00"]
    # An odd budget rounds down instead of cutting a surrogate pair in half.
    message = "a😀b😀c"
    chunks = split_telegram_message(message, max_chars=3)
    assert "".join(chunks) == message
    for chunk in chunks:
        encoded = chunk.encode("utf-16-le")
        assert len(encoded) // 2 <= 3
        assert encoded.decode("utf-16-le") == chunk


@pytest.mark.asyncio
async def test_typing_shows_in_the_topic_while_a_run_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    held = HeldRuns()
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        response_mode="all",
        trigger_run=held.trigger,
        clock=clock,
    )

    await adapter._handle_inbound_message(
        make_update(chat_id=-10001, message_thread_id=42, is_topic_message=True), None
    )
    await held.wait_started(_GROUP_SESSION)

    async def typing_started() -> None:
        while not bot.send_chat_action.await_count:
            await asyncio.sleep(0)

    await asyncio.wait_for(typing_started(), timeout=QUEUE_DRAIN_TIMEOUT_SECONDS)
    bot.send_chat_action.assert_awaited_once_with(
        chat_id=-10001, action="typing", message_thread_id=42
    )
    # Telegram shows the indicator for about five seconds, so it is refreshed.
    await clock.advance(4)
    assert bot.send_chat_action.await_count == 2

    held.release()
    await drain_chat_queue(adapter, -10001)
    await clock.advance(4)
    assert bot.send_chat_action.await_count == 2
    await adapter.stop()


@pytest.mark.asyncio
async def test_stopping_typing_keeps_a_cancellation_of_the_waiting_worker() -> None:
    # Stopping a Channel waits for its conversation workers. A worker that
    # absorbed its cancellation while the indicator wound down would wait for
    # its next queued message forever.
    typing = asyncio.Event()
    winding_down = asyncio.Event()

    async def send_chat_action(**_payload: Any) -> None:
        typing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # A request takes a moment to wind down; a second cancellation ends it.
            winding_down.set()
            await asyncio.Event().wait()
            raise

    transport = TelegramTransport(
        "tg-assistant", lambda: SimpleNamespace(send_chat_action=send_chat_action), None
    )
    reply_ready = asyncio.Event()

    async def relay() -> None:
        async with transport.activity_indicator("12345"):
            await reply_ready.wait()

    worker = asyncio.create_task(relay())
    await typing.wait()
    reply_ready.set()
    # The worker left its block and now waits for the indicator to end.
    await winding_down.wait()
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker


def _file(filename: str, media_type: str) -> FileData:
    return FileData(filename=filename, media_type=media_type, data=filename.encode())


_PNG = _file("a.png", "image/png")
_JPG = _file("b.jpg", "image/jpeg")
_PDF = _file("c.pdf", "application/pdf")
_PDF2 = _file("d.pdf", "application/pdf")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "files", "thread_id", "expected"),
    [
        ("caption", [_PNG], "42", [("send_photo", [("a.png", "caption")])]),
        ("caption", [_PDF], "1", [("send_document", [("c.pdf", "caption")])]),
        (
            # Photos and documents cannot share a media group.
            "caption",
            [_PNG, _PDF],
            "42",
            [("send_photo", [("a.png", "caption")]), ("send_document", [("c.pdf", None)])],
        ),
        (
            "caption",
            [_PNG, _JPG],
            None,
            [("send_media_group", [("a.png", "caption"), ("b.jpg", None)])],
        ),
        (
            "caption",
            [_PNG, _JPG, _PDF, _PDF2],
            "42",
            [
                ("send_media_group", [("a.png", "caption"), ("b.jpg", None)]),
                ("send_media_group", [("c.pdf", None), ("d.pdf", None)]),
            ],
        ),
        (
            "x" * TELEGRAM_CAPTION_LIMIT,
            [_PNG],
            None,
            [("send_photo", [("a.png", "x" * TELEGRAM_CAPTION_LIMIT)])],
        ),
        (
            # A caption over Telegram's limit is sent as its own message first.
            "x" * (TELEGRAM_CAPTION_LIMIT + 1),
            [_PNG],
            "42",
            [
                ("send_message", "x" * (TELEGRAM_CAPTION_LIMIT + 1)),
                ("send_photo", [("a.png", None)]),
            ],
        ),
    ],
    ids=[
        "photo",
        "document",
        "photo-and-document",
        "photo-group",
        "photo-and-document-groups",
        "caption-at-limit",
        "caption-over-limit",
    ],
)
async def test_files_are_sent_as_photos_documents_or_media_groups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    files: list[FileData],
    thread_id: str | None,
    expected: list[tuple[str, Any]],
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[-10001]
    )
    sent: list[tuple[str, Any]] = []

    def record(method: str) -> AsyncMock:
        async def send(**payload: Any) -> None:
            # Every part of the message lands in the same forum topic, if any.
            assert (payload["chat_id"], payload.get("message_thread_id")) == (
                -10001,
                None if thread_id in (None, "1") else int(thread_id),
            )
            sent.append((method, payload))

        return AsyncMock(side_effect=send)

    for method in ("send_message", "send_photo", "send_document", "send_media_group"):
        setattr(bot, method, record(method))

    await adapter.send(message, "-10001", files=files, thread_id=thread_id)

    contents = {file.filename: file.data for file in files}

    def describe(method: str, payload: dict[str, Any]) -> Any:
        if method == "send_message":
            return payload["text"]
        if method == "send_media_group":
            # Each group entry must point at its own multipart upload, or Telegram
            # rejects the whole group with "media not found".
            for item in payload["media"]:
                assert item.media.attach_uri.startswith("attach://")
                assert item.media.input_file_content == contents[item.media.filename]
            return [(item.media.filename, item.caption) for item in payload["media"]]
        upload = payload["photo" if method == "send_photo" else "document"]
        assert upload.input_file_content == contents[upload.filename]
        return [(upload.filename, payload.get("caption"))]

    assert [(method, describe(method, payload)) for method, payload in sent] == expected
    await adapter.stop()


@pytest.mark.asyncio
async def test_migration_retries_only_the_refused_chunk_and_remembers_its_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    persist = Mock()
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[-500], chat_migration_persister=persist
    )
    bot.send_message.side_effect = [None, ChatMigrated(-100500), None, None]
    first = "x" * TELEGRAM_MESSAGE_LIMIT
    try:
        await adapter.send(first + "tail", "-500")
        await adapter.send("next", "-500")
        assert [
            (c.kwargs["chat_id"], c.kwargs["text"]) for c in bot.send_message.await_args_list
        ] == [(-500, first), (-500, "tail"), (-100500, "tail"), (-100500, "next")]
        persist.assert_called_once_with("-500", "-100500")
    finally:
        await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("destination_allowed", "current_account"), [(True, True), (False, True), (True, False)]
)
async def test_old_reply_targets_after_restart_require_a_confirmed_allowed_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    destination_allowed: bool,
    current_account: bool,
) -> None:
    persist = Mock()
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-100500] if destination_allowed else [-42],
        chat_migration_persister=persist,
    )
    monkeypatch.setattr(adapter, "_migration_account_is_current", lambda: current_account)
    bot.send_message.side_effect = [ChatMigrated(-100500), None]
    try:
        if destination_allowed and current_account:
            await adapter._transport.send_text("-500", "reply", reply_to_message_id="19")
            assert bot.send_message.await_args.kwargs == {"chat_id": -100500, "text": "reply"}
        else:
            with pytest.raises(ChannelError):
                await adapter.send("reply", "-500")
            assert bot.send_message.await_count == 1
        persist.assert_not_called()
    finally:
        await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("album", [False, True])
async def test_only_photo_specific_refusals_resend_the_rejected_batch_as_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, album: bool
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(tmp_path, monkeypatch, allowed_chat_ids=[-500])
    photos = [_file("a.png", "image/png")]
    if album:
        photos.append(_file("b.jpg", "image/jpeg"))
    method = bot.send_media_group if album else bot.send_photo
    method.side_effect = (
        [BadRequest("PHOTO_INVALID_DIMENSIONS"), None]
        if album
        else BadRequest("PHOTO_INVALID_DIMENSIONS")
    )
    try:
        await adapter.send("caption", "-500", files=photos, thread_id="42")
        fallback = bot.send_media_group if album else bot.send_document
        sent = fallback.await_args.kwargs
        assert (sent["chat_id"], sent["message_thread_id"]) == (-500, 42)
        if album:
            assert [item.type for item in sent["media"]] == ["document", "document"]
            assert [item.caption for item in sent["media"]] == ["caption", None]
            assert [item.media.input_file_content for item in sent["media"]] == [
                f.data for f in photos
            ]
        else:
            assert (sent["caption"], sent["document"].input_file_content) == (
                "caption",
                photos[0].data,
            )
        calls = fallback.await_count
        method.side_effect = BadRequest("Not enough rights to send photos")
        with pytest.raises(ChannelError):
            await adapter.send(None, "-500", files=photos)
        assert fallback.await_count == calls + int(album)
    finally:
        await adapter.stop()
