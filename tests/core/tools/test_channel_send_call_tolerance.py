"""channel_send: which Channel and chat a call names, other messaging dialects, and
refusals that name the next call."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

import pytest

from core.chat import ReplySurface
from core.sessions import SessionAddress
from tests.core.tools.channel_send_test_support import (
    channel_send,
    delivered,
    make_channel_config,
    model_text,
    options,
    refused,
)

CALLING_SESSION = SessionAddress(project_id=None, agent_id="agent-1", session_id="session-1")


def _channels(name: str) -> tuple[Mock, ...]:
    return {
        "one": (make_channel_config(allowed_chat_ids=[111]),),
        "two-slack": (
            make_channel_config(allowed_chat_ids=[111]),
            make_channel_config(channel_id="sl-family", allowed_chat_ids=[222]),
        ),
        "slack-discord": (
            make_channel_config(allowed_chat_ids=[111]),
            make_channel_config(channel_id="dc-team", platform="discord", allowed_chat_ids=[9]),
        ),
        "slack-extension": (
            make_channel_config(allowed_chat_ids=[111]),
            make_channel_config(channel_id="custom", platform="extension-chat"),
        ),
        "discord": (make_channel_config(channel_id="dc-team", platform="discord"),),
        "slack-email": (
            make_channel_config(allowed_chat_ids=[111]),
            make_channel_config(channel_id="mail-main", platform="email"),
        ),
        "foreign-mail": (
            make_channel_config(allowed_chat_ids=[111]),
            make_channel_config(channel_id="slack", platform="email", agent_id="agent-2"),
            make_channel_config(
                channel_id="111", platform="email", agent_id="agent-2", enabled=False
            ),
        ),
        "mailto-channel": (make_channel_config(channel_id="mailto"),),
        "slack-named-email": (make_channel_config(channel_id="email"),),
        "slack-named-telegram": (make_channel_config(channel_id="telegram"),),
        "other-agent": (make_channel_config(agent_id="agent-2"),),
        "none": (),
    }[name]


def _tool(tmp_path: Path, channels: str, **options: Any) -> Any:
    configs = _channels(channels)
    tool = channel_send(tmp_path, *configs, **options)
    tool.service.list_channels.return_value = list(configs)
    return tool


@pytest.mark.parametrize(
    ("channels", "arguments", "channel", "chat"),
    [
        pytest.param(
            "foreign-mail",
            {"channel": "slack", "target": "111", "message": "Hi"},
            "sl-main",
            "111",
            id="other-agents-email-ids-do-not-reserve-platform-or-chat-aliases",
        ),
        pytest.param(
            "mailto-channel",
            {"target": "mailto:111", "message": "Hi"},
            "mailto",
            "111",
            id="owned-channel-precedes-mailto-scheme",
        ),
        pytest.param(
            "slack-named-email",
            {"target": "email:111", "message": "Hi"},
            "email",
            "111",
            id="owned-channel-precedes-email-platform",
        ),
        pytest.param(
            "slack-named-telegram",
            {"target": "telegram:111", "message": "Hi"},
            "telegram",
            "111",
            id="owned-channel-precedes-telegram-platform",
        ),
        pytest.param(
            "one", {"channel_id": "", "message": "Hi"}, "sl-main", "111", id="empty-channel"
        ),
        pytest.param(
            "one", {"channel_id": None, "message": "Hi"}, "sl-main", "111", id="null-channel"
        ),
        pytest.param(
            "slack-email",
            {"message": "Hi"},
            "sl-main",
            "111",
            id="single-messenger-alongside-email",
        ),
        pytest.param(
            "slack-discord",
            {"action": "send", "channel": "slack", "target": "111", "message": "Hi"},
            "sl-main",
            "111",
            id="platform-as-channel",
        ),
        pytest.param(
            "slack-discord",
            {"channel_id": "Slack", "message": "Hi"},
            "sl-main",
            "111",
            id="platform-as-channel-id",
        ),
    ],
)
def test_the_call_selects_one_channel(
    tmp_path: Path, channels: str, arguments: dict[str, Any], channel: str, chat: str
) -> None:
    tool = _tool(tmp_path, channels)

    envelope = tool.call(arguments)

    data = delivered(envelope)
    assert set(data) == {"content"}
    assert channel in data["content"] and chat in data["content"]
    assert tool.sent() == [(channel, "Hi", chat, options())]


@pytest.mark.parametrize(
    "destination",
    [
        {"channel_id": "mail-main"},
        {"channel_id": "disabled-mail"},
        {"platform": "Email"},
        {"target": "mail-main"},
        {"target": "mail-main:hello@example.test"},
        {"target": "email:hello@example.test"},
        {"target": "mailto:hello@example.test"},
        {"to": "Name <hello@example.test>"},
        {"platform_target": "hello@example.test"},
        {"channel_id": "sl-main", "channel": "mail-main"},
    ],
)
def test_an_email_send_never_falls_back_to_a_messenger_channel(
    tmp_path: Path, destination: dict[str, str]
) -> None:
    tool = _tool(tmp_path, "slack-email")
    tool.service.list_channels.return_value.append(
        make_channel_config(channel_id="disabled-mail", platform="email", enabled=False)
    )

    message = refused(tool.call({"message": "Hi", **destination}))

    assert "himalaya" in message
    assert "sl-main" not in message
    assert tool.sent() == []


@pytest.mark.parametrize(
    "destination",
    [
        {},
        {"channel_id": "tg-main"},
        {"channel_id": "tg-disabled"},
        {"channel_id": "tg-main", "target": "misformatted:target:here:extra"},
        {"channel": "Telegram"},
        {"target": "tg-main"},
        {"target": "tg-main:-1001:17"},
        {"target": "telegram:-1001:17"},
        {"target": "-1001"},
        {"platform_target": "-1001"},
        {"channel_id": "sl-main", "channel": "tg-main"},
        {"target": "tg-granted"},
        {"buttons": [[{"label": "Pick", "data": "run:pick"}]]},
        {"checklist": [{"id": "1", "label": "Pick"}]},
        {"channel_id": "sl-main", "doneLabel": "Done"},
    ],
)
def test_an_old_telegram_send_never_falls_back_to_another_channel(
    tmp_path: Path, destination: dict[str, Any]
) -> None:
    tool = channel_send(
        tmp_path,
        make_channel_config(allowed_chat_ids=[111]),
        make_channel_config(channel_id="tg-main", platform="telegram"),
        make_channel_config(channel_id="tg-disabled", platform="telegram", enabled=False),
        make_channel_config(
            channel_id="tg-granted",
            platform="telegram",
            agent_id="agent-2",
            allowed_chat_ids=["-1001"],
            telegram_grants={"agent-1": ["-1001"]},
        ),
    )

    message = refused(tool.call({"message": "Hi", **destination}))

    assert "telegram Tool" in message
    assert "sl-main" not in message
    assert tool.sent() == []

    if not destination:
        # A grant alone still makes an implicit Slack send ambiguous.
        tool.service.list_channels.return_value[1].enabled = False
        refused(tool.call({"message": "Hi"}))
        assert tool.sent() == []
        delivered(tool.call({"channel_id": "sl-main", "message": "Hi"}))
        assert tool.sent() == [("sl-main", "Hi", "111", options())]


@pytest.mark.parametrize("platform", ["email", "telegram"])
def test_a_send_from_another_platform_run_needs_an_explicit_channel(
    tmp_path: Path, platform: str
) -> None:
    tool = _tool(tmp_path, "slack-email")
    surface = ReplySurface.channel(
        platform=platform,
        platform_display_name=platform.title(),
        channel_id=f"{platform}-main",
        platform_target="999",
        thread_id="17",
    )

    refused(tool.call({"message": "Hi"}, reply_surface=surface))
    assert tool.sent() == []

    delivered(tool.call({"channel_id": "sl-main", "message": "Hi"}, reply_surface=surface))
    assert tool.sent() == [("sl-main", "Hi", "111", options())]


@pytest.mark.parametrize(
    ("channels", "arguments", "code", "message"),
    [
        pytest.param(
            "two-slack",
            {"message": "Hi"},
            "invalid_arguments",
            'channel_send was not run: it needs "channel_id"; you have several Channels: '
            '{"channel_id":"sl-family","message":"Hi"} or {"channel_id":"sl-main","message":"Hi"}',
            id="several-channels",
        ),
        pytest.param(
            "two-slack",
            {"channel": "Slack", "message": "Hi"},
            "invalid_arguments",
            "channel_send was not run: you have several Slack Channels: "
            '{"channel_id":"sl-family","message":"Hi"} or {"channel_id":"sl-main","message":"Hi"}',
            id="platform-with-several-channels",
        ),
        pytest.param(
            "one",
            {"channel": "discord", "message": "Hi"},
            "invalid_arguments",
            "channel_send was not run: you have no Discord Channel; your Channels are sl-main "
            '(Slack): {"channel_id":"sl-main","message":"Hi"}',
            id="platform-without-channel",
        ),
        pytest.param(
            "one",
            {"channel": "signal", "message": "Hi"},
            "invalid_arguments",
            'channel_send was not run: you have no Channel "signal"; your Channels are sl-main '
            '(Slack): {"channel_id":"sl-main","message":"Hi"}',
            id="unknown-channel-name",
        ),
        pytest.param(
            "two-slack",
            {"channel_id": "sl-main", "target": "sl-family:222", "message": "Hi"},
            "invalid_arguments",
            "channel_send was not run: the call names different Channels: "
            '{"channel_id":"sl-main","platform_target":"222","message":"Hi"} or '
            '{"channel_id":"sl-family","platform_target":"222","message":"Hi"}',
            id="two-channels",
        ),
        pytest.param(
            "other-agent",
            {"channel_id": "sl-main", "message": "Hi"},
            "channel_not_found",
            "Agent agent-1 has no enabled Channel to send through.",
            id="other-agents-channel",
        ),
        pytest.param(
            "none",
            {"message": "Hi"},
            "channel_not_found",
            "Agent agent-1 has no enabled Channel to send through.",
            id="no-channel-left",
        ),
    ],
)
def test_a_call_without_one_clear_channel_is_refused(
    tmp_path: Path, channels: str, arguments: dict[str, Any], code: str, message: str
) -> None:
    tool = _tool(tmp_path, channels)

    envelope = tool.call(arguments)

    refused(envelope, code)
    assert tool.sent() == []
    assert tool.sessions.get_metadata.call_count == 0


@pytest.mark.parametrize(
    ("allowed", "reply_target", "arguments", "chat", "thread", "reads_metadata"),
    [
        pytest.param(
            [],
            None,
            {"message": "Hi", "platform_target": "12345"},
            "12345",
            None,
            False,
            id="explicit-chat",
        ),
        pytest.param(
            [111],
            None,
            {"target": "slack:-1001:17", "message": "Hi"},
            "-1001",
            "17",
            False,
            id="platform-chat-thread-target",
        ),
        pytest.param(
            [111],
            None,
            {"chat_id": 555, "text": "Hi", "topic_id": "3"},
            "555",
            "3",
            False,
            id="chat-id-spellings",
        ),
        pytest.param(
            [111],
            None,
            {"message": "Hi", "platform_target": " "},
            "111",
            None,
            True,
            id="empty-chat",
        ),
        pytest.param(
            [111, 222],
            {"channel_id": "sl-main", "platform_target": "222", "thread_id": "5"},
            {"message": "Hi"},
            "222",
            "5",
            True,
            id="this-conversations-chat-and-thread",
        ),
        pytest.param(
            [111, 222],
            {"channel_id": "sl-main", "platform_target": "222", "thread_id": "5"},
            {"message": "Hi", "thread_id": "9"},
            "222",
            "9",
            True,
            id="explicit-thread-wins",
        ),
        pytest.param(
            [111],
            {"channel_id": "sl-other", "platform_target": "12345"},
            {"message": "Hi"},
            "111",
            None,
            True,
            id="other-channels-conversation-ignored",
        ),
        pytest.param([111], None, {"message": "Hi"}, "111", None, True, id="only-allowed-chat"),
    ],
)
def test_the_call_selects_one_chat(
    tmp_path: Path,
    allowed: list[int],
    reply_target: dict[str, str] | None,
    arguments: dict[str, Any],
    chat: str,
    thread: str | None,
    reads_metadata: bool,
) -> None:
    tool = channel_send(
        tmp_path, make_channel_config(allowed_chat_ids=allowed), reply_target=reply_target
    )

    envelope = tool.call(arguments)

    data = delivered(envelope)
    assert chat in data["content"]
    if thread is not None:
        assert thread in data["content"]
    assert tool.sent() == [("sl-main", "Hi", chat, options(thread_id=thread))]
    assert tool.sessions.get_metadata.call_args_list == (
        [call(CALLING_SESSION)] if reads_metadata else []
    )


@pytest.mark.parametrize(
    ("allowed", "arguments", "message"),
    [
        *(
            pytest.param(
                [111],
                {"message": "Hi", field: value},
                ("Nothing was sent", "destination", "omit"),
                id=f"stand-in-{field}",
            )
            for field, value in (
                ("platform_target", "none"),
                ("chat_id", "<chat id>"),
                ("thread_id", "<topic id>"),
                ("channel", "none"),
                ("target", "???"),
                ("channel_id", "none"),
                ("channel_id", []),
                ("target", []),
                ("thread_id", [""]),
            )
        ),
        pytest.param(
            [111, 222],
            {"message": "Hi"},
            "channel_send was not run: this conversation is not with a chat on sl-main, and "
            "the Channel allows 2 chats, so it is not clear which one is meant. Choose one: "
            '{"channel_id":"sl-main","platform_target":"111","message":"Hi"} or '
            '{"channel_id":"sl-main","platform_target":"222","message":"Hi"}',
            id="several-allowed-chats",
        ),
        pytest.param(
            [],
            {"message": "Hi"},
            "channel_send was not run: this conversation is not with a chat on sl-main, and "
            "the Channel allows no chats yet, so there is no chat to send to by default. Give "
            "the chat's id on Slack. Send: "
            '{"channel_id":"sl-main","platform_target":"<chat id>","message":"Hi"}',
            id="no-allowed-chat",
        ),
        pytest.param(
            [111],
            {"platform_target": "111", "target": "slack:222", "message": "Hi"},
            'channel_send was not run: "platform_target" "111" and "target" name different '
            'values: {"channel_id":"sl-main","platform_target":"111","message":"Hi"} or '
            '{"channel_id":"sl-main","platform_target":"222","message":"Hi"}',
            id="target-disagrees",
        ),
        pytest.param(
            [111],
            {"target": "signal:+4917", "message": "Hi"},
            'channel_send was not run: "target" "signal:+4917" is not "channel:chat" with one '
            "of your Channels (sl-main). Name the Channel and the chat separately. Send: "
            '{"channel_id":"sl-main","platform_target":"<chat id>","message":"Hi"}',
            id="target-without-channel",
        ),
    ],
)
def test_a_call_without_one_clear_chat_is_refused(
    tmp_path: Path, allowed: list[int], arguments: dict[str, Any], message: str | tuple[str, ...]
) -> None:
    tool = channel_send(tmp_path, make_channel_config(allowed_chat_ids=allowed))

    envelope = tool.call(arguments)

    result = refused(envelope)
    if isinstance(message, tuple):
        assert all(part in result for part in message)
    else:
        assert result == message
    assert tool.sent() == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"request": {"operation": "send", "message": "Hi"}},
        {"send": {"message": "Hi"}},
        json.dumps({"send": {"message": "Hi"}}),
        {"message": "Hi", "file_paths": []},
        {"message": "Hi", "buttons": []},
        {"message": "Hi", "checklist": [], "done_label": ""},
    ],
    ids=[
        "request-wrapper",
        "send-wrapper",
        "json-text",
        "no-files",
        "no-buttons",
        "no-checklist",
    ],
)
def test_other_call_shapes_still_send(tmp_path: Path, arguments: Any) -> None:
    tool = channel_send(tmp_path)

    envelope = tool.call(arguments)

    delivered(envelope)
    assert tool.sent() == [("sl-main", "Hi", "111", options())]


@pytest.mark.parametrize(
    ("channels", "arguments", "message"),
    [
        pytest.param(
            "one",
            {"platform_target": "111"},
            'channel_send was not run: it needs "message", "file_paths", or both. Send: '
            '{"channel_id":"sl-main","platform_target":"111","message":"<text to send>"}',
            id="nothing-to-send",
        ),
        pytest.param("one", {"message": "   "}, None, id="blank-text-without-files"),
        pytest.param("one", {"action": None, "message": "Hi"}, None, id="invalid-send-action"),
        pytest.param(
            "slack-extension",
            {"channel_id": "custom", "file_paths": ["sample.wav"]},
            None,
            id="unsupported-platform",
        ),
        pytest.param(
            "discord",
            {"message": "Hello", "platform_target": "12345", "thread_id": "42"},
            "channel_send was not run:\n"
            '- "thread_id" is not a parameter.\n'
            "channel_send parameters: channel_id, message, platform_target, file_paths.",
            id="field-no-channel-offers",
        ),
        pytest.param(
            "slack-discord",
            {
                "channel_id": "dc-team",
                "message": "Hello",
                "platform_target": "12345",
                "thread_id": "42",
            },
            None,
            id="thread-field-on-discord",
        ),
        pytest.param(
            "slack-discord",
            {
                "channel_id": "dc-team",
                "message": "Hello",
                "platform_target": "12345",
                "thread_id": "42",
                "buttons": [[{"label": "Go", "data": "run:go"}]],
            },
            None,
            id="telegram-fields-on-discord",
        ),
    ],
)
def test_malformed_or_unsupported_fields_are_refused(
    tmp_path: Path, channels: str, arguments: dict[str, Any], message: str | None
) -> None:
    tool = _tool(tmp_path, channels)

    envelope = tool.call(arguments)

    refusal = refused(envelope)
    if channels == "slack-discord" and "buttons" not in arguments:
        correction = json.loads(refusal.split("Send: ", 1)[1])
        assert correction == {"channel_id": "dc-team", "platform_target": "42", "message": "Hello"}
    elif channels == "slack-extension":
        assert "custom" in refusal and "{}" not in refusal
    elif message is not None:
        assert refusal == message
    assert tool.sent() == []


@pytest.mark.parametrize("message", ["<text to send>", " <the message from this call> "])
def test_a_stand_in_message_is_never_sent(tmp_path: Path, message: str) -> None:
    tool = channel_send(tmp_path)

    envelope = tool.call({"channel_id": "sl-main", "message": message})

    assert refused(envelope) == (
        f'channel_send was not run: message "{message.strip()}" is a stand-in, so nothing '
        "was sent. Send the actual text in its place."
    )
    assert tool.sent() == []


def test_a_stand_in_message_with_files_offers_the_files_alone(tmp_path: Path) -> None:
    tool = channel_send(tmp_path)
    (tool.workspace / "a.txt").write_text("a", encoding="utf-8")

    refusal = tool.call({"target": "slack:111", "message": "<text to send>\nMEDIA:a.txt"})
    envelope = tool.call(
        {"channel_id": "sl-main", "platform_target": "111", "file_paths": ["a.txt"]}
    )

    assert refused(refusal) == (
        'channel_send was not run: message "<text to send>" is a stand-in, so nothing was '
        "sent. Put the actual text in its place, or send the files alone. Send: "
        '{"channel_id":"sl-main","platform_target":"111","file_paths":["a.txt"]}'
    )
    delivered(envelope)
    [(channel_id, message, target, sent_options)] = tool.sent()
    assert (channel_id, message, target) == ("sl-main", None, "111")
    assert [item.filename for item in sent_options["files"]] == ["a.txt"]


def test_list_shows_channels_this_chat_and_allowed_chats(tmp_path: Path) -> None:
    tool = channel_send(
        tmp_path,
        make_channel_config(allowed_chat_ids=[111, 222]),
        make_channel_config(channel_id="dc-team", platform="discord"),
        make_channel_config(channel_id="tg-main", platform="telegram", allowed_chat_ids=[999]),
        make_channel_config(
            channel_id="mail-main", platform="email", allowed_chat_ids=["hello@example.test"]
        ),
        reply_target={"channel_id": "sl-main", "platform_target": "222", "thread_id": "7"},
    )

    envelope = tool.call({"action": "list_targets"})

    assert delivered(envelope)["channels"] == 2
    assert model_text(envelope) == (
        "channels: 2\n\n"
        "dc-team (Discord)\n"
        "  allowed chats: none yet\n\n"
        "sl-main (Slack)\n"
        "  this conversation's chat: 222, thread 7\n"
        "  allowed chats: 111, 222"
    )
    assert tool.sent() == []


def test_chat_choices_disclose_truncation(tmp_path: Path) -> None:
    tool = channel_send(tmp_path, make_channel_config(allowed_chat_ids=list(range(100, 113))))
    message = refused(tool.call({"message": "Hi"}))
    assert message.count('"platform_target":') == 10
    # The remaining count is actionable state, not an exhaustive-looking partial list.
    assert "3" in message.rsplit(";", 1)[1]
    assert tool.sent() == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"action": "list", "message": "Hi"},
            "channel_send was not run: action list only shows where messages can go, but the "
            'call also has message. To send, leave action out: {"message":"Hi"}',
        ),
        (
            {"action": "delete", "message": "Hi"},
            'channel_send was not run: action "delete" is not something channel_send does; it '
            "sends a message or files to a chat. To send, leave action out.",
        ),
    ],
    ids=["list-with-message", "unknown-action"],
)
def test_other_actions_are_refused(tmp_path: Path, arguments: dict[str, Any], message: str) -> None:
    tool = channel_send(tmp_path)

    envelope = tool.call(arguments)

    assert refused(envelope) == message
    assert tool.sent() == []
