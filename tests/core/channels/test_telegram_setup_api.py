"""Telegram setup runs against PTB, with HTTP replaced at the request boundary."""

from __future__ import annotations

import json
import traceback
from unittest.mock import AsyncMock

import pytest
import telegram.error
import telegram.request

from core.channels import ChannelError
from core.channels._telegram_setup_api import TelegramBotInfo, TelegramContact, TelegramSetupApi

_TOKEN = "7021:AA-example-only"
_BOT = {"id": 7021, "first_name": "My Bot", "username": "mybot", "is_bot": True}
_USER = {"id": 78, "first_name": "User", "username": "me", "is_bot": False}
_WEBHOOK = {"url": "", "has_custom_certificate": False, "pending_update_count": 5}
_MESSAGE = {
    "message_id": 45,
    "date": 123456789,
    "from": _USER,
    "chat": {"id": _USER["id"], "type": "private"},
    "text": "/start vbot_pair",
}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    request = AsyncMock()

    async def perform(
        self: telegram.request.HTTPXRequest,
        url: str,
        request_data: telegram.request.RequestData,
        **options: object,
    ) -> tuple[int, bytes]:
        result = await request(url.rsplit("/", 1)[-1], request_data.parameters)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(telegram.request.HTTPXRequest, "do_request", perform)
    return request


@pytest.mark.asyncio
async def test_setup_finds_the_private_sender_without_confirming_any_update(
    api: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    updates = [
        {"update_id": 8, "message": {**_MESSAGE, "text": "/start"}},
        {
            "update_id": 9,
            "message": {
                **_MESSAGE,
                "chat": {"id": 29, "type": "private"},
                "from": {**_USER, "id": 29},
                "text": "Another chat",
            },
        },
        {"update_id": 10, "edited_message": _MESSAGE},
        {"update_id": 11, "message": {**_MESSAGE, "text": "/start vbot_other"}},
        {"update_id": 12, "message": {**_MESSAGE, "from": {**_USER, "id": 12}}},
        {"update_id": 13, "message": {**_MESSAGE, "from": {**_USER, "is_bot": True}}},
        {"update_id": 14, "message": _MESSAGE},
    ]
    sleep = AsyncMock()
    monkeypatch.setattr("core.utils.retry._sleep", sleep)
    api.side_effect = [_BOT, _WEBHOOK, telegram.error.RetryAfter(12), _BOT, _WEBHOOK, updates]
    contact = await TelegramSetupApi(_TOKEN).wait_for_start("vbot_pair")
    assert contact == TelegramContact("78", "User", "me", "direct", "78")
    assert [call.args[0] for call in api.await_args_list] == [
        "getMe",
        "getWebhookInfo",
        "getUpdates",
    ] * 2
    sleep.assert_awaited_once()
    assert sleep.await_args is not None and sleep.await_args.args[0] >= 12
    assert api.await_args is not None
    assert api.await_args.args[1] == {"limit": 100, "timeout": 5}
    assert api.await_args_list[2].args == api.await_args.args


@pytest.mark.asyncio
async def test_setup_rejects_pending_messages_from_this_chat_before_pairing(api: AsyncMock) -> None:
    updates = [
        {"update_id": 1, "message": {**_MESSAGE, "text": "Message to a different service"}},
        {"update_id": 2, "message": _MESSAGE},
    ]
    api.side_effect = [_BOT, _WEBHOOK, updates]
    with pytest.raises(ChannelError, match="earlier messages"):
        await TelegramSetupApi(_TOKEN).wait_for_start("vbot_pair")
    assert api.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("updates", "reason"),
    [
        ([{"update_id": 1, "message": {"text": "/start vbot_pair"}}], "Unexpected response"),
        ([{"update_id": i, "edited_message": _MESSAGE} for i in range(100)], "Too many waiting"),
    ],
)
async def test_setup_stops_at_invalid_or_full_pages_without_disclosing_messages(
    api: AsyncMock, caplog: pytest.LogCaptureFixture, updates: object, reason: str
) -> None:
    api.side_effect = [_BOT, _WEBHOOK, updates]
    with pytest.raises(ChannelError, match=reason) as failure:
        await TelegramSetupApi(_TOKEN).wait_for_start("vbot_pair")
    assert not failure.value.retryable
    assert "vbot_pair" not in caplog.text
    assert api.await_count == 3


@pytest.mark.asyncio
async def test_setup_resolves_a_group_name_in_one_request(api: AsyncMock) -> None:
    api.return_value = {
        "id": -42,
        "type": "supergroup",
        "title": "Family",
        "accent_color_id": 1,
        "max_reaction_count": 1,
        "accepted_gift_types": {
            "unlimited_gifts": False,
            "limited_gifts": False,
            "unique_gifts": False,
            "premium_subscription": False,
            "gifts_from_channels": False,
        },
    }
    contact = await TelegramSetupApi(_TOKEN).get_chat("-42")
    assert contact == TelegramContact("-42", "Family", "", "group", "")
    api.assert_awaited_once_with("getChat", {"chat_id": "-42"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "updates", "reason"),
    [
        ("https://example.org/hook", [], "webhook"),
        ("", ["callback_query"], "message updates"),
    ],
)
async def test_setup_leaves_existing_webhooks_and_update_filters_untouched(
    api: AsyncMock, url: str, updates: list[str], reason: str
) -> None:
    webhook = {**_WEBHOOK, "url": url, "allowed_updates": updates}
    api.side_effect = [_BOT, webhook, _BOT, webhook]
    client = TelegramSetupApi(_TOKEN)
    assert await client.inspect_bot() == TelegramBotInfo(
        "7021", "mybot", "My Bot", False, bool(url)
    )
    with pytest.raises(ChannelError, match=reason):
        await client.wait_for_start("vbot_pair")
    assert [call.args[0] for call in api.await_args_list] == ["getMe", "getWebhookInfo"] * 2


@pytest.mark.asyncio
async def test_setup_enables_only_bot_management_and_fetches_the_selected_token(
    api: AsyncMock,
) -> None:
    api.side_effect = [True, "7003:AA-example-only"]
    client = TelegramSetupApi(_TOKEN)
    await client.enable_management()
    assert await client.managed_token("7003") == "7003:AA-example-only"
    assert api.await_args_list[0].args == ("setMySettings", {"can_manage_bots": True})
    assert api.await_args_list[1].args == ("getManagedBotToken", {"user_id": 7003})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [telegram.error.InvalidToken, telegram.error.NetworkError, ValueError]
)
async def test_setup_never_quotes_tokens_in_a_failure(
    api: AsyncMock, error: type[Exception]
) -> None:
    api.side_effect = error(_TOKEN)
    client = TelegramSetupApi(_TOKEN)
    assert _TOKEN not in repr(client)
    with pytest.raises(ChannelError) as failure:
        await client.inspect_bot()
    assert _TOKEN not in "".join(traceback.format_exception(failure.value))


@pytest.mark.asyncio
async def test_setup_preserves_local_errors_after_decoding(
    api: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.side_effect = [_BOT, _WEBHOOK]

    def broken_conversion(*args: object, **kwargs: object) -> None:
        raise AttributeError

    monkeypatch.setattr(TelegramBotInfo, "from_user", broken_conversion)
    with pytest.raises(AttributeError):
        await TelegramSetupApi(_TOKEN).inspect_bot()
