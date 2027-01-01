"""Telegram interactive messages: outbound buttons and inbound button taps."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.channels import ChannelConfigError, ChecklistItem, checklist_keyboard
from core.channels._telegram_actions import TelegramAction
from core.channels.adapter import FileData, RunButtonBinding, bound_run_callback_data
from core.channels.telegram import TELEGRAM_MESSAGE_LIMIT
from core.extensions import (
    InteractionButton,
    InteractionEvent,
    InteractionResponder,
)
from core.utils.timestamps import utc_now_timestamp

from .engine_test_support import MemoryChannelAccessRegistry, channel_state, make_completed_run
from .telegram_test_support import (
    GatedAccessRegistry,
    drain_chat_queue,
    make_adapter,
    make_callback_update,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]

_ALREADY_HANDLED = "This action was already handled."
_UNAVAILABLE = "This action is no longer available."


class _RecordingDispatcher:
    """Interaction dispatcher double that records events and may answer the tap."""

    def __init__(self, *, answer: bool = True) -> None:
        self.events: list[InteractionEvent] = []
        self._answer = answer

    async def __call__(self, event: InteractionEvent, responder: InteractionResponder) -> bool:
        self.events.append(event)
        if self._answer:
            await responder.answer("Saved", alert=True)
        return True


# --- Outbound buttons -----------------------------------------------------------------


@pytest.mark.parametrize("entry", ["send", "reply", "unreferenced_reply"])
async def test_buttons_ride_on_the_last_chunk_of_a_split_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345]
    )

    text = "x" * (TELEGRAM_MESSAGE_LIMIT * 2 + 9)
    buttons = [[InteractionButton(label="Milk ⬜", data="chk:milk")]]
    if entry == "send":
        await adapter.send(text, "12345", buttons=buttons, thread_id="42")
    else:
        await adapter._transport.send_text(
            "12345",
            text,
            buttons=buttons,
            thread_id="42",
            reply_to_message_id="777" if entry == "reply" else None,
        )

    chunks = [sent.kwargs for sent in bot.send_message.await_args_list]
    assert [len(chunk["text"]) for chunk in chunks] == [
        TELEGRAM_MESSAGE_LIMIT,
        TELEGRAM_MESSAGE_LIMIT,
        9,
    ]
    assert ["reply_markup" in chunk for chunk in chunks] == [False, False, True]
    assert [chunk["message_thread_id"] for chunk in chunks] == [42, 42, 42]
    assert ["reply_parameters" in chunk for chunk in chunks] == (
        [True, False, False] if entry == "reply" else [False, False, False]
    )
    [[button]] = chunks[-1]["reply_markup"].inline_keyboard
    assert (button.text, button.callback_data) == ("Milk ⬜", "chk:milk")
    await adapter.stop()


async def test_buttons_cannot_be_combined_with_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345]
    )

    with pytest.raises(ChannelConfigError):
        await adapter.send(
            "caption",
            "12345",
            files=[FileData(filename="a.png", media_type="image/png", data=b"a")],
            buttons=[[InteractionButton(label="x", data="chk:x")]],
        )

    bot.send_photo.assert_not_awaited()
    bot.send_document.assert_not_awaited()
    await adapter.stop()


# --- Checklist and extension taps -----------------------------------------------------


async def test_a_checklist_tap_flips_only_that_item_without_a_run_or_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher = _RecordingDispatcher()
    trigger = AsyncMock()
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[12345],
        trigger_run=trigger,
        interaction_dispatcher=dispatcher,
    )
    keyboard = checklist_keyboard(
        [
            ChecklistItem(id="milk", label="Milk", checked=False),
            ChecklistItem(id="eggs", label="Eggs", checked=True),
        ],
        done_label="Fertig",
    )
    milk = keyboard[0][0].data
    update = make_callback_update(
        data=milk,
        inline_keyboard=[
            [SimpleNamespace(text=button.label, callback_data=button.data) for button in row]
            for row in keyboard
        ],
    )

    await adapter._handle_callback_query(update, None)

    # Only the tapped item flipped; every callback value survives the edit.
    bot.edit_message_reply_markup.assert_awaited_once()
    edit = bot.edit_message_reply_markup.await_args.kwargs
    assert (edit["chat_id"], edit["message_id"]) == (12345, 777)
    assert [
        [(button.text, button.callback_data) for button in row]
        for row in edit["reply_markup"].inline_keyboard
    ] == [
        [("✅ Milk", milk)],
        [(keyboard[1][0].label, keyboard[1][0].data)],
        [("Fertig", keyboard[2][0].data)],
    ]
    # One silent acknowledgement; the tap neither reaches an extension nor wakes the agent.
    bot.answer_callback_query.assert_awaited_once_with(
        callback_query_id="cb1", text=None, show_alert=False
    )
    assert dispatcher.events == []
    trigger.assert_not_awaited()
    # Telegram captured both callbacks before either edit was visible.
    snapshot = update.callback_query.message.reply_markup.inline_keyboard
    eggs = keyboard[1][0].data
    for message_id, milk_label in [(777, "✅ Milk"), (778, "⬜ Milk")]:
        await adapter._handle_callback_query(
            make_callback_update(
                data=eggs,
                inline_keyboard=snapshot,
                callback_id=f"cb-{message_id}",
                message_id=message_id,
            ),
            None,
        )
        rows = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
        assert [row[0].text for row in rows] == [milk_label, "⬜ Eggs", "Fertig"]
    await adapter._handle_callback_query(update, None)
    assert bot.edit_message_reply_markup.await_count == 3
    assert bot.answer_callback_query.await_args.kwargs["show_alert"]
    run_tap = AsyncMock(return_value="enqueued")
    monkeypatch.setattr(adapter._engine, "trigger_interaction_reply", run_tap)
    await adapter._handle_callback_query(
        make_callback_update(
            data=keyboard[2][0].data, inline_keyboard=snapshot, callback_id="done"
        ),
        None,
    )
    assert run_tap.await_args is not None
    assert [row[0].label for row in run_tap.await_args.args[1].buttons] == [
        "✅ Milk",
        "⬜ Eggs",
        "Fertig",
    ]
    # A list submitted unchanged also stays closed for overlapping taps.
    bot.edit_message_reply_markup.reset_mock()
    for data in (keyboard[2][0].data, milk):
        await adapter._handle_callback_query(
            make_callback_update(
                data=data, inline_keyboard=snapshot, callback_id=f"late-{data}", message_id=779
            ),
            None,
        )
    bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=12345, message_id=779, reply_markup=None
    )
    assert bot.answer_callback_query.await_args.kwargs["show_alert"]
    # A confirmed replacement also supersedes a checklist that was never toggled.
    await adapter.perform(
        TelegramAction(
            action="edit",
            chat_id=12345,
            message_id=780,
            buttons=[[InteractionButton("Next", "run:next")]],
        ),
        on_confirmed=AsyncMock(),
    )
    bot.edit_message_reply_markup.reset_mock()
    run_tap.reset_mock()
    for data in (milk, keyboard[2][0].data):
        await adapter._handle_callback_query(
            make_callback_update(
                data=data, inline_keyboard=snapshot, callback_id=f"old-{data}", message_id=780
            ),
            None,
        )
        assert bot.answer_callback_query.await_args.kwargs["show_alert"]
    run_tap.assert_not_awaited()
    bot.edit_message_reply_markup.assert_not_awaited()
    await adapter._handle_callback_query(
        make_callback_update(
            data="run:next",
            inline_keyboard=[[SimpleNamespace(text="Next", callback_data="run:next")]],
            callback_id="new",
            message_id=780,
        ),
        None,
    )
    run_tap.assert_awaited_once()
    bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=12345, message_id=780, reply_markup=None
    )
    # A delayed ordinary Run tap can carry its original keyboard, or Telegram
    # can deliver old callback data alongside the replacement's current layout.
    done = bound_run_callback_data("new", 0)
    await adapter.perform(
        TelegramAction(
            action="edit",
            chat_id=12345,
            message_id=780,
            buttons=[
                [InteractionButton("⬜ Tuesday", "chk:0:t")],
                [InteractionButton("Done", done)],
            ],
        ),
        on_confirmed=AsyncMock(),
    )
    current = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    previous = [[SimpleNamespace(text="Next", callback_data="run:next")]]
    bot.edit_message_reply_markup.reset_mock()
    run_tap.reset_mock()
    for data, rows in (
        ("run:next", previous),
        (bound_run_callback_data("old", 0), current),
        (done, [[SimpleNamespace(text="Done", callback_data=done)]]),
        ("run:next", None),
    ):
        await adapter._handle_callback_query(
            make_callback_update(data=data, inline_keyboard=rows, message_id=780), None
        )
        assert bot.answer_callback_query.await_args.kwargs["show_alert"]
    run_tap.assert_not_awaited()
    bot.edit_message_reply_markup.assert_not_awaited()
    for data in ("chk:0:t", done):
        await adapter._handle_callback_query(
            make_callback_update(data=data, inline_keyboard=current, message_id=780), None
        )
    run_tap.assert_awaited_once()
    assert run_tap.await_args is not None
    event = run_tap.await_args.args[1]
    assert event.data == done and event.buttons[0][0].label == "✅ Tuesday"
    await adapter.stop()


@pytest.mark.parametrize("hold", ["request", "response", "removal"])
async def test_replacing_a_checklist_waits_for_an_inflight_tap_on_that_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: str
) -> None:
    adapter, _, _, bot = make_adapter(tmp_path, monkeypatch, allowed_chat_ids=[12345])
    started, release = asyncio.Event(), asyncio.Event()
    visible: dict[int, Any] = {}

    async def edit(*, message_id: int, reply_markup: Any, **kwargs: Any) -> bool:
        first = message_id == 777 and not started.is_set()
        if first:
            started.set()
            if hold != "response":
                await release.wait()
        visible[message_id] = reply_markup
        if first and hold == "response":
            await release.wait()
        return True

    bot.edit_message_reply_markup.side_effect = edit
    monday = make_callback_update(
        data="chk:0:m",
        inline_keyboard=[[SimpleNamespace(text="⬜ Monday", callback_data="chk:0:m")]],
    )
    buttons = [] if hold == "removal" else [[InteractionButton("⬜ Tuesday", "chk:0:t")]]

    async def replace_list(message_id: int) -> None:
        receipt = await adapter.perform(
            TelegramAction(action="edit", chat_id=12345, message_id=message_id, buttons=buttons),
            on_confirmed=AsyncMock(),
        )
        assert not receipt.error

    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(adapter._handle_callback_query(monday, None))
            await started.wait()
            group.create_task(replace_list(777))
            # An unrelated message can finish while the first request is still in flight.
            await group.create_task(replace_list(778))
            assert 778 in visible
            release.set()
        if hold == "removal":
            assert visible[777] is None
        else:
            rows = visible[777].inline_keyboard
            assert rows[0][0].text == "⬜ Tuesday"
            await adapter._handle_callback_query(
                make_callback_update(data="chk:0:t", inline_keyboard=rows), None
            )
            assert visible[777].inline_keyboard[0][0].text == "✅ Tuesday"
        assert not bot.answer_callback_query.await_args.kwargs["show_alert"]
    finally:
        await adapter.stop()


async def test_a_dispatcher_answer_and_edit_reach_the_tapped_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dispatch(_event: InteractionEvent, responder: InteractionResponder) -> bool:
        await responder.answer("Saved", alert=True)
        await responder.edit(text="Updated")
        await responder.edit(buttons=[])
        await responder.edit(text="Closed")
        await responder.edit(buttons=[[InteractionButton("Next", "run:next")]])
        return True

    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], interaction_dispatcher=dispatch
    )

    await adapter.perform(
        TelegramAction(
            action="edit",
            chat_id=12345,
            message_id=777,
            buttons=[[InteractionButton("Yes", "poll:yes")]],
        ),
        on_confirmed=AsyncMock(),
    )
    update = make_callback_update(
        data="poll:yes", inline_keyboard=[[SimpleNamespace(text="Yes", callback_data="poll:yes")]]
    )
    await adapter._handle_callback_query(update, None)

    bot.answer_callback_query.assert_awaited_once_with(
        callback_query_id="cb1", text="Saved", show_alert=True
    )
    edited, closed = (call.kwargs for call in bot.edit_message_text.await_args_list)
    assert edited == {
        "text": "Updated",
        "chat_id": 12345,
        "message_id": 777,
        "reply_markup": update.effective_message.reply_markup,
    }
    assert closed == {"text": "Closed", "chat_id": 12345, "message_id": 777, "reply_markup": None}
    # A new Run button installed by an Extension is valid despite the earlier removal.
    rows = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    run_tap = AsyncMock(return_value="enqueued")
    monkeypatch.setattr(adapter._engine, "trigger_interaction_reply", run_tap)
    await adapter._handle_callback_query(
        make_callback_update(data="run:next", inline_keyboard=rows), None
    )
    run_tap.assert_awaited_once()
    await adapter.stop()


@pytest.mark.parametrize(
    ("chat_id", "data"),
    [(99999, "poll:yes"), (12345, "")],
    ids=["chat-outside-allowlist", "no-callback-data"],
)
async def test_an_undeliverable_tap_is_acknowledged_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_id: int, data: str
) -> None:
    dispatcher = _RecordingDispatcher()
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], interaction_dispatcher=dispatcher
    )
    answer = AsyncMock()

    await adapter._handle_callback_query(
        make_callback_update(chat_id=chat_id, data=data, answer=answer), None
    )

    # The spinner stops through the callback itself, with no toast and no dispatch.
    answer.assert_awaited_once_with()
    bot.answer_callback_query.assert_not_awaited()
    assert dispatcher.events == []
    assert [entry.chat_id for entry in adapter.denied_chats()] == (
        ["99999"] if chat_id == 99999 else []
    )
    await adapter.stop()


@pytest.mark.parametrize("dispatch", ["unanswered", "no-dispatcher", "failed"])
async def test_an_unanswered_tap_still_gets_one_acknowledgement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dispatch: str
) -> None:
    dispatcher = None
    if dispatch == "unanswered":
        dispatcher = _RecordingDispatcher(answer=False)
    elif dispatch == "failed":
        dispatcher = AsyncMock(side_effect=RuntimeError)
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path, monkeypatch, allowed_chat_ids=[12345], interaction_dispatcher=dispatcher
    )

    with pytest.raises(RuntimeError) if dispatch == "failed" else contextlib.nullcontext():
        await adapter._handle_callback_query(make_callback_update(data="poll:yes"), None)

    bot.answer_callback_query.assert_awaited_once_with(
        callback_query_id="cb1", text=None, show_alert=False
    )
    await adapter.stop()


# --- Run-button taps ------------------------------------------------------------------


def _save_binding(tmp_path: Path, binding_id: str, *, consumed: bool) -> None:
    channel_state(tmp_path).save_run_button_binding(
        "tg-assistant",
        RunButtonBinding(
            id=binding_id,
            platform_target="12345",
            thread_id=None,
            origin_session_id="ch-tg-assistant-12345",
            original_button_data=("run:done",),
            created_at=utc_now_timestamp(),
            consumed=consumed,
        ),
    )


@pytest.mark.parametrize(
    ("chat_id", "data", "access_registry", "answer", "keyboard_closed", "runs"),
    [
        # An accepted tap wakes the agent and closes the keyboard so it reads as submitted.
        (12345, "run:done", None, (None, False), True, 1),
        # A group member may not wake the agent; the shared keyboard stays usable.
        (-10001, "run:done", None, (None, False), False, 0),
        (12345, bound_run_callback_data("used", 0), None, (_ALREADY_HANDLED, False), True, 0),
        (12345, bound_run_callback_data("missing", 0), None, (_UNAVAILABLE, True), True, 0),
        (
            -10001,
            "run:done",
            GatedAccessRegistry(error=RuntimeError("registry unavailable")),
            (_UNAVAILABLE, True),
            False,
            0,
        ),
    ],
    ids=["accepted", "group-member", "already-handled", "unavailable", "lookup-failure"],
)
async def test_a_run_button_tap_wakes_the_agent_instead_of_an_extension(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    chat_id: int,
    data: str,
    access_registry: GatedAccessRegistry | None,
    answer: tuple[str | None, bool],
    keyboard_closed: bool,
    runs: int,
) -> None:
    _save_binding(tmp_path, "used", consumed=True)
    dispatcher = _RecordingDispatcher()
    trigger = AsyncMock(return_value=make_completed_run(output_text="synced"))
    adapter, _sessions, _trigger, bot = make_adapter(
        tmp_path,
        monkeypatch,
        allowed_chat_ids=[chat_id],
        trigger_run=trigger,
        interaction_dispatcher=dispatcher,
        run_button_binding_registry=channel_state(tmp_path),
        access_registry=access_registry or MemoryChannelAccessRegistry(),
    )
    caplog.set_level(logging.ERROR, logger="vbot.channels.telegram")

    keyboard = [[SimpleNamespace(text="Fertig ✅", callback_data=data)]]
    await adapter._handle_callback_query(
        make_callback_update(chat_id=chat_id, data=data, inline_keyboard=keyboard), None
    )
    await drain_chat_queue(adapter, chat_id)

    text, alert = answer
    bot.answer_callback_query.assert_awaited_once_with(
        callback_query_id="cb1", text=text, show_alert=alert
    )
    if runs:
        # An unbound Run button has no durable binding to reject a second
        # callback captured before Telegram applied the keyboard removal.
        await adapter._handle_callback_query(
            make_callback_update(
                chat_id=chat_id, data=data, inline_keyboard=keyboard, callback_id="cb2"
            ),
            None,
        )
        await drain_chat_queue(adapter, chat_id)
        assert bot.answer_callback_query.await_args.kwargs["show_alert"]
    edits: list[Any] = [edit.kwargs for edit in bot.edit_message_reply_markup.await_args_list]
    assert edits == (
        [{"chat_id": chat_id, "message_id": 777, "reply_markup": None}] if keyboard_closed else []
    )
    assert trigger.await_count == runs
    assert dispatcher.events == []
    assert ("Telegram Run-button handling failed" in caplog.text) == (access_registry is not None)
    await adapter.stop()
