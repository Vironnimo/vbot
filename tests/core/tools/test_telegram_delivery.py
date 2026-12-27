"""Regression coverage for delivery behavior transferred from channel_send to telegram."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import BadRequest, TimedOut

from core.channels import ChannelConfig, ChannelError, ChecklistItem, checklist_keyboard
from core.channels._telegram_actions import TelegramAction, TelegramReceipt
from core.channels._telegram_transport import TelegramTransport
from core.channels.adapter import ConversationFacts, RouteFacts
from core.channels.telegram import TelegramChannelAdapter
from core.chat.messages import ReplySurface
from core.extensions import InteractionButton
from core.sessions import ChatSessionManager, SessionAddress
from core.tools.telegram import register_telegram_tool
from core.tools.tools import ToolDefinitionProfileContext, ToolRegistry
from tests.core.channels.channels_test_support import (
    make_config as make_real_channel_config,
)
from tests.core.channels.channels_test_support import (
    make_service as make_channel_service,
)
from tests.core.channels.telegram_test_support import PNG_BYTES
from tests.core.tools.channel_send_test_support import (
    delivered,
    make_chat_sessions,
    make_context,
    refused,
)
from tests.core.tools.tools_test_support import dispatch_as_executor


class _TelegramDelivery:
    def __init__(self, workspace: Path, *, service: Any = None, sessions: Any = None) -> None:
        self.workspace = workspace
        workspace.mkdir()
        if service is None:
            service = Mock()
            service.list_channels.return_value = [
                ChannelConfig(
                    id="tg-main",
                    agent_id="agent-1",
                    platform="telegram",
                    allowed_chat_ids=["111"],
                    token_env_var="TEST_TOKEN",
                )
            ]
            service.telegram_action = AsyncMock(side_effect=self._receipt)
            service.record_outbound_note = AsyncMock(return_value=True)
        self.service = service
        self.registry = ToolRegistry()
        register_telegram_tool(
            self.registry,
            self.service,
            sessions if sessions is not None else make_chat_sessions(),
            max_attachment_size_bytes=1000,
        )

    @staticmethod
    def _receipt(_channel_id: str, action: TelegramAction, **_options: Any) -> TelegramReceipt:
        return TelegramReceipt(chat_id=action.chat_id, message_ids=(91,), topic_id=action.topic_id)

    async def dispatch(self, arguments: dict[str, Any], **context: Any) -> dict[str, Any]:
        tool_context = replace(make_context(self.workspace), tool_name="telegram", **context)
        definitions = self.registry.provider_definitions(
            ["telegram"],
            profile_context=ToolDefinitionProfileContext(
                agent_id=tool_context.agent_id, project_id=tool_context.project_id
            ),
        )
        contracts = self.registry.contracts_for_provider_definitions(definitions)
        return await dispatch_as_executor(
            self.registry,
            replace(tool_context, input_contract=contracts.get("telegram")),
            arguments,
        )

    def call(self, arguments: dict[str, Any], **context: Any) -> dict[str, Any]:
        return asyncio.run(self.dispatch(arguments, **context))

    def delivered_action(self, *, origin: RouteFacts | None = None) -> TelegramAction:
        self.service.telegram_action.assert_awaited_once()
        send = self.service.telegram_action.await_args
        assert send.args[0] == "tg-main"
        assert send.kwargs.get("origin") == origin
        action = send.args[1]
        assert isinstance(action, TelegramAction)
        assert (action.action, action.chat_id) == ("send", 111)
        return action

    def note(self) -> dict[str, Any]:
        self.service.record_outbound_note.assert_awaited_once()
        text = self.service.record_outbound_note.await_args.args[2]
        assert "via telegram." in text
        payload = json.loads(text.split("\n", 1)[1])
        assert isinstance(payload, dict)
        return payload


@pytest.mark.parametrize("data", ["chk:milk", "run:done"], ids=["handler-button", "run-button"])
@pytest.mark.parametrize("dialect", ["canonical", "telegram", "both"])
def test_buttons_reach_telegram(tmp_path: Path, data: str, dialect: str) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")

    def button(label: str, data: str) -> dict[str, str]:
        return {
            **({"label": label, "data": data} if dialect != "telegram" else {}),
            **({"text": label, "callback_data": data} if dialect != "canonical" else {}),
        }

    result = tool.call(
        {
            "action": "send",
            "text": "Shopping list",
            "chat_id": "111",
            "buttons": [[button("Milk", data), button("Eggs", "chk:eggs")]],
        },
    )

    assert delivered(result)["message_ids"] == [91]
    action = tool.delivered_action(origin=RouteFacts(agent_id="agent-1", session_id="session-1"))
    assert action.text == "Shopping list"
    assert action.buttons == [
        [InteractionButton("Milk", data), InteractionButton("Eggs", "chk:eggs")]
    ]
    assert tool.note()["buttons"] == [["Milk", "Eggs"]]


@pytest.mark.parametrize("extra", [{}, {"text": "Question"}, {"caption": ""}])
def test_edit_can_change_the_keyboard(tmp_path: Path, extra: dict[str, str]) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    buttons = [[{"label": "Next", "data": "run:next"}]]
    delivered(tool.call({"action": "edit", "message_id": 5, "buttons": buttons, **extra}))
    action = tool.service.telegram_action.await_args.args[1]
    assert action == TelegramAction(
        action="edit",
        chat_id=111,
        message_id=5,
        text=extra.get("text"),
        caption=extra.get("caption"),
        buttons=[[InteractionButton("Next", "run:next")]],
    )


def test_a_checklist_reaches_telegram_as_its_keyboard(tmp_path: Path) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")

    result = tool.call(
        {
            "message": "Shopping list",
            "platform_target": "111",
            "checklist": [
                {"id": "a1", "label": "200 g Spaghetti"},
                {"id": "b2-c3", "label": "Eggs", "checked": "true"},
            ],
            "buttons": [[{"label": "Clear", "data": "run:clear"}]],
            "done_label": "Fertig",
        },
    )

    delivered(result)
    items = [
        ChecklistItem(id="a1", label="200 g Spaghetti", checked=False),
        ChecklistItem(id="b2-c3", label="Eggs", checked=True),
    ]
    keyboard = checklist_keyboard(
        items,
        done_label="Fertig",
        extra_rows=[[InteractionButton(label="Clear", data="run:clear")]],
    )
    action = tool.delivered_action(origin=RouteFacts(agent_id="agent-1", session_id="session-1"))
    assert action.text == "Shopping list"
    assert action.buttons == keyboard
    assert tool.note()["checklist"] == [
        {"id": "a1", "label": "200 g Spaghetti", "checked": False},
        {"id": "b2-c3", "label": "Eggs", "checked": True},
    ]


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"buttons": [[]]}, id="empty-button-row"),
        pytest.param({"buttons": [[{"label": "Milk"}]]}, id="button-without-data"),
        pytest.param(
            {"buttons": [[{"label": "Milk", "data": "run:milk", "x": True}]]},
            id="unknown-button-field",
        ),
        pytest.param(
            {"buttons": [[{"label": "Milk", "text": "Eggs", "data": "run:milk"}]]},
            id="conflicting-button-label",
        ),
        pytest.param(
            {"buttons": [[{"label": "Milk", "data": "run:milk", "callback_data": "run:eggs"}]]},
            id="conflicting-button-data",
        ),
        pytest.param(
            {"checklist": [{"id": "a1", "label": "Milk"}, {"id": "a1", "label": "Eggs"}]},
            id="repeated-checklist-id",
        ),
        pytest.param(
            {"checklist": [{"id": "x" * 59, "label": "Milk"}]},
            id="checklist-id-too-long",
        ),
        pytest.param(
            {"checklist": [{"id": "a1", "label": "Milk"}], "file_paths": ["report.pdf"]},
            id="checklist-with-file",
        ),
    ],
)
def test_invalid_keyboard_payloads_do_not_reach_telegram(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    (tool.workspace / "report.pdf").write_bytes(b"%PDF-1.7\n")

    refused(tool.call({"action": "send", "text": "Pick", **payload}))

    tool.service.telegram_action.assert_not_awaited()


@pytest.mark.parametrize("buttons", [None, [[{"label": "A", "data": "chk:a"}]]])
def test_a_done_label_without_a_checklist_reports_no_effect(tmp_path: Path, buttons: Any) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    args = {"text": "Pick", "done_label": "Fertig"}
    if buttons:
        args["buttons"] = buttons

    data = delivered(tool.call(args))

    assert "done_label" in data["note"]
    action = tool.delivered_action(origin=RouteFacts(agent_id="agent-1", session_id="session-1"))
    assert action.buttons == ([[InteractionButton("A", "chk:a")]] if buttons else None)


@pytest.mark.parametrize("album", [False, True])
@pytest.mark.asyncio
async def test_auto_detected_photos_fall_back_only_on_photo_refusal(
    tmp_path: Path, album: bool
) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    bot = AsyncMock()
    transport = TelegramTransport("tg-main", lambda: bot, None)

    async def perform(_channel: str, action: TelegramAction, **kwargs: Any) -> TelegramReceipt:
        return await transport.perform(action)

    tool.service.telegram_action.side_effect = perform
    files = ["one.png", "two.png"] if album else ["one.png"]
    for name in files:
        (tool.workspace / name).write_bytes(PNG_BYTES + name.encode())
    args = {
        "action": "send",
        "text": "Timetable",
        "file_paths": files,
        "topic_id": 42,
        "reply_to_message_id": 7,
    }
    photo = bot.send_media_group if album else bot.send_photo
    rejected = BadRequest("PHOTO_INVALID_DIMENSIONS")
    photo.side_effect = rejected
    message = refused(await tool.dispatch({**args, "media_type": "photo"}), "channel_error")
    assert 'media_type="document"' in message
    photo.side_effect = BadRequest("Not enough rights to send photos")
    denied = refused(await tool.dispatch(args), "channel_error")
    assert "media_type" not in denied
    photo.side_effect = TimedOut()
    assert (await tool.dispatch(args))["error"]["code"] == "delivery_unconfirmed"
    assert photo.await_count == 3
    bot.send_document.assert_not_awaited()
    tool.service.record_outbound_note.assert_not_awaited()

    messages = [
        SimpleNamespace(message_id=91 + i, is_topic_message=True, message_thread_id=42)
        for i in range(len(files))
    ]
    photo.side_effect = [rejected, messages] if album else rejected
    bot.send_document.return_value = messages[0]
    result = delivered(await tool.dispatch(args))
    assert result["message_ids"] == [m.message_id for m in messages]
    assert result["topic_id"] == 42
    tool.service.record_outbound_note.assert_awaited_once()
    sent = (bot.send_media_group if album else bot.send_document).await_args.kwargs
    assert (sent["chat_id"], sent["message_thread_id"]) == (111, 42)
    assert sent["reply_parameters"].message_id == 7
    if album:
        assert [part.type for part in sent["media"]] == ["document", "document"]
        assert [part.caption for part in sent["media"]] == ["Timetable", None]
        uploads = [part.media for part in sent["media"]]
    else:
        assert sent["caption"] == "Timetable"
        uploads = [sent["document"]]
    assert [(upload.filename, upload.input_file_content) for upload in uploads] == [
        (name, PNG_BYTES + name.encode()) for name in files
    ]


@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize("first_target", ["inbound_topic", "explicit_topic"])
@pytest.mark.asyncio
async def test_file_deliveries_keep_the_actual_topic_for_followup_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_target: str
) -> None:
    sessions = ChatSessionManager(tmp_path)
    service = make_channel_service(tmp_path, chat_sessions=sessions)
    config = make_real_channel_config(allowed_chat_ids=[-10001])
    adapter = TelegramChannelAdapter(config, service._new_engine(config), lambda _key: "test-token")
    bot = SimpleNamespace(
        send_document=AsyncMock(
            side_effect=lambda **kwargs: SimpleNamespace(
                message_id=91,
                is_topic_message="message_thread_id" in kwargs,
                message_thread_id=kwargs.get("message_thread_id"),
            )
        ),
        shutdown=AsyncMock(),
    )
    adapter._application = SimpleNamespace(
        bot=bot, updater=None, stop=AsyncMock(), shutdown=AsyncMock()
    )
    adapter._set_bot_identity(SimpleNamespace(id=12345))
    started = asyncio.Event()

    async def hold_network_listener() -> None:
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(adapter, "start", hold_network_listener)
    monkeypatch.setattr(service, "_create_adapter", lambda _config, **_kwargs: adapter)
    tool = _TelegramDelivery(tmp_path / "workspace", service=service, sessions=sessions)
    (tool.workspace / "report.pdf").write_bytes(b"%PDF-1.7\n")
    try:
        await service.create_channel(config)
        await asyncio.wait_for(started.wait(), timeout=5)
        route, _ = await adapter._engine._routing._prepare_inbound_route_async(
            ConversationFacts(
                platform="telegram",
                channel_id=config.id,
                chat_id="-10001",
                user_id="1",
                access_scope_id="-10001",
                kind="group",
                thread_id="42",
            )
        )
        caller = {"agent_id": "assistant", "session_id": route.session_id}
        address = SessionAddress(project_id=None, **caller)
        expected_topic = "73" if first_target == "explicit_topic" else "42"
        for index in range(2):
            arguments: dict[str, Any] = {"channel_id": config.id, "file_paths": ["report.pdf"]}
            if index == 0 and first_target == "explicit_topic":
                arguments.update(chat_id="-10001", topic_id=expected_topic)
            result = await tool.dispatch(arguments, **caller)
            delivered(result)

        assert [call.kwargs["message_thread_id"] for call in bot.send_document.await_args_list] == [
            int(expected_topic),
            int(expected_topic),
        ]
        assert sessions.get_metadata(address)["last_reply_target"] == {
            "channel_id": config.id,
            "platform_target": "-10001",
            "thread_id": expected_topic,
        }
        # The chat's Session is the sender here: it holds the calls, so no note is added.
        assert [entry for entry in sessions.get(address).load() if entry.role == "note"] == []

        # An explicit chat target without a topic is a new unthreaded delivery;
        # it must clear the previous topic instead of silently inheriting it.
        result = await tool.dispatch(
            {"channel_id": config.id, "chat_id": "-10001", "file_paths": ["report.pdf"]},
            **caller,
        )
        delivered(result)
        assert "message_thread_id" not in bot.send_document.await_args.kwargs
        assert "thread_id" not in sessions.get_metadata(address)["last_reply_target"]
    finally:
        await service.aclose()
        service.close()
        sessions.close()


def _incoming() -> ReplySurface:
    return ReplySurface.channel(
        platform="telegram",
        platform_display_name="Telegram",
        channel_id="tg-main",
        conversation_kind="group",
        platform_target="-123",
        thread_id="73",
        message_id="89",
    )


@pytest.mark.parametrize("target_platform", [{}, {"platform": "telegram"}], ids=["existing", "new"])
def test_telegram_followup_keeps_the_topic_in_another_channels_session(
    tmp_path: Path, target_platform: dict[str, str]
) -> None:
    sessions = make_chat_sessions(
        {
            "platform": "slack",
            "source_channel_id": "sl-main",
            "last_reply_target": {
                **target_platform,
                "channel_id": "tg-main",
                "platform_target": "-123",
                "thread_id": "73",
            },
        }
    )
    tool = _TelegramDelivery(tmp_path / "workspace", sessions=sessions)
    tool.service.list_channels.return_value[0].allowed_chat_ids = ["-123"]
    listed = delivered(tool.call({"action": "list"}))["channels"][0]
    assert (listed["chat_id"], listed["topic_id"]) == (-123, 73)
    sent = delivered(tool.call({"action": "send", "text": "Follow-up"}))
    assert (sent["chat_id"], sent["topic_id"]) == (-123, 73)


def test_current_message_is_scoped_to_its_bot_and_chat(tmp_path: Path) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    config = tool.service.list_channels.return_value[0]
    config.allowed_chat_ids = ["-123", "111"]
    tool.service.list_channels.return_value.append(replace(config, id="tg-second"))
    surface = _incoming()
    listed = delivered(tool.call({"action": "list"}, reply_surface=surface))
    first, other = listed["channels"]
    assert first["chat_ids"] == [-123, 111]
    assert (first["chat_id"], first["topic_id"], first["message_id"]) == (-123, 73, 89)
    assert "message_id" not in other
    # list shows every chat anyway, so a chat_id changes nothing.
    assert delivered(tool.call({"action": "list", "chat_id": -123}, reply_surface=surface)) == (
        listed
    )
    for explicit in (
        {"channel_id": "tg-second", "chat_id": -123},
        {"chat_id": 111},
        {"channel_id": "tg-third"},
    ):
        refused(tool.call({"action": "react", "emoji": "👍", **explicit}, reply_surface=surface))
    tool.service.telegram_action.assert_not_awaited()
    # The platform's name is no Channel choice; a message id needs no topic.
    delivered(
        tool.call(
            {"action": "react", "emoji": "👍", "channel": "Telegram", "topic_id": 5},
            reply_surface=surface,
        )
    )
    assert tool.service.telegram_action.await_args.args[0] == "tg-main"
    assert tool.service.telegram_action.await_args.args[1] == TelegramAction(
        action="react", chat_id=-123, message_id=89, emoji="👍"
    )
    delivered(tool.call({"action": "send", "text": "Yes", "quote": "OK?"}, reply_surface=surface))
    assert tool.service.telegram_action.await_args.args[1] == TelegramAction(
        action="send", chat_id=-123, topic_id=73, text="Yes", quote="OK?", reply_to_message_id=89
    )


def test_opaque_channel_ids_never_become_telegram_chat_numbers(tmp_path: Path) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    tool.service.list_channels.return_value[0].allowed_chat_ids = ["2_3"]
    row = delivered(tool.call({"action": "list"}))["channels"][0]
    assert row["chat_ids"] == [] and row["note"]
    refused(tool.call({"action": "send", "text": "Hi"}))
    tool.service.telegram_action.assert_not_awaited()


def test_profile_and_execution_use_the_same_identity_and_chat_grants(tmp_path: Path) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    config = tool.service.list_channels.return_value[0]
    config.allowed_chat_ids = ["-123", "111"]
    config.telegram_grants = {"guest": ["111"]}

    def offered(agent: str, project: str | None = None) -> list[dict[str, Any]]:
        return tool.registry.provider_definitions(
            ["telegram"],
            profile_context=ToolDefinitionProfileContext(agent_id=agent, project_id=project),
        )

    assert not offered("agent-1", "same-slug")
    assert not offered("guest", "same-slug")
    assert not offered("stranger")
    refused(tool.call({"action": "send", "text": "x"}, project_id="same-slug"))
    assert "create_topic" in json.dumps(offered("agent-1"))
    assert "create_topic" not in json.dumps(offered("guest"))
    assert "topic_name" not in json.dumps(offered("guest"))
    assert delivered(
        tool.call({"action": "list"}, agent_id="guest", reply_surface=_incoming())
    ) == {"channels": [{"channel_id": "tg-main", "role": "shared", "chat_ids": [111]}]}
    for args in (
        {"action": "forward", "message_id": 4, "from_chat_id": -123},
        {"action": "pin", "message_id": 4},
        {"action": "send", "chat_id": -123, "text": "x"},
    ):
        refused(tool.call(args, agent_id="guest"))
    refused(tool.call({"action": "send", "text": "x"}, agent_id="guest", reply_surface=_incoming()))
    tool.service.telegram_action.assert_not_awaited()
    delivered(tool.call({"action": "send", "text": "ok"}, agent_id="guest"))
    assert tool.service.telegram_action.await_args.args[1].chat_id == 111
    config.telegram_grants.clear()
    assert not offered("guest")
    refused(tool.call({"action": "send", "text": "x"}, agent_id="guest"))
    tool.service.telegram_action.assert_awaited_once()


@pytest.mark.parametrize(
    "args",
    [
        {"action": "send", "chat_id": "<chat>", "text": "x"},
        {"action": "send", "chat_id": True, "text": "x"},
        {"action": "send", "chat_id": 1.1, "text": "x"},
        {"action": "send", "text": "x", "platform_target": "123", "chat_id": 111},
        {"action": "send", "text": "x", "message_id": 5},
        {"action": "delete", "text": "x", "message_id": 5},
        {"action": "react", "message_id": 5},
        {"action": "edit", "message_id": 5, "caption": "", "text": "x"},
        {"action": "edit", "message_id": 5},
        {
            "action": "edit",
            "message_id": 5,
            "buttons": [[{"label": "A", "data": "run:a"}]],
            "parse_mode": "HTML",
        },
        {"action": "close_topic"},
        {"action": "unpin"},
        {"action": "list", "file_paths": ["report.pdf"]},
        {"action": "send", "text": "x", "dryRun": True},
        {"action": "poll", "question": "Which?", "options": ["Only"]},
    ],
)
def test_ambiguous_actions_have_no_effect(tmp_path: Path, args: dict[str, Any]) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    refused(tool.call(args, reply_surface=_incoming()))
    tool.service.telegram_action.assert_not_awaited()
    tool.service.record_outbound_note.assert_not_awaited()


def test_stand_in_text_suggests_only_the_same_telegram_delivery(tmp_path: Path) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    (tool.workspace / "report.pdf").write_bytes(b"%PDF-1.7\n")
    send = {
        "action": "send",
        "chat_id": -123,
        "topic_id": 73,
        "file_paths": ["report.pdf"],
        "silent": True,
        "reply_to_message_id": 89,
    }
    reason = refused(tool.call({**send, "text": "<text to send>"}))
    tool.service.telegram_action.assert_not_awaited()
    suggestion, _ = json.JSONDecoder().raw_decode(reason[reason.index("{") :])
    assert suggestion == send
    delivered(tool.call(suggestion))
    tool.service.telegram_action.assert_awaited_once()


def test_quiz_and_partial_delivery_preserve_effects(tmp_path: Path) -> None:
    tool = _TelegramDelivery(tmp_path / "workspace")
    explanation = "<b>" + "a" * 199 + "&amp;</b>"
    delivered(
        tool.call(
            {
                "action": "poll",
                "question": "Which?",
                "options": ["A", "B"],
                "correct_option_ids": [0],
                "poll_explanation": explanation,
                "parse_mode": "HTML",
                "is_anonymous": "false",
                "disable_notification": True,
            }
        )
    )
    assert tool.service.telegram_action.await_args.args[1] == TelegramAction(
        action="poll",
        chat_id=111,
        question="Which?",
        options=("A", "B"),
        correct_option_ids=(0,),
        poll_explanation=explanation,
        parse_mode="HTML",
        anonymous=False,
        silent=True,
    )
    tool.service.telegram_action.side_effect = None
    tool.service.telegram_action.return_value = TelegramReceipt(
        chat_id=111, message_ids=(93,), error=ChannelError("Timeout", possibly_delivered=True)
    )
    result = tool.call({"action": "send", "text": "some text"})
    error = result["error"]
    assert error["code"] == "delivery_unconfirmed" and error["retryable"] is False
    assert "93" in error["message"] and "Do not repeat" in error["message"]
    assert "some text" not in tool.service.record_outbound_note.await_args.args[2]
    assert tool.service.telegram_action.await_count == 2
