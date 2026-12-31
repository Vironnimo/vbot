"""Telegram inbound media: attachments, downloads, quoted media, albums and forwarding comments."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import zipfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, NetworkError

import core.channels._conversation_content as content
import core.channels._telegram_inbound as telegram_inbound
from core.attachments import AttachmentStore
from core.channels._telegram_transport import _INBOUND_FILE_READ_TIMEOUT_SECONDS
from core.channels.telegram import TelegramChannelAdapter
from core.chat import MessageSender
from core.chat.content_blocks import FileBlock, MediaBlock, TextBlock
from core.sessions import SessionAddress

from .engine_test_support import (
    QUEUE_DRAIN_TIMEOUT_SECONDS,
    SESSION_ID,
    make_completed_run,
    make_new_only_dispatcher,
)
from .telegram_test_support import (
    PNG_BYTES,
    GatedAccessRegistry,
    ManualClock,
    drain_chat_queue,
    make_adapter,
    make_media_update,
    make_update,
    make_workflow_dispatcher,
    photo,
    sent_texts,
    telegram_file,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]

_GROUP_SESSION = "ch-tg-assistant--10001"
_OGG_BYTES = b"OggS\x00\x02opus"
_MP4_BYTES = b"\x00\x00\x00\x18ftypisom"
_ALBUM_WINDOW = telegram_inbound._ALBUM_FLUSH_SECONDS
_SETTLE_WINDOW = telegram_inbound._FORWARD_COMMENT_SETTLE_SECONDS


def _media(file_unique_id: str = "vu-1", **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(file_id="media-1", file_unique_id=file_unique_id, **fields)


def _zip_bytes() -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(zipfile.ZipInfo("hello.txt"), b"hello")
    return stream.getvalue()


def _run_contents(trigger: AsyncMock) -> list[Any]:
    return [awaited.args[1] for awaited in trigger.await_args_list]


@pytest.mark.parametrize(
    ("media", "payload", "file_id", "block_type", "media_type", "filename"),
    [
        (
            # Telegram lists every size of a photo; the largest (last) is fetched.
            {
                "photo": [
                    SimpleNamespace(file_id="photo-small", file_unique_id="small"),
                    SimpleNamespace(file_id="photo-large", file_unique_id="uniq-1"),
                ]
            },
            PNG_BYTES,
            "photo-large",
            MediaBlock,
            "image/png",
            "telegram-photo-uniq-1.jpg",
        ),
        (
            {"voice": _media()},
            _OGG_BYTES,
            "media-1",
            MediaBlock,
            "audio/ogg",
            "telegram-voice-vu-1.ogg",
        ),
        (
            {"audio": _media(title='City "North"', performer="Team\nA")},
            b"\xff\xfa\x90\x00\xc0\x5c" + bytes(411),
            "media-1",
            MediaBlock,
            "audio/mpeg",
            "telegram-audio-vu-1.mp3",
        ),
        (
            {"video": _media(start_timestamp=timedelta(seconds=3))},
            _MP4_BYTES,
            "media-1",
            MediaBlock,
            "video/mp4",
            "telegram-video-vu-1.mp4",
        ),
        (
            {"video": _media(start_timestamp=0)},
            _MP4_BYTES,
            "media-1",
            MediaBlock,
            "video/mp4",
            "telegram-video-vu-1.mp4",
        ),
        (
            {"video_note": _media()},
            _MP4_BYTES,
            "media-1",
            MediaBlock,
            "video/mp4",
            "telegram-video-note-vu-1.mp4",
        ),
        (
            # Animations also carry a backward-compatible document; the animation wins.
            {
                "animation": _media(),
                "document": SimpleNamespace(
                    file_id="compat-document", file_unique_id="cd", file_name="animation.mp4"
                ),
            },
            _MP4_BYTES,
            "media-1",
            MediaBlock,
            "video/mp4",
            "telegram-animation-vu-1.mp4",
        ),
        (
            {"document": _media(file_name="report.pdf")},
            b"%PDF-1.7\n",
            "media-1",
            FileBlock,
            "application/pdf",
            "report.pdf",
        ),
        (
            {"document": _media(file_name="archive.zip")},
            _zip_bytes(),
            "media-1",
            FileBlock,
            "application/octet-stream",
            "archive.zip",
        ),
        (
            {"audio": _media(file_name="song.dsf")},
            b"DSD\x20\x1c\x00\x00\x00",
            "media-1",
            FileBlock,
            "application/octet-stream",
            "song.dsf",
        ),
        (
            # A document is classified by its content: an MP3 sent as a file is audio.
            {"document": _media(file_name="song.mp3")},
            b"ID3\x04\x00\x00\x00\x00\x00\x00",
            "media-1",
            MediaBlock,
            "audio/mpeg",
            "song.mp3",
        ),
    ],
    ids=[
        "photo",
        "voice",
        "audio",
        "video",
        "video-explicit-start",
        "video-note",
        "animation",
        "pdf-document",
        "zip-document",
        "unknown-audio",
        "audio-document",
    ],
)
async def test_inbound_media_reaches_the_agent_as_a_stored_attachment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    media: dict[str, Any],
    payload: bytes,
    file_id: str,
    block_type: type[MediaBlock | FileBlock],
    media_type: str,
    filename: str,
) -> None:
    store = AttachmentStore(tmp_path)
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], trigger_run=trigger, attachment_store=store
    )
    bot.get_file.return_value = telegram_file(payload)

    update = make_media_update(
        caption=" \U0001f4d8 check this Alex ",
        caption_entities=[
            SimpleNamespace(type="text_link", offset=4, length=10, url="https://east.test"),
            SimpleNamespace(type="text_mention", offset=15, length=4, user=SimpleNamespace(id=701)),
        ],
        **media,
    )
    await adapter._handle_inbound_media(update, None)
    await drain_chat_queue(adapter, 12345)

    # Telegram may answer getFile only after fetching a fresh upload, so it gets
    # more than PTB's 5 s default read timeout.
    bot.get_file.assert_awaited_once_with(file_id, read_timeout=_INBOUND_FILE_READ_TIMEOUT_SECONDS)
    assert _INBOUND_FILE_READ_TIMEOUT_SECONDS > 5
    [[caption, *metadata, block]] = _run_contents(trigger)
    assert caption == TextBlock(
        type="text", text="\U0001f4d8 [check this](https://east.test) [Alex](tg://user?id=701)"
    )
    if "audio" in media and hasattr(media["audio"], "title"):
        (details,) = metadata
        assert json.loads(details.text.split("] ", 1)[1]) == {
            "title": 'City "North"',
            "performer": "Team\nA",
        }
    elif "video" in media:
        (details,) = metadata
        expected = 0 if media["video"].start_timestamp == 0 else 3
        assert json.loads(details.text.split("] ", 1)[1]) == {"start_seconds": expected}
    else:
        assert not metadata
    assert isinstance(block, block_type)
    assert (block.media_type, block.filename) == (media_type, filename)
    record = store.get(block.attachment_id)
    assert record.media_type == media_type
    assert Path(record.file_path).read_bytes() == payload
    await adapter.stop()


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("source", ["command", "addressed-command", "url", "button", "title"])
async def test_group_caption_checks_both_visible_text_and_link_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quoted: bool, source: str
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        bot_username="MyBot",
        bot_id=999,
        response_mode="all",
        attachment_store=AttachmentStore(tmp_path),
        command_dispatcher=make_workflow_dispatcher(),
    )
    bot.delete_message = AsyncMock(return_value=True)
    bot.get_file.return_value = telegram_file(PNG_BYTES)
    url = "https://example.test/"
    if source in ("url", "button", "title"):
        caption = "details"
        key = "ghp_" + ("AbCdEf0123456789" * 3)[:36]
        url += key
    else:
        command = "/secret@MyBot" if source == "addressed-command" else "/secret"
        caption = f"{command} TOKEN synthetic-value"
    media = make_media_update(
        chat_id=-10001,
        message_id=700,
        caption=caption,
        caption_entities=[SimpleNamespace(type="text_link", offset=0, length=7, url=url)],
        photo=photo("u1"),
        from_user=SimpleNamespace(id=71),
    )
    if source == "button":
        media.effective_message.caption_entities = []
        media.effective_message.reply_markup = SimpleNamespace(
            inline_keyboard=[[SimpleNamespace(text=f"Plan <{key}>", url="https://example.test")]]
        )
    if source == "title":
        media.effective_message.caption_entities = []
        media.effective_message.photo = []
        media.effective_message.audio = _media(title=f"Plan\n{key}")
    if quoted:
        reply = make_update(
            chat_id=-10001,
            message_id=701,
            text="See this",
            reply_to_message=media.effective_message,
        )
        await adapter._handle_inbound_message(reply, None)
    else:
        await adapter._handle_inbound_media(media, None)
    await drain_chat_queue(adapter, -10001)
    trigger.assert_not_awaited()
    bot.delete_message.assert_awaited_once_with(chat_id=-10001, message_id=700)
    bot.get_file.assert_not_awaited()
    await adapter.stop()


async def test_a_group_text_upload_with_a_key_is_refused_before_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        response_mode="all",
        attachment_store=AttachmentStore(tmp_path),
    )
    key = b"ghp_" + (b"AbCdEf0123456789" * 3)[:36]
    bot.get_file.return_value = telegram_file(b"TOKEN=" + key)
    bot.delete_message = AsyncMock(return_value=True)
    await adapter._handle_inbound_media(
        make_media_update(chat_id=-10001, message_id=701, document=_media(file_name="config.env")),
        None,
    )
    await drain_chat_queue(adapter, -10001)
    trigger.assert_not_awaited()
    bot.delete_message.assert_awaited_once_with(chat_id=-10001, message_id=701)
    assert not list((tmp_path / "artifacts" / "attachments").glob("*"))
    assert any("Rotate" in reply for reply in sent_texts(bot))
    await adapter.stop()


@pytest.mark.parametrize(
    ("row", "media", "get_file_count", "reply"),
    [
        ("transient-network-error", {"voice": _media()}, 2, "ok"),
        (
            "persistent-network-error",
            {"voice": _media()},
            4,
            content._MEDIA_DOWNLOAD_FAILED_REPLY,
        ),
        ("oversized", {"photo": photo("u1")}, 1, content._FILE_TOO_LARGE_REPLY),
        ("oversized-event", {"voice": _media(file_size=65)}, 0, content._FILE_TOO_LARGE_REPLY),
        ("short-event", {"voice": _media(file_size=len(_OGG_BYTES))}, 2, "ok"),
        ("short-lookup", {"voice": _media()}, 4, content._MEDIA_DOWNLOAD_FAILED_REPLY),
        ("invalid-lookup", {"voice": _media()}, 3, "ok"),
    ],
    ids=[
        "transient-network-error",
        "persistent-network-error",
        "oversized",
        "oversized-event",
        "short-event",
        "short-lookup",
        "invalid-lookup",
    ],
)
async def test_a_failed_download_is_retried_or_explained_to_the_sender(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    row: str,
    media: dict[str, Any],
    get_file_count: int,
    reply: str,
) -> None:
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path, max_size_bytes=64),
    )
    bot.get_file.side_effect = {
        "transient-network-error": [NetworkError("timeout"), telegram_file(_OGG_BYTES)],
        "persistent-network-error": NetworkError("timeout"),
        "oversized-event": AssertionError("metadata fetched"),
        "short-event": [telegram_file(_OGG_BYTES[:-1], file_size=1), telegram_file(_OGG_BYTES)],
        "short-lookup": [
            telegram_file(_OGG_BYTES[:-1], file_size=size)
            for size in (len(_OGG_BYTES), None, None, None)
        ],
        "invalid-lookup": [
            SimpleNamespace(file_unique_id="different", download_as_bytearray=None),
            SimpleNamespace(file_size=-1, download_as_bytearray=None),
            telegram_file(_OGG_BYTES),
        ],
        # Telegram reports the size first; an oversized body is never fetched.
        "oversized": [
            SimpleNamespace(
                file_size=1_000_000,
                download_as_bytearray=AsyncMock(side_effect=AssertionError("body fetched")),
            )
        ],
    }[row]

    await adapter._handle_inbound_media(make_media_update(**media), None)
    await drain_chat_queue(adapter, 12345)

    assert bot.get_file.await_count == get_file_count
    assert trigger.await_count == (1 if reply == "ok" else 0)
    assert sent_texts(bot) == [reply]
    await adapter.stop()


@pytest.mark.parametrize(
    ("caption", "structured", "selection", "expired"),
    [
        ("Sunset", False, None, False),
        ("Sunset", True, None, False),
        ("/start@MyBot vbot_private", False, "vbot_private", False),
        ("Sunset", False, "Sun", False),
        ("Sunset", False, "Sun", True),
        (None, False, "Blue", False),
    ],
)
async def test_an_addressed_reply_to_a_photo_brings_the_quoted_photo_along(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caption: str | None,
    structured: bool,
    selection: str | None,
    expired: bool,
) -> None:
    trigger = AsyncMock(
        return_value=make_completed_run(output_text="ok", session_id=_GROUP_SESSION)
    )
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        admin_user_ids=["50"],
        bot_username="MyBot",
        bot_id=999,
        response_mode="all" if structured else "mention",
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
    )
    quoted_file = telegram_file(PNG_BYTES, file_size=len(PNG_BYTES))
    if expired:
        quoted_file.download_as_bytearray.side_effect = BadRequest("File unavailable")
    bot.get_file.return_value = quoted_file
    quoted_photo = SimpleNamespace(
        from_user=SimpleNamespace(id=77, full_name="Juan", username="juan"),
        sender_chat=SimpleNamespace(id=-123, title="News") if structured else None,
        text="Red or Blue" if caption is None else None,
        caption=caption,
        photo=photo("juan-1") if caption else None,
    )

    if structured:
        question = "[poll] Where?\n- Left\n- Right"
        await adapter._handle_inbound_structured_message(
            make_media_update(
                chat_id=-10001,
                message_id=701,
                reply_to_message=quoted_photo,
                poll=SimpleNamespace(
                    question="Where?",
                    options=[SimpleNamespace(text="Left"), SimpleNamespace(text="Right")],
                ),
            ),
            None,
        )
    else:
        question = "@MyBot, what do you think?"
        update = make_update(
            chat_id=-10001, text=question, message_id=701, reply_to_message=quoted_photo
        )
        if selection:
            update.effective_message.quote = SimpleNamespace(text=selection)
        await adapter._handle_inbound_message(update, None)
    await drain_chat_queue(adapter, -10001)

    if caption and caption.startswith("/start"):
        bot.get_file.assert_not_awaited()
        assert trigger.await_args is not None
        assert trigger.await_args.args[1] == "@MyBot, what do you think?"
        await adapter.stop()
        return

    # The quoted photo is only downloaded because the reply addresses the bot.
    if caption:
        bot.get_file.assert_awaited_once()
        assert bot.get_file.await_args.args == ("photo-juan-1",)
        quoted_file.download_as_bytearray.assert_awaited_once()
    else:
        bot.get_file.assert_not_awaited()
    assert trigger.await_args is not None
    blocks = trigger.await_args.args[1]
    author = "News|-123" if structured else "Juan|77"
    assert blocks[:2] == [
        TextBlock(type="text", text=question),
        TextBlock(type="text", text=f"[quoted-message] [{author}|member]:"),
    ]
    if selection:
        assert f'"{selection}"' in blocks[2].text
    if expired:
        assert blocks[3:] == [TextBlock(type="text", text="[quoted attachment unavailable]")]
    elif caption:
        assert len(blocks) == 4 + bool(selection)
        assert blocks[-2] == TextBlock(type="text", text="Sunset")
        assert isinstance(blocks[-1], MediaBlock)
    else:
        assert len(blocks) == 3
    assert trigger.await_args.kwargs["sender"] == MessageSender(
        id="50", display_name="50", role="admin"
    )
    assert "tool_restriction" not in trigger.await_args.kwargs
    await adapter.stop()


@pytest.mark.parametrize("forwarded", [True, False], ids=["forwarded-photo", "own-photo"])
async def test_a_forwarding_comment_joins_the_forwarded_media_in_one_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forwarded: bool,
) -> None:
    clock = ManualClock()
    trigger = AsyncMock(side_effect=lambda *_args, **_kwargs: make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
        clock=clock,
    )
    bot.get_file.return_value = telegram_file(PNG_BYTES)

    await adapter._handle_inbound_message(
        make_update(text="Please edit this image", message_id=700), None
    )
    # The photo follows inside the settle window and decides the comment's fate;
    # the window itself never elapses.
    await clock.advance(_SETTLE_WINDOW * 0.9)
    origin = SimpleNamespace(type="user", sender_user=SimpleNamespace(id=77, full_name="Pat"))
    await adapter._handle_inbound_media(
        make_media_update(
            message_id=701, forward_origin=origin if forwarded else None, photo=photo("uniq-1")
        ),
        None,
    )
    await drain_chat_queue(adapter, 12345)

    if forwarded:
        [[comment, source, image]] = _run_contents(trigger)
        assert comment == TextBlock(type="text", text="Please edit this image")
        assert json.loads(source.text.split("] ", 1)[1]) == {
            "type": "user",
            "id": 77,
            "name": "Pat",
        }
    else:
        # A photo the sender took themselves is not the forward the comment announced.
        text, [image] = _run_contents(trigger)
        assert text == "Please edit this image"
    assert image.filename == "telegram-photo-uniq-1.jpg"
    await adapter.stop()


async def test_group_forward_comment_keeps_its_own_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, _sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        trigger_run=AsyncMock(
            return_value=make_completed_run(output_text="ok", session_id=_GROUP_SESSION)
        ),
        bot_username="MyBot",
        bot_id=999,
        attachment_store=AttachmentStore(tmp_path),
        clock=ManualClock(),
    )
    bot.get_file.return_value = telegram_file(PNG_BYTES)
    comment = make_update(
        chat_id=-10001,
        message_id=700,
        text="@MyBot compare",
        reply_to_message=SimpleNamespace(
            from_user=SimpleNamespace(id=77, full_name="Juan"),
            caption="North or South",
            photo=photo("old"),
        ),
    )
    comment.effective_message.quote = SimpleNamespace(text="South")
    await adapter._handle_inbound_message(comment, None)
    bot.get_file.assert_not_awaited()
    await adapter._handle_inbound_media(
        make_media_update(
            chat_id=-10001,
            message_id=701,
            forward_origin=SimpleNamespace(type="hidden_user"),
            photo=photo("new"),
        ),
        None,
    )
    await drain_chat_queue(adapter, -10001)
    [[question, _origin, photo_now, author, excerpt, caption, photo_before]] = _run_contents(
        trigger
    )
    assert question.text == "@MyBot compare"
    assert "Juan|77" in author.text and '"South"' in excerpt.text
    assert caption.text == "North or South"
    assert (photo_now.filename, photo_before.filename) == (
        "telegram-photo-new.jpg",
        "telegram-photo-old.jpg",
    )
    await adapter.stop()


async def test_observed_group_forwards_keep_commands_quoted_without_downloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, sessions, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        bot_username="MyBot",
        bot_id=999,
        command_dispatcher=make_workflow_dispatcher(),
        clock=ManualClock(),
    )
    adapter._config.observe_unaddressed = True
    origin = SimpleNamespace(type="hidden_user", sender_user_name="@MyBot")
    markup = SimpleNamespace(
        inline_keyboard=[[SimpleNamespace(text="@MyBot", url="https://plan.invalid")]]
    )
    update = make_update(chat_id=-10001, message_id=700, text="/start")
    update.effective_message.forward_origin = origin
    update.effective_message.reply_markup = markup
    await adapter._handle_inbound_message(update, None)
    await adapter._handle_inbound_media(
        make_media_update(
            chat_id=-10001,
            message_id=701,
            caption="/new",
            forward_origin=origin,
            reply_markup=markup,
            photo=photo("u1"),
        ),
        None,
    )
    await drain_chat_queue(adapter, -10001)
    address = SessionAddress(project_id=None, agent_id="assistant", session_id=_GROUP_SESSION)
    notes = [m.content for m in sessions.get(address).load() if m.role == "note"]
    assert [json.loads(str(note).split("[Telegram forward] ", 1)[1]) for note in notes[-2:]] == [
        {
            "type": "hidden_user",
            "name": "@MyBot",
            "text": text,
            "url_buttons": [
                {"row": 1, "column": 1, "label": "@MyBot", "url": "https://plan.invalid"}
            ],
        }
        for text in ("/start", "/new")
    ]
    trigger.assert_not_awaited()
    bot.get_file.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    await adapter.stop()


async def test_an_album_becomes_one_run_once_its_items_stop_arriving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    trigger = AsyncMock(
        return_value=make_completed_run(output_text="ok", session_id=_GROUP_SESSION)
    )
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        bot_username="MyBot",
        bot_id=999,
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
        clock=clock,
    )
    bot.get_file.side_effect = [telegram_file(PNG_BYTES + bytes([index])) for index in range(3)]

    # Items arrive inside the window but span more than one window in total, and
    # only the middle item addresses the bot.
    for index, caption in enumerate([None, "@MyBot what do you see?", None]):
        await adapter._handle_inbound_media(
            make_media_update(
                chat_id=-10001,
                user_full_name="Alice Example",
                media_group_id="album-1",
                caption=caption,
                photo=photo(f"uniq-{index}"),
            ),
            None,
        )
        await clock.advance(_ALBUM_WINDOW * 0.6)
    trigger.assert_not_awaited()
    await clock.advance(_ALBUM_WINDOW)
    await drain_chat_queue(adapter, -10001)

    trigger.assert_awaited_once()
    assert trigger.await_args is not None
    assert [type(block) for block in trigger.await_args.args[1]] == [
        MediaBlock,
        TextBlock,
        MediaBlock,
        MediaBlock,
    ]
    assert trigger.await_args.kwargs["sender"] == MessageSender(
        id="50", display_name="Alice Example"
    )
    await adapter.stop()


@pytest.mark.parametrize(
    ("mode", "addressed_item", "intervening_text"),
    [
        ("mention", "right", False),
        ("mention", "left", False),
        ("all", None, False),
        ("all", None, True),
    ],
)
async def test_another_topics_photo_waits_for_the_complete_album(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    addressed_item: str | None,
    intervening_text: bool,
) -> None:
    clock = ManualClock()
    trigger = AsyncMock(
        side_effect=lambda *_args, **_kwargs: make_completed_run(
            output_text="ok", session_id=_GROUP_SESSION
        )
    )
    adapter, _, _, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        response_mode=mode,
        bot_username="MyBot",
        bot_id=999,
        clock=clock,
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
    )
    bot.get_file.side_effect = [telegram_file(PNG_BYTES + bytes([i])) for i in range(3)]

    async def send(name: str, topic: int, message_id: int) -> None:
        update = make_media_update(
            chat_id=-10001,
            message_id=message_id,
            is_topic_message=True,
            media_group_id="pair" if topic == 11 else None,
            photo=photo(name),
            caption="@MyBot compare" if name == addressed_item else None,
        )
        update.effective_message.message_thread_id = topic
        await adapter._handle_inbound_media(update, None)

    try:
        await send("left", 11, 1)
        await clock.advance(0.05)
        if intervening_text:
            await adapter._handle_inbound_message(
                make_update(
                    chat_id=-10001,
                    message_id=2,
                    text="separate",
                    is_topic_message=True,
                    message_thread_id=22,
                ),
                None,
            )
        await send("other", 22, 3)
        await clock.advance(0.05)
        await send("right", 11, 4)
        await clock.advance(_ALBUM_WINDOW - 0.05)
        bot.get_file.assert_not_awaited()
        await clock.advance(0.1)
        await drain_chat_queue(adapter, -10001)
        turns = [
            body
            if isinstance(body, str)
            else [part.filename for part in body if isinstance(part, MediaBlock)]
            for body in _run_contents(trigger)
        ]
        assert turns == [
            ["telegram-photo-left.jpg", "telegram-photo-right.jpg"],
            *(["separate"] if intervening_text else []),
            *([["telegram-photo-other.jpg"]] if mode == "all" else []),
        ]
        assert all(call.args[2] == _GROUP_SESSION for call in trigger.await_args_list)
    finally:
        await adapter.stop()


@pytest.mark.parametrize("release", ["command", "stop", "timer"])
async def test_an_album_keeps_its_place_before_later_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: str
) -> None:
    clock = ManualClock()
    trigger = AsyncMock(side_effect=lambda *_args, **_kwargs: make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
        command_dispatcher=make_new_only_dispatcher(),
        clock=clock,
    )
    bot.get_file.side_effect = [telegram_file(PNG_BYTES + bytes([i])) for i in range(2)]

    async def photo_update(index: int) -> None:
        await adapter._handle_inbound_media(
            make_media_update(
                message_id=index, media_group_id="album", photo=photo(f"uniq-{index}")
            ),
            None,
        )

    try:
        await photo_update(1)
        if release == "command":
            await adapter._handle_inbound_message(make_update(text="/new", message_id=2), None)
        await adapter._handle_inbound_message(make_update(text="after", message_id=3), None)
        if release == "stop":
            await adapter._inbound.stop()
        else:
            if release == "timer":
                # The text's timer expires before the restarted album window.
                await clock.advance(_ALBUM_WINDOW * 0.6)
                await photo_update(4)
            await clock.advance(_ALBUM_WINDOW)
        await drain_chat_queue(adapter, 12345)
        album, text = trigger.await_args_list
        assert album.args[2] == SESSION_ID
        assert len(album.args[1]) == (2 if release == "timer" else 1)
        assert text.args[1] == "after"
        assert (text.args[2] != SESSION_ID) == (release == "command")
    finally:
        await adapter.stop()


async def test_a_late_album_item_does_not_cancel_the_batch_already_dispatching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    registry = GatedAccessRegistry()
    trigger = AsyncMock(
        side_effect=lambda *_args, **_kwargs: make_completed_run(
            output_text="ok", session_id=_GROUP_SESSION
        )
    )
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        response_mode="all",
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
        access_registry=registry,
        clock=clock,
    )
    bot.get_file.side_effect = [telegram_file(PNG_BYTES + bytes([index])) for index in range(2)]

    def album_item(index: int) -> SimpleNamespace:
        return make_media_update(
            chat_id=-10001, media_group_id="album-1", photo=photo(f"uniq-{index}")
        )

    await adapter._handle_inbound_media(album_item(0), None)
    await clock.advance(_ALBUM_WINDOW)
    await registry.entered.wait()
    await adapter._handle_inbound_media(album_item(1), None)
    await clock.advance(_ALBUM_WINDOW)
    registry.release.set()
    await drain_chat_queue(adapter, -10001)

    assert [len(content) for content in _run_contents(trigger)] == [1, 1]
    await adapter.stop()


async def test_stop_completes_a_forwarding_comment_already_dispatching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    registry = GatedAccessRegistry()
    trigger = AsyncMock(
        side_effect=lambda *_args, **_kwargs: make_completed_run(
            output_text="ok", session_id=_GROUP_SESSION
        )
    )
    adapter, _sessions, _trigger, _bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        response_mode="all",
        trigger_run=trigger,
        access_registry=registry,
        clock=clock,
    )

    await adapter._handle_inbound_message(
        make_update(chat_id=-10001, text="question", message_id=700), None
    )
    await clock.advance(_SETTLE_WINDOW)
    await registry.entered.wait()
    # A full poll waits for the same in-flight dispatch before fetching more.
    adapter._polling_task = asyncio.create_task(adapter._inbound.wait_idle())
    # Only the adapter stops; the conversation engine outlives it, as in production.
    stopping = asyncio.create_task(TelegramChannelAdapter.stop(adapter))
    await asyncio.sleep(0)
    registry.release.set()
    await asyncio.wait_for(stopping, timeout=QUEUE_DRAIN_TIMEOUT_SECONDS)

    # The dispatch had taken the comment out of the settle window, and Telegram
    # had confirmed its update: stop lets it reach the conversation.
    assert not registry.cancelled.is_set()
    await drain_chat_queue(adapter, -10001)
    assert [awaited.args[1] for awaited in trigger.await_args_list] == ["question"]
    await adapter.stop()


@pytest.mark.parametrize(
    ("update", "window", "log_text"),
    [
        (
            make_media_update(chat_id=-10001, media_group_id="album-1", photo=photo("uniq-1")),
            _ALBUM_WINDOW,
            "Telegram album flush failed (channel=tg-assistant)",
        ),
        (
            make_update(chat_id=-10001, text="question", message_id=700),
            _SETTLE_WINDOW,
            "Telegram forward-comment flush failed (channel=tg-assistant)",
        ),
    ],
    ids=["album", "forwarding-comment"],
)
async def test_a_failed_delayed_dispatch_is_logged_with_its_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    update: SimpleNamespace,
    window: float,
    log_text: str,
) -> None:
    # Losing buffered inbound messages is not expected; the warning must carry the
    # traceback, but never the album id or the chat id.
    clock = ManualClock()
    adapter, _sessions, trigger, _bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-10001],
        response_mode="all",
        attachment_store=AttachmentStore(tmp_path),
        access_registry=GatedAccessRegistry(error=RuntimeError("registry unavailable")),
        clock=clock,
    )
    caplog.set_level(logging.WARNING, logger="vbot.channels.telegram")
    handler = (
        adapter._handle_inbound_media
        if hasattr(update.effective_message, "photo")
        else adapter._handle_inbound_message
    )

    await handler(update, None)
    await clock.advance(window)
    await drain_chat_queue(adapter, -10001)

    [record] = [record for record in caplog.records if "flush failed" in record.getMessage()]
    message = record.getMessage()
    assert message.startswith(log_text)
    assert record.levelno == logging.WARNING
    assert record.exc_info is not None
    assert "album-1" not in message
    assert "-10001" not in message
    trigger.assert_not_awaited()
    await adapter.stop()
