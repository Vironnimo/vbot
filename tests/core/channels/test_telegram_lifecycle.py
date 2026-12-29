"""Telegram adapter lifecycle: token, start/stop, update routing and the polling watermark."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import telegram
import telegram.error
import telegram.ext as telegram_ext
import telegram.request

import core.channels._telegram_api as telegram_api
import core.channels._telegram_inbox as telegram_inbox
import core.channels.telegram as telegram_module
from core.attachments import AttachmentStore
from core.channels import ChannelConfigError, ChannelError
from core.channels._telegram_inbox import TelegramInbox, TelegramInboxClaim, TelegramInput
from core.channels._telegram_setup import TelegramSetup
from core.channels._telegram_setup_api import TelegramBotInfo, TelegramContact
from core.channels.telegram import TelegramChannelAdapter
from core.chat.content_blocks import TextBlock
from core.utils.timestamps import format_canonical_timestamp
from core.utils.tls import shared_ssl_context

from .channels_test_support import checkpoint_telegram_update
from .engine_test_support import (
    QUEUE_DRAIN_TIMEOUT_SECONDS,
    channel_state,
    make_completed_run,
    settle_replies,
)
from .telegram_test_support import (
    drain_chat_queue,
    make_adapter,
    make_workflow_dispatcher,
    sent_texts,
)

pytestmark = pytest.mark.usefixtures("channel_data_directory")

_BOT = 7001
_OTHER_BOT = 7002
_IDENTITY = SimpleNamespace(id=_BOT, username="MyBot", full_name="Helpful Bot")


class _FakeApplication:
    """python-telegram-bot's Application as the adapter drives it, with PTB's state rules."""

    def __init__(self, bot: SimpleNamespace, *identities: object) -> None:
        self.bot = bot
        self.events: list[str] = []
        self.polling = asyncio.Event()
        self.requests: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.responses: asyncio.Queue[list[telegram.Update]] = asyncio.Queue()
        self._identities = list(identities)

        async def delete_webhook(*, drop_pending_updates: bool) -> None:
            assert not drop_pending_updates
            self.events.append("delete_webhook")

        async def post(
            endpoint: str, options: dict[str, Any], *, read_timeout: int
        ) -> list[dict[str, Any]]:
            assert endpoint == "getUpdates"
            assert read_timeout > options["timeout"]
            self.requests.put_nowait(options)
            self.polling.set()
            return [update.to_dict() for update in await self.responses.get()]

        bot._post = post
        bot.delete_webhook = delete_webhook

        async def shutdown_bot() -> None:
            self.events.append("bot.shutdown")

        bot.shutdown = shutdown_bot

    async def initialize(self) -> None:
        # PTB's initialize fetches the bot's identity and caches it as ``bot.bot``.
        self.events.append("initialize")
        identity = self._identities.pop(0) if len(self._identities) > 1 else self._identities[0]
        if isinstance(identity, Exception):
            raise identity
        self.bot.bot = identity

    async def shutdown(self) -> None:
        self.events.append("shutdown")

    async def next_poll(self) -> dict[str, Any]:
        return await asyncio.wait_for(self.requests.get(), QUEUE_DRAIN_TIMEOUT_SECONDS)


class _RecordingBuilder:
    """The real ApplicationBuilder chain; only ``build()`` returns the fake application."""

    def __init__(self, application: _FakeApplication) -> None:
        self._real = telegram_ext.Application.builder()
        self._application = application
        self.received_token: str | None = None
        self.received_rate_limiter: Any = None
        self.received_request: Any = None
        self.received_get_updates_request: Any = None

    def token(self, token: str) -> _RecordingBuilder:
        self._real.token(token)
        self.received_token = token
        return self

    def rate_limiter(self, rate_limiter: Any) -> _RecordingBuilder:
        self._real.rate_limiter(rate_limiter)
        self.received_rate_limiter = rate_limiter
        return self

    def request(self, request: Any) -> _RecordingBuilder:
        self._real.request(request)
        self.received_request = request
        return self

    def get_updates_request(self, request: Any) -> _RecordingBuilder:
        self._real.get_updates_request(request)
        self.received_get_updates_request = request
        return self

    def build(self) -> _FakeApplication:
        return self._application


def _install_ptb(
    monkeypatch: pytest.MonkeyPatch, application: _FakeApplication
) -> tuple[_RecordingBuilder, list[dict[str, Any]]]:
    """Serve ``telegram.ext`` with the real handlers, filters and rate limiter.

    Only building the Application (and its HTTP clients) is replaced; the adapter
    still loads the SDK through its own import.
    """
    builder = _RecordingBuilder(application)
    rate_limiter_options: list[dict[str, Any]] = []

    class RecordingRateLimiter(telegram_ext.AIORateLimiter):  # type: ignore[misc]
        def __init__(self, **options: Any) -> None:
            rate_limiter_options.append(options)
            super().__init__(**options)

    ext = SimpleNamespace(
        filters=telegram_ext.filters,
        MessageHandler=telegram_ext.MessageHandler,
        CallbackQueryHandler=telegram_ext.CallbackQueryHandler,
        AIORateLimiter=RecordingRateLimiter,
        Application=SimpleNamespace(builder=lambda: builder),
    )
    real_import = telegram_api.import_module
    monkeypatch.setattr(
        telegram_api,
        "import_module",
        lambda name: ext if name == "telegram.ext" else real_import(name),
    )
    return builder, rate_limiter_options


async def _start(
    adapter: TelegramChannelAdapter, application: _FakeApplication
) -> asyncio.Task[None]:
    polling = asyncio.create_task(adapter.start())
    started = asyncio.create_task(application.polling.wait())
    done, _ = await asyncio.wait(
        (started, polling), timeout=QUEUE_DRAIN_TIMEOUT_SECONDS, return_when=asyncio.FIRST_COMPLETED
    )
    if not started.done():
        started.cancel()
        await asyncio.gather(started, return_exceptions=True)
    if polling in done:
        await polling
    assert started in done
    return polling


def _message(chat_id: int = 12345, **content: Any) -> telegram.Message:
    return telegram.Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=telegram.Chat(id=chat_id, type="private" if chat_id > 0 else "group"),
        from_user=telegram.User(id=50, first_name="Alice", is_bot=False),
        **content,
    )


def _text_update(update_id: int, text: str, *, chat_id: int = 12345) -> telegram.Update:
    return telegram.Update(update_id=update_id, message=_message(chat_id, text=text))


def _running_tasks(excluded: set[asyncio.Task[Any]]) -> list[str]:
    """Name the adapter and engine tasks still running, ignoring *excluded*."""
    return [
        task.get_name()
        for task in asyncio.all_tasks() - excluded
        if not task.done()
        and task.get_name().startswith(("telegram:tg-assistant:", "channel:tg-assistant:"))
    ]


def test_constructor_refuses_a_missing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ChannelConfigError, match="TELEGRAM_BOT_TOKEN_TG_ASSISTANT"):
        make_adapter(
            tmp_path,
            monkeypatch,
            credential_resolver=lambda _key: "  ",
            set_process_token=False,
        )


@pytest.mark.asyncio
async def test_start_polls_as_the_resolved_bot_and_stop_drains_before_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    earlier_tasks = asyncio.all_tasks()
    storage = channel_state(tmp_path)
    await checkpoint_telegram_update(
        storage.telegram_inbox("tg-assistant", _BOT, "original-owner"), 7
    )
    trigger = AsyncMock(side_effect=lambda *_args, **_kwargs: make_completed_run(output_text="ok"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        command_dispatcher=make_workflow_dispatcher(),
        credential_resolver=lambda _key: " runtime-token ",
        set_process_token=False,
        update_offset_store=storage,
        running=False,
    )
    # The network is not ready at the first attempt to connect, as after a resume.
    application = _FakeApplication(bot, telegram.error.NetworkError("down"), _IDENTITY)
    builder, rate_limiter_options = _install_ptb(monkeypatch, application)
    connect_waits: list[float] = []

    async def record_wait(delay: float) -> None:
        connect_waits.append(delay)

    monkeypatch.setattr(telegram_module, "_sleep", record_wait)
    verifying: list[Any] = []
    real_client = httpx.AsyncClient

    def recording_client(**options: Any) -> httpx.AsyncClient:
        verifying.append(options.get("verify"))
        return real_client(**options)

    monkeypatch.setattr(httpx, "AsyncClient", recording_client)

    polling = await _start(adapter, application)
    options = await application.next_poll()
    assert options["offset"] == 8
    assert set(options["allowed_updates"]) == {"message", "callback_query", "managed_bot"}
    application.responses.put_nowait(
        [_text_update(7, "already answered"), _text_update(8, "hello")]
    )
    assert (await application.next_poll())["offset"] == 9
    assert storage.load_update_offset("tg-assistant", _BOT) == 8
    await drain_chat_queue(adapter, 12345)
    assert [awaited.args[1] for awaited in trigger.await_args_list] == ["hello"]
    bot.send_message.assert_awaited_once_with(chat_id=12345, text="ok")

    second_start = asyncio.create_task(adapter.start())
    application.responses.put_nowait([_text_update(9, "last question"), _text_update(10, "/ping")])
    assert (await application.next_poll())["offset"] == 11
    await adapter.stop()
    await asyncio.wait_for(
        asyncio.gather(polling, second_start), timeout=QUEUE_DRAIN_TIMEOUT_SECONDS
    )

    assert builder.received_token == "runtime-token"
    assert isinstance(builder.received_rate_limiter, telegram_ext.AIORateLimiter)
    # The engine must see the first flood refusal to release its durable send claim.
    assert rate_limiter_options == [{"max_retries": 0}]
    # The bot's and the getUpdates requests verify with the shared TLS context; a
    # default client would parse the CA bundle again for each.
    assert isinstance(builder.received_request, telegram.request.HTTPXRequest)
    assert isinstance(builder.received_get_updates_request, telegram.request.HTTPXRequest)
    assert len(verifying) == 2
    assert all(verify is shared_ssl_context() for verify in verifying)
    assert connect_waits == [1.0]
    assert application.events == [
        "initialize",
        "initialize",
        "delete_webhook",
        "shutdown",
        "bot.shutdown",
    ]
    assert "pong" in sent_texts(bot)
    assert _running_tasks(earlier_tasks) == []
    assert storage.load_update_offset("tg-assistant", _BOT) == 10
    with pytest.raises(ChannelError, match="not running"):
        await adapter.send("late", "12345")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "failed_at", "answer_sent_at", "levels"),
    [
        # A network blip: PTB's next poll is answered well within a minute.
        ("error-callback", [0.0, 1.0], 2.5, [logging.DEBUG, logging.DEBUG]),
        # An outage warns once it has lasted a minute, logs its further failures at
        # DEBUG, and its end once.
        (
            "error-callback",
            [0.0, 30.0, 60.0, 90.0],
            95.0,
            [logging.DEBUG, logging.DEBUG, logging.WARNING, logging.DEBUG, logging.INFO],
        ),
        # PTB retries a timed-out poll without the callback; the request sees it.
        (
            "timeout",
            [0.0, 30.0, 60.0, 90.0],
            95.0,
            [logging.DEBUG, logging.DEBUG, logging.WARNING, logging.DEBUG, logging.INFO],
        ),
        # Flood-control failures also bypass PTB's error callback.
        ("rate-limit", [0.0, 1.0], 2.5, [logging.DEBUG, logging.DEBUG]),
        (
            "rate-limit",
            [0.0, 30.0, 60.0, 90.0],
            95.0,
            [logging.DEBUG, logging.DEBUG, logging.WARNING, logging.DEBUG, logging.INFO],
        ),
    ],
    ids=["blip", "outage", "outage-seen-as-timeouts", "rate-limit-blip", "rate-limit-outage"],
)
async def test_polling_warns_only_about_an_outage_and_logs_its_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    failed_at: list[float],
    answer_sent_at: float,
    levels: list[int],
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(tmp_path, monkeypatch, running=False)
    application = _FakeApplication(bot, _IDENTITY)
    builder, _ = _install_ptb(monkeypatch, application)
    now = 0.0
    monkeypatch.setattr(
        telegram_module,
        "_PollingHealth",
        functools.partial(telegram_api._PollingHealth, clock=lambda: now),
    )
    telegram_reachable = True

    async def answer(*_args: Any, **_kwargs: Any) -> tuple[int, bytes]:
        nonlocal now
        if not telegram_reachable:
            if failure == "rate-limit":
                return 429, b'{"ok": false, "parameters": {"retry_after": 30}}'
            raise telegram.error.TimedOut() from httpx.ReadTimeout("")
        # Telegram holds a long poll open until updates arrive or it times out.
        now += 10.0
        return 200, b'{"ok": true, "result": []}'

    # Only the HTTP exchange is replaced; the adapter's getUpdates request is PTB's.
    monkeypatch.setattr(telegram.request.HTTPXRequest, "do_request", answer)
    caplog.set_level(logging.DEBUG, logger="vbot.channels.telegram")

    polling = await _start(adapter, application)
    request = builder.received_get_updates_request
    assert adapter._polling_health is not None
    report_failure = adapter._polling_health.failed
    assert isinstance(request, telegram.request.HTTPXRequest)
    assert report_failure is not None

    async def poll() -> None:
        with contextlib.suppress(telegram.error.TimedOut, telegram.error.RetryAfter):
            await request.post("https://api.telegram.org/bot/getUpdates")

    def connection_reset() -> telegram.error.NetworkError:
        # PTB's error for a reset connection: the OS error sits at the end of its chain.
        error = telegram.error.NetworkError("httpx.ReadError: ")
        error.__cause__ = httpx.ReadError("")
        error.__cause__.__context__ = ConnectionResetError(64, "network name deleted")
        return error

    await poll()
    for moment in failed_at:
        now = moment
        if failure in {"timeout", "rate-limit"}:
            telegram_reachable = False
            await poll()
        else:
            report_failure(connection_reset())
    telegram_reachable = True
    now = answer_sent_at
    await poll()
    await poll()
    await adapter.stop()
    report_failure(connection_reset())
    await asyncio.wait_for(polling, timeout=QUEUE_DRAIN_TIMEOUT_SECONDS)

    # Healthy polls are silent and nothing carries a traceback. The warning names
    # the failure down to its cause; the recovery counts the outage up to the poll
    # that was answered, not the time Telegram held it open.
    records = [record for record in caplog.records if record.name == "vbot.channels.telegram"]
    assert [record.levelno for record in records] == levels
    assert all(record.exc_info is None for record in records)
    for record in records:
        if record.levelno == logging.WARNING:
            cause = {
                "timeout": "ReadTimeout",
                "rate-limit": "RetryAfter",
                "error-callback": "ConnectionResetError",
            }[failure]
            assert f"cause={cause}" in record.getMessage()
        if record.levelno == logging.INFO:
            assert f"failures={len(failed_at)}" in record.getMessage()
            assert "down_for=95.0s" in record.getMessage()


@pytest.mark.asyncio
async def test_a_token_rejected_while_polling_fails_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # PTB ends its polling for good on a rejected token without calling the error
    # callback; an adapter that kept waiting would look connected but receive nothing.
    adapter, _sessions, _trigger, bot = make_adapter(tmp_path, monkeypatch, running=False)
    application = _FakeApplication(bot, _IDENTITY)
    builder, _ = _install_ptb(monkeypatch, application)

    async def reject(*_args: Any, **_kwargs: Any) -> tuple[int, bytes]:
        return 401, b'{"ok": false, "error_code": 401, "description": "Unauthorized"}'

    monkeypatch.setattr(telegram.request.HTTPXRequest, "do_request", reject)
    polling = await _start(adapter, application)
    request = builder.received_get_updates_request
    with contextlib.suppress(telegram.error.InvalidToken):
        await request.post("https://api.telegram.org/bot/getUpdates")

    with pytest.raises(ChannelConfigError, match="rejected the bot token"):
        await asyncio.wait_for(polling, timeout=QUEUE_DRAIN_TIMEOUT_SECONDS)
    caplog.set_level(logging.WARNING, logger="vbot.channels.telegram")
    await adapter.stop()

    assert application.events[-2:] == ["shutdown", "bot.shutdown"]
    assert [record for record in caplog.records if record.name == "vbot.channels.telegram"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identity", "connect_waits"),
    [
        # A network that stays down fails the start after about 30 s of retries.
        # Before polling starts, PTB's stop calls raise RuntimeError; stop ignores them.
        (
            telegram.error.NetworkError("down"),
            [1.0, 2.0, 4.0, 8.0, 15.0],
        ),
        (SimpleNamespace(id=None), []),
    ],
    ids=["telegram-unreachable", "no-bot-identity"],
)
async def test_stop_after_a_failed_start_still_shuts_the_application_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity: object,
    connect_waits: list[float],
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(tmp_path, monkeypatch, running=False)
    application = _FakeApplication(bot, identity)
    _install_ptb(monkeypatch, application)
    waits: list[float] = []

    async def record_wait(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(telegram_module, "_sleep", record_wait)

    with pytest.raises(ChannelError):
        await adapter.start()
    events_before_stop = len(application.events)
    await adapter.stop()

    assert waits == connect_waits
    # The bot's HTTP clients close even when initializing never completed.
    assert application.events[events_before_stop:] == ["shutdown", "bot.shutdown"]
    with pytest.raises(ChannelError, match="not running"):
        await adapter.send("late", "12345")


@pytest.mark.asyncio
async def test_a_rejected_token_never_reaches_the_start_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PTB's own error for a token rejected at start quotes the token, and the
    # supervisor logs a start failure with its traceback.
    token = "7001:AAE-secret-token-value"
    rejected = telegram.error.InvalidToken(f"The token `{token}` was rejected by the server.")
    adapter, _sessions, _trigger, bot = make_adapter(tmp_path, monkeypatch, running=False)
    _install_ptb(monkeypatch, _FakeApplication(bot, rejected))

    with pytest.raises(ChannelError) as raised:
        await adapter.start()
    await adapter.stop()

    logged = "".join(traceback.format_exception(raised.value))
    assert "InvalidToken" in logged
    assert "secret-token-value" not in logged


@pytest.mark.asyncio
async def test_setup_updates_are_reserved_before_chat_access_or_agent_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = Mock(spec=TelegramSetup)
    setup.receive_start.return_value = False
    adapter, _, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[50],
        running=False,
        setup=setup,
    )
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)
    task = await _start(adapter, application)
    try:
        await application.next_poll()
        assert adapter.bot_info == TelegramBotInfo(str(_BOT), "MyBot", "Helpful Bot", False, False)
        adapter.set_management_enabled(True)
        assert adapter.bot_info == TelegramBotInfo(str(_BOT), "MyBot", "Helpful Bot", True, False)
        actor = telegram.User(50, "Alice", False)
        child = telegram.User(_OTHER_BOT, "Another Bot", True, username="AnotherBot")
        application.responses.put_nowait(
            [
                _text_update(1, "/start vbot_invite", chat_id=50),
                _text_update(2, "/start@MYBOT vbot_group", chat_id=-200),
                _text_update(3, "/start@AnotherBot vbot_group", chat_id=-200),
                _text_update(4, "/start vbot_mismatched_sender", chat_id=55),
                _text_update(5, "/start vbot_expired extras", chat_id=50),
                telegram.Update(6, managed_bot=telegram.ManagedBotUpdated(actor, child)),
                telegram.Update(
                    7, message=_message(50, managed_bot_created=telegram.ManagedBotCreated(child))
                ),
                telegram.Update(
                    8,
                    message=_message(
                        50,
                        text="/start vbot_forwarded",
                        forward_origin=telegram.MessageOriginHiddenUser(datetime.now(UTC), "Pat"),
                    ),
                ),
            ]
        )
        assert (await application.next_poll())["offset"] == 9
        assert [call.args[2:] for call in setup.receive_start.call_args_list] == [
            ("vbot_invite", TelegramContact("50", "Alice", "", "direct", "50")),
            ("vbot_group", TelegramContact("-200", "-200", "", "group", "50")),
        ]
        setup.receive_managed.assert_called_once()
        assert setup.receive_managed.call_args.args[2:] == ("50", str(_OTHER_BOT), "AnotherBot")
        assert adapter.denied_chats() == []
        trigger.assert_not_awaited()
        bot.send_message.assert_not_awaited()
    finally:
        await adapter.stop()
        await task


@pytest.mark.asyncio
async def test_only_a_confirmed_allowed_private_setup_greets_without_the_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = Mock(spec=TelegramSetup)
    setup.greeting_pending.return_value = True
    setup.receive_start.side_effect = lambda _id, _token, payload, _contact: payload == "vbot_pair"
    trigger = AsyncMock(side_effect=lambda *_args, **_kwargs: make_completed_run(output_text="Hi"))
    adapter, _, _, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[50, -100],
        running=False,
        setup=setup,
        trigger_run=trigger,
    )
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)
    polling = await _start(adapter, application)
    try:
        await application.next_poll()
        application.responses.put_nowait(
            [
                _text_update(1, "/start", chat_id=50),
                _text_update(2, "/start@MyBot vbot_pair", chat_id=-100),
                _text_update(3, "/start vbot_pair", chat_id=50),
                telegram.Update(
                    4,
                    message=telegram.Message(
                        message_id=4,
                        date=datetime.now(UTC),
                        chat=telegram.Chat(60, "private"),
                        from_user=telegram.User(60, "Bob", False),
                        text="/start vbot_pair",
                    ),
                ),
            ]
        )
        assert (await application.next_poll())["offset"] == 5
        await drain_chat_queue(adapter, 50)
        trigger.assert_awaited_once()
        assert trigger.await_args is not None
        assert trigger.await_args.kwargs["internal"] is True
        assert "vbot_pair" not in trigger.await_args.args[1]
        bot.send_message.assert_awaited_once_with(chat_id=50, text="Hi")
    finally:
        await adapter.stop()
        await polling


@pytest.mark.asyncio
async def test_each_update_kind_reaches_only_its_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(tmp_path, monkeypatch, running=False)
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)
    polling = await _start(adapter, application)

    text = _message(text="hi")
    photo = _message(photo=[telegram.PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)])
    sticker = _message(
        sticker=telegram.Sticker(
            file_id="s",
            file_unique_id="su",
            width=512,
            height=512,
            is_animated=False,
            is_video=False,
            type="regular",
        )
    )
    poll = telegram.Poll.de_json(
        {
            "id": "p1",
            "question": "Lunch?",
            "options": [{"text": "Yes", "voter_count": 0, "persistent_id": "yes"}],
            "total_voter_count": 0,
            "is_closed": False,
            "is_anonymous": True,
            "type": "regular",
            "allows_multiple_answers": False,
            "allows_revoting": False,
            "members_only": False,
        },
        None,
    )
    tap = telegram.CallbackQuery(
        id="cb1",
        from_user=telegram.User(id=50, first_name="A", is_bot=False),
        chat_instance="ci",
        data="chk:milk",
        message=text,
    )
    routes: list[tuple[str, dict[str, Any], str | None]] = [
        ("text", {"message": text}, "_handle_inbound_message"),
        # Edits must not start new Runs, and channel posts are not chat messages.
        ("edited text", {"edited_message": text}, None),
        ("channel post", {"channel_post": text}, None),
        ("photo", {"message": photo}, "_handle_inbound_media"),
        ("edited photo", {"edited_message": photo}, None),
        (
            "voice",
            {
                "message": _message(
                    voice=telegram.Voice(file_id="v", file_unique_id="vu", duration=2)
                )
            },
            "_handle_inbound_media",
        ),
        (
            "animation",
            {
                "message": _message(
                    animation=telegram.Animation(
                        file_id="a", file_unique_id="au", width=64, height=64, duration=1
                    )
                )
            },
            "_handle_inbound_media",
        ),
        (
            "location",
            {"message": _message(location=telegram.Location(longitude=13.4, latitude=52.5))},
            "_handle_inbound_structured_message",
        ),
        (
            "contact",
            {
                "message": _message(
                    contact=telegram.Contact(phone_number="+491234", first_name="Max")
                )
            },
            "_handle_inbound_structured_message",
        ),
        ("poll", {"message": _message(poll=poll)}, "_handle_inbound_structured_message"),
        ("sticker", {"message": sticker}, "_handle_unsupported_message_type"),
        (
            "dice",
            {"message": _message(dice=telegram.Dice(value=3, emoji="🎲"))},
            "_handle_unsupported_message_type",
        ),
        ("edited sticker", {"edited_message": sticker}, None),
        (
            "migration",
            {"message": _message(-500, migrate_to_chat_id=-100500)},
            "_handle_chat_migration",
        ),
        # Service noise such as a member joining gets no reply-producing handler.
        (
            "member joined",
            {
                "message": _message(
                    new_chat_members=[telegram.User(id=51, first_name="B", is_bot=False)]
                )
            },
            None,
        ),
        ("button tap", {"callback_query": tap}, "_handle_callback_query"),
    ]
    try:
        for update_id, (kind, content, expected) in enumerate(routes, start=1):
            update = telegram.Update(update_id=update_id, **content)
            accepting = [
                handler.callback.__name__
                for handler in adapter._handlers
                if handler.check_update(update)
            ]
            assert accepting == ([expected] if expected else []), kind
    finally:
        await adapter.stop()
        await polling


@pytest.mark.asyncio
async def test_polling_replays_unadmitted_album_parts_only_for_the_same_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 9, 1, tzinfo=UTC)
    monkeypatch.setattr(
        telegram_inbox, "utc_now_timestamp", lambda: format_canonical_timestamp(now)
    )
    store = channel_state(tmp_path)
    inbox = store.telegram_inbox("tg-assistant", _BOT, "original-owner")
    other = store.telegram_inbox("tg-assistant", _OTHER_BOT, "original-owner")
    updates = [
        telegram.Update(
            update_id=number,
            message=_message(
                caption=str(number),
                media_group_id="album",
                photo=[
                    telegram.PhotoSize(
                        file_id=f"file{number}", file_unique_id=f"id{number}", width=1, height=1
                    )
                ],
            ),
        )
        for number in (40, 41)
    ]
    # These payloads survived a hard stop after the confirming poll, before
    # the album timer could hand them to the Channel FIFO.
    inbox.receive([TelegramInput(u.update_id, u.to_json()) for u in updates])
    inbox.checkpoint((40, 41))
    other.receive([TelegramInput(1, _text_update(1, "another account").to_json())])
    # A brief switch away and back keeps this bot's album. A bot that already
    # spent 48 hours away cannot reclaim its payload on a later activation.
    expired = store.telegram_inbox("tg-assistant", 7003, "original-owner")
    expired.receive([TelegramInput(2, "stale payload")])
    inbox.activate()
    now += timedelta(hours=47)
    other.activate()
    now += timedelta(hours=1)
    replaced = store.telegram_inbox("tg-assistant", _BOT, "retired-owner")
    replaced.receive(
        [
            TelegramInput(42, _text_update(42, "private old turn").to_json(), "12345"),
            TelegramInput(43, _text_update(43, "revoked chat").to_json(), "9988"),
            TelegramInput(44, None),
        ]
    )
    # A crash can leave both recoverable payloads and a content-free receipt
    # across a saved reassignment, with no opportunity to drain the old adapter.
    replaced.checkpoint((42, 43))
    trigger = AsyncMock(return_value=make_completed_run(output_text="ok"))
    adapter, _, _, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        attachment_store=AttachmentStore(tmp_path),
        running=False,
    )

    # Isolate transport downloads; the real buffer, engine and database retain ownership.
    async def media(item: Any) -> list[TextBlock]:
        return [TextBlock(type="text", text=item.caption)]

    monkeypatch.setattr(adapter._transport, "build_media_blocks", media)
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)
    task = await _start(adapter, application)
    try:
        assert (await application.next_poll())["offset"] == 44
        application.responses.put_nowait([_text_update(44, "old receipt redelivery")])
        assert (await application.next_poll())["offset"] == 45
        await drain_chat_queue(adapter, 12345)
        await settle_replies(adapter._engine)
        assert all(send.kwargs["chat_id"] == 12345 for send in bot.send_message.await_args_list)
        # One interruption notice, then the reply to the current owner's album.
        assert len(bot.send_message.await_args_list) == 2
        assert "private old turn" not in str(bot.send_message.await_args_list)
        trigger.assert_awaited_once()
        assert trigger.await_args is not None
        assert [block.text for block in trigger.await_args.args[1]] == ["40", "41"]
        assert inbox.pending() == []
        assert [row[0] for row in other.pending()] == [1]
    finally:
        await adapter.stop()
        await task
    now += timedelta(hours=1)
    expired.activate()
    assert expired.pending() == []
    # The 48 hours started when the adapter above verified its bot. A later
    # replacement must not extend the previous bot's original deadline.
    now += timedelta(hours=46, minutes=59)
    assert store.prune_replaced_telegram_inputs() == 0
    now += timedelta(minutes=1)
    assert store.prune_replaced_telegram_inputs() == 1
    assert other.pending() == []


@pytest.mark.asyncio
async def test_a_failed_inbox_commit_cannot_confirm_the_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = channel_state(tmp_path)
    adapter, _, trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], running=False
    )
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)

    def fail(*args: Any) -> None:
        raise OSError("cannot persist")

    monkeypatch.setattr(TelegramInbox, "receive", fail)
    task = await _start(adapter, application)
    await application.next_poll()
    application.responses.put_nowait([_text_update(37, "keep upstream")])
    with pytest.raises(OSError):
        await task
    await adapter.stop()
    assert application.requests.empty()
    assert store.load_update_offset("tg-assistant", _BOT) == 0
    trigger.assert_not_awaited()


@pytest.mark.asyncio
async def test_sensitive_updates_stay_unconfirmed_until_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Neither a group key nor a forwarded Secret may enter the journal.

    adapter, _, trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[-12345],
        running=False,
        command_dispatcher=make_workflow_dispatcher(),
    )
    bot.delete_message = AsyncMock(side_effect=[telegram.error.RetryAfter(3), True, True])
    original = adapter._dispatch_update
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(update: telegram.Update, claim: TelegramInboxClaim) -> None:
        entered.set()
        await release.wait()
        await original(update, claim)

    monkeypatch.setattr(adapter, "_dispatch_update", held)
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)
    task = await _start(adapter, application)
    try:
        await application.next_poll()
        key = "ghp_" + ("AbCdEf0123456789" * 3)[:36]
        application.responses.put_nowait(
            [
                _text_update(38, key, chat_id=-12345),
                _text_update(39, "/start@MyBot vbot_private", chat_id=-12345),
                telegram.Update(
                    40,
                    message=_message(
                        -12345,
                        text="/secret@OtherBot TOKEN synthetic-value",
                        forward_origin=telegram.MessageOriginHiddenUser(datetime.now(UTC), "Pat"),
                    ),
                ),
            ]
        )
        await asyncio.wait_for(entered.wait(), QUEUE_DRAIN_TIMEOUT_SECONDS)
        store = channel_state(tmp_path)
        with store.database.read() as connection:
            rows = connection.execute(
                "SELECT payload, handled FROM channel_telegram_inbox"
            ).fetchall()
        assert [tuple(row) for row in rows] == [(None, 0)] * 3
        assert store.load_update_offset("tg-assistant", _BOT) == 0
        assert application.requests.empty()
        release.set()
        assert (await application.next_poll())["offset"] == 41
        trigger.assert_not_awaited()
        first, retry, _forward = bot.delete_message.await_args_list
        assert first == retry
    finally:
        release.set()
        await adapter.stop()
        await task


@pytest.mark.asyncio
async def test_returning_bot_skips_work_already_admitted_before_a_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = channel_state(tmp_path)
    inbox = store.telegram_inbox("tg-assistant", _BOT, "original-owner")
    answered = [_text_update(31, "before checkpoint"), _text_update(32, "after checkpoint")]
    inbox.receive([TelegramInput(u.update_id, u.to_json()) for u in answered])
    assert await TelegramInboxClaim(inbox, (31,)).settle()
    inbox.checkpoint((31, 32))
    assert await TelegramInboxClaim(inbox, (32,)).settle()

    # The replacement's first checkpoint overwrites the Channel offset before
    # Telegram saw the old bot's next getUpdates. It will offer both IDs again.
    other = store.telegram_inbox("tg-assistant", _OTHER_BOT, "original-owner")
    other.activate()
    other.receive([TelegramInput(1, None)])
    assert await TelegramInboxClaim(other, (1,)).settle()
    other.checkpoint((1,))

    trigger = AsyncMock(side_effect=lambda *_args, **_kwargs: make_completed_run(output_text="ok"))
    adapter, _, _, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], trigger_run=trigger, running=False
    )
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)
    task = await _start(adapter, application)
    try:
        assert (await application.next_poll())["offset"] == 0
        application.responses.put_nowait([*answered, _text_update(33, "new")])
        assert (await application.next_poll())["offset"] == 34
        await drain_chat_queue(adapter, 12345)
        assert [call.args[1] for call in trigger.await_args_list] == ["new"]
        assert inbox.pending() == []
    finally:
        await adapter.stop()
        await task


@pytest.mark.asyncio
async def test_reassigned_update_ids_survive_an_unclean_prior_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = channel_state(tmp_path)
    inbox = store.telegram_inbox("tg-assistant", _BOT, "original-owner")
    inbox.receive([TelegramInput(31, None), TelegramInput(32, "already admitted")])
    assert await TelegramInboxClaim(inbox, (32,)).settle()
    # A crash prevented checkpointing. Telegram may assign either number again
    # after a week offline. Neither the old receipt nor the old payload can win.
    store.database.write(
        lambda c: c.execute(
            "UPDATE channel_telegram_inbox SET received_at = '2000-01-01T00:00:00.000000Z'"
        )
    )
    trigger = AsyncMock(side_effect=lambda *_args, **_kwargs: make_completed_run(output_text="ok"))
    adapter, _, _, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], trigger_run=trigger, running=False
    )
    application = _FakeApplication(bot, _IDENTITY)
    _install_ptb(monkeypatch, application)
    task = await _start(adapter, application)
    try:
        assert (await application.next_poll())["offset"] == 0
        assert inbox.pending() == []
        application.responses.put_nowait([_text_update(31, "new one"), _text_update(32, "new two")])
        assert (await application.next_poll())["offset"] == 33
        await drain_chat_queue(adapter, 12345)
        assert [call.args[1] for call in trigger.await_args_list] == ["new one", "new two"]
        assert inbox.pending() == []
    finally:
        await adapter.stop()
        await task
