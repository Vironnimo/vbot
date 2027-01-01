"""Chat history primitives: checkpoint guidance, compaction overlays,
reply-surface state and Session image references."""

from __future__ import annotations

from dataclasses import replace

import pytest

from core.chat import ChatMessage, ReplySurface, ToolCall
from core.chat._message_history import (
    effective_compaction_messages,
    finalize_checkpoint_guidance,
    reply_surface_from_note,
    should_append_reply_surface_note,
)
from core.chat._request_history import _assign_session_image_references
from core.chat.content_blocks import ContentBlock, MediaBlock, TextBlock
from core.chat.messages import COMPACTION_CHECKPOINT_GUIDANCE, COMPACTION_SUMMARY_END_MARKER
from core.sessions import RunHistoryPrefix


def _checkpoint(
    summary: str = "Compacted", projection: list[ChatMessage] | None = None
) -> ChatMessage:
    return ChatMessage.compaction_checkpoint(
        summary=summary, projection=projection or [], compacted_token_count=1
    )


def _tool_batch(
    content: str | None = None, *, call_id: str = "call-read"
) -> tuple[ChatMessage, ChatMessage]:
    carrier = ChatMessage.assistant(
        model="openai/gpt",
        content=content,
        tool_calls=[ToolCall(id=call_id, name="read", arguments={"path": "a"})],
    )
    result = ChatMessage.tool(tool_call_id=call_id, name="read", content='{"ok":true}')
    return carrier, result


@pytest.mark.parametrize("reused_id", [False, True])
def test_checkpoint_replay_uses_the_last_checkpoint_in_append_order(reused_id: bool) -> None:
    first = _checkpoint("First")
    second = _checkpoint("Second")
    if reused_id:
        second = replace(second, id=first.id)
    without_checkpoint = [ChatMessage.user("before")]
    messages = [*without_checkpoint, first, ChatMessage.user("between"), second]

    assert effective_compaction_messages(without_checkpoint) == without_checkpoint
    after = ChatMessage.user("after")
    assert effective_compaction_messages([*messages, after]) == [
        *[ChatMessage.from_dict(entry) for entry in second.projection or []],
        after,
    ]


@pytest.mark.parametrize(
    "summary",
    ["Earlier decisions.", f"Earlier decisions.\n{COMPACTION_SUMMARY_END_MARKER}"],
    ids=["plain", "with-end-marker"],
)
def test_checkpoint_guidance_is_added_once_before_the_summary_end(summary: str) -> None:
    checkpoint = _checkpoint(summary)

    finalized = finalize_checkpoint_guidance(checkpoint, ordinal=3)
    finalized_again = finalize_checkpoint_guidance(finalized, ordinal=3)

    assert finalized.projection is not None
    leading = ChatMessage.from_dict(finalized.projection[0]).content
    assert isinstance(leading, str)
    guidance = COMPACTION_CHECKPOINT_GUIDANCE.format(ordinal=3)
    assert leading.startswith("[compaction-summary] Earlier decisions.")
    assert leading.count(guidance) == 1
    if COMPACTION_SUMMARY_END_MARKER in summary:
        assert leading.endswith(COMPACTION_SUMMARY_END_MARKER)
        assert leading.index(guidance) < leading.index(COMPACTION_SUMMARY_END_MARKER)
    assert finalized_again.to_dict() == finalized.to_dict()
    assert checkpoint.projection != finalized.projection


@pytest.mark.parametrize("programmatic", [False, True])
def test_compaction_overlays_a_complete_unconsumed_tool_batch_after_the_projection(
    programmatic: bool,
) -> None:
    carrier, result = _tool_batch()
    # Providers can reuse a Call id. Each occurrence consumes its Result in append order.
    assert carrier.tool_calls
    carrier = replace(carrier, tool_calls=carrier.tool_calls * 2)
    second_result = replace(result, id="second-result", content="another result")
    deferred_note = ChatMessage.note("after the tool batch")
    children = (
        [
            replace(message, programmatic=True, parent_tool_call_id="call-read")
            for message in _tool_batch("intermediate", call_id="call-child")
        ]
        if programmatic
        else []
    )

    effective = effective_compaction_messages(
        [
            carrier,
            *children,
            result,
            second_result,
            deferred_note,
            _checkpoint(projection=[deferred_note, *children]),
        ]
    )

    assert effective[-3:] == [carrier, result, second_result]
    assert len({message.id for message in effective}) == len(effective)
    assert not any(message.programmatic for message in effective)


@pytest.mark.parametrize("consumed", [True, False], ids=["consumed", "incomplete"])
def test_compaction_overlay_skips_a_consumed_or_incomplete_tool_batch(consumed: bool) -> None:
    carrier, result = _tool_batch()
    tail = [result, ChatMessage.assistant(model="openai/gpt", content="Done")] if consumed else []

    effective = effective_compaction_messages([carrier, *tail, _checkpoint()])

    assert {carrier.id, result.id}.isdisjoint(message.id for message in effective)


def test_compaction_overlay_precedes_messages_appended_after_the_checkpoint() -> None:
    carrier, result = _tool_batch("Checking")
    # A public Message id can recur in imported or forked history.
    steered = replace(ChatMessage.user("Steer"), id=carrier.id)

    history = [ChatMessage.user("Original"), carrier, result, _checkpoint(), steered]
    effective = effective_compaction_messages(history)
    consumed = ChatMessage.assistant(model="test", content="Done")
    followup = ChatMessage.user("Next Run")
    assert effective_compaction_messages([*history, consumed, followup]) == [
        *effective,
        consumed,
        followup,
    ]
    assert carrier.id not in {
        message.id for message in effective_compaction_messages([*history, consumed, _checkpoint()])
    }

    assert [message.role for message in effective] == ["note", "assistant", "tool", "user"]
    assert [message.id for message in effective[1:]] == [carrier.id, result.id, steered.id]


def test_reply_surface_note_is_appended_after_a_switch_or_compaction() -> None:
    webui = ReplySurface.webui()
    telegram = ReplySurface.channel(
        platform="telegram", platform_display_name="Telegram", channel_id="tg-main"
    )
    webui_note = ChatMessage.note(webui.to_note_content())
    checkpoint = _checkpoint("Earlier work.")

    assert should_append_reply_surface_note([], webui) is True
    assert should_append_reply_surface_note([webui_note], webui) is False
    assert should_append_reply_surface_note([webui_note], telegram) is True
    assert should_append_reply_surface_note([webui_note, checkpoint], webui) is True
    restated = [webui_note, checkpoint, ChatMessage.note(webui.to_note_content())]
    assert should_append_reply_surface_note(restated, webui) is False
    tui = ReplySurface.tui()
    assert should_append_reply_surface_note(restated, tui) is True
    restated.append(ChatMessage.note(tui.to_note_content()))
    assert should_append_reply_surface_note(restated, tui) is False
    assert should_append_reply_surface_note(restated, webui) is True


def test_old_untagged_channel_note_is_not_reply_surface_state() -> None:
    old_note = ChatMessage.note(
        "This session is receiving messages via Telegram (channel: tg-main, chat: 123)."
    )

    assert reply_surface_from_note(old_note) is None
    assert should_append_reply_surface_note([old_note], ReplySurface.webui()) is True


def _image(attachment_id: str, reference: int | None = None) -> MediaBlock:
    return MediaBlock(
        type="media",
        attachment_id=attachment_id,
        filename="image.png",
        media_type="image/png",
        image_reference=reference,
    )


@pytest.mark.parametrize(
    ("prefix", "next_number"),
    [
        (RunHistoryPrefix(), 2),
        (RunHistoryPrefix(image_count=4, highest_image_reference=2), 6),
        (RunHistoryPrefix(image_count=1, highest_image_reference=8), 9),
    ],
)
def test_new_images_continue_the_sessions_image_references(
    prefix: RunHistoryPrefix, next_number: int
) -> None:
    earlier = ChatMessage.user([_image("image-one", 1)])
    content: list[ContentBlock] = [
        TextBlock(type="text", text="Compare these."),
        _image("image-two"),
        _image("image-three"),
    ]

    assert _assign_session_image_references(content, [earlier], prefix) == [
        TextBlock(type="text", text="Compare these."),
        _image("image-two", next_number),
        _image("image-three", next_number + 1),
    ]
